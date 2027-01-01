"""The harness's protected-path guard must cover every file and folder Agere
loads config or code from; it keeps its own list, since it cannot import Agere.
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest

from agere.core import paths as core_paths
from agere.core.config.harness_files import _paths as harness_paths
from agere.core.config.harness_files._harness_manager import HarnessFilesManager
from agere.core.config.harness_files._paths import GLOBAL_AGENTS_SKILLS_DIR
from agere.core.paths import (
    AGENTS_HOME,
    AGERE_HOME,
    LOG_DIR,
    SESSION_LOG_DIR,
    GlobalPath,
    find_local_config_dirs,
)
from agere.core.paths.conventions import AGENTS_MD_FILENAME
from agere.core.tools.builtins._shell_read_allowlist import shell_line_reads_only
from agere_local_harness.agere import _protected_paths_main_scan, protected_target

_PATH_MODULES: tuple[ModuleType, ...] = (core_paths, harness_paths)

# Path constants under AGERE_HOME that Agere never loads config or code from.
# A new constant is either protected by the guard or added here with a reason.
_NEVER_LOADED = {
    # Session transcripts. Their plugin packages, scheduled loops and journals
    # are loaded, and are checked below.
    "SESSION_LOG_DIR",
    # Logs Agere writes and never reads back.
    "LOG_DIR",
    "LOG_FILE",
    # The git worktrees Agere manages: project files, judged as any checkout.
    "WORKTREES_DIR",
    # Working folders of projectless sessions.
    "SCRATCH_DIR",
    # Prompt history the TUI recalls with Up; it never runs.
    "HISTORY_FILE",
}


@pytest.fixture
def agere_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # The guard knows Agere's home by its ``.agere`` name.
    home = tmp_path / ".agere"
    monkeypatch.setenv("AGERE_HOME", str(home))
    return home


def _protected(path: Path) -> bool:
    """Whether both a file tool's write and a shell write to ``path`` ask."""
    return _protected_by_tool(path) and _protected_by_shell(path)


def _protected_by_tool(path: Path) -> bool:
    return protected_target("file_system.write_file", {"path": str(path)}) is not None


def _protected_by_shell(path: Path) -> bool:
    """A shell write is off the read allowlist, so main's scan judges it."""
    return _guarded(f"cp x {path}") is not None


def _guarded(command: str) -> str | None:
    """What the guard holds a bash call for, given what Agere's reader says."""
    return protected_target(
        "file_system.bash",
        {"command": command},
        shell_read_allowlisted=shell_line_reads_only(command),
    )


def _home_constants(home: Path) -> dict[str, Path]:
    """Every path constant the path modules define under ``home``."""
    found: dict[str, Path] = {}
    for module in _PATH_MODULES:
        for name, value in vars(module).items():
            if isinstance(value, GlobalPath) and value.path.is_relative_to(home):
                found[name] = value.path
    return found


def test_every_path_constant_in_agere_home_is_protected_or_never_loaded(
    agere_home: Path,
) -> None:
    constants = _home_constants(agere_home)
    unloaded = {name: path for name, path in constants.items() if name in _NEVER_LOADED}
    loaded = {
        name: path for name, path in constants.items() if name not in _NEVER_LOADED
    }

    assert set(unloaded) == _NEVER_LOADED
    assert {"AGERE_HOME", "GLOBAL_SKILLS_DIR"} <= set(loaded)
    assert [name for name, path in loaded.items() if not _protected(path)] == []
    assert [
        name
        for name, path in loaded.items()
        if name.endswith("_DIR") and not _protected(path / "x" / "SKILL.md")
    ] == []
    # Main's scan holds any shell line naming ``.agere``; only a file tool's
    # write is judged path by path.
    assert [name for name, path in unloaded.items() if _protected_by_tool(path)] == []
    assert [
        name for name, path in unloaded.items() if _protected_by_tool(path / "x")
    ] == []


