"""Retained ACP protocol and process helpers.

The vault release does not ship an ACP process launcher. Permission evaluation only
interprets protocol messages; it does not isolate an adapter process.
"""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

ACP_PROTOCOL_VERSION = 1

DANGEROUS_GIT_PATTERNS = (
    re.compile(r"\bgit\b[^\n;&|]*\bpush\b", re.IGNORECASE),
    re.compile(r"\bgit\b[^\n;&|]*\bcommit\b", re.IGNORECASE),
    re.compile(r"\bgit\b[^\n;&|]*\breset\b[^\n;&|]*--hard\b", re.IGNORECASE),
)

SHELL_WRAPPERS = frozenset({"env", "sudo", "command", "exec", "nohup", "time", "timeout"})
GIT_FLAGS_WITH_VALUE = frozenset(
    {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)

READ_ONLY_TOOL_KINDS = frozenset({"read", "search", "think", "fetch"})
FILE_MUTATING_TOOL_KINDS = frozenset(
    {"edit", "delete", "move", "write", "patch", "create", "apply_patch"}
)
NON_EXEC_TOOL_KINDS = READ_ONLY_TOOL_KINDS | FILE_MUTATING_TOOL_KINDS
RO_ACP_MODE_IDS = ("plan", "read-only", "read_only", "readonly", "ask")
WRITABLE_ACP_MODE_PREFS = ("default", "code", "edit", "agent", "auto", "build", "write")

PATH_FIELD_KEYS = frozenset(
    {
        "path",
        "file_path",
        "filePath",
        "file",
        "filename",
        "fileName",
        "target",
        "target_file",
        "targetFile",
        "destination",
        "dest",
        "src",
        "source",
        "new_path",
        "old_path",
        "newPath",
        "oldPath",
        "cwd",
        "workdir",
        "working_directory",
        "workingDirectory",
        "directory",
        "dir",
        "folder",
        "root",
        "uri",
        "file_uri",
        "fileUri",
    }
)
PATH_LIST_KEYS = frozenset({"paths", "files", "edits", "changes", "targets", "locations"})
EXEC_PRIMARY_KEYS = frozenset(
    {"command", "cmd", "program", "executable", "bin", "bash", "shell", "script", "input"}
)
CMD_ARGS_KEYS = frozenset({"args", "arguments", "argv"})


def _path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def _normalize_shell_text(text: str) -> str:
    # POSIX shell line continuation (`\` + newline) joins tokens with zero width (`gi\\\nt` -> `git`).
    joined = re.sub(r"\\\r?\n", "", text)
    return re.sub(r"['\"\\]", "", joined)


def _split_shell_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    cur: list[str] = []
    sep_re = re.compile(r"(;|&&|\|\||\||&|\n)")
    for tok in tokens:
        if tok in (";", "&&", "||", "|", "&", "\n"):
            if cur:
                segments.append(cur)
                cur = []
            continue
        # Only split unquoted bare separators; keep quoted tokens containing `;` intact!
        if sep_re.fullmatch(tok):
            if cur:
                segments.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})


def _segment_has_dangerous_git(segment: list[str], *, _depth: int = 0) -> bool:
    i = 0
    n = len(segment)
    # Skip leading env assignments (FOO=bar) and wrapper binaries (env, sudo, command, etc.)
    while i < n:
        tok = segment[i]
        if (
            "=" in tok
            and not tok.startswith("-")
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok)
        ):
            i += 1
            continue
        base = os.path.basename(tok).lower()
        if base in SHELL_WRAPPERS:
            i += 1
            while i < n and segment[i].startswith("-"):
                flag = segment[i]
                i += 1
                if flag in ("-u", "-C", "-S") and i < n:
                    i += 1
            continue
        break
    if i >= n:
        return False
    exe = os.path.basename(segment[i]).lower()
    if exe in SHELL_INTERPRETERS and _depth < 2:
        # Unwrap `sh -c "..."` / `bash -lc "..."` nested scripts
        j = i + 1
        while j < n and segment[j].startswith("-"):
            flag = segment[j]
            j += 1
            if "c" in flag[1:] and not flag.startswith("--"):
                if j < n and _contains_dangerous_git([segment[j]], _depth=_depth + 1):
                    return True
                break
        return False
    if exe not in ("git", "git.exe"):
        return False
    # Walk git global flags to find the subcommand
    j = i + 1
    while j < n and segment[j].startswith("-"):
        flag = segment[j]
        j += 1
        if flag in GIT_FLAGS_WITH_VALUE and j < n:
            j += 1
    if j >= n:
        return False
    subcmd = segment[j].lower()
    if subcmd in ("push", "commit"):
        return True
    if subcmd == "reset":
        rest = [t.lower() for t in segment[j + 1 :]]
        if "--hard" in rest:
            return True
    return False


