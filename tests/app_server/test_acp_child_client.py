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
    assert result.status == "failed" and "did not answer" in (result.error or "")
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
