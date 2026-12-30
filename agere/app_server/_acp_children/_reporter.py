"""Native Main-session reporter and activity persistence helpers for ACP children."""

from __future__ import annotations

import json
import logging
from typing import Literal, Protocol

from pydantic import JsonValue, ValidationError

from agere.app_server._utils import now_ms
from agere.app_server.models import (
    CancelledEffectState,
    CompletedEffectState,
    EffectState,
    FailedEffectState,
    GenericEffectDetail,
    ImageContentBlock,
    InlineImageSource,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicError,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicReasoningEntry,
    PublicSessionState,
    RunningEffectState,
    SubagentEffectDetail,
    SubagentEffectInput,
    TextContentBlock,
    validate_history_entry,
)
from agere.utils.tool_presentation import (
    EffectCallDisplay,
    EffectResultDisplay,
    ToolEffectKind,
)

logger = logging.getLogger(__name__)

_ACP_RUN_OUTPUT_CHARS = 16_384
"""How much tool-activity text one ACP run's transcript row keeps."""
_MAX_PERSISTED_ACP_ACTIVITY_BYTES = 512_000
"""Upper bound on one child's serialized ``acp_activity`` payload."""


class AcpEffectHost(Protocol):
    """Narrow host interface used by :class:`AcpRunEffectReporter`."""

    @property
    def session_id(self) -> str: ...

    def publish_acp_effect(
        self, entry: PublicEffectEntry, previous: PublicEffectEntry | None = None
    ) -> None: ...

    async def record_host_effect(
        self, entry: PublicEffectEntry, state: EffectState
    ) -> None: ...

    async def record_acp_activity(self, child_id: str) -> None: ...


class AcpRunEffectReporter:
    """Publishes and persists the native Main-session subagent row for one ACP run."""

    def __init__(
        self, host: AcpEffectHost, *, turn_id: str, provider_label: str
    ) -> None:
        self._host = host
        self._turn_id = turn_id
        self._provider_label = provider_label
        self._entries: dict[str, PublicEffectEntry] = {}

    async def start(self, *, child_id: str, label: str, task: str, agent: str) -> None:
        ts = now_ms()
        entry = PublicEffectEntry(
            id=f"acp-run-{child_id}",
            session_id=self._host.session_id,
            turn_id=self._turn_id,
            created_at=ts,
            updated_at=ts,
            generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
            title=label,
            detail=SubagentEffectDetail(
                tool_name="acp.delegate",
                child_session_id=child_id,
                agent_name=self._provider_label,
                input=SubagentEffectInput(task=task, agent=agent),
                display=EffectCallDisplay(
                    summary=label,
                    verb="Running",
                    message=label,
                    settled_verb="Ran",
                    settled_message=label,
                    status_text=f"Running {label}",
                ),
            ),
            state=RunningEffectState(output_text=""),
        )
        self._entries[child_id] = entry
        self._host.publish_acp_effect(entry)

    async def tool(self, *, child_id: str, title: str) -> None:
        previous = self._entries.get(child_id)
        if previous is None or not isinstance(previous.state, RunningEffectState):
            return
        line = title.strip()
        if not line:
            return
        text = previous.state.output_text
        if text.removesuffix("\n").rsplit("\n", 1)[-1] == line:
            return
        next_text = (text + f"{line}\n")[-_ACP_RUN_OUTPUT_CHARS:]
        updated = previous.model_copy(
            update={
                "updated_at": now_ms(),
                "state": previous.state.model_copy(update={"output_text": next_text}),
            }
        )
        self._entries[child_id] = updated
        self._host.publish_acp_effect(updated, previous)

    async def finish(
        self,
        *,
        child_id: str,
        label: str,
        status: Literal["completed", "partial", "cancelled", "failed"],
        tool_calls: int,
        error: str | None = None,
    ) -> None:
        previous = self._entries.pop(child_id, None)
        if previous is None:
            return
        ts = now_ms()
        duration_ms = float(max(0, ts - previous.created_at))
        summary = label
        if tool_calls:
            summary += f" · {tool_calls} {'tool' if tool_calls == 1 else 'tools'}"
        if status == "completed":
            state: (
                RunningEffectState
                | CompletedEffectState
                | FailedEffectState
                | CancelledEffectState
            ) = CompletedEffectState(
                output_text="",
                duration_ms=duration_ms,
                display=EffectResultDisplay(success=True, verb="Ran", message=summary),
            )
        elif status in {"partial", "failed"}:
            partial = status == "partial"
            msg = error or ("Partial answer" if partial else "ACP delegation failed.")
            state = FailedEffectState(
                error=PublicError(
                    code="acp_partial" if partial else "acp_failed", message=msg
                ),
                output_text=msg,
                duration_ms=duration_ms,
                display=EffectResultDisplay(
                    success=False,
                    verb="Incomplete" if partial else "Failed",
                    message=label,
                ),
            )
        else:
            state = CancelledEffectState(
                reason="Cancelled",
                output_text="",
                duration_ms=duration_ms,
                display=EffectResultDisplay(
                    success=False, verb="Cancelled", message=summary
                ),
            )
        updated = previous.model_copy(
            update={
                "updated_at": ts,
                "generation_status": PublicEntryGenerationStatus.COMPLETED,
                "state": state,
            }
        )
        self._host.publish_acp_effect(updated, previous)
        try:
            await self._host.record_host_effect(updated, state)
        except Exception as exc:
            logger.warning(
                "Failed to persist ACP run effect %s (%s)",
                updated.id,
                type(exc).__name__,
            )
        try:
            await self._host.record_acp_activity(child_id)
        except Exception as exc:
            logger.warning(
                "Failed to persist ACP child activity %s (%s)",
                child_id,
                type(exc).__name__,
            )


