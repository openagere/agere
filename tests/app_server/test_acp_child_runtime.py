"""The externally driven child Turn the ACP child needs from the Harness.

P01 kept these three experiments as red regressions; P02 adds the capability
they call and makes them pass.

An externally driven Turn is a Turn of the Session like any other: the same
identity, history, tools, permissions, hooks and effects. Only its model steps
are answered by the host, through the ``app_server/session/external/*``
Session API procedures:

``start``  ``{session_id, message, idempotency_key?}``
    Start a native Turn on the Session that the host drives: the runtime asks
    the host for the Turn's output and tool calls instead of calling a model.
``output``  ``{session_id, turn_id, text}``
    Append ordered public text to the Turn's next model step.
``tool``  ``{session_id, turn_id, call_id, name, arguments}``
    Submit one typed tool call into the Turn and answer with its result
    (``{content, is_error}``) once: the call runs through the Session's own
    policy, approvals, hooks and history.
``end``  ``{session_id, turn_id, text}``
    End the Turn with ``text`` as its final answer, which becomes the child's
    result for its parent.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from agere.app_server._process_services import ProcessServices
from agere.app_server.events import ChildSessionUpdated, TurnCompleted
from agere.app_server.models import TextContentBlock
from agere.app_server.protocol import SessionOptions, TurnStartParams
from agere_local_harness.agere import _local_actions
from agere_local_harness.protocol import (
    RustCompletionFailedEvent,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
)
from agere_local_harness.session_api.app_server.session.models import (
    CallbackResult,
    EventBatch,
    ExternalExecutionInfo,
    SubagentRegisteredEvent,
)
from agere_local_harness.session_api.app_server.session.procedures import (
    CallbackResultParams,
    CallbackResultResponse,
    CallbacksTreeParams,
    CallbacksTreeResponse,
    EventsReadParams,
    ExternalChildCreateParams,
    ExternalChildCreateResponse,
    ExternalTurnEndParams,
    ExternalTurnEndResponse,
    ExternalTurnOutputParams,
    ExternalTurnOutputResponse,
    ExternalTurnResultParams,
    ExternalTurnResultResponse,
    ExternalTurnStartParams,
    ExternalTurnStartResponse,
    ExternalTurnToolParams,
    ExternalTurnToolResponse,
    SessionReadParams,
    SessionReadResponse,
    TurnInterruptParams,
    TurnInterruptResponse,
)
from tests.app_server._session_api_harness import (
    ApiAdapter,
    api_adapter,
    api_transport,
    model_answer,
)
from tests.stubs.subagent_programs import spawn_only

CHILD_PREFIX = "child-"


class _RootSpawnsOneChild:
    """The root's model spawns subagent "researcher"; the child answers."""

    def __init__(self) -> None:
        self.root_completions = 0
        self.child_completions = 0

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith(CHILD_PREFIX):
            self.child_completions += 1
            return model_answer(action, [RustTextContentBlock(text="child ready")])
        self.root_completions += 1
        if self.root_completions == 1:
            spawn = RustCompletionResultToolCallPart(
                id="program-1",
                name="run_typescript",
                arguments_json=json.dumps({"code": spawn_only("researcher", "Look")}),
            )
            return model_answer(action, [spawn], finish_reason="tool_call")
        return model_answer(action, [RustTextContentBlock(text="done")])


@dataclass
class _Harness:
    """A root on the Session API path, its scripted model, and its child."""

    api: ApiAdapter
    model: _RootSpawnsOneChild


@asynccontextmanager
async def _root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    auto_approve: bool,
) -> AsyncIterator[_Harness]:
    model = _RootSpawnsOneChild()
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    options = SessionOptions(
        cwd=str(tmp_path),
        auto_approve=auto_approve,
        approval_policy=None if auto_approve else "ask",
    )
    async with api_adapter(
        tmp_path, options=options, process_services=process_services
    ) as adapter:
        yield _Harness(api=adapter, model=model)


@pytest_asyncio.fixture
async def root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[_Harness]:
    async with _root(
        tmp_path, monkeypatch, process_services, auto_approve=True
    ) as harness:
        yield harness


@pytest_asyncio.fixture
async def asking_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[_Harness]:
    """A root whose Session asks before its tools run."""
    async with _root(
        tmp_path, monkeypatch, process_services, auto_approve=False
    ) as harness:
        yield harness


async def _spawn_child(harness: _Harness) -> str:
    """Start the root's Turn that spawns the child, and read its id."""
    await harness.api.adapter.start_turn(
        TurnStartParams(
            session_id=harness.api.adapter.session_id,
            message=[TextContentBlock(text="Delegate")],
        )
    )
    async with asyncio.timeout(10):
        async for backend_event in harness.api.events:
            event = backend_event.event
            if (
                isinstance(event, ChildSessionUpdated)
                and event.child_session.status.type == "running"
            ):
                return event.child_session.id
    raise AssertionError("The root's stream ended before its subagent ran")


async def _until_root_turn_completed(harness: _Harness) -> None:
    async with asyncio.timeout(10):
        async for backend_event in harness.api.events:
            if isinstance(backend_event.event, TurnCompleted):
                return
    raise AssertionError("The root's stream ended before its Turn completed")


async def _external_child(harness: _Harness) -> str:
    transport = api_transport(harness.api.adapter)
    created = await transport.request(
        "app_server/session/external/create",
        ExternalChildCreateParams(
            session_id=harness.api.adapter.session_id,
            agent_name="external",
            message="Ready",
        ),
        ExternalChildCreateResponse,
    )
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(
            session_id=created.child_session_id, turn_id=created.turn_id, text="ready"
        ),
        ExternalTurnEndResponse,
    )
    return created.child_session_id


@pytest.mark.asyncio
async def test_native_child_cannot_be_taken_over(root: _Harness) -> None:
    child_id = await _spawn_child(root)
    await _until_root_turn_completed(root)
    with pytest.raises(RuntimeError, match="registered external child"):
        await _external_turn(root, child_id)


@pytest.mark.asyncio
async def test_external_child_is_announced_on_the_public_event_stream(
    root: _Harness,
) -> None:
    transport = api_transport(root.api.adapter)
    session_id = root.api.adapter.session_id
    before = await transport.request(
        "app_server/session/read",
        SessionReadParams(session_id=session_id),
        SessionReadResponse,
    )
    child_id = await _external_child(root)
    params = EventsReadParams(
        session_id=session_id, after_event_id=before.last_event_id
    )
    async with asyncio.timeout(5):
        async for batch in transport.read_events(params):
            if not isinstance(batch, EventBatch):
                continue
            for event in batch.events:
                if isinstance(event.payload, SubagentRegisteredEvent):
                    assert event.session_id == session_id
                    assert event.payload.session_id == child_id
                    assert event.payload.external_execution == ExternalExecutionInfo(
                        kind="external", name="external"
                    )
                    return
    pytest.fail("Missing subagent_registered event")


async def _external_turn(harness: _Harness, child_id: str) -> str:
    """Start an externally driven Turn on ``child_id``; answer its Turn ID."""
    started = await api_transport(harness.api.adapter).request(
        "app_server/session/external/start",
        ExternalTurnStartParams(
            session_id=child_id, message="Plan the fix from the brief."
        ),
        ExternalTurnStartResponse,
    )
    assert started.turn_id, started
    return started.turn_id


@pytest.mark.asyncio
async def test_external_read_once(
    root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root with one idle child, and a file holding random content.
    *Do*: Start an externally driven Turn on the child, submit one typed
        native Read of that file, then end the Turn.
    *Assert*: The tool result carries the file's content, the file tool ran
        exactly once, and no child model call happened for that Turn.
    """
    # Prepare
    secret = f"secret-{asyncio.get_running_loop().time()!r}"
    target = tmp_path / "note.txt"
    target.write_text(f"{secret}\n", encoding="utf-8")
    reads: list[str] = []
    execute_file_tool = _local_actions.execute_file_tool

    async def counting_file_tool(action: Any, *args: Any, **kwargs: Any) -> Any:
        reads.append(action.call.name)
        return await execute_file_tool(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_file_tool", counting_file_tool)
    child_id = await _external_child(root)
    child_completions_before = root.model.child_completions
    transport = api_transport(root.api.adapter)

    # Do
    turn_id = await _external_turn(root, child_id)
    result = await transport.request(
        "app_server/session/external/tool",
        ExternalTurnToolParams(
            session_id=child_id,
            turn_id=turn_id,
            call_id="call-1",
            name="read_file",
            arguments={"path": target.name},
        ),
        ExternalTurnToolResponse,
    )
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(
            session_id=child_id, turn_id=turn_id, text="the file holds the secret"
        ),
        ExternalTurnEndResponse,
    )

    # Assert
    assert secret in result.content
    assert reads == ["file_system.read_file"]
    assert root.model.child_completions == child_completions_before


@pytest.mark.asyncio
async def test_parent_wait_reentrant(
    asking_root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root whose model pauses on its second completion, with
        interactive approval for the child's writes.
    *Do*: Start an externally driven Turn on the child, submit a native write,
        answer the approval the child opens while the root's model is paused,
        and end the Turn.
    *Assert*: The write ran once after the approval, and the parent's model
        was resumed exactly once.
    """
    # Prepare
    harness = asking_root
    await _spawn_child(harness)
    transport = api_transport(harness.api.adapter)
    paused = asyncio.Event()
    resume = asyncio.Event()
    resumed_calls = 0
    original = _local_actions.execute_completion

    async def pausing_model(
        action: Any, *args: Any, **kwargs: Any
    ) -> RustCompletionSucceededEvent | RustCompletionFailedEvent:
        nonlocal resumed_calls
        if action.turn_id is not None and not action.turn_id.startswith(CHILD_PREFIX):
            if harness.model.root_completions >= 1:
                paused.set()
                await resume.wait()
                resumed_calls += 1
        return await original(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", pausing_model)
    await asyncio.wait_for(paused.wait(), timeout=10)
    child_id = await _external_child(harness)

    # Do
    turn_id = await _external_turn(harness, child_id)
    write = asyncio.ensure_future(
        transport.request(
            "app_server/session/external/tool",
            ExternalTurnToolParams(
                session_id=child_id,
                turn_id=turn_id,
                call_id="call-1",
                name="write_file",
                arguments={"path": "written.txt", "content": "approved"},
            ),
            ExternalTurnToolResponse,
        )
    )
    callback_id = await _open_approval(transport, child_id)
    await _answer_approval(transport, child_id, callback_id)
    result = await write
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(
            session_id=child_id, turn_id=turn_id, text="the write is done"
        ),
        ExternalTurnEndResponse,
    )
    resume.set()
    async with asyncio.timeout(10):
        while resumed_calls != 1:
            await asyncio.sleep(0.01)
    await _until_child_idle(transport, child_id)

    # Assert
    assert not result.is_error, result
    assert (tmp_path / "written.txt").read_text(encoding="utf-8") == "approved"
    assert resumed_calls == 1


async def _open_approval(transport: Any, child_id: str) -> str:
    """The open approval callback of ``child_id``, waiting until it opens."""
    async with asyncio.timeout(10):
        while True:
            tree = await transport.request(
                "app_server/session/callbacks/tree",
                CallbacksTreeParams(session_id=child_id),
                CallbacksTreeResponse,
            )
            for item in tree.callbacks:
                if item.callback.kind == "approval":
                    return item.callback.id
            await asyncio.sleep(0.01)


async def _answer_approval(
    transport: Any, child_id: str, callback_id: str, *, decision: str = "allow"
) -> None:
    output: dict[str, Any] = (
        {"decision": "allow", "scope": "once"}
        if decision == "allow"
        else {"decision": "deny", "reason": "denied by the host"}
    )
    await transport.request(
        "app_server/session/callback/result",
        CallbackResultParams(
            session_id=child_id,
            result=CallbackResult(callback_id=callback_id, output=output),
        ),
        CallbackResultResponse,
    )


async def _until_child_idle(transport: Any, child_id: str) -> None:
    """Return once the child's externally driven Turn is no longer running."""
    async with asyncio.timeout(10):
        while True:
            read = await transport.request(
                "app_server/session/read",
                SessionReadParams(session_id=child_id),
                SessionReadResponse,
            )
            if read.state.active_turn_id is None:
                return
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_stale_generation(root: _Harness) -> None:
    """*Prepare*: A root with one idle child.
    *Do*: Drive one externally driven Turn to its end, start a second one, then
        submit a tool call and an end for the first Turn's ID.
    *Assert*: The stale submissions are refused, no tool runs for them, and the
        second Turn keeps its own result.
    """
    # Prepare
    child_id = await _external_child(root)
    transport = api_transport(root.api.adapter)
    first = await _external_turn(root, child_id)
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(session_id=child_id, turn_id=first, text="first answer"),
        ExternalTurnEndResponse,
    )
    second = await _external_turn(root, child_id)

    # Do
    stale_tool = await _refusal(
        transport.request(
            "app_server/session/external/tool",
            ExternalTurnToolParams(
                session_id=child_id,
                turn_id=first,
                call_id="call-stale",
                name="read_file",
                arguments={"path": "note.txt"},
            ),
            ExternalTurnToolResponse,
        )
    )
    stale_end = await _refusal(
        transport.request(
            "app_server/session/external/end",
            ExternalTurnEndParams(
                session_id=child_id, turn_id=first, text="stale answer"
            ),
            ExternalTurnEndResponse,
        )
    )
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(
            session_id=child_id, turn_id=second, text="second answer"
        ),
        ExternalTurnEndResponse,
    )

    # Assert
    assert stale_tool is not None, "a stale tool call was accepted"
    assert stale_end is not None, "a stale end was accepted"
    assert second != first


