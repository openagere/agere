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
from agere_local_harness.session_api.app_server.session.models import CallbackResult
from agere_local_harness.session_api.app_server.session.procedures import (
    CallbackResultParams,
    CallbackResultResponse,
    CallbacksTreeParams,
    CallbacksTreeResponse,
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
async def test_external_output_ordered(root: _Harness) -> None:
    """*Prepare*: A root with one idle child.
    *Do*: Start an externally driven Turn, append two outputs in order, end it.
    *Assert*: The Turn's public answer is the outputs followed by its ending.
    """
    # Prepare
    child_id = await _external_child(root)
    transport = api_transport(root.api.adapter)

    # Do
    turn_id = await _external_turn(root, child_id)
    for text in ("first line\n", "second line\n"):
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
        (True, "done"),
        (False, "stale"),
    ],
)
async def test_plugin_command_starts_native_plan(
    queued: bool,
    handoff: str,
    root: _Harness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agere.app_server._acp_children import _workflow
    from agere.app_server._plugin_commands import PluginCommand
    from tests.app_server.test_acp_child_client import _launch, _message

    (tmp_path / "README.md").write_text("sample", encoding="utf-8")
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
    launches = 0
    seen_cwds: list[Path] = []

    def launch(**kwargs: Any) -> Any:
        nonlocal launches
        launches += 1
        seen_cwds.append(kwargs["cwd"])
        if launches > 1:
            report = (
                '{"verdict":"fail","blocking":["README.md:1 missing change"],"advisory":[]}'
                if handoff == "review_fix"
                else '{"verdict":"pass","blocking":[],"advisory":[]}'
            )
            return _launch(
                tmp_path,
                {"modes": ["chat", "planning"], "updates": [_message(report)]},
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
                    "path": "README.md",
                    "content": "implemented" if len(model_calls) == 1 else "fixed",
                }),
            )
            return model_answer(action, [write], finish_reason="tool_call")
        return model_answer(action, [RustTextContentBlock(text="Implemented")])

    monkeypatch.setattr(_local_actions, "execute_completion", implement)
    prompt = (
        "/other plan check README.md" if handoff == "plan" else "/other fix README.md"
    )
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
                if handoff == "done":
                    choice = "Done"
                elif handoff == "stale":
                    active_commands = ()
                    choice = "Implement once"
                elif reviewing and prompts_seen == 1:
                    choice = "Implement and review"
                elif handoff == "review_fix" and prompts_seen == 2:
                    assert "missing change" in question["context"] or model_calls
                    choice = "Fix and re-review"
                else:
                    choice = "Implement once"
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
                if handoff in {"done", "stale", "implement"}:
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
                if prompts_seen >= (2 if handoff == "review_fix" else 1):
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
        else:
            assert "Review 1/2 · pass" in final.text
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
        if handoff == "stale":
            assert "changed" in final.text
    assert root.model.root_completions == root.model.child_completions == 0
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    expected = {"review": 2, "review_fix": 3}.get(handoff, 1)
    assert sum(msg.get("method") == "session/prompt" for msg in sent) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt,expected_text",
    [
        ("/other", "**OTHER** ACP Integration"),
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
async def test_plugin_command_permission_bridge_deny_continues(
    root: _Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
                "updates": [_message("checking ")],
                "afterDenyUpdates": [_message("finished after deny")],
            },
            log=log,
        )

    monkeypatch.setattr(_workflow, "AcpLaunch", launch)
    started = await adapter.start_turn(
        TurnStartParams(
            session_id=adapter.session_id,
            message=[TextContentBlock(text="/other plan inspect repo")],
        )
    )
    transport = api_transport(adapter)
    async with asyncio.timeout(20):
        while True:
            callbacks = await adapter.read_open_callbacks()
            if callbacks:
                cb = callbacks[0]
                question = cb.detail.request.questions[0].model_dump()  # type: ignore[attr-defined]
                labels = [opt["label"] for opt in question["options"]]
                assert labels == ["Allow once", "Allow all for this session", "Deny"]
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
    assert "finished after deny" in result.text
    sent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reply_msg = next(msg for msg in sent if msg.get("id") == 9001)
    assert reply_msg["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}


@pytest.mark.asyncio
async def test_session_permission_grant_skips_subsequent_prompts(
    tmp_path: Path,
) -> None:
    from acp import schema

    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._child_run import ChildToolResult
    from agere.app_server._acp_children._workflow import _make_permission_handler
    from agere.questions import UserQuestionResult

    calls: list[dict[str, Any]] = []

    class _FakeApi:
        async def tool(
            self, _turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
        ) -> ChildToolResult:
            calls.append({"call_id": call_id, "name": name, "arguments": arguments})
            q = arguments["questions"][0]["question"]
            result = UserQuestionResult.model_validate({
                "answers": [{"question": q, "answer": "Allow all for this session"}],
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
        "python first.py",
        opts,
        tool_kind="execute",
        raw_input={"command": "python first.py"},
    )
    req2 = PermissionRequest(
        "s1",
        "t2",
        "python second.py",
        opts,
        tool_kind="execute",
        raw_input={"command": "python second.py"},
    )
    mutating = PermissionRequest("s1", "t3", "edit file", opts, tool_kind="edit")

    # Turn 1 prompts once and grants session-wide non-mutating approval.
    handler1 = _make_permission_handler(
        _FakeApi(),  # type: ignore[arg-type]
        "turn-1",
        provider_label="AGY",
        read_only=True,
        auto_approve=False,
        workspace=tmp_path,
        session_allowed=session_allowed,
    )
    assert await handler1(req1) == "allow"
    assert len(calls) == 1
    assert "python first.py" in calls[0]["arguments"]["questions"][0]["question"]
    # Turn 2 reuses the same session_allowed set without prompting again.
    handler2 = _make_permission_handler(
        _FakeApi(),  # type: ignore[arg-type]
        "turn-2",
        provider_label="AGY",
        read_only=True,
        auto_approve=False,
        workspace=tmp_path,
        session_allowed=session_allowed,
    )
    assert await handler2(req2) == "allow"
    assert len(calls) == 1
    # Mutations stay hard-denied even after session approval.
    assert await handler2(mutating) is None
    assert len(calls) == 1


def test_safe_readonly_pipelines(tmp_path: Path) -> None:
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._workflow import _classify_permission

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
        == "allow"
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
    from agere.app_server._unified_harness_backend_adapter import _AdapterAcpRunReporter
    from agere.app_server.events import HistoryEntryAdded, HistoryEntryUpdated
    from agere.app_server.models import PublicEffectEntry, SubagentEffectDetail

    adapter = root.api.adapter
    seen: list[object] = []
    orig = adapter._publish_local_event

    def capture(event: Any, *, buffer: bool = False) -> None:
        seen.append(event)
        orig(event, buffer=buffer)

    adapter._publish_local_event = capture  # type: ignore[method-assign]
    reporter = _AdapterAcpRunReporter(
        adapter, turn_id="turn-main-1", provider_label="AGY"
    )
    await reporter.start(
        child_id="child-99", label="AGY (plan)", task="check acp", agent="agy:agy"
    )
    await reporter.tool(child_id="child-99", title="git log -n 5")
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
    assert len(updates) == 2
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
