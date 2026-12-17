"""Offline regression tests for the packaged Agent delegation relay."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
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
    monkeypatch.setattr(
        relay, "discover_acp", lambda _: {"status": "not_found", "hint": "not installed"}
    )
    assert relay.main(["run", "--cwd", str(tmp_path), "--prompt", "read", *extra]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked_transport"
    assert not relay.get_runs_dir().exists()


@pytest.fixture
def acp_worker(relay, tmp_path, monkeypatch):
    program = tmp_path / "fake_acp.py"
    program.write_text(
        """
import json, os, sys
from pathlib import Path

def recv():
    return json.loads(sys.stdin.readline())

def send(**fields):
    print(json.dumps(dict(jsonrpc="2.0", **fields)), flush=True)

def chunk(session, text):
    send(method="session/update", params={"sessionId": session, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text},
    }})

req = recv()
assert req["method"] == "initialize" and req["params"]["clientCapabilities"] == {}
if os.getenv("STUB_ACP_BEHAVIOR") == "local_login":
    login = Path(os.environ["GROK_HOME"]) / "auth.json"
    assert login.is_symlink() and login.read_text() == "synthetic login"
if os.getenv("STUB_ACP_BEHAVIOR") == "timeout":
    sys.stdin.read()
    sys.exit(0)
if os.getenv("STUB_ACP_BEHAVIOR") == "malformed":
    print("unexpected console log", flush=True)
    sys.exit(0)
send(id=req["id"], result={"protocolVersion": 1, "agentCapabilities": {
    "loadSession": os.getenv("STUB_ACP_BEHAVIOR") != "unloadable",
}})
req = recv()
session, state = "mock-session", Path.home() / "session"
behavior = os.getenv("STUB_ACP_BEHAVIOR")
if behavior == "unrelated_during_setup":
    send(id="synthetic-side-response", result={"result": {}})
assert req["params"]["mcpServers"] == []
claude = "CLAUDE_CONFIG_DIR" in os.environ
if claude:
    assert req["params"]["_meta"]["claudeCode"]["options"] == {
        "allowDangerouslySkipPermissions": False,
    }
mode = lambda value: {"id":"mode", "type":"select", "currentValue":value, "options":[
    {"value":"default", "name":"Default"}, {"value":"plan", "name":"Plan"},
]}
if req["method"] == "session/new":
    assert not state.exists()
elif req["method"] == "session/load":
    assert req["params"]["sessionId"] == session
    assert state.read_text() == "persisted"
    chunk(session, "do not duplicate replay")
    if os.getenv("STUB_ACP_BEHAVIOR") == "different_id":
        session = "incorrect-session"
else:
    raise AssertionError(req["method"])
send(id=req["id"], result={"sessionId": session, "configOptions": [mode("default")]})
if claude:
    req = recv()
    assert req["method"] == "session/set_config_option"
    assert req["params"] == {"sessionId":session, "configId":"mode", "value":"plan"}
    value = "plan" if os.getenv("STUB_ACP_BEHAVIOR") != "no_plan" else "default"
    send(id=req["id"], result={"configOptions":[mode(value)]})
req = recv()
assert req["method"] == "session/prompt"
assert req["params"]["sessionId"] == session
if os.getenv("STUB_ACP_BEHAVIOR") == "long_output":
    for _ in range(1000):
        chunk(session, "text ")
send(id="approval", method="session/request_permission", params={"options":[
    {"kind":"allow_once", "optionId":"yes"}, {"kind":"reject_once", "optionId":"no"},
]})
assert recv()["result"]["outcome"] == {"outcome":"selected", "optionId":"no"}
send(id="file", method="fs/write_text_file", params={"path":"forbidden", "content":"bad"})
assert recv()["error"]["code"] == -32601
chunk("another-session", "ignore this")
first = not state.exists()
chunk(session, "first answer" if first else "continued")
state.write_text("persisted")
if behavior in ("unrelated_then_complete", "unrelated_then_error", "unrelated_only", "two_unrelated"):
    send(id="synthetic-side-response", result={"result": {}})
    # An extension notification is not the real prompt response, even if it says end_turn.
    send(method="_x.ai/session/prompt_complete", params={"sessionId": session, "stopReason": "end_turn"})
    if behavior == "unrelated_then_error":
        send(id=req["id"], error={"code": -32055, "message": "synthetic matched error"})
        sys.exit(0)
    if behavior == "unrelated_only":
        # The relay must wait for the original deadline, not send another prompt.
        assert sys.stdin.readline() == ""
        sys.exit(0)
    if behavior == "two_unrelated":
        send(id="another-side-response", result={"result": {}})
