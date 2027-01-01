from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

from acp.schema import AvailableCommandsUpdate
import pytest

from agere.acp.commands.controller import AcpCommandController
from agere.acp.commands.registry import AcpCommandRegistry
from agere.acp.session import AcpSession
from agere.app_server.models import SkillSummary
from agere.app_server.session import AppServerSession
from tests.stubs.fake_client import FakeClient


@pytest.mark.asyncio
async def test_available_commands_update_sets_its_discriminator_explicitly() -> None:
    client = FakeClient()
    app_server = MagicMock(spec=AppServerSession)
    app_server.resources = MagicMock()
    app_server.resources.runtime.skills = [
        SkillSummary(name="review", description="Review code", prompt="review")
    ]
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )

    await AcpCommandController(lambda: client).send_commands(session)

    update = client._session_updates[-1].update
    assert isinstance(update, AvailableCommandsUpdate)
    assert "session_update" in update.model_fields_set
    assert "review" in [command.name for command in update.available_commands]
