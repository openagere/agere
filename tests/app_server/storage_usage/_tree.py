"""A fake ``~/.agere`` for the storage usage tests: sessions, children, claims
and worktrees laid out as Agere writes them, without running git or a session.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import time

import pytest

from agere.core.git.worktree.record import WorktreeClaim, WorktreeRecord

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


@dataclass(frozen=True, slots=True)
class Tree:
    home: Path

    @property
    def sessions_root(self) -> Path:
        return self.home / "logs" / "session"

    @property
    def worktrees_root(self) -> Path:
        return self.home / "worktrees"

    def session(
        self,
        session_id: str,
        *,
        size: int = 1000,
        idle_days: float = 1,
        archived: bool = False,
        title: str | None = None,
        cwd: Path | None = None,
        parent: str | None = None,
        meta: bool = True,
        worktrees: list[Path] = (),  # type: ignore[assignment]
    ) -> Path:
        folder = self.sessions_root / "unified" / session_id
        write(folder / "journal" / "000001", size)
        if meta:
            bumped = (NOW - timedelta(days=idle_days)).isoformat()
            (folder / "meta.json").write_text(
                json.dumps({
                    "session_id": session_id,
                    "parent_session_id": parent,
                    "start_time": bumped,
                    "end_time": bumped,
                    "bumped_at": bumped,
                    "git_commit": None,
                    "git_branch": None,
                    "username": "tester",
                    "archived_at": NOW.isoformat() if archived else None,
                    "title": title,
                    "environment": {
                        "working_directory": None if cwd is None else str(cwd)
                    },
                    "worktrees": [{"path": str(item)} for item in worktrees],
                })
            )
        return folder

    def child(self, child_id: str, root_id: str, *, size: int = 500) -> Path:
        folder = self.sessions_root / "unified" / child_id
        write(folder / "journal" / "000001", size)
        generation = folder / "generations" / "0000000000000002"
        generation.mkdir(parents=True)
        (generation / "runtime-state.json").write_text(
            json.dumps({
                "identity": {"session_id": child_id, "root_session_id": root_id}
            })
        )
        # The newest generation may lack a runtime state: an older one names it.
        (folder / "generations" / "0000000000000003").mkdir()
        return folder

    def worktree(
        self,
        name: str,
        *,
        sessions: list[str] = (),  # type: ignore[assignment]
        size: int = 4000,
        bucket: str = "repo-0123456789ab",
        claim: bool = True,
        admin_name: str | None = None,
        copy_on_write: bool = False,
        claimed_at: datetime = NOW,
    ) -> Path:
        folder = self.worktrees_root / bucket / name
        write(folder / "src" / "main.py", size)
        admin = self.home / "repo" / ".git" / "worktrees" / (admin_name or name)
        admin.mkdir(parents=True, exist_ok=True)
        (admin / "index").write_bytes(b"index")
        (admin / "gitdir").write_text(f"{folder / '.git'}\n")
        (admin / "commondir").write_text("../..\n")
        (admin / "HEAD").write_text(f"ref: refs/heads/agere/{name}\n")
        if copy_on_write:
            (admin / "config.worktree").write_text(
                "[core]\n\tcheckStat = minimal\n\ttrustctime = false\n"
            )
        (folder / ".git").write_text(f"gitdir: {admin}\n")
        if claim:
            WorktreeClaim(bucket=bucket, name=name).write(
                WorktreeRecord(
                    name=name,
                    branch=f"agere/{name}",
                    repo_root=self.home / "repo",
                    base_commit="0" * 40,
                    branch_created=True,
                    claimed_at=claimed_at,
                    session_dirs={
                        self.sessions_root / "unified" / item for item in sessions
                    },
                )
            )
        return folder

    def write_history(self, session_id: str) -> None:
        """A turn writing to the session's history: moves its activity signal."""
        folder = self.sessions_root / "unified" / session_id / "journal"
        newest = max((item.stat().st_mtime for item in folder.iterdir()), default=0.0)
        path = folder / "000099"
        write(path, 10)
        os.utime(path, (newest + 5, newest + 5))

    def index_of(self, name: str) -> Path:
        return self.home / "repo" / ".git" / "worktrees" / name / "index"


def write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


def age(root: Path, seconds: float) -> None:
    """Every folder and file under ``root``, and ``root``, last changed
    ``seconds`` ago.
    """
    when = time.time() - seconds
    for folder, dirs, names in os.walk(root, topdown=False):
        for name in [*dirs, *names]:
            _set_mtime(os.path.join(folder, name), when)
    _set_mtime(root, when)


def _set_mtime(path: str | Path, when: float) -> None:
    """Set ``path``'s access and modify time without following a symlink.

    Windows has no ``utime`` on a link itself: the call raises
    ``NotImplementedError`` there, so the link's target takes the time instead.
    """
    try:
        os.utime(path, (when, when), follow_symlinks=False)
    except NotImplementedError:
        os.utime(path, (when, when))


def bump_mtime(path: Path, seconds: float = 5) -> None:
    stat = path.stat()
    os.utime(path, (stat.st_atime + seconds, stat.st_mtime + seconds))


def write_git_pointer(path: Path, text: str) -> None:
    """Write a worktree's ``.git`` pointer file at ``path``.

    Git marks that file hidden on Windows, and the C runtime refuses to open a
    hidden file for writing: a fresh file replaced over it works instead.
    """
    temporary = path.with_name(f"{path.name}.new")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def symlink(target: Path, link: Path, *, target_is_directory: bool = False) -> None:
    """A symlink at ``link`` to ``target``, skipping a host that may not make one.

    Windows without the symlink privilege refuses with ``OSError``, so the test
    has nothing left to observe here.
    """
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as err:
        pytest.skip(f"this host cannot create symlinks: {err}")


__all__ = [
    "NOW",
    "NOW_MS",
    "Tree",
    "age",
    "bump_mtime",
    "symlink",
    "write",
    "write_git_pointer",
]
