"""One ACP prompt as a child Session's externally driven Turn.

The adapter's public text becomes the Turn's ordered public output, one update
at a time; the Turn ends with the answer the adapter ended with, so the parent
receives the child's result once. A cancelled or failed prompt interrupts the
Turn instead of ending it with an answer nobody gave.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from agere.app_server._acp_children._acp_client import (
    AcpConfigChoice,
    AcpLaunch,
    AcpUpdate,
    OnPermission,
    OnUpdate,
    run_prompt,
)
from agere.app_server._acp_children._handoff import TaskWrite


@dataclass(frozen=True, slots=True)
class ChildToolResult:
    """One native tool call's result, as the child's own Turn ran it."""

    content: str
    is_error: bool = False


class ChildTurnApi(Protocol):
    """The Session API a child Session's externally driven Turn is driven with."""

    async def start_external_turn(self, message: str) -> str: ...

    async def output(self, turn_id: str, text: str) -> None: ...

    async def tool(
        self, turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
    ) -> ChildToolResult: ...

    async def end(self, turn_id: str, text: str) -> None: ...

    async def interrupt(self, turn_id: str, reason: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ChildTurnResult:
    """What the child's Turn came to."""

    turn_id: str
    status: Literal["completed", "partial", "cancelled", "failed"]
    text: str = ""
    error: str | None = None
    tool_calls: int = 0
    permission_denials: int = 0
    completed_tools: int = 0
    resumable_id: str | None = None
    usage: dict[str, int] | None = None
    config_choices: tuple[AcpConfigChoice, ...] = ()
    applied_model: str | None = None
    applied_thought_level: str | None = None


async def run_acp_child(
    api: ChildTurnApi,
    launch: AcpLaunch,
    *,
    message: str,
    plan_mode: str | None,
    on_permission: OnPermission,
    cancel: asyncio.Event | None = None,
    admitted_turn_id: str | None = None,
    on_activity: OnUpdate | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
) -> ChildTurnResult:
    """Ask the adapter the brief, and put what it says into the child's Turn."""
    turn_id = admitted_turn_id or await api.start_external_turn(message)
    texts: list[str] = []

    async def on_update(update: AcpUpdate) -> None:
        if update.kind == "text" and update.text:
            texts.append(update.text)
            await api.output(turn_id, update.text)
            if update.image is not None and on_activity is not None:
                await on_activity(update)
            if on_text is not None:
                await on_text(update.text)
        elif on_activity is not None:
            await on_activity(update)

    finished = False
    reason = "External prompt interrupted"
    try:
        result = await run_prompt(
            launch,
            message=message,
            plan_mode=plan_mode,
            on_update=on_update,
            on_permission=on_permission,
            cancel=cancel,
        )
        text = "".join(texts)
        if result.usage and on_activity is not None:
            await on_activity(AcpUpdate(kind="usage", usage=result.usage))
        if result.status == "cancelled" or (cancel and cancel.is_set()):
            reason = "cancelled"
            return ChildTurnResult(
                turn_id=turn_id,
                status="cancelled",
                error=reason,
                tool_calls=result.tool_calls,
                permission_denials=result.permission_denials,
                usage=result.usage,
                config_choices=result.config_choices,
                applied_model=result.applied_model,
                applied_thought_level=result.applied_thought_level,
            )
        if result.status == "partial":
            note = "\n\nPartial answer: the adapter reached its request limit."
            await api.end(turn_id, note)
            finished = True
            return ChildTurnResult(
                turn_id=turn_id,
                status="partial",
                resumable_id=result.resumable_id,
                text=text,
                error=note.strip(),
                tool_calls=result.tool_calls,
                permission_denials=result.permission_denials,
                usage=result.usage,
                config_choices=result.config_choices,
                applied_model=result.applied_model,
                applied_thought_level=result.applied_thought_level,
            )
        if result.status != "completed" or not text.strip():
            reason = result.error or "External prompt returned no answer"
            return ChildTurnResult(
                turn_id=turn_id,
                status="failed",
                error=reason,
                tool_calls=result.tool_calls,
                permission_denials=result.permission_denials,
                usage=result.usage,
                config_choices=result.config_choices,
                applied_model=result.applied_model,
                applied_thought_level=result.applied_thought_level,
            )
        await api.end(turn_id, "")
        finished = True
        return ChildTurnResult(
            turn_id=turn_id,
            status="completed",
            text=text,
            completed_tools=result.completed_tools,
            resumable_id=result.resumable_id,
            tool_calls=result.tool_calls,
            permission_denials=result.permission_denials,
            usage=result.usage,
            config_choices=result.config_choices,
            applied_model=result.applied_model,
            applied_thought_level=result.applied_thought_level,
        )
    finally:
        if not finished:
            await api.interrupt(turn_id, reason)


type SessionApiRequest = Callable[..., Awaitable[Any]]
"""One Session API request: the procedure, its params and its response model."""


class SessionApiChildTurn:
    """Drives a child Session's external Turn through the Session API."""

    def __init__(self, request: SessionApiRequest, session_id: str) -> None:
        self._request = request
        self._session_id = session_id

    async def ended(self, turn_id: str) -> bool:
        from agere_local_harness.session_api.app_server.session.procedures import (
            SessionReadParams,
            SessionReadResponse,
        )

        snapshot = await self._request(
            "app_server/session/read",
            SessionReadParams(session_id=self._session_id),
            SessionReadResponse,
        )
        return snapshot.state.active_turn_id != turn_id

    async def task_writes(self, turn_id: str) -> tuple[TaskWrite, ...]:
        """Only completed native writes in the requested turn, never model prose."""
        from agere_local_harness.session_api.app_server.session.models import (
            PageRequest,
            ToolCallHistoryEntry,
            ToolResultHistoryEntry,
        )
        from agere_local_harness.session_api.app_server.session.procedures import (
            SessionHistoryListParams,
            SessionHistoryListResponse,
        )

        calls: dict[str, ToolCallHistoryEntry] = {}
        written: list[TaskWrite] = []
        cursor: str | None = None
        while True:
            history = await self._request(
                "app_server/session/history/list",
                SessionHistoryListParams(
                    session_id=self._session_id,
                    turn_id=turn_id,
                    page=PageRequest(direction="forward", limit=500, cursor=cursor),
                ),
                SessionHistoryListResponse,
            )
            for entry in history.page.items:
                if (
                    isinstance(entry, ToolCallHistoryEntry)
                    and entry.turn_id == turn_id
                    and entry.generation_status == "complete"
                    and entry.tool_kind == "local"
                    and entry.name.removeprefix("file_system.")
                    in {"write_file", "edit"}
                ):
                    calls[entry.tool_call_id] = entry
                elif (
                    isinstance(entry, ToolResultHistoryEntry)
                    and entry.turn_id == turn_id
                    and entry.generation_status == "complete"
                    and entry.error is None
                ):
                    call = calls.pop(entry.tool_call_id, None)
                    if call is None or not isinstance(call.arguments, dict):
                        continue
                    # Local results may carry the annotation inside the tool
                    # envelope instead of the Session API result metadata.
                    meta = entry.meta
                    if meta is None and isinstance(entry.result, dict):
                        nested = entry.result.get("_meta")
                        if isinstance(nested, dict):
                            meta = nested
                    write = await asyncio.to_thread(
                        TaskWrite.from_result,
                        call.name.removeprefix("file_system."),
                        call.arguments,
                        meta,
                    )
                    if write is not None:
                        written.append(write)
            cursor = history.page.next_cursor
            if cursor is None:
                break
        return tuple(written)

    async def start_external_turn(self, message: str) -> str:
        from agere_local_harness.session_api.app_server.session.procedures import (
            ExternalTurnStartParams,
            ExternalTurnStartResponse,
        )

        started = await self._request(
            "app_server/session/external/start",
            ExternalTurnStartParams(session_id=self._session_id, message=message),
            ExternalTurnStartResponse,
        )
        return str(started.turn_id)

    async def output(self, turn_id: str, text: str) -> None:
        from agere_local_harness.session_api.app_server.session.procedures import (
            ExternalTurnOutputParams,
            ExternalTurnOutputResponse,
        )

        await self._request(
            "app_server/session/external/output",
            ExternalTurnOutputParams(
                session_id=self._session_id, turn_id=turn_id, text=text
            ),
            ExternalTurnOutputResponse,
        )

    async def tool(
        self, turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
    ) -> ChildToolResult:
        from agere_local_harness.session_api.app_server.session.procedures import (
            ExternalTurnToolParams,
            ExternalTurnToolResponse,
        )

        result = await self._request(
            "app_server/session/external/tool",
            ExternalTurnToolParams(
                session_id=self._session_id,
                turn_id=turn_id,
                call_id=call_id,
                name=name,
                arguments=arguments,
            ),
            ExternalTurnToolResponse,
        )
        return ChildToolResult(
            content=str(result.content), is_error=bool(result.is_error)
        )

    async def end(self, turn_id: str, text: str) -> None:
        from agere_local_harness.session_api.app_server.session.procedures import (
            ExternalTurnEndParams,
            ExternalTurnEndResponse,
        )

        await self._request(
            "app_server/session/external/end",
            ExternalTurnEndParams(
                session_id=self._session_id, turn_id=turn_id, text=text
            ),
            ExternalTurnEndResponse,
        )

    async def interrupt(self, turn_id: str, reason: str) -> None:
        try:
            await self._interrupt(turn_id, reason)
        except Exception:
            if not await self.ended(turn_id):
                raise

    async def _interrupt(self, turn_id: str, reason: str) -> None:
        from agere_local_harness.session_api.app_server.session.procedures import (
            TurnInterruptParams,
            TurnInterruptResponse,
        )

        await self._request(
            "app_server/session/turn/interrupt",
            TurnInterruptParams(
                session_id=self._session_id, expected_turn_id=turn_id, reason=reason
            ),
            TurnInterruptResponse,
        )


__all__ = [
    "ChildToolResult",
    "ChildTurnApi",
    "ChildTurnResult",
    "SessionApiChildTurn",
    "SessionApiRequest",
    "run_acp_child",
]
