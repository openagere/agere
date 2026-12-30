from __future__ import annotations

from pathlib import Path

import pytest

from scripts.refresh_session_api import RUNTIME, SOURCE, differences, refresh


def test_runtime_has_the_current_session_api() -> None:
    assert not differences(SOURCE, RUNTIME), "Run uv run scripts/refresh_session_api.py"


def test_refresh_is_repeatable_and_reports_drift_without_writing(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    refresh(SOURCE, runtime)
    assert not differences(SOURCE, runtime)
    missing = runtime / "session_values.py"
    missing.unlink()
    modified = runtime / "agent_messages.py"
    modified.write_text("changed")
    stale = runtime / "removed.py"
    stale.touch()
    unrelated = runtime / "notes.txt"
    unrelated.touch()
    assert differences(SOURCE, runtime) == [
        Path("agent_messages.py"),
        Path("removed.py"),
        Path("session_values.py"),
    ]
    assert modified.read_text() == "changed"
    refresh(SOURCE, runtime)
    refresh(SOURCE, runtime)
    assert unrelated.exists()
    assert not differences(SOURCE, runtime)
    with pytest.raises(ValueError, match="Missing Session API source"):
        refresh(tmp_path / "missing", runtime)
    assert not differences(SOURCE, runtime)