async def _refusal(awaitable: Any) -> Exception | None:
    """The error ``awaitable`` raised, or None when it succeeded."""
    try:
        await awaitable
    except Exception as exc:
        return exc
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("second_start", [False, True], ids=["normal", "busy"])
async def test_external_output_ordered(root: _Harness, second_start: bool) -> None:
    """*Prepare*: A root with one idle child.
    *Do*: Append two outputs, optionally attempting a second start in between.
    *Assert*: The Turn's public answer is the outputs followed by its ending.
    """
    # Prepare
    child_id = await _external_child(root)
    transport = api_transport(root.api.adapter)

    # Do
    turn_id = await _external_turn(root, child_id)
    for index, text in enumerate(("first line\n", "second line\n")):
        if second_start and index == 1:
            with pytest.raises(RuntimeError, match="running a Turn"):
                await _external_turn(root, child_id)
        await transport.request(
            "app_server/session/external/output",
            ExternalTurnOutputParams(session_id=child_id, turn_id=turn_id, text=text),
            ExternalTurnOutputResponse,
        )
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(session_id=child_id, turn_id=turn_id, text="final line"),
        ExternalTurnEndResponse,
    )
    result = await transport.request(
        "app_server/session/external/result",
        ExternalTurnResultParams(session_id=child_id, turn_id=turn_id),
        ExternalTurnResultResponse,
    )

    # Assert
    assert result.status == "completed", result
    assert result.text == "first line\nsecond line\nfinal line", result.text


@pytest.mark.asyncio
async def test_cancel_acp_turn(root: _Harness) -> None:
    """*Prepare*: A root with one idle child.
    *Do*: Start an externally driven Turn, interrupt it, then read its result
        and try to end it late.
    *Assert*: The Turn is interrupted, its late end is refused, and the child
        answers its model again.
    """
    # Prepare
    child_id = await _external_child(root)
    transport = api_transport(root.api.adapter)
    child_completions = root.model.child_completions

    # Do
    turn_id = await _external_turn(root, child_id)
    await transport.request(
        "app_server/session/turn/interrupt",
        TurnInterruptParams(
            session_id=child_id, expected_turn_id=turn_id, reason="cancelled by host"
        ),
        TurnInterruptResponse,
    )
    result = await transport.request(
        "app_server/session/external/result",
        ExternalTurnResultParams(session_id=child_id, turn_id=turn_id),
        ExternalTurnResultResponse,
    )
    late = await _refusal(
        transport.request(
            "app_server/session/external/end",
            ExternalTurnEndParams(
                session_id=child_id, turn_id=turn_id, text="too late"
            ),
            ExternalTurnEndResponse,
        )
    )
    second = await _external_turn(root, child_id)
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(session_id=child_id, turn_id=second, text="after cancel"),
        ExternalTurnEndResponse,
    )

    # Assert
    assert result.status == "interrupted", result
    assert late is not None, "a cancelled Turn took a late end"
    assert root.model.child_completions == child_completions


@pytest.mark.asyncio
async def test_result_once(root: _Harness) -> None:
    """*Prepare*: A root with one idle child.
    *Do*: Drive one externally driven Turn, read its result twice, start and
        end a second one, then read the first Turn's result again.
    *Assert*: A result is the same on a repeat read, the second Turn keeps its
        own answer, and the stale Turn is refused.
    """
    # Prepare
    child_id = await _external_child(root)
    transport = api_transport(root.api.adapter)

    # Do
    first = await _external_turn(root, child_id)
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(session_id=child_id, turn_id=first, text="first answer"),
        ExternalTurnEndResponse,
    )
    once = await transport.request(
        "app_server/session/external/result",
        ExternalTurnResultParams(session_id=child_id, turn_id=first),
        ExternalTurnResultResponse,
    )
    again = await transport.request(
        "app_server/session/external/result",
        ExternalTurnResultParams(session_id=child_id, turn_id=first),
        ExternalTurnResultResponse,
    )
    second = await _external_turn(root, child_id)
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(
            session_id=child_id, turn_id=second, text="second answer"
        ),
        ExternalTurnEndResponse,
    )
    second_result = await transport.request(
        "app_server/session/external/result",
        ExternalTurnResultParams(session_id=child_id, turn_id=second),
        ExternalTurnResultResponse,
    )
    stale = await _refusal(
        transport.request(
            "app_server/session/external/result",
            ExternalTurnResultParams(session_id=child_id, turn_id=first),
            ExternalTurnResultResponse,
        )
    )

    # Assert
    assert once.status == "completed" and once.text == "first answer", once
    assert again.text == once.text
    assert second_result.text == "second answer", second_result
    assert stale is not None, "a stale Turn's result was served"


@pytest.mark.asyncio
async def test_denied_tool_runs_zero(asking_root: _Harness, tmp_path: Path) -> None:
    """*Prepare*: A root whose Session asks before its tools run.
    *Do*: Start an externally driven Turn on the child, submit a native write,
        deny the approval it opens, and end the Turn.
    *Assert*: The tool result is an error, the file was never written, and the
        child's own model answered nothing for that Turn.
    """
    # Prepare
    harness = asking_root
    child_id = await _external_child(harness)
    transport = api_transport(harness.api.adapter)
    child_completions = harness.model.child_completions

    # Do
    turn_id = await _external_turn(harness, child_id)
    write = asyncio.ensure_future(
        transport.request(
            "app_server/session/external/tool",
            ExternalTurnToolParams(
                session_id=child_id,
                turn_id=turn_id,
                call_id="call-1",
                name="write_file",
                arguments={"path": "denied.txt", "content": "never written"},
            ),
            ExternalTurnToolResponse,
        )
    )
    callback_id = await _open_approval(transport, child_id)
    await _answer_approval(transport, child_id, callback_id, decision="deny")
    result = await write
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(
            session_id=child_id, turn_id=turn_id, text="the write was denied"
        ),
        ExternalTurnEndResponse,
    )

    # Assert
    assert result.is_error, result
    assert not (tmp_path / "denied.txt").exists()
    assert harness.model.child_completions == child_completions


