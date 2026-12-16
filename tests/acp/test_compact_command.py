from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

from acp import PromptResponse
from acp.schema import ContentToolCallContent, TextContentBlock, ToolCallProgress
import pytest

from agere.acp.commands.controller import AcpCommandController
from agere.acp.commands.registry import AcpCommandRegistry
from agere.acp.session import AcpSession
from agere.app_server.session import AppServerSession
from tests.stubs.fake_client import FakeClient


@pytest.mark.asyncio
async def test_compact_sends_the_summary_in_the_completed_tool_call() -> None:
    client = FakeClient()
    controller = AcpCommandController(lambda: client)
    app_server = MagicMock(spec=AppServerSession)
    app_server.resources = MagicMock()
    app_server.history = [MagicMock()]
    app_server.compact = AsyncMock(return_value="We fixed the login bug.")
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )

    response = await controller.execute(session, "/compact", "message-1")

    assert isinstance(response, PromptResponse)
    completed = client._session_updates[-1].update
    assert isinstance(completed, ToolCallProgress)
    assert completed.status == "completed"
    assert completed.title == "Compacted conversation history"
    assert completed.content == [
        ContentToolCallContent(
            type="content",
            content=TextContentBlock(type="text", text="We fixed the login bug."),
        )
    ]
