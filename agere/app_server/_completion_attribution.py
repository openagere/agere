"""Late-bound request attribution and prompt-cache affinity holders for runtime requests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

type CompletionAttributionSource = Callable[
    [Literal["agent", "compaction", "classify"], int], dict[str, str]
]
type CompletionAffinitySource = Callable[[], str | None]


class CompletionAttributionHolder:
    """Optional late-bound per-request metadata provider for Harness requests."""

    __slots__ = ("_source",)

    def __init__(self) -> None:
        self._source: CompletionAttributionSource | None = None

    def bind(self, source: CompletionAttributionSource) -> None:
        self._source = source

    def metadata(
        self, purpose: Literal["agent", "compaction", "classify"], iteration: int
    ) -> dict[str, str]:
        if self._source is None:
            return {}
        return self._source(purpose, iteration)


class CompletionAffinityHolder:
    """One derivation's late-bound cache-routing identity."""

    __slots__ = ("_source",)

    def __init__(self) -> None:
        self._source: CompletionAffinitySource | None = None

    def bind(self, source: CompletionAffinitySource) -> None:
        self._source = source

    def affinity_id(self) -> str | None:
        if self._source is None:
            return None
        return self._source()


__all__ = [
    "CompletionAffinityHolder",
    "CompletionAffinitySource",
    "CompletionAttributionHolder",
    "CompletionAttributionSource",
]