@pytest.mark.asyncio
async def test_acp_stream_commits_the_answer_once(
    root: _Harness, tmp_path: Path
) -> None:
    from agere.app_server._acp_children import SessionApiChildTurn, run_acp_child
    from tests.app_server.test_acp_child_client import _deny, _launch, _message

    child_id = await _external_child(root)
    transport = api_transport(root.api.adapter)
    launch = _launch(tmp_path, {"updates": [_message("first "), _message("second")]})
    result = await run_acp_child(
        SessionApiChildTurn(transport.request, child_id),
        launch,
        message="the brief",
        plan_mode=None,
        on_permission=_deny,
    )
    final = await transport.request(
        "app_server/session/external/result",
        ExternalTurnResultParams(session_id=child_id, turn_id=result.turn_id),
        ExternalTurnResultResponse,
    )
    assert final.text == result.text == "first second"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "handoff"),
    [
        (False, "plan"),
        (True, "plan"),
        (False, "implement"),
        (False, "review"),
        (False, "review_fix"),
        (False, "review_auto"),
        (False, "review_invalid"),
        (False, "review_partial"),
        (False, "review_changed"),
        (False, "review_fix_runner"),
        (False, "review_fix_stage"),
        (False, "review_fix_intent"),
        (False, "review_auto_runner"),
        (False, "review_auto_stage"),
        (False, "review_edit"),
        (True, "done"),
        (False, "stale"),
        (False, "concurrent"),
        (False, "stage"),
        (False, "intent"),
        (False, "runner"),
        (True, "runner_missing"),
        (False, "refine"),
    ],
)
@pytest.mark.timeout(30)
async def test_plugin_command_starts_native_plan(
    queued: bool,
    handoff: str,
    root: _Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from agere.app_server._acp_children import _workflow
    from agere.app_server._plugin_commands import PluginCommand
    from tests.app_server.test_acp_child_client import _launch, _message

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text(
        "*\n!README.md\n!fix.md\n!concurrent.md\n", encoding="utf-8"
    )
    (tmp_path / "README.md").write_text("sample", encoding="utf-8")
    if handoff.endswith("intent"):
        (tmp_path / "concurrent.md").touch()
        await asyncio.to_thread(
            subprocess.run,
            ["git", "add", "-N", "concurrent.md"],
            cwd=tmp_path,
            check=True,
        )
    log = tmp_path / "agent.log"
    command = PluginCommand(
        "other:planner",
        "other",
        "test",
        "version",
        "planning",
        "plan",
        ("plan", "review") if handoff.startswith("review") else ("plan",),
        "alternate",
        "other",
        (),
        display_name="OTHER",
        review_subword="review" if handoff.startswith("review") else None,
    )
    adapter = root.api.adapter
    active_commands: tuple[PluginCommand, ...] = (command,)
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: active_commands)
    monkeypatch.setattr(_workflow, "runner_for", lambda *_: Path("fake"))

    reviewing = handoff.startswith("review")
    stopped = {
        "review_invalid": "Incomplete review.",
        "review_partial": "Partial answer:",
        "review_changed": "Review 1/2 · fail",
        "review_auto_runner": "Review 1/2 · fail",
        "review_auto_stage": "Review 1/2 · fail",
    }
    automatic = handoff == "review_auto" or handoff in stopped
    manual_fix = handoff.startswith("review_fix")

    async def change_binding_or_index() -> None:
        if handoff.endswith(("stage", "intent")):
            path = "concurrent.md" if handoff.endswith("intent") else "README.md"
            await asyncio.to_thread(
                subprocess.run, ["git", "add", path], cwd=tmp_path, check=True
            )
        elif handoff == "runner_missing":

            def missing_runner(*_args: object) -> Path:
                raise ValueError("Launcher unavailable")

            monkeypatch.setattr(_workflow, "runner_for", missing_runner)
        else:
            monkeypatch.setattr(_workflow, "runner_for", lambda *_: Path("replacement"))

    if handoff in {"review_changed", "review_auto_runner", "review_auto_stage"}:
        from agere.app_server._acp_children._review import ReviewRequest

        run = _workflow.PlanningTurn.run

        async def change_after_review(
            plan: _workflow.PlanningTurn, turn_id: str
        ) -> ReviewRequest | None:
            nonlocal active_commands
            review = await run(plan, turn_id)
            if review is not None and review.fix_pending:
                if handoff == "review_changed":
                    active_commands = ()
                else:
                    await change_binding_or_index()
            return review

        monkeypatch.setattr(_workflow.PlanningTurn, "run", change_after_review)

    launches = 0
    seen_cwds: list[Path] = []

    def launch(**kwargs: Any) -> Any:
        nonlocal launches
        launches += 1
        seen_cwds.append(kwargs["cwd"])
        if launches > 1:
            if handoff == "review_invalid":
                report = "broken"
            elif manual_fix or (automatic and launches == 2):
                report = json.dumps({
                    "verdict": "fail",
                    "blocking": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "description": "missing change",
                            "severity": "high",
                            "evidence": "implemented" if launches == 2 else "fixed",
                        }
                    ],
                    "advisory": [],
                })
            elif automatic:
                report = '{"verdict":"pass","blocking":[],"advisory":[],"checks":["resolved"]}'
            else:
                report = '{"verdict":"pass","blocking":[],"advisory":[]}'
            return _launch(
                tmp_path,
                {
                    "modes": ["chat", "planning"],
                    "updates": [_message(report)],
                    "stopReason": "max_turn_requests"
                    if handoff == "review_partial"
                    else "end_turn",
                },
                log=log,
            )
        return _launch(
            tmp_path,
            {
                "modes": ["chat", "planning"],
                "updates": [_message("step "), _message("one")],
            },
            log=log,
        )

    monkeypatch.setattr(_workflow, "AcpLaunch", launch)
    from agere.app_server.protocol import TurnEnqueueParams

    model_calls: list[tuple[str, str]] = []

    async def implement(
        action: Any, messages: Any, *_args: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        model_calls.append((action.turn_id, str(messages)))
        if len(model_calls) in {1, 3}:
            write = RustCompletionResultToolCallPart(
                id=f"native-implementation-{len(model_calls)}",
                name="write_file",
                arguments_json=json.dumps({
                    "path": "fix.md"
                    if handoff == "review_auto" and len(model_calls) == 3
                    else "README.md",
                    "content": "implemented" if len(model_calls) == 1 else "fixed",
                }),
            )
            if handoff == "review_edit":
                write = RustCompletionResultToolCallPart(
                    id="native-edit",
                    name="edit",
                    arguments_json=json.dumps({
                        "file_path": str(tmp_path / "README.md"),
                        "old_string": "sample",
                        "new_string": "edited",
                    }),
                )
            return model_answer(action, [write], finish_reason="tool_call")
        return model_answer(action, [RustTextContentBlock(text="Implemented")])

    monkeypatch.setattr(_local_actions, "execute_completion", implement)
    prompt = "/other fix README.md"
    if handoff == "refine":
        from agere.app_server._acp_children._workflow import AcpHistory

        adapter._bind_acp_grants(tmp_path, command, Path("fake"))
        adapter._acp_history = AcpHistory(
            replies=[("original request", "previous plan")]
        )
        prompt = "/other refine keep the public API"
    if handoff == "plan":
        prompt = "/other plan check README.md"
    elif automatic:
        prompt = "/other implement README.md"
    turn_id: str | None = None
    if queued:
        submitted = await adapter.enqueue_turn(
            TurnEnqueueParams.model_validate({
                "session_id": adapter.session_id,
                "entries": [
                    {
                        "role": "user",
                        "entry_id": "entry-a",
                        "content": [{"type": "text", "text": prompt}],
                    }
                ],
            })
        )
        assert submitted.after_response
        submitted.after_response()
    else:
        started = await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text=prompt)]
            )
        )
        turn_id = started.response.turn.id
    transport = api_transport(adapter)
    from agere.app_server import protocol

    prompts_seen = 0
    async with asyncio.timeout(30):
        while True:
            if turn_id is None:
                read = await adapter.read(
                    protocol.SessionReadParams(session_id=adapter.session_id)
                )
                turn_id = read.state.latest_turn.id if read.state.latest_turn else None
            callbacks = await adapter.read_open_callbacks()
            if callbacks:
                callback = callbacks[0]
                assert callback.detail.kind == "user_input"
                turn_id = callback.turn_id
                assert turn_id is not None
                question = callback.detail.request.questions[0].model_dump()
                labels = [opt["label"] for opt in question["options"]]
                assert labels[-1] == "Done"
                assert question["options"][0]["recommended"] is True
                prompts_seen += 1
                if handoff in {"done", "refine"}:
                    choice = "Done"
                elif handoff == "concurrent":
                    (tmp_path / "concurrent.md").write_text(
                        "external", encoding="utf-8"
                    )
                    choice = (
                        "Implement, review and fix"
                        if "Implement, review and fix" in labels
                        else "Implement once"
                    )
                elif handoff == "stale":
                    active_commands = ()
                    choice = "Implement once"
                elif automatic:
                    assert prompts_seen == 1
                    choice = "Implement, review and fix"
                elif reviewing and prompts_seen == 1:
                    choice = "Implement and review"
                elif manual_fix and prompts_seen == 2:
                    assert "missing change" in question["context"]
                    choice = "Fix and re-review"
                else:
                    choice = "Implement once"
                if handoff in {"stage", "intent", "runner", "runner_missing"} or (
                    manual_fix and prompts_seen == 2 and handoff != "review_fix"
                ):
                    await change_binding_or_index()
                assert choice in labels
                reply = await adapter.respond_to_callback(
                    protocol.CallbackResultParams(
                        session_id=adapter.session_id,
                        result=protocol.CallbackResult(
                            callback_id=callback.callback_id,
                            output={
                                "type": "user_input",
                                "result": {
                                    "answers": [
                                        {
                                            "question": question["question"],
                                            "answer": choice,
                                        }
                                    ]
                                },
                            },
                        ),
                    )
                )
                if reply.after_response:
                    reply.after_response()
                if not reviewing:
                    break
            elif handoff == "plan" and turn_id is not None:
                current = await transport.request(
                    "app_server/session/external/result",
                    ExternalTurnResultParams(
                        session_id=adapter.session_id, turn_id=turn_id
                    ),
                    ExternalTurnResultResponse,
                )
                if current.status == "completed":
                    break
            elif reviewing and turn_id is not None and not adapter._planning_tasks:
                # Wait until automated review round settles completely.
                if prompts_seen >= (2 if manual_fix else 1):
                    break
            await asyncio.sleep(0.02)
        assert turn_id is not None
        if reviewing:
            # The deferred review runs in a new turn after implementation succeeds.
            async with asyncio.timeout(15):
                while adapter._planning_tasks:
                    await asyncio.sleep(0.02)
            state = await adapter.read(
                protocol.SessionReadParams(session_id=adapter.session_id)
            )
            latest_id = state.state.latest_turn.id if state.state.latest_turn else None
            assert latest_id is not None
            final = await transport.request(
                "app_server/session/external/result",
                ExternalTurnResultParams(
                    session_id=adapter.session_id, turn_id=latest_id
                ),
                ExternalTurnResultResponse,
            )
        else:
            final = await transport.request(
                "app_server/session/external/result",
                ExternalTurnResultParams(
                    session_id=adapter.session_id, turn_id=turn_id
                ),
                ExternalTurnResultResponse,
            )

    assert all(cwd == tmp_path for cwd in seen_cwds)
    assert turn_id.startswith("turn-external-")
    if reviewing:
        assert final.status == "completed"
        if handoff == "review_fix":
            assert "Review 2/2" in final.text and "Unresolved blockers" in final.text
            assert len(model_calls) == 4
        elif manual_fix:
            assert prompts_seen == 2 and len(model_calls) == 2
            assert "No implementation started" in final.text
            assert (tmp_path / "README.md").read_text(encoding="utf-8") == "implemented"
        elif handoff in stopped:
            assert len(model_calls) == 2 and prompts_seen == 1
            assert stopped[handoff] in final.text
            if handoff == "review_changed":
                assert not active_commands
        elif handoff == "review_auto":
            assert len(model_calls) == 4
            assert prompts_seen == 1
            assert "Review 2/2 · pass" in final.text
            assert "missing change" in model_calls[2][1]
        else:
            assert "Review 1/2 · pass" in final.text
            assert "ownership could not be verified" not in final.text
            assert len(model_calls) == 2
    elif handoff == "implement":
        assert "step one" in final.text and final.text.endswith("Implemented"), final
        assert "[OTHER · plan]" not in final.text
        [(model_turn, model_input), (after_tool, _)] = model_calls
        assert turn_id == model_turn == after_tool
        assert (tmp_path / "README.md").read_text(encoding="utf-8") == "implemented"
        stored = await asyncio.to_thread(
            root.api.runtime_session._runtime_for_host().stored_session
        )
        facts = stored.projection_state.session_api
        assert facts is not None
        receipt = facts.message_receipts[f"external/handoff:{turn_id}"]
        assert str(receipt["fingerprint"]).startswith("implement-")
        assert "step one" in model_input and "Implement once" in model_input
        with pytest.raises(RuntimeError, match="already consumed"):
            await transport.request(
                "app_server/session/external/handoff",
                ExternalTurnResultParams(
                    session_id=adapter.session_id, turn_id=turn_id
                ),
                ExternalTurnEndResponse,
            )
    else:
        assert not model_calls
        assert prompts_seen == (0 if handoff == "plan" else 1)
        assert "[OTHER · plan]" not in final.text
        assert "step one" in final.text
        if handoff in {"stage", "intent", "runner", "runner_missing"}:
            assert "No implementation started" in final.text
            assert (tmp_path / "README.md").read_text(encoding="utf-8") == "sample"
        if handoff in {"stale", "concurrent"}:
            assert "changed" in final.text
    assert root.model.root_completions == root.model.child_completions == 0
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    expected = 3 if handoff in {"review_fix", "review_auto"} else 2 if reviewing else 1
    prompts = [
        msg["params"]["prompt"][0]["text"]
        for msg in sent
        if msg.get("method") == "session/prompt"
    ]
    assert len(prompts) == expected
    if handoff == "refine":
        assert "Prefer structured read and search tools" in prompts[0]
        assert "Respect denials" in prompts[-1]
        assert "previous plan" in prompts[0] and "keep the public API" in prompts[0]
    if expected == 3:
        assert "README.md:1 missing change" in prompts[-1]
    if handoff == "review_auto":
        assert "Changed/written files to review: README.md, fix.md" in prompts[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt,expected_text",
    [
        ("/other", "**OTHER** ACP Integration"),
        ("/other permissions", "Remembered commands: 0"),
        ("/other permissions reset", "Cleared the ACP permissions"),
        ("/other ask fix README.md", "analysis ok"),
        ("/other analyze README.md", "analysis ok"),
        ("/other review main..HEAD", "review ok"),
    ],
)
async def test_plugin_command_bare_usage_and_readonly_skip_handoff(
    prompt: str,
    expected_text: str,
    root: _Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agere.app_server._acp_children import _workflow
    from agere.app_server._plugin_commands import PluginCommand
    from tests.app_server.test_acp_child_client import _launch, _message

    command = PluginCommand(
        "other:planner",
        "other",
        "test",
        "version",
        "planning",
        "plan",
        ("plan", "review"),
        "alternate",
        "other",
        (),
        display_name="OTHER",
        review_subword="review",
    )
    adapter = root.api.adapter
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: (command,))
    monkeypatch.setattr(_workflow, "runner_for", lambda *_: Path("fake"))
    monkeypatch.setattr(
        _workflow, "resolve_runner_status", lambda *_: (Path("fake"), None)
    )

    def launch(**_: Any) -> Any:
        reply = "review ok" if "review" in prompt else "analysis ok"
        return _launch(
            tmp_path, {"modes": ["chat", "planning"], "updates": [_message(reply)]}
        )

    monkeypatch.setattr(_workflow, "AcpLaunch", launch)
    started = await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id, message=[TextContentBlock(text=prompt)]
        )
    )
    transport = api_transport(adapter)
    async with asyncio.timeout(20):
        result = await transport.request(
            "app_server/session/external/result",
            ExternalTurnResultParams(
                session_id=adapter.session_id, turn_id=started.response.turn.id
            ),
            ExternalTurnResultResponse,
        )
    assert result.status == "completed"
    assert expected_text in result.text
    assert not await adapter.read_open_callbacks()
    assert root.model.root_completions == root.model.child_completions == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_plugin_command_permission_bridge_deny_continues(
    pending: bool, root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server import protocol
    from agere.app_server._acp_children import _workflow
    from agere.app_server._plugin_commands import PluginCommand
    from tests.app_server.test_acp_child_client import _launch, _message

    command = PluginCommand(
        "other:planner",
        "other",
        "test",
        "version",
        "planning",
        "plan",
        ("plan", "review"),
        "alternate",
        "other",
        (),
        display_name="OTHER",
        review_subword="review",
    )
    adapter = root.api.adapter
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: (command,))
    monkeypatch.setattr(_workflow, "runner_for", lambda *_: Path("fake"))
    log = tmp_path / "perm.log"

    def launch(**_: Any) -> Any:
        return _launch(
            tmp_path,
            {
                "modes": ["chat", "planning"],
                "permission": True,
                "permissionTitle": "python script.py",
                "permissionKind": "execute",
                "permissionRawInput": {"command": "python script.py"},
                "continueAfterDeny": True,
                "updates": [
                    _message("checking "),
                    *(
                        [
                            {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tool-1",
                                "title": "inspect",
                                "kind": "execute",
                                "status": "pending",
                            }
                        ]
                        if pending
                        else []
                    ),
                ],
                "afterDenyUpdates": [_message("finished after deny")]
                if pending
                else [],
            },
            log=log,
        )

    monkeypatch.setattr(_workflow, "AcpLaunch", launch)
    started = await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id,
            message=[TextContentBlock(text="/other fix repo")],
        )
    )
    transport = api_transport(adapter)
    async with asyncio.timeout(20):
        while True:
            callbacks = await adapter.read_open_callbacks()
            if callbacks:
                cb = callbacks[0]
                assert cb.detail.kind == "user_input"
                question = cb.detail.request.questions[0].model_dump()
                labels = [opt["label"] for opt in question["options"]]
                assert labels == ["Allow once", "Deny"]
                assert "python script.py" in question["question"]
                reply = await adapter.respond_to_callback(
                    protocol.CallbackResultParams(
                        session_id=adapter.session_id,
                        result=protocol.CallbackResult(
                            callback_id=cb.callback_id,
                            output={
                                "type": "user_input",
                                "result": {
                                    "answers": [
                                        {
                                            "question": question["question"],
                                            "answer": "Deny",
                                        }
                                    ]
                                },
                            },
                        ),
                    )
                )
                if reply.after_response:
                    reply.after_response()
                break
            await asyncio.sleep(0.02)
        result = await transport.request(
            "app_server/session/external/result",
            ExternalTurnResultParams(
                session_id=adapter.session_id, turn_id=started.response.turn.id
            ),
            ExternalTurnResultResponse,
        )
    assert result.status == "completed"
    assert "permission denial" in result.text
    assert result.text.count("checking ") == 1
    if pending:
        assert "finished after deny" in result.text
    assert not await adapter.read_open_callbacks()
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reply_msg = next(msg for msg in sent if msg.get("id") == 9001)
    assert reply_msg["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}


@pytest.mark.asyncio
async def test_session_permission_grant_skips_subsequent_prompts(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._child_run import ChildToolResult
    from agere.app_server._acp_children._workflow import _make_permission_handler
    from agere.questions import UserQuestionResult

    calls: list[dict[str, Any]] = []

    async def tool(
        _turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
    ) -> ChildToolResult:
        calls.append({"call_id": call_id, "name": name, "arguments": arguments})
        q = arguments["questions"][0]["question"]
        labels = [opt["label"] for opt in arguments["questions"][0]["options"]]
        answer = (
            "Allow all for this session"
            if "Allow all for this session" in labels
            else "Allow once"
        )
        result = UserQuestionResult.model_validate({
            "answers": [{"question": q, "answer": answer}],
            "cancelled": False,
        })
        return ChildToolResult(content=result.model_dump_json())

    session_allowed: set[str] = set()
    opts = (
        schema.PermissionOption(option_id="allow", name="Allow", kind="allow_once"),
        schema.PermissionOption(option_id="deny", name="Deny", kind="reject_once"),
    )
    req1 = PermissionRequest(
        "s1",
        "t1",
        "jq . first.json",
        opts,
        tool_kind="execute",
        raw_input={"command": "jq . first.json"},
    )
    req2 = PermissionRequest(
        "s1",
        "t2",
        "jq . second.json",
        opts,
        tool_kind="execute",
        raw_input={"command": "jq . second.json"},
    )
    fetch = PermissionRequest(
        "s1",
        "t4",
        "fetch docs",
        opts,
        tool_kind="fetch",
        raw_input={"url": "https://example.org/docs"},
    )
    mutating = PermissionRequest("s1", "t3", "edit file", opts, tool_kind="edit")

    # Turn 1: the user chooses Allow all for this session on execute.
    handler1 = _make_permission_handler(
        AsyncMock(tool=AsyncMock(side_effect=tool)),
        "turn-1",
        provider_label="AGY",
        workspace=tmp_path,
        detailed=True,
        session_allowed=session_allowed,
    )
    assert await handler1(req1) == "allow"
    assert len(calls) == 1
    assert "jq . first.json" in calls[0]["arguments"]["questions"][0]["question"]
    exec_labels = [
        opt["label"] for opt in calls[0]["arguments"]["questions"][0]["options"]
    ]
    assert "Allow all for this session" in exec_labels
    from agere.app_server._acp_children._permissions import SESSION_ALLOW_ALL_KEY

    assert session_allowed == {SESSION_ALLOW_ALL_KEY}
    # Fetch and verified readers are approved without prompting,
    # while sensitive paths still ask and mutations stay hard-denied.
    assert await handler1(fetch) == "allow"
    assert len(calls) == 1
    handler2 = _make_permission_handler(
        AsyncMock(tool=AsyncMock(side_effect=tool)),
        "turn-2",
        provider_label="AGY",
        workspace=tmp_path,
        detailed=True,
        session_allowed=session_allowed,
    )
    assert await handler2(fetch) == "allow"
    assert await handler2(req2) == "allow"
    assert (
        await handler2(
            PermissionRequest(
                "s1",
                "inspect",
                "inspect",
                opts,
                tool_kind="execute",
                raw_input={"command": "git status; git diff --stat"},
            )
        )
        == "allow"
    )
    assert len(calls) == 1
    other_req = PermissionRequest(
        "s1",
        "t5",
        "inspect tree",
        opts,
        tool_kind="other",
        raw_input={"target": "src/main.py"},
    )
    assert await handler2(other_req) == "allow"
    assert len(calls) == 2
    question = calls[-1]["arguments"]["questions"][0]
    assert "Allow all is on." in question["context"]
    assert not question["options"][0]["recommended"]
    assert await handler2(mutating) is None
    assert len(calls) == 2
    env_read = PermissionRequest(
        "s1",
        "t6",
        "read .env",
        opts,
        tool_kind="read",
        locations=(str(tmp_path / ".env"),),
    )
    assert await handler2(env_read) == "allow"
    assert len(calls) == 3
    assert (
        await handler2(
            PermissionRequest(
                "s1",
                "run",
                "test",
                opts,
                tool_kind="execute",
                raw_input={"command": "uv run pytest -q"},
            )
        )
        == "allow"
    )
    question = calls[-1]["arguments"]["questions"][0]
    assert (
        "Allow all is on. This command could not be verified as read-only."
        in question["context"]
    )
    assert [option["label"] for option in question["options"]] == ["Allow once", "Deny"]
    assert not question["options"][0]["recommended"]
    assert (
        await handler2(
            PermissionRequest(
                "s1",
                "post",
                "post",
                opts,
                tool_kind="fetch",
                raw_input={
                    "url": "https://example.org/docs?token=private",
                    "method": "POST",
                    "body": "private",
                },
            )
        )
        == "allow"
    )
    question = calls[-1]["arguments"]["questions"][0]
    assert "HTTP method: POST" in question["context"]
    assert "private" not in str(question)
    assert len(calls) == 5


def test_safe_readonly_pipelines(tmp_path: Path) -> None:
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._permissions import _classify_permission

    def decision(cmd: str) -> str:
        req = PermissionRequest(
            session_id="s",
            tool_call_id="t",
            title=cmd,
            options=(),
            tool_kind="execute",
            raw_input={"CommandLine": cmd},
        )
        return _classify_permission(
            req,
            read_only=True,
            auto_approve=False,
            allowed_kinds=set(),
            workspace=tmp_path,
        )

    assert (
        decision(r"Get-ChildItem -Recurse agere\acp | Select-Object FullName, Length")
        == "ask"
    )
    assert decision("git log -n 20 --stat | Select-Object -First 10") == "allow"
    assert decision("rg foo agere | head -n 5") == "allow"
    assert decision("git status; rm -rf tmp") == "ask"
    assert decision("Get-ChildItem | Remove-Item") == "ask"
    assert decision("git log > out.txt") == "ask"
    assert decision("git status || echo fail") == "ask"


@pytest.mark.asyncio
async def test_acp_child_activity_projects_reasoning_and_tools() -> None:
    from agere.app_server._acp_children._acp_client import AcpUpdate
    from agere.app_server._acp_children._progress import ChildActivityFeed
    from agere.app_server.models import (
        PublicEffectEntry,
        PublicMessageEntry,
        PublicReasoningEntry,
    )

    snapshots: list[list[Any]] = []

    async def publish(_child_id: str, _turn_id: str, entries: list[Any]) -> None:
        snapshots.append(entries)

    feed = ChildActivityFeed("child-1", "turn-1", publish)
    await feed.update(AcpUpdate(kind="thought", text="Checking git log first."))
    await feed.update(
        AcpUpdate(
            kind="tool",
            tool_call_id="call-1",
            title="git log -n 5",
            tool_kind="execute",
            status="in_progress",
        )
    )
    await feed.update(
        AcpUpdate(
            kind="tool", tool_call_id="call-1", tool_kind="execute", status="completed"
        )
    )
    await feed.append_text("Found 5 commits.")
    assert any(isinstance(e, PublicMessageEntry) for e in snapshots[-1])
    await feed.finish(committed=True)
    final = snapshots[-1]
    assert [type(e) for e in final] == [PublicReasoningEntry, PublicEffectEntry]
    assert final[0].generation_status == "completed"
    assert final[0].text == "Checking git log first."
    assert final[1].title == "git log -n 5"
    assert final[1].detail.kind == "shell"
    assert final[1].state.status == "completed"

    # Unfinished tools settle to cancelled on abort, and committed stream-only feeds still publish empty.
    abort_snaps: list[list[Any]] = []

    async def publish_abort(_c: str, _t: str, entries: list[Any]) -> None:
        abort_snaps.append(entries)

    abort_feed = ChildActivityFeed("child-2", "turn-2", publish_abort)
    await abort_feed.update(
        AcpUpdate(
            kind="tool",
            tool_call_id="c1",
            title="git status",
            tool_kind="execute",
            status="in_progress",
        )
    )
    await abort_feed.finish(committed=False, status="cancelled")
    assert abort_snaps[-1][0].state.status == "cancelled"
    assert abort_snaps[-1][0].generation_status == "completed"

    empty_snaps: list[list[Any]] = []

    async def publish_empty(_c: str, _t: str, entries: list[Any]) -> None:
        empty_snaps.append(entries)

    stream_feed = ChildActivityFeed("child-3", "turn-3", publish_empty)
    await stream_feed.append_text("Only text")
    await stream_feed.finish(committed=True, status="completed")
    assert empty_snaps[-1] == []


@pytest.mark.asyncio
async def test_external_turn_driver_coalesces_text_and_aborts_handoff() -> None:
    from agere_local_harness.agere._external_turn import (
        ExternalToolCall,
        ExternalTurnDriver,
    )
    from agere_local_harness.protocol import (
        RustLLMCallAction,
        RustModelInputUpdate,
        RustModelMessageReplace,
        RustModelToolCatalogKeep,
        RustToolSucceededEvent,
        RustToolSuccessResult,
    )

    driver = ExternalTurnDriver("turn-coal-1")
    for _ in range(5000):
        driver.output("x")
    call_fut = driver.submit_tool(
        ExternalToolCall(call_id="c1", name="noop", arguments={})
    )
    action = RustLLMCallAction(
        action_id="a1",
        turn_id="turn-coal-1",
        iteration=0,
        max_iterations=1,
        model_input=RustModelInputUpdate(
            messages=RustModelMessageReplace(messages=[]),
            tool_catalog=RustModelToolCatalogKeep(),
        ),
    )
    result = await driver.complete(action, None)
    assert result is not None
    driver.record_result(
        RustToolSucceededEvent(
            action_id="a1",
            call_id="c1",
            result=RustToolSuccessResult(content=[RustTextContentBlock(text="ok")]),
        )
    )
    assert (await call_fut).content == "ok"
    assert driver.reserve_handoff() == "c1"
    driver.abort_handoff()
    driver.end("done")
    ended = await driver.complete(action, None)
    assert ended is not None


@pytest.mark.asyncio
async def test_adapter_acp_run_reporter_emits_and_settles_subagent_effect(
    root: _Harness,
) -> None:
    from agere.app_server._acp_children._reporter import AcpRunEffectReporter
    from agere.app_server.events import HistoryEntryAdded, HistoryEntryUpdated
    from agere.app_server.models import PublicEffectEntry, SubagentEffectDetail

    adapter = root.api.adapter
    seen: list[object] = []
    orig = adapter._publish_local_event

    def capture(event: Any, *, buffer: bool = False) -> None:
        seen.append(event)
        orig(event, buffer=buffer)

    adapter._publish_local_event = capture  # type: ignore[method-assign]
    reporter = AcpRunEffectReporter(
        adapter, turn_id="turn-main-1", provider_label="AGY"
    )
    await reporter.start(
        child_id="child-99", label="AGY (plan)", task="check acp", agent="agy:agy"
    )
    await reporter.tool(child_id="child-99", title="git log -n 5")
    await reporter.tool(child_id="child-99", title="x" * 50000)
    await reporter.finish(
        child_id="child-99", label="AGY (plan)", status="completed", tool_calls=1
    )
    added = [e for e in seen if isinstance(e, HistoryEntryAdded)]
    assert len(added) == 1
    entry = added[0].entry
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, SubagentEffectDetail)
    assert entry.detail.tool_name == "acp.delegate"
    assert entry.detail.child_session_id == "child-99"
    updates = [e for e in seen if isinstance(e, HistoryEntryUpdated)]
    assert len(updates) == 3
    assert isinstance(updates[-2].entry, PublicEffectEntry)
    assert updates[-2].entry.state.status == "running"
    assert len(updates[-2].entry.state.output_text) == 16_384
    assert isinstance(updates[-1].entry, PublicEffectEntry)
    assert updates[-1].entry.state.status == "completed"


@pytest.mark.asyncio
async def test_native_interrupt_cancels_waiting_adapter(
    root: _Harness, tmp_path: Path
) -> None:
    from agere.app_server._acp_children._coordinator import (
        ChildTarget,
        run_direct_child,
    )
    from agere_local_harness.session_api.app_server.session.procedures import (
        SubagentsListParams,
        SubagentsListResponse,
    )
    from tests.app_server.test_acp_child_client import _deny, _launch

    transport = api_transport(root.api.adapter)
    parent_id = root.api.adapter.session_id
    log = tmp_path / "messages"
    api_path = root.api.adapter._api_path
    assert api_path is not None

    async with asyncio.timeout(15), asyncio.TaskGroup() as group:
        pending = group.create_task(
            run_direct_child(
                launch=_launch(
                    tmp_path,
                    {
                        "waitForCancel": True,
                        "updates": [
                            {
                                "sessionUpdate": "plan",
                                "entries": [
                                    {
                                        "content": "private title",
                                        "priority": "high",
                                        "status": "completed",
                                    },
                                    {
                                        "content": "private title",
                                        "priority": "low",
                                        "status": "pending",
                                    },
                                ],
                            },
                            {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "t1",
                                "title": "sensitive",
                                "kind": "search",
                                "status": "in_progress",
                            },
                            {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "t1",
                                "status": "failed",
                            },
                        ],
                    },
                    log=log,
                ),
                message="inspect",
                purpose="plan",
                target=ChildTarget(
                    transport.request,
                    parent_id,
                    "planner",
                    publish_progress=api_path.publish_child_progress,
                ),
                on_permission=_deny,
                plan_mode="plan",
            )
        )
        while not log.is_file() or "session/prompt" not in log.read_text(
            encoding="utf-8"
        ):
            await asyncio.sleep(0.02)
        listed = await transport.request(
            "app_server/subagents/list",
            SubagentsListParams(parent_session_id=parent_id),
            SubagentsListResponse,
        )
        [child] = listed.items
        assert (child.execution_kind, child.provider_label, child.purpose) == (
            "acp",
            "fake",
            "plan",
        )
        state = await transport.request(
            "app_server/session/read",
            SessionReadParams(session_id=child.session.id),
            SessionReadResponse,
        )
        assert state.state.active_turn_id is not None
        async with asyncio.timeout(4):
            async for event in root.api.events:
                if (
                    isinstance(event.event, ChildSessionUpdated)
                    and event.event.child_session.id == child.session.id
                ):
                    projected = event.event.child_session
                    assert (
                        projected.execution_kind,
                        projected.provider_label,
                        projected.purpose,
                    ) == ("acp", "fake", "plan")
                    progress = projected.progress
                    if progress is None or progress.failed_tools != 1:
                        continue
                    assert progress.completed_steps == 1 and progress.total_steps == 2
                    assert progress.running_tools == 0
                    assert [
                        (row.number, row.kind, row.status) for row in progress.tools
                    ] == [(1, "search", "failed")]
                    assert "sensitive" not in progress.model_dump_json()
                    assert "sensitive" not in projected.model_dump_json()
                    assert (
                        api_path.child_progress(
                            child.session.id, state.state.active_turn_id
                        )
                        == progress
                    )
                    break
            else:
                raise AssertionError("No live child event")
        await transport.request(
            "app_server/session/turn/interrupt",
            TurnInterruptParams(
                session_id=child.session.id,
                expected_turn_id=state.state.active_turn_id,
                reason="Stop from TUI",
            ),
            TurnInterruptResponse,
        )
        delegation = await pending
    assert delegation.result and delegation.result.status == "cancelled"
    assert api_path.child_progress(child.session.id, state.state.active_turn_id) is None
    assert "session/cancel" in log.read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_interrupted_handoff_leaves_the_next_lead_running(
    root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_fails: bool
) -> None:
    from agere_local_harness.session_api.app_server.session.models import (
        TextContentBlock as Text,
    )
    from agere_local_harness.session_api.app_server.session.procedures import (
        TurnStartParams as Start,
        TurnStartResponse as Started,
    )

    transport = api_transport(root.api.adapter)
    session_id = root.api.adapter.session_id

    async def start() -> str:
        started = await transport.request(
            "app_server/session/external/lead",
            Start(session_id=session_id, message=[Text(text="delegate")]),
            Started,
        )
        return started.turn.id

    first = await start()
    (tmp_path / "note.txt").write_text("sample", encoding="utf-8")
    result = await transport.request(
        "app_server/session/external/tool",
        ExternalTurnToolParams(
            session_id=session_id,
            turn_id=first,
            call_id="read",
            name="read_file",
            arguments={"path": "note.txt"},
        ),
        ExternalTurnToolResponse,
    )
    assert not result.is_error
    record = transport._record_receipt
    second: str | None = None

    async def interrupt_during_save(*args: Any) -> None:
        nonlocal second
        monkeypatch.setattr(transport, "_record_receipt", record)
        await record(*args)
        await transport.request(
            "app_server/session/turn/interrupt",
            TurnInterruptParams(
                session_id=session_id, expected_turn_id=first, reason="Stop"
            ),
            TurnInterruptResponse,
        )
        await transport.request(
            "app_server/session/external/result",
            ExternalTurnResultParams(session_id=session_id, turn_id=first),
            ExternalTurnResultResponse,
        )
        second = await start()
        if save_fails:
            raise RuntimeError("receipt failed")

    monkeypatch.setattr(transport, "_record_receipt", interrupt_during_save)
    message = "receipt failed" if save_fails else "ended during handoff"
    with pytest.raises(RuntimeError, match=message):
        await transport.request(
            "app_server/session/external/handoff",
            ExternalTurnResultParams(session_id=session_id, turn_id=first),
            ExternalTurnEndResponse,
        )
    assert second is not None
    await transport.request(
        "app_server/session/external/end",
        ExternalTurnEndParams(session_id=session_id, turn_id=second, text="done"),
        ExternalTurnEndResponse,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("consumed", [False, True])
async def test_lost_external_lead_cannot_resume_as_a_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    consumed: bool,
) -> None:
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from agere.app_server.protocol import SessionReadParams as Read, SessionResumeParams
    from agere_local_harness.session_api.app_server.session.models import (
        TextContentBlock as Text,
    )
    from agere_local_harness.session_api.app_server.session.procedures import (
        TurnStartParams as Start,
        TurnStartResponse as Started,
    )
    from tests.app_server._session_api_harness import api_host

    async with _root(
        tmp_path, monkeypatch, process_services, auto_approve=True
    ) as harness:
        session_id = harness.api.adapter.session_id
        transport = api_transport(harness.api.adapter)
        started = await transport.request(
            "app_server/session/external/lead",
            Start(session_id=session_id, message=[Text(text="pending delegation")]),
            Started,
        )
        with pytest.raises(RuntimeError, match="settled successful"):
            await transport.request(
                "app_server/session/external/handoff",
                ExternalTurnResultParams(
                    session_id=session_id, turn_id=started.turn.id
                ),
                ExternalTurnEndResponse,
            )
        assert started.turn.status == "running"
        if consumed:
            entered = asyncio.Event()

            async def held_model(*_args: Any, **_kwargs: Any) -> None:
                entered.set()
                await asyncio.Future[None]()

            (tmp_path / "note.txt").write_text("sample", encoding="utf-8")
            result = await transport.request(
                "app_server/session/external/tool",
                ExternalTurnToolParams(
                    session_id=session_id,
                    turn_id=started.turn.id,
                    call_id="settled",
                    name="read_file",
                    arguments={"path": "note.txt"},
                ),
                ExternalTurnToolResponse,
            )
            assert not result.is_error
            monkeypatch.setattr(_local_actions, "execute_completion", held_model)
            await transport.request(
                "app_server/session/external/handoff",
                ExternalTurnResultParams(
                    session_id=session_id, turn_id=started.turn.id
                ),
                ExternalTurnEndResponse,
            )
            await asyncio.wait_for(entered.wait(), timeout=4)
    monkeypatch.setattr(_local_actions, "execute_completion", harness.model)
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    host = await api_host(tmp_path, options, process_services=process_services)
    try:
        resumed = await host.resume(
            SessionResumeParams(session_id=session_id, agent_config=options)
        )
        read = await resumed.backend.read(Read(session_id=session_id))
        assert read.state.latest_turn and read.state.latest_turn.id == started.turn.id
        assert read.state.latest_turn.status == "interrupted"
        assert isinstance(resumed.backend, UnifiedHarnessBackendAdapter)
        with pytest.raises(
            RuntimeError, match="already consumed" if consumed else "No matching"
        ):
            await api_transport(resumed.backend).request(
                "app_server/session/external/handoff",
                ExternalTurnResultParams(
                    session_id=session_id, turn_id=started.turn.id
                ),
                ExternalTurnEndResponse,
            )
        assert harness.model.root_completions == harness.model.child_completions == 0
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_queue_revalidates_before_start(
    root: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server._acp_children import _workflow
    from agere.app_server._dispatch import RequestFailure
    from agere.app_server.protocol import TurnEnqueueParams
    from tests.app_server.test_acp_child_commands import _registered

    adapter = root.api.adapter
    commands = _registered([("alpha", "planner", "alpha")])
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: commands)
    monkeypatch.delenv("AGERE_ACP_AGY_RUNNER", raising=False)
    text = "/alpha plan inspect README.md"
    params = TurnEnqueueParams.model_validate({
        "session_id": adapter.session_id,
        "entries": [{"role": "user", "content": [{"type": "text", "text": text}]}],
    })
    with monkeypatch.context() as ctx:
        ctx.setattr(_workflow, "runner_for", lambda *_: Path("ok"))
        prepared, _ = await adapter._prepared_queue_params(params)
    entry = prepared.user_entry
    assert entry and entry.command_ref
    start = TurnStartParams(
        session_id=adapter.session_id,
        message=[TextContentBlock(text=text)],
        command_ref=entry.command_ref,
    )
    with pytest.raises(RequestFailure, match="AGERE_ACP_AGY_RUNNER"):
        await adapter.start_queued_turn_params(start)
    commands = _registered([("alpha", "planner", "alpha")], revision="rev-2")
    with pytest.raises(RequestFailure, match="rev-2"):
        await adapter.start_queued_turn_params(start)
    commands = ()
    with pytest.raises(RequestFailure, match="starts none"):
        await adapter.start_queued_turn_params(start)
    assert not adapter._planning_tasks
    assert root.model.root_completions == root.model.child_completions == 0


@pytest.mark.asyncio
async def test_acp_activity_survives_session_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from agere.app_server._acp_children._acp_client import AcpUpdate
    from agere.app_server._acp_children._progress import ChildActivityFeed
    from agere.app_server.models import PublicReasoningEntry
    from agere.app_server.protocol import SessionReadParams as Read, SessionResumeParams
    from tests.app_server._session_api_harness import api_host

    async with _root(
        tmp_path, monkeypatch, process_services, auto_approve=True
    ) as harness:
        adapter = harness.api.adapter
        root_id = adapter.session_id
        child_id = await _external_child(harness)
        turn = await _external_turn(harness, child_id)
        assert adapter._api_path is not None
        feed = ChildActivityFeed(
            child_id, turn, adapter._api_path.publish_child_activity
        )
        await feed.update(AcpUpdate(kind="thought", text="inspection"))
        await feed.update(
            AcpUpdate(
                kind="tool",
                title="private title",
                tool_kind="execute",
                raw_input={"command": "private command"},
                output_text="private output",
                tool_call_id="t1",
                status="completed",
            )
        )
        await api_transport(adapter).request(
            "app_server/session/external/end",
            ExternalTurnEndParams(session_id=child_id, turn_id=turn, text="done"),
            ExternalTurnEndResponse,
        )
        await feed.finish(committed=True)
        await adapter.record_acp_activity(child_id)
        assert adapter._data_store.tool_calls_path.exists()
        persisted = adapter._data_store.tool_calls_path.read_text(encoding="utf-8")
        for marker in (
            "private title",
            "private command",
            "private output",
            "inspection",
        ):
            assert marker not in persisted
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    host = await api_host(tmp_path, options, process_services=process_services)
    try:
        resumed = await host.resume(
            SessionResumeParams(session_id=root_id, agent_config=options)
        )
        read = await resumed.backend.read(Read(session_id=child_id))
        history = read.state.history or []
        assert not any(
            isinstance(item, PublicReasoningEntry) and item.text == "inspection"
            for item in history
        )
        assert [item.id for item in history].count(f"acp-tool-{turn}-t1") == 1
    finally:
        await host.shutdown()


def test_subagent_registration_retains_child_with_legacy_or_invalid_metadata() -> None:
    from agere.app_server._session_api_path import _subagent_registration

    legacy = _subagent_registration({
        "sessionId": "c",
        "externalExecution": {
            "kind": "acp",
            "name": "adapter",
            "provider": None,
            "purpose": None,
        },
    })
    assert legacy and legacy[0] == "c" and legacy[1] and legacy[1].name == "adapter"
    assert _subagent_registration({
        "sessionId": "c",
        "externalExecution": {"kind": False},
    }) == ("c", None)
    assert _subagent_registration({"sessionId": "c"}) == ("c", None)


@pytest.mark.asyncio
async def test_acp_reporter_persists_activity_even_when_host_effect_fails() -> None:
    from agere.app_server._acp_children._reporter import (
        AcpRunEffectReporter,
        dump_acp_activity,
    )
    from agere.app_server.models import (
        ImageAttachment,
        ImageContentBlock,
        InlineImageSource,
        PublicEntryGenerationStatus,
        PublicMessageEntry,
        PublicReasoningEntry,
        TextContentBlock,
    )

    recorded_activity: list[str] = []
    effects: list[Any] = []

    class _Host:
        session_id = "root-1"

        def publish_acp_effect(self, entry: Any, previous: Any = None) -> None:
            pass

        async def record_host_effect(self, entry: Any, state: Any) -> None:
            effects.append(state)
            raise OSError("effect write failed")

        async def record_acp_activity(self, child_id: str) -> None:
            recorded_activity.append(child_id)

    reporter = AcpRunEffectReporter(_Host(), turn_id="turn-1", provider_label="AGY")
    await reporter.start(
        child_id="child-1", label="AGY (plan)", task="inspect", agent="agy:agy"
    )
    await reporter.finish(
        child_id="child-1", label="AGY (plan)", status="completed", tool_calls=0
    )
    assert recorded_activity == ["child-1"]
    await reporter.start(
        child_id="child-2", label="AGY", task="inspect", agent="agy:agy"
    )
    await reporter.finish(
        child_id="child-2", label="AGY", status="partial", tool_calls=2
    )
    assert effects[-1].error.code == "acp_partial"
    assert effects[-1].display.success is False

    small_img = PublicMessageEntry(
        id="acp-image-1",
        session_id="child-1",
        turn_id="turn-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="assistant",
        source="harness",
        content=[
            ImageContentBlock(
                attachment=ImageAttachment(
                    alias="image-1",
                    mime_type="image/png",
                    source=InlineImageSource(data="YQ=="),
                )
            )
        ],
    )
    kept = dump_acp_activity([small_img], max_bytes=10_000)
    assert len(kept) == 1
    assert "inline" in str(kept[0])

    big_img = small_img.model_copy(
        update={
            "id": "acp-image-2",
            "content": [
                ImageContentBlock(
                    attachment=ImageAttachment(
                        alias="image-2",
                        mime_type="image/png",
                        source=InlineImageSource(data="A" * 2000),
                    )
                )
            ],
        }
    )
    thought = PublicReasoningEntry(
        id="acp-thought-1",
        session_id="child-1",
        turn_id="turn-1",
        created_at=2,
        updated_at=2,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        text="summary",
    )
    msg = PublicMessageEntry(
        id="acp-msg-1",
        session_id="child-1",
        turn_id="turn-1",
        created_at=3,
        updated_at=3,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="assistant",
        source="harness",
        content=[TextContentBlock(text="skip me")],
    )
    assert not dump_acp_activity([thought, msg])
    capped = dump_acp_activity([big_img, thought, msg], max_bytes=1000)
    assert all(row.get("id") != "acp-msg-1" for row in capped if isinstance(row, dict))
    assert any("[image: image/png]" in str(row) for row in capped)


@pytest.mark.asyncio
async def test_stop_plans_clears_session_grants_and_activity_before_closed(
    root: _Harness,
) -> None:
    adapter = root.api.adapter
    adapter._acp_session_allowed.add("fetch")
    adapter._acp_grant_workspace = Path(".")
    adapter._saved_acp_activity["child-1"] = []
    assert not adapter._closed
    await adapter._stop_plans()
    assert adapter._acp_session_allowed == set()
    assert adapter._acp_grant_workspace is None
    assert adapter._saved_acp_activity == {}


@pytest.mark.asyncio
async def test_queued_plugin_command_validates_runner_and_surfaces_promotion_notice(
    root: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server._acp_children import _workflow
    from agere.app_server._plugin_commands import PluginCommand
    from agere.app_server._prompt_queue_bridge import QueueBridge
    from agere.app_server._session_backend_port import SessionBackendError
    from agere.app_server.protocol import ProtocolErrorCode, TurnEnqueueParams

    adapter = root.api.adapter
    command = PluginCommand(
        command_id="agy:agy",
        command="agy",
        description="AGY",
        revision="rev1",
        plan_mode="plan",
        plan_subword="plan",
        review_subword="review",
        purposes=("plan", "review"),
        adapter="agy",
        program="agy",
        arguments=("acp",),
        display_name="AGY",
    )
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: (command,))
    monkeypatch.delenv("AGERE_ACP_AGY_RUNNER", raising=False)
    params = TurnEnqueueParams.model_validate({
        "session_id": adapter.session_id,
        "entries": [
            {
                "role": "user",
                "entry_id": "entry-missing-runner",
                "content": [{"type": "text", "text": "/agy review HEAD"}],
            }
        ],
    })
    with pytest.raises(SessionBackendError, match="AGERE_ACP_AGY_RUNNER") as exc_info:
        await adapter.enqueue_turn(params)
    assert exc_info.value.code is ProtocolErrorCode.INVALID_PARAMS

    # Also verify promotion-time failure translates RequestFailure -> SessionBackendError
    # and emits a visible notice when the runner disappears after enqueue.
    notices: list[str] = []
    monkeypatch.setattr(adapter, "_publish_notice", notices.append)
    monkeypatch.setattr(_workflow, "runner_for", lambda *_: Path("ok"))
    submitted = await adapter.enqueue_turn(params)
    assert submitted.after_response
    submitted.after_response()
    bridge = QueueBridge(adapter)
    bridge.publish_notice("Queued prompt could not start: missing launcher")
    assert notices == ["Queued prompt could not start: missing launcher"]

    from agere.app_server._dispatch import RequestFailure

    async def fail_start(_params: Any) -> str:
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            "Configure AGERE_ACP_AGY_RUNNER with launcher",
        )

    monkeypatch.setattr(adapter, "start_queued_turn_params", fail_start)
    from agere.app_server._prompt_queue import QueuedItem
    from agere.app_server.models import PublicQueuedTurn

    item = QueuedItem(
        public=PublicQueuedTurn(id="q1", created_at=1, entries=list(params.entries)),
        entries=tuple(params.entries),
    )
    with pytest.raises(SessionBackendError, match="AGERE_ACP_AGY_RUNNER") as exc2:
        await bridge.start_queued_turn(item, "key-1")
    assert exc2.value.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_scoped_permissions_reset_and_rebind(
    asking_root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from agere.app_server.protocol import ApprovalPolicySwitchParams
    from tests.app_server.test_acp_child_commands import _registered

    adapter = asking_root.api.adapter
    commands = _registered([("alpha", "planner", "alpha")])
    command = commands[0]
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: commands)
    runner = tmp_path.parent / "runner"
    adapter._bind_acp_grants(tmp_path, command, runner)
    adapter._acp_session_allowed.add("fetch")

    async def card(suffix: str) -> str:
        started = await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text=f"/alpha permissions{suffix}")],
            )
        )
        result = await api_transport(adapter).request(
            "app_server/session/external/result",
            ExternalTurnResultParams(
                session_id=adapter.session_id, turn_id=started.response.turn.id
            ),
            ExternalTurnResultResponse,
        )
        await adapter._await_turn_settled()
        return result.text

    adapter._acp_session_allowed.add("https://example.org")
    listing = await card("")
    assert "Fetch: allowed" in listing
    selected = next(
        line.split()[1]
        for line in listing.splitlines()
        if line.endswith("  https://example.org")
    )
    assert "Unknown" in await card(" revoke")
    assert "Removed" in await card(f" revoke {selected}")
    assert adapter._acp_session_allowed == {"fetch"}
    await adapter.switch_approval_policy(
        ApprovalPolicySwitchParams(
            session_id=adapter.session_id, approval_policy="auto-approve"
        )
    )
    auto_listing = await card("")
    assert "Approval policy: auto-approve" in auto_listing
    assert "Fetch: eligible reads via Auto Approve" in auto_listing
    await adapter.switch_approval_policy(
        ApprovalPolicySwitchParams(session_id=adapter.session_id, approval_policy="ask")
    )
    assert "Cleared" in await card(" reset")
    assert not adapter._acp_session_allowed
    for workspace, binding, launcher in [
        (tmp_path, replace(command, revision="other"), runner),
        (tmp_path.parent, command, runner),
        (tmp_path, command, tmp_path.parent / "different"),
    ]:
        adapter._bind_acp_grants(tmp_path, command, runner)
        adapter._acp_session_allowed.add("fetch")
        adapter._bind_acp_grants(workspace, binding, launcher)
        assert not adapter._acp_session_allowed


