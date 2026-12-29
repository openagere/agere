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


@pytest.mark.parametrize("reason", ["max_tokens", "max_turn_requests", "refusal"])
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
    monkeypatch.setenv("AGERE_ACP_AGY_RUNNER", "C:/secret/runner.exe")
    env = _inherited_env()
    assert env.get("HTTP_PROXY") == "http://127.0.0.1:8888"
    assert "AGERE_ACP_AGY_RUNNER" not in env

    assert _is_auth_error(acp.RequestError(-32000, "登录已过期"))
    assert _is_auth_error(acp.RequestError(-32603, "Please authenticate first"))
    assert not _is_auth_error(acp.RequestError(-32602, "Invalid params"))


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
        timeout_seconds=600.0,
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
        timeout_seconds=600.0,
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
        timeout_seconds=600.0,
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