def _activity_summary(entry: PublicHistoryEntry) -> PublicHistoryEntry | None:
    if isinstance(entry, PublicReasoningEntry) or entry.id.startswith((
        "acp-msg-",
        "acp-thought-",
    )):
        return None
    if not isinstance(entry, PublicEffectEntry):
        return entry
    state = entry.state
    if not isinstance(
        state, (CompletedEffectState, FailedEffectState, CancelledEffectState)
    ):
        return None
    # Tool titles, arguments, outputs and failure details can all include secrets.
    name = entry.detail.tool_name
    if name not in {
        "shell",
        "read_file",
        "web_fetch",
        "grep",
        "read",
        "search",
        "fetch",
        "execute",
        "think",
        "other",
    }:
        name = "other"
    detail = GenericEffectDetail(
        kind=ToolEffectKind.TOOL,
        tool_name=name,
        display=EffectCallDisplay(summary=name, status_text=name),
    )
    display = EffectResultDisplay(
        success=isinstance(state, CompletedEffectState),
        message=name,
        verb=state.status.title(),
    )
    if isinstance(state, CompletedEffectState):
        summary: EffectState = CompletedEffectState(
            display=display, duration_ms=state.duration_ms
        )
    elif isinstance(state, CancelledEffectState):
        summary = CancelledEffectState(
            reason="Cancelled", display=display, duration_ms=state.duration_ms
        )
    else:
        summary = FailedEffectState(
            error=PublicError(message="Tool failed"),
            display=display,
            duration_ms=state.duration_ms,
        )
    return entry.model_copy(update={"title": name, "detail": detail, "state": summary})


def filter_persisted_acp_activity(
    entries: list[PublicHistoryEntry],
) -> list[PublicHistoryEntry]:
    return [item for entry in entries if (item := _activity_summary(entry)) is not None]


def _encoded_size(rows: list[JsonValue]) -> int:
    return len(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode())


def _without_inline_images(entry: PublicHistoryEntry) -> PublicHistoryEntry:
    if not isinstance(entry, PublicMessageEntry):
        return entry
    changed = False
    blocks = []
    for block in entry.content:
        if isinstance(block, ImageContentBlock) and isinstance(
            block.attachment.source, InlineImageSource
        ):
            blocks.append(
                TextContentBlock(text=f"[image: {block.attachment.mime_type}]")
            )
            changed = True
        else:
            blocks.append(block)
    return entry.model_copy(update={"content": blocks}) if changed else entry


def dump_acp_activity(
    entries: list[PublicHistoryEntry],
    *,
    max_bytes: int = _MAX_PERSISTED_ACP_ACTIVITY_BYTES,
) -> list[JsonValue]:
    """Serialize persisted ACP activity entries within ``max_bytes``."""
    filtered = filter_persisted_acp_activity(entries)
    rows: list[JsonValue] = [
        entry.model_dump(mode="json", by_alias=True) for entry in filtered
    ]
    if _encoded_size(rows) <= max_bytes:
        return rows
    # Keep a suffix. Charge brackets once and one comma per additional row.
    rows = []
    remaining = max_bytes - 2
    for entry in reversed(filtered):
        row = _without_inline_images(entry).model_dump(mode="json", by_alias=True)
        remaining -= _encoded_size([row]) - 2 + bool(rows)
        if remaining < 0:
            break
        rows.append(row)
    rows.reverse()
    return rows


def restore_acp_activity(
    records: list[tuple[str, str, JsonValue]],
) -> dict[str, list[PublicHistoryEntry]]:
    """Restore completed ACP activity entries keyed by child session ID."""
    restored: dict[str, list[PublicHistoryEntry]] = {}
    for session_id, call_id, rows in records:
        if call_id != f"acp-run-{session_id}" or not isinstance(rows, list):
            continue
        for row in rows:
            try:
                entry = validate_history_entry(row)
            except ValidationError:
                continue
            if (
                entry.session_id == session_id
                and entry.id.startswith("acp-")
                and entry.generation_status == PublicEntryGenerationStatus.COMPLETED
            ):
                if (item := _activity_summary(entry)) is not None:
                    restored.setdefault(session_id, []).append(item)
    return restored


def merge_child_activity(
    state: PublicSessionState, activity: list[PublicHistoryEntry]
) -> PublicSessionState:
    """Merge live or restored ACP child activity into a session snapshot."""
    history = state.history or []
    committed_turns = {
        entry.turn_id
        for entry in history
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "assistant"
        and entry.turn_id is not None
    }
    filtered_activity = [
        entry
        for entry in activity
        if not (
            isinstance(entry, PublicMessageEntry)
            and entry.role == "assistant"
            and entry.id.startswith("acp-msg-")
            and entry.turn_id in committed_turns
        )
    ]
    native_ids = {entry.id for entry in history}
    combined: list[tuple[int, int, int, PublicHistoryEntry]] = [
        (entry.created_at, 0, idx, entry) for idx, entry in enumerate(history)
    ]
    for idx, entry in enumerate(filtered_activity):
        if entry.id not in native_ids:
            combined.append((entry.created_at, 1, idx, entry))
    combined.sort(key=lambda item: (item[0], item[1], item[2]))
    return state.model_copy(update={"history": [item[3] for item in combined]})


__all__ = [
    "AcpEffectHost",
    "AcpRunEffectReporter",
    "dump_acp_activity",
    "filter_persisted_acp_activity",
    "merge_child_activity",
    "restore_acp_activity",
]
