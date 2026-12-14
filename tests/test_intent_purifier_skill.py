"""Offline regression tests for the mk-intent-purifier skill and rule manager."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

MANAGE_RULE = (
    Path(__file__).resolve().parents[1] / "skills/mk-intent-purifier/scripts/manage_rule.py"
)


@pytest.fixture
def rule_mgr(tmp_path, monkeypatch):
    home = tmp_path / "fake_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    spec = importlib.util.spec_from_file_location("vault_intent_purifier_manage_rule", MANAGE_RULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_json(rule_mgr, capsys, argv: list[str], *, expect_code: int = 0) -> dict:
    code = rule_mgr.main(argv)
    captured = capsys.readouterr()
    assert code == expect_code, f"stdout={captured.out!r} stderr={captured.err!r}"
    raw = captured.out if expect_code == 0 else captured.err
    return json.loads(raw)


def test_apply_and_remove_require_explicit_confirm(rule_mgr, tmp_path, capsys):
    project = tmp_path / "proj"
    project.mkdir()

    err_apply = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project)],
        expect_code=2,
    )
    assert err_apply["error_code"] == "confirmation_required"
    assert not (project / "AGENTS.md").exists()

    (project / "AGENTS.md").write_text("# Demo\n", encoding="utf-8")
    err_remove = _run_json(
        rule_mgr,
        capsys,
        ["remove", "--project-root", str(project)],
        expect_code=2,
    )
    assert err_remove["error_code"] == "confirmation_required"


def test_shared_inject_idempotency_option_inheritance_and_remove(rule_mgr, tmp_path, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    agents_md = project / "AGENTS.md"
    agents_md.write_text("# Existing Project\n\nKeep these rules.\n", encoding="utf-8")

    inspected = _run_json(rule_mgr, capsys, ["inspect", "--project-root", str(project)])
    assert inspected["target_exists"] is True
    assert inspected["has_managed_block"] is False

    applied = _run_json(
        rule_mgr,
        capsys,
        [
            "apply",
            "--project-root",
            str(project),
            "--init-glossary",
            "--glossary",
            "docs/glossary.md",
            "--ambiguous-note",
            "`agent` 须区分为 `MainAgent / SubAgent / ToolAgent`",
            "--confirm",
        ],
    )
    assert applied["action"] == "injected"
    assert applied["glossary_action"] == "initialized"
    glossary_file = project / "docs/glossary.md"
    assert glossary_file.is_file()
    custom_glossary = "# Custom Glossary\n\n- MainAgent\n"
    glossary_file.write_text(custom_glossary, encoding="utf-8")

    content = agents_md.read_text(encoding="utf-8")
    assert "# Existing Project" in content
    assert "Keep these rules." in content
    assert "docs/glossary.md" in content
    assert "MainAgent / SubAgent / ToolAgent" in content

    # Re-running apply without flags must be idempotent and inherit glossary + ambiguous note
    # without overwriting the user's customized glossary file.
    second = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project), "--confirm"],
    )
    assert second["action"] == "unchanged"
    assert second["glossary_action"] == "inherited"
    assert second["glossary_file"] == "docs/glossary.md"
    assert second["ambiguous_note"] == "`agent` 须区分为 `MainAgent / SubAgent / ToolAgent`"
    assert glossary_file.read_text(encoding="utf-8") == custom_glossary

    # Explicit clear flags remove optional lines while preserving the core block.
    cleared = _run_json(
        rule_mgr,
        capsys,
        [
            "apply",
            "--project-root",
            str(project),
            "--no-glossary",
            "--clear-ambiguous",
            "--confirm",
        ],
    )
    assert cleared["action"] == "updated"
    assert "项目统一语言" not in agents_md.read_text(encoding="utf-8")
    assert "歧义裸词红线" not in agents_md.read_text(encoding="utf-8")

    removed = _run_json(
        rule_mgr,
        capsys,
        ["remove", "--project-root", str(project), "--confirm"],
    )
    assert removed["action"] == "removed_block"
    assert agents_md.read_text(encoding="utf-8") == "# Existing Project\n\nKeep these rules.\n"
    # Removing the rule block never deletes the project's glossary document.
    assert glossary_file.read_text(encoding="utf-8") == custom_glossary


def test_claude_md_shadow_detection_and_sync(rule_mgr, tmp_path, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "AGENTS.md").write_text("# Team Agents\n", encoding="utf-8")
    claude_md = project / "CLAUDE.md"
    claude_md.write_text("# Claude Specific\n", encoding="utf-8")

    inspected = _run_json(rule_mgr, capsys, ["inspect", "--project-root", str(project)])
    assert inspected["claude_md"]["shadows_agents_md"] is True
    assert inspected["warnings"]

    applied = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project), "--sync-claude", "--confirm"],
    )
    assert applied["synced_claude"] == [{"path": "CLAUDE.md", "action": "injected"}]
    assert "mk-intent-purifier:begin" in claude_md.read_text(encoding="utf-8")

    # If CLAUDE.md already imports @AGENTS.md, it is not reported as shadowing and is not duplicated.
    project2 = tmp_path / "proj_linked"
    project2.mkdir()
    (project2 / "AGENTS.md").write_text("# Team Agents\n", encoding="utf-8")
    (project2 / "CLAUDE.md").write_text("@AGENTS.md\n\n# Extra\n", encoding="utf-8")
    inspected2 = _run_json(rule_mgr, capsys, ["inspect", "--project-root", str(project2)])
    assert inspected2["claude_md"]["shadows_agents_md"] is False
    applied2 = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project2), "--sync-claude", "--confirm"],
    )
    assert applied2["synced_claude"] == [
        {"path": "CLAUDE.md", "action": "already_imports_agents_md"}
    ]


def test_local_codex_prepends_at_agents_and_updates_git_exclude(rule_mgr, tmp_path, capsys):
    project = tmp_path / "codex_proj"
    (project / ".git" / "info").mkdir(parents=True)
    (project / "AGENTS.md").write_text("# Shared Rules\n", encoding="utf-8")

    applied = _run_json(
        rule_mgr,
        capsys,
        [
            "apply",
            "--project-root",
            str(project),
            "--target",
            "local-codex",
            "--exclude-local",
            "--confirm",
        ],
    )
    assert applied["prepended_at_agents_md"] is True
    assert applied["git_exclude"] == "added"

    override_text = (project / "AGENTS.override.md").read_text(encoding="utf-8")
    assert override_text.startswith("@AGENTS.md\n\n<!-- mk-intent-purifier:begin")
    exclude_text = (project / ".git/info/exclude").read_text(encoding="utf-8")
    assert "/AGENTS.override.md" in exclude_text

    # Worktree .git file (not directory) safely skips exclude mutation without crashing.
    wt_proj = tmp_path / "worktree_proj"
    wt_proj.mkdir()
    (wt_proj / ".git").write_text("gitdir: ../codex_proj/.git/worktrees/wt\n", encoding="utf-8")
    wt_applied = _run_json(
        rule_mgr,
        capsys,
        [
            "apply",
            "--project-root",
            str(wt_proj),
            "--target",
            "local-claude",
            "--exclude-local",
            "--confirm",
        ],
    )
    assert wt_applied["git_exclude"] == "worktree_gitfile_skipped"
    assert (wt_proj / "CLAUDE.local.md").is_file()


def test_dedicated_local_cursor_creates_frontmatter_and_deletes_when_empty(
    rule_mgr, tmp_path, capsys
):
    project = tmp_path / "cursor_proj"
    project.mkdir()

    applied = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project), "--target", "local-cursor", "--confirm"],
    )
    assert applied["action"] == "created"
    mdc_path = project / ".cursor/rules/mk-intent-purifier.mdc"
    assert mdc_path.is_file()
    assert "alwaysApply: true" in mdc_path.read_text(encoding="utf-8")

    removed = _run_json(
        rule_mgr,
        capsys,
        ["remove", "--project-root", str(project), "--target", "local-cursor", "--confirm"],
    )
    assert removed["action"] == "deleted_dedicated_file"
    assert not mdc_path.exists()


def test_security_boundaries_reject_home_symlinks_traversal_and_corrupted_markers(
    rule_mgr, tmp_path, capsys
):
    fake_home = Path(rule_mgr.os.environ["HOME"])
    user_codex_dir = fake_home / ".codex"
    user_codex_dir.mkdir()

    # 1. Reject HOME itself and user-level global config directories.
    err_home = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(fake_home), "--confirm"],
        expect_code=2,
    )
    assert err_home["error_code"] == "home_root_forbidden"

    err_cfg = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(user_codex_dir), "--confirm"],
        expect_code=2,
    )
    assert err_cfg["error_code"] == "user_config_dir_forbidden"

    # 2. Reject symlink target files escaping to outside files.
    project = tmp_path / "safe_proj"
    project.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("do not touch\n", encoding="utf-8")
    (project / "AGENTS.md").symlink_to(outside)

    err_sym = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project), "--confirm"],
        expect_code=2,
    )
    assert err_sym["error_code"] == "symlink_target_forbidden"
    assert outside.read_text(encoding="utf-8") == "do not touch\n"
    (project / "AGENTS.md").unlink()

    # 3. Reject path traversal in --glossary and marker injection in --ambiguous-note.
    err_trav = _run_json(
        rule_mgr,
        capsys,
        [
            "apply",
            "--project-root",
            str(project),
            "--init-glossary",
            "--glossary",
            "../escape.md",
            "--confirm",
        ],
        expect_code=2,
    )
    assert err_trav["error_code"] == "path_traversal_forbidden"

    err_inject = _run_json(
        rule_mgr,
        capsys,
        [
            "apply",
            "--project-root",
            str(project),
            "--ambiguous-note",
            "bad --> injection",
            "--confirm",
        ],
        expect_code=2,
    )
    assert err_inject["error_code"] == "invalid_ambiguous_note"

    # 4. Reject corrupted markers instead of truncating user content.
    (project / "AGENTS.md").write_text(
        "# Header\n<!-- mk-intent-purifier:begin v0.1.0 -->\nImportant text without end marker\n",
        encoding="utf-8",
    )
    err_corrupt = _run_json(
        rule_mgr,
        capsys,
        ["apply", "--project-root", str(project), "--confirm"],
        expect_code=2,
    )
    assert err_corrupt["error_code"] == "corrupted_markers"
