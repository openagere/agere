"""State one process shares between every connection it serves: a sign-in on
one connection reaches the others, and serving never writes the process
environment, which every connection and every command it starts would inherit.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
import sys

import pytest

from agere.app_server._channel_host import ChannelHost
from agere.app_server._process_services import ProcessServices
from agere.app_server.client import AppServerClient
from agere.app_server.protocol import AppServerResponseError, Notification
from agere.app_server.transport import memory_transport_pair
from agere.utils.api_keys import resolve_api_key

_ENVIRONMENT_EVENTS = frozenset({"os.putenv", "os.unsetenv"})
# The writes seen while ``_environment_writes`` records; ``None`` otherwise.
_recorded: list[str] | None = None
_hook_installed = False


def _audit(event: str, args: tuple[object, ...]) -> None:
    if _recorded is not None and event in _ENVIRONMENT_EVENTS:
        _recorded.append(f"{event} {args[0]!r}")


@contextmanager
def _environment_writes() -> Iterator[list[str]]:
    """Every ``os.environ`` write (``os.putenv`` / ``os.unsetenv``) in the block."""
    global _recorded, _hook_installed
    if not _hook_installed:
        # Audit hooks cannot be removed: one per process, idle unless recording.
        sys.addaudithook(_audit)
        _hook_installed = True
    writes: list[str] = []
    _recorded = writes
    try:
        yield writes
    finally:
        _recorded = None


async def _connect(host: ChannelHost, channel_id: str) -> AppServerClient:
    client_side, server_side = memory_transport_pair()

    async def serve() -> None:
        await host.serve(server_side, channel_id=channel_id)

    client = AppServerClient(client_side, run_peer=serve)
    await client.request(
        "initialize",
        {
            "clientInfo": {
                "name": "process-wide-state-test",
                "version": "1",
                "entrypoint": "cli",
            }
        },
    )
    await client.notify("initialized", {})
    return client


async def _next_config_changed(incoming: AsyncIterator[object]) -> Notification:
    async def wait() -> Notification:
        async for message in incoming:
            if isinstance(message, Notification) and message.method == "config/changed":
                return message
        raise AssertionError("Connection closed before config/changed")

    return await asyncio.wait_for(wait(), timeout=5)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_serving_never_writes_the_process_environment(tmp_path: Path) -> None:
    pytest.importorskip("agere_local_harness.agere")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            with _environment_writes() as writes:
                client = await _connect(host, "1")
                try:
                    stored = await client.request(
                        "setup/store-credential",
                        {"provider": "fake", "apiKey": "signed-in-key"},
                    )
                    started = await client.request(
                        "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
                    )
                    await client.request(
                        "session/stop", {"sessionId": started["state"]["session"]["id"]}
                    )
                finally:
                    await client.close()
    finally:
        await services.close()

    assert stored["outcome"] in {"completed", "save_error"}
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_sign_in_on_one_connection_reaches_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TEST_FAKE_API_KEY")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            signing_in = await _connect(host, "1")
            other = await _connect(host, "2")
            incoming = other.incoming()
            try:
                await other.request("config/subscribe", {})

                await signing_in.request(
                    "setup/store-credential",
                    {"provider": "fake", "apiKey": "signed-in-key"},
                )

                await _next_config_changed(incoming)
                assert resolve_api_key("TEST_FAKE_API_KEY") == "signed-in-key"
            finally:
                await incoming.aclose()
                await other.close()
                await signing_in.close()
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_key_loaded_on_one_connection_reaches_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``setup/load-credential`` (a key another process stored) announces it."""
    monkeypatch.delenv("TEST_FAKE_API_KEY")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            loading = await _connect(host, "1")
            other = await _connect(host, "2")
            incoming = other.incoming()
            try:
                await other.request("config/subscribe", {})

                loaded = await loading.request(
                    "setup/load-credential",
                    {"provider": "fake", "apiKey": "loaded-key"},
                )

                assert loaded["outcome"] == "completed"
                await _next_config_changed(incoming)
                assert resolve_api_key("TEST_FAKE_API_KEY") == "loaded-key"
            finally:
                await incoming.aclose()
                await other.close()
                await loading.close()
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_unavailable_logout_preserves_a_configured_provider_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            client = await _connect(host, "1")
            try:
                with pytest.raises(AppServerResponseError) as caught:
                    await client.request("setup/logout", {})
                assert caught.value.error.data == {
                    "service": "account",
                    "state": "unavailable",
                }
                assert resolve_api_key("DEEPSEEK_API_KEY") == "test-key"
            finally:
                await client.close()
    finally:
        await services.close()
