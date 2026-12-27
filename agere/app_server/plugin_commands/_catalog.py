"""Project whole command groups into a bounded session catalogue."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from agere.app_server._loop_prompt import is_loop_prompt
from agere.app_server.models import ConfigIssue
from agere.app_server.protocol import PluginCommandSummary
from agere.core.plugins.commands import SkillAction

if TYPE_CHECKING:
    from agere.app_server._plugins import SessionPlugins
    from agere.app_server._skills import SkillProjection

_MAX_ROWS = 512


def command_catalog(
    plugins: SessionPlugins, skills: SkillProjection
) -> tuple[list[PluginCommandSummary], list[ConfigIssue]]:
    resolution = plugins.materialized.resolution
    if not any(p.commands for p in resolution.plugins):
        return [], []
    issues: list[ConfigIssue] = []
    paths = {p.name: p.root for p in resolution.plugins if p.commands}
    pinned = {p.name: p.manifest_digest for p in plugins.snapshot.plugins}
    invocable = {s.name.casefold() for s in skills.catalogue if s.user_invocable}
    roots: dict[str, list[list[PluginCommandSummary]]] = defaultdict(list)
    for plugin in resolution.plugins:
        if pinned.get(plugin.name) != plugin.manifest_digest:
            continue
        for root in plugin.commands:
            # /loop is expanded by the server even for non-terminal clients.
            if root.name in invocable or is_loop_prompt(f"/{root.name}"):
                continue
            rows: list[PluginCommandSummary] = []
            for item in (*root.subcommands, root):
                action = item.action
                if isinstance(action, SkillAction):
                    target = f"{plugin.component_prefix}:{action.name}"
                    if (
                        target not in skills.payloads
                        or target.casefold() not in invocable
                        or target not in resolution.skills
                    ):
                        action = None
                if action is None and (item is not root or not rows):
                    continue
                rows.append(
                    PluginCommandSummary(
                        name=root.name if item is root else f"{root.name} {item.name}",
                        plugin=plugin.name,
                        revision=plugin.content_digest,
                        kind=action.type if action else "group",
                        description=item.description,
                        grouped=item is root and bool(rows),
                        argument_hint=item.argument_hint,
                        required=item.required,
                    )
                )
            if rows:
                roots[root.name].append(rows)
    result: list[PluginCommandSummary] = []
    for name, groups in sorted(roots.items()):
        size = 1 if len(groups) > 1 else len(groups[0])
        if len(result) + size > _MAX_ROWS:
            for group in groups:
                issues.append(
                    ConfigIssue(
                        file=str(paths[group[0].plugin] / "commands" / f"{name}.json"),
                        code="plugin.command.limit",
                        message=f"Skipped /{name} from {group[0].plugin} ({len(group)} rows). The session allows {_MAX_ROWS} plugin command rows.",
                    )
                )
            continue
        if len(groups) > 1:
            owners = sorted(group[0].plugin for group in groups)
            result.append(
                PluginCommandSummary(
                    name=name,
                    plugin="",
                    revision="",
                    kind="conflict",
                    description=f"Conflicting /{name} commands from {', '.join(owners[:4])}",
                )
            )
        else:
            result.extend(sorted(groups[0], key=lambda row: row.name))
    return result, issues
