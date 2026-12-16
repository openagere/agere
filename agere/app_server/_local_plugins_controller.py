"""The ``plugins/local/*`` API: installed plugins listed and toggled from Desktop.

A plugin is addressed by its manifest name, which is also what
``disabled_plugins`` lists.

Each row is the effective entry of the RFC "Plugins local and remote
resolution" (DSK-2061): what a new session gets where no linked project
applies (``effective``), whether the user's switch can change it
(``locked``), and the linked projects where sessions get something else
(``exceptions``). One list call covers every linked project: the layers they
all share are built once, and each project only adds its own config and
plugins on top.

The user's AI Registry plugins are listed too, as the ``remote`` scope
(``agere.core.plugins.remote``): those that are on resolve from their download,
those that are off from the last synced list. Their switch writes to le-chat,
the choice Agere Work reads, rather than to ``disabled_plugins``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence, Set as AbstractSet
from dataclasses import dataclass, replace
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from agere.app_server._workspace_assets import WorkspaceAssetsCache

from pydantic import JsonValue, ValidationError

from agere.app_server._dispatch import RequestFailure, method_not_found
from agere.app_server._model import ProtocolModel, validate_wire
from agere.app_server.models import PluginComponentKind, PluginScope
from agere.app_server.protocol import (
    LocalPluginComponent,
    LocalPluginContents,
    LocalPluginEffective,
    LocalPluginException,
    LocalPluginIssue,
    LocalPluginStarterPrompt,
    LocalPluginSummary,
    LocalPluginWarning,
    LocalSkillRefusalData,
    PluginsLocalDetailsParams,
    PluginsLocalDetailsResponse,
    PluginsLocalListParams,
    PluginsLocalListResponse,
    PluginsLocalSetEnabledParams,
    PluginsLocalSetEnabledResponse,
    ProtocolErrorCode,
)
from agere.core.config import AgereConfigSchema
from agere.core.config.default_orchestrator import with_project_layer
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.config.layer import ConfigLayerError
from agere.core.config.models import MCPServer, MCPStdio
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.paths import PLUGIN_DATA_DIR, PLUGIN_STAGING_DIR
from agere.core.plugins import (
    InstalledPlugin,
    PluginConfigIssue,
    PluginDescriptor,
    PluginResolver,
    PluginSwitchShadowedError,
    PluginToggles,
    ResolvedPluginSet,
    is_required_plugin,
    set_plugin_enabled,
    user_facing_issues,
)
from agere.core.plugins.unsupported import UnsupportedPart, unsupported_parts
from agere.core.plugins.views import plugin_views
from agere.core.skills.models import SkillScope

__all__ = ["LOCAL_PLUGIN_METHODS", "LocalPluginsController"]

logger = logging.getLogger(__name__)

LOCAL_PLUGIN_METHODS = frozenset({
    "plugins/local/details",
    "plugins/local/list",
    "plugins/local/setEnabled",
})

type SessionFiles = Callable[[Path | None], HarnessFilesManager]
type OrchestratorLoader = Callable[
    [HarnessFilesManager], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
]


class LocalPluginsController:
    def __init__(
        self,
        session_files: SessionFiles,
        load_orchestrator: OrchestratorLoader,
        builtin_plugin_roots: Callable[[], Sequence[Path]],
        workspace_assets: WorkspaceAssetsCache | None = None,
    ) -> None:
        """``session_files(None)`` is the user's own config, the one toggles write."""
        self._session_files = session_files
        self._load_orchestrator = load_orchestrator
        self._builtin_plugin_roots = builtin_plugin_roots
        self._workspace_assets = workspace_assets

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        supported: AbstractSet[UnsupportedPart] = frozenset(),
    ) -> ProtocolModel:
        """``supported``: the parts the client runs, never reported unsupported.

        Dropped from every plugin the response carries, whether Agere read it
        from its files or le-chat's library list (``unsupportedParts``).
        """
        try:
            match method:
                case "plugins/local/list":
                    listed = await self._list(
                        validate_wire(PluginsLocalListParams, raw_params)
                    )
                    return listed.model_copy(
                        update={
                            "plugins": [
                                _without_parts(plugin, supported)
                                for plugin in listed.plugins
                            ]
                        }
                    )
                case "plugins/local/setEnabled":
                    toggled = await self._set_enabled(
                        validate_wire(PluginsLocalSetEnabledParams, raw_params)
                    )
                    return toggled.model_copy(
                        update={"plugin": _without_parts(toggled.plugin, supported)}
                    )
                case "plugins/local/details":
                    details = await self._details(
                        validate_wire(PluginsLocalDetailsParams, raw_params)
                    )
                    if details.contents is None:
                        return details
                    return details.model_copy(
                        update={"contents": _without_parts(details.contents, supported)}
                    )
                case _:
                    raise method_not_found(method)
        except ValidationError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc

    async def _list(self, params: PluginsLocalListParams) -> PluginsLocalListResponse:
        project_root = _project_root(params.project_root)
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        toggles = _toggles(orchestrator)
        listed = _listed(resolution, project_root)
        resolved = (
            await self._resolve_linked(orchestrator, params.linked_project_roots)
            if project_root is None
            else []
        )
        linked = [p for p in resolved if isinstance(p, _LinkedProject)]
        unreadable = [p for p in resolved if isinstance(p, _UnreadableProject)]
        exceptions = _exceptions(resolution, linked)
        return PluginsLocalListResponse(
            remote_syncing=False,
            plugins=[
                *(
                    _summary(
                        plugin,
                        resolution,
                        toggles,
                        exceptions.get(plugin.descriptor.name, []),
                    )
                    for plugin in listed
                ),
                *(
                    _project_summary(project, plugin)
                    for project in linked
                    for plugin in _project_plugins(project)
                ),
            ],
            issues=[
                *(
                    LocalPluginIssue(file=str(issue.file), message=issue.message)
                    for issue in user_facing_issues(resolution.issues)
                ),
                *(
                    LocalPluginIssue(
                        file=str(issue.file),
                        message=issue.message,
                        project_root=project.as_sent,
                    )
                    for project in linked
                    for issue in _project_issues(project)
                ),
            ],
            warnings=[
                LocalPluginWarning(project_root=project.as_sent)
                for project in unreadable
            ],
        )

    async def _details(
        self, params: PluginsLocalDetailsParams
    ) -> PluginsLocalDetailsResponse:
        project_root = _project_root(params.project_root)
        _orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        listed = _listed(resolution, project_root)
        installed = next((p for p in listed if p.descriptor.name == params.name), None)
        if installed is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"No plugin named {params.name!r}"
            )
        return PluginsLocalDetailsResponse(contents=_contents(installed))

    async def _resolve_linked(
        self, default: ConfigOrchestrator[AgereConfigSchema], roots: Sequence[str]
    ) -> list[_LinkedProject | _UnreadableProject]:
        """Each linked project's plugins, as a session trusting it resolves them.

        The layers every project shares are the default listing's, built
        once: a project only adds its own ``.agere/config.toml`` above the
        user's and its ``.agere/plugins``. One that cannot be read is kept with
        no resolution (a warning); one that is not a folder any more is
        dropped, as a session cannot open there.
        """
        sent = list(dict.fromkeys(roots))
        builtin_roots = self._builtin_plugin_roots()
        return list(
            await asyncio.gather(
                *(
                    self._resolve_project(default, as_sent, folder, builtin_roots)
                    for as_sent in sent
                    if (folder := _linked_root(as_sent)) is not None
                )
            )
        )

    async def _resolve_project(
        self,
        default: ConfigOrchestrator[AgereConfigSchema],
        as_sent: str,
        root: Path,
        builtin_roots: Sequence[Path],
    ) -> _LinkedProject | _UnreadableProject:
        files = self._session_files(root).trusting(root)
        try:
            orchestrator = await with_project_layer(default, files)
        except (ConfigLayerError, ValueError, ValidationError) as exc:
            logger.warning(
                "Could not read the config of the linked project %s: %s", root, exc
            )
            return _UnreadableProject(as_sent=as_sent)

        def resolve() -> ResolvedPluginSet:
            return PluginResolver.from_harness_files(
                files,
                builtin_roots=builtin_roots,
                data_root_base=PLUGIN_DATA_DIR.path,
                config_orchestrator=orchestrator,
                asset_cache=self._workspace_assets,
            ).resolve()

        try:
            resolution = await asyncio.to_thread(resolve)
        except Exception:
            # One checkout must never take the whole list down: it is a warning.
            logger.warning(
                "Could not resolve the plugins of the linked project %s",
                root,
                exc_info=True,
            )
            return _UnreadableProject(as_sent=as_sent)
        return _LinkedProject(
            root=root, as_sent=as_sent, resolution=resolution, orchestrator=orchestrator
        )

    async def _set_enabled(
        self, params: PluginsLocalSetEnabledParams
    ) -> PluginsLocalSetEnabledResponse:
        project_root = _project_root(params.project_root)
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        listed = _listed(resolution, project_root)
        plugin = next((p for p in listed if p.descriptor.name == params.name), None)
        if plugin is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"No plugin named {params.name!r}"
            )
        toggles = _toggles(orchestrator)
        turn_off = (
            _rival_plugins(plugin, resolution, toggles)
            if params.enabled and params.turn_off_collisions
            else []
        )
        _refuse_toggle(
            plugin,
            params.enabled,
            toggles,
            resolution,
            turning_off={rival.descriptor.name for rival in turn_off},
        )
        try:
            mutation = await set_plugin_enabled(
                await self._load_orchestrator(self._session_files(None)),
                plugin.descriptor,
                params.enabled,
                turn_off=[rival.descriptor for rival in turn_off],
            )
        except PluginSwitchShadowedError as exc:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"{exc.name!r} is fixed by configuration and cannot be toggled here",
                LocalSkillRefusalData(reason="locked").model_dump(mode="json"),
            ) from exc
        if mutation.failures:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR,
                f"Failed to update configuration: {mutation.failures[0]}",
            ) from mutation.failures[0]
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        updated = next(
            (p for p in resolution.installed if p.descriptor.name == params.name),
            replace(plugin, status="loaded" if params.enabled else "disabled"),
        )
        return PluginsLocalSetEnabledResponse(
            plugin=_summary(updated, resolution, _toggles(orchestrator), []),
            turned_off=[rival.descriptor.name for rival in turn_off],
        )

    async def _read(
        self, project_root: Path | None, trust_workspace: bool
    ) -> tuple[ConfigOrchestrator[AgereConfigSchema], ResolvedPluginSet]:
        files = self._session_files(project_root)
        if project_root is not None and trust_workspace:
            files = files.trusting(project_root)
        orchestrator = await self._load_orchestrator(files)
        builtin_roots = self._builtin_plugin_roots()

        def resolve() -> ResolvedPluginSet:
            return PluginResolver.from_harness_files(
                files,
                builtin_roots=builtin_roots,
                data_root_base=PLUGIN_DATA_DIR.path,
                staging_root_base=PLUGIN_STAGING_DIR.path,
                install_keys={},
                config_orchestrator=orchestrator,
                asset_cache=self._workspace_assets,
            ).resolve()

        return orchestrator, await asyncio.to_thread(resolve)


