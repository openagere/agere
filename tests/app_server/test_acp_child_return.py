"""ACP handoff identity, workspace baseline diff, and review-report parsing."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess

from agere.app_server._acp_children import (
    REVIEW_ROUNDS,
    HandoffFingerprint,
    PlanHandoff,
    ReviewRequest,
    ReviewRound,
    capture_workspace_baseline,
    changed_workspace_paths,
    review_decision,
)


def test_confirmation_binds_the_exact_result_and_inputs() -> None:
    fingerprint = HandoffFingerprint(
        text_digest="digest",
        workspace="workspace",
        git_head="abc123",
        dirty_digests=(("a.py", "v1"),),
    )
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
        replace(grant, fingerprint=replace(fingerprint, git_head="def456")),
        replace(
            grant, fingerprint=replace(fingerprint, dirty_digests=(("a.py", "v2"),))
        ),
        replace(grant, fingerprint=replace(fingerprint, text_digest="changed")),
        replace(grant, plan="revised plan"),
    ):
        assert changed.call_id != grant.call_id


def test_review_round_limit() -> None:
    assert REVIEW_ROUNDS == 2
    assert review_decision(()) == "report"
    assert review_decision((ReviewRound(1, (), ()),)) == "report"
    assert review_decision((ReviewRound(1, ("bug",), ()),)) == "fix"
    assert (
        review_decision((ReviewRound(1, ("bug",), ()), ReviewRound(2, ("bug",), ())))
        == "report"
    )


def test_review_assess_strips_markdown_json_fence(tmp_path: Path) -> None:
    req = ReviewRequest(
        source_turn="t1",
        selection="Implement and review",
        workspace=tmp_path,
        runner=tmp_path / "runner.exe",
        baseline=HandoffFingerprint("digest", str(tmp_path)),
        rounds=(),
    )
    fenced = (
        '```json\n{"verdict":"fail","blocking":["Bug in a.py:1"],"advisory":[]}\n```'
    )
    report, blocking = req.assess(fenced)
    assert blocking is not None
    assert blocking.blocking == ("Bug in a.py:1",)
    assert "Review 1/2 · fail" in report

    clean = '```\n{"verdict":"pass","blocking":[],"advisory":["Nit"]}\n```'
    report_pass, blocking_pass = req.assess(clean)
    assert blocking_pass is None
    assert "Review 1/2 · pass" in report_pass


def test_workspace_baseline_detects_shell_and_untracked_changes(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    tracked = tmp_path / "a.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "a.py"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True
    )

    baseline = capture_workspace_baseline(tmp_path, text_digest="sha256:test")
    assert baseline.git_head is not None
    assert changed_workspace_paths(tmp_path, baseline) == ()

    tracked.write_text("x = 2\n", encoding="utf-8")
    untracked = tmp_path / "new.py"
    untracked.write_text("y = 3\n", encoding="utf-8")
    changed = set(changed_workspace_paths(tmp_path, baseline))
    assert changed == {"a.py", "new.py"}
