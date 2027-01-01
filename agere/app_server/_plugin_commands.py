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
from typing import Literal

from agere.app_server.protocol import CommandSubcommandView, CommandView
from agere.core.builtin_commands import RESERVED_BUILTIN_COMMANDS
from agere.core.plugins._native import PluginAgentDefinition, PluginDescriptor

PLAN_SUBWORD = "plan"
"""The independent subword that asks for a read-only planning Turn."""
REVIEW_SUBWORD = "review"
"""The independent subword that asks for a read-only review Turn."""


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
    display_name: str = ""
    """The provider's human-readable label, e.g. ``AGY``."""
    review_subword: str | None = None
    """The subword that selects a standalone read-only review Turn, when supported."""


@dataclass(frozen=True, slots=True)
class TypedCommand:
    """A user's text that starts a plugin command."""

    command: PluginCommand
    plan: bool
    task: str
    review: bool = False
    action: Literal[
        "auto",
        "ask",
        "implement",
        "continue",
        "resume",
        "retry",
        "refine",
        "permissions",
        "revoke",
        "reset",
        "doctor",
        "model",
    ] = "auto"
    permission_view: Literal["simple", "detailed"] | None = None
    grant_id: str | None = None
    model_arg: str | None = None

    @property
    def needs_runner(self) -> bool:
        return bool(
            self.task
            or self.review
            or self.action in {"doctor", "retry"}
            or (self.action == "model" and self.model_arg != "reset")
        )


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
        if execution.command in RESERVED_BUILTIN_COMMANDS:
            issues.append(
                f"Command {execution.command!r} of {definition.name} collides with"
                " a built-in command; it is disabled"
            )
            continue
        revision = revisions.get(definition.plugin_name, "")
        if not revision:
            issues.append(
                f"Command {execution.command!r} of {definition.name} is missing a"
                " plugin revision; it is disabled"
            )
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
                revision=revision,
                plan_subword=PLAN_SUBWORD if execution.plan_mode else None,
                plan_mode=execution.plan_mode,
                purposes=execution.purposes,
                adapter=execution.adapter,
                program=execution.program,
                arguments=execution.arguments,
                display_name=definition.profile.display_name,
                review_subword=(
                    REVIEW_SUBWORD if "review" in execution.purposes else None
                ),
            )
        )
    return tuple(commands), tuple(issues)


def _subcommand_views(command: PluginCommand) -> list[CommandSubcommandView]:
    items: list[CommandSubcommandView] = []
    if command.plan_subword:
        items.append(
            CommandSubcommandView(
                name=command.plan_subword,
                description="Read-only plan only (no implementation prompt)",
                input_hint="<task>",
            )
        )
    if command.review_subword:
        items.append(
            CommandSubcommandView(
                name=command.review_subword,
                description="Read-only code review (defaults to diff vs main)",
                input_hint="[scope]",
            )
        )
    items.extend([
        CommandSubcommandView(
            name="ask",
            description="Read-only answer without implementation prompt",
            input_hint="<task>",
        ),
        CommandSubcommandView(
            name="implement",
            description="Plan and offer implementation options",
            input_hint="<task>",
        ),
        CommandSubcommandView(
            name="model",
            description="Choose model and thinking level",
            input_hint="[refresh | reset | <model>]",
        ),
        CommandSubcommandView(
            name="permissions",
            description="Show or manage session approvals",
            input_hint="[simple | detailed | reset | revoke <id>]",
        ),
        CommandSubcommandView(
            name="continue",
            description="Follow up on recent replies in this session",
            input_hint="<task>",
        ),
        CommandSubcommandView(
            name="resume",
            description="Load the adapter's previous session in read-only mode",
            input_hint="<task>",
        ),
        CommandSubcommandView(
            name="refine",
            description="Revise the previous plan before implementing",
            input_hint="<task>",
        ),
        CommandSubcommandView(
            name="retry", description="Repeat the last failed or incomplete request"
        ),
        CommandSubcommandView(
            name="reset", description="Forget follow-up context and session permissions"
        ),
        CommandSubcommandView(
            name="doctor", description="Check launcher, protocol, and adapter status"
        ),
    ])
    return items


