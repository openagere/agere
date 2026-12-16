"""The services one OS process shares across all its channels and sessions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import functools
import time
from typing import Literal

from agere.app_server import _left_turns
from agere.app_server._background_worker import BackgroundWorker
from agere.app_server._config_changes import ConfigChanges
from agere.app_server._http_pool import SharedHttpTransportPool
from agere.app_server._keep_awake import KeepAwake
from agere.app_server._left_turns import LeftTurns, ResumeSlots
from agere.app_server._listed_rows import ListedRows
from agere.app_server._mcp_auth import MCPAuthenticationService
from agere.app_server._mcp_discovery_service import MCPDiscoveryService
from agere.app_server._mcp_stdio_pool_service import MCPStdioPoolService
from agere.app_server._missing_model_warnings import MissingModelWarnings
from agere.app_server._open_sessions import OpenSessions
from agere.app_server._pull_request_cache import close_pull_request_cache
from agere.app_server._scheduled_loop_registry import ScheduledLoopRegistry
from agere.app_server._session_config_cache import SessionConfigCache
from agere.app_server._session_hosts import SessionHosts
from agere.app_server._session_lease_poll import SharedSessionLeases
from agere.app_server._session_states import SessionStatesWatch
from agere.app_server._skill_shadows import ShadowWarnings
from agere.app_server._skill_watch import SharedSkillWatch
from agere.app_server._storage_usage import StorageUsageService
from agere.app_server._subscription_index_rebuild import SubscriptionIndexRebuild
from agere.app_server._turns_in_flight import answer_for_process, holding_owners
from agere.app_server._turns_in_flight_peers import APP_SERVERS, TurnsInFlightPeers
from agere.app_server._workspace_assets import PluginPackageStores, WorkspaceAssetsCache
from agere.app_server._worktree_housekeeping import WorktreeHousekeeping
from agere.core.paths import AGERE_HOME


@dataclass(slots=True)
class StartupTiming:
    started_at: float
    entrypoint: Literal["stdio", "multiplex", "agent_socket", "shared"]
    initialize_duration_ms: int | None = None
    reported: bool = False

    def initialized(self) -> None:
        if self.initialize_duration_ms is None:
            self.initialize_duration_ms = max(
                0, int((time.monotonic() - self.started_at) * 1000)
            )

    def take_ready_properties(self) -> dict[str, int | str]:
        if self.reported or self.initialize_duration_ms is None:
            return {}
        self.reported = True
        return {
            "app_server_entrypoint_to_initialize_ms": self.initialize_duration_ms,
            "app_server_entrypoint": self.entrypoint,
        }


@dataclass(frozen=True, slots=True)
class ProcessServices:
    background: BackgroundWorker
    worktrees: WorktreeHousekeeping
    mcp_discovery: MCPDiscoveryService
    mcp_stdio_pool: MCPStdioPoolService
    mcp_authentication: MCPAuthenticationService
    skill_shadows: ShadowWarnings
    skill_watch: SharedSkillWatch
    missing_models: MissingModelWarnings
    subscription_index_rebuild: SubscriptionIndexRebuild
    open_sessions: OpenSessions
    storage_usage: StorageUsageService
    config_changes: ConfigChanges
    keep_awake: KeepAwake
    session_hosts: SessionHosts
    left_turns: LeftTurns
    session_leases: SharedSessionLeases
    listed_rows: ListedRows
    turns_in_flight_peers: TurnsInFlightPeers
    startup_timing: StartupTiming | None = None
    session_states: SessionStatesWatch = field(default_factory=SessionStatesWatch)
    scheduled_loops: ScheduledLoopRegistry = field(
        default_factory=ScheduledLoopRegistry
    )
    session_configs: SessionConfigCache = field(default_factory=SessionConfigCache)
    resume_slots: ResumeSlots | None = None
    http_pool: SharedHttpTransportPool = field(default_factory=SharedHttpTransportPool)
    workspace_assets: WorkspaceAssetsCache = field(default_factory=WorkspaceAssetsCache)
    plugin_stores: PluginPackageStores = field(default_factory=PluginPackageStores)

    def __post_init__(self) -> None:
        self.skill_watch.on_change(self.workspace_assets.invalidate_path)
        self.session_states.relay_to(self.turns_in_flight_peers.tell_states_changed)
        self.session_states.on_listening_changed(
            self.turns_in_flight_peers.set_listening_states
        )
        self.session_states.owned_by(
            functools.partial(holding_owners, self.open_sessions)
        )
        self.left_turns.on_settled(self.session_states.tell_here)

    @classmethod
    def create(cls, *, startup_timing: StartupTiming | None = None) -> ProcessServices:
        """The production services; an entry point calls this once."""
        background = BackgroundWorker()
        open_sessions = OpenSessions()
        slots = ResumeSlots(
            _left_turns._CONCURRENCY, lambda: _left_turns.LAUNCH_STAGGER_S
        )
        left_turns = LeftTurns(slots=slots)
        scheduled_loops = ScheduledLoopRegistry(slots=slots, left_turns=left_turns)
        session_states = SessionStatesWatch()
        session_hosts = SessionHosts()
        http_pool = SharedHttpTransportPool()
        return cls(
            background=background,
            worktrees=WorktreeHousekeeping(background),
            mcp_discovery=MCPDiscoveryService(),
            mcp_stdio_pool=MCPStdioPoolService(),
            mcp_authentication=MCPAuthenticationService(),
            skill_shadows=ShadowWarnings(),
            skill_watch=SharedSkillWatch(),
            missing_models=MissingModelWarnings(),
            subscription_index_rebuild=SubscriptionIndexRebuild(background),
            open_sessions=open_sessions,
            storage_usage=StorageUsageService(background),
            config_changes=ConfigChanges(),
            keep_awake=KeepAwake(),
            session_hosts=session_hosts,
            left_turns=left_turns,
            scheduled_loops=scheduled_loops,
            session_configs=SessionConfigCache(),
            resume_slots=slots,
            session_states=session_states,
            turns_in_flight_peers=TurnsInFlightPeers(
                answer_for_process(
                    open_sessions, left_turns, session_hosts, session_states.tell_here
                ),
                AGERE_HOME.path / APP_SERVERS,
                open_sessions.answer_held,
            ),
            startup_timing=startup_timing,
            session_leases=SharedSessionLeases(),
            listed_rows=ListedRows(),
            http_pool=http_pool,
        )

    async def close(self) -> None:
        await asyncio.to_thread(self.keep_awake.close)
        try:
            await self.turns_in_flight_peers.close()
            if self.resume_slots is not None:
                self.resume_slots.close()
            await self.scheduled_loops.close()
            await self.left_turns.close()
            await self.worktrees.close()
            await self.skill_watch.close()
            await self.mcp_discovery.close()
            await self.mcp_stdio_pool.close()
            await self.storage_usage.close()
            await self.session_leases.close()
            await self.session_configs.close()
            await self.http_pool.close()
            await close_pull_request_cache()
            self.workspace_assets.clear()
            self.plugin_stores.clear()
        finally:
            await self.background.close()


__all__ = ["ProcessServices", "StartupTiming"]
