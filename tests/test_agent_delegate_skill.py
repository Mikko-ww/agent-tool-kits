"""Offline regression tests for the packaged Agent delegation relay."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

RELAY = Path(__file__).resolve().parents[1] / "skills/mk-agent-delegate/scripts/relay.py"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RELAY.parent))
    spec = importlib.util.spec_from_file_location("vault_agent_delegate_relay", RELAY)
    assert spec is not None and spec.loader is not None
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for name in tuple(os.environ):
        if name.startswith(("GIT_", "MK_AGENT_DELEGATE_", "MK_DELEGATE_")) and name not in {
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_GLOBAL",
        }:
            monkeypatch.delenv(name)

    monkeypatch.setenv("MK_AGENT_DELEGATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("MK_DELEGATE_CONFIG", str(home / "delegate.jsonc"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        relay, "discover_binary", lambda _: {"status": "available", "path": "/stub"}
    )

    def must_stub_worker(**kwargs):
        pytest.fail("No real Worker process may start in these tests.")

    monkeypatch.setattr(relay, "execute_subprocess", must_stub_worker)
    return relay


def test_run_and_resume_use_current_per_worker_allowlist(relay, tmp_path, monkeypatch, capsys):
    calls = []

    def fake_worker(**kwargs):
        calls.append(kwargs)
        return (
            0,
            '{"type":"result","session_id":"fake-session","result":"reviewed"}',
            "",
            False,
            0.1,
        )

    monkeypatch.setattr(relay, "execute_subprocess", fake_worker)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-claude-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://mock.example")
    monkeypatch.setenv("CODEX_API_KEY", "fake-unrelated-codex-key")
    monkeypatch.setenv("XAI_API_KEY", "fake-unrelated-grok-key")
    monkeypatch.setenv("GITHUB_TOKEN", "fake-unrelated-git-token")
    monkeypatch.setenv("TEAM_GATEWAY_TOKEN", "fake-first-extra")
    assert (
        relay.main(
            ["config", "set", "--agent-default", "claude", "--env-allowlist", "TEAM_GATEWAY_TOKEN"]
        )
        == 0
    )
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "claude",
                "--cwd",
                str(tmp_path),
                "--task-id",
                "task",
                "--prompt",
                "read only",
            ]
        )
        == 0
    )
    assert calls[0]["env"]["TEAM_GATEWAY_TOKEN"] == "fake-first-extra"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-rotated-key")
    monkeypatch.setenv("SECOND_ALLOWED", "fake-new-extra")
    assert (
        relay.main(
            ["config", "set", "--agent-default", "claude", "--env-allowlist", "SECOND_ALLOWED"]
        )
        == 0
    )
    assert relay.main(["resume", "--task", "task", "--prompt", "read again"]) == 0
    assert calls[1]["env"]["ANTHROPIC_API_KEY"] == "fake-rotated-key"
    assert calls[1]["env"]["SECOND_ALLOWED"] == "fake-new-extra"
    assert "TEAM_GATEWAY_TOKEN" not in calls[1]["env"]
    assert "--resume=fake-session" in calls[1]["cmd"]

    for call in calls:
        env = call["env"]
        assert env["ANTHROPIC_BASE_URL"] == "https://mock.example"
        assert env["MK_AGENT_DELEGATE_PARENT_TASK"] == "task"
        assert env["MK_AGENT_DELEGATE_DEPTH"] == "1"
        assert env["MK_AGENT_DELEGATE_ACTIVE"] == "1"
        assert (
            not {"CODEX_API_KEY", "XAI_API_KEY", "GITHUB_TOKEN", "MK_DELEGATE_CONFIG"} & env.keys()
        )

    raw_config = relay.get_config_path().read_text(encoding="utf-8")
    assert "SECOND_ALLOWED" in raw_config and "fake-new-extra" not in raw_config
    assert "fake-rotated-key" not in capsys.readouterr().out


def test_doctor_reports_only_names_and_does_not_probe_when_requested(
    relay,
    monkeypatch,
    capsys,
):
    def must_not_probe(*args, **kwargs):
        pytest.fail("Unapproved version probes must not run.")

    monkeypatch.setattr(relay, "probe_version", must_not_probe)
    monkeypatch.delenv("MISSING_TEST_ENV", raising=False)
    assert (
        relay.main(
            ["config", "set", "--agent-default", "codex", "--env-allowlist", "MISSING_TEST_ENV"]
        )
        == 0
    )
    capsys.readouterr()
    assert relay.main(["doctor", "--no-probe"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["agents"]["codex"]["missing_configured_env"] == ["MISSING_TEST_ENV"]
    assert report["agents"]["claude"]["missing_configured_env"] == []
    assert report["acp"]["codex"]["status"] == "disabled_by_policy"


def test_env_allowlist_rejects_assignments_without_disclosing_them(relay, capsys):
    assert (
        relay.main(
            ["config", "set", "--agent-default", "codex", "--env-allowlist", "TOKEN=fake-secret"]
        )
        == 2
    )
    assert "fake-secret" not in capsys.readouterr().out
    assert not relay.get_config_path().exists()


@pytest.mark.parametrize("in_config", [False, True])
def test_acp_run_fails_without_falling_back(relay, tmp_path, monkeypatch, capsys, in_config):
    extra = ["--transport", "acp"]
    if in_config:
        relay.get_config_path().write_text('{"default_transport":"acp"}', encoding="utf-8")
        extra = []

    def must_not_discover(agent):
        pytest.fail("No CLI should even be selected for an ACP request.")

    monkeypatch.setattr(relay, "discover_binary", must_not_discover)
    assert relay.main(["run", "--cwd", str(tmp_path), "--prompt", "read", *extra]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked_transport"
    assert not relay.get_runs_dir().exists()


@pytest.mark.parametrize(
    ("settings", "status"),
    [
        ({"transport": "acp"}, "blocked_transport"),
        ({"unsafe_no_sandbox": True}, "blocked_legacy_permissions"),
    ],
)
def test_legacy_resume_cannot_reactivate_blocked_modes(relay, capsys, settings, status):
    run_dir = relay.get_runs_dir() / "legacy"
    run_dir.mkdir(parents=True, mode=0o700)
    meta = {"agent": "codex", "mode": "auto", "session_id": "old-session", **settings}
    (run_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    assert relay.main(["resume", "--task", "legacy", "--prompt", "read"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_no_sandbox_bypass_cli_option(relay, tmp_path):
    with pytest.raises(SystemExit) as exc:
        relay.main(
            [
                "run",
                "--mode",
                "auto",
                "--unsafe-no-sandbox",
                "--cwd",
                str(tmp_path),
                "--prompt",
                "x",
            ]
        )
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("agent", "native_flag"),
    [
        ("grok", "--sandbox"),
        ("codex", "--approve-for-me"),
        ("claude", "--disallowedTools"),
    ],
)
def test_auto_invocation_retains_native_controls(relay, tmp_path, agent, native_flag):
    for session in (None, "existing-session"):
        command, _, _ = relay.build_cli_invocation(
            agent,
            "/stub",
            "auto",
            tmp_path,
            tmp_path / "prompt.md",
            "task",
            tmp_path / "last.txt",
            "guardrails",
            session_id=session,
        )
        assert not {"--dangerously-bypass-approvals-and-sandbox", "bypassPermissions"} & set(
            command
        )
        if agent == "codex" and session:
            assert 'sandbox_mode="workspace-write"' in command
            assert 'approval_policy="never"' in command
        else:
            assert native_flag in command


@pytest.fixture
def worktree_task(relay, tmp_path, monkeypatch, capsys):
    if not shutil.which("git"):
        pytest.skip("Git is required for a worktree integration test.")
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    git(repo, "init", "-q")
    (repo / ".gitignore").write_text("ignored.bin\n", encoding="utf-8")
    git(repo, "add", ".gitignore")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "initial",
    )
    monkeypatch.setattr(
        relay, "execute_subprocess", lambda **kwargs: (0, '{"type":"result"}', "", False, 0.1)
    )
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "codex",
                "--cwd",
                str(repo),
                "--task-id",
                "tree",
                "--worktree",
                "--mode",
                "edit",
                "--prompt",
                "test",
            ]
        )
        == 0
    ), capsys.readouterr().out
    worktree = Path(json.loads(capsys.readouterr().out)["worktree_path"])
    return worktree, repo, git


@pytest.mark.parametrize("change", ["untracked", "ignored", "moved_head"])
def test_cleanup_keeps_unpreserved_worktree_and_run_data(relay, worktree_task, capsys, change):
    worktree, _, git = worktree_task
    if change == "moved_head":
        git(
            worktree,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "--no-gpg-sign",
            "-qm",
            "moved head",
        )
    else:
        name = "ignored.bin" if change == "ignored" else "untracked.bin"
        (worktree / name).write_bytes(b"\x00\x01")

    assert relay.main(["cleanup", "--task", "tree", "--purge"]) != 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "error"
    assert not report["removed_worktree"] and not report["purged_run_dir"]
    assert (relay.get_runs_dir() / "tree" / "meta.json").is_file()
    assert worktree.exists()

    assert relay.main(["cleanup", "--task", "tree", "--discard-worktree-changes"]) == 0
    assert not worktree.exists()
    assert (relay.get_runs_dir() / "tree" / "meta.json").is_file()


def test_clean_worktree_can_be_removed_and_logs_kept(relay, worktree_task):
    worktree, _, _ = worktree_task
    assert relay.main(["cleanup", "--task", "tree"]) == 0
    assert not worktree.exists()
    assert (relay.get_runs_dir() / "tree" / "meta.json").is_file()


def test_git_removal_failure_does_not_fall_back_to_recursive_deletion(relay, worktree_task, capsys):
    worktree, repo, git = worktree_task
    git(repo, "worktree", "lock", str(worktree))
    assert relay.main(["cleanup", "--task", "tree", "--discard-worktree-changes"]) != 0
    assert worktree.exists()
    assert "No recursive deletion attempted" in capsys.readouterr().out


def test_cleanup_checks_task_ownership_even_with_explicit_discard(relay, worktree_task, capsys):
    worktree, _, _ = worktree_task
    relay.get_worktree_marker(worktree).write_text("different-task\n", encoding="utf-8")
    assert relay.main(["cleanup", "--task", "tree", "--discard-worktree-changes"]) != 0
    assert worktree.exists()
    assert "ownership marker" in capsys.readouterr().out
