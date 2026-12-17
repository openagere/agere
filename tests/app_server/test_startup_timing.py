from __future__ import annotations

import asyncio
import time

import pytest

from agere.app_server._process_services import StartupTiming
from scripts.benchmark_app_server_startup import fixture_request, sample


def test_first_successful_initialize_keeps_process_timing(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    timing = StartupTiming(9.0, "multiplex")
    assert timing.take_ready_properties() == {}
    timing.initialized()
    clock[0] = 20.0
    timing.initialized()
    assert timing.take_ready_properties() == {
        "app_server_entrypoint_to_initialize_ms": 1000,
        "app_server_entrypoint": "multiplex",
    }
    assert timing.take_ready_properties() == {}


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("enabled", "credentials"), [(True, True), (False, True), (True, False)]
)
async def test_real_process_reports_startup_timing_without_exporting_events(
    enabled, credentials
):
    from pathlib import Path

    events = []
    server = await asyncio.start_server(
        lambda r, w: fixture_request(r, w, events), "127.0.0.1", 0
    )
    async with server:
        timings = await sample(
            Path(__file__).resolve().parents[2],
            server.sockets[0].getsockname()[1],
            enabled,
            credentials=credentials,
        )
    assert timings["init_duration_ms"] >= 0
    assert events == []