def _rival_plugins(
    plugin: InstalledPlugin, resolution: ResolvedPluginSet, toggles: PluginToggles
) -> list[InstalledPlugin]:
    rivals = set(_namespace_rivals(plugin, resolution))
    return [
        p
        for p in resolution.installed
        if p.descriptor.name in rivals and not toggles.locked(p.descriptor)
    ]


def _refuse_toggle(
    plugin: InstalledPlugin,
    enabled: bool,
    toggles: PluginToggles,
    resolution: ResolvedPluginSet,
    *,
    turning_off: AbstractSet[str] = frozenset(),
) -> None:
    name = plugin.descriptor.name
    if toggles.locked(plugin.descriptor):
        reason = (
            "is part of Agere and cannot be turned off"
            if is_required_plugin(plugin.descriptor)
            else "is fixed by configuration and cannot be toggled here"
        )
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"{name!r} {reason}",
            LocalSkillRefusalData(reason="locked").model_dump(mode="json"),
        )
    rivals = [
        rival
        for rival in _namespace_rivals(plugin, resolution)
        if rival not in turning_off
    ]
    if enabled and rivals:
        namespace = plugin.descriptor.namespace
        rival = rivals[0]
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"{name!r} shares the namespace {namespace!r} with {rival!r}, which is "
            f"on: turn {rival!r} off first",
            LocalSkillRefusalData(
                reason="namespace_collision", collides_with=rivals
            ).model_dump(mode="json"),
        )