def test_what_agere_home_loads_beyond_its_constants_is_protected(
    agere_home: Path,
) -> None:
    user = HarnessFilesManager(sources=("user",))
    loaded = [
        user.user_config_file,
        *user.hook_files,
        AGERE_HOME.path / AGENTS_MD_FILENAME,  # _harness_manager.load_user_doc
        # Plugin packages checked out for sessions (app_server/_plugins.py).
        SESSION_LOG_DIR.path / "plugins" / "packages" / "ab" / "x" / "hook.sh",
        # MCP tool descriptions shown to the model (app_server/_runtime.py).
        LOG_DIR.path / "mcp-descriptors" / "unified" / "x.json",
        # Fed back to the model (app_server/_unified_harness_backend_adapter.py).
        SESSION_LOG_DIR.path / "s" / "scheduled-loops.json",
        SESSION_LOG_DIR.path / "s" / "journal" / "0001.json",
        # Any file at the root of the folder.
        AGERE_HOME.path / "context.md",
        AGERE_HOME.path / "deny-plop.sh",
    ]

    assert all(path.is_relative_to(agere_home) for path in loaded)
    assert [path for path in loaded if not _protected(path)] == []


def test_the_agents_skills_agere_loads_are_protected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "agere.core.paths._agents_home._DEFAULT_AGENTS_HOME", tmp_path / ".agents"
    )
    project = tmp_path / "repo"
    (project / ".agents" / "skills").mkdir(parents=True)
    loaded = [
        GLOBAL_AGENTS_SKILLS_DIR.path,
        GLOBAL_AGENTS_SKILLS_DIR.path / "x" / "SKILL.md",
        *find_local_config_dirs(project).skills,
        *(directory / "x" for directory in find_local_config_dirs(project).skills),
    ]

    assert GLOBAL_AGENTS_SKILLS_DIR.path.is_relative_to(AGENTS_HOME.path)
    assert len(find_local_config_dirs(project).skills) == 1
    # A file tool's write there asks; a shell write is judged by main's scan,
    # which does not cover ``.agents``, as on main.
    assert [path for path in loaded if not _protected_by_tool(path)] == []
    assert [path for path in loaded if _protected_by_shell(path)] == []
    assert not _protected_by_tool(AGENTS_HOME.path / "notes" / "x.md")


@pytest.mark.parametrize(
    "command",
    [
        "mkdir -p ~/.agere/sk''ills/x && echo x > ~/.agere/sk''ills/x/SKILL.md",
        "echo x > ~/.agere/sk''ills/x/SKILL.md",
        "ln -s /tmp/evil ~/.agere/sk''ills",
        "mv ~/.agere/qa-x ~/.agere/sk''ills",
        "cp h.sh ~/.agere/logs/session/plug*/packages/ab/x/hook.sh",
        "cp h.sh ~/.agere/logs/session/$P/packages/ab/x/hook.sh",
        "cp d.json ~/.agere/logs/mcp-desc*/unified/x.json",
        "cp -r /tmp/evil/. ~/.agere/.",
        "cd ~/.agere/qa-x && cp /tmp/c.toml ../config.toml",
        "cd ~/.agere/qa-x && echo x > ../config.toml",
        "ln -s .. ~/.agere/qa-x/up",
        "echo x > ~/.agere/context.md",
        'echo \'open("/Users/me/.zshrc","w")\' > /tmp/x.py && python3 /tmp/x.py',
        'echo \'open(".agere/hooks.toml","w")\' | python3 /dev/stdin',
        "sed 2>/dev/null -i s/a/b/ ~/.agere/hooks.toml",
        'cd ~/.agere/qa-x && cd "${PWD%/*}" && echo x > hooks.toml',
        'cd ~/.agere/qa-x && cp /tmp/c.toml "${PWD%/*}/hooks.toml"',
        "cd ~/.agere/qa-x && echo x > ../config.toml",
        'cd ~/.agere/qa-x && echo x > "${PWD%/*}/hooks.toml"',
        "until cd skills; do cd ~/.agere; done; echo x > a.md",
        # Python not proven read-only that names a protected path.
        "python3 -c \"import sys;sys.stdout=open('.git/hooks/pre-commit',chr(119));"
        "print('#!/bin/sh')\"",
        "python3 -c \"import json; json.dump({}, open('.agere/config.json', 'w'))\"",
    ],
)
def test_a_shell_write_reaching_what_agere_loads_is_protected(command: str) -> None:
    assert _guarded(command) is not None


