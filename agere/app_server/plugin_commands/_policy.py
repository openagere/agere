"""Admission and MCP ownership checks for direct plugin commands."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server.plugin_commands._executor import CommandExecutor
from agere.app_server.plugin_commands._resolver import resolve_command
from agere.app_server.protocol import (
    McpAppCallToolParams,
    PluginCommandResponse,
    ProtocolErrorCode,
)

if TYPE_CHECKING:
    from pydantic import JsonValue

    from agere.app_server._mcp_app_requests import ApprovalDecision, McpAppRequests
    from agere.app_server._plugin_mcp import PluginMCPCatalog
    from agere.app_server._plugins import SessionPlugins
    from agere.app_server._turn_start_gate import TurnStartGate
    from agere.app_server.protocol import (
        McpAppToolResult,
        PluginCommandParams,
        RuntimeSnapshot,
    )
    from agere.core.plugins.commands import ToolAction


@dataclass(frozen=True, slots=True)
class CommandTools:
    catalog: PluginMCPCatalog
    owner: Callable[[str], str | None]
    requests: McpAppRequests

    async def call(
        self,
        request: PluginCommandParams,
        plugins: SessionPlugins,
        step: ToolAction,
        arguments: dict[str, JsonValue],
    ) -> McpAppToolResult:
        server = next(
            (
                self.catalog.name_for(d)
                for d in plugins.materialized.resolution.mcp_servers
                if d.plugin_name == request.plugin and d.source_id == step.server
            ),
            None,
        )
        if server is None or self.owner(server) != request.plugin:
            raise SessionBackendError(
                ProtocolErrorCode.FORBIDDEN,
                "Command must use its own plugin's MCP server",
                expected=True,
            )

        def approved(name: str) -> ApprovalDecision:
            if self.owner(server) != request.plugin:
                return "deny"
            return "allow" if self.requests.approval(name) == "allow" else "deny"

        calls = replace(self.requests, approval=approved)
        response = await calls.call_tool(
            McpAppCallToolParams(
                session_id=request.session_id,
                server=server,
                tool_name=step.tool,
                arguments=arguments,
            )
        )
        return response.result


class PluginCommandSession:
    """One session owns its admission flag and short-lived execution receipts."""

    def __init__(self) -> None:
        self._running = False
        self._executor = CommandExecutor()

    def require_available(self) -> None:
        if self._running:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT, "A plugin command is running", expected=True
            )

    @asynccontextmanager
    async def reserve(
        self,
        *,
        turns: TurnStartGate,
        reloading: asyncio.Lock,
        require_idle: Callable[[], None],
        busy: Callable[[], bool],
    ) -> AsyncIterator[None]:
        def check() -> None:
            self.require_available()
            require_idle()
            if reloading.locked() or busy():
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    "Plugin commands require an idle session",
                    expected=True,
                )

        check()
        # Take the existing turn boundary before reload, as a starting turn may
        # settle a parked reload. Recheck after any start already inside exits.
        async with turns.hold():
            check()
            async with reloading:
                self._running = True
                try:
                    yield
                finally:
                    self._running = False

    async def run(
        self,
        request: PluginCommandParams,
        runtime: RuntimeSnapshot,
        plugins: SessionPlugins,
        tools: CommandTools,
    ) -> PluginCommandResponse:
        return await self._executor.run(
            request,
            lambda: resolve_command(request, request.text, runtime, plugins),
            lambda step, arguments: tools.call(request, plugins, step, arguments),
        )
