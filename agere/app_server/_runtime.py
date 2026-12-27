from __future__ import annotations

import asyncio
from collections.abc import (
    Callable,
    Collection,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
    Set as AbstractSet,
)
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from enum import StrEnum, auto
import hashlib
import json
from pathlib import Path
import shutil
import stat
import tempfile
import threading
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import JsonValue, ValidationError

from agere import __version__
from agere._experimental_harness import (
    create_experimental_harness_host,
    runtime_startup_error,
)
from agere.app_server._agent_types import (
    AgentToolCatalogue,
    AgentToolsFactory,
    AgentTypeSource,
    ResolvedAgentTypes,
    agent_file_issues,
    resolve_agent_types,
    workspace_agent_rejections,
    workspace_agent_types,
)
from agere.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolCaller,
    ClientToolDeclarationError,
    ClientToolDefinition,
    ClientToolError,
    ClientToolExecutor,
    ClientToolPermissionContext,
    ClientToolPermissionResolver,
    ClientToolResult,
    ClientToolRunner,
    ClientTools,
)
from agere.app_server._connection_protocol import (
    AgentPlugin,
    ClientToolDefinitionParams,
)
from agere.app_server._credentials_manifest import write_credentials_manifest
from agere.app_server._host import HostRequestHandler
from agere.app_server._host_hooks import (
    SESSION_START_CONTEXT_BINDING_ID,
    HostHook,
    HostHooks,
    SessionHooks,
    SessionStartContexts,
    session_start_context_binding,
    session_start_context_handler,
)
from agere.app_server._ignored_tool_settings import ignored_tool_settings
from agere.app_server._imports import build_local_imports_service
from agere.app_server._pr_attach import pull_request_list_tools_offered
from agere.app_server._pr_auto_fix import pull_request_tools_offered
from agere.app_server._projection import (
    project_config_view,
    project_selection,
    project_skill_summaries,
)
from agere.app_server._provided_tools import (
    TODO_TOOL_NAME,
    agere_tool_groups,
    enter_worktree_offered,
    start_session_offered,
)
from agere.app_server._runtime_host_port import (
    RuntimeContextCapabilities,
    RuntimeType,
    context_capabilities,
)
from agere.app_server._session_backend_port import SessionBackendHost
from agere.app_server._session_backend_services import SessionBackendServices
from agere.app_server._session_config_cache import (
    BuiltSessionConfig,
    SessionConfigKey,
    session_config_inputs,
)
from agere.app_server._session_model import active_model_is_pinned
from agere.app_server._session_spawn import (
    ORCHESTRATION_INSTRUCTIONS,
    SpawnModel,
    spawn_models,
)
from agere.app_server._skills import (
    SkillProjection,
    discover_session_skills,
    host_skills,
)
from agere.app_server._surface_instructions import (
    ClientSurface,
    client_surface,
    with_surface_instructions,
)
from agere.app_server._workspace_assets import WorkspaceAssetsCache
from agere.app_server._worktree_session import session_harness_files
from agere.app_server.client import AppServerClient
from agere.app_server.client_tools import ClientToolHandler
from agere.app_server.models import (
    AgentStatsSnapshot,
    ConfigIssue,
    ConnectorCounts,
    MCPState,
    PublicChildModel,
    ToolSummary,
)
from agere.app_server.plugin_commands import command_catalog
from agere.app_server.protocol import (
    ClientCapabilities,
    ClientInfo,
    PluginCommandSummary,
    RuntimeSnapshot,
    SessionMCPHttpServer,
    SessionMCPServer,
    SessionMCPStdioServer,
    SessionOptions,
    TransportKind,
)
from agere.app_server.run_export import HeadlessUsageError, RunOutcome
from agere.app_server.transport import JsonRpcTransport, memory_transport_pair
from agere.app_server.web_tools import ResolvedWebFetchSource, resolve_web_fetch_source
from agere.core.agents.manager import AgentManager
from agere.core.agents.models import AgentProfile, ApprovalPolicyName
from agere.core.agents.registry import agent_refused_tools, apply_profile_overrides
from agere.core.config import (
    AgereConfigSchema,
    MCPHttp,
    MCPServer,
    MCPStaticAuth,
    MCPStdio,
    MCPStreamableHttp,
    ModelConfig,
    SessionLoggingConfig,
    UtilityFeature,
    build_default_orchestrator,
)
from agere.core.config.builder import InvalidConfigError
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.config.layers.managed import local_managed_layer
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.config.shell_timeouts import shell_max_timeout, shell_timeout_seconds
from agere.core.git.worktree import ManagedWorktree
from agere.core.hooks.config import load_hooks_file, load_hooks_from_fs
from agere.core.hooks.models import (
    HOST_HOOK_TYPES,
    HookConfig,
    HookConfigResult,
    HookProtocol,
    HookSource,
    HookType,
    RuntimeHookDefinition,
)
from agere.core.llm.completion import CompletionTransport
from agere.core.llm.utility_completion import select_utility_model
from agere.core.llm.utility_credentials import UtilityCredentials
from agere.core.plugins.unsupported import UnsupportedPart
from agere.core.prompts import UtilityPrompt
from agere.core.session.session_permissions import (
    start_restrict_session_log_permissions,
)
from agere.core.skills.models import SkillInfo, SkillScope
from agere.core.system_prompt import (
    ProjectContextProvider,
    get_agents_md_section,
    get_commit_signature_section,
    git_bash_form,
)
from agere.core.tools.manager import ToolManager
from agere.core.tools.models import ToolPermission
from agere.core.tools.permissions import PermissionStore
from agere.core.utils.matching import name_matches, non_blank_patterns
from agere.core.utils.shell import AGERE_SESSION_ENV
from agere.observability.logging import logger
from agere.utils import AgentEntrypoint
from agere.utils.http import (
    configure_ssl_context,
    harness_client_certificate,
    mcp_user_agent,
    with_user_agent,
)
from agere.utils.keyring_reads import after_keyring_reads
from agere.utils.paths import is_dangerous_directory
from agere.utils.platform import (
    CommandEnvironmentMode as _CommandEnvironmentMode,
    host_command_environment_mode,
)
from agere.utils.session_environment import (
    SessionEnvironment,
    base_environ_for,
    credential_variables,
    current_session_environment,
    fallback_cwd,
)

_SHORT_SESSION_ID_LENGTH = 8
# A tool result past about 16,000 characters is saved to a file, and the model
# gets its first and last 4,000 or so with the file's path. The Harness Core
# counts about four characters a token. The gap between the two keeps a result
# just over the threshold from being saved for little gain.
_LARGE_OUTPUT_MAX_TOKENS = 4_000
_LARGE_OUTPUT_VISIBLE_TOKENS = 2_000


def _command_tool_name(mode: _CommandEnvironmentMode) -> str:
    """The Agere tool whose settings configure the command environment's tool."""
    return "bash" if mode == "unix" else mode


def _bash_timeout(
    tool_name: str, overrides: Mapping[str, object] | None
) -> RustBashTimeoutSettings:
    """The command tool's default and maximum timeouts, in seconds, for Core.

    Both as the user set them in the configuration (or the agent profile), or
    Agere's own when neither is set; the native tool's defaults do not apply.
    Each is read as the config schema reads it at load, exactly, so Core gets
    the number in the config. A default set alone within Agere's own maximum
    runs under that maximum; other partial pairs are config errors at load.
    """
    from agere_local_harness.agere import bash_timeout

    overrides = overrides or {}
    seconds = {
        key: shell_timeout_seconds(tool_name, key, overrides[key])
        for key in ("default_timeout", "max_timeout_seconds")
        if overrides.get(key) is not None
    }
    default = seconds.get("default_timeout")
    return bash_timeout(
        default,
        shell_max_timeout(default, seconds.get("max_timeout_seconds")),
        default_setting=f"tools.{tool_name}.default_timeout",
        max_setting=f"tools.{tool_name}.max_timeout_seconds",
    )


def _build_project_context_section(
    config: AgereConfigSchema, harness_files: HarnessFilesManager, cwd: Path
) -> str:
    """Replicate the legacy system prompt's project-context block.

    Includes the absolute working directory, git status (branch, main
    branch, porcelain status, recent commits), and any extra working
    directories — the same information ``build_system_prompt`` injects for
    the legacy backend.
    """
    from string import Template

    is_dangerous, reason = is_dangerous_directory(cwd)
    if is_dangerous:
        template = UtilityPrompt.DANGEROUS_DIRECTORY.read()
        return Template(template).safe_substitute(
            reason=reason.lower(), abs_path=cwd.resolve()
        )

    context = ProjectContextProvider(
        config=config.project_context, root_path=cwd
    ).get_full_context()

    cwd_resolved = cwd.resolve()
    return _with_extra_roots(
        context,
        [
            *(
                root
                for root in harness_files.project_roots
                if root.resolve() != cwd_resolved
            ),
            *harness_files.access_roots,
        ],
    )


def _prefetch_project_context(config: AgereConfigSchema, cwd: Path) -> None:
    # Git runs while the rest of the session is built; derivation waits on it.
    if not config.include_project_context or is_dangerous_directory(cwd)[0]:
        return
    ProjectContextProvider(
        config=config.project_context, root_path=cwd
    ).prefetch_git_status()


def _with_extra_roots(context: str, extra_roots: Sequence[Path]) -> str:
    if not extra_roots:
        return context
    dirs_lines = "\n".join(_extra_root_line(d) for d in extra_roots)
    return (
        f"{context}\n\nAdditional working directories (treated with the same "
        f"file-access permissions as the primary working directory):\n" + dirs_lines
    )


def _extra_root_line(root: Path) -> str:
    if git_bash_path := git_bash_form(root):
        return f" - {root} (Git Bash path: {git_bash_path})"
    return f" - {root}"


def _child_models(
    sources: Iterable[AgentTypeSource],
    model_of: Callable[[Mapping[str, Any]], PublicChildModel | None],
) -> dict[str, PublicChildModel]:
    """The model each agent type declares, by name; a later source takes a name over."""
    models = {source.name: model_of(source.profile.overrides) for source in sources}
    return {name: model for name, model in models.items() if model is not None}


def _agent_profile_prompt(
    profile: AgentProfile,
) -> tuple[str | None, ConfigIssue | None]:
    """The prompt text an agent profile asks for, or why it cannot have it."""
    from agere.core.prompts import MissingPromptFileError, load_system_prompt

    prompt_id = profile.overrides.get("system_prompt_id")
    if not isinstance(prompt_id, str) or not prompt_id:
        return None, None
    try:
        return load_system_prompt(prompt_id), None
    except (MissingPromptFileError, ValueError) as error:
        logger.warning("Agent %r: %s", profile.name, error)
        return None, ConfigIssue(
            file=str(profile.source_path or profile.name),
            message=f"Agent '{profile.name}': {error}",
        )


_PLAN_INSTRUCTIONS = """\
## Plans

The user follows long work through your todo list, shown in the turn while it \
runs. Use it without being asked whenever a task has three or more steps, the \
user gives several tasks, or a skill you follow has phases: write the list \
before the first step and advance it as each step finishes. Answer a question \
or make a single quick change without one. When subagents run in parallel, \
update the list as each result returns from `wait` instead of deferring \
updates until the end. Add any extra step you introduce mid-work (such as \
verification or spot-checking) to the list before doing it, and before your \
final answer mark every finished item completed (or cancelled if dropped) so \
nothing completed remains in_progress. Send the first list in a response \
of its own: the turn shows a tool call only once its response completes. The \
list shows only on the reply that wrote it, and a new reply starts with every \
user message, including one sent while you work, and with every turn that \
starts without one, such as a goal continuation or a scheduled run. So at the \
start of every reply that continues an unfinished plan, write the list again, \
in a response of its own, before you continue.
"""

_DESKTOP_FILE_LINK_INSTRUCTIONS = """\
## Local Desktop file references

When referring to an existing file inside the current session workspace in a
user-facing response, use a descriptive Markdown link with an absolute file: URI,
for example [src/main.ts:42](file:///absolute/worktree/src/main.ts#L42).
Resolve relative paths against the current session workspace, including its
active worktree, not a previous workspace or the original repository checkout.
Use standard file URI syntax: file:///absolute/path on POSIX and
file:///C:/absolute/path on Windows, with forward slashes. Percent-encode spaces
and URI-reserved characters in file names, such as # and %, in the URI.
To point at a line, end the URI with #L42, or #L42-L50 for a range; Files opens
the file at that line. Keep URLs to remote resources as HTTP/HTTPS.
Do not invent paths or use file: links for directories, missing files, remote
sandbox files, or files outside the current session workspace.
"""


def _filter_skill_names(
    names: Collection[str], *, enabled: Sequence[str], disabled: Sequence[str]
) -> frozenset[str]:
    if enabled:
        patterns = list(enabled)
        return frozenset(name for name in names if name_matches(name, patterns))
    if disabled:
        patterns = list(disabled)
        return frozenset(name for name in names if not name_matches(name, patterns))
    return frozenset(names)