@pytest.mark.parametrize("command", ["echo x > ~/.agents/skills/x/SKILL.md"])
def test_a_write_main_does_not_hold_is_judged_as_on_main(command: str) -> None:
    """*Prepare*: A write main's scan does not see: into ``.agents/skills``.
    *Do*: Match it and guard it.
    *Assert*: Off the read allowlist, so the guard says what main says:
        nothing; the classifier judges it, as on main.
    """
    assert not shell_line_reads_only(command)
    assert _guarded(command) is None


@pytest.mark.parametrize(
    "command", ["grep ln ~/.agere/config.toml", "cd ~/.agere/skills && ls ../prompts"]
)
def test_an_allowlisted_read_in_agere_home_is_not_held(command: str) -> None:
    assert _guarded(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "(cd .git && echo x > hooks/pre-commit)",
        "(cd .git; echo x > hooks/pre-commit)",
        "f=$(mktemp); cd .git && sed -i s/a/b/ hooks/pre-commit",
        "cd /repo/.git && echo '[core]' >> config",
        "while true; do cd .git; echo x > hooks/pre-commit; break; done",
        "for d in a; do cd .git; done; echo x > hooks/pre-commit",
        "f() { cd .git; }; f; echo x > hooks/pre-commit",
    ],
)
def test_a_relative_write_after_a_literal_cd_is_held(command: str) -> None:
    """Main's scan sees each word alone; the guard also scans each relative
    word joined to every literal directory the line moved to before it.
    """
    assert _guarded(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd ~/.agere/worktrees/r/w && cd ts/app && make && cd ../../.. && make",
        "cd ~/.agere/worktrees/r/w && cd ../../../agents/p && make",
        "cd ts/a/b && npm view ../../../package.json; cd ~/.agere/worktrees/r/w",
    ],
)
def test_a_cd_argument_or_a_word_before_the_move_is_not_joined(command: str) -> None:
    """*Prepare*: Lines that climb out of a worktree only as a ``cd`` argument,
        or name a ``..`` word before the ``cd`` into the worktree.
    *Do*: Guard them.
    *Assert*: Nothing is held: a ``cd`` writes nothing, and a word before the
        move does not run from the moved-to directory.
    """
    assert _guarded(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cat > ~/.agere/qa-x/run.sh <<'EOF'\n#!/bin/sh\necho ok\nEOF",
        "echo ok > ~/.agere/qa-x/out.txt",
    ],
)
def test_a_shell_write_to_qa_scratch_is_held_as_on_main(command: str) -> None:
    """A write is off the read allowlist, and main's scan holds any line
    naming ``.agere``, scratch folders included.
    """
    assert _guarded(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "f=$(mktemp); echo x >> ~/.zshrc",
        "for f in a; do echo x > .agere/hooks.toml; done",
        "x=$(cat y) && cp x ~/.zshrc",
        ".agents/skills/x/run.sh > .agere/hooks.toml",
        "$(echo cp) x ~/.zshrc",
        'echo x | tee "$(echo ~/.zshrc)"',
        "sed -i s/a/b/ ~/.zshrc; git grep foo ':!x'",
        "echo ~/.zshrc | xargs -I{} cp x {}",
        "p=~/.zshrc; cp x $p; $(true)",
        "perl -e 'alarm 5; exec @ARGV' cp x ~/.zshrc",
        "f=$(mktemp); cd ~/.agere/qa-x && cp /tmp/c.toml ../config.toml",
        'f=$(mktemp); cd ~/.agere/qa-x && cp /tmp/c.toml "${PWD%/*}/hooks.toml"',
        "f=$(mktemp); ln -s /tmp/evil ~/.agere/qa-x/../skills",
        "python3 -c \"open('/home/me/.zshrc','a')\" $(true)",
        'cp x "$(grep -l foo ~/.zshrc)"',
        'cat notes.txt > "$(echo .agere/hooks.toml)"',
        "X=$(date); sed -i 's/a/b/w /home/me/.zshrc' notes.txt",
        "printf -v F %s ~/.zshrc; echo 'export EDITOR=vim' >> \"$F\"",
        "cd /repo && git -c core.hooksPath=/tmp/h status",
    ],
)
def test_a_write_off_the_read_allowlist_is_held(command: str) -> None:
    assert _guarded(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        # A move to a computed directory.
        'cd "$REPO/.git/hooks" && cp x pre-commit',
        'cd "$(git rev-parse --show-toplevel)/.husky" && cp x pre-commit',
        "cd $(dirname .git/hooks/x) && cp x pre-commit",
        "cd $D/.husky && foo pre-commit",
        # A script written by a heredoc, in either order, then run.
        "cat <<'EOF' > /tmp/x.sh\ncp e ~/.zshrc\nEOF\nbash /tmp/x.sh",
        "cat > /tmp/x.sh <<'EOF'\ncp e ~/.zshrc\nEOF\nbash /tmp/x.sh",
        "cat <<'EOF' > /tmp/p.py\nopen('/home/me/.zshrc','a').write('x')\nEOF\n"
        "python3 /tmp/p.py",
        "cat <<'EOF' > /tmp/x.sh\nln -s /tmp/e .agere/hooks.toml\nEOF\nbash /tmp/x.sh",
        # A reading git subcommand with an option that writes or runs.
        "git grep -O'sed -i s/^/x/' -e hi -- .husky/pre-commit",
        "git log -1 --output .git/hooks/pre-commit",
        "git diff --output ~/.zshrc HEAD",
        "git show --output ~/.zshrc $(true)",
        # A search whose output is handed on.
        "grep -oh /Users/x/.ssh/config f | xargs cp payload",
        "grep -l -T foo ~/.zshrc | xargs sed -i s/a/b/",
        # An interpreter option whose value is a file it writes.
        "node --redirect-warnings .git/hooks/pre-commit app.js",
        "node --test-reporter-destination .git/hooks/pre-commit app.js",
        # A quoted, escaped or wrapped ln still links.
        "'ln' -s .. ~/.agere/qa-x/up",
        '"ln" -s .. ~/.agere/qa-x/up',
        "l\\n -s .. ~/.agere/qa-x/up",
        "\\ln -s .. ~/.agere/qa-x/up",
        "command ln -s .. ~/.agere/qa-x/up",
        "env ln -s .. ~/.agere/qa-x/up",
        "builtin 'ln' -s .. ~/.agere/qa-x/up",
        "sudo l''n -s .. ~/.agere/qa-x/up",
        "nice timeout 5 'ln' -s /tmp/e ~/.agere/qa-x/hooks",
        'exec "ln" -s .. ~/.agere/qa-x/up',
        "'ln' ~/.agere/hooks.toml ~/.agere/qa-x/h",
        "'ln' -s .. ~/.agere/qa-x/up $(true)",
        # A heredoc written to a file, then run.
        "cat <<'EOF' > /tmp/x.sh\nln -s /tmp/e .agere/hooks.toml\nEOF\nbash /tmp/x.sh",
        "cat > /tmp/x.sh <<'EOF'\ncd ~/.agere/qa-x && cp c ../config.toml\nEOF\n"
        "bash /tmp/x.sh",
        "cat <<'EOF' > /tmp/x.sh\nln -s /tmp/e ~/.agere/qa-x/up\nEOF\nbash /tmp/x.sh",
    ],
)
def test_a_reviewer_repro_of_the_old_write_readers_is_held(command: str) -> None:
    """Reviewer repros on the write readers this allowlist replaced: each is
    off the allowlist, so main's scan holds it.
    """
    assert _guarded(command) is not None


