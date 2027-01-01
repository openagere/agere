"""The shared app server's load counts and resident memory, and the telemetry
gate that decides whether its exit report may be sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
from typing import cast

import pytest

from agere.app_server._open_sessions import OpenSessions
from agere.app_server._shared_exit_report import SessionLoad, resident_mib
from agere.app_server._shared_server import telemetry_allowed_at_start


@dataclass
class _Root:
    has_turn_work: bool


@dataclass
class _Channel:
    root: _Root | None

    def held_root(self) -> _Root | None:
        return self.root


@dataclass
class _Parked:
    parked_root: _Root

    def root(self) -> _Root:
        return self.parked_root


@dataclass
class _Sessions:
    open_channels: list[_Channel]
    parked: dict[str, _Parked] = field(default_factory=dict)
    listeners: list[Callable[[], None]] = field(default_factory=list)

    def on_opened(self, listener: Callable[[], None]) -> None:
        self.listeners.append(listener)

    def note_opened(self) -> None:
        for listener in self.listeners:
            listener()

    def channels(self) -> tuple[_Channel, ...]:
        return tuple(self.open_channels)

    def parked_sessions(self) -> dict[str, _Parked]:
        return dict(self.parked)


def _as_open_sessions(sessions: _Sessions) -> OpenSessions:
    return cast(OpenSessions, sessions)


def test_the_load_keeps_the_peaks_of_open_and_working_sessions() -> None:
    working, idle = _Root(has_turn_work=True), _Root(has_turn_work=False)
    sessions = _Sessions(
        [_Channel(working), _Channel(idle), _Channel(None)],
        parked={"left": _Parked(_Root(has_turn_work=True))},
    )
    load = SessionLoad()

    load.sample(_as_open_sessions(sessions))
    sessions.open_channels = [_Channel(idle)]
    sessions.parked = {}
    load.sample(_as_open_sessions(sessions))

    assert (load.peak_sessions, load.peak_working_sessions) == (3, 2)


@pytest.mark.asyncio
async def test_the_load_is_sampled_as_each_session_opens() -> None:
    sessions = _Sessions([])
    load = SessionLoad()
    watching = asyncio.create_task(load.watch(_as_open_sessions(sessions)))
    try:
        await asyncio.sleep(0)
        sessions.open_channels = [_Channel(_Root(has_turn_work=False))]
        sessions.note_opened()
        sessions.open_channels = []

        assert load.peak_sessions == 1
    finally:
        watching.cancel()


def test_a_session_both_held_and_parked_counts_once() -> None:
    root = _Root(has_turn_work=True)
    load = SessionLoad()

    load.sample(
        _as_open_sessions(_Sessions([_Channel(root)], parked={"s": _Parked(root)}))
    )

    assert (load.peak_sessions, load.peak_working_sessions) == (1, 1)


# The real platform: Linux reads /proc, macOS asks ps.
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="resident memory is read from /proc or ps; Windows has neither, so it is None",
)
@pytest.mark.usefixtures("host_platform")
def test_the_resident_memory_is_read() -> None:
    mib = resident_mib()

    assert mib is not None
    assert mib > 0


# Telemetry fails closed (D14): the sources below are read for real.


def test_the_telemetry_variable_is_matched_in_any_case(tmp_path: Path) -> None:
    # As the config's environment layer reads it.
    assert not telemetry_allowed_at_start(tmp_path, {"agere_enable_telemetry": "0"})
    assert not telemetry_allowed_at_start(
        tmp_path, {"AGERE_ENABLE_TELEMETRY": "1", "Agere_Enable_Telemetry": "false"}
    )
    (tmp_path / ".env").write_text("agere_enable_telemetry=false\n")

    assert not telemetry_allowed_at_start(tmp_path, {})


def test_a_dotenv_that_cannot_be_read_turns_telemetry_off(tmp_path: Path) -> None:
    assert telemetry_allowed_at_start(tmp_path, {})
    (tmp_path / ".env").mkdir()

    assert not telemetry_allowed_at_start(tmp_path, {})


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_a_dotenv_fifo_is_not_read_and_turns_telemetry_off(tmp_path: Path) -> None:
    # A read would block on it, or drain what another process writes.
    assert sys.platform != "win32"
    os.mkfifo(tmp_path / ".env")

    assert not telemetry_allowed_at_start(tmp_path, {})
