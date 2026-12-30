"""The commands the adapter sends through the Session API.

``SessionApiCommands`` sends one root Session's Turn, callback, compaction and
model-switch commands, and the tools the app server runs, with replies shaped
like the Runtime's own. Every ``config/write`` goes through one
``SessionConfigWriter``, so two changes never undo each other. Its stream
raises ``SessionEventGapError`` when it cannot resume. ``rename_session`` and
``delete_session`` use the catalog. Commands the API cannot carry go to the
Runtime directly: on a local Session, display content and an ``injected`` Turn
start; other settings changes and a model switch while a Turn is reserved.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import replace
from functools import partial
import json
import logging
import os
from typing import TYPE_CHECKING, Any, Protocol, assert_never, cast

from pydantic import JsonValue

from agere.app_server._config_writer import SessionConfigWriter
from agere.app_server._session_api_processes import (
    ProcessRefusals,
    local_process_refusals,
    read_process_output,
    stop_process,
)
from agere.app_server._session_commands import (
    Accepted,
    CommandResult,
    DirectCommands,
    SessionCommands,
    StartedTurn,
    accepted,
    turn_started,
)
from agere.app_server._session_projection import CLIENT_INTERRUPT
from agere.app_server._time import now_ms
from agere.app_server.approvals.gate import ListedSubagent
from agere.app_server.models import (
    ContentBlock as AgereContentBlock,
    ImageContentBlock as AgereImageContentBlock,
    InlineImageSource,
    TextContentBlock as AgereTextContentBlock,
    UserInputCallbackOutput,
)
from agere.app_server.protocol import (
    CallbackResult,
    CallbackResultParams,
    TurnInterruptParams,
    TurnStartParams,
    TurnSteerParams,
)
from agere.user_content import UserBlobResource, UserResourceLink, UserTextResource
from agere_local_harness.agere import (
    HarnessConfigurationRejectedError,
    HarnessSessionError,
    HarnessSessionNotFoundError,
    HarnessStaleTurnError,
    HarnessTurnConflictError,
    HarnessTurnQueueIdempotencyConflictError,
    SessionConfig,
    UnifiedHarnessSessionBackend,
    UnifiedHarnessSessionBackendHost,
)
from agere_local_harness.agere._runtime_config import LocalRuntimeAdapterConfig
from agere_local_harness.agere._session_api_config import (
    COMPLETION_FIELDS_APPLIED,
    AppliedCompletion,
    SessionConfigRejectedError as LocalSessionConfigRejectedError,
)
from agere_local_harness.agere._session_api_events import SessionApiEventGapError
from agere_local_harness.agere._session_api_extensions import StreamBatch
from agere_local_harness.agere._session_api_transport import (
    ChildSessions,
    LocalSessionApiTransport,
    session_api_view_of,
)
from agere_local_harness.protocol import RustHarnessConfig
from agere_local_harness.session_api.app_server.session import (
    UnsupportedSessionProcedureError,
)
from agere_local_harness.session_api.app_server.session.models import (
    AgentConfig,
    CallbackResult as ApiCallbackResult,
    ContentBlock,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    MaterializedSkillDefinition,
    McpSourceConfiguration,
    ProtocolError,
    ResourceLinkContentBlock,
    Session,
    SessionModel,
    SubagentConfig,
    TextContentBlock,
    ToolDefinition,
)
from agere_local_harness.session_api.app_server.session.procedures import (
    BranchingRewindParams as ApiRewindParams,
    BranchingRewindResponse as ApiRewindResponse,
    CallbackResultParams as ApiCallbackResultParams,
    CallbackResultResponse as ApiCallbackResultResponse,
    CatalogDeleteParams,
    CatalogDeleteResponse,
    CatalogRenameParams,
    CatalogRenameResponse,
    EventsReadParams,
    HostEffectRecordParams,
    HostEffectRecordResponse,
    SessionCompactParams as ApiCompactParams,
    SessionCompactResponse as ApiCompactResponse,
    SessionReadParams as ApiReadParams,
    SessionReadResponse as ApiReadResponse,
    TurnInterruptParams as ApiInterruptParams,
    TurnInterruptResponse as ApiInterruptResponse,
    TurnStartParams as ApiTurnStartParams,
    TurnStartResponse as ApiTurnStartResponse,
    TurnSteerParams as ApiTurnSteerParams,
    TurnSteerResponse as ApiTurnSteerResponse,
)
from agere_local_harness.session_api.app_server.session.transport import (
    ChildSessionProcedureRefusedError,
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionConfigRejectedError,
    SessionIdempotencyConflictError,
    SessionTurnConflictError,
)
from agere_local_harness.session_protocol import (
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessStopResult,
)

if TYPE_CHECKING:
    from agere.app_server.approvals import ApprovalTransport
    from agere_local_harness.session_protocol import HostEffectRecord, JsonObject

logger = logging.getLogger(__name__)


# A Session API reply names an opaque API event ID, which Agere clients cannot
# use, so the adapter reports its own last event ID instead.
_ACCEPTED = CommandResult(response=Accepted(accepted=True, last_event_id=None))


type RefusalTranslation = Callable[
    [Callable[[], Awaitable[str | None]]], AbstractAsyncContextManager[None]
]
"""Turns a runtime's Session API refusals into the Runtime errors the adapter maps.

