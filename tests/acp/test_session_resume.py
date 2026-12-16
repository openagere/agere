from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
import tomllib

from acp import PROTOCOL_VERSION
from acp.schema import AgentMessageChunk, ToolCallStart, UserMessageChunk
import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from agere.acp.agent import AgereAcpAgent
from agere.app_server.local import LocalHarnessHost, LocalHarnessOptions
from agere.app_server.protocol import SessionOptions
from agere.app_server.session import AppServerSession
from tests.constants import OPENAI_BASE_URL, OPENAI_RESPONSES_PATH
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import openai_responses_sse_payload

_HISTORY_UPDATES = (UserMessageChunk, AgentMessageChunk, ToolCallStart)


@pytest_asyncio.fixture
async def saved_session(
    config_dir: Path, tmp_path: Path, respx_mock: respx.MockRouter
) -> str:
    config_file = config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    raw["session_logging"] = {"enabled": True, "save_dir": str(tmp_path / "logs")}
    config_file.write_text(tomli_w.dumps(raw), encoding="utf-8")
    respx_mock.post(f"{OPENAI_BASE_URL}{OPENAI_RESPONSES_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=openai_responses_sse_payload("hi there"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    host = LocalHarnessHost()
    try:
        session = await host.start(
            LocalHarnessOptions(session_options=SessionOptions(cwd=str(Path.cwd())))
        )
        async for _ in session.act("hello"):
            pass
        session_id = session.session_id
        await session.close()
    finally:
        await host.close()
    return session_id


@pytest_asyncio.fixture
async def agent_and_client() -> AsyncIterator[tuple[AgereAcpAgent, FakeClient]]:
    host = LocalHarnessHost()

    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        return await host.start(options)

    agent = AgereAcpAgent(session_starter=start_session)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        yield agent, client
    finally:
        await agent.close()
        await host.close()


def _history_updates(client: FakeClient) -> list[object]:
    return [
        notification.update
        for notification in client._session_updates
        if isinstance(notification.update, _HISTORY_UPDATES)
    ]


@pytest.mark.asyncio
async def test_initialize_advertises_session_resume(
    agent_and_client: tuple[AgereAcpAgent, FakeClient],
) -> None:
    agent, _ = agent_and_client

    response = await agent.initialize(protocol_version=PROTOCOL_VERSION)

    wire = response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["agentCapabilities"]["sessionCapabilities"]["resume"] == {}


@pytest.mark.asyncio
async def test_load_session_replays_saved_history(
    saved_session: str, agent_and_client: tuple[AgereAcpAgent, FakeClient]
) -> None:
    agent, client = agent_and_client

    await agent.load_session(cwd=str(Path.cwd()), session_id=saved_session)

    assert _history_updates(client)


@pytest.mark.asyncio
async def test_resume_session_restores_saved_session_without_replaying_history(
    saved_session: str, agent_and_client: tuple[AgereAcpAgent, FakeClient]
) -> None:
    agent, client = agent_and_client

    response = await agent.resume_session(session_id=saved_session, cwd=str(Path.cwd()))

    assert saved_session in agent.sessions
    assert _history_updates(client) == []
    assert response.modes is not None
    assert response.config_options


pytestmark = pytest.mark.usefixtures("openai_model_config")