def _build_unified_system_instructions(  # noqa: PLR0913 - one input per prompt section
    config: AgereConfigSchema,
    harness_files: HarnessFilesManager,
    *,
    cwd: Path,
    surface: ClientSurface,
    base: str | None = None,
    extra: str | None = None,
    sandbox_workspace: SandboxWorkspaceContext | None = None,
    sandbox_roots: Sequence[Path] = (),
    project_instructions: str | None = None,
    background_processes: bool = False,
    command_environment: str = "unix",
    local_desktop: bool = False,
    todo_plan: bool = False,
    worktree_rule: bool = False,
    orchestration: bool = False,
    loadable_skills: Collection[str] = (),
    apply_shell_guidance: bool = True,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> str:
    """The session's system instructions."""
    from agere_local_harness.agere import (
        build_agere_code_system_instructions,
        with_shell_guidance,
    )

    sorted_skills = tuple(sorted(set(loadable_skills)))
    auto_worktree = config.auto_worktree if worktree_rule else False

    def build_base_instructions() -> str:
        behavior = build_agere_code_system_instructions(variant=config.system_prompt_id)
        variant: str | None = config.system_prompt_id
        root_instructions = base or with_surface_instructions(
            behavior,
            variant=variant,
            surface=surface,
            loadable_skills=sorted_skills,
            final_message=config.experimental_enable_final_message_guidance,
        )
        text = (
            with_shell_guidance(
                root_instructions,
                background_processes=background_processes,
                command_environment=command_environment,
            )
            if apply_shell_guidance
            else root_instructions
        )
        if local_desktop:
            text = f"{text}\n\n{_DESKTOP_FILE_LINK_INSTRUCTIONS.strip()}"
        if todo_plan:
            text = f"{text}\n\n{_PLAN_INSTRUCTIONS.strip()}"
        if extra:
            text = f"{text}\n\n{extra}"
        if config.include_commit_signature:
            text = f"{text}\n\n{get_commit_signature_section()}"
        if worktree_rule:
            text = f"{text}\n\n{_WORKTREE_RULES[auto_worktree]}"
        if orchestration:
            text = f"{text}\n\n{ORCHESTRATION_INSTRUCTIONS}"
        return text

    if workspace_assets is not None:
        base_key: tuple[object, ...] = (
            config.system_prompt_id,
            base,
            surface,
            sorted_skills,
            config.experimental_enable_final_message_guidance,
            background_processes,
            command_environment,
            apply_shell_guidance,
            local_desktop,
            todo_plan,
            extra,
            config.include_commit_signature,
            worktree_rule,
            auto_worktree,
            orchestration,
        )
        instructions = workspace_assets.get_base_prompt(
            base_key, build_base_instructions
        )
    else:
        instructions = build_base_instructions()

    if config.include_project_context:
        if sandbox_workspace is None:
            project_context = _build_project_context_section(config, harness_files, cwd)
            project_docs = harness_files.load_project_docs()
        else:
            project_context = _with_extra_roots(
                sandbox_workspace.project_context, sandbox_roots
            )
            project_docs = sandbox_workspace.project_docs
        agents_md_section = get_agents_md_section(
            harness_files.load_user_doc(),
            project_docs,
            project_instructions=project_instructions,
        )

        def build_full_instructions() -> str:
            combined = f"{instructions}\n\n{project_context}"
            if agents_md_section:
                return f"{combined}\n\n{agents_md_section}"
            return combined

        if workspace_assets is not None:
            return workspace_assets.intern_full_prompt(
                instructions,
                project_context,
                agents_md_section or "",
                build_full_instructions,
            )
        return build_full_instructions()
    return instructions


_WORKTREE_RULE_COMMON = """\
Skip all this for questions, reviews and read-only investigation. Once you \
are in a worktree, the choice is settled: keep editing there. When a task \
continues work you started in a worktree, re-enter that one rather than \
creating another."""

# Keyed by the `auto_worktree` setting: off edits the checkout in place, on
# enters a worktree before the first edit. An explicit user request for their
# checkout or for a worktree always wins over both. Neither names the
# checkout's state: reading it takes a `git status`, which would hold up every
# session open, so the agent runs it when it is about to edit.
_WORKTREE_RULES: dict[bool, str] = {
    False: f"""\
## Worktrees

The working directory is the user's own checkout. Make edits in place; call \
`enter_worktree` only when the user asks to work in a worktree. \
{_WORKTREE_RULE_COMMON}""",
    True: f"""\
## Worktrees

The working directory is the user's own checkout. Before the first edit, run \
`git status`: a new worktree starts from the default branch, without the work \
in progress the checkout may hold (a branch other than the default one, or \
uncommitted changes). When the request is about that work (fixing, finishing \
or testing it), edit the checkout in place. Otherwise, unless the user asks to \
work in their checkout, call `enter_worktree` before the first edit and work \
there. {_WORKTREE_RULE_COMMON}""",
}


def _may_leave_for_a_worktree(cwd: Path) -> bool:
    """Whether the agent could move off ``cwd`` into a worktree.

    Not from a directory outside a repository, from one without commits, or
    from a managed worktree. Read from disk without starting git: every
    session open asks.
    """
    from agere.core.git.errors import GitError
    from agere.core.git.repo import GitRepo

    if ManagedWorktree.at(cwd) is not None:
        return False
    try:
        with GitRepo.open(cwd) as repository:
            return repository.has_commits_on_disk()
    except (GitError, OSError):
        return False


def session_spawner_for(services: SessionBackendServices) -> SessionSpawner | None:
    return services if services.client_capabilities().session_spawn else None


def session_peers_for(services: SessionBackendServices) -> SessionPeers | None:
    return services if services.client_capabilities().session_peers else None


def _named_provider(name: str) -> Callable[[AgereConfigSchema], ProviderConfig]:
    """Select a provider by name, so a key always matches its route's endpoint.

    Raising becomes an auth-required state in the credential service.
    """

    def select(config: AgereConfigSchema) -> ProviderConfig:
        provider = next((p for p in config.providers if p.name == name), None)
        if provider is None:
            raise ValueError(f"Provider '{name}' is no longer configured")
        return provider

    return select


def _check_active_provider_key(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
    run_keys: Mapping[str, str] | None,
) -> None:
    """Raise ``MissingAPIKeyError`` when the active provider has no credential."""
    config = orchestrator.config
    try:
        provider = config.get_active_provider()
    except ValueError:
        return
    env_var = provider.api_key_env_var
    if env_var and run_keys and run_keys.get(env_var):
        return
    config.require_active_provider_api_key()


def _utility_provider_route(
    provider_cfg: ProviderConfig,
    *,
    session_provider_name: str,
    credentials: ProviderCredentialProvider,
    enabled: bool,
) -> LocalProviderRoute | None:
    """A utility completion's provider destination, or None to reuse the session's.

    Used by the smart-approve classifier. The route
    is set only when the caller enables it and the selected provider differs from
    the session's active provider. Same-provider callers reuse the session adapter
    and its credentials, so the route stays None.
    """
    if not enabled or provider_cfg.name == session_provider_name:
        return None
    from agere_local_harness.agere import LocalProviderRoute

    return LocalProviderRoute(
        provider=provider_cfg.name,
        backend=str(provider_cfg.backend),
        api_style=provider_cfg.api_style,
        base_url=provider_cfg.api_base,
        credentials=credentials,
        reasoning_field_name=provider_cfg.reasoning_field_name,
        emits_finish_reason=provider_cfg.emits_finish_reason,
        tool_result_images=provider_cfg.sends_tool_result_images,
        extra_headers=with_user_agent(
            provider_cfg.resolved_headers(credential_variables(credentials)),
            provider_cfg.backend,
        ),
        project_id=provider_cfg.project_id,
        region=provider_cfg.region,
    )


def _compaction_model_input_modalities(
    agent: ModelFacts, compaction: ModelFacts
) -> list[RustInputModality] | None:
    """What the compaction model reads, when it differs from the agent model."""
    from agere_local_harness.agere import rust_input_modalities

    if list(compaction.input_modalities) == list(agent.input_modalities):
        return None
    return rust_input_modalities(compaction.input_modalities)


if TYPE_CHECKING:
    from agere.app_server._agent_socket import AgentSocketMount
    from agere.app_server._left_turns import (
        LeftTurns,
        ListOnOwnChannel,
        OpenLeftTurnChannel,
        RequestOnOwnChannel,
    )
    from agere.app_server._local_mcp_tools import LocalMCPTools
    from agere.app_server._local_projects import LocalProjectStore
    from agere.app_server._mcp_auth import MCPAuthenticationService
    from agere.app_server._open_sessions import OpenSessions
    from agere.app_server._plugin_mcp import PluginMCPCatalog
    from agere.app_server._plugins import SessionPlugins, UnifiedPluginProvider
    from agere.app_server._process_services import ProcessServices
    from agere.app_server._process_settings import ProcessSettings
    from agere.app_server._provider_credentials import ProviderCredentialService
    from agere.app_server._sandbox_skills import SandboxSkills
    from agere.app_server._sandbox_workspace import SandboxWorkspaceContext
    from agere.app_server._scheduled_loop_registry import (
        LoopWakeResult,
        OpenLoopChannel,
        ScheduledLoopRegistry,
    )
    from agere.app_server._session_backend_port import ResolvedMCPCatalog
    from agere.app_server._session_peers import SessionPeers
    from agere.app_server._session_spawn import SessionSpawner
    from agere.app_server._subagent_permissions import SubagentPermissions
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedReadContext,
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )
    from agere.app_server._unified_import_writer import UnifiedSessionImportWriter
    from agere.app_server.server import AppServer
    from agere.core.config import ProviderConfig
    from agere.core.plugins import PluginMCPServerDefinition
    from agere_local_harness.agere import (
        HelperCrashCount,
        HookContext,
        LocalProviderRoute,
        ProviderCredentialProvider,
        SandboxAdapter,
    )
    from agere_local_harness.agere.completion_profile import ModelFacts
    from agere_local_harness.agere.plugins import DeclaredCompletionRoute
    from agere_local_harness.protocol import (
        RustBashTimeoutSettings,
        RustInputModality,
        RustRuntimeBuiltinToolName,
        RustToolGroupDefinition,
    )


def merge_plugin_mcp_into_catalog(
    catalog: ResolvedMCPCatalog,
    plugin_mcp: PluginMCPCatalog,
    *,
    authentication: MCPAuthenticationService,
    principal_scope: str | None = None,
) -> ResolvedMCPCatalog:
    """Merge plugin-owned MCP servers the harness can run into a config catalog.

    A plugin source whose name a configured server already owns is skipped, so
    the harness runs the config entry. The plugin server's name never reaches
    the merged catalog, and ``plugin_owned_names`` reflects that.
    """
    from agere.app_server._session_backend_port import (
        ResolvedMCPCatalog as _ResolvedMCPCatalog,
        ResolvedMCPServerConfig,
    )
    from agere.core.config import MCPStdio
    from agere.core.skills.models import SkillScope

    configured_names = frozenset(server.name for server in catalog.servers)
    plugin_servers: list[ResolvedMCPServerConfig] = []
    for source in plugin_mcp.sources():
        if source.name in configured_names:
            continue
        server = source.entry.server
        reference = authentication.reference_for(
            server, owner="plugin", principal_scope=principal_scope
        )
        project_plugin = source.entry.definition.scope is SkillScope.PROJECT
        if isinstance(server, MCPStdio):
            argv = server.argv()
            plugin_servers.append(
                ResolvedMCPServerConfig(
                    name=source.name,
                    transport="stdio",
                    url=None,
                    command=argv[0] if argv else None,
                    args=tuple(argv[1:]),
                    cwd=(
                        Path(server.cwd).expanduser().resolve() if server.cwd else None
                    ),
                    env=server.env,
                    authorization=reference,
                    prompt=server.prompt,
                    startup_timeout_s=server.startup_timeout_sec,
                    tool_timeout_s=server.tool_timeout_sec,
                    sampling_enabled=server.sampling_enabled,
                    disabled=server.disabled,
                    disabled_tools=frozenset(server.disabled_tools),
                    project_plugin=project_plugin,
                )
            )
        else:
            plugin_servers.append(
                ResolvedMCPServerConfig(
                    name=source.name,
                    transport=server.transport,
                    url=server.url,
                    command=None,
                    args=(),
                    cwd=None,
                    env={},
                    authorization=reference,
                    prompt=server.prompt,
                    startup_timeout_s=server.startup_timeout_sec,
                    tool_timeout_s=server.tool_timeout_sec,
                    sampling_enabled=server.sampling_enabled,
                    disabled=server.disabled,
                    disabled_tools=frozenset(server.disabled_tools),
                    project_plugin=project_plugin,
                )
            )
    if not plugin_servers:
        return catalog
    all_servers = (*catalog.servers, *plugin_servers)
    payload = [
        {
            "name": server.name,
            "transport": server.transport,
            "url": server.url,
            "command": server.command,
            "args": list(server.args),
            "cwd": str(server.cwd) if server.cwd is not None else None,
            "env": dict(server.env),
            "authorization": {
                "server_name": server.authorization.server_name,
                "server_fingerprint": server.authorization.server_fingerprint,
                "kind": server.authorization.kind,
                "owner": server.authorization.owner,
            },
            "prompt": server.prompt,
            "startup_timeout_s": server.startup_timeout_s,
            "tool_timeout_s": server.tool_timeout_s,
            "sampling_enabled": server.sampling_enabled,
            "disabled": server.disabled,
            "disabled_tools": sorted(server.disabled_tools),
            "project_plugin": server.project_plugin,
        }
        for server in all_servers
    ]
    revision = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return _ResolvedMCPCatalog(revision=revision, servers=all_servers)


def plugin_owned_names(catalog: ResolvedMCPCatalog) -> frozenset[str]:
    """Names in a merged catalog that a plugin owns, not a config entry.

    Derived from the catalog the harness was actually configured with, so a
    name a configured server won is absent here even though a plugin source
    declared it. This is the set the authorization adapter needs to route
    ``owner`` on references the harness sends back.
    """
    return frozenset(
        server.name
        for server in catalog.servers
        if server.authorization.owner == "plugin"
    )


@dataclass(frozen=True, slots=True)
class NewSessionIntent:
    pass


@dataclass(frozen=True, slots=True)
class ContinueSessionIntent:
    pass


@dataclass(frozen=True, slots=True)
class ResumeSessionIntent:
    session_id: str

    def __post_init__(self) -> None:
        if not self.session_id:
            raise ValueError("A session ID is required to resume a session")


type LocalSessionIntent = NewSessionIntent | ContinueSessionIntent | ResumeSessionIntent


@dataclass(frozen=True, slots=True)
class ClientDescriptor:
    info: ClientInfo
    capabilities: ClientCapabilities = field(default_factory=ClientCapabilities)


def _no_environment() -> SessionEnvironment | None:
    return None


def _default_client() -> ClientDescriptor:
    return ClientDescriptor(info=ClientInfo(name="agere_client", version=__version__))


@dataclass(frozen=True, slots=True)
class LocalHarnessOptions:
    client: ClientDescriptor = field(default_factory=_default_client)
    session_options: SessionOptions = field(
        default_factory=lambda: SessionOptions(cwd=str(fallback_cwd().resolve()))
    )
    session: LocalSessionIntent = field(default_factory=NewSessionIntent)
    client_tool_handler: ClientToolHandler | None = None

    # Runs the workspace tools in this sandbox instead of on the host, and
    # reads the workspace context through it. Requires the Unified Harness.
    sandbox: SandboxAdapter | None = field(default=None, kw_only=True)
    # Tools the embedding host runs itself, offered to every session next to
    # Agere's own. Internal: nothing on the wire declares them. Requires the
    # Unified Harness.
    client_tools: ClientTools | None = field(default=None, kw_only=True)
    # The user config to read in place of the user config file, as the parsed
    # TOML document. Saves to it stay in memory. Internal: an embedding host
    # serving many runs gives each its own.
    user_config: Mapping[str, Any] | None = field(default=None, kw_only=True)
    # Project instructions the embedding host gives every session, shown to
    # the model ahead of the project's AGENTS.md docs. Requires the Unified
    # Harness.
    project_instructions: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class _SessionConfig:
    config_orchestrator: ConfigOrchestrator[AgereConfigSchema]
    harness_files: HarnessFilesManager
    config_inputs: Hashable | None = None


# The harness always binds a session to a concrete on-disk store: there is no
# in-memory backend, and a ``None`` root silently falls back to the configured save
# dir. One root per process, because ``configure_storage`` refuses to move the root
# while a session is bound to it. Every app-server on the process holds a lease, so
# the last one out removes the tree: a stop is not the end of the process, and ACP
# keeps opening sessions on it. A later session gets a fresh root, which
# ``configure_storage`` accepts because nothing is bound by then.
class ThrowawayStorageRoot:
    PREFIX = "agere-session-logging-disabled-"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._leases: set[ThrowawayStorageLease] = set()

    @property
    def current(self) -> Path | None:
        with self._lock:
            return self._path

    def lease(self) -> ThrowawayStorageLease:
        lease = ThrowawayStorageLease(self)
        with self._lock:
            self._leases.add(lease)
        return lease

    def path(self) -> Path:
        with self._lock:
            if self._path is None:
                try:
                    self._path = Path(tempfile.mkdtemp(prefix=self.PREFIX))
                except OSError as exc:
                    raise RuntimeError(
                        "session_logging.enabled is false and no temporary "
                        "directory is available to hold the session store"
                    ) from exc
                logger.debug("Throwaway session store created at %s", self._path)
            return self._path

    def release(self, lease: ThrowawayStorageLease) -> None:
        with self._lock:
            # Dropping a lease rather than counting down, because the same lease
            # is released twice: `session/stop` closes the root, and a disconnect
            # closes it again, the first never having marked the app server shut
            # down. Idempotent here by construction, not by a flag the callers
            # race on from worker threads.
            self._leases.discard(lease)
            if self._leases:
                return
            path, self._path = self._path, None
        self._remove(path)

    def discard(self) -> None:
        with self._lock:
            self._leases.clear()
            path, self._path = self._path, None
        self._remove(path)

    def _remove(self, path: Path | None) -> None:
        if path is None:
            return
        try:
            shutil.rmtree(path, onexc=_reopen_and_retry)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning(
                "Failed to remove the throwaway session store at %s", path, exc_info=exc
            )


class ThrowawayStorageLease:
    def __init__(self, root: ThrowawayStorageRoot) -> None:
        self._root = root

    def release(self) -> None:
        self._root.release(self)


def _reopen_and_retry(
    func: Callable[[str], None], path: str, exc: BaseException
) -> None:
    # The Harness checks plugin packages out as read-only trees under the same
    # storage root the sessions live in, and nothing can be unlinked from one until
    # its directory is writable again.
    if not isinstance(exc, PermissionError):
        raise exc
    target = Path(path)
    parent = target.parent
    parent.chmod(parent.stat().st_mode | stat.S_IRWXU)
    # Windows refuses to remove a read-only file or folder whatever its parent allows.
    if not target.is_symlink():
        target.chmod(target.stat().st_mode | stat.S_IWRITE)
    func(path)


@dataclass(frozen=True, slots=True)
class HarnessServer:
    _server: AppServer
    _transport: JsonRpcTransport
    _reconnectable: bool = False

    async def serve(self) -> None:
        await self._server.serve_connection(
            self._transport, close_on_disconnect=not self._reconnectable
        )

    async def wake_due_scheduled_loop(self) -> LoopWakeResult:
        return await self._server.wake_due_scheduled_loop()

    def connect_client(self) -> AppServerClient:
        if not self._reconnectable:
            raise RuntimeError("This app-server transport cannot reconnect")
        client_transport, server_transport = memory_transport_pair()
        return AppServerClient(
            client_transport,
            run_peer=lambda: self._server.serve_connection(
                server_transport, close_on_disconnect=False
            ),
        )


def client_tool_groups_for(
    groups: Sequence[RustToolGroupDefinition],
    plugin_names: frozenset[str],
    bound: SessionPlugins,
) -> list[RustToolGroupDefinition]:
    """The client tool groups a session may call: its BUILTIN plugins that the
    client declared at ``initialize``.
    """
    return [
        group
        for group in groups
        if group.name in bound_client_plugin_names(bound, plugin_names)
    ]