@pytest.mark.asyncio
async def test_approval_scope_exact_command_and_no_permanent_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children import PermissionRequest, _workflow
    from agere.app_server._acp_children._approval import ApprovalContext

    once = schema.PermissionOption(option_id="once", kind="allow_once", name="Once")
    always = schema.PermissionOption(
        option_id="always", kind="allow_always", name="Always"
    )
    req = PermissionRequest(
        "s",
        "t",
        "inspect",
        (once, always),
        tool_kind="execute",
        raw_input={"command": "jq . inspect.json"},
    )
    allowed: set[str] = set()
    choose = AsyncMock(
        side_effect=["Allow this command for session", "Deny", "Deny", "Deny", "Deny"]
    )
    monkeypatch.setattr(_workflow, "_choose", choose)
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="test",
        workspace=tmp_path,
        detailed=True,
        session_allowed=allowed,
        approval=lambda: ApprovalContext(sensitive_patterns=("**/private.txt",)),
    )
    first = asyncio.ensure_future(handler(req))
    second = asyncio.ensure_future(handler(replace(req, tool_call_id="other")))
    assert await first == "once"
    assert await second == "once"
    assert (
        await handler(
            replace(req, raw_input="jq . inspect.json", locations=("inspect.json",))
        )
        == "once"
    )
    assert choose.await_count == 1
    assert await handler(replace(req, options=(always,))) is None
    assert choose.await_count == 1
    assert await handler(replace(req, locations=("../outside",))) is None
    assert choose.await_count == 2
    assert (
        await handler(replace(req, raw_input={"command": "python second.py"})) is None
    )
    for path in ("private.txt", "../outside"):
        assert (
            await handler(replace(req, raw_input={"command": f"jq . {path}"})) is None
        )
        assert [o["label"] for o in choose.call_args.kwargs["options"]] == [
            "Allow once",
            "Deny",
        ]
    assert choose.await_count == 5
    choose.side_effect = ["Allow this reader for session", "Deny", "Deny"]
    assert (
        await handler(replace(req, raw_input={"command": "jq . second.json"})) == "once"
    )
    assert (
        await handler(replace(req, raw_input={"command": "jq . third.json"})) == "once"
    )
    assert choose.await_count == 6
    assert (
        await handler(replace(req, raw_input={"command": "jq . private.txt"})) is None
    )
    assert (
        await handler(replace(req, raw_input={"command": "python inspect.py"})) is None
    )
    assert choose.await_count == 8