It receives a reader of the active Turn ID, which a Turn conflict names.
"""


class SessionEventGapError(LookupError):
    """The Session's event stream cannot resume after the cursor it was given.

    The runtime no longer holds the events after it, or never gave it. Nothing
    changed on the Session: read it again, then follow the stream from the new
    read's bookmark.
    """


type StreamGapTranslation = Callable[[], AbstractAsyncContextManager[None]]
"""Turns a runtime's own "cannot resume after this cursor" error into
``SessionEventGapError``."""


class SessionApiCommands(SessionCommands):
    """The Session API commands of one root Session and its subagents."""

    def __init__(
        self,
        session: UnifiedHarnessSessionBackend,
        children: ChildSessions | None = None,
        *,
        transport: LocalSessionApiTransport,
        refusals: RefusalTranslation | None = None,
        stream_gaps: StreamGapTranslation | None = None,
        process_refusals: ProcessRefusals = local_process_refusals,
        approvals: ApprovalTransport | None = None,
        direct: DirectCommands | None = None,
    ) -> None:
        self._session = session
        self._children = children
        self._direct = direct
        self.approvals = approvals
        """Set when the approval gate answers the Session's approvals."""
        self.transport = transport
        self.refusals: RefusalTranslation = refusals or _runtime_errors
        self.translate_stream_gaps: StreamGapTranslation = (
            stream_gaps or _runtime_stream_gaps
        )
        self._process_refusals = process_refusals
        self._config = SessionConfigWriter(transport, session.session_id)
        self._known_subagents: set[str] = set()
        self._opened = False
        self._open_lock = asyncio.Lock()

    @classmethod
    def local(
        cls,
        session: UnifiedHarnessSessionBackend,
        host: UnifiedHarnessSessionBackendHost | None = None,
    ) -> SessionApiCommands:
        """The commands of a local runtime Session, over its local transport."""
        return cls(
            session,
            host,
            transport=LocalSessionApiTransport(
                session, session_api_view_of(session), children=host
            ),
            direct=DirectCommands(session, host),
        )

    async def ensure_open(self) -> None:
        async with self._open_lock:
            if self._opened:
                return
            await self.transport.open()
            self._opened = True

    async def close(self) -> None:
        if self._opened:
            await self.transport.close()
            self._opened = False

    async def read_stream(self, params: EventsReadParams) -> AsyncIterator[StreamBatch]:
        """The Session's event stream after ``params.after_event_id``.

        Raises ``SessionEventGapError`` when it cannot resume after that
        cursor, whichever runtime serves the Session.
        """
        stream = cast(AsyncGenerator[StreamBatch], self.transport.read_stream(params))
        async with self.translate_stream_gaps(), aclosing(stream):
            async for batch in stream:
                yield batch

    async def record_host_effect(self, record: HostEffectRecord) -> None:
        if self._direct is None:
            await self._session.record_host_effect(record)
            return
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/hostEffect/record",
                HostEffectRecordParams(
                    session_id=self._session.session_id,
                    id=record.id,
                    title=record.title,
                    turn_id=record.turn_id,
                    created_at=record.created_at,
                    updated_at=record.updated_at,
                    detail=record.detail,
                    state=record.state,
                ),
                HostEffectRecordResponse,
            )

    async def stop_background_process(
        self, session_id: str, process_id: str
    ) -> BackgroundProcessStopResult:
        await self._require_known_session(session_id)
        await self.ensure_open()
        try:
            return await stop_process(
                self.transport, self._process_refusals, session_id, process_id
            )
        except UnsupportedSessionProcedureError as exc:
            # The Session API stops only a loaded subagent's processes.
            if (
                session_id == self._session.session_id
                or self._children is None
                or self._children.live_child(self._session.session_id, session_id)
                is not None
            ):
                raise
            raise HarnessSessionError(
                "subagent_not_loaded",
                "The subagent that started this process is not loaded",
                details={"process_id": process_id},
            ) from exc

    async def read_background_process_output(
        self, session_id: str, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputResult:
        await self._require_known_session(session_id)
        await self.ensure_open()
        if request.from_end and self._direct is not None:
            # The Session API streams from the oldest output kept: the local
            # runtime reads the newest page at once.
            return await self._direct.read_background_process_output(
                session_id, request
            )
        return await read_process_output(
            self.transport, self._process_refusals, session_id, request
        )

    async def start_turn(
        self,
        params: TurnStartParams,
        *,
        content_meta: JsonObject | None = None,
        external: bool = False,
    ) -> CommandResult[StartedTurn]:
        if external and (
            content_meta is not None
            or params.user_display_content is not None
            or params.injected
        ):
            raise ValueError("An orchestration turn requires direct user input")
        if content_meta is not None:
            return turn_started(
                await self._session.start_turn(params, content_meta=content_meta)
            )
        if params.user_display_content is not None or params.injected:
            # The local transport takes no display content.
            return turn_started(await self._session.start_turn(params))
        message = await api_blocks(params.message)
        context_messages = list(params.context_messages)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            response = await self.transport.request(
                "app_server/session/external/lead"
                if external
                else "app_server/session/turn/start",
                ApiTurnStartParams(
                    idempotency_key=params.idempotency_key,
                    session_id=params.session_id,
                    message_entry_id=params.client_user_message_id,
                    message=message,
                    context_messages=context_messages,
                ),
                ApiTurnStartResponse,
            )
        return CommandResult(
            response=StartedTurn(
                id=response.turn.id,
                session_id=params.session_id,
                # The Session API's TurnState may omit it, for example while a
                # runtime's pre-turn Hook is still deciding.
                started_at=response.turn.started_at or now_ms(),
            )
        )

    async def steer_turn(
        self, params: TurnSteerParams, *, content_meta: JsonObject | None = None
    ) -> CommandResult[Accepted]:
        if content_meta is not None:
            return accepted(
                await self._session.steer_turn(params, content_meta=content_meta)
            )
        if params.user_display_content is not None:
            # The local transport takes no display content.
            return accepted(await self._session.steer_turn(params))
        message = await api_blocks(params.message)
        context_messages = list(params.context_messages)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/turn/steer",
                ApiTurnSteerParams(
                    idempotency_key=params.idempotency_key,
                    session_id=params.session_id,
                    expected_turn_id=params.expected_turn_id,
                    message_entry_id=params.client_user_message_id,
                    message=message,
                    context_messages=context_messages,
                ),
                ApiTurnSteerResponse,
            )
        return _ACCEPTED

    async def start_scheduled_turn(
        self, params: TurnStartParams, loop_id: str, *, content_meta: JsonObject | None
    ) -> CommandResult[StartedTurn]:
        """A fired ``/loop``."""
        return turn_started(
            await self._session.start_scheduled_turn(
                params, loop_id, content_meta=content_meta
            )
        )

    async def interrupt_turn(
        self, params: TurnInterruptParams, *, reason: str | None = None
    ) -> CommandResult[Accepted]:
        await self._require_known_session(params.session_id)
        await self.ensure_open()
        interrupt = ApiInterruptParams(
            session_id=params.session_id,
            expected_turn_id=params.expected_turn_id,
            # Default to the reason the direct path's runtime records, so both
            # paths agree on a client's interrupt (goal accounting checks
            # USER_INTERRUPT_REASONS).
            reason=CLIENT_INTERRUPT if reason is None else reason,
        )
        try:
            async with self.refusals(partial(self._active_turn_id, params.session_id)):
                await self.transport.request(
                    "app_server/session/turn/interrupt", interrupt, ApiInterruptResponse
                )
        except UnsupportedSessionProcedureError as exc:
            if (
                params.session_id != self._session.session_id
                and self._children is not None
                and self._children.live_child(
                    self._session.session_id, params.session_id
                )
                is None
            ):
                raise HarnessStaleTurnError(None) from exc
            raise
        return _ACCEPTED

    async def respond_to_callback(
        self, params: CallbackResultParams
    ) -> CommandResult[Accepted]:
        """Answer a callback of this Session or of one of its subagents."""
        await self._require_known_session(params.session_id)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/callback/result",
                ApiCallbackResultParams.model_validate({
                    "sessionId": params.session_id,
                    "result": params.result.model_dump(mode="json", by_alias=True),
                }),
                ApiCallbackResultResponse,
            )
        return _ACCEPTED

    async def answer_question(
        self, params: CallbackResultParams, callback_id: str
    ) -> CommandResult[Accepted]:
        """Answer a question to the user, the ``client_tool`` callback
        ``callback_id``, with the client's answer in ``params``.
        """
        await self._require_known_session(params.session_id)
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            await self.transport.request(
                "app_server/session/callback/result",
                ApiCallbackResultParams(
                    session_id=params.session_id,
                    result=question_answer(callback_id, params.result),
                ),
                ApiCallbackResultResponse,
            )
        return _ACCEPTED

    async def compact(self, instructions: str | None) -> ApiCompactResponse:
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            return await self.transport.request(
                "app_server/session/compact",
                ApiCompactParams(
                    session_id=self._session.session_id, instructions=instructions
                ),
                ApiCompactResponse,
            )

    async def rewind(
        self, before_message_entry_id: str, *, idempotency_key: str | None = None
    ) -> ApiRewindResponse:
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            return await self.transport.request(
                "app_server/branching/rewind",
                ApiRewindParams(
                    idempotency_key=idempotency_key,
                    session_id=self._session.session_id,
                    before_message_entry_id=before_message_entry_id,
                ),
                ApiRewindResponse,
            )

    async def running_background_processes(self) -> list[tuple[str, str]]:
        """Running background processes ``(process_id, command)`` on this Session."""
        await self.ensure_open()
        async with self.refusals(self._active_turn_id):
            read = await self.transport.request(
                "app_server/session/read",
                ApiReadParams(session_id=self._session.session_id),
                ApiReadResponse,
            )
        return [
            (process.process_id, process.command)
            for process in read.state.background_processes
            if process.status == "running"
        ]

    async def rename(self, title: str) -> Session:
        """Rename this Session through ``catalog/rename``; see ``rename_session``.

        The local transport does not serve the catalog and refuses it with
        ``UnsupportedSessionProcedureError``: rename a local Session through its
        Host. This serves a transport that does.
        """
        await self.ensure_open()
        return await rename_session(self.transport, self._session.session_id, title)

    async def apply_config(
        self, config: SessionConfig, *, allow_reserved_turn: bool = False
    ) -> None:
        """Apply Agere's settings: a model switch goes through ``config/write``.

        Any other change goes to the Runtime directly, as does one applied past
        a reserved Turn, because ``config/write`` needs an idle Session. On a
        target Session, the model goes through ``config/write`` and the rest
        stays with the app server: the approval gate reads the approval policy
        from the adapter.
        """
        if (
            not allow_reserved_turn
            and not self._session.ephemeral
            and _is_model_switch(
                self._session.core_config, self._session.adapter_config, config
            )
        ):
            try:
                await self._write_model(config)
            except LocalSessionConfigRejectedError:
                logger.info("config/write refused a model switch; pushing directly")
            else:
                await self._apply_model_alias(config.local.active_model_alias)
                return
        await self._session.apply_config(
            config, allow_reserved_turn=allow_reserved_turn
        )

    async def _apply_model_alias(self, alias: str | None) -> None:
        """Give the Runtime the alias of the model ``config/write`` switched to.

        ``completion`` carries no alias, so the write leaves the Runtime without
        one; pre_llm hooks report it. Best effort: the switch has landed, and a
        Turn or a compaction started since the write refuses this push, so
        hooks then report the model by its name until the next configuration.
        """
        core, local = self._session.core_config, self._session.adapter_config
        if core is None or local is None or local.active_model_alias == alias:
            return
        try:
            await self._session.apply_config(
                SessionConfig(core=core, local=replace(local, active_model_alias=alias))
            )
        except HarnessSessionError:
            logger.info(
                "the model alias waits for the next configuration", exc_info=True
            )

    async def _write_model(self, config: SessionConfig) -> None:
        """Write the model, its settings and its resolved limits to ``completion``."""
        await self.ensure_open()
        facts = config.core.settings.context.model_facts

        def with_model(current: AgentConfig) -> AgentConfig:
            # The write is the whole configuration: a key the new model leaves
            # unset, such as ``top_p``, must not keep the previous model's value.
            return current.model_copy(
                update={
                    "completion": {
                        **_kept_by_switch(current.completion),
                        **AppliedCompletion.of(config.local.active_model, facts).dump(),
                    },
                    "auto_compact_threshold": facts.compaction_threshold,
                }
            )

        await self._config.update(with_model)

    async def write_tools(self, tools: Sequence[ToolDefinition]) -> bool:
        """Make ``tools`` the Session's ``AgentConfig.tools``."""
        await self.ensure_open()
        written = list(tools)
        try:
            await self._config.update(
                lambda current: current.model_copy(update={"tools": written})
            )
        except HarnessTurnConflictError as exc:
            # The local runtime refuses it as its own Turn conflict.
            raise SessionTurnConflictError(str(exc)) from exc
        except HarnessConfigurationRejectedError as exc:
            raise SessionConfigRejectedError(
                str(exc), code="invalid_config", fields=("tools",)
            ) from exc
        return True

    async def write_mcps(self, mcps: Mapping[str, McpSourceConfiguration]) -> None:
        written = dict(mcps)
        async with self.refusals(self._active_turn_id):
            await self._config.update(
                lambda current: current.model_copy(update={"mcps": written}), force=True
            )

    async def write_plugins(
        self,
        build: Callable[
            [AgentConfig], tuple[Sequence[Any], str | None, Mapping[str, Any]]
        ],
    ) -> None:
        def _apply(current: AgentConfig) -> AgentConfig:
            skills, skill_catalog_fingerprint, subagents = build(current)
            coerced_skills = [
                s
                if isinstance(s, MaterializedSkillDefinition)
                else MaterializedSkillDefinition.model_validate(
                    s.model_dump(mode="json", by_alias=True)
                )
                for s in skills
            ]
            return current.model_copy(
                update={
                    "skills": coerced_skills,
                    "skill_catalog_fingerprint": skill_catalog_fingerprint,
                    "builtins": current.builtins.model_copy(
                        update={"skills": bool(coerced_skills)}
                    ),
                    "subagents": {
                        k: v
                        if isinstance(v, SubagentConfig)
                        else SubagentConfig.model_validate(
                            v.model_dump(mode="json", by_alias=True)
                        )
                        for k, v in subagents.items()
                    },
                }
            )

        async with self.refusals(self._active_turn_id):
            await self._config.update(_apply, force=True)

    async def move_to(self, workdir: str, config: SessionConfig) -> None:
        """Move the Session to ``workdir``, on the ``config`` built there."""
        await self.ensure_open()

        def moved(current: AgentConfig) -> AgentConfig:
            return current.model_copy(
                update={
                    "workdir": workdir,
                    "instructions": config.core.system_instructions,
                }
            )

        async with self.refusals(self._active_turn_id):
            await self._config.update(moved)

    async def enter_folder(self, workdir: str) -> None:
        """Move a Session to ``workdir`` from one of its Turn's tool calls."""
        await self.ensure_open()

        def moved(current: AgentConfig) -> AgentConfig:
            return current.model_copy(update={"workdir": workdir})

        async with self.refusals(self._active_turn_id):
            try:
                await self._config.update(moved)
            except Exception:
                if not await self.runs_in(workdir):
                    raise
                logger.warning("A Session move committed, then failed", exc_info=True)

    async def runs_in(self, workdir: str) -> bool:
        """Whether the runtime's configuration names ``workdir``: where a move
        whose write failed or was interrupted left the Session. False when the
        configuration cannot be read.
        """
        try:
            # Changing nothing, it only reads the configuration.
            current = await self._config.update(lambda current: current)
        except Exception:
            logger.warning(
                "Could not read where a failed move left the Session", exc_info=True
            )
            return False
        return current.workdir is not None and os.path.normpath(
            current.workdir
        ) == os.path.normpath(workdir)

    async def answer_client_tool(
        self, session_id: str, result: ApiCallbackResult
    ) -> None:
        """Answer a ``client_tool`` callback of this Session or of one of its subagents.

        Raises ``SessionCallbackSettledError`` when the callback already closed,
        for example because its Turn was interrupted.
        """
        await self._require_known_session(session_id)
        await self.ensure_open()
        await self.transport.request(
            "app_server/session/callback/result",
            ApiCallbackResultParams(session_id=session_id, result=result),
            ApiCallbackResultResponse,
        )

    async def _require_known_session(self, session_id: str) -> None:
        """Refuse a Session that is neither this one nor one of its subagents."""
        root_id = self._session.session_id
        if session_id == root_id or session_id in self._known_subagents:
            return
        if self._children is not None and self._children.references_child(
            root_id, session_id
        ):
            return
        raise HarnessSessionNotFoundError(session_id)

    async def _active_turn_id(self, session_id: str | None = None) -> str | None:
        response = await self.transport.request(
            "app_server/session/read",
            ApiReadParams(
                session_id=self._session.session_id
                if session_id is None
                else session_id
            ),
            ApiReadResponse,
        )
        return response.state.active_turn_id


