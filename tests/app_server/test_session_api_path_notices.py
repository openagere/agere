"""Target runtime notices reach clients as ``warning`` notifications, live and on reopen."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

from agere.app_server._session_api_path import _SubscriberQueue
from agere.app_server._session_api_session import ApiSessionState
from agere.app_server._session_backend_port import SessionBackendEvent
from agere.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from agere.app_server.events import ServerWarning
from agere_local_harness.agere._session_api_extensions import AgereSessionReadResponse
from agere_local_harness.session_api.app_server.session.models import (
    HistoryEntry,
    NoticeHistoryEntry,
    Page,
    Session,
    SessionState,
)
from agere_local_harness.session_api.app_server.session.procedures import (
    SessionReadResponse,
)

SESSION_ID = "session-1"


def _notice(
    entry_id: str,
    index: int,
    *,
    level: Literal["info", "warning", "error"] = "warning",
    message: str = "Tool left out",
    details: dict[str, Any] | None = None,
) -> NoticeHistoryEntry:
    return NoticeHistoryEntry(
        id=entry_id,
        index=index,
        turn_id="turn-1",
        generation_status="complete",
        created_at=10,
        updated_at=10,
        level=level,
        message=message,
        details=details,
    )


def _read_with(entries: list[HistoryEntry]) -> SessionReadResponse:
    return SessionReadResponse(
        state=SessionState(
            session=Session(
                id=SESSION_ID,
                root_session_id=SESSION_ID,
                title="Test",
                created_at=1,
                updated_at=1,
                status="waiting",
            ),
            history=Page(items=entries),
            turns=Page(items=[]),
        ),
        last_event_id="evt-1",
    )


def _state_with(entries: list[HistoryEntry]) -> ApiSessionState:
    state = ApiSessionState(SESSION_ID, (), inputs_from_history=True)
    state.reset(
        _read_with(entries),
        AgereSessionReadResponse(
            session_id=SESSION_ID, last_event_id="evt-1", extensions={}
        ),
    )
    return state


class _RecordingAdapter:
    def __init__(self) -> None:
        self.session_id = SESSION_ID
        self._event_id = 0
        self._mcp_apps = None
        self._plugin_owners = None
        self._translated_state = object()

    def _session_display_roots(self) -> tuple[str, ...]:
        return ()

    def _notice_event(self, event: Mapping[str, object]) -> Any:
        return UnifiedHarnessBackendAdapter._notice_event(cast(Any, self), event)

    async def _with_turn_start_effects(self, translated: Any) -> Any:
        for item in translated:
            yield item


def _queued_warnings(subscriber: _SubscriberQueue) -> list[ServerWarning]:
    warnings: list[ServerWarning] = []
    while not subscriber.queue.empty():
        item = subscriber.queue.get_nowait()
        if isinstance(item, SessionBackendEvent) and item.method == "warning":
            assert isinstance(item.event, ServerWarning)
            warnings.append(item.event)
    return warnings
