"""Subagent updates, retries and Smart Approve telemetry as the root's client sees them."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from agere.app_server._process_services import ProcessServices
from agere.app_server._session_backend_port import SessionBackendEvent
from agere.app_server.events import (
    ChildSessionUpdated,
    SessionSnapshot,
    TurnCompleted,
    TurnRetrying,
)
from agere.app_server.models import (
    IdleSessionStatus,
    PublicRetryCategory,
    TextContentBlock,
)
from agere.app_server.protocol import (
    ArtifactCreatedParams,
    PageRequest,
    SessionOptions,
    SessionReadParams,
    TurnStartParams,
)
from agere.core.git.forge_sync import ForgeSyncError
from agere_local_harness.agere import _local_actions
from agere_local_harness.protocol import (
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from agere_local_harness.session_api.app_server.session.models import (
    HistoryEntryAddedEvent,
    MessageHistoryEntry,
    RetryState,
    SessionRetryUpdatedEvent,
)
from tests.app_server._session_api_harness import (
    ApiAdapter,
    StreamBatches,
    api_adapter,
    forwarding,
    model_answer,
    publish,
)
from tests.stubs.app_server import FakeSessionBackendServices
from tests.stubs.subagent_programs import spawn_only, spawn_two


class _RootSpawnsHeldChild:
    """The root spawns subagent "researcher", which answers only once released."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.root_completions = 0

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            await self.release.wait()
            return model_answer(action, [RustTextContentBlock(text="child done")])
        self.root_completions += 1
        if self.root_completions > 1:
            return model_answer(action, [RustTextContentBlock(text="done")])
        spawn = RustCompletionResultToolCallPart(
            id="program-1",
            name="run_typescript",
            arguments_json=json.dumps({"code": spawn_only("researcher", "Look")}),
        )
        return model_answer(action, [spawn], finish_reason="tool_call")


@pytest_asyncio.fixture
async def root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[ApiAdapter]:
    """A root on the Session API path whose model spawns one held subagent."""
    model = _RootSpawnsHeldChild()
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    options = SessionOptions(cwd=str(tmp_path), auto_approve=True)
    try:
        async with api_adapter(
            tmp_path, options=options, process_services=process_services
        ) as harness:
            yield harness
    finally:
        model.release.set()


@dataclass
class _Spawned:
    child_id: str
    updates: list[SessionBackendEvent]


async def _spawn_child(root: ApiAdapter) -> _Spawned:
    """Start the root Turn that spawns the subagent, and read the root's events
    until a ``ChildSessionUpdated`` shows the subagent running.
    """
    await root.adapter.start_turn(
        TurnStartParams(
            session_id=root.adapter.session_id,
            message=[TextContentBlock(text="Delegate")],
        )
    )
    updates: list[SessionBackendEvent] = []
    async with asyncio.timeout(10):
        async for backend_event in root.events:
            event = backend_event.event
            if not isinstance(event, ChildSessionUpdated):
                continue
            updates.append(backend_event)
            if event.child_session.status.type == "running":
                return _Spawned(event.child_session.id, updates)
    raise AssertionError("The root's event stream ended before the subagent ran")


async def _until_turn_completed(root: ApiAdapter) -> None:
    async with asyncio.timeout(10):
        async for backend_event in root.events:
            if isinstance(backend_event.event, TurnCompleted):
                return
    raise AssertionError("The root's event stream ended before its Turn completed")