async def _lists_subagent(
    approvals: ApprovalTransport, root_id: str, session_id: str
) -> bool:
    """Whether ``subagents/list`` lists ``session_id`` under ``root_id``; no on failure."""
    try:
        lookup = await approvals.subagent_profile(root_id, session_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "Subagent lookup for %s failed; refusing it", session_id, exc_info=True
        )
        return False
    return isinstance(lookup, ListedSubagent)


class RequestTransport(Protocol):
    """The slice of ``SessionTransport`` that the catalog commands need."""

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT: ...


async def rename_session(
    transport: RequestTransport, session_id: str, title: str
) -> Session:
    """Give a Session a new title through ``catalog/rename``.

    The title is stripped, and an empty one is refused before any request, as
    the local Host refuses it. Returns the Session as the catalog now lists it.
    Errors go through the same mapping as every other command, so a caller
    handles one set of Runtime errors whatever the command.
    """
    normalized = title.strip()
    if not normalized:
        raise ValueError("Session title cannot be empty.")
    async with _runtime_errors(_no_active_turn):
        response = await transport.request(
            "app_server/catalog/rename",
            CatalogRenameParams(session_id=session_id, title=normalized),
            CatalogRenameResponse,
        )
    return response.session


async def delete_session(
    transport: RequestTransport, session_id: str
) -> CatalogDeleteResponse:
    """Delete a root Session and its subagent Sessions through ``catalog/delete``.

    Errors go through the same mapping as every other command: a subagent's
    Session is refused with the Runtime's own refusal, and an unknown Session
    or one another process holds keep the Runtime's errors.
    """
    async with _runtime_errors(_no_active_turn):
        return await transport.request(
            "app_server/catalog/delete",
            CatalogDeleteParams(session_id=session_id),
            CatalogDeleteResponse,
        )


