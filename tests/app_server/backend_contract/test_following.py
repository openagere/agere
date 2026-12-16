from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from typing import Any

import httpx
import pytest
import respx

from agere.app_server._session_api_follower import SessionApiFeed
from agere.app_server._session_follower import (
    EndedTurn,
    FollowedSessionState,
    RuntimeSessionFeed,
    SessionFollowerConsumer,
)
from agere.app_server.models import (
    PublicCheckpointEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
)
from agere.app_server.protocol import SessionReadParams
from agere.app_server.session import AppServerSession
from agere_local_harness.session_protocol import (
    SessionReadParams as HarnessSessionReadParams,
)

pytestmark = pytest.mark.both_paths

_TIMEOUT_S = 10


class _Recorder(SessionFollowerConsumer):
    """Everything a consumer hears, with a way to wait for Turn ends."""

    def __init__(self) -> None:
        self.entries: list[PublicHistoryEntry] = []
        self.turn_ends: list[EndedTurn] = []
        self.resets = 0
        self.states: list[FollowedSessionState] = []
        self._changed = asyncio.Event()

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        self.entries.append(entry)
        self._wake()

    def turn_ended(self, ended: EndedTurn) -> None:
        self.turn_ends.append(ended)
        self._wake()

    def history_reset(self) -> None:
        self.resets += 1
        self._wake()

    def state_updated(self, state: FollowedSessionState) -> None:
        self.states.append(state)
        self._wake()

    async def wait_for(self, done: Callable[[], bool]) -> None:
        async def wait() -> None:
            while not done():
                changed = self._changed
                await changed.wait()

        await asyncio.wait_for(wait(), timeout=_TIMEOUT_S)

    def completed(self) -> list[PublicHistoryEntry]:
        return [
            entry
            for entry in self.entries
            if entry.generation_status is PublicEntryGenerationStatus.COMPLETED
        ]

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()


class _Failing(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.calls = 0

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        self.calls += 1
        raise RuntimeError("consumer failed on an entry")

    def turn_ended(self, ended: EndedTurn) -> None:
        self.calls += 1
        raise RuntimeError("consumer failed on a Turn end")


def _texts(entries: list[PublicHistoryEntry], role: str) -> list[str]:
    return [
        entry.text
        for entry in entries
        if isinstance(entry, PublicMessageEntry) and entry.role == role
    ]


@pytest.mark.asyncio
async def test_two_subscriptions_hear_each_update_once(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A session its client follows, and a second subscription to it.
    *Do*: Run one Turn.
    *Assert*: The follower reports each entry and the Turn end once.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Hello")
    )
    session = backend_contract_session
    (backend,) = opened_backends
    recorder = _Recorder()
    backend.session_follower.add_consumer(recorder)
    second = await backend.subscribe(SessionReadParams(session_id=session.session_id))

    async def drain() -> None:
        async for _event in second.events:
            pass

    draining = asyncio.create_task(drain())
    try:
        # Do
        _ = [event async for event in session.act("Hi")]
        await recorder.wait_for(lambda: bool(recorder.turn_ends))
    finally:
        draining.cancel()
        with contextlib.suppress(BaseException):
            await draining

    # Assert
    reported = [(entry.id, entry.generation_status) for entry in recorder.entries]
    assert len(reported) == len(set(reported))
    assert _texts(recorder.completed(), "assistant") == ["Hello"]
    assert len(recorder.turn_ends) == 1


@pytest.mark.asyncio
async def test_a_compaction_checkpoint_is_reported(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A session with one Turn.
    *Do*: Compact it.
    *Assert*: The follower reports the completed compaction checkpoint.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Before compaction"),
            backend_contract_mistral_response("<summary>First turn</summary>"),
        ]
    )
    session = backend_contract_persistent_session
    (backend,) = opened_backends
    recorder = _Recorder()
    backend.session_follower.add_consumer(recorder)
    _ = [event async for event in session.act("first question")]

    def compacted() -> bool:
        return any(
            isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
            for entry in recorder.completed()
        )

    # Do
    await session.compact()
    await recorder.wait_for(compacted)

    # Assert
    checkpoints = [
        entry.id
        for entry in recorder.completed()
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
    ]
    assert len(checkpoints) == 1


@pytest.mark.asyncio
async def test_a_turn_a_queued_turn_follows_is_reported_ended(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A running Turn, and a prompt queued behind it.
    *Do*: Let the running Turn end, so the queued one starts right away.
    *Assert*: The follower reports both Turns ended, each once.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "first", started=started, release=release
            ),
            backend_contract_mistral_response("second"),
        ]
    )
    session = backend_contract_session
    (backend,) = opened_backends
    recorder = _Recorder()
    backend.session_follower.add_consumer(recorder)
    await session.enqueue("first")
    await asyncio.wait_for(started.wait(), timeout=_TIMEOUT_S)
    await session.enqueue("second")

    # Do
    release.set()
    await recorder.wait_for(lambda: len(recorder.turn_ends) >= 2)

    # Assert
    turn_ids = [ended.turn_id for ended in recorder.turn_ends]
    assert len(turn_ids) == 2
    assert len(set(turn_ids)) == 2
    assert _texts(recorder.completed(), "assistant") == ["first", "second"]


