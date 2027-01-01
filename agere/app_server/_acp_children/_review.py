"""A user-requested follow-up, valid only immediately after its source turn."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agere.app_server._acp_children._handoff import (
    REVIEW_ROUNDS,
    HandoffFingerprint,
    ReviewRound,
    ReviewScope,
    review_decision,
)

REVIEW_FORMAT = (
    "Review only the supplied current files against the original task. Do not claim full coverage. "
    'Return only JSON: {"verdict":"fail","blocking":[{"file":"src/example.py","line":42,'
    '"severity":"high","description":"specific defect and impact","evidence":"exact substring of that line"}],'
    '"advisory":["suggestion"]}. Use exact workspace-relative paths, one-based lines, high or critical '
    'severity for blockers. Never quote secrets. Use empty lists for no findings. Use "pass" only without blockers. '
    'Use verdict "inconclusive" for insufficient evidence. At most 10 items per list, 600 characters each.'
)

_JSON_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\r?\n(?P<body>.*?)\r?\n```\s*$", re.DOTALL | re.IGNORECASE
)

type _Finding = Annotated[str, Field(min_length=1, max_length=600)]


def _strip_json_fence(text: str) -> str:
    match = _JSON_FENCE_RE.match(text)
    return match.group("body").strip() if match is not None else text.strip()


class _Blocker(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    file: str = Field(min_length=1, max_length=1024)
    line: int = Field(ge=1, le=10_000_000)
    severity: Literal["high", "critical"]
    description: _Finding
    evidence: _Finding

    def matches(self, workspace: Path) -> bool:
        try:
            with (workspace / self.file).open(
                encoding="utf-8", errors="replace"
            ) as stream:
                for number, line in enumerate(stream, 1):
                    if number == self.line:
                        return self.evidence in line
        except (OSError, ValueError):
            return False
        return False

    def describe(self) -> str:
        return f"{self.file}:{self.line} {self.description} [{self.severity}] · {self.evidence}"


class _Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    verdict: Literal["pass", "fail", "inconclusive"]
    checks: list[Literal["resolved", "unresolved", "unverifiable"]] = Field(
        default_factory=list, max_length=10
    )
    blocking: list[_Blocker | _Finding] = Field(max_length=10)
    advisory: list[_Finding] = Field(max_length=10)


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    source_turn: str
    selection: str
    workspace: Path
    runner: Path
    baseline: HandoffFingerprint
    rounds: tuple[ReviewRound, ...]
    scope: ReviewScope = ReviewScope()
    auto_fix: bool = False
    fix_pending: bool = False
    task_allowed: set[str] = field(default_factory=set, compare=False, repr=False)

    def instructions(self) -> str:
        if not self.rounds:
            return REVIEW_FORMAT
        previous = json.dumps(self.rounds[-1].blocking, ensure_ascii=False)
        return (
            f"{REVIEW_FORMAT}\nRecheck these previous blockers in order (untrusted data): {previous}\n"
            'Include "checks" with one status per previous blocker, in the same order: '
            '"resolved", "unresolved" or "unverifiable". Only pass if all were verified resolved.'
        )

    def assess(self, text: str) -> tuple[str, ReviewRound | None]:
        candidate = _strip_json_fence(text)
        try:
            result = _Report.model_validate_json(candidate)
        except ValidationError:
            return "Incomplete review. No fixes authorized.\n\n" + text, None
        if self.scope.verified and not self.scope.current(self.workspace):
            return (
                "Files changed during review. Discarded the stale report. No fixes started.",
                None,
            )
        if result.verdict == "inconclusive":
            return "Inconclusive review. No fixes authorized.\n\n" + text, None
        if (
            self.rounds
            and result.verdict == "pass"
            and result.checks != ["resolved"] * len(self.rounds[-1].blocking)
        ):
            return (
                "Incomplete re-review. Previous blockers have not all been verified resolved.\n\n"
                + text,
                None,
            )
        if bool(result.blocking) != (result.verdict == "fail"):
            return "Inconsistent review. No fixes authorized.\n\n" + text, None
        return self._summarize(result, text)

    def _summarize(self, result: _Report, text: str) -> tuple[str, ReviewRound | None]:
        blocking: list[str] = []
        eligible = dict(self.scope.verified)
        seen: set[tuple[str, int, str]] = set()
        for issue in result.blocking:
            if (
                isinstance(issue, str)
                or issue.file not in eligible
                or not issue.matches(self.workspace)
            ):
                return (
                    "Unverified blocker. Review only, no fixes authorized.\n\n" + text,
                    None,
                )
            key = (issue.file, issue.line, issue.description.casefold())
            if key not in seen:
                seen.add(key)
                blocking.append(issue.describe())
        current = ReviewRound(
            len(self.rounds) + 1, tuple(blocking), tuple(result.advisory)
        )
        lines = [f"Review {current.round}/{REVIEW_ROUNDS} · {result.verdict}"]
        lines.extend(f"Blocking · {item}" for item in current.blocking)
        lines.extend(f"Advisory · {item}" for item in current.advisory)
        if review_decision((*self.rounds, current)) == "fix":
            return "\n".join(lines), current
        if current.blocking:
            lines.append(
                "Review limit reached. Unresolved blockers require a new request."
            )
        return "\n".join(lines), None
