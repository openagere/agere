from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from pydantic import JsonValue, ValidationError
import pytest

from agere.app_server._mcp_apps import (
    MCP_APP_FIELD,
    McpApp,
    SessionMcpApps,
    recorded_mcp_apps,
)
from agere.app_server._session_data_store import SessionDataStore
from agere.app_server.models import (
    EffectCallDisplay,
    GenericEffectDetail,
    McpAppReference,
    McpServerAppReference,
    PluginMcpAppReference,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    RunningEffectState,
)
from agere.app_server.protocol import McpAppPluginSource
from agere_local_harness.agere import (
    MCP_DISCOVERY_PENDING,
    MCPRouteSnapshot,
    MCPSourceState,
)
from agere_local_harness.agere._mcp_models import (
    MCPAuthorizationRef,
    MCPRemoteToolDescriptor,
    ResolvedMCPServerConfig,
)
from agere_local_harness.agere._mcp_naming import build_route_snapshot

_TOOL = "connector_charts.show_chart"
_APP = McpAppReference(
    resource_uri="ui://charts/chart",
    connector_id="charts-id",
    connector_name="charts",
    connector_display_name="Charts",
)


def _call(entry_id: str) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=entry_id,
        session_id="session-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title=_TOOL,
        detail=GenericEffectDetail(
            tool_name=_TOOL,
            display=EffectCallDisplay(
                summary=_TOOL, verb="Running", message=_TOOL, status_text=_TOOL
            ),
        ),
        state=RunningEffectState(),
    )


def _app_of(apps: SessionMcpApps, entry_id: str) -> McpApp | None:
    [entry] = apps.apply([_call(entry_id)])
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, GenericEffectDetail)
    return entry.detail.mcp_app


_PLUGIN_APP = PluginMcpAppReference(
    kind="plugin",
    resource_uri="ui://charts/chart",
    plugin_name="chart-kit",
    server="charts",
)


def _plugin_snapshot(meta: JsonValue) -> MCPRouteSnapshot:
    server = ResolvedMCPServerConfig(
        name="charts",
        transport="stdio",
        command="charts-mcp",
        authorization=MCPAuthorizationRef("charts", "fingerprint", "none", "rev-1"),
    )
    return build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[(server, (MCPRemoteToolDescriptor("show_chart", meta=meta),))],
        sources=(),
    )


def _plugin_source_of(server_name: str) -> McpAppPluginSource | None:
    if server_name != "charts":
        return None
    return McpAppPluginSource(plugin_name="chart-kit", plugin_root="/plugins/chart-kit")


def _app_of_tool(apps: SessionMcpApps, entry_id: str, tool: str) -> object:
    call = _call(entry_id)
    assert isinstance(call.detail, GenericEffectDetail)
    call = call.model_copy(
        update={"detail": call.detail.model_copy(update={"tool_name": tool})}
    )
    [entry] = apps.apply([call])
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, GenericEffectDetail)
    return entry.detail.mcp_app


def test_a_call_shown_before_its_servers_discovery_gets_its_app_after() -> None:
    """*Prepare*: A reopened session whose MCP server is not discovered yet
      (no cached tools), so it has no routes.
    *Do*: Show an earlier call to its app tool, then once discovery lands.
    *Assert*: The call gets its app: "no app" is not kept while pending.
    """
    # Prepare
    apps = SessionMcpApps()
    pending = MCPSourceState(
        name="charts", status="unavailable", error=MCP_DISCOVERY_PENDING
    )
    discovered = _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}})

    # Do
    apps.update_mcp_routes(
        replace(discovered, groups=(), routes={}, tools=(), sources=(pending,)),
        _plugin_source_of,
    )
    before = _app_of_tool(apps, "effect-1", "mcp_charts.show_chart")
    apps.update_mcp_routes(discovered, _plugin_source_of)
    after = _app_of_tool(apps, "effect-1", "mcp_charts.show_chart")

    # Assert
    assert (before, after) == (None, _PLUGIN_APP)