elif behavior == "wrong_integer_id":
    send(id=req["id"] - 1, result={"result": {}})
elif behavior == "stringified_prompt_id":
    send(id=str(req["id"]), result={"result": {}})
elif behavior == "foreign_error_frame":
    send(id="synthetic-side-response", error={"code": -32603})
elif behavior == "foreign_prompt_completion":
    send(id="synthetic-side-response", result={"stopReason": "end_turn"})
stop = "max_tokens" if first and os.getenv("STUB_ACP_BEHAVIOR") == "limited_first" else "end_turn"
send(id=req["id"], result={"stopReason":stop})
""",
        encoding="utf-8",
    )
    discoveries = []
    monkeypatch.setattr(
        relay,
        "discover_acp",
        lambda agent: discoveries.append(agent) or {"status": "available", "path": str(program)},
    )
    monkeypatch.setattr(
        relay.acp_client,
        "readonly_command",
        lambda *args: [sys.executable, str(program)],
    )
    monkeypatch.setattr(
        relay, "discover_binary", lambda _: pytest.fail("ACP must not fall back to CLI")
    )
    workspace = tmp_path / "work"
    workspace.mkdir()
    relay.get_config_path().write_text(
        json.dumps(
            {
                "enabled_agents": ["grok", "claude"],
                "priority": {"default": ["grok", "claude"]},
                "agent_defaults": {
                    agent: {"env_allowlist": ["STUB_ACP_BEHAVIOR"]} for agent in ("grok", "claude")
                },
            }
        ),
        encoding="utf-8",
    )
    return ["run", "--transport", "acp", "--cwd", str(workspace), "--prompt", "read"], discoveries


@pytest.mark.parametrize(("options", "agent"), [([], "grok"), (["--agent", "claude"], "claude")])
def test_acp_new_and_resume_use_same_session(relay, acp_worker, capsys, options, agent):
    argv, discoveries = acp_worker
    assert relay.main([*argv, *options]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["agent"] == agent and discoveries == [agent]
    assert first["mode"] == "ro" and first["transport"] == "acp"
    assert first["summary"] == "first answer"
    events = [
        json.loads(line) for line in Path(first["artifacts"]["acp_events"]).read_text().splitlines()
    ]
    assert {e["kind"] for e in events} >= {
        "initialized",
        "session_created",
        "permission_denied",
        "client_method_refused",
    }
    resume = ["resume", "--task", first["task_id"], "--prompt", "again"]
    for overrides in (["--mode", "edit"], ["--session-id", "new"], ["--max-budget-usd", "1"]):
        assert relay.main([*resume, *overrides]) == 2
        assert json.loads(capsys.readouterr().out)["status"] == "blocked_transport"
    assert discoveries == [agent]
    assert relay.main(resume) == 0
    loaded = json.loads(capsys.readouterr().out)
    assert loaded["summary"] == "continued"
    assert loaded["session_id"] == first["session_id"]
    assert loaded["turn"] == 2 and loaded["transport"] == "acp"


@pytest.mark.parametrize("behavior", ["unloadable", "different_id", "malformed", "timeout"])
def test_acp_resume_failure_never_starts_new_session(
    relay, acp_worker, capsys, monkeypatch, behavior
):
    argv, discoveries = acp_worker
    assert relay.main(argv) == 0
    first = json.loads(capsys.readouterr().out)
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", behavior)
    assert (
        relay.main(["resume", "--task", first["task_id"], "--prompt", "again", "--timeout", "1"])
        == 1
    )
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == ("timeout" if behavior == "timeout" else "error")
    assert failed["session_id"] == first["session_id"]
    assert "session_created" not in Path(failed["artifacts"]["acp_events"]).read_text()
    assert discoveries == ["grok", "grok"]


def test_acp_rejects_unsupported_boundaries_before_discovery(relay, acp_worker, capsys):
    argv, discoveries = acp_worker
    for overrides in (
        ["--mode", "edit"],
        ["--worktree"],
        ["--model", "m"],
        ["--allowed-tools", "Read"],
        ["--agent", "codex"],
    ):
        assert relay.main([*argv, *overrides]) == 2
        capsys.readouterr()
    assert not discoveries and not relay.get_runs_dir().exists()


def test_claude_acp_fails_before_prompt_when_plan_is_not_confirmed(
    relay, acp_worker, capsys, monkeypatch
):
    argv, _ = acp_worker
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", "no_plan")
    assert relay.main([*argv, "--agent", "claude"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "did not confirm plan mode" in report["error_reason"]
    assert report["session_id"] is None


def test_native_acp_can_be_enabled_only_for_one_agents_read_only_mode(
    relay, acp_worker, capsys, monkeypatch
):
    argv, discovered = acp_worker
    argv = [argv[0], *argv[3:]]
    set_grok = ["config", "set", "--agent-default", "grok", "--ro-transport"]
    assert relay.main([*set_grok, "acp"]) == 0
    assert relay.main(["config", "set", "--agent-default", "claude", "--transport", "cli"]) == 0
    capsys.readouterr()
    assert relay.main(["config", "show"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["effective_transport"] == {
        "default": {"grok": "cli", "claude": "cli"},
        "ro": {"grok": "acp", "claude": "cli"},
    }
    assert relay.main(argv) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["agent"] == "grok" and first["transport"] == "acp"
    assert first["routing_attempts"][0]["transport"] == "acp"

    cli_calls = []
    monkeypatch.setattr(
        relay,
        "discover_binary",
        lambda agent: cli_calls.append(agent) or {"status": "available", "path": "/stub"},
    )
    monkeypatch.setattr(
        relay,
        "execute_subprocess",
        lambda **_: (
            0,
            '{"type":"result","session_id":"cli-session","result":"reviewed"}',
            "",
            False,
            0.1,
        ),
    )
    for override, expected in (
        (["--agent", "claude"], "claude"),
        (["--mode", "edit"], "grok"),
        (["--transport", "cli"], "grok"),
    ):
        assert relay.main([*argv, *override]) == 0
        info = json.loads(capsys.readouterr().out)
        assert info["agent"] == expected and info["transport"] == "cli"
    assert discovered == ["grok"] and cli_calls == ["claude", "grok", "grok"]
    assert relay.main([*set_grok, "default"]) == 0
    capsys.readouterr()
    assert relay.main(["resume", "--task", first["task_id"], "--prompt", "again"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["transport"] == "acp" and resumed["session_id"] == first["session_id"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_cannot_configure_non_native_acp_as_read_only_transport(relay, capsys, agent):
    assert relay.main(["config", "set", "--agent-default", agent, "--ro-transport", "acp"]) == 2
    assert "requires native ACP" in json.loads(capsys.readouterr().out)["error"]
    assert not relay.get_config_path().exists()


def test_mixed_route_can_select_next_agents_cli_before_launch(
    relay, acp_worker, monkeypatch, capsys
):
    explicit, _ = acp_worker
    implicit = [explicit[0], *explicit[3:]]
    assert relay.main(["config", "set", "--agent-default", "grok", "--ro-transport", "acp"]) == 0
    capsys.readouterr()
    apis = []
    monkeypatch.setattr(
        relay,
        "discover_acp",
        lambda agent: apis.append(agent) or {"status": "sandbox_unavailable"},
    )
    binaries = []
    monkeypatch.setattr(
        relay,
        "discover_binary",
        lambda agent: binaries.append(agent) or {"status": "available", "path": "/stub"},
    )
    monkeypatch.setattr(
        relay,
        "execute_subprocess",
        lambda **_: (
            0,
            '{"type":"result","session_id":"cli-session","result":"reviewed"}',
            "",
            False,
            0.1,
        ),
    )
    assert relay.main(explicit) == 2
    assert not binaries and apis == ["grok"]
    assert json.loads(capsys.readouterr().out)["status"] == "blocked_transport"
    assert relay.main(implicit) == 0
    result = json.loads(capsys.readouterr().out)
    assert apis == ["grok", "grok"] and binaries == ["claude"]
    assert result["agent"] == "claude" and result["transport"] == "cli"
    assert result["routing_attempts"][0]["status"] == "sandbox_unavailable"


@pytest.mark.skipif(os.name != "posix", reason="Grok native ACP login uses macOS permissions")
def test_grok_acp_login_is_opt_in_scoped_and_revocable(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
):
    argv, _ = acp_worker
    native_home = Path.home() / ".grok"
    native_home.mkdir()
    source = native_home / "auth.json"
    source.write_text("synthetic login", encoding="utf-8")
    source.chmod(0o600)
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", "local_login")
    config = ["config", "set", "--agent-default", "grok", "--acp-auth"]
    assert relay.main([*config, "local-login"]) == 0
    capsys.readouterr()
    assert relay.main(argv) == 0
    first = json.loads(capsys.readouterr().out)
    alias = Path(first["artifacts"]["run_dir"]) / "acp-home/auth.json"
    assert not alias.is_symlink() and not alias.exists()
    resume = ["resume", "--task", first["task_id"], "--prompt", "again"]
    assert relay.main(resume) == 0
    assert not alias.is_symlink() and not alias.exists()
    assert source.read_text(encoding="utf-8") == "synthetic login"
    assert relay.main([*config, "env"]) == 0
    capsys.readouterr()
    assert relay.main(resume) == 2
    assert "no longer opted in" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("override", ["GROK_CLI_CHAT_PROXY_BASE_URL", "https_proxy", "XAI_API_KEY"])
def test_grok_acp_local_login_refuses_inherited_route_or_auth_overrides(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
    override,
):
    argv, _ = acp_worker
    assert (
        relay.main(
            [
                "config",
                "set",
                "--agent-default",
                "grok",
                "--acp-auth",
                "local-login",
                "--env-allowlist",
                override,
            ]
        )
        == 0
    )
    capsys.readouterr()
    monkeypatch.setenv(override, "synthetic-sensitive-value")

    def must_not_start(**_):
        pytest.fail("An override must be rejected before the ACP adapter starts.")

    monkeypatch.setattr(relay.acp_client, "run_readonly_turn", must_not_start)
    assert relay.main(argv) == 1
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert override in result["error_reason"]
    assert "synthetic-sensitive-value" not in raw
    assert not (Path(result["artifacts"]["run_dir"]) / "acp-home/auth.json").exists()


def test_acp_can_resume_a_session_created_before_first_turn_hit_limit(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
):
    argv, _ = acp_worker
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", "limited_first")
    assert relay.main(argv) == 1
    first = json.loads(capsys.readouterr().out)
    assert first["status"] == "error"
    assert "max_tokens" in first["error_reason"]
    assert first["session_id"] == "mock-session"
    assert relay.main(["resume", "--task", first["task_id"], "--prompt", "finish"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["session_id"] == first["session_id"]
    assert resumed["summary"] == "continued"
    events = Path(resumed["artifacts"]["acp_events"]).read_text()
    assert "session_loaded" in events and "session_created" not in events


def test_acp_event_limit_does_not_hide_denials_or_completion(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
):
    argv, _ = acp_worker
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", "long_output")
    assert relay.main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    events_file = Path(result["artifacts"]["acp_events"])
    events = [json.loads(line) for line in events_file.read_text().splitlines()]
    assert len(events) <= relay.acp_client.MAX_EVENTS + 2
    assert {"kind": "prompt_finished", "stop_reason": "end_turn"} in events
    truncated = next(event for event in events if event["kind"] == "events_truncated")
    assert truncated["dropped"] > 0
    assert truncated["permission_denied"] == truncated["client_method_refused"] == 1
    assert any("denied" in message for message in result["policy_warnings"])
    assert any("refused" in message for message in result["policy_warnings"])
    assert any("truncated" in message for message in result["policy_warnings"])


def test_grok_acp_ignores_one_unrelated_result_then_accepts_matching_prompt_response(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
):
    argv, _ = acp_worker
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", "unrelated_then_complete")
    assert relay.main(argv) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["status"] == "ok" and first["summary"] == "first answer"
    assert relay.main(["resume", "--task", first["task_id"], "--prompt", "continue"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["session_id"] == first["session_id"] and resumed["summary"] == "continued"
    for report in (first, resumed):
        raw = Path(report["artifacts"]["acp_events"]).read_text()
        events = [json.loads(line) for line in raw.splitlines()]
        assert events.count({"kind": "grok_unrelated_prompt_result_ignored"}) == 1
        assert events[-1] == {"kind": "prompt_finished", "stop_reason": "end_turn"}
        assert "synthetic-side-response" not in raw


@pytest.mark.parametrize(
    ("behavior", "status", "error"),
    [
        ("unrelated_then_error", "error", "ACP session/prompt failed (error -32055)"),
        ("unrelated_only", "timeout", "ACP turn timed out"),
        ("two_unrelated", "error", "Unexpected ACP response ID"),
    ],
)
def test_grok_acp_unrelated_result_cannot_report_success_without_matching_reply(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
    behavior,
    status,
    error,
):
    argv, _ = acp_worker
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", behavior)
    assert relay.main([*argv, "--timeout", "2"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == status
    assert error in report["error_reason"]
    events = Path(report["artifacts"]["acp_events"]).read_text()
    assert "grok_unrelated_prompt_result_ignored" in events
    assert "prompt_finished" not in events


@pytest.mark.parametrize(
    ("agent", "behavior", "waiting_for"),
    [
        ("claude", "unrelated_then_complete", "session/prompt"),
        ("grok", "unrelated_during_setup", "session/new"),
        ("grok", "wrong_integer_id", "session/prompt"),
        ("grok", "stringified_prompt_id", "session/prompt"),
        ("grok", "foreign_error_frame", "session/prompt"),
        ("grok", "foreign_prompt_completion", "session/prompt"),
    ],
)
def test_acp_rejects_unrelated_results_outside_the_exact_grok_exception(
    relay,
    acp_worker,
    monkeypatch,
    capsys,
    agent,
    behavior,
    waiting_for,
):
    argv, _ = acp_worker
    monkeypatch.setenv("STUB_ACP_BEHAVIOR", behavior)
    assert relay.main([*argv, "--agent", agent]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "error"
    assert f"Unexpected ACP response ID while waiting for {waiting_for}" in report["error_reason"]
    assert (
        "grok_unrelated_prompt_result_ignored"
        not in Path(report["artifacts"]["acp_events"]).read_text()
    )


def test_cli_only_config_save_and_acp_rollback_do_not_emit_new_keys(relay, capsys):
    config = ["config", "set"]

    def read_saved():
        return relay.parse_jsonc(relay.get_config_path().read_text(encoding="utf-8"))

    def assert_compatible(saved):
        # Released 0.1.0 rejects unknown per-agent keys, including null keys.
        keys_0_1_0 = {
            "grok": {"transport", "model", "effort", "max_turns", "env_allowlist"},
            "claude": {"transport", "model", "effort", "max_budget_usd", "env_allowlist"},
            "codex": {"transport", "model", "effort", "env_allowlist"},
            "agy": {"transport", "model", "effort", "env_allowlist"},
        }
        for agent, params in saved["agent_defaults"].items():
            assert set(params) <= keys_0_1_0[agent]
        assert saved["enabled_agents"] == ["grok", "claude"]

    assert relay.main([*config, "--enabled", "grok,claude", "--priority", "grok,claude"]) == 0
    assert_compatible(read_saved())
    grok = [*config, "--agent-default", "grok"]
    assert relay.main([*grok, "--ro-transport", "acp", "--acp-auth", "local-login"]) == 0
    current = read_saved()["agent_defaults"]["grok"]
    assert current["ro_transport"] == "acp" and current["acp_auth"] == "local-login"
    assert relay.main([*grok, "--ro-transport", "default", "--acp-auth", "env"]) == 0
    assert_compatible(read_saved())
    capsys.readouterr()


@pytest.mark.skipif(sys.platform != "darwin", reason="ACP seatbelt is macOS-only")
def test_acp_real_sandbox_blocks_direct_project_and_relay_writes(relay, tmp_path):
    project = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    home, scratch = state_dir / "provider", state_dir / "scratch"
    for path in (project, state_dir, home, scratch):
        path.mkdir()
    login = tmp_path / "original-login"
    login.write_text("synthetic credential", encoding="utf-8")
    (home / "auth.json").symlink_to(login)
    with pytest.raises(ValueError, match="overlap"):
        relay.acp_client.readonly_command(["/usr/bin/true"], home, project, project)
    cmd = relay.acp_client.readonly_command(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
for name in sys.argv[1:4]:
    try:
        Path(name).write_text("forbidden")
    except PermissionError:
        pass
    else:
        raise RuntimeError("write wasn't blocked")
for name in sys.argv[4:]:
    Path(name).write_text("allowed")
""",
            str(project / "bad"),
            str(state_dir / "bad"),
            str(home / "auth.json"),
            str(home / "ok"),
            str(scratch / "ok"),
        ],
        home,
        scratch,
        project,
    )
    proc = subprocess.run(cmd, cwd=project, capture_output=True, timeout=5, text=True, check=False)
    if "sandbox_apply: Operation not permitted" in proc.stderr:
        pytest.skip(
            "host sandbox disallows the nested macOS sandbox; run this test on macOS outside it"
        )
    assert proc.returncode == 0, proc.stderr
    assert not (project / "bad").exists() and not (state_dir / "bad").exists()
    assert login.read_text(encoding="utf-8") == "synthetic credential"
    assert (home / "ok").read_text() == (scratch / "ok").read_text() == "allowed"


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