def bound_client_plugin_names(
    bound: SessionPlugins, plugin_names: frozenset[str]
) -> frozenset[str]:
    """The names of a session's BUILTIN plugins the client declared at
    ``initialize``.
    """
    return frozenset(
        plugin.name
        for plugin in bound.materialized.resolution.plugins
        if plugin.scope == SkillScope.BUILTIN and plugin.name in plugin_names
    )


@dataclass
class _BoundSession:
    """A session's plugin set plus the event a release or re-pin sets to revoke
    its in-flight client tool calls.
    """

    plugins: SessionPlugins
    revoked: asyncio.Event = field(default_factory=asyncio.Event)


class BoundSessionClientToolRunner:
    """Delegates to the connection runner only when the caller's session still
    runs the tool's plugin; a release or re-pin cancels in-flight calls.
    """

    def __init__(
        self, bound: dict[str, _BoundSession], runner: ClientToolRunner
    ) -> None:
        self._bound = bound
        self._runner = runner

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        caller = call.caller
        namespace = call.name.partition(".")[0]
        entry = self._bound.get(caller.session_id) if caller is not None else None
        if (
            entry is None
            or entry.revoked.is_set()
            or not any(
                plugin.name == namespace and plugin.scope == SkillScope.BUILTIN
                for plugin in entry.plugins.materialized.resolution.plugins
            )
        ):
            return ClientToolResult(
                error=ClientToolError(
                    "The client tool caller is unavailable", "client_tool_unavailable"
                )
            )
        task = asyncio.create_task(self._runner.call_tool(call))
        revoked = asyncio.create_task(entry.revoked.wait())
        try:
            done, _pending = await asyncio.wait(
                (task, revoked), return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                return await task
            return ClientToolResult(
                error=ClientToolError(
                    "The client tool caller is unavailable", "client_tool_unavailable"
                )
            )
        finally:
            task.cancel()
            revoked.cancel()
            await asyncio.gather(task, revoked, return_exceptions=True)

    async def resolve_permission(
        self, name: str, input_value: JsonValue, caller: ClientToolCaller | None
    ) -> ClientToolPermissionContext:
        resolve_fn = getattr(self._runner, "resolve_permission", None)
        if not callable(resolve_fn) or caller is None:
            return ClientToolPermissionContext()
        namespace = name.partition(".")[0]
        entry = self._bound.get(caller.session_id) or self._bound.get(
            caller.root_session_id
        )
        if (
            entry is None
            or entry.revoked.is_set()
            or not any(
                plugin.name == namespace and plugin.scope == SkillScope.BUILTIN
                for plugin in entry.plugins.materialized.resolution.plugins
            )
        ):
            return ClientToolPermissionContext()
        resolver = cast(ClientToolPermissionResolver, resolve_fn)

        async def _run() -> ClientToolPermissionContext:
            return await resolver(name, input_value, caller)

        task = asyncio.create_task(_run())
        revoked = asyncio.create_task(entry.revoked.wait())
        try:
            done, _pending = await asyncio.wait(
                (task, revoked), return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                return await task
            return ClientToolPermissionContext()
        finally:
            task.cancel()
            revoked.cancel()
            await asyncio.gather(task, revoked, return_exceptions=True)


class HarnessProcess:
    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        harness_files: HarnessFilesManager | None = None,
        *,
        services: ProcessServices,
        additional_builtin_plugin_roots: Sequence[Path] = (),
        shared: bool = False,
        sandbox: SandboxAdapter | None = None,
        client_tools: ClientTools | None = None,
        user_config: Mapping[str, Any] | None = None,
        project_instructions: str | None = None,
        agent_socket: AgentSocketMount | None = None,
        credentials: Mapping[str, str] | None = None,
        process_settings: ProcessSettings | None = None,
    ) -> None:
        from agere.app_server._plugins import packaged_builtin_plugin_roots
        from agere.app_server.mcp_catalog import MCPCatalogService
        from agere.app_server.plugin_catalog import PluginCatalogService

        # Shared with every other channel of the OS process, which owns them.
        self.services = services
        # The agent server's sandbox, tools and instructions, when the
        # handshake succeeded; otherwise every session open reports its failure.
        self._agent_socket = agent_socket
        # A run's own API keys, by environment variable name: they resolve
        # before this process's, for its model calls only.
        self._credentials = credentials
        # What this process applies to every run, which a session's config
        # must agree with.
        self._process_settings = process_settings
        if agent_socket is not None and agent_socket.agent_socket is not None:
            sandbox = agent_socket.agent_socket.sandbox
            client_tools = agent_socket.agent_socket.client_tools()
            project_instructions = agent_socket.agent_socket.instructions
        if (
            sandbox is not None
            and harness_files is not None
            and "project" in harness_files.sources
        ):
            # The project lives in the sandbox; its config, skills and hooks
            # would be read from the host's disk at the same path.
            raise HeadlessUsageError("A sandboxed session cannot load project files")
        self.imports = build_local_imports_service(
            self.build_import_writer, self.build_import_local_projects
        )
        self.harness_files = harness_files or HarnessFilesManager(
            sources=("user",) if sandbox is not None else ("user", "project")
        )
        if user_config is not None:
            self.harness_files = replace(self.harness_files, user_config=user_config)
        self._sandbox = sandbox
        # The tool helper's crashes in a row in the sandbox, counted across
        # this process's sessions, as they share the sandbox. Made with the
        # first unified session.
        self._helper_crashes: HelperCrashCount | None = None
        # The skills copied into the sandbox, shared by this process's sessions.
        self._sandbox_skills: SandboxSkills | None = None
        if sandbox is not None:
            from agere.app_server._sandbox_skills import SandboxSkills

            self._sandbox_skills = SandboxSkills(sandbox)
        # First: tools Agere cannot offer fail the process before any session.
        self._client_tools = ClientToolExecutor(client_tools)
        # The template advertises socket-declared groups host-wide; groups a
        # client declares at ``initialize`` ride on their plugin capabilities.
        self._template_client_tool_groups = self._client_tools.groups
        # The plugins a client declared at ``initialize`` whose tools this
        # process serves, and the plugin set each bound session runs.
        self._client_plugin_names: frozenset[str] = frozenset()
        self._bound_session_plugins: dict[str, _BoundSession] = {}
        self._project_instructions = project_instructions
        self._close_lock = asyncio.Lock()
        self._closed = False
        self._shared = shared
        self._experimental_harness_host: object | None = None
        self._throwaway_storage_root = ThrowawayStorageRoot()
        self._builtin_plugin_roots = [
            *packaged_builtin_plugin_roots(),
            *additional_builtin_plugin_roots,
        ]
        # The session_start context each session owes its next message, shared by
        # every session of this process: a Host-global builtin pre_agent hook
        # hands it over.
        self.session_start_contexts = SessionStartContexts()
        self.mcp_authentication = services.mcp_authentication
        self.mcp_catalog = MCPCatalogService(
            self.mcp_authentication,
            sessionless_catalog_factory=self.build_sessionless_mcp_catalog,
        )
        self.host_handler = HostRequestHandler(
            self.harness_files,
            worktrees=services.worktrees,
            session_configs=services.session_configs,
            image_fallback=True,
            builtin_plugin_roots=self._builtin_plugin_roots,
            open_sessions=services.open_sessions,
            config_changes=services.config_changes,
            workspace_assets=services.workspace_assets,
        )
        self.plugin_catalog = PluginCatalogService()

    def _local_harness_host(self) -> Any:
        if self._experimental_harness_host is None:
            candidate = create_experimental_harness_host(
                http_transport_pool=self.services.http_pool.local
            )
            # The Host-global builtin hook registry: the lazy AGENTS.md
            # injection handler must not land in any session's *foreign*
            # handler map, or it surfaces public hook-run notices. The
            # matching binding is merged into every session's compiled
            # hooks at context build (see merge_agents_md_hook).
            from agere.app_server._agents_md_hooks import agents_md_hook_handlers

            try:
                builtin_hooks = agents_md_hook_handlers(self.harness_files)
                cast(Any, candidate).configure_hook_handlers(
                    replace(
                        builtin_hooks,
                        pre_agent_turn={
                            **builtin_hooks.pre_agent_turn,
                            SESSION_START_CONTEXT_BINDING_ID: session_start_context_handler(
                                self.session_start_contexts
                            ),
                        },
                    )
                )
            except Exception as exc:
                raise runtime_startup_error(
                    f"the runtime host rejected its configuration: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            self._experimental_harness_host = candidate
        return self._experimental_harness_host

    def configure_agent_plugins(
        self,
        plugins: list[AgentPlugin],
        definitions: list[ClientToolDefinitionParams],
        runner: ClientToolRunner,
    ) -> None:
        if plugins and self._shared:
            raise ValueError("Client tools require a dedicated client session host")
        if not plugins and not definitions:
            return
        roots = {plugin.name: Path(plugin.root).resolve() for plugin in plugins}
        if len(roots) != len(plugins) or len(set(roots.values())) != len(roots):
            raise ValueError("Client plugins require distinct names and roots")
        if any(tool.namespace not in roots for tool in definitions):
            raise ValueError("Client tools require a declared Agent Plugin")
        if self._client_plugin_names or self._client_tools.group_names:
            raise ValueError("Client tools cannot change while sessions are active")
        bound_runner = BoundSessionClientToolRunner(self._bound_session_plugins, runner)
        self._client_plugin_names = frozenset(roots)
        self._client_tools = ClientToolExecutor(
            ClientTools(
                definitions=[
                    ClientToolDefinition(
                        namespace=tool.namespace,
                        name=tool.name,
                        description=tool.description,
                        input_schema=tool.input_schema,
                        output_schema=tool.output_schema,
                        default_permission=tool.default_permission,
                        permission_scope=tool.permission_scope,
                        permission_group=tool.permission_group,
                    )
                    for tool in definitions
                ],
                runner=bound_runner,
                resolve_permission=bound_runner.resolve_permission,
            )
        )

    def _client_tool_groups(
        self, bound: SessionPlugins
    ) -> list[RustToolGroupDefinition]:
        return client_tool_groups_for(
            self._client_tools.groups, self._client_plugin_names, bound
        )

    async def _remember_bound_plugins(
        self, session_id: str, bound: SessionPlugins
    ) -> None:
        existing = self._bound_session_plugins.get(session_id)
        if existing is not None:
            same = bound_client_plugin_names(
                existing.plugins, self._client_plugin_names
            ) == bound_client_plugin_names(bound, self._client_plugin_names)
            if same:
                existing.plugins = bound
                return
            existing.revoked.set()
        self._bound_session_plugins[session_id] = _BoundSession(bound)

    async def _forget_bound_plugins(self, session_id: str) -> None:
        entry = self._bound_session_plugins.pop(session_id, None)
        if entry is not None:
            entry.revoked.set()

    def bind_api_key_policy(
        self,
        factory: Callable[[], AbstractContextManager[None]],
        *,
        environment: Callable[[], SessionEnvironment | None] = _no_environment,
    ) -> None:
        self._api_key_policy_factory = factory
        self._connection_environment = environment

    def bind_principal_scope(self, provider: Callable[[], str]) -> None:
        del provider

    def principal_scope(self) -> str:
        return ""

    def create_session_backend_host(
        self, services: SessionBackendServices
    ) -> SessionBackendHost:
        from agere.app_server._unified_harness_backend_adapter import adapt_harness_host

        if self._agent_socket is not None:
            self._agent_socket.subscribe(services.notify)
        # One per app server, even in a shared process: closing one app server
        # waits for its own background hooks only, and leaves the others running.
        host_hooks = HostHooks()
        process = self

        class _BuildSessionContext:
            async def __call__(
                self,
                options: SessionOptions,
                *,
                require_api_key: bool = True,
                entrypoint: AgentEntrypoint = "cli",
            ) -> UnifiedSessionContext:
                return await self.build_for_runtime(
                    options,
                    require_api_key=require_api_key,
                    entrypoint=entrypoint,
                    runtime_type=None,
                )

            async def build_for_runtime(
                self,
                options: SessionOptions,
                *,
                require_api_key: bool = True,
                entrypoint: AgentEntrypoint = "cli",
                runtime_type: RuntimeType | None = None,
                session_id: str | None = None,
            ) -> UnifiedSessionContext:
                context = await process.build_unified_session_context(
                    options,
                    require_api_key=require_api_key,
                    entrypoint=entrypoint,
                    runtime_type=runtime_type,
                    session_id=session_id,
                    session_spawner=session_spawner_for(services),
                    session_peers=session_peers_for(services),
                    reply_route=services,
                    agent_worktrees=services.client_capabilities().agent_worktrees,
                    agent_projects=services.client_capabilities().agent_projects,
                    supported_plugin_parts=services.client_capabilities().supported_plugin_parts(),
                    todo_plan=services.client_capabilities().todo_plan,
                )
                return replace(context, host_hooks=host_hooks)

        return adapt_harness_host(
            None,
            _BuildSessionContext(),
            services,
            host_factory=self._local_harness_host,
            host_hooks=host_hooks,
            pin_session_options=None
            if self._agent_socket is None
            else self._agent_socket.pin_session_options,
            worktree_housekeeping=self.services.worktrees,
            subscription_index_rebuild=self.services.subscription_index_rebuild,
            worktree_naming_credentials=self.utility_credentials,
            open_sessions=self.services.open_sessions,
            session_leases=self.services.session_leases,
            listed_rows=self.services.listed_rows,
            build_read_context=self.build_unified_read_context,
            build_resume_bootstrap=self.build_unified_resume_bootstrap,
            session_hosts=self.services.session_hosts,
            http_pool=self.services.http_pool,
            # Neither the CLI nor ``agere -p`` reaches ``HarnessProcess.close``
            # on the way out; both stop at the host's shutdown. A store hung
            # off ``close`` alone would survive every interactive run. A
            # shared process outlives each app server: only ``close`` may shut
            # its Host down and discard the store the Host still writes into.
            release_storage=(
                None if self._shared else self._throwaway_storage_root.lease().release
            ),
            owns_host=not self._shared,
        )

    def utility_credentials(
        self, orchestrator: ConfigOrchestrator[AgereConfigSchema]
    ) -> UtilityCredentials:
        """The connection's credentials for a utility call made with a config
        of its own (worktree naming, which loads the config of the directory
        it names in).
        """
        return UtilityCredentials(
            for_provider=lambda name: self._provider_credentials(orchestrator, name),
            run_keys=self._credentials,
        )

    def _provider_credentials(
        self,
        orchestrator: ConfigOrchestrator[AgereConfigSchema],
        provider_name: str,
        *,
        environment: SessionEnvironment | None = None,
    ) -> ProviderCredentialService:
        """What a call to the provider named ``provider_name`` sends, pinned to
        that provider so a key always matches its route's endpoint.

        ``environment`` is the session's; by default, the one in effect here.
        """
        from agere.app_server._provider_credentials import ProviderCredentialService

        return ProviderCredentialService(
            orchestrator,
            select_provider=_named_provider(provider_name),
            credentials=self._credentials,
            environment=environment,
        )

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
        errors: list[BaseException] = []
        try:
            await self.imports.close()
        except BaseException as exc:
            errors.append(exc)
        if self._experimental_harness_host is not None:
            try:
                await cast(Any, self._experimental_harness_host).shutdown()
            except BaseException as exc:
                errors.append(exc)
        await asyncio.to_thread(self._throwaway_storage_root.discard)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Failed to close the harness process", errors)

    def _unified_storage_root(self, session_logging: SessionLoggingConfig) -> str:
        if session_logging.enabled:
            save_dir = Path(session_logging.save_dir)
            # Storage usage counts every store open here, not only the default.
            self.services.storage_usage.add_session_root(save_dir)
            self.services.worktrees.add_session_root(save_dir)
            return session_logging.save_dir
        return str(self._throwaway_storage_root.path())

    async def build_sessionless_mcp_catalog(
        self,
    ) -> ConfigOrchestrator[AgereConfigSchema]:
        session_config = await self._build_session_config(SessionOptions())
        return session_config.config_orchestrator

    def new_local_mcp_tools(
        self, entrypoint: Callable[[], AgentEntrypoint]
    ) -> LocalMCPTools:
        """The user's local MCP tools for one connection, without a session:
        the user's own config and local plugins, on this process's shared
        stdio pool. ``entrypoint`` is the connection's, read when a server
        opens.
        """
        from agere.app_server._local_mcp_tools import (
            LocalMCPDependencies,
            LocalMCPTools,
        )
        from agere.app_server._plugins import resolve_plugin_mcp_servers

        services = self.services

        async def plugin_servers(
            orchestrator: ConfigOrchestrator[AgereConfigSchema],
        ) -> Sequence[PluginMCPServerDefinition]:
            return await resolve_plugin_mcp_servers(
                self.host_handler.user_config_files(),
                config_orchestrator=orchestrator,
                builtin_plugin_roots=self._builtin_plugin_roots,
                workspace_assets=services.workspace_assets,
            )

        def new_plugin_catalog(config: AgereConfigSchema) -> PluginMCPCatalog:
            return self._build_plugin_mcp_catalog(
                config, user_agent=mcp_user_agent(entrypoint())
            )

        return LocalMCPTools(
            LocalMCPDependencies(
                read_config=self.host_handler.user_config_orchestrator,
                plugin_servers=plugin_servers,
                new_plugin_catalog=new_plugin_catalog,
                catalog=self.mcp_catalog,
                authentication=self.mcp_authentication,
                principal_scope=self.principal_scope,
                user_agent=lambda: mcp_user_agent(entrypoint()),
                stdio_pool=services.mcp_stdio_pool,
                discovery=services.mcp_discovery,
                http_pool=services.http_pool,
            )
        )

    async def build_import_writer(self) -> UnifiedSessionImportWriter:
        from agere.app_server._unified_import_writer import UnifiedSessionImportWriter

        session_config = await self._build_session_config(SessionOptions())
        config = session_config.config_orchestrator.config
        return UnifiedSessionImportWriter(config.session_logging)

    async def build_import_local_projects(self) -> LocalProjectStore:
        from agere.app_server._local_projects import LocalProjectStore

        return LocalProjectStore()

    def _read_context_from_session_config(
        self, options: SessionOptions, session_config: _SessionConfig
    ) -> UnifiedReadContext:
        from agere.app_server._unified_harness_backend_adapter import UnifiedReadContext

        config_orchestrator = session_config.config_orchestrator

        def build_agents() -> AgentManager:
            return AgentManager(
                config_orchestrator,
                options.agent,
                harness_files=session_config.harness_files,
                initial_policy=options.approval_policy,
                agent_cache=self.services.workspace_assets,
            )

        return UnifiedReadContext(
            storage_root=self._unified_storage_root(
                config_orchestrator.config.session_logging
            ),
            config_orchestrator=config_orchestrator,
            harness_files=session_config.harness_files,
            build_agents=build_agents,
        )

    async def build_unified_read_context(
        self, options: SessionOptions
    ) -> UnifiedReadContext:
        """Deliberately not ``build_unified_session_context``: a read resolves no
        model, tool, plugin, or MCP server.
        """
        session_config = await self._build_session_config(options)
        return self._read_context_from_session_config(options, session_config)

    async def build_unified_resume_bootstrap(
        self, options: SessionOptions
    ) -> UnifiedReadContext:
        session_config = await self._build_session_config(options)
        return self._read_context_from_session_config(options, session_config)

    async def build_unified_session_context(  # noqa: PLR0913 - composition root options
        self,
        options: SessionOptions,
        *,
        require_api_key: bool = True,
        entrypoint: AgentEntrypoint = "cli",
        runtime_type: RuntimeType | None = None,
        session_id: str | None = None,
        session_spawner: SessionSpawner | None = None,
        session_peers: SessionPeers | None = None,
        reply_route: SessionPeers | None = None,
        agent_worktrees: bool = False,
        agent_projects: bool = False,
        supported_plugin_parts: frozenset[UnsupportedPart] = frozenset(),
        todo_plan: bool = False,
    ) -> UnifiedSessionContext:
        """Build a session context for a local Unified Harness session."""
        del session_id
        session_config = await self._build_session_config(options)
        effective_runtime: RuntimeType = runtime_type or "local"
        # Before the key gate, so a launch that lacks the key opens onboarding at once next time.
        await asyncio.to_thread(
            write_credentials_manifest, session_config.config_orchestrator.config
        )
        if require_api_key:
            # A cold keyring cache must not read as a missing key: wait for the read.
            await after_keyring_reads(
                lambda: _check_active_provider_key(
                    session_config.config_orchestrator, self._credentials
                )
            )
        return await self._build_unified_session_context_once(
            options,
            session_config,
            entrypoint=entrypoint,
            runtime_type=effective_runtime,
            session_spawner=session_spawner,
            session_peers=session_peers,
            reply_route=reply_route,
            agent_worktrees=agent_worktrees,
            agent_projects=agent_projects,
            supported_plugin_parts=supported_plugin_parts,
            todo_plan=todo_plan,
        )

    async def _build_unified_session_context_once(  # noqa: PLR0912, PLR0913, PLR0914, PLR0915 - composition root
        self,
        options: SessionOptions,
        session_config: _SessionConfig,
        *,
        entrypoint: AgentEntrypoint,
        runtime_type: RuntimeType,
        session_spawner: SessionSpawner | None,
        session_peers: SessionPeers | None,
        reply_route: SessionPeers | None,
        agent_worktrees: bool,
        agent_projects: bool,
        supported_plugin_parts: frozenset[UnsupportedPart],
        todo_plan: bool,
    ) -> UnifiedSessionContext:
        capabilities = context_capabilities(runtime_type)
        from agere.app_server._agents_md_hooks import (
            merge_agents_md_hook,
            register_access_roots,
        )
        from agere.app_server._completion_attribution import (
            CompletionAffinityHolder,
            CompletionAttributionHolder,
        )
        from agere.app_server._completion_facts import (
            ModelFactsError,
            SavedCatalogue,
            SessionModelFacts,
            compile_session_model_facts,
        )

        # Import the provider service after loading the bundled Harness package.
        from agere.app_server._context_breakdown import ModelRequestLog
        from agere.app_server._mcp_paths import mcp_descriptor_cache_root
        from agere.app_server._plugins import (
            plugin_agent_names,
            plugin_agent_sources,
            plugin_issues,
            requested_plugin_definitions,
        )
        from agere.app_server._provider_credentials import ProviderCredentialService
        from agere.app_server._session_backend_port import ResolvedMCPCatalog
        from agere.app_server._subagent_permissions import SubagentPermissions
        from agere.app_server._subagent_runs import SubagentSteps
        from agere.app_server._unified_harness_backend_adapter import (
            CompletionBudgetSlot,
            RequestSentQueue,
            UnifiedConfigCandidate,
            UnifiedRuntimeDerivation,
            UnifiedSessionContext,
            UnifiedSessionSettings,
            WorkspaceSlot,
        )
        from agere.app_server._unified_permissions import (
            PermissionConfig,
            ProvidedToolNames,
            UnifiedPermissionResolver,
        )
        from agere.app_server.smart_approve import (
            ClassifierRoute,
            ClassifierRoutes,
            SmartApproveSessions,
            SmartApproveSlot,
            local_tool_policy,
        )
        from agere.core.tools.builtins.ask_user_question import AskUserQuestion
        from agere.questions import UserQuestionRequest, UserQuestionResult
        from agere_local_harness.agere import (
            FILE_SYSTEM,
            CompiledHooks,
            CompletionPricing,
            HelperCrashCount,
            LocalModelRoute,
            LocalRuntimeAdapterConfig,
            SessionWorkspace,
            SharedCompletionBudget,
            compile_foreign_hooks,
            output_room,
            rust_model_facts,
            sandbox_path,
            tool_catalog_for_config,
        )
        from agere_local_harness.protocol import (
            DEFAULT_AGENT_OPERATIONS,
            RustAutomaticCompactionPolicy,
            RustBashSettings,
            RustContextSettings,
            RustDisabledOutputLimitRecovery,
            RustDisabledRuntimeToolFeature,
            RustEnabledAgentTools,
            RustEnabledModelWait,
            RustEnabledRuntimeToolFeature,
            RustFilesystemLargeOutputPolicy,
            RustGitBashCommandEnvironment,
            RustHarnessCapabilitySet,
            RustHarnessConfig,
            RustHarnessSettings,
            RustPowerShellCommandEnvironment,
            RustProgrammaticToolSettings,
            RustPromptSettings,
            RustProvidedToolDefinition,
            RustRetryOutputLimitRecovery,
            RustToolGroupDefinition,
            RustToolSettings,
            RustTurnSettings,
            RustUnixCommandEnvironment,
        )

        # A rebuild for a live session adopts the previous context's slot
        # (``CompletionBudgetSlot.adopt``); derivations after the adopt read the
        # shared budget, so this one only serves a new run.
        completion_budget = CompletionBudgetSlot(
            SharedCompletionBudget(
                max_total_tokens=options.max_session_tokens, max_price=options.max_price
            )
            if options.max_session_tokens is not None or options.max_price is not None
            else None
        )

        def completion_pricing(model: ModelConfig) -> CompletionPricing:
            # Every route carries its model's price, budgeted or not: a rebuild
            # whose options lack ``max_price`` (a relocation, say) may adopt a
            # priced budget. A price of 0, the default, is a free model.
            return CompletionPricing(
                input_per_million=model.input_price,
                output_per_million=model.output_price,
                cached_input_per_million=model.cached_input_price,
            )

        config_orchestrator = session_config.config_orchestrator
        harness_files = session_config.harness_files
        config = config_orchestrator.config
        sandbox = self._sandbox
        # The environment of the client that opens the session, copied into it:
        # its commands, hooks and MCP servers start from it, and its keys are
        # read from it. ``None``: this process's own, as in a private server.
        environment = current_session_environment()
        if self._helper_crashes is None:
            self._helper_crashes = HelperCrashCount()
        helper_crashes = self._helper_crashes
        cwd = self._session_cwd(options)
        if sandbox is None:
            _prefetch_project_context(config, cwd)
        # The harness reads a non-empty root set as the complete one, so the cwd
        # has to stay in it: ``--add-dir`` widens the workspace, never replaces it.
        if sandbox is None:
            workspace = SessionWorkspace(
                cwd=cwd,
                roots=(
                    cwd,
                    *(Path(root).expanduser() for root in options.workspace_roots),
                    *harness_files.access_roots,
                ),
            )
            register_access_roots(
                workspace.cwd, workspace.roots, harness_files.access_roots
            )
        else:
            # Sandbox paths: normalized, never resolved against the host.
            workspace = SessionWorkspace(
                cwd=cwd,
                roots=(
                    cwd,
                    *(sandbox_path(root, cwd=cwd) for root in options.workspace_roots),
                ),
                path_space="sandbox",
            )
        workspace_slot = WorkspaceSlot(workspace)
        # A sandbox has no host checkout to keep clean.
        agent_worktrees = agent_worktrees and sandbox is None
        # Read once: the repository the session starts in does not change,
        # and a derivation runs on every configuration change.
        may_leave_for_a_worktree = agent_worktrees and await asyncio.to_thread(
            _may_leave_for_a_worktree, cwd
        )
        # Built before the plugins, which bind the workspace's own agent types
        # through the same projection as a plugin's and therefore need a manager
        # to read them from. Both the credential service and the agent manager
        # read the orchestrator lazily, so they stay correct across every config
        # mutation and must outlive any single derivation. Off the loop: it
        # reads every agent file and rebuilds the config.
        agents = await asyncio.to_thread(
            AgentManager,
            config_orchestrator,
            options.agent,
            harness_files=harness_files,
            initial_policy=options.approval_policy,
            agent_cache=self.services.workspace_assets,
        )

        def declared_model(
            overrides: Mapping[str, Any],
        ) -> tuple[ModelConfig, SessionModelFacts, ProviderConfig] | None:
            # Resolved as the session resolves its own model, from the profile's
            # layer over the session's config; only the alias lookup differs, as
            # a model the allowlist excludes is refused rather than replaced.
            alias = overrides.get("active_model")
            if alias is None:
                return None
            profile_config = config_orchestrator.copy()
            apply_profile_overrides(profile_config, dict(overrides))
            config = profile_config.config
            if isinstance(alias, str):
                alias = config.resolve_model_name(alias)
            model = config.models.get(alias) if isinstance(alias, str) else None
            if model is None:
                raise ValueError(
                    f"active_model: {alias!r} is not an alias defined in [[models]]"
                )
            if alias not in config.available_models():
                raise ValueError(
                    f"active_model: {alias!r} ({model.name}) is excluded by "
                    "allowed_models"
                )
            # The destination comes from the session's own providers: the session's
            # key for a provider must not follow an endpoint the profile redefined.
            provider_cfg = config_orchestrator.config.get_provider_for_model(model)
            # Compiled as the session compiles its own agent route, so the child
            # gets the same fitted thinking level, output cap and Core facts.
            try:
                facts = compile_session_model_facts(provider_cfg, model, model)
            except ModelFactsError as error:
                raise ValueError(
                    f"active_model: {alias!r} ({model.name}): {error}"
                ) from error
            return model, facts, provider_cfg

        def child_model(overrides: Mapping[str, Any]) -> PublicChildModel | None:
            try:
                declared = declared_model(overrides)
            except ValueError:
                return None
            if declared is None:
                return None
            model, facts, _ = declared
            return PublicChildModel(
                display_name=model.display_name or model.alias,
                thinking=facts.agent_thinking,
            )

        def completion_route(
            overrides: Mapping[str, Any],
        ) -> DeclaredCompletionRoute | None:
            from agere_local_harness.agere.plugins import DeclaredCompletionRoute

            declared = declared_model(overrides)
            if declared is None:
                return None
            model, facts, provider_cfg = declared
            session = config_orchestrator.config
            return DeclaredCompletionRoute(
                model=LocalModelRoute(
                    model=model.name,
                    temperature=model.temperature,
                    thinking=facts.agent_thinking,
                    top_p=model.top_p,
                    max_output_tokens=facts.agent.max_output_tokens,
                    output_room=output_room(
                        facts.agent.context_window, facts.agent.compaction_threshold
                    ),
                    reasoning=facts.agent_reasoning,
                    pricing=completion_pricing(model),
                ),
                provider=_utility_provider_route(
                    provider_cfg,
                    session_provider_name=session.get_provider_for_model(
                        session.get_active_model()
                    ).name,
                    credentials=credentials_for(provider_cfg.name),
                    enabled=True,
                ),
                model_facts=rust_model_facts(facts.agent),
            )

        # A sandbox is a POSIX environment whatever the host runs.
        command_environment_mode: _CommandEnvironmentMode = (
            "unix" if sandbox is not None else host_command_environment_mode()
        )
        # The store is the session's memory of what the user approved
        permissions = PermissionStore()

        def session_tools(
            config_getter: Callable[[], AgereConfigSchema],
        ) -> ToolManager:
            tools = ToolManager(
                config_getter,
                defer_mcp=True,
                cwd=workspace.cwd,
                harness_files=harness_files,
                permission_getter=permissions.get_tool_permission,
            )
            if workspace_slot.moved:
                tools.move_to(workspace_slot.workspace.cwd, workspace_slot.entered)
            return tools

        # The MCP projections write the routes they published into
        # this map; the resolver reads it to find the name they were configured
        # under. Both need the same instance, so the context carries it.
        provided_names = ProvidedToolNames()
        permission_config = PermissionConfig(config_orchestrator)
        permission_resolver = UnifiedPermissionResolver(
            session_tools(lambda: permission_config.config),
            permissions,
            config_orchestrator,
            provided_names,
            path_space=workspace.path_space,
            command_environment=command_environment_mode,
            permission_config=permission_config,
            client_permission_resolver=self._client_tools.resolve_permission,
        )
        session_web_fetch_sources: dict[str, ResolvedWebFetchSource] = {}

        def resolve_live_web_fetch_source(
            cfg: AgereConfigSchema,
            orchestrator_for_selection: ConfigOrchestrator[AgereConfigSchema],
        ) -> ResolvedWebFetchSource:
            del orchestrator_for_selection
            return resolve_web_fetch_source(cfg, None, None)

        def adopted_web_fetch_source(session_id: str | None) -> ResolvedWebFetchSource:
            if session_id is not None and session_id in session_web_fetch_sources:
                return session_web_fetch_sources[session_id]
            return resolve_live_web_fetch_source(
                config_orchestrator.config, config_orchestrator
            )

        # Built before the plugins, which hand each declared subagent profile the
        # resolver its calls go through.
        subagent_permissions = SubagentPermissions(
            permission_resolver,
            config_orchestrator,
            session_tools,
            cwd=lambda: workspace_slot.workspace.cwd,
            web_fetch_source_of=adopted_web_fetch_source,
        )
        # Constructed once per session rather than per derivation: it holds the
        # set of revisions a provider has refused, and a service rebuilt on
        # every derivation would forget them and re-send a rejected key.
        credentials = ProviderCredentialService(
            config_orchestrator, credentials=self._credentials, environment=environment
        )

        # A route's endpoint is fixed at derivation, so its key is pinned to the
        # same provider. Per session, like ``credentials``, so rejection memory
        # survives derivations.
        utility_credentials: dict[str, ProviderCredentialService] = {}

        def credentials_for(provider_name: str) -> ProviderCredentialService:
            if provider_name not in utility_credentials:
                utility_credentials[provider_name] = self._provider_credentials(
                    config_orchestrator, provider_name, environment=environment
                )
            return utility_credentials[provider_name]

        # The utility credential carrier used for utility model calls.
        session_utility_credentials = UtilityCredentials(
            for_provider=credentials_for, run_keys=self._credentials
        )
        # Read once per session, like the host's own git snapshot: the context
        # describes the workspace as the session found it. Declared before
        # ``_build_plugins`` so ``inherited_child_instructions`` closes over them
        # without any side-effecting mutation inside ``derive_config``.
        sandbox_workspace: SandboxWorkspaceContext | None = None
        sandbox_roots: tuple[Path, ...] = ()
        surface = client_surface(entrypoint)

        # A headless run or a session no one watches has no turn to show the plan in.
        plans_offered = todo_plan and not options.headless and options.todo_plan

        def inherited_child_instructions(
            overrides: Mapping[str, Any], plugin_loadable_skills: Collection[str]
        ) -> str | None:
            current = config_orchestrator.config
            active_profile = agents.active_agent
            profile_prompt, _ = _agent_profile_prompt(active_profile)
            custom_base = options.system_prompt or profile_prompt
            # Without a prompt of its own the child would run the parent's,
            # whose Plans section asks for a plan nobody sees: the child has no
            # todo tool, and its turns are not shown.
            if not plans_offered:
                return None
            loadable = _filter_skill_names(
                plugin_loadable_skills,
                enabled=current.enabled_skills,
                disabled=current.disabled_skills,
            )
            loadable = _filter_skill_names(
                loadable,
                enabled=overrides.get("enabled_skills") or (),
                disabled=overrides.get("disabled_skills") or (),
            )
            return _build_unified_system_instructions(
                current,
                harness_files,
                cwd=workspace_slot.workspace.cwd,
                surface=surface,
                base=custom_base,
                loadable_skills=loadable,
                extra=active_profile.instructions,
                sandbox_workspace=sandbox_workspace,
                sandbox_roots=sandbox_roots,
                project_instructions=self._project_instructions,
                background_processes=current.enable_background_processes,
                command_environment=command_environment_mode,
                local_desktop=entrypoint == "desktop" and sandbox is None,
                worktree_rule=may_leave_for_a_worktree
                and not workspace_slot.moved
                and enter_worktree_offered(
                    enabled_tools=current.enabled_tools,
                    disabled_tools=current.disabled_tools,
                ),
                orchestration=session_spawner is not None
                and start_session_offered(
                    enabled_tools=current.enabled_tools,
                    disabled_tools=current.disabled_tools,
                ),
                apply_shell_guidance=False,
                workspace_assets=self.services.workspace_assets,
            )

        if capabilities.plugins:
            plugins, plugin_provider, plugin_mcp = await self._build_plugins(
                session_config,
                workspace.cwd,
                agents=agents,
                subagent_permissions=subagent_permissions,
                completion_route=completion_route,
                inherited_instructions=inherited_child_instructions,
                entrypoint=entrypoint,
                supported_parts=supported_plugin_parts,
            )
        else:
            plugins, plugin_provider, plugin_mcp = self._empty_plugins(
                session_config,
                workspace.cwd,
                agent_tools=(
                    self._agent_tools(
                        session_config,
                        workspace.cwd,
                        subagent_permissions=subagent_permissions,
                        completion_route=completion_route,
                        inherited_instructions=inherited_child_instructions,
                    )
                    if capabilities.subagents
                    else None
                ),
                agents=agents,
            )
        match command_environment_mode:
            case "unix":
                command_environment = RustUnixCommandEnvironment()
            case "git_bash":
                command_environment = RustGitBashCommandEnvironment()
            case "powershell":
                command_environment = RustPowerShellCommandEnvironment()

        # The catalogue answer a reopened session saved; the adapter sets it from
        # the session's pin before the derivation that restores it.
        saved_catalogue = SavedCatalogue()
        # The root and its subagents share the sink: it counts each subagent's
        # agent model calls for ``session/subagents/read``.
        subagent_steps = SubagentSteps()
        # The same reports feed the stats the session publishes: the adapter
        # drains this queue to count the session's own agent model calls.
        request_sent = RequestSentQueue()
        # Shared the same way: the sizes of each session's newest model input,
        # which ``session/context/read`` splits the measured usage by.
        model_requests = ModelRequestLog()
        # Smart Approve's counters outlive every derivation of the session, and
        # every derivation's policy classifies on the route the session adopted.
        smart_approve_sessions = SmartApproveSessions()
        classifier_routes = ClassifierRoutes()

        sandbox_skills = None
        if sandbox is not None:
            from agere.app_server._sandbox_workspace import (
                read_sandbox_workspace_context,
            )

            try:
                sandbox_roots = tuple(
                    dict.fromkeys(root for root in workspace.roots if root != cwd)
                )
                if config.include_project_context:
                    sandbox_workspace = await read_sandbox_workspace_context(
                        sandbox,
                        config.project_context,
                        cwd=cwd,
                        roots=(cwd, *sandbox_roots),
                    )
                # The model reads skills with tools that run in the sandbox: the
                # host's skills are copied there, and the project's are read there.
                assert self._sandbox_skills is not None
                root_skills = await asyncio.to_thread(
                    host_skills,
                    lambda: config_orchestrator.config,
                    harness_files=harness_files,
                )
                sandbox_skills = await self._sandbox_skills.prepare_session(
                    [
                        *root_skills.values(),
                        *plugins.materialized.resolution.skills.values(),
                    ],
                    roots=(cwd, *sandbox_roots),
                )
            finally:
                # The agent server's abort, however the sandbox reads reported
                # it: some, such as the git context, swallow their failures.
                if self._agent_socket is not None:
                    self._agent_socket.check()
        if capabilities.foreign_hooks:
            hook_result = await asyncio.to_thread(
                load_hooks_from_fs, harness_files=session_config.harness_files
            )
            plugin_hooks, plugin_hook_issues = _runnable_plugin_hooks(plugins)
        else:
            hook_result = None
            plugin_hooks = []
            plugin_hook_issues = []
        principal_scope = self.principal_scope()
        if capabilities.mcp:
            mcp_catalog = await self.mcp_catalog.resolve_catalog(
                config_orchestrator, principal_scope=principal_scope
            )
            if config_orchestrator.config.enable_mcp:
                mcp_catalog = merge_plugin_mcp_into_catalog(
                    mcp_catalog,
                    plugin_mcp,
                    authentication=self.mcp_authentication,
                    principal_scope=principal_scope,
                )
                try:
                    server_names = [server.name for server in mcp_catalog.servers]
                    self._client_tools.check_mcp_server_names(server_names)
                except ClientToolDeclarationError as e:
                    from agere.app_server._agent_socket import session_open_error

                    raise session_open_error(RunOutcome.USAGE_ERROR, str(e)) from e
        else:
            mcp_catalog = ResolvedMCPCatalog(revision="", servers=())

        def own_tool_groups(
            config: AgereConfigSchema,
            available_tools: set[str],
            caps: RuntimeContextCapabilities,
            *,
            session_spawn: tuple[SpawnModel, ...] | None,
            web_fetch: bool,
        ) -> list[RustToolGroupDefinition]:
            if not caps.declared_tool_groups:
                return []
            return agere_tool_groups(
                available_tools,
                enabled_tools=config.enabled_tools,
                disabled_tools=config.disabled_tools,
                session_spawn=session_spawn,
                session_peers=session_peers is not None,
                enter_worktree=agent_worktrees,
                # A headless run ends with its turn, so
                # nothing is left to compact afterwards.
                compact_context=caps.agent_compaction and not options.headless,
                # A sandbox cannot reach the user's project folders.
                projects=agent_projects and sandbox is None,
                pull_request_tools=pull_request_tools_offered(
                    config,
                    entrypoint=entrypoint,
                    sandboxed=sandbox is not None,
                    headless=options.headless,
                ),
                pull_request_list_tools=pull_request_list_tools_offered(
                    config,
                    entrypoint=entrypoint,
                    sandboxed=sandbox is not None,
                    headless=options.headless,
                ),
                cron=caps.scheduled_prompts,
                web_fetch=web_fetch,
                session_peer_rename=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_rename
                ),
                session_peer_restore=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_restore
                ),
                # Goals start work without the user, like loops,
                # so a headless run has none.
                goals=not options.headless,
                session_peer_mark_seen=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_mark_seen
                ),
                session_peer_pin=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_pin
                ),
                web_search=False,
            )

        def derive_config(  # noqa: PLR0914 - one cohesive config derivation
            config: AgereConfigSchema,
            settings: UnifiedSessionSettings,
            candidate: UnifiedConfigCandidate | None = None,
        ) -> UnifiedRuntimeDerivation:
            # A candidate not installed yet derives from itself throughout.
            orchestrator = (
                config_orchestrator if candidate is None else candidate.orchestrator
            )
            agent_view = agents if candidate is None else candidate.agents
            active_profile = agent_view.active_agent
            active_model = config.get_active_model()
            provider = config.get_provider_for_model(active_model)
            compaction_model = config.get_compaction_model()
            classifier_model_config, classifier_provider_cfg = select_utility_model(
                config,
                feature=UtilityFeature.SMART_APPROVE,
                credentials=session_utility_credentials,
            )
            model_facts = compile_session_model_facts(
                provider,
                active_model,
                compaction_model,
                saved=saved_catalogue.snapshot,
                agent_max_tokens=config.agent_max_output_tokens or None,
            )
            derived_tools = ToolManager(
                lambda: config,
                defer_mcp=True,
                cwd=workspace_slot.workspace.cwd,
                harness_files=harness_files,
            )
            available_tools = set(derived_tools.available_tools)
            command_tool_name = _command_tool_name(command_environment_mode)
            bash_timeout = _bash_timeout(
                command_tool_name, config.tools.get(command_tool_name)
            )
            bypass_approval = _effective_bypass_tool_permissions(
                config, options.auto_approve
            )
            if bypass_approval:
                # A bypass skips every prompt, never a refusal: the tools the
                # agent sets to `never` are off, as under the auto-approve policy.
                available_tools -= agent_refused_tools(active_profile)
            # Recomputed on every derivation (including a policy switch) so entering
            # or leaving smart-approve mid-session re-derives the gate live.
            smart_approve = (
                agent_view.active_policy.name == ApprovalPolicyName.SMART_APPROVE
            )
            gate = (
                ToolGate.BYPASS
                if bypass_approval
                else ToolGate.CLASSIFIER
                if smart_approve
                else ToolGate.PROMPT
            )
            max_iterations = settings.max_turns or options.max_turns or 1_000
            session_plugins = plugins if settings.plugins is None else settings.plugins
            # The path the session opened on, not the live switch: a context a
            # move rebuilds must place client plugin tools where it did.
            session_api = (
                config.experimental_local_runtime_session_api
                if settings.session_api is None
                else settings.session_api
            )
            plugin_provider.pin_client_tools_in_core(not session_api)
            if capabilities.skills:
                skill_issues, skills = discover_session_skills(
                    lambda: orchestrator.config,
                    harness_files=harness_files,
                    plugin_skills=session_plugins.materialized.resolution.skills,
                    plugin_contexts=plugin_provider.core_plugins(session_plugins),
                    skill_tool_available="skill" in available_tools,
                    sandbox=sandbox_skills,
                    workspace_assets=self.services.workspace_assets,
                )
            else:
                skill_issues = []
                skills = SkillProjection(
                    definitions=(),
                    payloads={},
                    model_payloads={},
                    plugin_contexts=(),
                    catalogue=(),
                )
            self.services.skill_shadows.warn(skills.shadowed)
            # Logged here, not at validation: startup validates the config
            # before the cached layers add the models they provide.
            self.services.missing_models.warn(config.missing_model_warnings)
            # Advertised here, bound by the plugin projection. Both sides measure
            # the same files against the same catalogue, so the names the model
            # reads are the names the Host can spawn.
            profile_prompt, prompt_issue = _agent_profile_prompt(active_profile)
            loadable_skill_names = tuple(skills.model_payloads.keys())
            worktree_rule = (
                may_leave_for_a_worktree
                and not workspace_slot.moved
                and enter_worktree_offered(
                    enabled_tools=config.enabled_tools,
                    disabled_tools=config.disabled_tools,
                )
            )
            orchestration = session_spawner is not None and start_session_offered(
                enabled_tools=config.enabled_tools, disabled_tools=config.disabled_tools
            )

            plugin_agents = session_plugins.materialized.resolution.agents
            if capabilities.subagents:
                workspace_types = workspace_agent_types(agent_view)
                # Only definitions and issues are read here; profiles (including
                # inherited per-model instructions) are bound by ``plugin_provider``.
                agent_types = resolve_agent_types(
                    workspace_types,
                    AgentToolCatalogue(
                        available=frozenset(available_tools),
                        permission_of=lambda name: (
                            derived_tools.get_tool_config(name).permission
                        ),
                        completion_route=completion_route,
                    ),
                    reserved=plugin_agent_names(plugin_agents),
                )
            else:
                workspace_types = ()
                agent_types = ResolvedAgentTypes(
                    definitions=(), profiles=(), issues=(), permission_resolvers={}
                )

            session_spawn = (
                spawn_models(config) if session_spawner is not None else None
            )
            web_fetch_source = resolve_live_web_fetch_source(config, orchestrator)
            derived_permissions = permission_resolver.with_web_fetch_source(
                web_fetch_source
            )
            own_groups = own_tool_groups(
                config,
                available_tools,
                capabilities,
                session_spawn=session_spawn,
                web_fetch=web_fetch_source == "local",
            )
            smart_approve_slot = SmartApproveSlot(
                lambda: ClassifierRoute(
                    model=classifier_model_config,
                    provider=classifier_provider_cfg,
                    credentials=(
                        credentials
                        if classifier_provider_cfg.name == provider.name
                        else credentials_for(classifier_provider_cfg.name)
                    ),
                    session_model=active_model,
                    max_tokens=settings.max_tokens,
                    session_reasoning=model_facts.agent_reasoning,
                    pricing=completion_pricing(classifier_model_config),
                    transport=CompletionTransport.from_config(
                        config, http_transport_pool=self.services.http_pool.local
                    ),
                )
            )
            completion_attribution = CompletionAttributionHolder()
            completion_affinity = CompletionAffinityHolder()
            smart_approve_in_app_server = (
                config.smart_approve_in_app_server
                if settings.smart_approve_in_app_server is None
                else settings.smart_approve_in_app_server
            )
            tool_policy = (
                local_tool_policy(
                    routes=classifier_routes,
                    sessions=smart_approve_sessions,
                    slot=smart_approve_slot,
                    metadata=lambda: completion_attribution.metadata("classify", 0),
                    affinity_id=completion_affinity.affinity_id,
                    request_sent=lambda _payload: None,
                    budget=lambda: completion_budget.budget,
                )
                if smart_approve and smart_approve_in_app_server
                else None
            )
            app_server_tool_groups: tuple[RustToolGroupDefinition, ...] = (
                (
                    *(
                        (
                            RustToolGroupDefinition(
                                name="ui",
                                description="Interactive user interface tools",
                                tools=[
                                    RustProvidedToolDefinition(
                                        name="ask_user_question",
                                        description=AskUserQuestion.get_full_description(),
                                        input_schema=UserQuestionRequest.model_json_schema(),
                                        output_schema=UserQuestionResult.model_json_schema(),
                                        exposure="direct",
                                    )
                                ],
                            ),
                        )
                        if "ask_user_question" in available_tools
                        else ()
                    ),
                    *own_groups,
                    # The client chose these; the tool filters are for
                    # Agere's own.
                    *self._template_client_tool_groups,
                )
                if capabilities.declared_tool_groups
                else ()
            )
            command_rows, command_issues = command_catalog(session_plugins, skills)
            return UnifiedRuntimeDerivation(
                app_server_tool_groups=app_server_tool_groups,
                runtime=build_unified_runtime_snapshot(
                    orchestrator,
                    agent_view,
                    issues=[
                        *plugin_issues(session_plugins),
                        *command_issues,
                        *skill_issues,
                        *(
                            rejection.issue()
                            for rejection in workspace_agent_rejections(agent_view)
                        ),
                        *agent_file_issues(agent_view),
                        *agent_types.issues,
                        *([prompt_issue] if prompt_issue is not None else []),
                        *(
                            _hook_config_issues(hook_result)
                            if hook_result is not None
                            else ()
                        ),
                        *_managed_config_issues(orchestrator),
                        *plugin_hook_issues,
                        # A trusted home is both a project root and the user
                        # root: report each tool file once.
                        *ignored_tool_settings(
                            dict.fromkeys(
                                tool_dir.resolve()
                                for tool_dir in (
                                    *harness_files.project_tools_dirs,
                                    *harness_files.user_tools_dirs,
                                )
                            )
                        ),
                        *(
                            self._process_settings.issues(config)
                            if self._process_settings is not None
                            else []
                        ),
                    ],
                    skills=skills.catalogue,
                    plugin_commands=command_rows,
                    tools=available_tools,
                    hooks_count=(
                        (len(hook_result.hooks) if hook_result is not None else 0)
                        + len(plugin_hooks)
                    ),
                    auto_approve=options.auto_approve,
                    compaction_threshold=model_facts.agent.compaction_threshold,
                ),
                skill_payloads=skills.payloads,
                skill_load_failures=len(skill_issues),
                profile_warnings=model_facts.warnings,
                completion_catalogue=model_facts.catalogue,
                completion_attribution=completion_attribution,
                completion_affinity=completion_affinity,
                smart_approve=smart_approve_slot,
                smart_approve_in_app_server=smart_approve_in_app_server,
                # Plugin types last: a plugin keeps a name a workspace agent also claims.
                child_models=(
                    _child_models(
                        (*workspace_types, *plugin_agent_sources(plugin_agents)),
                        child_model,
                    )
                    if capabilities.subagents
                    else {}
                ),
                core_config=RustHarnessConfig(
                    task_id="runtime-template",
                    system_instructions=_build_unified_system_instructions(
                        config,
                        harness_files,
                        cwd=workspace_slot.workspace.cwd,
                        surface=surface,
                        base=options.system_prompt or profile_prompt,
                        loadable_skills=loadable_skill_names,
                        extra=active_profile.instructions,
                        sandbox_workspace=sandbox_workspace,
                        sandbox_roots=sandbox_roots,
                        project_instructions=self._project_instructions,
                        background_processes=config.enable_background_processes,
                        command_environment=command_environment_mode,
                        local_desktop=entrypoint == "desktop" and sandbox is None,
                        todo_plan=plans_offered and TODO_TOOL_NAME in available_tools,
                        worktree_rule=worktree_rule,
                        orchestration=orchestration,
                        workspace_assets=self.services.workspace_assets,
                    ),
                    settings=RustHarnessSettings(
                        prompts=RustPromptSettings(guidance="stock"),
                        turn=RustTurnSettings(
                            max_iterations=max_iterations,
                            # A cut-off answer is discarded and asked for again
                            # with feedback, at most this many times a turn.
                            output_limit_recovery=(
                                RustRetryOutputLimitRecovery(
                                    max_retries=config.output_limit_retries
                                )
                                if config.output_limit_retries > 0
                                else RustDisabledOutputLimitRecovery()
                            ),
                        ),
                        context=RustContextSettings(
                            compaction=RustAutomaticCompactionPolicy(),
                            model_facts=rust_model_facts(model_facts.agent),
                            compaction_model_input_modalities=(
                                _compaction_model_input_modalities(
                                    model_facts.agent, model_facts.compaction
                                )
                            ),
                        ),
                        tools=RustToolSettings(
                            # The local Runtime answers `self.wait` from committed
                            # Session input (steering, child results, process
                            # completions). Core offers the direct `wait` tool only
                            # when subagents or background processes are enabled.
                            model_wait=RustEnabledModelWait(),
                            programmatic=RustProgrammaticToolSettings(
                                max_effects=128,
                                max_operations=1024,
                                max_elapsed_ms=60_000,
                                max_sleep_ms=30_000,
                            ),
                            subagents=(
                                RustEnabledAgentTools(
                                    conversation_forking=False,
                                    # Core tells the model to call it even with no type to list.
                                    operations=[
                                        operation
                                        for operation in DEFAULT_AGENT_OPERATIONS
                                        if operation != "list_configs"
                                        or agent_types.definitions
                                        or resolve_agent_types(
                                            plugin_agent_sources(plugin_agents)
                                        ).definitions
                                    ],
                                )
                                if config.enable_subagents
                                else RustDisabledRuntimeToolFeature()
                            ),
                            background_processes=(
                                RustEnabledRuntimeToolFeature()
                                if config.enable_background_processes
                                else RustDisabledRuntimeToolFeature()
                            ),
                            file_system=FILE_SYSTEM,
                            command_environment=command_environment,
                            large_output=RustFilesystemLargeOutputPolicy(
                                max_output_tokens=_LARGE_OUTPUT_MAX_TOKENS,
                                model_visible_output_tokens=_LARGE_OUTPUT_VISIBLE_TOKENS,
                            ),
                            bash_timeout=bash_timeout,
                            bash=RustBashSettings(
                                descriptions=(
                                    RustEnabledRuntimeToolFeature()
                                    if config.experimental_enable_bash_descriptions
                                    else RustDisabledRuntimeToolFeature()
                                )
                            ),
                        ),
                    ),
                    capabilities=RustHarnessCapabilitySet(
                        tool_groups=[] if session_api else list(app_server_tool_groups),
                        skills=list(skills.definitions),
                        agent_types=list(agent_types.definitions),
                    ),
                    # No plugins: once a provider is configured its `bind` is
                    # the only source, and a template's would silently win over
                    # none.
                ),
                adapter_config=LocalRuntimeAdapterConfig(
                    provider=provider.name,
                    backend=str(provider.backend),
                    api_style=provider.api_style,
                    base_url=provider.api_base,
                    # A port, not a snapshot: a Vertex token expires inside a
                    # normal session's lifetime, and a re-exported key or a
                    # ``/config`` provider switch has no derivation to ride in
                    # on. Resolution happens at the model call instead.
                    credentials=credentials,
                    active_model=LocalModelRoute(
                        model=active_model.name,
                        temperature=active_model.temperature,
                        thinking=model_facts.agent_thinking,
                        top_p=active_model.top_p,
                        max_output_tokens=model_facts.agent.max_output_tokens,
                        output_room=output_room(
                            model_facts.agent.context_window,
                            model_facts.agent.compaction_threshold,
                        ),
                        reasoning=model_facts.agent_reasoning,
                        pricing=completion_pricing(active_model),
                    ),
                    active_model_alias=active_model.alias,
                    active_agent=active_profile.name,
                    compaction_model=LocalModelRoute(
                        model=compaction_model.name,
                        temperature=compaction_model.temperature,
                        thinking=model_facts.compaction_thinking,
                        top_p=compaction_model.top_p,
                        max_output_tokens=model_facts.compaction.max_output_tokens,
                        # Compaction input is the agent's context, which reaches
                        # the agent's threshold.
                        output_room=output_room(
                            model_facts.compaction.context_window,
                            model_facts.agent.compaction_threshold,
                        ),
                        reasoning=model_facts.compaction_reasoning,
                        pricing=completion_pricing(compaction_model),
                    ),
                    # Its own route: the classifier may run on another provider.
                    # Set only under smart approve, when the gate runs.
                    classifier_provider=_utility_provider_route(
                        classifier_provider_cfg,
                        session_provider_name=provider.name,
                        credentials=credentials_for(classifier_provider_cfg.name),
                        enabled=smart_approve,
                    ),
                    # Set in every mode: a mid-turn switch into smart approve keeps
                    # the turn's model, which matches the turn's provider.
                    classifier_model=classifier_model_config.name,
                    classifier_pricing=completion_pricing(classifier_model_config),
                    completion_budget=completion_budget.budget,
                    max_tokens=settings.max_tokens,
                    # 0 is how a TOML file turns a limit off.
                    agent_max_tokens=config.agent_max_output_tokens or None,
                    compaction_max_tokens=config.compaction_max_output_tokens or None,
                    compaction_reasoning_limit_tokens=(
                        config.compaction_reasoning_limit_tokens or None
                    ),
                    subagent_max_children=config.max_subagents,
                    subagent_max_concurrent_turns=config.max_concurrent_subagents,
                    session_api=session_api,
                    http_transport_pool=self.services.http_pool.local,
                    thinking=model_facts.agent_thinking,
                    reasoning_field_name=provider.reasoning_field_name,
                    emits_finish_reason=provider.emits_finish_reason,
                    tool_result_images=provider.sends_tool_result_images,
                    extra_headers=with_user_agent(
                        provider.resolved_headers(credential_variables(credentials)),
                        provider.backend,
                    ),
                    project_id=provider.project_id,
                    region=provider.region,
                    timeout_s=config.api_timeout,
                    # 0 sets no separate idle limit: silence after the first
                    # output then gets the api_timeout wait too.
                    stream_idle_timeout_s=config.api_stream_idle_timeout or None,
                    # A budget of 0 turns retries off, the stall retry included.
                    retry_max_elapsed_time_s=config.api_retry_max_elapsed_time,
                    enable_system_trust_store=config.enable_system_trust_store,
                    client_certificate=harness_client_certificate(
                        config.tls_client_certificate()
                    ),
                    workspace=workspace_slot.workspace,
                    # The library environment goes on top: a plugin that declares a
                    # Python or Node library is only usable if the search paths
                    # materialization computed reach the process that runs a
                    # command. Materialization already folded the inherited
                    # PYTHONPATH and NODE_PATH into those values, so overriding is
                    # prepending, not discarding.
                    # In a sandbox, commands run with the sandbox's own
                    # environment: these search paths name host directories.
                    env=(
                        {
                            **session_plugins.materialized.process_environment,
                            **AGERE_SESSION_ENV,
                        }
                        if sandbox is None
                        else {}
                    ),
                    # Read at each command and hook, not once per session: a
                    # sign-out reaches the next command of a running session.
                    # A client's own environment replaces this process's.
                    base_env=base_environ_for(environment),
                    command_environment=command_environment_mode,
                    shell=getattr(
                        derived_tools.get_tool_config(command_tool_name), "shell", None
                    ),
                    process_authority=(
                        "host_shell" if workspace.path_space == "host" else "sandbox"
                    ),
                    bypass_approval=bypass_approval,
                    tool_modes=_rust_tool_modes(
                        available_tools,
                        lambda name: derived_tools.get_tool_config(name).permission,
                        lambda name: derived_tools.get_tool_config(name).allowlist,
                        gate=gate,
                    ),
                    provided_tool_mode=_rust_provided_tool_mode(gate),
                    # The tools the app server declares on the Session API path
                    # (its own and the client's): the permission resolver
                    # decides each, then the user if it asks. Not the gate's
                    # mode: the direct path registers Agere's tools at fixed
                    # modes, so the classifier never gates them there either,
                    # and a bypass turns this `ask` into `allow` on both paths.
                    declared_tool_mode="ask",
                    permission_resolver=derived_permissions.resolve,
                    tool_policy=tool_policy,
                    skills=skills.model_payloads,
                    request_sent_sink=subagent_steps.counting(request_sent.record),
                    model_request_sink=model_requests.record,
                    sandbox=sandbox,
                    helper_crashes=helper_crashes,
                ),
            )

        def derive(settings: UnifiedSessionSettings) -> UnifiedRuntimeDerivation:
            return derive_config(config_orchestrator.config, settings)

        async def preflight(
            config: AgereConfigSchema,
            settings: UnifiedSessionSettings,
            candidate: UnifiedConfigCandidate | None = None,
        ) -> UnifiedRuntimeDerivation:
            derivation = await asyncio.to_thread(
                derive_config, config, settings, candidate
            )

            if capabilities.core_preflight:
                await asyncio.to_thread(check_core_config, derivation)
            return derivation

        if capabilities.foreign_hooks and hook_result is not None:
            template = await asyncio.to_thread(
                derive_config, config_orchestrator.config, UnifiedSessionSettings()
            )
            core_config_json = template.core_config.model_dump_json(exclude_none=True)
            hooks = await asyncio.to_thread(
                compile_foreign_hooks,
                _foreign_hook_definitions(
                    hook_result,
                    harness_files=harness_files,
                    cwd=cwd,
                    plugin_hooks=plugin_hooks,
                    session_plugins=plugin_provider.first_bound,
                ),
                tool_catalog=lambda: tool_catalog_for_config(core_config_json),
            )
            hooks = merge_agents_md_hook(hooks)
            scoped_post_agent_hooks, main_post_agent_hooks = _post_agent_hook_counts(
                hook_result, plugin_hooks
            )
            session_hooks = _session_hooks(
                hook_result, harness_files=harness_files, plugin_hooks=plugin_hooks
            )
            hooks = _with_session_start_context(hooks, session_hooks)
            hook_type_counts = _hook_type_counts(hook_result, plugin_hooks)
        else:
            hooks = CompiledHooks()
            scoped_post_agent_hooks = 0
            main_post_agent_hooks = 0
            session_hooks = SessionHooks()
            hook_type_counts = {}
        storage_root = self._unified_storage_root(config.session_logging)
        plugin_store = None
        if capabilities.plugins and config.session_logging.enabled:
            plugin_store = self.services.plugin_stores.peek(Path(storage_root))
            if plugin_store is None:
                plugin_store = await asyncio.to_thread(
                    self.services.plugin_stores.get, Path(storage_root)
                )
        return UnifiedSessionContext(
            storage_root=storage_root,
            session_logging_enabled=config.session_logging.enabled,
            session_web_fetch_sources=session_web_fetch_sources,
            plugins=plugins,
            plugin_provider=plugin_provider,
            plugin_mcp=plugin_mcp,
            plugin_store=plugin_store,
            requested_plugins=(
                tuple(requested_plugin_definitions(plugins))
                if capabilities.plugins
                else ()
            ),
            config_orchestrator=config_orchestrator,
            harness_files=harness_files,
            agents=agents,
            keep_awake=self.services.keep_awake,
            skill_watch=self.services.skill_watch,
            config_changes=self.services.config_changes,
            startup_timing=self.services.startup_timing,
            completion_budget=completion_budget,
            workspace=workspace_slot,
            derive=derive,
            permissions=permission_resolver,
            sandbox_skills=sandbox_skills,
            provided_names=provided_names,
            client_tools=self._client_tools,
            session_spawner=session_spawner,
            session_peers=session_peers,
            reply_route=reply_route,
            hooks=hooks,
            post_agent_scoped_hooks_count=scoped_post_agent_hooks,
            post_agent_main_hooks_count=main_post_agent_hooks,
            hook_type_counts=hook_type_counts,
            session_hooks=session_hooks,
            session_start_contexts=self.session_start_contexts,
            mcp_catalog=mcp_catalog,
            mcp_authorization_provider=self.mcp_authentication,
            mcp_authentication=self.mcp_authentication,
            mcp_principal_scope=principal_scope,
            mcp_catalog_service=self.mcp_catalog if capabilities.mcp else None,
            mcp_cache_root=str(mcp_descriptor_cache_root(config)),
            mcp_discovery_flights=self.services.mcp_discovery.flights(),
            mcp_stdio_pool=self.services.mcp_stdio_pool.pool,
            mcp_enable_system_trust_store=config.enable_system_trust_store,
            mcp_user_agent=mcp_user_agent(entrypoint),
            mcp_client_certificate=harness_client_certificate(
                config.tls_client_certificate()
            ),
            http_transport_pool=self.services.http_pool.local,
            provider_credentials=credentials_for,
            utility_credentials=self.utility_credentials,
            session_utility_credentials=session_utility_credentials,
            preflight=preflight,
            request_sent=request_sent,
            subagent_steps=subagent_steps,
            model_requests=model_requests,
            saved_catalogue=saved_catalogue,
            smart_approve_sessions=smart_approve_sessions,
            classifier_routes=classifier_routes,
            runtime_type=runtime_type,
            environment=None if sandbox is not None else environment,
        )

    def _session_cwd(self, options: SessionOptions) -> Path:
        if self._sandbox is not None:
            from agere_local_harness.agere import sandbox_path

            workspace = self._sandbox.workspace
            return sandbox_path(options.cwd or workspace, cwd=workspace)
        return Path(options.cwd or fallback_cwd()).expanduser().resolve()

    async def _build_session_config(
        self, options: SessionOptions, *, check_process_settings: bool = True
    ) -> _SessionConfig:
        if self._agent_socket is not None:
            self._agent_socket.check()
        cwd = self._session_cwd(options)
        overrides = _session_config_overrides(options)
        if self._sandbox is None:
            workspace_roots = [
                Path(root).expanduser().resolve() for root in options.workspace_roots
            ]
            harness_files = session_harness_files(
                self.harness_files,
                cwd,
                workspace_roots,
                (Path(root) for root in options.access_roots),
            )
            if options.trust_workspace:
                harness_files.trust_store.trust_for_session(cwd)
        else:
            harness_files = self.harness_files.for_session(cwd)
        config_inputs = await asyncio.to_thread(session_config_inputs, harness_files)

        async def build() -> BuiltSessionConfig:
            return BuiltSessionConfig(
                await build_default_orchestrator(overrides, harness_files=harness_files)
            )

        config_key = SessionConfigKey.of(cwd, overrides, harness_files=harness_files)
        try:
            built = await self.services.session_configs.get(
                config_key, harness_files, build
            )
        except ValidationError as exc:
            raise InvalidConfigError.from_validation_error(exc) from exc
        config_orchestrator = built.config_orchestrator
        configure_ssl_context(
            enable_system_trust_store=config_orchestrator.config.enable_system_trust_store,
            client_certificate=config_orchestrator.config.tls_client_certificate(),
        )
        if check_process_settings and self._process_settings is not None:
            self._process_settings.check(config_orchestrator.config)
        start_restrict_session_log_permissions(
            config_orchestrator.config.session_logging
        )
        return _SessionConfig(
            config_orchestrator=config_orchestrator,
            harness_files=harness_files,
            config_inputs=config_inputs,
        )

    def _empty_plugins(
        self,
        session_config: _SessionConfig,
        cwd: Path,
        *,
        agent_tools: AgentToolsFactory | None = None,
        agents: AgentManager | None = None,
    ) -> tuple[SessionPlugins, UnifiedPluginProvider, PluginMCPCatalog]:
        """No plugins; with ``agent_tools``, the provider still resolves the
        agents of the user's and the project's agents folders, as
        ``_build_plugins``' provider does.
        """
        from agere.app_server._plugin_mcp import PluginMCPCatalog
        from agere.app_server._plugins import SessionPlugins, UnifiedPluginProvider
        from agere.core.plugins._materialize import MaterializedPluginSet
        from agere.core.plugins._native import ResolvedPluginSet
        from agere.core.plugins._snapshot import ResolvedPluginSnapshot
        from agere.core.tools.mcp.registry import MCPRegistry

        config = session_config.config_orchestrator.config
        workdir = session_config.harness_files.cwd or cwd
        resolution = ResolvedPluginSet(
            plugins=(),
            skills={},
            mcp_servers=(),
            runtime_hooks=(),
            knowledge=(),
            agents=(),
            libraries=(),
            connectors=(),
            issues=(),
        )
        plugins = SessionPlugins(
            materialized=MaterializedPluginSet.empty(resolution),
            snapshot=ResolvedPluginSnapshot(),
            workdir=workdir,
        )
        plugin_mcp = PluginMCPCatalog(MCPRegistry(), self.mcp_authentication)
        provider = UnifiedPluginProvider(
            storage_root=Path(config.session_logging.save_dir),
            workdir=workdir,
            installed_roots={},
            agent_tools=agent_tools,
            agent_types=(
                (lambda: workspace_agent_types(agents))
                if agent_tools is not None and agents is not None
                else None
            ),
            agent_rejections=(
                (lambda: workspace_agent_rejections(agents))
                if agent_tools is not None and agents is not None
                else None
            ),
        )
        return plugins, provider, plugin_mcp

    def _agent_tools(
        self,
        session_config: _SessionConfig,
        cwd: Path,
        *,
        subagent_permissions: SubagentPermissions,
        completion_route: Callable[[Mapping[str, Any]], DeclaredCompletionRoute | None],
        inherited_instructions: Callable[
            [Mapping[str, Any], Collection[str]], str | None
        ],
    ) -> AgentToolsFactory:
        """The catalogue each declared agent's profile is measured against."""

        def agent_tools(session_id: str | None = None) -> AgentToolCatalogue:
            # Re-derived per bind rather than captured: a ``config/write`` re-binds,
            # and a ceiling measured against the catalogue the session started with
            # would keep denying a child a tool the user has since enabled.
            current = session_config.config_orchestrator.config
            tools = ToolManager(
                lambda: current,
                defer_mcp=True,
                cwd=cwd,
                harness_files=session_config.harness_files,
            )
            available = frozenset(tools.available_tools)
            return AgentToolCatalogue(
                available=available,
                permission_of=lambda name: tools.get_tool_config(name).permission,
                permission_resolver=lambda overrides: subagent_permissions.resolver_for(
                    overrides, session_id=session_id
                ),
                completion_route=completion_route,
                inherited_instructions=inherited_instructions,
            )

        return agent_tools

    async def _build_plugins(
        self,
        session_config: _SessionConfig,
        cwd: Path,
        *,
        agents: AgentManager,
        subagent_permissions: SubagentPermissions,
        completion_route: Callable[[Mapping[str, Any]], DeclaredCompletionRoute | None],
        inherited_instructions: Callable[
            [Mapping[str, Any], Collection[str]], str | None
        ],
        entrypoint: AgentEntrypoint,
        supported_parts: frozenset[UnsupportedPart] = frozenset(),
    ) -> tuple[SessionPlugins, UnifiedPluginProvider, PluginMCPCatalog]:
        """The Host's own resolve, and the provider the Runtime binds through.

        One call, because both need the same MCP catalog and connector registry
        and building them twice would open two MCP client pools for one session.
        """
        from agere.app_server._plugins import (
            UnifiedPluginProvider,
            installed_plugin_scopes,
            plugin_scan_inputs,
            requested_plugin_definitions,
            resolve_session_plugins,
        )

        config = session_config.config_orchestrator.config
        scanned_config_inputs = await asyncio.to_thread(
            plugin_scan_inputs,
            session_config.harness_files,
            config_inputs=session_config.config_inputs,
        )
        plugin_mcp = self._build_plugin_mcp_catalog(
            config, user_agent=mcp_user_agent(entrypoint)
        )
        plugins = await resolve_session_plugins(
            session_config.harness_files,
            config_orchestrator=session_config.config_orchestrator,
            plugin_mcp=plugin_mcp,
            builtin_plugin_roots=self._builtin_plugin_roots,
            workspace_assets=self.services.workspace_assets,
        )

        agent_tools = self._agent_tools(
            session_config,
            cwd,
            subagent_permissions=subagent_permissions,
            completion_route=completion_route,
            inherited_instructions=inherited_instructions,
        )
        provider = UnifiedPluginProvider(
            storage_root=Path(config.session_logging.save_dir),
            workdir=session_config.harness_files.cwd or cwd,
            installed_roots={
                plugin.name: plugin.root
                for plugin in plugins.materialized.resolution.plugins
            },
            installed_scopes=installed_plugin_scopes(plugins),
            config_orchestrator=session_config.config_orchestrator,
            plugin_mcp=plugin_mcp,
            # Kept so ``plugin/reload`` repeats this resolve. A rescan that
            # walked elsewhere would report the session's plugins uninstalled.
            harness_files=session_config.harness_files,
            agent_tools=agent_tools,
            builtin_plugin_roots=self._builtin_plugin_roots,
            # Read per bind for the same reason as the catalogue above: an
            # agent file edited mid-session reaches the next bind.
            agent_types=lambda: workspace_agent_types(agents),
            agent_rejections=lambda: workspace_agent_rejections(agents),
            sandbox_skills=self._sandbox_skills,
            client_tool_groups=self._client_tool_groups,
            # The Session API path declares them in ``AgentConfig.tools``: a
            # plugin group of the same name would clash with the declaration.
            # Each derivation pins it to the session's path.
            client_tools_in_core=not config.experimental_local_runtime_session_api,
            supported_parts=supported_parts,
            installed_definitions=requested_plugin_definitions(plugins),
            scanned_config_inputs=scanned_config_inputs,
            workspace_assets=self.services.workspace_assets,
        )
        # The process-wide runner checks the caller's session against these.
        provider.observe_bind_commits(self._remember_bound_plugins)
        provider.observe_releases(self._forget_bound_plugins)
        return (plugins, provider, plugin_mcp)

    def _build_plugin_mcp_catalog(
        self, config: AgereConfigSchema, *, user_agent: str
    ) -> PluginMCPCatalog:
        # Its own registry and descriptor cache: plugin sources are discovered
        # under private aliases and must not collide with the config-owned
        # catalogue. The auth service behind both is the same.
        from agere.app_server._mcp_paths import plugin_mcp_descriptor_cache_root
        from agere.app_server._plugin_mcp import PluginMCPCatalog
        from agere.core.tools.mcp.registry import MCPRegistry

        cache_root = plugin_mcp_descriptor_cache_root(config)
        return PluginMCPCatalog(
            MCPRegistry(descriptor_cache_root=cache_root, user_agent=user_agent),
            self.mcp_authentication,
            descriptor_cache_root=cache_root,
            principal_scope=self.principal_scope,
        )


