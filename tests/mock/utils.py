from __future__ import annotations

from collections.abc import AsyncGenerator

from agere.core.types import ToolStreamEvent
from agere_local_harness.agere import UtilityReply
from agere_local_harness.protocol import RustTokenUsage


def utility_reply(text: str = "Hello!") -> UtilityReply:
    return UtilityReply(
        text=text,
        usage=RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        finish_reason="stop",
    )


async def collect_result[T](gen: AsyncGenerator[ToolStreamEvent | T]) -> T:
    result = None
    async for item in gen:
        if not isinstance(item, ToolStreamEvent):
            result = item
    if result is None:
        raise RuntimeError("Generator did not yield a result")
    return result
