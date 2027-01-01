"""Capture provider request IDs for diagnostics."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

import httpx2

from agere_local_harness.agere._runtime_config import LocalRuntimeAdapterConfig

def response_request_id(response: httpx2.Response) -> str | None:
    """Use the same request identifier for diagnostics and response hooks."""
    return (response.headers.get("x-request-id") or response.headers.get("request-id")
        or response.headers.get("mistral-correlation-id"))


def correlation_hook(
    config: LocalRuntimeAdapterConfig,
) -> Callable[[httpx2.Response], Coroutine[Any, Any, None]]:
    """Build an httpx2 response hook that reports the provider correlation id.

    Fires on every response through the client — streaming and non-streaming
    alike — so ``correlation_id_sink`` sees the id regardless of the call shape.
    """

    async def _capture(response: httpx2.Response) -> None:
        if config.correlation_id_sink is not None:
            config.correlation_id_sink(response_request_id(response))

    return _capture