async def create_harness_server(  # noqa: PLR0913 - one hook per own-channel use
    transport: JsonRpcTransport,
    *,
    transport_kind: TransportKind,
    process: HarnessProcess,
    open_sessions: OpenSessions | None = None,
    left_turns: LeftTurns | None = None,
    scheduled_loops: ScheduledLoopRegistry | None = None,
    open_left_turn_channel: OpenLeftTurnChannel | None = None,
    open_loop_channel: OpenLoopChannel | None = None,
    list_on_own_channel: ListOnOwnChannel | None = None,
    request_on_own_channel: RequestOnOwnChannel | None = None,
    left_turn_session: str | None = None,
    park_on_close: bool = True,
    client_pid: int | None = None,
) -> HarnessServer:
    """Build a server over ``transport``."""
    from agere.app_server.server import AppServer

    server = AppServer(
        transport,
        transport_kind=transport_kind,
        host_handler=process.host_handler,
        session_backend_host_factory=process.create_session_backend_host,
        mcp_catalog_service=process.mcp_catalog,
        plugin_catalog_service=process.plugin_catalog,
        imports_service=process.imports,
        storage_usage=process.services.storage_usage,
        startup_timing=process.services.startup_timing,
        config_changes=process.services.config_changes,
        local_mcp_tools=process.new_local_mcp_tools,
        session_hosts=process.services.session_hosts,
        configure_agent_plugins=process.configure_agent_plugins,
        open_sessions=open_sessions,
        left_turns=left_turns,
        scheduled_loops=scheduled_loops,
        open_left_turn_channel=open_left_turn_channel,
        open_loop_channel=open_loop_channel,
        list_on_own_channel=list_on_own_channel,
        request_on_own_channel=request_on_own_channel,
        left_turn_session=left_turn_session,
        turns_in_flight_peers=None
        if open_sessions is None
        else process.services.turns_in_flight_peers,
        session_states=process.services.session_states,
        park_on_close=park_on_close,
        client_pid=client_pid,
    )
    if open_sessions is not None:
        open_sessions.add_channel(server)
    return HarnessServer(
        _server=server,
        _transport=transport,
        _reconnectable=transport_kind == "in_process",
    )


