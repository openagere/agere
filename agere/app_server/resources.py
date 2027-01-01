from __future__ import annotations

from agere.app_server._integration_resources import (
    MCPResource,
    PluginCatalogChange,
    PluginCatalogDiff,
    PluginCatalogResource,
    SkillsResource,
)
from agere.app_server._runtime_resources import (
    AgentResource,
    ConfigResource,
    ProviderAuthResource,
    RuntimeResource,
)
from agere.app_server._session_resources import (
    GoalResource,
    LoopsResource,
    ReviewResource,
    SessionResource,
    ShellResource,
    WorkspaceResource,
)
from agere.app_server.client_state import ClientSessionState
from agere.app_server.connection import AppServerResourceConnection
from agere.app_server.events import AppServerEvent
from agere.app_server.protocol import Notification

__all__ = ["AppServerResources", "PluginCatalogChange", "PluginCatalogDiff"]


class AppServerResources:
    def __init__(
        self, connection: AppServerResourceConnection, state: ClientSessionState
    ) -> None:
        self.provider_auth = ProviderAuthResource(connection, state)
        self.config = ConfigResource(connection, state)
        self.agents = AgentResource(connection, state)
        self.runtime = RuntimeResource(connection, state)
        self.mcp = MCPResource(connection, state)
        self.plugins = PluginCatalogResource(connection, state)
        self.skills = SkillsResource(connection, state)
        self.shell = ShellResource(connection, state)
        self.sessions = SessionResource(connection, state)
        self.review = ReviewResource(connection, state)
        self.workspace = WorkspaceResource(connection, state)
        self.loops = LoopsResource(connection, state)
        self.goal = GoalResource(connection, state)

    async def refresh(self) -> None:
        await self.runtime.refresh()

    async def consume_notification(self, notification: Notification) -> bool:
        previous_config = self.config.current
        if await self.runtime.consume_notification(notification):
            self.config.publish_change(previous_config)
            return True
        return await self.mcp.consume_notification(notification)

    async def consume_event(self, event: AppServerEvent) -> bool:
        return await self.shell.consume_event(event)