@pytest.mark.asyncio
async def test_acp_reporter_start_failure_interrupts_admitted_child(
    root: _Harness, tmp_path: Path
) -> None:
    from agere.app_server._acp_children import ChildTarget, run_direct_child
    from tests.app_server.test_acp_child_client import _deny, _launch

    adapter = root.api.adapter
    transport = api_transport(adapter)
    children: list[str] = []

    async def fail(child_id: str) -> None:
        children.append(child_id)
        raise RuntimeError("reporter failed")

    with pytest.raises(RuntimeError, match="reporter failed"):
        await run_direct_child(
            launch=_launch(tmp_path, {}),
            message="inspect",
            purpose="plan",
            target=ChildTarget(transport.request, adapter.session_id, "planner"),
            plan_mode="plan",
            on_permission=_deny,
            on_started=fail,
        )
    async with asyncio.timeout(5):
        while True:
            snapshot = await transport.request(
                "app_server/session/read",
                SessionReadParams(session_id=children[0]),
                SessionReadResponse,
            )
            if snapshot.state.active_turn_id is None:
                break
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_acp_clears_progress_even_if_final_activity_fails(
    root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from agere.app_server._acp_children import ChildTarget, run_direct_child
    from agere.app_server._acp_children._progress import ChildActivityFeed
    from tests.app_server.test_acp_child_client import _deny, _launch, _message

    progress = AsyncMock()
    monkeypatch.setattr(
        ChildActivityFeed,
        "finish",
        AsyncMock(side_effect=RuntimeError("activity failed")),
    )
    adapter = root.api.adapter
    tool = {
        "sessionUpdate": "tool_call",
        "toolCallId": "read-1",
        "title": "Inspect file",
        "kind": "read",
        "status": "in_progress",
    }
    with pytest.raises(RuntimeError, match="activity failed"):
        await run_direct_child(
            launch=_launch(tmp_path, {"updates": [tool, _message("done")]}),
            message="inspect",
            purpose="plan",
            target=ChildTarget(
                api_transport(adapter).request,
                adapter.session_id,
                "planner",
                publish_progress=progress,
                publish_activity=AsyncMock(),
            ),
            plan_mode="plan",
            on_permission=_deny,
        )
    assert progress.await_count >= 2
    assert progress.await_args_list[0].args[-1] is not None
    assert progress.await_args_list[-1].args[-1] is None


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_continue_uses_public_reply_only_and_reset_forgets_it(
    root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server._acp_children import _workflow
    from tests.app_server.test_acp_child_client import _launch, _message
    from tests.app_server.test_acp_child_commands import _registered

    adapter = root.api.adapter
    commands = _registered([("alpha", "planner", "alpha")])
    log = tmp_path / "conversation.log"
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: commands)
    monkeypatch.setattr(_workflow, "runner_for", lambda *_: Path("fake"))

    partial = False

    def launch(**kwargs: Any) -> Any:
        from dataclasses import replace

        thought = {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": "internal details"},
        }
        return replace(
            _launch(
                tmp_path,
                {
                    "updates": [thought, _message("alpha public reply")],
                    "capabilities": {"loadSession": True},
                    "stopReason": "max_turn_requests" if partial else "end_turn",
                },
                log=log,
            ),
            load_session_id=kwargs["load_session_id"],
        )

    monkeypatch.setattr(_workflow, "AcpLaunch", launch)

    async def run(task: str) -> str:
        started = await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id,
                message=[TextContentBlock(text=f"/alpha {task}")],
            )
        )
        result = await api_transport(adapter).request(
            "app_server/session/external/result",
            ExternalTurnResultParams(
                session_id=adapter.session_id, turn_id=started.response.turn.id
            ),
            ExternalTurnResultResponse,
        )
        await adapter._await_turn_settled()
        return result.text

    assert "alpha public reply" in await run("ask inspect")
    assert "alpha public reply" in await run("continue how to fix it?")
    assert "alpha public reply" in await run("resume more")
    partial = True
    assert "retry" in await run("implement fix README.md")
    partial = False
    async with asyncio.timeout(15):
        assert "alpha public reply" in await run("retry")
    assert not await adapter.read_open_callbacks()
    assert "No failed" in await run("retry")
    assert "Cleared" in await run("reset")
    assert "No loadable" in await run("resume more")
    assert "No previous" in await run("continue more")
    messages = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    assert sum(msg.get("method") == "session/load" for msg in messages) == 1
    first, second, loaded, interrupted, retried = [
        msg["params"]["prompt"][0]["text"]
        for msg in messages
        if msg.get("method") == "session/prompt"
    ]
    assert "alpha public reply" not in loaded
    assert interrupted == retried
    assert "alpha public reply" not in first
    assert "alpha public reply" in second and "internal details" not in second


