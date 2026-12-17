#!/usr/bin/env python3
"""
mk-agent-delegate unified CLI relay.

Host-agnostic, zero-dependency bridge for delegating tasks from any orchestrator
agent to local coding agent CLIs (grok, codex, claude, agy).

Subcommands:
  doctor   Inspect discovered worker CLIs, environment, config, and recursion state
  config   View, initialize, update, or reset user agent/priority configuration
  run      Start a new delegated worker task
  resume   Continue an existing task session by task_id
  inspect  Inspect a task's result, diff.patch, full message, or raw logs
  list     List recent delegated tasks
  cleanup  Remove managed git worktree (and optionally purge run artifacts)
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import errno
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import acp_client
from acp_client import _kill_proc_tree, _path_within, _terminate_proc_tree

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

SKILL_NAME = "mk-agent-delegate"
SCHEMA_VERSION = "0.4.0"
SUPPORTED_AGENTS = ("grok", "claude", "codex", "agy")
SUPPORTED_MODES = ("ro", "edit", "auto")
SUPPORTED_TRANSPORTS = ("cli", "acp")
ACP_EXPLICIT_MESSAGE = (
    "Legacy transport config cannot enable ACP. Use --transport acp, "
    "opt in to native ACP with --ro-transport acp, or use --transport cli."
)
ACP_LEGACY_MESSAGE = "This task predates the ACP read-only policy; start a new ACP task."
ACP_PROVIDER_HOME: dict[str, str | None] = {
    "grok": "GROK_HOME",
    "claude": "CLAUDE_CONFIG_DIR",
    "agy": None,
}
NATIVE_ACP_AGENTS = frozenset({"grok", "agy"})
AGY_DEFAULT_CLI_MODEL = "gemini-4-neon-medium"
AGY_TERMINAL_STATUSES = frozenset(
    {"SUCCESS", "ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING"}
)
ACP_AUTH_MODES = ("env", "local-login")
# A borrowed subscription login is for the native service, not inherited
# proxy, alternate provider, or authentication overrides.
GROK_ACP_LOCAL_LOGIN_CONFLICTS = frozenset(
    {
        "GROK_CLI_CHAT_PROXY_BASE_URL",
        "GROK_MODELS_BASE_URL",
        "GROK_MODELS_LIST_URL",
        "GROK_XAI_API_BASE_URL",
        "GROK_XAI_API_URL",
        "XAI_API_BASE_URL",
        "XAI_BASE_URL",
        "XAI_API_KEY",
        "GROK_CODE_XAI_API_KEY",
        "GROK_WS_URL",
        "GROK_WS_ORIGIN",
        "GROK_AUTH_PROVIDER_COMMAND",
        "GROK_OIDC_ISSUER",
        "GROK_OIDC_CLIENT_ID",
        "GROK_CONFIG",
        "GROK_CONFIG_PATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    }
)

ENV_STATE_HOME = "MK_AGENT_DELEGATE_HOME"
ENV_CONFIG_PATH = "MK_DELEGATE_CONFIG"
ENV_DEPTH = "MK_AGENT_DELEGATE_DEPTH"
ENV_MAX_DEPTH = "MK_AGENT_DELEGATE_MAX_DEPTH"
ENV_PARENT_TASK = "MK_AGENT_DELEGATE_PARENT_TASK"
ENV_ACTIVE = "MK_AGENT_DELEGATE_ACTIVE"

CONFIG_ALLOWED_KEYS = frozenset(
    {
        "$schema",
        "schema_version",
        "enabled_agents",
        "priority",
        "default_transport",
        "agent_defaults",
    }
)
AGENT_DEFAULT_ALLOWED_KEYS: dict[str, tuple[str, ...]] = {
    "grok": (
        "transport",
        "ro_transport",
        "acp_auth",
        "model",
        "effort",
        "max_turns",
        "env_allowlist",
    ),
    "claude": ("transport", "ro_transport", "model", "effort", "max_budget_usd", "env_allowlist"),
    "codex": ("transport", "ro_transport", "model", "effort", "env_allowlist"),
    "agy": ("transport", "ro_transport", "model", "effort", "env_allowlist"),
}

# No generic credentials, shell startup overrides, or arbitrary environment prefixes.
BASE_WORKER_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "COLORTERM",
        "TZ",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "SYSTEMDRIVE",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "HOMEDRIVE",
        "HOMEPATH",
    }
)
AGENT_WORKER_ENV = {
    "grok": frozenset(
        {
            "GROK_HOME",
            "XAI_API_KEY",
            "GROK_MODELS_BASE_URL",
            "GROK_MODELS_LIST_URL",
            "GROK_CLI_CHAT_PROXY_BASE_URL",
            "GROK_AUTH_PROVIDER_COMMAND",
            "GROK_AUTH_TOKEN_TTL",
            "GROK_AUTH_EARLY_INVALIDATION_SECS",
            "GROK_OIDC_ISSUER",
            "GROK_OIDC_CLIENT_ID",
        }
    ),
    "claude": frozenset(
        {
            "CLAUDE_CONFIG_DIR",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_PROFILE",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY",
        }
    ),
    "codex": frozenset(
        {
            "CODEX_HOME",
            "CODEX_API_KEY",
            "OPENAI_API_KEY",
            "CODEX_ACCESS_TOKEN",
            "OPENAI_BASE_URL",
        }
    ),
    "agy": frozenset(
        {
            "GEMINI_API_KEY",
            "GOOGLE_CLOUD_PROJECT",
            "GOOGLE_CLOUD_LOCATION",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "CLOUDSDK_CORE_PROJECT",
        }
    ),
}
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

BIN_ENV_OVERRIDES = {
    "grok": "MK_DELEGATE_GROK_BIN",
    "codex": "MK_DELEGATE_CODEX_BIN",
    "claude": "MK_DELEGATE_CLAUDE_BIN",
    "agy": "MK_DELEGATE_AGY_BIN",
}

MANAGED_WORKTREE_MARKER = "mk-agent-delegate-managed"

MAX_SUMMARY_CHARS = 4000
MAX_UNTRACKED_DIFF_BYTES = 200 * 1024
MAX_FINGERPRINT_FILE_BYTES = 1024 * 1024

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")

SAFE_DIFF_FLAGS = (
    "--no-ext-diff",
    "--no-color",
    "--no-textconv",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--binary",
)

TRANSIENT_UNTRACKED_PARTS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")
TRANSIENT_UNTRACKED_SUFFIXES = (".pyc", ".pyo", ".DS_Store")

CLAUDE_DEFAULT_EDIT_TOOLS = ("Read", "Edit", "Write", "MultiEdit", "Glob", "Grep")
GIT_MUTATION_DENY_RULES = (
    "Bash(git push*)",
    "Bash(git commit*)",
    "Bash(git reset --hard*)",
)
# Antigravity `command(...)` matches exact token prefixes, not `*` globs.
AGY_GIT_MUTATION_DENY_RULES = (
    "command(git push)",
    "command(git commit)",
    "command(git reset --hard)",
)


def now_utc_iso() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()


def validate_task_id(task_id: str) -> str:
    if (
        not task_id
        or task_id in (".", "..")
        or ".." in task_id
        or "/" in task_id
        or "\\" in task_id
        or "\x00" in task_id
        or not TASK_ID_RE.fullmatch(task_id)
    ):
        raise ValueError(
            f"Invalid task_id `{task_id}`: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ and must not contain '..'."
        )
    return task_id


def is_valid_session_id(value: str | None) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return bool(SESSION_ID_RE.fullmatch(value))


def validate_cli_token(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    if (
        not value
        or not value.strip()
        or value != value.strip()
        or value.startswith("-")
        or any(c in value for c in ("\x00", "\n", "\r"))
    ):
        raise ValueError(
            f"Invalid `{name}` value: must be non-empty, have no leading/trailing whitespace, not start with '-', and contain no newlines."
        )
    return value


def _resolve_parent_keep_leaf(path: Path) -> Path:
    """Resolve trusted parent directory while keeping the leaf component un-dereferenced for symlink checks."""
    return path.parent.resolve() / path.name


def get_state_home() -> Path:
    override = os.environ.get(ENV_STATE_HOME, "").strip()
    if override:
        return _resolve_parent_keep_leaf(Path(override).expanduser())
    if sys.platform == "darwin":
        return Path.home().resolve() / "Library" / "Caches" / SKILL_NAME
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app).resolve()
            if local_app
            else (Path.home().resolve() / "AppData" / "Local")
        )
        return base / SKILL_NAME
    return Path.home().resolve() / ".cache" / SKILL_NAME


def get_runs_dir() -> Path:
    return get_state_home() / "runs"


def get_default_worktrees_dir() -> Path:
    """Platform-default managed worktrees path (un-resolved leaf) for recursion defense-in-depth."""
    if sys.platform == "darwin":
        return Path.home().resolve() / "Library" / "Caches" / SKILL_NAME / "worktrees"
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app).resolve()
            if local_app
            else (Path.home().resolve() / "AppData" / "Local")
        )
        return base / SKILL_NAME / "worktrees"
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        rt_path = Path(xdg_runtime)
        if rt_path.is_dir() and not rt_path.is_symlink():
            return rt_path.resolve() / SKILL_NAME / "worktrees"
    uid = getattr(os, "getuid", lambda: 0)()
    return Path(tempfile.gettempdir()).resolve() / f"{SKILL_NAME}-wt-{uid}"


def get_worktrees_dir() -> Path:
    override = os.environ.get(ENV_STATE_HOME, "").strip()
    if override:
        return _resolve_parent_keep_leaf(Path(override).expanduser()) / "worktrees"
    return get_default_worktrees_dir()


def ensure_private_dir(path: Path) -> Path:
    """Create directory with owner-only permissions (0700 on POSIX) and refuse symlinks/foreign owners."""
    # Check both parent (when under our state dir) and leaf BEFORE resolving so symlinked leaves are caught!
    for candidate in (path.parent, path):
        if candidate.is_symlink():
            raise PermissionError(
                f"Refusing to use symlinked state/worktree directory: {candidate}"
            )
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PermissionError(f"Expected real directory at {path}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise PermissionError(
                f"Directory {path} is owned by uid {st.st_uid}, expected {os.getuid()}"
            )
        if (st.st_mode & 0o077) != 0:
            os.chmod(path, 0o700)
            st = os.lstat(path)
            if (st.st_mode & 0o077) != 0:
                raise PermissionError(
                    f"Failed to enforce 0700 permissions on {path} (mode={oct(st.st_mode & 0o777)})"
                )
    return path.resolve()


def resolve_run_dir(task_id: str) -> Path:
    validate_task_id(task_id)
    runs_root = get_runs_dir().resolve()
    candidate = (runs_root / task_id).resolve()
    if candidate.parent != runs_root:
        raise ValueError(f"Task directory escapes runs root: {task_id}")
    return candidate


def _is_truthy_env(val: str | None) -> bool:
    if val is None:
        return False
    return val.strip().lower() not in ("", "0", "false", "no", "off")


def _has_managed_worktree_marker(start_dir: Path) -> bool:
    """
    Fast zero-subprocess check: walk up from start_dir for a git worktree `.git` file
    whose gitdir contains our `mk-agent-delegate-managed` marker. Works even if child
    processes strip MK_AGENT_DELEGATE_* env vars.
    """
    try:
        cur = start_dir.resolve()
    except OSError:
        return False
    for directory in (cur, *cur.parents):
        dot_git = directory / ".git"
        if dot_git.is_file():
            try:
                first_line = (
                    dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                )
                if first_line.lower().startswith("gitdir:"):
                    raw_gitdir = first_line.split(":", 1)[1].strip()
                    gitdir = Path(raw_gitdir)
                    if not gitdir.is_absolute():
                        gitdir = (directory / gitdir).resolve()
                    if (gitdir / MANAGED_WORKTREE_MARKER).is_file():
                        return True
            except (OSError, IndexError):
                pass
            return False
        if dot_git.is_dir():
            return False
    return False


def get_recursion_state(target_cwd: Path | None = None) -> dict[str, Any]:
    """Fail-closed recursion depth inspection."""
    invalid_reasons: list[str] = []
    raw_depth = os.environ.get(ENV_DEPTH)
    raw_max = os.environ.get(ENV_MAX_DEPTH)

    depth = 0
    if raw_depth is not None and raw_depth.strip() != "":
        try:
            depth = int(raw_depth.strip())
            if depth < 0:
                invalid_reasons.append(f"Negative {ENV_DEPTH}={raw_depth!r}")
        except ValueError:
            invalid_reasons.append(f"Non-integer {ENV_DEPTH}={raw_depth!r}")

    max_depth = 1
    if raw_max is not None and raw_max.strip() != "":
        try:
            max_depth = int(raw_max.strip())
            if max_depth < 0:
                invalid_reasons.append(f"Negative {ENV_MAX_DEPTH}={raw_max!r}")
        except ValueError:
            invalid_reasons.append(f"Non-integer {ENV_MAX_DEPTH}={raw_max!r}")

    active_flag = _is_truthy_env(os.environ.get(ENV_ACTIVE))
    parent_task = (os.environ.get(ENV_PARENT_TASK) or "").strip() or None

    in_managed_worktree = False
    try:
        dirs_to_check = [Path.cwd().resolve()]
        if target_cwd is not None:
            dirs_to_check.append(target_cwd.resolve())
        wt_roots = (get_worktrees_dir(), get_default_worktrees_dir())
        for check_dir in dirs_to_check:
            for wt_root in wt_roots:
                if wt_root.exists() and _path_within(check_dir, wt_root):
                    in_managed_worktree = True
                    break
            if not in_managed_worktree and _has_managed_worktree_marker(check_dir):
                in_managed_worktree = True
            if in_managed_worktree:
                break
    except OSError:
        pass

    effective_depth = depth
    if active_flag or parent_task or in_managed_worktree:
        effective_depth = max(effective_depth, 1)

    allowed = (not invalid_reasons) and (effective_depth < max_depth)
    return {
        "current_depth": effective_depth,
        "max_depth": max_depth,
        "active_flag": active_flag,
        "in_managed_worktree": in_managed_worktree,
        "parent_task": parent_task,
        "invalid_reasons": invalid_reasons,
        "delegation_allowed": allowed,
    }


def check_recursion_guard(target_cwd: Path | None = None) -> dict[str, Any] | None:
    state = get_recursion_state(target_cwd=target_cwd)
    if state["delegation_allowed"]:
        return None
    if state["invalid_reasons"]:
        msg = f"Delegation blocked (fail-closed) due to invalid recursion environment: {'; '.join(state['invalid_reasons'])}."
    else:
        msg = (
            f"Nested delegation blocked (depth={state['current_depth']} >= max_depth={state['max_depth']}). "
            "Complete the task directly instead of re-delegating."
        )
    return {
        "status": "blocked_recursion",
        "error": msg,
        "current_depth": state["current_depth"],
        "max_depth": state["max_depth"],
        "in_managed_worktree": state["in_managed_worktree"],
        "parent_task": state["parent_task"],
    }


def candidate_bin_paths(agent: str) -> list[Path]:
    # Honor explicit env override strictly without silently falling back to another binary
    override = os.environ.get(BIN_ENV_OVERRIDES[agent], "").strip()
    if override:
        return [Path(override).expanduser()]

    home = Path.home()
    paths: list[Path] = []
    which_hit = shutil.which(agent)
    if which_hit:
        paths.append(Path(which_hit))

    common_dirs = [
        home / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".bun" / "bin",
        home / ".npm-global" / "bin",
    ]
    if agent == "grok":
        common_dirs.insert(1, home / ".grok" / "bin")

    names = [agent]
    if os.name == "nt":
        names = [f"{agent}.exe", f"{agent}.cmd", f"{agent}.bat", agent]

    for directory in common_dirs:
        for name in names:
            paths.append(directory / name)

    seen: set[str] = set()
    unique: list[Path] = []
    for p in paths:
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def discover_binary(agent: str) -> dict[str, Any]:
    """Locate executable file for an agent, distinguishing sandbox blocks from broken symlinks/directories."""
    restricted_hit: Path | None = None
    broken_symlink_hit: Path | None = None

    for path in candidate_bin_paths(agent):
        try:
            lst = os.lstat(path)
        except FileNotFoundError:
            continue
        except PermissionError:
            restricted_hit = restricted_hit or path
            continue
        except OSError:
            continue

        is_symlink = stat.S_ISLNK(lst.st_mode)
        try:
            st = os.stat(path)
        except FileNotFoundError:
            if is_symlink:
                broken_symlink_hit = broken_symlink_hit or path
            continue
        except PermissionError:
            restricted_hit = restricted_hit or path
            continue
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                restricted_hit = restricted_hit or path
            continue

        if not stat.S_ISREG(st.st_mode):
            continue

        try:
            if os.access(path, os.X_OK):
                return {
                    "agent": agent,
                    "status": "available",
                    "path": os.path.abspath(str(path)),
                    "resolved_path": str(path.resolve()),
                }
            restricted_hit = restricted_hit or path
        except PermissionError:
            restricted_hit = restricted_hit or path

    if restricted_hit is not None:
        return {
            "agent": agent,
            "status": "exists_but_restricted",
            "path": str(restricted_hit),
            "hint": "Binary exists on disk but is blocked in the current sandbox; run outside sandbox or allow access to its target directory.",
        }

    if broken_symlink_hit is not None:
        return {
            "agent": agent,
            "status": "broken_symlink",
            "path": str(broken_symlink_hit),
            "hint": f"Symlink `{broken_symlink_hit}` points to a missing target. Reinstall `{agent}` or set {BIN_ENV_OVERRIDES[agent]}.",
        }

    return {
        "agent": agent,
        "status": "not_found",
        "path": None,
        "hint": f"Install `{agent}` or set {BIN_ENV_OVERRIDES[agent]}=/path/to/{agent}.",
    }


def probe_version(binary: str, timeout_s: int = 8) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=copy_allowed_env(BASE_WORKER_ENV),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        version_line = lines[-1] if lines else (err.splitlines()[-1].strip() if err else "")
        if proc.returncode == 0:
            return {"executable": True, "version": version_line or "unknown"}
        if "operation not permitted" in err.lower() or "permission denied" in err.lower():
            return {
                "executable": False,
                "status_override": "exists_but_restricted",
                "error": err or f"exit code {proc.returncode}",
            }
        return {"executable": False, "error": err or out or f"exit code {proc.returncode}"}
    except PermissionError as exc:
        return {
            "executable": False,
            "status_override": "exists_but_restricted",
            "error": str(exc),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"executable": False, "error": str(exc)}


def run_git_bytes(
    args: list[str], cwd: Path, timeout_s: int = 30
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=False,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=127,
            stdout=b"",
            stderr=b"git binary not found in PATH",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=["git", *args],
            returncode=124,
            stdout=b"",
            stderr=f"git timed out after {timeout_s}s".encode(),
        )


def run_git(args: list[str], cwd: Path, timeout_s: int = 30) -> subprocess.CompletedProcess[str]:
    res = run_git_bytes(args, cwd, timeout_s=timeout_s)
    return subprocess.CompletedProcess(
        args=res.args,
        returncode=res.returncode,
        stdout=(res.stdout or b"").decode("utf-8", errors="replace"),
        stderr=(res.stderr or b"").decode("utf-8", errors="replace"),
    )


def parse_porcelain_z(raw: bytes) -> tuple[list[str], list[str]]:
    """
    Parse `git status --porcelain=v1 -z -uall` output safely.
    Preserves leading/trailing spaces, UTF-8/Chinese filenames, quotes, and ` -> ` in names.
    """
    tracked: list[str] = []
    untracked: list[str] = []
    tokens = raw.split(b"\x00")
    i = 0
    n = len(tokens)
    while i < n:
        entry = tokens[i]
        i += 1
        if len(entry) < 4 or entry[2:3] != b" ":
            continue
        code = entry[:2]
        path_str = entry[3:].decode("utf-8", errors="replace")
        # For rename (R) or copy (C) in index or worktree, next NUL-delimited token is orig path
        if code[0:1] in (b"R", b"C") or code[1:2] in (b"R", b"C"):
            i += 1
        if code == b"??":
            untracked.append(path_str)
        else:
            tracked.append(path_str)
    return tracked, untracked


def is_transient_artifact(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if any(p in TRANSIENT_UNTRACKED_PARTS for p in parts):
        return True
    return rel_path.endswith(TRANSIENT_UNTRACKED_SUFFIXES)


def is_binary_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
        return b"\x00" in chunk
    except OSError:
        return True


def get_git_info(cwd: Path) -> dict[str, Any]:
    top = run_git(["rev-parse", "--show-toplevel"], cwd)
    if top.returncode != 0:
        return {
            "is_git_repo": False,
            "git_error": top.stderr.strip() if top.returncode in (124, 127) else None,
        }
    repo_root = Path(top.stdout.rstrip("\r\n")).resolve()
    prefix_proc = run_git(["rev-parse", "--show-prefix"], cwd)
    prefix = prefix_proc.stdout.rstrip("\r\n") if prefix_proc.returncode == 0 else ""
    head_proc = run_git(["rev-parse", "--verify", "HEAD^{commit}"], repo_root)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
    branch_proc = run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root)
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    status_raw = run_git_bytes(["status", "--porcelain=v1", "-z", "-uall"], repo_root)
    tracked, untracked = parse_porcelain_z(status_raw.stdout or b"")
    untracked_clean = [p for p in untracked if not is_transient_artifact(p)]
    return {
        "is_git_repo": True,
        "repo_root": str(repo_root),
        "prefix": prefix,
        "head_sha": head_sha,
        "branch": branch,
        "dirty": bool(tracked or untracked_clean),
        "dirty_tracked": tracked,
        "dirty_untracked": untracked_clean,
    }


def resolve_commit_sha(repo_root: Path, ref: str) -> str:
    validate_cli_token("base_ref", ref)
    proc = run_git(["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], repo_root)
    if proc.returncode != 0:
        raise ValueError(
            f"Cannot resolve git commit for --base-ref `{ref}`: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    sha = proc.stdout.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha):
        raise ValueError(f"Unexpected commit SHA resolved for `{ref}`: {sha!r}")
    return sha


def compute_repo_fingerprint(repo_root: Path, head_exists: bool) -> str:
    """Hash HEAD + index/worktree diff + non-transient tracked/untracked state to detect any mutation in `ro` mode."""
    h = hashlib.sha256()
    head_proc = run_git_bytes(["rev-parse", "--verify", "HEAD^{commit}"], repo_root)
    h.update(b"HEAD:")
    h.update((head_proc.stdout or b"").strip())
    status_proc = run_git_bytes(["status", "--porcelain=v1", "-z", "-uall"], repo_root)
    tracked, raw_untracked = parse_porcelain_z(status_proc.stdout or b"")
    clean_untracked = sorted(p for p in raw_untracked if not is_transient_artifact(p))
    h.update(b"\nTRACKED:")
    for t in sorted(tracked):
        h.update(t.encode("utf-8", errors="replace") + b"\x00")
    h.update(b"\nDIFF:")
    if head_exists and head_proc.returncode == 0:
        diff_proc = run_git_bytes(["diff", *SAFE_DIFF_FLAGS, "HEAD"], repo_root)
        h.update(diff_proc.stdout or b"")
    else:
        d1 = run_git_bytes(["diff", *SAFE_DIFF_FLAGS, "--cached"], repo_root)
        d2 = run_git_bytes(["diff", *SAFE_DIFF_FLAGS], repo_root)
        h.update(d1.stdout or b"")
        h.update(b"\n--UNSTAGED--\n")
        h.update(d2.stdout or b"")

    for rel_path in clean_untracked:
        h.update(b"\nUNTRACKED:")
        h.update(rel_path.encode("utf-8", errors="replace"))
        h.update(b":")
        full = repo_root / rel_path
        try:
            st = full.lstat()
            if stat.S_ISLNK(st.st_mode):
                h.update(b"SYMLINK:" + os.readlink(full).encode("utf-8", errors="replace"))
            elif stat.S_ISREG(st.st_mode):
                if st.st_size <= MAX_FINGERPRINT_FILE_BYTES:
                    h.update(hashlib.sha256(full.read_bytes()).digest())
                else:
                    h.update(f"LARGE:{st.st_size}:{st.st_mtime_ns}".encode("ascii"))
            else:
                h.update(f"NONREG:{stat.S_IFMT(st.st_mode)}".encode("ascii"))
        except OSError:
            h.update(b"MISSING")
    return h.hexdigest()


def capture_git_artifacts(
    repo_root: Path,
    diff_patch_path: Path,
    pre_tracked: list[str],
    pre_untracked: list[str],
    is_worktree: bool,
    base_sha: str | None,
    pre_head_sha: str | None = None,
) -> dict[str, Any]:
    status_raw = run_git_bytes(["status", "--porcelain=v1", "-z", "-uall"], repo_root)
    status_tracked, raw_untracked = parse_porcelain_z(status_raw.stdout or b"")
    tracked = list(status_tracked)
    untracked = [p for p in raw_untracked if not is_transient_artifact(p)]
    pre_untracked_clean = [p for p in pre_untracked if not is_transient_artifact(p)]

    head_proc = run_git(["rev-parse", "--verify", "HEAD^{commit}"], repo_root)
    current_head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
    effective_pre_head = pre_head_sha if pre_head_sha is not None else base_sha
    turn_head_moved = effective_pre_head != current_head_sha
    base_head_moved = bool(is_worktree and base_sha and current_head_sha != base_sha)

    patch_chunks: list[bytes] = []
    stat_text = ""

    if is_worktree and base_sha:
        # Always diff against the original base commit so worker `git commit` cannot hide changes.
        diff_proc = run_git_bytes(["diff", *SAFE_DIFF_FLAGS, base_sha], repo_root)
        stat_proc = run_git(["diff", "--no-ext-diff", "--no-color", "--stat", base_sha], repo_root)
        names_proc = run_git_bytes(["diff", "--name-only", "-z", base_sha], repo_root)
        if diff_proc.stdout:
            patch_chunks.append(diff_proc.stdout)
        stat_text = stat_proc.stdout
        base_changed = [
            tok.decode("utf-8", errors="replace")
            for tok in (names_proc.stdout or b"").split(b"\x00")
            if tok
        ]
        tracked = sorted(set(tracked) | set(base_changed))
    else:
        if current_head_sha:
            # Capture both staged and unstaged tracked changes
            diff_proc = run_git_bytes(["diff", *SAFE_DIFF_FLAGS, "HEAD"], repo_root)
            stat_proc = run_git(
                ["diff", "--no-ext-diff", "--no-color", "--stat", "HEAD"], repo_root
            )
            if diff_proc.stdout:
                patch_chunks.append(diff_proc.stdout)
            stat_text = stat_proc.stdout
        else:
            # Unborn HEAD (brand-new git init with no commits yet)
            d_cached = run_git_bytes(["diff", *SAFE_DIFF_FLAGS, "--cached"], repo_root)
            d_work = run_git_bytes(["diff", *SAFE_DIFF_FLAGS], repo_root)
            if d_cached.stdout:
                patch_chunks.append(d_cached.stdout)
            if d_work.stdout:
                patch_chunks.append(d_work.stdout)
            s_cached = run_git(
                ["diff", "--no-ext-diff", "--no-color", "--stat", "--cached"], repo_root
            )
            s_work = run_git(["diff", "--no-ext-diff", "--no-color", "--stat"], repo_root)
            stat_text = (s_cached.stdout or "") + "\n" + (s_work.stdout or "")

    # Append unified diffs for newly created untracked text files; never inject `#` comments into diff.patch.
    untracked_to_diff = (
        untracked if is_worktree else [p for p in untracked if p not in set(pre_untracked_clean)]
    )
    skipped_untracked: list[dict[str, str]] = []
    null_dev = "NUL" if os.name == "nt" else "/dev/null"

    for rel_path in sorted(set(untracked_to_diff)):
        full_path = repo_root / rel_path
        try:
            st = full_path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            skipped_untracked.append({"path": rel_path, "reason": "symlink"})
            continue
        if not stat.S_ISREG(st.st_mode):
            reason = "directory_or_submodule" if stat.S_ISDIR(st.st_mode) else "non_regular_file"
            skipped_untracked.append({"path": rel_path, "reason": reason})
            continue
        if st.st_size > MAX_UNTRACKED_DIFF_BYTES:
            skipped_untracked.append({"path": rel_path, "reason": "size_exceeds_200kb"})
            continue
        if is_binary_file(full_path):
            skipped_untracked.append({"path": rel_path, "reason": "binary"})
            continue
        no_idx = run_git_bytes(
            ["diff", *SAFE_DIFF_FLAGS, "--no-index", "--", null_dev, rel_path],
            repo_root,
        )
        if no_idx.stdout:
            patch_chunks.append(no_idx.stdout)

    # Concatenate raw bytes without `.rstrip("\n")` so trailing empty context lines remain valid for `git apply`.
    assembled = bytearray()
    for chunk in patch_chunks:
        if not chunk:
            continue
        assembled.extend(chunk)
        if not chunk.endswith(b"\n"):
            assembled.extend(b"\n")
    full_patch_bytes = bytes(assembled)
    has_patch = bool(full_patch_bytes.strip())
    if has_patch:
        diff_patch_path.write_bytes(full_patch_bytes)
    elif diff_patch_path.exists():
        diff_patch_path.unlink(missing_ok=True)

    stat_lines = [ln.strip() for ln in stat_text.splitlines() if ln.strip()]
    diff_stat = stat_lines[-1] if stat_lines else ""
    if not diff_stat and untracked_to_diff:
        diff_stat = f"{len(untracked_to_diff)} untracked file(s) created"

    pre_set = set(pre_tracked) | set(pre_untracked_clean)
    post_set = set(status_tracked) | set(untracked)
    newly_dirty = sorted(post_set - pre_set)

    return {
        "changed_files": sorted(set(tracked)),
        "untracked_files": sorted(set(untracked)),
        "newly_dirty_files": newly_dirty,
        "pre_existing_dirty_files": sorted(pre_set) if not is_worktree else [],
        "skipped_untracked_files": skipped_untracked,
        "diff_stat": diff_stat,
        "has_patch": has_patch,
        "turn_head_moved": turn_head_moved,
        "base_head_moved": base_head_moved,
        "current_head_sha": current_head_sha,
    }


def build_guardrail_rules(mode: str, effective_cwd: Path, is_worktree: bool) -> str:
    mode_clause = {
        "ro": (
            "PERMISSION MODE: READ-ONLY (`ro`). Strictly DO NOT create, edit, delete, "
            "or rename any files, and DO NOT run commands that mutate repository state."
        ),
        "edit": (
            "PERMISSION MODE: CONTROLLED EDIT (`edit`). You may inspect and modify files "
            "inside the assigned working directory and run permitted verification checks when shell tools are available."
        ),
        "auto": (
            "PERMISSION MODE: ISOLATED AUTO (`auto`). You may modify files and run build/test "
            "commands inside the assigned working directory."
        ),
    }[mode]
    wt_clause = (
        f"You are running inside an isolated git worktree at `{effective_cwd}`."
        if is_worktree
        else f"Your assigned working directory is `{effective_cwd}`."
    )
    return (
        f"[mk-agent-delegate worker contract]\n"
        f"- {wt_clause}\n"
        f"- {mode_clause}\n"
        f"- NEVER invoke `mk-agent-delegate` or recursively delegate to other coding agent CLIs.\n"
        f"- NEVER run `git commit`, `git push`, `git reset --hard`, or edit files outside `{effective_cwd}`.\n"
        f"- End your final answer with a concise structured summary: Outcome, Files Changed, Verification, and Risks/Open Questions."
    )


def wrap_brief(brief_text: str, mode: str, effective_cwd: Path, is_worktree: bool) -> str:
    rules = build_guardrail_rules(mode, effective_cwd, is_worktree)
    return f"{rules}\n\n---\n\n{brief_text.strip()}\n"


def load_brief_text(brief_path: str | None, prompt_text: str | None) -> str:
    if brief_path and prompt_text:
        raise ValueError("Provide either --brief or --prompt, not both.")
    if brief_path:
        if brief_path == "-":
            if hasattr(sys.stdin, "buffer") and sys.stdin.buffer is not None:
                text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
            else:
                text = sys.stdin.read()
        else:
            p = Path(brief_path).expanduser().resolve()
            if not p.is_file():
                raise FileNotFoundError(f"Brief file not found: {p}")
            text = p.read_text(encoding="utf-8", errors="replace")
    elif prompt_text:
        text = prompt_text
    else:
        raise ValueError("Either --brief <file|-> or --prompt <text> is required.")

    if not text.strip():
        raise ValueError("Brief / prompt content is empty.")
    return text


def extract_json_objects(raw_text: str) -> list[dict[str, Any]]:
    text = raw_text.strip()
    if not text:
        return []
    # 1. Try full-document JSON
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    except json.JSONDecodeError:
        pass

    # 2. Try line-delimited JSON (JSONL); fall through to raw_decode if any JSON-like line fails
    objs: list[dict[str, Any]] = []
    unparsed_json_like = False
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if not candidate.startswith(("{", "[")):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                objs.append(parsed)
            elif isinstance(parsed, list):
                objs.extend(item for item in parsed if isinstance(item, dict))
        except json.JSONDecodeError:
            unparsed_json_like = True
    if objs and not unparsed_json_like:
        return objs

    # 3. Fallback: scan with JSONDecoder.raw_decode() (handles banners + mixed single-line & pretty JSON)
    objs = []
    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    while idx < length:
        brace = text.find("{", idx)
        bracket = text.find("[", idx)
        starts = [pos for pos in (brace, bracket) if pos != -1]
        if not starts:
            break
        start = min(starts)
        try:
            val, end = decoder.raw_decode(text, start)
            if isinstance(val, dict):
                objs.append(val)
            elif isinstance(val, list):
                objs.extend(item for item in val if isinstance(item, dict))
            idx = end
        except json.JSONDecodeError:
            idx = start + 1
    return objs


def find_first_str_key(obj: Any, keys: tuple[str, ...]) -> str | None:
    if isinstance(obj, dict):
        for k in keys:
            val = obj.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in obj.values():
            found = find_first_str_key(val, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = find_first_str_key(item, keys)
            if found:
                return found
    return None


def extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(p.strip() for p in parts if p.strip()).strip()
    return ""


def parse_worker_output(
    agent: str,
    stdout_text: str,
    last_message_path: Path,
) -> tuple[str | None, str, dict[str, Any], bool, str | None, list[str]]:
    """
    Extract (session_id, final_message, usage_meta, reported_error, error_reason, parse_warnings)
    across grok / codex / claude / agy outputs.
    """
    objs = extract_json_objects(stdout_text)
    session_keys = (
        "session_id",
        "sessionId",
        "thread_id",
        "threadId",
        "conversation_id",
        "conversationId",
    )
    parse_warnings: list[str] = []

    def _extract_agy_result(obj: dict[str, Any]) -> dict[str, Any] | None:
        if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            return obj["result"]
        if (
            agent == "agy"
            and isinstance(obj.get("status"), str)
            and obj["status"] in AGY_TERMINAL_STATUSES
        ):
            return obj
        return None

    # 1. Prefer top-level session_id across objects before recursive fallback
    raw_session_id: str | None = None
    for obj in objs:
        for k in session_keys:
            val = obj.get(k)
            if isinstance(val, str) and val.strip():
                raw_session_id = val.strip()
                break
        if raw_session_id:
            break
    if not raw_session_id:
        for obj in objs:
            found = find_first_str_key(obj, session_keys)
            if found:
                raw_session_id = found
                break

    session_id: str | None = None
    if raw_session_id:
        if is_valid_session_id(raw_session_id):
            session_id = raw_session_id
        else:
            parse_warnings.append(
                f"Ignored unsafe session_id from worker output: {raw_session_id!r}"
            )

    # 2. Extract usage metadata and terminal error status (avoid false positives on transient retryable errors)
    usage_meta: dict[str, Any] = {}
    for obj in reversed(objs):
        for k in ("total_cost_usd", "cost_usd", "usage", "duration_ms", "num_turns", "model"):
            if k in obj and k not in usage_meta:
                usage_meta[k] = obj[k]
        if (agy_res := _extract_agy_result(obj)) is not None:
            for k in ("usage", "num_turns", "duration_seconds", "model"):
                if k in agy_res and k not in usage_meta:
                    usage_meta[k] = agy_res[k]
        if (
            obj.get("event") == "init"
            and isinstance(obj.get("init"), dict)
            and "model" in obj["init"]
            and "model" not in usage_meta
        ):
            usage_meta["model"] = obj["init"]["model"]

    reported_error = False
    error_reason: str | None = None

    def _is_terminal_envelope(obj: dict[str, Any]) -> bool:
        if _extract_agy_result(obj) is not None:
            return True
        t = obj.get("type")
        if t in ("result", "turn.completed", "turn.failed"):
            return True
        if t in ("tool_result", "tool_use", "user", "assistant", "item.completed", "item.started"):
            return False
        return ("stopReason" in obj) or ("is_error" in obj)

    terminal_indices = [idx for idx, obj in enumerate(objs) if _is_terminal_envelope(obj)]
    if terminal_indices:
        last_idx = terminal_indices[-1]
        last_term = objs[last_idx]
        term_type = last_term.get("type")
        if (agy_res := _extract_agy_result(last_term)) is not None:
            status = agy_res.get("status")
            if status != "SUCCESS":
                reported_error = True
                error_reason = str(agy_res.get("error") or f"status={status}")
            denied = agy_res.get("denied_actions")
            if isinstance(denied, list) and denied:
                names = [
                    str(d.get("action") or d.get("display_name") or "unknown")
                    for d in denied
                    if isinstance(d, dict)
                ] or ["unknown"]
                parse_warnings.append(
                    f"Antigravity headless mode denied tool action(s): {', '.join(names)}."
                )
                if not reported_error and not (
                    isinstance(agy_res.get("response"), str) and agy_res["response"].strip()
                ):
                    reported_error = True
                    error_reason = f"denied_actions: {', '.join(names)}"
        elif term_type == "turn.failed":
            reported_error = True
            error_reason = str(last_term.get("error") or last_term.get("message") or "turn.failed")
        elif term_type == "turn.completed":
            reported_error = False
        elif last_term.get("is_error") is True:
            reported_error = True
            error_reason = str(
                last_term.get("stopReason") or last_term.get("subtype") or "is_error=true"
            )
        elif isinstance(last_term.get("subtype"), str) and last_term["subtype"].startswith("error"):
            reported_error = True
            error_reason = last_term["subtype"]
        elif last_term.get("stopReason") in ("cancelled", "refusal", "error"):
            reported_error = True
            error_reason = f"stopReason={last_term.get('stopReason')}"
        else:
            reported_error = False

        # Catch trailing top-level error emitted after a previous terminal event
        if not reported_error:
            for trailing in reversed(objs[last_idx + 1 :]):
                if trailing.get("type") == "error":
                    reported_error = True
                    error_reason = str(trailing.get("error") or trailing.get("message") or "error")
                    break
    else:
        for obj in reversed(objs):
            if obj.get("type") == "error":
                reported_error = True
                error_reason = str(obj.get("error") or obj.get("message") or "error")
                break

    # 3. Prefer non-empty explicit last-message file (e.g. codex -o); overwrite if empty or whitespace-only
    final_message = ""
    had_nonempty_last_file = False
    if last_message_path.is_file():
        final_message = last_message_path.read_text(encoding="utf-8", errors="replace").strip()
        had_nonempty_last_file = bool(final_message)

    if not final_message and objs:
        for obj in reversed(objs):
            if (agy_res := _extract_agy_result(obj)) is not None:
                resp = agy_res.get("response")
                if isinstance(resp, str) and resp.strip():
                    final_message = resp.strip()
                    break
            if agent == "claude" and isinstance(obj.get("result"), str) and obj["result"].strip():
                final_message = obj["result"].strip()
                break
            for key in ("result", "output_text", "final_message", "response", "text"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    final_message = val.strip()
                    break
            if final_message:
                break
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "message"):
                extracted = extract_text_from_content(item.get("text") or item.get("content"))
                if extracted:
                    final_message = extracted
                    break
            if obj.get("role") == "assistant" or obj.get("type") == "assistant":
                msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                extracted = extract_text_from_content(msg_obj.get("content") or msg_obj.get("text"))
                if extracted:
                    final_message = extracted
                    break
            messages = obj.get("messages")
            if isinstance(messages, list):
                for m in reversed(messages):
                    if isinstance(m, dict) and m.get("role") == "assistant":
                        extracted = extract_text_from_content(m.get("content") or m.get("text"))
                        if extracted:
                            final_message = extracted
                            break
                if final_message:
                    break

    if not final_message:
        final_message = stdout_text.strip()

    if final_message and not had_nonempty_last_file:
        last_message_path.write_text(final_message + "\n", encoding="utf-8")

    return session_id, final_message, usage_meta, reported_error, error_reason, parse_warnings


def merge_allowed_tools(defaults: tuple[str, ...], extra_csv: str | None) -> str:
    items = list(defaults)
    if extra_csv:
        for raw in extra_csv.split(","):
            tok = raw.strip()
            if tok and tok not in items:
                items.append(tok)
    return ",".join(items)


def validate_allowed_tools(value: str | None) -> str | None:
    if value is None:
        return None
    tokens = [tok.strip() for tok in value.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("`--allowed-tools` cannot be empty/whitespace-only.")
    for tok in tokens:
        validate_cli_token("allowed_tools", tok)
    return ",".join(tokens)


def validate_numeric_limits(
    timeout: int | None = None,
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
) -> None:
    if timeout is not None and timeout <= 0:
        raise ValueError(f"`--timeout` must be positive, got {timeout}.")
    if max_turns is not None and max_turns <= 0:
        raise ValueError(f"`--max-turns` must be positive, got {max_turns}.")
    if max_budget_usd is not None and (not math.isfinite(max_budget_usd) or max_budget_usd < 0):
        raise ValueError(
            f"`--max-budget-usd` must be a finite non-negative number, got {max_budget_usd}."
        )


def build_cli_invocation(
    agent: str,
    binary: str,
    mode: str,
    effective_cwd: Path,
    wrapped_prompt_path: Path,
    wrapped_prompt_text: str,
    last_message_path: Path,
    guardrail_rules: str,
    *,
    session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
    allowed_tools: str | None = None,
) -> tuple[list[str], str | None, list[str]]:
    """
    Return (argv, stdin_payload, flag_warnings) for the requested worker CLI.
    """
    validate_cli_token("model", model)
    validate_cli_token("effort", effort)
    validate_numeric_limits(max_turns=max_turns, max_budget_usd=max_budget_usd)
    allowed_tools = validate_allowed_tools(allowed_tools)
    if session_id is not None and not is_valid_session_id(session_id):
        raise ValueError(f"Unsafe session_id refused: {session_id!r}")

    flag_warnings: list[str] = []
    if max_turns is not None and agent != "grok":
        flag_warnings.append(f"`--max-turns` is only supported by `grok`; ignored for `{agent}`.")
    if max_budget_usd is not None and agent != "claude":
        flag_warnings.append(
            f"`--max-budget-usd` is only supported by `claude`; ignored for `{agent}`."
        )
    if allowed_tools and mode == "ro":
        flag_warnings.append("`--allowed-tools` is ignored in read-only (`ro`) mode.")
    elif allowed_tools and agent == "codex":
        flag_warnings.append("`--allowed-tools` is not supported by `codex`; ignored.")

    effective_allowed = None if mode == "ro" else allowed_tools

    if agent == "grok":
        cmd = [
            binary,
            "--cwd",
            str(effective_cwd),
            "--output-format",
            "json",
            "--no-alt-screen",
            "--rules",
            guardrail_rules,
        ]
        if mode == "ro":
            cmd.extend(["--permission-mode", "plan"])
        elif mode in ("edit", "auto"):
            cmd.extend(["--always-approve", "--sandbox", "enabled"])
            for rule in GIT_MUTATION_DENY_RULES:
                cmd.extend(["--deny", rule])

        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["--reasoning-effort", effort])
        if max_turns is not None:
            cmd.extend(["--max-turns", str(max_turns)])
        if effective_allowed:
            for rule in [r.strip() for r in effective_allowed.split(",") if r.strip()]:
                cmd.extend(["--allow", rule])

        if session_id:
            cmd.extend(["-r", session_id])
        cmd.extend(["--prompt-file", str(wrapped_prompt_path)])
        return cmd, None, flag_warnings

    if agent == "codex":
        sandbox_val = "read-only" if mode == "ro" else "workspace-write"
        if session_id:
            cmd = [
                binary,
                "exec",
                "resume",
                "--json",
                "-o",
                str(last_message_path),
                "--skip-git-repo-check",
            ]
            cmd.extend(["-c", f"sandbox_mode={json.dumps(sandbox_val)}"])
            if mode in ("edit", "auto"):
                cmd.extend(["-c", 'approval_policy="never"'])
            if model:
                cmd.extend(["-m", model])
            if effort:
                cmd.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
            cmd.extend(["--", session_id, "-"])
            return cmd, wrapped_prompt_text, flag_warnings

        cmd = [
            binary,
            "exec",
            "-C",
            str(effective_cwd),
            "--json",
            "-o",
            str(last_message_path),
            "--skip-git-repo-check",
        ]
        if mode == "ro":
            cmd.extend(["-s", "read-only"])
        elif mode in ("edit", "auto"):
            cmd.append("--approve-for-me")
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
        cmd.append("-")
        return cmd, wrapped_prompt_text, flag_warnings

    if agent == "claude":
        cmd = [
            binary,
            "-p",
            "--output-format",
            "json",
            "--permission-prompts",
            "none",
            "--append-system-prompt",
            guardrail_rules,
        ]
        if mode == "ro":
            cmd.extend(["--permission-mode", "plan"])
        elif mode == "edit":
            cmd.extend(["--permission-mode", "acceptEdits"])
            merged_tools = merge_allowed_tools(CLAUDE_DEFAULT_EDIT_TOOLS, effective_allowed)
            cmd.extend(["--allowedTools", merged_tools])
            cmd.extend(["--disallowedTools", ",".join(GIT_MUTATION_DENY_RULES)])
        elif mode == "auto":
            cmd.extend(["--permission-mode", "auto"])
            cmd.extend(["--disallowedTools", ",".join(GIT_MUTATION_DENY_RULES)])
            if effective_allowed:
                cmd.extend(["--allowedTools", effective_allowed])

        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if max_budget_usd is not None:
            cmd.extend(["--max-budget-usd", str(max_budget_usd)])
        if session_id:
            # Ensure updated --append-system-prompt takes effect if --mode changed across turns.
            cmd.extend(["--system-prompt-snapshot", "off", f"--resume={session_id}"])
        return cmd, wrapped_prompt_text, flag_warnings

    if agent == "agy":
        extra_allowed = (
            [tok.strip() for tok in effective_allowed.split(",") if tok.strip()]
            if effective_allowed
            else []
        )
        if mode == "ro":
            # Avoid `--mode plan` which forces implementation_plan.md and stalls for approval.
            permissions: dict[str, Any] = {"deny": ["write_file(*)", "command(*)"]}
        elif mode == "edit":
            permissions = {
                "allow": [f"write_file({effective_cwd.resolve()})", *extra_allowed],
                "deny": list(AGY_GIT_MUTATION_DENY_RULES) if extra_allowed else ["command(*)"],
            }
        else:
            permissions = {
                "allow": [f"write_file({effective_cwd.resolve()})", "command(*)", *extra_allowed],
                "deny": list(AGY_GIT_MUTATION_DENY_RULES),
            }
        settings_json = json.dumps(
            {"permissions": permissions}, ensure_ascii=False, separators=(",", ":")
        )
        effective_model = model or AGY_DEFAULT_CLI_MODEL
        cmd = [
            binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--sandbox",
            "--model",
            effective_model,
            "--settings",
            settings_json,
        ]
        if mode == "edit":
            cmd.extend(["--mode", "accept-edits"])
        elif mode == "auto":
            cmd.extend(["--mode", "auto"])
        if effort:
            cmd.extend(["--effort", effort])
        if session_id:
            cmd.extend(["--conversation", session_id])
        stdin_payload = (
            json.dumps(
                {"event": "user", "message": {"content": wrapped_prompt_text}},
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
        return cmd, stdin_payload, flag_warnings

    raise ValueError(f"Unsupported agent: {agent}")


def build_child_path(current_path: str) -> str:
    """Safely append common bin directories using os.pathsep without empty leading segments."""
    existing = [seg for seg in current_path.split(os.pathsep) if seg]
    extras = [str(Path.home() / ".local" / "bin")]
    if os.name != "nt":
        extras.extend(["/opt/homebrew/bin", "/usr/local/bin"])
    seen = set(existing)
    for item in extras:
        if item not in seen:
            existing.append(item)
            seen.add(item)
    return os.pathsep.join(existing)


def copy_allowed_env(allowed_names: frozenset[str] | set[str]) -> dict[str, str]:
    if os.name == "nt":
        allowed_names = {name.upper() for name in allowed_names}
    return {name: value for name, value in os.environ.items() if name in allowed_names}


def build_worker_env(cfg: dict[str, Any], agent: str, task_id: str, depth: int) -> dict[str, str]:
    extra_names = set(cfg["agent_defaults"][agent]["env_allowlist"])
    env = copy_allowed_env(BASE_WORKER_ENV | AGENT_WORKER_ENV[agent] | extra_names)
    env[ENV_DEPTH] = str(depth + 1)
    env[ENV_PARENT_TASK] = task_id
    env[ENV_ACTIVE] = "1"
    env["PATH"] = build_child_path(env.get("PATH", ""))
    return env


def discover_acp(adapter: str) -> dict[str, Any]:
    """Inspect a local adapter without executing it or installing dependencies."""
    if adapter not in ACP_PROVIDER_HOME:
        return {
            "status": "disabled_by_policy",
            "hint": "ACP supports Grok, Claude, and Antigravity (agy) only.",
        }
    if sys.platform != "darwin" or not os.access(acp_client.SANDBOX_EXEC, os.X_OK):
        return {"status": "sandbox_unavailable", "hint": "ACP requires macOS sandbox-exec."}
    if adapter in ("grok", "agy"):
        return discover_binary(adapter)
    path = shutil.which("claude-agent-acp", path=build_child_path(os.environ.get("PATH", "")))
    if not path:
        return {
            "status": "not_found",
            "hint": "Install claude-agent-acp separately and put it on PATH.",
        }
    return {"status": "available", "path": str(Path(path).resolve())}


def prepare_acp_launch(
    *,
    binary: str,
    agent: str,
    run_dir: Path,
    workspace: Path,
    env: dict[str, str],
    resume: bool,
) -> tuple[list[str], dict[str, str]]:
    state, scratch = run_dir / "acp-home", run_dir / "acp-tmp"
    if resume and (not state.is_dir() or not scratch.is_dir()):
        raise ValueError("ACP task state is missing; refusing to recreate it during resume.")
    state, scratch = ensure_private_dir(state), ensure_private_dir(scratch)
    # Never make the user's actual provider config or the entire task record writable.
    # Do not seed this HOME with credential files or settings from the real HOME.
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        env[name] = str(state)
    for name in ("TMPDIR", "TMP", "TEMP", "XDG_RUNTIME_DIR"):
        env[name] = str(scratch)
    provider_home_var = ACP_PROVIDER_HOME.get(agent)
    if provider_home_var:
        env[provider_home_var] = str(state)
    if agent == "grok":
        argv = [binary, "agent", "--no-leader", "stdio"]
    elif agent == "agy":
        argv = [binary, "acp", "--disable-telemetry"]
    else:
        argv = [binary]
    return acp_client.readonly_command(argv, state, scratch, workspace), env


def acp_option_error(args: argparse.Namespace, *effective_options: Any) -> str | None:
    if any(
        value is not None
        for value in (
            args.model,
            args.effort,
            args.max_turns,
            args.max_budget_usd,
            args.allowed_tools,
            *effective_options,
        )
    ):
        return (
            "ACP does not apply CLI model, effort, turn, budget, or tool overrides. "
            "Clear those options or use CLI."
        )
    return None


@contextlib.contextmanager
def grok_acp_login_link(env: dict[str, str], auth_mode: str) -> Iterator[None]:
    """Optionally lend only Grok's native login, without reading or copying it in relay."""
    if auth_mode != "local-login":
        yield
        return
    conflicts = sorted(
        name
        for name, value in env.items()
        if value.strip() and name.upper() in GROK_ACP_LOCAL_LOGIN_CONFLICTS
    )
    if conflicts:
        raise ValueError(
            "Grok ACP local-login cannot use inherited proxy, endpoint or auth overrides: "
            + ", ".join(conflicts)
            + ". Clear them for this run or switch to ACP auth mode env."
        )
    source = Path.home() / ".grok/auth.json"
    try:
        st = source.lstat()
    except OSError:
        raise ValueError("Grok local login is missing; sign in or use ACP auth mode env.") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Grok local login must be a private, user-owned regular file.")
    source = source.resolve(strict=True)
    provider_state = Path(env["GROK_HOME"])
    if _path_within(source, provider_state) or _path_within(source, Path(env["TMPDIR"])):
        raise ValueError("Grok local login must be outside the writable ACP state directories.")
    link = provider_state / "auth.json"
    context = "Grok local login could not be linked; check the isolated ACP task state."
    try:
        link.symlink_to(source)
    except OSError:
        raise ValueError(context) from None
    try:
        # Avoid eagerly refreshing the original login when only borrowing it for one turn.
        env["GROK_AUTH_EARLY_INVALIDATION_SECS"] = "0"
        yield
    finally:
        link.unlink(missing_ok=True)


