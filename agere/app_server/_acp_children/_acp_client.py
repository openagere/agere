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
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import time
from types import CoroutineType
from typing import Any, Literal, Never, Protocol

import acp
from acp import schema
from pydantic import ValidationError

from agere import __version__ as _AGERE_VERSION
from agere.core.utils._windows_job_process import spawn_in_windows_job
from agere.core.utils.async_subprocess import kill_async_subprocess
from agere.observability.logging import logger
from agere.utils.platform import is_windows

_STDERR_MAX_LINES = 40
_STDERR_MAX_LINE_CHARS = 300
_MAX_TOOL_OUTPUT_CHARS = 4096
_AUTH_REQUIRED_CODE = -32000

type OnAuthenticate = Callable[
    [tuple[schema.AuthMethodAgent, ...]], Awaitable[str | None]
]
type OnStatus = Callable[[str], Awaitable[None]]
type OnUpdate = Callable[["AcpUpdate"], Awaitable[None]]


class _AcpConnection(Protocol):
    async def initialize(
        self, *, protocol_version: int, client_info: schema.Implementation
    ) -> schema.InitializeResponse: ...

    async def authenticate(self, *, method_id: str) -> object: ...

    async def new_session(self, *, cwd: str) -> schema.NewSessionResponse: ...

    async def load_session(
        self, *, cwd: str, session_id: str
    ) -> schema.LoadSessionResponse | None: ...

    async def set_session_mode(self, *, session_id: str, mode_id: str) -> object: ...

    async def set_config_option(
        self, *, config_id: str, session_id: str, value: str | bool
    ) -> schema.SetSessionConfigOptionResponse: ...

    async def prompt(
        self, *, session_id: str, prompt: Any
    ) -> schema.PromptResponse: ...

    async def cancel(self, *, session_id: str) -> object: ...

    async def close_session(self, session_id: str) -> object: ...


@dataclass(frozen=True, slots=True)
class PermissionRequest:
    session_id: str
    tool_call_id: str
    title: str
    options: tuple[schema.PermissionOption, ...]
    tool_kind: schema.ToolKind | None = None
    raw_input: Any = None
    locations: tuple[str, ...] = ()
    active: Callable[[], bool] | None = None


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
    timeout_seconds: float | None = None
    probe_only: bool = False
    probe_all_models: bool = False
    load_session_id: str | None = field(default=None, repr=False)
    model: str | None = None
    thought_level: str | None = None
    startup_timeout_seconds: float = 60.0
    idle_timeout_seconds: float = 180.0
    tool_idle_timeout_seconds: float = 600.0
    max_total_timeout_seconds: float = 1800.0
    max_output_bytes: int = 1_000_000
    prompt_active: asyncio.Event | None = field(default=None, repr=False, compare=False)
    on_authenticate: OnAuthenticate | None = field(
        default=None, repr=False, compare=False
    )
    on_status: OnStatus | None = field(default=None, repr=False, compare=False)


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
    plan_statuses: tuple[str, ...] = ()
    image: schema.ImageContentBlock | None = None
    tool_started: bool = False
    raw_input: Any = None
    raw_output: Any = None
    output_text: str = ""
    locations: tuple[str, ...] = ()
    usage: dict[str, int] | None = None


@dataclass(frozen=True, slots=True)
class AcpSelectOption:
    """One selectable option advertised by an ACP ``select`` config option."""

    value: str
    name: str
    description: str | None = None


@dataclass(frozen=True, slots=True)
class AcpConfigChoice:
    """One configurable ACP ``select`` option (such as model or thought level)."""

    config_id: str
    category: str
    name: str
    current_value: str
    options: tuple[AcpSelectOption, ...]


@dataclass(frozen=True, slots=True)
class AcpResult:
    """How one prompt ended."""

    status: Literal["completed", "partial", "cancelled", "failed"]
    text: str = ""
    stop_reason: str | None = None
    resumable_id: str | None = field(default=None, repr=False)
    error: str | None = None
    tool_calls: int = 0
    permission_denials: int = 0
    completed_tools: int = 0
    usage: dict[str, int] | None = None
    config_choices: tuple[AcpConfigChoice, ...] = ()
    model_choices: tuple[tuple[str, tuple[AcpConfigChoice, ...]], ...] = ()
    applied_model: str | None = None
    applied_thought_level: str | None = None


