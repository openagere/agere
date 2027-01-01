"""Tests for process-level ScheduledLoopRegistry, claim takeover, cross-process
sync, keep-warm unloading, and idle-eviction handoff.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
from typing import Any, cast

import pytest

from agere.app_server import _idle_release
from agere.app_server._left_turns import (
    LeftTurns,
    LoopReopenReport,
    LoopReopenReporting,
    Owner,
    ResumeSlots,
    SignsInItself,
)
from agere.app_server._loop_schedule import ScheduledLoopSchedule
from agere.app_server._process_services import ProcessServices
from agere.app_server._scheduled_loop_registry import (
    LOOP_KEEP_WARM_THRESHOLD_S,
    AlwaysLoopClaim,
    LoopSchedulerClaim,
    LoopWakeResult,
    ScheduledLoopRegistry,
    has_loop_scheduler_claim,
)
from agere.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    _persist_sessions,
    _read_once_idle,
)
from tests.app_server.test_server_reopens_loop_sessions import _prompts
from tests.app_server.test_server_resumes_left_turns import _open_resuming, _Resuming

_local_actions = pytest.importorskip("agere_local_harness.agere._local_actions")

OWNER: Owner = ("desktop", "org-1", "ws-1", "u-1")


class _StubSessions:
    def __init__(self) -> None:
        self.held: set[str] = set()
        self.parked_map: dict[str, Any] = {}
        self.resumes: dict[str, asyncio.Future[None]] = {}

    def parked(self, session_id: str) -> Any | None:
        return self.parked_map.get(session_id)

    def held_open(self, session_id: str) -> bool:
        return session_id in self.held

    def resuming(self, session_id: str) -> bool:
        return session_id in self.resumes

    async def begin_resume(self, session_id: str) -> asyncio.Future[None]:
        while (existing := self.resumes.get(session_id)) is not None:
            await asyncio.shield(existing)
        claim: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.resumes[session_id] = claim
        return claim

    def end_resume(self, session_id: str, claim: asyncio.Future[None]) -> None:
        if self.resumes.get(session_id) is claim:
            del self.resumes[session_id]
        if not claim.done():
            claim.set_result(None)


def _write_session_files(
    storage_root: Path,
    session_id: str,
    *,
    owner: Owner = OWNER,
    next_fire_at: float,
    interval_seconds: int = 3600,
    archived_at: str | None = None,
    loop_id: str = "loop0001",
    prompt: str = "check status",
) -> Path:
    session_dir = storage_root / "unified" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    entrypoint, org_id, ws_id, user_id = owner
    (session_dir / "owner.json").write_text(
        json.dumps({
            "entrypoint": entrypoint,
            "account": {
                "organizationId": org_id,
                "workspaceId": ws_id,
                "userId": user_id,
            },
        })
    )
    meta: dict[str, Any] = {"session_id": session_id}
    if archived_at is not None:
        meta["archived_at"] = archived_at
    (session_dir / "meta.json").write_text(json.dumps(meta))
    loops_path = session_dir / "scheduled-loops.json"
    loops_path.write_text(
        json.dumps({
            "format": "agere.scheduled-loops/v1",
            "loops": [
                {
                    "id": loop_id,
                    "interval_seconds": interval_seconds,
                    "prompt": prompt,
                    "next_fire_at": next_fire_at,
                    "created_at": time.time() - 60,
                }
            ],
        })
    )
    return loops_path


def _active_session_locks(storage_root: Path) -> set[str]:
    from agere_local_harness.agere._storage import sweep_session_leases

    return set(sweep_session_leases(storage_root).keys())


async def _wait_for(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Condition was not met before timeout")


@pytest.mark.asyncio
async def test_startup_indexes_future_loop_sessions_without_opening_them(
    tmp_path: Path,
) -> None:
    future_at = time.time() + 3600
    _write_session_files(tmp_path, "s-future-1", next_fire_at=future_at)
    _write_session_files(tmp_path, "s-future-2", next_fire_at=future_at + 600)
    opened: list[str] = []

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        opened.append(session_id)
        return LoopWakeResult(outcome="fired")

    async def list_loops() -> list[str]:
        return ["s-future-1", "s-future-2"]

    async def storage_root() -> Path:
        return tmp_path

    registry = ScheduledLoopRegistry(startup_grace_s=0.0)
    sessions = _StubSessions()
    try:
        registry.register_owner(
            OWNER,
            list_loops=list_loops,
            open_and_fire=open_and_fire,
            sessions=sessions,
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=LoopSchedulerClaim(OWNER, storage_root),
        )
        await _wait_for(
            lambda: registry.tracked_sessions(OWNER) == {"s-future-1", "s-future-2"}
        )
        await asyncio.sleep(0.15)
        assert opened == []
        assert _active_session_locks(tmp_path) == set()
        assert has_loop_scheduler_claim(tmp_path, OWNER)
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_registry_fires_when_future_loop_becomes_due_and_reschedules(
    tmp_path: Path,
) -> None:
    due_at = time.time() + 0.15
    loops_path = _write_session_files(
        tmp_path, "s-soon", next_fire_at=due_at, interval_seconds=3600
    )
    fired: list[str] = []

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        fired.append(session_id)
        stored = json.loads(loops_path.read_text())
        stored["loops"][0]["next_fire_at"] = time.time() + 3600
        loops_path.write_text(json.dumps(stored))
        return LoopWakeResult(outcome="fired")

    async def storage_root() -> Path:
        return tmp_path

    registry = ScheduledLoopRegistry(startup_grace_s=0.0)
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=["s-soon"]),
            open_and_fire=open_and_fire,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: fired == ["s-soon"])
        await asyncio.sleep(0.15)
        assert fired == ["s-soon"]
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_registry_skips_already_open_session_in_same_or_other_process(
    tmp_path: Path,
) -> None:
    _write_session_files(tmp_path, "s-local", next_fire_at=time.time() - 10)
    _write_session_files(tmp_path, "s-remote", next_fire_at=time.time() - 10)
    # Hold an OS flock on active/s-remote.lock to simulate another process holding it.
    from agere.app_server._left_turns_claim import take_lock

    remote_lock = take_lock(tmp_path / "active" / "s-remote.lock")
    assert remote_lock is not None
    opened: list[str] = []

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        opened.append(session_id)
        return LoopWakeResult(outcome="fired")

    async def storage_root() -> Path:
        return tmp_path

    sessions = _StubSessions()
    sessions.held.add("s-local")
    registry = ScheduledLoopRegistry(startup_grace_s=0.0, busy_backoff_s=5.0)
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=["s-local", "s-remote"]),
            open_and_fire=open_and_fire,
            sessions=sessions,
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(
            lambda: registry.tracked_sessions(OWNER) == {"s-local", "s-remote"}
        )
        await asyncio.sleep(0.2)
        assert opened == []
    finally:
        remote_lock.close()
        await registry.close()


@pytest.mark.asyncio
async def test_shared_slots_prioritize_cut_turns_ahead_of_overdue_loops(
    tmp_path: Path,
) -> None:
    slots = ResumeSlots(1, lambda: 0.0)
    order: list[str] = []
    gates = {"t0": asyncio.Event(), "t1": asyncio.Event()}

    async def resume_turn(session_id: str, action: Any) -> None:
        order.append(f"turn:{session_id}")
        await gates[session_id].wait()

    async def fire_loop(session_id: str) -> LoopWakeResult:
        order.append(f"loop:{session_id}")
        return LoopWakeResult(outcome="fired")

    _write_session_files(tmp_path, "l1", next_fire_at=time.time() - 10)
    sessions = _StubSessions()
    left_turns = LeftTurns(slots=slots, startup_grace_s=0.0, launch_stagger_s=0.0)
    registry = ScheduledLoopRegistry(slots=slots, startup_grace_s=0.0)

    async def storage_root() -> Path:
        return tmp_path

    try:
        # t0 fills the single slot; t1 (priority 0) and l1 (priority 1) both queue.
        left_turns.resume_once(
            OWNER,
            lambda: asyncio.sleep(0, result=["t0", "t1"]),
            resume_turn,
            sessions,
            lender=SignsInItself(),
        )
        await _wait_for(lambda: order == ["turn:t0"])
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=["l1"]),
            open_and_fire=fire_loop,
            sessions=sessions,
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await asyncio.sleep(0.05)

        gates["t0"].set()
        await _wait_for(lambda: len(order) == 2)
        assert order == ["turn:t0", "turn:t1"]

        gates["t1"].set()
        await _wait_for(lambda: len(order) == 3)
        assert order == ["turn:t0", "turn:t1", "loop:l1"]
    finally:
        for gate in gates.values():
            gate.set()
        await registry.close()
        await left_turns.close()


@pytest.mark.asyncio
async def test_startup_report_counts_overdue_outcomes_and_skips_future_only(
    tmp_path: Path,
) -> None:
    past = time.time() - 60
    future = time.time() + 3600
    _write_session_files(tmp_path, "s-future", next_fire_at=future)
    reports_future: list[LoopReopenReport] = []

    async def storage_root() -> Path:
        return tmp_path

    async def record_future(report: LoopReopenReport) -> None:
        reports_future.append(report)

    reg_future = ScheduledLoopRegistry(startup_grace_s=0.0)
    try:
        reg_future.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=["s-future"]),
            open_and_fire=lambda _sid: asyncio.sleep(
                0, result=LoopWakeResult(outcome="fired")
            ),
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
            loop_reopens=LoopReopenReporting(record_future),
        )
        await _wait_for(lambda: reg_future.tracked_sessions(OWNER) == {"s-future"})
        await asyncio.sleep(0.1)
        assert reports_future == []
    finally:
        await reg_future.close()

    # Now test mixed overdue outcomes in one startup batch.
    for sid in ("s-ok", "s-ended", "s-carried", "s-open", "s-busy", "s-fail"):
        _write_session_files(tmp_path, sid, next_fire_at=past)
    sessions = _StubSessions()
    sessions.held.add("s-open")
    reports: list[LoopReopenReport] = []

    async def record(report: LoopReopenReport) -> None:
        reports.append(report)

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        if session_id == "s-busy":
            raise AppServerResponseError(
                ProtocolError(
                    code=ProtocolErrorCode.CONFLICT,
                    message="busy",
                    data={"harnessCode": "session_busy"},
                )
            )
        if session_id == "s-fail":
            raise RuntimeError("boom")
        path = tmp_path / "unified" / session_id / "scheduled-loops.json"
        stored = json.loads(path.read_text())
        stored["loops"][0]["next_fire_at"] = future
        path.write_text(json.dumps(stored))
        if session_id == "s-ended":
            return LoopWakeResult(outcome="ended_turn")
        if session_id == "s-carried":
            return LoopWakeResult(outcome="carried_on_turn")
        return LoopWakeResult(outcome="fired")

    async def loops_of(session_id: str) -> dict[str, float]:
        path = tmp_path / "unified" / session_id / "scheduled-loops.json"
        stored = json.loads(path.read_text())
        return {loop["id"]: loop["next_fire_at"] for loop in stored["loops"]}

    reg = ScheduledLoopRegistry(startup_grace_s=0.0)
    try:
        reg.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(
                0,
                result=[
                    "s-ok",
                    "s-ended",
                    "s-carried",
                    "s-open",
                    "s-busy",
                    "s-fail",
                    "s-future",
                ],
            ),
            open_and_fire=open_and_fire,
            sessions=sessions,
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
            loop_reopens=LoopReopenReporting(record, loops_of=loops_of),
        )
        await _wait_for(lambda: len(reports) == 1)
        (done,) = reports
        assert done.session_count == 6
        assert done.reopened_count == 1
        assert done.ended_turn_count == 1
        assert done.carried_on_turn_count == 1
        assert done.already_open_count == 1
        assert done.running_elsewhere_count == 1
        assert done.failed_count == 1
        assert done.overdue_count == 2
        assert done.overdue_fired_count == 2
        assert done.status == "error"
    finally:
        await reg.close()


@pytest.mark.asyncio
async def test_periodic_reconciliation_discovers_loop_written_without_ipc(
    tmp_path: Path,
) -> None:
    fired: list[str] = []

    async def storage_root() -> Path:
        return tmp_path

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        fired.append(session_id)
        path = tmp_path / "unified" / session_id / "scheduled-loops.json"
        stored = json.loads(path.read_text())
        stored["loops"][0]["next_fire_at"] = time.time() + 3600
        path.write_text(json.dumps(stored))
        return LoopWakeResult(outcome="fired")

    registry = ScheduledLoopRegistry(startup_grace_s=0.0, reconcile_interval_s=0.05)
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=[]),
            open_and_fire=open_and_fire,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: registry.manages_owner(OWNER))
        # Write a due loop directly to disk without calling notify_session_changed.
        _write_session_files(tmp_path, "s-disk", next_fire_at=time.time() - 5)
        await _wait_for(lambda: fired == ["s-disk"])
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_attached_fast_loop_or_child_loop_blocks_idle_release_with_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from agere.app_server.protocol import SessionStartParams
    from agere.core.config.agere_schema import SessionLoggingConfig
    from tests.app_server.test_idle_session_release import _state
    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )
    from tests.conftest import build_test_agere_config

    config = build_test_agere_config(
        session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    )
    host = _harness_backend_host(config)
    lifecycle = await host.start(SessionStartParams())
    adapter = cast(Any, lifecycle.backend)
    monkeypatch.setattr(type(adapter), "ephemeral", property(lambda _self: False))
    live_child = SimpleNamespace(
        child_session_id="child-live", state=SimpleNamespace(type="idle")
    )
    adapter._host = SimpleNamespace(
        child_session_records=lambda _root_id: (live_child,),
        live_child=lambda _root_id, _child_id: None,
    )
    try:
        # Hourly loop (> 120s): idle when handoff available, pinned when not.
        await adapter._scheduled_loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=3600, cron=None), "hourly"
        )
        assert _idle_release.is_unused(
            adapter, _state(loops=[object()]), loop_handoff_available=True
        )
        assert not _idle_release.is_unused(
            adapter, _state(loops=[object()]), loop_handoff_available=False
        )

        # Fast loop (<= 120s): stays warm even when handoff is available.
        await adapter._scheduled_loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=60, cron=None), "fast"
        )
        assert not _idle_release.is_unused(
            adapter, _state(loops=[object()]), loop_handoff_available=True
        )

        # Remove fast loop, add a live subagent loop: still blocks idle release!
        await adapter._scheduled_loops.clear()
        await adapter._scheduled_loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=3600, cron=None), "hourly"
        )
        child_loops = await adapter.child_cron_scheduler("child-live")
        await child_loops.create_schedule(
            ScheduledLoopSchedule(interval_seconds=3600, cron=None), "child hourly"
        )
        assert not _idle_release.is_unused(
            adapter, _state(loops=[object()]), loop_handoff_available=True
        )
    finally:
        await adapter.shutdown()
        await host.shutdown()


def test_reconcile_interval_is_strictly_below_keep_warm_threshold() -> None:
    from agere.app_server import _scheduled_loop_registry as reg_mod

    assert reg_mod._RECONCILE_INTERVAL_S < reg_mod.LOOP_KEEP_WARM_THRESHOLD_S


@pytest.mark.asyncio
async def test_reconcile_recovers_after_list_loops_failure_and_unlisted_sessions(
    tmp_path: Path,
) -> None:
    # F2: (1) list_loops() failing at startup must not poison state.mtimes;
    # (2) a session omitted from list_loops() (e.g. held open by another process
    # at startup) must still be picked up by periodic reconciliation.
    _write_session_files(tmp_path, "s-recovered", next_fire_at=time.time() - 5)
    fired: list[str] = []

    async def storage_root() -> Path:
        return tmp_path

    async def failing_list() -> list[str]:
        raise RuntimeError("transient listing failure")

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        fired.append(session_id)
        path = tmp_path / "unified" / session_id / "scheduled-loops.json"
        stored = json.loads(path.read_text())
        stored["loops"][0]["next_fire_at"] = time.time() + 3600
        path.write_text(json.dumps(stored))
        return LoopWakeResult(outcome="fired")

    registry = ScheduledLoopRegistry(startup_grace_s=0.0, reconcile_interval_s=0.05)
    try:
        registry.register_owner(
            OWNER,
            list_loops=failing_list,
            open_and_fire=open_and_fire,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: fired == ["s-recovered"])
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_owner_wide_notify_session_changed_none_wakes_timer_immediately(
    tmp_path: Path,
) -> None:
    # F6: notify_session_changed(owner, None) triggers _reconcile_owner and wakes
    # the timer loop immediately instead of waiting for _MAX_SLEEP_S.
    fired: list[str] = []

    async def storage_root() -> Path:
        return tmp_path

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        fired.append(session_id)
        path = tmp_path / "unified" / session_id / "scheduled-loops.json"
        stored = json.loads(path.read_text())
        stored["loops"][0]["next_fire_at"] = time.time() + 3600
        path.write_text(json.dumps(stored))
        return LoopWakeResult(outcome="fired")

    registry = ScheduledLoopRegistry(startup_grace_s=0.0, reconcile_interval_s=60.0)
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=[]),
            open_and_fire=open_and_fire,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: registry.manages_owner(OWNER))
        _write_session_files(tmp_path, "s-wide", next_fire_at=time.time() - 5)
        registry.notify_session_changed(OWNER, None)
        await _wait_for(lambda: fired == ["s-wide"], timeout=2.0)
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_parked_session_evaluates_loop_handoff_dynamically_and_guards_active_work() -> (
    None
):
    # F3 + F8: ParkedChannel evaluates loop_handoff_available dynamically, and
    # _idle_for_loops refuses to close a parked session holding active PTYs,
    # an active goal, or an owed reply.
    from types import SimpleNamespace
    from typing import cast

    from agere.app_server._parked_sessions import ParkedChannel, _idle_for_loops

    class _FakeRoot:
        session_id = "s-park"
        has_turn_work = False
        has_tree_turn_work = False
        has_tree_active_work = False
        has_scheduled_loops = True
        has_child_scheduled_loops = False
        unpersisted_defer_until = None
        runs_loop_turn = False
        has_active_goal = False
        has_owed_reply = False

        def keeps_open_for_turn_end_actions(self) -> bool:
            return False

        def next_root_loop_due_in(self) -> float:
            return 3600.0

        async def fire_due_scheduled_loop(self) -> bool:
            return False

    root = _FakeRoot()
    handoff = False
    server = SimpleNamespace(_root=root)
    parked = ParkedChannel(
        cast(Any, server), server_resumed=True, loop_handoff=lambda: handoff
    )

    # Initially no scheduler claim -> stays parked.
    assert parked.keeps_running()
    assert _idle_for_loops(parked)

    # Once scheduler claim is acquired -> dynamic check unloads it!
    handoff = True
    assert not parked.keeps_running()

    # Active PTY, active goal, or owed reply keeps it pinned AND not idle_for_loops.
    for attr in ("has_tree_active_work", "has_active_goal", "has_owed_reply"):
        setattr(root, attr, True)
        assert parked.keeps_running(), attr
        assert not _idle_for_loops(parked), attr
        setattr(root, attr, False)


@pytest.mark.asyncio
async def test_parked_session_refreshes_remote_loop_scheduler_claim_after_park(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from agere.app_server._parked_sessions import ParkedChannel
    from agere.app_server._scheduled_loop_registry import LoopHandoffProbe

    class _FakeRoot:
        session_id = "s-remote-claim"
        has_turn_work = False
        has_tree_turn_work = False
        has_tree_active_work = False
        has_scheduled_loops = True
        has_child_scheduled_loops = False
        unpersisted_defer_until = None
        runs_loop_turn = False
        has_active_goal = False
        has_owed_reply = False

        def keeps_open_for_turn_end_actions(self) -> bool:
            return False

        def next_root_loop_due_in(self) -> float:
            return 3600.0

        async def fire_due_scheduled_loop(self) -> bool:
            return False

    async def storage_root() -> Path:
        return tmp_path

    registry = ScheduledLoopRegistry(startup_grace_s=0.0)
    probe = LoopHandoffProbe(
        registry, OWNER, storage_root, remote_probe_interval_s=0.02
    )
    server = SimpleNamespace(_root=_FakeRoot())
    parked = ParkedChannel(cast(Any, server), server_resumed=True, loop_handoff=probe)
    claim = LoopSchedulerClaim(OWNER, storage_root)
    try:
        # Before any remote process takes the claim, check() and keeps_running() agree.
        assert not await probe.check()
        assert parked.keeps_running()
        await asyncio.sleep(0.05)
        assert parked.keeps_running()

        # Remote process acquires the claim AFTER park: next polls refresh off-thread.
        assert await claim.acquire()
        await _wait_for(lambda: not parked.keeps_running(), timeout=2.0)
        assert await probe.check()
    finally:
        await probe.stop()
        await claim.release()
        await registry.close()


def test_inspect_session_on_disk_skips_owner_and_meta_when_no_loops_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server import _scheduled_loop_registry as reg_mod

    expected = reg_mod.owner_document(OWNER)
    session_dir = tmp_path / "unified" / "s-no-loops"
    session_dir.mkdir(parents=True)
    (session_dir / "owner.json").write_text(json.dumps(expected))
    (session_dir / "meta.json").write_text(json.dumps({"archived_at": None}))

    def fail_read(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("should not read owner.json or meta.json without loops")

    monkeypatch.setattr(reg_mod, "_matches_owner", fail_read)
    monkeypatch.setattr(reg_mod, "_is_archived", fail_read)

    state = reg_mod._inspect_session_on_disk(tmp_path, "s-no-loops", expected)
    assert state.status == "gone"

    (session_dir / reg_mod.SCHEDULED_LOOPS_FILE).write_text(
        json.dumps({"format": "agere.scheduled-loops/v1", "loops": []})
    )
    empty_state = reg_mod._inspect_session_on_disk(tmp_path, "s-no-loops", expected)
    assert empty_state.status == "gone"


def test_inspect_session_on_disk_uses_held_session_ids_instead_of_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server import _scheduled_loop_registry as reg_mod
    from agere.core.session.session_lease import lease_directory_lock
    from agere.core.utils.file_lock import acquire_file_lock, release_file_lock

    _write_session_files(tmp_path, "s-lease", next_fire_at=time.time() + 3600)
    expected = reg_mod.owner_document(OWNER)
    active_dir = tmp_path / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    with lease_directory_lock(active_dir):
        pass

    def fail_is_locked(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("must probe session leases via held_session_ids")

    monkeypatch.setattr(reg_mod, "is_locked", fail_is_locked)

    assert (
        reg_mod._inspect_session_on_disk(tmp_path, "s-lease", expected).status
        == "ready"
    )

    lease_file = (active_dir / "s-lease.lock").open("a+b")
    try:
        acquire_file_lock(lease_file, blocking=False)
        assert (
            reg_mod._inspect_session_on_disk(tmp_path, "s-lease", expected).status
            == "leased"
        )
    finally:
        release_file_lock(lease_file)
        lease_file.close()

    assert (
        reg_mod._inspect_session_on_disk(tmp_path, "s-lease", expected).status
        == "ready"
    )


@pytest.mark.asyncio
async def test_idle_wake_with_overdue_loop_drops_entry_until_loops_file_changes(
    tmp_path: Path,
) -> None:
    loops_path = _write_session_files(
        tmp_path, "s-headless", next_fire_at=time.time() - 60
    )
    wakes: list[str] = []

    async def storage_root() -> Path:
        return tmp_path

    async def wake_idle(session_id: str) -> LoopWakeResult:
        wakes.append(session_id)
        return LoopWakeResult(outcome="idle")

    registry = ScheduledLoopRegistry(
        startup_grace_s=0.0, busy_backoff_s=0.05, reconcile_interval_s=0.05
    )
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=["s-headless"]),
            open_and_fire=wake_idle,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: len(wakes) == 1)
        await asyncio.sleep(0.25)
        assert wakes == ["s-headless"]
        assert "s-headless" not in registry.tracked_sessions(OWNER)

        # Updating the loops file (new mtime) re-indexes the session on reconcile.
        new_due = time.time() + 3600
        loops_path.write_text(
            json.dumps({
                "format": "agere.scheduled-loops/v1",
                "loops": [
                    {
                        "id": "loop-1",
                        "interval_seconds": 3600,
                        "prompt": "updated",
                        "next_fire_at": new_due,
                        "created_at": time.time(),
                    }
                ],
            })
        )
        stat = loops_path.stat()
        os.utime(loops_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        await _wait_for(lambda: "s-headless" in registry.tracked_sessions(OWNER))
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_failed_mark_fired_defer_keeps_loop_session_warm(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from agere.app_server._scheduled_loop_registry import keeps_open_for_loops
    from agere.app_server._unified_scheduled_loops import (
        ScheduledLoopStoreError,
        UnifiedScheduledLoops,
    )

    _prompts(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    server = _Resuming(process_services)
    try:
        await _open_resuming(server, "1", DESKTOP)
        await _open_resuming(server, "2", DESKTOP)
        session_id = await server.start("2", tmp_path)
        await server.turn("2", session_id, "say hi")
        await _read_once_idle(server, session_id, channel="2")
        created = await server.rpc(
            "2",
            "loops/create",
            {"sessionId": session_id, "interval": "1h", "prompt": "check status"},
        )
        loop_id = created["loop"]["id"]
        root = next(
            r
            for ch in process_services.open_sessions.channels()
            if (r := cast(Any, ch)._root) is not None and r.session_id == session_id
        )
        assert not keeps_open_for_loops(root, loop_handoff_available=True)

        # Simulate a persistent write failure during mark_fired -> in-memory defer().
        orig_persist = UnifiedScheduledLoops._persist

        async def fail_persist(self: UnifiedScheduledLoops, stored: Any) -> None:
            raise ScheduledLoopStoreError("disk full")

        monkeypatch.setattr(UnifiedScheduledLoops, "_persist", fail_persist)
        scheduled = root._scheduled_loops.snapshot()[0]
        await root._mark_scheduled_loop_attempted(scheduled)

        # Disk still holds the old time, so the session must stay warm (not unload).
        assert root.next_root_loop_due_in() <= LOOP_KEEP_WARM_THRESHOLD_S
        assert keeps_open_for_loops(root, loop_handoff_available=True)

        # Once disk writes recover and mark_fired persists, it may unload again.
        monkeypatch.setattr(UnifiedScheduledLoops, "_persist", orig_persist)
        await root._scheduled_loops.mark_fired(loop_id)
        assert root.next_root_loop_due_in() > LOOP_KEEP_WARM_THRESHOLD_S
        assert not keeps_open_for_loops(root, loop_handoff_available=True)
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_run_timer_survives_reconcile_storage_root_exception(
    tmp_path: Path,
) -> None:
    _write_session_files(tmp_path, "s-recover", next_fire_at=time.time() - 5)
    calls = 0
    fired: list[str] = []

    async def flaky_storage_root() -> Path:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise RuntimeError("transient storage root failure")
        return tmp_path

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        fired.append(session_id)
        path = tmp_path / "unified" / session_id / "scheduled-loops.json"
        stored = json.loads(path.read_text())
        stored["loops"][0]["next_fire_at"] = time.time() + 3600
        path.write_text(json.dumps(stored))
        return LoopWakeResult(outcome="fired")

    registry = ScheduledLoopRegistry(
        startup_grace_s=0.0, reconcile_interval_s=0.05, failure_backoff_s=0.05
    )
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=[]),
            open_and_fire=open_and_fire,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=flaky_storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: fired == ["s-recover"], timeout=2.0)
    finally:
        await registry.close()


def test_matches_owner_ignores_extra_client_account_fields(tmp_path: Path) -> None:
    from agere.app_server import _scheduled_loop_registry as reg_mod

    _write_session_files(tmp_path, "s-extra-field", next_fire_at=time.time() + 3600)
    owner_path = tmp_path / "unified" / "s-extra-field" / "owner.json"
    stamped = json.loads(owner_path.read_text())
    stamped["account"]["extraField"] = "future-value"
    owner_path.write_text(json.dumps(stamped))

    state = reg_mod._inspect_session_on_disk(
        tmp_path, "s-extra-field", reg_mod.owner_document(OWNER)
    )
    assert state.status == "ready"


@pytest.mark.asyncio
async def test_reconcile_meta_change_preserves_unpersisted_defer_and_prefire_honors_it(
    tmp_path: Path,
) -> None:
    _write_session_files(tmp_path, "s-defer", next_fire_at=time.time() - 60)
    fired: list[str] = []

    async def storage_root() -> Path:
        return tmp_path

    async def open_and_fire(session_id: str) -> LoopWakeResult:
        fired.append(session_id)
        return LoopWakeResult(outcome="fired")

    registry = ScheduledLoopRegistry(
        startup_grace_s=0.0, reconcile_interval_s=0.05, busy_backoff_s=0.05
    )
    try:
        registry.register_owner(
            OWNER,
            list_loops=lambda: asyncio.sleep(0, result=[]),
            open_and_fire=open_and_fire,
            sessions=_StubSessions(),
            lender=SignsInItself(),
            storage_root=storage_root,
            claim=AlwaysLoopClaim(),
        )
        await _wait_for(lambda: registry.manages_owner(OWNER))

        # Register an unpersisted defer (+1h) while disk still holds an overdue loop.
        defer_until = time.time() + 3600
        registry.notify_session_changed(OWNER, "s-defer", defer_until=defer_until)
        await _wait_for(lambda: "s-defer" in registry.tracked_sessions(OWNER))

        # Touch meta.json (not scheduled-loops.json) so reconcile sees an mtime change.
        meta_path = tmp_path / "unified" / "s-defer" / "meta.json"
        meta_path.write_text(json.dumps({"archived_at": None, "title": "renamed"}))
        stat = meta_path.stat()
        os.utime(meta_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

        # Reconcile must keep the deferral and never fire.
        await asyncio.sleep(0.25)
        assert fired == []
        state = registry._owners[OWNER]
        assert state.deferred_until.get("s-defer") == defer_until

        # Direct prefire check must also honor deferred_until.
        entry = state.entries["s-defer"]
        outcome = await registry._prefire_check(
            state, "s-defer", entry, skip_stagger=lambda: None
        )
        assert outcome == "deferred"
        assert entry.backoff_until >= defer_until
    finally:
        await registry.close()
