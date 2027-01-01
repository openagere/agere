"""The ACP client: live updates, a required plan mode, and a cancel.

The adapter under test is a fake ACP agent process of this repository
(``tests/stubs/fake_acp_agent.py``), so no test needs AGY or another vendor.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from agere.app_server._acp_children._acp_client import AcpLaunch, AcpUpdate, run_prompt

FAKE_AGENT = Path(__file__).resolve().parent.parent / "stubs" / "fake_acp_agent.py"


def _launch(
    tmp_path: Path, scenario: dict[str, Any], *, log: Path | None = None
) -> AcpLaunch:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "FAKE_ACP_SCENARIO": json.dumps(scenario),
    }
    if log is not None:
        env["FAKE_ACP_LOG"] = str(log)
    return AcpLaunch(
        provider="fake",
        program=sys.executable,
        arguments=("-u", str(FAKE_AGENT)),
        cwd=tmp_path,
        env=env,
        timeout_seconds=30.0,
    )


def _message(text: str) -> dict[str, Any]:
    return {
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": text},
    }


async def _ignore(_update: AcpUpdate) -> None:
    pass


async def _deny(request: Any) -> str | None:
    return None


def _methods(log: Path) -> list[str]:
    return [
        json.loads(line).get("method", "")
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.mark.asyncio
async def test_live_updates_before_result(tmp_path: Path) -> None:
    """*Prepare*: A fake adapter that sends two public updates before it ends.
    *Do*: Run one prompt with a barrier in the update handler: the first
        update holds the adapter's next message until the test releases it.
    *Assert*: The first update is read while the prompt still runs, the second
        follows it, and only then does the prompt answer.
    """
    launch = _launch(tmp_path, {"updates": [_message("first"), _message("second")]})
    seen: list[AcpUpdate] = []
    first_seen = asyncio.Event()
    release = asyncio.Event()

    async def on_update(update: AcpUpdate) -> None:
        seen.append(update)
        if len(seen) == 1:
            first_seen.set()
            await release.wait()

    task = asyncio.create_task(
        run_prompt(
            launch,
            message="hello",
            plan_mode=None,
            on_update=on_update,
            on_permission=_deny,
        )
    )
    await asyncio.wait_for(first_seen.wait(), timeout=10)
    assert not task.done()
    await asyncio.sleep(0.05)
    assert [item.text for item in seen] == ["first"]
    assert not task.done()

    release.set()
    result = await asyncio.wait_for(task, timeout=20)

    assert result.status == "completed", result
    assert [update.text for update in seen] == ["first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["mode", "sink"])
async def test_failed_delivery_stops_a_silent_adapter(
    tmp_path: Path, failure: str
) -> None:
    log = tmp_path / "failed.log"
    change = {"sessionUpdate": "current_mode_update", "currentModeId": "auto"}
    updates = [change if failure == "mode" else _message("first"), _message("late")]
    launch = _launch(tmp_path, {"updates": updates, "waitForCancel": True}, log=log)
    seen: list[str] = []

    async def reject(item: AcpUpdate) -> None:
        seen.append(item.text)
        raise RuntimeError("private error")

    async with asyncio.timeout(10):
        result = await run_prompt(
            launch,
            message="hello",
            plan_mode="plan",
            on_update=reject,
            on_permission=_deny,
        )
    assert result.status == "failed"
    assert result.error and "private" not in result.error
    assert seen == ([] if failure == "mode" else ["first"])
    assert "session/cancel" in _methods(log)


@pytest.mark.asyncio
async def test_plan_mode_required(tmp_path: Path) -> None:
    """*Prepare*: A fake adapter that offers no ``plan`` mode.
    *Do*: Ask for a planning prompt.
    *Assert*: The prompt is never sent, and the answer says the mode is
        missing.
    """
    log = tmp_path / "agent.log"
    launch = _launch(tmp_path, {"modes": ["ask"], "updates": [_message("no")]}, log=log)

    async def on_update(update: AcpUpdate) -> None:
        raise AssertionError("no update may arrive")

    result = await run_prompt(
        launch,
        message="plan the fix",
        plan_mode="plan",
        on_update=on_update,
        on_permission=_deny,
    )

    assert result.status == "failed", result
    assert "plan" in (result.error or "")
    assert "session/prompt" not in _methods(log)


@pytest.mark.asyncio
async def test_cancel_acp(tmp_path: Path) -> None:
    """*Prepare*: A fake adapter that holds its prompt until it is cancelled.
    *Do*: Cancel as soon as its first update arrives.
    *Assert*: The adapter is told to cancel, the prompt answers cancelled, and
        nothing is reported as completed.
    """
    log = tmp_path / "agent.log"
    launch = _launch(
        tmp_path, {"waitForCancel": True, "updates": [_message("working")]}, log=log
    )
    cancel = asyncio.Event()
    seen: list[AcpUpdate] = []

    async def on_update(update: AcpUpdate) -> None:
        seen.append(update)
        cancel.set()

    result = await asyncio.wait_for(
        run_prompt(
            launch,
            message="do it",
            plan_mode=None,
            on_update=on_update,
            on_permission=_deny,
            cancel=cancel,
        ),
        timeout=30,
    )

    assert result.status == "cancelled", result
    assert [update.text for update in seen] == ["working"]
    assert "session/cancel" in _methods(log)


class _ChildTurn:
    """A child Turn's Session API, recorded as the host calls it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.turn_id = "turn-child-1"

    async def start_external_turn(self, message: str) -> str:
        self.calls.append(("start", message))
        return self.turn_id

    async def output(self, turn_id: str, text: str) -> None:
        self.calls.append(("output", turn_id, text))

    async def tool(
        self, turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
    ) -> Any:
        raise AssertionError("Unexpected tool call")

    async def end(self, turn_id: str, text: str) -> None:
        self.calls.append(("end", turn_id, text))

    async def interrupt(self, turn_id: str, reason: str) -> None:
        self.calls.append(("interrupt", turn_id, reason))


@pytest.mark.asyncio
async def test_acp_child_drives_its_turn(tmp_path: Path) -> None:
    """*Prepare*: A fake adapter that sends two public texts and ends.
    *Do*: Run one prompt as a child Session's externally driven Turn.
    *Assert*: The Turn starts with the brief, each text arrives as ordered
        output, and the Turn ends once with the whole answer.
    """
    from agere.app_server._acp_children import run_acp_child

    launch = _launch(tmp_path, {"updates": [_message("first "), _message("second")]})
    api = _ChildTurn()

    result = await asyncio.wait_for(
        run_acp_child(
            api, launch, message="the brief", plan_mode=None, on_permission=_deny
        ),
        timeout=30,
    )

    assert result.status == "completed", result
    assert result.text == "first second"
    assert api.calls == [
        ("start", "the brief"),
        ("output", "turn-child-1", "first "),
        ("output", "turn-child-1", "second"),
        ("end", "turn-child-1", ""),
    ]


