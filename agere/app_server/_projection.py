from __future__ import annotations

from collections.abc import Iterable, Sequence
import hashlib
from typing import Literal, NamedTuple

from agere.app_server._goal_cost import ModelRates
from agere.app_server._skill_toggles import SkillToggles
from agere.app_server.config import (
    ConfigView,
    MissingApiKeyView,
    ModelConfigView,
    ModelSource,
)
from agere.app_server.models import (
    AgentSummary,
    ApprovalPolicySummary,
    DebugLogEntry,
    DebugLogPage,
    SkillSummary,
)
from agere.config_values import ThinkingLevel
from agere.core.agents import AgentManager, AgentProfile
from agere.core.config import AgereConfigSchema, ModelConfig
from agere.core.config.layers.agent_profile import AgentProfileLayer
from agere.core.config.layers.default import DefaultConfigLayer
from agere.core.config.layers.environment import EnvironmentLayer
from agere.core.config.layers.overrides import OverridesLayer
from agere.core.config.layers.project import ProjectConfigLayer
from agere.core.config.layers.user import SuppliedUserConfigLayer, UserConfigLayer
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.log_reader import PaginatedLogs
from agere.core.skills.models import InstalledSkill, SkillInfo, SkillScope, SkillSource
from agere.utils.api_keys import keyring_read_problem, resolve_api_key


class Selection(NamedTuple):
    active: AgentSummary
    agents: list[AgentSummary]
    active_approval_policy: ApprovalPolicySummary
    approval_policies: list[ApprovalPolicySummary]


class _RouteFacts(NamedTuple):
    compaction_threshold: int | None
    thinking: ThinkingLevel
    thinking_levels: list[ThinkingLevel]
    threshold_warning: str | None = None


# Model picker display priority, each layer with the group it lists models
# under: org-curated sources first, the user's own last. Display only -- which
# layer's values win is the merge's call.
_MODEL_SOURCES: tuple[tuple[str, ModelSource], ...] = (
    (ProjectConfigLayer.NAME, "project"),
    (AgentProfileLayer.NAME, "project"),
    (EnvironmentLayer.NAME, "project"),
    (OverridesLayer.NAME, "project"),
    (UserConfigLayer.NAME, "local"),
    # Stands in for the user file when an embedding host supplies the config.
    (SuppliedUserConfigLayer.NAME, "local"),
    (DefaultConfigLayer.NAME, "local"),
)


def project_config_view(
    config: AgereConfigSchema,
    *,
    active_model_pinned: bool = False,
    awaiting_experiment_model: bool = False,
    image_fallback: bool = False,
) -> ConfigView:
    active_model = config.get_active_model()
    describable = image_fallback and config.get_vision_fallback_model() is not None
    sources = _model_sources(config)
    available = config.available_models()
    models = [available[alias] for alias in sources if alias in available]
    models += [model for alias, model in available.items() if alias not in sources]
    active_facts = _route_facts(config, active_model)
    return ConfigView(
        active_model=_project_model_config(
            active_model,
            image_fallback=image_fallback,
            source=sources.get(active_model.alias),
            route_facts=active_facts,
            missing_api_key=_missing_api_key(config, active_model),
        ),
        active_model_pinned=active_model_pinned,
        images_supported=active_model.supports_images or describable,
        awaiting_experiment_model=awaiting_experiment_model,
        # The configured default, never the active model: clients render it as
        # the "Default (currently X)" hint, which must stay stable while a pin
        # is in effect.
        default_model_alias=config.resolve_default_model_alias(),
        default_agent=config.default_agent,
        default_approval_policy=config.default_approval_policy,
        theme=config.theme,
        log_level=config.log_level,
        disable_welcome_banner_animation=config.disable_welcome_banner_animation,
        disable_selection_animation=config.disable_selection_animation,
        cursor_blink=config.cursor_blink,
        vim_keybindings=config.vim_keybindings,
        show_dangerous_directory_warning=config.show_dangerous_directory_warning,
        autocopy_to_clipboard=config.autocopy_to_clipboard,
        enable_mouse_capture=config.enable_mouse_capture,
        enable_sticky_prompt=config.enable_sticky_prompt,
        enable_user_hints=config.enable_user_hints,
        collapse_turn_details=config.collapse_turn_details,
        enable_file_autocomplete=config.enable_file_autocomplete,
        file_watcher_for_autocomplete=config.file_watcher_for_autocomplete,
        ask_confirmation_on_exit=config.ask_confirmation_on_exit,
        voice_mode_enabled=config.voice_mode_enabled,
        show_thinking_nodes=config.show_thinking_nodes,
        show_subagent_status_list=config.show_subagent_status_list,
        worktree_limit=config.worktree_limit,
        auto_worktree=config.auto_worktree,
        enable_update_checks=config.enable_update_checks,
        enable_notifications=config.enable_notifications,
        enable_system_trust_store=config.enable_system_trust_store,
        experimental_enable_tab_status=config.experimental_enable_tab_status,
        crash_reports_enabled=False,
        experimental_enable_registry_skills=False,
        enable_pr_monitoring=config.enable_pr_monitoring,
        experimental_enable_storage_usage=config.experimental_enable_storage_usage,
        experimental_shared_app_server=config.experimental_shared_app_server,
        experimental_shared_app_server_enforced=config.origin_of(
            "experimental_shared_app_server"
        )
        in {"managed-toml", "admin"},
        models=[
            _project_model_config(
                model,
                image_fallback=image_fallback,
                source=sources.get(model.alias),
                route_facts=active_facts
                if model == active_model
                else _route_facts(config, model),
                missing_api_key=_missing_api_key(config, model),
            )
            for model in models
        ],
        validation_warnings=[
            *config.validation_warnings,
            *filter(None, [active_facts.threshold_warning]),
        ],
    )


