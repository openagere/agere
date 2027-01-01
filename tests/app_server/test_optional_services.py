from __future__ import annotations

from pathlib import Path

import pytest

from agere.app_server._channel_host import ChannelHost
from agere.app_server._local_projects import LocalProjectStore
from agere.app_server._process_services import ProcessServices
from agere.app_server.client import AppServerClient
from agere.app_server.protocol import AppServerResponseError
from agere.app_server.transport import memory_transport_pair


@pytest.mark.asyncio
async def test_local_server_advertises_and_enforces_service_availability(
    tmp_path: Path,
) -> None:
    store = LocalProjectStore()
    linked = store.link_cloud(
        root_path=tmp_path, cloud_project_id="sample", name="Sample", owner=None
    )
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            client_side, server_side = memory_transport_pair()

            async def serve() -> None:
                await host.serve(server_side, channel_id="local")

            client = AppServerClient(client_side, run_peer=serve)
            try:
                hello = await client.request(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": "test",
                            "version": "1",
                            "entrypoint": "cli",
                        }
                    },
                )
                await client.notify("initialized", {})
                assert hello["cliAuthMechanism"] == "api_key"
                assert hello["branding"]["website"] == "https://openagere.com"
                states = hello["capabilities"]["optionalServices"]
                assert states["marketplace"] == "unavailable"
                assert states["cloud_projects"] == "disabled"
                assert "ready" not in states.values()
                for method, service in [
                    ("projects/link", "cloud_projects"),
                    ("projects/setCloud", "cloud_projects"),
                    ("projects/retireCloud", "cloud_projects"),
                    ("projectLinks/unlink", "cloud_projects"),
                    ("setup/logout", "account"),
                    ("account/read", "account"),
                    ("platformCredentials/headers", "account"),
                    ("agerebot/deliver", "remote_sessions"),
                    ("feedback/record", "feedback"),
                    ("telemetry/record", "telemetry"),
                ]:
                    with pytest.raises(AppServerResponseError) as caught:
                        params = (
                            {"rootPath": str(tmp_path)}
                            if method == "projectLinks/unlink"
                            else {}
                        )
                        await client.request(method, params)
                    assert caught.value.error.data == {
                        "service": service,
                        "state": states[service],
                    }

                assert linked in store.list_projects()
                assert "projects" in await client.request("projects/list", {})
                assert "plugins" in await client.request("plugins/local/list", {})
            finally:
                await client.close()
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_non_cli_initialize_omits_cli_auth_mechanism() -> None:
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            client_side, server_side = memory_transport_pair()

            async def serve() -> None:
                await host.serve(server_side, channel_id="local")

            client = AppServerClient(client_side, run_peer=serve)
            try:
                hello = await client.request(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": "test",
                            "version": "1",
                            "entrypoint": "desktop",
                        }
                    },
                )
                await client.notify("initialized", {})
                assert "cliAuthMechanism" not in hello
            finally:
                await client.close()
    finally:
        await services.close()
