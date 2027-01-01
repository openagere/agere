"""Windows shell results and the lifetime of descendants in the same job."""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
from unittest.mock import Mock

import pytest

pytest.importorskip("agere_local_harness.agere._processes._windows")

from agere_local_harness.agere._processes import _manager
from agere_local_harness.agere._processes._manager import (
    ProcessStartRequest,
    ProcessTerminalSnapshot,
    SessionProcessManager,
)
from agere_local_harness.agere._processes._windows import (
    WindowsTerminal,
    WindowsTerminalBackend,
)
from agere_local_harness.agere._runtime import build_terminal_notification
from agere_local_harness.agere._storage import ManagedProcessV1


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 101])
@pytest.mark.parametrize("shutdown_first", [False, True])
async def test_shell_exit_with_a_live_windows_descendant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    shutdown_first: bool,
) -> None:
    monkeypatch.setattr(_manager, "_READER_DRAIN_TIMEOUT_SECONDS", 0.15)
    shell = Mock()
    shell.isalive.return_value = False
    shell.get_exitstatus.return_value = exit_code
    output = iter(["final diagnostic\n", "last line\n"])
    shell.read.side_effect = lambda **_: next(output, "")
    job = Mock()
    job.active_processes.return_value = 1
    closed = threading.Event()
    job.close.side_effect = closed.set
    terminal = WindowsTerminal(shell, "ConPTY", job)
    backend = WindowsTerminalBackend("git_bash")
    monkeypatch.setattr(backend, "start_terminal", Mock(return_value=terminal))
    events: asyncio.Queue[ProcessTerminalSnapshot] = asyncio.Queue()
    manager = SessionProcessManager(
        session_root=tmp_path, backend=backend, terminal_callback=events.put_nowait
    )
    request = ProcessStartRequest(
        "child", "build", tmp_path, {}, None, "2026-01-01T00:00:00.000Z"
    )
    try:
        await manager.start("start", "a" * 64, request)
        if not exit_code:
            # A successful launcher may intentionally leave a worker running.
            await asyncio.sleep(0.4)
            assert manager.has_live_process("child")
            assert events.empty()
            job.active_processes.return_value = 0
        snapshot = await asyncio.wait_for(events.get(), 3)
        assert snapshot.status == "completed"
        assert snapshot.exit_code == exit_code
        assert not manager.has_live_process("child")
        page, status, code = await manager.output(
            "child", from_end=True, cursor=0, wait_ms=0, max_bytes=1024
        )
        assert (status, code) == ("completed", exit_code)
        assert page.output == b"final diagnostic\nlast line\n"
        if exit_code:
            assert not closed.is_set()
        if not shutdown_first:
            job.active_processes.return_value = 0
            assert await asyncio.to_thread(closed.wait, 3)
    finally:
        await manager.shutdown()
    assert events.empty()
    job.close.assert_called_once()
    job.terminate.assert_not_called()


def test_late_reader_exit_only_ignores_a_closed_loop(tmp_path: Path) -> None:
    loop = asyncio.new_event_loop()
    callback = Mock()
    manager = SessionProcessManager(
        session_root=tmp_path,
        backend=WindowsTerminalBackend("git_bash"),
        terminal_callback=callback,
        loop=loop,
    )
    snapshot = Mock(spec=ProcessTerminalSnapshot)
    try:
        manager._publish_terminal(snapshot)
        loop.run_until_complete(asyncio.sleep(0))
        callback.assert_called_once_with(snapshot)
    finally:
        loop.close()
    manager._publish_terminal(snapshot)
    callback.assert_called_once_with(snapshot)


def test_nonzero_exit_notification_reports_the_command_failure() -> None:
    process = ManagedProcessV1.model_construct(
        process_id="build", status="completed", exit_code=101
    )
    notification = build_terminal_notification(process)
    assert notification.level == "error"
    assert "exited with code 101" in notification.message
    assert notification.source.type == "background_process"
    assert notification.source.exit_code == 101