QUESTION_DELIVERY_FAILED = "callback_delivery_failed"
"""The error code of a question the client refused or could not show."""


def question_answer(callback_id: str, result: CallbackResult) -> ApiCallbackResult:
    """The tool result of a question to the user, from the client's callback result.

    The model reads the answer as JSON text, with the answer as the structured
    output, as on the direct path. An error, such as a client that could not
    show the question, fails the call with the code the direct path fails the
    Turn with; the client's own code is not passed on to the model.
    """
    if result.error is not None:
        return ApiCallbackResult(
            callback_id=callback_id,
            error=ProtocolError(
                code=QUESTION_DELIVERY_FAILED, message=result.error.message
            ),
        )
    answer = UserInputCallbackOutput.model_validate(
        result.output, extra="forbid"
    ).model_dump(mode="json", by_alias=True)["result"]
    return ApiCallbackResult(
        callback_id=callback_id,
        output=answer,
        content=[TextContentBlock(text=json.dumps(answer))],
    )


async def _no_active_turn() -> str | None:
    """A catalog command names no Turn, so a Turn conflict names none either."""
    return None


def _is_model_switch(
    core: RustHarnessConfig | None,
    local: LocalRuntimeAdapterConfig | None,
    config: SessionConfig,
) -> bool:
    """Whether ``config`` differs from the running one only by its model.

    A model's route and facts may change, and compaction may follow the model.
    The task ID, plugins and hook bindings are left out: the app server
    derives template values for them, and the Session keeps its own. So are
    the request callbacks: each derivation brings fresh ones, which the adapter
    binds to the same Session sources (``_bind_completion_sources``), and the
    Smart Approve policy, whose counters and classifier route live in the
    Session context. So are the tool groups: a resident Core takes them from
    the Session's own MCP and connector snapshots, and ``apply_config`` never
    pushes them to it, on either path. The classifier model and pricing move
    with the active model only while no utility model pins them: they configure
    a utility completion, not the active model being switched. Only a resident
    Session gets here (``ephemeral`` is checked first).

    ``config/write`` carries no price, so the Runtime keeps the previous
    model's. A switch that changes the price under a price budget therefore
    goes to the Runtime directly, with the route that carries the new price.
    """
    if core is None or local is None:
        return False
    if config.local.active_model == local.active_model:
        return False
    if (
        local.completion_budget is not None
        and local.completion_budget.max_price is not None
        and config.local.active_model.pricing != local.active_model.pricing
    ):
        return False
    follows = local.compaction_model == local.active_model
    # Smart Approve's classifier runs on the active model unless a utility
    # model pins it, so a switch that leaves it unpinned moves it too. Both
    # configurations must have it unpinned: one that pins it keeps its own.
    classifier_follows = (
        local.classifier_model == local.active_model.model
        and config.local.classifier_model == config.local.active_model.model
    )
    moved = replace(
        local,
        active_model=config.local.active_model,
        # The alias names the model, so it follows it (pre_llm hooks report it).
        active_model_alias=config.local.active_model_alias,
        compaction_model=(
            config.local.active_model if follows else local.compaction_model
        ),
        classifier_model=(
            config.local.active_model.model
            if classifier_follows
            else local.classifier_model
        ),
        classifier_pricing=(
            config.local.active_model.pricing
            if classifier_follows
            else local.classifier_pricing
        ),
        affinity_id=config.local.affinity_id,
        completion_metadata=config.local.completion_metadata,
        request_sent_sink=config.local.request_sent_sink,
        model_request_sink=config.local.model_request_sink,
        # Each derivation builds its own Smart Approve policy, and every one
        # reads the Session's counters and adopted classifier route from the
        # context: the running one decides as the new one would.
        tool_policy=config.local.tool_policy,
    )
    if config.local != moved:
        return False
    return _without_model(config.core) == _without_model(core)