@pytest.mark.asyncio
async def test_a_cancelled_prompt_interrupts_the_turn(tmp_path: Path) -> None:
    """*Prepare*: A fake adapter that waits for a cancel.
    *Do*: Run the prompt as a child Turn and cancel it from its first update.
    *Assert*: The Turn is interrupted with the adapter's reason, and no answer
        is ended into it.
    """
    from agere.app_server._acp_children import run_acp_child

    launch = _launch(
        tmp_path, {"waitForCancel": True, "updates": [_message("working")]}
    )
    api = _ChildTurn()
    cancel = asyncio.Event()
    task = asyncio.create_task(
        run_acp_child(
            api,
            launch,
            message="the brief",
            plan_mode=None,
            on_permission=_deny,
            cancel=cancel,
        )
    )
    async with asyncio.timeout(10):
        while not any(call[0] == "output" for call in api.calls):
            await asyncio.sleep(0.01)
    cancel.set()
    result = await asyncio.wait_for(task, timeout=30)

    assert result.status == "cancelled", result
    assert [call[0] for call in api.calls] == ["start", "output", "interrupt"]
    assert api.calls[-1][2] == "cancelled"


@pytest.mark.asyncio
async def test_the_child_turn_speaks_the_session_api() -> None:
    """*Prepare*: A child Session ID and a recorder standing in for the
        Session API transport.
    *Do*: Drive the child's Turn through ``SessionApiChildTurn``.
    *Assert*: Each step is one Session API procedure, with the child's ID and
        the turn the start answered.
    """
    from agere.app_server._acp_children import SessionApiChildTurn

    calls: list[tuple[str, dict[str, Any]]] = []

    async def request(method: str, params: Any, _response: Any) -> Any:
        calls.append((method, params.model_dump(by_alias=True)))

        class _Reply:
            turn_id = "turn-child-9"
            content = "the file says hello"
            is_error = False

        return _Reply()

    api = SessionApiChildTurn(request, "child-9")
    turn_id = await api.start_external_turn("the brief")
    await api.output(turn_id, "hello")
    tool = await api.tool(
        turn_id, call_id="call-1", name="read_file", arguments={"path": "note.txt"}
    )
    await api.end(turn_id, "hello there")
    await api.interrupt(turn_id, "cancelled")

    assert turn_id == "turn-child-9"
    assert tool.content == "the file says hello" and not tool.is_error
    assert [method for method, _params in calls] == [
        "app_server/session/external/start",
        "app_server/session/external/output",
        "app_server/session/external/tool",
        "app_server/session/external/end",
        "app_server/session/turn/interrupt",
    ]
    assert calls[2][1]["name"] == "read_file"
    assert calls[2][1]["arguments"] == {"path": "note.txt"}
    assert calls[2][1]["callId"] == "call-1"
    assert calls[0][1]["sessionId"] == "child-9"
    assert calls[0][1]["message"] == "the brief"
    assert calls[1][1]["turnId"] == "turn-child-9"
    assert calls[1][1]["text"] == "hello"
    assert calls[4][1]["expectedTurnId"] == "turn-child-9"
    assert calls[4][1]["reason"] == "cancelled"


@pytest.mark.parametrize("reason", ["max_tokens", "refusal"])
@pytest.mark.asyncio
async def test_incomplete_answer_cannot_complete(tmp_path: Path, reason: str) -> None:
    from agere.app_server._acp_children import run_acp_child

    api = _ChildTurn()
    result = await run_acp_child(
        api,
        _launch(tmp_path, {"updates": [_message("partial")], "stopReason": reason}),
        message="plan",
        plan_mode=None,
        on_permission=_deny,
    )
    assert result.status == "failed"
    assert api.calls[-1][0] == "interrupt"


@pytest.mark.asyncio
async def test_approved_permission_serializes_the_selected_option(
    tmp_path: Path,
) -> None:
    from agere.app_server._acp_children import run_acp_child
    from agere.app_server._acp_children._acp_client import PermissionRequest

    async def allow(request: PermissionRequest) -> str:
        assert request.title == "write"
        assert request.options[0].kind == "allow_once"
        return request.options[0].option_id

    api = _ChildTurn()
    result = await run_acp_child(
        api,
        _launch(tmp_path, {"updates": [_message("answer")], "permission": True}),
        message="plan",
        plan_mode=None,
        on_permission=allow,
    )
    assert result.status == "completed", result


@pytest.mark.asyncio
async def test_output_limit_stops_turn(tmp_path: Path) -> None:
    from dataclasses import replace

    from agere.app_server._acp_children import run_acp_child

    api = _ChildTurn()
    launch = replace(
        _launch(tmp_path, {"updates": [_message("a"), _message("abc")]}),
        max_output_bytes=3,
    )
    result = await run_acp_child(
        api, launch, message="plan", plan_mode=None, on_permission=_deny
    )
    assert result.status == "failed"
    assert api.calls[-1][0] == "interrupt"


@pytest.mark.asyncio
async def test_cancelling_the_parent_task_notifies_the_adapter(tmp_path: Path) -> None:
    log = tmp_path / "parent.log"
    ready = asyncio.Event()

    async def observe(_update: AcpUpdate) -> None:
        ready.set()

    launch = _launch(
        tmp_path, {"waitForCancel": True, "updates": [_message("ready")]}, log=log
    )
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        task = group.create_task(
            run_prompt(
                launch,
                message="hello",
                plan_mode="plan",
                on_update=observe,
                on_permission=_deny,
            )
        )
        await ready.wait()
        task.cancel()
    assert task.cancelled()
    assert _methods(log).count("session/cancel") == 1


@pytest.mark.asyncio
async def test_prompt_timeout_sends_one_session_cancel(tmp_path: Path) -> None:
    from dataclasses import replace

    log = tmp_path / "timeout.log"
    launch = _launch(tmp_path, {"waitForCancel": True}, log=log)

    async def observe(_item: AcpUpdate) -> None:
        raise AssertionError("Unexpected public output")

    result = await run_prompt(
        replace(launch, timeout_seconds=3),
        message="wait",
        plan_mode="plan",
        on_update=observe,
        on_permission=_deny,
    )
    assert result.status == "failed" and any(
        phrase in (result.error or "")
        for phrase in ("no activity for", "run limit", "did not answer")
    )
    assert _methods(log).count("session/cancel") == 1


@pytest.mark.asyncio
async def test_cancel_silent_initialization(tmp_path: Path) -> None:
    log = tmp_path / "init.log"
    cancel = asyncio.Event()

    async def update(_item: AcpUpdate) -> None:
        raise AssertionError("Unexpected public output")

    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        task = group.create_task(
            run_prompt(
                _launch(tmp_path, {"hangInitialize": True}, log=log),
                message="never sent",
                plan_mode="plan",
                on_update=update,
                on_permission=_deny,
                cancel=cancel,
            )
        )
        while not log.exists() or not log.stat().st_size:
            await asyncio.sleep(0.02)
        cancel.set()
    assert task.result().status == "cancelled"
    # The SDK may also cancel the pending JSON-RPC request on teardown.
    methods = _methods(log)
    assert methods[0] == "initialize"
    assert set(methods[1:]) <= {"$/cancel_request"}


