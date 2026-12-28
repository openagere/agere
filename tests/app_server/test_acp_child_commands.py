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
    legacy_command_hint,
    plugin_commands,
    typed_command,
)
from agere.app_server.protocol import CommandView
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
    views = [
        CommandView(
            name=command.command,
            description=command.description,
            command_id=command.command_id,
            revision=command.revision,
        )
        for command in commands
    ]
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
    assert plain is not None and plain.plan is False and plain.task == "fix it"
    planned = typed_command("/alpha plan fix it", commands)
    assert planned is not None and planned.plan is True and planned.task == "fix it"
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
