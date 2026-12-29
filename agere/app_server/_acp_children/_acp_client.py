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
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import time
from typing import Any, Literal, Never, Protocol

import acp
from acp import schema

from agere import __version__ as _AGERE_VERSION
from agere.observability.logging import logger

_STDERR_MAX_LINES = 40
_STDERR_MAX_LINE_CHARS = 300
_MAX_TOOL_OUTPUT_CHARS = 4096
_AUTH_REQUIRED_CODE = -32000
_DEFAULT_TIMEOUT_SECONDS = 600.0

type OnUpdate = Callable[["AcpUpdate"], Awaitable[None]]


class _AcpConnection(Protocol):
    async def initialize(
        self, *, protocol_version: int, client_info: schema.Implementation
    ) -> schema.InitializeResponse: ...

    async def new_session(
        self, *, cwd: str, mcp_servers: Any = None
    ) -> schema.NewSessionResponse: ...

    async def set_session_mode(self, *, session_id: str, mode_id: str) -> object: ...

    async def set_config_option(
        self, *, config_id: str, session_id: str, value: str | bool
    ) -> object: ...

    async def prompt(
        self, *, session_id: str, prompt: Any
    ) -> schema.PromptResponse: ...

    async def cancel(self, *, session_id: str) -> object: ...


@dataclass(frozen=True, slots=True)
class PermissionRequest:
    session_id: str
    tool_call_id: str
    title: str
    options: tuple[schema.PermissionOption, ...]
    tool_kind: schema.ToolKind | None = None
    raw_input: Any = None
    locations: tuple[str, ...] = ()


type OnPermission = Callable[[PermissionRequest], Awaitable[str | None]]
"""Answer a tool call with the id of the option to take, or None to deny it."""


@dataclass(frozen=True, slots=True)
class AcpLaunch:
    """What the host is approved to start, and the bounds it runs under."""

    provider: str
    program: str
    arguments: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str] | None = field(default=None, repr=False)
    timeout_seconds: float = 600.0
    startup_timeout_seconds: float = 60.0
    idle_timeout_seconds: float = 180.0
    tool_idle_timeout_seconds: float = 600.0
    max_total_timeout_seconds: float = 1800.0
    max_output_bytes: int = 1_000_000
    mcp_servers: tuple[schema.HttpMcpServer, ...] = field(default=(), repr=False)
    prompt_active: asyncio.Event | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class AcpUpdate:
    """One public update of the running prompt, in the order it was sent."""

    kind: Literal["text", "thought", "tool", "plan", "usage", "other"]
    text: str = ""
    tool_call_id: str | None = None
    title: str = ""
    status: schema.ToolCallStatus | None = None
    tool_kind: schema.ToolKind | None = None
    plan: tuple[str, ...] = ()
    completed_steps: int = 0
    raw_input: Any = None
    raw_output: Any = None
    output_text: str = ""
    locations: tuple[str, ...] = ()
    usage: dict[str, int] | None = None


@dataclass(frozen=True, slots=True)
class AcpResult:
    """How one prompt ended."""

    status: Literal["completed", "cancelled", "failed"]
    text: str = ""
    stop_reason: str | None = None
    error: str | None = None
    tool_calls: int = 0
    permission_denials: int = 0
    stderr_tail: str = ""


class AcpClientError(RuntimeError):
    """The adapter could not be started, or broke the protocol."""


