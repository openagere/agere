"""A client that opts in at ``initialize`` also has the app server reopen the
idle sessions its owner left with scheduled loops, so the loops go on firing.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import time
from typing import Any

import pytest

from agere.app_server._process_services import ProcessServices
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    OTHER_USER,
    _answer_at_once,
    _answer_then_hold,
    _Multiplexed,
    _pausable_stores,
    _persist_sessions,
    _read_once_idle,
)
from tests.app_server.test_server_resumes_left_turns import _open_resuming, _Resuming

_local_actions = pytest.importorskip("agere_local_harness.agere._local_actions")

_LOOP_PROMPT = "check the PR"


def _prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every model call answers at once and records its request."""
    seen: list[str] = []

    async def answer(action: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(json.dumps(action.model_dump(mode="json")))
        return await _answer_at_once(action, *args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", answer)
    return seen


def _loops_file(tmp_path: Path, session_id: str, folder: str = "dead") -> Path:
    return tmp_path / folder / "unified" / session_id / "scheduled-loops.json"


async def _left_with_loop(
    owner: dict[str, Any],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    *,
    archived: bool = False,
    with_loop: bool = True,
    interval: str = "1h",
) -> str:
    """An idle session ``owner`` ran a turn in, with a loop overdue by
    the time the next app server reads its store.
    """
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **owner)
    session_id = await first.start("1", tmp_path)
    await first.turn("1", session_id, "say hi")
    await _read_once_idle(first, session_id)
    if with_loop:
        await first.rpc(
            "1",
            "loops/create",
            {"sessionId": session_id, "interval": interval, "prompt": _LOOP_PROMPT},
        )
    if archived:
        await first.rpc(
            "1", "session/archive", {"sessionId": session_id, "archived": True}
        )
    # Idle, the session leaves the same store whether its process is killed
    # or closes.
    await first.close()
    shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    _persist_sessions(config_dir, tmp_path, "dead")
    if with_loop:
        path = _loops_file(tmp_path, session_id)
        stored = json.loads(path.read_text())
        for loop in stored["loops"]:
            loop["next_fire_at"] = time.time() - 600
        path.write_text(json.dumps(stored))
    return session_id


async def _left_mid_turn_with_loop(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    failed_recoveries: int,
) -> str:
    """A session with an overdue loop whose turn waits on its model call when
    its app server dies, after ``failed_recoveries`` recoveries of that turn.
    """
    from agere_local_harness.agere._recovery_attempts import (
        interrupted_turn_id,
        record_recovery_attempt,
    )
    from agere_local_harness.agere._storage import UnifiedSessionStore

    calls = _answer_then_hold(monkeypatch)
    calls[0].set()
    stores = _pausable_stores(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    session_id = await first.start("1", tmp_path)
    await first.rpc(
        "1",
        "loops/create",
        {"sessionId": session_id, "interval": "1h", "prompt": _LOOP_PROMPT},
    )
    await first.turn("1", session_id, "work on it")
    await asyncio.wait_for(calls[1].wait(), timeout=10)
    with stores:
        shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    await first.close()
    _persist_sessions(config_dir, tmp_path, "dead")
    path = _loops_file(tmp_path, session_id)
    stored = json.loads(path.read_text())
    for loop in stored["loops"]:
        loop["next_fire_at"] = time.time() - 600
    path.write_text(json.dumps(stored))
    store = UnifiedSessionStore(tmp_path / "dead", session_id)
    turn_id = interrupted_turn_id(store.load())
    assert turn_id is not None
    for _ in range(failed_recoveries):
        record_recovery_attempt(store.session_root, turn_id)
    return session_id


def _carried_on(prompts: list[str]) -> list[str]:
    """The model calls of the stopped turn: none carries the loop's prompt."""
    return [prompt for prompt in prompts if _LOOP_PROMPT not in prompt]


async def _until_fired(server: _Multiplexed, prompts: list[str]) -> None:
    """Until a turn ran and settled."""
    for _ in range(500):
        in_flight = await server.rpc("1", "session/turnsInFlight/read", {})
        if prompts and not in_flight["sessions"]:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the loop never fired")


async def _until_parked(process_services: ProcessServices, session_id: str) -> None:
    for _ in range(500):
        if process_services.open_sessions.parked(session_id) is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the session was never kept open")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "archived", "lister"),
    [(DESKTOP, True, DESKTOP), (DESKTOP, False, OTHER_USER)],
    ids=["archived", "other-owner"],
)
async def test_the_server_leaves_archived_and_other_owners_loop_sessions_alone(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    owner: dict[str, Any],
    archived: bool,
    lister: dict[str, Any],
) -> None:
    prompts = _prompts(monkeypatch)
    session_id = await _left_with_loop(
        owner, config_dir, tmp_path, process_services, archived=archived
    )
    prompts.clear()

    second = _Resuming(process_services)
    await _open_resuming(second, "1", lister)
    await asyncio.sleep(0.5)
    parked = process_services.open_sessions.parked(session_id)
    await second.close()

    assert prompts == []
    assert parked is None


@pytest.mark.asyncio
async def test_a_client_closing_its_loop_session_closes_it(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice has a session with a loop open in her Desktop.
    _prompts(monkeypatch)
    _persist_sessions(config_dir, tmp_path)
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP)
    await _open_resuming(server, "2", DESKTOP)
    session_id = await server.start("2", tmp_path)
    await server.turn("2", session_id, "say hi")
    await _read_once_idle(server, session_id, channel="2")
    await server.rpc(
        "2",
        "loops/create",
        {"sessionId": session_id, "interval": "1h", "prompt": _LOOP_PROMPT},
    )

    # Do: Desktop closes it, as it does to delete or archive it.
    await server.rpc("2", "session/stop", {"sessionId": session_id})
    await server.closed("2")
    parked = process_services.open_sessions.parked(session_id)
    await server.close()

    # Assert
    assert parked is None


def _turn_left_after_the_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing of left turns finds none: a turn left after it started."""
    from tests.app_server import test_server_resumes_left_turns as resuming

    listed = resuming.list_on_own_channel

    async def list_on_own_channel(serve: Any, params: Any, kind: Any) -> list[str]:
        found = await listed(serve, params, kind)
        return found if kind == "loops" else []

    monkeypatch.setattr(resuming, "list_on_own_channel", list_on_own_channel)


@pytest.mark.asyncio
async def test_a_session_never_listed_for_a_reopen_is_deleted_as_before(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's idle session has no loop: no listing ever names it.
    _prompts(monkeypatch)
    session_id = await _left_with_loop(
        DESKTOP, config_dir, tmp_path, process_services, with_loop=False
    )
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)

    # Do: she deletes it.
    deleted = await second.request("1", "session/delete", {"sessionId": session_id})
    await second.close()

    # Assert: the delete takes it at once, with nothing to wait for.
    assert "error" not in deleted, deleted
    assert not process_services.open_sessions.resuming(session_id)
    assert not (tmp_path / "dead" / "unified" / session_id).exists()