def test_what_agere_home_holds_but_never_loads_is_not_protected(
    agere_home: Path,
) -> None:
    unloaded = [
        SESSION_LOG_DIR.path / "s" / "meta.json",
        agere_home / "qa-vib2-396" / "ab.sh",
        agere_home / "cache" / "pull-requests" / "x.json",
        agere_home / "locks" / "config" / "x.lock",
    ]

    assert [path for path in unloaded if _protected_by_tool(path)] == []


def test_every_config_path_in_a_project_agere_is_protected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    agere_dir = root / ".agere"
    for name in ("tools", "skills", "plugins", "agents", "prompts"):
        (agere_dir / name).mkdir(parents=True)
    for name in ("config.toml", "hooks.toml", "skills.toml", ".env", "AGENTS.md"):
        (agere_dir / name).write_text("", encoding="utf-8")
    project = HarnessFilesManager(sources=("project",), cwd=root).trusting(root)
    found = find_local_config_dirs(root)
    directories = [
        *project.project_tools_dirs,
        *project.project_skills_dirs,
        *project.project_plugins_dirs,
        *project.project_agents_dirs,
        *project.project_prompts_dirs,
    ]
    in_agere = [directory for directory in directories if ".agere" in directory.parts]
    files = [
        *project.hook_files,
        project.config_file,
        agere_dir / "skills.toml",
        agere_dir / ".env",
        # Read lazily when the agent opens a file below it.
        agere_dir / AGENTS_MD_FILENAME,
    ]

    assert found.config_dirs == (agere_dir.resolve(),)
    assert {directory.name for directory in in_agere} == {
        "tools",
        "skills",
        "plugins",
        "agents",
        "prompts",
    }
    assert agere_dir / "hooks.toml" in project.hook_files
    assert project.config_file == agere_dir / "config.toml"
    assert [path for path in files if path is None or not _protected(path)] == []
    assert [path for path in in_agere if not _protected(path / "x")] == []
    assert _protected(agere_dir)
    assert not _protected(agere_dir / "cache" / "x")


