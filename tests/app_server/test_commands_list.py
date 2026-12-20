"""The command catalogue is available before a session starts."""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from agere.app_server._process_services import ProcessServices
from agere.app_server._session_backend_port import SessionBackend
from agere.core.builtin_commands import AcpCommandRegistry
from tests.app_server.test_interrupted_session_listing import _Multiplexed


@pytest.mark.asyncio
async def test_list_commands_matches_acp(process_services: ProcessServices) -> None:
    server = _Multiplexed(process_services)
    try:
        await server.open("1")
        response = await server.rpc("1", "commands/list", {})
        commands = response["commands"]
        assert [item["name"] for item in commands] == list(
            AcpCommandRegistry().commands
        )
        compact = next(item for item in commands if item["name"] == "compact")
        assert compact["description"]
        assert compact["inputHint"]
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_log_level_and_private_loss_switch(
    process_services: ProcessServices,
) -> None:
    server = _Multiplexed(process_services)
    try:
        await server.open("1")
        level = await server.rpc("1", "diagnostics/logLevel/read", {})
        assert level["effective"]
        params = {"sessionId": "unused", "keepRunning": True}
        assert await server.rpc("1", "session/clientLoss/update", params) == {}
        invalid = await server.request(
            "1", "session/clientLoss/update", {**params, "keepRunning": "yes"}
        )
        assert "error" in invalid
    finally:
        await server.close()


def test_shared_park_stops_for_an_unanswered_question() -> None:
    from agere.app_server._parked_sessions import _may_wait_for_user
    from agere.app_server._session_backend_port import TurnFacts

    class Root:
        facts = TurnFacts(
            is_root=True,
            title=None,
            status="running",
            has_turn_work=True,
            subagent_status="none",
        )

        def turn_facts(self) -> TurnFacts:
            return self.facts

    root = Root()
    session = cast(SessionBackend, root)
    assert not _may_wait_for_user(session)
    root.facts = replace(root.facts, subagent_status="waiting_for_user")
    assert _may_wait_for_user(session)
    root.facts = replace(root.facts, status="waiting_for_user", subagent_status="none")
    assert _may_wait_for_user(session)
    assert _may_wait_for_user(None)
