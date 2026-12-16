"""A model whose provider key is missing, and storing that key from a picker."""

from __future__ import annotations

from collections.abc import Iterator

import keyring
from keyring.errors import KeyringError
import pytest

from agere.app_server._model import validate_wire
from agere.app_server._projection import _missing_api_key
from agere.app_server._runtime import HarnessProcess, create_harness_server
from agere.app_server.client import AppServerClient
from agere.app_server.config import MissingApiKeyView
from agere.app_server.protocol import (
    ClientInfo,
    ConfigReadResponse,
    SetupStoreCredentialParams,
    SetupStoreCredentialResponse,
)
from agere.app_server.transport import memory_transport_pair
from agere.core.config import AgereConfigSchema
from agere.utils.keyring import clear_api_key_keyring_cache

_GATEWAY_ADMIN_CONFIG = """
[[providers]]
name = "gateway"
api_base = "https://gateway.example/v1"
api_key_env_var = "GATEWAY_TEST_KEY"
api_style = "openai"
backend = "generic"

[[models]]
alias = "gateway-model"
name = "gateway/model"
provider = "gateway"
display_name = "Gateway Model"
"""


async def _connect(process: HarnessProcess) -> AppServerClient:
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    await client.initialize(ClientInfo(name="missing-key-test", version="1"))
    await client.notify("initialized")
    return client


async def _missing_keys(client: AppServerClient) -> dict[str, MissingApiKeyView | None]:
    read = validate_wire(ConfigReadResponse, await client.request("config/read", {}))
    return {model.alias: model.missing_api_key for model in read.config.models}


async def _store(
    client: AppServerClient, *, cwd: str | None
) -> SetupStoreCredentialResponse:
    return validate_wire(
        SetupStoreCredentialResponse,
        await client.request(
            "setup/store-credential",
            SetupStoreCredentialParams(
                provider="gateway", api_key="gateway-secret", cwd=cwd
            ),
        ),
    )


@pytest.fixture
def stored_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, str]]]:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.delenv("GATEWAY_TEST_KEY", raising=False)
    written: list[tuple[str, str]] = []
    monkeypatch.setattr(keyring, "get_password", lambda _service, _user: None)
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda _service, user, password: written.append((user, password)),
    )
    clear_api_key_keyring_cache()
    yield written
    clear_api_key_keyring_cache()


_GENERIC_PROVIDER = {
    "name": "custom",
    "api_base": "https://custom.example/v1",
    "api_key_env_var": "CUSTOM_TEST_KEY",
    "api_style": "openai",
    "backend": "generic",
}


@pytest.mark.parametrize(
    ("provider", "marked"),
    [
        pytest.param(_GENERIC_PROVIDER, True, id="generic"),
        pytest.param({**_GENERIC_PROVIDER, "backend": "mistral"}, False, id="mistral"),
        pytest.param(
            {**_GENERIC_PROVIDER, "api_style": "vertex-anthropic"}, False, id="vertex"
        ),
        pytest.param(
            {**_GENERIC_PROVIDER, "credential_command": ["print-token"]},
            False,
            id="credential-command",
        ),
        pytest.param(
            {**_GENERIC_PROVIDER, "api_key_env_var": ""}, False, id="no-variable"
        ),
    ],
)
def test_only_a_provider_a_typed_key_would_fix_is_marked(
    monkeypatch: pytest.MonkeyPatch, provider: dict[str, object], marked: bool
) -> None:
    monkeypatch.delenv("CUSTOM_TEST_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", lambda _service, _user: None)
    clear_api_key_keyring_cache()
    config = AgereConfigSchema.model_validate({
        "providers": [provider],
        "models": [
            {"alias": "custom-model", "name": "custom/model", "provider": "custom"}
        ],
    })

    missing = _missing_api_key(config, config.models["custom-model"])

    expected = MissingApiKeyView(provider="custom", env_var="CUSTOM_TEST_KEY")
    assert missing == (expected if marked else None)


def test_a_key_the_keyring_could_not_read_is_not_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUSTOM_TEST_KEY", raising=False)

    def _locked(_service: str, _user: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked)
    clear_api_key_keyring_cache()
    config = AgereConfigSchema.model_validate({
        "providers": [_GENERIC_PROVIDER],
        "models": [
            {"alias": "custom-model", "name": "custom/model", "provider": "custom"}
        ],
    })

    assert _missing_api_key(config, config.models["custom-model"]) is None