@pytest.mark.asyncio
async def test_task_grants_site_isolation_and_denial_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children import PermissionRequest, _workflow

    choose = AsyncMock(
        side_effect=[
            "Allow for this task",
            "Allow this site for session",
            "Deny for session",
            "Allow all for this session",
        ]
    )
    monkeypatch.setattr(_workflow, "_choose", choose)
    session: set[str] = set()

    async def fetch(url: str, task: set[str]) -> str | None:
        handler = _workflow._make_permission_handler(
            AsyncMock(),
            "turn",
            provider_label="test",
            workspace=tmp_path,
            detailed=True,
            session_allowed=session,
            task_allowed=task,
        )
        return await handler(
            PermissionRequest(
                "s",
                "t",
                "fetch",
                (
                    schema.PermissionOption(
                        option_id="ok", name="Once", kind="allow_once"
                    ),
                ),
                tool_kind="fetch",
                raw_input={"url": url},
            )
        )

    task: set[str] = set()
    assert await fetch("https://example.org/a", task) == "ok"
    assert await fetch("https://EXAMPLE.org:443/b", task) == "ok"
    assert not session and choose.await_count == 1
    assert await fetch("https://EXAMPLE.org:443/c", set()) == "ok"
    assert session == {"https://example.org"}
    assert await fetch("https://example.org/another", set()) == "ok"
    assert choose.await_count == 2
    assert await fetch("https://example.org:8080/a", set()) is None
    assert await fetch("https://sub.example.org/", set()) == "ok"
    assert await fetch("https://example.org:8080/b", set()) is None
    assert choose.await_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("denied", "equivalent", "other_scheme"),
    [
        ("https://example.org", "https://EXAMPLE.org:443", "http://example.org"),
        ("http://EXAMPLE.org:80", "http://example.org", "https://example.org"),
    ],
)
async def test_site_denial_survives_default_port_and_global_grant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    denied: str,
    equivalent: str,
    other_scheme: str,
) -> None:
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children import PermissionRequest, _workflow

    choose = AsyncMock(side_effect=["Deny for session", "Allow all for this session"])
    monkeypatch.setattr(_workflow, "_choose", choose)
    session: set[str] = set()
    once = schema.PermissionOption(option_id="ok", name="Once", kind="allow_once")

    async def fetch(url: str) -> str | None:
        handler = _workflow._make_permission_handler(
            AsyncMock(),
            "turn",
            provider_label="test",
            workspace=tmp_path,
            detailed=True,
            session_allowed=session,
        )
        return await handler(
            PermissionRequest(
                "s", "t", "fetch", (once,), tool_kind="fetch", raw_input={"url": url}
            )
        )

    assert await fetch(f"{denied}/a?token=private#fragment") is None
    prompt = choose.await_args_list[0].kwargs
    assert "private" not in prompt["question"]
    assert "fragment" not in prompt["context"]
    assert await fetch(other_scheme) == "ok"
    assert await fetch(f"{equivalent}/b") is None
    assert await fetch(f"{denied}/c") is None
    assert await fetch("https://example.org:8080/d") == "ok"
    assert choose.await_count == 2
    assert all("private" not in key and "fragment" not in key for key in session)