@pytest.mark.asyncio
async def test_denied_permission_selects_reject_once_and_continues(
    tmp_path: Path,
) -> None:
    log = tmp_path / "deny.log"
    launch = _launch(
        tmp_path,
        {
            "permission": True,
            "permissionTitle": "rm -rf /tmp/x",
            "permissionKind": "execute",
            "permissionRawInput": {"command": "rm -rf /tmp/x"},
            "continueAfterDeny": True,
            "updates": [_message("before ")],
            "afterDenyUpdates": [_message("continued")],
        },
        log=log,
    )
    seen: list[str] = []

    async def on_update(update: AcpUpdate) -> None:
        if update.kind == "text":
            seen.append(update.text)

    result = await run_prompt(
        launch,
        message="inspect",
        plan_mode="plan",
        on_update=on_update,
        on_permission=_deny,
    )
    assert result.status == "completed", result
    assert result.permission_denials == 1
    assert seen == ["before ", "continued"]
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reply = next(msg for msg in sent if msg.get("id") == 9001)
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}


@pytest.mark.asyncio
async def test_cancel_during_permission_sends_cancelled_outcome(tmp_path: Path) -> None:
    log = tmp_path / "cancel_perm.log"
    cancel = asyncio.Event()

    async def on_permission(_request: Any) -> str | None:
        cancel.set()
        return None

    async def on_update(_update: AcpUpdate) -> None:
        pass

    result = await run_prompt(
        _launch(tmp_path, {"permission": True, "permissionKind": "execute"}, log=log),
        message="inspect",
        plan_mode="plan",
        on_update=on_update,
        on_permission=on_permission,
        cancel=cancel,
    )
    assert result.status == "cancelled", result
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reply = next(msg for msg in sent if msg.get("id") == 9001)
    assert reply["result"]["outcome"] == {"outcome": "cancelled"}


@pytest.mark.asyncio
async def test_permission_callback_exception_returns_cancelled_outcome(
    tmp_path: Path,
) -> None:
    log = tmp_path / "perm_err.log"

    async def boom(_request: Any) -> str | None:
        raise ValueError("ask_user_question cancelled")

    async def on_update(_update: AcpUpdate) -> None:
        pass

    result = await run_prompt(
        _launch(
            tmp_path,
            {
                "permission": True,
                "permissionKind": "execute",
                "continueAfterDeny": True,
            },
            log=log,
        ),
        message="inspect",
        plan_mode="plan",
        on_update=on_update,
        on_permission=boom,
    )
    assert result.status in {"completed", "cancelled", "failed"}
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reply = next(msg for msg in sent if msg.get("id") == 9001)
    assert "error" not in reply
    assert reply["result"]["outcome"] == {"outcome": "cancelled"}


def test_env_inheritance_and_auth_error_code(monkeypatch: pytest.MonkeyPatch) -> None:
    import acp

    from agere.app_server._acp_children._acp_client import (
        _inherited_env,
        _is_auth_error,
    )

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/home/user/.config")
    monkeypatch.setenv("AGERE_ACP_AGY_RUNNER", "C:/secret/runner.exe")
    monkeypatch.setenv("AGERE_API_KEY", "sk-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-secret")
    env = _inherited_env()
    assert env.get("HTTP_PROXY") == "http://127.0.0.1:8888"
    assert env.get("SSL_CERT_FILE") == "/etc/ssl/cert.pem"
    assert env.get("XDG_CONFIG_HOME") == "/home/user/.config"
    assert "AGERE_ACP_AGY_RUNNER" not in env
    assert "AGERE_API_KEY" not in env
    assert "GITHUB_TOKEN" not in env

    assert _is_auth_error(acp.RequestError(-32000, "登录已过期"))
    assert _is_auth_error(acp.RequestError(-32603, "Please authenticate first"))
    assert not _is_auth_error(acp.RequestError(-32602, "Invalid params"))


def test_effective_timeouts_honor_an_explicit_cap() -> None:
    from dataclasses import replace

    from agere.app_server._acp_children._acp_client import _effective_timeouts

    base = AcpLaunch("fake", "x", (), Path("."))
    # No cap: the layered defaults stand, including the 30 minute total.
    assert _effective_timeouts(base) == (60.0, 180.0, 600.0, 1800.0)
    assert _effective_timeouts(replace(base, timeout_seconds=600.0)) == (
        60.0,
        180.0,
        600.0,
        600.0,
    )
    # An explicit cap below the defaults caps every layer.
    assert _effective_timeouts(replace(base, timeout_seconds=30.0)) == (
        30.0,
        30.0,
        30.0,
        30.0,
    )
    # A cap at or above the default total is no longer silently ignored.
    assert _effective_timeouts(replace(base, timeout_seconds=900.0)) == (
        60.0,
        180.0,
        600.0,
        900.0,
    )


def test_tool_output_text_reads_diff_and_terminal_content() -> None:
    from acp import schema

    from agere.app_server._acp_children._acp_client import _tool_output_text

    edit = schema.ToolCallStart(
        tool_call_id="t1",
        title="edit",
        kind="edit",
        content=[
            schema.FileEditToolCallContent(
                path="/repo/a.py", old_text="x = 1", new_text="x = 2"
            )
        ],
    )
    assert "[diff: /repo/a.py]" in _tool_output_text(edit)
    assert "x = 2" in _tool_output_text(edit)

    terminal = schema.ToolCallStart(
        tool_call_id="t2",
        title="shell",
        kind="execute",
        content=[schema.TerminalToolCallContent(terminal_id="term-1")],
    )
    assert _tool_output_text(terminal) == "[terminal: term-1]"

    text = schema.ToolCallStart(
        tool_call_id="t3",
        title="read",
        kind="read",
        content=[
            schema.ContentToolCallContent(content=schema.TextContentBlock(text="hello"))
        ],
    )
    assert _tool_output_text(text) == "hello"


@pytest.mark.asyncio
async def test_extension_notification_is_ignored_and_extension_request_names_method(
    tmp_path: Path,
) -> None:
    import acp

    from agere.app_server._acp_children._acp_client import _HostClient

    async def _noop(_item: AcpUpdate) -> None:
        pass

    async def _deny(_request: Any) -> str | None:
        return None

    client = _HostClient(_noop, _deny, AcpLaunch("fake", "x", (), tmp_path))
    assert await client.ext_notification("vendor/note", {}) is None
    with pytest.raises(acp.RequestError) as caught:
        await client.ext_method("vendor/ask", {})
    assert caught.value.data == {"method": "vendor/ask"}


