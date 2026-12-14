#!/usr/bin/env python3
"""Inspect, inject, update, or remove the mk-intent-purifier managed rule block."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SKILL_NAME = "mk-intent-purifier"
RULE_VERSION = "0.1.0"
BEGIN_PREFIX = f"<!-- {SKILL_NAME}:begin"
BEGIN_RE = re.compile(
    r"^<!--\s*mk-intent-purifier:begin(?:\s+v([0-9]+\.[0-9]+\.[0-9]+))?\s*-->[ \t]*$",
    re.MULTILINE,
)
END_RE = re.compile(r"^<!--\s*mk-intent-purifier:end\s*-->[ \t]*$", re.MULTILINE)
ANY_MARKER_RE = re.compile(r"<!--\s*mk-intent-purifier:(?:begin|end)\b[^>]*-->")
AT_AGENTS_RE = re.compile(r"^@AGENTS\.md[ \t]*$", re.MULTILINE)
GLOSSARY_LINE_RE = re.compile(r"^- \*\*项目统一语言\*\*：优先对齐 `([^`\r\n]+)` ", re.MULTILINE)
AMBIGUOUS_LINE_RE = re.compile(
    r"^- \*\*歧义裸词红线\*\*：(.+?)（指代不明时前置复述先消歧确认，严禁盲猜或裸用）。[ \t]*$",
    re.MULTILINE,
)

TARGET_FILES: dict[str, str] = {
    "shared": "AGENTS.md",
    "local-codex": "AGENTS.override.md",
    "local-claude": "CLAUDE.local.md",
    "local-antigravity": ".agents/rules/mk-intent-purifier.md",
    "local-cursor": ".cursor/rules/mk-intent-purifier.mdc",
}
DEDICATED_TARGETS = frozenset({"local-antigravity", "local-cursor"})
FORBIDDEN_HOME_SUBDIRS = frozenset(
    {
        ".agents",
        ".atkits",
        ".claude",
        ".codex",
        ".config",
        ".copilot",
        ".cursor",
        ".gemini",
        ".opencode",
        ".pi",
    }
)
MAX_AMBIGUOUS_NOTE_LEN = 300

CURSOR_FRONTMATTER = (
    "---\n"
    "description: 沟通意图去噪、专业术语纯化与项目统一领域语言消歧规范\n"
    "alwaysApply: true\n"
    "---\n"
)

GLOSSARY_TEMPLATE = """# 项目统一领域语言词表（Ubiquitous Language）

> 本文件是项目核心概念、角色划分与代码命名的单一事实来源。
> 规则：方案讨论、需求复述、文档编写与新增代码标识符均以本表为准；未经确认的临时口语不自动写入本表。

## 一、 歧义裸词消歧表（禁止裸用）

当需求或讨论中出现以下高频多义裸词、且上下文无法唯一判定具体子类型时，必须先消歧确认再执行，不在边界模块中继续使用裸词命名。

| 歧义裸词 | 必须拆分的标准术语（代码标识符） | 消歧判断问题 |
| :--- | :--- | :--- |
| 示例：`agent`（按实际项目替换或增补） | `主控代理 (MainAgent)` / `子代理 (SubAgent)` / `工具代理 (ToolAgent)` | 该角色负责顶层会话编排、独立上下文执行简报，还是作为单个工具 Schema 被调用？ |

## 二、 领域标准术语与口语映射表

| 项目标准术语 | 代码标识符（唯一命名） | 职责边界（是什么 / 不是什么） | 代码锚点 & 禁用口语/裸词 |
| :--- | :--- | :--- | :--- |
| 主控代理（示例条目，按项目实际修改） | `MainAgent` | 面向用户接收意图、拆解任务并验收结果；不直接执行底层子循环 | `src/`；禁裸用 `agent`、“大管家”、“主脑” |
"""


class RuleManageError(ValueError):
    """Raised when a project rule inspection or mutation violates safety constraints."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _emit(payload: dict[str, Any], *, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=stream)