def _decode_partial(val: Any) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, str):
        return val
    return ""


def execute_subprocess(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    stdin_payload: str | None,
    timeout_s: int,
) -> tuple[int, str, str, bool, float]:
    """Execute worker CLI in its own process group with bounded timeout and signal cleanup."""
    t0 = time.monotonic()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE if stdin_payload is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)

    prev_sigterm = None
    if os.name != "nt" and hasattr(signal, "SIGTERM"):

        def _handle_sigterm(signum: int, frame: Any) -> None:
            raise SystemExit(128 + signum)

        try:
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        except ValueError:
            prev_sigterm = None

    timed_out = False
    stdout = ""
    stderr = ""
    rc = -1
    try:
        try:
            stdout, stderr = proc.communicate(input=stdin_payload, timeout=timeout_s)
            rc = proc.returncode if proc.returncode is not None else -1
        except subprocess.TimeoutExpired as exc1:
            timed_out = True
            _terminate_proc_tree(proc)
            try:
                stdout, stderr = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired as exc2:
                _kill_proc_tree(proc)
                try:
                    # Bounded wait so pipe-inheriting detached grandchildren cannot hang relay.py forever
                    stdout, stderr = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired as exc3:
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                    partial_out = (
                        _decode_partial(exc3.stdout)
                        or _decode_partial(exc2.stdout)
                        or _decode_partial(exc1.stdout)
                    )
                    partial_err = (
                        _decode_partial(exc3.stderr)
                        or _decode_partial(exc2.stderr)
                        or _decode_partial(exc1.stderr)
                    )
                    stdout = partial_out
                    stderr = (
                        partial_err
                        + "\n[mk-agent-delegate] Timed out; closed worker pipes after SIGKILL."
                    ).strip()
            rc = -1
    except BaseException:
        _terminate_proc_tree(proc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass

    duration_s = round(time.monotonic() - t0, 2)
    return rc, stdout or "", stderr or "", timed_out, duration_s


def execute_worker_turn(
    *,
    agent: str,
    transport: str,
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    stdin_payload: str | None,
    prompt: str,
    session_id: str | None,
    acp_auth: str,
    timeout_s: int,
    last_message_path: Path,
    stdout_log_path: Path,
    stderr_log_path: Path,
) -> tuple[tuple[int, str, str, bool, float], tuple[Any, ...], Path | None]:
    events_path = None
    if transport == "acp":
        try:
            with grok_acp_login_link(env, acp_auth if agent == "grok" else "env"):
                outcome = acp_client.run_readonly_turn(
                    cmd=cmd,
                    cwd=cwd,
                    env=env,
                    prompt=prompt,
                    agent=agent,
                    session_id=session_id,
                    timeout_s=timeout_s,
                )
        except (OSError, ValueError) as exc:
            outcome = {
                "exit_code": -1,
                "message": "",
                "stderr": "",
                "timed_out": False,
                "duration_s": 0.0,
                "session_id": session_id,
                "events": [],
                "audit_counts": {},
                "events_dropped": 0,
                "error": (
                    str(exc)
                    if isinstance(exc, ValueError)
                    else "Failed to start the ACP adapter under sandbox-exec or clean its login link."
                ),
            }
        message = outcome["message"]
        if message:
            write_text_atomic(last_message_path, message)
        events_path = last_message_path.with_name(
            last_message_path.name.removesuffix(".last.txt") + ".acp.jsonl"
        )
        write_text_atomic(events_path, "".join(json.dumps(e) + "\n" for e in outcome["events"]))
        stderr = outcome["stderr"]
        error = outcome["error"]
        if error:
            stderr = f"{stderr.rstrip()}\n{error}" if stderr else error
        execution = (
            outcome["exit_code"],
            "",
            stderr,
            outcome["timed_out"],
            outcome["duration_s"],
        )
        warnings = []
        if outcome["audit_counts"].get("permission_denied"):
            warnings.append("ACP denied one or more adapter permission requests.")
        if outcome["audit_counts"].get("client_method_refused"):
            warnings.append("ACP refused one or more unsupported client callbacks.")
        if outcome["events_dropped"]:
            warnings.append(
                f"ACP event log truncated ({outcome['events_dropped']} events omitted)."
            )
        parsed = (outcome["session_id"], message, None, bool(error), error, warnings)
    else:
        try:
            execution = execute_subprocess(
                cmd=cmd,
                cwd=cwd,
                env=env,
                stdin_payload=stdin_payload,
                timeout_s=timeout_s,
            )
        except OSError as exc:
            execution = (-1, "", f"Failed to execute worker CLI: {exc}", False, 0.0)
        parsed = parse_worker_output(agent, execution[1], last_message_path)
    write_text_atomic(stdout_log_path, execution[1])
    write_text_atomic(stderr_log_path, execution[2])
    return execution, parsed, events_path


def truncate_summary(text: str, full_output_path: Path) -> str:
    clean = text.strip()
    if len(clean) <= MAX_SUMMARY_CHARS:
        return clean
    return (
        clean[:MAX_SUMMARY_CHARS].rstrip()
        + f"\n\n... [truncated {len(clean) - MAX_SUMMARY_CHARS} chars; full output at {full_output_path}]"
    )


def generate_task_id(agent: str) -> str:
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    suffix = secrets.token_hex(4)
    return f"{stamp}-{agent}-{suffix}"


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def write_text_atomic(path: Path, payload: str, mode: int = 0o600) -> None:
    """Atomically write UTF-8 text with private permissions so concurrent readers never observe partial files."""
    if path.is_symlink() or path.parent.is_symlink():
        raise PermissionError(f"Refusing to write via symlinked config path/directory: {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
        if os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_json_atomic(path: Path, data: Any) -> None:
    """Atomically write JSON with allow_nan=False so concurrent readers never observe partial files."""
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    write_text_atomic(path, payload, mode=0o600)


def _rmtree_safe(target: Path) -> None:
    """Remove a directory tree even when workers created read-only (0500/0400) subdirs or files."""

    def _fix_perm_and_retry(func: Any, p_str: str, _exc: Any) -> None:
        p = Path(p_str)
        try:
            parent = p.parent
            if not parent.is_symlink() and parent.exists():
                os.chmod(parent, os.stat(parent).st_mode | 0o700)
            if not p.is_symlink() and p.exists():
                mode_add = 0o700 if p.is_dir() else 0o600
                os.chmod(p, os.lstat(p).st_mode | mode_add)
            func(p_str)
        except OSError:
            pass

    if not target.exists() and not target.is_symlink():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_fix_perm_and_retry)
    else:  # pragma: no cover
        shutil.rmtree(target, onerror=_fix_perm_and_retry)


@contextlib.contextmanager
def task_lock(run_dir: Path) -> Iterator[None]:
    """Acquire a non-blocking per-task lock file on POSIX to prevent concurrent resume races."""
    if fcntl is None:
        yield
        return
    lock_path = run_dir / ".lock"
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"Task directory `{run_dir.name}` is currently locked by another process."
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def make_default_config() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "enabled_agents": list(SUPPORTED_AGENTS),
        "priority": {
            "default": list(SUPPORTED_AGENTS),
            "ro": None,
        },
        "default_transport": "cli",
        "agent_defaults": {
            "grok": {
                "transport": None,
                "ro_transport": None,
                "acp_auth": "env",
                "model": None,
                "effort": None,
                "max_turns": None,
                "env_allowlist": [],
            },
            "claude": {
                "transport": None,
                "ro_transport": None,
                "model": None,
                "effort": None,
                "max_budget_usd": None,
                "env_allowlist": [],
            },
            "codex": {
                "transport": None,
                "ro_transport": None,
                "model": None,
                "effort": None,
                "env_allowlist": [],
            },
            "agy": {
                "transport": None,
                "ro_transport": None,
                "model": None,
                "effort": None,
                "env_allowlist": [],
            },
        },
    }


