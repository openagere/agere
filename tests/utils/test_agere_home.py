from __future__ import annotations

from pathlib import Path

import pytest

from agere.utils.agere_home import get_agere_home


def test_get_agere_home_follows_agere_home_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGERE_HOME", str(tmp_path / "one"))
    first = get_agere_home()
    monkeypatch.setenv("AGERE_HOME", str(tmp_path / "two"))

    assert first == tmp_path.resolve() / "one"
    assert get_agere_home() == tmp_path.resolve() / "two"