def _without_model(core: RustHarnessConfig) -> dict[str, Any]:
    """``core`` without what a model switch changes or the app server templates."""
    dumped = core.model_dump(mode="json")
    dumped.pop("task_id", None)
    dumped.pop("plugins", None)
    # A promoted Core keeps its prompt across ``apply_config``; a model switch
    # with per-model instructions updates it via ``reconfigure_system_instructions``.
    dumped.pop("system_instructions", None)
    dumped["capabilities"].pop("hook_bindings", None)
    dumped["capabilities"].pop("tool_groups", None)
    dumped["settings"]["context"].pop("model_facts", None)
    dumped["settings"]["context"].pop("compaction_model_input_modalities", None)
    return dumped


def _is_kept_by_switch(
    key: str, applied: frozenset[str] = COMPLETION_FIELDS_APPLIED
) -> bool:
    """Whether a model switch keeps the running Session's ``completion`` ``key``."""
    return key == "type" or key not in applied


def _kept_by_switch(
    completion: Mapping[str, JsonValue],
    applied: frozenset[str] = COMPLETION_FIELDS_APPLIED,
) -> dict[str, JsonValue]:
    """The keys of a running Session's ``completion`` a model switch keeps."""
    return {
        key: value
        for key, value in completion.items()
        if _is_kept_by_switch(key, applied)
    }


