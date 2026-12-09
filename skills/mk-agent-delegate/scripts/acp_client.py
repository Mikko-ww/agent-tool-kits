"""Bounded, local ACP v1 stdio client for read-only delegation."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

ACP_POLICY = "macos-ro-v1"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
# Permit the provider to retain its session. Do not give the adapter write
# access to the project, the entire HOME, or the relay's task records.
SANDBOX_PROFILE = (
    "(version 1)(allow default)(deny file-write*)"
    '(allow file-write* (literal "/dev/null") (subpath (param "PROVIDER_STATE"))'
    ' (subpath (param "TASK_TMP")))'
)
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
MAX_FRAME = 4 * 1024 * 1024
MAX_TRAFFIC = 24 * 1024 * 1024
MAX_STDERR = 64 * 1024
MAX_EVENTS = 1000


def _path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def readonly_command(
    argv: list[str], provider_state: Path, scratch: Path, workspace: Path
) -> list[str]:
    state, scratch, workspace = (
        path.resolve(strict=True) for path in (provider_state, scratch, workspace)
    )
    for writable in (state, scratch):
        if _path_within(writable, workspace) or _path_within(workspace, writable):
            raise ValueError("ACP writable state must not overlap the working tree.")
    return [
        str(SANDBOX_EXEC),
        "-p",
        SANDBOX_PROFILE,
        "-D",
        f"PROVIDER_STATE={state}",
        "-D",
        f"TASK_TMP={scratch}",
        *argv,
    ]


class AcpError(RuntimeError):
    pass


class Stdio:
    def __init__(self, proc: subprocess.Popen[bytes], deadline: float) -> None:
        assert proc.stdout is not None and proc.stderr is not None and proc.stdin is not None
        self.proc = proc
        self.deadline = deadline
        self.in_fd = proc.stdin.fileno()
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.traffic = 0
        self.eof = False
        self.selector = selectors.DefaultSelector()
        os.set_blocking(self.in_fd, False)
        for stream, label in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False)
            self.selector.register(stream, selectors.EVENT_READ, label)

    def check_time(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ACP turn timed out.")
        return remaining

    def pump(self) -> bool:
        ready = self.selector.select(self.check_time())
        writable = False
        for key, _ in ready:
            if key.data == "stdin":
                writable = True
                continue
            try:
                chunk = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                self.selector.unregister(key.fileobj)
                if key.data == "stdout":
                    self.eof = True
            elif key.data == "stdout":
                self.traffic += len(chunk)
                if self.traffic > MAX_TRAFFIC:
                    raise AcpError("ACP response traffic exceeded its limit.")
                self.stdout.extend(chunk)
            else:
                self.stderr.extend(chunk[: max(0, MAX_STDERR - len(self.stderr))])
        return writable

    def send(self, msg: dict[str, Any]) -> None:
        encoded = json.dumps(msg, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
        if len(encoded) > MAX_FRAME:
            raise AcpError("ACP outgoing frame exceeded its limit.")
        data = memoryview(encoded)
        self.selector.register(self.in_fd, selectors.EVENT_WRITE, "stdin")
        try:
            while data:
                if self.pump():
                    try:
                        data = data[os.write(self.in_fd, data) :]
                    except BlockingIOError:
                        pass
        finally:
            self.selector.unregister(self.in_fd)

    def receive(self) -> dict[str, Any]:
        while True:
            self.check_time()
            end = self.stdout.find(b"\n")
            if end >= MAX_FRAME or (end < 0 and len(self.stdout) >= MAX_FRAME):
                raise AcpError("ACP incoming frame exceeded its limit.")
            if end >= 0:
                line = bytes(self.stdout[:end])
                del self.stdout[: end + 1]
                try:
                    item = json.loads(line)
                except (UnicodeError, ValueError, RecursionError):
                    raise AcpError("Invalid ACP JSON frame on stdout.") from None
                if not isinstance(item, dict) or item.get("jsonrpc") != "2.0":
                    raise AcpError("Expected an ACP JSON-RPC 2.0 object.")
                return item
            if self.eof:
                raise AcpError("ACP adapter closed stdout before replying.")
            self.pump()


def _deny_permission(params: dict[str, Any]) -> dict[str, Any]:
    options = params.get("options")
    if isinstance(options, list):
        for option in options:
            if (
                isinstance(option, dict)
                and option.get("kind") == "reject_once"
                and isinstance(option.get("optionId"), str)
                and option["optionId"]
            ):
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


def _is_grok_unrelated_prompt_result(msg: dict[str, Any], expected_id: int) -> bool:
    """Only the unsolicited success envelope observed on Grok native stdio."""
    ident = msg.get("id")
    result = msg.get("result")
    return (
        msg.keys() == {"jsonrpc", "id", "result"}
        and isinstance(ident, str)
        and bool(ident)
        and ident != str(expected_id)
        and isinstance(result, dict)
        and result.keys() == {"result"}
    )


class AcpSession:
    def __init__(self, io: Stdio, cwd: Path, session_id: str | None) -> None:
        self.io = io
        self.cwd = cwd
        self.session_id = session_id
        self.next_id = 1
        self.prompting = False
        self.text: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.audit_counts = {"permission_denied": 0, "client_method_refused": 0}
        self.events_dropped = 0
        self.grok_unrelated_prompt_result_seen = False
        self.stop_reason: str | None = None

    def event(self, kind: str, **fields: Any) -> None:
        if kind in self.audit_counts:
            self.audit_counts[kind] += 1
        if len(self.events) < MAX_EVENTS:
            self.events.append({"kind": kind, **fields})
        else:
            self.events_dropped += 1

    def event_log(self) -> list[dict[str, Any]]:
        events = list(self.events)
        # Protocol diagnostics and completion do not compete with streamed updates.
        if self.grok_unrelated_prompt_result_seen:
            events.append({"kind": "grok_unrelated_prompt_result_ignored"})
        if self.stop_reason is not None:
            events.append({"kind": "prompt_finished", "stop_reason": self.stop_reason})
        if self.events_dropped:
            events.append(
                {
                    "kind": "events_truncated",
                    "dropped": self.events_dropped,
                    **self.audit_counts,
                }
            )
        return events

    def handle_agent(self, msg: dict[str, Any]) -> None:
        method = msg["method"]
        params = msg.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" in msg:
            reply = {"jsonrpc": "2.0", "id": msg["id"]}
            if method == "session/request_permission":
                self.event("permission_denied")
                reply["result"] = _deny_permission(params)
            else:
                # No client filesystem, terminal, auth or arbitrary execution callbacks.
                self.event("client_method_refused")
                reply["error"] = {"code": -32601, "message": "Client method not supported"}
            self.io.send(reply)
        elif method == "session/update" and self.prompting:
            if params.get("sessionId") != self.session_id:
                return
            update = params.get("update")
            if not isinstance(update, dict):
                return
            kind = update.get("sessionUpdate")
            if kind in ("agent_message_chunk", "tool_call", "tool_call_update"):
                self.event(kind)
            content = update.get("content")
            if (
                kind == "agent_message_chunk"
                and isinstance(content, dict)
                and content.get("type") == "text"
                and isinstance(content.get("text"), str)
            ):
                # JSON can contain an escaped lone surrogate; don't let it reach log files.
                content["text"].encode("utf-8")
                self.text.append(content["text"])

    def request(
        self, method: str, params: dict[str, Any], *, native_grok: bool = False
    ) -> dict[str, Any]:
        ident = self.next_id
        self.next_id += 1
        may_skip_unrelated = native_grok and method == "session/prompt"
        self.io.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        while True:
            msg = self.io.receive()
            if isinstance(msg.get("method"), str):
                self.handle_agent(msg)
                continue
            if type(msg.get("id")) is not int or msg["id"] != ident:
                if may_skip_unrelated and _is_grok_unrelated_prompt_result(msg, ident):
                    may_skip_unrelated = False
                    self.grok_unrelated_prompt_result_seen = True
                    continue
                raise AcpError(f"Unexpected ACP response ID while waiting for {method}.")
            if "error" in msg:
                err = msg["error"]
                code = err.get("code") if isinstance(err, dict) else None
                raise AcpError(
                    f"ACP {method} failed (error {code if type(code) is int else 'unknown'})."
                )
            if not isinstance(msg.get("result"), dict):
                raise AcpError(f"ACP {method} did not return a result object.")
            return msg["result"]

    def require_claude_plan(self, state: dict[str, Any]) -> None:
        def mode_option(options: Any) -> dict[str, Any]:
            return (
                next(
                    (
                        option
                        for option in options
                        if isinstance(option, dict)
                        and option.get("type") == "select"
                        and (option.get("category") == "mode" or option.get("id") == "mode")
                        and isinstance(option.get("id"), str)
                    ),
                    {},
                )
                if isinstance(options, list)
                else {}
            )

        option = mode_option(state.get("configOptions"))
        if option:
            if option.get("currentValue") != "plan":
                values = option.get("options")
                if not isinstance(values, list) or not any(
                    isinstance(value, dict)
                    and (
                        value.get("value") == "plan"
                        or (
                            isinstance(value.get("options"), list)
                            and any(
                                isinstance(entry, dict) and entry.get("value") == "plan"
                                for entry in value["options"]
                            )
                        )
                    )
                    for value in values
                ):
                    raise AcpError("Claude ACP did not offer plan mode.")
                result = self.request(
                    "session/set_config_option",
                    {"sessionId": self.session_id, "configId": option["id"], "value": "plan"},
                )
                if mode_option(result.get("configOptions")).get("currentValue") != "plan":
                    raise AcpError("Claude ACP did not confirm plan mode.")
            return
        modes = state.get("modes")
        if not isinstance(modes, dict):
            raise AcpError("Claude ACP did not report session modes; cannot verify plan mode.")
        if modes.get("currentModeId") != "plan":
            available = modes.get("availableModes")
            if not isinstance(available, list) or not any(
                isinstance(item, dict) and item.get("id") == "plan" for item in available
            ):
                raise AcpError("Claude ACP did not offer plan mode.")
            self.request("session/set_mode", {"sessionId": self.session_id, "modeId": "plan"})

    def run(self, agent: str, prompt: str) -> None:
        init = self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        if type(init.get("protocolVersion")) is not int or init["protocolVersion"] != 1:
            raise AcpError("ACP adapter did not negotiate protocol version 1.")
        caps = init.get("agentCapabilities")
        caps = caps if isinstance(caps, dict) else {}
        self.event("initialized", load_session=caps.get("loadSession") is True)
        params: dict[str, Any] = {"cwd": str(self.cwd), "mcpServers": []}
        if agent == "claude":
            params["_meta"] = {
                "claudeCode": {"options": {"allowDangerouslySkipPermissions": False}}
            }
        if self.session_id is not None:
            if caps.get("loadSession") is not True:
                raise AcpError(
                    "ACP adapter does not advertise session/load; no new session was started."
                )
            state = self.request("session/load", {**params, "sessionId": self.session_id})
            if state.get("sessionId", self.session_id) != self.session_id:
                raise AcpError("ACP session/load returned a different session ID.")
            self.event("session_loaded")
        else:
            state = self.request("session/new", params)
            new_id = state.get("sessionId")
            if not isinstance(new_id, str) or not SESSION_ID_RE.fullmatch(new_id):
                raise AcpError("ACP session/new returned an invalid session ID.")
            self.session_id = new_id
            self.event("session_created")

        if agent == "claude":
            # Claude exposes its own plan mode, in addition to the OS write restrictions.
            self.require_claude_plan(state)

        self.prompting = True
        result = self.request(
            "session/prompt",
            {"sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}]},
            native_grok=agent == "grok",
        )
        stop = result.get("stopReason")
        if stop not in ("end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"):
            raise AcpError("ACP prompt returned an unknown stop reason.")
        self.stop_reason = stop
        if stop != "end_turn":
            raise AcpError(f"ACP prompt stopped with {stop}.")
        if not any(part.strip() for part in self.text):
            raise AcpError("ACP prompt completed without an assistant text response.")


def run_readonly_turn(
    *,
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    prompt: str,
    agent: str,
    session_id: str | None,
    timeout_s: int,
) -> dict[str, Any]:
    start = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    io = None
    client = None
    timed_out = False
    error = None
    prev_sigterm = None

    def stop_on_sigterm(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, stop_on_sigterm)
        except ValueError:  # Not the main thread.
            pass
        io = Stdio(proc, start + timeout_s)
        client = AcpSession(io, cwd, session_id)
        client.run(agent, prompt)
    except TimeoutError as exc:
        timed_out, error = True, str(exc)
    except (AcpError, OSError, UnicodeError, ValueError) as exc:
        error = str(exc)
    finally:
        if client is not None and client.stop_reason is not None:
            # Let the adapter flush provider session state after the response.
            proc.stdin.close()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        _terminate_proc_tree(proc)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        _kill_proc_tree(proc)
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        if io is not None:
            io.selector.close()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)

    events = client.event_log() if client is not None else []
    stderr = bytes(io.stderr).decode("utf-8", errors="replace") if io is not None else ""
    if error and not events and "sandbox-exec: sandbox_apply:" in stderr:
        error = "The host refused to start the macOS sandbox; ACP did not run."
    return {
        "exit_code": 1 if error else 0,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - start, 2),
        # Keep an interrupted prompt resumable, but don't promote a session
        # that failed its setup/permission checks into a resumable task.
        "session_id": client.session_id if client is not None and client.prompting else session_id,
        "message": "".join(client.text) if client is not None else "",
        "stderr": stderr,
        "error": error,
        "events": events,
        "audit_counts": client.audit_counts if client is not None else {},
        "events_dropped": client.events_dropped if client is not None else 0,
        "stop_reason": client.stop_reason if client is not None else None,
    }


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