def _validate_project_root(raw_root: Path) -> Path:
    if not raw_root.exists():
        raise RuleManageError("missing_project_root", f"项目根目录不存在：{raw_root}")
    if raw_root.is_symlink():
        raise RuleManageError("symlink_project_root", f"拒绝使用符号链接作为项目根目录：{raw_root}")
    if not raw_root.is_dir():
        raise RuleManageError("invalid_project_root", f"项目根路径不是目录：{raw_root}")

    resolved = raw_root.resolve()
    if resolved == Path(resolved.anchor):
        raise RuleManageError("filesystem_root_forbidden", "拒绝在文件系统根目录执行规则注入")

    home_candidates: set[Path] = set()
    for env_key in ("HOME", "USERPROFILE"):
        raw_home = os.environ.get(env_key)
        if raw_home:
            try:
                home_candidates.add(Path(raw_home).expanduser().resolve())
            except OSError:
                continue
    try:
        home_candidates.add(Path.home().resolve())
    except OSError:
        pass

    for home in home_candidates:
        if resolved == home:
            raise RuleManageError("home_root_forbidden", "拒绝将用户主目录当作项目根目录写入")
        for subdir in FORBIDDEN_HOME_SUBDIRS:
            user_cfg = (home / subdir).resolve()
            if resolved == user_cfg or resolved.is_relative_to(user_cfg):
                raise RuleManageError(
                    "user_config_dir_forbidden",
                    f"拒绝写入用户级全局配置目录：{resolved}",
                )
    return resolved


def _validate_relative_project_path(
    project_root: Path,
    rel_path: str,
    *,
    require_md: bool = False,
) -> tuple[str, Path]:
    cleaned = rel_path.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        raise RuleManageError("invalid_relative_path", "相对路径不能为空或包含换行符")
    if "\\" in cleaned or "<!--" in cleaned or "-->" in cleaned or "`" in cleaned:
        raise RuleManageError("invalid_relative_path", f"相对路径包含非法字符：{rel_path!r}")
    candidate = Path(cleaned)
    if candidate.is_absolute() or candidate.anchor or ".." in candidate.parts:
        raise RuleManageError("path_traversal_forbidden", f"路径必须位于项目根目录内：{rel_path!r}")
    if require_md and candidate.suffix.lower() not in {".md", ".mdc"}:
        raise RuleManageError(
            "invalid_markdown_suffix", f"词表路径必须为 Markdown 文件：{rel_path!r}"
        )

    current = project_root
    for part in candidate.parts:
        current = current / part
        if current.exists() and current.is_symlink():
            raise RuleManageError(
                "symlink_target_forbidden", f"拒绝穿透项目内的符号链接：{current}"
            )
        if current.is_symlink():
            raise RuleManageError("symlink_target_forbidden", f"拒绝操作符号链接路径：{current}")

    resolved = (project_root / candidate).resolve()
    if resolved == project_root or not resolved.is_relative_to(project_root):
        raise RuleManageError("path_escape_forbidden", f"目标路径逃逸出项目根目录：{rel_path!r}")
    return candidate.as_posix(), project_root / candidate


def _validate_ambiguous_note(note: str | None) -> str | None:
    if note is None:
        return None
    cleaned = note.strip()
    if not cleaned:
        return None
    if "\n" in cleaned or "\r" in cleaned:
        raise RuleManageError(
            "invalid_ambiguous_note", "歧义裸词说明必须为单行文本，不能包含换行符"
        )
    if "<!--" in cleaned or "-->" in cleaned:
        raise RuleManageError("invalid_ambiguous_note", "歧义裸词说明不能包含 HTML 注释定界符")
    if len(cleaned) > MAX_AMBIGUOUS_NOTE_LEN:
        raise RuleManageError(
            "ambiguous_note_too_long",
            f"歧义裸词说明过长（上限 {MAX_AMBIGUOUS_NOTE_LEN} 字符，请将详细条目写入领域词表）",
        )
    return cleaned


def _read_utf8_file(path: Path) -> str:
    if not path.exists():
        return ""
    if path.is_symlink():
        raise RuleManageError("symlink_target_forbidden", f"拒绝读取符号链接文件：{path}")
    if not path.is_file():
        raise RuleManageError("target_not_regular_file", f"目标路径不是普通文件：{path}")
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise RuleManageError("binary_file_forbidden", f"目标文件包含二进制字节，拒绝修改：{path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuleManageError(
            "non_utf8_file", f"目标文件不是 UTF-8 编码，拒绝修改：{path}"
        ) from exc


