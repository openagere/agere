"""Bind a selection to the pinned plugin and prepare model-backed commands."""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Never

from pydantic import ValidationError

from agere.app_server._agere_annotations import PLUGIN_COMMAND_MARKER
from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server.protocol import (
    PluginCommandSelection,
    PluginCommandSummary,
    ProtocolErrorCode,
    RuntimeSnapshot,
)
from agere.core.plugins.commands import CommandAction, PromptAction, SkillAction

if TYPE_CHECKING:
    from agere.app_server._plugins import SessionPlugins
    from agere.user_content import UserDisplayContent


def _invalid(message: str) -> Never:
    raise SessionBackendError(ProtocolErrorCode.INVALID_PARAMS, message, expected=True)


def _stale() -> Never:
    raise SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        "Plugin command changed or is unavailable. Select it again.",
        expected=True,
    )


def resolve_command(
    selection: PluginCommandSelection,
    text: str,
    runtime: RuntimeSnapshot,
    plugins: SessionPlugins,
) -> tuple[CommandAction, str]:
    row = next((r for r in runtime.plugin_commands if r.name == selection.name), None)
    if (
        row is None
        or row.kind in {"group", "conflict"}
        or (selection.kind is not None and row.kind != selection.kind)
        or (row.plugin, row.revision) != (selection.plugin, selection.revision)
    ):
        _stale()
    plugin = next(
        (p for p in plugins.materialized.resolution.plugins if p.name == row.plugin),
        None,
    )
    if (
        plugin is None
        or plugin.content_digest != row.revision
        or not any(
            p.name == plugin.name and p.manifest_digest == plugin.manifest_digest
            for p in plugins.snapshot.plugins
        )
    ):
        _stale()
    root, _, child = row.name.partition(" ")
    command = next((c for c in plugin.commands if c.name == root), None)
    if command is None:
        _stale()
    action = (
        next((c.action for c in command.subcommands if c.name == child), None)
        if child
        else command.action
    )
    if action is None or action.type != row.kind:
        _stale()
    return action, parse_arguments(row, text)


def parse_arguments(row: PluginCommandSummary, text: str) -> str:
    """Validate a complete invocation, never a fuzzy match or a group."""
    if row.kind in {"group", "conflict"}:
        _invalid("Select an executable command")
    root, _, child = row.name.partition(" ")
    prefix = re.match(r"/([a-zA-Z0-9-]+)(?=\s|$)", text)
    if not prefix or prefix[1].lower() != root:
        _invalid("Command does not match the submitted text")
    tail = text[prefix.end() :]
    if child or (row.grouped and tail.strip()):
        token = re.match(r"[ \t]+(\S+)", tail)
        if not token or token[1].lower() != (child or "--"):
            _invalid("Choose a valid subcommand or use -- before arguments")
        tail = tail[token.end() :]
    args = tail.strip()
    if row.required and not args:
        _invalid(f"/{row.name} requires an argument")
    if args and row.kind in {"view", "workflow"}:
        _invalid(f"/{row.name} takes no arguments")
    return args


def command_input(
    display: UserDisplayContent | None,
    text: str,
    runtime: RuntimeSnapshot,
    plugins: SessionPlugins,
    *,
    allowed: bool,
) -> tuple[list[str], list[str]]:
    if display is None:
        return [], []
    markers = [b for b in display.content if b.get("type") == PLUGIN_COMMAND_MARKER]
    if not markers:
        return [], []
    if not allowed or len(markers) != 1:
        _invalid("Expected one plugin command on a user prompt")
    try:
        selection = PluginCommandSelection.model_validate({
            k: v for k, v in markers[0].items() if k != "type"
        })
    except ValidationError:
        _invalid("Invalid plugin command selection")
    action, _ = resolve_command(selection, text, runtime, plugins)
    if isinstance(action, SkillAction):
        prefix = next(
            p.component_prefix
            for p in plugins.materialized.resolution.plugins
            if p.name == selection.plugin
        )
        target = f"{prefix}:{action.name}"
        selected = [target]
        instruction = f"Apply the selected skill {html.escape(target)}."
    elif isinstance(action, PromptAction):
        selected = []
        instruction = f"Use these instructions for this request:\n{html.escape(action.text, quote=False)}"
    else:
        _invalid("This command cannot be submitted as a prompt")
    # The hint also delimits hidden context in flattened session previews,
    # where the typed alias need not match the skill name.
    return selected, [
        f'<plugin_mention name="{html.escape(selection.plugin)}">\n'
        f"The user selected the /{html.escape(selection.name)} command from this plugin. "
        f"{instruction}\n</plugin_mention>"
    ]