@pytest.mark.asyncio
async def test_tool_progress_keeps_a_settled_status() -> None:
    from acp import schema

    from agere.app_server._acp_children._acp_client import _HostClient
    from agere.app_server._acp_children._progress import ChildActivityFeed
    from agere.app_server.models import CompletedEffectState, PublicEffectEntry

    published: list[list[Any]] = []

    async def publish(_child: str, _turn: str, entries: list[Any]) -> None:
        published.append(entries)

    async def _noop(_item: AcpUpdate) -> None:
        pass

    async def _deny(_request: Any) -> str | None:
        return None

    launch = AcpLaunch("fake", "x", (), Path("."))
    client = _HostClient(_noop, _deny, launch)
    client.session_id = "s1"
    client.accepting = True
    client.active.set()
    await client.session_update(
        "s1",
        schema.ToolCallStart(
            tool_call_id="t1", title="shell", kind="execute", status="in_progress"
        ),
    )
    assert "t1" in client.active_tools
    await client.session_update(
        "s1", schema.ToolCallProgress(tool_call_id="t1", status="completed")
    )
    assert "t1" not in client.active_tools
    # A later update without a status must not bring the tool back to running.
    await client.session_update(
        "s1", schema.ToolCallProgress(tool_call_id="t1", raw_output="done")
    )
    assert "t1" not in client.active_tools

    feed = ChildActivityFeed("child-1", "turn-1", publish)
    await feed.update(
        AcpUpdate(
            kind="tool",
            tool_call_id="t1",
            title="shell",
            status="in_progress",
            tool_kind="execute",
        )
    )
    await feed.update(
        AcpUpdate(kind="tool", tool_call_id="t1", title="shell", status="completed")
    )
    await feed.update(
        AcpUpdate(kind="tool", tool_call_id="t1", title="shell", status=None)
    )
    entry = next(
        item
        for item in published[-1]
        if isinstance(item, PublicEffectEntry) and item.tool_call_id == "t1"
    )
    assert isinstance(entry.state, CompletedEffectState)


@pytest.mark.asyncio
async def test_result_text_populated_on_completion(tmp_path: Path) -> None:
    launch = _launch(tmp_path, {"updates": [_message("hello "), _message("world")]})

    async def on_update(_update: AcpUpdate) -> None:
        pass

    result = await run_prompt(
        launch, message="hi", plan_mode=None, on_update=on_update, on_permission=_deny
    )
    assert result.status == "completed"
    assert result.text == "hello world"


@pytest.mark.asyncio
async def test_watchdog_distinguishes_idle_and_tool_timeouts() -> None:
    from agere.app_server._acp_children._acp_client import _HostClient, _watchdog_error

    async def _noop(_item: Any) -> None:
        pass

    async def _allow(_req: Any) -> str | None:
        return None

    client = _HostClient(_noop, _allow, AcpLaunch("fake", "x", (), Path(".")))
    # Before prompt starts, startup timeout triggers.
    assert (
        _watchdog_error(
            client,
            idle_elapsed=61.0,
            active_elapsed=61.0,
            startup_limit=60.0,
            idle_limit=180.0,
            tool_idle_limit=600.0,
            max_total_limit=1800.0,
        )
        == "The adapter failed to initialize within 60 s."
    )
    # After prompt starts with no active tool, idle timeout triggers.
    client.started_prompt = True
    assert (
        _watchdog_error(
            client,
            idle_elapsed=181.0,
            active_elapsed=181.0,
            startup_limit=60.0,
            idle_limit=180.0,
            tool_idle_limit=600.0,
            max_total_limit=1800.0,
        )
        == "The adapter stopped responding (no activity for 180 s)."
    )
    # With an active tool, tool-idle timeout names the tool.
    client.active_tools["t1"] = "pytest tests/app_server"
    assert (
        _watchdog_error(
            client,
            idle_elapsed=200.0,
            active_elapsed=200.0,
            startup_limit=60.0,
            idle_limit=180.0,
            tool_idle_limit=600.0,
            max_total_limit=1800.0,
        )
        is None
    )
    msg = _watchdog_error(
        client,
        idle_elapsed=601.0,
        active_elapsed=601.0,
        startup_limit=60.0,
        idle_limit=180.0,
        tool_idle_limit=600.0,
        max_total_limit=1800.0,
    )
    assert (
        msg
        == "The adapter timed out while running `pytest tests/app_server` (600 s without output)."
    )
    # Max total cap triggers even if active tool has not exceeded tool idle limit.
    assert (
        _watchdog_error(
            client,
            idle_elapsed=10.0,
            active_elapsed=1801.0,
            startup_limit=60.0,
            idle_limit=180.0,
            tool_idle_limit=600.0,
            max_total_limit=1800.0,
        )
        == "The adapter exceeded the 1800 s run limit."
    )


@pytest.mark.asyncio
async def test_watchdog_pauses_while_waiting_for_permission(tmp_path: Path) -> None:
    log = tmp_path / "pause_perm.log"
    base = _launch(
        tmp_path,
        {
            "permission": True,
            "permissionKind": "execute",
            "permissionTitle": "python slow.py",
            "continueAfterDeny": True,
            "updates": [_message("ok ")],
            "afterDenyUpdates": [_message("done")],
        },
        log=log,
    )
    launch = AcpLaunch(
        provider=base.provider,
        program=base.program,
        arguments=base.arguments,
        cwd=base.cwd,
        env=base.env,
        startup_timeout_seconds=10.0,
        idle_timeout_seconds=0.35,
        tool_idle_timeout_seconds=0.35,
        max_total_timeout_seconds=10.0,
    )

    async def slow_permission(_req: Any) -> str | None:
        # Longer than idle_timeout_seconds: watchdog must pause while user decides.
        await asyncio.sleep(0.7)
        return None

    async def on_update(_update: AcpUpdate) -> None:
        pass

    result = await run_prompt(
        launch,
        message="inspect",
        plan_mode="plan",
        on_update=on_update,
        on_permission=slow_permission,
    )
    assert result.status == "completed", result
    assert result.text == "ok done"


