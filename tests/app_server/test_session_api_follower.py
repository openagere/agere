"""The Session follower's feed on the Session API path, over a real transport."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

import pytest

from agere.app_server._session_api_commands import SessionApiCommands
from agere.app_server._session_follower import (
    EndedTurn,
    FollowedSessionState,
    SessionFollowerConsumer,
)
from agere.app_server.models import PublicTurn, PublicTurnStatus
from agere_local_harness.agere import UnifiedHarnessSessionBackendHost
from agere_local_harness.agere._host import _core_config
from agere_local_harness.agere._runtime_config import LocalRuntimeAdapterConfig
from agere_local_harness.session_api.app_server.session.models import TextContentBlock
from agere_local_harness.session_api.app_server.session.procedures import (
    SubagentSession,
    TurnStartParams,
    TurnStartResponse,
)
from agere_local_harness.session_protocol import SessionStartParams
from tests.app_server._session_api_harness import use_answering_model

_TIMEOUT_S = 5


class _Recorder(SessionFollowerConsumer):
    def __init__(self) -> None:
        self.turn_ends: list[EndedTurn] = []
        self.resets = 0
        self.states: list[FollowedSessionState] = []
        self.changed = asyncio.Event()

    def turn_ended(self, ended: EndedTurn) -> None:
        self.turn_ends.append(ended)
        self.changed.set()

    def history_reset(self) -> None:
        self.resets += 1
        self.changed.set()

    def state_updated(self, state: FollowedSessionState) -> None:
        self.states.append(state)
        self.changed.set()


def _public_turn(turn: Any) -> PublicTurn:
    return PublicTurn(
        id=turn.id,
        session_id=turn.session_id,
        status=PublicTurnStatus(str(turn.status)),
        started_at=turn.started_at,
    )


class _StubAdapter:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._tool_bridge = None
        self._translated_state = None
        self._child_states: dict[str, Any] = {}
        self._event_id = 0
        self._events_subscribed = False
        self._metadata = None
        self._holding_announcements = 0
        self._held_announcements: list[Any] = []

    def _session_display_roots(self) -> tuple[Path, ...]:
        return ()

    def _observe_listed_children(self, items: Sequence[SubagentSession]) -> None:
        pass

    def _holding_announcements_for_update(self) -> AbstractContextManager[None]:
        return nullcontext()

    def _announcements_delivered(self) -> None:
        pass

    def _hold_undelivered_announcements(self) -> None:
        pass


async def _session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[UnifiedHarnessSessionBackendHost, SessionApiCommands]:
    use_answering_model(monkeypatch)
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)
    await commands.ensure_open()
    return host, commands


async def _run_turn(commands: SessionApiCommands, text: str) -> None:
    await commands.transport.request(
        "app_server/session/turn/start",
        TurnStartParams(
            session_id=commands.transport.session_id,
            message=[TextContentBlock(text=text)],
        ),
        TurnStartResponse,
    )


async def _until(recorder: _Recorder, count: int) -> None:
    async with asyncio.timeout(_TIMEOUT_S):
        while len(recorder.turn_ends) < count:
            recorder.changed.clear()
            await recorder.changed.wait()