def _toggles(orchestrator: ConfigOrchestrator[AgereConfigSchema]) -> PluginToggles:
    return PluginToggles(config=orchestrator.config)


def _listed(
    resolution: ResolvedPluginSet, project_root: Path | None
) -> list[InstalledPlugin]:
    """Without a project, the user's own and built-in plugins only."""
    return sorted(
        (
            plugin
            for plugin in resolution.installed
            if project_root is not None
            or plugin.descriptor.scope is not SkillScope.PROJECT
        ),
        key=lambda plugin: plugin.descriptor.name,
    )


def _namespace_rivals(
    plugin: InstalledPlugin, resolution: ResolvedPluginSet
) -> list[str]:
    """The other plugins on under the same namespace: all would drop out of sessions."""
    return sorted(
        other.descriptor.name
        for other in resolution.installed
        if other.descriptor.namespace == plugin.descriptor.namespace
        and other.descriptor.name != plugin.descriptor.name
        and other.status != "disabled"
    )


@dataclass(frozen=True, slots=True)
class _LinkedProject:
    root: Path
    # The folder as the client named it, so it can match its answer to the
    # project it linked there (``root`` is resolved: symlinks, ``~``).
    as_sent: str
    resolution: ResolvedPluginSet
    orchestrator: ConfigOrchestrator[AgereConfigSchema]