@pytest.mark.asyncio
async def test_an_in_place_rewind_resets_the_history(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A session with two Turns.
    *Do*: Rewind in place to the second, then run another Turn.
    *Assert*: The follower reports one history reset, then the new Turn's
    entries and end.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    (backend,) = opened_backends
    recorder = _Recorder()
    backend.session_follower.add_consumer(recorder)
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)

    # Do
    await session.resources.sessions.rewind("u-2", restore_files=False, inplace=True)
    await recorder.wait_for(lambda: recorder.resets > 0)
    reported_before = len(recorder.entries)
    _ = [event async for event in session.act("Third", client_message_id="u-3")]
    await recorder.wait_for(lambda: len(recorder.turn_ends) == 3)

    # Assert
    assert recorder.resets == 1
    after_rewind = [
        entry
        for entry in recorder.entries[reported_before:]
        if entry.generation_status is PublicEntryGenerationStatus.COMPLETED
    ]
    assert _texts(after_rewind, "user") == ["Third"]
    assert _texts(after_rewind, "assistant") == ["answer"]


@pytest.mark.asyncio
async def test_a_failing_consumer_breaks_neither_the_follower_nor_the_stream(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A consumer that raises on every call, registered first.
    *Do*: Run two Turns.
    *Assert*: The client hears both answers, and the next consumer every Turn end.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("one"),
            backend_contract_mistral_response("two"),
        ]
    )
    session = backend_contract_session
    (backend,) = opened_backends
    failing = _Failing()
    recorder = _Recorder()
    backend.session_follower.add_consumer(failing)
    backend.session_follower.add_consumer(recorder)

    # Do
    _ = [event async for event in session.act("first")]
    _ = [event async for event in session.act("second")]
    await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)

    # Assert
    assert failing.calls > 0
    assert _texts(list(session.history), "assistant") == ["one", "two"]
    assert _texts(recorder.completed(), "assistant") == ["one", "two"]


class _HeldFeeds:
    """Holds one feed method of both runtime paths until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        for feed_class in (RuntimeSessionFeed, SessionApiFeed):
            original = getattr(feed_class, method)

            async def held(feed: Any, *args: Any, _original: Any = original) -> None:
                self.held.set()
                await self.release.wait()
                await _original(feed, *args)

            monkeypatch.setattr(feed_class, method, held)


async def _until_turn_ended(backend: Any) -> None:
    async def wait() -> None:
        while True:
            read = await backend._session.read(
                HarnessSessionReadParams(session_id=backend.session_id, history_limit=1)
            )
            latest = read.snapshot.state.latest_turn
            if latest is not None and latest.status != "in_progress":
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout=_TIMEOUT_S)


@pytest.mark.asyncio
async def test_a_rewind_answers_before_the_follower_reconciles(
    monkeypatch: pytest.MonkeyPatch,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A session with two Turns, whose follower's reconciliation
    after a rewind waits until released.
    *Do*: Rewind in place to the second Turn, then release the follower.
    *Assert*: The rewind answers while the follower still waits; the follower
    then reports one history reset.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    (backend,) = opened_backends
    recorder = _Recorder()
    backend.session_follower.add_consumer(recorder)
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    await recorder.wait_for(lambda: len(recorder.turn_ends) == 2)
    held = _HeldFeeds(monkeypatch, "history_rewound")

    # Do
    try:
        await asyncio.wait_for(
            session.resources.sessions.rewind("u-2", restore_files=False, inplace=True),
            timeout=_TIMEOUT_S,
        )
        still_reconciling = not held.release.is_set() and held.held.is_set()
    finally:
        held.release.set()
    await recorder.wait_for(lambda: recorder.resets > 0)

    # Assert
    assert still_reconciling
    assert recorder.resets == 1


@pytest.mark.asyncio
async def test_a_turn_reports_the_session_running_then_idle(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A session its client follows.
    *Do*: Run one Turn the model answers with text.
    *Assert*: The follower reports the session running, then idle with no
    open callback.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Hello")
    )
    session = backend_contract_session
    (backend,) = opened_backends
    recorder = _Recorder()
    backend.session_follower.add_consumer(recorder)

    # Do
    _ = [event async for event in session.act("Hi")]
    await recorder.wait_for(
        lambda: (
            bool(recorder.turn_ends)
            and bool(recorder.states)
            and recorder.states[-1].status == "idle"
        )
    )

    # Assert
    assert "running" in [state.status for state in recorder.states]
    assert recorder.states[-1] == FollowedSessionState(
        status="idle", open_callback_ids=frozenset()
    )
