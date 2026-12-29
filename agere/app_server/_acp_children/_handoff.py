"""Plan handoff identity and review-round state for ACP delegations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Literal

REVIEW_ROUNDS = 2
"""How many fix-and-review rounds run before what still blocks is reported."""

_MAX_BASELINE_FILE_BYTES = 256 * 1024


def _sha256_bytes(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _file_digest(workspace: Path, rel_path: str) -> str | None:
    relative = Path(rel_path)
    if not rel_path or relative.anchor or ".." in relative.parts or "\x00" in rel_path:
        return None
    try:
        root = workspace.resolve(strict=True)
        candidate = root / relative
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
        with resolved.open("rb") as stream:
            data = stream.read(_MAX_BASELINE_FILE_BYTES + 1)
        if len(data) > _MAX_BASELINE_FILE_BYTES:
            return None
        return _sha256_bytes(data)
    except (OSError, RuntimeError, ValueError):
        return None


def _run_git(workspace: Path, args: Sequence[str]) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout if completed.returncode == 0 else None


_MIN_PORCELAIN_LINE_LEN = 4


def _parse_porcelain_paths(output: str) -> list[str]:
    paths: list[str] = []
    for raw_line in output.splitlines():
        if len(raw_line) < _MIN_PORCELAIN_LINE_LEN:
            continue
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        if path_part.startswith('"') and path_part.endswith('"'):
            path_part = path_part[1:-1]
        if path_part:
            paths.append(path_part)
    return paths


@dataclass(frozen=True, slots=True)
class HandoffFingerprint:
    """What a handoff was approved against, including a git baseline snapshot."""

    text_digest: str
    workspace: str
    git_head: str | None = None
    dirty_digests: tuple[tuple[str, str | None], ...] = ()


def capture_workspace_baseline(
    workspace: Path, *, text_digest: str
) -> HandoffFingerprint:
    """Snapshot git HEAD and dirty/untracked file digests before implementation."""
    head_out = _run_git(workspace, ("rev-parse", "HEAD"))
    git_head = head_out.strip() if head_out and head_out.strip() else None
    dirty_out = _run_git(workspace, ("status", "--porcelain"))
    dirty_digests: list[tuple[str, str | None]] = []
    if dirty_out:
        for path in _parse_porcelain_paths(dirty_out):
            dirty_digests.append((path, _file_digest(workspace, path)))
    return HandoffFingerprint(
        text_digest=text_digest,
        workspace=str(workspace),
        git_head=git_head,
        dirty_digests=tuple(sorted(dirty_digests)),
    )


def changed_workspace_paths(
    workspace: Path, baseline: HandoffFingerprint
) -> tuple[str, ...]:
    """Return workspace paths changed since ``baseline`` was captured."""
    changed: dict[str, None] = {}
    before = dict(baseline.dirty_digests)
    if baseline.git_head:
        diff_out = _run_git(workspace, ("diff", "--name-only", baseline.git_head))
        if diff_out:
            for line in diff_out.splitlines():
                item = line.strip()
                if item:
                    changed[item] = None
    status_out = _run_git(workspace, ("status", "--porcelain"))
    if status_out:
        for path in _parse_porcelain_paths(status_out):
            current = _file_digest(workspace, path)
            if path not in before or before[path] != current:
                changed[path] = None
    return tuple(changed)


@dataclass(frozen=True, slots=True)
class PlanHandoff:
    """The exact grant the native confirmation and the runtime receipt bind."""

    session_id: str
    turn_id: str
    child_id: str
    child_turn: str
    command_id: str
    revision: str
    fingerprint: HandoffFingerprint
    plan: str

    @property
    def call_id(self) -> str:
        identity = json.dumps(
            [
                self.session_id,
                self.turn_id,
                self.child_id,
                self.child_turn,
                self.command_id,
                self.revision,
                self.fingerprint.workspace,
                self.fingerprint.text_digest,
                self.fingerprint.git_head,
                self.fingerprint.dirty_digests,
                self.plan,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return f"implement-{_sha256_bytes(identity.encode()).removeprefix('sha256:')}"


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
    "HandoffFingerprint",
    "PlanHandoff",
    "ReviewRound",
    "capture_workspace_baseline",
    "changed_workspace_paths",
    "review_decision",
]