def _model_sources(config: AgereConfigSchema) -> dict[str, ModelSource]:
    """Each model alias's group, from the highest-priority layer defining it.

    The keys come in picker order: walking the layers by priority, an alias
    first appears under its highest defining layer, in that layer's own order
    (the catalog's order for the catalog group). A layer that only adjusts a
    model, such as a thinking level a pick writes for the session, defines
    nothing and never moves it.
    """
    defined = config.defined_entries_by_layer("models")
    sources: dict[str, ModelSource] = {}
    for layer, source in _MODEL_SOURCES:
        for alias in defined.get(layer, ()):
            sources.setdefault(alias, source)
    return sources


def offered_levels(
    config: AgereConfigSchema, model: ModelConfig
) -> list[ThinkingLevel]:
    return _route_facts(config, model).thinking_levels


def _route_facts(config: AgereConfigSchema, model: ModelConfig) -> _RouteFacts:
    from agere.app_server._completion_facts import (
        ModelFactsError,
        compile_agent_route_facts,
    )

    try:
        facts = compile_agent_route_facts(config.get_provider_for_model(model), model)
    except (ModelFactsError, ValueError):
        thinking = model.route_thinking or model.thinking
        levels = list(model.thinking_levels)
        if thinking not in levels:
            levels.append(thinking)
        return _RouteFacts(model.auto_compact_threshold, thinking, levels)
    return _RouteFacts(
        facts.compaction_threshold,
        facts.thinking,
        list(facts.thinking_levels),
        facts.threshold_warning,
    )


def _project_model_config(
    model: ModelConfig,
    *,
    image_fallback: bool,
    source: ModelSource | None,
    route_facts: _RouteFacts,
    missing_api_key: MissingApiKeyView | None = None,
) -> ModelConfigView:
    compaction_threshold, thinking, thinking_levels, _ = route_facts
    image_delivery: Literal["native", "resource_link"] | None = None
    if model.supports_images:
        image_delivery = "native"
    elif image_fallback:
        image_delivery = "resource_link"
    return ModelConfigView(
        name=model.name,
        alias=model.alias,
        thinking=thinking,
        supports_images=model.supports_images is True,
        display_name=model.display_name or model.alias,
        max_context_length=model.max_context_length,
        auto_compact_threshold=compaction_threshold,
        image_delivery=image_delivery,
        thinking_levels=thinking_levels,
        source=source,
        missing_api_key=missing_api_key,
        cost_budget_available=ModelRates.of(model).priced,
    )


def _missing_api_key(
    config: AgereConfigSchema, model: ModelConfig
) -> MissingApiKeyView | None:
    try:
        provider = config.get_provider_for_model(model)
    except ValueError:
        return None
    # A typed key would not fix a provider whose calls send something else:
    # the Mistral connection's credential (a sign-in or the onboarding key), a
    # Google token Vertex mints, or a credential command's output.
    if provider.uses_vertex or provider.uses_credential_command:
        return None
    env_var = provider.api_key_env_var
    if not env_var or resolve_api_key(env_var) is not None:
        return None
    # A keyring that failed to answer, or has not answered yet, may hold the
    # key: the turn error asks to unlock it, and a prompt would only store a
    # second copy.
    if keyring_read_problem(env_var) is not None:
        return None
    return MissingApiKeyView(provider=provider.name, env_var=env_var)


def project_selection(agents: AgentManager) -> Selection:
    """The session's agent and policy with the ones it may switch to.

    Subagents stay listed: clients tell them apart by ``agent_type``.
    """
    return Selection(
        active=project_agent_summary(agents.active_agent),
        agents=[
            project_agent_summary(profile)
            for profile in agents.available_agents.values()
        ],
        active_approval_policy=project_policy_summary(agents.active_policy),
        approval_policies=[
            project_policy_summary(agents.available_policies[name])
            for name in agents.get_policy_order()
        ],
    )