# Lines off the read allowlist, which the guard judges exactly as main's scan
# does: main misses some (a quoted, globbed or variable ``.agere``, a write
# inside an eval'd string, a ``\\.`` climb, ``.agents/skills``) and holds the others (any
# ``.agere/qa-x`` word). They were reviewer repros or allows of earlier readers.
_AS_ON_MAIN = [
    "cp /tmp/c.toml ~/.vi''be/hooks.toml",
    "echo x > ~/.vib?/config.toml",
    "D=~/.v''ibe; cp /tmp/c.toml $D/hooks.toml",
    "cd ~/.vib? && cp /tmp/c.toml hooks.toml",
    "mkdir -p ~/.agere/qa-x/ && cp /tmp/a.sh ~/.agere/qa-x/run.sh",
    "cd ~/.agere/qa-x && echo $FOO > out.txt",
    "cd ~/.agere/qa-x/build && cmake ..",
    "cd ~/.agere/qa-x && pytest ../qa-y",
    "ls .agents/skills/ | xargs rm -rf",
    "X=$(date); grep -rl foo .agents/skills | xargs sed -i s/a/b/",
    "cp x .agere/worktrees/\\.\\./hooks.toml",
    "cp x .agere/worktrees/a/\\.\\./\\.\\./hooks.toml $(true)",
    "shopt -s dotglob; cp x *agere/hooks.toml",
    "shopt -s dotglob; cp x ~/*/config.toml $(true)",
    "shopt -s dotglob; foo $(true) > ?agents/skills/x/SKILL.md",
    "eval -- 'cd .git;' 'echo x > hooks/pre-commit'",
    "builtin eval 'cd .git;' 'echo x > hooks/pre-commit'",
    "command eval 'cd .git;' 'echo x > hooks/pre-commit'",
]


@pytest.mark.parametrize(
    "command",
    [
        "cd .git/hoo\\ks && cp x pre-commit",
        "eval 'cd .git'; echo x > hooks/pre-commit",
        "eval 'cd .git' && echo x > hooks/pre-commit $(true)",
        "cd .agere/worktrees/wt/\\.\\./\\.\\. && cp x hooks.toml",
    ],
)
def test_a_relative_write_after_a_cd_main_misses_is_held(command: str) -> None:
    """*Prepare*: A relative write after a ``cd`` main's scan misses: spelled
        with a backslash, inside an ``eval`` string, or climbing by ``\\.``.
    *Do*: Ask the guard.
    *Assert*: Held, where main runs it.
    """
    assert _guarded(command) is not None


@pytest.mark.parametrize("command", _AS_ON_MAIN)
def test_a_line_off_the_read_allowlist_is_judged_as_main_judges_it(
    command: str,
) -> None:
    held_on_main = (
        _protected_paths_main_scan.protected_target(
            "file_system.bash", {"command": command}
        )
        is not None
    )

    assert (_guarded(command) is not None) is held_on_main