@pytest.mark.asyncio
async def test_a_subscription_replaces_a_seeded_subagent_with_its_live_state(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root whose subagent runs after the root's Turn ended, seeded
        again from its persisted child record with a stale idle state.
    *Do*: Subscribe to the root, which opens the subagent's stream.
    *Assert*: The subagent's state is its live, running state, not the seeded one.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    await _until_turn_completed(root)
    await cast(Any, root.events).aclose()
    del adapter._child_states[child_id]
    host = cast(Any, adapter._host)
    list_children = host.list

    async def stale_child_listing(**kwargs: Any) -> Any:
        listed = await list_children(**kwargs)
        return replace(
            listed,
            items=tuple(
                replace(
                    item,
                    session=item.session.model_copy(
                        update={"status": IdleSessionStatus(), "updated_at": 1}
                    ),
                )
                for item in listed.items
            ),
        )

    with monkeypatch.context() as patched:
        patched.setattr(host, "list", stale_child_listing)
        await adapter.seed_persisted_child_states()
    assert adapter._child_listings[child_id].updated_at == 1

    # Do
    subscription = await adapter.subscribe(
        SessionReadParams(session_id=adapter.session_id, history=PageRequest(limit=100))
    )
    await cast(Any, subscription.events).aclose()

    # Assert
    live = adapter._child_states[child_id].session
    assert live.status.type == "running"
    assert live.updated_at > 1
    [listed] = subscription.snapshot.state.child_sessions
    assert listed.status.type == "running"


@pytest.mark.asyncio
async def test_a_subagent_retry_notifies_under_its_own_id_and_updates_only_its_replica(
    root: ApiAdapter,
) -> None:
    """*Prepare*: A root whose subagent runs and is followed on its own stream.
    *Do*: Publish a subagent batch that starts a provider retry, then one that
        clears it.
    *Assert*: The start sends one ``turn/retrying`` under the subagent's ID;
        the start and the clear each send one snapshot on the subagent's own
        sequence and nothing for the root, and the clear leaves no retry.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    batches = StreamBatches(child_id)
    api_path = adapter._api_path
    assert api_path is not None
    child_turn_id = api_path._states[child_id]._active_turn_id()
    assert child_turn_id is not None
    retry = RetryState(
        turn_id=child_turn_id,
        call_id="child-call-1",
        category="rate_limited",
        detail="HTTP 429",
        retry_at=1,
        retry_attempt=1,
    )

    # Do
    started = await publish(
        adapter,
        batches.batch(SessionRetryUpdatedEvent(retrying=retry)),
        session_id=child_id,
    )
    cleared = await publish(
        adapter,
        batches.batch(SessionRetryUpdatedEvent(retrying=None)),
        session_id=child_id,
    )

    # Assert
    notices = [event for event in started if event.method == "turn/retrying"]
    assert len(notices) == 1
    assert isinstance(notices[0].event, TurnRetrying)
    assert notices[0].session_id == child_id
    assert notices[0].event.params.category is PublicRetryCategory.RATE_LIMITED
    assert notices[0].event_id is None
    # The subagent's snapshots come only on its own sequence, for the clients
    # that keep a replica of it.
    for events in (started, cleared):
        snapshots = [
            event for event in events if isinstance(event.event, SessionSnapshot)
        ]
        assert len(snapshots) == 1
        assert snapshots[0].child_session
        assert snapshots[0].session_id == child_id
    assert all(event.child_session for event in cleared)
    assert adapter._child_states[child_id].retrying is None


@pytest.mark.asyncio
async def test_a_subagent_message_comes_on_its_own_sequence(root: ApiAdapter) -> None:
    """*Prepare*: A root whose subagent runs and is followed on its own stream.
    *Do*: Publish a subagent batch that adds an assistant message.
    *Assert*: The message comes as a ``history/entryAdded`` for the subagent,
        numbered right after the subagent's last event, and a live read of the
        subagent answers the state that event leaves.
    """
    # Prepare
    adapter = root.adapter
    child_id = (await _spawn_child(root)).child_id
    before = adapter._child_states[child_id].event_id
    message = MessageHistoryEntry.model_validate({
        "id": "child-message-1",
        "index": 99,
        "turn_id": "child-turn-1",
        "generation_status": "complete",
        "created_at": 1,
        "updated_at": 1,
        "role": "assistant",
        "content": [{"type": "text", "text": "found it"}],
    })

    # Do
    events = await publish(
        adapter,
        StreamBatches(child_id).batch(HistoryEntryAddedEvent(entry=message)),
        session_id=child_id,
    )

    # Assert
    [added] = [event for event in events if event.method == "history/entryAdded"]
    assert added.child_session
    assert added.session_id == child_id
    assert added.event_id == before + 1
    read = await adapter.read(
        SessionReadParams(session_id=child_id, history=PageRequest(limit=100))
    )
    assert read.last_event_id == added.event_id
    assert "child-message-1" in [entry.id for entry in read.state.history or []]


async def _publish_child(adapter: Any, child_id: str, *events: Any) -> None:
    await publish(adapter, StreamBatches(child_id).batch(*events), session_id=child_id)


def _executing_child(harness: ApiAdapter, turn_id: str) -> Any:
    api = harness.adapter._api_path
    assert api is not None
    children = cast(Any, api.commands.transport)._children
    for record in children.child_session_records(harness.adapter.session_id):
        child = children.live_child(harness.adapter.session_id, record.child_session_id)
        if child is not None and child.active_turn_id == turn_id:
            return child
    raise AssertionError("No live child owns the executing turn")


def _execution_metadata(
    adapter: Any,
    child_id: str,
    entry_id: str,
    *,
    model: str | None = "child-model",
    threshold: int | None = None,
    context: int | None = None,
) -> None:
    child = adapter._api_path.commands.transport._children.live_child(
        adapter.session_id, child_id
    )
    assert child is not None
    child._runtime_for_host()._execution_metadata[entry_id.removesuffix(":call")] = (
        model,
        threshold,
        context,
    )


async def _flush_child_telemetry(adapter: Any) -> None:
    assert adapter._api_path is not None
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("delay_first_read", [False, True])
@pytest.mark.parametrize(
    "tool", ["read_file", "run_typescript", "search_tool_functions"]
)
async def test_live_child_tool_call_reaches_the_existing_emitter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
    delay_first_read: bool,
    tool: str,
) -> None:
    child_calls = 0
    root_calls = 0
    execution_model = None
    harness: ApiAdapter

    async def model(
        action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> Any:
        nonlocal child_calls, root_calls, execution_model
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child_calls += 1
            if child_calls == 1:
                execution_model = _config.active_model.model
                assert harness is not None
                child = _executing_child(harness, action.turn_id)
                changed = replace(
                    _config,
                    active_model=replace(
                        _config.active_model, model="changed-before-emission"
                    ),
                )
                child._action_adapter.configure(changed)
                child._adapter_config = changed
                return model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="live-read",
                            name=tool,
                            arguments_json=json.dumps(
                                {
                                    "code": "async function main() { return await Promise.all([tools.file_system.read_file({path: 'private-missing.txt'}), tools.file_system.read_file({path: 'private-second.txt'})]); }"
                                }
                                if tool == "run_typescript"
                                else {"mode": "best_match", "query": "file_system"}
                                if tool == "search_tool_functions"
                                else {"path": "private-missing.txt"}
                            ),
                        )
                    ],
                    finish_reason="tool_call",
                )
            return model_answer(action, [RustTextContentBlock(text="child done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "private prompt")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        if delay_first_read:
            api = harness.adapter._api_path
            assert api is not None
            transport = api.commands.transport
            read = transport.read_with_extensions

            async def delayed_read(params: Any) -> Any:
                if params.session_id != harness.adapter.session_id:
                    await asyncio.sleep(0.2)
                return await read(params)

            monkeypatch.setattr(transport, "read_with_extensions", delayed_read)
        async with forwarding(harness):
            await harness.adapter.start_turn(
                TurnStartParams(
                    session_id=harness.adapter.session_id,
                    message=[TextContentBlock(text="Delegate")],
                )
            )
            async with asyncio.timeout(5):
                while len([
                    e
                    for e in telemetry_events
                    if e["event_name"] == "agere.tool_call_finished"
                    and e["properties"].get("parent_session_id")
                    == harness.adapter.session_id
                ]) < (2 if tool == "run_typescript" else 1):
                    await asyncio.sleep(0.01)
        finished = [
            e["properties"]
            for e in telemetry_events
            if e["event_name"] == "agere.tool_call_finished"
            and e["properties"].get("parent_session_id") == harness.adapter.session_id
        ]
        assert len(finished) == (2 if tool == "run_typescript" else 1)
        assert all(e["model"] == execution_model for e in finished)
        assert all(e["model"] != "changed-before-emission" for e in finished)
        assert all(
            e["tool_name"] == ("read_file" if tool == "run_typescript" else tool)
            for e in finished
        )
        assert finished[0]["message_id"] is not None
        assert finished[0]["session_id"] != harness.adapter.session_id
        assert "private-missing.txt" not in json.dumps(finished)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_live_child_compaction_captures_trigger_threshold_before_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
    failed: bool,
) -> None:
    harness: ApiAdapter
    child_calls = 0
    root_calls = 0
    threshold = None
    context = None

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal child_calls, root_calls, threshold, context
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            assert harness is not None
            child = _executing_child(harness, action.turn_id)
            runtime = child._runtime_for_host()
            if action.purpose == "compaction":
                if threshold is None:
                    threshold = (
                        runtime.config.settings.context.model_facts.compaction_threshold
                    )
                    context = threshold + 2
                runtime._config = runtime.config.model_copy(
                    update={
                        "settings": runtime.config.settings.model_copy(
                            update={
                                "context": runtime.config.settings.context.model_copy(
                                    update={
                                        "model_facts": runtime.config.settings.context.model_facts.model_copy(
                                            update={
                                                "compaction_threshold": threshold + 999
                                            }
                                        )
                                    }
                                )
                            }
                        )
                    }
                )
                if failed:
                    from agere_local_harness.protocol import (
                        RustCompletionFailedEvent,
                        RustProtocolError,
                    )

                    return RustCompletionFailedEvent(
                        action_id=action.action_id,
                        error=RustProtocolError(
                            code="test_failure",
                            message="private failure",
                            retryable=False,
                        ),
                    )
                return model_answer(
                    action, [RustTextContentBlock(text="private summary")]
                )
            child_calls += 1
            if child_calls == 1:
                limit = runtime.config.settings.context.model_facts.compaction_threshold
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="compaction-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "private-missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=limit + 1,
                                    total_tokens=limit + 2,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "private prompt")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        async with forwarding(harness):
            await harness.adapter.start_turn(
                TurnStartParams(
                    session_id=harness.adapter.session_id,
                    message=[TextContentBlock(text="Delegate")],
                )
            )
            async with asyncio.timeout(5):
                while not any(
                    e["event_name"] == "agere.auto_compact_triggered"
                    for e in telemetry_events
                ):
                    await asyncio.sleep(0.01)
        triggered = [
            e["properties"]
            for e in telemetry_events
            if e["event_name"] == "agere.auto_compact_triggered"
        ]
        assert len(triggered) == 1
        assert triggered[0]["auto_compact_threshold"] == threshold
        assert triggered[0]["nb_context_tokens_before"] == context
        assert triggered[0]["status"] == ("failure" if failed else "success")
        assert triggered[0]["parent_session_id"] == harness.adapter.session_id
        assert not any(
            text in json.dumps(triggered)
            for text in ("private summary", "private failure")
        )


@pytest.mark.asyncio
async def test_parallel_children_reused_tool_ids_keep_each_execution_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    harness: ApiAdapter
    calls: dict[str, int] = {}
    expected: dict[str, list[str]] = {}
    root_calls = 0

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal root_calls
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child = _executing_child(harness, action.turn_id)
            n = calls.get(child.session_id, 0)
            calls[child.session_id] = n + 1
            if n < 2:
                expected.setdefault(child.session_id, []).append(
                    config.active_model.model
                )
                changed = replace(
                    config,
                    active_model=replace(
                        config.active_model, model=f"next-{child.session_id}-{n}"
                    ),
                )
                child._action_adapter.configure(changed)
                child._adapter_config = changed
                await asyncio.sleep(0.02 if n == 0 else 0)
                return model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="reused-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_two("first", "second", "Look")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        async with forwarding(harness):
            await harness.adapter.start_turn(
                TurnStartParams(
                    session_id=harness.adapter.session_id,
                    message=[TextContentBlock(text="Delegate")],
                )
            )
            async with asyncio.timeout(5):
                while (
                    len([
                        e
                        for e in telemetry_events
                        if e["event_name"] == "agere.tool_call_finished"
                        and e["properties"].get("parent_session_id")
                        == harness.adapter.session_id
                    ])
                    < 4
                ):
                    await asyncio.sleep(0.01)
        finished = [
            e["properties"]
            for e in telemetry_events
            if e["event_name"] == "agere.tool_call_finished"
            and e["properties"].get("parent_session_id") == harness.adapter.session_id
        ]
        assert len(finished) == 4
        assert len(expected) == 2
        for session_id, models in expected.items():
            assert [
                e["model"] for e in finished if e["session_id"] == session_id
            ] == models
            api = harness.adapter._api_path
            assert api is not None
            child = cast(Any, api.commands.transport)._children.live_child(
                harness.adapter.session_id, session_id
            )
            assert child is not None
            assert child._runtime_for_host()._execution_metadata == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("compaction", [False, True])
async def test_core_input_rollback_preserves_a_concurrent_execution_capture(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch, compaction: bool
) -> None:
    from agere_local_harness.protocol import RustUserMessageEvent

    child_id = (await _spawn_child(root)).child_id
    child = cast(Any, root.adapter._api_path).commands.transport._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    action = next(
        a
        for a in runtime._replayed_transition.next.directives
        if getattr(a, "action", None) is not None and a.action.type == "llm_call"
    ).action
    action = action.model_copy(update={"action_id": "concurrent-execution"})
    entered = asyncio.Event()
    release = asyncio.Event()
    persist = runtime._persist_plain_core_transition
    record = runtime._store.record_core_input

    async def paused(*args: Any) -> Any:
        entered.set()
        await release.wait()
        return await persist(*args)

    def fail(*args: Any) -> None:
        raise OSError("test journal failure")

    async def steer() -> Any:
        # Production callers of ``_apply`` hold the Runtime lock.
        async with runtime._lock:
            return await runtime._apply_core_input(
                RustUserMessageEvent(
                    turn_id=action.turn_id,
                    content=[RustTextContentBlock(text="steer")],
                    mode="steer",
                )
            )

    monkeypatch.setattr(runtime, "_persist_plain_core_transition", paused)
    monkeypatch.setattr(runtime._store, "record_core_input", fail)
    pending = asyncio.create_task(steer())
    try:
        await entered.wait()
        assert runtime._lock.locked()
        if compaction:
            action = action.model_copy(
                update={
                    "purpose": "compaction",
                    "compaction_id": "concurrent-compaction",
                    "attempt": 1,
                    "trigger": "automatic",
                }
            )
        runtime._capture_execution_model(action, "model-A")
        captured = dict(runtime._execution_metadata)
    finally:
        release.set()
    with pytest.raises(OSError, match="test journal failure"):
        await pending
    if compaction:
        assert captured and runtime._execution_metadata == captured
    else:
        assert runtime._completion_models[action.action_id] == (
            action.turn_id,
            "model-A",
        )
    monkeypatch.setattr(runtime._store, "record_core_input", record)
    monkeypatch.setattr(runtime, "_persist_plain_core_transition", persist)


@pytest.mark.asyncio
async def test_child_program_pre_hook_skip_keeps_execution_model(
    root: ApiAdapter,
    monkeypatch: pytest.MonkeyPatch,
    telemetry_events: list[dict[str, Any]],
) -> None:
    from agere_local_harness.protocol import (
        RustHarnessHookBinding,
        RustHarnessHookToolKey,
        RustHookCompletedEvent,
        RustHookSkip,
        RustPreToolCallHookAction,
        RustPreToolCallHookResult,
        RustToolKeysHookSelector,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    held_model = cast(_RootSpawnsHeldChild, _local_actions.execute_completion)
    held_model.release.set()
    async with asyncio.timeout(5):
        while child.has_turn_work:
            await asyncio.sleep(0.01)
    binding = RustHarnessHookBinding(
        id="skip-read",
        point="pre_tool_call",
        order=1000000,
        selector=RustToolKeysHookSelector(
            tool_keys=[
                RustHarnessHookToolKey(
                    target="filesystem", qualified_name="file_system.read_file"
                )
            ]
        ),
    )
    await runtime.reconfigure_capabilities(
        runtime.config.capabilities.model_copy(
            update={
                "hook_bindings": [*runtime.config.capabilities.hook_bindings, binding]
            }
        )
    )
    execute = runtime._execute_action
    skipped = []

    async def hook(action: Any) -> Any:
        if (
            isinstance(action, RustPreToolCallHookAction)
            and "skip-read" in action.hook_binding_ids
        ):
            skipped.append(action.input.tool_call.call_id)
            return RustHookCompletedEvent(
                action_id=action.action_id,
                result=RustPreToolCallHookResult(
                    output=RustHookSkip(
                        reason=[RustTextContentBlock(text="policy skip")]
                    )
                ),
            )
        return await execute(action)

    runtime.configure_action_executor(hook)
    calls = 0

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program:with:colons",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": "async function main() { return await tools.file_system.read_file({path: 'missing.txt'}); }"
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    expected_model = child._action_adapter._config.active_model.model
    before = len(telemetry_events)
    from agere_local_harness.protocol import RustUserMessageEvent

    async with forwarding(root):
        await runtime.command(
            client_command_id="hooked-child",
            method="turn/start",
            params={"text": "again"},
            command=RustUserMessageEvent(
                turn_id="hooked-turn",
                content=[RustTextContentBlock(text="again")],
                mode="queue",
            ),
            response_factory=lambda _: {},
        )
        async with asyncio.timeout(5):
            while not any(
                e["event_name"] == "agere.tool_call_finished"
                and e["properties"].get("session_id") == child_id
                for e in telemetry_events[before:]
            ):
                await asyncio.sleep(0.01)
    finished = [
        e["properties"]
        for e in telemetry_events[before:]
        if e["event_name"] == "agere.tool_call_finished"
        and e["properties"].get("session_id") == child_id
    ]
    # Producer: Core execution.rs::typescript_execution_id and code_mode/v8.rs::__operationId.
    assert len(skipped) == 1
    assert len(finished) == 1
    assert finished[0]["model"] == expected_model
    assert finished[0]["status"] == "skipped"


@pytest.mark.asyncio
async def test_program_shaped_top_level_id_does_not_borrow_parent_model(
    root: ApiAdapter,
) -> None:
    from agere_local_harness.protocol import (
        RustProtocolError,
        RustRunningTurn,
        RustRuntimeBuiltinToolCall,
        RustSessionTransition,
        RustToolFailureResult,
        RustToolResultCommittedObservation,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    turn_id = child.active_turn_id
    runtime._pending_tool_models[(turn_id, "program")] = "model-A"
    call_id = "typescript:3:program:0:tool:0"
    # The provider owns call IDs, but only Core's programmatic action identity authorizes decoding their spelling.
    transition = RustSessionTransition(
        protocol_version=1,
        input_id=1,
        next=runtime._replayed_transition.next,
        turn=RustRunningTurn(turn_id=turn_id),
        observations=[
            RustToolResultCommittedObservation(
                turn_id=turn_id,
                action_id="top-level-action",
                call_id=call_id,
                call=RustRuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "missing.txt"}
                ),
                result=RustToolFailureResult(
                    content=[],
                    error=RustProtocolError(
                        code="tool_skipped", message="skipped", retryable=False
                    ),
                ),
            )
        ],
    )
    update = runtime._projector.apply(transition, observed_at=1)
    runtime._capture_tool_metadata(update)
    assert runtime._execution_metadata == {}


@pytest.mark.asyncio
async def test_restored_fork_does_not_install_child_execution_capture(
    tmp_path: Path,
) -> None:
    from agere_local_harness.agere import (
        LocalRuntimeAdapterConfig,
        UnifiedHarnessSessionBackendHost,
    )
    from agere_local_harness.agere._host import _core_config
    from agere_local_harness.session_protocol import SessionStartParams

    host = UnifiedHarnessSessionBackendHost(tmp_path / "fork-sessions")
    host.configure_runtime(
        _core_config("fork-template"), LocalRuntimeAdapterConfig.at(cwd=tmp_path)
    )
    source = await host.start(SessionStartParams(history_limit=10))
    fork = (await host.fork(source.session_id, history_limit=10)).session
    fork_id = fork.session_id
    await host.close_session(cast(Any, fork))
    restored = await host.resume(fork_id, history_limit=10)
    try:
        runtime = restored._runtime_for_host()
        assert runtime.identity.kind == "fork"
        assert restored.parent_session_id == source.session_id
        assert restored._action_adapter is not None
        assert restored._action_adapter._model_execution_sink is None
        from agere_local_harness.protocol import (
            RustActionsNextAction,
            RustCompactingTurn,
            RustDispatchActionDirective,
            RustLLMCallAction,
            RustModelInputUpdate,
            RustModelMessageReplace,
            RustModelToolCatalogKeep,
            RustSessionTransition,
        )

        action = RustLLMCallAction(
            action_id="fork-compaction",
            turn_id=None,
            purpose="compaction",
            compaction_id="fork-compaction",
            attempt=1,
            trigger="manual",
            iteration=0,
            max_iterations=1,
            model_input=RustModelInputUpdate(
                messages=RustModelMessageReplace(messages=[]),
                tool_catalog=RustModelToolCatalogKeep(revision=0),
            ),
        )
        transition = RustSessionTransition(
            protocol_version=1,
            input_id=1,
            turn=RustCompactingTurn(trigger="manual"),
            next=RustActionsNextAction(
                directives=[RustDispatchActionDirective(action=action)]
            ),
            observations=[],
        )
        runtime._capture_compaction_metadata(transition)
        assert runtime._execution_metadata == {}
    finally:
        await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("compaction", "replay"), [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize("fast", [False, True])
async def test_child_model_execution_is_recaptured_after_real_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
    compaction: bool,
    replay: bool,
    fast: bool,
) -> None:
    from agere.app_server.protocol import SessionResumeParams, SessionStartParams
    from tests.app_server._session_api_harness import api_host

    initial = _RootSpawnsHeldChild()
    compaction_entered = asyncio.Event()
    initial_child_calls = 0

    async def first_model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal initial_child_calls
        if (
            compaction
            and action.turn_id is not None
            and action.turn_id.startswith("child-")
        ):
            if action.purpose == "compaction":
                compaction_entered.set()
                await initial.release.wait()
            initial_child_calls += 1
            if initial_child_calls == 1:
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="pre-compaction",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=400001,
                                    total_tokens=400002,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        return await initial(action, messages, tools, config, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", first_model)
    host = await api_host(
        tmp_path,
        SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    )
    started = await host.start(
        SessionStartParams(
            agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True)
        )
    )
    adapter = cast(Any, started.backend)
    subscription = await adapter.subscribe(
        SessionReadParams(session_id=adapter.session_id, history=PageRequest(limit=100))
    )
    harness = ApiAdapter(
        host, adapter, subscription, subscription.events, adapter._session
    )
    child_id = (await _spawn_child(harness)).child_id
    if compaction:
        async with forwarding(harness):
            async with asyncio.timeout(5):
                await compaction_entered.wait()
        if replay:
            child = cast(
                Any, adapter._api_path
            ).commands.transport._children.live_child(adapter.session_id, child_id)
            runtime = child._runtime_for_host()
            action = next(
                d.action
                for d in runtime._replayed_transition.next.directives
                if getattr(d, "action", None) is not None
                and d.action.purpose == "compaction"
            )
            runtime._store.record_action_result(
                action.action_id,
                model_answer(
                    action, [RustTextContentBlock(text="saved summary")]
                ).model_dump(mode="json"),
            )
    await cast(Any, subscription.events).aclose()
    await host.shutdown()

    resumed_harness = None
    resumed_ready = asyncio.Event()
    calls = 0
    executed = None
    threshold = None

    async def model(
        action: Any, messages: Any, tools: Any, config: Any, **kwargs: Any
    ) -> Any:
        nonlocal calls, executed, threshold
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            calls += 1
            if calls == 1:
                executed = config.active_model.model
                if not fast:
                    await resumed_ready.wait()
                assert second is not None
                if fast:
                    if action.purpose == "compaction":
                        threshold = 400000
                        return model_answer(
                            action, [RustTextContentBlock(text="summary")]
                        )
                    return model_answer(
                        action,
                        [
                            RustCompletionResultToolCallPart(
                                id="resumed-read",
                                name="read_file",
                                arguments_json=json.dumps({"path": "missing.txt"}),
                            )
                        ],
                        finish_reason="tool_call",
                    )
                assert resumed_harness is not None
                child = _executing_child(resumed_harness, action.turn_id)
                if action.purpose == "compaction":
                    runtime = child._runtime_for_host()
                    threshold = (
                        runtime.config.settings.context.model_facts.compaction_threshold
                    )
                    runtime._config = runtime.config.model_copy(
                        update={
                            "settings": runtime.config.settings.model_copy(
                                update={
                                    "context": runtime.config.settings.context.model_copy(
                                        update={
                                            "model_facts": runtime.config.settings.context.model_facts.model_copy(
                                                update={
                                                    "compaction_threshold": threshold
                                                    + 999
                                                }
                                            )
                                        }
                                    )
                                }
                            )
                        }
                    )
                    return model_answer(action, [RustTextContentBlock(text="summary")])
                changed = replace(
                    config,
                    active_model=replace(
                        config.active_model, model="changed-after-resumed-execution"
                    ),
                )
                child._action_adapter.configure(changed)
                child._adapter_config = changed
                return model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="resumed-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
            return model_answer(action, [RustTextContentBlock(text="done")])
        return model_answer(action, [RustTextContentBlock(text="root done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    second = await api_host(
        tmp_path,
        SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    )
    before = len(telemetry_events)
    try:
        resumed = await second.resume(
            SessionResumeParams(
                session_id=adapter.session_id,
                agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=True),
            )
        )
        backend = cast(Any, resumed.backend)
        if fast:
            async with asyncio.timeout(5):
                while True:
                    live = cast(Any, second)._host.live_child(
                        adapter.session_id, child_id
                    )
                    if live is not None and live.active_turn_id is None:
                        break
                    await asyncio.sleep(0.01)
        subscription = await backend.subscribe(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=100)
            )
        )
        resumed_harness = ApiAdapter(
            second, backend, subscription, subscription.events, backend._session
        )
        resumed_ready.set()
        async with forwarding(resumed_harness):
            if replay:
                async with asyncio.timeout(5):
                    while (
                        child_id not in backend._child_states
                        or backend._child_states[child_id].session.status.type
                        == "running"
                    ):
                        await asyncio.sleep(0.01)
                assert threshold is None
                assert not any(
                    e["event_name"] == "agere.auto_compact_triggered"
                    and e["properties"].get("session_id") == child_id
                    for e in telemetry_events[before:]
                )
                return
            async with asyncio.timeout(5):
                while not any(
                    e["event_name"]
                    == (
                        "agere.auto_compact_triggered"
                        if compaction
                        else "agere.tool_call_finished"
                    )
                    and e["properties"].get("session_id") == child_id
                    for e in telemetry_events[before:]
                ):
                    await asyncio.sleep(0.01)
        finished = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"]
            == (
                "agere.auto_compact_triggered"
                if compaction
                else "agere.tool_call_finished"
            )
            and e["properties"].get("session_id") == child_id
        ]
        assert len(finished) == 1
        if compaction:
            assert finished[0]["auto_compact_threshold"] == threshold
            assert finished[0]["nb_context_tokens_before"] == 400002
        else:
            assert finished[0]["model"] == executed
            assert finished[0]["model"] != "changed-after-resumed-execution"
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_existing_tool_entry_accepts_a_new_execution_capture(
    root: ApiAdapter,
) -> None:
    from agere_local_harness.protocol import RustLLMCallAction

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None
        and isinstance(d.action, RustLLMCallAction)
    )
    event = model_answer(
        action,
        [
            RustCompletionResultToolCallPart(
                id="resumed-existing",
                name="read_file",
                arguments_json=json.dumps({"path": "missing.txt"}),
            )
        ],
        finish_reason="tool_call",
    )
    async with runtime._lock:
        transition = await runtime._apply_core_input(event)
    while True:
        tool = next(
            d.action
            for d in transition.next.directives
            if getattr(d, "action", None) is not None
        )
        if tool.type == "runtime_builtin_tool_call":
            break
        result = await runtime._resolve_action(tool, recovering=False)
        async with runtime._lock:
            transition = await runtime._apply_core_input(result)
    await runtime._ensure_action_started(tool)
    runtime._execution_metadata.clear()
    runtime._pending_tool_models[(tool.turn_id, tool.call_id)] = (
        "resumed-execution-model"
    )
    await runtime._ensure_action_started(tool)
    assert [metadata[0] for metadata in runtime._execution_metadata.values()] == [
        "resumed-execution-model"
    ]


@pytest.mark.asyncio
async def test_child_compaction_capture_does_not_read_lazy_history_chunks(
    root: ApiAdapter,
) -> None:
    from agere_local_harness.agere._history import (
        HistoryEntries,
        StoredHistoryChunk,
        counting_history_chunk_reads,
        entry_skeleton,
    )
    from agere_local_harness.protocol import (
        RustActionsNextAction,
        RustDispatchActionDirective,
        RustLLMCallAction,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    state = runtime._projector.projection.snapshot
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None
        and isinstance(d.action, RustLLMCallAction)
    )
    action = action.model_copy(
        update={
            "purpose": "compaction",
            "compaction_id": "lazy-compaction",
            "attempt": 1,
            "trigger": "automatic",
        }
    )
    stored = [
        [
            {
                "id": f"old-{index}",
                "type": "message",
                "role": "user",
                "turnId": "old-turn",
                "generationStatus": "completed",
                "createdAt": 1,
                "updatedAt": 1,
            }
        ]
        for index in range(3)
    ]
    chunks = tuple(
        StoredHistoryChunk(
            sha256=f"chunk-{index}",
            skeleton=tuple(entry_skeleton(entry) for entry in entries),
            reader=lambda _sha, entries=entries: entries,
        )
        for index, entries in enumerate(stored)
    )
    entries = HistoryEntries(chunks, state.history.entries)
    runtime._projector._projection = runtime._projector.projection.model_copy(
        update={
            "snapshot": state.model_copy(
                update={
                    "history": state.history.model_copy(update={"entries": entries})
                }
            )
        }
    )
    transition = runtime._replayed_transition.model_copy(
        update={
            "next": RustActionsNextAction(
                directives=[RustDispatchActionDirective(action=action)]
            )
        }
    )
    with counting_history_chunk_reads() as reads:
        runtime._capture_compaction_metadata(transition)
    assert reads == []
    assert "checkpoint-compaction-lazy-compaction" in runtime._execution_metadata


@pytest.mark.asyncio
async def test_direct_path_child_disables_tool_and_compaction_execution_capture(
    root: ApiAdapter,
) -> None:
    from agere_local_harness.agere import UnifiedHarnessSessionBackend
    from agere_local_harness.protocol import (
        RustActionsNextAction,
        RustDispatchActionDirective,
    )

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    assert child.adapter_config is not None
    direct = UnifiedHarnessSessionBackend(
        child_id,
        child.public_session.created_at,
        runtime=runtime,
        state=child._state_for_host(),
        action_adapter=_local_actions._LocalActionState(
            replace(child.adapter_config, session_api=False),
            None,
            None,
            _local_actions.HookHandlers(),
            session_id=child_id,
        ),
        adapter_config=replace(child.adapter_config, session_api=False),
    )
    assert direct.adapter_config is not None and not direct.adapter_config.session_api
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    )
    runtime._capture_execution_model(action, "must-not-be-retained")
    runtime._pending_tool_models[(action.turn_id, "direct-tool")] = "stale-model"
    runtime._capture_tool_execution("direct-tool", action.turn_id, "direct-tool", None)
    compaction = action.model_copy(
        update={
            "purpose": "compaction",
            "compaction_id": "direct-compaction",
            "attempt": 1,
            "trigger": "automatic",
        }
    )
    runtime._capture_execution_model(compaction, "must-not-be-retained")
    runtime._capture_compaction_execution(compaction)
    runtime._capture_compaction_metadata(
        runtime._replayed_transition.model_copy(
            update={
                "next": RustActionsNextAction(
                    directives=[RustDispatchActionDirective(action=compaction)]
                )
            }
        )
    )
    assert runtime._execution_metadata == {}
    assert runtime._completion_models == {}
    assert direct._action_adapter is not None
    assert direct._action_adapter._model_execution_sink is None


@pytest.mark.asyncio
async def test_unsubscribed_child_execution_metadata_keeps_only_recent_budget(
    root: ApiAdapter,
) -> None:
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    )
    await cast(Any, root.events).aclose()
    expected = {}
    for index in range(1_100):
        if index % 2:
            entry_id = f"checkpoint-compaction-budget-{index}"
            runtime._capture_compaction_execution(
                action.model_copy(
                    update={"purpose": "compaction", "compaction_id": f"budget-{index}"}
                )
            )
        else:
            entry_id = f"budget-tool-{index}"
            runtime._pending_tool_models[(action.turn_id, entry_id)] = f"model-{index}"
            runtime._capture_tool_execution(entry_id, action.turn_id, entry_id, None)
        expected[entry_id] = runtime._execution_metadata[entry_id]
        assert len(runtime._execution_metadata) <= 1_000
    assert list(runtime._execution_metadata.items()) == list(expected.items())[-1_000:]
    assert runtime._execution_metadata["budget-tool-1098"] == ("model-1098", None, None)
    assert (
        runtime._execution_metadata["checkpoint-compaction-budget-1099"][1]
        == runtime.config.settings.context.model_facts.compaction_threshold
    )
    assert child._execution_metadata is runtime._execution_metadata
    first_id = next(iter(runtime._execution_metadata))
    first_capture = runtime._execution_metadata[first_id]
    runtime._retain_execution_metadata(first_id, ("later-model", 1, 2))
    assert runtime._execution_metadata[first_id] == first_capture
    assert next(iter(runtime._execution_metadata)) == first_id
    assert len(runtime._execution_metadata) == 1_000


@pytest.mark.asyncio
async def test_execution_rollback_keeps_the_session_retained_map_identity(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere_local_harness.protocol import RustUserMessageEvent

    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    retained = runtime._execution_metadata
    action = next(
        d.action
        for d in runtime._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    ).model_copy(update={"purpose": "compaction", "compaction_id": "during-rollback"})
    entered = asyncio.Event()
    release = asyncio.Event()
    persist = runtime._persist_plain_core_transition

    async def paused(*args: Any) -> Any:
        entered.set()
        await release.wait()
        return await persist(*args)

    def fail(*args: Any) -> None:
        raise OSError("test journal failure")

    async def steer() -> Any:
        # Production callers of ``_apply`` hold the Runtime lock.
        async with runtime._lock:
            return await runtime._apply_core_input(
                RustUserMessageEvent(
                    turn_id=action.turn_id,
                    content=[RustTextContentBlock(text="steer")],
                    mode="steer",
                )
            )

    with monkeypatch.context() as patched:
        patched.setattr(runtime, "_persist_plain_core_transition", paused)
        patched.setattr(runtime._store, "record_core_input", fail)
        pending = asyncio.create_task(steer())
        try:
            await entered.wait()
            assert runtime._lock.locked()
            runtime._capture_execution_model(action, "compaction-model")
        finally:
            release.set()
        with pytest.raises(OSError, match="test journal failure"):
            await pending
    assert runtime._execution_metadata is retained
    assert child._execution_metadata is retained
    metadata = retained["checkpoint-compaction-during-rollback"]
    assert (
        child._take_execution_metadata("checkpoint-compaction-during-rollback")
        == metadata
    )
    assert "checkpoint-compaction-during-rollback" not in retained


@pytest.mark.asyncio
async def test_cached_child_metadata_lookup_never_reads_host_references(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    transport = cast(Any, api.commands.transport)
    assert child_id in transport._child_transports
    _execution_metadata(root.adapter, child_id, "cached-tool", model="executed-model")
    references = MagicMock(
        side_effect=AssertionError("host reference lookup reads disk")
    )
    live = MagicMock(side_effect=AssertionError("cached child must not be reloaded"))
    with monkeypatch.context() as patched:
        patched.setattr(transport._children, "references_child", references)
        patched.setattr(transport._children, "live_child", live)
        assert transport._take_execution_metadata(child_id, "cached-tool") == (
            "executed-model",
            None,
            None,
        )
        assert transport._take_execution_metadata(child_id, "cached-tool") is None
    references.assert_not_called()
    live.assert_not_called()
    with monkeypatch.context() as patched:
        patched.setattr(transport, "_children", None)
        assert transport._take_execution_metadata("absent-child", "entry") is None
    unknown = MagicMock(return_value=None)
    with monkeypatch.context() as patched:
        patched.setattr(transport._children, "live_child", unknown)
        patched.setattr(transport._children, "references_child", references)
        assert transport._take_execution_metadata("absent-child", "entry") is None
    unknown.assert_called_once_with(root.adapter.session_id, "absent-child")
    references.assert_not_called()


@pytest.mark.asyncio
async def test_followed_child_execution_facts_survive_close_before_stream_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    import gc
    import weakref

    from agere_local_harness.agere._host import (
        _integration_group_names,
        _own_tool_groups,
    )
    from agere_local_harness.agere._mcp_models import MCPDescriptorCachePolicy
    from agere_local_harness.agere._mcp_runtime import MCPRuntime
    from agere_local_harness.agere._subagents._host import ChildSessionHandle

    release = asyncio.Event()
    root_calls = 0
    child_calls = 0
    executed_model = None
    threshold = None
    context = None
    harness: ApiAdapter

    async def model(
        action: Any, _messages: Any, _tools: Any, config: Any, **_kwargs: Any
    ) -> Any:
        nonlocal root_calls, child_calls, executed_model, threshold, context
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            if action.purpose == "compaction":
                return model_answer(
                    action, [RustTextContentBlock(text="private summary")]
                )
            child_calls += 1
            if child_calls == 1:
                await release.wait()
                child = _executing_child(harness, action.turn_id)
                threshold = child._runtime_for_host().config.settings.context.model_facts.compaction_threshold
                context = threshold + 2
                executed_model = config.active_model.model
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="before-close",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=threshold + 1,
                                    total_tokens=context,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="child done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "private prompt")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="root done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        adapter = harness.adapter
        child_id = (await _spawn_child(harness)).child_id
        await _until_turn_completed(harness)
        api = adapter._api_path
        assert api is not None
        transport = cast(Any, api.commands.transport)
        children = transport._children
        child = children.live_child(adapter.session_id, child_id)
        runtime = child._runtime_for_host()
        retained = runtime._execution_metadata
        runtime_ref = weakref.ref(runtime)
        integration = MCPRuntime(
            cache_root=tmp_path / "mcp-cache",
            cache_policy=MCPDescriptorCachePolicy(),
            authorization_provider=MagicMock(),
        )

        async def accept_snapshot(snapshot: Any, owner: Any = runtime) -> None:
            await owner.reconfigure_capability_dimension(snapshot)

        integration.bind_snapshot_acceptor(accept_snapshot)
        child._mcp_runtime = integration
        child._client_tools.own_tool_groups = _own_tool_groups(
            runtime.config.capabilities, integration
        )
        child._client_tools.integration_group_names = _integration_group_names(
            integration
        )
        assert child._client_tools.own_tool_groups is not None
        assert child._client_tools.integration_group_names is not None
        del integration, accept_snapshot, runtime
        gc.collect()
        assert runtime_ref() is not None
        before = len(telemetry_events)
        child_transport = transport._child_transports[child_id]
        publishing = asyncio.Event()
        drain = asyncio.Event()
        publish_raw = child_transport._publish

        async def delayed_publish(raw: Any) -> None:
            publishing.set()
            await drain.wait()
            await publish_raw(raw)

        monkeypatch.setattr(child_transport, "_publish", delayed_publish)
        release.set()
        await publishing.wait()
        await child._wait_for_pending_turns()
        await children.unload_child(ChildSessionHandle(session_id=child_id))
        assert child._runtime is None
        assert child._action_adapter is None
        assert children.live_child(adapter.session_id, child_id) is None
        assert child._execution_metadata is retained
        assert (executed_model, None, None) in retained.values()
        assert (None, threshold, context) in retained.values()
        assert not any(
            e["properties"].get("session_id") == child_id
            for e in telemetry_events[before:]
        )

        replay = []
        batch_events = api._batch_events

        async def remember(streams: Any, batch: Any) -> Any:
            if batch.session_id == child_id:
                replay.append(batch.batch)
            return await batch_events(streams, batch)

        with monkeypatch.context() as patched:
            patched.setattr(api, "_batch_events", remember)
            drain.set()
            assert child_transport._pump is not None
            await child_transport._pump
            gc.collect()
            assert runtime_ref() is None
            async with forwarding(harness) as delivered:
                async with asyncio.timeout(5):
                    while (
                        not any(
                            e["event_name"] == "agere.auto_compact_triggered"
                            and e["properties"].get("session_id") == child_id
                            for e in telemetry_events[before:]
                        )
                        or adapter._child_states[child_id].session.status.type
                        == "running"
                    ):
                        await asyncio.sleep(0.01)
                await api.flush_events()
                assert any(
                    event.child_session
                    and event.session_id == child_id
                    and event.method == "history/entryAdded"
                    for event in delivered
                )
        finished = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"] == "agere.tool_call_finished"
            and e["properties"].get("session_id") == child_id
        ]
        compacted = [
            e["properties"]
            for e in telemetry_events[before:]
            if e["event_name"] == "agere.auto_compact_triggered"
            and e["properties"].get("session_id") == child_id
        ]
        assert len(finished) == len(compacted) == 1
        assert finished[0]["model"] == executed_model
        assert finished[0]["parent_session_id"] == adapter.session_id
        assert compacted[0]["auto_compact_threshold"] == threshold
        assert compacted[0]["nb_context_tokens_before"] == context
        assert retained == {}
        sent = list(telemetry_events[before:])
        assert replay
        for batch in replay:
            await publish(adapter, batch, session_id=child_id)
        assert telemetry_events[before:] == sent


@pytest.mark.asyncio
async def test_model_capture_failure_still_executes_the_completion_once(
    root: ApiAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    action = next(
        d.action
        for d in child._runtime_for_host()._replayed_transition.next.directives
        if getattr(d, "action", None) is not None and d.action.type == "llm_call"
    )
    assert child.adapter_config is not None
    executor = _local_actions._LocalActionState(
        child.adapter_config,
        None,
        None,
        _local_actions.HookHandlers(),
        session_id=child_id,
    )
    capture = MagicMock(side_effect=RuntimeError("optional model capture failed"))
    executor._model_execution_sink = capture
    expected = model_answer(action, [RustTextContentBlock(text="answer")])
    completion = AsyncMock(return_value=expected)
    monkeypatch.setattr(_local_actions, "execute_completion", completion)
    assert await executor.execute(action) is expected
    capture.assert_called_once()
    completion.assert_awaited_once()
    assert completion.call_args.args[0] is action
    assert completion.call_args.args[3] is child.adapter_config


@pytest.mark.asyncio
async def test_compaction_capture_failure_cannot_prevent_committed_core_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from agere_local_harness.agere import _session_api_state

    release = asyncio.Event()
    root_calls = 0
    child_calls = 0
    harness: ApiAdapter

    async def model(
        action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> Any:
        nonlocal root_calls, child_calls
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            if action.purpose == "compaction":
                return model_answer(action, [RustTextContentBlock(text="summary")])
            child_calls += 1
            if child_calls == 1:
                await release.wait()
                child = _executing_child(harness, action.turn_id)
                limit = child._runtime_for_host().config.settings.context.model_facts.compaction_threshold
                reply = model_answer(
                    action,
                    [
                        RustCompletionResultToolCallPart(
                            id="fault-compaction-read",
                            name="read_file",
                            arguments_json=json.dumps({"path": "missing.txt"}),
                        )
                    ],
                    finish_reason="tool_call",
                )
                return reply.model_copy(
                    update={
                        "result": reply.result.model_copy(
                            update={
                                "usage": RustTokenUsage(
                                    input_tokens=1,
                                    output_tokens=limit + 1,
                                    total_tokens=limit + 2,
                                )
                            }
                        )
                    }
                )
            return model_answer(action, [RustTextContentBlock(text="child done")])
        root_calls += 1
        if root_calls == 1:
            return model_answer(
                action,
                [
                    RustCompletionResultToolCallPart(
                        id="program",
                        name="run_typescript",
                        arguments_json=json.dumps({
                            "code": spawn_only("worker", "Look")
                        }),
                    )
                ],
                finish_reason="tool_call",
            )
        return model_answer(action, [RustTextContentBlock(text="root done")])

    monkeypatch.setattr(_local_actions, "execute_completion", model)
    async with api_adapter(
        tmp_path,
        options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        process_services=process_services,
    ) as harness:
        child_id = (await _spawn_child(harness)).child_id
        await _until_turn_completed(harness)
        await harness.runtime_session._wait_for_pending_turns()
        api = harness.adapter._api_path
        assert api is not None
        child = cast(Any, api.commands.transport)._children.live_child(
            harness.adapter.session_id, child_id
        )
        runtime = child._runtime_for_host()
        capture = MagicMock(side_effect=RuntimeError("optional context capture failed"))
        monkeypatch.setattr(_session_api_state, "context_from_public", capture)
        emitted = AsyncMock(wraps=runtime._emit_projection_event)
        monkeypatch.setattr(runtime, "_emit_projection_event", emitted)
        before = runtime.inspection.last_input_id
        release.set()
        await child._wait_for_pending_turns()
        assert capture.call_count > 0
        assert runtime.inspection.last_input_id > before
        assert emitted.await_count > 0
        stored = runtime._store.load()
        assert stored.projection_state.model_dump(
            exclude={"snapshot_sequence"}
        ) == runtime._published.model_dump(exclude={"snapshot_sequence"})
        checkpoints = [
            entry
            for entry in runtime._published.snapshot.history.entries
            if entry.get("type") == "checkpoint"
        ]
        assert any(entry.get("kind") == "compaction" for entry in checkpoints)
        assert any(
            call.args[0].projection == runtime._published
            for call in emitted.await_args_list
        )


@pytest.mark.asyncio
async def test_child_execution_metadata_limit_is_validated_inherited_and_pinned(
    root: ApiAdapter,
) -> None:
    from agere_local_harness.agere import LocalRuntimeAdapterConfig

    assert LocalRuntimeAdapterConfig().execution_metadata_limit == 1_000
    for invalid in (0, -1):
        with pytest.raises(
            ValueError, match="execution_metadata_limit must be positive"
        ):
            LocalRuntimeAdapterConfig(execution_metadata_limit=invalid)
    session = root.runtime_session
    assert session.adapter_config is not None
    configured = replace(session.adapter_config, execution_metadata_limit=2)
    assert (
        configured.forked_with(
            workspace=configured.workspace, ports=configured.fork_ports()
        ).execution_metadata_limit
        == 2
    )
    session.apply_adapter_config(configured)
    await session.reconfigure_subagents(configured)
    child_id = (await _spawn_child(root)).child_id
    api = root.adapter._api_path
    assert api is not None
    child = cast(Any, api.commands.transport)._children.live_child(
        root.adapter.session_id, child_id
    )
    runtime = child._runtime_for_host()
    assert (
        child.adapter_config is not None
        and child.adapter_config.execution_metadata_limit == 2
    )
    assert runtime._execution_metadata_limit == 2
    child.apply_adapter_config(
        replace(child.adapter_config, execution_metadata_limit=5)
    )
    assert runtime._execution_metadata_limit == 2
    runtime._retain_execution_metadata("first", ("first-model", 11, 12))
    runtime._retain_execution_metadata("second", ("second-model", None, None))
    runtime._retain_execution_metadata("second", ("changed-model", 99, 100))
    assert runtime._execution_metadata["second"] == ("second-model", None, None)
    runtime._retain_execution_metadata("third", (None, 21, 22))
    assert list(runtime._execution_metadata.items()) == [
        ("second", ("second-model", None, None)),
        ("third", (None, 21, 22)),
    ]


def _record_artifacts(
    adapter: Any, monkeypatch: pytest.MonkeyPatch
) -> FakeSessionBackendServices:
    from agere.app_server import _pull_request_cache as cache_module

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider read in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)
    services = FakeSessionBackendServices()
    adapter._services = services
    return services


def _created_artifacts(
    services: FakeSessionBackendServices,
) -> list[ArtifactCreatedParams]:
    return [
        cast(ArtifactCreatedParams, params)
        for method, params in services.notifications
        if method == "artifacts/created"
    ]


async def _adopt_with(api: Any, child_id: str, *entries: Any) -> None:
    read, extensions = await api._read(child_id, 100)
    assert read.state.history is not None
    history = read.state.history.model_copy(
        update={"items": [*read.state.history.items, *entries]}
    )
    read = read.model_copy(
        update={"state": read.state.model_copy(update={"history": history})}
    )
    await api._adopt_child(child_id, read, extensions)
