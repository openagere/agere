from __future__ import annotations

import httpx2
import pytest

from agere import __version__
from agere.utils.http import (
    MCP_CLIENT_NAME,
    AgereAsyncHTTPClient,
    get_server_url_from_api_base,
    get_user_agent,
    with_user_agent,
)


def test_agere_and_the_harness_send_mcp_servers_one_client_name() -> None:
    """*Prepare*: The combined install, where the Harness ships in `agere`.
    *Do*: Read the MCP client name of agere and the one the Harness sends.
    *Assert*: They match, so a server sees one client whichever opens the session.
        Versions are not compared: the Harness reads the installed dist-info,
        stale in a venv not synced since the last version bump. Each tree's wire
        tests check the version it sends.
    """
    # Prepare
    from agere_local_harness.agere import _mcp_transport

    # Do
    harness_name, _ = _mcp_transport._agere_distribution()

    # Assert
    assert MCP_CLIENT_NAME == harness_name


@pytest.mark.parametrize(
    ("api_base", "expected"),
    [
        ("https://api.mistral.ai/v1", "https://api.mistral.ai"),
        ("https://on-prem.example.com/v1", "https://on-prem.example.com"),
        ("http://localhost:8080/v2", "http://localhost:8080"),
        ("not-a-url", None),
        ("ftp://example.com/v1", None),
    ],
)
def test_get_server_url_from_api_base(api_base: str, expected: str | None) -> None:
    assert get_server_url_from_api_base(api_base) == expected


@pytest.mark.parametrize(
    ("backend", "expected"),
    [("generic", f"Agere/{__version__}"), (None, f"Agere/{__version__}")],
)
def test_get_user_agent(backend: str | None, expected: str) -> None:
    assert get_user_agent(backend) == expected


def test_with_user_agent_adds_ageres_user_agent() -> None:
    assert with_user_agent({"X-Team": "a"}, "generic") == {
        "X-Team": "a",
        "user-agent": f"Agere/{__version__}",
    }


def test_with_user_agent_keeps_the_users_own_user_agent() -> None:
    assert with_user_agent({"User-Agent": "custom"}, "generic") == {
        "User-Agent": "custom"
    }


@pytest.mark.asyncio
async def test_a_brotli_encoded_response_decodes() -> None:
    """*Prepare*: A server answering with a brotli-encoded body.
    *Do*: Read it through the Agere HTTP client.
    *Assert*: The body decodes. HTTPX2 needs brotli>=1.2, and raises a TypeError
    on the older brotli some environments, like conda, ship.
    """
    # Prepare
    body = b'\x8b\x05\x80{"ok": true}\x03'

    def reply(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-encoding": "br"}, content=body)

    async with AgereAsyncHTTPClient(transport=httpx2.MockTransport(reply)) as client:
        # Do
        response = await client.get("https://provider.example")

    # Assert
    assert response.json() == {"ok": True}


@pytest.mark.asyncio
async def test_the_sdk_client_resolves_the_sdks_default_timeout() -> None:
    """*Prepare*: The client Agere gives the Mistral SDK, with a 5-second timeout.
    *Do*: Build a request the way the SDK does without ``timeout_ms``.
    *Assert*: The request carries the client's timeout, not the SDK's HTTPX2
    ``USE_CLIENT_DEFAULT`` sentinel, which an HTTPX client would store as is.
    """
    # Prepare
    async with AgereAsyncHTTPClient(timeout=5.0) as client:
        # Do
        request = client.build_request(
            "GET", "https://provider.example", timeout=httpx2.USE_CLIENT_DEFAULT
        )

    # Assert
    assert request.extensions["timeout"] == {
        "connect": 5.0,
        "read": 5.0,
        "write": 5.0,
        "pool": 5.0,
    }