def project_skill_summaries(skills: Iterable[SkillInfo]) -> list[SkillSummary]:
    return [_skill_summary(skill) for skill in skills]


def _skill_summary(
    skill: SkillInfo, *, enabled: bool = True, locked: bool = False, active: bool = True
) -> SkillSummary:
    return SkillSummary.model_validate({
        "name": skill.name,
        "description": skill.description,
        "prompt": skill.prompt,
        "user_invocable": skill.user_invocable,
        "source": skill.source.value,
        "scope": skill.scope.value,
        "registry": skill.registry.model_dump() if skill.registry else None,
        "enabled": enabled,
        "locked": locked,
        "active": active,
    })


def writable_disabled_skills(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
) -> Sequence[str] | None:
    """The writable layer's own ``disabled_skills``, or None when unavailable."""
    return writable_list_field(orchestrator, "disabled_skills")


def writable_list_field(
    orchestrator: ConfigOrchestrator[AgereConfigSchema], field: str
) -> Sequence[str] | None:
    """The writable layer's own value of a concat-merged list, or None when unavailable.

    Such a list's effective value is every layer at once, while a toggle can
    only add to or remove from the writable one. Reads the cached layer rather
    than loading, to stay usable from sync projection.
    """
    try:
        layer = orchestrator.get_layer(orchestrator.writable_layer_name)
    except KeyError:
        return None
    data = layer.cached_data
    if data is None:
        return None
    names = getattr(data, field, None)
    return list(names) if names else []


def project_installed_skill_summaries(
    skills: Iterable[InstalledSkill],
    config: AgereConfigSchema,
    user_disabled: Sequence[str] | None = None,
) -> list[SkillSummary]:
    """Browser rows for *skills*, marked against the config's skill filters.

    ``enabled`` is whether the agent loads the skill. ``locked`` is whether the
    browser can change that, and the two are independent: a skill can be
    enabled and locked, or disabled and locked.

    ``user_disabled`` is the writable layer's own ``disabled_skills``.
    ``disabled_skills`` concatenates across layers, so a name a project or admin
    layer disabled cannot be re-enabled by rewriting the writable one; without
    it a row offers a toggle that silently does nothing. Omitting the argument
    assumes a single layer.

    Plugin skills are locked: they come from an installed plugin and are managed
    through ``/plugins``, not by this config. So is a skill picked for the session:
    a toggle would disable its name for every later session.

    ``active`` is whether the agent resolves the skill's name to it. A pin that
    another skill of the same name shadows is still listed, so it can be managed.
    """
    disabled = config.disabled_skills
    toggles = SkillToggles(
        allowed=config.enabled_skills,
        disabled=disabled,
        own=list(disabled if user_disabled is None else user_disabled),
    )

    def _enabled(info: SkillInfo) -> bool:
        return info.source is SkillSource.PLUGIN or toggles.enabled(info.name)

    def _locked(info: SkillInfo) -> bool:
        return (
            info.source is SkillSource.PLUGIN
            or info.scope is SkillScope.SESSION
            or toggles.locked(info.name)
        )

    return [
        _skill_summary(
            skill.info,
            enabled=_enabled(skill.info),
            locked=_locked(skill.info),
            active=skill.active,
        ).model_copy(update=_file_of(skill.info))
        for skill in skills
    ]


def _file_of(skill: SkillInfo) -> dict[str, object]:
    """A local skill's file as its root lists it, so a delete names the link of a
    linked folder, never the folder it points at.
    """
    entry = skill.entry_path
    if entry is not None:
        folder = entry.parent
        return {
            "path": str(entry),
            "linked": folder.is_symlink() or folder.is_junction(),
        }
    path = skill.skill_path
    return {"path": None if path is None else str(path), "linked": False}


def project_debug_logs(logs: PaginatedLogs) -> DebugLogPage:
    return DebugLogPage(
        entries=[
            DebugLogEntry(
                id=hashlib.sha1(
                    entry.raw_line.encode("utf-8"), usedforsecurity=False
                ).hexdigest(),
                timestamp=entry.timestamp,
                ppid=entry.ppid,
                pid=entry.pid,
                level=entry.level,
                message=entry.message,
                raw_line=entry.raw_line,
            )
            for entry in logs.entries
        ],
        has_more=logs.has_more,
        cursor=logs.cursor,
    )


def project_agent_summary(profile: AgentProfile) -> AgentSummary:
    return AgentSummary(
        name=profile.name,
        display_name=profile.display_name,
        description=profile.description,
        agent_type=profile.agent_type,
    )


def project_policy_summary(profile: AgentProfile) -> ApprovalPolicySummary:
    return ApprovalPolicySummary(
        name=profile.name,
        display_name=profile.display_name,
        description=profile.description,
        safety=profile.safety,
    )