def _contains_dangerous_git(raw_cmd_chunks: list[str], *, _depth: int = 0) -> bool:
    for chunk in raw_cmd_chunks:
        # Join POSIX line continuations before tokenizing (`gi\\\nt push` -> `git push`)
        joined = re.sub(r"\\\r?\n", "", chunk)
        # 1. Tokenized check (respects shell quoting so `git -c alias.x='a;b' push` stays one segment!)
        try:
            lex = shlex.shlex(joined, posix=True, punctuation_chars=";|&")
            lex.whitespace = " \t\r"
            lex.wordchars += "/.-:=+@~$"
            tokens = list(lex)
            for seg in _split_shell_segments(tokens):
                if _segment_has_dangerous_git(seg, _depth=_depth):
                    return True
        except ValueError:
            pass
        # 2. Fallback regex on quote/backslash-stripped lines (catches unclosed quotes or embedded shell strings)
        norm = _normalize_shell_text(chunk)
        for pat in DANGEROUS_GIT_PATTERNS:
            if pat.search(norm):
                return True
    return False


def _collect_command_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
        return
    if isinstance(obj, list):
        if obj and all(isinstance(x, (str, int, float)) for x in obj):
            joined = " ".join(str(x) for x in obj).strip()
            if joined:
                out.append(joined)
        else:
            for item in obj:
                _collect_command_strings(item, out)
        return
    if not isinstance(obj, dict):
        return

    cmd_parts: list[str] = []
    handled_keys: set[str] = set()
    for k in EXEC_PRIMARY_KEYS:
        if k not in obj:
            continue
        v = obj[k]
        if isinstance(v, str) and v.strip():
            cmd_parts.append(v.strip())
            handled_keys.add(k)
        elif isinstance(v, list) and all(isinstance(x, (str, int, float)) for x in v):
            joined = " ".join(str(x) for x in v).strip()
            if joined:
                cmd_parts.append(joined)
            handled_keys.add(k)
        # Note: dict-typed `command` (e.g. {"command": {"bin": "git", "args": ["push"]}}) is NOT added
        # to handled_keys so we recurse into it below!

    for k in CMD_ARGS_KEYS:
        if k not in obj:
            continue
        v = obj[k]
        if isinstance(v, str) and v.strip():
            cmd_parts.append(v.strip())
            handled_keys.add(k)
        elif isinstance(v, list) and all(isinstance(x, (str, int, float)) for x in v):
            joined = " ".join(str(x) for x in v).strip()
            if joined:
                cmd_parts.append(joined)
            handled_keys.add(k)

    if cmd_parts:
        out.append(" ".join(cmd_parts))

    for k, v in obj.items():
        if k in handled_keys:
            continue
        if isinstance(v, (dict, list)) or k in EXEC_PRIMARY_KEYS or k in CMD_ARGS_KEYS:
            _collect_command_strings(v, out)


def _extract_command_chunks(tool_call: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    title = tool_call.get("title")
    if isinstance(title, str) and title.strip():
        parts.append(title)
    raw_input = tool_call.get("rawInput")
    if raw_input is not None:
        _collect_command_strings(raw_input, parts)
    return parts


def _collect_paths_from_list(items: list[Any], out: list[str]) -> None:
    for item in items:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, list):
            _collect_paths_from_list(item, out)
        elif isinstance(item, dict):
            _collect_paths_recursive(item, out)


