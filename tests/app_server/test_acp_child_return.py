"""ACP handoff identity, workspace baseline diff, and review-report parsing."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess

import pytest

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
        replace(grant, runner=Path("replacement")),
        replace(grant, fingerprint=replace(fingerprint, index_digest="new index")),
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
    assert blocking is None
    assert "Unverified blocker" in report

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


def _init_repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    for key, value in (("user.email", "test@example.com"), ("user.name", "Test")):
        subprocess.run(
            ["git", "config", key, value], cwd=tmp_path, check=True, capture_output=True
        )
    tracked = tmp_path / "a.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "a.py"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True
    )
    return tracked


def test_approval_detects_replaced_index_entry_with_unchanged_status(
    tmp_path: Path,
) -> None:
    tracked = _init_repo(tmp_path)

    def stage(text: str) -> None:
        tracked.write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "a.py"], cwd=tmp_path, check=True)
        tracked.write_text("working copy\n", encoding="utf-8")

    stage("first staged value\n")
    approved = capture_workspace_baseline(tmp_path, text_digest="task")
    assert approved.matches_workspace(tmp_path)
    stage("second staged value\n")
    assert not approved.matches_workspace(tmp_path)
    # The index invalidates approval, but it is not evidence of a task write.
    assert changed_workspace_paths(tmp_path, approved) == ()


def test_empty_file_staging_invalidates_intent_to_add_approval(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    empty = tmp_path / "__init__.py"
    empty.touch()
    subprocess.run(["git", "add", "-N", empty.name], cwd=tmp_path, check=True)
    intent = capture_workspace_baseline(tmp_path, text_digest="task")
    assert intent.matches_workspace(tmp_path)
    subprocess.run(["git", "add", empty.name], cwd=tmp_path, check=True)
    staged = capture_workspace_baseline(tmp_path, text_digest="task")
    assert staged.dirty_digests == intent.dirty_digests
    assert not intent.matches_workspace(tmp_path)
    assert staged.matches_workspace(tmp_path)
    assert changed_workspace_paths(tmp_path, intent) == ()


def test_approval_tracks_only_the_workspace_index(tmp_path: Path) -> None:
    tracked = _init_repo(tmp_path)
    workspace = tmp_path / "nested"
    workspace.mkdir()
    local = workspace / "说明.txt"
    local.write_text("new", encoding="utf-8")
    approved = capture_workspace_baseline(workspace, text_digest="task")
    tracked.write_text("outside", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=tmp_path, check=True)
    assert approved.matches_workspace(workspace)
    subprocess.run(["git", "add", local.name], cwd=workspace, check=True)
    assert not approved.matches_workspace(workspace)


def test_review_uses_post_implementation_index_and_rechecks_before_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server._acp_children import _handoff

    tracked = _init_repo(tmp_path)
    baseline = capture_workspace_baseline(tmp_path, text_digest="task")
    tracked.write_text("implemented", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=tmp_path, check=True)
    write = _handoff.TaskWrite.from_result(
        "write_file", {"path": "a.py", "content": "implemented"}, None
    )
    assert write is not None
    scope = _handoff.review_scope(tmp_path, baseline, _handoff.ReviewScope(), (write,))
    assert scope.index_digest != baseline.index_digest
    assert scope.current(tmp_path)

    # No content changed, but the staged executable bit is part of approval.
    subprocess.run(
        ["git", "update-index", "--chmod=+x", "a.py"], cwd=tmp_path, check=True
    )
    assert not scope.current(tmp_path)
    subprocess.run(
        ["git", "update-index", "--chmod=-x", "a.py"], cwd=tmp_path, check=True
    )
    assert scope.current(tmp_path)
    monkeypatch.setattr(_handoff, "_index_digest", lambda _: None)
    assert not scope.current(tmp_path)
    assert not _handoff.review_scope(tmp_path, baseline, scope, (write,)).verified
    assert not capture_workspace_baseline(tmp_path, text_digest="task").reliable


def test_workspace_baseline_ignores_prior_dirt_and_sees_new_untracked_files(
    tmp_path: Path,
) -> None:
    tracked = _init_repo(tmp_path)
    # A dirty file and an untracked directory exist before the handoff.
    tracked.write_text("x = 2\n", encoding="utf-8")
    nested = tmp_path / "newdir"
    nested.mkdir()
    (nested / "existing.txt").write_text("1\n", encoding="utf-8")
    baseline = capture_workspace_baseline(tmp_path, text_digest="sha256:test")
    assert changed_workspace_paths(tmp_path, baseline) == ()

    # The native model adds a file inside that already-untracked directory.
    (nested / "added.txt").write_text("2\n", encoding="utf-8")
    assert set(changed_workspace_paths(tmp_path, baseline)) == {"newdir/added.txt"}

    # A file the baseline already knew, touched again, is this round's work.
    tracked.write_text("x = 3\n", encoding="utf-8")
    assert set(changed_workspace_paths(tmp_path, baseline)) == {
        "a.py",
        "newdir/added.txt",
    }


def test_workspace_baseline_keeps_non_ascii_paths(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    baseline = capture_workspace_baseline(tmp_path, text_digest="sha256:test")
    named = tmp_path / "中文笔记.txt"
    named.write_text("内容\n", encoding="utf-8")
    assert set(changed_workspace_paths(tmp_path, baseline)) == {"中文笔记.txt"}


def test_workspace_baseline_tracks_subdirectory_restores_and_deletions(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    sub = tmp_path / "sub"
    sub.mkdir()
    tracked = sub / "tracked.txt"
    tracked.write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "subdir"], cwd=tmp_path, check=True, capture_output=True
    )
    tracked.write_text("dirty\n", encoding="utf-8")
    extra = sub / "new file.txt"
    extra.write_text("extra", encoding="utf-8")
    baseline = capture_workspace_baseline(sub, text_digest="test")
    tracked.write_text("updated\n", encoding="utf-8")
    (tmp_path / "outside.txt").touch()
    assert changed_workspace_paths(sub, baseline) == ("tracked.txt",)
    tracked.write_text("original\n", encoding="utf-8")
    extra.unlink()
    assert set(changed_workspace_paths(sub, baseline)) == {
        "tracked.txt",
        "new file.txt",
    }


def test_workspace_baseline_hashes_large_files_with_preserved_mtime(
    tmp_path: Path,
) -> None:
    import os

    _init_repo(tmp_path)
    large = tmp_path / "large"
    large.write_bytes(b"a" * 300000)
    stat = large.stat()
    baseline = capture_workspace_baseline(tmp_path, text_digest="test")
    large.write_bytes(b"b" * 300000)
    os.utime(large, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert changed_workspace_paths(tmp_path, baseline) == ("large",)


def test_status_uses_nul_delimited_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agere.app_server._acp_children import _handoff

    names = ['a"b', "back\\slash", "line\nbreak", " -> ", " leading "]

    def git(_workspace: Path, args: tuple[str, ...]) -> str:
        if args[0] == "rev-parse":
            return "sub/\n"
        assert "-z" in args and "--no-renames" in args
        return "".join(f"?? sub/{name}\0" for name in names)

    monkeypatch.setattr(_handoff, "_run_git", git)
    assert _handoff._status_paths(tmp_path) == set(names)


def test_file_digest_treats_directory_as_nonfile_without_false_change(
    tmp_path: Path,
) -> None:
    from agere.app_server._acp_children._handoff import (
        HandoffFingerprint,
        _file_digest,
        changed_workspace_paths,
    )

    _init_repo(tmp_path)
    sub = tmp_path / "submodule"
    sub.mkdir()
    assert _file_digest(tmp_path, "submodule") == "nonfile"
    baseline = HandoffFingerprint(
        text_digest="sha256:test",
        workspace=str(tmp_path),
        git_head=None,
        dirty_digests=(("submodule", "nonfile"),),
    )
    assert changed_workspace_paths(tmp_path, baseline) == ()


def test_unborn_repository_detects_first_commit(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    baseline = capture_workspace_baseline(tmp_path, text_digest="first")
    _init_repo(tmp_path)
    assert changed_workspace_paths(tmp_path, baseline) == ("a.py",)


def test_re_review_requires_explicit_resolution_for_every_blocker(
    tmp_path: Path,
) -> None:
    request = ReviewRequest(
        "turn",
        "review",
        tmp_path,
        tmp_path / "runner",
        HandoffFingerprint("digest", str(tmp_path)),
        (ReviewRound(1, ("first", "second")),),
    )
    assert "first" in request.instructions()
    report = '{"verdict":"pass","blocking":[],"advisory":[],"checks":%s}'
    for checks in (
        "[]",
        '["resolved"]',
        '["resolved","unverifiable"]',
        '["unresolved","resolved"]',
    ):
        message, fix = request.assess(report % checks)
        assert "Incomplete re-review" in message and fix is None
    assert "Review 2/2 · pass" in request.assess(report % '["resolved","resolved"]')[0]
    initial = replace(request, rounds=(), auto_fix=True)
    for invalid in (
        "not JSON",
        '{"verdict":"inconclusive","blocking":[],"advisory":[]}',
        '{"verdict":"fail","blocking":[],"advisory":[]}',
    ):
        assert initial.assess(invalid)[1] is None


def test_review_only_trusts_task_writes_with_current_evidence(tmp_path: Path) -> None:
    import json

    from agere.app_server._acp_children._handoff import (
        ReviewScope,
        TaskWrite,
        review_scope,
    )

    tracked = _init_repo(tmp_path)
    baseline = capture_workspace_baseline(tmp_path, text_digest="task")
    tracked.write_text("return 42\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("outside", encoding="utf-8")
    assert not baseline.matches_workspace(tmp_path)
    assert not review_scope(tmp_path, baseline, ReviewScope(), ()).verified
    write = TaskWrite.from_result(
        "write_file", {"path": "a.py", "content": "return 42\n"}, None
    )
    assert write is not None
    writes = tuple(
        replace(write, path=name) for name in ("a.py", str(tracked), "../x", "./a.py")
    )
    scope = review_scope(tmp_path, baseline, ReviewScope(), writes)
    assert scope.paths == ("a.py",)
    req = ReviewRequest(
        "turn",
        "auto",
        tmp_path,
        tmp_path / "runner",
        baseline,
        (),
        scope,
        auto_fix=True,
    )
    issue = dict(
        file="a.py",
        line=1,
        severity="high",
        description="wrong value",
        evidence="return 42",
    )

    def report(*issues: object) -> str:
        return json.dumps({"verdict": "fail", "blocking": issues, "advisory": []})

    assert req.assess(report(issue, issue))[1] == ReviewRound(
        1, ("a.py:1 wrong value [high] · return 42",)
    )
    for bad in (
        "no evidence",
        {**issue, "file": "other.txt", "evidence": "outside"},
        {**issue, "file": "../a.py"},
        {**issue, "line": 2},
        {**issue, "severity": "low"},
        {**issue, "evidence": "missing"},
    ):
        assert req.assess(report(issue, bad))[1] is None
    tracked.write_text("return 0\n", encoding="utf-8")
    assert not scope.current(tmp_path)
    assert "stale" in req.assess(report(issue))[0]
    assert req.assess(report(issue))[1] is None
    missing = HandoffFingerprint("task", str(tmp_path))
    assert not changed_workspace_paths(tmp_path, missing)
    assert not review_scope(tmp_path, baseline, ReviewScope(), writes).verified
    assert not review_scope(tmp_path, baseline, scope, ()).verified
    tracked.write_text("x = 1\n", encoding="utf-8")
    reverted = TaskWrite.from_result(
        "write_file", {"path": "a.py", "content": "x = 1\n"}, None
    )
    assert reverted is not None
    assert not review_scope(tmp_path, baseline, scope, (reverted,)).verified
    fallback = review_scope(tmp_path, missing, ReviewScope(), writes)
    assert fallback.paths == ("a.py",)
    assert not fallback.verified
    assert not replace(req, scope=fallback).assess(report(issue))[1]


@pytest.mark.parametrize("staged", ["modified", "deleted"])
def test_restored_worktree_with_staged_changes_cannot_authorize_fix(
    tmp_path: Path, staged: str
) -> None:
    from agere.app_server._acp_children._handoff import (
        ReviewScope,
        TaskWrite,
        review_scope,
    )

    tracked = _init_repo(tmp_path)
    original = tracked.read_bytes()
    baseline = capture_workspace_baseline(tmp_path, text_digest="task")
    if staged == "modified":
        tracked.write_text("x = 2\n", encoding="utf-8")
    else:
        tracked.unlink()
    subprocess.run(
        ["git", "add", "a.py"], cwd=tmp_path, check=True, capture_output=True
    )
    assert changed_workspace_paths(tmp_path, baseline) == ("a.py",)
    tracked.write_bytes(original)
    receipt = TaskWrite.from_result(
        "write_file", {"path": "a.py", "content": original.decode()}, None
    )
    assert receipt is not None
    scope = review_scope(tmp_path, baseline, ReviewScope(), (receipt,))
    assert not scope.verified
    assert scope.paths == ("a.py",)
    assert changed_workspace_paths(tmp_path, baseline) == ()
    req = ReviewRequest(
        "turn",
        "auto",
        tmp_path,
        tmp_path / "runner",
        baseline,
        (),
        scope,
        auto_fix=True,
    )
    report = (
        '{"verdict":"fail","blocking":[{"file":"a.py","line":1,'
        '"severity":"high","description":"wrong value","evidence":"x = 1"}],"advisory":[]}'
    )
    assert req.assess(report)[1] is None


def test_review_does_not_reauthorize_restored_or_overwritten_files(
    tmp_path: Path,
) -> None:
    from agere.app_server._acp_children._handoff import (
        ReviewScope,
        TaskWrite,
        review_scope,
    )

    tracked = _init_repo(tmp_path)
    tracked.write_bytes(b"old user text\r\n")
    baseline = capture_workspace_baseline(tmp_path, text_digest="task")
    write = TaskWrite.from_result(
        "write_file", {"path": "a.py", "content": "task text\n"}, None
    )
    assert write is not None
    tracked.write_bytes(b"task text\r\n")
    first = review_scope(tmp_path, baseline, ReviewScope(), (write,))
    assert first.current(tmp_path)
    tracked.write_bytes(b"old user text\r\n")
    assert changed_workspace_paths(tmp_path, baseline) == ()
    assert not review_scope(tmp_path, baseline, first, (write,)).verified
    tracked.write_bytes(b"edited outside this task")
    assert not review_scope(tmp_path, baseline, first, (write,)).verified
    assert not review_scope(tmp_path, baseline, first, ()).verified
    edit = TaskWrite.from_result(
        "edit",
        {"file_path": "a.py", "old_string": "task", "new_string": "edited"},
        {"agere.sdk.search_replace": {"previous_content": "task text\r\n"}},
    )
    assert edit is not None
    tracked.write_bytes(b"edited text\r\n")
    assert review_scope(tmp_path, baseline, first, (write, edit)).current(tmp_path)
    assert not review_scope(
        tmp_path, baseline, first, (edit, TaskWrite("a.py"))
    ).verified


def test_review_path_normalizes_case_and_blocks_workspace_symlinks(
    tmp_path: Path,
) -> None:
    from agere.app_server._acp_children._handoff import review_path
    from agere.utils.platform import is_windows

    file_path = tmp_path / "sample.py"
    file_path.write_text("x = 1\n", encoding="utf-8")
    assert review_path(tmp_path, str(file_path)) == "sample.py"
    if is_windows():
        assert review_path(tmp_path, "Sample.PY") == "sample.py"
    assert review_path(tmp_path, "../outside.py") is None


def test_symlink_writes_cannot_authorize_an_automatic_fix(tmp_path: Path) -> None:
    from agere.app_server._acp_children._handoff import (
        ReviewScope,
        TaskWrite,
        review_path,
        review_scope,
    )
    from tests.stubs.symlinks import symlink_or_skip

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tracked = _init_repo(workspace)
    inside = workspace / "link.py"
    outside = tmp_path / "outside.py"
    symlink_or_skip(inside, tracked)
    symlink_or_skip(outside, tracked)
    directory = workspace / "src"
    directory.mkdir()
    (directory / "b.py").touch()
    symlink_or_skip(workspace / "alias", directory, target_is_directory=True)
    baseline = capture_workspace_baseline(workspace, text_digest="task")
    content = "x = 2\n"
    outside.write_text(content, encoding="utf-8")
    receipt = TaskWrite.from_result(
        "write_file", {"path": str(outside), "content": content}, None
    )
    assert receipt is not None
    scope = review_scope(workspace, baseline, ReviewScope(), (receipt,))
    assert "a.py" in scope.paths
    assert not scope.verified
    for link in (inside, workspace / "alias" / "b.py"):
        assert review_path(workspace, str(link)) is None
        assert review_path(workspace, str(link.relative_to(workspace))) is None
    assert review_path(workspace, str(outside)) is None
