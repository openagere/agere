"""The evidence one Turn actually produced, and the references a brief cites.

The model cites a fact as ``E1``; the host resolves ``E1`` to a tool call it
recorded in this Turn, the file that call named and the version the file had
when the evidence was taken. A reference exists only for a call the Turn
really ran and that succeeded, so a fact never rests on a call that failed or
never happened.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path

from agere_local_harness.session_api.app_server.session.models import (
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
)

MAX_FILE_BYTES = 256 * 1024

from agere.app_server._acp_children._brief import EvidenceRef

READ_TOOLS = frozenset({"read_file", "file_system.read_file"})
"""The tools whose result names a file the evidence is taken from."""


@dataclass(frozen=True, slots=True)
class TurnEvidence:
    """The references this Turn's own successful tool calls earned."""

    refs: tuple[EvidenceRef, ...]

    def by_ref(self) -> dict[str, EvidenceRef]:
        return {ref.ref: ref for ref in self.refs}

    def ref_of(self, tool_call_id: str) -> str | None:
        return next(
            (ref.ref for ref in self.refs if ref.tool_call_id == tool_call_id), None
        )


def content_digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def workspace_file(workspace: Path, path: str) -> Path | None:
    """An existing regular file within the workspace, without links."""
    relative = Path(path)
    if (
        not path
        or relative.anchor
        or ".." in relative.parts
        or ":" in path
        or "\x00" in path
    ):
        return None
    try:
        root = workspace.resolve(strict=True)
        candidate = root / relative
        if candidate.resolve(strict=True) != candidate or not candidate.is_file():
            return None
        return candidate
    except (OSError, RuntimeError, ValueError):
        return None


def current_version(workspace: Path, path: str) -> str | None:
    candidate = workspace_file(workspace, path)
    if candidate is None:
        return None
    try:
        with candidate.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except (OSError, RuntimeError, ValueError):
        return None
    return content_digest(data) if len(data) <= MAX_FILE_BYTES else None


def read_content(result: object) -> str | None:
    if not isinstance(result, dict):
        return None
    value = result.get("structured_content", result.get("structuredContent", result))
    if not isinstance(value, dict) or value.get("was_truncated") or value.get("offset"):
        return None
    text = value.get("content")
    return text if isinstance(text, str) else None


def collect_evidence(
    entries: Sequence[object], *, workspace: Path, turn_id: str
) -> TurnEvidence:
    """Bind a completed local read to its original bytes, never a later file."""
    calls: dict[str, ToolCallHistoryEntry] = {}
    refs: list[EvidenceRef] = []
    for entry in entries:
        if not isinstance(entry, (ToolCallHistoryEntry, ToolResultHistoryEntry)):
            continue
        if entry.turn_id != turn_id or entry.generation_status != "complete":
            continue
        if isinstance(entry, ToolCallHistoryEntry):
            if entry.tool_kind == "local" and entry.name in READ_TOOLS:
                calls[entry.tool_call_id] = entry
            continue
        call = calls.pop(entry.tool_call_id, None)
        if (
            call is None
            or entry.error is not None
            or entry.name not in {None, call.name}
        ):
            continue
        path = call.arguments.get("path") if isinstance(call.arguments, dict) else None
        content = read_content(entry.result)
        if not isinstance(path, str) or content is None:
            continue
        version = content_digest(content.encode())
        if current_version(workspace, path) == version:
            refs.append(
                EvidenceRef(
                    ref=f"E{len(refs) + 1}",
                    tool_call_id=call.tool_call_id,
                    entry_id=call.id,
                    path=path,
                    version=version,
                )
            )
    return TurnEvidence(refs=tuple(refs))


__all__ = ["READ_TOOLS", "TurnEvidence", "collect_evidence"]
