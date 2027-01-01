"""Ephemeral activity and structured live entries for one ACP child turn."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import time
from typing import Literal

from agere.app_server._acp_children._acp_client import AcpUpdate
from agere.app_server._utils import now_ms
from agere.app_server.models import (
    CancelledEffectState,
    ChildProgress,
    ChildToolActivity,
    CompletedEffectState,
    EffectDetail,
    EffectState,
    FailedEffectState,
    FileReadEffectDetail,
    FileReadEffectInput,
    FileSearchEffectDetail,
    FileSearchEffectInput,
    GenericEffectDetail,
    ImageAttachment,
    ImageContentBlock,
    InlineImageSource,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicError,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicReasoningEntry,
    RunningEffectState,
    ShellEffectDetail,
    ShellEffectInput,
    TextContentBlock,
    WebFetchEffectDetail,
    WebFetchEffectInput,
)
from agere.utils.tool_presentation import (
    EffectCallDisplay,
    EffectResultDisplay,
    ToolEffectKind,
)

type PublishProgress = Callable[[str, str, ChildProgress | None], Awaitable[None]]
type PublishActivity = Callable[[str, str, list[PublicHistoryEntry]], Awaitable[None]]

_MAX_TOOLS = 256
_PUBLISH_INTERVAL_S = 0.05
_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_TOOL_VERBS: dict[str, tuple[str, str]] = {
    "read": ("Reading", "Read"),
    "search": ("Searching", "Searched"),
    "execute": ("Running", "Ran"),
    "fetch": ("Fetching", "Fetched"),
    "edit": ("Editing", "Edited"),
    "delete": ("Deleting", "Deleted"),
    "move": ("Moving", "Moved"),
    "think": ("Thinking", "Thought"),
    "switch_mode": ("Switching", "Switched"),
}


def _extract_command(raw_input: object, title: str) -> str:
    if isinstance(raw_input, str) and raw_input.strip():
        return raw_input.strip()
    if isinstance(raw_input, dict):
        for key in ("command", "cmd", "CommandLine", "command_line"):
            value = raw_input.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return title.strip()


def _extract_path(raw_input: object, locations: tuple[str, ...]) -> str:
    if locations:
        return locations[0]
    if isinstance(raw_input, dict):
        for key in ("file_path", "filePath", "path"):
            value = raw_input.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _extract_pattern(raw_input: object, title: str) -> str:
    if isinstance(raw_input, dict):
        for key in ("pattern", "query", "glob", "regex"):
            value = raw_input.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return title.strip()


def _extract_url(raw_input: object) -> str:
    if isinstance(raw_input, dict):
        value = raw_input.get("url")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _tool_detail(
    *, tool_kind: str, title: str, raw_input: object, locations: tuple[str, ...]
) -> tuple[str, EffectDetail]:
    running_verb, settled_verb = _TOOL_VERBS.get(tool_kind, ("Running", "Ran"))
    label = title.strip() or tool_kind.replace("_", " ").title()
    call_display = EffectCallDisplay(
        summary=label,
        verb=running_verb,
        message=label,
        settled_verb=settled_verb,
        settled_message=label,
        status_text=f"{running_verb} {label}",
    )
    if tool_kind == "execute":
        command = _extract_command(raw_input, label)
        detail: EffectDetail = ShellEffectDetail(
            tool_name="shell",
            input=ShellEffectInput(command=command),
            display=call_display,
        )
        return label, detail
    if tool_kind == "read":
        path = _extract_path(raw_input, locations)
        if path:
            detail = FileReadEffectDetail(
                tool_name="read_file",
                input=FileReadEffectInput(file_path=path),
                display=call_display,
            )
            return label, detail
    if tool_kind == "search":
        pattern = _extract_pattern(raw_input, label)
        path = _extract_path(raw_input, locations) or "."
        detail = FileSearchEffectDetail(
            tool_name="grep",
            input=FileSearchEffectInput(pattern=pattern, path=path),
            display=call_display,
        )
        return label, detail
    if tool_kind == "fetch":
        url = _extract_url(raw_input)
        if url:
            detail = WebFetchEffectDetail(
                tool_name="web_fetch",
                input=WebFetchEffectInput(url=url),
                display=call_display,
            )
            return label, detail
    detail = GenericEffectDetail(
        kind=ToolEffectKind.TOOL, tool_name=tool_kind, display=call_display
    )
    return label, detail


@dataclass(slots=True)
class TurnProgress:
    child_id: str
    turn_id: str
    publish: PublishProgress
    _tools: dict[str, ChildToolActivity] = field(default_factory=dict, init=False)
    _number: int = 0
    _steps: int = 0
    _completed: int = 0
    _last: ChildProgress | None = None

    async def update(self, item: AcpUpdate) -> None:
        if item.kind == "plan":
            self._steps = len(item.plan)
            self._completed = item.completed_steps
        elif item.kind == "tool" and item.tool_call_id:
            key = item.tool_call_id
            if key not in self._tools and len(self._tools) >= _MAX_TOOLS:
                self._tools.pop(next(iter(self._tools)))
            previous = self._tools.get(key)
            if previous and previous.status in {"failed", "completed"}:
                return
            if previous is None:
                self._number += 1
            # Keep stable numbers but show the three most recently active calls.
            self._tools.pop(key, None)
            self._tools[key] = ChildToolActivity(
                number=previous.number if previous else self._number,
                kind=item.tool_kind or (previous.kind if previous else "other"),
                status=item.status or (previous.status if previous else "pending"),
            )
        else:
            return
        progress = ChildProgress(
            tools=list(self._tools.values())[-3:],
            completed_steps=self._completed,
            total_steps=self._steps,
            running_tools=sum(
                tool.status in {"pending", "in_progress"}
                for tool in self._tools.values()
            ),
            failed_tools=sum(tool.status == "failed" for tool in self._tools.values()),
        )
        if progress != self._last:
            await self.publish(self.child_id, self.turn_id, progress)
            self._last = progress

    async def clear(self) -> None:
        if self._last is not None:
            await self.publish(self.child_id, self.turn_id, None)


def _tool_entry(
    *,
    child_id: str,
    turn_id: str,
    tool_call_id: str,
    meta: _ToolMeta,
    status: str,
    updated_at: int,
) -> PublicEffectEntry:
    _running_verb, settled_verb = _TOOL_VERBS.get(meta.tool_kind, ("Running", "Ran"))
    label, detail = _tool_detail(
        tool_kind=meta.tool_kind,
        title=meta.title,
        raw_input=meta.raw_input,
        locations=meta.locations,
    )
    duration_ms = float(max(0, updated_at - meta.created_at))
    if status == "completed":
        state: EffectState = CompletedEffectState(
            output_text=meta.output_text,
            duration_ms=duration_ms,
            display=EffectResultDisplay(success=True, verb=settled_verb, message=label),
        )
        gen_status = PublicEntryGenerationStatus.COMPLETED
    elif status == "failed":
        state = FailedEffectState(
            error=PublicError(code="tool_failed", message="Tool failed"),
            output_text=meta.output_text,
            duration_ms=duration_ms,
            display=EffectResultDisplay(success=False, verb="Failed", message=label),
        )
        gen_status = PublicEntryGenerationStatus.COMPLETED
    elif status == "cancelled":
        state = CancelledEffectState(
            reason="Cancelled",
            output_text=meta.output_text,
            duration_ms=duration_ms,
            display=EffectResultDisplay(success=False, verb="Cancelled", message=label),
        )
        gen_status = PublicEntryGenerationStatus.COMPLETED
    else:
        state = RunningEffectState(output_text=meta.output_text)
        gen_status = PublicEntryGenerationStatus.IN_PROGRESS
    return PublicEffectEntry(
        id=f"acp-tool-{turn_id}-{tool_call_id}",
        session_id=child_id,
        turn_id=turn_id,
        created_at=meta.created_at,
        updated_at=updated_at,
        generation_status=gen_status,
        title=label,
        detail=detail,
        state=state,
        tool_call_id=tool_call_id,
    )


@dataclass(slots=True)
class _ToolMeta:
    tool_kind: str
    title: str
    created_at: int
    raw_input: object = None
    output_text: str = ""
    locations: tuple[str, ...] = ()
    status: str = "pending"


@dataclass(slots=True)
class ChildActivityFeed:
    """Projects ACP thoughts, tool calls, and streaming text into child history entries."""

    child_id: str
    turn_id: str
    publish: PublishActivity
    _entries: list[PublicHistoryEntry] = field(default_factory=list, init=False)
    _index_by_id: dict[str, int] = field(default_factory=dict, init=False)
    _tool_meta: dict[str, _ToolMeta] = field(default_factory=dict, init=False)
    _active_thought_id: str | None = field(default=None, init=False)
    _image_seq: int = field(default=0, init=False)
    _thought_seq: int = field(default=0, init=False)
    _thought_text: list[str] = field(default_factory=list, init=False)
    _active_stream_id: str | None = field(default=None, init=False)
    _stream_seq: int = field(default=0, init=False)
    _stream_text: list[str] = field(default_factory=list, init=False)
    _last_publish: float = field(default=0.0, init=False)

    def _upsert(self, entry: PublicHistoryEntry) -> None:
        existing = self._index_by_id.get(entry.id)
        if existing is None:
            self._index_by_id[entry.id] = len(self._entries)
            self._entries.append(entry)
        else:
            self._entries[existing] = entry

    def _materialize(self) -> None:
        if self._active_thought_id and len(self._thought_text) > 1:
            idx = self._index_by_id[self._active_thought_id]
            text = "".join(self._thought_text)
            self._entries[idx] = self._entries[idx].model_copy(
                update={"text": text, "updated_at": now_ms()}
            )
            self._thought_text = [text]
        if self._active_stream_id and len(self._stream_text) > 1:
            idx = self._index_by_id[self._active_stream_id]
            text = "".join(self._stream_text)
            self._entries[idx] = self._entries[idx].model_copy(
                update={
                    "content": [TextContentBlock(text=text)],
                    "updated_at": now_ms(),
                }
            )
            self._stream_text = [text]

    def _close_thought(self) -> None:
        if self._active_thought_id is None:
            return
        self._materialize()
        idx = self._index_by_id.get(self._active_thought_id)
        if idx is not None:
            entry = self._entries[idx]
            if isinstance(entry, PublicReasoningEntry):
                self._entries[idx] = entry.model_copy(
                    update={
                        "generation_status": PublicEntryGenerationStatus.COMPLETED,
                        "updated_at": now_ms(),
                    }
                )
        self._active_thought_id = None
        self._thought_text = []

    def _close_stream(self) -> None:
        if self._active_stream_id is None:
            return
        self._materialize()
        idx = self._index_by_id.get(self._active_stream_id)
        if idx is not None:
            entry = self._entries[idx]
            if isinstance(entry, PublicMessageEntry):
                self._entries[idx] = entry.model_copy(
                    update={
                        "generation_status": PublicEntryGenerationStatus.COMPLETED,
                        "updated_at": now_ms(),
                    }
                )
        self._active_stream_id = None
        self._stream_text = []

    async def _flush(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_publish) < _PUBLISH_INTERVAL_S:
            return
        self._materialize()
        self._last_publish = now
        await self.publish(self.child_id, self.turn_id, list(self._entries))

    async def update(self, item: AcpUpdate) -> None:
        ts = now_ms()
        if item.kind in {"plan", "usage"} or item.image is not None:
            self._upsert(self._activity_message(item, ts))
            await self._flush(force=True)
        elif item.kind == "thought" and item.text:
            self._close_stream()
            if self._active_thought_id is not None:
                self._thought_text.append(item.text)
                await self._flush()
                return
            self._thought_seq += 1
            self._active_thought_id = f"acp-thought-{self.turn_id}-{self._thought_seq}"
            self._thought_text = [item.text]
            self._upsert(
                PublicReasoningEntry(
                    id=self._active_thought_id,
                    session_id=self.child_id,
                    turn_id=self.turn_id,
                    created_at=ts,
                    updated_at=ts,
                    generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
                    text=item.text,
                )
            )
            await self._flush(force=True)
        elif item.kind == "tool" and item.tool_call_id:
            self._close_thought()
            self._close_stream()
            key = item.tool_call_id
            meta = self._tool_meta.get(key)
            previous_status = meta.status if meta else None
            if meta is None:
                if len(self._tool_meta) >= _MAX_TOOLS:
                    oldest = next(iter(self._tool_meta))
                    del self._tool_meta[oldest]
                    self._entries.pop(
                        self._index_by_id[f"acp-tool-{self.turn_id}-{oldest}"]
                    )
                    self._index_by_id = {
                        entry.id: i for i, entry in enumerate(self._entries)
                    }
                meta = _ToolMeta(
                    tool_kind=item.tool_kind or "other",
                    title=item.title.strip(),
                    created_at=ts,
                    raw_input=item.raw_input,
                    output_text=item.output_text,
                    locations=item.locations,
                )
                self._tool_meta[key] = meta
            else:
                self._tool_meta[key] = self._tool_meta.pop(key)
                if item.tool_kind:
                    meta.tool_kind = item.tool_kind
                if item.title.strip():
                    meta.title = item.title.strip()
                if item.raw_input is not None:
                    meta.raw_input = item.raw_input
                if item.output_text:
                    meta.output_text = item.output_text
                if item.locations:
                    meta.locations = item.locations
            # ACP tool updates are incremental: a missing status keeps the
            # one already known, and a settled tool never goes back to running.
            if meta.status in _TERMINAL_TOOL_STATUSES:
                status = meta.status
            else:
                status = item.status or meta.status
                meta.status = status
            self._upsert(
                _tool_entry(
                    child_id=self.child_id,
                    turn_id=self.turn_id,
                    tool_call_id=key,
                    meta=meta,
                    status=status,
                    updated_at=ts,
                )
            )
            # Coalesce bursts of tool completions. Publish failures, a newly
            # running tool and the first settlement immediately.
            await self._flush(
                force=status in {"failed", "cancelled"}
                or (
                    (len(self._tool_meta) == 1 and status != previous_status)
                    or (item.tool_started and status not in _TERMINAL_TOOL_STATUSES)
                )
            )

    def _activity_message(self, item: AcpUpdate, ts: int) -> PublicMessageEntry:
        if item.image is not None:
            self._image_seq += 1
            key = f"image-{self._image_seq}"
            block = ImageContentBlock(
                attachment=ImageAttachment(
                    alias=key,
                    mime_type=item.image.mime_type,
                    source=InlineImageSource(data=item.image.data),
                )
            )
        elif item.kind == "plan":
            key = "plan"
            lines = [
                f"[{item.plan_statuses[i] if i < len(item.plan_statuses) else 'pending'}] {step}"
                for i, step in enumerate(item.plan)
            ]
            block = TextContentBlock(text="\n".join(["Plan", *lines]))
        else:
            key = "usage"
            parts = [f"{k}={v}" for k, v in (item.usage or {}).items()]
            block = TextContentBlock(text="Token usage · " + " · ".join(parts))
        entry_id = f"acp-{key}-{self.turn_id}"
        idx = self._index_by_id.get(entry_id)
        return PublicMessageEntry(
            id=entry_id,
            session_id=self.child_id,
            turn_id=self.turn_id,
            created_at=self._entries[idx].created_at if idx is not None else ts,
            updated_at=ts,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            role="assistant" if item.image is not None else "system",
            source="harness",
            content=[block],
        )

    async def append_text(self, chunk: str) -> None:
        if not chunk:
            return
        self._close_thought()
        if self._active_stream_id is not None:
            self._stream_text.append(chunk)
            await self._flush()
            return
        ts = now_ms()
        self._stream_seq += 1
        self._active_stream_id = f"acp-msg-{self.turn_id}-{self._stream_seq}"
        self._stream_text = [chunk]
        self._upsert(
            PublicMessageEntry(
                id=self._active_stream_id,
                session_id=self.child_id,
                turn_id=self.turn_id,
                created_at=ts,
                updated_at=ts,
                generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
                role="assistant",
                source="harness",
                content=[TextContentBlock(text=chunk)],
            )
        )
        await self._flush(force=True)

    async def finish(
        self,
        *,
        committed: bool,
        status: Literal["completed", "partial", "cancelled", "failed"] = "completed",
    ) -> None:
        self._close_thought()
        self._close_stream()
        ts = now_ms()
        stream_prefix = f"acp-msg-{self.turn_id}-"
        settled: list[PublicHistoryEntry] = []
        for entry in self._entries:
            if committed and entry.id.startswith(stream_prefix):
                continue
            if isinstance(entry, PublicEffectEntry) and isinstance(
                entry.state, RunningEffectState
            ):
                label = entry.detail.display.message or entry.title
                duration_ms = float(max(0, ts - entry.created_at))
                if status == "cancelled":
                    final_state: EffectState = CancelledEffectState(
                        reason="Cancelled",
                        output_text=entry.state.output_text,
                        duration_ms=duration_ms,
                        display=EffectResultDisplay(
                            success=False, verb="Cancelled", message=label
                        ),
                    )
                elif status in {"partial", "failed"}:
                    final_state = FailedEffectState(
                        error=PublicError(
                            code="tool_aborted",
                            message="Turn stopped before completion",
                        ),
                        output_text=entry.state.output_text,
                        duration_ms=duration_ms,
                        display=EffectResultDisplay(
                            success=False, verb="Failed", message=label
                        ),
                    )
                else:
                    final_state = CompletedEffectState(
                        output_text=entry.state.output_text,
                        duration_ms=duration_ms,
                        display=EffectResultDisplay(
                            success=True,
                            verb=entry.detail.display.settled_verb or "Ran",
                            message=label,
                        ),
                    )
                entry = entry.model_copy(
                    update={
                        "state": final_state,
                        "generation_status": PublicEntryGenerationStatus.COMPLETED,
                        "updated_at": ts,
                    }
                )
            settled.append(entry)
        self._entries = settled
        self._index_by_id = {e.id: i for i, e in enumerate(self._entries)}
        # Always publish, even when empty, so stale streaming messages are cleared.
        await self.publish(self.child_id, self.turn_id, list(self._entries))