def _managed_config_issues(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
) -> list[ConfigIssue]:
    layer = local_managed_layer(orchestrator)
    if layer is None or layer.load_problem is None:
        return []
    return [ConfigIssue(file=str(layer.file_path), message=layer.load_problem)]


def _hook_config_issues(result: HookConfigResult) -> list[ConfigIssue]:
    """Project hooks.toml parse/duplicate diagnostics onto the session's issues.

    ``load_hooks_from_fs`` skips an invalid or conflicting file's hooks and records why
    on ``result.issues``. Surfacing them as session notices (rather than dropping them
    silently) matches the legacy loop, which projects ``hook_config_issues``.
    """
    return [
        ConfigIssue(file=str(issue.file), message=issue.message)
        for issue in result.issues
    ]


def _user_hook_names(harness_files: HarnessFilesManager) -> set[str]:
    """Names of hooks that come from ``~/.agere/hooks.toml``, after project-first dedup.

    ``load_hooks_from_fs`` merges project and user files (project first) and drops the
    origin, so recover it here: a surviving hook is user-owned only when it is declared in
    the user file and by no project file.
    """
    project_names: set[str] = set()
    for path in harness_files.project_hook_files:
        project_names |= {hook.name for hook in load_hooks_file(path).hooks}
    user_file = harness_files.user_hook_file
    if user_file is None:
        return set()
    return {hook.name for hook in load_hooks_file(user_file).hooks} - project_names


