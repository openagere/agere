"""Symlinks in tests, on a host that may not let a test create one."""

from __future__ import annotations

from pathlib import Path

import pytest


def symlink_or_skip(
    link: Path, target: Path, *, target_is_directory: bool = False
) -> None:
    """A symlink at ``link`` to ``target``, skipping a host that refuses one.

    Windows without Developer Mode or the symlink privilege answers ``OSError``,
    which leaves the behavior this test checks no host here can exercise.
    """
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as err:
        pytest.skip(f"this host cannot create symlinks: {err}")


__all__ = ["symlink_or_skip"]
