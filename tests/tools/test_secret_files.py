from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from agere.core.tools import secret_files
from agere.core.tools.secret_files import (
    SECRET_FILE,
    SECRET_FILE_SUFFIXES,
    in_credential_store,
    is_secret_file,
)


@pytest.mark.parametrize(
    "path",
    [
        "/Users/me/.agere/.env",
        "/Users/me/.claude/.credentials.json",
        "/Users/me/.codex/auth.json",
        "/Users/me/.zshrc",
        "/Users/me/.git-credentials",
        "/Users/me/proj/.git/config",
        "/Users/me/proj/.git/config.worktree",
        "/Users/me/.gem/credentials",
        "/Users/me/.config/git/credentials",
        "/Users/me/proj/.git/worktrees/feat/config.worktree",
        "C:\\Users\\me\\.agere\\.env",
        "/Users/me/.agere/logs/session/unified/abc/journal/1.jsonl",
        "C:\\Users\\me\\.agere\\logs\\agere.log",
        "/Users/me/.agere/agerehistory",
    ],
)
def test_a_file_that_often_holds_secrets_is_a_secret_file(path: str) -> None:
    assert is_secret_file(path)


@pytest.mark.parametrize(
    "path",
    [
        "/Users/me/.agere/config.toml",
        "/Users/me/.claude/skills/x/SKILL.md",
        "/tmp/auth.json",
        "/Users/me/.agere/logsheet.md",
        "/Users/me/.agere/agerehistory.md",
        "/Users/me/.agere/scratch/notes-app/todo.md",
        "/Users/me/proj/logs/app.log",
        "/Users/me/proj/.git/worktrees/feat/HEAD",
        "/Users/me/proj/.git/worktrees/a/b/config.worktree",
    ],
)
def test_other_files_are_not(path: str) -> None:
    assert not is_secret_file(path)


def test_the_users_sensitive_patterns_add_secret_files() -> None:
    assert is_secret_file("/Users/me/proj/deploy.key", ["**/*.key"])
    assert not is_secret_file("/Users/me/proj/deploy.key")


@pytest.mark.parametrize(
    "path",
    ["/Users/me/.zshrc.d/aliases.zsh", "/docs/my.profile.md", "/x/.gitconfig.bak/y"],
)
def test_a_name_that_only_contains_a_secret_name_is_not_one(path: str) -> None:
    assert not is_secret_file(path)


def test_a_relative_name_meets_a_recursive_pattern() -> None:
    assert is_secret_file(".env", ["**/.env"])


def test_the_pattern_and_the_suffix_list_name_the_same_files() -> None:
    for suffix in SECRET_FILE_SUFFIXES:
        assert SECRET_FILE.fullmatch("/".join(suffix))
    alternatives = SECRET_FILE.pattern.split("(?:", 1)[1].rsplit(")(?!", 1)[0]
    assert len(alternatives.split("|")) == len(SECRET_FILE_SUFFIXES)


def test_ageres_records_under_a_custom_agere_home_are_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGERE_HOME", str(tmp_path / "agere-home"))

    assert is_secret_file(str(tmp_path / "agere-home" / "logs" / "agere.log"))
    assert is_secret_file(str(tmp_path / "agere-home" / "agerehistory"))
    assert not is_secret_file(str(tmp_path / "agere-home" / "config.toml"))


def test_ageres_records_match_without_case_where_the_disk_ignores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGERE_HOME", str(tmp_path / "agere-home"))
    monkeypatch.setattr(secret_files, "FOLDS_CASE", True)

    assert is_secret_file(str(tmp_path / "Agere-Home" / "LOGS" / "x.log"))


@pytest.mark.parametrize(
    ("path", "inside"),
    [
        ("/home/me/.aws/credentials", True),
        ("/home/me/.AWS/credentials", True),
        ("/home/me/.config/GH/hosts.yml", True),
        ("/home/me/.ssh", True),
        ("/home/me/.sshx/key", False),
        ("/home/me/projects/.ssh/key", False),
    ],
)
def test_a_credential_store_is_matched_whatever_its_case(
    path: str, inside: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As on Linux, whose file systems tell case apart.
    monkeypatch.setattr(secret_files, "FOLDS_CASE", False)

    assert in_credential_store(path, PurePosixPath("/home/me")) is inside
