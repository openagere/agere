from __future__ import annotations

from collections.abc import Iterator

import pytest

from agere.utils import platform as agere_platform


@pytest.fixture(autouse=True)
def _fresh_version() -> Iterator[None]:
    agere_platform.get_platform_version.cache_clear()
    yield
    agere_platform.get_platform_version.cache_clear()


def test_the_os_version_is_read_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    monkeypatch.setattr(agere_platform, "get_platform_id", lambda: "plan9")

    def release() -> str:
        reads.append("release")
        return "4"

    monkeypatch.setattr(agere_platform.platform, "release", release)

    versions = [agere_platform.get_platform_version() for _ in range(3)]

    assert versions == ["4", "4", "4"]
    assert reads == ["release"]
