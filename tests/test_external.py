from pathlib import Path

import pytest

from atkits.external import (
    ExternalError,
    ExternalInstaller,
    _default_command_runner,
    build_add_command,
)


@pytest.fixture
def external_installer(platform_env, catalog_data):
    def runner(source: str, name: str, platform_ids: list[str]) -> None:
        target = platform_env.home / ".agents/skills" / name
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: external\n---\n",
            encoding="utf-8",
        )

    return ExternalInstaller(
        catalog_data,
        platform_env.home,
        os_name="darwin",
        env=platform_env.env,
        command_runner=runner,
    )


def test_broken_external_symlink_is_not_installed(external_installer, tmp_path: Path):
    target = tmp_path / "missing"
    target.symlink_to(tmp_path / "does-not-exist")
    health = external_installer.health("missing", paths=[target])
    assert health.installed is False


def test_external_install_requires_resolved_skill_dir(external_installer):
    result = external_installer.install("pdf", platform_ids=["codex"])
    assert result.installed is True
    assert (result.path / "SKILL.md").is_file()


def test_external_install_rejects_missing_skill_after_runner(external_installer, monkeypatch):
    monkeypatch.setattr(
        external_installer,
        "command_runner",
        lambda source, name, platform_ids: None,
    )
    with pytest.raises(ExternalError, match="not installed"):
        external_installer.install("pdf", platform_ids=["codex"])


def test_external_health_rejects_regular_file(external_installer, tmp_path: Path):
    path = tmp_path / "pdf"
    path.write_text("not a directory")
    health = external_installer.health("pdf", paths=[path])
    assert health.installed is False


def test_default_command_runner_calls_run_add(monkeypatch: pytest.MonkeyPatch):
    calls = []

    def fake_run_add(source, skill_names, agents, *, global_scope, cwd, dry_run):
        calls.append((source, skill_names, agents, global_scope, cwd, dry_run))

    monkeypatch.setattr("atkits.external.run_add", fake_run_add)
    _default_command_runner("openai/skills", "pdf", ["codex"])
    assert calls == [("openai/skills", ["pdf"], ["codex"], True, None, False)]


def test_external_installer_translates_claude_to_upstream_id():
    command = build_add_command(
        "openai/skills", ["pdf"], ["codex", "claude", "claude-code"], global_scope=True
    )
    agents = [command[i + 1] for i, arg in enumerate(command) if arg == "--agent"]
    assert agents == ["codex", "claude-code"]


def test_external_list_installed_scans_all_global_paths(external_installer, platform_env):
    external_installer.install("pdf", platform_ids=["codex"])
    opencode_dir = platform_env.xdg_config / "opencode/skills/pdf"
    opencode_dir.mkdir(parents=True)
    (opencode_dir / "SKILL.md").write_text("---\nname: pdf\n---\n", encoding="utf-8")

    items = external_installer.list_installed()
    assert len(items) == 1
    assert items[0].name == "pdf"
    assert items[0].source == "openai/skills"
    assert set(items[0].platforms) >= {"codex", "opencode"}
    assert opencode_dir in items[0].paths