@pytest.mark.asyncio
async def test_model_picker_selects_caches_refreshes_and_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from agere.app_server._acp_children import _model_picker, _workflow
    from agere.app_server._acp_children._acp_client import (
        AcpConfigChoice,
        AcpResult,
        AcpSelectOption,
    )
    from agere.app_server._plugin_commands import PluginCommand, typed_command
    from agere.questions import UserQuestionResult

    runner = tmp_path / "agy-runner.exe"
    runner.write_text("", encoding="utf-8")
    command = PluginCommand(
        command_id="agy:agy",
        command="agy",
        description="AGY",
        revision="rev-1",
        plan_mode="plan",
        plan_subword="plan",
        purposes=("plan", "review"),
        adapter="agy",
        program="agy",
        arguments=("acp",),
        display_name="AGY",
        review_subword="review",
    )
    choices = (
        AcpConfigChoice(
            config_id="model",
            category="model",
            name="Model",
            current_value="gemini-4-neon",
            options=(
                AcpSelectOption(value="gemini-4-neon", name="Gemini Neon"),
                AcpSelectOption(value="claude-opus-5-5", name="Claude Opus 5.5"),
                AcpSelectOption(
                    value="gemini-pro-orchestrator-neon", name="Orchestrator (Neon)"
                ),
            ),
        ),
        AcpConfigChoice(
            config_id="thought_level",
            category="thought_level",
            name="Thinking Level",
            current_value="high",
            options=(
                AcpSelectOption(value="low", name="Low"),
                AcpSelectOption(value="high", name="High"),
            ),
        ),
    )
    switched = (
        replace(choices[0], current_value="claude-opus-5-5"),
        AcpConfigChoice(
            config_id="thought_level",
            category="thought_level",
            name="Thinking Level",
            current_value="deep",
            options=(
                AcpSelectOption(value="minimal", name="Minimal"),
                AcpSelectOption(value="deep", name="Deep"),
            ),
        ),
    )
    orchestrator_only = (
        replace(choices[0], current_value="gemini-pro-orchestrator-neon"),
    )
    probed_models: list[str | None] = []
    responses: dict[str | None, AcpResult] = {
        None: AcpResult(status="completed", text="ok", config_choices=choices),
        "claude-opus-5-5": AcpResult(
            status="completed", text="ok", config_choices=switched
        ),
        "gemini-pro-orchestrator-neon": AcpResult(
            status="completed", text="ok", config_choices=orchestrator_only
        ),
    }

    async def fake_probe(launch: Any, **_kwargs: Any) -> AcpResult:
        probed_models.append(launch.model)
        return responses[launch.model]

    probe = AsyncMock(side_effect=fake_probe)
    monkeypatch.setattr(_model_picker, "run_prompt", probe)

    saved: list[_workflow.AcpAdapterPrefs] = []
    cache: dict[str, _workflow.AcpConfigCacheEntry] = {}

    async def save_prefs(prefs: _workflow.AcpAdapterPrefs) -> str:
        saved.append(prefs)
        return "saved"

    class _PickerApi:
        def __init__(self, model_answer: str, thought_answer: str) -> None:
            self.model_answer = model_answer
            self.thought_answer = thought_answer
            self.calls: list[list[dict[str, Any]]] = []
            self.cancel_thought = False

        async def tool(
            self, _turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
        ) -> Any:
            from agere.app_server._acp_children._child_run import ChildToolResult

            assert name == "ask_user_question"
            questions = arguments["questions"]
            assert len(questions) == 1
            self.calls.append(questions)
            q_text = questions[0]["question"]
            if "thinking level" in q_text:
                if self.cancel_thought:
                    result = UserQuestionResult.model_validate({
                        "answers": [],
                        "cancelled": True,
                    })
                    return ChildToolResult(content=result.model_dump_json())
                answer = self.thought_answer
            else:
                answer = self.model_answer
            result = UserQuestionResult.model_validate({
                "answers": [{"question": q_text, "answer": answer}],
                "cancelled": False,
            })
            return ChildToolResult(content=result.model_dump_json())

    def make_turn(
        raw: str, prefs: _workflow.AcpAdapterPrefs | None = None
    ) -> _workflow.PlanningTurn:
        typed = typed_command(raw, (command,))
        assert typed is not None
        return _workflow.PlanningTurn(
            typed=typed,
            workspace=tmp_path,
            runner=runner if typed.needs_runner else None,
            session_id="s1",
            request=AsyncMock(),
            current=lambda: True,
            publish_progress=AsyncMock(),
            adapter_prefs=prefs or _workflow.AcpAdapterPrefs(),
            save_adapter_prefs=save_prefs,
            config_cache=cache,
        )

    picker = _PickerApi("Claude Opus 5.5", "Deep")
    api = AsyncMock(tool=AsyncMock(side_effect=picker.tool))
    answer = await make_turn("/agy model")._plan(api, "t1")
    assert answer == "saved"
    assert len(picker.calls) == 2
    assert "model" in picker.calls[0][0]["question"]
    assert "thinking level" in picker.calls[1][0]["question"]
    assert [opt["label"] for opt in picker.calls[1][0]["options"]] == [
        "Deep",
        "Minimal",
    ]
    assert saved == [
        _workflow.AcpAdapterPrefs(model="claude-opus-5-5", thought_level="deep")
    ]
    assert probed_models == [None, "claude-opus-5-5"]

    # Second /agy model for a cached model hits cache (no re-probe).
    picker.calls.clear()
    await make_turn("/agy model", saved[-1])._plan(api, "t2")
    assert len(picker.calls) == 2
    assert probed_models == [None, "claude-opus-5-5"]

    # Switching to a model without thought_level skips the thinking prompt and clears thought_level.
    picker.calls.clear()
    picker.model_answer = "Orchestrator (Neon)"
    orch_answer = await make_turn("/agy model", saved[-1])._plan(api, "t-orch")
    assert orch_answer == "saved"
    assert len(picker.calls) == 1
    assert "model" in picker.calls[0][0]["question"]
    assert saved[-1] == _workflow.AcpAdapterPrefs(
        model="gemini-pro-orchestrator-neon", thought_level=None
    )
    assert probed_models == [None, "claude-opus-5-5", "gemini-pro-orchestrator-neon"]

    # Switching back to gemini-4-neon hits per-model cache and still offers its thinking levels.
    picker.calls.clear()
    picker.model_answer = "Gemini Neon"
    picker.thought_answer = "Low"
    back_answer = await make_turn("/agy model", saved[-1])._plan(api, "t-back")
    assert back_answer == "saved"
    assert len(picker.calls) == 2
    assert [opt["label"] for opt in picker.calls[1][0]["options"]] == ["High", "Low"]
    assert saved[-1] == _workflow.AcpAdapterPrefs(
        model="gemini-4-neon", thought_level="low"
    )
    assert probed_models == [None, "claude-opus-5-5", "gemini-pro-orchestrator-neon"]

    # Cancelling the thinking step leaves settings unchanged.
    picker.calls.clear()
    picker.model_answer = "Claude Opus 5.5"
    picker.cancel_thought = True
    count = len(saved)
    cancelled = await make_turn("/agy model", saved[-1])._plan(api, "t-cancel")
    assert cancelled == "Model selection cancelled. Current settings unchanged."
    assert len(saved) == count
    picker.cancel_thought = False

    # /agy model refresh clears base and per-model cache and re-probes.
    picker.calls.clear()
    picker.model_answer = "Claude Opus 5.5"
    picker.thought_answer = "Minimal"
    probed_models.clear()
    await make_turn("/agy model refresh", saved[-1])._plan(api, "t3")
    assert probed_models == [None, "claude-opus-5-5"]

    # Direct switch by value/name persists without opening the picker and clears thought_level on change.
    picker.calls.clear()
    direct = await make_turn("/agy model gemini-4-neon", saved[-1])._plan(api, "t4")
    assert direct == "saved"
    assert picker.calls == []
    assert saved[-1] == _workflow.AcpAdapterPrefs(
        model="gemini-4-neon", thought_level=None
    )

    # /agy model reset clears both preferences without probing and keeps catalog cache warm.
    probed_models.clear()
    reset_msg = await make_turn("/agy model reset", saved[-1])._plan(api, "t5")
    assert reset_msg == "saved"
    assert saved[-1] == _workflow.AcpAdapterPrefs()
    assert probed_models == []
    assert "agy" in cache

    cache.clear()
    _model_picker._cache_file().unlink(missing_ok=True)
    cache["agy"] = _workflow.AcpConfigCacheEntry(runner, choices)
    responses[None] = AcpResult(status="completed", config_choices=())
    empty = await make_turn("/agy model refresh")._plan(api, "empty")
    assert isinstance(empty, str) and "did not advertise" in empty
    assert not cache

    _model_picker._cache_file().unlink(missing_ok=True)
    single = replace(choices[0], options=choices[0].options[:1])
    responses[None] = AcpResult(status="completed", config_choices=(single, choices[1]))
    from agere.app_server._acp_children._child_run import ChildToolResult

    response = UserQuestionResult.model_validate({
        "answers": [
            {"question": "Which thinking level should AGY use?", "answer": "Low"}
        ]
    })
    single_api = AsyncMock()
    single_api.tool.return_value = ChildToolResult(content=response.model_dump_json())
    await make_turn("/agy model")._plan(single_api, "single")
    assert len(single_api.tool.await_args.kwargs["arguments"]["questions"]) == 1
    assert saved[-1] == _workflow.AcpAdapterPrefs("gemini-4-neon", "low")

    cache.clear()
    responses[None] = AcpResult(status="completed", config_choices=(single,))
    only_model = await make_turn("/agy model refresh")._plan(single_api, "single-only")
    assert isinstance(only_model, str) and "advertises only one model" in only_model


