"""Taking an ACP child's result back: whether the parent may act on it.

The child Turn's committed result is the only signal to carry on with. It is
taken once: a result already consumed, or one whose generation the parent did
not wait for, is refused. ``/agy plan`` shows the plan and ends; implementation
needs the user's explicit intent and stays inside the scope the grant names.
A review that still blocks after its rounds is reported, never looped.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
import json
from typing import Any, Literal

REVIEW_ROUNDS = 2
"""How many fix-and-review rounds run before what still blocks is reported."""


class HandoffRefused(ValueError):
    """A result the parent may not act on, and why."""


class HandoffDecision(StrEnum):
    """What the parent does with a committed child result."""

    CONTINUE = "continue"
    """Carry on and implement, inside the granted scope."""
    SHOW_PLAN = "show_plan"
    """Show the plan and end: a plan-only command, or no leave to implement."""


@dataclass(frozen=True, slots=True)
class ChildResult:
    """The child Turn's committed result, as the host reads it."""

    child_session_id: str
    turn_id: str
    generation: int
    status: Literal["completed", "failed", "cancelled"]
    text: str

    @property
    def key(self) -> str:
        return json.dumps(
            [self.child_session_id, self.turn_id, self.generation],
            separators=(",", ":"),
        )


@dataclass(frozen=True, slots=True)
class ParentIntent:
    """What the user asked for, and what they allowed."""

    plan: bool
    """The command was ``/agy plan``: plan only, whatever the text says."""
    implement: bool
    """The user asked for the change itself, not only for a plan."""
    scope: tuple[str, ...]
    """The paths the user's grant names."""
    approved_plan: str | None = None
    requested_paths: tuple[str, ...] = ()
    cancelled: bool = False
    workspace_current: bool = False


@dataclass(frozen=True, slots=True)
class Handoff:
    decision: HandoffDecision
    text: str
    reason: str


def take_result(
    result: ChildResult, *, intent: ParentIntent, expected_generation: int | None = None
) -> Handoff:
    """Decide what the parent does with ``result``, once it is committed.

    A failed, cancelled or empty result stops the parent: there is nothing to
    carry on with. A plan-only command, or one without the user's leave to
    implement, shows the plan and ends.
    """
    if expected_generation is not None and result.generation != expected_generation:
        raise HandoffRefused(
            f"Result of generation {result.generation} is not the"
            f" generation {expected_generation} the parent waited for"
        )
    if intent.cancelled:
        raise HandoffRefused("The parent cancelled this delegation")
    if result.status != "completed":
        raise HandoffRefused(
            f"The child Turn ended {result.status}; there is nothing to carry on with"
        )
    if not result.text.strip():
        raise HandoffRefused("The child Turn answered nothing to carry on with")
    if intent.plan:
        return Handoff(
            decision=HandoffDecision.SHOW_PLAN,
            text=result.text,
            reason="the command asked for a plan only",
        )
    if not intent.implement:
        return Handoff(
            decision=HandoffDecision.SHOW_PLAN,
            text=result.text,
            reason="the user did not ask for the change itself",
        )
    if (
        not intent.workspace_current
        or intent.approved_plan != result.text
        or not intent.requested_paths
        or not set(intent.requested_paths).issubset(intent.scope)
    ):
        return Handoff(
            HandoffDecision.SHOW_PLAN,
            result.text,
            "the implementation requires confirmation against this plan and workspace",
        )
    return Handoff(
        decision=HandoffDecision.CONTINUE,
        text=result.text,
        reason="the user asked for the change, inside the granted scope",
    )


@dataclass
class ResultLedger:
    """The results a Session has consumed, kept across restarts.

    A committed result the ledger has not consumed may still be taken once; one
    it consumed never is again, so a restart cannot replay the same answer.
    """

    consumed: set[str] = field(default_factory=set)

    def take(self, result: ChildResult) -> ChildResult:
        """Consume ``result`` once, or refuse a second time."""
        if (
            result.key in self.consumed
            or f"{result.child_session_id}:{result.turn_id}" in self.consumed
        ):
            raise HandoffRefused(
                f"Result {result.key} was already consumed; it is not replayed"
            )
        self.consumed.add(result.key)
        return result

    def to_json(self) -> str:
        return json.dumps({"consumed": sorted(self.consumed)})

    @classmethod
    def from_json(cls, payload: str) -> ResultLedger:
        data: dict[str, Any] = json.loads(payload)
        return cls(consumed=set(data.get("consumed", [])))


@dataclass(frozen=True, slots=True)
class ReviewRound:
    """One read-only review of the change, and what it found."""

    round: int
    blocking: tuple[str, ...] = ()
    advisory: tuple[str, ...] = ()


def review_decision(rounds: Sequence[ReviewRound]) -> Literal["fix", "report"]:
    """Whether to fix and review again, or report what still blocks.

    A clean round ends the review. A blocking round is fixed and reviewed
    again, at most ``REVIEW_ROUNDS`` times; after that what still blocks is
    reported to the user instead of looping.
    """
    if not rounds:
        return "report"
    last = rounds[-1]
    if not last.blocking:
        return "report"
    return "fix" if len(rounds) < REVIEW_ROUNDS else "report"


__all__ = [
    "REVIEW_ROUNDS",
    "ChildResult",
    "Handoff",
    "HandoffDecision",
    "HandoffRefused",
    "ParentIntent",
    "ResultLedger",
    "ReviewRound",
    "review_decision",
    "take_result",
]