@asynccontextmanager
async def _runtime_errors(
    active_turn_id: Callable[[], Awaitable[str | None]],
) -> AsyncIterator[None]:
    """Turn the Session API's errors back into the Runtime errors the adapter maps.

    The API's Turn conflict carries no active Turn ID, so it is read back from
    the API state. The API's settled callback error does not say whether the
    callback was closed, unknown or answered differently, so the Runtime's own
    reason is taken from the error's cause. A refusal on a subagent's Session
    that the Runtime raised keeps the Runtime's error, its cause, too.
    """
    try:
        yield
    except SessionTurnConflictError as exc:
        raise HarnessStaleTurnError(await active_turn_id()) from exc
    except SessionIdempotencyConflictError as exc:
        raise HarnessTurnQueueIdempotencyConflictError(exc.idempotency_key) from exc
    except (
        SessionCallbackSettledError,
        SessionCallbackRejectedError,
        ChildSessionProcedureRefusedError,
    ) as exc:
        if isinstance(exc.__cause__, HarnessSessionError):
            raise exc.__cause__ from exc
        raise


@asynccontextmanager
async def _runtime_stream_gaps() -> AsyncIterator[None]:
    """The local runtime's stream gap, as the Session API-level error."""
    try:
        yield
    except SessionApiEventGapError as exc:
        raise SessionEventGapError(str(exc)) from exc