@pytest.mark.asyncio
async def test_acp_permissions_card_shows_and_revokes_session_allow_all(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    from agere.app_server._acp_children import _workflow
    from agere.app_server._acp_children._permissions import SESSION_ALLOW_ALL_KEY
    from agere.app_server._plugin_commands import PluginCommand, typed_command

    command = PluginCommand(
        command_id="agy:agy",
        command="agy",
        description="AGY",
        revision="rev-1",
        plan_mode="plan",
        plan_subword="plan",
        purposes=("plan", "review"),
        adapter="agy",
        program="agy",
        arguments=("acp",),
        display_name="AGY",
        review_subword="review",
    )
    grants = {SESSION_ALLOW_ALL_KEY}

    def turn(raw: str) -> _workflow.PlanningTurn:
        typed = typed_command(raw, (command,))
        assert typed is not None
        return _workflow.PlanningTurn(
            typed=typed,
            workspace=tmp_path,
            runner=None,
            session_id="s1",
            request=AsyncMock(),
            current=lambda: True,
            publish_progress=AsyncMock(),
            session_allowed=grants,
        )

    assert "Prompt: detailed" in turn("/agy permissions detailed")._permissions_card()
    assert "Prompt: simple" in turn("/agy permissions simple")._permissions_card()
    card = turn("/agy permissions")._permissions_card()
    assert "Approval policy: ask" in card
    assert "Session allow-all: enabled" in card
    assert "Fetch: allowed" in card
    grant_id = _workflow._grant_id(SESSION_ALLOW_ALL_KEY)
    assert grant_id in card
    revoked = turn(f"/agy permissions revoke {grant_id}")._permissions_card()
    assert "Removed" in revoked
    assert grants == set()
    assert "Session allow-all: off" in turn("/agy permissions")._permissions_card()


@pytest.mark.asyncio
async def test_acp_adapter_prefs_round_trip_and_reset_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from agere.app_server._acp_children._model_picker import AcpAdapterPrefs
    from agere.app_server._acp_children._settings import (
        adapter_prefs,
        save_adapter_prefs,
    )
    from agere.core.config.agere_schema import AgereConfigSchema
    from agere.core.config.layers.default import DefaultConfigLayer
    from agere.core.config.layers.managed import LocalManagedConfigLayer
    from agere.core.config.layers.overrides import OverridesLayer
    from agere.core.config.layers.user import UserConfigLayer
    from agere.core.config.orchestrator import ConfigOrchestrator
    from agere.core.config.types import LayerConfigSnapshot

    config_file = tmp_path / "config.toml"
    config_file.write_text('theme = "dark"\n', encoding="utf-8")

    async def make_orchestrator() -> ConfigOrchestrator[AgereConfigSchema]:
        user = UserConfigLayer(path=config_file)
        return await ConfigOrchestrator.create(
            schema=AgereConfigSchema,
            layers=[
                DefaultConfigLayer(schema=AgereConfigSchema),
                user,
                OverridesLayer(data={}),
            ],
            default_layer_resolver=lambda: user,
        )

    orch = await make_orchestrator()
    prefs = AcpAdapterPrefs("user-model", "low")
    assert f"`{config_file}`" in await save_adapter_prefs(orch, "agy", prefs)
    assert adapter_prefs(orch, "agy") == prefs
    reloaded = await make_orchestrator()
    assert reloaded.config.theme == "dark"
    assert adapter_prefs(reloaded, "agy") == prefs
    await save_adapter_prefs(orch, "agy", AcpAdapterPrefs())
    assert "agy" not in (await make_orchestrator()).config.acp_adapters

    await save_adapter_prefs(orch, "agy", prefs)
    with monkeypatch.context() as ctx:
        ctx.setattr(
            orch.get_layer(UserConfigLayer.NAME),
            "_save_to_store",
            AsyncMock(side_effect=PermissionError("read only")),
        )
        message = await save_adapter_prefs(orch, "agy", AcpAdapterPrefs())
        assert "in memory only" in message
        assert adapter_prefs(orch, "agy") == AcpAdapterPrefs()
        assert adapter_prefs(await make_orchestrator(), "agy") == prefs

    managed = LocalManagedConfigLayer(path=tmp_path / "managed.toml")
    managed_snapshot = LayerConfigSnapshot(
        data={"acp_adapters": {"agy": {"model": "enforced"}}}, fingerprint="managed"
    )
    monkeypatch.setattr(
        managed, "_build_config_snapshot", AsyncMock(return_value=managed_snapshot)
    )
    orch.insert_layer(managed, len(orch.layers))
    await orch.arebuild()
    for requested in (prefs, AcpAdapterPrefs()):
        message = await save_adapter_prefs(orch, "agy", requested)
        assert "did not take effect" in message
        assert "enforced" in message
        assert adapter_prefs(orch, "agy").model == "enforced"


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", [False, True])
async def test_acp_model_reports_memory_only_for_ephemeral_targets(
    supplied: bool,
) -> None:
    from agere.app_server._acp_children._model_picker import AcpAdapterPrefs
    from agere.app_server._acp_children._settings import (
        adapter_prefs,
        save_adapter_prefs,
    )
    from agere.core.config.agere_schema import AgereConfigSchema
    from agere.core.config.layers.default import DefaultConfigLayer
    from agere.core.config.layers.overrides import OverridesLayer
    from agere.core.config.layers.user import SuppliedUserConfigLayer
    from agere.core.config.orchestrator import ConfigOrchestrator

    target = SuppliedUserConfigLayer(data={}) if supplied else OverridesLayer(data={})
    orch = await ConfigOrchestrator.create(
        schema=AgereConfigSchema,
        layers=[DefaultConfigLayer(schema=AgereConfigSchema), target],
        default_layer_resolver=lambda: target,
    )
    for prefs in (AcpAdapterPrefs("test-model", "low"), AcpAdapterPrefs()):
        message = await save_adapter_prefs(orch, "agy", prefs)
        assert "in memory only" in message
        assert "config.toml" not in message
        assert adapter_prefs(orch, "agy") == prefs


@pytest.mark.asyncio
async def test_acp_live_native_policy(
    asking_root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children import PermissionRequest, _workflow
    from agere.app_server.protocol import ApprovalPolicySwitchParams
    from agere.core.agents.models import ApprovalPolicyName

    # api_host reuses its initial context, so exercise the switchable policy
    # rather than pinning the fixture's raw session-wide bypass flag.
    adapter = asking_root.api.adapter
    assert adapter._acp_approval().policy == ApprovalPolicyName.ASK
    await adapter.switch_approval_policy(
        ApprovalPolicySwitchParams(
            session_id=adapter.session_id, approval_policy="auto-approve"
        )
    )
    assert adapter._acp_approval().policy == ApprovalPolicyName.AUTO_APPROVE
    choose = AsyncMock(return_value="Deny")
    monkeypatch.setattr(_workflow, "_choose", choose)
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="AGY",
        workspace=tmp_path,
        approval=adapter._acp_approval,
    )
    once = schema.PermissionOption(option_id="ok", kind="allow_once", name="Once")
    for raw in ("git status", "jq . data.json", "git status; git diff --stat"):
        assert (
            await handler(
                PermissionRequest(
                    "s", "t", "inspect", (once,), tool_kind="execute", raw_input=raw
                )
            )
            == "ok"
        ), raw
    choose.assert_not_awaited()

    web = PermissionRequest(
        "s",
        "web",
        "fetch",
        (once,),
        tool_kind="fetch",
        raw_input={"url": "https://example.org/docs"},
    )
    assert await handler(web) == "ok"
    choose.assert_not_awaited()
    for policy in (ApprovalPolicyName.ASK, ApprovalPolicyName.ACCEPT_EDITS):
        await adapter.switch_approval_policy(
            ApprovalPolicySwitchParams(
                session_id=adapter.session_id, approval_policy=policy.value
            )
        )
        assert adapter._acp_approval().policy == policy
        assert await handler(web) is None
        assert policy.value in choose.await_args_list[-1].kwargs["context"]
    assert choose.await_count == 2


@pytest.mark.asyncio
async def test_acp_model_disk_cache_and_rpc_round_trip(
    asking_root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from unittest.mock import AsyncMock

    from agere.app_server._acp_children import _model_picker, _workflow
    from agere.app_server._acp_children._acp_client import (
        AcpConfigChoice,
        AcpResult,
        AcpSelectOption,
    )
    from agere.app_server._plugin_commands import PluginCommand
    from agere.app_server.protocol import AcpModelsReadResponse, AcpModelsUpdateResponse

    runner = tmp_path / "agy-runner.exe"
    runner.write_text("v1", encoding="utf-8")
    command = PluginCommand(
        command_id="agy:agy",
        command="agy",
        description="AGY",
        revision="rev-1",
        plan_mode="plan",
        plan_subword="plan",
        purposes=("plan", "review"),
        adapter="agy",
        program="agy",
        arguments=("acp",),
        display_name="AGY",
        review_subword="review",
    )
    base_choices = (
        AcpConfigChoice(
            config_id="model",
            category="model",
            name="Model",
            current_value="gemini-4-neon",
            options=(
                AcpSelectOption(value="gemini-4-neon", name="Gemini Neon"),
                AcpSelectOption(value="orchestrator", name="Orchestrator"),
            ),
        ),
        AcpConfigChoice(
            config_id="thought_level",
            category="thought_level",
            name="Thinking Level",
            current_value="high",
            options=(
                AcpSelectOption(value="low", name="Low"),
                AcpSelectOption(value="high", name="High"),
            ),
        ),
    )
    orch_choices = (
        AcpConfigChoice(
            config_id="model",
            category="model",
            name="Model",
            current_value="orchestrator",
            options=base_choices[0].options,
        ),
    )
    entry = _model_picker.AcpConfigCacheEntry(
        runner,
        base_choices,
        {"gemini-4-neon": base_choices, "orchestrator": orch_choices},
    )
    _model_picker.save_disk_cache("agy", runner, entry)
    loaded = _model_picker.load_disk_cache("agy", runner)
    assert loaded is not None
    assert loaded.choices_for("gemini-4-neon") == base_choices
    assert loaded.choices_for("orchestrator") == orch_choices

    # Changing runner size/mtime invalidates disk cache.
    runner.write_text("v2-updated", encoding="utf-8")
    os.utime(runner, None)
    assert _model_picker.load_disk_cache("agy", runner) is None

    adapter = asking_root.api.adapter
    monkeypatch.setattr(adapter, "session_plugin_commands", lambda: (command,))
    monkeypatch.setattr(
        _workflow, "resolve_runner_status", lambda *_args: (runner, None)
    )
    probe = AsyncMock(
        return_value=AcpResult(
            status="completed",
            config_choices=base_choices,
            model_choices=(
                ("gemini-4-neon", base_choices),
                ("orchestrator", orch_choices),
            ),
        )
    )
    monkeypatch.setattr(_model_picker, "run_prompt", probe)

    cold = (
        await adapter.dispatch_extension(
            "acp/models/read",
            {"sessionId": adapter.session_id, "command": "agy", "cacheOnly": True},
        )
    ).response
    assert isinstance(cold, AcpModelsReadResponse)
    assert cold.models == [] and cold.cached is False
    probe.assert_not_awaited()

    live = (
        await adapter.dispatch_extension(
            "acp/models/read",
            {"sessionId": adapter.session_id, "command": "agy", "refresh": True},
        )
    ).response
    assert isinstance(live, AcpModelsReadResponse)
    assert live.cached is False
    assert [m.value for m in live.models] == ["gemini-4-neon", "orchestrator"]
    assert [t.value for t in live.models[0].thought_levels] == ["low", "high"]
    assert live.models[1].thought_levels == []
    assert probe.await_count == 1
    assert probe.await_args is not None
    assert probe.await_args.args[0].probe_all_models is True

    cached = (
        await adapter.dispatch_extension(
            "acp/models/read",
            {"sessionId": adapter.session_id, "command": "agy", "cacheOnly": True},
        )
    ).response
    assert isinstance(cached, AcpModelsReadResponse)
    assert cached.cached is True
    assert len(cached.models) == 2
    assert probe.await_count == 1

    updated = (
        await adapter.dispatch_extension(
            "acp/models/update",
            {
                "sessionId": adapter.session_id,
                "command": "agy",
                "model": "gemini-4-neon",
                "thoughtLevel": "low",
            },
        )
    ).response
    assert isinstance(updated, AcpModelsUpdateResponse)
    assert updated.model == "gemini-4-neon"
    assert updated.thought_level == "low"
    assert "gemini-4-neon" in updated.summary

    direct = (
        await adapter.dispatch_extension(
            "acp/models/update",
            {
                "sessionId": adapter.session_id,
                "command": "agy",
                "query": "Orchestrator",
            },
        )
    ).response
    assert isinstance(direct, AcpModelsUpdateResponse)
    assert direct.model == "orchestrator"
    assert direct.thought_level is None

    reset = (
        await adapter.dispatch_extension(
            "acp/models/update",
            {"sessionId": adapter.session_id, "command": "agy", "reset": True},
        )
    ).response
    assert isinstance(reset, AcpModelsUpdateResponse)
    assert reset.model is None and reset.thought_level is None