@dataclass(frozen=True, slots=True)
class _UnreadableProject:
    """A linked project whose config could not be read: it says nothing about
    any plugin, and comes back as a warning.
    """

    as_sent: str


def _linked_root(value: str) -> Path | None:
    """A linked project's folder, or None once it is gone: no session opens there."""
    root = Path(value).expanduser()
    if not root.is_absolute() or not root.is_dir():
        return None
    return root.resolve()


def _project_plugins(project: _LinkedProject) -> list[InstalledPlugin]:
    """The plugins a linked project itself holds, in its ``.agere/plugins``."""
    return sorted(
        (
            plugin
            for plugin in project.resolution.installed
            if plugin.descriptor.scope is SkillScope.PROJECT
        ),
        key=lambda plugin: plugin.descriptor.name,
    )


def _project_issues(project: _LinkedProject) -> list[PluginConfigIssue]:
    """Only those about the project's own files: the rest are the default's."""
    return [
        issue
        for issue in user_facing_issues(project.resolution.issues)
        if issue.file.resolve().is_relative_to(project.root)
    ]


def _project_summary(
    project: _LinkedProject, plugin: InstalledPlugin
) -> LocalPluginSummary:
    summary = _summary(plugin, project.resolution, _toggles(project.orchestrator), [])
    return summary.model_copy(update={"project_root": project.as_sent})


def _effective(plugin: InstalledPlugin) -> LocalPluginEffective:
    match plugin.status:
        case "disabled":
            return "off"
        case "collides":
            return "clash"
        case "loaded":
            return "on"


def _exceptions(
    default: ResolvedPluginSet, linked: Sequence[_LinkedProject]
) -> dict[str, list[LocalPluginException]]:
    """By plugin name, the linked projects where sessions get it another way.

    Only for the same plugin: a project's own plugin of that name replaces
    it there and is listed as a row of that project.
    """
    by_name = {p.descriptor.name: p for p in default.installed}
    found: dict[str, list[LocalPluginException]] = {}
    for project in linked:
        for plugin in project.resolution.installed:
            listed = by_name.get(plugin.descriptor.name)
            if listed is None or listed.descriptor.root != plugin.descriptor.root:
                continue
            effective = _effective(plugin)
            if effective == _effective(listed):
                continue
            found.setdefault(plugin.descriptor.name, []).append(
                LocalPluginException(
                    project_root=project.as_sent,
                    effective=effective,
                    collides_with=_namespace_rivals(plugin, project.resolution)
                    if effective == "clash"
                    else [],
                )
            )
    return found