@pytest.mark.asyncio
async def test_streaming_updates_keep_idle_watchdog_alive(tmp_path: Path) -> None:
    log = tmp_path / "silent_hang.log"
    base = _launch(
        tmp_path,
        {
            "waitForCancel": True,
            "updates": [
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "t1",
                    "title": "long search",
                    "kind": "execute",
                    "status": "in_progress",
                }
            ],
        },
        log=log,
    )
    launch = AcpLaunch(
        provider=base.provider,
        program=base.program,
        arguments=base.arguments,
        cwd=base.cwd,
        env=base.env,
        startup_timeout_seconds=10.0,
        idle_timeout_seconds=0.4,
        tool_idle_timeout_seconds=0.5,
        max_total_timeout_seconds=10.0,
    )

    async def on_update(_update: AcpUpdate) -> None:
        pass

    result = await run_prompt(
        launch,
        message="hang",
        plan_mode="plan",
        on_update=on_update,
        on_permission=_deny,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert "long search" in result.error
    assert "session/cancel" in _methods(log)


@pytest.mark.asyncio
async def test_silent_idle_hang_times_out_and_cancels(tmp_path: Path) -> None:
    log = tmp_path / "idle_hang.log"
    base = _launch(tmp_path, {"waitForCancel": True}, log=log)
    launch = AcpLaunch(
        provider=base.provider,
        program=base.program,
        arguments=base.arguments,
        cwd=base.cwd,
        env=base.env,
        startup_timeout_seconds=10.0,
        idle_timeout_seconds=0.35,
        tool_idle_timeout_seconds=5.0,
        max_total_timeout_seconds=10.0,
    )

    async def on_update(_update: AcpUpdate) -> None:
        pass

    result = await run_prompt(
        launch,
        message="hang",
        plan_mode="plan",
        on_update=on_update,
        on_permission=_deny,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert "no activity for" in result.error
    assert "session/cancel" in _methods(log)


def _mode(value: str) -> dict[str, Any]:
    return {
        "id": "policy",
        "category": "mode",
        "name": "Mode",
        "type": "select",
        "currentValue": value,
        "options": [{"name": name, "value": name} for name in ("ask", "plan")],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("via_config", [False, True])
async def test_config_mode_drift_stops_delivery(
    tmp_path: Path, via_config: bool
) -> None:
    updates = [
        {"sessionUpdate": "config_option_update", "configOptions": [_mode("ask")]},
        _message("late"),
    ]
    scenario: dict[str, Any] = {"updates": updates}
    if via_config:
        scenario.update(configOptions=[_mode("ask")], applied=[_mode("plan")])
    result = await run_prompt(
        _launch(tmp_path, scenario),
        message="test",
        plan_mode="plan",
        on_permission=_deny,
        on_update=_ignore,
    )
    assert result.status == "failed"
    assert result.error == "The adapter left the required planning mode."
    assert not result.text


@pytest.mark.asyncio
async def test_wrong_config_echo_never_starts_prompt(tmp_path: Path) -> None:
    log = tmp_path / "messages"
    launch = _launch(
        tmp_path, {"configOptions": [_mode("ask")], "applied": [_mode("ask")]}, log=log
    )
    result = await run_prompt(
        launch, message="test", plan_mode="plan", on_permission=_deny, on_update=_ignore
    )
    assert result.status == "failed"
    assert "session/prompt" not in _methods(log)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["browser", "other", "terminal", None])
async def test_authentication_uses_only_selected_advertised_method(
    tmp_path: Path, choice: str | None
) -> None:
    from dataclasses import replace

    from acp import schema

    async def choose(methods: tuple[schema.AuthMethodAgent, ...]) -> str | None:
        assert [m.id for m in methods] == ["browser"]
        return choice

    log = tmp_path / "messages"
    launch = _launch(
        tmp_path,
        {
            "capabilities": {"sessionCapabilities": {"close": {}}},
            "authMethods": [
                {"id": "browser", "name": "Sign in"},
                {"id": "terminal", "name": "Local", "type": "terminal"},
            ],
            "authId": "browser",
            "updates": [_message("ready")],
        },
        log=log,
    )
    result = await run_prompt(
        replace(launch, on_authenticate=choose),
        message="test",
        plan_mode=None,
        on_permission=_deny,
        on_update=_ignore,
    )
    if choice == "browser":
        assert result.status == "completed"
        assert _methods(log) == [
            "initialize",
            "session/new",
            "authenticate",
            "session/new",
            "session/prompt",
            "session/close",
        ]
    else:
        assert result.status == "failed"
        assert _methods(log) == ["initialize", "session/new"]


@pytest.mark.asyncio
async def test_partial_answer_retains_usage_and_media(tmp_path: Path) -> None:
    from agere.app_server._acp_children import run_acp_child
    from agere.app_server._acp_children._progress import ChildActivityFeed
    from agere.app_server.models import PublicHistoryEntry, PublicMessageEntry

    snapshots: list[list[PublicHistoryEntry]] = []

    async def publish(
        _child: str, _turn: str, entries: list[PublicHistoryEntry]
    ) -> None:
        snapshots.append(entries)

    api = _ChildTurn()
    activity = ChildActivityFeed("child", api.turn_id, publish)
    usage = {"totalTokens": 10, "inputTokens": 8, "outputTokens": 2}
    scenario = {
        "updates": [
            {"sessionUpdate": "usage_update", "used": 9, "size": 512},
            {
                "sessionUpdate": "plan",
                "entries": [
                    {"content": "Inspect", "status": "pending", "priority": "high"}
                ],
            },
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "image", "mimeType": "image/png", "data": "YQ=="},
            },
            _message("partial"),
        ],
        "usage": usage,
        "stopReason": "max_turn_requests",
    }
    result = await run_acp_child(
        api,
        _launch(tmp_path, scenario),
        message="test",
        plan_mode=None,
        on_permission=_deny,
        on_activity=activity.update,
    )
    assert result.status == "partial"
    assert api.calls[-1][0] == "end"
    assert "partial" in result.text
    assert result.usage and result.usage["used"] == 9
    assert result.usage["total_tokens"] == 10
    messages = [m for m in snapshots[-1] if isinstance(m, PublicMessageEntry)]
    assert any("[pending] Inspect" in m.text for m in messages)
    assert any(m.images and m.images[0].mime_type == "image/png" for m in messages)
    assert any("Token usage" in m.text and "10" in m.text for m in messages)


@pytest.mark.asyncio
async def test_stderr_keeps_draining_after_long_line() -> None:
    from collections import deque

    from agere.app_server._acp_children._acp_client import _drain_stderr

    stream = asyncio.StreamReader(limit=16)
    stream.feed_data(b"x" * 40000 + b"\nnext\n")
    stream.feed_eof()
    lines: deque[str] = deque(maxlen=2)
    await _drain_stderr(stream, lines)
    assert list(lines) == ["x" * 300, "next"]
    assert stream.at_eof()