def command_views(commands: Sequence[PluginCommand]) -> list[CommandView]:
    views: list[CommandView] = []
    for command in commands:
        if not command.revision:
            continue
        hints = ["<task>"]
        if command.plan_subword:
            hints.append(f"{command.plan_subword} <task>")
        if command.review_subword:
            hints.append(f"{command.review_subword} [scope]")
        hints.extend([
            "ask <task>",
            "implement <task>",
            "model [refresh | reset | <model>]",
            "permissions [simple | detailed | reset | revoke <id>]",
            "continue <task>",
            "resume <task>",
            "refine <task>",
            "retry",
            "reset",
            "doctor",
        ])
        views.append(
            CommandView(
                name=command.command,
                description=command.description,
                input_hint=" | ".join(hints),
                command_id=command.command_id,
                revision=command.revision,
                subcommands=_subcommand_views(command),
            )
        )
    return views


def _action_subcommand(
    command: PluginCommand, word: str, after: str
) -> TypedCommand | None:
    match word:
        case "reset" | "doctor" | "retry" if not after:
            return TypedCommand(command, False, "", action=word)
        case "ask" | "implement" | "continue" | "resume" | "refine":
            return TypedCommand(command, False, after.strip(), action=word)
    return None


def _permission_command(command: PluginCommand, arguments: str) -> TypedCommand:
    match arguments.split():
        case []:
            return TypedCommand(command, False, "", action="permissions")
        case ["reset"]:
            return TypedCommand(command, False, "", action="revoke")
        case ["simple" | "detailed" as view]:
            return TypedCommand(
                command, False, "", action="permissions", permission_view=view
            )
        case ["revoke", grant_id]:
            return TypedCommand(command, False, "", action="revoke", grant_id=grant_id)
        case _:
            return TypedCommand(command, False, "", action="revoke", grant_id="")


def typed_command(
    text: str, commands: Sequence[PluginCommand], *, injected: bool = False
) -> TypedCommand | None:
    """The plugin command ``text`` starts, or None when it starts none.

    Only the user's own text starts a command: a text an agent, a file or a
    quote produced (``injected``, or one that opens a quote or a code block)
    starts nothing, and neither does a text whose first word is not an enabled
    plugin's entry word.
    """
    stripped = text.strip()
    if injected or not stripped.startswith("/"):
        return None
    first_line, _, later_lines = stripped.partition("\n")
    head_parts = first_line.strip().split(None, 1)
    head = head_parts[0] if head_parts else ""
    tail = head_parts[1] if len(head_parts) > 1 else ""
    command = next((item for item in commands if f"/{item.command}" == head), None)
    if command is None:
        return None
    if tail and later_lines:
        rest = f"{tail.strip()}\n{later_lines.rstrip()}"
    elif tail:
        rest = tail.strip()
    else:
        rest = later_lines.strip()
    plan = False
    review = False
    word_parts = rest.split(None, 1)
    word = word_parts[0] if word_parts else ""
    after = word_parts[1] if len(word_parts) > 1 else ""
    if word == "permissions":
        return _permission_command(command, after)
    if word == "model":
        return TypedCommand(
            command, False, "", action="model", model_arg=after.strip() or None
        )
    if subcommand := _action_subcommand(command, word, after):
        return subcommand
    if command.plan_subword is not None and word == command.plan_subword:
        plan = True
        rest = after.strip()
    elif command.review_subword is not None and word == command.review_subword:
        review = True
        rest = after.strip()
    return TypedCommand(command=command, plan=plan, task=rest, review=review)


def legacy_command_hint(text: str, commands: Sequence[PluginCommand]) -> str | None:
    """The message for a retired ``/<command>-plan`` spelling, or None.

    The old spelling is not a second way to start an adapter: the hint names
    the command and its plan subword instead, and sends nothing.
    """
    stripped = text.strip()
    head = stripped.split(None, 1)[0] if stripped else ""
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
    "REVIEW_SUBWORD",
    "CommandBindingRefused",
    "PluginCommand",
    "TypedCommand",
    "binding_matches",
    "check_command_binding",
    "command_views",
    "legacy_command_hint",
    "plugin_commands",
    "typed_command",
]