def _foreign_hook_definitions(
    result: HookConfigResult,
    *,
    harness_files: HarnessFilesManager,
    cwd: Path,
    plugin_hooks: Sequence[RuntimeHookDefinition] = (),
    session_plugins: Callable[[str], SessionPlugins | None] | None = None,
) -> list[Any]:
    """Map the session's hook declarations to harness hook definitions, in run order.

    ``result.hooks`` are the parsed ``[[hooks]]`` of the project and user
    ``hooks.toml``; ``plugin_hooks`` are those native plugins ship. They run project
    file, project plugins, user file, then global plugins (``HookSource`` order).

    ``source`` scopes the binding id (``f"{source}:{name}"``). A user hook is labelled
    ``"user"`` and a project hook the session cwd, so a persisted project binding cannot be
    matched by a same-named user hook on a resume where project trust has since been lost.
    A plugin hook is named ``<plugin>:<hook>`` and labelled ``plugin:user`` when the plugin
    is global, ``plugin:<cwd>`` when it ships with the project, for the same reason.

    A plugin hook runs against the plugin files the session pinned, like the plugin's
    MCP servers: ``session_plugins`` names them per run, from the session id. It is
    the set the session started with, so a hook's files stay those of the command it
    was compiled from after a ``/reload-plugins``. The installed plugin is only the
    fallback for a session with no plugins bound.
    """
    from agere.app_server._plugins import pinned_plugin_hook
    from agere_local_harness.agere import ForeignHookDefinition, HookProcess

    user_names = _user_hook_names(harness_files) - result.managed_names
    cwd_source = str(cwd)

    def from_file(hook: HookConfig) -> Any:
        source = "user" if hook.name in user_names else cwd_source
        if hook.name in result.managed_names:
            source = "managed"
        return ForeignHookDefinition(
            name=hook.name,
            point=hook.type.value,
            command=hook.command,
            source=source,
            match=hook.match,
            timeout_s=hook.timeout if hook.timeout is not None else 60.0,
            strict=hook.strict,
        )

    def from_plugin(hook: RuntimeHookDefinition) -> Any:
        scope = cwd_source if hook.source is HookSource.PROJECT_PLUGIN else "user"

        def process(context: HookContext) -> Any:
            # A subagent that runs without integrations binds no plugins of its own;
            # its hooks then follow the parent's.
            bound = None
            if session_plugins is not None:
                bound = session_plugins(context.session_id)
                if bound is None and context.parent_session_id:
                    bound = session_plugins(context.parent_session_id)
            pinned = pinned_plugin_hook(bound, hook)
            return HookProcess(cwd=pinned.cwd, env=dict(pinned.environment))

        return ForeignHookDefinition(
            name=hook.config.name,
            point=hook.config.type.value,
            command=hook.config.command,
            source=f"plugin:{scope}",
            match=hook.config.match,
            timeout_s=hook.config.timeout if hook.config.timeout is not None else 60.0,
            strict=hook.config.strict,
            process=process,
        )

    # The Host runs its own hooks (see ``_host_hooks``).
    file_hooks = [
        from_file(hook) for hook in result.hooks if hook.type not in HOST_HOOK_TYPES
    ]
    turn_plugin_hooks = [
        h for h in plugin_hooks if h.config.type not in HOST_HOOK_TYPES
    ]
    ordered = [
        *(hook for hook in file_hooks if hook.source == "managed"),
        *(hook for hook in file_hooks if hook.source == cwd_source),
        *(
            from_plugin(h)
            for h in turn_plugin_hooks
            if h.source is HookSource.PROJECT_PLUGIN
        ),
        *(hook for hook in file_hooks if hook.source == "user"),
        *(
            from_plugin(h)
            for h in turn_plugin_hooks
            if h.source is HookSource.GLOBAL_PLUGIN
        ),
    ]
    return [replace(hook, order=index) for index, hook in enumerate(ordered)]


