"""Taking an ACP child's result back: plan only, once, across restarts, and
a bounded review.

The committed child result is the only signal to carry on with. A plan-only
command stops at the plan, an already consumed result is refused (also after a
restart), and a review that still blocks after its rounds is reported.
"""

from __future__ import annotations

import pytest

from agere.app_server._acp_children import (
    REVIEW_ROUNDS,
    BriefFingerprint,
    ChildResult,
    HandoffDecision,
    HandoffRefused,
    ParentIntent,
    PlanHandoff,
    ReviewRound,
    review_decision,
    take_result,
)


def _result(
    *,
    status: str = "completed",
    text: str = "第一步改 src/search.ts，第二步补测试。",
    generation: int = 1,
    turn_id: str = "turn-child-1",
) -> ChildResult:
    return ChildResult(
        child_session_id="child-1",
        turn_id=turn_id,
        generation=generation,
        status=status,  # type: ignore[arg-type]
        text=text,
    )


def _intent(**overrides: object) -> ParentIntent:
    values: dict[str, object] = {
        "plan": False,
        "implement": True,
        "approved_plan": _result().text,
        "workspace_current": True,
        "requested_paths": ("src/search.ts",),
        "scope": ("src/search.ts", "tests/search.test.ts"),
    }
    values.update(overrides)
    return ParentIntent(**values)  # type: ignore[arg-type]


def test_plan_only() -> None:
    """*Prepare*: A committed plan result and a ``/agy plan`` intent that also
        says the user wants the change.
    *Do*: Take the result.
    *Assert*: The parent shows the plan and ends; only a non-plan command that
        asks for the change, with a granted scope, continues.
    """
    plan = take_result(_result(), intent=_intent(plan=True))
    assert plan.decision is HandoffDecision.SHOW_PLAN
    assert plan.text.startswith("第一步改 src/search.ts")
    assert plan.reason == "the command asked for a plan only"

    asked = take_result(_result(), intent=_intent(implement=True))
    assert asked.decision is HandoffDecision.CONTINUE

    with pytest.raises(HandoffRefused, match="cancelled"):
        take_result(_result(), intent=_intent(cancelled=True))
    for intent in (
        _intent(implement=False),
        _intent(scope=()),
        _intent(requested_paths=("other.ts",)),
        _intent(workspace_current=False),
        _intent(approved_plan="different"),
    ):
        stopped = take_result(_result(), intent=intent)
        assert stopped.decision is HandoffDecision.SHOW_PLAN
    for result in (
        _result(status="failed"),
        _result(status="cancelled"),
        _result(text="   "),
    ):
        with pytest.raises(HandoffRefused):
            take_result(result, intent=_intent())


def test_confirmation_binds_the_exact_result_and_inputs() -> None:
    from dataclasses import replace

    fingerprint = BriefFingerprint("digest", (("a", "v1"),), "workspace")
    grant = PlanHandoff(
        "root",
        "lead-1",
        "child",
        "child:turn:1",
        "plugin:agent",
        "revision",
        fingerprint,
        "plan",
    )
    assert grant.call_id == replace(grant).call_id
    for changed in (
        replace(grant, session_id="fork"),
        replace(grant, turn_id="lead-2"),
        replace(grant, child_id="another"),
        replace(grant, child_turn="child:turn:2"),
        replace(grant, command_id="another:agent"),
        replace(grant, revision="changed"),
        replace(grant, fingerprint=replace(fingerprint, workspace="other")),
        replace(grant, fingerprint=replace(fingerprint, versions=(("a", "v2"),))),
        replace(grant, fingerprint=replace(fingerprint, text_digest="changed")),
        replace(grant, plan="revised plan"),
    ):
        assert changed.call_id != grant.call_id


def test_stale_generation_is_refused() -> None:
    with pytest.raises(HandoffRefused, match="did not wait for|the parent waited"):
        take_result(_result(generation=1), intent=_intent(), expected_generation=2)


def test_review_limit() -> None:
    """*Prepare*: Read-only reviews that keep finding a blocking issue.
    *Do*: Ask after each round whether to fix and review again.
    *Assert*: At most two rounds run; the second blocking round is reported,
        a clean round ends the review, and findings are blocking vs advisory.
    """
    clean = ReviewRound(round=1, blocking=(), advisory=("命名可更清楚",))
    assert review_decision([clean]) == "report"

    first = ReviewRound(round=1, blocking=("清空后仍显示旧结果",))
    second = ReviewRound(round=2, blocking=("回归用例未覆盖 B",))
    assert review_decision([first]) == "fix"
    assert review_decision([first, second]) == "report"
    assert REVIEW_ROUNDS == 2
    assert second.advisory == ()
    assert first.blocking != first.advisory
