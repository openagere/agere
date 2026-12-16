"""Performance probes require the POSIX resource module."""

from __future__ import annotations

import sys

if sys.platform == "win32":
    collect_ignore_glob = ["test_perf_*.py"]
