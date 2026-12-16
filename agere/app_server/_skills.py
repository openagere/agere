"""Projection of the workspace skill catalogue into Unified Harness configuration.

Core is handed *what a skill is* — name, description, and a real ``SKILL.md``
path it renders into the prompt. The local Runtime is handed *what a skill
says* — the already-rendered ``<skill_content>`` block. The client is handed
*what a skill is called* — the list behind the ``/`` menu. All three come out
of one pass over the same sources, which is what keeps the prompt catalogue,
the Runtime payload map, and the slash menu from drifting.

The Runtime never parses frontmatter and never learns what a skill is; that
stays on this side of the seam, exactly as it does for plugins.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from agere.app_server.models import ConfigIssue, SkillSummary
from agere.core.skills.manager import ShadowedSkill, SkillManager
from agere.core.skills.models import InstalledSkill, SkillInfo, SkillSource
from agere.core.tools.builtins.skill import render_skill_result, sample_skill_files

if TYPE_CHECKING:
    from agere.app_server._sandbox_skills import (
        SandboxSessionSkills,
        SandboxSkillLocation,
    )
    from agere.app_server._workspace_assets import WorkspaceAssetsCache
    from agere.core.config import AgereConfigSchema
    from agere.core.config.harness_files import HarnessFilesManager
    from agere_local_harness.protocol import (
        RustPluginContextDefinition,
        RustSkillDefinition,
    )

logger = logging.getLogger(__name__)

type RegistryVersions = Mapping[str, tuple[str, int]]


@dataclass(frozen=True, slots=True)
class SkillProjection:
    """One derivation's view of the skill catalogue."""

    definitions: tuple[RustSkillDefinition, ...]
    payloads: Mapping[str, str]
    model_payloads: Mapping[str, str]
    plugin_contexts: tuple[RustPluginContextDefinition, ...]
    catalogue: tuple[SkillInfo, ...]
    shadowed: tuple[ShadowedSkill, ...] = ()


def resolve_session_skills(
    config: Callable[[], AgereConfigSchema],
    *,
    harness_files: HarnessFilesManager,
    sandbox: SandboxSessionSkills | None = None,
) -> SkillManager:
    """With ``sandbox``, the project's own skills are those read in the sandbox, ranked
    where the host ranks its project's files.
    """
    return SkillManager(
        config,
        harness_files=harness_files,
        project_skills=None if sandbox is None else sandbox.project_skills,
    )


def host_skills(
    config: Callable[[], AgereConfigSchema], *, harness_files: HarnessFilesManager
) -> Mapping[str, SkillInfo]:
    return resolve_session_skills(config, harness_files=harness_files).available_skills


def installed_session_skills(
    config: Callable[[], AgereConfigSchema],
    *,
    harness_files: HarnessFilesManager,
    sandbox: SandboxSessionSkills | None = None,
) -> tuple[list[InstalledSkill], list[ConfigIssue]]:
    """In a sandbox, an active one is listed in the version the session runs."""
    manager = resolve_session_skills(
        config, harness_files=harness_files, sandbox=sandbox
    )
    installed = manager.installed_skills()
    issues = _config_issues(manager)
    if sandbox is None:
        return installed, issues
    return sandbox.installed(installed), [*issues, *sandbox.issues]


def _config_issues(manager: SkillManager) -> list[ConfigIssue]:
    unique = {(str(issue.file), issue.message) for issue in manager.config_issues}
    return [ConfigIssue(file=file, message=message) for file, message in sorted(unique)]