async def api_blocks(message: Sequence[AgereContentBlock]) -> list[ContentBlock]:
    """Agere's message blocks in Session API form."""
    return [_api_block(block) for block in message]


def _api_block(block: AgereContentBlock) -> ContentBlock:
    if isinstance(block, AgereTextContentBlock):
        return TextContentBlock(text=block.text)
    if isinstance(block, AgereImageContentBlock):
        attachment = block.attachment
        source = attachment.source
        if isinstance(source, InlineImageSource):
            media = attachment.mime_type or "application/octet-stream"
            uri = f"data:{media};base64,{source.data}"
        else:
            uri = source.path
        return ImageContentBlock(uri=uri, media_type=attachment.mime_type)
    match block.resource:
        case UserResourceLink() as link:
            return ResourceLinkContentBlock(
                uri=link.uri,
                name=link.name,
                title=link.title,
                description=link.description,
                media_type=link.media_type,
                size=link.size,
            )
        case UserTextResource() as text:
            return EmbeddedResourceContentBlock(
                uri=text.uri, media_type=text.media_type, text=text.text
            )
        case UserBlobResource() as blob:
            return EmbeddedResourceContentBlock(
                uri=blob.uri, media_type=blob.media_type, blob=blob.blob
            )
        case _:
            assert_never(block.resource)


__all__ = [
    "RequestTransport",
    "SessionApiCommands",
    "SessionEventGapError",
    "StreamGapTranslation",
    "api_blocks",
    "delete_session",
    "rename_session",
]
