"""The ACP client: one approved adapter process, one Session, one prompt.

The host starts only what the approved adapter descriptor names: the program
and its fixed arguments, in the child's own working directory, with the
environment the host gives it. The adapter's updates become public updates in
the order it sent them; its permission requests are answered by the host, and
an answer that does not name one of the options the adapter offered is a
denial, never a default allow.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Never

import acp
from acp import schema

type OnUpdate = Callable[["AcpUpdate"], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PermissionRequest:
    session_id: str
    tool_call_id: str
    title: str
    options: tuple[schema.PermissionOption, ...]


type OnPermission = Callable[[PermissionRequest], Awaitable[str | None]]
"""Answer a tool call with the id of the option to take, or None to deny it."""


@dataclass(frozen=True, slots=True)
class AcpLaunch:
    """What the host is approved to start, and the bounds it runs under."""

    provider: str
    program: str
    arguments: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str] = field(repr=False)
    timeout_seconds: float = 600.0
    max_output_bytes: int = 1_000_000
    mcp_servers: tuple[schema.HttpMcpServer, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class AcpUpdate:
    """One public update of the running prompt, in the order it was sent."""

    kind: Literal["text", "tool", "plan", "other"]
    text: str = ""
    tool_call_id: str | None = None
    status: str | None = None
    plan: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AcpResult:
    """How one prompt ended."""

    status: Literal["completed", "cancelled", "failed"]
    text: str = ""
    stop_reason: str | None = None
    error: str | None = None


class AcpClientError(RuntimeError):
    """The adapter could not be started, or broke the protocol."""


class _HostClient(acp.Client):
    """What the adapter asks of the host while a prompt runs."""

    def __init__(
        self, on_update: OnUpdate, on_permission: OnPermission, limit: int
    ) -> None:
        self._on_update = on_update
        self._on_permission = on_permission
        self._remaining = limit
        self.session_id: str | None = None
        self.error: str | None = None

    def on_connect(self, conn: acp.Agent) -> None:
        pass

    async def _unsupported(self, *args: object, **kwargs: object) -> Never:
        raise acp.RequestError.method_not_found("Unsupported client capability")

    connect_mcp = disconnect_mcp = mcp_message = notify_mcp = _unsupported
    read_text_file = write_text_file = _unsupported
    create_terminal = terminal_output = release_terminal = _unsupported
    wait_for_terminal_exit = kill_terminal = _unsupported
    create_elicitation = complete_elicitation = _unsupported
    ext_method = ext_notification = _unsupported

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        if session_id != self.session_id or self.error:
            return
        item = public_update(update)
        if item.kind == "other":
            return
        self._remaining -= (
            len(item.text.encode()) + sum(len(s.encode()) for s in item.plan) + 1
        )
        if self._remaining < 0:
            self.error = "External output exceeds the approved limit"
            return
        try:
            await self._on_update(item)
        except Exception:
            self.error = "Failed to publish an external update"
            raise

    async def request_permission(
        self,
        session_id: str,
        tool_call: schema.ToolCallUpdate,
        options: list[schema.PermissionOption],
        **kwargs: Any,
    ) -> schema.RequestPermissionResponse:
        refused = schema.RequestPermissionResponse(outcome=schema.DeniedOutcome())
        if session_id != self.session_id or self.error:
            return refused
        offered = {option.option_id for option in options}
        if not offered or len(offered) != len(options):
            return refused
        chosen = await self._on_permission(
            PermissionRequest(
                session_id,
                tool_call.tool_call_id,
                tool_call.title or "",
                tuple(options),
            )
        )
        if chosen not in offered or chosen is None:
            return refused
        return schema.RequestPermissionResponse(
            outcome=schema.AllowedOutcome(option_id=chosen)
        )


def public_update(update: Any) -> AcpUpdate:
    """One adapter update, as the host shows it: no hidden reasoning."""
    name = type(update).__name__
    if name == "AgentMessageChunk":
        return AcpUpdate(kind="text", text=_chunk_text(update))
    if name in {"ToolCallStart", "ToolCallProgress"}:
        return AcpUpdate(
            kind="tool",
            text=str(getattr(update, "title", "") or ""),
            tool_call_id=str(getattr(update, "tool_call_id", "") or ""),
            status=str(getattr(update, "status", "") or ""),
        )
    if name == "AgentPlanUpdate":
        return AcpUpdate(
            kind="plan", plan=tuple(str(entry.content) for entry in update.entries)
        )
    return AcpUpdate(kind="other")


def _chunk_text(chunk: Any) -> str:
    content = getattr(chunk, "content", None)
    text = getattr(content, "text", None)
    return text if isinstance(text, str) else ""


async def run_prompt(
    launch: AcpLaunch,
    *,
    message: str,
    plan_mode: str | None,
    on_update: OnUpdate,
    on_permission: OnPermission,
    cancel: asyncio.Event | None = None,
    client_name: str = "agere",
    client_version: str = "1",
) -> AcpResult:
    """Start the approved adapter, ask one prompt, and answer how it ended.

    With ``plan_mode``, the adapter's modes are read first: an adapter that
    does not offer that mode is not asked anything, so a planning Turn never
    reaches an adapter whose read-only mode cannot be confirmed.
    """
    if cancel is not None and cancel.is_set():
        return AcpResult(status="cancelled")
    client = _HostClient(on_update, on_permission, launch.max_output_bytes)
    try:
        async with acp.spawn_agent_process(
            client,
            launch.program,
            *launch.arguments,
            env=dict(launch.env),
            transport_kwargs={
                "stderr": asyncio.subprocess.DEVNULL,
                "limit": launch.max_output_bytes + 65536,
            },
            cwd=str(launch.cwd),
        ) as (connection, process):
            del process
            pending = _prompt(
                client,
                connection,
                launch,
                message=message,
                plan_mode=plan_mode,
                cancel=cancel,
                client_name=client_name,
                client_version=client_version,
            )
            return await _until_cancelled(client, connection, pending, cancel)
    except (OSError, acp.RequestError):
        return AcpResult(
            status="failed",
            error="The adapter process could not start or disconnected.",
        )


async def _prompt(
    client: _HostClient,
    connection: acp.ClientSideConnection,
    launch: AcpLaunch,
    *,
    message: str,
    plan_mode: str | None,
    cancel: asyncio.Event | None,
    client_name: str,
    client_version: str,
) -> AcpResult:
    try:
        async with asyncio.timeout(launch.timeout_seconds):
            initialized = await connection.initialize(
                protocol_version=acp.PROTOCOL_VERSION,
                client_info=schema.Implementation(
                    name=client_name, version=client_version
                ),
            )
            capabilities = initialized.agent_capabilities.mcp_capabilities
            if launch.mcp_servers and not (capabilities and capabilities.http):
                return AcpResult(
                    status="failed", error="Adapter does not support HTTP MCP"
                )
            session = await connection.new_session(
                cwd=str(launch.cwd), mcp_servers=list(launch.mcp_servers)
            )
            client.session_id = session.session_id
            if plan_mode is not None:
                modes = session.modes
                offered = (
                    [mode.id for mode in modes.available_modes]
                    if modes is not None
                    else []
                )
                if plan_mode not in offered:
                    return AcpResult(
                        status="failed",
                        error="The requested planning mode is unavailable.",
                    )
                await connection.set_session_mode(
                    session_id=session.session_id, mode_id=plan_mode
                )
            if cancel is not None and cancel.is_set():
                return AcpResult(status="cancelled")
            response = await connection.prompt(
                session_id=session.session_id,
                prompt=[schema.TextContentBlock(text=message)],
            )
            return _terminal_result(response, client.error, cancel)
    except TimeoutError:
        return AcpResult(
            status="failed",
            error=f"The adapter did not answer within {launch.timeout_seconds} s",
        )
    except acp.RequestError as exc:
        message = (
            "The adapter requires authentication."
            if "authenticat" in str(exc).casefold()
            else "The adapter rejected the request."
        )
        return AcpResult(status="failed", error=message)


def _terminal_result(
    response: schema.PromptResponse, error: str | None, cancel: asyncio.Event | None
) -> AcpResult:
    reason = str(response.stop_reason)
    if reason == "cancelled" or (cancel is not None and cancel.is_set()):
        return AcpResult(status="cancelled", stop_reason=reason)
    if error or reason != "end_turn":
        return AcpResult(
            status="failed",
            stop_reason=reason,
            error=error or f"Prompt stopped: {reason}",
        )
    return AcpResult(status="completed", stop_reason=reason)


async def _until_cancelled(
    client: _HostClient,
    connection: acp.ClientSideConnection,
    pending: Awaitable[AcpResult],
    cancel: asyncio.Event | None,
) -> AcpResult:
    """Bound cancellation during initialize, session creation and prompting."""
    if cancel is None:
        return await pending
    prompt = asyncio.ensure_future(pending)
    waiter = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait({prompt, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not cancel.is_set():
            return await prompt
        if client.session_id is not None and not prompt.done():
            with suppress(TimeoutError, acp.RequestError, OSError):
                async with asyncio.timeout(2):
                    await connection.cancel(session_id=client.session_id)
                    await asyncio.shield(prompt)
        return AcpResult(status="cancelled")
    finally:
        for task in (prompt, waiter):
            if not task.done():
                task.cancel()
        await asyncio.gather(prompt, waiter, return_exceptions=True)


__all__ = [
    "AcpClientError",
    "AcpLaunch",
    "AcpResult",
    "AcpUpdate",
    "OnPermission",
    "OnUpdate",
    "PermissionRequest",
    "public_update",
    "run_prompt",
]