def _inherited_env() -> dict[str, str]:
    """Copy the host environment so proxy, CA, and credential variables survive.

    Note: ``acp.transports.spawn_stdio_transport`` always merges its narrow
    ``default_environment()`` allowlist when ``env`` is ``None`` or ``{}``.
    Passing an explicit snapshot of ``os.environ`` ensures variables such as
    ``HTTP_PROXY``, ``HTTPS_PROXY``, ``SSL_CERT_FILE``, ``NODE_EXTRA_CA_CERTS``,
    ``GOOGLE_APPLICATION_CREDENTIALS``, and ``XDG_CONFIG_HOME`` are preserved.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not (key.startswith("AGERE_ACP_") and key.endswith("_RUNNER"))
    }


def _extract_mode_config_option(
    config_options: list[Any] | None, plan_mode: str
) -> str | None:
    """Return the config option id when ``config_options`` offers ``plan_mode``."""
    if not config_options:
        return None
    for option in config_options:
        if getattr(option, "category", None) != "mode":
            continue
        option_id = getattr(option, "id", None)
        if not isinstance(option_id, str) or not option_id:
            continue
        choices = getattr(option, "options", None) or ()
        matches = 0
        for choice in choices:
            if getattr(choice, "value", None) == plan_mode:
                matches += 1
                continue
            nested = getattr(choice, "options", None) or ()
            for sub in nested:
                if getattr(sub, "value", None) == plan_mode:
                    matches += 1
        if matches == 1:
            return option_id
    return None


def _text_from_content_block(content: object) -> str:
    if isinstance(content, schema.TextContentBlock):
        return content.text
    resource_link = getattr(schema, "ResourceLink", None)
    if resource_link is not None and isinstance(content, resource_link):
        name = getattr(content, "name", "") or ""
        uri = getattr(content, "uri", "") or ""
        return f"[{name}]({uri})" if name and uri else (uri or name)
    resource_block = getattr(schema, "ResourceContentBlock", None)
    if resource_block is not None and isinstance(content, resource_block):
        name = getattr(content, "name", "") or ""
        uri = getattr(content, "uri", "") or ""
        return f"[{name}]({uri})" if name and uri else (uri or name)
    embedded = getattr(schema, "EmbeddedResourceContentBlock", None)
    if embedded is not None and isinstance(content, embedded):
        resource = getattr(content, "resource", None)
        text = getattr(resource, "text", None)
        uri = getattr(resource, "uri", "") or ""
        if isinstance(text, str) and text:
            return text[:_MAX_TOOL_OUTPUT_CHARS]
        if uri:
            return f"[resource: {uri}]"
    return ""


def _tool_output_text(update: schema.ToolCallStart | schema.ToolCallProgress) -> str:
    parts: list[str] = []
    for item in update.content or ():
        nested = getattr(item, "content", None)
        text = _text_from_content_block(nested) if nested is not None else ""
        if text:
            parts.append(text)
    if not parts and update.raw_output is not None:
        raw = update.raw_output
        if isinstance(raw, str):
            parts.append(raw)
        elif isinstance(raw, dict):
            for key in ("output", "stdout", "stderr", "content", "message"):
                val = raw.get(key)
                if isinstance(val, str) and val:
                    parts.append(val)
    joined = "\n".join(parts)
    if len(joined) > _MAX_TOOL_OUTPUT_CHARS:
        return joined[:_MAX_TOOL_OUTPUT_CHARS] + "\n…"
    return joined


def _is_auth_error(exc: acp.RequestError) -> bool:
    code = getattr(exc, "code", None)
    if code == _AUTH_REQUIRED_CODE:
        return True
    lowered = str(exc).casefold()
    return "authenticat" in lowered or "login required" in lowered


class _HostClient(acp.Client):
    """What the adapter asks of the host while a prompt runs."""

    def __init__(
        self,
        on_update: OnUpdate,
        on_permission: OnPermission,
        launch: AcpLaunch,
        cancel: asyncio.Event | None = None,
    ) -> None:
        self._on_update = on_update
        self._on_permission = on_permission
        self._cancel = cancel
        self._remaining = launch.max_output_bytes
        self.active = launch.prompt_active or asyncio.Event()
        self.session_id: str | None = None
        self.error: str | None = None
        self.required_mode: str | None = None
        self.required_mode_config_id: str | None = None
        self.accepting = False
        self.failed = asyncio.Event()
        self.tool_calls_seen = 0
        self.permission_denials = 0
        self.text_chunks: list[str] = []
        self.started_prompt = False
        self.last_activity_monotonic = time.monotonic()
        self.waiting_permission = 0
        self.active_tools: dict[str, str] = {}
        self._delivery = asyncio.Lock()

    def touch_activity(self) -> None:
        self.last_activity_monotonic = time.monotonic()

    def _fail(self, error: str) -> None:
        self.active.clear()
        self.error = error
        self.failed.set()

    async def drain(self) -> None:
        # The SDK schedules each notification separately from the prompt reply.
        async with self._delivery:
            self.accepting = False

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

    def _check_config_mode_drift(self, update: object) -> bool:
        config_update_cls = getattr(schema, "ConfigOptionUpdate", None)
        if config_update_cls is None or not isinstance(update, config_update_cls):
            return False
        if not self.required_mode:
            return True
        for opt in getattr(update, "config_options", None) or ():
            opt_id = getattr(opt, "id", None)
            opt_cat = getattr(opt, "category", None)
            if (
                opt_id == self.required_mode_config_id or opt_cat == "mode"
            ) and getattr(opt, "current_value", None) != self.required_mode:
                self._fail("The adapter left the required planning mode.")
                break
        return True

    def _select_permission_response(
        self,
        chosen: str | None,
        offered: set[str],
        options: list[schema.PermissionOption],
    ) -> schema.RequestPermissionResponse:
        cancelled = schema.RequestPermissionResponse(outcome=schema.DeniedOutcome())
        if (
            not self.active.is_set()
            or self.error
            or (self._cancel is not None and self._cancel.is_set())
        ):
            return cancelled
        if chosen and chosen in offered:
            return schema.RequestPermissionResponse(
                outcome=schema.AllowedOutcome(option_id=chosen)
            )
        # Single-tool denial: select an explicit reject option so the adapter
        # can continue the turn instead of interpreting `cancelled` as turn abort.
        self.permission_denials += 1
        reject = next(
            (opt for opt in options if opt.kind == "reject_once"),
            next((opt for opt in options if opt.kind == "reject_always"), None),
        )
        if reject is not None:
            return schema.RequestPermissionResponse(
                outcome=schema.AllowedOutcome(option_id=reject.option_id)
            )
        return cancelled

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        async with self._delivery:
            if session_id != self.session_id or self.error:
                return
            if isinstance(update, schema.CurrentModeUpdate):
                if self.required_mode and update.current_mode_id != self.required_mode:
                    self._fail("The adapter left the required planning mode.")
                return
            if self._check_config_mode_drift(update) or not self.accepting:
                return
            try:
                item = public_update(update)
                self.touch_activity()
                self._remaining -= (
                    len(item.text.encode())
                    + len(item.title.encode())
                    + len(item.output_text.encode())
                    + len((item.tool_call_id or "").encode())
                    + sum(len(s.encode()) + 1 for s in item.plan)
                    + 1
                )
                if self._remaining < 0:
                    self._fail("External output exceeds the approved limit")
                    return
                if isinstance(update, schema.ToolCallStart):
                    self.tool_calls_seen += 1
                if item.kind == "tool" and item.tool_call_id:
                    if item.status in {"completed", "failed"}:
                        self.active_tools.pop(item.tool_call_id, None)
                    else:
                        label = item.title.strip() or self.active_tools.get(
                            item.tool_call_id, ""
                        )
                        self.active_tools.pop(item.tool_call_id, None)
                        self.active_tools[item.tool_call_id] = label
                if item.kind == "text" and item.text:
                    self.text_chunks.append(item.text)
                if item.kind != "other":
                    await self._on_update(item)
            except Exception:
                self._fail("Failed to publish an external update")

    async def request_permission(
        self,
        session_id: str,
        tool_call: schema.ToolCallUpdate,
        options: list[schema.PermissionOption],
        **kwargs: Any,
    ) -> schema.RequestPermissionResponse:
        cancelled = schema.RequestPermissionResponse(outcome=schema.DeniedOutcome())
        if not self.active.is_set() or session_id != self.session_id or self.error:
            return cancelled
        offered = {option.option_id for option in options}
        if not offered or len(offered) != len(options):
            return cancelled
        locations = tuple(loc.path for loc in (tool_call.locations or ()))
        self.waiting_permission += 1
        try:
            chosen = await self._on_permission(
                PermissionRequest(
                    session_id,
                    tool_call.tool_call_id,
                    tool_call.title or "",
                    tuple(options),
                    tool_kind=tool_call.kind,
                    raw_input=tool_call.raw_input,
                    locations=locations,
                )
            )
        except Exception as exc:
            logger.warning(
                "ACP permission callback failed for tool_call_id=%s (%s)",
                tool_call.tool_call_id,
                type(exc).__name__,
            )
            return cancelled
        finally:
            self.waiting_permission = max(0, self.waiting_permission - 1)
            self.touch_activity()
        return self._select_permission_response(chosen, offered, options)


def _content_update(kind: Literal["text", "thought"], content: object) -> AcpUpdate:
    text = _text_from_content_block(content)
    return AcpUpdate(kind=kind, text=text) if text else AcpUpdate(kind="other")


def public_update(update: object) -> AcpUpdate:
    """One adapter update, as the host shows it in the child session."""
    if isinstance(update, schema.AgentMessageChunk):
        return _content_update("text", update.content)
    if isinstance(update, schema.AgentThoughtChunk):
        return _content_update("thought", update.content)
    if isinstance(update, (schema.ToolCallStart, schema.ToolCallProgress)):
        locations = tuple(
            loc.path for loc in (update.locations or ()) if getattr(loc, "path", None)
        )
        return AcpUpdate(
            kind="tool",
            tool_call_id=update.tool_call_id,
            title=update.title or "",
            status=update.status,
            tool_kind=update.kind,
            raw_input=update.raw_input,
            raw_output=update.raw_output,
            output_text=_tool_output_text(update),
            locations=locations,
        )
    if isinstance(update, schema.AgentPlanUpdate):
        return AcpUpdate(
            kind="plan",
            plan=tuple(entry.content for entry in update.entries),
            completed_steps=sum(
                entry.status == "completed" for entry in update.entries
            ),
        )
    usage_cls = getattr(schema, "UsageUpdate", None)
    if usage_cls is not None and isinstance(update, usage_cls):
        usage: dict[str, int] = {}
        used = getattr(update, "used", None)
        size = getattr(update, "size", None)
        if isinstance(used, int):
            usage["used"] = used
        if isinstance(size, int):
            usage["size"] = size
        return AcpUpdate(kind="usage", usage=usage or None)
    return AcpUpdate(kind="other")


async def _drain_stderr(
    stream: asyncio.StreamReader | None, buffer: deque[str]
) -> None:
    if stream is None:
        return
    with suppress(asyncio.CancelledError, OSError):
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                buffer.append(line[:_STDERR_MAX_LINE_CHARS])


async def run_prompt(
    launch: AcpLaunch,
    *,
    message: str,
    plan_mode: str | None,
    on_update: OnUpdate,
    on_permission: OnPermission,
    cancel: asyncio.Event | None = None,
    client_name: str = "agere",
    client_version: str = _AGERE_VERSION,
) -> AcpResult:
    """Start the approved adapter, ask one prompt, and answer how it ended.

    With ``plan_mode``, the adapter's modes (or ``configOptions`` with
    ``category="mode"``) are read first: an adapter that does not offer that
    mode is not asked anything, so a planning Turn never reaches an adapter
    whose read-only mode cannot be confirmed.
    """
    if cancel is not None and cancel.is_set():
        return AcpResult(status="cancelled")
    client = _HostClient(on_update, on_permission, launch, cancel=cancel)
    stderr_lines: deque[str] = deque(maxlen=_STDERR_MAX_LINES)
    env = dict(launch.env) if launch.env is not None else _inherited_env()
    stderr_task: asyncio.Task[None] | None = None
    try:
        try:
            async with acp.spawn_agent_process(
                client,
                launch.program,
                *launch.arguments,
                env=env,
                transport_kwargs={
                    "stderr": asyncio.subprocess.PIPE,
                    "limit": launch.max_output_bytes + 65536,
                },
                cwd=str(launch.cwd),
            ) as (connection, process):
                stderr_task = asyncio.create_task(
                    _drain_stderr(process.stderr, stderr_lines)
                )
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
                result = await _until_cancelled(
                    client, connection, pending, cancel, launch
                )
        finally:
            if stderr_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(stderr_task), timeout=1.0)
                except (TimeoutError, asyncio.CancelledError, OSError):
                    stderr_task.cancel()
                    await asyncio.gather(stderr_task, return_exceptions=True)
        stderr_tail = "\n".join(stderr_lines)
        if result.status == "failed" and stderr_tail:
            logger.warning(
                "ACP adapter %s failed; stderr tail:\n%s", launch.provider, stderr_tail
            )
        return replace(
            result,
            text=result.text or "".join(client.text_chunks),
            tool_calls=client.tool_calls_seen,
            permission_denials=client.permission_denials,
            stderr_tail=stderr_tail,
        )
    except (OSError, acp.RequestError):
        stderr_tail = "\n".join(stderr_lines)
        if stderr_tail:
            logger.warning(
                "ACP adapter %s could not start or disconnected; stderr tail:\n%s",
                launch.provider,
                stderr_tail,
            )
        return AcpResult(
            status="failed",
            text="".join(client.text_chunks),
            error="The adapter process could not start or disconnected.",
            tool_calls=client.tool_calls_seen,
            permission_denials=client.permission_denials,
            stderr_tail=stderr_tail,
        )


async def _configure_plan_mode(
    client: _HostClient,
    connection: _AcpConnection,
    session: schema.NewSessionResponse,
    plan_mode: str,
) -> None:
    modes = session.modes
    offered = [mode.id for mode in modes.available_modes] if modes is not None else []
    if plan_mode and offered.count(plan_mode) == 1:
        await connection.set_session_mode(
            session_id=session.session_id, mode_id=plan_mode
        )
        client.required_mode = plan_mode
        return
    config_id = _extract_mode_config_option(
        getattr(session, "config_options", None), plan_mode
    )
    if not plan_mode or config_id is None:
        raise AcpClientError("The requested planning mode is unavailable.")
    await connection.set_config_option(
        config_id=config_id, session_id=session.session_id, value=plan_mode
    )
    client.required_mode = plan_mode
    client.required_mode_config_id = config_id


def _request_error_result(
    exc: acp.RequestError, provider: str, auth_methods: tuple[str, ...]
) -> AcpResult:
    if _is_auth_error(exc):
        if auth_methods:
            logger.warning(
                "ACP adapter %s requested auth (available methods: %s)",
                provider,
                ", ".join(auth_methods),
            )
        return AcpResult(status="failed", error="The adapter requires authentication.")
    return AcpResult(status="failed", error="The adapter rejected the request.")


async def _prompt(
    client: _HostClient,
    connection: _AcpConnection,
    launch: AcpLaunch,
    *,
    message: str,
    plan_mode: str | None,
    cancel: asyncio.Event | None,
    client_name: str,
    client_version: str,
) -> AcpResult:
    auth_methods: tuple[str, ...] = ()
    try:
        initialized = await connection.initialize(
            protocol_version=acp.PROTOCOL_VERSION,
            client_info=schema.Implementation(name=client_name, version=client_version),
        )
        if initialized.protocol_version != acp.PROTOCOL_VERSION:
            raise AcpClientError("Unsupported ACP protocol version.")
        raw_auth = getattr(initialized, "auth_methods", None) or ()
        auth_methods = tuple(
            str(getattr(m, "name", None) or getattr(m, "id", ""))
            for m in raw_auth
            if getattr(m, "name", None) or getattr(m, "id", None)
        )
        agent_caps = initialized.agent_capabilities
        mcp_caps = agent_caps.mcp_capabilities if agent_caps is not None else None
        if launch.mcp_servers and not (mcp_caps and mcp_caps.http):
            raise AcpClientError("Adapter does not support HTTP MCP")
        session = await connection.new_session(
            cwd=str(launch.cwd), mcp_servers=list(launch.mcp_servers)
        )
        if not session.session_id.strip():
            raise AcpClientError("Missing ACP session identity.")
        client.session_id = session.session_id
        if plan_mode is not None:
            await _configure_plan_mode(client, connection, session, plan_mode)
        if cancel is not None and cancel.is_set():
            return AcpResult(status="cancelled")
        if client.error:
            return AcpResult(status="failed", error=client.error)
        client.accepting = True
        client.started_prompt = True
        client.touch_activity()
        client.active.set()
        try:
            response = await connection.prompt(
                session_id=session.session_id,
                prompt=[schema.TextContentBlock(text=message)],
            )
        finally:
            client.active.clear()
        await client.drain()
        return _terminal_result(response, client.error, cancel)
    except AcpClientError as exc:
        return AcpResult(status="failed", error=str(exc))
    except TimeoutError:
        return AcpResult(
            status="failed",
            error=f"The adapter did not answer within {launch.timeout_seconds} s",
        )
    except acp.RequestError as exc:
        return _request_error_result(exc, launch.provider, auth_methods)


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


def _effective_timeouts(launch: AcpLaunch) -> tuple[float, float, float, float]:
    cap = launch.timeout_seconds
    if cap < _DEFAULT_TIMEOUT_SECONDS:
        return (
            min(launch.startup_timeout_seconds, cap),
            min(launch.idle_timeout_seconds, cap),
            min(launch.tool_idle_timeout_seconds, cap),
            min(launch.max_total_timeout_seconds, cap),
        )
    return (
        launch.startup_timeout_seconds,
        launch.idle_timeout_seconds,
        launch.tool_idle_timeout_seconds,
        launch.max_total_timeout_seconds,
    )


def _watchdog_error(
    client: _HostClient,
    *,
    idle_elapsed: float,
    active_elapsed: float,
    startup_limit: float,
    idle_limit: float,
    tool_idle_limit: float,
    max_total_limit: float,
) -> str | None:
    if not client.started_prompt and idle_elapsed >= startup_limit:
        return f"The adapter failed to initialize within {startup_limit:g} s."
    if client.started_prompt and not client.active_tools and idle_elapsed >= idle_limit:
        return f"The adapter stopped responding (no activity for {idle_limit:g} s)."
    if (
        client.started_prompt
        and client.active_tools
        and idle_elapsed >= tool_idle_limit
    ):
        title = next(reversed(client.active_tools.values())).strip()[:80]
        if title:
            return f"The adapter timed out while running `{title}` ({tool_idle_limit:g} s without output)."
        return f"The adapter timed out while running a tool ({tool_idle_limit:g} s without output)."
    if active_elapsed >= max_total_limit:
        return f"The adapter exceeded the {max_total_limit:g} s run limit."
    return None


async def _watch_timeouts(client: _HostClient, launch: AcpLaunch) -> str:
    startup_limit, idle_limit, tool_idle_limit, max_total_limit = _effective_timeouts(
        launch
    )
    poll = min(0.25, max(0.02, min(startup_limit, idle_limit) / 4))
    last_tick = time.monotonic()
    last_seen_activity = client.last_activity_monotonic
    idle_elapsed = 0.0
    active_elapsed = 0.0
    while True:
        await asyncio.sleep(poll)
        now = time.monotonic()
        dt = max(0.0, now - last_tick)
        last_tick = now
        if client.waiting_permission > 0:
            idle_elapsed = 0.0
            last_seen_activity = client.last_activity_monotonic
            continue
        active_elapsed += dt
        if client.last_activity_monotonic > last_seen_activity:
            last_seen_activity = client.last_activity_monotonic
            idle_elapsed = max(0.0, now - last_seen_activity)
        else:
            idle_elapsed += dt
        error = _watchdog_error(
            client,
            idle_elapsed=idle_elapsed,
            active_elapsed=active_elapsed,
            startup_limit=startup_limit,
            idle_limit=idle_limit,
            tool_idle_limit=tool_idle_limit,
            max_total_limit=max_total_limit,
        )
        if error is not None:
            return error


async def _until_cancelled(
    client: _HostClient,
    connection: _AcpConnection,
    pending: Awaitable[AcpResult],
    cancel: asyncio.Event | None,
    launch: AcpLaunch,
) -> AcpResult:
    """Bound initialization, inactivity, tool hangs, and total active runtime."""
    prompt = asyncio.ensure_future(pending)
    failed = asyncio.create_task(client.failed.wait())
    watchdog = asyncio.create_task(_watch_timeouts(client, launch))
    tasks: list[asyncio.Task[Any]] = [prompt, failed, watchdog]
    if cancel is not None:
        tasks.append(asyncio.create_task(cancel.wait()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if watchdog in done and prompt not in done:
            return AcpResult(status="failed", error=watchdog.result())
        cancelled = cancel is not None and cancel.is_set()
        if not cancelled and not client.error:
            return await prompt
        if cancelled:
            return AcpResult(status="cancelled")
        return AcpResult(status="failed", error=client.error)
    finally:
        client.active.clear()
        client.accepting = False
        try:
            if client.session_id is not None and not prompt.done():
                with suppress(TimeoutError, acp.RequestError, OSError):
                    async with asyncio.timeout(2):
                        await connection.cancel(session_id=client.session_id)
                        await asyncio.shield(prompt)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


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
