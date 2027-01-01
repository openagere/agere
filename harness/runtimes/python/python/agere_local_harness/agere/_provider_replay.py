"""Private provider fields shared by completion and session import."""

from __future__ import annotations

from pydantic import JsonValue

from agere_local_harness.protocol import RustModelToolCallPart, RustReasoningPart

REASONING_META_KEY = "agere_reasoning_payloads"
TOOL_CALL_META_KEY = "agere_extra_content"


def provider_replay_metadata(part: object) -> dict[str, JsonValue] | None:
    """Copy only the part's scoped provider state, never foreign Runtime IDs."""
    if isinstance(part, RustReasoningPart):
        key = REASONING_META_KEY
    elif isinstance(part, RustModelToolCallPart):
        key = TOOL_CALL_META_KEY
    else:
        return None
    stored = (part.meta or {}).get(key)
    if isinstance(stored, dict) and isinstance(stored.get("scope"), str):
        return {key: stored}
    return None