def _atomic_write_utf8(path: Path, content: str) -> None:
    if path.exists() and path.is_symlink():
        raise RuleManageError("symlink_target_forbidden", f"拒绝覆盖符号链接文件：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if path.exists():
            mode = path.stat().st_mode & 0o777
            os.chmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def build_managed_block(
    *,
    glossary_rel_path: str | None = None,
    ambiguous_note: str | None = None,
) -> str:
    lines = [
        f"<!-- {SKILL_NAME}:begin v{RULE_VERSION} -->",
        "## 沟通去噪与领域语言纯化",
        "",
        "- 当输入含跨领域比喻、口语代称、一词多义或边界模糊时（已明确无歧义的常规开发指令不触发）：",
        "  1. **前置专业复述**：开头剥离表层比喻，优先用本项目统一领域语言（次选目标学科标准术语）复述核心意图供核对；遇到指代不明的多义词或单轮 ≥3 个重度模糊比喻时，先消歧确认再执行。",
        "  2. **正文首次桥接，后续纯化**：概念首次出现写 `标准术语（用户原词）`，后续全文与新增代码标识符一律只用标准术语，不顺着口语比喻展开，也不误矫成熟工程术语。",
        "  3. **结尾术语沉淀**：仅当本轮使用了非专业替代词或新界定了项目概念时，末尾极简附 `原词 → 标准术语` 对照。",
    ]
    if glossary_rel_path:
        lines.append(
            f"- **项目统一语言**：优先对齐 `{glossary_rel_path}` 中的标准术语、代码标识符与职责边界；新增或修订词表条目须经确认后再写入。"
        )
    if ambiguous_note:
        lines.append(
            f"- **歧义裸词红线**：{ambiguous_note}（指代不明时前置复述先消歧确认，严禁盲猜或裸用）。"
        )
    lines.extend(
        [
            "- 若多轮口语试错已污染当前上下文，或需跨会话/派发子任务，调用 `mk-intent-purifier` 技能提纯零比喻执行简报并隔离上下文执行。",
            f"<!-- {SKILL_NAME}:end -->",
        ]
    )
    return "\n".join(lines)


def _locate_managed_block(text: str, label: str) -> tuple[tuple[int, int] | None, str | None]:
    normalized = text.replace("\r\n", "\n")
    all_markers = list(ANY_MARKER_RE.finditer(normalized))
    begins = list(BEGIN_RE.finditer(normalized))
    ends = list(END_RE.finditer(normalized))

    if not all_markers and not begins and not ends:
        return None, None
    if len(all_markers) != 2 or len(begins) != 1 or len(ends) != 1:
        raise RuleManageError(
            "corrupted_markers",
            f"{label} 中的 {SKILL_NAME} 受管注释标记不完整或重复，请先人工检查修复后再执行",
        )
    begin_match = begins[0]
    end_match = ends[0]
    if begin_match.start() >= end_match.start():
        raise RuleManageError(
            "corrupted_markers",
            f"{label} 中的 {SKILL_NAME} 起始与结束注释顺序异常，拒绝修改",
        )
    version = begin_match.group(1) or "unknown"
    return (begin_match.start(), end_match.end()), version


def _extract_existing_options(block_text: str) -> tuple[str | None, str | None]:
    glossary_match = GLOSSARY_LINE_RE.search(block_text)
    ambiguous_match = AMBIGUOUS_LINE_RE.search(block_text)
    glossary = glossary_match.group(1).strip() if glossary_match else None
    ambiguous = ambiguous_match.group(1).strip() if ambiguous_match else None
    return glossary, ambiguous


def _detect_newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _upsert_block_in_text(
    original_text: str,
    block: str,
    *,
    label: str,
    target: str,
    prepend_at_agents: bool = False,
) -> tuple[str, str]:
    newline = _detect_newline(original_text)
    normalized = original_text.replace("\r\n", "\n")
    span, _ = _locate_managed_block(normalized, label)

    if not normalized.strip():
        parts: list[str] = []
        if target == "local-cursor":
            parts.append(CURSOR_FRONTMATTER.rstrip("\n"))
        if prepend_at_agents:
            parts.append("@AGENTS.md")
        parts.append(block)
        updated = "\n\n".join(parts) + "\n"
        action = "created" if not original_text else "updated"
        return updated.replace("\n", newline), action

    if span is not None:
        start, end = span
        updated = normalized[:start] + block + normalized[end:]
        if prepend_at_agents and not AT_AGENTS_RE.search(updated):
            updated = "@AGENTS.md\n\n" + updated.lstrip("\n")
        if not updated.endswith("\n"):
            updated += "\n"
        action = "unchanged" if updated == normalized else "updated"
        return updated.replace("\n", newline), action

    working = normalized
    if prepend_at_agents and not AT_AGENTS_RE.search(working):
        working = "@AGENTS.md\n\n" + working.lstrip("\n")
    trimmed = working.rstrip("\n")
    updated = f"{trimmed}\n\n{block}\n"
    return updated.replace("\n", newline), "injected"


def _remove_block_from_text(original_text: str, *, label: str) -> tuple[str, bool]:
    newline = _detect_newline(original_text)
    normalized = original_text.replace("\r\n", "\n")
    span, _ = _locate_managed_block(normalized, label)
    if span is None:
        return original_text, False

    start, end = span
    before = normalized[:start].rstrip(" \t")
    after = normalized[end:].lstrip(" \t")
    if before.endswith("\n") and after.startswith("\n"):
        after = after.lstrip("\n")
        before = before.rstrip("\n")
        combined = f"{before}\n\n{after}" if before and after else (before or after)
    else:
        combined = (before + after).strip("\n")

    cleaned = combined.strip()
    if not cleaned:
        return "", True
    return (combined.strip("\n") + "\n").replace("\n", newline), True


def _is_effectively_empty_dedicated(target: str, content: str) -> bool:
    normalized = content.replace("\r\n", "\n").strip()
    if not normalized:
        return True
    return target == "local-cursor" and normalized == CURSOR_FRONTMATTER.strip()


def _find_claude_files(project_root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for rel in ("CLAUDE.md", ".claude/CLAUDE.md"):
        _, full = _validate_relative_project_path(project_root, rel)
        if full.exists():
            found.append((rel, full))
    return found


def _inspect_claude_shadowing(project_root: Path) -> dict[str, Any]:
    claude_files = _find_claude_files(project_root)
    if not claude_files:
        return {
            "exists": False,
            "files": [],
            "shadows_agents_md": False,
        }
    details: list[dict[str, Any]] = []
    any_unlinked = False
    for rel, full in claude_files:
        text = _read_utf8_file(full)
        imports_agents = bool(AT_AGENTS_RE.search(text.replace("\r\n", "\n")))
        span, version = _locate_managed_block(text, rel)
        has_block = span is not None
        if not imports_agents and not has_block:
            any_unlinked = True
        details.append(
            {
                "path": rel,
                "imports_agents_md": imports_agents,
                "has_managed_block": has_block,
                "managed_version": version,
            }
        )
    return {
        "exists": True,
        "files": details,
        "shadows_agents_md": any_unlinked,
    }


def _git_exclude_info(project_root: Path) -> tuple[str, Path | None]:
    git_entry = project_root / ".git"
    if not git_entry.exists():
        return "no_git_dir", None
    if git_entry.is_symlink():
        return "symlink_git_dir_skipped", None
    if git_entry.is_file():
        return "worktree_gitfile_skipped", None
    if not git_entry.is_dir():
        return "unsupported_git_entry", None
    info_dir = git_entry / "info"
    if info_dir.exists() and info_dir.is_symlink():
        return "symlink_git_info_skipped", None
    exclude_file = info_dir / "exclude"
    if exclude_file.exists() and exclude_file.is_symlink():
        return "symlink_git_exclude_skipped", None
    if not exclude_file.resolve().is_relative_to(project_root):
        return "escaped_git_exclude_skipped", None
    return "available", exclude_file


def _ensure_git_exclude(project_root: Path, rel_target: str) -> str:
    status, exclude_file = _git_exclude_info(project_root)
    if status != "available" or exclude_file is None:
        return status
    existing = _read_utf8_file(exclude_file) if exclude_file.exists() else ""
    newline = _detect_newline(existing) if existing else "\n"
    normalized = existing.replace("\r\n", "\n")
    entry = f"/{rel_target.lstrip('/')}"
    existing_lines = {line.strip() for line in normalized.splitlines()}
    if entry in existing_lines or rel_target in existing_lines:
        return "already_excluded"
    prefix = normalized.rstrip("\n")
    updated = f"{prefix}\n{entry}\n" if prefix else f"{entry}\n"
    _atomic_write_utf8(exclude_file, updated.replace("\n", newline))
    return "added"


def cmd_inspect(args: argparse.Namespace) -> int:
    project_root = _validate_project_root(args.project_root)
    rel_target = TARGET_FILES[args.target]
    rel_target, target_path = _validate_relative_project_path(project_root, rel_target)
    glossary_rel, glossary_path = _validate_relative_project_path(
        project_root,
        args.glossary,
        require_md=True,
    )

    exists = target_path.exists()
    text = _read_utf8_file(target_path) if exists else ""
    span, installed_version = _locate_managed_block(text, rel_target)
    inherited_glossary: str | None = None
    inherited_ambiguous: str | None = None
    if span is not None:
        normalized = text.replace("\r\n", "\n")
        inherited_glossary, inherited_ambiguous = _extract_existing_options(
            normalized[span[0] : span[1]]
        )

    agents_rel, agents_path = _validate_relative_project_path(project_root, "AGENTS.md")
    claude_info = _inspect_claude_shadowing(project_root)
    exclude_status, _ = _git_exclude_info(project_root)

    warnings: list[str] = []
    if args.target == "shared" and claude_info["shadows_agents_md"]:
        warnings.append(
            "检测到项目存在未导入 @AGENTS.md 的 CLAUDE.md；Claude Code 默认会忽略 AGENTS.md，"
            "建议在 CLAUDE.md 中添加 @AGENTS.md，或在 apply 时传入 --sync-claude。"
        )
    if args.target == "local-codex" and agents_path.exists():
        has_import = bool(AT_AGENTS_RE.search(text.replace("\r\n", "\n")))
        if not has_import:
            warnings.append(
                f"检测到项目已有 {agents_rel}；Codex 中 AGENTS.override.md 会替代同目录 AGENTS.md，"
                "apply 时将自动在顶部补齐 @AGENTS.md 以保留项目原有规则。"
            )

    _emit(
        {
            "ok": True,
            "project_root": str(project_root),
            "target": args.target,
            "target_file": rel_target,
            "target_exists": exists,
            "has_managed_block": span is not None,
            "installed_rule_version": installed_version,
            "latest_rule_version": RULE_VERSION,
            "inherited_glossary": inherited_glossary,
            "inherited_ambiguous_note": inherited_ambiguous,
            "glossary_candidate": glossary_rel,
            "glossary_exists": glossary_path.exists(),
            "agents_md_exists": agents_path.exists(),
            "claude_md": claude_info,
            "git_exclude_capability": exclude_status,
            "warnings": warnings,
        }
    )
    return 0


def cmd_render_block(args: argparse.Namespace) -> int:
    glossary_rel: str | None = None
    if args.with_glossary:
        cleaned = args.glossary.strip()
        if not cleaned or "\n" in cleaned or "\r" in cleaned or ".." in Path(cleaned).parts:
            raise RuleManageError("invalid_relative_path", f"无效的词表相对路径：{args.glossary!r}")
        if "\\" in cleaned or "<!--" in cleaned or "-->" in cleaned or "`" in cleaned:
            raise RuleManageError("invalid_relative_path", f"无效的词表相对路径：{args.glossary!r}")
        glossary_rel = Path(cleaned).as_posix()
    ambiguous_note = _validate_ambiguous_note(args.ambiguous_note)
    print(
        build_managed_block(
            glossary_rel_path=glossary_rel,
            ambiguous_note=ambiguous_note,
        )
    )
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise RuleManageError(
            "confirmation_required",
            "写入前必须先执行 inspect 预览并向用户确认，确认后传入 --confirm 执行写入",
        )
    if args.no_glossary and (args.with_glossary or args.init_glossary):
        raise RuleManageError(
            "conflicting_glossary_flags",
            "--no-glossary 不能与 --with-glossary 或 --init-glossary 同时使用",
        )
    if args.clear_ambiguous and args.ambiguous_note is not None:
        raise RuleManageError(
            "conflicting_ambiguous_flags",
            "--clear-ambiguous 不能与 --ambiguous-note 同时使用",
        )

    project_root = _validate_project_root(args.project_root)
    rel_target, target_path = _validate_relative_project_path(
        project_root,
        TARGET_FILES[args.target],
    )
    existing_text = _read_utf8_file(target_path) if target_path.exists() else ""
    span, _ = _locate_managed_block(existing_text, rel_target)

    inherited_glossary: str | None = None
    inherited_ambiguous: str | None = None
    if span is not None:
        normalized = existing_text.replace("\r\n", "\n")
        inherited_glossary, inherited_ambiguous = _extract_existing_options(
            normalized[span[0] : span[1]]
        )

    effective_glossary: str | None = None
    glossary_action = "none"
    if args.no_glossary:
        effective_glossary = None
    elif args.init_glossary or args.with_glossary:
        glossary_rel, glossary_path = _validate_relative_project_path(
            project_root,
            args.glossary,
            require_md=True,
        )
        if glossary_path.exists():
            _read_utf8_file(glossary_path)
            glossary_action = "reused_existing"
        elif args.init_glossary:
            _atomic_write_utf8(glossary_path, GLOSSARY_TEMPLATE)
            glossary_action = "initialized"
        else:
            raise RuleManageError(
                "missing_glossary_file",
                f"词表文件 {glossary_rel} 尚不存在；如需同时初始化模板请加上 --init-glossary",
            )
        effective_glossary = glossary_rel
    elif inherited_glossary:
        inh_rel, inh_path = _validate_relative_project_path(
            project_root,
            inherited_glossary,
            require_md=True,
        )
        if inh_path.exists():
            effective_glossary = inh_rel
            glossary_action = "inherited"

    if args.clear_ambiguous:
        effective_ambiguous = None
    elif args.ambiguous_note is not None:
        effective_ambiguous = _validate_ambiguous_note(args.ambiguous_note)
    else:
        effective_ambiguous = _validate_ambiguous_note(inherited_ambiguous)

    block = build_managed_block(
        glossary_rel_path=effective_glossary,
        ambiguous_note=effective_ambiguous,
    )

    _, agents_path = _validate_relative_project_path(project_root, "AGENTS.md")
    prepend_at_agents = args.target == "local-codex" and agents_path.exists()
    updated_text, action = _upsert_block_in_text(
        existing_text,
        block,
        label=rel_target,
        target=args.target,
        prepend_at_agents=prepend_at_agents,
    )
    if action != "unchanged" or not target_path.exists():
        _atomic_write_utf8(target_path, updated_text)

    synced_claude: list[dict[str, str]] = []
    if args.sync_claude:
        if args.target != "shared":
            raise RuleManageError(
                "sync_claude_requires_shared",
                "--sync-claude 仅在 --target shared 模式下用于同步已存在的 CLAUDE.md",
            )
        for claude_rel, claude_path in _find_claude_files(project_root):
            claude_text = _read_utf8_file(claude_path)
            if AT_AGENTS_RE.search(claude_text.replace("\r\n", "\n")):
                synced_claude.append({"path": claude_rel, "action": "already_imports_agents_md"})
                continue
            claude_updated, claude_action = _upsert_block_in_text(
                claude_text,
                block,
                label=claude_rel,
                target="shared",
            )
            if claude_action != "unchanged":
                _atomic_write_utf8(claude_path, claude_updated)
            synced_claude.append({"path": claude_rel, "action": claude_action})

    exclude_result = "not_requested"
    if args.exclude_local:
        if args.target == "shared":
            raise RuleManageError(
                "exclude_local_disallow_shared",
                "--exclude-local 仅适用于 local-* 本地免提交目标，不能用于共享 AGENTS.md",
            )
        exclude_result = _ensure_git_exclude(project_root, rel_target)

    _emit(
        {
            "ok": True,
            "action": action,
            "target": args.target,
            "target_file": rel_target,
            "rule_version": RULE_VERSION,
            "glossary_file": effective_glossary,
            "glossary_action": glossary_action,
            "ambiguous_note": effective_ambiguous,
            "prepended_at_agents_md": prepend_at_agents,
            "synced_claude": synced_claude,
            "git_exclude": exclude_result,
        }
    )
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise RuleManageError(
            "confirmation_required",
            "移除受管规则前必须向用户确认，并显式传入 --confirm",
        )
    project_root = _validate_project_root(args.project_root)
    rel_target, target_path = _validate_relative_project_path(
        project_root,
        TARGET_FILES[args.target],
    )

    if not target_path.exists():
        action = "not_found"
    else:
        existing_text = _read_utf8_file(target_path)
        updated_text, removed = _remove_block_from_text(existing_text, label=rel_target)
        if not removed:
            action = "block_not_present"
        elif args.target in DEDICATED_TARGETS and _is_effectively_empty_dedicated(
            args.target, updated_text
        ):
            target_path.unlink()
            action = "deleted_dedicated_file"
        else:
            _atomic_write_utf8(target_path, updated_text)
            action = "removed_block"

    synced_claude: list[dict[str, str]] = []
    if args.sync_claude and args.target == "shared":
        for claude_rel, claude_path in _find_claude_files(project_root):
            claude_text = _read_utf8_file(claude_path)
            claude_updated, claude_removed = _remove_block_from_text(claude_text, label=claude_rel)
            if claude_removed:
                _atomic_write_utf8(claude_path, claude_updated)
                synced_claude.append({"path": claude_rel, "action": "removed_block"})
            else:
                synced_claude.append({"path": claude_rel, "action": "block_not_present"})

    _emit(
        {
            "ok": True,
            "action": action,
            "target": args.target,
            "target_file": rel_target,
            "synced_claude": synced_claude,
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage mk-intent-purifier project rule block and ubiquitous language linkage."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    target_choices = tuple(TARGET_FILES.keys())

    inspect_parser = subparsers.add_parser(
        "inspect", help="Read-only inspection of project entrypoints"
    )
    inspect_parser.add_argument("--project-root", type=Path, default=Path("."))
    inspect_parser.add_argument("--target", choices=target_choices, default="shared")
    inspect_parser.add_argument("--glossary", default="docs/glossary.md")
    inspect_parser.set_defaults(func=cmd_inspect)

    render_parser = subparsers.add_parser("render-block", help="Print the managed Markdown block")
    render_parser.add_argument("--with-glossary", action="store_true")
    render_parser.add_argument("--glossary", default="docs/glossary.md")
    render_parser.add_argument("--ambiguous-note", default=None)
    render_parser.set_defaults(func=cmd_render_block)

    apply_parser = subparsers.add_parser(
        "apply", help="Idempotently inject or update the managed block"
    )
    apply_parser.add_argument("--project-root", type=Path, default=Path("."))
    apply_parser.add_argument("--target", choices=target_choices, default="shared")
    apply_parser.add_argument("--sync-claude", action="store_true")
    apply_parser.add_argument("--with-glossary", action="store_true")
    apply_parser.add_argument("--init-glossary", action="store_true")
    apply_parser.add_argument("--glossary", default="docs/glossary.md")
    apply_parser.add_argument("--no-glossary", action="store_true")
    apply_parser.add_argument("--ambiguous-note", default=None)
    apply_parser.add_argument("--clear-ambiguous", action="store_true")
    apply_parser.add_argument("--exclude-local", action="store_true")
    apply_parser.add_argument("--confirm", action="store_true")
    apply_parser.set_defaults(func=cmd_apply)

    remove_parser = subparsers.add_parser("remove", help="Remove the managed block cleanly")
    remove_parser.add_argument("--project-root", type=Path, default=Path("."))
    remove_parser.add_argument("--target", choices=target_choices, default="shared")
    remove_parser.add_argument("--sync-claude", action="store_true")
    remove_parser.add_argument("--confirm", action="store_true")
    remove_parser.set_defaults(func=cmd_remove)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RuleManageError as exc:
        _emit({"ok": False, "error_code": exc.code, "error": exc.message}, error=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
