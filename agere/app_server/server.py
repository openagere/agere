from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum, auto
import functools
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import JsonValue, ValidationError

from agere import __version__
from agere.app_server._agere_home_access import agere_home_access_denied
from agere.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolCaller,
    ClientToolError,
    ClientToolPermissionContext,
    ClientToolResult,
    ClientToolRunner,
)
from agere.app_server._config_changes import ConfigChanges
from agere.app_server._connection_protocol import (
    AgentPlugin,
    ClientToolCallerParams,
    ClientToolCallParams,
    ClientToolCallResponse,
    ClientToolDefinitionParams,
    ClientToolResolvePermissionParams,
    ClientToolResolvePermissionResponse,
)
from agere.app_server._dispatch import DispatchResult, RequestFailure, method_not_found
from agere.app_server._event_replay_buffer import EventReplayBuffer
from agere.app_server._execution import cancel_tasks, raise_if_cancelled
from agere.app_server._host import HostRequestHandler
from agere.app_server._idle_release import (
    IdleSessionRelease,
    ReleaseReason,
    has_backend_work,
    is_unused,
)
from agere.app_server._imports import ImportsService
from agere.app_server._left_turns import (
    LeftTurnAction,
    LeftTurns,
    ListOnOwnChannel,
    LoopsOf,
    OpenLeftTurnChannel,
    Owner,
    RequestOnOwnChannel,
    ResumeOne,
    SignsInItself,
)
from agere.app_server._left_turns_claim import LeftTurnsClaim
from agere.app_server._local_mcp_tools import LOCAL_MCP_METHODS
from agere.app_server._local_projects import LocalProjectStore
from agere.app_server._local_projects_controller import LOCAL_PROJECT_METHODS
from agere.app_server._model import ProtocolModel, validate_wire
from agere.app_server._open_sessions import OpenSessions
from agere.app_server._optional_services import (
    ServiceState,
    service_for_method,
    service_state,
    service_states,
)
from agere.app_server._parked_sessions import (
    attach_parked,
    close_parked_for_delete,
    park_running_session,
)
from agere.app_server._pending_callbacks import (
    answer_pending_callback,
    merged_answer,
    oldest_first,
    read_pending_callbacks,
)
from agere.app_server._project_links import PROJECT_LINK_METHODS
from agere.app_server._runtime_host_port import stored_session_id
from agere.app_server._scheduled_loop_registry import (
    LoopHandoffProbe,
    LoopWakeResult,
    OpenLoopChannel,
    ScheduledLoopRegistry,
)
from agere.app_server._scratch_folders import scratch_folder_for
from agere.app_server._served_session_peers import (
    PeerAnswerLost,
    PeerHeldElsewhere,
    ServedSessionPeers,
)
from agere.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendAnnouncements,
    SessionBackendCallbackSink,
    SessionBackendChildSessionIndex,
    SessionBackendClientWidening,
    SessionBackendCompactionWork,
    SessionBackendError,
    SessionBackendEvent,
    SessionBackendEventDrain,
    SessionBackendExtension,
    SessionBackendHeldEvents,
    SessionBackendHistoryClearHost,
    SessionBackendHost,
    SessionBackendHostArchive,
    SessionBackendHostArtifacts,
    SessionBackendHostBackgroundTasks,
    SessionBackendHostClientLoss,
    SessionBackendHostConfigRead,
    SessionBackendHostDelete,
    SessionBackendHostGatedContinue,
    SessionBackendHostHistoryList,
    SessionBackendHostLeaseWatch,
    SessionBackendHostListingCache,
    SessionBackendHostMove,
    SessionBackendHostPin,
    SessionBackendHostRelocate,
    SessionBackendHostSavedOpenOptions,
    SessionBackendHostSeenState,
    SessionBackendHostStorageRoot,
    SessionBackendHostSubscriptions,
    SessionBackendLeftTurnEnd,
    SessionBackendLoopScheduling,
    SessionBackendNotificationSink,
    SessionBackendOpenCallbacks,
    SessionBackendPluginCommands,
    SessionBackendQueuedTurnEditing,
    SessionBackendQueuedTurnSteering,
    SessionBackendResult,
    SessionBackendRewindForkHost,
    SessionBackendRunningTurnAnnouncement,
    SessionBackendRuntimeView,
    SessionBackendScheduledWork,
    SessionBackendTurnWork,
    SessionBackendWorktreeTrust,
    SessionEventSubscription,
)
from agere.app_server._session_backend_services import SessionBackendServices
from agere.app_server._session_hosts import HostedSendParams, SessionHosts
from agere.app_server._session_lease_subscription import SessionLeaseSubscription
from agere.app_server._session_link import SessionLink
from agere.app_server._session_message import waiting_text
from agere.app_server._session_ownership import (
    HolderLabel,
    describe_client,
    is_ownership_refusal,
    is_write,
    named_session,
    no_holder,
)
from agere.app_server._session_peer_routing import (
    ChannelPeerRouting,
    answer_held_session,
    held_lease_holder,
    publish_stored_change,
)
from agere.app_server._session_peers import SessionPeerError
from agere.app_server._session_spawn import SessionSpawnError
from agere.app_server._session_states import (
    FollowedBackend,
    SessionStatesWatch,
    followed_state,
)
from agere.app_server._storage_usage import (
    DuplicateCleanOperationError,
    StorageUsageService,
    touch_stale_marker,
)
from agere.app_server._turns_in_flight import (
    ProcessView,
    held_roots,
    interrupt_process,
    merged_read,
    merged_stop,
    process_view,
    read_process,
)
from agere.app_server._turns_in_flight_peers import TurnsInFlightPeers
from agere.app_server._unified_scheduled_loops import (
    load_stored_loops,
    stored_loops_path,
)
from agere.app_server._worktree_deletion import (
    DeletedSessionsWorktrees,
    remove_deleted_sessions_worktrees,
)
from agere.app_server.events import CallbackRequested, MCPAuthorizationRequiredEvent
from agere.app_server.models import OpenCallbackState, PublicCallbackEntry
from agere.app_server.protocol import (
    APP_SERVER_PROTOCOL_VERSION,
    PEER_REFUSAL_BUSY,
    SERVER_METHODS,
    SESSION_SPAWN_METHOD,
    SESSION_STATES_CHANGED_METHOD,
    AgentSwitchParams,
    ApprovalPolicySwitchParams,
    ArtifactCreatedParams,
    ArtifactDismissedParams,
    ArtifactsListParams,
    ArtifactsMarkViewedParams,
    ArtifactsRunActionParams,
    ArtifactsSyncParams,
    ArtifactUpdatedParams,
    AtpBranding,
    AtpCapabilities,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResultError,
    CallbackResultParams,
    ClientCapabilities,
    ClientInfo,
    ConfigChangedParams,
    ConfigReadParams,
    ConfigReloadParams,
    ConfigSubscribeParams,
    ConfigWriteParams,
    ContextInjectParams,
    EmptyResponse,
    EventNotificationParams,
    EventsReadParams,
    ImportDiscoveryParams,
    ImportJobReadParams,
    ImportJobStartParams,
    ImportJobUpdatedParams,
    InitializeParams,
    InitializeResponse,
    InvalidParamsData,
    InvalidParamsIssue,
    JsonRpcErrorResponse,
    JsonRpcProtocolError,
    JsonRpcSuccessResponse,
    LeftTurnEntry,
    LeftTurnsInterruptParams,
    LeftTurnsInterruptResponse,
    LeftTurnsReadParams,
    LeftTurnsReadResponse,
    LeftTurnsStatus,
    MCPAuthUrlParams,
    ModelConfigWriteParams,
    Notification,
    PageRequest,
    PendingCallbackAnswerParams,
    PendingCallbackAnswerResponse,
    PendingCallbacksReadParams,
    PendingCallbacksReadResponse,
    ProtocolError,
    ProtocolErrorCode,
    ServerInfo,
    ServerRequest,
    SessionArchiveParams,
    SessionArchiveResponse,
    SessionClientLossUpdateParams,
    SessionCompactParams,
    SessionContinueParams,
    SessionContinueResponse,
    SessionDeleteParams,
    SessionForkParams,
    SessionHandoffParams,
    SessionHistoryClearParams,
    SessionHistoryClearResponse,
    SessionHistoryListParams,
    SessionListParams,
    SessionMarkAsSeenParams,
    SessionMarkAsUnseenParams,
    SessionMoveParams,
    SessionMoveResponse,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerMarkSeenParams,
    SessionPeerMarkSeenResponse,
    SessionPeerPinParams,
    SessionPeerPinResponse,
    SessionPeerReadParams,
    SessionPeerReadResponse,
    SessionPeerRenameParams,
    SessionPeerRenameResponse,
    SessionPeerRestoreParams,
    SessionPeerRestoreResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionReleasedParams,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionRewindParams,
    SessionSettingsUpdateParams,
    SessionSnapshotParams,
    SessionSpawnParams,
    SessionSpawnResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionStatesChangedParams,
    SessionStatesSubscribeParams,
    SessionTitleUpdateParams,
    SessionTitleUpdateResponse,
    SessionUpdatedParams,
    SessionViewParams,
    SetupStoreCredentialResponse,
    StoppedLeftTurnEntry,
    StoppedTurnInFlightEntry,
    StorageLeftoversCleanCancelParams,
    StorageLeftoversCleanParams,
    StorageLeftoversCleanProgressParams,
    StorageSessionKept,
    StorageSessionKeptReason,
    StorageSessionsDeleteParams,
    StorageSessionsDeleteResponse,
    StorageUsageReadParams,
    StorageUsageRefreshParams,
    StorageUsageUpdatedParams,
    StoredSessionSubscribeParams,
    StoredSessionUpdatedParams,
    SubscriptionsListParams,
    SubscriptionsSetParams,
    TransportKind,
    TurnEnqueueParams,
    TurnInterruptParams,
    TurnQueueEditAbandonParams,
    TurnQueueEditCancelParams,
    TurnQueueEditSaveParams,
    TurnQueueEditStartParams,
    TurnQueueReadParams,
    TurnQueueRemoveParams,
    TurnQueueReplaceParams,
    TurnQueueResumeParams,
    TurnQueueSteerParams,
    TurnRetryParams,
    TurnsInFlightInterruptParams,
    TurnsInFlightInterruptResponse,
    TurnsInFlightReadParams,
    TurnsInFlightReadResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
    UnansweredProcess,
    format_invalid_params_issues,
    validate_callback_acknowledgement,
    validate_json_rpc_envelope,
)
from agere.app_server.transport import (
    ClientLossAwareTransport,
    JsonRpcTransport,
    ResyncingTransport,
)
from agere.core._branding import PRODUCT_NAME, WEBSITE_URL
from agere.core.hooks.models import _DEFAULT_HOOK_TIMEOUT
from agere.core.paths import WORKTREES_DIR
from agere.core.utils.shell import uses_posix_shell
from agere.observability.logging import logger
from agere.utils.api_keys import connection_api_key_policy
from agere.utils.session_environment import SessionEnvironment
from agere.utils.session_id import shorten_session_id
from agere_local_harness.agere import store_read_caller

if TYPE_CHECKING:
    from agere.app_server._local_mcp_tools import LocalMCPTools
    from agere.app_server._process_services import StartupTiming
    from agere.app_server.mcp_catalog import MCPCatalogService
    from agere.app_server.plugin_catalog import PluginCatalogService
    from agere.utils import AgentEntrypoint


# How long a close waits for session deletes whose client left: a delete first
# waits for the session's SessionEnd hooks, bounded by their timeout.
_DELETE_DRAIN_SECONDS = _DEFAULT_HOOK_TIMEOUT + 30
# How long it then waits for the deletes it cancelled.
_DELETE_CANCEL_SECONDS = 10
_STUCK_STARTING_SECONDS = 300.0
# Above the retry backoff cap (SEND_RETRY_MAX_SECONDS), or a retried bot never warns.
_STARTING_GAP_SECONDS = 150.0


class InitializationState(StrEnum):
    UNINITIALIZED = auto()
    INITIALIZE_RECEIVED = auto()
    INITIALIZED = auto()


type SessionBackendHostFactory = Callable[[SessionBackendServices], SessionBackendHost]


# Requests that can hand the connection a different session. Their answer is
# what tells the client the session changed, so notifications raised while they
# run are held back and flushed once it has been sent: an event naming the new
# session ahead of the response reaches a client still projecting the old one.
_SESSION_ATTACHMENT_CANDIDATES = frozenset({
    "session/fork",
    "session/start",
    "session/resume",
    "session/continue",
    "session/rewind",
    "session/history/clear",
})

# Requests that reopen a session another connection or process may have left
# mid-turn. The client never saw that turn's `turn/started`, so it is announced
# again, before that turn's live events are forwarded. A new session's first
# turn announces itself, and announcing it twice would reset what the client
# tracks for it.
_RUNNING_TURN_ANNOUNCEMENT_METHODS = frozenset({"session/resume", "session/continue"})

# How long open callbacks wait for that announcement to reach the client before
# they are sent anyway: a stuck event stream must not hide a question.
_RUNNING_TURN_ANNOUNCEMENT_TIMEOUT_SECONDS = 5.0

_SESSION_BACKEND_HOST_LIFECYCLE_METHODS = frozenset({
    "session/start",
    "session/resume",
    "session/continue",
})

_SESSION_OPTIONAL_METHODS = frozenset({
    "agents/list",
    "config/read",
    "skills/list",
    "workspace/trust/decision",
})

_SESSION_BACKEND_METHODS = frozenset({
    "callback/result",
    "config/reload",
    "config/model/write",
    "config/write",
    "session/agent/update",
    "session/approvalPolicy/update",
    "session/compact",
    "session/context/inject",
    "session/settings/update",
    "session/turn/enqueue",
    "session/turn/queue/edit/abandon",
    "session/turn/queue/edit/cancel",
    "session/turn/queue/edit/save",
    "session/turn/queue/edit/start",
    "session/turn/queue/read",
    "session/turn/queue/remove",
    "session/turn/queue/replace",
    "session/turn/queue/steer",
    "session/turn/queue/resume",
    "turn/interrupt",
    "turn/retry",
    "turn/start",
    "turn/steer",
})


@dataclass(slots=True)
class CallbackDelivery:
    session_id: str
    callback_id: str
    answered: bool = False


@dataclass(slots=True)
class CallbackDeliveries:
    """The client's callback/call requests, and the callbacks sent since its last attach began."""

    requests: dict[int, CallbackDelivery] = field(default_factory=dict)
    # The re-send after an attach awaits its read, and live delivery runs meanwhile.
    sent_since_attach: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class PendingNotification:
    method: str
    params: ProtocolModel
    child_session: bool = False
    source_root: SessionBackend | None = None
    root_session_id: str | None = None


# Binds each `_forward_backend_events` task to the producing backend and root
# session ID without altering `_forward_backend_event`'s single-argument shape.
_FORWARDING_SOURCE: ContextVar[tuple[SessionBackend, str] | None] = ContextVar(
    "_FORWARDING_SOURCE", default=None
)


@dataclass(frozen=True, slots=True)
class _ErrorDispatch:
    error: ProtocolError
    after_response: Callable[[], None] | None = None
    on_response_abandoned: Callable[[], None] | None = None


@dataclass(slots=True)
class ChannelRuntime:
    """What a channel runs its session on. It moves, as one, with a session
    another channel attaches to: the session reaches its client only through
    ``link``.
    """

    link: SessionLink
    session_backend_host: SessionBackendHost
    host_handler: HostRequestHandler
    mcp_catalog_service: MCPCatalogService | None
    plugin_catalog_service: PluginCatalogService | None
    imports_service: ImportsService | None
    configure_agent_plugins: (
        Callable[
            [list[AgentPlugin], list[ClientToolDefinitionParams], ClientToolRunner],
            None,
        ]
        | None
    )
    # The hosts of the sessions this process does not run.
    session_hosts: SessionHosts


# `session/list` takes at most this many ids a page.
_STORED_TITLES_PAGE = 500