def _with_session_start_context(hooks: Any, session_hooks: SessionHooks) -> Any:
    """Bind the builtin hook that hands session_start context to the next message.

    Only when the session has session_start hooks. Bound after the user's own
    pre_agent hooks, so the context lands after whatever they did to the message.
    """
    if not session_hooks.session_start:
        return hooks
    order = max((binding.order for binding in hooks.bindings), default=-1) + 1
    return replace(
        hooks, bindings=(*hooks.bindings, session_start_context_binding(order))
    )


def _session_hooks(
    result: HookConfigResult,
    *,
    harness_files: HarnessFilesManager,
    plugin_hooks: Sequence[RuntimeHookDefinition] = (),
) -> SessionHooks:
    """The hooks the Host fires itself, by type, in the same order as turn hooks."""
    user_names = _user_hook_names(harness_files) - result.managed_names

    def from_config(hook: HookConfig) -> HostHook:
        return HostHook(
            name=hook.name,
            command=hook.command,
            match=hook.match,
            timeout_s=hook.timeout if hook.timeout is not None else 60.0,
        )

    def from_plugin(hook: RuntimeHookDefinition) -> HostHook:
        return replace(
            from_config(hook.config),
            cwd=hook.cwd,
            env=dict(hook.environment),
            plugin_hook=hook,
        )

    def of_type(hook_type: HookType) -> tuple[HostHook, ...]:
        declared = [h for h in result.hooks if h.type is hook_type]
        shipped = [h for h in plugin_hooks if h.config.type is hook_type]
        return (
            *(from_config(h) for h in declared if h.name not in user_names),
            *(from_plugin(h) for h in shipped if h.source is HookSource.PROJECT_PLUGIN),
            *(from_config(h) for h in declared if h.name in user_names),
            *(from_plugin(h) for h in shipped if h.source is HookSource.GLOBAL_PLUGIN),
        )

    return SessionHooks(
        notification=of_type(HookType.NOTIFICATION),
        session_start=of_type(HookType.SESSION_START),
        session_end=of_type(HookType.SESSION_END),
    )