def test_agy_cli_modes_default_model_and_resume(relay, tmp_path, monkeypatch, capsys):
    calls = []

    def fake_worker(**kwargs):
        calls.append(kwargs)
        turn = len(calls)
        return (
            0,
            "\n".join(
                [
                    json.dumps(
                        {
                            "event": "init",
                            "conversation_id": "agy-conv-1",
                            "init": {"model": "gemini-4-neon-medium"},
                        }
                    ),
                    json.dumps(
                        {
                            "event": "result",
                            "result": {
                                "conversation_id": "agy-conv-1",
                                "status": "SUCCESS",
                                "response": f"turn {turn} ok",
                                "duration_seconds": 1.2,
                                "num_turns": turn,
                                "usage": {
                                    "input_tokens": 10,
                                    "output_tokens": 5,
                                    "total_tokens": 15,
                                },
                            },
                        }
                    ),
                ]
            ),
            "",
            False,
            0.2,
        )

    monkeypatch.setattr(relay, "execute_subprocess", fake_worker)
    work = tmp_path / "repo"
    work.mkdir()

    # 1. Read-only mode: no --mode plan, --sandbox, deny write_file(*)/command(*), default model
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--cwd",
                str(work),
                "--task-id",
                "agy-ro",
                "--prompt",
                "inspect files",
            ]
        )
        == 0
    )
    ro_out = json.loads(capsys.readouterr().out)
    assert ro_out["status"] == "ok"
    assert ro_out["summary"] == "turn 1 ok"
    assert ro_out["session_id"] == "agy-conv-1"
    assert ro_out["usage"]["model"] == "gemini-4-neon-medium"
    assert ro_out["usage"]["num_turns"] == 1

    ro_cmd = calls[0]["cmd"]
    assert "--mode" not in ro_cmd
    assert "--sandbox" in ro_cmd
    assert "--disable-slash-commands" in ro_cmd
    assert (
        "--input-format" in ro_cmd and ro_cmd[ro_cmd.index("--input-format") + 1] == "stream-json"
    )
    assert (
        "--output-format" in ro_cmd and ro_cmd[ro_cmd.index("--output-format") + 1] == "stream-json"
    )
    assert ro_cmd[ro_cmd.index("--model") + 1] == "gemini-4-neon-medium"
    ro_settings = json.loads(ro_cmd[ro_cmd.index("--settings") + 1])
    assert ro_settings == {"permissions": {"deny": ["write_file(*)", "command(*)"]}}
    stdin_msg = json.loads(calls[0]["stdin_payload"])
    assert stdin_msg["event"] == "user"
    assert "inspect files" in stdin_msg["message"]["content"]

    # 2. Resume preserves default model and passes --conversation
    assert relay.main(["resume", "--task", "agy-ro", "--prompt", "follow up"]) == 0
    res_out = json.loads(capsys.readouterr().out)
    assert res_out["summary"] == "turn 2 ok"
    res_cmd = calls[1]["cmd"]
    assert res_cmd[res_cmd.index("--conversation") + 1] == "agy-conv-1"
    assert res_cmd[res_cmd.index("--model") + 1] == "gemini-4-neon-medium"

    # 3. Edit mode without --allowed-tools: accept-edits + scoped write_file + deny command(*)
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--mode",
                "edit",
                "--cwd",
                str(work),
                "--task-id",
                "agy-edit-plain",
                "--model",
                "gemini-4-carbon-high",
                "--effort",
                "high",
                "--prompt",
                "edit file",
            ]
        )
        == 0
    )
    capsys.readouterr()
    edit_cmd = calls[2]["cmd"]
    assert edit_cmd[edit_cmd.index("--mode") + 1] == "accept-edits"
    assert edit_cmd[edit_cmd.index("--model") + 1] == "gemini-4-carbon-high"
    assert edit_cmd[edit_cmd.index("--effort") + 1] == "high"
    edit_settings = json.loads(edit_cmd[edit_cmd.index("--settings") + 1])
    assert edit_settings == {
        "permissions": {
            "allow": [f"write_file({work.resolve()})"],
            "deny": ["command(*)"],
        }
    }

    # 4. Edit mode with --allowed-tools: unlocks specified command + exact-prefix git deny rules
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--mode",
                "edit",
                "--cwd",
                str(work),
                "--task-id",
                "agy-edit-tools",
                "--allowed-tools",
                "command(pytest)",
                "--prompt",
                "edit and test",
            ]
        )
        == 0
    )
    capsys.readouterr()
    edit_tools_settings = json.loads(calls[3]["cmd"][calls[3]["cmd"].index("--settings") + 1])
    assert edit_tools_settings == {
        "permissions": {
            "allow": [f"write_file({work.resolve()})", "command(pytest)"],
            "deny": ["command(git push)", "command(git commit)", "command(git reset --hard)"],
        }
    }

    # 5. Auto mode: --mode auto + command(*) allow + exact-prefix git deny rules
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--mode",
                "auto",
                "--cwd",
                str(work),
                "--task-id",
                "agy-auto",
                "--prompt",
                "build and test",
            ]
        )
        == 0
    )
    capsys.readouterr()
    auto_cmd = calls[4]["cmd"]
    assert auto_cmd[auto_cmd.index("--mode") + 1] == "auto"
    auto_settings = json.loads(auto_cmd[auto_cmd.index("--settings") + 1])
    assert auto_settings == {
        "permissions": {
            "allow": [f"write_file({work.resolve()})", "command(*)"],
            "deny": ["command(git push)", "command(git commit)", "command(git reset --hard)"],
        }
    }