def _summary(
    plugin: InstalledPlugin,
    resolution: ResolvedPluginSet,
    toggles: PluginToggles,
    exceptions: list[LocalPluginException],
) -> LocalPluginSummary:
    descriptor = plugin.descriptor
    return LocalPluginSummary(
        name=descriptor.name,
        display_name=descriptor.display_name,
        description=descriptor.description,
        version=descriptor.version,
        author=descriptor.author,
        scope=cast(PluginScope, descriptor.scope.value),
        source_format=descriptor.source_format.value,
        root=str(descriptor.root),
        components=_components(plugin),
        icon=_icon(descriptor.root),
        unsupported_parts=unsupported_parts(descriptor),
        starter_prompt=_starter_prompt(descriptor),
        enabled=plugin.status != "disabled",
        locked=toggles.locked(descriptor),
        required=is_required_plugin(descriptor),
        collides_with=_namespace_rivals(plugin, resolution)
        if plugin.status == "collides"
        else [],
        connectors=[],
        effective=_effective(plugin),
        exceptions=exceptions,
    )


def _without_parts[PluginT: LocalPluginSummary | LocalPluginContents](
    plugin: PluginT, supported: AbstractSet[UnsupportedPart]
) -> PluginT:
    parts = [part for part in plugin.unsupported_parts if part not in supported]
    return plugin.model_copy(update={"unsupported_parts": parts})


def _starter_prompt(descriptor: PluginDescriptor) -> LocalPluginStarterPrompt | None:
    declared = descriptor.starter_prompt
    if declared is None:
        return None
    return LocalPluginStarterPrompt(
        prompt=dict(declared.prompt) if declared.prompt is not None else None,
        submit=declared.submit,
    )


def _contents(plugin: InstalledPlugin) -> LocalPluginContents:
    descriptor = plugin.descriptor
    return LocalPluginContents(
        version=descriptor.version,
        author=descriptor.author,
        components=_components(plugin),
        connectors=[],
        unsupported_parts=unsupported_parts(descriptor),
    )


def _components(plugin: InstalledPlugin) -> list[LocalPluginComponent]:
    def component(
        kind: PluginComponentKind, label: str, description: str | None
    ) -> LocalPluginComponent:
        return LocalPluginComponent(
            kind=kind, name=label, description=(description or "").strip() or None
        )

    return [
        *(
            component("skill", name, skill.description)
            for name, skill in plugin.skills.items()
        ),
        *(
            component("knowledge", item.display_name or item.name, item.description)
            for item in plugin.knowledge
        ),
        *(
            component(
                "subagent" if agent.profile.agent_type.value == "subagent" else "agent",
                agent.name,
                agent.profile.description,
            )
            for agent in plugin.agents
        ),
        *(
            component("library", library.alias, library.language.capitalize())
            for library in plugin.libraries
        ),
        *(
            component(
                "hook", hook.declared_name or hook.config.name, hook.config.description
            )
            for hook in plugin.runtime_hooks
        ),
        *(
            component("mcp_server", server.source_id, _server_address(server.server))
            for server in plugin.mcp_servers
        ),
        *(
            component("connector", connector.source_id, ", ".join(connector.tools))
            for connector in plugin.connectors
        ),
        *(
            component("view", name, description)
            for name, description in plugin_views(plugin.descriptor.root)
        ),
    ]


_ICON_PATH = Path("ai.agere.app") / "icon.json"
# As Le Chat caps it (`PLUGIN_ICON_MAX_BYTES`): a drawn icon is under 1 KiB.
_ICON_MAX_BYTES = 4 * 1024


def _icon(root: Path) -> JsonValue:
    """The plugin's ``icon.json``, or None. Only drawn: the page validates it."""
    try:
        path = root / _ICON_PATH
        if path.stat().st_size > _ICON_MAX_BYTES:
            return None
        return cast(JsonValue, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _server_address(server: MCPServer) -> str:
    """The program a local server runs, or the address of a remote one."""
    if not isinstance(server, MCPStdio):
        return server.url
    command = server.command if isinstance(server.command, str) else server.command[0]
    return Path(command).name


def _project_root(value: str | None) -> Path | None:
    if value is None:
        return None
    root = Path(value).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Not a project folder: {value!r}",
            LocalSkillRefusalData(reason="not_a_project_folder").model_dump(
                mode="json"
            ),
        )
    return root.resolve()
