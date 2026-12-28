"""The handoff brief: what Agere verified before an ACP child is asked anything.

The model proposes the brief from its own exploration; the host fills in the
identity of every piece of evidence from the tool calls it actually ran, and
refuses a brief whose facts cite something it never recorded. A claim the host
cannot tie to a record is not evidence: it stays a hypothesis for the child to
check, and a brief with no verified fact is refused rather than sent.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Purpose = Literal["plan", "review"]

_PURPOSE_ORDER: Mapping[str, str] = {
    "plan": "请只读规划。Agere 负责复现、修改和验证。",
    "review": "请只读审查。Agere 负责修改与验证。",
}


class BriefRefused(ValueError):
    """A brief the host will not send, and why."""


class FactDraft(BaseModel):
    """One fact the model proposes, citing a reference it saw in this turn."""

    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=1)
    claim: str = Field(min_length=1)


class BriefDraft(BaseModel):
    """The brief the model submits at the end of its exploration."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    task: str = Field(min_length=1)
    purpose: Purpose
    constraints: list[str] = Field(default_factory=list)
    project: list[str] = Field(default_factory=list)
    facts: list[FactDraft] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    allowed_followup: list[str] = Field(default_factory=list, alias="allowedFollowup")
    acceptance: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """One piece of evidence the host recorded from a real tool call."""

    ref: str
    tool_call_id: str
    entry_id: str
    """The public history entry the call and its result were recorded in."""
    path: str | None
    version: str | None
    """The file's content digest when the evidence was taken."""


@dataclass(frozen=True, slots=True)
class VerifiedFact:
    """A fact whose reference the host matched to its own record."""

    ref: str
    claim: str
    evidence: EvidenceRef


@dataclass(frozen=True, slots=True)
class VerifiedBrief:
    """The brief the host will send: the model's text, the host's identities."""

    task: str
    purpose: Purpose
    constraints: tuple[str, ...]
    project: tuple[str, ...]
    facts: tuple[VerifiedFact, ...]
    hypotheses: tuple[str, ...]
    questions: tuple[str, ...]
    allowed_followup: tuple[str, ...]
    acceptance: tuple[str, ...]

    def render(self) -> str:
        """The brief as the stable prompt text the child is asked with."""
        lines = [
            f"用户任务   {self.task}",
            f"本次分工   {_PURPOSE_ORDER[self.purpose]}",
        ]
        if self.project:
            lines.append(f"项目背景   {'；'.join(self.project)}")
        if self.constraints:
            lines.append(f"约束       {'；'.join(self.constraints)}")
        if self.facts:
            first, *rest = self.facts
            lines.append(f"已查事实   {first.ref}  {first.claim}")
            lines.extend(f"           {fact.ref}  {fact.claim}" for fact in rest)
        if self.hypotheses:
            lines.append(f"待证假设   {'；'.join(self.hypotheses)}")
        if self.allowed_followup:
            lines.append(f"补查范围   {'、'.join(self.allowed_followup)}")
        if self.questions:
            lines.append(f"请求判断   {'；'.join(self.questions)}")
        if self.acceptance:
            lines.append(f"验收条件   {'；'.join(self.acceptance)}")
        return "\n".join(lines)


def verify_brief(
    draft: BriefDraft, evidence: Mapping[str, EvidenceRef]
) -> VerifiedBrief:
    """The brief with the host's own evidence identities, or a refusal.

    Every fact must name a reference the host recorded in this turn: a claim
    citing nothing, or citing a reference the host never recorded, is refused
    rather than sent as if it were checked.
    """
    facts: list[VerifiedFact] = []
    seen: set[str] = set()
    for fact in draft.facts:
        if fact.ref in seen:
            raise BriefRefused(f"Fact reference {fact.ref!r} is used twice")
        seen.add(fact.ref)
        record = evidence.get(fact.ref)
        if record is None:
            raise BriefRefused(
                f"Fact {fact.ref!r} cites a reference this turn never recorded"
            )
        facts.append(VerifiedFact(ref=fact.ref, claim=fact.claim, evidence=record))
    if not facts:
        raise BriefRefused(
            "A brief needs at least one fact the host recorded; nothing was checked"
        )
    return VerifiedBrief(
        task=draft.task,
        purpose=draft.purpose,
        constraints=tuple(draft.constraints),
        project=tuple(draft.project),
        facts=tuple(facts),
        hypotheses=tuple(draft.hypotheses),
        questions=tuple(draft.questions),
        allowed_followup=tuple(draft.allowed_followup),
        acceptance=tuple(draft.acceptance),
    )


def allowed_followup_paths(brief: VerifiedBrief) -> tuple[str, ...]:
    """The paths the child may read beyond what the brief already carries."""
    return tuple(path for path in brief.allowed_followup if path.strip())


__all__ = [
    "BriefDraft",
    "BriefRefused",
    "EvidenceRef",
    "FactDraft",
    "Purpose",
    "VerifiedBrief",
    "VerifiedFact",
    "allowed_followup_paths",
    "verify_brief",
]
