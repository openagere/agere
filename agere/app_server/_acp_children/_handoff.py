"""Plan handoff identity and review-round state for ACP delegations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Literal

REVIEW_ROUNDS = 2
"""How many fix-and-review rounds run before what still blocks is reported."""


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
        if not resolved.is_relative_to(root):
            return None
        if not resolved.is_file():
            return "nonfile"
        with resolved.open("rb") as stream:
            return f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"
    except FileNotFoundError:
        return "missing"
    except (OSError, RuntimeError, ValueError):
        return None


def _git_output(workspace: Path, args: Sequence[str]) -> bytes | None:
    try:
        completed = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=str(workspace),
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _run_git(workspace: Path, args: Sequence[str]) -> str | None:
    output = _git_output(workspace, args)
    return (
        output.decode("utf-8", errors="backslashreplace")
        if output is not None
        else None
    )


def _index_digest(workspace: Path) -> str | None:
    # Hash Git's logical entries (mode, object id, merge stage and raw path).
    # Reading .git/index itself would also bind volatile stat/cache metadata.
    entries = _git_output(workspace, ("ls-files", "--stage", "-z", "--", "."))
    if entries is None:
        return None
    # An intent-to-add entry and a staged empty file have the same blob and
    # mode. Only the latter belongs to the set of actually staged changes.
    staged = _git_output(
        workspace,
        (
            "diff",
            "--cached",
            "--ita-invisible-in-index",
            "--name-only",
            "--no-renames",
            "--relative",
            "-z",
            "--",
            ".",
        ),
    )
    if staged is None:
        return None
    digest = hashlib.sha256(entries)
    digest.update(b"\0")
    digest.update(staged)
    return f"sha256:{digest.hexdigest()}"


def _status_paths(workspace: Path) -> set[str]:
    # Porcelain always names paths from the repository root, even below it.
    prefix = _run_git(workspace, ("rev-parse", "--show-prefix"))
    if prefix is None:
        raise OSError("Could not locate the workspace in Git")
    prefix = prefix.removesuffix("\n").removesuffix("\r")
    output = _run_git(
        workspace,
        ("status", "--porcelain=v1", "-z", "-uall", "--no-renames", "--", "."),
    )
    if output is None:
        raise OSError("Could not read the workspace status")
    return {
        record[3:].removeprefix(prefix)
        for record in output.split("\0")
        if record and record[3:].startswith(prefix)
    }


@dataclass(frozen=True, slots=True)
class HandoffFingerprint:
    """What a handoff was approved against, including a git baseline snapshot."""

    text_digest: str
    workspace: str
    git_head: str | None = None
    dirty_digests: tuple[tuple[str, str | None], ...] = ()
    unborn: bool = False
    index_digest: str | None = None

    @property
    def reliable(self) -> bool:
        return (
            self.index_digest is not None
            and (self.git_head is not None or self.unborn)
            and all(value is not None for _, value in self.dirty_digests)
        )

    def matches_workspace(self, workspace: Path) -> bool:
        try:
            return self.reliable and self == capture_workspace_baseline(
                workspace, text_digest=self.text_digest
            )
        except OSError:
            return False


def capture_workspace_baseline(
    workspace: Path, *, text_digest: str
) -> HandoffFingerprint:
    """Snapshot Git HEAD, the workspace index and dirty/untracked files."""
    head_out = _run_git(workspace, ("rev-parse", "HEAD"))
    git_head = head_out.strip() if head_out and head_out.strip() else None
    unborn = False
    if git_head is None:
        ref = _run_git(workspace, ("symbolic-ref", "-q", "HEAD"))
        # An unavailable HEAD is not necessarily an empty repository.
        if (
            not ref
            or _run_git(workspace, ("for-each-ref", "--count=1", ref.strip())) != ""
        ):
            raise OSError("Could not determine the repository HEAD")
        unborn = True
    dirty_digests: list[tuple[str, str | None]] = [
        (path, _file_digest(workspace, path)) for path in _status_paths(workspace)
    ]
    return HandoffFingerprint(
        text_digest=text_digest,
        workspace=str(workspace),
        git_head=git_head,
        unborn=unborn,
        index_digest=_index_digest(workspace),
        dirty_digests=tuple(sorted(dirty_digests)),
    )


def changed_workspace_paths(
    workspace: Path, baseline: HandoffFingerprint
) -> tuple[str, ...]:
    """Return workspace paths changed since ``baseline`` was captured."""
    if not baseline.reliable or baseline.workspace != str(workspace):
        return ()
    before = dict(baseline.dirty_digests)
    # Status includes index-only changes. Compare tracked files directly to
    # the original commit, and enumerate untracked files separately. With no
    # original commit, include files tracked since the first commit as well.
    flags = ("--cached",) if baseline.unborn else ()
    listed = _run_git(
        workspace,
        ("ls-files", *flags, "--others", "--exclude-standard", "-z", "--", "."),
    )
    if listed is None:
        raise OSError("Could not list workspace files")
    candidates = set(filter(None, listed.split("\0")))
    if baseline.git_head:
        output = _run_git(
            workspace,
            (
                "diff",
                "--relative",
                "--name-status",
                "--no-renames",
                "-z",
                baseline.git_head,
                "--",
                ".",
            ),
        )
        if output is None:
            raise OSError("Could not read the workspace diff")
        fields = iter(output.split("\0"))
        for status in fields:
            if not status:
                break
            path = next(fields, None)
            if not path:
                raise OSError("Incomplete Git diff record")
            # A staged deletion can leave a replacement at the same path.
            # Git compares the deletion, not those bytes. Keep that write
            # read-only unless the baseline already recorded the file digest.
            if status == "D" and (workspace / path).exists():
                candidates.discard(path)
            else:
                candidates.add(path)
    candidates.update(before)
    return tuple(
        sorted(
            path
            for path in candidates
            if before.get(path) is None or before[path] != _file_digest(workspace, path)
        )
    )


def review_path(workspace: Path, name: str) -> str | None:
    if not name or not name.isprintable() or ".." in Path(name).parts:
        return None
    try:
        root = workspace.resolve(strict=True)
        # Check the supplied path before resolving it. An absolute symlink
        # outside the workspace can point back to a tracked file inside it.
        candidate = root / name
        relative = candidate.relative_to(root)
        if not relative.parts:
            return None
        current = root
        for part in relative.parts:
            current /= part
            if current.is_symlink() or current.is_junction():
                return None
        # Resolve last to recover the on-disk spelling on Windows.
        resolved = candidate.resolve()
        if resolved != candidate:
            return None
        return resolved.relative_to(root).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True, slots=True)
class TaskWrite:
    path: str
    expected: frozenset[str] = frozenset()

    @classmethod
    def from_result(
        cls,
        name: str,
        arguments: Mapping[str, object],
        meta: Mapping[str, object] | None,
    ) -> TaskWrite | None:
        """Derive the possible on-disk bytes from a successful native tool call."""
        path = arguments.get("path" if name == "write_file" else "file_path")
        if not isinstance(path, str):
            return None
        if name == "write_file":
            content = arguments.get("content")
            if not isinstance(content, str):
                return cls(path)
            text = _lf(content)
        else:
            annotation = (meta or {}).get("agere.sdk.search_replace")
            previous = (
                annotation.get("previous_content")
                if isinstance(annotation, dict)
                else None
            )
            old, new = arguments.get("old_string"), arguments.get("new_string")
            if (
                not isinstance(previous, str)
                or not isinstance(old, str)
                or not isinstance(new, str)
            ):
                return cls(path)
            before, search = _lf(previous), _lf(old)
            if not search or search not in before:
                return cls(path)
            text = before.replace(
                search, _lf(new), -1 if arguments.get("replace_all") is True else 1
            )
        # The runtime preserves existing line endings and chooses them for new files.
        # Mixed encodings or missing pre-edit text cannot authorize an automatic fix.
        return cls(
            path,
            frozenset(
                _sha256_bytes(text.replace("\n", newline).encode())
                for newline in ("\n", "\r\n", "\r")
            ),
        )


@dataclass(frozen=True, slots=True)
class ReviewScope:
    paths: tuple[str, ...] = ()
    verified: tuple[tuple[str, str], ...] = ()
    omitted: int = 0
    index_digest: str | None = None

    def current(self, workspace: Path) -> bool:
        return (
            bool(self.verified)
            and self.index_digest is not None
            and self.index_digest == _index_digest(workspace)
            and all(
                review_path(workspace, path) == path
                and _file_digest(workspace, path) == digest
                for path, digest in self.verified
            )
        )


def review_scope(
    workspace: Path,
    baseline: HandoffFingerprint,
    previous: ReviewScope,
    written: tuple[TaskWrite, ...],
) -> ReviewScope:
    evidence = {path: frozenset({digest}) for path, digest in previous.verified}
    paths = dict.fromkeys(previous.paths)
    for write in written:
        path = review_path(workspace, write.path)
        if path is not None:
            paths[path] = None
            evidence[path] = write.expected
    candidates = tuple(paths)
    if not baseline.reliable:
        return ReviewScope(candidates)
    # Implementation may have staged its own work. Bind this review to the
    # index it sees, separately from the pre-implementation baseline.
    index_digest = _index_digest(workspace)
    if index_digest is None:
        return ReviewScope(candidates)
    try:
        changed = changed_workspace_paths(workspace, baseline)
    except OSError:
        return ReviewScope(candidates)
    if not paths:
        # A Git diff alone cannot establish which task wrote the files.
        return ReviewScope(
            tuple(path for path in changed if review_path(workspace, path) == path)
        )
    return ReviewScope(
        candidates,
        tuple(
            (path, digest)
            for path in changed
            if path in evidence
            and (digest := _file_digest(workspace, path)) is not None
            and digest in evidence[path]
        ),
        omitted=len(set(changed).difference(paths)),
        index_digest=index_digest,
    )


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
    runner: Path | None = None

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
                self.fingerprint.unborn,
                self.fingerprint.dirty_digests,
                self.fingerprint.index_digest,
                str(self.runner) if self.runner is not None else None,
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
    "ReviewScope",
    "TaskWrite",
    "capture_workspace_baseline",
    "changed_workspace_paths",
    "review_decision",
    "review_scope",
]
