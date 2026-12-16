"""Session-less ``setup/status`` and ``setup/submit-choices`` wire tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import tomllib

import keyring
import pytest
import tomli_w

from agere.app_server._model import validate_wire
from agere.app_server._process_services import ProcessServices
from agere.app_server.client import AppServerClient
from agere.app_server.protocol import (
    SERVER_METHODS,
    AppServerResponseError,
    ProtocolErrorCode,
    SetupStatusParams,
    SetupStatusResponse,
    SetupSubmitChoicesParams,
    SetupSubmitChoicesResponse,
)
from agere.app_server.provider_auth import ProviderCredentialSourceKind
from agere.core.config import load_dotenv_values
from agere.core.paths import GLOBAL_ENV_FILE
from agere.utils.api_keys import process_keyring_reads
from agere.utils.keyring import clear_api_key_keyring_cache
from tests.app_server._helpers import setup_client
from tests.conftest import get_base_config
from tests.stubs.slow_keyring import SlowKeyring


async def _status(client: AppServerClient) -> SetupStatusResponse:
    return validate_wire(
        SetupStatusResponse, await client.request("setup/status", SetupStatusParams())
    )


@pytest.mark.asyncio
async def test_setup_status_has_api_key_true_from_keyring_only(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.has_api_key is True


@pytest.mark.asyncio
async def test_setup_status_waits_for_a_cold_keyring_read_off_the_loop(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: the key lives only in a keyring the loop leaves to a thread.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    clear_api_key_keyring_cache()
    SlowKeyring("MISTRAL_API_KEY", "keyring-key", delay_s=0.2).install(monkeypatch)

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        client, client_transport, server_transport = await setup_client(
            process_services=process_services
        )
        try:
            response = await _status(client)
        finally:
            await client_transport.close()
            await server_transport.close()
            clear_api_key_keyring_cache()

    # Assert: a cold cache never reads as a missing key.
    assert response.has_api_key is True


@pytest.fixture
def restore_env_value_origins() -> Iterator[None]:
    import agere.core.config.agere_schema as agere_schema

    snapshot = dict(agere_schema._ENV_VALUE_ORIGINS)
    yield
    agere_schema._ENV_VALUE_ORIGINS.clear()
    agere_schema._ENV_VALUE_ORIGINS.update(snapshot)


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_env_value_origins")
async def test_setup_status_reports_a_shell_key_over_a_different_env_file_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """The shell key wins over ``.env``: a key setup saves would be shadowed."""
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=file-key\n")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    load_dotenv_values(GLOBAL_ENV_FILE.path)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.active_credential_source is ProviderCredentialSourceKind.PROCESS_ENV


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_env_value_origins")
async def test_setup_status_reports_a_key_loaded_from_the_env_file(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=file-key\n")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    load_dotenv_values(GLOBAL_ENV_FILE.path)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    assert (
        response.active_credential_source
        is ProviderCredentialSourceKind.AGERE_HOME_ENV_FILE
    )


def _write_console_base_url(config_dir: Path, console_base_url: str) -> str:
    config_file = config_dir / "config.toml"
    base = tomllib.loads(config_file.read_text(encoding="utf-8"))
    base["console_base_url"] = console_base_url
    content = tomli_w.dumps(base)
    config_file.write_text(content, encoding="utf-8")
    return content


@pytest.mark.asyncio
async def test_setup_submit_choices_persists_theme_without_changing_providers(
    config_dir: Path, process_services: ProcessServices
) -> None:
    path = config_dir / "config.toml"
    providers = tomllib.loads(path.read_text(encoding="utf-8"))["providers"]
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices", SetupSubmitChoicesParams(theme="dark")
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads(path.read_text(encoding="utf-8"))
    assert persisted["providers"] == providers
    assert persisted["theme"] == "dark"


@pytest.mark.asyncio
async def test_setup_status_seeds_the_named_provider_not_the_active_one(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """The failed session's handshake names the provider on ``setup/status``.

    The wizard must seed for the provider that actually lacks a key (an
    ``--agent`` run's config layering can differ from the active provider),
    resolved through the runtime's own ``_named_provider`` path.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = validate_wire(
            SetupStatusResponse,
            await client.request(
                "setup/status", SetupStatusParams(provider="llamacpp")
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.provider.name == "llamacpp"
    assert response.provider.api_base == "http://127.0.0.1:8080/v1"
    assert response.supports_browser_sign_in is False


@pytest.mark.asyncio
async def test_setup_status_rejects_an_unknown_named_provider(
    process_services: ProcessServices,
) -> None:
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request(
                "setup/status", SetupStatusParams(provider="no-such-provider")
            )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_server_without_setup_methods_answers_method_not_found(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    """The old-server half of the ``setup/*`` version skew (ADR 0014).

    ``setup/*`` is additive: an old server never advertised the methods, so a
    newer client's request dies as a typed method-not-found error and nothing
    is written. The client surfaces that as setup-unavailable; it never falls
    back to writing credentials locally.
    """
    monkeypatch.setattr(
        "agere.app_server.server.SERVER_METHODS",
        tuple(method for method in SERVER_METHODS if not method.startswith("setup/")),
    )
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/status", SetupStatusParams())
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.METHOD_NOT_FOUND
    assert tomllib.loads((config_dir / "config.toml").read_text()) == get_base_config()