def _collect_paths_recursive(obj: Any, out: list[str]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _collect_paths_recursive(item, out)
        return
    if not isinstance(obj, dict):
        return
    for k, v in obj.items():
        if k in PATH_FIELD_KEYS and isinstance(v, str) and v.strip():
            out.append(v.strip())
        elif k in PATH_LIST_KEYS:
            if isinstance(v, list):
                _collect_paths_from_list(v, out)
            elif isinstance(v, dict):
                _collect_paths_recursive(v, out)
        elif isinstance(v, (dict, list)):
            _collect_paths_recursive(v, out)


def _extract_target_paths(tool_call: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        _collect_paths_from_list(locations, paths)
    content = tool_call.get("content")
    if content is not None:
        _collect_paths_recursive(content, paths)
    raw_input = tool_call.get("rawInput")
    if raw_input is not None:
        _collect_paths_recursive(raw_input, paths)
    seen: set[str] = set()
    unique: list[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def _resolve_candidate_path(raw_p: str, effective_cwd: Path) -> Path | None:
    """Resolve candidate path with `file://` URI & tilde handling; fail closed on unexpandable/remote paths."""
    if not raw_p or "\x00" in raw_p:
        return None
    # Reject unexpanded shell variable paths like `$HOME/.bashrc` or `${HOME}/x`
    if re.search(r"\$[A-Za-z_{]", raw_p):
        return None
    # Handle URI schemes (`file:///etc/passwd` or RFC 8089 `file:/etc/passwd`, reject non-file schemes)
    if "://" in raw_p or raw_p.lower().startswith("file:"):
        parsed = urlparse(raw_p)
        if parsed.scheme.lower() != "file":
            return None
        if parsed.netloc and parsed.netloc.lower() not in ("localhost", ""):
            return None
        raw_p = url2pathname(parsed.path)
        if not raw_p:
            return None
    if raw_p.startswith("~"):
        if raw_p != "~" and not raw_p.startswith(("~/", "~\\")):
            return None
        try:
            return Path(raw_p).expanduser()
        except RuntimeError:
            return None
    p = Path(raw_p)
    return p if p.is_absolute() else (effective_cwd / p)


def evaluate_permission(
    params: dict[str, Any],
    mode: str,
    effective_cwd: Path,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Decide whether to allow or reject an ACP `session/request_permission` callback.
    Returns (allowed, reason, response_result_dict).
    """
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    kind = str(tool_call.get("kind") or "").strip().lower()
    title = str(tool_call.get("title") or "").strip()
    options = params.get("options") if isinstance(params.get("options"), list) else []

    # 1. Mode `ro`: strictly read-only kinds only
    if mode == "ro":
        if kind in READ_ONLY_TOOL_KINDS:
            return (
                True,
                f"Allowed read-only tool kind `{kind}` in `ro` mode",
                _build_permission_outcome(options, allow=True),
            )
        return (
            False,
            f"Rejected tool kind `{kind or 'unknown'}` in `ro` mode",
            _build_permission_outcome(options, allow=False),
        )

    if mode not in ("edit", "auto"):
        return (
            False,
            f"Rejected unknown mode `{mode}`",
            _build_permission_outcome(options, allow=False),
        )

    # 2a. Git mutation guardrails for executable / unknown kinds (never false-block read/edit titles)
    if kind not in NON_EXEC_TOOL_KINDS:
        cmd_chunks = _extract_command_chunks(tool_call)
        if _contains_dangerous_git(cmd_chunks):
            return (
                False,
                f"Blocked git mutation command by guardrail ({title or kind or 'execute'})",
                _build_permission_outcome(options, allow=False),
            )

    # 2b. Path containment for all non-read-only kinds (including `execute` with `cwd`, `other`, `""`)
    if kind not in READ_ONLY_TOOL_KINDS:
        target_paths = _extract_target_paths(tool_call)
        # Fail closed on missing paths for every non-read-only kind except explicit `execute`
        if kind != "execute" and not target_paths:
            return (
                False,
                f"Rejected tool kind `{kind or 'unknown'}` with no verifiable target path (fail-closed)",
                _build_permission_outcome(options, allow=False),
            )
        for raw_p in target_paths:
            resolved = _resolve_candidate_path(raw_p, effective_cwd)
            if resolved is None or not _path_within(resolved, effective_cwd):
                return (
                    False,
                    f"Blocked file operation outside assigned cwd: {raw_p}",
                    _build_permission_outcome(options, allow=False),
                )

    return (
        True,
        f"Allowed `{kind or 'tool'}` in `{mode}` mode",
        _build_permission_outcome(options, allow=True),
    )


def _build_permission_outcome(options: list[Any], *, allow: bool) -> dict[str, Any]:
    """
    Choose ONLY single-use permission options (`allow_once` / `reject_once`).
    Never select `allow_always` / session-wide allows or `reject_always`.
    """
    target_kind = "allow_once" if allow else "reject_once"
    for opt in options:
        if not isinstance(opt, dict):
            continue
        if opt.get("kind") == target_kind:
            opt_id = opt.get("optionId") or opt.get("id")
            if isinstance(opt_id, str) and opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    if not allow:
        return {"outcome": {"outcome": "cancelled"}}
    blocked_tokens = frozenset(
        {
            "always",
            "disallow",
            "disallowed",
            "deny",
            "denied",
            "reject",
            "rejected",
            "never",
            "not",
            "session",
            "all",
            "forever",
            "permanent",
            "remember",
        }
    )
    allowed_tokens = frozenset({"allow", "approve", "proceed", "once"})
    for opt in options:
        if not isinstance(opt, dict):
            continue
        opt_kind = str(opt.get("kind") or "").lower()
        if opt_kind and opt_kind != "allow_once":
            continue
        opt_id = opt.get("optionId") or opt.get("id")
        if not isinstance(opt_id, str) or not opt_id:
            continue
        combined_label = f"{opt.get('name') or ''} {opt_id}".lower()
        tokens = set(re.findall(r"[a-z0-9]+", combined_label))
        if tokens & blocked_tokens:
            continue
        if tokens & allowed_tokens:
            return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    return {"outcome": {"outcome": "cancelled"}}


def _extract_chunk_text(update: dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") in ("text", "output_text") and isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("text"), str):
            return content["text"]
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    delta = update.get("delta") or update.get("text")
    if isinstance(delta, str):
        return delta
    return ""


def _is_auth_error(err_obj: Any) -> bool:
    if isinstance(err_obj, dict):
        if err_obj.get("code") == -32000:
            return True
        msg = str(err_obj.get("message") or "").lower()
        return any(
            tok in msg for tok in ("auth", "unauthenticated", "login", "token", "credential")
        )
    return False


def _pick_target_mode_id(session_result: dict[str, Any], target_mode: str) -> str | None:
    """Negotiate `session/set_mode` for `ro` (into plan/read-only) and `edit`/`auto` (out of plan/read-only)."""
    modes_obj = session_result.get("modes")
    if not isinstance(modes_obj, dict):
        return None
    current = str(modes_obj.get("currentModeId") or "").lower()
    available = modes_obj.get("availableModes")
    if not isinstance(available, list):
        return None

    if target_mode == "ro":
        for preferred in RO_ACP_MODE_IDS:
            for item in available:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "")
                if mid.lower() == preferred:
                    return None if mid.lower() == current else mid
        return None

    # For `edit` / `auto`: if session is currently stuck in a read-only/plan mode, switch back to writable
    if current in RO_ACP_MODE_IDS:
        for preferred in WRITABLE_ACP_MODE_PREFS:
            for item in available:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "")
                if mid.lower() == preferred:
                    return mid
        for item in available:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "")
            if mid and mid.lower() not in RO_ACP_MODE_IDS:
                return mid
    return None


def _terminate_proc_tree(proc: subprocess.Popen[Any], pgid: int | None = None) -> None:
    if os.name == "nt":
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
    elif hasattr(os, "killpg"):
        target_pgid = pgid if pgid is not None else proc.pid
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except OSError:
            pass
    else:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass


def _kill_proc_tree(proc: subprocess.Popen[Any], pgid: int | None = None) -> None:
    if os.name == "nt":
        if proc.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
    elif hasattr(os, "killpg"):
        target_pgid = pgid if pgid is not None else proc.pid
        try:
            os.killpg(target_pgid, signal.SIGKILL)
        except OSError:
            pass
    else:
        if proc.poll() is not None:
            return
        try:
            proc.kill()
        except OSError:
            pass