def strip_jsonc(text: str) -> str:
    """Strip JSONC line/block comments and trailing commas in a string-aware manner."""
    text = text.removeprefix("\ufeff")
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue

        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            closed = False
            saw_newline = False
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if text[i] == "\n":
                    out.append("\n")
                    saw_newline = True
                i += 1
            if not closed:
                raise ValueError("Unterminated block comment in JSONC.")
            if not saw_newline:
                # Preserve token separation so `1/*c*/2` or `tru/*c*/e` cannot splice together
                out.append(" ")
        else:
            out.append(ch)
            i += 1

    no_comments = "".join(out)
    final_chars: list[str] = []
    i = 0
    m = len(no_comments)
    in_str = False
    last_non_ws = ""
    while i < m:
        ch = no_comments[i]
        if in_str:
            final_chars.append(ch)
            if ch == "\\" and i + 1 < m:
                final_chars.append(no_comments[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
                last_non_ws = '"'
            i += 1
            continue

        if ch == '"':
            in_str = True
            final_chars.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < m and no_comments[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j < m and no_comments[j] in ("}", "]") and last_non_ws not in ("", "[", "{", ","):
                i += 1
                continue
            final_chars.append(ch)
            last_non_ws = ","
            i += 1
        else:
            final_chars.append(ch)
            if ch not in (" ", "\t", "\r", "\n"):
                last_non_ws = ch
            i += 1

    return "".join(final_chars)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def parse_jsonc(text: str) -> dict[str, Any]:
    cleaned = strip_jsonc(text)
    data = json.loads(cleaned, parse_constant=_reject_json_constant)
    if not isinstance(data, dict):
        raise TypeError("Configuration root must be a JSON object.")
    return data


def _validate_agent_list(raw_val: Any, field_name: str) -> list[str]:
    if not isinstance(raw_val, list):
        raise TypeError(
            f"`{field_name}` must be a list of agent names ({', '.join(SUPPORTED_AGENTS)})."
        )
    result: list[str] = []
    for item in raw_val:
        if not isinstance(item, str) or item not in SUPPORTED_AGENTS:
            raise ValueError(
                f"Unsupported agent in `{field_name}`: {item!r}. Supported: {', '.join(SUPPORTED_AGENTS)}."
            )
        if item not in result:
            result.append(item)
    return result


def normalize_and_validate_config(raw: dict[str, Any]) -> dict[str, Any]:
    unknown = set(raw.keys()) - CONFIG_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Unknown configuration key(s): {', '.join(sorted(unknown))}.")

    cfg = make_default_config()

    if "schema_version" in raw and raw["schema_version"] is not None:
        if not isinstance(raw["schema_version"], str) or not raw["schema_version"].strip():
            raise ValueError("`schema_version` must be a non-empty string.")
        cfg["schema_version"] = raw["schema_version"].strip()

    if "$schema" in raw and raw["$schema"] is not None:
        if not isinstance(raw["$schema"], str) or not raw["$schema"].strip():
            raise ValueError("`$schema` must be a non-empty string or null.")
        cfg["$schema"] = raw["$schema"].strip()

    if "enabled_agents" in raw:
        cfg["enabled_agents"] = _validate_agent_list(raw["enabled_agents"], "enabled_agents")

    if "priority" in raw:
        prio = raw["priority"]
        if not isinstance(prio, dict):
            raise ValueError("`priority` must be an object with `default` (and optional `ro`).")
        unknown_prio = set(prio.keys()) - {"default", "ro"}
        if unknown_prio:
            raise ValueError(f"Unknown key(s) in `priority`: {', '.join(sorted(unknown_prio))}.")
        if "default" in prio and prio["default"] is not None:
            cfg["priority"]["default"] = _validate_agent_list(prio["default"], "priority.default")
        if "ro" in prio:
            if prio["ro"] is None:
                cfg["priority"]["ro"] = None
            else:
                cfg["priority"]["ro"] = _validate_agent_list(prio["ro"], "priority.ro")

    if "default_transport" in raw and raw["default_transport"] is not None:
        dt_val = raw["default_transport"]
        if not isinstance(dt_val, str) or dt_val not in SUPPORTED_TRANSPORTS:
            raise ValueError(
                f"`default_transport` must be one of {SUPPORTED_TRANSPORTS}, got {dt_val!r}."
            )
        cfg["default_transport"] = dt_val

    if "agent_defaults" in raw and raw["agent_defaults"] is not None:
        ad_raw = raw["agent_defaults"]
        if not isinstance(ad_raw, dict):
            raise ValueError("`agent_defaults` must be an object keyed by agent name.")
        for ag, ag_val in ad_raw.items():
            if ag not in SUPPORTED_AGENTS:
                raise ValueError(f"Unknown agent in `agent_defaults`: {ag!r}.")
            if ag_val is None:
                continue
            if not isinstance(ag_val, dict):
                raise TypeError(f"`agent_defaults.{ag}` must be an object.")
            allowed_keys = AGENT_DEFAULT_ALLOWED_KEYS[ag]
            unknown_ag = set(ag_val.keys()) - set(allowed_keys)
            if unknown_ag:
                raise ValueError(
                    f"Unsupported key(s) in `agent_defaults.{ag}`: {', '.join(sorted(unknown_ag))}."
                )
            for k in allowed_keys:
                if k not in ag_val or ag_val[k] is None:
                    continue
                v = ag_val[k]
                if k in ("transport", "ro_transport"):
                    if not isinstance(v, str) or v not in SUPPORTED_TRANSPORTS:
                        raise ValueError(
                            f"`agent_defaults.{ag}.{k}` must be one of {SUPPORTED_TRANSPORTS}."
                        )
                    if k == "ro_transport" and v == "acp" and ag not in NATIVE_ACP_AGENTS:
                        raise ValueError(
                            f"`--ro-transport acp` requires native ACP; unavailable for {ag}."
                        )
                    cfg["agent_defaults"][ag][k] = v
                elif k == "acp_auth":
                    if not isinstance(v, str) or v not in ACP_AUTH_MODES:
                        raise ValueError(
                            "`agent_defaults.grok.acp_auth` must be env or local-login."
                        )
                    cfg["agent_defaults"][ag][k] = v
                elif k == "env_allowlist":
                    if not isinstance(v, list) or any(
                        not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name) for name in v
                    ):
                        raise ValueError(
                            f"`agent_defaults.{ag}.env_allowlist` must contain only environment variable names."
                        )
                    cfg["agent_defaults"][ag][k] = list(dict.fromkeys(v))
                elif k in ("model", "effort"):
                    if not isinstance(v, str):
                        raise ValueError(f"`agent_defaults.{ag}.{k}` must be a string or null.")
                    cfg["agent_defaults"][ag][k] = validate_cli_token(f"agent_defaults.{ag}.{k}", v)
                elif k == "max_turns":
                    if isinstance(v, bool) or not isinstance(v, int):
                        raise ValueError(
                            f"`agent_defaults.{ag}.max_turns` must be a positive integer or null."
                        )
                    validate_numeric_limits(max_turns=v)
                    cfg["agent_defaults"][ag][k] = v
                elif k == "max_budget_usd":
                    if isinstance(v, bool) or not isinstance(v, (int, float)):
                        raise ValueError(
                            f"`agent_defaults.{ag}.max_budget_usd` must be a finite number >= 0 or null."
                        )
                    validate_numeric_limits(max_budget_usd=float(v))
                    cfg["agent_defaults"][ag][k] = float(v)

    return cfg


def render_config_jsonc(cfg: dict[str, Any]) -> str:
    """Render normalized user config as readable JSONC with concise Chinese comments."""
    norm = normalize_and_validate_config(cfg)
    ad = norm["agent_defaults"]
    jd = lambda v: json.dumps(v, ensure_ascii=False, allow_nan=False)

    # Don't make a CLI-only configuration unreadable by earlier releases
    # merely because this version saved or reformatted it.
    def ro_transport_lines(agent: str) -> list[str]:
        value = ad[agent]["ro_transport"]
        return [f'      "ro_transport": {jd(value)}, // 仅 ro'] if value is not None else []

    schema_lines = [f'  "$schema": {jd(norm["$schema"])},', ""] if "$schema" in norm else []
    lines = [
        "{",
        *schema_lines,
        "  // 配置格式版本（自动维护）",
        f'  "schema_version": {jd(norm["schema_version"])},',
        "",
        "  // 允许调用的 Agent 白名单（未列入的 Agent 将被跳过，显式调用时默认拦截）",
        '  // 可选值："grok"、"claude"、"codex"、"agy"',
        f'  "enabled_agents": {jd(norm["enabled_agents"])},',
        "",
        "  // 调用优先级（从高到低）；使用 `--agent auto`（或省略 `--agent`）时按此顺序选取首个可用 Agent",
        '  "priority": {',
        "    // 默认优先级（edit / auto 模式及未单独配置时的兜底顺序）",
        f'    "default": {jd(norm["priority"]["default"])},',
        "    // 只读调研 / Code Review（--mode ro）专用优先级；设为 null 则沿用 default",
        f'    "ro": {jd(norm["priority"]["ro"])}',
        "  },",
        "",
        '  // 全局默认用 "cli"；ACP 可逐次启用，或为支持原生 ACP 的 Agent 单独设置只读传输',
        f'  "default_transport": {jd(norm["default_transport"])},',
        "",
        "  // 各 Agent 专属默认参数（优先级：CLI 显式参数 > 此处用户配置 > 各工具本机默认）",
        "  // env_allowlist 只填额外透传的变量名，不填值；仅从启动 relay 的进程环境读取",
        '  "agent_defaults": {',
        '    "grok": {',
        f'      "transport": {jd(ad["grok"]["transport"])}, // "cli"，null 表示沿用 default_transport',
        *ro_transport_lines("grok"),
        *(
            [f'      "acp_auth": {jd(ad["grok"]["acp_auth"])},']
            if ad["grok"]["acp_auth"] != "env"
            else []
        ),
        f'      "model": {jd(ad["grok"]["model"])},     // null 表示沿用 grok 本机默认模型',
        f'      "effort": {jd(ad["grok"]["effort"])},',
        f'      "max_turns": {jd(ad["grok"]["max_turns"])},',
        f'      "env_allowlist": {jd(ad["grok"]["env_allowlist"])}',
        "    },",
        '    "claude": {',
        f'      "transport": {jd(ad["claude"]["transport"])},',
        *ro_transport_lines("claude"),
        f'      "model": {jd(ad["claude"]["model"])},     // null 表示沿用 claude 本机默认模型',
        f'      "effort": {jd(ad["claude"]["effort"])},',
        f'      "max_budget_usd": {jd(ad["claude"]["max_budget_usd"])},',
        f'      "env_allowlist": {jd(ad["claude"]["env_allowlist"])}',
        "    },",
        '    "codex": {',
        f'      "transport": {jd(ad["codex"]["transport"])},',
        *ro_transport_lines("codex"),
        f'      "model": {jd(ad["codex"]["model"])},     // null 表示沿用 codex 本机默认模型',
        f'      "effort": {jd(ad["codex"]["effort"])},',
        f'      "env_allowlist": {jd(ad["codex"]["env_allowlist"])}',
        "    },",
        '    "agy": {',
        f'      "transport": {jd(ad["agy"]["transport"])},',
        *ro_transport_lines("agy"),
        f'      "model": {jd(ad["agy"]["model"])},     // null 表示 CLI 默认 {AGY_DEFAULT_CLI_MODEL}',
        f'      "effort": {jd(ad["agy"]["effort"])},',
        f'      "env_allowlist": {jd(ad["agy"]["env_allowlist"])}',
        "    }",
        "  }",
        "}",
        "",
    ]
    return "\n".join(lines)


def get_config_dir() -> Path:
    if os.name == "nt":
        app_data = os.environ.get("APPDATA", "").strip()
        base = Path(app_data) if app_data else (Path.home().resolve() / "AppData" / "Roaming")
        return base / SKILL_NAME
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_cfg:
        return Path(xdg_cfg).expanduser() / SKILL_NAME
    return Path.home().resolve() / ".config" / SKILL_NAME


def get_config_path() -> Path:
    override = os.environ.get(ENV_CONFIG_PATH, "").strip()
    if override:
        return Path(override).expanduser()
    cfg_dir = get_config_dir()
    jsonc_path = cfg_dir / "config.jsonc"
    legacy_json_path = cfg_dir / "config.json"
    if jsonc_path.exists() or jsonc_path.is_symlink():
        return jsonc_path
    if legacy_json_path.exists() or legacy_json_path.is_symlink():
        return legacy_json_path
    return jsonc_path


def load_user_config() -> dict[str, Any]:
    cfg_path = get_config_path()
    default_cfg = make_default_config()
    if cfg_path.parent.is_symlink() or cfg_path.is_symlink():
        return {
            "exists": True,
            "path": str(cfg_path),
            "source": "error",
            "config": default_cfg,
            "error": f"Refusing to read symlinked config file/directory: {cfg_path}",
        }
    if not os.environ.get(ENV_CONFIG_PATH, "").strip():
        xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_cfg and Path(xdg_cfg).expanduser().is_symlink():
            return {
                "exists": True,
                "path": str(cfg_path),
                "source": "error",
                "config": default_cfg,
                "error": f"Refusing to read symlinked XDG_CONFIG_HOME: {xdg_cfg}",
            }
    if not cfg_path.exists():
        return {
            "exists": False,
            "path": str(cfg_path),
            "source": "default",
            "config": default_cfg,
            "error": None,
        }
    if not cfg_path.is_file():
        return {
            "exists": True,
            "path": str(cfg_path),
            "source": "error",
            "config": default_cfg,
            "error": f"Config path is not a regular file: {cfg_path}",
        }
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        raw_obj = parse_jsonc(raw_text)
        cfg = normalize_and_validate_config(raw_obj)
        return {
            "exists": True,
            "path": str(cfg_path),
            "source": "file",
            "config": cfg,
            "error": None,
        }
    except (OSError, ValueError, TypeError) as exc:
        return {
            "exists": True,
            "path": str(cfg_path),
            "source": "error",
            "config": default_cfg,
            "error": f"Invalid config at `{cfg_path}`: {exc}",
        }


def get_effective_priority(cfg: dict[str, Any], mode: str) -> list[str]:
    enabled = [ag for ag in cfg.get("enabled_agents", []) if ag in SUPPORTED_AGENTS]
    enabled_set = set(enabled)
    prio = cfg.get("priority") or {}
    ro_list = prio.get("ro") if mode == "ro" else None
    default_list = prio.get("default", [])
    ordered: list[str] = []
    if isinstance(ro_list, list):
        for ag in ro_list:
            if ag in enabled_set and ag not in ordered:
                ordered.append(ag)
    if isinstance(default_list, list):
        for ag in default_list:
            if ag in enabled_set and ag not in ordered:
                ordered.append(ag)
    for ag in enabled:
        if ag not in ordered:
            ordered.append(ag)
    return ordered


def resolve_agent_transport(
    cfg: dict[str, Any], agent: str, cli_transport: str | None, mode: str
) -> str:
    if cli_transport is not None:
        return cli_transport
    ag_def = (cfg.get("agent_defaults") or {}).get(agent) or {}
    if mode == "ro" and ag_def.get("ro_transport") in SUPPORTED_TRANSPORTS:
        return ag_def["ro_transport"]
    if ag_def.get("transport") in SUPPORTED_TRANSPORTS:
        return ag_def["transport"]
    if cfg.get("default_transport") in SUPPORTED_TRANSPORTS:
        return cfg["default_transport"]
    return "cli"


def acp_opted_in(cfg: dict[str, Any], agent: str, cli_transport: str | None, mode: str) -> bool:
    return cli_transport == "acp" or (
        mode == "ro" and cfg["agent_defaults"][agent]["ro_transport"] == "acp"
    )


def effective_transports(cfg: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {
        group: {
            agent: resolve_agent_transport(cfg, agent, None, mode)
            for agent in get_effective_priority(cfg, mode)
        }
        for group, mode in (("default", "edit"), ("ro", "ro"))
    }


def resolve_agent_params(
    cfg: dict[str, Any], agent: str, args: argparse.Namespace
) -> tuple[str | None, str | None, int | None, float | None]:
    ag_def = (cfg.get("agent_defaults") or {}).get(agent) or {}
    eff_model = args.model if args.model is not None else ag_def.get("model")
    eff_effort = args.effort if args.effort is not None else ag_def.get("effort")
    eff_max_turns = args.max_turns if args.max_turns is not None else ag_def.get("max_turns")
    eff_max_budget = (
        args.max_budget_usd if args.max_budget_usd is not None else ag_def.get("max_budget_usd")
    )
    return eff_model, eff_effort, eff_max_turns, eff_max_budget


def _parse_agent_csv_arg(raw_csv: str, flag_name: str, *, allow_empty: bool = False) -> list[str]:
    stripped = raw_csv.strip()
    if not stripped or stripped.lower() == "none":
        if allow_empty:
            return []
        raise ValueError(f"`{flag_name}` cannot be empty.")
    items = [tok.strip() for tok in stripped.split(",") if tok.strip()]
    return _validate_agent_list(items, flag_name)


def cmd_config(args: argparse.Namespace) -> int:
    action = args.config_action
    cfg_state = load_user_config()

    if action == "show":
        cfg = cfg_state["config"]
        print_json(
            {
                "exists": cfg_state["exists"],
                "path": cfg_state["path"],
                "source": cfg_state["source"],
                "error": cfg_state["error"],
                "config": cfg,
                "effective_order": {
                    "default": get_effective_priority(cfg, "edit"),
                    "ro": get_effective_priority(cfg, "ro"),
                },
                "effective_transport": effective_transports(cfg),
            }
        )
        return 0 if not cfg_state["error"] else 1

    if action == "reset":
        override = os.environ.get(ENV_CONFIG_PATH, "").strip()
        if override:
            targets = [Path(override).expanduser()]
        else:
            cfg_dir = get_config_dir()
            if cfg_dir.is_symlink():
                print_json(
                    {
                        "status": "error",
                        "error": f"Refusing to access symlinked config directory: {cfg_dir}",
                    }
                )
                return 2
            targets = [cfg_dir / "config.jsonc", cfg_dir / "config.json"]

        for p in targets:
            if p.parent.is_symlink() or p.is_symlink():
                print_json(
                    {
                        "status": "error",
                        "error": f"Refusing to unlink symlinked config path/directory: {p}",
                    }
                )
                return 2
            if p.exists() and not p.is_file():
                print_json(
                    {"status": "error", "error": f"Refusing to remove non-regular config path: {p}"}
                )
                return 2

        removed_paths: list[str] = []
        try:
            for p in targets:
                if p.exists():
                    p.unlink()
                    removed_paths.append(str(p))
        except OSError as exc:
            print_json({"status": "error", "error": f"Failed to remove config file: {exc}"})
            return 2

        print_json(
            {
                "status": "ok",
                "removed": bool(removed_paths),
                "removed_paths": removed_paths,
                "path": str(targets[0]),
            }
        )
        return 0

    if action == "set":
        if cfg_state["error"] and not args.use_defaults:
            print_json({"status": "error", "error": cfg_state["error"]})
            return 2
        cfg = (
            make_default_config()
            if args.use_defaults
            else json.loads(json.dumps(cfg_state["config"]))
        )
        had_mutations = bool(args.use_defaults)

        try:
            if args.enabled is not None:
                had_mutations = True
                enabled_list = _parse_agent_csv_arg(args.enabled, "--enabled", allow_empty=True)
                cfg["enabled_agents"] = enabled_list
                if args.priority is None:
                    # Keep configured order for enabled items when resetting whitelist
                    cur_prio = [a for a in cfg["priority"]["default"] if a in enabled_list]
                    for a in enabled_list:
                        if a not in cur_prio:
                            cur_prio.append(a)
                    cfg["priority"]["default"] = cur_prio
                if args.ro_priority is None and isinstance(cfg["priority"].get("ro"), list):
                    cleaned_ro = [a for a in cfg["priority"]["ro"] if a in enabled_list]
                    cfg["priority"]["ro"] = cleaned_ro or None

            if args.enable is not None:
                had_mutations = True
                to_enable = _parse_agent_csv_arg(args.enable, "--enable")
                for ag in to_enable:
                    if ag not in cfg["enabled_agents"]:
                        cfg["enabled_agents"].append(ag)
                    if ag not in cfg["priority"]["default"]:
                        cfg["priority"]["default"].append(ag)

            if args.disable is not None:
                had_mutations = True
                to_disable = set(_parse_agent_csv_arg(args.disable, "--disable"))
                cfg["enabled_agents"] = [a for a in cfg["enabled_agents"] if a not in to_disable]
                cfg["priority"]["default"] = [
                    a for a in cfg["priority"]["default"] if a not in to_disable
                ]
                if isinstance(cfg["priority"].get("ro"), list):
                    cleaned_ro = [a for a in cfg["priority"]["ro"] if a not in to_disable]
                    cfg["priority"]["ro"] = cleaned_ro or None

            enabled_set = set(cfg["enabled_agents"])
            if args.priority is not None:
                had_mutations = True
                prio_list = _parse_agent_csv_arg(args.priority, "--priority", allow_empty=True)
                disabled_in_prio = [a for a in prio_list if a not in enabled_set]
                if disabled_in_prio:
                    raise ValueError(
                        f"`--priority` contains disabled agent(s): {', '.join(disabled_in_prio)}. "
                        f"Enable them or omit them from priority."
                    )
                cfg["priority"]["default"] = prio_list

            if args.ro_priority is not None:
                had_mutations = True
                raw_ro = args.ro_priority.strip()
                if raw_ro.lower() in ("none", "null", "clear", ""):
                    cfg["priority"]["ro"] = None
                else:
                    ro_list = _parse_agent_csv_arg(args.ro_priority, "--ro-priority")
                    disabled_in_ro = [a for a in ro_list if a not in enabled_set]
                    if disabled_in_ro:
                        raise ValueError(
                            f"`--ro-priority` contains disabled agent(s): {', '.join(disabled_in_ro)}. "
                            f"Enable them or omit them from --ro-priority."
                        )
                    cfg["priority"]["ro"] = ro_list

            if args.default_transport is not None:
                had_mutations = True
                cfg["default_transport"] = args.default_transport

            if args.agent_default is not None:
                target_ag = args.agent_default
                ag_cfg = cfg["agent_defaults"][target_ag]
                if args.transport is not None:
                    had_mutations = True
                    ag_cfg["transport"] = None if args.transport == "default" else args.transport
                if args.ro_transport is not None:
                    had_mutations = True
                    ag_cfg["ro_transport"] = (
                        None if args.ro_transport == "default" else args.ro_transport
                    )
                if args.acp_auth is not None:
                    if target_ag != "grok":
                        raise ValueError("`--acp-auth` is only supported for Grok native ACP.")
                    had_mutations = True
                    ag_cfg["acp_auth"] = args.acp_auth
                if args.env_allowlist is not None:
                    had_mutations = True
                    names = args.env_allowlist.strip()
                    ag_cfg["env_allowlist"] = (
                        [name.strip() for name in names.split(",")] if names else []
                    )
                if args.model is not None:
                    had_mutations = True
                    m_val = args.model.strip()
                    ag_cfg["model"] = (
                        None
                        if m_val.lower() in ("none", "null", "")
                        else validate_cli_token("model", m_val)
                    )
                if args.effort is not None:
                    had_mutations = True
                    e_val = args.effort.strip()
                    ag_cfg["effort"] = (
                        None
                        if e_val.lower() in ("none", "null", "")
                        else validate_cli_token("effort", e_val)
                    )
                if args.max_turns is not None:
                    had_mutations = True
                    if target_ag != "grok":
                        raise ValueError("`--max-turns` default is only supported for `grok`.")
                    mt_raw = args.max_turns.strip().lower()
                    if mt_raw in ("none", "null", ""):
                        ag_cfg["max_turns"] = None
                    else:
                        mt_val = int(mt_raw)
                        validate_numeric_limits(max_turns=mt_val)
                        ag_cfg["max_turns"] = mt_val
                if args.max_budget_usd is not None:
                    had_mutations = True
                    if target_ag != "claude":
                        raise ValueError(
                            "`--max-budget-usd` default is only supported for `claude`."
                        )
                    mb_raw = args.max_budget_usd.strip().lower()
                    if mb_raw in ("none", "null", ""):
                        ag_cfg["max_budget_usd"] = None
                    else:
                        mb_val = float(mb_raw)
                        validate_numeric_limits(max_budget_usd=mb_val)
                        ag_cfg["max_budget_usd"] = mb_val
            elif any(
                x is not None
                for x in (
                    args.transport,
                    args.ro_transport,
                    args.acp_auth,
                    args.model,
                    args.effort,
                    args.max_turns,
                    args.max_budget_usd,
                    args.env_allowlist,
                )
            ):
                raise ValueError("Per-agent defaults require `--agent-default <agent>`.")

            if not had_mutations:
                raise ValueError(
                    "No configuration changes specified. Pass e.g. `--enabled`, `--priority`, `--disable`, or `--use-defaults`."
                )

            normalized = normalize_and_validate_config(cfg)
            override = os.environ.get(ENV_CONFIG_PATH, "").strip()
            if override:
                write_path = Path(override).expanduser()
            else:
                write_dir = ensure_private_dir(get_config_dir())
                write_path = write_dir / "config.jsonc"

            if override and write_path.suffix.lower() == ".json":
                payload = (
                    json.dumps(normalized, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                )
            else:
                payload = render_config_jsonc(normalized)
            write_text_atomic(write_path, payload, mode=0o600)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            print_json({"status": "error", "error": str(exc)})
            return 2

        print_json(
            {
                "status": "ok",
                "path": str(write_path),
                "config": normalized,
                "effective_order": {
                    "default": get_effective_priority(normalized, "edit"),
                    "ro": get_effective_priority(normalized, "ro"),
                },
            }
        )
        return 0

    print_json({"status": "error", "error": f"Unknown config action: {action}"})
    return 2


def cmd_doctor(args: argparse.Namespace) -> int:
    recursion = get_recursion_state()
    state_home = get_state_home()
    git_bin = shutil.which("git")
    cfg_state = load_user_config()
    cfg = cfg_state["config"]
    agents_report: dict[str, Any] = {}
    acp_report: dict[str, Any] = {}

    for agent in SUPPORTED_AGENTS:
        info = discover_binary(agent)
        if info["status"] == "available" and info["path"] and not args.no_probe:
            probe = probe_version(info["path"])
            status_override = probe.pop("status_override", None)
            info.update(probe)
            if status_override:
                info["status"] = status_override
        agents_report[agent] = info
        info["missing_configured_env"] = [
            name
            for name in cfg["agent_defaults"][agent]["env_allowlist"]
            if not os.environ.get(name)
        ]
        acp_report[agent] = discover_acp(agent)

    def available_before_policy_block(priority: list[str], mode: str) -> list[str]:
        available = []
        for agent_name in priority:
            is_acp = resolve_agent_transport(cfg, agent_name, None, mode) == "acp"
            if is_acp and not acp_opted_in(cfg, agent_name, None, mode):
                break
            entry = (acp_report if is_acp else agents_report)[agent_name]
            if entry["status"] == "available" and entry.get("executable") is not False:
                available.append(agent_name)
        return available

    eff_default = get_effective_priority(cfg, "edit")
    eff_ro = get_effective_priority(cfg, "ro")

    report = {
        "skill": SKILL_NAME,
        "schema_version": SCHEMA_VERSION,
        "timestamp": now_utc_iso(),
        "python": sys.version.split()[0],
        "git": git_bin,
        "state_home": str(state_home),
        "worktrees_dir": str(get_worktrees_dir()),
        "recursion": recursion,
        "config": {
            "exists": cfg_state["exists"],
            "path": cfg_state["path"],
            "source": cfg_state["source"],
            "error": cfg_state["error"],
            "enabled_agents": cfg["enabled_agents"],
            "priority": cfg["priority"],
            "default_transport": cfg["default_transport"],
            "agent_defaults": cfg["agent_defaults"],
            "effective_order": {
                "default": eff_default,
                "ro": eff_ro,
            },
            "effective_transport": effective_transports(cfg),
            "available_order": {
                "default": available_before_policy_block(eff_default, "edit"),
                "ro": available_before_policy_block(eff_ro, "ro"),
            },
        },
        "agents": agents_report,
        "acp": acp_report,
    }
    print_json(report)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    blocked = check_recursion_guard(target_cwd=cwd)
    if blocked is not None:
        print_json(blocked)
        return 3
    cfg_state = load_user_config()
    if cfg_state["error"]:
        print_json({"status": "error", "error": cfg_state["error"]})
        return 2
    cfg = cfg_state["config"]

    mode = args.mode
    explicit_acp = args.transport == "acp"
    if explicit_acp and (mode != "ro" or args.worktree):
        print_json({"status": "blocked_transport", "error": "ACP requires ro without --worktree."})
        return 2
    if explicit_acp and (option_error := acp_option_error(args)):
        print_json({"status": "blocked_transport", "error": option_error})
        return 2
    if not cwd.is_dir():
        print_json({"status": "error", "error": f"Working directory does not exist: {cwd}"})
        return 2

    try:
        validate_cli_token("model", args.model)
        validate_cli_token("effort", args.effort)
        validate_cli_token("base_ref", args.base_ref)
        validate_allowed_tools(args.allowed_tools)
        validate_numeric_limits(
            timeout=args.timeout,
            max_turns=args.max_turns,
            max_budget_usd=args.max_budget_usd,
        )
        brief_text = load_brief_text(args.brief, args.prompt)
    except (OSError, ValueError, RuntimeError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    binary = ""
    agent = ""
    transport = ""
    attempted: list[dict[str, Any]] = []

    if args.agent == "auto":
        candidates = get_effective_priority(cfg, mode)
        if not candidates:
            print_json(
                {
                    "status": "error",
                    "error": f"No agents are enabled in config ({cfg_state['path']}). Run `relay.py config set --enabled grok,claude,codex`.",
                }
            )
            return 2
        for cand in candidates:
            cand_transport = resolve_agent_transport(cfg, cand, args.transport, mode)
            if cand_transport == "acp" and not acp_opted_in(cfg, cand, args.transport, mode):
                print_json(
                    {"status": "blocked_transport", "agent": cand, "error": ACP_EXPLICIT_MESSAGE}
                )
                return 2
            if explicit_acp and cand not in NATIVE_ACP_AGENTS:
                attempted.append({"agent": cand, "transport": "acp", "status": "no_native_acp"})
                continue
            cand_info = discover_acp(cand) if cand_transport == "acp" else discover_binary(cand)
            ready = cand_info["status"] == "available" and bool(cand_info.get("path"))
            attempted.append(
                {
                    "agent": cand,
                    "transport": cand_transport,
                    "status": cand_info["status"],
                    "hint": cand_info.get("hint"),
                }
            )
            if ready:
                agent = cand
                transport = cand_transport
                binary = cand_info["path"]
                break
        if not agent:
            print_json(
                {
                    "status": "blocked_transport" if explicit_acp else "error",
                    "error": "No enabled ACP adapter is available."
                    if explicit_acp
                    else "No enabled worker is available on its configured transport.",
                    "mode": mode,
                    "effective_priority": candidates,
                    "attempted": attempted,
                }
            )
            return 2
    else:
        agent = args.agent
        if agent not in cfg["enabled_agents"] and not args.allow_disabled:
            print_json(
                {
                    "status": "error",
                    "error": (
                        f"Agent `{agent}` is disabled in user config ({cfg_state['path']}). "
                        f"Pass `--allow-disabled` to override once, or run `relay.py config set --enable {agent}`."
                    ),
                    "enabled_agents": cfg["enabled_agents"],
                }
            )
            return 2
        transport = resolve_agent_transport(cfg, agent, args.transport, mode)
        if transport == "acp" and not acp_opted_in(cfg, agent, args.transport, mode):
            print_json(
                {"status": "blocked_transport", "agent": agent, "error": ACP_EXPLICIT_MESSAGE}
            )
            return 2
        bin_info = discover_acp(agent) if transport == "acp" else discover_binary(agent)
        if bin_info["status"] != "available" or not bin_info.get("path"):
            print_json(
                {
                    "status": "blocked_transport" if transport == "acp" else "error",
                    "error": f"Agent {transport.upper()} '{agent}' unavailable",
                    "details": bin_info,
                }
            )
            return 2
        binary = bin_info["path"]

    try:
        eff_model, eff_effort, eff_max_turns, eff_max_budget = resolve_agent_params(
            cfg, agent, args
        )
        validate_cli_token("model", eff_model)
        validate_cli_token("effort", eff_effort)
        validate_numeric_limits(max_turns=eff_max_turns, max_budget_usd=eff_max_budget)
    except (TypeError, ValueError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    git_info = get_git_info(cwd)
    if transport == "acp":
        if mode != "ro" or args.worktree:
            print_json(
                {
                    "status": "blocked_transport",
                    "error": "ACP requires ro without --worktree.",
                }
            )
            return 2
        option_error = acp_option_error(args, eff_model, eff_effort, eff_max_turns, eff_max_budget)
        workspace = Path(git_info.get("repo_root") or cwd)
        if (
            option_error
            or _path_within(get_state_home(), workspace)
            or _path_within(workspace, get_state_home())
        ):
            print_json(
                {
                    "status": "blocked_transport",
                    "error": option_error or "ACP state directory must not overlap the project.",
                }
            )
            return 2
        binary = str(Path(binary).resolve())
    elif agent == "agy" and eff_model is None:
        eff_model = AGY_DEFAULT_CLI_MODEL
    if args.worktree and not git_info.get("is_git_repo"):
        detail = f" ({git_info['git_error']})" if git_info.get("git_error") else ""
        print_json(
            {
                "status": "error",
                "error": f"--worktree requires a git repository, but `{cwd}` is not inside one{detail}.",
            }
        )
        return 2

    base_sha: str | None = git_info.get("head_sha")
    if args.worktree:
        assert git_info.get("repo_root")
        try:
            base_sha = resolve_commit_sha(Path(git_info["repo_root"]), args.base_ref)
        except (OSError, ValueError) as exc:
            print_json({"status": "error", "error": str(exc)})
            return 2

    try:
        runs_root = ensure_private_dir(get_runs_dir())
    except (OSError, ValueError, RuntimeError) as exc:
        print_json({"status": "error", "error": f"Failed to prepare runs directory: {exc}"})
        return 2

    # Atomically claim run_dir without overwriting existing tasks
    if args.task_id:
        try:
            task_id = validate_task_id(args.task_id)
            run_dir = resolve_run_dir(task_id)
        except (OSError, ValueError, RuntimeError) as exc:
            print_json({"status": "error", "error": str(exc)})
            return 2
        try:
            run_dir.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            print_json(
                {
                    "status": "error",
                    "error": f"Task `{task_id}` already exists. Use `resume --task {task_id}` or choose a new --task-id.",
                }
            )
            return 2
    else:
        task_id = ""
        run_dir = runs_root
        for _ in range(5):
            cand = generate_task_id(agent)
            cand_dir = resolve_run_dir(cand)
            try:
                cand_dir.mkdir(parents=False, exist_ok=False)
                task_id = cand
                run_dir = cand_dir
                break
            except FileExistsError:
                continue
        if not task_id:
            print_json(
                {"status": "error", "error": "Failed to allocate unique task_id after retries."}
            )
            return 2

    worktree_path: Path | None = None
    orig_repo_root: Path | None = (
        Path(git_info["repo_root"]) if git_info.get("is_git_repo") else None
    )
    effective_repo_root: Path | None = orig_repo_root
    effective_cwd = cwd

    if args.worktree:
        assert orig_repo_root is not None and base_sha is not None
        try:
            wt_root = ensure_private_dir(get_worktrees_dir())
        except (OSError, ValueError, RuntimeError) as exc:
            shutil.rmtree(run_dir, ignore_errors=True)
            print_json(
                {"status": "error", "error": f"Failed to prepare worktrees directory: {exc}"}
            )
            return 2

        worktree_path = wt_root / task_id
        if worktree_path.is_symlink() or worktree_path.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
            print_json(
                {
                    "status": "error",
                    "error": f"Refusing to reuse existing worktree path: {worktree_path}",
                }
            )
            return 2

        wt_proc = run_git(
            ["worktree", "add", "--detach", "--", str(worktree_path), base_sha], orig_repo_root
        )
        if wt_proc.returncode != 0:
            shutil.rmtree(run_dir, ignore_errors=True)
            print_json(
                {
                    "status": "error",
                    "error": f"Failed to create git worktree: {wt_proc.stderr.strip() or wt_proc.stdout.strip()}",
                }
            )
            return 2

        effective_repo_root = worktree_path
        try:
            marker = get_worktree_marker(worktree_path)
            with marker.open("x", encoding="utf-8") as handle:
                handle.write(f"{task_id}\n")
        except (OSError, ValueError) as exc:
            run_git(["worktree", "remove", "--", str(worktree_path)], orig_repo_root)
            shutil.rmtree(run_dir, ignore_errors=True)
            print_json({"status": "error", "error": f"Cannot mark worktree {worktree_path}: {exc}"})
            return 2

        prefix = git_info.get("prefix", "")
        if prefix:
            candidate_cwd = (worktree_path / prefix).resolve()
            if not _path_within(candidate_cwd, worktree_path):
                run_git(["worktree", "remove", "--", str(worktree_path)], orig_repo_root)
                _rmtree_safe(run_dir)
                print_json(
                    {
                        "status": "error",
                        "error": f"Subdirectory prefix `{prefix}` resolves outside worktree (symlink escape blocked).",
                    }
                )
                return 2
            try:
                candidate_cwd.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                run_git(["worktree", "remove", "--", str(worktree_path)], orig_repo_root)
                _rmtree_safe(run_dir)
                print_json(
                    {
                        "status": "error",
                        "error": f"Failed to prepare worktree subdirectory `{prefix}`: {exc}",
                    }
                )
                return 2
            effective_cwd = candidate_cwd
        else:
            effective_cwd = worktree_path

    # Persist initial meta.json immediately and hold per-task lock while executing Turn 1
    recursion_state = get_recursion_state()
    depth = recursion_state["current_depth"]
    turn = 1
    acp_auth = cfg["agent_defaults"]["grok"]["acp_auth"] if agent == "grok" else "env"
    pre_warnings: list[str] = []
    meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "created_at": now_utc_iso(),
        "updated_at": now_utc_iso(),
        "transport": transport,
        "agent": agent,
        "binary": binary,
        "mode": mode,
        "model": eff_model,
        "effort": eff_effort,
        "max_turns": eff_max_turns,
        "max_budget_usd": eff_max_budget,
        "allowed_tools": None if mode == "ro" else args.allowed_tools,
        "cwd": str(cwd),
        "effective_cwd": str(effective_cwd),
        "repo_root": git_info.get("repo_root"),
        "base_ref": args.base_ref if args.worktree else None,
        "base_head_sha": base_sha,
        "worktree_path": str(worktree_path) if worktree_path else None,
        "worktree_cleaned": False,
        "session_id": None,
        "depth": depth + 1,
        "turns": [],
    }
    with task_lock(run_dir):
        if transport == "acp":
            meta["acp_policy"] = acp_client.ACP_POLICY
            meta["acp_auth"] = acp_auth
        write_json_atomic(run_dir / "meta.json", meta)

        pre_tracked: list[str] = []
        pre_untracked: list[str] = []
        pre_fingerprint: str | None = None
        if effective_repo_root is not None:
            pre_status_raw = run_git_bytes(
                ["status", "--porcelain=v1", "-z", "-uall"], effective_repo_root
            )
            pre_tracked, pre_untracked = parse_porcelain_z(pre_status_raw.stdout or b"")
            if mode == "ro":
                pre_fingerprint = compute_repo_fingerprint(
                    effective_repo_root, head_exists=bool(base_sha)
                )

        brief_saved = run_dir / f"brief-{turn}.md"
        brief_saved.write_text(brief_text, encoding="utf-8")
        (run_dir / "brief.md").write_text(brief_text, encoding="utf-8")

        guardrail_rules = build_guardrail_rules(
            mode, effective_cwd, is_worktree=worktree_path is not None
        )
        wrapped_text = wrap_brief(
            brief_text, mode, effective_cwd, is_worktree=worktree_path is not None
        )
        wrapped_prompt_path = run_dir / f"turn-{turn}.prompt.md"
        wrapped_prompt_path.write_text(wrapped_text, encoding="utf-8")

        last_message_path = run_dir / f"turn-{turn}.last.txt"
        stdout_log_path = run_dir / f"turn-{turn}.stdout.log"
        stderr_log_path = run_dir / f"turn-{turn}.stderr.log"
        diff_patch_path = run_dir / "diff.patch"

        child_env = build_worker_env(cfg, agent, task_id, depth)

        if transport == "acp":
            try:
                cmd, child_env = prepare_acp_launch(
                    binary=binary,
                    agent=agent,
                    run_dir=run_dir,
                    workspace=effective_repo_root or effective_cwd,
                    env=child_env,
                    resume=False,
                )
            except (OSError, ValueError) as exc:
                print_json({"status": "blocked_transport", "error": str(exc)})
                return 2
            stdin_payload, flag_warnings = None, []
        else:
            cmd, stdin_payload, flag_warnings = build_cli_invocation(
                agent=agent,
                binary=binary,
                mode=mode,
                effective_cwd=effective_cwd,
                wrapped_prompt_path=wrapped_prompt_path,
                wrapped_prompt_text=wrapped_text,
                last_message_path=last_message_path,
                guardrail_rules=guardrail_rules,
                session_id=None,
                model=eff_model,
                effort=eff_effort,
                max_turns=eff_max_turns,
                max_budget_usd=eff_max_budget,
                allowed_tools=args.allowed_tools,
            )
        (rc, _, stderr_text, timed_out, duration_s), parsed, events_path = execute_worker_turn(
            agent=agent,
            transport=transport,
            cmd=cmd,
            cwd=effective_cwd,
            env=child_env,
            stdin_payload=stdin_payload,
            prompt=wrapped_text,
            session_id=None,
            acp_auth=acp_auth,
            timeout_s=args.timeout,
            last_message_path=last_message_path,
            stdout_log_path=stdout_log_path,
            stderr_log_path=stderr_log_path,
        )
        session_id, final_message, usage_meta, reported_error, error_reason, parse_warnings = parsed

        git_result: dict[str, Any] = {
            "changed_files": [],
            "untracked_files": [],
            "newly_dirty_files": [],
            "pre_existing_dirty_files": [],
            "skipped_untracked_files": [],
            "diff_stat": "",
            "has_patch": False,
            "turn_head_moved": False,
            "base_head_moved": False,
            "current_head_sha": None,
        }
        post_fingerprint: str | None = None
        if effective_repo_root is not None:
            git_result = capture_git_artifacts(
                repo_root=effective_repo_root,
                diff_patch_path=diff_patch_path,
                pre_tracked=pre_tracked,
                pre_untracked=pre_untracked,
                is_worktree=worktree_path is not None,
                base_sha=base_sha,
                pre_head_sha=base_sha,
            )
            if mode == "ro":
                post_fingerprint = compute_repo_fingerprint(
                    effective_repo_root, head_exists=bool(base_sha)
                )

        policy_warnings: list[str] = [*pre_warnings, *flag_warnings, *parse_warnings]
        if git_info.get("git_error"):
            policy_warnings.append(f"Git inspection failed: {git_info['git_error']}")
        if mode == "ro" and (
            git_result["newly_dirty_files"]
            or git_result["turn_head_moved"]
            or (worktree_path and (git_result["changed_files"] or git_result["untracked_files"]))
            or (
                pre_fingerprint is not None
                and post_fingerprint is not None
                and pre_fingerprint != post_fingerprint
            )
        ):
            policy_warnings.append("Repository state was mutated during a read-only (`ro`) run.")
        if worktree_path and git_result["base_head_moved"]:
            policy_warnings.append(
                f"Worker moved worktree HEAD from {str(base_sha)[:12]} to {str(git_result['current_head_sha'])[:12]} "
                "(likely ran git commit/reset despite guardrail); diff.patch was captured against the original base commit."
            )
        elif (not worktree_path) and git_result["turn_head_moved"]:
            policy_warnings.append(
                f"Main repository HEAD moved from {str(base_sha)[:12]} to {str(git_result['current_head_sha'])[:12]} "
                "during this turn (worker may have run git commit/reset); committed changes are NOT included in diff.patch."
            )
        if args.worktree and git_info.get("dirty"):
            policy_warnings.append(
                f"Main repository had uncommitted changes; worktree was created from committed ref `{args.base_ref}` ({str(base_sha)[:12]})."
            )
        if git_result["skipped_untracked_files"]:
            skipped_desc = ", ".join(
                f"{x['path']} ({x['reason']})" for x in git_result["skipped_untracked_files"]
            )
            policy_warnings.append(
                f"Some untracked files were omitted from diff.patch: {skipped_desc}."
            )

        if timed_out:
            status = "timeout"
        elif rc == 0 and not reported_error:
            status = "ok"
        else:
            status = "error"

        summary_source = (
            final_message or error_reason or ""
            if transport == "acp"
            else final_message or stderr_text
        )
        summary_pointer = last_message_path if final_message else stderr_log_path
        summary = truncate_summary(summary_source, summary_pointer)

        meta["updated_at"] = now_utc_iso()
        meta["session_id"] = session_id
        meta["turns"] = [
            {
                "turn": turn,
                "timestamp": now_utc_iso(),
                "mode": mode,
                "model": eff_model,
                "effort": eff_effort,
                "status": status,
                "exit_code": rc,
                "duration_s": duration_s,
                "cmd": cmd,
            }
        ]
        write_json_atomic(run_dir / "meta.json", meta)

        has_last_msg = last_message_path.is_file() and last_message_path.stat().st_size > 0
        result: dict[str, Any] = {
            "task_id": task_id,
            "turn": turn,
            "transport": transport,
            "agent": agent,
            "mode": mode,
            "status": status,
            "exit_code": rc,
            "duration_s": duration_s,
            "session_id": session_id,
            "cwd": str(cwd),
            "effective_cwd": str(effective_cwd),
            "worktree_path": str(worktree_path) if worktree_path else None,
            "summary": summary,
            "changed_files": git_result["changed_files"],
            "untracked_files": git_result["untracked_files"],
            "newly_dirty_files": git_result["newly_dirty_files"],
            "pre_existing_dirty_files": git_result["pre_existing_dirty_files"],
            "skipped_untracked_files": git_result["skipped_untracked_files"],
            "diff_stat": git_result["diff_stat"],
            "has_patch": git_result["has_patch"],
            "policy_warnings": policy_warnings,
            "usage": usage_meta,
            "artifacts": {
                "run_dir": str(run_dir),
                "meta_json": str(run_dir / "meta.json"),
                "result_json": str(run_dir / "result.json"),
                "last_message": str(last_message_path) if has_last_msg else None,
                "diff_patch": str(diff_patch_path) if git_result["has_patch"] else None,
                "acp_events": str(events_path) if events_path else None,
                "stdout_log": str(stdout_log_path),
                "stderr_log": str(stderr_log_path),
            },
        }
        if attempted:
            result["routing_attempts"] = attempted
        if not cfg_state["exists"]:
            result["config_hint"] = (
                f"No user config at {cfg_state['path']}; used built-in default order {list(SUPPORTED_AGENTS)}. "
                "Run `relay.py config set --use-defaults` or `relay.py config set --enabled grok,claude --priority grok,claude` to configure."
            )
        if status != "ok":
            if error_reason:
                result["error_reason"] = error_reason
            if transport == "cli" and stderr_text.strip():
                result["stderr_tail"] = "\n".join(stderr_text.strip().splitlines()[-20:])

        write_json_atomic(run_dir / "result.json", result)
        print_json(result)
        return 0 if status == "ok" else 1


def load_task_meta(task_id: str) -> tuple[Path, dict[str, Any]]:
    run_dir = resolve_run_dir(task_id)
    meta_path = run_dir / "meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"Task not found: {task_id} (expected {meta_path})")
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Corrupt meta.json for task `{task_id}`: expected JSON object.")
    return run_dir, data


def cmd_resume(args: argparse.Namespace) -> int:
    blocked = check_recursion_guard()
    if blocked is not None:
        print_json(blocked)
        return 3

    cfg_state = load_user_config()
    if cfg_state["error"]:
        print_json({"status": "error", "error": cfg_state["error"]})
        return 2
    cfg = cfg_state["config"]

    try:
        validate_cli_token("model", args.model)
        validate_cli_token("effort", args.effort)
        validate_allowed_tools(args.allowed_tools)
        validate_numeric_limits(
            timeout=args.timeout,
            max_turns=args.max_turns,
            max_budget_usd=args.max_budget_usd,
        )
        if args.session_id is not None and not is_valid_session_id(args.session_id):
            raise ValueError(f"Invalid --session-id value: {args.session_id!r}")
        run_dir, meta = load_task_meta(args.task)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    try:
        brief_text = load_brief_text(args.brief, args.prompt)
    except (OSError, ValueError, RuntimeError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    try:
        with task_lock(run_dir):
            # Re-read meta under lock to avoid stale state
            _, meta = load_task_meta(args.task)
            if meta.get("unsafe_no_sandbox", False) is not False:
                print_json(
                    {
                        "status": "blocked_legacy_permissions",
                        "error": "Tasks created with sandbox bypass enabled cannot be resumed. Start a new run.",
                    }
                )
                return 2
            session_id = args.session_id or meta.get("session_id")
            if not session_id:
                print_json(
                    {
                        "status": "error",
                        "error": f"Task `{args.task}` has no recorded session_id; cannot resume. Start a new `run` instead.",
                    }
                )
                return 2
            if not is_valid_session_id(session_id):
                print_json(
                    {"status": "error", "error": f"Stored session_id is invalid: {session_id!r}"}
                )
                return 2

            if meta.get("worktree_path") and meta.get("worktree_cleaned"):
                print_json(
                    {
                        "status": "error",
                        "error": f"Worktree for task `{args.task}` has already been cleaned up.",
                    }
                )
                return 2

            agent = meta.get("agent")
            if agent not in SUPPORTED_AGENTS:
                print_json(
                    {"status": "error", "error": f"Corrupt meta.json: unsupported agent `{agent}`."}
                )
                return 2
            if agent not in cfg["enabled_agents"] and not args.allow_disabled:
                print_json(
                    {
                        "status": "error",
                        "error": (
                            f"Agent `{agent}` for task `{args.task}` is disabled in user config ({cfg_state['path']}). "
                            f"Pass `--allow-disabled` to override once, or run `relay.py config set --enable {agent}`."
                        ),
                        "enabled_agents": cfg["enabled_agents"],
                    }
                )
                return 2
            transport = meta.get("transport", "cli")
            if transport not in SUPPORTED_TRANSPORTS:
                print_json(
                    {
                        "status": "error",
                        "error": f"Corrupt meta.json: unsupported transport `{transport}`.",
                    }
                )
                return 2
            acp_auth = "env"
            if transport == "acp":
                blocked_reason = None
                if meta.get("acp_policy") != acp_client.ACP_POLICY:
                    blocked_reason = ACP_LEGACY_MESSAGE
                elif (
                    meta.get("mode") != "ro"
                    or args.mode not in (None, "ro")
                    or meta.get("worktree_path")
                ):
                    blocked_reason = "ACP cannot resume outside the original ro boundary."
                elif args.session_id is not None:
                    blocked_reason = "ACP resumes only the task's recorded session; no ID override."
                else:
                    blocked_reason = acp_option_error(args)
                recorded_auth = meta.get("acp_auth", "env")
                if not blocked_reason and recorded_auth not in ACP_AUTH_MODES:
                    blocked_reason = "Invalid ACP authentication mode in the task record."
                if not blocked_reason and recorded_auth == "local-login":
                    if (
                        agent != "grok"
                        or cfg["agent_defaults"]["grok"]["acp_auth"] != "local-login"
                    ):
                        blocked_reason = (
                            "Grok local login is no longer opted in; resume was stopped."
                        )
                    else:
                        acp_auth = "local-login"
                if blocked_reason:
                    print_json(
                        {
                            "status": "blocked_transport",
                            "agent": agent,
                            "error": blocked_reason,
                        }
                    )
                    return 2
            mode = args.mode or meta.get("mode")
            if mode not in SUPPORTED_MODES:
                print_json(
                    {"status": "error", "error": f"Corrupt meta.json: unsupported mode `{mode}`."}
                )
                return 2
            raw_eff_cwd = meta.get("effective_cwd")
            if not isinstance(raw_eff_cwd, str) or not raw_eff_cwd:
                print_json(
                    {"status": "error", "error": "Corrupt meta.json: missing effective_cwd."}
                )
                return 2
            effective_cwd = Path(raw_eff_cwd)
            if not effective_cwd.is_dir():
                print_json(
                    {
                        "status": "error",
                        "error": f"Effective working directory no longer exists: {effective_cwd}",
                    }
                )
                return 2

            if transport == "acp" and effective_cwd.resolve() != effective_cwd:
                print_json(
                    {
                        "status": "blocked_transport",
                        "error": "The ACP working directory moved.",
                    }
                )
                return 2
            bin_info = discover_acp(agent) if transport == "acp" else discover_binary(agent)
            if bin_info["status"] != "available" or not bin_info.get("path"):
                print_json(
                    {
                        "status": "blocked_transport" if transport == "acp" else "error",
                        "error": f"Agent {transport.upper()} '{agent}' unavailable",
                        "details": bin_info,
                    }
                )
                return 2
            binary = bin_info["path"]
            if transport == "acp":
                binary = str(Path(binary).resolve())
                if binary != meta.get("binary"):
                    print_json(
                        {
                            "status": "blocked_transport",
                            "error": "The ACP adapter path changed; cannot resume this task.",
                        }
                    )
                    return 2

            is_worktree = bool(meta.get("worktree_path"))
            effective_repo_root: Path | None = None
            if is_worktree:
                effective_repo_root = Path(meta["worktree_path"])
            elif meta.get("repo_root"):
                effective_repo_root = Path(meta["repo_root"])

            base_sha = meta.get("base_head_sha")
            pre_head_sha: str | None = None
            pre_tracked: list[str] = []
            pre_untracked: list[str] = []
            pre_fingerprint: str | None = None
            if effective_repo_root is not None and effective_repo_root.is_dir():
                pre_head_proc = run_git(
                    ["rev-parse", "--verify", "HEAD^{commit}"], effective_repo_root
                )
                pre_head_sha = (
                    pre_head_proc.stdout.strip() if pre_head_proc.returncode == 0 else None
                )
                pre_status_raw = run_git_bytes(
                    ["status", "--porcelain=v1", "-z", "-uall"], effective_repo_root
                )
                pre_tracked, pre_untracked = parse_porcelain_z(pre_status_raw.stdout or b"")
                if mode == "ro":
                    pre_fingerprint = compute_repo_fingerprint(
                        effective_repo_root, head_exists=bool(pre_head_sha)
                    )

            eff_model = args.model if args.model is not None else meta.get("model")
            eff_effort = args.effort if args.effort is not None else meta.get("effort")
            eff_max_turns = args.max_turns if args.max_turns is not None else meta.get("max_turns")
            eff_max_budget = (
                args.max_budget_usd
                if args.max_budget_usd is not None
                else meta.get("max_budget_usd")
            )
            eff_allowed_tools = (
                args.allowed_tools
                if mode == "ro"
                else (
                    args.allowed_tools
                    if args.allowed_tools is not None
                    else meta.get("allowed_tools")
                )
            )
            if transport == "acp" and (
                option_error := acp_option_error(
                    args, eff_model, eff_effort, eff_max_turns, eff_max_budget, eff_allowed_tools
                )
            ):
                print_json({"status": "blocked_transport", "error": option_error})
                return 2

            turn = len(meta.get("turns") or []) + 1
            brief_saved = run_dir / f"brief-{turn}.md"
            brief_saved.write_text(brief_text, encoding="utf-8")

            guardrail_rules = build_guardrail_rules(mode, effective_cwd, is_worktree=is_worktree)
            wrapped_text = wrap_brief(brief_text, mode, effective_cwd, is_worktree=is_worktree)
            wrapped_prompt_path = run_dir / f"turn-{turn}.prompt.md"
            wrapped_prompt_path.write_text(wrapped_text, encoding="utf-8")

            last_message_path = run_dir / f"turn-{turn}.last.txt"
            stdout_log_path = run_dir / f"turn-{turn}.stdout.log"
            stderr_log_path = run_dir / f"turn-{turn}.stderr.log"
            diff_patch_path = run_dir / "diff.patch"

            depth = get_recursion_state()["current_depth"]
            child_env = build_worker_env(cfg, agent, args.task, depth)

            if transport == "acp":
                try:
                    cmd, child_env = prepare_acp_launch(
                        binary=binary,
                        agent=agent,
                        run_dir=run_dir,
                        workspace=effective_repo_root or effective_cwd,
                        env=child_env,
                        resume=True,
                    )
                except (OSError, ValueError) as exc:
                    print_json({"status": "blocked_transport", "error": str(exc)})
                    return 2
                stdin_payload, flag_warnings = None, []
            else:
                cmd, stdin_payload, flag_warnings = build_cli_invocation(
                    agent=agent,
                    binary=binary,
                    mode=mode,
                    effective_cwd=effective_cwd,
                    wrapped_prompt_path=wrapped_prompt_path,
                    wrapped_prompt_text=wrapped_text,
                    last_message_path=last_message_path,
                    guardrail_rules=guardrail_rules,
                    session_id=session_id,
                    model=eff_model,
                    effort=eff_effort,
                    max_turns=eff_max_turns,
                    max_budget_usd=eff_max_budget,
                    allowed_tools=eff_allowed_tools,
                )
            (rc, _, stderr_text, timed_out, duration_s), parsed, events_path = execute_worker_turn(
                agent=agent,
                transport=transport,
                cmd=cmd,
                cwd=effective_cwd,
                env=child_env,
                stdin_payload=stdin_payload,
                prompt=wrapped_text,
                session_id=session_id,
                acp_auth=acp_auth,
                timeout_s=args.timeout,
                last_message_path=last_message_path,
                stdout_log_path=stdout_log_path,
                stderr_log_path=stderr_log_path,
            )
            (
                new_session_id,
                final_message,
                usage_meta,
                reported_error,
                error_reason,
                parse_warnings,
            ) = parsed
            effective_session_id = new_session_id or session_id

            git_result: dict[str, Any] = {
                "changed_files": [],
                "untracked_files": [],
                "newly_dirty_files": [],
                "pre_existing_dirty_files": [],
                "skipped_untracked_files": [],
                "diff_stat": "",
                "has_patch": False,
                "turn_head_moved": False,
                "base_head_moved": False,
                "current_head_sha": None,
            }
            post_fingerprint: str | None = None
            if effective_repo_root is not None and effective_repo_root.is_dir():
                git_result = capture_git_artifacts(
                    repo_root=effective_repo_root,
                    diff_patch_path=diff_patch_path,
                    pre_tracked=pre_tracked,
                    pre_untracked=pre_untracked,
                    is_worktree=is_worktree,
                    base_sha=base_sha,
                    pre_head_sha=pre_head_sha,
                )
                if mode == "ro":
                    post_fingerprint = compute_repo_fingerprint(
                        effective_repo_root, head_exists=bool(pre_head_sha)
                    )

            policy_warnings: list[str] = [*flag_warnings, *parse_warnings]
            if mode == "ro" and (
                git_result["newly_dirty_files"]
                or git_result["turn_head_moved"]
                or (
                    pre_fingerprint is not None
                    and post_fingerprint is not None
                    and pre_fingerprint != post_fingerprint
                )
            ):
                policy_warnings.append(
                    "Repository state was mutated during a read-only (`ro`) resume turn."
                )
            if is_worktree and git_result["base_head_moved"]:
                policy_warnings.append(
                    f"Worker moved worktree HEAD from {str(base_sha)[:12]} to {str(git_result['current_head_sha'])[:12]} "
                    "(likely ran git commit/reset despite guardrail); diff.patch was captured against the original base commit."
                )
            elif (not is_worktree) and git_result["turn_head_moved"]:
                policy_warnings.append(
                    f"Main repository HEAD moved from {str(pre_head_sha)[:12]} to {str(git_result['current_head_sha'])[:12]} "
                    "during this turn (worker may have run git commit/reset); committed changes are NOT included in diff.patch."
                )
            if git_result["skipped_untracked_files"]:
                skipped_desc = ", ".join(
                    f"{x['path']} ({x['reason']})" for x in git_result["skipped_untracked_files"]
                )
                policy_warnings.append(
                    f"Some untracked files were omitted from diff.patch: {skipped_desc}."
                )

            if timed_out:
                status = "timeout"
            elif rc == 0 and not reported_error:
                status = "ok"
            else:
                status = "error"

            # Persist updated settings consistently across turns (never persist ignored ro allowed_tools)
            meta["updated_at"] = now_utc_iso()
            meta["mode"] = mode
            meta["model"] = eff_model
            meta["effort"] = eff_effort
            meta["max_turns"] = eff_max_turns
            meta["max_budget_usd"] = eff_max_budget
            if mode != "ro" and args.allowed_tools is not None:
                meta["allowed_tools"] = args.allowed_tools
            meta["session_id"] = effective_session_id
            meta.setdefault("turns", []).append(
                {
                    "turn": turn,
                    "timestamp": now_utc_iso(),
                    "mode": mode,
                    "model": eff_model,
                    "effort": eff_effort,
                    "status": status,
                    "exit_code": rc,
                    "duration_s": duration_s,
                    "cmd": cmd,
                }
            )
            write_json_atomic(run_dir / "meta.json", meta)

            summary_source = (
                final_message or error_reason or ""
                if transport == "acp"
                else final_message or stderr_text
            )
            summary_pointer = last_message_path if final_message else stderr_log_path
            has_last_msg = last_message_path.is_file() and last_message_path.stat().st_size > 0
            result: dict[str, Any] = {
                "task_id": args.task,
                "turn": turn,
                "transport": transport,
                "agent": agent,
                "mode": mode,
                "status": status,
                "exit_code": rc,
                "duration_s": duration_s,
                "session_id": effective_session_id,
                "cwd": meta.get("cwd", str(effective_cwd)),
                "effective_cwd": str(effective_cwd),
                "worktree_path": meta.get("worktree_path"),
                "summary": truncate_summary(summary_source, summary_pointer),
                "changed_files": git_result["changed_files"],
                "untracked_files": git_result["untracked_files"],
                "newly_dirty_files": git_result["newly_dirty_files"],
                "pre_existing_dirty_files": git_result["pre_existing_dirty_files"],
                "skipped_untracked_files": git_result["skipped_untracked_files"],
                "diff_stat": git_result["diff_stat"],
                "has_patch": git_result["has_patch"],
                "policy_warnings": policy_warnings,
                "usage": usage_meta,
                "artifacts": {
                    "run_dir": str(run_dir),
                    "meta_json": str(run_dir / "meta.json"),
                    "result_json": str(run_dir / "result.json"),
                    "last_message": str(last_message_path) if has_last_msg else None,
                    "diff_patch": str(diff_patch_path) if git_result["has_patch"] else None,
                    "acp_events": str(events_path) if events_path else None,
                    "stdout_log": str(stdout_log_path),
                    "stderr_log": str(stderr_log_path),
                },
            }
            if status != "ok":
                if error_reason:
                    result["error_reason"] = error_reason
                if transport == "cli" and stderr_text.strip():
                    result["stderr_tail"] = "\n".join(stderr_text.strip().splitlines()[-20:])

            write_json_atomic(run_dir / "result.json", result)
            print_json(result)
            return 0 if status == "ok" else 1
    except (RuntimeError, KeyError, ValueError, TypeError, OSError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2


def cmd_inspect(args: argparse.Namespace) -> int:
    try:
        run_dir, meta = load_task_meta(args.task)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    if args.turn is not None and args.turn <= 0:
        print_json(
            {"status": "error", "error": f"`--turn` must be a positive integer, got {args.turn}."}
        )
        return 2

    if args.diff:
        diff_path = run_dir / "diff.patch"
        if not diff_path.is_file():
            print("(no diff.patch recorded)")
            return 0
        print(diff_path.read_text(encoding="utf-8", errors="replace"), end="")
        return 0

    turns = meta.get("turns") if isinstance(meta.get("turns"), list) else []
    if args.turn is not None:
        turn = args.turn
    elif turns and isinstance(turns[-1], dict) and isinstance(turns[-1].get("turn"), int):
        turn = turns[-1]["turn"]
    else:
        turn = 1

    if args.events:
        ev_path = run_dir / f"turn-{turn}.acp.jsonl"
        if not ev_path.is_file():
            print("(no ACP events recorded for this turn)")
            return 0
        raw_events = ev_path.read_text(encoding="utf-8", errors="replace")
        if args.tail is not None:
            lines = raw_events.splitlines()
            tail_lines = lines[-args.tail :] if args.tail > 0 else []
            if tail_lines:
                print("\n".join(tail_lines))
            return 0
        print(raw_events, end="")
        return 0

    if args.full_message:
        msg_path = run_dir / f"turn-{turn}.last.txt"
        if not msg_path.is_file():
            print_json({"status": "error", "error": f"Message file not found: {msg_path}"})
            return 2
        print(msg_path.read_text(encoding="utf-8", errors="replace"), end="")
        return 0

    if args.tail is not None:
        out_path = run_dir / f"turn-{turn}.stdout.log"
        err_path = run_dir / f"turn-{turn}.stderr.log"
        out_lines = (
            out_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if out_path.is_file()
            else []
        )
        err_lines = (
            err_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if err_path.is_file()
            else []
        )
        n = args.tail
        print_json(
            {
                "task_id": args.task,
                "turn": turn,
                "stdout_tail": out_lines[-n:] if n > 0 else [],
                "stderr_tail": err_lines[-n:] if n > 0 else [],
            }
        )
        return 0

    result_path = run_dir / "result.json"
    if result_path.is_file():
        print(result_path.read_text(encoding="utf-8"), end="")
        return 0

    print_json(meta)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    runs_dir = get_runs_dir()
    if not runs_dir.is_dir():
        print_json({"tasks": []})
        return 0

    entries: list[dict[str, Any]] = []
    for child in runs_dir.iterdir():
        if child.name.startswith(".") or not child.is_dir():
            continue
        meta_path = child / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if not isinstance(meta, dict):
            continue
        raw_turns = meta.get("turns")
        turns = raw_turns if isinstance(raw_turns, list) else []
        last_turn = turns[-1] if turns and isinstance(turns[-1], dict) else {}
        entries.append(
            {
                "task_id": meta.get("task_id", child.name),
                "transport": meta.get("transport", "cli"),
                "agent": meta.get("agent"),
                "mode": meta.get("mode"),
                "status": last_turn.get("status", "running"),
                "turns": len(turns),
                "session_id": meta.get("session_id"),
                "worktree_path": meta.get("worktree_path"),
                "worktree_cleaned": meta.get("worktree_cleaned", False),
                "updated_at": meta.get("updated_at") or meta.get("created_at") or "",
                "cwd": meta.get("cwd"),
            }
        )

    entries.sort(
        key=lambda item: (item.get("updated_at") or "", item.get("task_id") or ""), reverse=True
    )
    limit = max(0, args.limit)
    print_json({"tasks": entries[:limit]})
    return 0


def get_worktree_marker(worktree: Path) -> Path:
    git_dir = run_git(["rev-parse", "--absolute-git-dir"], worktree)
    checkout = run_git(["rev-parse", "--show-toplevel"], worktree)
    if (
        git_dir.returncode != 0
        or not git_dir.stdout.strip()
        or checkout.returncode != 0
        or not checkout.stdout.strip()
        or Path(checkout.stdout.rstrip("\r\n")).resolve() != worktree
    ):
        raise ValueError(f"Cannot verify worktree Git directory for {worktree}.")
    return Path(git_dir.stdout.rstrip("\r\n")) / MANAGED_WORKTREE_MARKER


def remove_task_worktree(task_id: str, meta: dict[str, Any], *, discard_changes: bool) -> None:
    worktree = Path(meta["worktree_path"])
    root = get_worktrees_dir()
    expected = root.resolve() / task_id
    if root.is_symlink() or worktree.is_symlink() or worktree != expected:
        raise ValueError(f"Worktree does not match the managed path for task {task_id}: {worktree}")
    if not worktree.exists():
        return

    marker = get_worktree_marker(worktree)
    if (
        marker.is_symlink()
        or not marker.is_file()
        or marker.read_text(encoding="utf-8").strip() != task_id
    ):
        raise ValueError(f"Cannot verify the ownership marker for task {task_id}: {worktree}")
    repo_root = Path(meta["repo_root"])
    if not repo_root.is_dir():
        raise ValueError(f"Original Git repository no longer exists: {repo_root}")

    state = run_git_bytes(
        [
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored",
            "--ignore-submodules=none",
        ],
        worktree,
    )
    head = run_git(["rev-parse", "--verify", "HEAD^{commit}"], worktree)
    base = meta.get("base_head_sha")
    if state.returncode != 0 or head.returncode != 0 or not head.stdout.strip() or not base:
        raise ValueError(f"Cannot verify worktree contents and original HEAD; kept {worktree}.")

    if (state.stdout or head.stdout.strip() != base) and not discard_changes:
        raise ValueError(
            f"Worktree contains modified/untracked/ignored files or moved HEAD; kept {worktree}. "
            "Preserve needed changes and obtain approval before using --discard-worktree-changes."
        )
    flags = ["--force"] if discard_changes else []
    proc = run_git(["worktree", "remove", *flags, "--", str(worktree)], repo_root)
    if proc.returncode != 0 or worktree.exists():
        raise ValueError(
            f"Git did not remove worktree {worktree}: {proc.stderr.strip()}. No recursive deletion attempted."
        )


def cmd_cleanup(args: argparse.Namespace) -> int:
    try:
        run_dir, meta = load_task_meta(args.task)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    removed_worktree = False
    warnings: list[str] = []
    cleanup_failed = False
    tombstone_dir: Path | None = None

    try:
        with task_lock(run_dir):
            _, meta = load_task_meta(args.task)
            if meta.get("worktree_path"):
                try:
                    remove_task_worktree(
                        args.task, meta, discard_changes=args.discard_worktree_changes
                    )
                except (OSError, TypeError, ValueError) as exc:
                    cleanup_failed = True
                    warnings.append(str(exc))
                else:
                    removed_worktree = True
                    meta["worktree_cleaned"] = True
                    meta["updated_at"] = now_utc_iso()
                    write_json_atomic(run_dir / "meta.json", meta)

            if args.purge:
                if cleanup_failed:
                    warnings.append(
                        "Skipped --purge of run_dir because worktree cleanup failed (kept meta.json for recovery)."
                    )
                else:
                    runs_root = get_runs_dir().resolve()
                    if run_dir.resolve().parent != runs_root:
                        cleanup_failed = True
                        warnings.append(f"Refused to purge directory outside runs root: {run_dir}")
                    else:
                        # Atomically detach run_dir while still holding task_lock so no concurrent resume can race
                        tombstone_dir = runs_root / f".purging-{secrets.token_hex(6)}"
                        run_dir.rename(tombstone_dir)
    except (RuntimeError, KeyError, ValueError, TypeError, OSError) as exc:
        print_json({"status": "error", "error": str(exc)})
        return 2

    purged = False
    if tombstone_dir is not None:
        _rmtree_safe(tombstone_dir)
        purged = not tombstone_dir.exists() and not run_dir.exists()
        if not purged:
            cleanup_failed = True
            warnings.append(f"Purge tombstone still exists after cleanup: {tombstone_dir}")

    status = "error" if cleanup_failed else "ok"
    print_json(
        {
            "task_id": args.task,
            "status": status,
            "removed_worktree": removed_worktree,
            "purged_run_dir": purged,
            "warnings": warnings,
        }
    )
    return 0 if status == "ok" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relay.py",
        description="Unified local CLI relay for mk-agent-delegate (grok, codex, claude, agy).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser(
        "doctor", help="Check available worker CLIs, user config, and recursion guard."
    )
    p_doc.add_argument(
        "--no-probe", action="store_true", help="Skip running --version on discovered binaries."
    )
    p_doc.set_defaults(func=cmd_doctor)

    p_cfg = sub.add_parser(
        "config", help="View or manage user agent whitelist, priority, and defaults (config.jsonc)."
    )
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True)
    p_cfg_show = cfg_sub.add_parser(
        "show", help="Show active configuration and effective priority order."
    )
    p_cfg_show.set_defaults(func=cmd_config)

    p_cfg_set = cfg_sub.add_parser(
        "set", help="Create or update user configuration (config.jsonc with Chinese comments)."
    )
    p_cfg_set.add_argument(
        "--use-defaults",
        action="store_true",
        help="Start from built-in defaults (grok, claude, codex, agy).",
    )
    p_cfg_set.add_argument(
        "--enabled", help="Comma-separated enabled agents whitelist (e.g. grok,claude,agy)."
    )
    p_cfg_set.add_argument("--enable", help="Comma-separated agents to enable and add to priority.")
    p_cfg_set.add_argument(
        "--disable", help="Comma-separated agents to disable and remove from priority."
    )
    p_cfg_set.add_argument(
        "--priority",
        help="Comma-separated default agent priority order (e.g. grok,claude,codex,agy).",
    )
    p_cfg_set.add_argument(
        "--ro-priority", help="Comma-separated priority order for --mode ro, or 'none' to clear."
    )
    p_cfg_set.add_argument(
        "--default-transport", choices=("cli",), help="Default transport (CLI only)."
    )
    p_cfg_set.add_argument(
        "--agent-default",
        choices=SUPPORTED_AGENTS,
        help="Target agent for per-agent default updates.",
    )
    p_cfg_set.add_argument(
        "--transport",
        choices=("cli", "default"),
        help="Per-agent default transport ('default' clears).",
    )
    p_cfg_set.add_argument(
        "--ro-transport",
        choices=("acp", "cli", "default"),
        help="Per-agent read-only transport; ACP requires a supported native agent.",
    )
    p_cfg_set.add_argument(
        "--acp-auth",
        choices=ACP_AUTH_MODES,
        help="Grok ACP auth source: inherited env (default) or read-only local login.",
    )
    p_cfg_set.add_argument("--model", help="Per-agent default model (or 'none' to clear).")
    p_cfg_set.add_argument(
        "--env-allowlist",
        help="Replace extra environment variable names for one agent (CSV; empty clears).",
    )
    p_cfg_set.add_argument(
        "--effort", help="Per-agent default reasoning effort (or 'none' to clear)."
    )
    p_cfg_set.add_argument(
        "--max-turns", help="Per-agent default max turns for grok (or 'none' to clear)."
    )
    p_cfg_set.add_argument(
        "--max-budget-usd", help="Per-agent default USD budget for claude (or 'none' to clear)."
    )
    p_cfg_set.set_defaults(func=cmd_config)

    p_cfg_reset = cfg_sub.add_parser(
        "reset", help="Delete user config file and revert to built-in defaults."
    )
    p_cfg_reset.set_defaults(func=cmd_config)

    p_run = sub.add_parser("run", help="Run a new delegated task.")
    p_run.add_argument(
        "--agent",
        default="auto",
        choices=("auto", *SUPPORTED_AGENTS),
        help="Target worker CLI or 'auto' to pick by configured priority (default: auto).",
    )
    p_run.add_argument(
        "--mode", default="ro", choices=SUPPORTED_MODES, help="Permission boundary (default: ro)."
    )
    p_run.add_argument(
        "--transport",
        default=None,
        choices=SUPPORTED_TRANSPORTS,
        help="Execution transport override (ACP: explicit opt-in on macOS, read-only).",
    )
    p_run.add_argument(
        "--allow-disabled",
        action="store_true",
        help="Allow invoking an agent disabled in user config.",
    )
    p_run.add_argument("--cwd", required=True, help="Target project working directory.")
    p_run.add_argument("--brief", help="Path to brief markdown file, or '-' for stdin.")
    p_run.add_argument(
        "--prompt", help="Short inline prompt (prefer --brief for multi-line briefs)."
    )
    p_run.add_argument(
        "--worktree", action="store_true", help="Isolate worker inside a managed git worktree."
    )
    p_run.add_argument(
        "--base-ref", default="HEAD", help="Git ref for --worktree base (default: HEAD)."
    )
    p_run.add_argument("--task-id", help="Optional explicit task ID.")
    p_run.add_argument("--model", help="Optional model override.")
    p_run.add_argument("--effort", help="Optional reasoning effort override.")
    p_run.add_argument("--max-turns", type=int, help="Optional turn limit (supported by grok).")
    p_run.add_argument(
        "--max-budget-usd", type=float, help="Optional USD cap (supported by claude)."
    )
    p_run.add_argument(
        "--allowed-tools", help="Optional tool allowlist override/extension (ignored in ro mode)."
    )
    p_run.add_argument(
        "--timeout", type=int, default=600, help="Timeout in seconds (default: 600)."
    )
    p_run.set_defaults(func=cmd_run)

    p_res = sub.add_parser("resume", help="Resume an existing task session.")
    p_res.add_argument("--task", required=True, help="Existing task_id to resume.")
    p_res.add_argument("--brief", help="Path to follow-up brief file, or '-' for stdin.")
    p_res.add_argument("--prompt", help="Short inline follow-up prompt.")
    p_res.add_argument("--mode", choices=SUPPORTED_MODES, help="Optional permission mode override.")
    p_res.add_argument("--session-id", help="Optional explicit session_id override.")
    p_res.add_argument("--model", help="Optional model override.")
    p_res.add_argument("--effort", help="Optional reasoning effort override.")
    p_res.add_argument("--max-turns", type=int, help="Optional turn limit (grok).")
    p_res.add_argument("--max-budget-usd", type=float, help="Optional USD cap (claude).")
    p_res.add_argument(
        "--allowed-tools", help="Optional tool allowlist override/extension (ignored in ro mode)."
    )
    p_res.add_argument(
        "--timeout", type=int, default=600, help="Timeout in seconds (default: 600)."
    )
    p_res.add_argument(
        "--allow-disabled",
        action="store_true",
        help="Allow resuming a task whose agent is currently disabled.",
    )
    p_res.set_defaults(func=cmd_resume)

    p_ins = sub.add_parser(
        "inspect", help="Inspect a task result, diff, full message, ACP events, or log tail."
    )
    p_ins.add_argument("--task", required=True, help="Target task_id.")
    p_ins.add_argument("--diff", action="store_true", help="Print diff.patch.")
    p_ins.add_argument(
        "--events", action="store_true", help="Print ACP JSONL event stream for a turn."
    )
    p_ins.add_argument(
        "--full-message", action="store_true", help="Print full extracted last message."
    )
    p_ins.add_argument("--tail", type=int, help="Print last N lines of stdout and stderr logs.")
    p_ins.add_argument("--turn", type=int, help="Specific turn number (default: latest).")
    p_ins.set_defaults(func=cmd_inspect)

    p_ls = sub.add_parser("list", help="List recent delegated tasks.")
    p_ls.add_argument("--limit", type=int, default=20, help="Maximum tasks to list (default: 20).")
    p_ls.set_defaults(func=cmd_list)

    p_cln = sub.add_parser("cleanup", help="Remove managed git worktree for a task.")
    p_cln.add_argument("--task", required=True, help="Target task_id.")
    p_cln.add_argument(
        "--purge", action="store_true", help="Also delete run logs and metadata directory."
    )
    p_cln.add_argument(
        "--discard-worktree-changes",
        action="store_true",
        help="Authorize removal even with local changes or moved HEAD (after preserving required data).",
    )
    p_cln.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
