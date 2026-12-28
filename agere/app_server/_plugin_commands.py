"""Plugin-declared execution commands: the entry words a user types or picks.

A plugin agent bound to an external execution adapter (``[execution]`` in its
agent TOML) is a command: ``/agy <task>`` or ``/agy plan <task>``. The host
resolves the entry word, the adapter and the plugin's revision once per
Session; a text only starts a command when the text is the user's own and its
first word is that entry word. A menu entry and a typed text go through the
same rules, and a queued command keeps the id and revision it was resolved at,
so a later plugin change is noticed instead of sending the old task.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from agere.app_server.protocol import CommandView
from agere.core.plugins._native import PluginAgentDefinition, PluginDescriptor

PLAN_SUBWORD = "plan"
"""The independent subword that asks for a read-only planning Turn."""

_NON_USER_PREFIXES = ("```", "~~~", ">", "<!--")
"""How text that quotes or embeds another text opens; it starts no command."""


@dataclass(frozen=True, slots=True)
class PluginCommand:
    """One execution-bound plugin agent as a command the user can start."""

    command_id: str
    """The plugin agent's qualified name, e.g. ``agy:agy``."""
    command: str
    """The entry word, without its slash."""
    description: str
    revision: str
    """The plugin's content digest: a binding is only good for this content."""
    plan_mode: str | None
    plan_subword: str | None
    """The subword that selects the adapter's read-only mode, when it has one."""
    purposes: tuple[str, ...]
    adapter: str
    program: str
    arguments: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TypedCommand:
    """A user's text that starts a plugin command."""

    command: PluginCommand
    plan: bool
    task: str


def plugin_commands(
    definitions: Sequence[PluginAgentDefinition], plugins: Sequence[PluginDescriptor]
) -> tuple[tuple[PluginCommand, ...], tuple[str, ...]]:
    """One command per execution-bound plugin agent, in name order.

    A word claimed by two plugins is refused for the later one, with a
    diagnostic naming both: one typed command never starts two adapters.
    """
    revisions = {plugin.name: plugin.content_digest for plugin in plugins}
    commands: list[PluginCommand] = []
    claimed: dict[str, str] = {}
    issues: list[str] = []
    for definition in sorted(definitions, key=lambda item: item.name):
        execution = definition.execution
        if execution is None:
            continue
        owner = claimed.get(execution.command)
        if owner is not None:
            issues.append(
                f"Command {execution.command!r} of {definition.name} is already"
                f" declared by {owner}; it is disabled"
            )
            continue
        claimed[execution.command] = definition.name
        commands.append(
            PluginCommand(
                command_id=definition.name,
                command=execution.command,
                description=definition.profile.description,
                revision=revisions.get(definition.plugin_name, ""),
                plan_subword=PLAN_SUBWORD if execution.plan_mode else None,
                plan_mode=execution.plan_mode,
                purposes=execution.purposes,
                adapter=execution.adapter,
                program=execution.program,
                arguments=execution.arguments,
            )
        )
    return tuple(commands), tuple(issues)


def command_views(commands: Sequence[PluginCommand]) -> list[CommandView]:
    return [
        CommandView(
            name=command.command,
            description=command.description,
            input_hint=f"{command.plan_subword} <task> | <task>"
            if command.plan_subword
            else "<task>",
            command_id=command.command_id,
            revision=command.revision,
        )
        for command in commands
        if command.revision
    ]


def typed_command(
    text: str, commands: Sequence[PluginCommand], *, injected: bool = False
) -> TypedCommand | None:
    """The plugin command ``text`` starts, or None when it starts none.

    Only the user's own text starts a command: a text an agent, a file or a
    quote produced (``injected``, or one that opens a quote or a code block)
    starts nothing, and neither does a text whose first word is not an enabled
    plugin's entry word.
    """
    if injected:
        return None
    stripped = text.strip()
    if not stripped.startswith("/") or stripped.startswith(_NON_USER_PREFIXES):
        return None
    first_line, _, later_lines = stripped.partition("\n")
    head, _, tail = first_line.strip().partition(" ")
    command = next((item for item in commands if f"/{item.command}" == head), None)
    if command is None:
        return None
    rest = " ".join(part for part in (tail.strip(), later_lines.strip()) if part)
    plan = False
    if command.plan_subword is not None:
        word, _, after = rest.partition(" ")
        if word == command.plan_subword:
            plan = True
            rest = after.strip()
    return TypedCommand(command=command, plan=plan, task=rest)


def legacy_command_hint(text: str, commands: Sequence[PluginCommand]) -> str | None:
    """The message for a retired ``/<command>-plan`` spelling, or None.

    The old spelling is not a second way to start an adapter: the hint names
    the command and its plan subword instead, and sends nothing.
    """
    head = text.strip().split(" ", 1)[0]
    for command in commands:
        if head == f"/{command.command}-plan" and command.plan_subword is not None:
            return (
                f"`{head}` is not a command: use `/{command.command}"
                f" {command.plan_subword} <task>`."
            )
    return None


class CommandBindingRefused(ValueError):
    """A prompt whose command binding the Session's own resolution refuses."""


def check_command_binding(
    text: str,
    command_ref: tuple[str, str] | None,
    commands: Sequence[PluginCommand],
    *,
    injected: bool,
) -> TypedCommand | None:
    """The server's own resolution of a prompt's command binding.

    A client's binding is only ever a claim: the server resolves the text
    itself, refuses a claim that does not match, and starts nothing for a text
    that is not the user's own. ``None`` answers a prompt starting no command.
    """
    typed = typed_command(text, commands, injected=injected)
    if command_ref is None:
        return typed
    command_id, revision = command_ref
    if typed is None:
        raise CommandBindingRefused(
            f"The prompt names command {command_id!r}, but its text starts none"
        )
    if typed.command.command_id != command_id or typed.command.revision != revision:
        raise CommandBindingRefused(
            f"The prompt names command {command_id!r} at revision {revision!r},"
            f" but its text starts {typed.command.command_id!r} at revision"
            f" {typed.command.revision!r}"
        )
    return typed


def binding_matches(
    command_id: str, revision: str, commands: Sequence[PluginCommand]
) -> bool:
    """Whether a queued binding still names a command of this revision."""
    return any(
        item.command_id == command_id and item.revision == revision for item in commands
    )


__all__ = [
    "PLAN_SUBWORD",
    "PluginCommand",
    "TypedCommand",
    "binding_matches",
    "check_command_binding",
    "command_views",
    "legacy_command_hint",
    "plugin_commands",
    "typed_command",
]


def child_execution(
    definitions: Sequence[PluginAgentDefinition], agent_type: str | None
) -> tuple[str | None, str | None]:
    for definition in definitions:
        if definition.name == agent_type and definition.execution is not None:
            return definition.execution.kind, definition.profile.display_name
    return None, None
