"""A user-requested follow-up, valid only immediately after its source turn."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agere.app_server._acp_children._handoff import (
    REVIEW_ROUNDS,
    HandoffFingerprint,
    ReviewRound,
    review_decision,
)

REVIEW_FORMAT = (
    "Review only the supplied current files against the original task. Do not claim full coverage. "
    'Return only JSON with this shape: {"verdict":"fail","blocking":["specific defect with location"],'
    '"advisory":["suggestion"]}. Use empty lists where appropriate. Use "pass" only when there are no blockers. '
    "Report insufficient evidence explicitly. At most 10 items per list, 600 characters each."
)

_JSON_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\r?\n(?P<body>.*?)\r?\n```\s*$", re.DOTALL | re.IGNORECASE
)

type _Finding = Annotated[str, Field(min_length=1, max_length=600)]


def _strip_json_fence(text: str) -> str:
    match = _JSON_FENCE_RE.match(text)
    return match.group("body").strip() if match is not None else text.strip()


class _Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    verdict: Literal["pass", "fail"]
    blocking: list[_Finding] = Field(max_length=10)
    advisory: list[_Finding] = Field(max_length=10)


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    source_turn: str
    selection: str
    workspace: Path
    runner: Path
    baseline: HandoffFingerprint
    rounds: tuple[ReviewRound, ...]

    def assess(self, text: str) -> tuple[str, ReviewRound | None]:
        candidate = _strip_json_fence(text)
        try:
            result = _Report.model_validate_json(candidate)
        except ValidationError:
            return "Incomplete review. No fixes authorized.\n\n" + text, None
        if bool(result.blocking) != (result.verdict == "fail"):
            return "Inconsistent review. No fixes authorized.\n\n" + text, None
        current = ReviewRound(
            len(self.rounds) + 1, tuple(result.blocking), tuple(result.advisory)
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
