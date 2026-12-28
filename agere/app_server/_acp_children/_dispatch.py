"""Dispatching one brief: verify it, ask, re-check, and only then start a child.

The host is the one that decides. A brief whose facts the turn's own tool calls
do not back never leaves; a brief the user has not allowed to share is asked
about first; and a brief whose cited files changed while the question waited is
stale, so it is not sent as if it still held.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from agere.app_server._acp_children._brief import (
    BriefDraft,
    BriefRefused,
    VerifiedBrief,
    verify_brief,
)
from agere.app_server._acp_children._evidence import TurnEvidence
from agere.app_server._acp_children._share import BriefFingerprint, still_current


@dataclass(frozen=True, slots=True)
class ShareRequest:
    provider: str
    workspace: Path
    brief: VerifiedBrief


type AskUser = Callable[[ShareRequest], Awaitable[bool]]
"""Ask the user whether this brief may leave the machine."""

type StartChild = Callable[[str, VerifiedBrief], Awaitable[str]]
"""Start the child with the brief's text; answer the child's Session ID."""


class DispatchOutcome(StrEnum):
    """What came of one dispatch."""

    STARTED = "started"
    REFUSED = "refused"
    """The user declined to share the brief."""
    STALE = "stale"
    """A file the brief cited changed while the question waited."""
    INVALID = "invalid"
    """The brief did not verify against the turn's evidence."""


@dataclass(frozen=True, slots=True)
class DispatchResult:
    outcome: DispatchOutcome
    brief: VerifiedBrief | None = None
    child: str | None = None
    reason: str | None = None


class AcpDispatch:
    """One Session's dispatches: it asks before material leaves the machine."""

    def __init__(
        self, *, workspace: Path, start_child: StartChild, ask_user: AskUser
    ) -> None:
        self._workspace = workspace
        self._start_child = start_child
        self._ask_user = ask_user

    async def dispatch(
        self, *, provider: str, draft: BriefDraft, evidence: TurnEvidence
    ) -> DispatchResult:
        """Verify ``draft``, ask when needed, re-check, then start the child."""
        try:
            brief = verify_brief(draft, evidence.by_ref())
        except BriefRefused as exc:
            return DispatchResult(outcome=DispatchOutcome.INVALID, reason=str(exc))
        fingerprint = BriefFingerprint.of(brief, workspace=str(self._workspace))
        versions = dict(fingerprint.versions)
        if not provider or any(
            not versions.get(path) for path in brief.allowed_followup
        ):
            return DispatchResult(
                outcome=DispatchOutcome.INVALID,
                reason="Follow-up files require verified evidence",
            )
        if not await self._ask_user(ShareRequest(provider, self._workspace, brief)):
            return DispatchResult(
                outcome=DispatchOutcome.REFUSED,
                brief=brief,
                reason="the user declined to share this brief",
            )
        if not await asyncio.to_thread(
            still_current, fingerprint, brief, workspace=self._workspace
        ):
            return DispatchResult(
                outcome=DispatchOutcome.STALE,
                brief=brief,
                reason="a file the brief cited changed while it waited",
            )
        child = await self._start_child(brief.render(), brief)
        return DispatchResult(outcome=DispatchOutcome.STARTED, brief=brief, child=child)


__all__ = ["AcpDispatch", "AskUser", "DispatchOutcome", "DispatchResult", "StartChild"]
