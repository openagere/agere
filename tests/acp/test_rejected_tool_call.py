from __future__ import annotations

from pathlib import Path

from acp.schema import ContentToolCallContent, TextContentBlock, ToolCallStart
import httpx
import pytest
import respx

from agere.acp.agent import AgereAcpAgent
from agere.app_server.local import LocalHarnessHost, LocalHarnessOptions
from agere.app_server.session import AppServerSession
from tests.constants import OPENAI_BASE_URL, OPENAI_RESPONSES_PATH
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import openai_responses_sse_payload

_UNKNOWN_CALL = {
    "id": "call-read",
    "index": 0,
    "function": {"name": "readTextFile", "arguments": '{"path": "notes.md"}'},
}


@pytest.mark.asyncio
async def test_a_call_to_a_tool_agere_lacks_reaches_the_client_as_a_failed_tool_call(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    """*Prepare*: An ACP agent over a real backend whose model first calls
        ``readTextFile``, a tool Agere does not have, then answers.
    *Do*: Send a prompt.
    *Assert*: The client gets a ``tool_call`` named after the tool, failed, with
        Core's error as its content and raw output.
    """
    # Prepare
    replies = iter([
        openai_responses_sse_payload("", [_UNKNOWN_CALL]),
        openai_responses_sse_payload("Done.", None),
    ])
    respx_mock.post(f"{OPENAI_BASE_URL}{OPENAI_RESPONSES_PATH}").mock(
        side_effect=lambda _request: httpx.Response(
            200, content=next(replies), headers={"Content-Type": "text/event-stream"}
        )
    )
    harness_host = LocalHarnessHost()

    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        return await harness_host.start(options)

    agent = AgereAcpAgent(session_starter=start_session)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)

    try:
        session = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

        # Do
        response = await agent.prompt(
            session.session_id, [TextContentBlock(type="text", text="read my notes")]
        )
    finally:
        await agent.close()
        await harness_host.close()

    # Assert
    assert response.stop_reason == "end_turn"
    tool_calls = [
        notification.update
        for notification in client._session_updates
        if isinstance(notification.update, ToolCallStart)
    ]
    assert len(tool_calls) == 1
    [tool_call] = tool_calls
    assert tool_call.title == "readTextFile"
    assert tool_call.status == "failed"
    assert tool_call.raw_input == {"path": "notes.md"}
    assert tool_call.content is not None
    texts = [
        item.content.text
        for item in tool_call.content
        if isinstance(item, ContentToolCallContent)
        and isinstance(item.content, TextContentBlock)
    ]
    assert isinstance(tool_call.raw_output, dict)
    error = tool_call.raw_output["error"]
    assert isinstance(error, dict)
    assert error["code"] == "invalid_tool_call"
    assert error["message"] in texts


pytestmark = pytest.mark.usefixtures("openai_model_config")
