"""The live performance probes require POSIX. Report tests run on Windows too."""

from __future__ import annotations

from pathlib import Path

from agere.utils.platform import is_windows

if is_windows():
    collect_ignore = [
        path.name
        for path in Path(__file__).parent.glob("test_perf_*.py")
        if path.name != "test_perf_reports.py"
    ]