def discover_session_skills(
    config: Callable[[], AgereConfigSchema],
    *,
    harness_files: HarnessFilesManager,
    plugin_skills: Mapping[str, SkillInfo],
    plugin_contexts: Iterable[RustPluginContextDefinition],
    skill_tool_available: bool,
    sandbox: SandboxSessionSkills | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> tuple[list[ConfigIssue], SkillProjection]:
    """Project the session's skills."""
    manager, root_skills = _root_skills(config, harness_files, sandbox)
    issues = _config_issues(manager)
    if sandbox is not None:
        issues.extend(sandbox.issues)
    contexts = tuple(plugin_contexts)
    projection = project_core_skills(
        root_skills,
        plugin_skills=plugin_skills,
        plugin_contexts=contexts,
        locate=None if sandbox is None else sandbox.locate,
        workspace_assets=workspace_assets,
    )
    projection = replace(projection, shadowed=manager.shadowed)
    if skill_tool_available:
        return issues, projection
    return (
        issues,
        SkillProjection(
            definitions=(),
            payloads=projection.payloads,
            model_payloads={},
            plugin_contexts=tuple(_without_skills(context) for context in contexts),
            catalogue=projection.catalogue,
            shadowed=projection.shadowed,
        ),
    )


def _root_skills(
    config: Callable[[], AgereConfigSchema],
    harness_files: HarnessFilesManager,
    sandbox: SandboxSessionSkills | None,
) -> tuple[SkillManager, Mapping[str, SkillInfo]]:
    manager = resolve_session_skills(
        config, harness_files=harness_files, sandbox=sandbox
    )
    if sandbox is None:
        return manager, manager.available_skills
    return manager, {
        name: sandbox.copied_version(skill)
        for name, skill in manager.available_skills.items()
    }


def _without_skills(
    context: RustPluginContextDefinition,
) -> RustPluginContextDefinition:
    if not context.capabilities.skills:
        return context
    return context.model_copy(
        update={"capabilities": context.capabilities.model_copy(update={"skills": []})}
    )


def project_model_invocable_plugin_contexts(
    contexts: Iterable[RustPluginContextDefinition], skills: Mapping[str, SkillInfo]
) -> tuple[RustPluginContextDefinition, ...]:
    """Remove explicit-only skills from model-visible plugin contexts."""
    projected: list[RustPluginContextDefinition] = []
    for context in contexts:
        definitions = [
            definition
            for definition in context.capabilities.skills
            if (skill := skills.get(definition.name)) is None or skill.model_invocable
        ]
        if len(definitions) == len(context.capabilities.skills):
            projected.append(context)
            continue
        projected.append(
            context.model_copy(
                update={
                    "capabilities": context.capabilities.model_copy(
                        update={"skills": definitions}
                    )
                }
            )
        )
    return tuple(projected)


def _payload(
    skill: SkillInfo,
    location: SandboxSkillLocation | None = None,
    *,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> str:
    """Render the body the Runtime serves, file sample included."""
    if location is not None:
        return render_skill_result(
            skill, list(location.files), base_dir=location.base_dir
        ).content
    files = (
        workspace_assets.sample_skill_files(skill.skill_dir)
        if workspace_assets is not None
        else sample_skill_files(skill.skill_dir)
    )
    return render_skill_result(skill, files).content


def project_core_skills(  # noqa: PLR0912, PLR0915 - host and sandbox halves of one pass
    root_skills: Mapping[str, SkillInfo],
    *,
    plugin_skills: Mapping[str, SkillInfo],
    plugin_contexts: Iterable[RustPluginContextDefinition],
    locate: Callable[[SkillInfo], SandboxSkillLocation | None] | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> SkillProjection:
    """Project root and plugin skills into Core definitions and payloads.

    With ``locate``, every skill is pointed at its copy in the sandbox, and a
    skill without one is left out.
    """
    claimed: set[str] = set()
    payloads: dict[str, str] = {}
    model_payloads: dict[str, str] = {}
    definitions: list[RustSkillDefinition] = []
    catalogue: list[SkillInfo] = []

    contexts = project_model_invocable_plugin_contexts(plugin_contexts, plugin_skills)
    if locate is not None:
        from agere.app_server._sandbox_skills import relocate_plugin_contexts

        contexts = relocate_plugin_contexts(contexts, plugin_skills, locate)
    for definition in (
        definition for context in contexts for definition in context.capabilities.skills
    ):
        claimed.add(
            definition.path
            if locate is not None
            else str(_resolved(Path(definition.path)))
        )
        skill = plugin_skills.get(definition.name)
        if skill is not None:
            payload = _payload(
                skill,
                None if locate is None else locate(skill),
                workspace_assets=workspace_assets,
            )
            payloads[definition.name] = payload
            model_payloads[definition.name] = payload
            catalogue.append(skill.model_copy(update={"name": definition.name}))

    for name, skill in plugin_skills.items():
        if skill.model_invocable or name in payloads:
            continue
        location = None
        if locate is not None:
            location = locate(skill)
            if location is None:
                logger.warning("Dropped skill %r: it has no copy in the sandbox", name)
                continue
            claimed.add(location.path)
        elif skill.skill_path is not None:
            claimed.add(str(_resolved(skill.skill_path)))
        payloads[name] = _payload(skill, location, workspace_assets=workspace_assets)
        catalogue.append(skill.model_copy(update={"name": name}))

    for name, skill in root_skills.items():
        location = None
        if locate is not None:
            location = locate(skill)
            if location is None:
                logger.warning("Dropped skill %r: it has no copy in the sandbox", name)
                continue
            path: str = location.path
            resolved = location.path
        else:
            if skill.skill_path is None:
                logger.warning("Dropped root skill %r: it has no path", name)
                continue
            path = str(skill.skill_path)
            resolved = str(_resolved(skill.skill_path))
        if resolved in claimed:
            logger.debug(
                "Skipping root skill %r at %s: the path is already configured by a plugin",
                name,
                resolved,
            )
            continue
        definition = _accept_skill(name, description=skill.description, path=path)
        if definition is None:
            continue
        claimed.add(resolved)
        payload = _payload(skill, location, workspace_assets=workspace_assets)
        payloads[name] = payload
        if skill.model_invocable:
            definitions.append(definition)
            model_payloads[name] = payload
        catalogue.append(skill)

    return SkillProjection(
        definitions=tuple(definitions),
        payloads=payloads,
        model_payloads=model_payloads,
        plugin_contexts=contexts,
        catalogue=tuple(catalogue),
    )


def _accept_skill(
    name: str, *, description: str, path: str
) -> RustSkillDefinition | None:
    from agere_local_harness.protocol import RustSkillDefinition

    try:
        return RustSkillDefinition(name=name, description=description, path=path)
    except ValidationError as error:
        logger.warning("Dropped skill %r at %s: %s", name, path, error, exc_info=True)
        return None


def skill_identity(
    skills: Sequence[SkillSummary], name: str | None
) -> tuple[SkillSource | None, str | None]:
    skill = next((s for s in skills if s.name == name), None) if name else None
    if skill is None:
        return None, None
    return SkillSource(skill.source), None


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


__all__ = [
    "SkillProjection",
    "discover_session_skills",
    "host_skills",
    "installed_session_skills",
    "project_core_skills",
    "project_model_invocable_plugin_contexts",
    "resolve_session_skills",
    "skill_identity",
]
