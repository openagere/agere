from __future__ import annotations

from acp import PROTOCOL_VERSION
import pytest

from agere.acp.agent import AgereAcpAgent


@pytest.mark.asyncio
async def test_initialize_advertises_http_and_stdio_mcp_servers_but_not_sse() -> None:
    agent = AgereAcpAgent()

    response = await agent.initialize(protocol_version=PROTOCOL_VERSION)

    wire = response.model_dump(mode="json", by_alias=True)
    mcp_capabilities = wire["agentCapabilities"]["mcpCapabilities"]
    assert mcp_capabilities["http"] is True
    assert mcp_capabilities["sse"] is False


@pytest.mark.asyncio
async def test_initialize_advertises_logout() -> None:
    agent = AgereAcpAgent()

    response = await agent.initialize(protocol_version=PROTOCOL_VERSION)

    wire = response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["agentCapabilities"]["auth"]["logout"] == {}