def test_agy_output_error_and_denied_actions_parsing(relay, tmp_path, monkeypatch, capsys):
    single_err = json.dumps(
        {
            "conversation_id": "",
            "status": "ERROR",
            "response": "",
            "error": "Eligibility check failed",
        }
    )
    monkeypatch.setattr(
        relay, "execute_subprocess", lambda **kwargs: (1, single_err, "", False, 0.1)
    )
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--cwd",
                str(tmp_path),
                "--task-id",
                "agy-err",
                "--prompt",
                "fail",
            ]
        )
        == 1
    )
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["status"] == "error"
    assert "Eligibility check failed" in err_out["error_reason"]

    denied_stream = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "agy-denied-1", "init": {}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "agy-denied-1",
                        "status": "SUCCESS",
                        "response": "",
                        "denied_actions": [{"action": "write_file", "display_name": "Edit"}],
                    },
                }
            ),
        ]
    )
    monkeypatch.setattr(
        relay, "execute_subprocess", lambda **kwargs: (0, denied_stream, "", False, 0.1)
    )
    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--cwd",
                str(tmp_path),
                "--task-id",
                "agy-denied",
                "--prompt",
                "denied",
            ]
        )
        == 1
    )
    denied_out = json.loads(capsys.readouterr().out)
    assert denied_out["status"] == "error"
    assert "denied_actions: write_file" in denied_out["error_reason"]
    assert any("denied tool action(s): write_file" in w for w in denied_out["policy_warnings"])


