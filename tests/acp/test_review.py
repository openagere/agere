from __future__ import annotations

from pathlib import Path

import pytest

from agere.acp.agent import AgereAcpAgent
from agere.acp.exceptions import InvalidRequestError
from tests.stubs.fake_client import FakeClient


@pytest.mark.asyncio
async def test_review_mutation_rejects_invalid_target(tmp_path: Path) -> None:
    agent = AgereAcpAgent()
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    try:
        with pytest.raises(InvalidRequestError):
            await agent.ext_method(
                "review/approve",
                {"sessionId": response.session_id, "target": {"kind": "bogus"}},
            )
    finally:
        await agent.close()
