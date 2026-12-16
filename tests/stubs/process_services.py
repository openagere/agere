"""Process services for tests: fresh for each test, never on the network."""

from __future__ import annotations

from collections.abc import Callable
import time

from agere.app_server import _left_turns
from agere.app_server._background_worker import BackgroundWorker
from agere.app_server._config_changes import ConfigChanges
from agere.app_server._keep_awake import KeepAwake
from agere.app_server._left_turns import LeftTurns, ResumeSlots
from agere.app_server._listed_rows import ListedRows
from agere.app_server._mcp_auth import MCPAuthenticationService
from agere.app_server._mcp_discovery_service import MCPDiscoveryService
from agere.app_server._mcp_stdio_pool_service import MCPStdioPoolService
from agere.app_server._missing_model_warnings import MissingModelWarnings
from agere.app_server._open_sessions import OpenSessions
from agere.app_server._process_services import ProcessServices, StartupTiming
from agere.app_server._scheduled_loop_registry import ScheduledLoopRegistry
from agere.app_server._session_config_cache import SessionConfigCache
from agere.app_server._session_hosts import SessionHosts
from agere.app_server._session_lease_poll import SharedSessionLeases
from agere.app_server._session_states import SessionStatesWatch
from agere.app_server._skill_shadows import ShadowWarnings
from agere.app_server._skill_watch import SharedSkillWatch
from agere.app_server._storage_usage import StorageUsageService
from agere.app_server._subscription_index_rebuild import SubscriptionIndexRebuild
from agere.app_server._turns_in_flight import answer_for_process
from agere.app_server._turns_in_flight_peers import APP_SERVERS, TurnsInFlightPeers
from agere.app_server._worktree_housekeeping import WorktreeHousekeeping
from agere.core.paths import AGERE_HOME


def fake_process_services(
    *,
    clock: Callable[[], float] = time.time,
    keep_awake: KeepAwake | None = None,
    background: BackgroundWorker | None = None,
    startup_timing: StartupTiming | None = None,
) -> ProcessServices:
    """Build isolated in-memory/temp-dir ``ProcessServices`` for a test."""
    del clock
    background = BackgroundWorker() if background is None else background
    open_sessions = OpenSessions()
    slots = ResumeSlots(_left_turns._CONCURRENCY, lambda: _left_turns.LAUNCH_STAGGER_S)
    left_turns = LeftTurns(slots=slots)
    scheduled_loops = ScheduledLoopRegistry(slots=slots, left_turns=left_turns)
    session_states = SessionStatesWatch()
    session_hosts = SessionHosts()
    return ProcessServices(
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
        # Never asks the OS: a test about keeping awake passes its own.
        keep_awake=keep_awake or KeepAwake(acquire=lambda: None),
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
    )


__all__ = ["fake_process_services"]
