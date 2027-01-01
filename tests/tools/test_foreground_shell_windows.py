"""Windows foreground shells own their descendants even after the shell exits."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from typing import Any, cast

import pytest

from agere_local_harness.agere import _shell_tools
from agere_local_harness.agere._runtime_config import (
    LocalRuntimeAdapterConfig,
    SessionWorkspace,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows process trees")


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_stops_child_holding_pipes_after_shell_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    import _winapi

    # The child inherits the output pipes and outlives the command's leader.
    child = "import time; time.sleep(12)"
    leader = (
        "import subprocess, sys, pathlib; "
        f"p = subprocess.Popen([sys.executable, '-c', {child!r}]); "
        "pathlib.Path('child.tmp').write_text(str(p.pid)); pathlib.Path('child.tmp').rename('child.pid')"
    )
    monkeypatch.setattr(
        _shell_tools, "_shell_argv", lambda *_: [sys.executable, "-c", leader]
    )
    config = LocalRuntimeAdapterConfig(
        command_environment="git_bash", workspace=SessionWorkspace(cwd=tmp_path)
    )
    task = asyncio.create_task(
        _shell_tools.run_bash(
            _shell_tools.BashArgs(command="child", timeout_seconds=10 if cancel else 2),
            config,
        )
    )
    try:
        async with asyncio.timeout(5):
            while not (tmp_path / "child.pid").exists():
                if task.done():
                    await task
                    pytest.fail("shell ended before the child started")
                await asyncio.sleep(0.02)
        pid = int((tmp_path / "child.pid").read_text())
        handle = cast(Any, _winapi).OpenProcess(0x00100000, False, pid)
        try:
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                assert result.timed_out
                assert "was not stopped" not in result.stderr
            assert (
                await asyncio.to_thread(
                    cast(Any, _winapi).WaitForSingleObject, handle, 2000
                )
                == 0
            )
        finally:
            cast(Any, _winapi).CloseHandle(handle)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_job_assignment_failure_never_runs_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _winapi

    from agere_local_harness.agere._processes._windows_job import WindowsJob

    handles: list[int] = []

    def refuse(_job: WindowsJob, pid: int) -> None:
        handles.append(cast(Any, _winapi).OpenProcess(0x00100000, False, pid))
        raise OSError("job assignment failed")

    monkeypatch.setattr(WindowsJob, "adopt", refuse)
    command = "from pathlib import Path; Path('started').touch()"
    monkeypatch.setattr(
        _shell_tools, "_shell_argv", lambda *_: [sys.executable, "-c", command]
    )
    config = LocalRuntimeAdapterConfig(
        command_environment="git_bash", workspace=SessionWorkspace(cwd=tmp_path)
    )
    try:
        with pytest.raises(OSError, match="job assignment failed"):
            await _shell_tools.run_bash(_shell_tools.BashArgs(command="probe"), config)
        assert not (tmp_path / "started").exists()
        assert cast(Any, _winapi).WaitForSingleObject(handles[0], 0) == 0
    finally:
        for handle in handles:
            cast(Any, _winapi).CloseHandle(handle)
