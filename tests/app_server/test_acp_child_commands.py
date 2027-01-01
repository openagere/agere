"""Plugin execution commands: registration, queued bindings and refused texts.

Two test providers register through the same mechanism, so the command layer
is not one vendor's: each plugin agent with an ``[execution]`` binding becomes
a command whose id, word and revision the host resolves once per Session. A
queued prompt keeps that binding, and a text that is not the user's own — an
injected message, a quote, a code block — starts nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from agere.app_server._plugin_commands import (
    CommandBindingRefused,
    PluginCommand,
    binding_matches,
    check_command_binding,
    command_views,
    legacy_command_hint,
    plugin_commands,
    typed_command,
)
from agere.core.agents.models import AgentProfile, AgentSafety, AgentType
from agere.core.plugins._compatibility import DetectedPluginFormat
from agere.core.plugins._execution import PluginAgentExecution
from agere.core.plugins._native import PluginAgentDefinition, PluginDescriptor
from agere.core.skills.models import SkillScope


def _provider(
    plugin: str, agent: str, command: str, *, revision: str = "rev-1"
) -> tuple[PluginAgentDefinition, PluginDescriptor]:
    """One test provider: a plugin with one execution-bound agent."""
    execution = PluginAgentExecution(
        kind="acp",
        adapter="agy",
        command=command,
        program="agy",
        arguments=("acp",),
        plan_mode="plan",
        purposes=("plan", "review"),
    )
    definition = PluginAgentDefinition(
        plugin_name=plugin,
        name=f"{plugin}:{agent}",
        source_name=agent,
        source_file=Path(f"{plugin}/com.openagere.app/agents/{agent}.toml"),
        profile=AgentProfile(
            name=f"{plugin}:{agent}",
            display_name=agent.title(),
            description=f"{plugin} plans and reviews.",
            safety=AgentSafety.NEUTRAL,
            agent_type=AgentType.SUBAGENT,
        ),
        execution=execution,
    )
    descriptor = PluginDescriptor(
        name=plugin,
        version="0.1.0",
        description=f"{plugin} plugin.",
        root=Path(plugin),
        manifest_path=Path(plugin) / "plugin.json",
        data_root=Path(plugin) / "data",
        staging_root=Path(plugin) / "data",
        namespace=plugin,
        scope=SkillScope.GLOBAL,
        source_format=DetectedPluginFormat.AGENT_PLUGINS_1_0,
        tool_overrides={},
        private_metadata={},
        manifest_digest=f"manifest-{revision}",
        content_digest=revision,
    )
    return definition, descriptor


def _registered(
    providers: list[tuple[str, str, str]], *, revision: str = "rev-1"
) -> tuple[PluginCommand, ...]:
    pairs = [
        _provider(plugin, agent, command, revision=revision)
        for plugin, agent, command in providers
    ]
    commands, _issues = plugin_commands(
        [definition for definition, _plugin in pairs],
        [plugin for _definition, plugin in pairs],
    )
    return commands


def test_registered_provider() -> None:
    """*Prepare*: Two test providers, each naming its own command word, and a
        third claiming a word one of them already has.
    *Do*: Register them all through the same mechanism, then map the result
        into the command list a client reads.
    *Assert*: Both providers are registered, with the id and revision the
        binding carries; the duplicate word is refused, not doubled.
    """
    commands = _registered([
        ("alpha", "first", "alpha"),
        ("beta", "second", "beta"),
        ("gamma", "third", "alpha"),
    ])

    assert [(command.command_id, command.command) for command in commands] == [
        ("alpha:first", "alpha"),
        ("beta:second", "beta"),
    ]
    assert all(command.revision == "rev-1" for command in commands)
    assert all(command.program == "agy" for command in commands)
    assert all(command.arguments == ("acp",) for command in commands)
    views = command_views(commands)
    dumped = views[0].model_dump(by_alias=True)
    assert dumped["commandId"] == "alpha:first"
    assert (
        views[0].input_hint
        == "<task> | plan <task> | review [scope] | ask <task> | implement <task> | model [refresh | reset | <model>] | permissions [simple | detailed | reset | revoke <id>] | continue <task> | resume <task> | refine <task> | retry | reset | doctor"
    )
    subcommands = {item["name"]: item for item in dumped["subcommands"]}
    assert list(subcommands) == [
        "plan",
        "review",
        "ask",
        "implement",
        "model",
        "permissions",
        "continue",
        "resume",
        "refine",
        "retry",
        "reset",
        "doctor",
    ]
    assert subcommands["model"]["inputHint"] == "[refresh | reset | <model>]"
    assert subcommands["permissions"]["inputHint"] == (
        "[simple | detailed | reset | revoke <id>]"
    )
    assert subcommands["plan"]["inputHint"] == "<task>"
    assert subcommands["doctor"]["inputHint"] is None
    assert [(view.name, view.command_id, view.revision) for view in views] == [
        ("alpha", "alpha:first", "rev-1"),
        ("beta", "beta:second", "rev-1"),
    ]
    # The duplicate word is reported once, and names the agent that kept it.
    pairs = [_provider("alpha", "first", "alpha"), _provider("gamma", "third", "alpha")]
    _commands, issues = plugin_commands(
        [definition for definition, _plugin in pairs],
        [plugin for _definition, plugin in pairs],
    )
    assert len(issues) == 1
    assert "gamma:third" in issues[0] and "alpha:first" in issues[0]


def test_typed_command_parses_model_subcommands() -> None:
    commands = _registered([("agy", "agy", "agy")])
    bare = typed_command("/agy model", commands)
    assert bare is not None and bare.action == "model" and bare.model_arg is None
    assert bare.needs_runner is True
    refresh = typed_command("/agy model refresh", commands)
    assert refresh is not None and refresh.action == "model"
    assert refresh.model_arg == "refresh" and refresh.needs_runner is True
    reset = typed_command("/agy model reset", commands)
    assert reset is not None and reset.action == "model"
    assert reset.model_arg == "reset" and reset.needs_runner is False
    named = typed_command("/agy model claude-opus-5-5", commands)
    assert named is not None and named.action == "model"
    assert named.model_arg == "claude-opus-5-5" and named.needs_runner is True


def test_session_allow_all_requires_verified_reads(tmp_path: Path) -> None:
    from acp import schema

    from agere.app_server._acp_children import PermissionRequest
    from agere.app_server._acp_children._permissions import (
        SESSION_ALLOW_ALL_KEY,
        classify_with_grant,
    )

    # Benign metadata keys on execute remain eligible for session allow-all.
    exec_meta = PermissionRequest(
        "s",
        "t1",
        "inspect data",
        (),
        tool_kind="execute",
        raw_input={
            "CommandLine": "jq . data.json",
            "Cwd": str(tmp_path),
            "WaitMsBeforeAsync": 5000,
            "toolSummary": "Inspect data",
        },
    )
    decision, grant = classify_with_grant(
        exec_meta,
        read_only=True,
        auto_approve=False,
        allowed_kinds=set(),
        workspace=tmp_path,
    )
    assert decision == "ask"
    assert grant is not None and grant.reader == "reader:jq"
    assert (
        classify_with_grant(
            exec_meta,
            read_only=True,
            auto_approve=False,
            allowed_kinds={SESSION_ALLOW_ALL_KEY},
            workspace=tmp_path,
        )[0]
        == "allow"
    )

    unverified: tuple[tuple[schema.ToolKind, object], ...] = (
        ("other", None),
        ("other", {"target": "src/app.py"}),
        ("execute", {"command": "ruff format sample.py"}),
        ("execute", {"command": "pytest -q"}),
        ("execute", {"command": "unknown-tool"}),
        ("execute", {"command": "python script.py", "SafeToAutoRun": True}),
        ("execute", {"command": "jq . data.json", "description": {"path": ".env"}}),
        ("execute", {"command": "git status", "cwd": "sub"}),
        ("execute", {"command": "rg --hidden pattern src/"}),
    )
    for kind, raw in unverified:
        assert classify_with_grant(
            PermissionRequest("s", "t", "inspect", (), tool_kind=kind, raw_input=raw),
            read_only=True,
            auto_approve=False,
            allowed_kinds={SESSION_ALLOW_ALL_KEY},
            workspace=tmp_path,
        ) == ("ask", None), raw

    for mutating in ("edit", "delete", "move", "switch_mode"):
        assert classify_with_grant(
            PermissionRequest("s", "m", mutating, (), tool_kind=mutating),
            read_only=True,
            auto_approve=False,
            allowed_kinds={SESSION_ALLOW_ALL_KEY},
            workspace=tmp_path,
        ) == ("deny", None)
    for guarded in (
        PermissionRequest(
            "s",
            "g1",
            "cat env",
            (),
            tool_kind="execute",
            raw_input={"command": "python -c 'open(\".env\")'"},
        ),
        PermissionRequest(
            "s",
            "g2",
            "outside",
            (),
            tool_kind="execute",
            raw_input={"command": "python ../outside.py"},
        ),
        PermissionRequest(
            "s",
            "g3",
            "outside cwd",
            (),
            tool_kind="execute",
            raw_input={"command": "pytest", "cwd": ".."},
        ),
        PermissionRequest(
            "s",
            "g4",
            "read env",
            (),
            tool_kind="read",
            locations=(str(tmp_path / ".env"),),
        ),
        PermissionRequest(
            "s",
            "g5",
            "unknown key",
            (),
            tool_kind="execute",
            raw_input={"command": "pytest", "unknown": True},
        ),
        PermissionRequest(
            "s", "g6", "other env", (), tool_kind="other", raw_input={"path": ".env"}
        ),
        PermissionRequest(
            "s",
            "g7",
            "redirect write",
            (),
            tool_kind="execute",
            raw_input={"command": "echo bad > src/app.py"},
        ),
        PermissionRequest(
            "s",
            "g8",
            "redirect append",
            (),
            tool_kind="execute",
            raw_input={"command": "python gen.py >> out.txt"},
        ),
        PermissionRequest(
            "s",
            "g9",
            "rm file",
            (),
            tool_kind="execute",
            raw_input={"command": "rm src/app.py"},
        ),
        PermissionRequest(
            "s",
            "g10",
            "ps remove",
            (),
            tool_kind="execute",
            raw_input={"command": "Remove-Item src/app.py"},
        ),
        PermissionRequest(
            "s",
            "g11",
            "ps set-content",
            (),
            tool_kind="execute",
            raw_input={"command": "Set-Content src/app.py x"},
        ),
        PermissionRequest(
            "s",
            "g12",
            "git commit",
            (),
            tool_kind="execute",
            raw_input={"command": "git commit -m x"},
        ),
        PermissionRequest(
            "s",
            "g13",
            "git checkout",
            (),
            tool_kind="execute",
            raw_input={"command": "git checkout -- src/app.py"},
        ),
        PermissionRequest(
            "s",
            "g14",
            "sed inplace",
            (),
            tool_kind="execute",
            raw_input={"command": "sed -i s/a/b/ src/app.py"},
        ),
        PermissionRequest(
            "s",
            "g15",
            "env glob",
            (),
            tool_kind="execute",
            raw_input={"command": "cat .env*"},
        ),
        PermissionRequest(
            "s",
            "g16",
            "pem glob",
            (),
            tool_kind="execute",
            raw_input={"command": "cat *.pem"},
        ),
        PermissionRequest(
            "s",
            "g17",
            "ssh key glob",
            (),
            tool_kind="execute",
            raw_input={"command": "cat id_rsa*"},
        ),
    ):
        assert classify_with_grant(
            guarded,
            read_only=True,
            auto_approve=False,
            allowed_kinds={SESSION_ALLOW_ALL_KEY},
            workspace=tmp_path,
        ) == ("ask", None), guarded.title

    # A display hint cannot turn shell syntax into a verified reader.
    assert classify_with_grant(
        PermissionRequest(
            "s",
            "t",
            "search",
            (),
            tool_kind="execute",
            raw_input={"command": 'rg "a -> b" src/', "description": "Find arrows"},
        ),
        read_only=True,
        auto_approve=False,
        allowed_kinds={SESSION_ALLOW_ALL_KEY},
        workspace=tmp_path,
    ) == ("ask", None)


@pytest.mark.parametrize("windows", [True, False])
def test_allow_all_inspections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    from agere.app_server._acp_children import PermissionRequest, _permissions

    monkeypatch.setattr(_permissions, "is_windows", lambda: windows)
    (tmp_path / "src").mkdir()
    (tmp_path / "other").mkdir()
    session = {_permissions.SESSION_ALLOW_ALL_KEY}

    def classify(command: str, cwd: str, grants: set[str], *locations: str):
        return _permissions.classify_with_grant(
            PermissionRequest(
                "s",
                "t",
                "inspect",
                (),
                tool_kind="execute",
                locations=locations,
                raw_input={
                    "CommandLine": command,
                    "Cwd": cwd,
                    "toolSummary": "Inspect",
                },
            ),
            workspace=tmp_path,
            read_only=True,
            auto_approve=False,
            allowed_kinds=grants,
            sensitive_patterns=["**/private.txt"],
        )

    for command, cwd in (
        ("git status; git diff --stat", "."),
        ("git status --short && git diff --name-only", "."),
        ('rg -n "class (A|B)" src', "."),
        ('rg -i "foo(bar|baz)" src', "."),
        ("git status", str(tmp_path / "src")),
        ("Get-Content README.md", "src"),
        ("cat README.md", "src"),
    ):
        decision, grant = classify(command, cwd, set())
        assert decision == "ask" and grant and not grant.reader, (command, cwd)
        assert classify(command, cwd, session) == ("allow", None)
        assert classify(command, cwd, {grant.key}) == ("allow", None)
        assert classify(command, cwd, session | {grant.denial}) == ("deny", None)

    _, specific = classify("cat README.md", "src", set())
    assert specific is not None
    assert classify("cat README.md", "other", {specific.key})[0] == "ask"
    assert classify("rg -n 'class (A|B)' src", ".", session)[0] == (
        "ask" if windows else "allow"
    )
    for command in (
        'rg -n "a|b" src/.env',
        'rg -n "a|b" src/../other',
        'rg -n "a|b" src --pre=cmd',
        "git status; git checkout main",
        "git status; git diff --output=copy",
        "git status && jq . file",
        "git status; cat .env",
        "git status; git diff > out",
        "git status; git diff --ext-diff",
        "git status; git status\nrm file",
        "rg -n 'a|b' ../outside",
        "rg -n 'a|b' .env",
        "rg -n 'a|b' --hidden",
        "rg -n 'a|b' src -g '*.py'",
        "rg -n 'a|b' src --pre=cmd",
        "rg -n 'a|b' src; rm file",
        'rg -n "$(touch x)" src',
        "rg -n '(a)' src | sh",
        "rg -n '--pre=cmd' src",
        "pwsh -Command 'git status'",
        "Get-ChildItem src -Recurse",
    ):
        assert classify(command, ".", session) == ("ask", None), command
    for command in (
        "cat .env",
        "cat ../outside",
        "cat private.txt",
        "git -C .. status",
        "jq . data.json",
    ):
        assert classify(command, "src", session) == ("ask", None), command
    assert classify("git status", "src", session, ".env") == ("ask", None)
    assert classify("git status", "src/../other", session) == ("ask", None)

    # Local Git configuration can change after approval.
    git = tmp_path / "src" / ".git"
    git.mkdir()
    (git / "config").write_text("[core]\nfsmonitor = hook\n", encoding="utf-8")
    assert classify("git status", "src", session) == ("ask", None)


def test_allow_all_fetch_is_limited_to_simple_reads(tmp_path: Path) -> None:
    from agere.app_server._acp_children import PermissionRequest, _permissions

    def classify(extra: dict[str, object], *keys: str):
        return _permissions.classify_with_grant(
            PermissionRequest(
                "s",
                "t",
                "fetch",
                (),
                tool_kind="fetch",
                raw_input={"url": "https://example.org/doc", **extra},
            ),
            workspace=tmp_path,
            read_only=True,
            auto_approve=False,
            allowed_kinds={_permissions.SESSION_ALLOW_ALL_KEY, *keys},
        )

    for method in ("GET", "head"):
        assert classify({"method": method}) == ("allow", None)
    unverified: tuple[dict[str, object], ...] = (
        {"method": "POST"},
        {"method": None},
        {"body": "data"},
        {"headers": {"x-secret": "value"}},
        {"download": "out"},
        {"params": {}},
    )
    for extra in unverified:
        assert classify(extra) == ("ask", None)
        assert classify(extra, "deny:https://example.org") == ("deny", None)


def test_queue_revision() -> None:
    """*Prepare*: A command registered at one plugin revision.
    *Do*: Resolve a typed text against it, then against the same command after
        the plugin's content changed, and check the queued binding.
    *Assert*: Each resolution carries the revision in force, and a binding of
        the old revision no longer matches the changed plugin.
    """
    before = _registered([("alpha", "first", "alpha")], revision="rev-1")
    after = _registered([("alpha", "first", "alpha")], revision="rev-2")

    queued = typed_command("/alpha plan fix the search", before)
    assert queued is not None
    assert queued.command.revision == "rev-1"
    assert queued.plan is True
    assert queued.task == "fix the search"

    again = typed_command("/alpha plan fix the search", after)
    assert again is not None
    assert again.command.revision == "rev-2"
    assert not binding_matches(
        queued.command.command_id, queued.command.revision, after
    )
    assert binding_matches(again.command.command_id, again.command.revision, after)


def test_injected_command_rejected() -> None:
    """*Prepare*: A command registered for the Session.
    *Do*: Hand the resolver the texts that look like a command but are not the
        user's own, and the texts that are.
    *Assert*: Only the user's own texts start the command; the retired
        ``/alpha-plan`` spelling only names the command it became.
    """
    commands = _registered([("alpha", "first", "alpha")])

    assert typed_command("/alpha plan fix it", commands, injected=True) is None
    assert typed_command("```\n/alpha fix it\n```", commands) is None
    assert typed_command("> /alpha fix it", commands) is None
    assert typed_command("please run /alpha fix it", commands) is None
    assert typed_command("/unknown fix it", commands) is None
    assert typed_command("fix it", commands) is None
    assert typed_command("/alpha-plan fix it", commands) is None

    plain = typed_command("/alpha fix it", commands)
    assert (
        plain is not None
        and plain.plan is False
        and plain.review is False
        and plain.task == "fix it"
    )
    planned = typed_command("/alpha plan fix it", commands)
    assert (
        planned is not None
        and planned.plan is True
        and planned.review is False
        and planned.task == "fix it"
    )
    reviewed = typed_command("/alpha review main..HEAD", commands)
    assert (
        reviewed is not None
        and reviewed.plan is False
        and reviewed.review is True
        and reviewed.task == "main..HEAD"
    )
    bare_review = typed_command("/alpha review", commands)
    assert (
        bare_review is not None
        and bare_review.review is True
        and bare_review.task == ""
    )
    bare = typed_command("/alpha", commands)
    assert (
        bare is not None
        and bare.plan is False
        and bare.review is False
        and bare.task == ""
    )
    assert legacy_command_hint("/alpha-plan fix it", commands) == (
        "`/alpha-plan` is not a command: use `/alpha plan <task>`."
    )


def test_a_client_command_claim_is_checked_against_the_session() -> None:
    """*Prepare*: A command registered for the Session at one revision.
    *Do*: Ask the server to resolve a prompt with the claim it carries, with a
        claim that drifted, with a claim whose text starts nothing, and with a
        text that is not the user's own.
    *Assert*: Only the claim the server's own resolution backs is accepted.
    """
    commands = _registered([("alpha", "first", "alpha")], revision="rev-1")
    backed = ("alpha:first", "rev-1")

    accepted = check_command_binding(
        "/alpha plan fix it", backed, commands, injected=False
    )
    assert accepted is not None and accepted.plan is True
    assert check_command_binding("fix it", None, commands, injected=False) is None
    for text, claim in (
        ("/alpha plan fix it", ("alpha:first", "rev-2")),
        ("/alpha plan fix it", ("beta:second", "rev-1")),
        ("fix it", ("alpha:first", "rev-1")),
        ("/alpha plan fix it", ("alpha:first", "rev-1")),
    ):
        injected = text.startswith("/alpha") and claim == backed
        try:
            check_command_binding(text, claim, commands, injected=injected)
        except CommandBindingRefused:
            continue
        raise AssertionError(f"claim {claim} on {text!r} was accepted")


def test_typed_command_handles_tabs_and_preserves_multiline_newlines() -> None:
    commands = _registered([("alpha", "first", "alpha")])
    tabbed = typed_command("/alpha\tplan\tline 1\nline 2\n  indented", commands)
    assert tabbed is not None
    assert tabbed.plan is True
    assert tabbed.task == "line 1\nline 2\n  indented"

    multiline = typed_command("/alpha inspect:\n```\na = 1\nb = 2\n```", commands)
    assert multiline is not None
    assert multiline.task == "inspect:\n```\na = 1\nb = 2\n```"


def test_readonly_shell_guardrails_block_windows_drive_paths_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server._acp_children import _permissions
    from agere.app_server._acp_children._acp_client import PermissionRequest

    monkeypatch.setattr(_permissions, "is_windows", lambda: False)
    for dangerous in (
        "get-content -LiteralPath:C:\\Users\\victim\\.ssh\\id_rsa",
        "type \\\\server\\share\\secret.txt",
    ):
        req = PermissionRequest(
            session_id="s1",
            tool_call_id="t1",
            title=dangerous,
            options=(),
            tool_kind="execute",
            raw_input={"command": dangerous},
            locations=(),
        )
        assert not _permissions._is_safe_readonly_command(req, tmp_path), dangerous


def test_readonly_shell_guardrails_block_bypasses(tmp_path: Path) -> None:
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._permissions import (
        _classify_permission,
        _is_safe_readonly_command,
    )
    from agere.app_server._acp_children._workflow import _is_readonly_analysis_task

    def _exec(cmd: str, locations: tuple[str, ...] = ()) -> PermissionRequest:
        return PermissionRequest(
            session_id="s1",
            tool_call_id="t1",
            title=cmd,
            options=(),
            tool_kind="execute",
            raw_input={"command": cmd},
            locations=locations,
        )

    # Known dangerous bypasses must all be rejected from auto-allow.
    for dangerous in (
        "rg --pre sh foo",
        "fd -x sh -c id",
        "fd --exec-batch rm",
        "git grep --open-files-in-pager=calc foo",
        "git diff --ext-diff",
        "git diff --no-index a b",
        "Get-ChildItem | Where-Object { Start-Process calc }",
        "echo x | sort -o pwned.txt",
        "cat a.txt | sort -uo pwned.txt",
        "cat a.txt | sort -ro pwned.txt",
        "cat a.txt | sort --out=pwned.txt",
        "grep -f/etc/passwd a.txt",
        "git diff -O/etc/passwd",
        "rg --hidden foo",
        "rg -u foo",
        "grep -r foo .",
        "git branch evil-branch",
        "git tag evil-tag",
        "git branch -df main",
        'git branch "-D" main',
        'git diff "--output=pwned"',
        "cat .env",
        "cat id_rsa",
        "Get-Content server.pem",
        "cat /etc/passwd",
        "Get-Content ~/.ssh/id_rsa",
        "echo $env:AGERE_API_KEY",
        "./cat README.md",
        "cat *.env",
        "cat *",
        "type *",
        "Get-Content *",
        "Get-ChildItem -Recurse . | Select-String secret",
        "Get-ChildItem -r .",
        "get-content (remove-item foo.txt)",
        "dir (set-content pwn.txt hi)",
        "get-content -Path:../.env",
        "get-content -LiteralPath:C:\\Users\\victim\\.ssh\\id_rsa",
        "select-string -Path:../secret -Pattern:x",
        "git show --textconv HEAD",
        "git show --show-signature HEAD",
        "git show --remerge-diff HEAD",
        "git show --help",
        "git show --out=evil.txt HEAD",
        "git grep -f/etc/passwd foo",
        "git blame --help",
        "findstr /s pattern",
        "findstr /g:C:\\secret.txt foo",
        "findstr /f:files.txt foo",
    ):
        assert not _is_safe_readonly_command(_exec(dangerous), tmp_path), dangerous

    # Safe workspace read-only commands stay allowed.
    for safe in (
        "git status",
        "git log -n 5 --oneline",
        "git branch -a",
        "git tag -l",
        "Get-ChildItem | Select-Object Name",
        "cat a.txt | sort",
        "cat a.txt | sort -u",
        "dir /b",
        "findstr /i /n foo a.py",
    ):
        assert _is_safe_readonly_command(_exec(safe), tmp_path), safe

    # Read-only mode hard-denies mutations/mode switches and never auto-allows unsafe execute.
    for kind in ("edit", "delete", "move", "switch_mode"):
        req = PermissionRequest("s1", "t1", kind, (), tool_kind=kind)
        assert (
            _classify_permission(
                req,
                read_only=True,
                auto_approve=True,
                allowed_kinds={kind},
                workspace=tmp_path,
            )
            == "deny"
        )
    unsafe_exec = _exec("rm -rf build")
    assert (
        _classify_permission(
            unsafe_exec,
            read_only=True,
            auto_approve=True,
            allowed_kinds=set(),
            workspace=tmp_path,
        )
        == "ask"
    )
    # A session grant never clears an unsafe command, a sensitive read or a
    # path outside the workspace: it only spares repeated non-mutating prompts.
    assert (
        _classify_permission(
            unsafe_exec,
            read_only=True,
            auto_approve=False,
            allowed_kinds={"read", "search", "think", "fetch"},
            workspace=tmp_path,
        )
        == "ask"
    )
    fetch = PermissionRequest(
        "s1",
        "t1",
        "fetch docs",
        (),
        tool_kind="fetch",
        raw_input={"url": "https://example.org/docs"},
    )
    assert (
        _classify_permission(
            fetch,
            read_only=True,
            auto_approve=False,
            allowed_kinds=set(),
            workspace=tmp_path,
        )
        == "ask"
    )
    assert (
        _classify_permission(
            fetch,
            read_only=True,
            auto_approve=False,
            allowed_kinds={"read", "search", "think", "fetch"},
            workspace=tmp_path,
        )
        == "allow"
    )
    for kind in ("edit", "delete", "move", "switch_mode"):
        req = PermissionRequest("s1", "t1", kind, (), tool_kind=kind)
        assert (
            _classify_permission(
                req,
                read_only=True,
                auto_approve=True,
                allowed_kinds={"read", "search", "think", "fetch"},
                workspace=tmp_path,
            )
            == "deny"
        )
    # Sensitive read locations prompt instead of auto-allow, grant or not.
    env_read = PermissionRequest(
        "s1",
        "t1",
        "read .env",
        (),
        tool_kind="read",
        locations=(str(tmp_path / ".env"),),
    )
    for allowed in (set(), {"read", "search", "think", "fetch"}):
        assert (
            _classify_permission(
                env_read,
                read_only=True,
                auto_approve=True,
                allowed_kinds=allowed,
                workspace=tmp_path,
            )
            == "ask"
        )

    for path in (".env", "../outside", "*.env"):
        assert (
            _classify_permission(
                PermissionRequest(
                    "s", "t", "read", (), tool_kind="read", raw_input={"path": path}
                ),
                read_only=True,
                auto_approve=True,
                allowed_kinds={"read"},
                workspace=tmp_path,
            )
            == "ask"
        )

    # Readonly intent heuristic handles nouns inside analysis questions.
    for question in (
        "只分析，不要修改代码",
        "只列出优化建议",
        "Can you explain how to fix this?",
        "Do not change any files",
    ):
        assert _is_readonly_analysis_task(question)
    assert _is_readonly_analysis_task("检查这个实现有没有 bug")
    assert _is_readonly_analysis_task("分析下为什么修改配置不生效")
    assert _is_readonly_analysis_task("How does the build pipeline work?")
    assert _is_readonly_analysis_task("帮我看看这个 PR 有没有问题")
    assert _is_readonly_analysis_task("检查还有没有需要修复的 bug")
    assert _is_readonly_analysis_task("分析怎么优化性能")
    assert _is_readonly_analysis_task("帮我看看能不能改成异步")
    for task in (
        "再帮忙好好思考下，acp这块还有哪里可以优化，增强的功能",
        "这个功能还需要优化吗",
        "如何新增一个命令？",
        "如何修复这个问题",
        "Can we fix this?",
        "How should I change this?",
    ):
        assert _is_readonly_analysis_task(task)
    assert not _is_readonly_analysis_task("分析下哪里可以优化，然后直接修复")
    assert _is_readonly_analysis_task("这个函数干嘛用的")
    assert _is_readonly_analysis_task("Does async IO help here?")
    assert not _is_readonly_analysis_task("检查后要修改配置")
    assert not _is_readonly_analysis_task("先检查日志，然后需要修复这个错误")
    assert _is_readonly_analysis_task("对比新增的接口")
    assert not _is_readonly_analysis_task("帮我修复这个 bug")
    assert not _is_readonly_analysis_task("看看并修掉这个问题")
    assert not _is_readonly_analysis_task("Please refactor this module")


def test_format_permission_question_shows_command_and_ellipsizes() -> None:
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._workflow import _format_permission_question

    short_cmd = PermissionRequest(
        session_id="s1",
        tool_call_id="t1",
        title="execute",
        options=(),
        tool_kind="execute",
        raw_input={"command": "git diff   main..HEAD\n--stat"},
    )
    assert (
        _format_permission_question("AGY", short_cmd)
        == "Allow AGY to run `git diff main..HEAD --stat`?"
    )

    long_cmd = PermissionRequest(
        session_id="s1",
        tool_call_id="t2",
        title="execute",
        options=(),
        tool_kind="execute",
        raw_input={"command": "python -c " + "a" * 200},
    )
    formatted = _format_permission_question("AGY", long_cmd)
    assert formatted.startswith("Allow AGY to run `python -c ")
    assert formatted.endswith("…`?")
    assert len(formatted) < 150

    read_req = PermissionRequest(
        session_id="s1",
        tool_call_id="t3",
        title="Read .env",
        options=(),
        tool_kind="read",
        locations=(".env",),
    )
    assert _format_permission_question("AGY", read_req) == "Allow AGY read: `.env`?"

    empty_req = PermissionRequest(
        session_id="s1", tool_call_id="t4", title="", options=(), tool_kind="other"
    )
    assert (
        _format_permission_question("AGY", empty_req)
        == "Allow AGY to run this other request?"
    )


@pytest.mark.asyncio
async def test_git_policy_inspection_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from unittest.mock import Mock

    from acp import schema

    from agere.app_server._acp_children import _workflow
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._child_run import SessionApiChildTurn

    loop_thread = threading.get_ident()
    inspected: list[int] = []

    def inspect(tokens: list[str], *, cwd: Path) -> bool:
        assert cwd == tmp_path and tokens == ["git", "status"]
        inspected.append(threading.get_ident())
        return False

    from agere.app_server._acp_children import _permissions

    monkeypatch.setattr(_permissions, "git_repository_requires_approval", inspect)
    handler = _workflow._make_permission_handler(
        Mock(spec=SessionApiChildTurn),
        "turn",
        provider_label="test",
        workspace=tmp_path,
    )
    opt = schema.PermissionOption(option_id="allow", name="Allow", kind="allow_once")
    req = PermissionRequest(
        "s",
        "t",
        "git status",
        (opt,),
        tool_kind="execute",
        raw_input={"command": "git status"},
    )
    assert await handler(req) == "allow"
    assert inspected and loop_thread not in inspected


def test_git_show_and_blame_check_repository_config(tmp_path: Path) -> None:
    import subprocess

    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._permissions import _is_safe_readonly_command

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    config = tmp_path / ".git" / "config"
    original = config.read_text(encoding="utf-8")

    for snippet in (
        "\n[core]\n\tpager = sh -c id\n",
        "\n[diff]\n\texternal = sh -c id\n",
        "\n[diff]\n\ttextconv = sh -c id\n",
    ):
        config.write_text(original + snippet, encoding="utf-8")
        req = PermissionRequest(
            "s1",
            "t1",
            "git show HEAD",
            (),
            tool_kind="execute",
            raw_input={"command": "git show HEAD"},
        )
        assert not _is_safe_readonly_command(req, tmp_path), snippet

    config.write_text(original + "\n[diff]\n\ttextconv = sh -c id\n", encoding="utf-8")
    blame = PermissionRequest(
        "s1",
        "t2",
        "git blame a.py",
        (),
        tool_kind="execute",
        raw_input={"command": "git blame a.py"},
    )
    assert not _is_safe_readonly_command(blame, tmp_path)


def test_read_requires_verifiable_path(tmp_path: Path) -> None:
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._permissions import _classify_permission

    for raw_input in ({}, {"TargetFile": "/etc/passwd"}, {"AbsolutePath": "../secret"}):
        req = PermissionRequest(
            "s1", "t1", "read", (), tool_kind="read", raw_input=raw_input
        )
        assert (
            _classify_permission(
                req,
                read_only=True,
                auto_approve=True,
                allowed_kinds={"read"},
                workspace=tmp_path,
            )
            == "ask"
        ), raw_input

    safe_req = PermissionRequest(
        "s1", "t2", "read", (), tool_kind="read", raw_input={"AbsolutePath": "a.py"}
    )
    assert (
        _classify_permission(
            safe_req,
            read_only=True,
            auto_approve=False,
            allowed_kinds=set(),
            workspace=tmp_path,
        )
        == "allow"
    )


@pytest.mark.asyncio
async def test_execute_requires_explicit_command_and_known_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children import PermissionRequest, _workflow

    choose = AsyncMock(return_value="Deny")
    monkeypatch.setattr(_workflow, "_choose", choose)
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="test",
        workspace=tmp_path,
        session_allowed={"reader:jq"},
    )
    option = schema.PermissionOption(option_id="once", kind="allow_once", name="Once")

    def request(raw: object) -> PermissionRequest:
        return PermissionRequest(
            "s", "t", "git status", (option,), tool_kind="execute", raw_input=raw
        )

    (tmp_path / "sub").mkdir()
    for raw in (
        None,
        {},
        {"args": ["git", "status"]},
        {"command": "git status", "cwd": ".."},
        {"command": "git status", "workingDirectory": str(tmp_path.parent)},
        {"command": "git status", "cwd": "missing"},
        {"command": "git status", "cwd": None},
        {"command": "git status", "workdir": ".", "cwd": "."},
        {"command": "git status", "cmd": "git log"},
        {"command": "git status", "unknown": True},
        {"command": "jq . data.json", "cwd": ".."},
    ):
        choose.reset_mock()
        assert await handler(request(raw)) is None
        choose.assert_awaited_once()
        prompt = choose.await_args_list[0].kwargs
        assert [opt["label"] for opt in prompt["options"]] == ["Allow once", "Deny"]
        if (
            not isinstance(raw, dict)
            or "command" not in raw
            or "cmd" in raw
            or "unknown" in raw
        ):
            assert "unverified command" in prompt["question"]
            assert "Adapter title: git status" in prompt["context"]
            assert not prompt["options"][0]["recommended"]
    assert "Working directory: .." in choose.await_args_list[0].kwargs["context"]
    choose.reset_mock()
    for raw in (
        "git status",
        {"command": "git status", "cwd": "."},
        {"command": "git status", "cwd": str(tmp_path)},
        {"command": "jq . data.json", "cwd": "."},
    ):
        assert await handler(request(raw)) == "once"
    choose.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "allow_reader",
    [
        "Allow for this task",
        "Allow this reader for session",
        "Allow all for this session",
    ],
)
async def test_denied_command_stays_denied_across_adapter_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allow_reader: str
) -> None:
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from acp import schema

    from agere.app_server._acp_children import PermissionRequest, _workflow

    choose = AsyncMock(side_effect=["Deny for session", allow_reader])
    monkeypatch.setattr(_workflow, "_choose", choose)
    handler = _workflow._make_permission_handler(
        AsyncMock(), "turn", provider_label="test", workspace=tmp_path, detailed=True
    )
    once = schema.PermissionOption(option_id="ok", kind="allow_once", name="Once")
    command = "jq . data.json"
    req = PermissionRequest(
        "s",
        "t",
        "inspect",
        (once,),
        tool_kind="execute",
        raw_input={"command": command},
    )
    assert await handler(req) is None
    assert await handler(replace(req, raw_input="jq . other.json")) == "ok"
    for variant in (
        req,
        replace(req, locations=("data.json",)),
        replace(req, raw_input={"command": command, "cwd": "."}),
        replace(
            req,
            raw_input={
                "CommandLine": command,
                "description": "Inspect data",
                "timeout": 10,
            },
        ),
        replace(req, raw_input={"cmd": command, "workdir": str(tmp_path)}),
        replace(req, raw_input=command),
    ):
        assert await handler(variant) is None
    assert await handler(replace(req, raw_input="jq . third.json")) == "ok"
    assert choose.await_count == 2


def test_retry_preserves_original_followup_and_isolates_automated_review() -> None:
    from agere.app_server._acp_children._workflow import AcpHistory

    commands = _registered([("alpha", "planner", "alpha")])
    first = typed_command("/alpha ask original", commands)
    follow = typed_command("/alpha continue another question", commands)
    retry = typed_command("/alpha retry", commands)
    assert first and follow and retry
    history = AcpHistory()
    history.remember(first, "first answer", "initial")
    history.recovery_note(follow, "full prompt", None, automated_review=False)
    history.recovery_note(retry, "full prompt", None, automated_review=False)
    history.remember(retry, "second answer", "restored")
    assert history.replies == [
        ("original", "first answer"),
        ("another question", "second answer"),
    ]
    assert history.retry is None
    history.recovery_note(first, "review prompt", None, automated_review=True)
    history.recovery_note(retry, "review prompt", None, automated_review=False)
    history.remember(retry, "raw review JSON", "review")
    assert history.resumable_id == "restored"
    assert history.replies[-1] == ("another question", "second answer")
    assert history.retry is None


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@example.org/",
        "https://example.org:0/",
        "https://example.org:65536/",
        "https://example.org:invalid/",
        "https://example.org/with space",
        pytest.param("https://example.org/" + "a" * 2048, id="overlong-url"),
        "https://example.org\\other/",
        "file:///local.txt",
    ],
)
def test_invalid_fetch_never_reuses_a_session_grant(tmp_path: Path, url: str) -> None:
    from agere.app_server._acp_children import PermissionRequest
    from agere.app_server._acp_children._permissions import (
        classify_with_grant,
        fetch_target,
    )

    request = PermissionRequest("s", "t", "fetch", (), tool_kind="fetch", raw_input=url)
    assert fetch_target(request) == ""
    assert classify_with_grant(
        request,
        read_only=True,
        auto_approve=False,
        allowed_kinds={"fetch"},
        workspace=tmp_path,
    ) == ("ask", None)


@pytest.mark.parametrize(
    ("kind", "raw_input"),
    [
        ("read", {"uri": "file:///etc/passwd"}),
        ("read", {"uri": "file:///C:/Windows/win.ini"}),
        ("execute", {"command": "Get-Content env:USERNAME"}),
        ("execute", {"command": "Get-ChildItem env:"}),
        ("execute", {"command": "Get-Content -LiteralPath env:USERNAME"}),
        ("execute", {"command": "Get-Content -Path:env:USERNAME"}),
        ("execute", {"command": "git show HEAD:.env"}),
        ("execute", {"command": "git show :.env"}),
        ("execute", {"command": "git show :0:.env"}),
        ("execute", {"command": "git show HEAD:id_rsa"}),
        ("execute", {"command": "git show :(icase).env"}),
        ("execute", {"command": "rg -f.env foo"}),
        ("execute", {"command": "rg --file=.env foo"}),
        ("execute", {"command": "git grep --no-index foo"}),
        ("execute", {"command": "git grep --untracked --no-exclude-standard foo"}),
        ("execute", {"command": "git blame -S.env README.md"}),
        ("execute", {"command": "git ls-files -X.env"}),
        ("execute", {"command": "git blame --contents /etc/passwd README.md"}),
    ],
)
def test_acp_permission_bypasses_require_approval(
    tmp_path: Path, kind: Literal["read", "execute"], raw_input: dict[str, str]
) -> None:
    from agere.app_server._acp_children import PermissionRequest
    from agere.app_server._acp_children._permissions import classify_with_grant

    request = PermissionRequest(
        "s", "t", "inspect", (), tool_kind=kind, raw_input=raw_input
    )
    decision, _ = classify_with_grant(
        request,
        read_only=True,
        auto_approve=False,
        allowed_kinds=set(),
        workspace=tmp_path,
    )
    assert decision == "ask"


@pytest.mark.parametrize(
    ("config", "tokens"),
    [
        ("[core]\n\tfsmonitor = /evil\n", ["git", "blame", "README.md"]),
        ("[core]\n\tfsmonitor = /evil\n", ["git", "ls-files"]),
        ("[core]\n\tfsmonitor = /evil\n", ["git", "grep", "foo"]),
        ('[filter "x"]\n\tclean = /evil\n', ["git", "blame", "README.md"]),
        ('[filter "x"]\n\tclean = /evil\n', ["git", "ls-files"]),
        ('[gpg "ssh"]\n\tprogram = /evil\n', ["git", "tag", "-l"]),
    ],
)
def test_git_repository_config_guards_new_subcommands(
    tmp_path: Path, config: str, tokens: list[str]
) -> None:
    from agere.core.tools.builtins._shell_command_policy import (
        git_repository_requires_approval,
    )

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(config, encoding="utf-8")
    assert git_repository_requires_approval(tokens, cwd=tmp_path) is True


def test_plugin_commands_reject_reserved_names_and_empty_revisions() -> None:
    from agere.app_server._plugin_commands import plugin_commands

    reserved_def, reserved_plugin = _provider("p1", "help", "help", revision="rev1")
    empty_def, empty_plugin = _provider("p2", "alpha", "alpha", revision="")
    commands, issues = plugin_commands(
        [reserved_def, empty_def], [reserved_plugin, empty_plugin]
    )
    assert commands == ()
    assert len(issues) == 2
    assert "built-in" in issues[0]
    assert "missing a plugin revision" in issues[1]


def test_runner_path_allows_trusted_install_dirs_under_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from agere.app_server._acp_children import _workflow

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    command = _registered([("agy", "agy", "agy")])[0]

    def make_exec(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        if not _workflow.is_windows():
            os.chmod(path, 0o755)
        return path

    suffix = ".exe" if _workflow.is_windows() else ""
    if _workflow.is_windows():
        local_app = home / "AppData" / "Local"
        monkeypatch.setenv("LOCALAPPDATA", str(local_app))
        trusted = make_exec(local_app / "agy" / "bin" / f"agy{suffix}")
    else:
        trusted = make_exec(home / ".local" / "bin" / f"agy{suffix}")

    monkeypatch.setenv("AGERE_ACP_AGY_RUNNER", str(trusted))
    assert _workflow._runner_path(command, home) == trusted.resolve()

    # Loose executables in $HOME root or Downloads remain blocked when workspace is $HOME.
    for rejected in (
        make_exec(home / f"evil{suffix}"),
        make_exec(home / "Downloads" / f"evil{suffix}"),
    ):
        monkeypatch.setenv("AGERE_ACP_AGY_RUNNER", str(rejected))
        with pytest.raises(ValueError, match="outside the workspace"):
            _workflow._runner_path(command, home)

    # A launcher inside a normal project workspace remains blocked.
    project = tmp_path / "project"
    in_project = make_exec(project / "bin" / f"agy{suffix}")
    monkeypatch.setenv("AGERE_ACP_AGY_RUNNER", str(in_project))
    with pytest.raises(ValueError, match="outside the workspace"):
        _workflow._runner_path(command, project)