@pytest.mark.asyncio
async def test_tool_window_evicts_oldest_without_aborting() -> None:
    from agere.app_server._acp_children._progress import ChildActivityFeed, TurnProgress
    from agere.app_server.models import ChildProgress, PublicHistoryEntry

    progress: list[ChildProgress] = []
    snapshot: list[PublicHistoryEntry] = []

    async def publish(_child: str, _turn: str, value: ChildProgress | None) -> None:
        if value:
            progress.append(value)

    async def activity(
        _child: str, _turn: str, entries: list[PublicHistoryEntry]
    ) -> None:
        snapshot[:] = entries

    feed = ChildActivityFeed("child", "turn", activity)
    turn = TurnProgress("child", "turn", publish)
    for i in range(300):
        update = AcpUpdate(
            kind="tool", tool_call_id=str(i), title="read", status="completed"
        )
        await turn.update(update)
        await feed.update(update)
    await feed.finish(committed=True)
    assert progress[-1].tools[-1].number == 300
    assert len(snapshot) == 256
    assert snapshot[0].id == "acp-tool-turn-44"
    assert snapshot[-1].id == "acp-tool-turn-299"


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
async def test_adapter_scope_reaps_owned_tree_on_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, windows: bool, cancel: bool
) -> None:
    from unittest.mock import AsyncMock, Mock

    from agere.app_server._acp_children import _acp_client as client
    from agere.core.utils._windows_job_process import WindowsJobProcess

    proc = Mock(spec=asyncio.subprocess.Process)
    job = Mock(spec=WindowsJobProcess)
    job.process = proc
    spawn_job = AsyncMock(return_value=job)
    spawn_posix = AsyncMock(return_value=proc)
    kill_group = AsyncMock()
    monkeypatch.setattr(client, "is_windows", lambda: windows)
    monkeypatch.setattr(client, "spawn_in_windows_job", spawn_job)
    monkeypatch.setattr(client.asyncio, "create_subprocess_exec", spawn_posix)
    monkeypatch.setattr(client, "kill_async_subprocess", kill_group)
    launch = AcpLaunch("fake", "launcher", (), tmp_path)
    try:
        async with client._adapter_process(launch, {"HOME": "example"}) as owned:
            assert owned is proc
            if cancel:
                raise asyncio.CancelledError
    except asyncio.CancelledError:
        assert cancel
    if windows:
        job.terminate.assert_awaited_once()
        job.close.assert_called_once()
        assert spawn_job.call_args.kwargs["env"] == {"HOME": "example"}
        kill_group.assert_not_awaited()
    else:
        assert spawn_posix.call_args.kwargs["start_new_session"]
        kill_group.assert_awaited_once_with(proc)
        spawn_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_status_reports_startup_phases_without_polluting_on_update(
    tmp_path: Path,
) -> None:
    statuses: list[str] = []
    updates: list[AcpUpdate] = []

    async def on_status(text: str) -> None:
        statuses.append(text)

    async def on_update(update: AcpUpdate) -> None:
        updates.append(update)

    base = _launch(tmp_path, {"updates": [_message("ok")]})
    launch = AcpLaunch(
        provider="AGY",
        program=base.program,
        arguments=base.arguments,
        cwd=base.cwd,
        env=base.env,
        on_status=on_status,
    )
    result = await run_prompt(
        launch,
        message="hello",
        plan_mode="plan",
        on_update=on_update,
        on_permission=_deny,
    )
    assert result.status == "completed"
    assert statuses == [
        "Starting AGY adapter…",
        "Opening ACP session…",
        "Waiting for AGY response…",
    ]
    assert [u.text for u in updates if u.kind == "text"] == ["ok"]


@pytest.mark.asyncio
async def test_structured_tool_input_counts_toward_budget(tmp_path: Path) -> None:
    from acp import schema

    from agere.app_server._acp_children._acp_client import _HostClient

    client = _HostClient(
        _ignore, _deny, AcpLaunch("test", "fake", (), tmp_path, max_output_bytes=150)
    )
    client.accepting = True
    client.session_id = "s"
    await client.session_update(
        "s",
        schema.ToolCallStart(
            tool_call_id="tool",
            title="read",
            kind="read",
            raw_input={"path": "x" * 200},
        ),
    )
    assert client.error == "External output exceeds the approved limit"


@pytest.mark.asyncio
async def test_partial_turn_flushes_buffered_content_and_aborts_pending_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agere.app_server._acp_children import _progress

    monkeypatch.setattr(_progress, "_PUBLISH_INTERVAL_S", 60)
    snapshots: list[list[Any]] = []

    async def publish(_c: str, _t: str, entries: list[Any]) -> None:
        snapshots.append(entries)

    feed = _progress.ChildActivityFeed("child", "turn", publish)
    for text in ("look", "ing"):
        await feed.update(AcpUpdate(kind="thought", text=text))
    for text in ("good", "bye"):
        await feed.append_text(text)
    await feed.update(
        AcpUpdate(kind="tool", tool_call_id="t", title="inspect", status="pending")
    )
    await feed.finish(committed=True, status="partial")
    assert snapshots[-2][1].content[0].text == "goodbye"
    assert snapshots[-1][0].text == "looking"
    assert snapshots[-1][1].state.status == "failed"
    assert len(snapshots) == 4


@pytest.mark.asyncio
async def test_doctor_checks_mode_without_prompt_or_permission(tmp_path: Path) -> None:
    from dataclasses import replace

    log = tmp_path / "doctor.log"
    launch = replace(
        _launch(
            tmp_path, {"capabilities": {"sessionCapabilities": {"close": {}}}}, log=log
        ),
        probe_only=True,
    )
    result = await run_prompt(
        launch, message="", plan_mode="plan", on_update=_ignore, on_permission=_deny
    )
    assert result.status == "completed"
    assert "Confirmed mode: plan" in result.text
    assert _methods(log) == [
        "initialize",
        "session/new",
        "session/set_mode",
        "session/close",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("supported", "mode"), [(True, "plan"), (True, "chat"), (False, "plan")]
)
async def test_restore_session_checks_capabilities_and_ignores_replay(
    tmp_path: Path, supported: bool, mode: str
) -> None:
    from dataclasses import replace

    log = tmp_path / "resume.log"
    launch = _launch(
        tmp_path,
        {
            "capabilities": {"loadSession": supported},
            "modes": [mode],
            "replay": [_message("old reply")],
            "updates": [_message("new reply")],
        },
        log=log,
    )
    result = await run_prompt(
        replace(launch, load_session_id="fake-session-1"),
        message="again",
        plan_mode="plan",
        on_update=_ignore,
        on_permission=_deny,
    )
    assert "session/new" not in _methods(log)
    if not supported or mode != "plan":
        assert result.status == "failed"
        assert "session/prompt" not in _methods(log)
        return
    assert _methods(log) == [
        "initialize",
        "session/load",
        "session/set_mode",
        "session/prompt",
    ]
    assert result.text == "new reply"
    assert result.resumable_id == "fake-session-1"


@pytest.mark.asyncio
async def test_tool_bursts_coalesce_without_losing_final_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agere.app_server._acp_children import _progress

    monkeypatch.setattr(_progress, "_PUBLISH_INTERVAL_S", 60)
    sizes: list[int] = []

    async def publish(_c: str, _t: str, entries: list[Any]) -> None:
        sizes.append(len(entries))

    feed = _progress.ChildActivityFeed("child", "turn", publish)
    for i in range(200):
        await feed.update(
            AcpUpdate(
                kind="tool", tool_call_id=str(i), title="inspect", status="completed"
            )
        )
    await feed.finish(committed=True)
    assert sizes == [1, 200]


