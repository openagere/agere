from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
import importlib
import inspect
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, TypeGuard

from agere.core.config.harness_files import (
    HarnessFilesManager,
    get_harness_files_manager,
)
from agere.core.git.worktree import access_roots_at
from agere.core.paths import DEFAULT_TOOL_DIR, dedup_paths
from agere.core.tools.base import BaseTool, BaseToolConfig, ToolPermission
from agere.core.tools.remote import MCPTool
from agere.core.utils import is_windows, name_matches, run_sync
from agere.observability.logging import logger
from agere.utils.session_environment import fallback_cwd

if TYPE_CHECKING:
    from agere.core.config import AgereConfigSchema
    from agere.core.tools.mcp.registry import MCPRegistry


_BUILTIN_PACKAGE = "agere.core.tools.builtins"

# Every derivation of every session in the process lists the builtin tools
# again, and the builtin files never change while Agere runs.
_builtin_tools: tuple[type[BaseTool], ...] | None = None
_builtin_tools_lock = threading.Lock()


def _discover_builtin_tools() -> tuple[type[BaseTool], ...]:
    global _builtin_tools
    with _builtin_tools_lock:
        if _builtin_tools is not None:
            return _builtin_tools
        tools: list[type[BaseTool]] = []
        for path in sorted(DEFAULT_TOOL_DIR.path.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                tools.extend(_tool_classes_of(f"{_BUILTIN_PACKAGE}.{path.stem}"))
            except Exception as exc:
                logger.warning("Failed to load tools from %s: %s", path, exc)
        _builtin_tools = tuple(tools)
        return _builtin_tools


def builtin_tool_classes() -> tuple[type[BaseTool], ...]:
    """Every builtin tool class, including each variant of a name."""
    return _discover_builtin_tools()


def discover_tool_defaults() -> dict[str, dict[str, Any]]:
    defaults: dict[str, dict[str, Any]] = {}
    for cls in _discover_builtin_tools():
        try:
            tool_name = cls.get_name()
            config_class = cls._get_tool_config_class()
            defaults[tool_name] = config_class().model_dump(exclude_none=True)
        except Exception as e:
            logger.warning("Failed to get defaults for tool %s: %s", cls.__name__, e)
            continue
    return defaults


def _tool_classes_of(module_name: str) -> list[type[BaseTool]]:
    module = importlib.import_module(module_name)
    # Builtin tool modules import shared base classes (e.g. BashOutput) from
    # sibling files; drop those re-exports so they are not registered twice
    # under the importing module.
    return [
        tool_obj
        for tool_obj in vars(module).values()
        if inspect.isclass(tool_obj)
        and tool_obj.__module__ == module.__name__
        and issubclass(tool_obj, BaseTool)
        and tool_obj is not BaseTool
        and not inspect.isabstract(tool_obj)
    ]


class NoSuchToolError(Exception):
    """Exception raised when a tool is not found."""


class ToolManager:
    """Manages tool discovery and instantiation for an Agent.

    Lists the builtin tools, then MCP tools. Each Agent should
    have its own ToolManager instance.
    """

    def __init__(
        self,
        config_getter: Callable[[], AgereConfigSchema],
        mcp_registry: MCPRegistry | None = None,
        *,
        defer_mcp: bool = False,
        permission_getter: Callable[[str], ToolPermission | None] | None = None,
        local_managed_shell_runtime_enabled: bool = True,
        cwd: Path | None = None,
        harness_files: HarnessFilesManager | None = None,
        scratchpad_dir: Path | None = None,
    ) -> None:
        self._config_getter = config_getter
        self._cwd = (cwd or fallback_cwd()).resolve()
        self._harness_files = harness_files or get_harness_files_manager()
        self._scratchpad_dir = scratchpad_dir
        self._saved_outputs_dir: Path | None = None
        self._permission_getter = permission_getter
        self._local_managed_shell_runtime_enabled = local_managed_shell_runtime_enabled
        self._mcp_registry = mcp_registry
        # Each instance with the widened roots it was built with.
        self._instances: dict[str, tuple[BaseTool, tuple[Path, ...]]] = {}
        self._widened_roots: Callable[[], Sequence[Path]] = tuple
        self._lock = threading.Lock()
        self._mcp_integrated = False

        self._tool_variants_by_name: dict[str, list[type[BaseTool]]] = {}
        # Historical one-class-per-name registry. When multiple classes publish the
        # same name, this is the fallback used if no variant is active.
        self._all_tools: dict[str, type[BaseTool]] = {}
        for tool_class in _discover_builtin_tools():
            self._register_discovered_tool_variant(tool_class)
        if not defer_mcp:
            self.integrate_all()

    def _get_mcp_registry(self) -> MCPRegistry:
        if self._mcp_registry is None:
            from agere.core.tools.mcp.registry import MCPRegistry

            self._mcp_registry = MCPRegistry()
        return self._mcp_registry

    @property
    def _config(self) -> AgereConfigSchema:
        return self._config_getter()

    def _register_discovered_tool_variant(self, tool_class: type[BaseTool]) -> None:
        name = tool_class.get_name()
        self._tool_variants_by_name.setdefault(name, []).append(tool_class)
        self._all_tools[name] = tool_class

    @property
    def registered_tools(self) -> dict[str, type[BaseTool]]:
        with self._lock:
            selected_tools: dict[str, type[BaseTool]] = {}
            for name, fallback_tool_class in self._all_tools.items():
                selected_tools[name] = self._select_registered_variant(
                    name, fallback_tool_class
                )
            return selected_tools

    @property
    def available_tools(self) -> dict[str, type[BaseTool]]:
        with self._lock:
            runtime_available: dict[str, type[BaseTool]] = {}
            for name, fallback_tool_class in self._all_tools.items():
                selected_tool_class = self._select_available_variant(
                    name, fallback_tool_class
                )
                if selected_tool_class is None:
                    continue
                runtime_available[name] = selected_tool_class

        # Per-source filtering first (MCP server/connector disabled flags).
        result = self._apply_per_source_filtering(runtime_available)

        # Global allowlist narrows the candidate set; denylist is always final.
        if self._config.enabled_tools:
            result = {
                name: cls
                for name, cls in result.items()
                if name_matches(name, self._config.enabled_tools)
            }
        if self._config.disabled_tools:
            return {
                name: cls
                for name, cls in result.items()
                if not name_matches(name, self._config.disabled_tools)
            }
        return result

    def _is_tool_available(self, cls: type[BaseTool]) -> bool:
        if (
            cls.local_managed_shell_only
            and not self._local_managed_shell_runtime_enabled
        ):
            return False
        if not self._is_enabled_for_shell_rollout(cls):
            return False
        return self._is_tool_runtime_available(cls)

    def _is_tool_runtime_available(self, cls: type[BaseTool]) -> bool:
        return cls.is_available(self._config)

    def _is_enabled_for_shell_rollout(self, cls: type[BaseTool]) -> bool:
        match cls.shell_rollout:
            case None:
                return True
            case "managed":
                return self._config.managed_shell_tools_enabled
            case "legacy":
                if not self._config.managed_shell_tools_enabled:
                    return True
                if not is_windows():
                    return True
                return False
            case _:
                return True

    def _tool_variants_for_name(
        self, name: str, fallback: type[BaseTool]
    ) -> list[type[BaseTool]]:
        return self._tool_variants_by_name.get(name) or [fallback]

    def _select_available_variant(
        self, name: str, fallback: type[BaseTool]
    ) -> type[BaseTool] | None:
        selected_tool_class: type[BaseTool] | None = None
        selected_rank: tuple[int, int] | None = None

        for discovery_index, tool_class in enumerate(
            self._tool_variants_for_name(name, fallback)
        ):
            if not self._is_tool_available(tool_class):
                continue

            rank = (self._tool_selection_priority(tool_class), discovery_index)
            if selected_rank is not None and rank <= selected_rank:
                continue

            selected_tool_class = tool_class
            selected_rank = rank

        return selected_tool_class

    @staticmethod
    def _tool_selection_priority(tool_class: type[BaseTool]) -> int:
        return tool_class.selection_priority

    def _select_registered_variant(
        self, name: str, fallback: type[BaseTool]
    ) -> type[BaseTool]:
        # The fallback is the variant registered last.
        return self._select_available_variant(name, fallback) or fallback

    def _tool_class_for_config(self, tool_name: str) -> type[BaseTool] | None:
        fallback_tool_class = self._all_tools.get(tool_name)
        if fallback_tool_class is None:
            return None
        return self._select_registered_variant(tool_name, fallback_tool_class)

    def _apply_per_source_filtering(
        self, tools: dict[str, type[BaseTool]]
    ) -> dict[str, type[BaseTool]]:
        """Filter out MCP/connector tools disabled at the server or connector level."""
        disabled_sources, per_source_disabled = self._build_source_disable_index()
        if not disabled_sources and not per_source_disabled:
            return tools

        return {
            name: cls
            for name, cls in tools.items()
            if not self._is_source_disabled(cls, disabled_sources, per_source_disabled)
        }

    def _build_source_disable_index(
        self,
    ) -> tuple[set[tuple[str, bool]], dict[tuple[str, bool], set[str]]]:
        """Return (fully_disabled, per_tool_disabled) keyed by (source_name, is_connector)."""
        disabled_sources: set[tuple[str, bool]] = set()
        per_source_disabled: dict[tuple[str, bool], set[str]] = {}

        for srv in self._config.mcp_servers:
            key = (srv.name, False)
            if srv.disabled:
                disabled_sources.add(key)
            elif srv.disabled_tools:
                per_source_disabled[key] = set(srv.disabled_tools)

        return disabled_sources, per_source_disabled

    @staticmethod
    def _is_source_disabled(
        tool_cls: type[BaseTool],
        disabled_sources: set[tuple[str, bool]],
        per_source_disabled: dict[tuple[str, bool], set[str]],
    ) -> bool:
        if not ToolManager._is_remote_tool_class(tool_cls):
            return False
        server_name = tool_cls.get_server_name()
        if server_name is None:
            return False
        key = (server_name, tool_cls.is_connector())
        if key in disabled_sources:
            return True
        return tool_cls.get_remote_name() in per_source_disabled.get(key, set())

    @staticmethod
    def _is_remote_tool_class(tool_cls: type[BaseTool]) -> TypeGuard[type[MCPTool]]:
        return issubclass(tool_cls, MCPTool)

    async def _integrate_mcp_async(self, *, raise_on_failure: bool = False) -> None:
        """Async MCP discovery — canonical implementation."""
        if self._mcp_integrated:
            return
        if not self._config.enable_mcp or not self._config.mcp_servers:
            if self._mcp_registry is not None:
                self._mcp_registry.sync_active_servers([])
            return

        try:
            mcp_tools = await self._get_mcp_registry().get_tools_async(
                self._config.mcp_servers
            )
        except Exception as exc:
            logger.warning("MCP integration failed: %s", exc)
            if raise_on_failure:
                raise
            return

        with self._lock:
            self._all_tools = {**self._all_tools, **mcp_tools}
        self._mcp_integrated = True
        logger.info(
            "MCP integration registered %d tools (via registry)", len(mcp_tools)
        )

    def suspend_mcp(self, name: str, tool_name: str | None = None) -> None:
        """Withdraw one source or remote tool before reducing its authority."""
        with self._lock:
            stale_keys = [
                key
                for key, tool_class in self._all_tools.items()
                if self._is_remote_tool_class(tool_class)
                and not tool_class.is_connector()
                and tool_class.get_server_name() == name
                and (tool_name is None or tool_class.get_remote_name() == tool_name)
            ]
            for key in stale_keys:
                self._all_tools.pop(key, None)
                self._instances.pop(key, None)

    def integrate_all(
        self, *, raise_on_mcp_failure: bool = False, force_refresh: bool = False
    ) -> None:
        """Discover MCP tools."""
        run_sync(self._integrate_mcp_async(raise_on_failure=raise_on_mcp_failure))

    def get_tool_config(
        self, tool_name: str, *, default_permission: ToolPermission = ToolPermission.ASK
    ) -> BaseToolConfig:
        with self._lock:
            tool_class = self._tool_class_for_config(tool_name)

        if tool_class:
            config_class = tool_class._get_tool_config_class()
            default_config = config_class()
        else:
            config_class = BaseToolConfig
            default_config = BaseToolConfig(permission=default_permission)

        user_overrides = self._config.tools.get(tool_name)
        permission_override = (
            self._permission_getter(tool_name) if self._permission_getter else None
        )
        if user_overrides is None and permission_override is None:
            return default_config

        merged_dict = {**default_config.model_dump(), **(user_overrides or {})}
        if permission_override is not None:
            merged_dict["permission"] = permission_override.value
        if extra := merged_dict.get("allowlist_extra"):
            merged_dict["allowlist"] = list(
                dict.fromkeys([*merged_dict.get("allowlist", []), *extra])
            )
        return config_class.model_validate(merged_dict)

    def move_to(self, cwd: Path, workspace_roots: Sequence[Path]) -> None:
        """Rebuild tools for a session that moved to ``cwd``.

        Each tool resolves paths and the outside-workdir boundary from the
        directory it was built in, so cached instances are dropped.
        ``workspace_roots`` become writable but are not opened as projects: a
        worktree on someone else's branch must not run its hooks or skills.
        """
        here = cwd.resolve()
        with self._lock:
            self._cwd = here
            self._harness_files = replace(
                self._harness_files.for_session(here),
                writable_roots=tuple(
                    dedup_paths(r.resolve() for r in workspace_roots if r != here)
                ),
                access_roots=access_roots_at(here, self._harness_files.access_roots),
            )
            self._instances.clear()

    def follow_widened_roots(self, roots: Callable[[], Sequence[Path]]) -> None:
        """Make the roots ``roots`` returns writable too, without opening them
        as projects; read each time a tool is built.
        """
        with self._lock:
            self._widened_roots = roots
            self._instances.clear()

    def read_saved_outputs(self, directory: Path) -> None:
        """Let read-only tools reach the session's saved tool outputs in
        ``directory`` as if it were in the workdir.
        """
        with self._lock:
            self._saved_outputs_dir = directory
            self._instances.clear()

    def get(self, tool_name: str) -> BaseTool:
        """Get a tool instance, creating it lazily on first call.

        Raises:
            NoSuchToolError: If the requested tool is not available.
        """
        available = self.available_tools
        if tool_name not in available:
            raise NoSuchToolError(
                f"Unknown or disabled tool: {tool_name}. "
                f"Available: {list(available.keys())}"
            )
        tool_class = available[tool_name]
        widened = tuple(self._widened_roots())
        cached = self._instances.get(tool_name)
        if (
            cached is not None
            and type(cached[0]) is tool_class
            and cached[1] == widened
        ):
            return cached[0]
        harness_files = self._harness_files
        if widened:
            harness_files = replace(
                harness_files,
                writable_roots=tuple(
                    dedup_paths([*harness_files.writable_roots, *widened])
                ),
            )
        instance = tool_class.from_config(
            lambda: self.get_tool_config(tool_name),
            cwd=self._cwd,
            harness_files=harness_files,
            scratchpad_dir=self._scratchpad_dir,
            saved_outputs_dir=self._saved_outputs_dir,
        )
        self._instances[tool_name] = (instance, widened)
        return instance