def _hook_type_counts(
    result: HookConfigResult, plugin_hooks: Sequence[RuntimeHookDefinition] = ()
) -> dict[HookType, int]:
    """How many hooks of each type the session runs, ``hooks.toml`` and plugins."""
    counts = dict.fromkeys(HookType, 0)
    for hook in [*result.hooks, *(h.config for h in plugin_hooks)]:
        counts[hook.type] += 1
    return counts


def _runnable_plugin_hooks(
    plugins: SessionPlugins,
) -> tuple[list[RuntimeHookDefinition], list[ConfigIssue]]:
    """The plugin hooks Agere can run, and a notice for each one it cannot.

    Only hooks written for Agere run: a hook a Claude Code or Kimi plugin declared speaks
    that tool's protocol (exit code 2 to block, camelCase fields), and running it as a
    Agere hook would let a blocking guard silently allow everything.
    """
    runnable: list[RuntimeHookDefinition] = []
    skipped: dict[tuple[str, HookProtocol], list[RuntimeHookDefinition]] = {}
    for hook in plugins.materialized.resolution.runtime_hooks:
        if hook.protocol is HookProtocol.AGERE:
            runnable.append(hook)
            continue
        skipped.setdefault((hook.plugin_name or "", hook.protocol), []).append(hook)
    issues = [
        ConfigIssue(
            file=next(
                (str(hook.config_file) for hook in hooks if hook.config_file), plugin
            ),
            message=(
                f"Plugin {plugin!r} declares {len(hooks)} hook(s) written for "
                f"{protocol.value}; they do not run in Agere yet"
            ),
        )
        for (plugin, protocol), hooks in skipped.items()
    ]
    return runnable, issues


def _post_agent_hook_counts(
    result: HookConfigResult, plugin_hooks: Sequence[RuntimeHookDefinition] = ()
) -> tuple[int, int]:
    """Count the scoped post_agent hooks (a ``match`` other than ``*``), and those
    selecting ``main``, across ``hooks.toml`` files and runnable plugin hooks.

    ``main`` is tested the way the Runtime tests a main session with no agent name, so a
    broad pattern such as ``re:.*`` counts in both.
    """
    from agere_local_harness.agere._hook_matcher import is_unscoped, selects_agent

    configs = [*result.hooks, *(hook.config for hook in plugin_hooks)]
    scoped = [
        hook.match
        for hook in configs
        if hook.type is HookType.POST_AGENT and not is_unscoped(hook.match)
    ]
    targeting_main = [
        match for match in scoped if selects_agent(match, None, main=True)
    ]
    return len(scoped), len(targeting_main)


def _effective_bypass_tool_permissions(
    config: AgereConfigSchema, requested: bool
) -> bool:
    """Resolve the tool-approval bypass from the session flag and the config.

    ``requested`` is the session-wide ``--auto-approve``/``--yolo`` option and
    ``config.bypass_tool_permissions`` covers the config path (including the
    auto-approve agent's profile override). A policy setting that disables the
    auto-approve mode (``enable_auto_approve = false``) clamps both: the flag is
    a request, not a right.
    """
    return (requested or config.bypass_tool_permissions) and config.enable_auto_approve


def build_runtime_snapshot(
    options: SessionOptions,
    config_orchestrator: ConfigOrchestrator[AgereConfigSchema],
    harness_files: HarnessFilesManager,
    *,
    issues: Sequence[ConfigIssue] = (),
) -> RuntimeSnapshot:
    agents = AgentManager(
        config_orchestrator,
        options.agent,
        harness_files=harness_files,
        initial_policy=options.approval_policy,
    )
    return build_unified_runtime_snapshot(
        config_orchestrator, agents, issues=issues, auto_approve=options.auto_approve
    )


def build_unified_runtime_snapshot(
    config_orchestrator: ConfigOrchestrator[AgereConfigSchema],
    agents: AgentManager,
    *,
    issues: Sequence[ConfigIssue] = (),
    skills: Iterable[SkillInfo] = (),
    plugin_commands: Sequence[PluginCommandSummary] = (),
    tools: Iterable[str] = (),
    hooks_count: int = 0,
    auto_approve: bool = False,
    compaction_threshold: int | None = None,
) -> RuntimeSnapshot:
    """Project the layered config into the runtime state the client observes."""
    config = config_orchestrator.config
    active_model = config.get_active_model()
    selection = project_selection(agents)
    runtime_issues = [
        *issues,
        *(ConfigIssue(file="", message=warning) for warning in agents.restore_warnings),
    ]
    if auto_approve and not config.enable_auto_approve:
        runtime_issues.append(
            ConfigIssue(
                file="--auto-approve",
                message=(
                    "Auto-approve was requested (--auto-approve/--yolo) but the mode "
                    "is disabled (enable_auto_approve = false); approval prompts stay "
                    "on."
                ),
            )
        )
    if compaction_threshold is None:
        from agere.app_server._completion_facts import (
            compile_agent_compaction_threshold,
        )

        compaction_threshold = compile_agent_compaction_threshold(
            config.get_provider_for_model(active_model), active_model
        )
    return RuntimeSnapshot(
        config=project_config_view(
            config,
            active_model_pinned=active_model_is_pinned(config_orchestrator),
            image_fallback=True,
        ),
        active_agent=selection.active,
        agents=selection.agents,
        active_approval_policy=selection.active_approval_policy,
        approval_policies=selection.approval_policies,
        skills=project_skill_summaries(skills),
        plugin_commands=list(plugin_commands),
        tools=[ToolSummary(name=name) for name in tools],
        stats=AgentStatsSnapshot(
            input_price_per_million=active_model.input_price,
            output_price_per_million=active_model.output_price,
            cached_input_price_per_million=active_model.cached_input_price,
        ),
        context_window=compaction_threshold,
        issues=runtime_issues,
        hooks_count=hooks_count,
        connectors=ConnectorCounts(),
        mcp=MCPState(),
        bypass_tool_permissions=_effective_bypass_tool_permissions(
            config, auto_approve
        ),
    )


_RUST_MODE_BY_PERMISSION: dict[ToolPermission, Literal["allow", "ask", "deny"]] = {
    ToolPermission.ALWAYS: "allow",
    ToolPermission.ASK: "ask",
    ToolPermission.NEVER: "deny",
}
# Strictest first. One Rust builtin can stand for several Agere tools, and the
# single mode it gets has to hold for whichever of them the Runtime runs.
_PERMISSION_STRICTNESS: tuple[ToolPermission, ...] = (
    ToolPermission.NEVER,
    ToolPermission.ASK,
    ToolPermission.ALWAYS,
)


class ToolGate(StrEnum):
    """How a session approves a gated builtin tool call, resolved from the mode."""

    PROMPT = auto()
    BYPASS = auto()
    CLASSIFIER = auto()


def _rust_tool_modes(
    available_tools: set[str],
    permission_of: Callable[[str], ToolPermission],
    allowlist_of: Callable[[str], Sequence[str]],
    *,
    gate: ToolGate,
) -> dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny", "classify"]]:
    """Map the effective Agere tool catalogue onto Rust builtin approval modes.

    A builtin is denied when the catalogue offers no tool it stands for, so a
    ``config/write`` that removes every shell tool also stops the Runtime from
    running commands — but a platform that merely spells the shell differently
    does not.

    A present builtin takes the strictest Agere permission across its sources.
    Following main's per-call model, a builtin that would ``allow`` is lowered to
    ``ask`` so the Host's permission resolver applies its rules (the ``.env``
    prompt, path/command denylists, allowlist grants) per call; ``BYPASS`` keeps
    ``allow`` and retires the resolver. ``never`` is raised to ``ask`` for the same
    reason when an allowlist is the exception to it (see ``_allowlist_exempts``).
    Under ``CLASSIFIER``
    (smart approve) every builtin that would ``ask`` becomes ``classify``: the
    classify gate runs the resolver first and only classifies its ``ask`` residue.
    ``classify`` rides the mutable adapter config, so switching modes flips it live.
    """
    from agere.app_server._unified_permissions import RUST_BUILTIN_TOOL_SOURCES

    bypass_approval = gate is ToolGate.BYPASS
    configured: dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny"]] = {}
    for builtin, sources in RUST_BUILTIN_TOOL_SOURCES.items():
        present = sources & available_tools
        if not present:
            configured[builtin] = "deny"
        elif bypass_approval:
            configured[builtin] = "allow"
        else:
            permissions = {permission_of(name) for name in present}
            strictest = next(
                permission
                for permission in _PERMISSION_STRICTNESS
                if permission in permissions
            )
            configured[builtin] = (
                "ask"
                if _allowlist_exempts(builtin, present, permission_of, allowlist_of)
                else _RUST_MODE_BY_PERMISSION[strictest]
            )

    # A builtin that would `allow` becomes `ask` so the per-call resolver applies
    # its rules; `deny`/`ask` stand.
    modes: dict[
        RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny", "classify"]
    ] = {
        builtin: "ask" if mode == "allow" and not bypass_approval else mode
        for builtin, mode in configured.items()
    }
    # Smart approve layers the classifier on the resolver: every builtin that would
    # `ask` becomes `classify`. The classify gate runs the resolver first, so
    # main's per-call rules still apply beneath it. `allow`/`deny` stand.
    if gate is ToolGate.CLASSIFIER:
        modes = {
            builtin: "classify" if mode == "ask" else mode
            for builtin, mode in modes.items()
        }
    return modes


def _rust_provided_tool_mode(
    gate: ToolGate,
) -> Literal["allow", "ask", "deny", "classify"]:
    """Mode gating provided/MCP tools, which have no per-name entry in tool_modes."""
    match gate:
        case ToolGate.PROMPT:
            return "ask"
        case ToolGate.CLASSIFIER:
            return "classify"
        case ToolGate.BYPASS:
            return "allow"


def rust_agent_tool_ceiling(
    available_tools: set[str],
    permission_of: Callable[[str], ToolPermission],
    overrides: Mapping[str, Any],
) -> dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny"]]:
    # A ceiling, never a grant: the Runtime keeps the stricter of this and the mode
    # the parent holds, so the worst a wrong answer here does is deny a child
    # something it was allowed. ``allowlist``/``denylist`` are not carried as
    # patterns: they are per-call path and command policy, which the child's own
    # resolver answers under the profile's rules (``SubagentPermissions``).
    # ``_rust_tool_modes``' ``never``-plus-allowlist lift has no counterpart here.
    # Under an auto-approve parent the child's ``ask`` runs unasked, so the lift
    # would turn the refusal the profile asked for into an unattended write
    # anywhere.
    narrowed = _profile_tools(available_tools, overrides)
    per_tool = overrides.get("tools")
    per_tool = per_tool if isinstance(per_tool, Mapping) else {}

    def permission(name: str) -> ToolPermission:
        return _declared_permission(per_tool.get(name), name, permission_of)

    # The ceiling encodes what the profile *permits* (allow/ask/deny), not what
    # the session's approval mode would do. The Runtime takes the stricter of
    # this and the parent's mode, so ``allow`` here is safe: under PROMPT the
    # parent's ``ask`` is stricter and the resolver still runs; under BYPASS the
    # parent's ``allow`` lets the child bypass — the user's explicit choice, not
    # something a plugin profile can grant on its own. A ceiling never classifies.
    from agere.app_server._unified_permissions import RUST_BUILTIN_TOOL_SOURCES

    ceiling: dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny"]] = {}
    for builtin, sources in RUST_BUILTIN_TOOL_SOURCES.items():
        present = sources & narrowed
        if not present:
            ceiling[builtin] = "deny"
        else:
            permissions = {permission(name) for name in present}
            strictest = next(
                perm for perm in _PERMISSION_STRICTNESS if perm in permissions
            )
            ceiling[builtin] = _RUST_MODE_BY_PERMISSION[strictest]

    return ceiling


def _profile_tools(available_tools: set[str], overrides: Mapping[str, Any]) -> set[str]:
    """The tools a profile leaves its child, before permissions are read."""
    enabled = _glob_patterns(overrides.get("enabled_tools"))
    disabled = _glob_patterns(overrides.get("disabled_tools"))
    return {
        name
        for name in available_tools
        if (not enabled or name_matches(name, enabled))
        and not (disabled and name_matches(name, disabled))
    }


def _declared_permission(
    entry: Any, name: str, permission_of: Callable[[str], ToolPermission]
) -> ToolPermission:
    declared = entry.get("permission") if isinstance(entry, Mapping) else None
    if not isinstance(declared, str):
        return permission_of(name)
    try:
        return ToolPermission(declared)
    except ValueError:
        return permission_of(name)


def _allowlist_exempts(
    builtin: RustRuntimeBuiltinToolName,
    present: AbstractSet[str],
    permission_of: Callable[[str], ToolPermission],
    allowlist_of: Callable[[str], Sequence[str]],
) -> bool:
    """Whether a ``never`` still has to reach the resolver instead of denying here.

    The Runtime's ``deny`` short-circuits the permission resolver, and the allowlist
    that excuses a call lives inside it, so collapsing ``never`` to ``deny`` turns
    "never, except these paths" into an absolute refusal. ``ask`` puts the resolver
    back in the path, and it denies everything the allowlist does not cover.
    """
    from agere.app_server._unified_permissions import ALLOWLIST_EXEMPTED_BUILTINS

    if builtin not in ALLOWLIST_EXEMPTED_BUILTINS:
        return False
    return any(
        permission_of(name) is ToolPermission.NEVER and allowlist_of(name)
        for name in present
    )


def _glob_patterns(value: Any) -> list[str]:
    # Overrides come from plugin-authored TOML, so a malformed or blank entry
    # narrows nothing rather than failing the bind.
    if not isinstance(value, list):
        return []
    return non_blank_patterns(entry for entry in value if isinstance(entry, str))


def _project_session_mcp_server(server: SessionMCPServer) -> MCPServer:
    match server:
        case SessionMCPHttpServer(transport="http"):
            return MCPHttp(
                transport="http",
                name=server.name,
                url=server.url,
                auth=MCPStaticAuth(headers=server.headers),
            )
        case SessionMCPHttpServer(transport="streamable-http"):
            return MCPStreamableHttp(
                transport="streamable-http",
                name=server.name,
                url=server.url,
                auth=MCPStaticAuth(headers=server.headers),
            )
        case SessionMCPStdioServer():
            return MCPStdio(
                transport="stdio",
                name=server.name,
                # The session protocol already separates the executable from its args.
                command=[server.command],
                args=server.args,
                env=server.env,
                cwd=server.cwd,
            )
        case _:
            raise TypeError(f"Unsupported session MCP server: {type(server).__name__}")


def check_core_config(derivation: UnifiedRuntimeDerivation) -> None:
    """Raise what Core raises for a configuration it refuses to run."""
    from agere_local_harness import HarnessSession

    core = HarnessSession.create(
        derivation.core_config.model_dump_json(exclude_none=True), "[]"
    )
    core.close()


def _session_config_overrides(options: SessionOptions) -> dict[str, object]:
    overrides: dict[str, object] = {}
    if options.enabled_tools is not None:
        overrides["enabled_tools"] = options.enabled_tools
    if options.disabled_tools:
        overrides["disabled_tools"] = options.disabled_tools
    if options.mcp_servers:
        overrides["mcp_servers"] = [
            _project_session_mcp_server(server).model_dump(
                mode="json", exclude_none=True
            )
            for server in options.mcp_servers
        ]
    return overrides