@pytest.mark.asyncio
async def test_client_enforces_allow_once_and_ignores_notify_mcp(
    tmp_path: Path,
) -> None:
    from acp import schema

    from agere.app_server._acp_children._acp_client import (
        AcpLaunch,
        _configure_plan_mode,
        _HostClient,
    )

    launch = AcpLaunch(provider="fake", program="fake", arguments=(), cwd=tmp_path)
    client = _HostClient(_ignore, _deny, launch)
    client.active.set()
    client.session_id = "s"
    options = [
        schema.PermissionOption(option_id="always", name="Always", kind="allow_always"),
        schema.PermissionOption(option_id="once", name="Once", kind="allow_once"),
        schema.PermissionOption(option_id="no", name="No", kind="reject_once"),
    ]
    denied = client._select_permission_response("always", options)
    assert isinstance(denied.outcome, schema.AllowedOutcome)
    assert denied.outcome.option_id == "no"
    assert client.permission_denials == 1

    direct_reject = client._select_permission_response("no", options)
    assert isinstance(direct_reject.outcome, schema.AllowedOutcome)
    assert direct_reject.outcome.option_id == "no"
    assert client.permission_denials == 2

    allowed = client._select_permission_response("once", options)
    assert isinstance(allowed.outcome, schema.AllowedOutcome)
    assert allowed.outcome.option_id == "once"
    assert client.permission_denials == 2

    dup = await client.request_permission(
        "s", schema.ToolCallUpdate(tool_call_id="tc"), [options[0], options[0]]
    )
    assert isinstance(dup.outcome, schema.DeniedOutcome)
    assert client.permission_denials == 3

    await client.notify_mcp()

    calls: list[str] = []

    class _FakeConn:
        async def initialize(
            self, *, protocol_version: int, client_info: schema.Implementation
        ) -> schema.InitializeResponse:
            raise AssertionError("unused")

        async def authenticate(self, *, method_id: str) -> object:
            raise AssertionError("unused")

        async def new_session(self, *, cwd: str) -> schema.NewSessionResponse:
            raise AssertionError("unused")

        async def load_session(
            self, *, cwd: str, session_id: str
        ) -> schema.LoadSessionResponse | None:
            raise AssertionError("unused")

        async def prompt(
            self, *, session_id: str, prompt: Any
        ) -> schema.PromptResponse:
            raise AssertionError("unused")

        async def cancel(self, *, session_id: str) -> object:
            raise AssertionError("unused")

        async def close_session(self, session_id: str) -> object:
            raise AssertionError("unused")

        async def set_config_option(
            self, *, config_id: str, session_id: str, value: str | bool
        ) -> schema.SetSessionConfigOptionResponse:
            calls.append(f"config:{config_id}={value}")
            return schema.SetSessionConfigOptionResponse(
                config_options=[
                    schema.SessionConfigOptionSelect(
                        id=config_id,
                        name="Mode",
                        category="mode",
                        current_value=str(value),
                        options=[
                            schema.SessionConfigSelectOption(value="plan", name="Plan")
                        ],
                    )
                ]
            )

        async def set_session_mode(self, *, session_id: str, mode_id: str) -> object:
            calls.append(f"mode:{mode_id}")
            return {}

    session = schema.NewSessionResponse(
        session_id="s",
        modes=schema.SessionModeState(
            current_mode_id="ask",
            available_modes=[
                schema.SessionMode(id="ask", name="Ask"),
                schema.SessionMode(id="plan", name="Plan"),
            ],
        ),
        config_options=[
            schema.SessionConfigOptionSelect(
                id="mode",
                name="Mode",
                category="mode",
                current_value="ask",
                options=[
                    schema.SessionConfigSelectOption(value="ask", name="Ask"),
                    schema.SessionConfigSelectOption(value="plan", name="Plan"),
                ],
            )
        ],
    )
    await _configure_plan_mode(client, _FakeConn(), session, "plan")
    assert calls == ["config:mode=plan"]


def test_external_turn_driver_rejects_empty_end_synchronously() -> None:
    from agere_local_harness.agere._external_turn import (
        ExternalTurnDriver,
        ExternalTurnError,
    )

    driver = ExternalTurnDriver("t1")
    with pytest.raises(ExternalTurnError, match="final answer"):
        driver.end("")


@pytest.mark.asyncio
async def test_config_options_model_and_thought_level_extraction_and_selection() -> (
    None
):
    from acp import schema

    from agere.app_server._acp_children._acp_client import (
        _configure_select_option,
        _extract_configurable_choices,
        _HostClient,
    )

    model_opt = schema.SessionConfigOptionSelect(
        id="model",
        name="Model",
        category="model",
        current_value="gemini-4-neon",
        options=[
            schema.SessionConfigSelectGroup(
                group="default",
                name="Default",
                options=[
                    schema.SessionConfigSelectOption(
                        value="gemini-4-neon", name="Gemini Neon"
                    ),
                    schema.SessionConfigSelectOption(
                        value="claude-opus-5-5", name="Claude Opus 5.5"
                    ),
                ],
            )
        ],
    )
    thought_opt = schema.SessionConfigOptionSelect(
        id="thought_level",
        name="Thinking Level",
        category="thought_level",
        current_value="high",
        options=[
            schema.SessionConfigSelectOption(value="low", name="Low"),
            schema.SessionConfigSelectOption(value="high", name="High"),
        ],
    )
    choices = _extract_configurable_choices([model_opt, thought_opt])
    assert [c.category for c in choices] == ["model", "thought_level"]
    assert [o.value for o in choices[0].options] == ["gemini-4-neon", "claude-opus-5-5"]
    assert choices[1].current_value == "high"

    set_calls: list[tuple[str, str]] = []

    class _FakeConn:
        async def initialize(self, **_kwargs: Any) -> schema.InitializeResponse:
            raise AssertionError("unused")

        async def authenticate(self, **_kwargs: Any) -> object:
            raise AssertionError("unused")

        async def new_session(self, **_kwargs: Any) -> schema.NewSessionResponse:
            raise AssertionError("unused")

        async def load_session(
            self, **_kwargs: Any
        ) -> schema.LoadSessionResponse | None:
            raise AssertionError("unused")

        async def prompt(self, **_kwargs: Any) -> schema.PromptResponse:
            raise AssertionError("unused")

        async def cancel(self, **_kwargs: Any) -> object:
            raise AssertionError("unused")

        async def close_session(self, session_id: str) -> object:
            raise AssertionError("unused")

        async def set_session_mode(self, **_kwargs: Any) -> object:
            raise AssertionError("unused")

        async def set_config_option(
            self, *, config_id: str, session_id: str, value: str | bool
        ) -> schema.SetSessionConfigOptionResponse:
            assert session_id == "s1"
            set_calls.append((config_id, str(value)))
            updated: list[
                schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
            ] = [
                model_opt.model_copy(update={"current_value": str(value)})
                if config_id == "model"
                else model_opt,
                thought_opt.model_copy(update={"current_value": str(value)})
                if config_id == "thought_level"
                else thought_opt,
            ]
            return schema.SetSessionConfigOptionResponse(config_options=updated)

    conn = _FakeConn()
    opts, applied_model = await _configure_select_option(
        conn, "s1", [model_opt, thought_opt], "model", "claude-opus-5-5"
    )
    assert applied_model == "claude-opus-5-5"
    assert set_calls == [("model", "claude-opus-5-5")]
    opts, applied_thought = await _configure_select_option(
        conn, "s1", opts, "thought_level", "high"
    )
    assert applied_thought == "high"
    assert set_calls == [("model", "claude-opus-5-5")]

    from agere.app_server._acp_children._acp_client import AcpClientError

    with pytest.raises(AcpClientError, match="unavailable"):
        await _configure_select_option(conn, "s1", opts, "model", "nonexistent-model")

    # ConfigOptionUpdate for model/thought_level must NOT trigger mode drift.
    client = _HostClient(_ignore, _deny, _launch(Path("."), {}))
    client.required_mode = "plan"
    client.required_mode_config_id = "mode"
    mode_opt = schema.SessionConfigOptionSelect(
        id="mode",
        name="Mode",
        category="mode",
        current_value="plan",
        options=[schema.SessionConfigSelectOption(value="plan", name="Plan")],
    )
    update = schema.ConfigOptionUpdate(
        session_update="config_option_update",
        config_options=[
            mode_opt,
            model_opt.model_copy(update={"current_value": "claude-opus-5-5"}),
        ],
    )
    assert client._check_config_mode_drift(update) is True
    assert client.error is None


