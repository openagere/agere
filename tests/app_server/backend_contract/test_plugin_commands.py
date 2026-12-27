"""Plugin commands on a real session, with and without a skill."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import shutil
import sys

import httpx
import pytest
import respx

from agere.app_server._process_services import ProcessServices
from agere.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    RuntimeReadResponse,
    SessionOptions,
)
from agere.core.paths import AGERE_HOME
from agere.user_content import UserDisplayContent
from tests.app_server.backend_contract._background_processes import (
    open_auto_approved_session,
)
from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_host,
    wait_for_background_integrations,
)
from tests.stubs import fake_mcp_app_server


def _install(name: str = "reports") -> Path:
    root = AGERE_HOME.path / "plugins" / name
    commands = root / "commands"
    commands.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "extensions": {
                "ai.agere.app": {
                    "schemaVersion": 1,
                    "commands": ["commands/report.json"],
                }
            },
        }),
        encoding="utf8",
    )
    (commands / "report.json").write_text(
        json.dumps({
            "name": "report",
            "description": "Run reports",
            "action": {"type": "view", "title": "Reports", "body": "Available reports"},
            "subcommands": [
                {
                    "name": "weekly",
                    "description": "Weekly report",
                    "action": {
                        "type": "prompt",
                        "text": "Summarize the last seven days.",
                    },
                },
                {
                    "name": "bad",
                    "description": "Bad reference",
                    "action": {"type": "skill", "name": "missing"},
                },
            ],
        }),
        encoding="utf8",
    )
    return root


@pytest.mark.asyncio
@pytest.mark.both_paths
async def test_command_only_plugin(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    root = _install()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Done")
    )
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        snapshot = RuntimeReadResponse.model_validate(
            await connection.client.request(
                "runtime/read", {"sessionId": session.session_id}
            )
        )
        rows = [
            row for row in snapshot.runtime.plugin_commands if row.plugin == "reports"
        ]
        assert [r.name for r in rows] == ["report", "report weekly"]
        catalog = await connection.client.request(
            "plugin_catalog/read", {"sessionId": session.session_id}
        )
        entry = next(
            item for item in catalog["plugins"]["plugins"] if item["name"] == "reports"
        )
        # Details list declarations, even if a referenced skill is unavailable.
        assert [c["name"] for c in entry["components"] if c["kind"] == "command"] == [
            "report",
            "report weekly",
            "report bad",
        ]
        info = await connection.client.request(
            "plugin/info", {"sessionId": session.session_id}
        )
        assert all(c["kind"] != "command" for c in info["info"]["components"])
        params = {
            "sessionId": session.session_id,
            "plugin": "reports",
            "name": "report",
            "text": "/report",
            "revision": rows[0].revision,
        }
        result = await connection.client.request("plugin/command", params)
        assert result["title"] == "Reports" and result["body"] == "Available reports"
        assert result["status"] == "success" and result["executionId"]
        with pytest.raises(AppServerResponseError, match="changed"):
            await connection.client.request(
                "plugin/command", {**params, "kind": "tool"}
            )
        with pytest.raises(AppServerResponseError):
            await connection.client.request(
                "plugin/command", {**params, "text": "/report unknown"}
            )
        with pytest.raises(AppServerResponseError):
            await connection.client.request(
                "plugin/command", {**params, "revision": "wrong"}
            )
        with pytest.raises(AppServerResponseError, match="changed"):
            await connection.client.request(
                "plugin/command",
                {
                    **params,
                    "name": "report weekly",
                    "text": "/report weekly",
                    "kind": "tool",
                },
            )
        marker = UserDisplayContent(
            version="1",
            host="agere",
            content=[
                {
                    "type": "agere.plugin_command",
                    "name": "report weekly",
                    "plugin": "reports",
                    "revision": rows[1].revision,
                }
            ],
        )
        _ = [
            event
            async for event in session.act(
                "/report weekly repo", user_display_content=marker
            )
        ]
        assert (
            b"Summarize the last seven days."
            in backend_contract_mistral_api.calls.last.request.content
        )
        definition = root / "commands/report.json"
        data = json.loads(definition.read_text(encoding="utf8"))
        data["action"]["body"] = "Updated reports"
        data["subcommands"] = data["subcommands"][1:]
        definition.write_text(json.dumps(data), encoding="utf8")
        await session.resources.plugins.reload()
        refreshed = RuntimeReadResponse.model_validate(
            await connection.client.request(
                "runtime/read", {"sessionId": session.session_id}
            )
        )
        revision = next(
            r.revision for r in refreshed.runtime.plugin_commands if r.name == "report"
        )
        assert [
            (row.name, row.grouped)
            for row in refreshed.runtime.plugin_commands
            if row.plugin == "reports"
        ] == [("report", False)]
        assert revision != rows[0].revision
        with pytest.raises(AppServerResponseError):
            await connection.client.request("plugin/command", params)
        params["revision"] = revision
        updated = await connection.client.request("plugin/command", params)
        assert updated["body"] == "Updated reports"
        _install("other")
        await session.resources.plugins.reload()
        current = await connection.client.request(
            "runtime/read", {"sessionId": session.session_id}
        )
        assert any(
            c["name"] == "report" and c["kind"] == "conflict"
            for c in current["runtime"]["pluginCommands"]
        )
        with pytest.raises(AppServerResponseError):
            await connection.client.request("plugin/command", params)
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.both_paths
@pytest.mark.timeout(45)
@pytest.mark.parametrize("allowed", [False, True])
async def test_command_workflow_uses_own_mcp_server(
    allowed: bool,
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    root = _install()
    log = tmp_path / "calls.jsonl"
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                "charts": {
                    "type": "stdio",
                    "command": "uv",
                    "args": [
                        "run",
                        "--offline",
                        "--no-project",
                        "--python",
                        sys.executable,
                        "python",
                        fake_mcp_app_server.__file__,
                        str(log),
                    ],
                }
            },
        }),
        encoding="utf8",
    )
    step = {
        "type": "tool",
        "tool": "peek",
        "server": "charts",
        "arguments": {"series": [1]},
    }
    (root / "commands" / "report.json").write_text(
        json.dumps({
            "name": "report",
            "description": "Report",
            "action": {"type": "workflow", "steps": [step, {**step, "tool": "show"}]},
            "subcommands": [
                {"name": "peek", "description": "Peek", "action": step},
                {
                    "name": "broken",
                    "description": "Missing second tool",
                    "action": {
                        "type": "workflow",
                        "steps": [step, {**step, "tool": "missing"}, step],
                    },
                },
                {
                    "name": "foreign",
                    "description": "Foreign",
                    "action": {**step, "server": "other"},
                },
            ],
        }),
        encoding="utf8",
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=allowed),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.open_session()
    try:
        await session.resources.runtime.wait_until_ready()
        await wait_for_background_integrations()
        current = await connection.client.request(
            "runtime/read", {"sessionId": session.session_id}
        )
        command = next(
            c for c in current["runtime"]["pluginCommands"] if c["name"] == "report"
        )
        params = {
            "sessionId": session.session_id,
            "plugin": "reports",
            "name": "report",
            "revision": command["revision"],
            "text": "/report",
            "idempotencyKey": "workflow-1",
        }
        with pytest.raises(AppServerResponseError):
            await connection.client.request(
                "plugin/command",
                {
                    **params,
                    "name": "report foreign",
                    "text": "/report foreign",
                    "idempotencyKey": "foreign",
                },
            )
        with pytest.raises(AppServerResponseError):
            await connection.client.request(
                "plugin/command",
                {
                    **params,
                    "name": "report peek",
                    "text": '/report peek {"series":[]}',
                    "idempotencyKey": "override",
                },
            )
        assert not log.exists()
        if not allowed:
            with pytest.raises(AppServerResponseError) as refusal:
                await connection.client.request("plugin/command", params)
            assert "denied" in str(refusal.value)
            assert refusal.value.error.data == {"code": "mcp_app_tool_denied"}
            with pytest.raises(AppServerResponseError) as replay:
                await connection.client.request("plugin/command", params)
            assert replay.value.error == refusal.value.error
            assert not log.exists()
            return
        stream = session.resources.shell.run(
            "uv run --no-project --offline python -c 'import time; time.sleep(1)'"
        )
        await anext(stream)
        try:
            with pytest.raises(AppServerResponseError, match="idle"):
                await connection.client.request("plugin/command", params)
            assert not log.exists()
        finally:
            _ = [event async for event in stream]
        result = await connection.client.request("plugin/command", params)
        assert result["status"] == "success"
        assert await connection.client.request("plugin/command", params) == result
        with pytest.raises(AppServerResponseError, match="idempotency"):
            await connection.client.request(
                "plugin/command",
                {**params, "name": "report peek", "text": "/report peek"},
            )
        assert "drawn" in result["body"]
        assert [
            json.loads(line)["name"]
            for line in log.read_text(encoding="utf8").splitlines()
        ] == ["peek", "show"]
        broken = {
            **params,
            "name": "report broken",
            "text": "/report broken",
            "idempotencyKey": "workflow-2",
        }
        failure = await connection.client.request("plugin/command", broken)
        assert failure["status"] == "partial_failure"
        assert [s["status"] for s in failure["steps"]] == [
            "success",
            "failed",
            "skipped",
        ]
        assert "missing" in failure["error"]["message"]
        assert await connection.client.request("plugin/command", broken) == failure
        assert len(log.read_text(encoding="utf8").splitlines()) == 3
        definition = root / "commands/report.json"
        definition.write_text(
            definition.read_text(encoding="utf8").replace("Report", "Updated report"),
            encoding="utf8",
        )
        await session.resources.plugins.reload()
        assert await connection.client.request("plugin/command", params) == result
        with pytest.raises(AppServerResponseError, match="changed"):
            await connection.client.request(
                "plugin/command", {**params, "idempotencyKey": "fresh"}
            )
        assert len(log.read_text(encoding="utf8").splitlines()) == 3
        assert not backend_contract_mistral_api.called
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_command_catalog_limit_reports_each_omitted_group(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    process_services: ProcessServices,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agere.app_server.plugin_commands import _catalog

    _install()
    monkeypatch.setattr(_catalog, "_MAX_ROWS", 1)
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        snapshot = RuntimeReadResponse.model_validate(
            await connection.client.request(
                "runtime/read", {"sessionId": session.session_id}
            )
        )
        assert not snapshot.runtime.plugin_commands
        assert any(
            issue.code == "plugin.command.limit"
            and "/report" in issue.message
            and "reports" in issue.message
            for issue in snapshot.runtime.issues
        )
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.both_paths
async def test_first_skill_alias_keeps_public_preview_literal(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    shutil.copytree(
        Path(__file__).resolve().parents[3] / "docs/plugin-commands/example/repo-kit",
        AGERE_HOME.path / "plugins/repo-kit",
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Done")
    )
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        params = {"sessionId": session.session_id}
        current = await connection.client.request("runtime/read", params)
        row = next(
            c
            for c in current["runtime"]["pluginCommands"]
            if c["name"] == "git summary"
        )
        marker = UserDisplayContent(
            version="1",
            host="agere",
            content=[
                {
                    "type": "agere.plugin_command",
                    **{k: row[k] for k in ("name", "plugin", "revision", "kind")},
                }
            ],
        )
        _ = [
            event
            async for event in session.act("/git summary", user_display_content=marker)
        ]
        state = await connection.client.request("session/read", params)
        assert state["state"]["session"]["preview"] == "/git summary"
    finally:
        await connection.host.close()
