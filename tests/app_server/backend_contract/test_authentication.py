"""Public authentication behavior through the Unified Harness session backend."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
import respx

from agere.app_server._process_services import ProcessServices
from agere.app_server.client import AppServerClient
from agere.app_server.models import TurnErrorCode
from agere.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionListParams,
    SessionListResponse,
    SessionOptions,
    SessionStartParams,
)
from agere.app_server.session import AppServerSession, AppServerTurnError
from agere.utils.api_keys import ApiKeyOrigin, ApiKeySource
from tests.app_server.backend_contract.conftest import connect_backend_contract_client


def _invalid_api_key_message(api_key_origin: ApiKeyOrigin | None = None) -> str:
    origin = f" (from {api_key_origin.describe()})" if api_key_origin else ""
    return f"Invalid API key{origin}. Please check your API key and try again."


@pytest_asyncio.fixture
async def unauthenticated_client(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> AsyncIterator[AppServerClient]:
    """A connected client for a user with no resolvable provider key."""
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_session_start_without_a_key_is_unauthorized(
    unauthenticated_client,
) -> None:
    """*Prepare*: A connected client whose provider has no resolvable key.
    *Do*: Ask for a session.
    *Assert*: A typed ``UNAUTHORIZED`` naming the provider.

    The code and the provider are what ACP reads to offer a sign-in; a
    configuration error here would send the user to edit ``config.toml``.
    ``env_key`` is what the Rust wizard persists the key under; it comes
    from the effective config, so a project-layer override is respected.
    """
    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await unauthenticated_client.request("session/start", SessionStartParams())

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.UNAUTHORIZED
    assert exc_info.value.error.data == {
        "provider": "mistral",
        "env_key": "MISTRAL_API_KEY",
    }


@pytest.mark.asyncio
async def test_session_list_without_a_key_succeeds(unauthenticated_client) -> None:
    """*Prepare*: A connected client whose provider has no resolvable key.
    *Do*: List sessions.
    *Assert*: The listing answers.

    ``agere --resume`` has to work for a signed-out user: reading what is on
    disk needs no credential, and demanding one would hide their own history.
    """
    # Do
    response = SessionListResponse.model_validate(
        await unauthenticated_client.request("session/list", SessionListParams())
    )

    # Assert
    assert response.items == []


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_provider_401_mid_turn_yields_the_legacy_message(
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A provider that answers the completion with ``401``.
    *Do*: Run a turn.
    *Assert*: The turn fails carrying the expected unauthorized error message.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=httpx.Response(401, json={"message": "Unauthorized"})
    )

    # Do
    with pytest.raises(AppServerTurnError) as exc_info:
        _ = [event async for event in backend_contract_session.act("hello")]

    # Assert
    expected = _invalid_api_key_message(
        ApiKeyOrigin(ApiKeySource.ENVIRONMENT, "MISTRAL_API_KEY")
    )
    assert expected in exc_info.value.error.message
    # Its own code, not BACKEND_ERROR: the CLI offers /retry on that one, and
    # retrying a refused key can only fail again.
    assert exc_info.value.error.code == TurnErrorCode.INVALID_API_KEY