@pytest.mark.parametrize(
    "meta",
    [None, {"ui": {"resourceUri": "ui://charts/chart", "visibility": ["model"]}}],
    ids=["no-ui", "model-only"],
)
def test_a_plugin_tool_without_an_app_for_its_calls_names_none(meta: JsonValue) -> None:
    # Prepare
    apps = SessionMcpApps()

    # Do
    apps.update_mcp_routes(_plugin_snapshot(meta), _plugin_source_of)

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_a_server_no_plugin_owns_names_no_app() -> None:
    # Prepare
    apps = SessionMcpApps()

    # Do
    apps.update_mcp_routes(
        _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}}),
        lambda _server: None,
    )

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_an_app_only_tool_names_no_app_for_a_call_the_model_cannot_make() -> None:
    """An app-only tool has no route, so no model call shows its app."""
    # Prepare
    apps = SessionMcpApps()

    # Do
    apps.update_mcp_routes(
        _plugin_snapshot({
            "ui": {"resourceUri": "ui://charts/chart", "visibility": ["app"]}
        }),
        _plugin_source_of,
    )

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_a_tool_hidden_from_its_app_names_none_even_with_a_resource() -> None:
    """The Harness reads visibility: a routed tool its app may not see shows none."""
    # Prepare
    apps = SessionMcpApps()
    snapshot = _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}})
    [group] = snapshot.groups
    hidden = replace(group.tools[0], app_visible=False)
    snapshot = replace(snapshot, groups=(replace(group, tools=(hidden,)),))

    # Do
    apps.update_mcp_routes(snapshot, _plugin_source_of)

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_an_old_connector_reference_without_a_kind_still_reads() -> None:
    """History an older server wrote has connector apps without ``kind``."""
    detail = GenericEffectDetail.model_validate({
        "toolName": _TOOL,
        "display": {"summary": "s", "verb": "v", "message": "m", "statusText": "t"},
        "mcpApp": {
            "resourceUri": "ui://charts/chart",
            "connectorId": "charts-id",
            "connectorName": "charts",
            "connectorDisplayName": "Charts",
        },
    })

    assert detail.mcp_app == _APP
    assert _APP.model_dump(mode="json", by_alias=True)["kind"] == "connector"


def test_a_plugin_reference_without_a_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="mcpApp"):
        GenericEffectDetail.model_validate({
            "toolName": _TOOL,
            "display": {"summary": "s", "verb": "v", "message": "m", "statusText": "t"},
            "mcpApp": {
                "resourceUri": "ui://charts/chart",
                "pluginName": "chart-kit",
                "server": "charts",
            },
        })


_CONNECTOR_APP = {
    "resourceUri": "ui://charts/chart",
    "connectorId": "charts-id",
    "connectorName": "charts",
    "connectorDisplayName": "Charts",
}


@pytest.mark.parametrize(
    ("mcp_app", "expected"),
    [
        pytest.param(_CONNECTOR_APP, McpAppReference, id="connector-without-kind"),
        pytest.param(
            {
                "kind": "plugin",
                "resourceUri": "ui://acme/app",
                "pluginName": "acme",
                "server": "acme-mcp",
            },
            PluginMcpAppReference,
            id="plugin",
        ),
        pytest.param(
            {"kind": "mcp_server", "resourceUri": "ui://tools/app", "server": "tools"},
            McpServerAppReference,
            id="mcp-server",
        ),
        pytest.param(_CONNECTOR_APP | {"kind": "widget"}, None, id="unknown-kind"),
    ],
)
def test_an_effect_reads_its_app_by_kind(
    mcp_app: dict[str, str], expected: type | None
) -> None:
    """An app without ``kind`` is a connector's, as older servers sent it."""
    detail = {
        "toolName": _TOOL,
        "display": {
            "summary": _TOOL,
            "verb": "Running",
            "message": _TOOL,
            "statusText": _TOOL,
        },
        "mcpApp": mcp_app,
    }

    if expected is None:
        with pytest.raises(ValidationError):
            GenericEffectDetail.model_validate(detail)
        return
    assert type(GenericEffectDetail.model_validate(detail).mcp_app) is expected


