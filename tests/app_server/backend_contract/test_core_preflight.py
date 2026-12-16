"""Core checks the configuration a Session is built from, on either runtime.

No configuration a user can write today makes Core refuse what the app server
derives, so these tests stand in a Core that refuses one value: an
``output_limit_retries`` of 5.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from typing import Any

import pytest

from agere.app_server._process_services import ProcessServices
from agere.app_server.client import AppServerClient
from agere.app_server.protocol import (
    AgentConfig,
    AppServerResponseError,
    ClientCapabilities,
    ConfigWriteOpWire,
    ConfigWriteParams,
    ConfigWriteResponse,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
)
import agere_local_harness
from tests.app_server.backend_contract.conftest import connect_backend_contract_client

pytestmark = pytest.mark.one_path

_REFUSED = "output_limit_retries = 5\n"
_CORE = agere_local_harness.HarnessSession


class _Core(type):
    def __getattr__(cls, name: str) -> Any:
        return getattr(_CORE, name)


class _RefusingCore(metaclass=_Core):
    """Core, refusing a configuration that retries a cut-off answer 5 times."""

    @staticmethod
    def create(config: str, *args: Any) -> Any:
        if '"max_retries":5' in config:
            raise ValueError("Core refused the configuration")
        return _CORE.create(config, *args)


@pytest.fixture(params=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(
        "AGERE_EXPERIMENTAL_TARGET_RUNTIME", str(request.param == "target").lower()
    )
    # Wherever the local runtime and the app server reach Core.
    for module in list(sys.modules.values()):
        if (
            getattr(module, "__name__", "").startswith("agere_local_harness")
            and getattr(module, "HarnessSession", None) is _CORE
        ):
            monkeypatch.setattr(module, "HarnessSession", _RefusingCore)
    return request.param


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@asynccontextmanager
async def _client(process_services: ProcessServices) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


async def _start(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    return started.state.session.id


@pytest.mark.asyncio
@pytest.mark.usefixtures("target_model", "backend_contract_persistent_config")
async def test_a_config_write_core_refuses_is_not_saved(
    runtime: str, process_services: ProcessServices, config_dir: Path, workspace: Path
) -> None:
    # Prepare
    config_file = config_dir / "config.toml"

    async with _client(process_services) as client:
        session_id = await _start(client, workspace)
        saved = config_file.read_text(encoding="utf-8")

        # Do
        written = ConfigWriteResponse.model_validate(
            await client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/output_limit_retries",
                            value=5,
                            target_layer="user-toml",
                        )
                    ],
                ),
            )
        )

    # Assert
    assert written.rejected
    assert written.reason == "Core refused the configuration"
    assert config_file.read_text(encoding="utf-8") == saved


@pytest.mark.asyncio
@pytest.mark.usefixtures("target_model", "backend_contract_persistent_config")
async def test_a_session_core_refuses_does_not_start(
    runtime: str, process_services: ProcessServices, config_dir: Path, workspace: Path
) -> None:
    # Prepare
    config_file = config_dir / "config.toml"
    config_file.write_text(
        _REFUSED + config_file.read_text(encoding="utf-8"), encoding="utf-8"
    )

    async with _client(process_services) as client:
        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await _start(client, workspace)

    # Assert
    assert "Core refused the configuration" in refused.value.error.message
