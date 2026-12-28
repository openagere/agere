"""Whether a brief may leave the machine, and whether it still holds.

Sending a brief to an external adapter is an outbound share: it is granted for
one receiver, one purpose, one workspace, one follow-up scope and one brief
text, and a grant covers only exactly that. Anything else asks the user again.
While the question waits, a file the brief cited may change: the brief is then
stale and is verified again instead of being sent as if it still held.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
import hashlib
from pathlib import Path

from agere.app_server._acp_children._brief import VerifiedBrief
from agere.app_server._acp_children._evidence import current_version


class ShareDecision(StrEnum):
    """What the host may do with a brief right now."""

    ALLOWED = "allowed"
    """An existing grant covers exactly this brief."""
    ASK = "ask"
    """No grant covers it: the user is asked before anything leaves."""
    REFUSED = "refused"
    """The brief may not leave at all."""


@dataclass(frozen=True, slots=True)
class ShareGrant:
    """One approval to send a brief to a receiver.

    Single-use by default: it names the receiver, the purpose, the workspace,
    the follow-up scope and the brief text it was given for.
    """

    provider: str
    purpose: str
    workspace: str
    allowed_followup: tuple[str, ...]
    text_digest: str


@dataclass(frozen=True, slots=True)
class BriefFingerprint:
    """What a brief was verified against; a change makes it stale."""

    text_digest: str
    versions: tuple[tuple[str, str | None], ...]
    workspace: str

    @classmethod
    def of(cls, brief: VerifiedBrief, *, workspace: str) -> BriefFingerprint:
        return cls(
            text_digest=text_digest(brief),
            versions=tuple(
                (fact.evidence.path, fact.evidence.version)
                for fact in brief.facts
                if fact.evidence.path is not None
            ),
            workspace=workspace,
        )


def text_digest(brief: VerifiedBrief) -> str:
    """The digest of the brief's text, which is what a grant is given for."""
    return f"sha256:{hashlib.sha256(brief.render().encode()).hexdigest()}"


def share_decision(
    brief: VerifiedBrief,
    *,
    provider: str,
    workspace: str,
    grants: Sequence[ShareGrant],
    shared_before: bool = False,
) -> ShareDecision:
    """Whether an existing grant covers this brief, or the user is asked.

    ``shared_before`` says this Session already had the user's leave to send
    the same material to this receiver: only then is a brief the user has not
    seen sent without asking again.
    """
    if not shared_before:
        return ShareDecision.ASK
    digest = text_digest(brief)
    covered = any(
        grant.provider == provider
        and grant.purpose == brief.purpose
        and grant.workspace == workspace
        and grant.allowed_followup == brief.allowed_followup
        and grant.text_digest == digest
        for grant in grants
    )
    return ShareDecision.ALLOWED if covered else ShareDecision.ASK


def still_current(
    fingerprint: BriefFingerprint, brief: VerifiedBrief, *, workspace: Path
) -> bool:
    """Whether the brief still holds the versions it was verified against."""
    if BriefFingerprint.of(brief, workspace=str(workspace)) != fingerprint:
        return False
    return all(
        version is not None and current_version(workspace, path) == version
        for path, version in fingerprint.versions
    )


__all__ = [
    "BriefFingerprint",
    "ShareDecision",
    "ShareGrant",
    "share_decision",
    "still_current",
    "text_digest",
]
