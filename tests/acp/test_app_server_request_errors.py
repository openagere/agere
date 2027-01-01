from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestError
import pytest

from agere.acp.agent import AgereAcpAgent
from agere.app_server.host import AppServerHost
from agere.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from tests.acp.conftest import _create_acp_agent

_DENIED_PATH = r"C:\Users\me\.agere\unified"
_AGERE_HOME = r"C:\Users\me\.agere"


def _agent_whose_host_fails(error: ProtocolError) -> AgereAcpAgent:
    agent = _create_acp_agent()
    host = MagicMock(spec=AppServerHost)
    host.list_sessions = AsyncMock(side_effect=AppServerResponseError(error))
    host.read_config_schema = AsyncMock(side_effect=AppServerResponseError(error))
    host.close = AsyncMock()
    cast(Any, agent)._passive_host = host
    return agent


def _list_sessions(agent: AgereAcpAgent) -> Awaitable[Any]:
    return agent.list_sessions()


def _read_config_schema(agent: AgereAcpAgent) -> Awaitable[Any]:
    return agent.ext_method("config/schema", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("request_handler", [_list_sessions, _read_config_schema])
async def test_a_denied_agere_home_tells_the_user_to_fix_the_folder_permissions(
    request_handler: Callable[[AgereAcpAgent], Awaitable[Any]],
) -> None:
    agent = _agent_whose_host_fails(
        ProtocolError(
            code=ProtocolErrorCode.FORBIDDEN,
            message=f"Windows denies this account access to {_DENIED_PATH}",
            data={
                "harnessCode": "agere_home_access_denied",
                "path": _DENIED_PATH,
                "agereHome": _AGERE_HOME,
            },
        )
    )
    try:
        with pytest.raises(RequestError) as raised:
            await request_handler(agent)
    finally:
        await agent.close()

    assert raised.value.code == -31014
    assert "permissions" in str(raised.value)
    assert raised.value.data == {
        "reason": "agere_home_access_denied",
        "path": _DENIED_PATH,
        "agereHome": _AGERE_HOME,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "problem"),
    [
        ('[tools.bash]\npermission = "deny"\n', "permission 'deny' is not one of"),
        ("this is = = not toml\n", "Expected '=' after a key"),
    ],
)
async def test_an_invalid_user_config_is_answered_as_a_configuration_error(
    config_dir: Path, config: str, problem: str
) -> None:
    config_file = config_dir / "config.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + config, encoding="utf-8"
    )
    agent = _create_acp_agent()
    try:
        with pytest.raises(RequestError) as raised:
            await agent.list_sessions()
    finally:
        await agent.close()

    assert raised.value.code == -31002
    assert str(raised.value).startswith("Cannot load the Agere config.")
    assert problem in str(raised.value)
