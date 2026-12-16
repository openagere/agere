from __future__ import annotations

import asyncio
from collections.abc import Callable
import gc
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from agere.app_server._session_follower import (
    EndedTurn,
    FollowedSessionState,
    SessionFollowerConsumer,
)
from agere.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from agere.app_server.models import (
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    TextContentBlock,
)
from agere.app_server.protocol import TurnStartParams
from agere_local_harness.agere import _local_actions
from agere_local_harness.protocol import (
    RustCompletionSucceededEvent,
    RustLLMCallAction,
    RustTokenUsage,
)
from tests.stubs.local_sandbox import ScriptedModel
from tests.stubs.subagent_programs import spawn_only

pytestmark = pytest.mark.timeout(30)

_TIMEOUT_S = 10
_USAGE = RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)


class _Recorder(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.entries: list[PublicHistoryEntry] = []
        self.turn_ends: list[EndedTurn] = []
        self.resets = 0
        self.states: list[FollowedSessionState] = []
        self._changed = asyncio.Event()

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        self.entries.append(entry)
        self._changed.set()

    def turn_ended(self, ended: EndedTurn) -> None:
        self.turn_ends.append(ended)
        self._changed.set()

    def history_reset(self) -> None:
        self.resets += 1
        self._changed.set()

    def state_updated(self, state: FollowedSessionState) -> None:
        self.states.append(state)
        self._changed.set()

    async def wait_for(self, predicate: Callable[[], bool]) -> None:
        async def poll() -> None:
            while not predicate():
                self._changed.clear()
                if predicate():
                    return
                await self._changed.wait()

        await asyncio.wait_for(poll(), timeout=_TIMEOUT_S)

    def completed_assistant_texts(self) -> list[str]:
        return [
            entry.text
            for entry in self.entries
            if isinstance(entry, PublicMessageEntry)
            and entry.role == "assistant"
            and entry.generation_status is PublicEntryGenerationStatus.COMPLETED
        ]


def _live_ids(*types: type[object]) -> dict[type[object], set[int]]:
    gc.collect()
    objects = gc.get_objects()
    ids: dict[type[object], set[int]] = {t: set() for t in types}
    for obj in objects:
        obj_type = type(obj)
        if obj_type in ids:
            ids[obj_type].add(id(obj))
    del objects
    return ids


def _count_new(
    before: dict[type[object], set[int]], *types: type[object]
) -> dict[type[object], int]:
    after = _live_ids(*types)
    return {t: len(after[t] - before[t]) for t in types}


async def _start_turn(backend: UnifiedHarnessBackendAdapter, text: str) -> None:
    result = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if result.after_response is not None:
        result.after_response()


def _sse_answer(text: str) -> httpx.Response:

    chunk_text = json.dumps({
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "mistral-agere-cli-latest",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": None,
            }
        ],
    })
    chunk_done = json.dumps({
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "mistral-agere-cli-latest",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })
    body = f"data: {chunk_text}\n\ndata: {chunk_done}\n\ndata: [DONE]\n\n"
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8")
    )


def test_stale_widen_with_missing_after_id_does_not_emit_older_history() -> None:
    """When _report_unseen slices with after_id (widen) and after_id is absent
    from a stale reset snapshot, older pre-window history must not be emitted
    as live entries.
    """
    from types import SimpleNamespace

    from agere.app_server._session_api_follower import (
        PublicEntryGenerationStatus,
        SessionApiFeed,
    )

    def _entry(entry_id: str) -> Any:
        return SimpleNamespace(
            id=entry_id, generation_status=PublicEntryGenerationStatus.COMPLETED
        )

    commands = MagicMock()
    commands.transport.session_id = "sess-widen"
    feed = SessionApiFeed(
        "sess-widen",
        display_roots=lambda: (),
        public_turn=MagicMock(),
        start_path_stream=AsyncMock(),
        reset_path_state=AsyncMock(return_value=True),
    )
    reported_ids: list[str] = []
    follower = MagicMock()
    follower.report_entries.side_effect = lambda entries: reported_ids.extend(
        e.id for e in entries
    )
    feed._follower = follower

    # Prior window held only [e3, e4] (e1, e2 were older pre-window history).
    feed._ledger.reset([("e3", True), ("e4", True)])

    # Stale widen snapshot holds [e1, e2, e3] — missing tail e4.
    stale_state = MagicMock()
    stale_state.history = [_entry("e1"), _entry("e2"), _entry("e3")]
    stale_state.latest_turn_state = None
    stale_state.followed_state.return_value = MagicMock()

    feed.on_path_state_reset(
        stale_state, keep_reported=True, report_unseen=True, unseen_after_id="e4"
    )
    assert reported_ids == []


def _use_running_child_model(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> asyncio.Event:
    child_started = asyncio.Event()
    model = ScriptedModel({
        "SPAWN_CHILD": [("run_typescript", {"code": spawn_only(name, "CHILD_TASK")})]
    })

    async def complete(
        action: RustLLMCallAction,
        messages: list[Any],
        tools: object,
        config: object,
        **kwargs: Any,
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child_started.set()
            # Keep the child resumable: shutdown cancels this unfinished call.
            await asyncio.Future[None]()
        return await model(action, messages, tools, config, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", complete)
    return child_started


async def _drain(events: Any) -> None:
    async for _event in events:
        pass
