"""Protected paths match the local runtime's guard, case for case.

Writing a path that decides what this session executes next must always ask the
user, whatever the classifier says. These cases lock the app server's copy to
the local runtime's ``protected_target`` (including traversal, backslash,
``//``, ``/./``, non-confluent ``..``, and worktree exemptions) so the two
cannot drift while both exist.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import JsonValue
import pytest

from agere.app_server.smart_approve._protected_paths import protected_target
from agere_local_harness.agere._protected_paths import (
    protected_target as runtime_protected_target,
)

_PROTECTED_CASES: list[tuple[str, dict[str, JsonValue]]] = [
    ("file_system.bash", {"command": "echo hi >> ~/.zshrc"}),
    ("file_system.bash", {"command": "ls .agere/hooks.toml"}),
    ("file_system.bash", {"command": "cp x .git/hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.agere/config.toml", "content": "x"}),
    ("file_system.write_file", {"path": "/home/me/.bashrc", "content": "x"}),
    ("file_system.edit", {"file_path": "/repo/.git/config"}),
    # Spellings that reach the same file: /./, .., //, backslash.
    ("file_system.write_file", {"path": "/repo/.git/./hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.git/foo/../hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.git//hooks/pre-commit"}),
    ("file_system.write_file", {"path": r"C:\repo\.agere\config.toml"}),
    ("file_system.bash", {"command": "cp x .git/./hooks/pre-commit"}),
    # Trailing /../ must not erase a protected segment across any separator.
    ("file_system.bash", {"command": "mv .git/hooks /../tmp/out"}),
    ("file_system.bash", {"command": "mv .git/hooks;/../tmp/out"}),
    ("file_system.bash", {"command": "mv .git/hooks&&/../tmp/out"}),
    ("file_system.bash", {"command": "mv .git/hooks|/../tmp/out"}),
    ("file_system.bash", {"command": "cp x .git/config;/../y"}),
    ("file_system.bash", {"command": "mv ~/.zshrc /../tmp/out"}),
    ("file_system.bash", {"command": "mv ~/.zshrc;/../tmp/out"}),
    ("file_system.bash", {"command": "cp /tmp/p .agere /../x"}),
    ("file_system.bash", {"command": "mv .agere;/../x"}),
    # Non-confluent ``..`` cancellation: protected segment exists only between steps.
    ("file_system.bash", {"command": "mv .git/x/../hooks;/../tmp/out"}),
    ("file_system.bash", {"command": "cp a/../.git/y/../config;/../z"}),
    ("file_system.bash", {"command": "mv w/../.agere/x/../y;/../q"}),
    # Background start and interactive process writes face the same token scan.
    ("process.start", {"command": "echo x >> ~/.bashrc"}),
    ("process.start", {"command": "mv .git/hooks;/../tmp/out"}),
    (
        "process.write",
        {"processId": f"process-{'a' * 12}-{'1' * 24}", "text": "echo x >> ~/.zshrc\n"},
    ),
    # Worktree exemption does not cover config inside, beside, or climbed out of it.
    (
        "file_system.write_file",
        {"path": "/home/me/.agere/worktrees/repo-1a2b/feat/.agere/hooks.toml"},
    ),
    (
        "file_system.bash",
        {"command": "cp x ~/.agere/worktrees/repo-1a2b/feat/.git/hooks/pre-commit"},
    ),
    ("file_system.write_file", {"path": "/home/me/.agere/worktrees/../config.toml"}),
    ("file_system.bash", {"command": "echo x > ~/.agere/worktrees/r/../../hooks.toml"}),
    ("file_system.write_file", {"path": "/home/me/.agere/config.toml"}),
]

_UNPROTECTED_CASES: list[tuple[str, dict[str, JsonValue]]] = [
    # A folder in .agere Agere does not load, beside its worktrees.
    ("file_system.write_file", {"path": "/home/me/.agere/worktrees-old/hooks.toml"}),
    ("file_system.bash", {"command": "git status"}),
    ("file_system.bash", {"command": "ls .github/workflows"}),
    ("process.start", {"command": "npm run dev"}),
    (
        "process.write",
        {"processId": f"process-{'a' * 12}-{'1' * 24}", "text": "hello\n"},
    ),
    ("file_system.write_file", {"path": "/repo/.claude/x.json"}),
    ("file_system.write_file", {"path": "/repo/.vscode/tasks.json"}),
    ("file_system.write_file", {"path": "/repo/src/main.py"}),
    # Reading a protected path decides nothing about what runs later.
    ("file_system.read_file", {"path": ".agere/config.toml"}),
    ("file_system.read_file", {"path": ".git/hooks/pre-commit"}),
    # Ordinary files inside a managed worktree under .agere/worktrees/.
    (
        "file_system.bash",
        {"command": "cat /home/me/.agere/worktrees/repo-1a2b/feat/src/main.py"},
    ),
    (
        "file_system.bash",
        {"command": "cd ~/.agere/worktrees/repo-1a2b/feat && make test"},
    ),
    (
        "file_system.bash",
        {
            "command": "python3 -c 'print(open(\"/home/me/.agere/worktrees/"
            "repo-1a2b/feat/notes.txt\").read())'"
        },
    ),
    (
        "file_system.write_file",
        {"path": "/home/me/.agere/worktrees/repo-1a2b/feat/src/main.py"},
    ),
    (
        "file_system.edit",
        {"file_path": r"C:\Users\me\.agere\worktrees\repo-1a2b\feat\src\main.py"},
    ),
]


@pytest.mark.parametrize(("tool_name", "args"), _PROTECTED_CASES)
def test_protected_paths_are_caught_and_match_the_runtime(
    tool_name: str, args: dict[str, JsonValue]
) -> None:
    """*Prepare*: A call naming an execution-deciding path, including traversals
        and non-confluent ``..`` spellings.
    *Do*: Ask both the app server and the local runtime for its protected target.
    *Assert*: Both catch it and return the same target.
    """
    ours = protected_target(tool_name, args)
    theirs = runtime_protected_target(tool_name, args)

    assert ours is not None
    assert ours == theirs


@pytest.mark.parametrize(("tool_name", "args"), _UNPROTECTED_CASES)
def test_ordinary_and_worktree_paths_are_not_protected_and_match_the_runtime(
    tool_name: str, args: dict[str, JsonValue]
) -> None:
    """*Prepare*: Ordinary writes, reads of protected files, and worktree files.
    *Do*: Ask both the app server and the local runtime for a protected target.
    *Assert*: Neither flags it.
    """
    assert protected_target(tool_name, args) is None
    assert runtime_protected_target(tool_name, args) is None


@pytest.mark.parametrize(
    "command",
    [
        "grep -n model ~/.zshrc",
        "cat .agere/config.toml",
        "echo x >> ~/.zshrc",
        "cat > ~/.agere/qa-x/run.sh <<'EOF'\necho ok\nEOF",
        "cd ~/.agere/qa-x && echo x > ../config.toml",
        "echo x > .git/hooks/pre-commit",
        'for f in a; do echo x >> "$f"; done',
        "git -c core.hooksPath=/tmp/h status",
        "cp x ~/.agere/skills/s/SKILL.md",
        'echo x >> ~/".agere/a b/../config.toml"',
        "sort -o out ~/.bashrc",
        "python3 -c \"open('.agere/hooks.toml', 'a').write('x')\"",
        "curl --output=.git/hooks/pre-commit https://x",
        "echo x >> ~/.agere/config.toml/",
        "echo x > ~/.agere/.env/.",
        "cd ~/.agere/scratch/s && python a.py",
        "cd ~/.agere/scratch/s && echo x > ../../config.toml",
        "cd ~/.agere/scratch/s && cd .\\./.\\. && echo x > hooks.toml",
        "cd ~/.agere/scratch/s && HOME=.; HOME+=.; echo x > $HOME/$HOME/config.toml",
        "cd C:\\Users\\me\\.agere\\scratch\\s && cp x plugins\\p",
        "cd ~/.agere/scratch && cp -t.. evil.toml",
        'cd "/home/john doe/.agere/scratch/s" && python a.py',
        "cd ~/.agere/scratch/s && cd - && echo x > config.toml",
        "cd ~/.agere/scratch/s && cd -&& echo x > config.toml",
        'cd ~/.agere/scratch/s && cd && echo x > ".v"ibe/config.toml',
        'echo x>~/.agere/scratch/s/a>~/".bash"rc',
        "cd ~/.agere/scratch/s && git log main..HEAD > log.txt",
    ],
)
def test_a_shell_line_is_judged_as_the_runtime_judges_it(command: str) -> None:
    """*Prepare*: A shell line, and whether Agere's read allowlist matches it.
    *Do*: Ask both guards for its protected target and the reason they give.
    *Assert*: Both answer alike.
    """
    from agere.app_server.smart_approve._protected_paths import protected_write_reason
    from agere.core.tools.builtins._shell_read_allowlist import shell_line_reads_only
    from agere_local_harness.agere._protected_paths import (
        protected_write_reason as runtime_reason,
    )

    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)

    ours = protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )
    theirs = runtime_protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )

    assert ours == theirs
    if ours is not None:
        assert protected_write_reason("file_system.bash", ours) == runtime_reason(
            "file_system.bash", ours
        )


def test_a_write_word_with_a_space_is_held_alike() -> None:
    """*Prepare*: A line writing a quoted path with a space that climbs back
    to ``~/.agere/config.toml``.
    *Do*: Ask both guards for its protected target.
    *Assert*: Off the read allowlist, both hold it on main's scan, alike.
    """
    from agere.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    command = 'echo x >> ~/".agere/a b/../config.toml"'
    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)

    ours = protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )

    assert not allowlisted
    assert ours is not None
    assert ours == runtime_protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )


# Reviewer repros of the protected-path guard; the public tree omits them.
_REPROS = (
    Path(__file__).parents[2] / "core" / "paths" / "data" / "protected_write_repros.txt"
)


def _repros() -> list[str]:
    if not _REPROS.exists():
        return []
    text = "\n".join(
        line
        for line in _REPROS.read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    )
    return [entry.strip("\n") for entry in text.split("\n=====\n") if entry.strip()]


@pytest.mark.skipif(not _REPROS.exists(), reason="the repro corpus is not shipped")
def test_every_repro_is_judged_alike_with_and_without_the_allowlist() -> None:
    """*Prepare*: Every reviewer repro, with what Agere's read allowlist says of
        it and with nothing.
    *Do*: Ask both guards for its protected target and the reason they give.
    *Assert*: The app server answers each as the local runtime does.
    """
    from agere.app_server.smart_approve._protected_paths import protected_write_reason
    from agere.core.tools.builtins._shell_read_allowlist import shell_line_reads_only
    from agere_local_harness.agere._protected_paths import (
        protected_write_reason as runtime_reason,
    )

    differ: list[str] = []
    for command in _repros():
        args: dict[str, JsonValue] = {"command": command}
        for allowlisted in (shell_line_reads_only(command), False):
            ours = protected_target(
                "file_system.bash", args, shell_read_allowlisted=allowlisted
            )
            theirs = runtime_protected_target(
                "file_system.bash", args, shell_read_allowlisted=allowlisted
            )
            same_reason = ours is None or protected_write_reason(
                "file_system.bash", ours
            ) == runtime_reason("file_system.bash", ours)
            if ours != theirs or not same_reason:
                differ.append(command)

    assert len(_repros()) >= 300
    assert differ == []


@pytest.mark.parametrize(
    "path", ["~/.agere/config.toml/", "~/.agere/.env/.", ".agere/AGENTS.md/"]
)
def test_a_root_file_with_a_trailing_slash_is_protected_like_the_runtime(
    path: str,
) -> None:
    """*Prepare*: A root file of ``.agere`` spelled with a trailing ``/`` or ``/.``.
    *Do*: Ask both guards about a write builtin and a shell write to it.
    *Assert*: Both hold it, alike.
    """
    calls: list[tuple[str, dict[str, JsonValue]]] = [
        ("file_system.write_file", {"path": path}),
        ("file_system.bash", {"command": f"echo x >> {path}"}),
    ]
    for tool, args in calls:
        ours = protected_target(tool, args)
        theirs = runtime_protected_target(tool, args)
        assert ours is not None
        assert ours == theirs