class AcpClientError(RuntimeError):
    """The adapter could not be started, or broke the protocol."""


_INHERITED_ENV_NAMES = frozenset({
    # Base system and shell
    "APPDATA",
    "COMMONPROGRAMFILES",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LOCALAPPDATA",
    "LOGNAME",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PUBLIC",
    "SHELL",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TERM",
    "TMP",
    "TMPDIR",
    "USER",
    "USERNAME",
    "USERPROFILE",
    "WINDIR",
    # Proxy and certificate trust
    "ALL_PROXY",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NODE_EXTRA_CA_CERTS",
    "NO_PROXY",
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
})
_INHERITED_ENV_PREFIXES = ("XDG_", "LC_")
_INHERITED_ENV_LOWER = frozenset({"all_proxy", "http_proxy", "https_proxy", "no_proxy"})


def _inherited_env() -> dict[str, str]:
    """The host environment an adapter process may see.

    An explicit allowlist: the variables a CLI needs to find its files,
    locale, terminal, proxy and certificate roots. Host credentials and
    unrelated secrets (``DEEPSEEK_API_KEY``, cloud tokens, VCS tokens) stay in
    the host process; a launcher that needs more sets it for its own adapter.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if key in _INHERITED_ENV_NAMES
        or key.lower() in _INHERITED_ENV_LOWER
        or key.startswith(_INHERITED_ENV_PREFIXES)
    }


def _flatten_select_options(
    options: Sequence[
        schema.SessionConfigSelectOption | schema.SessionConfigSelectGroup
    ],
) -> tuple[AcpSelectOption, ...]:
    items: list[AcpSelectOption] = []
    for entry in options:
        entries = (
            entry.options
            if isinstance(entry, schema.SessionConfigSelectGroup)
            else [entry]
        )
        for item in entries:
            if item.value:
                items.append(
                    AcpSelectOption(
                        value=item.value,
                        name=item.name or item.value,
                        description=item.description,
                    )
                )
    return tuple(items)


def _extract_select_config_option(
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ]
    | None,
    category: str,
) -> AcpConfigChoice | None:
    matches = [
        option
        for option in config_options or ()
        if isinstance(option, schema.SessionConfigOptionSelect)
        and option.category == category
        and option.id
    ]
    if len(matches) != 1:
        return None
    option = matches[0]
    flattened = _flatten_select_options(option.options)
    if not flattened:
        return None
    return AcpConfigChoice(
        config_id=option.id,
        category=category,
        name=option.name or category,
        current_value=option.current_value,
        options=flattened,
    )


def _extract_configurable_choices(
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ]
    | None,
) -> tuple[AcpConfigChoice, ...]:
    choices: list[AcpConfigChoice] = []
    for category in ("model", "thought_level"):
        if (
            choice := _extract_select_config_option(config_options, category)
        ) is not None:
            choices.append(choice)
    return tuple(choices)


def _extract_mode_config_option(
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ]
    | None,
    plan_mode: str,
) -> str | None:
    matching: list[str] = []
    for option in config_options or ():
        if (
            not isinstance(option, schema.SessionConfigOptionSelect)
            or option.category != "mode"
        ):
            continue
        for choice in option.options:
            items = (
                choice.options
                if isinstance(choice, schema.SessionConfigSelectGroup)
                else [choice]
            )
            matching.extend(option.id for item in items if item.value == plan_mode)
    return matching[0] if len(matching) == 1 and matching[0] else None


def _text_from_content_block(content: object) -> str:
    if isinstance(content, schema.TextContentBlock):
        return content.text
    if isinstance(content, schema.ResourceLink):
        return f"[{content.name}]({content.uri})"
    if isinstance(content, schema.ImageContentBlock | schema.AudioContentBlock):
        return f"[{content.type}: {content.mime_type}]"
    if isinstance(content, schema.EmbeddedResourceContentBlock):
        resource = content.resource
        if isinstance(resource, schema.TextResourceContents):
            return resource.text
        return f"[resource: {resource.uri}]"
    return ""


def _tool_content_text(item: object) -> str:
    """The text of one ACP tool call content block, whatever its variant."""
    if isinstance(item, schema.FileEditToolCallContent):
        return f"[diff: {item.path}]\n{item.new_text}"
    if isinstance(item, schema.TerminalToolCallContent):
        return f"[terminal: {item.terminal_id}]"
    if isinstance(item, schema.ContentToolCallContent):
        return _text_from_content_block(item.content)
    return ""


def _tool_output_text(update: schema.ToolCallStart | schema.ToolCallProgress) -> str:
    parts: list[str] = []
    for item in update.content or ():
        text = _tool_content_text(item)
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


def _unsupported_client_method(
    method: str,
) -> Callable[..., CoroutineType[Any, Any, Never]]:
    async def handler(self: object, *args: object, **kwargs: object) -> Never:
        raise acp.RequestError.method_not_found(method)

    return handler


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
        self.session_close_supported = False
        self.can_load_session = False
        self.accepting = False
        self.failed = asyncio.Event()
        self.tool_calls_seen = 0
        self.completed_tools = 0
        self.permission_denials = 0
        self.text_chunks: list[str] = []
        self.started_prompt = False
        self.last_activity_monotonic = time.monotonic()
        self.waiting_permission = 0
        self.active_tools: dict[str, str] = {}
        self.finished_tools: set[str] = set()
        self.usage: dict[str, int] | None = None
        self.config_choices: tuple[AcpConfigChoice, ...] = ()
        self.applied_model: str | None = None
        self.applied_thought_level: str | None = None
        self._delivery = asyncio.Lock()

    @property
    def cancelled(self) -> bool:
        return self._cancel is not None and self._cancel.is_set()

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

    connect_mcp = _unsupported_client_method(acp.CLIENT_METHODS["mcp_connect"])
    disconnect_mcp = _unsupported_client_method(acp.CLIENT_METHODS["mcp_disconnect"])
    mcp_message = _unsupported_client_method(acp.CLIENT_METHODS["mcp_message"])

    async def notify_mcp(self, *args: object, **kwargs: object) -> None:
        """Notifications never carry a JSON-RPC error response."""
        logger.debug("Ignored ACP mcp notification")

    read_text_file = _unsupported_client_method(acp.CLIENT_METHODS["fs_read_text_file"])
    write_text_file = _unsupported_client_method(
        acp.CLIENT_METHODS["fs_write_text_file"]
    )
    create_terminal = _unsupported_client_method(acp.CLIENT_METHODS["terminal_create"])
    terminal_output = _unsupported_client_method(acp.CLIENT_METHODS["terminal_output"])
    release_terminal = _unsupported_client_method(
        acp.CLIENT_METHODS["terminal_release"]
    )
    wait_for_terminal_exit = _unsupported_client_method(
        acp.CLIENT_METHODS["terminal_wait_for_exit"]
    )
    kill_terminal = _unsupported_client_method(acp.CLIENT_METHODS["terminal_kill"])
    create_elicitation = _unsupported_client_method(
        acp.CLIENT_METHODS["elicitation_create"]
    )
    complete_elicitation = _unsupported_client_method(
        acp.CLIENT_METHODS["elicitation_complete"]
    )

    async def ext_method(self, method: str, params: dict[str, Any]) -> Any:
        raise acp.RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        """Unknown extension notifications are ignored, as ACP requires."""
        logger.debug("Ignored ACP extension notification %s", method)

    def mode_confirmed(
        self,
        options: Sequence[
            schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
        ],
    ) -> bool:
        if self.required_mode is None:
            return True
        modes = [
            opt
            for opt in options
            if opt.category == "mode" or opt.id == self.required_mode_config_id
        ]
        if self.required_mode_config_id is not None and (
            len(modes) != 1 or modes[0].id != self.required_mode_config_id
        ):
            return False
        return all(
            isinstance(opt, schema.SessionConfigOptionSelect)
            and opt.category == "mode"
            and opt.current_value == self.required_mode
            for opt in modes
        )

    def _check_config_mode_drift(self, update: object) -> bool:
        if not isinstance(update, schema.ConfigOptionUpdate):
            return False
        if not self.mode_confirmed(update.config_options):
            self._fail("The adapter left the required planning mode.")
        return True

    def _select_permission_response(
        self, chosen: str | None, options: list[schema.PermissionOption]
    ) -> schema.RequestPermissionResponse:
        cancelled = schema.RequestPermissionResponse(outcome=schema.DeniedOutcome())
        if not self.active.is_set() or self.error or self.cancelled:
            return cancelled
        allow_once_ids = {opt.option_id for opt in options if opt.kind == "allow_once"}
        if chosen and chosen in allow_once_ids:
            return schema.RequestPermissionResponse(
                outcome=schema.AllowedOutcome(option_id=chosen)
            )
        # Single-tool denial: select an explicit reject option so the adapter
        # can continue the turn instead of interpreting `cancelled` as turn abort.
        self.permission_denials += 1
        reject = next((opt for opt in options if opt.kind == "reject_once"), None)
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
                self._remaining -= _update_bytes(item, update)
                if self._remaining < 0:
                    self._fail("External output exceeds the approved limit")
                    return
                if isinstance(update, schema.ToolCallStart):
                    self.tool_calls_seen += 1
                if item.kind == "usage":
                    self.usage = dict(item.usage) if item.usage else self.usage
                if item.kind == "tool" and item.tool_call_id:
                    if item.status in {"completed", "failed"}:
                        if (
                            item.status == "completed"
                            and item.tool_call_id not in self.finished_tools
                        ):
                            self.completed_tools += 1
                        self.finished_tools.add(item.tool_call_id)
                        self.active_tools.pop(item.tool_call_id, None)
                    elif item.tool_call_id not in self.finished_tools:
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
        if (
            not self.active.is_set()
            or session_id != self.session_id
            or self.error
            or self.cancelled
        ):
            return cancelled
        offered = {option.option_id for option in options}
        if not offered or len(offered) != len(options):
            self.permission_denials += 1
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
                    active=lambda: (
                        self.active.is_set()
                        and not self.error
                        and not self.cancelled
                        and session_id == self.session_id
                    ),
                )
            )
        except Exception as exc:
            self.permission_denials += 1
            logger.warning(
                "ACP permission callback failed for tool_call_id=%s (%s)",
                tool_call.tool_call_id,
                type(exc).__name__,
            )
            return cancelled
        finally:
            self.waiting_permission = max(0, self.waiting_permission - 1)
            self.touch_activity()
        if session_id != self.session_id:
            return cancelled
        return self._select_permission_response(chosen, options)


def _content_update(kind: Literal["text", "thought"], content: object) -> AcpUpdate:
    text = _text_from_content_block(content)
    image = (
        content
        if kind == "text" and isinstance(content, schema.ImageContentBlock)
        else None
    )
    return (
        AcpUpdate(kind=kind, text=text, image=image)
        if text
        else AcpUpdate(kind="other")
    )


def _update_bytes(item: AcpUpdate, update: object) -> int:
    if isinstance(update, (schema.ToolCallStart, schema.ToolCallProgress)):
        return len(update.model_dump_json(exclude_none=True).encode())
    return (
        len(item.text.encode())
        + (len(item.image.data) if item.image else 0)
        + sum(len(step.encode()) + 1 for step in item.plan)
        + 1
    )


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
            tool_started=isinstance(update, schema.ToolCallStart),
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
            plan_statuses=tuple(entry.status for entry in update.entries),
            completed_steps=sum(
                entry.status == "completed" for entry in update.entries
            ),
        )
    if isinstance(update, schema.UsageUpdate):
        return AcpUpdate(kind="usage", usage={"used": update.used, "size": update.size})
    return AcpUpdate(kind="other")


async def _drain_stderr(
    stream: asyncio.StreamReader | None, buffer: deque[str]
) -> None:
    if stream is None:
        return
    tail = b""
    with suppress(OSError):
        while chunk := await stream.read(8192):
            lines = chunk.split(b"\n")
            lines[0] = tail + lines[0]
            tail = lines.pop()[: _STDERR_MAX_LINE_CHARS * 4]
            for raw in lines:
                if line := raw.decode("utf-8", errors="replace").rstrip("\r"):
                    buffer.append(line[:_STDERR_MAX_LINE_CHARS])
        if tail:
            buffer.append(
                tail.decode("utf-8", errors="replace")[:_STDERR_MAX_LINE_CHARS]
            )


@asynccontextmanager
async def _adapter_process(
    launch: AcpLaunch, env: Mapping[str, str]
) -> AsyncIterator[asyncio.subprocess.Process]:
    argv = (launch.program, *launch.arguments)
    pipe = asyncio.subprocess.PIPE
    limit = launch.max_output_bytes + 65536
    if is_windows():
        job = await spawn_in_windows_job(
            argv,
            cwd=launch.cwd,
            env=env,
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            limit=limit,
        )
        try:
            yield job.process
        finally:
            try:
                await job.terminate()
            finally:
                job.close()
        return
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=launch.cwd,
        env=env,
        stdin=pipe,
        stdout=pipe,
        stderr=pipe,
        limit=limit,
        start_new_session=True,
    )
    try:
        yield process
    finally:
        await kill_async_subprocess(process)


async def _shutdown_adapter(
    close: Callable[[], Awaitable[None]], process: asyncio.subprocess.Process
) -> None:
    with suppress(TimeoutError, OSError):
        async with asyncio.timeout(2):
            await close()
    if process.stdin:
        process.stdin.close()
    with suppress(TimeoutError):
        async with asyncio.timeout(0.5):
            await process.wait()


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
            async with _adapter_process(launch, env) as process:
                stderr_task = asyncio.create_task(
                    _drain_stderr(process.stderr, stderr_lines)
                )
                connection = acp.connect_to_agent(client, process.stdin, process.stdout)
                try:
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
                    if client.session_close_supported and client.session_id is not None:
                        await _close_session(connection, client.session_id)
                    await _shutdown_adapter(connection.close, process)
        finally:
            if stderr_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(stderr_task), timeout=1.0)
                except asyncio.CancelledError:
                    stderr_task.cancel()
                    await asyncio.gather(stderr_task, return_exceptions=True)
                    raise
                except (TimeoutError, OSError):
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
            resumable_id=client.session_id
            if client.can_load_session and result.status in {"completed", "partial"}
            else None,
            tool_calls=client.tool_calls_seen,
            completed_tools=client.completed_tools,
            permission_denials=client.permission_denials,
            usage={**(client.usage or {}), **(result.usage or {})} or None,
            config_choices=result.config_choices or client.config_choices,
            applied_model=result.applied_model or client.applied_model,
            applied_thought_level=result.applied_thought_level
            or client.applied_thought_level,
        )
    except (OSError, acp.RequestError, ValidationError, ValueError):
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
            completed_tools=client.completed_tools,
            permission_denials=client.permission_denials,
        )


async def _close_session(connection: _AcpConnection, session_id: str) -> None:
    """Let an adapter that supports it release the Session before exit."""
    with suppress(TimeoutError, acp.RequestError, OSError, ValidationError):
        async with asyncio.timeout(2):
            await connection.close_session(session_id)


async def _configure_plan_mode(
    client: _HostClient,
    connection: _AcpConnection,
    session: schema.NewSessionResponse,
    plan_mode: str,
) -> list[schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean]:
    if not plan_mode:
        raise AcpClientError("The requested planning mode is unavailable.")
    config_id = _extract_mode_config_option(session.config_options, plan_mode)
    if config_id is not None:
        # Prefer ACP 1.0 configOptions because the reply echoes currentValue.
        client.required_mode = plan_mode
        client.required_mode_config_id = config_id
        applied = await connection.set_config_option(
            config_id=config_id, session_id=session.session_id, value=plan_mode
        )
        if not client.mode_confirmed(applied.config_options):
            raise AcpClientError("The requested planning mode is unavailable.")
        return list(applied.config_options)
    modes = session.modes
    offered = [mode.id for mode in modes.available_modes] if modes is not None else []
    if offered.count(plan_mode) != 1:
        raise AcpClientError("The requested planning mode is unavailable.")
    # Set before the call: a drift notification can arrive while it runs.
    client.required_mode = plan_mode
    await connection.set_session_mode(session_id=session.session_id, mode_id=plan_mode)
    return list(session.config_options or ())


async def _configure_select_option(
    connection: _AcpConnection,
    session_id: str,
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ],
    category: str,
    desired_value: str,
) -> tuple[
    list[schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean], str
]:
    label = category.replace("_", " ")
    choice = _extract_select_config_option(config_options, category)
    if choice is None or desired_value not in {opt.value for opt in choice.options}:
        raise AcpClientError(f"The requested {label} ({desired_value}) is unavailable.")
    if choice.current_value == desired_value:
        return config_options, desired_value
    applied = await connection.set_config_option(
        config_id=choice.config_id, session_id=session_id, value=desired_value
    )
    updated = [
        option for option in applied.config_options if option.id == choice.config_id
    ]
    if (
        len(updated) != 1
        or updated[0].category != category
        or updated[0].current_value != desired_value
    ):
        raise AcpClientError(f"The requested {label} ({desired_value}) is unavailable.")
    return list(applied.config_options), desired_value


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


def _agent_auth_methods(
    initialized: schema.InitializeResponse,
) -> tuple[schema.AuthMethodAgent, ...]:
    methods: list[schema.AuthMethodAgent] = []
    for method in initialized.auth_methods or ():
        if not method.id:
            continue
        if isinstance(method, schema.AuthMethodAgent):
            methods.append(method)
        elif not method.model_fields_set.intersection({"type", "args", "env"}):
            # SDK 1.0 chooses the first union member (terminal) even for a
            # legacy untagged agent method. Never execute terminal arguments.
            methods.append(schema.AuthMethodAgent(id=method.id, name=method.name))
    return tuple(methods)


async def _new_or_loaded_session(
    connection: _AcpConnection, launch: AcpLaunch
) -> schema.NewSessionResponse:
    session_id = launch.load_session_id
    if not session_id:
        return await connection.new_session(cwd=str(launch.cwd))
    # Replay notifications are ignored until the selected read-only mode is confirmed.
    restored = await connection.load_session(cwd=str(launch.cwd), session_id=session_id)
    if restored is None:
        raise AcpClientError("The adapter could not load the previous session.")
    return schema.NewSessionResponse(
        session_id=session_id,
        modes=restored.modes,
        config_options=restored.config_options,
    )


async def _open_session(
    client: _HostClient,
    connection: _AcpConnection,
    launch: AcpLaunch,
    initialized: schema.InitializeResponse,
) -> schema.NewSessionResponse:
    try:
        return await _new_or_loaded_session(connection, launch)
    except acp.RequestError as exc:
        methods = _agent_auth_methods(initialized)
        if (
            exc.code != _AUTH_REQUIRED_CODE
            or not methods
            or launch.on_authenticate is None
        ):
            raise
        client.waiting_permission += 1
        try:
            chosen = await launch.on_authenticate(methods)
        finally:
            client.waiting_permission -= 1
            client.touch_activity()
        if (
            not chosen
            or not any(m.id == chosen for m in methods)
            or sum(m.id == chosen for m in initialized.auth_methods or ()) != 1
        ):
            raise
    if client.cancelled:
        raise asyncio.CancelledError
    await connection.authenticate(method_id=chosen)
    return await _new_or_loaded_session(connection, launch)


async def _report_status(launch: AcpLaunch, text: str) -> None:
    if launch.on_status is None:
        return
    with suppress(Exception):
        await launch.on_status(text)


def _record_current_choices(
    client: _HostClient,
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ],
) -> tuple[AcpConfigChoice, ...]:
    choices = _extract_configurable_choices(config_options)
    client.config_choices = choices
    if client.applied_model is None:
        model_choice = _extract_select_config_option(config_options, "model")
        client.applied_model = (
            model_choice.current_value if model_choice is not None else None
        )
    if client.applied_thought_level is None:
        thought_choice = _extract_select_config_option(config_options, "thought_level")
        client.applied_thought_level = (
            thought_choice.current_value if thought_choice is not None else None
        )
    return choices


async def _probe_all_model_choices(
    connection: _AcpConnection,
    session_id: str,
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ],
) -> tuple[tuple[str, tuple[AcpConfigChoice, ...]], ...]:
    model_choice = _extract_select_config_option(config_options, "model")
    if model_choice is None:
        return ()
    by_model: dict[str, tuple[AcpConfigChoice, ...]] = {}
    if model_choice.current_value:
        by_model[model_choice.current_value] = _extract_configurable_choices(
            config_options
        )
    for opt in model_choice.options[:64]:
        if opt.value in by_model:
            continue
        try:
            applied = await connection.set_config_option(
                config_id=model_choice.config_id, session_id=session_id, value=opt.value
            )
            by_model[opt.value] = _extract_configurable_choices(
                list(applied.config_options)
            )
        except (acp.RequestError, AcpClientError, ValidationError):
            continue
    return tuple(by_model.items())


def _probe_result(
    client: _HostClient,
    launch: AcpLaunch,
    initialized: schema.InitializeResponse,
    plan_mode: str | None,
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ],
    model_choices: tuple[tuple[str, tuple[AcpConfigChoice, ...]], ...] = (),
) -> AcpResult:
    agent_caps = initialized.agent_capabilities
    choices = _record_current_choices(client, config_options)
    model_choice = _extract_select_config_option(config_options, "model")
    thought_choice = _extract_select_config_option(config_options, "thought_level")
    info = initialized.agent_info
    name = f"{info.name} {info.version}" if info else launch.provider
    lines = [
        f"**{name}** · ACP {initialized.protocol_version}",
        "",
        f"- Session opened in `{launch.cwd}`",
        f"- Confirmed mode: {plan_mode}",
        f"- Session loading advertised: {bool(agent_caps and agent_caps.load_session)}",
    ]
    if model_choice is not None:
        lines.append(
            f"- Adapter default model: {model_choice.current_value} ({len(model_choice.options)} available)"
        )
    if thought_choice is not None:
        lines.append(
            f"- Adapter default thinking level: {thought_choice.current_value} ({len(thought_choice.options)} available)"
        )
    return AcpResult(
        status="completed",
        text="\n".join(lines),
        config_choices=choices,
        model_choices=model_choices,
        applied_model=client.applied_model,
        applied_thought_level=client.applied_thought_level,
    )


async def _apply_launch_choices(
    client: _HostClient,
    connection: _AcpConnection,
    session_id: str,
    launch: AcpLaunch,
    config_options: list[
        schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
    ],
) -> list[schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean]:
    for category, desired in (
        ("model", launch.model),
        ("thought_level", launch.thought_level),
    ):
        if desired is None:
            continue
        config_options, _ = await _configure_select_option(
            connection, session_id, config_options, category, desired
        )
        if client.error:
            raise AcpClientError(client.error)
        if not client.mode_confirmed(config_options):
            raise AcpClientError("The adapter left the required planning mode.")
        if launch.model is not None:
            model = _extract_select_config_option(config_options, "model")
            if model is None or model.current_value != launch.model:
                raise AcpClientError(
                    f"The requested model ({launch.model}) is unavailable."
                )
        if client.cancelled:
            break
    _record_current_choices(client, config_options)
    return config_options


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
        await _report_status(launch, f"Starting {launch.provider} adapter…")
        initialized = await connection.initialize(
            protocol_version=acp.PROTOCOL_VERSION,
            client_info=schema.Implementation(name=client_name, version=client_version),
        )
        if initialized.protocol_version != acp.PROTOCOL_VERSION:
            raise AcpClientError("Unsupported ACP protocol version.")
        auth_methods = tuple(
            method.name or method.id for method in initialized.auth_methods or ()
        )
        agent_caps = initialized.agent_capabilities
        client.can_load_session = bool(agent_caps and agent_caps.load_session)
        if launch.load_session_id and not client.can_load_session:
            raise AcpClientError("The adapter cannot load previous sessions.")
        session_caps = (
            agent_caps.session_capabilities if agent_caps is not None else None
        )
        client.session_close_supported = (
            session_caps is not None and session_caps.close is not None
        )
        await _report_status(launch, "Opening ACP session…")
        session = await _open_session(client, connection, launch, initialized)
        if not session.session_id.strip():
            raise AcpClientError("Missing ACP session identity.")
        client.session_id = session.session_id
        current_config_options = list(session.config_options or ())
        if plan_mode is not None:
            current_config_options = await _configure_plan_mode(
                client, connection, session, plan_mode
            )
        if client.error:
            raise AcpClientError(client.error)
        if not client.cancelled:
            current_config_options = await _apply_launch_choices(
                client, connection, session.session_id, launch, current_config_options
            )
        if not launch.probe_only and not client.cancelled:
            await _report_status(launch, f"Waiting for {launch.provider} response…")
        if client.cancelled:
            return AcpResult(status="cancelled")
        if client.error:
            raise AcpClientError(client.error)
        if launch.probe_only:
            model_choices = (
                await _probe_all_model_choices(
                    connection, session.session_id, current_config_options
                )
                if launch.probe_all_models and not client.cancelled
                else ()
            )
            return _probe_result(
                client,
                launch,
                initialized,
                plan_mode,
                current_config_options,
                model_choices=model_choices,
            )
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
    except (AcpClientError, ValidationError) as exc:
        return AcpResult(
            status="failed",
            error=(
                "The adapter sent an invalid response."
                if isinstance(exc, ValidationError)
                else str(exc)
            ),
        )
    except TimeoutError:
        return AcpResult(
            status="failed",
            error=f"The adapter did not answer within {_effective_timeouts(launch)[3]:g} s",
        )
    except acp.RequestError as exc:
        return _request_error_result(exc, launch.provider, auth_methods)


def _terminal_result(
    response: schema.PromptResponse, error: str | None, cancel: asyncio.Event | None
) -> AcpResult:
    reason = str(response.stop_reason)
    usage = _prompt_usage(response)
    if reason == "cancelled" or (cancel is not None and cancel.is_set()):
        return AcpResult(status="cancelled", stop_reason=reason, usage=usage)
    if not error and reason == "max_turn_requests":
        return AcpResult(status="partial", stop_reason=reason, usage=usage)
    if error or reason != "end_turn":
        return AcpResult(
            status="failed",
            stop_reason=reason,
            error=error or f"Prompt stopped: {reason}",
            usage=usage,
        )
    return AcpResult(status="completed", stop_reason=reason, usage=usage)


def _prompt_usage(response: schema.PromptResponse) -> dict[str, int] | None:
    usage = response.usage
    if usage is None:
        return None
    dumped = usage.model_dump(mode="json", by_alias=False)
    counts = {key: value for key, value in dumped.items() if isinstance(value, int)}
    return counts or None


def _effective_timeouts(launch: AcpLaunch) -> tuple[float, float, float, float]:
    cap = launch.timeout_seconds
    if cap is None:
        return (
            launch.startup_timeout_seconds,
            launch.idle_timeout_seconds,
            launch.tool_idle_timeout_seconds,
            launch.max_total_timeout_seconds,
        )
    return (
        min(launch.startup_timeout_seconds, cap),
        min(launch.idle_timeout_seconds, cap),
        min(launch.tool_idle_timeout_seconds, cap),
        min(launch.max_total_timeout_seconds, cap),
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
    poll = min(
        0.25,
        max(0.02, min(startup_limit, idle_limit, tool_idle_limit, max_total_limit) / 4),
    )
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
                with suppress(Exception):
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
    "AcpConfigChoice",
    "AcpLaunch",
    "AcpResult",
    "AcpSelectOption",
    "AcpUpdate",
    "OnPermission",
    "OnStatus",
    "OnUpdate",
    "PermissionRequest",
    "public_update",
    "run_prompt",
]