@pytest.mark.asyncio
async def test_run_prompt_probe_and_apply_model_via_config_options(
    tmp_path: Path,
) -> None:
    model_opt = {
        "id": "model",
        "category": "model",
        "name": "Model",
        "type": "select",
        "currentValue": "gemini-4-neon",
        "options": [
            {"value": "gemini-4-neon", "name": "Gemini Neon"},
            {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
        ],
    }
    thought_opt = {
        "id": "thought_level",
        "category": "thought_level",
        "name": "Thinking Level",
        "type": "select",
        "currentValue": "high",
        "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}],
    }
    mode_opt = _mode("plan")
    base = _launch(
        tmp_path,
        {
            "configOptions": [_mode("ask"), model_opt, thought_opt],
            "applied": [
                mode_opt,
                {**model_opt, "currentValue": "claude-opus-5-5"},
                {**thought_opt, "currentValue": "low"},
            ],
            "updates": [_message("ok")],
        },
    )
    probe_result = await run_prompt(
        AcpLaunch(
            provider=base.provider,
            program=base.program,
            arguments=base.arguments,
            cwd=base.cwd,
            env=base.env,
            probe_only=True,
            model="claude-opus-5-5",
        ),
        message="",
        plan_mode="plan",
        on_update=_ignore,
        on_permission=_deny,
    )
    assert probe_result.status == "completed"
    assert [c.category for c in probe_result.config_choices] == [
        "model",
        "thought_level",
    ]
    assert "Adapter default model:" in probe_result.text
    assert "Adapter default thinking level:" in probe_result.text

    run_result = await run_prompt(
        AcpLaunch(
            provider=base.provider,
            program=base.program,
            arguments=base.arguments,
            cwd=base.cwd,
            env=base.env,
            model="claude-opus-5-5",
            thought_level="low",
        ),
        message="hello",
        plan_mode="plan",
        on_update=_ignore,
        on_permission=_deny,
    )
    assert run_result.status == "completed"
    assert run_result.applied_model == "claude-opus-5-5"
    assert run_result.applied_thought_level == "low"


@pytest.mark.asyncio
async def test_probe_all_models_collects_each_models_thought_levels_in_one_session(
    tmp_path: Path,
) -> None:
    model_opt = {
        "id": "model",
        "category": "model",
        "name": "Model",
        "type": "select",
        "currentValue": "gemini-4-neon",
        "options": [
            {"value": "gemini-4-neon", "name": "Gemini Neon"},
            {"value": "orchestrator", "name": "Orchestrator"},
            {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
        ],
    }
    neon_thought = {
        "id": "thought_level",
        "category": "thought_level",
        "name": "Thinking Level",
        "type": "select",
        "currentValue": "high",
        "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}],
    }
    opus_thought = {
        "id": "thought_level",
        "category": "thought_level",
        "name": "Thinking Level",
        "type": "select",
        "currentValue": "medium",
        "options": [
            {"value": "minimal", "name": "Minimal"},
            {"value": "medium", "name": "Medium"},
            {"value": "deep", "name": "Deep"},
        ],
    }
    base = _launch(
        tmp_path,
        {
            "configOptions": [_mode("plan"), model_opt, neon_thought],
            "applied": [_mode("plan"), model_opt, neon_thought],
            "appliedByValue": {
                "model:orchestrator": [
                    {**model_opt, "currentValue": "orchestrator"},
                    _mode("plan"),
                ],
                "model:claude-opus-5-5": [
                    {**model_opt, "currentValue": "claude-opus-5-5"},
                    opus_thought,
                    _mode("plan"),
                ],
            },
        },
    )
    result = await run_prompt(
        AcpLaunch(
            provider=base.provider,
            program=base.program,
            arguments=base.arguments,
            cwd=base.cwd,
            env=base.env,
            probe_only=True,
            probe_all_models=True,
        ),
        message="",
        plan_mode="plan",
        on_update=_ignore,
        on_permission=_deny,
    )
    assert result.status == "completed"
    by_model = dict(result.model_choices)
    assert set(by_model) == {"gemini-4-neon", "orchestrator", "claude-opus-5-5"}
    neon_levels = next(
        c for c in by_model["gemini-4-neon"] if c.category == "thought_level"
    )
    assert [o.value for o in neon_levels.options] == ["low", "high"]
    assert not any(c.category == "thought_level" for c in by_model["orchestrator"])
    opus_levels = next(
        c for c in by_model["claude-opus-5-5"] if c.category == "thought_level"
    )
    assert [o.value for o in opus_levels.options] == ["minimal", "medium", "deep"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift", ["model", "thought_level", "missing_mode", "changed_model"]
)
async def test_config_change_rechecks_mode_and_model_before_prompt(
    tmp_path: Path, drift: str
) -> None:
    from dataclasses import replace

    def option(category: str, value: str) -> dict[str, Any]:
        return {
            "id": category,
            "category": category,
            "type": "select",
            "name": category,
            "currentValue": value,
            "options": [{"name": v, "value": v} for v in ("a", "b")],
        }

    initial = [_mode("plan"), option("model", "a"), option("thought_level", "a")]
    model = [option("model", "b"), option("thought_level", "a")]
    if drift != "missing_mode":
        model.append(_mode("ask" if drift == "model" else "plan"))
    thought = [
        _mode("ask" if drift == "thought_level" else "plan"),
        option("model", "a" if drift == "changed_model" else "b"),
        option("thought_level", "b"),
    ]
    log = tmp_path / "messages"
    launch = _launch(
        tmp_path,
        {
            "configOptions": initial,
            "appliedById": {
                "policy": initial,
                "model": model,
                "thought_level": thought,
            },
        },
        log=log,
    )
    result = await run_prompt(
        replace(launch, model="b", thought_level="b"),
        message="test",
        plan_mode="plan",
        on_update=_ignore,
        on_permission=_deny,
    )
    assert result.status == "failed"
    assert "session/prompt" not in _methods(log)
    assert _methods(log).count("session/set_config_option") == (
        2 if drift in {"model", "missing_mode"} else 3
    )


@pytest.mark.asyncio
async def test_cancel_before_dispatch_never_sends_prompt(tmp_path: Path) -> None:
    from dataclasses import replace

    log = tmp_path / "messages"
    cancel = asyncio.Event()

    async def cancel_when_ready(text: str) -> None:
        if text.startswith("Waiting for "):
            cancel.set()

    launch = replace(_launch(tmp_path, {}, log=log), on_status=cancel_when_ready)
    result = await run_prompt(
        launch,
        message="test",
        plan_mode="plan",
        on_update=_ignore,
        on_permission=_deny,
        cancel=cancel,
    )
    assert result.status == "cancelled"
    assert "session/set_mode" in _methods(log)
    assert "session/prompt" not in _methods(log)