def _recording_apps(store: SessionDataStore) -> SessionMcpApps:
    async def record(session_id: str, tool_call_id: str, value: JsonValue) -> None:
        await store.append_tool_call(session_id, tool_call_id, {MCP_APP_FIELD: value})

    return SessionMcpApps(record=record)


async def _reopened(store: SessionDataStore) -> SessionMcpApps:
    apps = _recording_apps(store)
    apps.restore(
        recorded_mcp_apps(
            await asyncio.to_thread(store.read_tool_calls, session_id="session-1")
        )
    )
    return apps


@pytest.mark.asyncio
async def test_a_call_reissued_with_another_tool_does_not_take_the_old_app(
    tmp_path: Path,
) -> None:
    """*Prepare*: A store recording the plugin app of ``effect-1``.
    *Do*: Reopen it and show ``effect-1`` calling another tool, as a rewind
      that reissued the ID does.
    *Assert*: The call shows no app: its record is another call's.
    """
    # Prepare
    store = SessionDataStore(tmp_path / "session-1")
    apps = _recording_apps(store)
    apps.update_mcp_routes(
        _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}}),
        _plugin_source_of,
    )
    _app_of_tool(apps, "effect-1", "mcp_charts.show_chart")
    await apps.flush()

    # Do
    reopened = await _reopened(store)

    # Assert
    assert _app_of_tool(reopened, "effect-1", "mcp_charts.other") is None


@pytest.mark.asyncio
async def test_a_record_this_build_cannot_read_shows_no_app(tmp_path: Path) -> None:
    """*Prepare*: A store whose records hold an app kind a newer build added,
      a record with no tool, and one readable record.
    *Do*: Reopen it.
    *Assert*: Only the readable record shows its app; the others are skipped,
      not an error.
    """
    # Prepare
    store = SessionDataStore(tmp_path / "session-1")
    await store.append_tool_call(
        "session-1",
        "1",
        {MCP_APP_FIELD: {"tool_name": _TOOL, "app": {"kind": "future"}}},
    )
    await store.append_tool_call(
        "session-1", "2", {MCP_APP_FIELD: {"app": _APP.model_dump(mode="json")}}
    )
    await store.append_tool_call(
        "session-1",
        "3",
        {MCP_APP_FIELD: {"tool_name": _TOOL, "app": _APP.model_dump(mode="json")}},
    )

    # Do
    reopened = await _reopened(store)

    # Assert
    assert [_app_of(reopened, f"effect-{n}") for n in (1, 2, 3)] == [None, None, _APP]


@pytest.mark.asyncio
async def test_a_recorded_app_wins_over_the_routes_of_a_reopen(tmp_path: Path) -> None:
    """*Prepare*: A store recording the plugin app of ``effect-1``, and a
      reopened session whose routes now give that tool another app.
    *Do*: Show ``effect-1`` and a new call ``effect-2`` to the same tool.
    *Assert*: ``effect-1`` keeps the app it was first shown with; the new call
      takes the routes' app.
    """
    # Prepare
    store = SessionDataStore(tmp_path / "session-1")
    apps = _recording_apps(store)
    apps.update_mcp_routes(
        _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}}),
        _plugin_source_of,
    )
    _app_of_tool(apps, "effect-1", "mcp_charts.show_chart")
    await apps.flush()
    reopened = await _reopened(store)
    reopened.update_mcp_routes(
        _plugin_snapshot({"ui": {"resourceUri": "ui://charts/v2"}}), _plugin_source_of
    )

    # Do
    shown = (
        _app_of_tool(reopened, "effect-1", "mcp_charts.show_chart"),
        _app_of_tool(reopened, "effect-2", "mcp_charts.show_chart"),
    )

    # Assert
    assert shown == (
        _PLUGIN_APP,
        _PLUGIN_APP.model_copy(update={"resource_uri": "ui://charts/v2"}),
    )