def test_agy_env_allowlist_and_isolation(relay, tmp_path, monkeypatch, capsys):
    calls = []

    def fake_worker(**kwargs):
        calls.append(kwargs)
        return (
            0,
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "agy-env-1",
                        "status": "SUCCESS",
                        "response": "ok",
                    },
                }
            ),
            "",
            False,
            0.1,
        )

    monkeypatch.setattr(relay, "execute_subprocess", fake_worker)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "fake-gcp-proj")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-claude-secret")
    monkeypatch.setenv("XAI_API_KEY", "fake-grok-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-codex-secret")

    assert (
        relay.main(
            [
                "run",
                "--agent",
                "agy",
                "--cwd",
                str(tmp_path),
                "--task-id",
                "agy-env",
                "--prompt",
                "check env",
            ]
        )
        == 0
    )
    capsys.readouterr()
    env = calls[0]["env"]
    assert env["GEMINI_API_KEY"] == "fake-gemini-key"
    assert env["GOOGLE_CLOUD_PROJECT"] == "fake-gcp-proj"
    assert env["GOOGLE_CLOUD_LOCATION"] == "global"
    assert not {"ANTHROPIC_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY"} & env.keys()

    assert relay.main(["doctor", "--no-probe"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert "agy" in doc["agents"]
    assert "agy" in doc["acp"]


def test_agy_native_acp_config_launch_and_resume(relay, acp_worker, monkeypatch, capsys):
    argv, discoveries = acp_worker
    assert (
        relay.main(
            [
                "config",
                "set",
                "--enabled",
                "agy",
                "--priority",
                "agy",
                "--agent-default",
                "agy",
                "--ro-transport",
                "acp",
                "--env-allowlist",
                "STUB_ACP_BEHAVIOR",
            ]
        )
        == 0
    )
    cfg_out = json.loads(capsys.readouterr().out)
    assert cfg_out["config"]["agent_defaults"]["agy"]["model"] is None
    assert cfg_out["config"]["agent_defaults"]["agy"]["ro_transport"] == "acp"

    sandbox_cmds = []
    orig_readonly_command = relay.acp_client.readonly_command

    def capture_readonly(cmd_argv, state, scratch, workspace):
        sandbox_cmds.append(cmd_argv)
        return orig_readonly_command(cmd_argv, state, scratch, workspace)

    monkeypatch.setattr(relay.acp_client, "readonly_command", capture_readonly)

    # Run via ro-transport acp (must NOT be blocked by built-in CLI default model)
    assert relay.main(["run", "--agent", "agy", "--cwd", argv[4], "--prompt", "read"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["agent"] == "agy"
    assert first["transport"] == "acp"
    assert first["mode"] == "ro"
    assert first["summary"] == "first answer"
    assert discoveries == ["agy"]
    assert sandbox_cmds[0][1:] == ["acp", "--disable-telemetry"]
    assert sandbox_cmds[0][0].endswith("fake_acp.py")

    assert relay.main(["resume", "--task", first["task_id"], "--prompt", "again"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["summary"] == "continued"
    assert resumed["session_id"] == first["session_id"]