class AppServer:  # noqa: PLR0904 - serves every session request a client and its sessions make
    # The environment the client sent at initialize, for every session it opens.
    # ``None``: the process's own.
    _environment: SessionEnvironment | None = None

    def __init__(  # noqa: PLR0913, PLR0915 - one collaborator per concern, all keyword-only
        self,
        transport: JsonRpcTransport,
        *,
        session_backend_host_factory: SessionBackendHostFactory,
        host_handler: HostRequestHandler,
        transport_kind: TransportKind = "in_process",
        mcp_catalog_service: MCPCatalogService | None = None,
        plugin_catalog_service: PluginCatalogService | None = None,
        imports_service: ImportsService | None = None,
        storage_usage: StorageUsageService | None = None,
        startup_timing: StartupTiming | None = None,
        config_changes: ConfigChanges | None = None,
        local_mcp_tools: Callable[[Callable[[], AgentEntrypoint]], LocalMCPTools]
        | None = None,
        session_hosts: SessionHosts,
        configure_agent_plugins: Callable[
            [list[AgentPlugin], list[ClientToolDefinitionParams], ClientToolRunner],
            None,
        ]
        | None = None,
        open_sessions: OpenSessions | None = None,
        left_turns: LeftTurns | None = None,
        scheduled_loops: ScheduledLoopRegistry | None = None,
        open_left_turn_channel: OpenLeftTurnChannel | None = None,
        open_loop_channel: OpenLoopChannel | None = None,
        list_on_own_channel: ListOnOwnChannel | None = None,
        request_on_own_channel: RequestOnOwnChannel | None = None,
        left_turn_session: str | None = None,
        turns_in_flight_peers: TurnsInFlightPeers | None = None,
        session_states: SessionStatesWatch | None = None,
        on_initialized: Callable[[], None] | None = None,
        park_on_close: bool = True,
        client_pid: int | None = None,
    ) -> None:
        self._root: SessionBackend | None = None
        self._root_owner: Owner | None = None
        # With ``open_sessions``: a session still running when the channel
        # closes keeps running, parked, rather than stop.
        self._park_on_close = park_on_close
        # The client process at the other end, when the transport tells it:
        # the shared server names it to a connection it refuses a write.
        self._client_pid = client_pid
        self._holder_label: HolderLabel | None = None
        self._session_states = session_states
        self._on_initialized = on_initialized
        # The connection's ``sessionStates`` changes, until it ends.
        self._stop_session_states: Callable[[], None] | None = None
        self._transport: JsonRpcTransport | None = transport
        self._initialization = InitializationState.UNINITIALIZED
        self._client_info: ClientInfo | None = None
        self._client_capabilities = ClientCapabilities()
        self._next_request_id = 1
        self._event_watermarks: dict[str, int] = {}
        self._event_replay = EventReplayBuffer()
        self._replay_attached_root_id: str | None = None
        self._callback_deliveries = CallbackDeliveries()
        self._client_requests: dict[int, _ClientRequest] = {}
        # Given up on our side; the client may still answer.
        self._unanswered_client_requests: dict[int, str] = {}
        self._request_tasks: set[asyncio.Task[None]] = set()
        self._last_request_id: int | str | None = None
        self._idle_release = IdleSessionRelease(
            idle=self._idle_for_release,
            release=self._release_idle_session,
            received=lambda: self._last_request_id,
        )
        self._leases = SessionLeaseSubscription(self._send_notification)
        # The connection's artifacts/subscribe, until it ends.
        self._unsubscribe_artifacts: Callable[[], None] | None = None
        # The connection's config/subscribe, until it ends.
        self._config_changes = config_changes
        self._unsubscribe_config: Callable[[], None] | None = None
        self._unsubscribe_stored: Callable[[], None] | None = None
        self._backend_event_task: asyncio.Task[None] | None = None
        self._backend_event_backend: SessionBackend | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._connection_attached = False
        self._attaching = False
        self._pending_notifications: list[PendingNotification] = []
        self._request_error: BaseException | None = None
        self._close_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_lock_owner: asyncio.Task[Any] | None = None
        self._connection_lock = asyncio.Lock()
        self._attachment_lock = asyncio.Lock()
        # Requests replacing the attached session, until their replacement is
        # adopted. Manual compaction is refused meanwhile.
        self._root_replacements = 0
        self._closed = False
        self._closing_root = False
        self._held_requests = 0
        self._held_requests_drained = asyncio.Event()
        self._held_requests_drained.set()
        self._shutdown_complete = False
        self._storage_usage = storage_usage
        self._startup_timing = startup_timing
        link = SessionLink(self)
        self._runtime = ChannelRuntime(
            link=link,
            session_backend_host=session_backend_host_factory(link),
            host_handler=host_handler,
            mcp_catalog_service=mcp_catalog_service,
            plugin_catalog_service=plugin_catalog_service,
            imports_service=imports_service,
            configure_agent_plugins=configure_agent_plugins,
            session_hosts=session_hosts,
        )
        if self._runtime.session_backend_host is None:
            raise TypeError(
                "session_backend_host_factory must return a SessionBackendHost"
            )
        # The user's local MCP tools, served without a session.
        self._local_mcp_tools = (
            None
            if local_mcp_tools is None
            else local_mcp_tools(lambda: self._initialized_client_info().entrypoint)
        )
        # This connection's storage/usage/updated, from its first storage call.
        self._stop_storage_updates: Callable[[], None] | None = None
        self._open_sessions = open_sessions
        # With ``left_turn_session``, this channel is the process's own resume
        # of that session: it waits for no one, and borrows a sign-in without
        # lending its own.
        (
            self._left_turns,
            self._scheduled_loops,
            self._open_left_turn_channel,
            self._open_loop_channel,
            self._left_turn_session,
            self._turns_in_flight_peers,
        ) = (
            left_turns,
            scheduled_loops,
            open_left_turn_channel,
            open_loop_channel,
            left_turn_session,
            turns_in_flight_peers,
        )
        self._list_on_own_channel = list_on_own_channel
        self._request_on_own_channel = request_on_own_channel
        self._first_listing_answered = asyncio.Event()
        self._loop_handoff = LoopHandoffProbe(
            self._scheduled_loops, self._owner_key, self._loop_storage_root
        )

    @property
    def session_link(self) -> SessionLink:
        return self._runtime.link

    @property
    def _link(self) -> SessionLink:
        return self._runtime.link

    @property
    def _session_backend_host(self) -> SessionBackendHost:
        return self._runtime.session_backend_host

    @property
    def _host_handler(self) -> HostRequestHandler:
        return self._runtime.host_handler

    @property
    def _mcp_catalog_service(self) -> MCPCatalogService | None:
        return self._runtime.mcp_catalog_service

    @property
    def _plugin_catalog_service(self) -> PluginCatalogService | None:
        return self._runtime.plugin_catalog_service

    @property
    def _imports_service(self) -> ImportsService | None:
        return self._runtime.imports_service

    @property
    def _configure_agent_plugins(
        self,
    ) -> (
        Callable[
            [list[AgentPlugin], list[ClientToolDefinitionParams], ClientToolRunner],
            None,
        ]
        | None
    ):
        return self._runtime.configure_agent_plugins

    def _require_root(self) -> SessionBackend:
        if self._root is None:
            raise RuntimeError("No app-server session runtime is active")
        return self._root

    def _require_imports(self) -> ImportsService:
        if self._imports_service is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED, "Imports are not configured"
            )
        return self._imports_service

    def _report_dispatch_error(
        self, method: str, exc: Exception, *, boundary: str = "app_server_dispatch"
    ) -> None:
        return

    async def _activate_backend(
        self,
        backend: SessionBackend,
        history_limit: int,
        *,
        announce_running_turn: bool = False,
    ) -> SessionReadResponse:
        params = SessionReadParams(
            session_id=backend.session_id, history=PageRequest(limit=history_limit)
        )
        if backend is self._backend_event_backend:
            snapshot = await backend.read(params)
            self._event_replay.register_session(
                backend.session_id, baseline_event_id=snapshot.last_event_id
            )
            return snapshot
        subscription = await backend.subscribe(params)
        previous = self._root
        self._set_root(backend)
        if previous is not None and previous is not backend:
            self._event_replay.discard_root(previous.session_id)
        self._event_replay.register_session(
            backend.session_id, baseline_event_id=subscription.snapshot.last_event_id
        )
        if self._open_sessions is not None and previous is not backend:
            self._open_sessions.note_opened()
        owner = self._activity_owner()
        self._root_owner = owner
        if (
            self._session_states is not None
            and owner is not None
            and isinstance(backend, FollowedBackend)
        ):
            self._session_states.follow(
                backend.session_follower,
                followed_state(subscription.snapshot.state),
                owner,
            )
        # The client treats a turn as running only after `turn/started`. Queue
        # that announcement before the forwarder, so recovered history updates
        # and token deltas cannot reach the client first and be discarded.
        if announce_running_turn:
            await self._announce_running_turn()
        await self._replace_backend_event_task(backend, subscription)
        if previous is not None and previous is not backend:
            try:
                await previous.shutdown()
            except Exception as exc:
                logger.warning(
                    "Failed to shut down previous session backend", exc_info=exc
                )
            finally:
                if previous.session_id != backend.session_id:
                    self._event_replay.discard_root(previous.session_id)
        await self._replay_pending_backend_events(
            backend, subscription.snapshot.last_event_id
        )
        await self._flush_backend_events(backend)
        return subscription.snapshot

    async def _replace_backend_event_task(
        self, backend: SessionBackend, subscription: SessionEventSubscription
    ) -> None:
        previous = self._backend_event_task
        if previous is not None:
            previous.cancel()
            with suppress(asyncio.CancelledError):
                await previous
        task = asyncio.create_task(
            self._forward_backend_events(backend, subscription),
            name="agere-backend-events",
        )
        self._backend_event_task = task
        self._backend_event_backend = backend
        task.add_done_callback(self._backend_event_finished)

    async def _forward_backend_events(
        self, backend: SessionBackend, subscription: SessionEventSubscription
    ) -> None:
        token = _FORWARDING_SOURCE.set((backend, backend.session_id))
        events = subscription.events
        try:
            async for envelope in events:
                await self._forward_backend_event(envelope)
        finally:
            _FORWARDING_SOURCE.reset(token)
            aclose = getattr(events, "aclose", None)
            if callable(aclose):
                await cast(Any, aclose)()

    async def _forward_backend_event(self, envelope: SessionBackendEvent) -> None:
        forwarding_source = _FORWARDING_SOURCE.get()
        if forwarding_source is not None:
            source_root, source_root_id = forwarding_source
        else:
            source_root = self._root
            source_root_id = source_root.session_id if source_root is not None else None
        if envelope.method == "turn/completed":
            self._idle_release.activity()
        if not envelope.child_session and isinstance(
            envelope.params, SessionUpdatedParams
        ):
            for operation in envelope.params.patch:
                if operation.path == "/archivedAt":
                    self._idle_release.archived(operation.value is not None)
                    self.notify_scheduled_loops_changed(envelope.params.session_id)
        if (
            envelope.child_session
            and not self._client_capabilities.child_session_events
        ):
            return
        if isinstance(envelope.event, CallbackRequested):
            await self._deliver_callback(envelope.event.callback)
        elif isinstance(envelope.event, MCPAuthorizationRequiredEvent):
            await self._forward_mcp_authorization(envelope.event)
        else:
            if envelope.method is None or envelope.params is None:
                raise RuntimeError("Session backend event has no notification mapping")
            await self._route_notification(
                envelope.method,
                envelope.params,
                child_session=envelope.child_session,
                source_root=source_root,
                source_root_id=source_root_id,
            )

    async def _forward_mcp_authorization(
        self, event: MCPAuthorizationRequiredEvent
    ) -> None:
        service = self._mcp_catalog_service
        if service is None:
            return
        runtime_updated = await service.accept_auth_required(event.params, self._root)
        if runtime_updated is None:
            return
        await self._route_notification("mcp_catalog/authRequired", event.params)
        await self._route_notification("runtime/updated", runtime_updated)

    def _backend_event_finished(self, task: asyncio.Task[None]) -> None:
        if self._backend_event_task is task:
            self._backend_event_task = None
            self._backend_event_backend = None
        if task.cancelled():
            return
        error = task.exception()
        if error is None or self._closed:
            return
        self._request_error = error
        if self._serve_task is not None:
            self._serve_task.cancel()

    async def _replay_pending_backend_events(
        self, backend: SessionBackend, snapshot_event_id: int
    ) -> None:
        pending = self._pending_notifications
        self._pending_notifications = []
        for notification in pending:
            params = notification.params
            if not isinstance(params, EventNotificationParams):
                self._pending_notifications.append(notification)
                continue
            if params.event_id <= snapshot_event_id:
                continue
            if not isinstance(backend, SessionBackendNotificationSink):
                self._pending_notifications.append(notification)
                continue
            if await backend.publish_notification(notification.method, params):
                await self._flush_backend_events(backend)
                continue
            self._pending_notifications.append(notification)

    @staticmethod
    async def _flush_backend_events(backend: SessionBackend) -> None:
        if isinstance(backend, SessionBackendEventDrain):
            await backend.flush_events()

    async def serve(self) -> None:
        transport = self._transport
        if transport is None:
            raise RuntimeError("App server has no transport to serve")
        await self.serve_connection(transport, close_on_disconnect=True)

    async def serve_connection(
        self, transport: JsonRpcTransport, *, close_on_disconnect: bool
    ) -> None:
        async with self._connection_lock:
            if self._closed:
                raise RuntimeError("App server is closed")
            self._transport = transport
            self._initialization = InitializationState.UNINITIALIZED
            self._client_info = None
            self._client_capabilities = ClientCapabilities()
            self._connection_attached = False
            self._attaching = False
            self._pending_notifications.clear()
            self._request_error = None
            self._last_request_id = None
            self._serve_task = asyncio.current_task()
            if isinstance(transport, ResyncingTransport):
                transport.on_resync(self._resend_open_callbacks_after_resync)
            try:
                async for raw_message in transport.messages():
                    message = validate_json_rpc_envelope(raw_message)
                    if isinstance(message, ServerRequest):
                        # On receipt: a release names it for the client to
                        # tell which requests crossed it.
                        self._last_request_id = message.id
                        if message.method == "initialize":
                            await self._handle_request(message)
                            continue
                        task = asyncio.create_task(self._handle_request(message))
                        self._request_tasks.add(task)
                        task.add_done_callback(self._request_finished)
                        continue
                    if isinstance(message, Notification):
                        self._handle_notification(message)
                        continue
                    task = asyncio.create_task(self._handle_response(message))
                    self._request_tasks.add(task)
                    task.add_done_callback(self._request_finished)
                # The stream ended without a session/stop: the client is gone.
                if (
                    close_on_disconnect
                    and not self._closed
                    and (
                        not isinstance(transport, ClientLossAwareTransport)
                        or transport.client_lost
                    )
                    and isinstance(
                        self._session_backend_host, SessionBackendHostClientLoss
                    )
                ):
                    self._session_backend_host.mark_client_disconnected()
            except asyncio.CancelledError:
                if self._request_error is not None:
                    raise self._request_error
                # close() (e.g. on session/stop) cancels serving: a clean end.
                current = asyncio.current_task()
                if self._closed and current is not None and current.uncancel() == 0:
                    return
                raise
            finally:
                if close_on_disconnect:
                    await self.close()
                else:
                    await self._detach_connection(transport)

    async def close(self) -> None:
        async with self._close_lock:
            if self._shutdown_complete:
                return
            self._closed = True
            self._idle_release.stop()
            current = asyncio.current_task()
            serve_task = self._serve_task
            if serve_task is not None and serve_task is not current:
                serve_task.cancel()
            root = self._root
            self._closing_root = True
            closing = (
                self._open_sessions.closing(root.session_id)
                if self._open_sessions is not None and root is not None
                else nullcontext()
            )
            try:
                with closing:
                    # Before the session shutdown, which can take a while: no other
                    # channel's session may borrow from a client that is gone.
                    # Before parking: the session's event forwarder must be gone before
                    # another channel attaches and reads the same event stream.
                    errors = await self._stop_background_tasks(current)
                    await self._park_or_close_root(errors)
            finally:
                self._closing_root = False
            self._callback_deliveries.requests.clear()
            self._abandon_client_requests("The app server closed")
            self._pending_notifications.clear()
            self._event_replay.clear()
            self._replay_attached_root_id = None
            self._connection_attached = False
            self._attaching = False
            transport = self._transport
            if transport is not None:
                try:
                    await transport.close()
                except BaseException as exc:
                    errors.append(exc)
            self._shutdown_complete = True
            if self._open_sessions is not None:
                self._open_sessions.remove_channel(self)
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise BaseExceptionGroup("App server shutdown failed", errors)

    async def _park_or_close_root(self, errors: list[BaseException]) -> None:
        if self._open_sessions is not None and self._compacting_root() is not None:
            await self._release_connection_claims(errors)
        if (
            isinstance(self._root, SessionBackendScheduledWork)
            and self._root.has_scheduled_loops
        ):
            await self._loop_handoff.check()
        if self._park_running_session():
            self._closing_root = False
            self._tell_states_missed_while_closing()
            return
        await self._loop_handoff.stop()
        self._tell_states_missed_while_closing(parked=False)
        try:
            await self._close_root()
        except BaseException as exc:
            errors.append(exc)

    def _tell_states_missed_while_closing(self, *, parked: bool = True) -> None:
        # From ``_closed`` until it is parked or closed, no channel held the
        # session: its owner is told now of a change made meanwhile, the one
        # that parked it or, closed, this channel's.
        root = self._root
        if self._session_states is None or root is None:
            return
        if parked:
            self._session_states.held_again(root.session_id)
        else:
            self._session_states.let_go(root.session_id)

    async def _loop_storage_root(self) -> Path | None:
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostStorageRoot):
            return None
        return await host.storage_root()

    def _park_running_session(self) -> bool:
        if self._open_sessions is None or not self._park_on_close:
            return False
        # A root being deleted is not parked: another channel would resume a session the
        # delete is removing, and keep its adapter once the delete shut it down. The close
        # waits for the delete instead, so a delete that is then refused leaves the root
        # closed, not parked: a resume reopens it from disk, where a turn waiting on a
        # question waits again and a turn in a model call is stopped.
        if self._root is not None and any(
            root is self._root for root in self._backend_deletes.values()
        ):
            return False
        return park_running_session(
            self, self._open_sessions, loop_handoff=self._loop_handoff
        )

    @asynccontextmanager
    async def _claim_opening(
        self, claimed: AsyncExitStack, session_id: str
    ) -> AsyncIterator[None]:
        """``_opening(session_id)``, left to ``claimed`` to end: past the
        backend's open, until the session is activated on this channel.
        """
        await claimed.enter_async_context(self._opening(session_id))
        yield

    def _opening(self, session_id: str) -> AbstractAsyncContextManager[None]:
        if self._open_sessions is None or self._left_turn_session == session_id:
            return nullcontext()
        # A holder opening its own session again is not refused for itself.
        return self._open_sessions.opening(session_id, asker=self)

    async def _attach_parked(
        self, params: SessionResumeParams
    ) -> SessionReadResponse | None:
        if self._open_sessions is None:
            return None
        if (
            self._enforces_ownership()
            and self._left_turn_session is None
            and self._open_sessions.parked(params.session_id)
        ):
            # A client's take-over, which the shared server does not offer yet.
            raise no_holder(params.session_id)
        return await attach_parked(self, self._open_sessions, params)

    def _subscribe_artifacts(self) -> None:
        self._stop_artifact_subscription()
        host = self._session_backend_host
        if isinstance(host, SessionBackendHostArtifacts):
            self._unsubscribe_artifacts = host.subscribe_artifacts(
                self._send_notification_soon
            )

    async def _close_root(self) -> None:
        root = self._root
        previous_closing = self._closing_root
        self._closing_root = True
        closing = (
            self._open_sessions.closing(root.session_id)
            if self._open_sessions is not None and root is not None
            else nullcontext()
        )
        had_loops = (
            isinstance(root, SessionBackendScheduledWork) and root.has_scheduled_loops
        )
        defer_until = (
            root.unpersisted_defer_until
            if isinstance(root, SessionBackendLoopScheduling)
            else None
        )
        closed_session_id = root.session_id if root is not None else None
        try:
            with closing:
                async with self._lifecycle_transition():
                    root = self._root
                    if root is not None:
                        had_loops = had_loops or (
                            isinstance(root, SessionBackendScheduledWork)
                            and root.has_scheduled_loops
                        )
                        if isinstance(root, SessionBackendLoopScheduling):
                            defer_until = root.unpersisted_defer_until or defer_until
                        closed_session_id = root.session_id
                    try:
                        if self._held_requests:
                            await self._held_requests_drained.wait()
                        await self._drain_backend_deletes()
                        await self._session_backend_host.shutdown()
                    finally:
                        self._set_root(None)
                        self._replay_attached_root_id = None
                        if root is not None:
                            self._event_replay.discard_root(root.session_id)
        finally:
            self._closing_root = previous_closing
            if had_loops and closed_session_id is not None:
                self.notify_scheduled_loops_changed(
                    closed_session_id, defer_until=defer_until
                )

    async def _drain_backend_deletes(self) -> None:
        if not self._backend_deletes:
            return
        # A delete whose client left finishes before the sessions close
        # under it. ``wait`` leaves it running if this close is cancelled.
        _, pending = await asyncio.wait(
            tuple(self._backend_deletes), timeout=_DELETE_DRAIN_SECONDS
        )
        if not pending:
            return
        logger.warning(
            "Cancelling %d session delete(s) still running after %ss",
            len(pending),
            _DELETE_DRAIN_SECONDS,
        )
        # Before the host shuts down under them. Cancelled before the
        # Host removed the root's folder, a delete resumes its
        # session's writes and the next delete finishes it; cancelled
        # after, the session is gone, and its subagents' plugin data
        # may be left behind.
        for task in pending:
            task.cancel()
        # A cancelled delete still waits for a removal already under
        # way; a stalled file system must not hold the close forever.
        _, stuck = await asyncio.wait(pending, timeout=_DELETE_CANCEL_SECONDS)
        if stuck:
            logger.warning(
                "Closing with %d cancelled session delete(s) still running", len(stuck)
            )

    async def _detach_connection(self, transport: JsonRpcTransport) -> None:
        if self._transport is not transport:
            return
        if self._closed:
            return
        # Its views left with it.
        self._idle_release.stop()
        errors = await self._stop_request_tasks(asyncio.current_task())
        await self._release_connection_claims(errors)
        self._callback_deliveries.requests.clear()
        self._abandon_client_requests("The client disconnected")
        self._pending_notifications.clear()
        self._event_replay.clear()
        self._replay_attached_root_id = None
        self._connection_attached = False
        self._attaching = False
        self._transport = None
        self._serve_task = None
        self._initialization = InitializationState.UNINITIALIZED
        self._client_info = None
        self._client_capabilities = ClientCapabilities()
        try:
            await transport.close()
        except BaseException as exc:
            errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("App-server connection cleanup failed", errors)

    async def _release_connection_claims(self, errors: list[BaseException]) -> None:
        if isinstance(self._root, SessionBackendQueuedTurnEditing):
            try:
                await self._root.abandon_active_queued_turn_edit()
            except BaseException as exc:
                errors.append(exc)
        if (
            isinstance(self._root, SessionBackendCompactionWork)
            and self._root.compacting
        ):
            try:
                await self._root.abandon_compaction_reply()
            except BaseException as exc:
                errors.append(exc)

    async def _stop_background_tasks(
        self, current: asyncio.Task[object] | None
    ) -> list[BaseException]:
        tasks = [task for task in self._request_tasks if task is not current]
        tasks.extend(self._leases.take())
        self._stop_artifact_subscription()
        self._stop_storage_updates_now()
        self._stop_process_subscriptions()
        self._stop_session_states_now()
        backend_events = self._backend_event_task
        self._backend_event_task = None
        self._backend_event_backend = None
        if backend_events is not None and backend_events is not current:
            tasks.append(backend_events)
        errors = await cancel_tasks(tasks, label="app-server background")
        if self._local_mcp_tools is not None:
            try:
                await self._local_mcp_tools.aclose()
            except Exception as exc:
                errors.append(exc)
        if isinstance(self._session_backend_host, SessionBackendHostBackgroundTasks):
            errors.extend(
                await self._session_backend_host.stop_background_tasks(current)
            )
        return errors

    async def _stop_request_tasks(
        self, current: asyncio.Task[object] | None
    ) -> list[BaseException]:
        tasks = [task for task in self._request_tasks if task is not current]
        tasks.extend(self._leases.take())
        self._stop_artifact_subscription()
        self._stop_storage_updates_now()
        self._stop_process_subscriptions()
        self._stop_session_states_now()
        backend_events = self._backend_event_task
        self._backend_event_task = None
        self._backend_event_backend = None
        if backend_events is not None and backend_events is not current:
            tasks.append(backend_events)
        errors = await cancel_tasks(tasks, label="app-server request")
        if self._local_mcp_tools is not None:
            try:
                await self._local_mcp_tools.drop_runtime()
            except Exception as exc:
                errors.append(exc)
        return errors

    def _request_finished(self, task: asyncio.Task[None]) -> None:
        self._request_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is None or self._closed:
            return
        self._request_error = error
        if self._serve_task is not None:
            self._serve_task.cancel()

    async def _handle_request(self, request: ServerRequest) -> None:
        if request.method in _SESSION_ATTACHMENT_CANDIDATES:
            async with self._attachment_lock:
                await self._handle_request_once(request)
            return
        await self._handle_request_once(request)

    def _api_key_policy(
        self, request: ServerRequest | None = None
    ) -> AbstractContextManager[None]:
        del request
        return connection_api_key_policy(environment=self._environment)

    async def _handle_request_once(self, request: ServerRequest) -> None:
        self._idle_release.requested(request.method)
        was_attached = self._connection_attached
        attachment_candidate = request.method in _SESSION_ATTACHMENT_CANDIDATES
        if attachment_candidate:
            self._begin_attachment()
        with self._api_key_policy(request):
            with store_read_caller(request.method):
                outcome = await self._dispatch_or_error(request)
            if request.method == "session/list" and _lists_sessions(request.params):
                self._first_listing_answered.set()
            if isinstance(outcome, _ErrorDispatch):
                try:
                    await self._send_error(request.id, outcome.error)
                except BaseException:
                    if outcome.on_response_abandoned is not None:
                        outcome.on_response_abandoned()
                    if attachment_candidate:
                        await self._finish_attachment(was_attached)
                    raise
                if attachment_candidate:
                    await self._finish_attachment(was_attached)
                if outcome.after_response is not None:
                    outcome.after_response()
                # A stop refused for a session another connection holds
                # leaves this connection, and its own session, as they are.
                if request.method == "session/stop" and not is_ownership_refusal(
                    outcome.error.data
                ):
                    await self.close()
                return
            if attachment_candidate and (outcome.session_attached or was_attached):
                self._commit_replay_attachment()
            try:
                await self._send({
                    "jsonrpc": "2.0",
                    "id": request.id,
                    "result": outcome.response.model_dump(mode="json", by_alias=True),
                })
            except BaseException:
                if outcome.on_response_abandoned is not None:
                    outcome.on_response_abandoned()
                if attachment_candidate:
                    await self._finish_attachment(was_attached)
                raise
            if attachment_candidate:
                await self._finish_attachment(outcome.session_attached or was_attached)
            await self._after_response(request, outcome)

    def _begin_attachment(self) -> None:
        self._attaching = True
        self._connection_attached = False
        self._pending_notifications.clear()
        self._callback_deliveries.sent_since_attach.clear()

    def _commit_replay_attachment(self) -> None:
        """Publish replay scope before writing the attach reply so an immediate
        concurrent ``events/read`` never races ahead of ``_finish_attachment``.
        """
        current_root = self._root
        self._replay_attached_root_id = (
            current_root.session_id if current_root is not None else None
        )
        for notification in self._pending_notifications:
            self._record_replay_event(
                notification.method,
                notification.params,
                child_session=notification.child_session,
                source_root=notification.source_root,
                source_root_id=notification.root_session_id,
            )

    async def _finish_attachment(self, attached: bool) -> None:
        if not attached:
            self._pending_notifications.clear()
            self._replay_attached_root_id = None
            self._event_replay.clear()
            self._attaching = False
            self._connection_attached = False
            return
        current_root = self._root
        self._replay_attached_root_id = (
            current_root.session_id if current_root is not None else None
        )
        while self._pending_notifications:
            pending = self._pending_notifications
            self._pending_notifications = []
            for notification in pending:
                self._record_replay_event(
                    notification.method,
                    notification.params,
                    child_session=notification.child_session,
                    source_root=notification.source_root,
                    source_root_id=notification.root_session_id,
                )
            for notification in pending:
                await self._send_notification(notification.method, notification.params)
        self._attaching = False
        self._connection_attached = True

    async def _dispatch_or_error(
        self, request: ServerRequest
    ) -> DispatchResult | _ErrorDispatch:
        try:
            if request.method == "initialize":
                return DispatchResult(self._initialize(request.params))
            if self._initialization is not InitializationState.INITIALIZED:
                raise RequestFailure(
                    ProtocolErrorCode.NOT_INITIALIZED,
                    "initialize must be the first request",
                )
            refusal = await self._ownership_refusal(request.method, request.params)
            if refusal is not None:
                raise refusal
            try:
                dispatched = await self._dispatch_request(
                    request.method, request.params
                )
            except Exception as exc:
                if (denied := agere_home_access_denied(exc)) is None:
                    raise
                raise denied from exc
            if dispatched.session_attached and not dispatched.callbacks_checked:
                await self._validate_open_callback_capabilities(request.method)
            return dispatched
        except (RequestFailure, SessionBackendError) as exc:
            if isinstance(exc, SessionBackendError) and _is_unexpected(exc):
                self._report_dispatch_error(request.method, exc)
            return _ErrorDispatch(
                ProtocolError(code=exc.code, message=str(exc), data=exc.data),
                after_response=(
                    exc.after_response if isinstance(exc, SessionBackendError) else None
                ),
                on_response_abandoned=(
                    exc.on_response_abandoned
                    if isinstance(exc, SessionBackendError)
                    else None
                ),
            )
        except ValidationError as exc:
            data = InvalidParamsData(
                error_count=exc.error_count(),
                issues=[
                    InvalidParamsIssue(path=list(issue["loc"]), message=issue["msg"])
                    for issue in exc.errors()
                ],
            ).model_dump(mode="json", by_alias=True)
            logger.warning(
                "Rejected %s: invalid request parameters: %s",
                request.method,
                format_invalid_params_issues(data) or "<no field detail>",
            )
            return _ErrorDispatch(
                ProtocolError(
                    code=ProtocolErrorCode.INVALID_PARAMS,
                    message="Invalid request parameters",
                    data=data,
                )
            )
        except Exception as exc:
            logger.exception("Unhandled error dispatching %s", request.method)
            self._report_dispatch_error(request.method, exc)
            return _ErrorDispatch(
                ProtocolError(
                    code=ProtocolErrorCode.INTERNAL_ERROR,
                    message=str(exc),
                    # The message names paths and values; the type lets a client
                    # group the failures by cause.
                    data={"exceptionType": type(exc).__name__},
                )
            )

    async def _after_response(
        self, request: ServerRequest, dispatched: DispatchResult
    ) -> None:
        if request.method == "callback/result":
            result = request.params.get("result")
            callback_id = result.get("callbackId") if isinstance(result, dict) else None
            if isinstance(callback_id, str):
                self._mark_callback_answered(callback_id)
        if dispatched.after_response is not None:
            dispatched.after_response()
        if dispatched.session_attached:
            if request.method in _RUNNING_TURN_ANNOUNCEMENT_METHODS:
                await self._wait_for_running_turn_announcement()
            await self._redeliver_open_callbacks(request.method)
        if dispatched.runtime_updated and self._root is not None:
            if not isinstance(self._root, SessionBackendRuntimeView):
                raise RuntimeError(
                    "The selected backend cannot project its runtime state"
                )
            await self._notify("runtime/updated", self._root.runtime_updated_params())
        if request.method == "session/stop":
            await self.close()

    async def _dispatch_request(  # noqa: PLR0911, PLR0912 - explicit route ownership
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method not in SERVER_METHODS:
            raise method_not_found(method)
        if service := service_for_method(method):
            state = service_state(service)
            if state is not ServiceState.READY:
                raise RequestFailure(
                    ProtocolErrorCode.NOT_IMPLEMENTED
                    if state is ServiceState.UNAVAILABLE
                    else ProtocolErrorCode.FORBIDDEN,
                    f"Optional service {service.value} is {state.value}.",
                    {"service": service.value, "state": state.value},
                )
        if method == "setup/logout":
            return await self._dispatch_setup_logout(raw_params)
        if method == "loops/preview":
            from agere.app_server._loop_preview import preview_loop

            return DispatchResult(preview_loop(raw_params))
        if method == "session/clientLoss/update":
            return self._update_client_loss(raw_params)
        if method == "events/read":
            return self._events_read(raw_params)
        if method == "session/view":
            return self._view(raw_params)
        if method in {"session/leftTurns/read", "session/leftTurns/interrupt"}:
            return await self._dispatch_left_turns(method, raw_params)
        if method in {"session/turnsInFlight/read", "session/turnsInFlight/interrupt"}:
            return await self._dispatch_turns_in_flight(method, raw_params)
        if method == "session/pendingCallbacks/read":
            validate_wire(PendingCallbacksReadParams, raw_params)
            return DispatchResult(await self._read_pending_callbacks())
        if method == "session/pendingCallback/answer":
            answer = PendingCallbackAnswerParams.model_validate(
                raw_params, by_alias=True, by_name=False, extra="forbid"
            )
            return DispatchResult(await self._answer_pending_callback(answer))
        if method == "imports/discover":
            validate_wire(ImportDiscoveryParams, raw_params)
            return await self._require_imports().discover()
        if method == "imports/start":
            params = validate_wire(ImportJobStartParams, raw_params)
            return await self._require_imports().start(
                params.harnesses, notify=self._route_notification
            )
        if method == "imports/read":
            params = validate_wire(ImportJobReadParams, raw_params)
            return await self._require_imports().read(
                params.after_event_id, params.wait_ms
            )
        if method in LOCAL_MCP_METHODS:
            return DispatchResult(await self._dispatch_local_mcp(method, raw_params))
        if method.startswith((
            "storage/usage/",
            "storage/leftovers/",
            "storage/sessions/",
        )):
            return await self._dispatch_storage_usage(method, raw_params)
        if self._mcp_catalog_service is not None and self._mcp_catalog_service.handles(
            method
        ):
            return await self._mcp_catalog_service.dispatch(
                method, raw_params, root=self._root, notify=self._notify
            )
        if (
            self._plugin_catalog_service is not None
            and self._plugin_catalog_service.handles(method)
        ):
            return await self._plugin_catalog_service.dispatch(
                method, raw_params, root=self._root
            )
        if method in {
            "commands/list",
            "diagnostics/logLevel/read",
            "config/schema",
            "config/pr_automations/read",
            "config/pr_automations/update",
            "config/telemetry/read",
            "config/telemetry/update",
            "hooks/delete",
            "hooks/list",
            "hooks/save",
            "plugins/local/details",
            "plugins/local/list",
            "plugins/local/setEnabled",
            *LOCAL_PROJECT_METHODS,
            *PROJECT_LINK_METHODS,
            "session/history/get",
            "setup/load-credential",
            "setup/status",
            "setup/store-credential",
            "setup/submit-choices",
            "skills/local/delete",
            "skills/local/list",
            "skills/local/read",
            "skills/local/setEnabled",
            "skills/local/write",
            "workspace/git/checkouts",
            "workspace/git/worktrees/auto/update",
            "workspace/git/worktrees/limit/update",
            "workspace/git/worktrees/list",
            "workspace/git/worktrees/prune",
            "workspace/git/worktrees/remove",
            "workspace/trust/folders/add",
            "workspace/trust/folders/inspect",
            "workspace/trust/folders/list",
            "workspace/trust/folders/update",
            "workspace/trust/status",
            "workspace/trust/untrustedConfig",
        }:
            # The attached session is the caller; its own worktree holder does
            # not count as in use for the worktree-remove questions it asks.
            # The setup methods are session-less by construction: the wizard
            # runs before any session, so they never build or read a runtime.
            result = await self._host_handler.dispatch(
                method,
                raw_params,
                session_id=self._root.session_id if self._root is not None else None,
                plugin_commands=(
                    self._root.listable_plugin_commands()
                    if method == "commands/list"
                    and isinstance(self._root, SessionBackendPluginCommands)
                    else ()
                ),
                worktree_trust_store=(
                    self._root.worktree_trust_store
                    if method == "workspace/git/worktrees/remove"
                    and isinstance(self._root, SessionBackendWorktreeTrust)
                    else None
                ),
                client_info=self._initialized_client_info(),
                supported_plugin_parts=self._client_capabilities.supported_plugin_parts(),
            )
            if isinstance(result.response, SetupStoreCredentialResponse):
                self._credential_stored(result.response)
            return result
        if method == "session/delete":
            return await self._delete_session(raw_params)
        if method in {
            "session/lease/subscribe",
            "session/states/subscribe",
            "artifacts/subscribe",
            "config/subscribe",
            "session/stored/subscribe",
        }:
            return await self._subscribe(method, raw_params)
        if _omits_session_id(method, raw_params):
            # The attached session, if any, tells the config reads the
            # connection's own session is already fetching what they would.
            return await self._host_handler.dispatch(
                method,
                raw_params,
                session_id=self._root.session_id if self._root is not None else None,
                client_info=self._client_info,
            )
        if self._root is None:
            return await self._dispatch_without_root(method, raw_params)
        result = await self._dispatch_to_root(method, raw_params)
        if method == "session/stop":
            await self._close_attached_runtime()
        return result

    def _update_client_loss(self, raw_params: dict[str, Any]) -> DispatchResult:
        """The connection's keep-running switch, read when it ends without
        ``session/stop``. Only the shared server has it: the ownership rule
        refused any connection but the holder already. In a multiplexed
        process a running session parks when its channel closes, on a private
        server it stops, whatever the switch says.
        """
        params = validate_wire(SessionClientLossUpdateParams, raw_params)
        if not self._enforces_ownership():
            return DispatchResult(EmptyResponse())
        # As a request naming a session the connection does not hold is
        # refused: before any session, then for another one.
        if self._root is None:
            raise RequestFailure(ProtocolErrorCode.CONFLICT, "No session attached")
        if self._attached_root(params.session_id) is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {params.session_id}"
            )
        self._park_on_close = params.keep_running
        return DispatchResult(EmptyResponse())

    def _events_read(self, raw_params: dict[str, Any]) -> DispatchResult:
        """Serve bounded in-memory replay of sequenced session notifications."""
        params = validate_wire(EventsReadParams, raw_params)
        attached_root_id = (
            self._replay_attached_root_id
            if self._root is not None
            and self._replay_attached_root_id == self._root.session_id
            else None
        )
        return DispatchResult(
            response=self._event_replay.read(params, attached_root_id=attached_root_id)
        )

    async def _close_attached_runtime(self) -> None:
        self._closed = True
        errors = await self._stop_background_tasks(asyncio.current_task())
        try:
            await self._close_root()
        except BaseException as exc:
            errors.append(exc)
        raise_if_cancelled(errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("App-server session shutdown failed", errors)

    @asynccontextmanager
    async def _held_for_delete(self, session_id: str) -> AsyncIterator[None]:
        """A delete holds the session as the process's own resumes do: one
        under way is waited for, and one asked meanwhile finds it gone. A
        session kept open only for its loops is closed first.
        """
        sessions = self._open_sessions
        if sessions is None:
            yield
            return
        claim = await sessions.begin_resume(session_id)
        try:
            await close_parked_for_delete(sessions, session_id)
            yield
        finally:
            sessions.end_resume(session_id, claim)

    async def _delete_session(self, raw_params: dict[str, Any]) -> DispatchResult:
        """``session/delete``, then its worktrees, best effort: the answer
        stays ``EmptyResponse`` whatever the worktree removal does.
        """
        result = await self._delete_session_now(raw_params)
        session_id = validate_wire(SessionDeleteParams, raw_params).session_id
        self._event_replay.discard_root(session_id)
        self.notify_scheduled_loops_changed(session_id)
        await self._remove_deleted_worktrees([session_id])
        return result

    async def _remove_deleted_worktrees(
        self, deleted: list[str]
    ) -> DeletedSessionsWorktrees:
        """The worktrees the deleted sessions leave unused, removed by the one
        rule on delete; failures logged and reported kept, never raised.
        """
        if not deleted:
            return DeletedSessionsWorktrees()
        try:
            return await asyncio.to_thread(
                remove_deleted_sessions_worktrees,
                deleted,
                self._host_handler.harness_trust_store(),
            )
        # Broad: the sessions are already deleted; the delete must still answer.
        except Exception:
            logger.warning(
                "Failed to remove deleted sessions' worktrees", exc_info=True
            )
            return DeletedSessionsWorktrees()

    async def _delete_session_now(self, raw_params: dict[str, Any]) -> DispatchResult:
        params = validate_wire(SessionDeleteParams, raw_params)
        root = self._root
        if root is not None and params.session_id == root.session_id:
            # Nothing awaits between this check and the delete registering in
            # ``_backend_deletes``, so no compaction can start in between.
            self._require_replaceable_root()
            return await self._delete_held_session(params)
        async with self._held_for_delete(params.session_id):
            # Under ownership, checked again once the waits are over: another
            # channel's open under way may hold the session by then.
            refusal = await self._ownership_refusal("session/delete", raw_params)
            if refusal is not None:
                raise refusal
            return await self._delete_held_session(params)

    async def _delete_held_session(self, params: SessionDeleteParams) -> DispatchResult:
        """The delete itself, once nothing else of the process holds the
        session: this channel's own root, or one ``_held_for_delete`` holds.
        """
        raw_params = params.model_dump(mode="json", by_alias=True, exclude_none=True)
        root = self._root
        is_root = root is not None and params.session_id == root.session_id
        references_child = isinstance(
            root, SessionBackendChildSessionIndex
        ) and root.references_child(params.session_id)
        if isinstance(self._session_backend_host, SessionBackendHostDelete):
            # Shielded: a client that disconnects mid-delete loses only the
            # answer. Cut short, the Host's deletion could stop halfway, the
            # session's sidecar writes and plugin data outlive it, and the
            # connection stay attached to a session that is gone.
            task = asyncio.create_task(
                self._delete_from_backend_host(
                    self._session_backend_host,
                    params,
                    deleted_root=root if is_root else None,
                )
            )
            self._backend_deletes[task] = root if is_root else None
            task.add_done_callback(
                functools.partial(self._backend_delete_finished, params.session_id)
            )
            return await asyncio.shield(task)
        if is_root or references_child:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "Deleting a live session is not supported"
            )
        result = await self._host_handler.dispatch("session/delete", raw_params)
        await asyncio.to_thread(touch_stale_marker)
        return result

    @functools.cached_property
    def _backend_deletes(
        self,
    ) -> dict[asyncio.Task[DispatchResult], SessionBackend | None]:
        """Session deletes, which finish even when their request is cancelled, each with the
        attached root it deletes, if any. That root refuses manual compaction
        until its delete finishes.
        """
        return {}

    def _backend_delete_finished(
        self, session_id: str, task: asyncio.Task[DispatchResult]
    ) -> None:
        self._backend_deletes.pop(task, None)
        # Its request may be gone: a fault would otherwise go unseen. A refusal
        # is the client's answer, and the adapter logs the Host's; this covers a
        # fault elsewhere, such as in the detach.
        if task.cancelled() or (error := task.exception()) is None:
            return
        if isinstance(error, (SessionBackendError, RequestFailure)):
            return
        logger.warning(
            "Session delete failed: session_id=%s", session_id, exc_info=error
        )

    async def _delete_from_backend_host(
        self,
        host: SessionBackendHostDelete,
        params: SessionDeleteParams,
        *,
        deleted_root: SessionBackend | None,
    ) -> DispatchResult:
        response = await host.delete(params)
        # Only while the deleted root is still attached: a client that left and
        # came back meanwhile may have opened another session. The check and
        # the detach run with no await between them, so a session attached
        # meanwhile is never the one detached; the lifecycle lock is not taken,
        # as a close holds it while it waits for this delete.
        if deleted_root is not None and self._root is deleted_root:
            await self._detach_deleted_root(params.session_id)
        # In the task, not the request: a client that left still gets the
        # storage panel refreshed.
        await asyncio.to_thread(touch_stale_marker)
        return DispatchResult(response=response)

    async def _detach_deleted_root(self, session_id: str) -> None:
        self._idle_release.stop()
        backend_events = self._backend_event_task
        self._backend_event_task = None
        self._backend_event_backend = None
        self._set_root(None)
        self._replay_attached_root_id = None
        self._event_replay.discard_root(session_id)
        self._callback_deliveries.requests.clear()
        if backend_events is not None:
            await cancel_tasks([backend_events], label="deleted session events")

    async def _dispatch_without_root(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method in {"session/start", "session/resume", "session/continue"}:
            return await self._open_initial_session(method, raw_params)
        if result := await self._dispatch_backend_host_operation(method, raw_params):
            return result
        if method == "session/history/list":
            return await self._dispatch_stored_session(method, raw_params)
        if self._host_handler.handles(method):
            return await self._host_handler.dispatch(
                method, raw_params, client_info=self._client_info
            )
        return await self._open_initial_session(method, raw_params)

    async def _dispatch_to_root(
        self, method: str, raw_params: dict[str, Any], *, from_held: bool = False
    ) -> DispatchResult:
        root = self._root
        if root is None:
            raise RuntimeError("Root session closed while dispatching a request")
        host_result = await self._dispatch_backend_host_operation(
            method, raw_params, publish_started_archives=not from_held
        )
        if host_result is not None:
            return host_result
        root.guard_request()
        if method == "session/compact":
            # Nothing awaits between this check and the compaction registering
            # on root, so no replacement can start in between.
            self._require_compactable_root()
        backend_result = await self._dispatch_backend_operation(
            root, method, raw_params
        )
        if backend_result is not None:
            try:
                if not backend_result.events_flushed:
                    await self._flush_backend_events(root)
            except BaseException:
                # The response never reached the writer. Don't leave events
                # waiting for an acknowledgement that cannot arrive.
                if backend_result.on_response_abandoned is not None:
                    backend_result.on_response_abandoned()
                raise
            return backend_result
        if method in _SESSION_BACKEND_METHODS:
            raise RuntimeError(f"Session backend method was not routed: {method}")
        if not isinstance(root, SessionBackendExtension):
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                f"The selected session backend does not support {method}",
            )
        previous_session_id = root.session_id
        try:
            result = await root.dispatch_extension(method, raw_params)
        except SessionBackendError as exc:
            if exc.code is ProtocolErrorCode.NOT_FOUND and method in {
                "session/read",
                "session/history/list",
            }:
                return await self._dispatch_stored_session(method, raw_params)
            raise
        if result.session_attached and root.session_id != previous_session_id:
            self._event_replay.discard_root(previous_session_id)
            subscription = await root.subscribe(
                SessionReadParams(
                    session_id=root.session_id, history=PageRequest(limit=200)
                )
            )
            self._event_replay.register_session(
                root.session_id, baseline_event_id=subscription.snapshot.last_event_id
            )
            await self._replace_backend_event_task(root, subscription)
            await self._replay_pending_backend_events(
                root, subscription.snapshot.last_event_id
            )
        await self._flush_backend_events(root)
        return result

    async def _dispatch_stored_session(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        host = self._session_backend_host
        if method == "session/history/list" and isinstance(
            host, SessionBackendHostHistoryList
        ):
            try:
                return DispatchResult(
                    await host.list_history(
                        validate_wire(SessionHistoryListParams, raw_params)
                    )
                )
            except SessionBackendError as exc:
                if exc.code is not ProtocolErrorCode.NOT_FOUND:
                    raise
        return await self._host_handler.dispatch(method, raw_params)

    async def _dispatch_backend_host_operation(  # noqa: PLR0911 - explicit route ownership
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        route_held: bool = True,
        publish_started_archives: bool = True,
    ) -> DispatchResult | None:
        if method in {"session/list", "session/read", "config/read"}:
            return await self._dispatch_backend_host_read(method, raw_params)
        # The artifacts namespace is session-scoped but answers without a
        # runtime: a stored session reads, marks viewed and syncs its persisted
        # metadata, so a connection with no session attached — Desktop's
        # catalogue channel — can serve it.
        host = self._session_backend_host
        if method == "artifacts/list" and isinstance(host, SessionBackendHostArtifacts):
            return DispatchResult(
                await host.list_artifacts(
                    validate_wire(ArtifactsListParams, raw_params)
                )
            )
        if method == "artifacts/markViewed" and isinstance(
            host, SessionBackendHostArtifacts
        ):
            return DispatchResult(
                await host.mark_artifacts_viewed(
                    validate_wire(ArtifactsMarkViewedParams, raw_params)
                )
            )
        if method == "artifacts/runAction" and isinstance(
            host, SessionBackendHostArtifacts
        ):
            return DispatchResult(
                await host.run_artifact_action(
                    validate_wire(ArtifactsRunActionParams, raw_params)
                )
            )
        if method == "artifacts/sync" and isinstance(host, SessionBackendHostArtifacts):
            return DispatchResult(
                await host.sync_artifacts(
                    validate_wire(ArtifactsSyncParams, raw_params)
                )
            )
        if method == "subscriptions/list" and isinstance(
            host, SessionBackendHostSubscriptions
        ):
            return DispatchResult(
                await host.list_subscriptions(
                    validate_wire(SubscriptionsListParams, raw_params)
                )
            )
        if method == "subscriptions/set" and isinstance(
            host, SessionBackendHostSubscriptions
        ):
            return DispatchResult(
                await host.set_subscription(
                    validate_wire(SubscriptionsSetParams, raw_params)
                )
            )
        if method in _ROUTED_SESSION_MUTATION_METHODS:
            return await self._dispatch_session_mutation(
                method,
                raw_params,
                route_held=route_held,
                publish_started_archives=publish_started_archives,
            )
        if method == "session/fork":
            params = validate_wire(SessionForkParams, raw_params)
            await self._fork_source_settled(raw_params)
            if params.attach:
                self._require_replaceable_root()
            with self._replacing_root() if params.attach else nullcontext():
                result = await self._session_backend_host.fork(params)
                response = result.response
                if result.backend is not None:
                    snapshot = await self._activate_backend(
                        result.backend, params.history_limit
                    )
                    response = response.model_copy(
                        update={
                            "state": snapshot.state,
                            "last_event_id": snapshot.last_event_id,
                        }
                    )
                    self._idle_release.opened(
                        viewing=False, idle_enabled=self._idle_release_enabled()
                    )
            return DispatchResult(
                response,
                after_response=result.after_response,
                session_attached=result.backend is not None,
            )
        if handoff := await self._dispatch_backend_host_handoff(method, raw_params):
            return handoff
        return await self._dispatch_backend_host_lifecycle(method, raw_params)

    async def _dispatch_session_mutation(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        route_held: bool,
        publish_started_archives: bool,
    ) -> DispatchResult | None:
        prepared = self._prepare_session_mutation(method, raw_params)
        if prepared is None:
            return None
        session_id, wire_params, response_type, run_local = prepared
        if route_held and (self._root is None or self._root.session_id != session_id):
            for attempt in range(2):
                routed = await self.route_held_request(session_id, method, wire_params)
                if routed is not None:
                    response = validate_wire(response_type, routed)
                    await self._on_routed_session_mutation(session_id, response)
                    return DispatchResult(response)
                try:
                    response = await run_local()
                except (SessionBackendError, RequestFailure) as exc:
                    if attempt == 0 and _is_session_busy_error(exc):
                        continue
                    raise
                if publish_started_archives:
                    await self._publish_started_archives(response)
                return DispatchResult(response)
        response = await run_local()
        if self._root is not None and self._root.session_id == session_id:
            await self._flush_backend_events(self._root)
        if publish_started_archives:
            await self._publish_started_archives(response)
        return DispatchResult(response)

    def _prepare_session_mutation(  # noqa: PLR0911 - explicit dispatch per mutation method
        self, method: str, raw_params: dict[str, Any]
    ) -> (
        tuple[
            str,
            dict[str, Any],
            type[ProtocolModel],
            Callable[[], Awaitable[ProtocolModel]],
        ]
        | None
    ):
        host = self._session_backend_host
        if method == "session/rename":
            params = validate_wire(SessionTitleUpdateParams, raw_params)
            return (
                params.session_id,
                params.model_dump(mode="json", by_alias=True),
                SessionTitleUpdateResponse,
                lambda: host.rename(params),
            )
        if method == "session/move":
            if not isinstance(host, SessionBackendHostMove):
                return None
            move_params = validate_wire(SessionMoveParams, raw_params)
            attached = self._attached_root(move_params.session_id)
            return (
                move_params.session_id,
                move_params.model_dump(mode="json", by_alias=True),
                SessionMoveResponse,
                lambda: host.move(move_params, attached),
            )
        if method == "session/relocate":
            if not isinstance(host, SessionBackendHostRelocate):
                return None
            relocate_params = validate_wire(SessionRelocateParams, raw_params)
            attached = self._attached_root(relocate_params.session_id)
            return (
                relocate_params.session_id,
                relocate_params.model_dump(mode="json", by_alias=True),
                SessionRelocateResponse,
                lambda: host.relocate(relocate_params, attached),
            )
        if method == "session/pin":
            if not isinstance(host, SessionBackendHostPin):
                raise method_not_found(method)
            pin_params = validate_wire(SessionPinParams, raw_params)
            return (
                pin_params.session_id,
                pin_params.model_dump(mode="json", by_alias=True),
                SessionPinResponse,
                lambda: host.pin(pin_params),
            )
        if method == "session/archive":
            if not isinstance(host, SessionBackendHostArchive):
                raise method_not_found(method)
            archive_params = validate_wire(SessionArchiveParams, raw_params)

            async def run_archive() -> SessionArchiveResponse:
                response = await host.archive(archive_params)
                await asyncio.to_thread(touch_stale_marker)
                return response

            return (
                archive_params.session_id,
                archive_params.model_dump(mode="json", by_alias=True),
                SessionArchiveResponse,
                run_archive,
            )
        if method == "session/markAsSeen":
            if not isinstance(host, SessionBackendHostSeenState):
                raise method_not_found(method)
            seen_params = validate_wire(SessionMarkAsSeenParams, raw_params)
            return (
                seen_params.session_id,
                seen_params.model_dump(mode="json", by_alias=True),
                EmptyResponse,
                lambda: host.mark_as_seen(seen_params),
            )
        if not isinstance(host, SessionBackendHostSeenState):
            raise method_not_found(method)
        unseen_params = validate_wire(SessionMarkAsUnseenParams, raw_params)
        return (
            unseen_params.session_id,
            unseen_params.model_dump(mode="json", by_alias=True),
            EmptyResponse,
            lambda: host.mark_as_unseen(unseen_params),
        )

    async def _on_routed_session_mutation(
        self, session_id: str, response: ProtocolModel
    ) -> None:
        if isinstance(self._session_backend_host, SessionBackendHostListingCache):
            self._session_backend_host.invalidate_listings()
        if isinstance(response, SessionArchiveResponse):
            self.notify_scheduled_loops_changed(session_id)
        if self._open_sessions is not None:
            storage = await self._stored_change_root()
            await publish_stored_change(self._open_sessions, storage, session_id)
            await self._publish_started_archives(response, storage=storage)

    async def _publish_started_archives(
        self, response: ProtocolModel, *, storage: str | None = None
    ) -> None:
        if (
            self._open_sessions is not None
            and isinstance(response, SessionArchiveResponse)
            and response.started_sessions is not None
            and response.started_sessions.archived
        ):
            resolved = (
                storage if storage is not None else await self._stored_change_root()
            )
            for started_id in response.started_sessions.archived:
                await publish_stored_change(self._open_sessions, resolved, started_id)
                self.notify_scheduled_loops_changed(started_id)

    async def _with_stored_session_id(
        self, params: SessionResumeParams
    ) -> SessionResumeParams:
        """``params`` naming its Session by full ID, so a short ID passes the
        same checks and opens the same Session, on either runtime.
        """
        if params.session_id != shorten_session_id(params.session_id):
            return params
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostStorageRoot):
            return params
        # The store this resume opens from: a project's config may name its own.
        # A failure here is the resume's own, so it is not swallowed.
        root = await host.storage_root(params.agent_config)
        session_id = await asyncio.to_thread(
            stored_session_id, str(root), params.session_id
        )
        return params.model_copy(update={"session_id": session_id})

    async def _stored_change_root(self) -> str | None:
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostStorageRoot):
            return None
        try:
            return str(await host.storage_root())
        except Exception:
            return None

    def _compacting_root(self) -> SessionBackend | None:
        root = self._root
        if isinstance(root, SessionBackendCompactionWork) and root.compacting:
            return root
        return None

    async def _reattach_compacting_root(
        self, method: str, root: SessionBackend, params: SessionResumeParams
    ) -> SessionReadResponse:
        """Resume the root that is compacting, for the client that holds it."""
        if root.session_id != params.session_id:
            self._require_replaceable_root()
        if self._activity_owner() != self._root_owner:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "Session is held by another client"
            )
        if isinstance(root, SessionBackendClientWidening):
            await root.widen_for_client(params.agent_config)
        return await self._activate_lifecycle_backend(
            method, root, params.history_limit
        )

    def _require_replaceable_root(self) -> None:
        if self._compacting_root() is not None:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "Cannot replace a session during compaction"
            )

    @contextmanager
    def _replacing_root(self) -> Iterator[None]:
        """Refuse manual compaction until the replacement is adopted.

        Adopting it shuts the attached session down, which would cancel a
        compaction started meanwhile.
        """
        self._root_replacements += 1
        try:
            yield
        finally:
            self._root_replacements -= 1

    def _require_compactable_root(self) -> None:
        if self._root_replacements:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "Cannot compact a session while it is being replaced",
            )
        if self._deleting_attached_root():
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "Cannot compact a session while it is being deleted",
            )

    def _deleting_attached_root(self) -> bool:
        """Whether a delete still running, also after its request was
        cancelled, deletes the attached root. The delete shuts the root down,
        which would cancel a compaction started meanwhile.
        """
        root = self._root
        return root is not None and any(
            deleted is root for deleted in self._backend_deletes.values()
        )

    def _attached_root(self, session_id: str) -> SessionBackend | None:
        if self._root is not None and self._root.session_id == session_id:
            return self._root
        return None

    async def _read_stored_session_config(
        self, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        """A stored session's configuration, answered without resuming it.

        The attached session answers for itself: it is the one holding the
        configuration the next turn will run. Only a session this connection is
        not sitting on reaches the store.
        """
        params = validate_wire(ConfigReadParams, raw_params)
        if params.session_id is None:
            return None
        if self._root is not None and self._root.session_id == params.session_id:
            return None
        if not isinstance(self._session_backend_host, SessionBackendHostConfigRead):
            return None
        return DispatchResult(await self._session_backend_host.read_config(params))

    async def _dispatch_backend_host_read(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "config/read":
            return await self._read_stored_session_config(raw_params)
        if method == "session/list":
            response = await self._session_backend_host.list(
                validate_wire(SessionListParams, raw_params)
            )
            return DispatchResult(response)
        response = await self._session_backend_host.read(
            validate_wire(SessionReadParams, raw_params)
        )
        return DispatchResult(response)

    async def _dispatch_backend_host_handoff(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        """Route the Host operations that hand the connection a new session.

        Both replace the attached backend rather than mutate it, so both run
        under a lifecycle transition and answer with the session re-attached.
        """
        if rewound := await self._dispatch_rewind_fork(method, raw_params):
            return rewound
        return await self._dispatch_history_clear(method, raw_params)

    async def _dispatch_history_clear(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method != "session/history/clear":
            return None
        if not isinstance(self._session_backend_host, SessionBackendHistoryClearHost):
            return None
        root = self._require_root()
        params = validate_wire(SessionHistoryClearParams, raw_params)
        async with self._lifecycle_transition():
            self._require_replaceable_root()
            with self._replacing_root():
                result = await self._session_backend_host.clear_history(root, params)
                try:
                    await self._activate_backend(result.backend, 200)
                except BaseException:
                    if result.on_failure is not None:
                        result.on_failure()
                    raise
            self._idle_release.reopened(idle_enabled=self._idle_release_enabled())
        return DispatchResult(
            SessionHistoryClearResponse(
                state=result.state, session_log=result.session_log
            ),
            after_response=result.after_response,
            session_attached=True,
            runtime_updated=True,
        )

    async def _dispatch_rewind_fork(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        """Route the fork half of ``session/rewind`` to the Host, if it owns it.

        Only the fork half: an in-place rewind never changes session identity,
        so it stays on the attached backend. A Host without this capability —
        or a request arriving before a session is attached — falls through to
        the backend's own ``session/rewind``.
        """
        if method != "session/rewind" or self._root is None:
            return None
        if not isinstance(self._session_backend_host, SessionBackendRewindForkHost):
            return None
        params = validate_wire(SessionRewindParams, raw_params)
        if params.inplace:
            return None
        async with self._lifecycle_transition():
            root = self._require_root()
            self._require_replaceable_root()
            with self._replacing_root():
                result = await self._session_backend_host.rewind_fork(root, params)
                await self._activate_backend(result.backend, 200)
            self._idle_release.reopened(idle_enabled=self._idle_release_enabled())
        return DispatchResult(
            result.response,
            after_response=result.after_response,
            session_attached=True,
            runtime_updated=True,
        )

    async def _dispatch_backend_host_lifecycle(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method not in _SESSION_BACKEND_HOST_LIFECYCLE_METHODS:
            return None
        async with self._lifecycle_transition():
            # A resume reattaching the compacting root replaces nothing, but
            # that compaction refuses another one anyway.
            with self._replacing_root():
                return await self._dispatch_backend_host_lifecycle_locked(
                    method, raw_params
                )

    async def _dispatch_backend_host_lifecycle_locked(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method != "session/resume":
            self._require_replaceable_root()
        if method == "session/start":
            async with scratch_folder_for(
                validate_wire(SessionStartParams, raw_params)
            ) as params:
                lifecycle = await self._session_backend_host.start(params)
                try:
                    first_turn = await self._apply_start_choices(
                        lifecycle.backend, params
                    )
                except BaseException:
                    await self._discard_started(lifecycle.backend)
                    raise
            self._record_session_created(lifecycle.backend)
            response = await self._activate_lifecycle_backend(
                method, lifecycle.backend, params.history_limit
            )
            self._idle_release.opened(
                viewing=False, idle_enabled=self._idle_release_enabled()
            )
            return DispatchResult(
                SessionStartResponse(
                    state=response.state, last_event_id=response.last_event_id
                ),
                after_response=_in_order(
                    lifecycle.after_response,
                    first_turn.after_response if first_turn else None,
                ),
                on_response_abandoned=(
                    first_turn.on_response_abandoned if first_turn else None
                ),
                session_attached=True,
            )
        if method == "session/resume":
            params = await self._with_stored_session_id(
                validate_wire(SessionResumeParams, raw_params)
            )
            after_response = None
            # The owner belongs to the live backend, not to notification delivery:
            # a transport can disappear halfway through a resume.
            root = self._compacting_root()
            if root is None:
                response = await self._attach_parked(params)
                attached_parked = response is not None
            else:
                response = await self._reattach_compacting_root(method, root, params)
                attached_parked = False
            if response is None:
                async with self._opening(params.session_id):
                    host = self._session_backend_host
                    if self._left_turn_session == params.session_id and isinstance(
                        host, SessionBackendHostSavedOpenOptions
                    ):
                        lifecycle = await host.resume_with_saved_open_options(params)
                    else:
                        lifecycle = await host.resume(params)
                    after_response = lifecycle.after_response
                    response = await self._activate_lifecycle_backend(
                        method, lifecycle.backend, params.history_limit
                    )
            self._idle_release.opened(
                viewing=params.viewing, idle_enabled=self._idle_release_enabled()
            )
            return DispatchResult(
                SessionResumeResponse(
                    state=response.state, last_event_id=response.last_event_id
                ),
                after_response=after_response,
                session_attached=True,
                runtime_updated=True,
                callbacks_checked=attached_parked,
            )
        if method == "session/continue":
            params = validate_wire(SessionContinueParams, raw_params)
            host = self._session_backend_host
            gated = isinstance(host, SessionBackendHostGatedContinue)
            if self._enforces_ownership() and not gated:
                # It could open a session another connection holds.
                raise RequestFailure(
                    ProtocolErrorCode.NOT_IMPLEMENTED,
                    "session/continue is not available on the shared app server "
                    "with this session backend",
                )
            async with AsyncExitStack() as claimed:
                if self._enforces_ownership() and gated:
                    # The session it picks is opened as a resume opens its
                    # own, and stays claimed until this channel holds it.
                    lifecycle = await host.continue_latest_opening(
                        params, functools.partial(self._claim_opening, claimed)
                    )
                else:
                    lifecycle = await host.continue_latest(params)
                response = await self._activate_lifecycle_backend(
                    method, lifecycle.backend, params.history_limit
                )
            self._idle_release.opened(
                viewing=False, idle_enabled=self._idle_release_enabled()
            )
            return DispatchResult(
                SessionContinueResponse(
                    state=response.state, last_event_id=response.last_event_id
                ),
                after_response=lifecycle.after_response,
                session_attached=True,
                runtime_updated=True,
            )
        raise RuntimeError(f"Unsupported session lifecycle method: {method}")

    async def _discard_started(self, backend: SessionBackend) -> None:
        """A first turn that failed may already have saved the session, and the
        client never gets its id to delete it.
        """
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostDelete):
            await backend.shutdown()
            return
        await host.delete(SessionDeleteParams(session_id=backend.session_id))

    async def _apply_start_choices(
        self, backend: SessionBackend, params: SessionStartParams
    ) -> SessionBackendResult[TurnStartResponse] | None:
        """Everything but the first turn applies while the session is unsaved, so
        a rejected choice leaves no session behind. The model goes last: unless
        `session_only`, it also writes the user's default, which a choice
        rejected after it would leave changed. The host already applied and
        pinned `agent_config.agent`.
        """
        session_id = backend.session_id
        if params.title is not None:
            await self._session_backend_host.rename(
                SessionTitleUpdateParams(session_id=session_id, title=params.title)
            )
        if params.model is not None or params.reasoning_effort is not None:
            written = await backend.write_model_config(
                ModelConfigWriteParams(
                    session_id=session_id,
                    model_alias=params.model,
                    reasoning_effort=params.reasoning_effort,
                    session_only=params.session_only,
                )
            )
            if written.response.rejected or written.response.failures:
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    "; ".join(written.response.failures)
                    or "The configuration rejected the model choice",
                )
        if params.first_turn is None:
            return None
        return await backend.start_turn(
            TurnStartParams(
                session_id=session_id,
                message=params.first_turn.message,
                client_user_message_id=params.first_turn.client_user_message_id,
            )
        )

    def _record_session_created(self, backend: SessionBackend) -> None:
        logger.debug(
            "Session created: harness=%s session_id=%s",
            self._session_backend_host.harness_kind,
            backend.session_id,
        )

    async def _dispatch_backend_operation(
        self, root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method.startswith("session/turn/"):
            return await self._dispatch_backend_turn(root, method, raw_params)
        match method.partition("/")[0]:
            case "session":
                return await self._dispatch_backend_session(root, method, raw_params)
            case "turn":
                return await self._dispatch_backend_turn(root, method, raw_params)
            case "config":
                return await self._dispatch_backend_config(root, method, raw_params)
            case "callback":
                return await self._dispatch_backend_callback(root, method, raw_params)
        return None

    @staticmethod
    async def _dispatch_backend_session(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "session/agent/update":
            result = await root.switch_agent(
                validate_wire(AgentSwitchParams, raw_params)
            )
            return DispatchResult(
                result.response,
                after_response=result.after_response,
                runtime_updated=result.response.applied,
            )
        if method == "session/approvalPolicy/update":
            result = await root.switch_approval_policy(
                validate_wire(ApprovalPolicySwitchParams, raw_params)
            )
            return DispatchResult(
                result.response,
                after_response=result.after_response,
                runtime_updated=result.response.applied,
            )
        if method == "session/settings/update":
            result = await root.update_settings(
                validate_wire(SessionSettingsUpdateParams, raw_params)
            )
            return DispatchResult(result.response, after_response=result.after_response)
        if method == "session/context/inject":
            result = await root.inject_context(
                validate_wire(ContextInjectParams, raw_params)
            )
            return DispatchResult(result.response, after_response=result.after_response)
        if method == "session/compact":
            result = await root.compact(validate_wire(SessionCompactParams, raw_params))
            return DispatchResult(
                result.response,
                events_flushed=result.events_flushed,
                after_response=result.after_response,
                on_response_abandoned=result.on_response_abandoned,
            )
        return None

    @staticmethod
    async def _dispatch_backend_turn(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "session/turn/enqueue":
            result = await root.enqueue_turn(
                validate_wire(TurnEnqueueParams, raw_params)
            )
        elif method == "session/turn/queue/read":
            result = await root.read_turn_queue(
                validate_wire(TurnQueueReadParams, raw_params)
            )
        elif method == "session/turn/queue/remove":
            result = await root.remove_queued_turn(
                validate_wire(TurnQueueRemoveParams, raw_params)
            )
        elif method == "session/turn/queue/replace":
            result = await root.replace_queued_turn(
                validate_wire(TurnQueueReplaceParams, raw_params)
            )
        elif method in {
            "session/turn/queue/edit/start",
            "session/turn/queue/edit/save",
            "session/turn/queue/edit/cancel",
            "session/turn/queue/edit/abandon",
        }:
            result = await AppServer._dispatch_backend_queued_edit(
                root, method, raw_params
            )
        elif method == "session/turn/queue/steer":
            if not isinstance(root, SessionBackendQueuedTurnSteering):
                raise RequestFailure(
                    ProtocolErrorCode.NOT_IMPLEMENTED,
                    "The selected session backend does not support queued steering",
                )
            result = await root.steer_queued_turn(
                validate_wire(TurnQueueSteerParams, raw_params)
            )
        elif method == "session/turn/queue/resume":
            result = await root.resume_turn_queue(
                validate_wire(TurnQueueResumeParams, raw_params)
            )
        elif method == "turn/start":
            result = await root.start_turn(validate_wire(TurnStartParams, raw_params))
        elif method == "turn/steer":
            result = await root.steer_turn(validate_wire(TurnSteerParams, raw_params))
        elif method == "turn/retry":
            result = await root.retry_turn(validate_wire(TurnRetryParams, raw_params))
        elif method == "turn/interrupt":
            result = await root.interrupt_turn(
                validate_wire(TurnInterruptParams, raw_params)
            )
        else:
            return None
        return DispatchResult(
            result.response,
            after_response=result.after_response,
            on_response_abandoned=result.on_response_abandoned,
            runtime_updated=result.runtime_updated,
        )

    @staticmethod
    async def _dispatch_backend_queued_edit(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> SessionBackendResult[Any]:
        if not isinstance(root, SessionBackendQueuedTurnEditing):
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "The selected session backend does not support queued editing",
            )
        if method == "session/turn/queue/edit/start":
            return await root.start_queued_turn_edit(
                validate_wire(TurnQueueEditStartParams, raw_params)
            )
        if method == "session/turn/queue/edit/save":
            return await root.save_queued_turn_edit(
                validate_wire(TurnQueueEditSaveParams, raw_params)
            )
        if method == "session/turn/queue/edit/abandon":
            return await root.abandon_queued_turn_edit(
                validate_wire(TurnQueueEditAbandonParams, raw_params)
            )
        return await root.cancel_queued_turn_edit(
            validate_wire(TurnQueueEditCancelParams, raw_params)
        )

    async def _dispatch_backend_config(
        self, root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "config/write":
            result = await root.write_config(
                validate_wire(ConfigWriteParams, raw_params)
            )
            runtime_updated = result.response.applied
        elif method == "config/model/write":
            result = await root.write_model_config(
                validate_wire(ModelConfigWriteParams, raw_params)
            )
            runtime_updated = result.response.applied
        elif method == "config/reload":
            result = await root.reload_config(
                validate_wire(ConfigReloadParams, raw_params)
            )
            runtime_updated = True
        else:
            return None
        return DispatchResult(
            result.response,
            after_response=result.after_response,
            runtime_updated=runtime_updated,
        )

    @staticmethod
    async def _dispatch_backend_callback(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method != "callback/result":
            return None
        result = await root.respond_to_callback(
            validate_wire(CallbackResultParams, raw_params)
        )
        return DispatchResult(result.response, after_response=result.after_response)

    async def _open_initial_session(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        async with self._lifecycle_transition():
            root = self._root
            if root is None:
                return await self._open_initial_session_locked(method, raw_params)
        return await self._dispatch_to_root(method, raw_params)

    @asynccontextmanager
    async def _lifecycle_transition(self) -> AsyncIterator[None]:
        task = asyncio.current_task()
        if task is not None and task is self._lifecycle_lock_owner:
            yield
            return
        async with self._lifecycle_lock:
            self._lifecycle_lock_owner = task
            try:
                yield
            finally:
                self._lifecycle_lock_owner = None

    async def _open_initial_session_locked(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        result = await self._dispatch_backend_host_operation(method, raw_params)
        if result is not None:
            return result
        raise RequestFailure(
            ProtocolErrorCode.CONFLICT,
            "Start, resume, or continue a session before using this method",
        )

    def _initialize(self, raw_params: dict[str, Any]) -> InitializeResponse:
        if self._initialization is not InitializationState.UNINITIALIZED:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_REQUEST, "initialize may only be called once"
            )
        params = validate_wire(InitializeParams, raw_params)
        plugins = params.capabilities.agent_plugins
        definitions = params.capabilities.client_tool_definitions
        if (
            plugins or definitions
        ) and "tools/call" not in params.capabilities.client_tools:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, "Client plugins require tools/call"
            )
        if (plugins or definitions) and self._configure_agent_plugins is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED, "Client tools are unavailable"
            )
        if self._configure_agent_plugins is not None:
            try:
                self._configure_agent_plugins(
                    plugins, definitions, _ConnectionClientToolRunner(self._link)
                )
            except ValueError as exc:
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS, str(exc)
                ) from exc
        self._client_info = params.client_info
        self._environment = (
            None
            if params.environment is None
            else SessionEnvironment.from_client(
                params.environment.vars, params.environment.cwd
            )
        )
        self._client_capabilities = params.capabilities
        self._listen_to_session_states()
        self._initialization = InitializationState.INITIALIZE_RECEIVED
        if self._startup_timing is not None:
            self._startup_timing.initialized()
        return InitializeResponse(
            server_info=ServerInfo(name="agere-app-server", version=__version__),
            protocol_version=APP_SERVER_PROTOCOL_VERSION,
            process_id=os.getpid(),
            branding=AtpBranding(
                product_name=PRODUCT_NAME, short_name="agere", website=WEBSITE_URL
            ),
            capabilities=AtpCapabilities(
                optional_services=service_states(),
                session=True,
                turn=True,
                queue=True,
                history=True,
                approvals=True,
                catalogs=True,
                forms=False,
                panels=False,
                commands=True,
                voice=False,
                sharing=True,
            ),
            cli_auth_mechanism=(
                "api_key" if params.client_info.entrypoint == "cli" else None
            ),
            # AGERE-7011: cmd.exe still gets quoted arguments escaped by the spawn.
            shell_command_syntax="posix" if uses_posix_shell() else "cmd",
        )

    @property
    def connection_environment(self) -> SessionEnvironment | None:
        """The environment the client sent at initialize, if any."""
        return self._environment

    def _initialized_client_info(self) -> ClientInfo:
        if self._client_info is None:
            raise RuntimeError("App-server client metadata is unavailable")
        return self._client_info

    def _idle_release_enabled(self) -> bool:
        return (
            self._client_capabilities.idle_session_release
            and self._left_turn_session is None
        )

    def _view(self, raw_params: dict[str, Any]) -> DispatchResult:
        params = validate_wire(SessionViewParams, raw_params)
        root = self._root
        if root is not None and root.session_id == params.session_id:
            self._idle_release.viewing(params.viewing)
        else:
            logger.debug("Ignored the view of %s, not open here", params.session_id)
        return DispatchResult(EmptyResponse())

    def notify_scheduled_loops_changed(
        self, session_id: str, *, defer_until: float | None = None
    ) -> None:
        owner = self._owner_key()
        if owner is not None and self._scheduled_loops is not None:
            self._scheduled_loops.notify_session_changed(
                owner, session_id, defer_until=defer_until
            )

    async def wake_due_scheduled_loop(self) -> LoopWakeResult:
        if self._request_tasks:
            await asyncio.gather(*tuple(self._request_tasks), return_exceptions=True)
        root = self._root
        if root is None:
            return LoopWakeResult(outcome="idle")
        ended_left_turn = (
            isinstance(root, SessionBackendLeftTurnEnd) and root.ended_left_turn
        )
        runs_loop = (
            isinstance(root, SessionBackendScheduledWork) and root.runs_loop_turn
        )
        if (
            isinstance(root, SessionBackendTurnWork)
            and root.has_turn_work
            and not runs_loop
        ):
            return LoopWakeResult(outcome="carried_on_turn")
        fired = (
            await root.fire_due_scheduled_loop()
            if isinstance(root, SessionBackendLoopScheduling)
            else False
        )
        if ended_left_turn:
            return LoopWakeResult(outcome="ended_turn")
        return LoopWakeResult(outcome="fired" if fired else "idle")

    async def _idle_for_release(self) -> bool:
        root = self._root
        if (
            root is None
            or self._closed
            or self._callback_deliveries.requests
            or self._backend_deletes
        ):
            return False
        loop_handoff = (
            await self._loop_handoff.check()
            if isinstance(root, SessionBackendScheduledWork)
            and root.has_scheduled_loops
            else False
        )
        if has_backend_work(root, loop_handoff_available=loop_handoff):
            return False
        if any(not task.done() for task in self._request_tasks):
            return False
        read = await root.read(
            SessionReadParams(
                session_id=root.session_id, history=None, turns=PageRequest(limit=1)
            )
        )
        return root is self._root and is_unused(
            root, read.state, loop_handoff_available=loop_handoff
        )

    async def _release_idle_session(self, reason: ReleaseReason) -> None:
        root = self._root
        if root is None or self._closed:
            return
        await self._send_notification(
            "session/released",
            SessionReleasedParams(
                session_id=root.session_id,
                reason=reason,
                last_request_id=self._last_request_id,
            ),
        )

    def _handle_notification(self, notification: Notification) -> None:
        with self._api_key_policy():
            if (
                notification.method == "initialized"
                and self._initialization is InitializationState.INITIALIZE_RECEIVED
            ):
                self._initialization = InitializationState.INITIALIZED
                self._resume_left_turns()
                if self._on_initialized is not None:
                    self._on_initialized()
                return
        raise JsonRpcProtocolError(
            f"Unknown or unexpected client notification: {notification.method}"
        )

    async def _handle_response(
        self, response: JsonRpcErrorResponse | JsonRpcSuccessResponse
    ) -> None:
        request_id = response.id
        if not isinstance(request_id, int):
            raise JsonRpcProtocolError("Server request responses require integer IDs")
        pending = self._client_requests.pop(request_id, None)
        if pending is not None:
            if not pending.answer.done():
                pending.answer.set_result(response)
            return
        method = self._unanswered_client_requests.pop(request_id, None)
        if method is not None:
            logger.info(
                "%s %s answered after the tool gave up on it: %s",
                method,
                request_id,
                "refused" if isinstance(response, JsonRpcErrorResponse) else "answered",
            )
            return
        callback_route = self._callback_deliveries.requests.pop(request_id, None)
        if callback_route is None:
            raise JsonRpcProtocolError(
                f"Response does not match a pending server request: {request_id}"
            )
        session_id = callback_route.session_id
        callback_id = callback_route.callback_id
        if isinstance(response, JsonRpcErrorResponse):
            if callback_route.answered:
                return
            await self._reject_refused_callback(
                session_id, callback_id, response.error.message
            )
            return
        try:
            accepted = validate_callback_acknowledgement(
                callback_id, validate_wire(CallbackCallResponse, response.result)
            ).accepted
        except ValueError as exc:
            # A malformed acknowledgement refuses the delivery, not the connection.
            logger.warning(
                "Invalid acknowledgement of callback %s: %s", callback_id, exc
            )
            accepted = False
        if not accepted:
            if callback_route.answered:
                return
            await self._reject_refused_callback(
                session_id, callback_id, "Client did not accept callback delivery"
            )

    async def _notify(self, method: str, params: ProtocolModel) -> None:
        root = self._root
        # A session event the Host announces itself takes the next ID of the
        # session's own sequence, on its event stream.
        if (
            isinstance(params, EventNotificationParams)
            and isinstance(root, SessionBackendAnnouncements)
            and root.announce(method, params)
        ):
            return
        if (
            isinstance(
                params,
                ArtifactCreatedParams | ArtifactUpdatedParams | ArtifactDismissedParams,
            )
            and root is not None
            and params.session_id == root.session_id
        ):
            # Off the session's stream (while it attaches), an artifact goes
            # out unnumbered, as the artifact feed sends them: an ID of another
            # sequence would move a client's watermark.
            params = params.model_copy(update={"event_id": 0})
        else:
            params = self._sequence_notification(params)
        if isinstance(root, SessionBackendNotificationSink):
            if await root.publish_notification(method, params):
                return
        await self._route_notification(method, params)

    def _record_replay_event(
        self,
        method: str,
        params: ProtocolModel,
        *,
        child_session: bool = False,
        source_root: SessionBackend | None = None,
        source_root_id: str | None = None,
    ) -> None:
        if (
            self._closed
            or source_root is None
            or not isinstance(params, EventNotificationParams)
        ):
            return
        root = self._root
        if root is None or source_root is not root or source_root_id != root.session_id:
            return
        root_session_id = root.session_id if child_session else params.session_id
        self._event_replay.record(method, params, root_session_id=root_session_id)

    async def _route_notification(
        self,
        method: str,
        params: ProtocolModel,
        *,
        child_session: bool = False,
        source_root: SessionBackend | None = None,
        source_root_id: str | None = None,
    ) -> None:
        if (
            method in self._client_capabilities.disabled_notifications
            and not isinstance(params, EventNotificationParams)
        ):
            return
        if self._attaching:
            if (
                source_root is not None
                and self._replay_attached_root_id == source_root_id
            ):
                self._record_replay_event(
                    method,
                    params,
                    child_session=child_session,
                    source_root=source_root,
                    source_root_id=source_root_id,
                )
            self._pending_notifications.append(
                PendingNotification(
                    method,
                    params,
                    child_session=child_session,
                    source_root=source_root,
                    root_session_id=source_root_id,
                )
            )
            return
        sessionless_notification = (
            self._root is None
            and self._initialization is InitializationState.INITIALIZED
            and isinstance(
                params,
                MCPAuthUrlParams
                | ImportJobUpdatedParams
                | StorageUsageUpdatedParams
                | StorageLeftoversCleanProgressParams,
            )
        )
        if not self._connection_attached and not sessionless_notification:
            return
        self._record_replay_event(
            method,
            params,
            child_session=child_session,
            source_root=source_root,
            source_root_id=source_root_id,
        )
        await self._send_notification(method, params)

    async def _subscribe(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        """The connection's subscriptions to changes of stored sessions, and of
        the config a new session would run.
        """
        if method == "config/subscribe":
            validate_wire(ConfigSubscribeParams, raw_params)
            self._subscribe_config_changes()
            return DispatchResult(EmptyResponse())
        if method == "session/states/subscribe":
            params = validate_wire(SessionStatesSubscribeParams, raw_params)
            if params.enabled:
                self._start_session_states()
            else:
                self._stop_session_states_now()
            return DispatchResult(EmptyResponse())
        if method == "session/stored/subscribe":
            validate_wire(StoredSessionSubscribeParams, raw_params)
            self._subscribe_stored_session_changes()
            return DispatchResult(EmptyResponse())
        host = self._session_backend_host
        if method == "session/lease/subscribe" and isinstance(
            host, SessionBackendHostLeaseWatch
        ):
            sessions = self._open_sessions
            return await self._leases.subscribe(
                host, sessions if self._enforces_ownership() else None, asker=self
            )
        if method == "artifacts/subscribe" and isinstance(
            host, SessionBackendHostArtifacts
        ):
            self._subscribe_artifacts()
            return DispatchResult(EmptyResponse())
        raise method_not_found(method)

    def _stop_storage_updates_now(self) -> None:
        stop = self._stop_storage_updates
        self._stop_storage_updates = None
        if stop is not None:
            stop()
        if self._storage_usage is not None:
            self._storage_usage.cancel_owner_cleans(self)

    async def _dispatch_storage_usage(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        service = self._storage_usage
        if service is None:
            raise method_not_found(method)
        if self._stop_storage_updates is None:
            self._stop_storage_updates = service.listen(self._route_notification)
        if method == "storage/usage/read":
            validate_wire(StorageUsageReadParams, raw_params)
            return DispatchResult(await service.read())
        if method == "storage/usage/refresh":
            params = validate_wire(StorageUsageRefreshParams, raw_params)
            return DispatchResult(await service.refresh(params))
        if method == "storage/sessions/delete":
            delete = validate_wire(StorageSessionsDeleteParams, raw_params)
            return DispatchResult(await self._delete_stored_sessions(delete))
        if method == "storage/leftovers/clean":
            clean = validate_wire(StorageLeftoversCleanParams, raw_params)
            try:
                return DispatchResult(
                    await service.clean_leftovers(
                        clean, owner=self, notify=self._route_notification
                    )
                )
            except DuplicateCleanOperationError as exc:
                raise RequestFailure(ProtocolErrorCode.CONFLICT, str(exc)) from exc
        if method == "storage/leftovers/clean/cancel":
            cancel = validate_wire(StorageLeftoversCleanCancelParams, raw_params)
            return DispatchResult(service.cancel_clean_leftovers(cancel, owner=self))
        raise method_not_found(method)

    async def _delete_stored_sessions(
        self, params: StorageSessionsDeleteParams
    ) -> StorageSessionsDeleteResponse:
        """A plain delete of the named sessions, archived or not, as
        ``session/delete`` does: each through it, one at a time, unless a live
        process holds its lease, read again right before that session's
        delete. Then their worktrees, by the same rule as ``session/delete``
        (``_worktree_deletion``), reported with what the last scan sized.
        """
        service = self._storage_usage
        if service is None:
            raise method_not_found("storage/sessions/delete")
        before = await service.read()
        histories = (
            {}
            if before.snapshot is None
            else {row.session_id: row.history_bytes for row in before.snapshot.sessions}
        )
        removed: list[str] = []
        kept: list[StorageSessionKept] = []
        for session_id in dict.fromkeys(params.session_ids):
            async with self._held_for_delete(session_id):
                kept_as = await self._delete_stored_session(service, session_id)
            if kept_as is None:
                removed.append(session_id)
            else:
                kept.append(StorageSessionKept(id=session_id, reason=kept_as))
        # Past this point the sessions are gone: whatever fails, the answer
        # must still list them, or clients would keep sessions with no files.
        if removed:
            for removed_id in removed:
                self._event_replay.discard_root(removed_id)
                self.notify_scheduled_loops_changed(removed_id)
            await asyncio.to_thread(touch_stale_marker)
        worktrees = await self._remove_deleted_worktrees(removed)
        freed = await service.finish_deletes(removed, worktrees)
        return StorageSessionsDeleteResponse(
            removed=removed,
            kept=kept,
            removed_worktree_ids=freed.removed_worktree_ids,
            kept_worktrees=freed.kept_worktrees,
            freed_bytes=sum(histories.get(item, 0) for item in removed)
            + freed.worktree_bytes,
            freed_bytes_at_least=freed.at_least,
        )

    async def _delete_stored_session(
        self, service: StorageUsageService, session_id: str
    ) -> StorageSessionKeptReason | None:
        """Why the session was kept, or None once deleted."""
        # Per session: one may have been opened while earlier ones went.
        if await asyncio.to_thread(service.open_session_ids, {session_id}):
            return "in_use"
        try:
            await self._delete_held_session(SessionDeleteParams(session_id=session_id))
        # The adapter refuses with SessionBackendError, the host handler
        # with RequestFailure; both carry a protocol code.
        except (RequestFailure, SessionBackendError) as exc:
            reason = _kept_reason(exc.code, exc.data)
            if reason == "error":
                logger.warning(
                    "Failed to delete stored session %s", session_id, exc_info=True
                )
            return reason
        # Broad: one failed delete must not keep the others from running.
        except Exception:
            logger.warning(
                "Failed to delete stored session %s", session_id, exc_info=True
            )
            return "error"
        return None

    def _subscribe_config_changes(self) -> None:
        if self._config_changes is None:
            raise method_not_found("config/subscribe")
        if self._unsubscribe_config is not None:
            return
        self._unsubscribe_config = self._config_changes.subscribe(
            lambda: self._send_notification_soon(
                "config/changed", ConfigChangedParams()
            )
        )

    def _listen_to_session_states(self) -> None:
        if not self._client_capabilities.session_states:
            return
        self._start_session_states()

    def _start_session_states(self) -> None:
        watch = self._session_states
        owner = self._activity_owner()
        if watch is None or owner is None or self._stop_session_states is not None:
            return
        self._stop_session_states = watch.listen(
            owner,
            lambda session_id: self._send_notification_soon(
                SESSION_STATES_CHANGED_METHOD,
                SessionStatesChangedParams(session_id=session_id),
            ),
        )

    def _stop_session_states_now(self) -> None:
        stop = self._stop_session_states
        self._stop_session_states = None
        if stop is not None:
            stop()

    def _subscribe_stored_session_changes(self) -> None:
        if self._open_sessions is None:
            raise method_not_found("session/stored/subscribe")
        if self._unsubscribe_stored is not None:
            return
        self._unsubscribe_stored = self._open_sessions.stored_changes.subscribe(
            lambda session_id, earlier_ids: self._send_notification_soon(
                "session/stored/updated",
                StoredSessionUpdatedParams(
                    session_id=session_id, earlier_session_ids=list(earlier_ids)
                ),
            )
        )

    def _stop_process_subscriptions(self) -> None:
        unsubscribe = self._unsubscribe_config
        self._unsubscribe_config = None
        if unsubscribe is not None:
            unsubscribe()
        unsubscribe = self._unsubscribe_stored
        self._unsubscribe_stored = None
        if unsubscribe is not None:
            unsubscribe()

    def _stop_artifact_subscription(self) -> None:
        unsubscribe = self._unsubscribe_artifacts
        self._unsubscribe_artifacts = None
        if unsubscribe is not None:
            unsubscribe()

    def _account_left_turns(self) -> LeftTurns | None:
        """Only a client's left turns are listed and resumed: none without
        ``initialize``.
        """
        return None if self._owner_key() is None else self._left_turns

    def _send_notification_soon(self, method: str, params: ProtocolModel) -> None:
        task = asyncio.create_task(self._send_notification(method, params))
        self._request_tasks.add(task)
        task.add_done_callback(self._request_tasks.discard)

    async def _send_notification(self, method: str, params: ProtocolModel) -> None:
        transport = self._transport
        if transport is None:
            return
        try:
            await transport.send({
                "jsonrpc": "2.0",
                "method": method,
                "params": params.model_dump(mode="json", by_alias=True),
            })
        except Exception:
            self._disconnect_current_client()

    async def _deliver_callback(self, callback: PublicCallbackEntry) -> None:
        transport = self._transport
        if transport is None or not self._connection_attached or self._attaching:
            return
        deliveries = self._callback_deliveries
        if callback.callback_id in deliveries.sent_since_attach:
            # The re-send after an attach and live delivery overlap, in either
            # order: the client already has it.
            return
        deliveries.sent_since_attach.add(callback.callback_id)
        if callback.detail.kind not in self._client_capabilities.callback_kinds:
            # The attach's check refuses such a client, unless it could not read
            # the callbacks or this one opened since: the client cannot answer
            # it, so it is rejected, as a refused delivery is.
            await self._reject_undeliverable_callback(callback)
            return
        request_id = self._next_request_id
        self._next_request_id += 1
        deliveries.requests[request_id] = CallbackDelivery(
            session_id=callback.session_id, callback_id=callback.callback_id
        )
        params = CallbackCallParams(callback=callback)
        try:
            await transport.send({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "callback/call",
                "params": params.model_dump(mode="json", by_alias=True),
            })
        except Exception:
            self._callback_deliveries.requests.pop(request_id, None)
            self._disconnect_current_client()

    async def _publish_callback(self, callback: PublicCallbackEntry) -> None:
        root = self._root
        if isinstance(root, SessionBackendCallbackSink):
            if await root.publish_callback(callback):
                return
        await self._deliver_callback(callback)

    def _mark_callback_answered(self, callback_id: str) -> None:
        for delivery in self._callback_deliveries.requests.values():
            if delivery.callback_id == callback_id:
                delivery.answered = True

    async def _activate_lifecycle_backend(
        self, method: str, backend: SessionBackend, history_limit: int
    ) -> SessionReadResponse:
        return await self._activate_backend(
            backend,
            history_limit,
            announce_running_turn=method in _RUNNING_TURN_ANNOUNCEMENT_METHODS,
        )

    async def _announce_running_turn(self) -> None:
        root = self._root
        if not isinstance(root, SessionBackendRunningTurnAnnouncement):
            return
        await root.announce_running_turn()
        await self._flush_backend_events(root)

    async def _wait_for_running_turn_announcement(self) -> None:
        """Let a reopened turn's `turn/started` reach the client before its callbacks.

        A client reads a `callback/call` against the turn it knows is running.
        """
        root = self._root
        if not isinstance(root, SessionBackendHeldEvents):
            return
        try:
            await asyncio.wait_for(
                root.wait_for_held_events(),
                timeout=_RUNNING_TURN_ANNOUNCEMENT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "The resumed turn was not announced in time; sending its open "
                "callbacks anyway",
                extra={"session_id": root.session_id},
            )

    def _resend_open_callbacks_after_resync(self) -> None:
        """The client missed notifications while it was not reading. On
        ``connection/resync`` it reads its session again; its open callbacks
        are sent again, as when a client reattaches.
        """
        if self._closed or self._root is None or not self._connection_attached:
            return
        self._callback_deliveries.sent_since_attach.clear()

        async def resend() -> None:
            try:
                await self._redeliver_open_callbacks("connection/resync")
            except Exception:
                logger.warning("Could not send the open callbacks again", exc_info=True)

        task = asyncio.create_task(resend())
        self._request_tasks.add(task)
        task.add_done_callback(self._request_tasks.discard)

    async def _redeliver_open_callbacks(self, attach_method: str) -> None:
        callbacks = await self._read_open_callbacks(attach_method)
        # _deliver_callback skips one already sent live while the read was in
        # flight, and rejects one the client cannot answer.
        for callback in callbacks or []:
            await self._deliver_callback(callback)

    async def _reject_undeliverable_callback(
        self, callback: PublicCallbackEntry
    ) -> None:
        kind = callback.detail.kind
        logger.warning(
            "Rejecting callback %s: the client does not support %s",
            callback.callback_id,
            kind,
        )
        await self._reject_refused_callback(
            callback.session_id,
            callback.callback_id,
            f"The client does not support {kind} callbacks",
        )

    async def _reject_refused_callback(
        self, session_id: str, callback_id: str, message: str
    ) -> None:
        """Reject a callback the client cannot or will not answer.

        It may have closed meanwhile (answered, interrupted, its Turn ended):
        the client stays attached either way.
        """
        try:
            await self._reject_callback(session_id, callback_id, message)
        except Exception:
            logger.warning("Could not reject callback %s", callback_id, exc_info=True)

    async def _validate_open_callback_capabilities(
        self, attach_method: str, root: SessionBackend | None = None
    ) -> None:
        callbacks = (
            await self._read_open_callbacks(attach_method)
            if root is None
            else await self._read_callbacks_of(root, attach_method)
        )
        if callbacks is None:
            return
        required = {callback.detail.kind for callback in callbacks}
        missing = sorted(required - set(self._client_capabilities.callback_kinds))
        if not missing:
            return
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Client does not support open callback kinds: {', '.join(missing)}",
            data=cast(JsonValue, {"missingCallbackKinds": missing}),
        )

    async def _read_open_callbacks(
        self, attach_method: str
    ) -> list[PublicCallbackEntry] | None:
        """The open callbacks an attach checks and sends, or None if unreadable.

        A failed read must not lock the client out of its Session: it still
        attaches and can answer, and callbacks that open later reach it live.
        """
        return await self._read_callbacks_of(self._root, attach_method)

    async def _read_callbacks_of(
        self, root: SessionBackend | None, attach_method: str
    ) -> list[PublicCallbackEntry] | None:
        if not isinstance(root, SessionBackendOpenCallbacks):
            return None
        try:
            callbacks = await root.read_open_callbacks()
        except Exception as exc:
            logger.warning("Could not read the open callbacks", exc_info=exc)
            self._report_dispatch_error(
                attach_method, exc, boundary="app_server_open_callbacks"
            )
            return None
        return [
            callback
            for callback in callbacks
            if isinstance(callback.state, OpenCallbackState)
        ]

    def client_info(self) -> ClientInfo:
        return self._initialized_client_info()

    def client_capabilities(self) -> ClientCapabilities:
        return self._client_capabilities

    def client_owner(self) -> JsonValue:
        return None

    def principal_scope(self) -> str:
        return ""

    def left_turns_pending(self) -> Literal["listing"] | frozenset[str] | None:
        owner = self._owner_key()
        if owner is None or self._left_turns is None:
            return None
        return self._left_turns.pending_for_owner(owner)

    def current_session_id(self) -> str:
        return self._require_root().session_id

    async def _dispatch_local_mcp(
        self, method: str, raw_params: dict[str, Any]
    ) -> ProtocolModel:
        if self._local_mcp_tools is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "Local MCP tools are not served by this app server",
            )
        return await self._local_mcp_tools.dispatch(method, raw_params)

    def _credential_stored(self, result: SetupStoreCredentialResponse) -> None:
        if result.outcome != "env_var_error":
            self._announce_credential_change()

    def _announce_credential_change(self) -> None:
        """A sign-in or sign-out on this connection changed the stored
        credential every connection of the process resolves: each one that
        follows the config (``config/subscribe``) re-reads it.
        """
        if self._config_changes is not None:
            self._config_changes.publish()

    async def _dispatch_setup_logout(
        self, raw_params: dict[str, Any]
    ) -> DispatchResult:
        client_info = self._initialized_client_info()
        result = await self._host_handler.logout(raw_params, client_info=client_info)
        self._announce_credential_change()
        return result

    def task_finished(self, task: asyncio.Task[None]) -> None:
        self._request_finished(task)

    async def notify(self, method: str, params: ProtocolModel) -> None:
        await self._notify(method, params)

    async def publish_callback(self, callback: PublicCallbackEntry) -> None:
        await self._publish_callback(callback)

    async def spawn_session(self, params: SessionSpawnParams) -> SessionSpawnResponse:
        if not self._client_capabilities.session_spawn:
            raise SessionSpawnError("The attached client cannot start sessions")
        host = self._session_spawn_host()
        if host is None:
            raise SessionSpawnError(
                "Agere Desktop is not connected to this session right now, so it "
                "cannot start sessions. Do the task here, or tell the user to "
                "open this session and try again."
            )
        try:
            return await host._request_client(
                SESSION_SPAWN_METHOD,
                params,
                SessionSpawnResponse,
                sessionless=host is not self,
            )
        except _ClientUnreachable as exc:
            raise SessionSpawnError(
                f"Could not reach the client to start the session: {exc}"
            ) from exc
        except _ClientRequestLost as exc:
            raise SessionSpawnError(
                f"{exc} before confirming the session, so it may or may not have "
                "started. Do not start it again before the user has checked their "
                "sessions."
            ) from exc
        except _ClientRequestFailed as exc:
            raise SessionSpawnError(str(exc)) from exc

    def _session_spawn_host(self) -> AppServer | None:
        if self._serves_a_client() and self._connection_attached:
            return self
        owner = self._owner_key()
        sessions = self._open_sessions
        if owner is None or sessions is None:
            return None
        for channel in sessions.channels():
            if isinstance(channel, AppServer) and channel._spawns_sessions_for(owner):
                return channel
        logger.info("No client of this session's owner can start sessions here")
        return None

    def _spawns_sessions_for(self, owner: Owner) -> bool:
        return (
            not self._closed
            and self._serves_a_client()
            and self._initialization is InitializationState.INITIALIZED
            and self._client_capabilities.session_spawn_any_parent
            and self._owner_key() == owner
        )

    def _serves_a_client(self) -> bool:
        return self._transport is not None and self._left_turn_session is None

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        return await self._served_peers().list(params)

    async def read_peer_session(
        self, params: SessionPeerReadParams
    ) -> SessionPeerReadResponse:
        return await self._served_peers().read(params)

    async def send_to_peer_session(
        self, params: SessionPeerSendParams
    ) -> SessionPeerSendResponse:
        hosts = self._runtime.session_hosts
        if (host := hosts.of(params.target_session_id)) is not None:
            return await host.deliver(
                params
                if isinstance(params, HostedSendParams)
                else HostedSendParams.of(params),
                instance=None,
            )
        return await self._served_peers().send(params)

    async def tell_peer_session_waiting(self, params: SessionPeerWaitingParams) -> None:
        host = self._runtime.session_hosts.of(params.target_session_id)
        if host is not None:
            await host.deliver_waiting(params, instance=None)
            return
        await self.send_to_peer_session(
            SessionPeerSendParams(
                target_session_id=params.target_session_id,
                text=waiting_text(params.waiting),
                idempotency_key=params.idempotency_key,
                sender=params.sender,
                hops=params.hops,
                # A message outside the turn it is owed: it owes nothing back.
                report=True,
            )
        )

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        return await self._served_peers().archive(params)

    async def restore_peer_sessions(
        self, params: SessionPeerRestoreParams
    ) -> SessionPeerRestoreResponse:
        return await self._served_peers().restore(params)

    async def rename_peer_session(
        self, params: SessionPeerRenameParams
    ) -> SessionPeerRenameResponse:
        return await self._served_peers().rename(params)

    async def mark_peer_sessions_seen(
        self, params: SessionPeerMarkSeenParams
    ) -> SessionPeerMarkSeenResponse:
        return await self._served_peers().mark_seen(params)

    async def pin_peer_sessions(
        self, params: SessionPeerPinParams
    ) -> SessionPeerPinResponse:
        return await self._served_peers().pin(params)

    def _served_peers(self) -> ServedSessionPeers:
        root = self._root
        if root is None:
            raise SessionPeerError("No session asks for other sessions here.")
        host = self._session_backend_host
        return ServedSessionPeers(
            ChannelPeerRouting(
                caller_session_id=root.session_id,
                owner=None,
                list_sessions=host.list,
                held_by_caller=self.answer_held,
                stored_request=self._answer_stored,
                storage_root=host.storage_root
                if isinstance(host, SessionBackendHostStorageRoot)
                else None,
                open_sessions=self._open_sessions,
                open_request=self._own_channel_request(),
                process_peers=self._turns_in_flight_peers,
                caller_owner=self._activity_owner(),
            )
        )

    async def _answer_stored(
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """As a channel with no session answers it, from the store."""
        with store_read_caller(method):
            dispatched = await self._dispatch_backend_host_operation(
                method, params, route_held=False, publish_started_archives=False
            )
        if dispatched is None:
            raise method_not_found(method)
        if dispatched.after_response is not None:
            dispatched.after_response()
        return dispatched.response.model_dump(mode="json", by_alias=True)

    async def route_held_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        host = self._session_backend_host

        async def lease_holder(target: str) -> tuple[bool, int | None]:
            if not isinstance(host, SessionBackendHostStorageRoot):
                return False, None
            return await held_lease_holder(await host.storage_root(), target)

        try:
            return await answer_held_session(
                session_id,
                method,
                params,
                open_sessions=self._open_sessions,
                process_peers=self._turns_in_flight_peers,
                lease_holder=lease_holder,
                owner=self._activity_owner(),
            )
        except PeerHeldElsewhere as exc:
            raise _session_busy(session_id, exc.process_id) from exc
        except PeerAnswerLost as exc:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR,
                f"The app server holding session {session_id} did not answer",
                {"details": {"session_id": session_id, "process_id": exc.process_id}},
            ) from exc

    def _own_channel_request(
        self,
    ) -> Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None:
        """Opens a session on a channel of the process's own, initialized as
        this connection was, so the session runs as its client would run it.
        """
        request = self._request_on_own_channel
        client_info = self._client_info
        if request is None or client_info is None:
            return None
        initialize = InitializeParams(
            client_info=client_info,
            capabilities=self._client_capabilities.model_copy(
                update={"resume_left_turns": False, "session_spawn_any_parent": False}
            ),
        )

        async def open_request(
            session_id: str, method: str, params: dict[str, Any]
        ) -> dict[str, Any]:
            return await request(initialize, session_id, method, params)

        return open_request

    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: Owner | None = None,
    ) -> dict[str, Any] | None:
        """``method`` about the session this channel holds, answered as its
        client asking it would be, though no client may be attached; None when
        it holds another session or none.
        """
        root = self._root
        if self._closing_root or root is None or root.session_id != session_id:
            return None
        if owner is not None and self._activity_owner() != owner:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "The session runs for another account than this connection's",
            )
        self._held_requests += 1
        self._held_requests_drained.clear()
        try:
            with store_read_caller(method):
                dispatched = await self._dispatch_to_root(
                    method, params, from_held=True
                )
            if dispatched.after_response is not None:
                dispatched.after_response()
            if dispatched.runtime_updated and isinstance(
                self._root, SessionBackendRuntimeView
            ):
                await self._notify(
                    "runtime/updated", self._root.runtime_updated_params()
                )
            return dispatched.response.model_dump(mode="json", by_alias=True)
        except SessionBackendError as exc:
            if exc.after_response is not None:
                exc.after_response()
            raise
        except RuntimeError:
            # Closed under the request: no longer held here.
            if self._root is root:
                raise
            return None
        finally:
            self._held_requests -= 1
            if self._held_requests == 0:
                self._held_requests_drained.set()

    async def _request_client[ResponseT: ProtocolModel](
        self,
        method: str,
        params: ProtocolModel,
        response_type: type[ResponseT],
        *,
        sessionless: bool = False,
    ) -> ResponseT:
        """A refusal or a malformed answer fails this request, not the
        connection. A ``sessionless`` request only needs an initialized
        client, not an attached session.
        """
        transport = self._transport
        if transport is None or not (
            self._connection_attached
            or (sessionless and self._initialization is InitializationState.INITIALIZED)
        ):
            raise _ClientRequestFailed("No client is attached")
        request_id = self._next_request_id
        self._next_request_id += 1
        pending = _ClientRequest(
            method=method, answer=asyncio.get_running_loop().create_future()
        )
        self._client_requests[request_id] = pending
        try:
            try:
                await transport.send({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    # An option left out is absent rather than null.
                    "params": params.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                })
            except Exception as exc:
                raise _ClientUnreachable(str(exc)) from exc
            response = await pending.answer
        finally:
            self._client_requests.pop(request_id, None)
            if pending.answer.cancelled() or not pending.answer.done():
                self._unanswered_client_requests[request_id] = method
        if isinstance(response, JsonRpcErrorResponse):
            raise _ClientRequestFailed(
                response.error.message, response.error.code, data=response.error.data
            )
        try:
            return validate_wire(response_type, response.result)
        except ValidationError as exc:
            raise _ClientRequestFailed(
                f"The client answered {method} invalidly: {exc}"
            ) from exc

    def holding_owner(self) -> Owner | None:
        return None if self._closed else self._activity_owner()

    def held_root(self) -> SessionBackend | None:
        return self._root

    def _set_root(self, backend: SessionBackend | None) -> None:
        """Attach ``backend``, or none: the sessions it takes or lets go of
        relabel the shared server's lease watches.
        """
        previous = self._root
        self._root = backend
        sessions = self._open_sessions
        if sessions is None or previous is backend:
            return
        for gone_or_new in (previous, backend):
            if gone_or_new is not None:
                sessions.note_hold_changed(gone_or_new.session_id)

    def holds_session(self, session_id: str) -> bool:
        root = self._root
        return not self._closed and root is not None and root.session_id == session_id

    async def holder_label(self) -> HolderLabel | None:
        """Who this channel's client is, for a connection the shared server
        refuses a write; None for the process's own channel, which no client
        holds.
        """
        if self._left_turn_session is not None:
            return None
        if self._holder_label is None:
            self._holder_label = await describe_client(self._client_pid)
        return self._holder_label

    def _enforces_ownership(self) -> bool:
        return (
            self._open_sessions is not None and self._open_sessions.enforces_ownership
        )

    async def _ownership_refusal(
        self, method: str, raw_params: dict[str, Any]
    ) -> RequestFailure | None:
        """On the shared server, a write to a session another channel holds,
        or that the process runs with no holder (``_session_ownership``).
        """
        sessions = self._open_sessions
        session_id = named_session(raw_params)
        if (
            sessions is None
            or session_id is None
            or not sessions.enforces_ownership
            or method not in SERVER_METHODS
            or not is_write(method, raw_params)
        ):
            return None
        return await sessions.ownership_refusal(session_id, asker=self)

    async def _fork_source_settled(self, raw_params: dict[str, Any]) -> None:
        """Under ownership, a fork's source checked again once another
        channel's open of it under way is done, before the store is read: it
        may hold the source by then, as a write's waits find it.
        """
        sessions = self._open_sessions
        source = named_session(raw_params)
        if sessions is None or source is None or not sessions.enforces_ownership:
            return
        await sessions.wait_settled(source)
        refusal = await self._ownership_refusal("session/fork", raw_params)
        if refusal is not None:
            raise refusal

    def _owner_scope_view(self) -> ProcessView:
        """The sessions an owner-wide write may reach from this connection:
        on the shared server, only the one it holds, since every terminal
        of one entrypoint shares one owner.
        """
        if not self._enforces_ownership():
            return self._process_view()
        return ProcessView(
            channels=(self,),
            parked={},
            sessions=None,
            stored_titles=self._stored_titles,
        )

    def _process_view(self) -> ProcessView:
        sessions = self._open_sessions
        if sessions is None:
            # Not multiplexed: this channel is all the process serves.
            return ProcessView(
                channels=(self,),
                parked={},
                sessions=None,
                stored_titles=self._stored_titles,
            )
        return process_view(sessions, self._stored_titles)

    async def _stored_titles(self, session_ids: list[str]) -> dict[str, str | None]:
        titles: dict[str, str | None] = {}
        for start in range(0, len(session_ids), _STORED_TITLES_PAGE):
            batch = session_ids[start : start + _STORED_TITLES_PAGE]
            page = await self._session_backend_host.list(
                SessionListParams(
                    session_ids=batch, include_archived=True, limit=len(batch)
                )
            )
            titles |= {
                item.id: item.title or item.preview or None for item in page.items
            }
        return titles

    async def _dispatch_turns_in_flight(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        owner = self._activity_owner()
        left_turns = self._account_left_turns()
        if method == "session/turnsInFlight/read":
            validate_wire(TurnsInFlightReadParams, raw_params)
            if owner is None:
                return DispatchResult(TurnsInFlightReadResponse(status="no_account"))
            view = self._process_view()
            here, (there, unanswered) = await asyncio.gather(
                read_process(owner, view, left_turns), self._read_elsewhere(owner)
            )
            read = await merged_read(here, there, view)
            return DispatchResult(
                TurnsInFlightReadResponse(
                    status=self._turns_in_flight_status(read.status),
                    sessions=read.sessions,
                    unanswered=unanswered,
                )
            )
        validate_wire(TurnsInFlightInterruptParams, raw_params)
        if owner is None:
            return DispatchResult(TurnsInFlightInterruptResponse(status="no_account"))
        shared = self._enforces_ownership()
        if shared:
            # Left turns run with no holder, and another process's sessions
            # are held there: this connection writes to neither.
            left_turns = None
        if shared:
            stopped_here, left_here, (stopped_there, unanswered) = await asyncio.gather(
                interrupt_process(owner, self._owner_scope_view(), left_turns),
                self._left_to_other_holders(owner),
                self._left_running_elsewhere(owner),
            )
            stopped = merged_stop(stopped_here, [left_here, *stopped_there])
        else:
            stopped_here, (stopped_there, unanswered) = await asyncio.gather(
                interrupt_process(owner, self._owner_scope_view(), left_turns),
                self._interrupt_elsewhere(owner),
            )
            stopped = merged_stop(stopped_here, stopped_there)
        return DispatchResult(
            TurnsInFlightInterruptResponse(
                status=self._turns_in_flight_status(stopped.status),
                sessions=stopped.sessions,
                unanswered=unanswered,
            )
        )

    def _owned_roots(self) -> dict[str, SessionBackend]:
        owner = self._activity_owner()
        if owner is None:
            return {}
        return held_roots(owner, self._owner_scope_view())

    async def _read_pending_callbacks(self) -> PendingCallbacksReadResponse:
        """The owner's listed callbacks in this process and its peers; on the
        shared server, only those of the session this connection holds.
        """
        owner = self._activity_owner()
        if owner is None:
            return PendingCallbacksReadResponse()
        peers = None if self._enforces_ownership() else self._turns_in_flight_peers
        here, (there, unanswered) = await asyncio.gather(
            read_pending_callbacks(self._owned_roots(), self._runtime.session_hosts),
            peers.read_pending_callbacks(owner, self._owner_key() is not None)
            if peers is not None
            else _no_peer_answers(),
        )
        return PendingCallbacksReadResponse(
            entries=oldest_first(
                entry for read in (here, *there) for entry in read.entries
            ),
            unanswered=unanswered,
        )

    async def _answer_pending_callback(
        self, params: PendingCallbackAnswerParams
    ) -> PendingCallbackAnswerResponse:
        """Answered here when this process holds the session, else by the
        multiplexed process that does; on the shared server, only here: a
        session another process has open is held there.
        """
        here = await answer_pending_callback(
            self._owned_roots(), self._runtime.session_hosts, params
        )
        owner = self._activity_owner()
        peers = None if self._enforces_ownership() else self._turns_in_flight_peers
        if here.reason != "session_not_here" or owner is None or peers is None:
            return here
        there, unanswered = await peers.answer_pending_callback(
            owner, self._owner_key() is not None, params
        )
        return merged_answer(here, there, unanswered)

    async def _read_elsewhere(
        self, owner: Owner
    ) -> tuple[list[TurnsInFlightReadResponse], list[UnansweredProcess]]:
        """What the owner's turns in the other multiplexed processes are."""
        peers = self._turns_in_flight_peers
        if peers is None:
            return [], []
        return await peers.read(owner, self._owner_key() is not None)

    async def _left_to_other_holders(
        self, owner: Owner
    ) -> TurnsInFlightInterruptResponse:
        """On the shared server, the turns this process runs in sessions this
        connection does not hold (another connection's, or one no connection
        holds): ``session/turnsInFlight/read`` lists them, and an interrupt
        from here leaves each to its holder, answered ``running_elsewhere``.
        """
        read = await read_process(owner, self._process_view(), None)
        return TurnsInFlightInterruptResponse(
            status=read.status,
            sessions=[
                StoppedTurnInFlightEntry(
                    session_id=entry.session_id,
                    holder=entry.holder,
                    outcome="running_elsewhere",
                )
                for entry in read.sessions
                if not self.holds_session(entry.session_id)
            ],
        )

    async def _left_running_elsewhere(
        self, owner: Owner
    ) -> tuple[list[TurnsInFlightInterruptResponse], list[UnansweredProcess]]:
        """On the shared server, the other processes' turns, read and left to
        them: each is answered ``running_elsewhere``.
        """
        read, unanswered = await self._read_elsewhere(owner)
        return [
            TurnsInFlightInterruptResponse(
                status=answer.status,
                sessions=[
                    StoppedTurnInFlightEntry(
                        session_id=entry.session_id,
                        holder=entry.holder,
                        outcome="running_elsewhere",
                    )
                    for entry in answer.sessions
                ],
            )
            for answer in read
        ], unanswered

    async def _interrupt_elsewhere(
        self, owner: Owner
    ) -> tuple[list[TurnsInFlightInterruptResponse], list[UnansweredProcess]]:
        peers = self._turns_in_flight_peers
        if peers is None:
            return [], []
        return await peers.interrupt(owner, self._owner_key() is not None)

    def _turns_in_flight_status(self, status: LeftTurnsStatus) -> LeftTurnsStatus:
        if self._owner_key() is None:
            return "no_account"
        return status

    def _owner_key(self) -> Owner | None:
        """The owner of this client's sessions and left turns: its entrypoint
        alone, as no account is signed in. None before ``initialize``.
        """
        if self._client_info is None:
            return None
        return (self._client_info.entrypoint, "", "", "")

    def _activity_owner(self) -> Owner | None:
        """Who the sessions of this channel run for."""
        return self._owner_key()

    def _left_turn_owner(
        self,
    ) -> tuple[Owner, ResumeOne, OpenSessions, InitializeParams] | None:
        """This connection's owner, and how to resume one of its sessions on a
        channel of its own, initialized as this connection was so that a
        client of the same owner opening the session later attaches to it.
        """
        owner = self._owner_key()
        if (
            owner is None
            or self._left_turns is None
            or self._open_left_turn_channel is None
            or self._open_sessions is None
            or self._client_info is None
        ):
            return None
        params = InitializeParams(
            client_info=self._client_info,
            capabilities=self._client_capabilities.model_copy(
                update={
                    "resume_left_turns": False,
                    "session_states": False,
                    "session_spawn_any_parent": False,
                }
            ),
        )
        open_channel = self._open_left_turn_channel

        async def resume(session_id: str, left_turn: LeftTurnAction) -> None:
            await open_channel(params, session_id, left_turn)

        return owner, resume, self._open_sessions, params

    def _resume_left_turns(self) -> None:
        found = self._left_turn_owner()
        if (
            found is None
            or self._left_turns is None
            or not self._client_capabilities.resume_left_turns
        ):
            return
        owner, resume, sessions, params = found
        list_on_own_channel = self._list_on_own_channel
        if list_on_own_channel is None:
            return

        # On a channel of the process's own, as its resumes: this connection
        # may have closed by the time the owner's claim lets it list.
        async def list_left() -> list[str]:
            return await list_on_own_channel(params, "turns")

        host = self._session_backend_host
        # Only a store shared with other processes needs a claim among them.
        claim = (
            LeftTurnsClaim(owner, host.storage_root)
            if isinstance(host, SessionBackendHostStorageRoot)
            else None
        )
        # No account and no platform sign-in: nothing to lend, so the lender is
        # always durable and a resume never waits for one.
        self._left_turns.resume_once(
            owner,
            list_left,
            resume,
            sessions,
            lender=SignsInItself(),
            claim=claim,
            ready=self._first_listing_answered,
        )

    async def _dispatch_left_turns(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        owner = self._owner_key()
        unserved: LeftTurnsStatus = "no_account" if owner is None else "not_resuming"
        if method == "session/leftTurns/read":
            validate_wire(LeftTurnsReadParams, raw_params)
            if owner is None or self._left_turns is None:
                return DispatchResult(LeftTurnsReadResponse(status=unserved))
            read = await self._left_turns.read(owner)
            return DispatchResult(
                LeftTurnsReadResponse(
                    status=read.status,
                    turns=[
                        LeftTurnEntry(session_id=turn.session_id, state=turn.state)
                        for turn in read.turns
                    ],
                )
            )
        validate_wire(LeftTurnsInterruptParams, raw_params)
        if owner is None or self._left_turns is None:
            return DispatchResult(LeftTurnsInterruptResponse(status=unserved))
        if self._enforces_ownership():
            # Its own left turns run with no holder, so no connection writes
            # to them; another process's are left to it, and so are the turns
            # of another connection of this server.
            activity_owner = self._activity_owner()
            read, here = await asyncio.gather(
                self._left_turns.read(owner),
                self._left_to_other_holders(activity_owner)
                if activity_owner is not None
                else _no_turns_left(),
            )
            left = [
                turn.session_id
                for turn in read.turns
                if turn.state == "running_elsewhere"
            ]
            left += [
                entry.session_id
                for entry in here.sessions
                if entry.session_id not in left
            ]
            return DispatchResult(
                LeftTurnsInterruptResponse(
                    status=read.status,
                    turns=[
                        StoppedLeftTurnEntry(
                            session_id=session_id, outcome="running_elsewhere"
                        )
                        for session_id in left
                    ],
                )
            )
        stopped = await self._left_turns.interrupt(owner)
        return DispatchResult(
            LeftTurnsInterruptResponse(
                status=stopped.status,
                turns=[
                    StoppedLeftTurnEntry(
                        session_id=turn.session_id, outcome=turn.outcome
                    )
                    for turn in stopped.turns
                ],
            )
        )

    def _abandon_client_requests(self, reason: str) -> None:
        for pending in self._client_requests.values():
            if not pending.answer.done():
                pending.answer.set_exception(_ClientRequestLost(reason))
        self._client_requests.clear()
        self._unanswered_client_requests.clear()

    def _sequence_notification(self, params: ProtocolModel) -> ProtocolModel:
        if not isinstance(params, EventNotificationParams):
            return params
        session_id = _notification_session_id(params)
        event_id = self._event_watermark(session_id) + 1
        self._event_watermarks[session_id] = event_id
        update: dict[str, Any] = {"event_id": event_id}
        if isinstance(params, SessionSnapshotParams | SessionHandoffParams):
            update["state"] = params.state.model_copy(update={"event_id": event_id})
        return params.model_copy(update=update)

    async def _reject_callback(
        self, session_id: str, callback_id: str, message: str
    ) -> None:
        error = CallbackResultError(message=message)
        root = self._root
        if isinstance(root, SessionBackendOpenCallbacks):
            await root.reject_callback_delivery(session_id, callback_id, error)
            return
        raise RuntimeError("The selected backend cannot reject callback delivery")

    async def _send_error(self, request_id: Any, error: ProtocolError) -> None:
        await self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": error.model_dump(mode="json", by_alias=True),
        })

    async def _send(self, message: dict[str, Any]) -> None:
        transport = self._transport
        if transport is None:
            raise RuntimeError("No app-server client is attached")
        await transport.send(message)

    def _disconnect_current_client(self) -> None:
        task = self._serve_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _event_watermark(self, session_id: str) -> int:
        return self._event_watermarks.get(session_id, 0)


def _stored_loops_of(storage_root: Callable[[], Awaitable[Path]]) -> LoopsOf:
    async def loops_of(session_id: str) -> dict[str, float]:
        # Only a store that is gone has no loops; an unreadable one raises.
        path = stored_loops_path(await storage_root(), session_id)
        loops = await asyncio.to_thread(load_stored_loops, path)
        return {loop.id: loop.next_fire_at for loop in loops or ()}

    return loops_of


async def _no_turns_left() -> TurnsInFlightInterruptResponse:
    return TurnsInFlightInterruptResponse(status="not_resuming")


async def _no_peer_answers() -> tuple[
    list[PendingCallbacksReadResponse], list[UnansweredProcess]
]:
    return [], []


async def _resolved(value: bool) -> bool:
    return value


# Conflicts the harness raises because the session is running or held.
_BUSY_HARNESS_CODES = frozenset({"session_busy"})

_ROUTED_SESSION_MUTATION_METHODS = frozenset({
    "session/rename",
    "session/relocate",
    "session/move",
    "session/pin",
    "session/archive",
    "session/markAsSeen",
    "session/markAsUnseen",
})


def _session_busy(session_id: str, process_id: int | None) -> RequestFailure:
    details: dict[str, Any] = {"session_id": session_id}
    if process_id is not None:
        details["process_id"] = process_id
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        f"Session is already open: {session_id}",
        {
            "refusal": PEER_REFUSAL_BUSY,
            "harnessCode": "session_busy",
            "details": details,
        },
    )


def _is_session_busy_error(exc: SessionBackendError | RequestFailure) -> bool:
    return (
        exc.code is ProtocolErrorCode.CONFLICT
        and isinstance(exc.data, dict)
        and exc.data.get("harnessCode") in _BUSY_HARNESS_CODES
    )


def _kept_reason(code: ProtocolErrorCode, data: object) -> StorageSessionKeptReason:
    """Why ``storage/sessions/delete`` kept a session its delete refused:
    ``in_use`` only when the session is busy or a host holds it; any other
    conflict, such as a child needing its parent, is ``error``.
    """
    if code is ProtocolErrorCode.NOT_FOUND:
        return "not_found"
    if code is not ProtocolErrorCode.CONFLICT:
        return "error"
    harness_code = data.get("harnessCode") if isinstance(data, dict) else None
    if harness_code is None or harness_code in _BUSY_HARNESS_CODES:
        return "in_use"
    return "error"


def _is_unexpected(exc: SessionBackendError) -> bool:
    """Only internal errors are bugs; other codes are refusals the client explains."""
    return exc.code is ProtocolErrorCode.INTERNAL_ERROR and not exc.expected


def _in_order(*callbacks: Callable[[], None] | None) -> Callable[[], None] | None:
    present = [callback for callback in callbacks if callback is not None]
    if not present:
        return None

    def run() -> None:
        for callback in present:
            callback()

    return run


@dataclass(frozen=True, slots=True)
class _ClientRequest:
    method: str
    answer: asyncio.Future[JsonRpcErrorResponse | JsonRpcSuccessResponse]


class _ClientRequestFailed(Exception):
    def __init__(
        self, message: str, code: str | None = None, *, data: JsonValue = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class _ClientUnreachable(_ClientRequestFailed):
    pass


class _ClientRequestLost(_ClientRequestFailed):
    """The client went away after the request was sent, so it may have acted."""


def _omits_session_id(method: str, raw_params: dict[str, Any]) -> bool:
    """Whether a method that can answer from either scope named no session.

    `_SESSION_OPTIONAL_METHODS` take an optional session id. When it is absent
    the caller is asking the host, so they must not be routed to an attached
    root: the answer would otherwise depend on whether a session happens to be
    attached, and a `cwd` the host would have honoured would be silently
    dropped. The handler still validates the params it was given.
    """
    return method in _SESSION_OPTIONAL_METHODS and raw_params.get("sessionId") is None


def _notification_session_id(params: EventNotificationParams) -> str:
    return params.session_id


def _declares_client_tool(capabilities: ClientCapabilities, name: str) -> bool:
    return "tools/call" in capabilities.client_tools and any(
        f"{tool.namespace}.{tool.name}" == name
        for tool in capabilities.client_tool_definitions
    )


class _ConnectionClientToolRunner:
    def __init__(self, link: SessionLink) -> None:
        self._link = link

    @property
    def _server(self) -> AppServer:
        return self._link.server

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        caller = call.caller
        if caller is None:
            return ClientToolResult(
                error=ClientToolError("Client tool caller is unavailable")
            )
        # A session attached from another connection keeps the tools it was
        # opened with; the client now connected may not offer them all.
        if not _declares_client_tool(self._server.client_capabilities(), call.name):
            return ClientToolResult(
                error=ClientToolError(
                    f"{call.name} is unavailable: the connected client does not "
                    "offer it",
                    code="client_tool_undeclared",
                )
            )
        params = ClientToolCallParams(
            call_id=call.call_id,
            name=call.name,
            input=call.input,
            tool_call_id=call.tool_call_id,
            caller=ClientToolCallerParams(
                session_id=caller.session_id,
                root_session_id=caller.root_session_id,
                parent_session_id=caller.parent_session_id,
                name=caller.name,
                agent_type=caller.agent_type,
            ),
        )
        try:
            result = await self._server._request_client(
                "tools/call", params, ClientToolCallResponse
            )
        except asyncio.CancelledError:
            transport = self._server._transport
            if transport is not None and self._server._connection_attached:
                try:
                    await transport.send({
                        "jsonrpc": "2.0",
                        "method": "tools/cancel",
                        "params": {"callId": call.call_id},
                    })
                except Exception:
                    pass
            raise
        except _ClientRequestLost as exc:
            return ClientToolResult(
                error=ClientToolError(
                    f"{exc} before the client confirmed the call, so it may or may "
                    "not have run. Check its effect before calling it again.",
                    code="client_tool_unavailable",
                )
            )
        except _ClientRequestFailed as exc:
            return ClientToolResult(
                error=ClientToolError(str(exc), code="client_tool_unavailable")
            )
        return ClientToolResult(
            output=result.output,
            annotations=result.annotations,
            error=ClientToolError(
                result.error.message, result.error.code, result.error.details
            )
            if result.error is not None
            else None,
        )

    async def resolve_permission(
        self, name: str, input_value: JsonValue, caller: ClientToolCaller | None
    ) -> ClientToolPermissionContext:
        if caller is None:
            return ClientToolPermissionContext()
        capabilities = self._server.client_capabilities()
        if "tools/resolvePermission" not in capabilities.client_tools or not (
            _declares_client_tool(capabilities, name)
        ):
            return ClientToolPermissionContext()
        params = ClientToolResolvePermissionParams(
            name=name,
            input=input_value,
            caller=ClientToolCallerParams(
                session_id=caller.session_id,
                root_session_id=caller.root_session_id,
                parent_session_id=caller.parent_session_id,
                name=caller.name,
                agent_type=caller.agent_type,
            ),
        )
        try:
            result = await self._server._request_client(
                "tools/resolvePermission", params, ClientToolResolvePermissionResponse
            )
        except (_ClientRequestLost, _ClientRequestFailed):
            return ClientToolPermissionContext()
        return ClientToolPermissionContext(origin=result.origin, target=result.target)


async def _local_project_roots() -> list[Path]:
    """Where the bot may start a session: the user's local projects and Agere's worktrees."""

    def read() -> list[Path]:
        projects = LocalProjectStore().list_projects()
        roots = [root for project in projects for root in project.root_paths]
        return [*roots, WORKTREES_DIR.path]

    return await asyncio.to_thread(read)


def _lists_sessions(raw_params: dict[str, Any]) -> bool:
    """Whether a ``session/list`` is a client's listing of its sessions, not a
    lookup by id, by tree or for its own bookkeeping. A refused one counts.
    """
    try:
        params = validate_wire(SessionListParams, raw_params)
    except ValidationError:
        return True
    return not (
        params.owes_reply
        or params.interrupted
        or params.session_ids is not None
        or params.root_session_id is not None
        or params.parent_session_id is not None
    )
