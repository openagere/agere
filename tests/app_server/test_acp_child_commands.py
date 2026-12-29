"""Plugin execution commands: registration, queued bindings and refused texts.

Two test providers register through the same mechanism, so the command layer
is not one vendor's: each plugin agent with an ``[execution]`` binding becomes
a command whose id, word and revision the host resolves once per Session. A
queued prompt keeps that binding, and a text that is not the user's own — an
injected message, a quote, a code block — starts nothing.
"""

from __future__ import annotations

from pathlib import Path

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
        source_file=Path(f"{plugin}/ai.agere.app/agents/{agent}.toml"),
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
    assert views[0].model_dump(by_alias=True)["commandId"] == "alpha:first"
    assert views[0].input_hint == "<task> | plan <task> | review [scope]"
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


def test_readonly_shell_guardrails_block_bypasses(tmp_path: Path) -> None:
    from agere.app_server._acp_children._acp_client import PermissionRequest
    from agere.app_server._acp_children._workflow import (
        _classify_permission,
        _is_readonly_analysis_task,
        _is_safe_readonly_command,
    )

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
    ):
        assert not _is_safe_readonly_command(_exec(dangerous), tmp_path), dangerous

    # Safe workspace read-only commands stay allowed.
    for safe in (
        "git status",
        "git log -n 5 --oneline",
        "git branch -a",
        "git tag -l",
        "Get-ChildItem | Select-Object Name",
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
    # Explicit session grant allows non-mutating requests under read-only mode,
    # while still hard-denying mutations and mode switches.
    assert (
        _classify_permission(
            unsafe_exec,
            read_only=True,
            auto_approve=False,
            allowed_kinds={"*"},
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
                allowed_kinds={"*"},
                workspace=tmp_path,
            )
            == "deny"
        )
    # Sensitive read locations prompt instead of auto-allow unless session-granted.
    env_read = PermissionRequest(
        "s1",
        "t1",
        "read .env",
        (),
        tool_kind="read",
        locations=(str(tmp_path / ".env"),),
    )
    assert (
        _classify_permission(
            env_read,
            read_only=True,
            auto_approve=True,
            allowed_kinds=set(),
            workspace=tmp_path,
        )
        == "ask"
    )

    # Readonly intent heuristic handles nouns inside analysis questions.
    assert _is_readonly_analysis_task("检查这个实现有没有 bug")
    assert _is_readonly_analysis_task("分析下为什么修改配置不生效")
    assert _is_readonly_analysis_task("How does the build pipeline work?")
    assert _is_readonly_analysis_task("帮我看看这个 PR 有没有问题")
    assert not _is_readonly_analysis_task("帮我修复这个 bug")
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
    assert (
        _format_permission_question("AGY", read_req) == "Allow AGY read: `Read .env`?"
    )

    empty_req = PermissionRequest(
        session_id="s1", tool_call_id="t4", title="", options=(), tool_kind="other"
    )
    assert (
        _format_permission_question("AGY", empty_req)
        == "Allow AGY to run this other request?"
    )
