"""The native tools a child Turn publishes to its ACP agent, as MCP.

The catalogue comes from the same tool definitions the Session gives its
model; a plan child reaches only read-only tools; two tools that would share
one MCP name are refused.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agere.app_server._acp_children import (
    PLAN_ALLOWED_TOOLS,
    McpCatalogError,
    build_catalog,
)
from agere_local_harness.session_api.app_server.session.models import ToolDefinition


def _definition(
    name: str,
    *,
    namespace: str | None = None,
    description: str | None = None,
    required_inputs: list[str] | None = None,
) -> ToolDefinition:
    return ToolDefinition.model_validate({
        "namespace": namespace,
        "name": name,
        "description": description or f"Runs {name}.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        "model_access": "direct",
        "required_session_input_ids": required_inputs or [],
    })


def _session_tools() -> list[ToolDefinition]:
    return [
        _definition("read_file"),
        _definition("write_file"),
        _definition("edit"),
        _definition("bash"),
        _definition("run_typescript"),
        _definition("todo"),
    ]


def test_mcp_catalog() -> None:
    """*Prepare*: The tool definitions a Session gives its model.
    *Do*: Build the catalogue of a normal child and of a plan child.
    *Assert*: The normal catalogue carries every visible tool with the same
        name, description and input schema; the plan one carries only the
        read-only tool and records why each other was left out; one MCP name
        claimed twice is refused.
    """
    normal = build_catalog(_session_tools(), plan=False)
    by_name = normal.by_name()
    assert sorted(by_name) == [
        "bash",
        "edit",
        "read_file",
        "run_typescript",
        "todo",
        "write_file",
    ]
    assert normal.excluded == ()
    read = by_name["read_file"]
    assert read.native_name == "read_file"
    assert read.description == "Runs read_file."
    assert read.input_schema["required"] == ["path"]

    plan = build_catalog(_session_tools(), plan=True)
    assert [tool.native_name for tool in plan.tools] == ["read_file"]
    reasons = {item.native_name: item.reason for item in plan.excluded}
    assert set(reasons) == {"bash", "edit", "run_typescript", "todo", "write_file"}
    assert set(reasons.values()) == {"a planning child is read-only"}
    assert PLAN_ALLOWED_TOOLS == {"read_file", "file_system.read_file"}
    scoped = build_catalog(_session_tools(), plan=True, allowed_paths=("note.txt",))
    assert scoped.tools[0].input_schema == {
        "type": "object",
        "properties": {"path": {"type": "string", "enum": ["note.txt"]}},
        "required": ["path"],
        "additionalProperties": False,
    }

    with pytest.raises(McpCatalogError, match="share the MCP name"):
        build_catalog(
            [_definition("read"), _definition("read", namespace=None)], plan=False
        )


def test_mcp_scope() -> None:
    """*Prepare*: A child's tool definitions, including one that needs a
        Session input only the root has and one in a namespace.
    *Do*: Build the catalogue.
    *Assert*: A root-only tool is left out with its reason, a namespaced tool
        gets a namespaced MCP name, and every published tool maps back to one
        native name.
    """
    definitions = [
        *_session_tools(),
        _definition("send_to_session", required_inputs=["session-1"]),
        _definition("search", namespace="web", description="Searches the web."),
    ]

    catalog = build_catalog(definitions, plan=False)

    names = {tool.name: tool.native_name for tool in catalog.tools}
    assert names["web__search"] == "web.search"
    assert names["read_file"] == "read_file"
    assert "send_to_session" not in names.values()
    excluded = {item.native_name: item.reason for item in catalog.excluded}
    assert excluded["send_to_session"] == "needs an input only the root Session has"
    assert len(set(names.values())) == len(names)


def _endpoint(plan: bool, calls: list[tuple[str, dict[str, Any]]]) -> Any:
    from agere.app_server._acp_children import McpBinding, McpEndpoint

    async def call(native_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calls.append((native_name, arguments))
        return {"content": f"ran {native_name} on {arguments.get('path')}"}

    binding = McpBinding(
        token="token-1",
        session_id="child-1",
        turn_id="turn-child-1",
        catalog=build_catalog(_session_tools(), plan=plan),
        plan=plan,
    )
    return McpEndpoint(binding=binding, call=call)


@pytest.mark.asyncio
async def test_mcp_native_read(tmp_path: Path) -> None:
    """*Prepare*: A plan child's MCP endpoint.
    *Do*: Ask it for its tools, then call ``read_file`` once, and once more
        under the same request identity, and once under the same identity
        with other arguments.
    *Assert*: Only read-only tools are published; the read reaches the native
        tool once and its result answers both identical requests; the changed
        request is refused, as is a credential from another Turn.
    """
    from agere.app_server._acp_children import McpRefused

    calls: list[tuple[str, dict[str, Any]]] = []
    endpoint = _endpoint(plan=True, calls=calls)

    listed = endpoint.tools_list(token="token-1")
    assert [tool["name"] for tool in listed] == ["read_file"]
    assert listed[0]["inputSchema"]["required"] == ["path"]

    first = await endpoint.tools_call(
        token="token-1",
        request_id="req-1",
        name="read_file",
        arguments={"path": "note.txt"},
    )
    again = await endpoint.tools_call(
        token="token-1",
        request_id="req-1",
        name="read_file",
        arguments={"path": "note.txt"},
    )
    assert first == {"content": "ran read_file on note.txt"}
    assert again == first
    assert calls == [("read_file", {"path": "note.txt"})]

    with pytest.raises(McpRefused, match="other arguments"):
        await endpoint.tools_call(
            token="token-1",
            request_id="req-1",
            name="read_file",
            arguments={"path": "other.txt"},
        )
    with pytest.raises(McpRefused, match="another Turn"):
        await endpoint.tools_call(
            token="token-2",
            request_id="req-2",
            name="read_file",
            arguments={"path": "note.txt"},
        )
    with pytest.raises(McpRefused, match="not published"):
        await endpoint.tools_call(
            token="token-1",
            request_id="req-3",
            name="write_file",
            arguments={"path": "note.txt"},
        )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_mcp_revoked() -> None:
    """*Prepare*: A child Turn's MCP endpoint that ran one call.
    *Do*: Revoke its credential, then call a tool again.
    *Assert*: The later call is refused and the native tool never runs again.
    """
    from agere.app_server._acp_children import McpRefused

    calls: list[tuple[str, dict[str, Any]]] = []
    endpoint = _endpoint(plan=True, calls=calls)
    await endpoint.tools_call(
        token="token-1",
        request_id="req-1",
        name="read_file",
        arguments={"path": "note.txt"},
    )

    endpoint.revoke()

    with pytest.raises(McpRefused, match="revoked"):
        await endpoint.tools_call(
            token="token-1",
            request_id="req-2",
            name="read_file",
            arguments={"path": "note.txt"},
        )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_mcp_call_waits_for_the_native_approval() -> None:
    """*Prepare*: A child Turn whose native tool call blocks until the host
        approves it.
    *Do*: Send one MCP ``tools/call`` while the approval is still open.
    *Assert*: The native tool has not run while the approval waits; after it
        is given, the tool runs once and the agent receives its result.
    """
    import asyncio

    from agere.app_server._acp_children import (
        ChildToolResult,
        McpBinding,
        McpEndpoint,
        child_turn_call,
    )

    approve = asyncio.Event()
    ran: list[tuple[str, dict[str, Any]]] = []

    class _ChildTurn:
        async def tool(
            self, turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
        ) -> ChildToolResult:
            await approve.wait()
            ran.append((name, arguments))
            return ChildToolResult(content="hello from the file")

    api = _ChildTurn()
    endpoint = McpEndpoint(
        binding=McpBinding(
            token="token-1",
            session_id="child-1",
            turn_id="turn-child-1",
            catalog=build_catalog(_session_tools(), plan=True),
            plan=True,
        ),
        call=child_turn_call(api, "turn-child-1"),
    )
    call = asyncio.ensure_future(
        endpoint.tools_call(
            token="token-1",
            request_id="req-1",
            name="read_file",
            arguments={"path": "note.txt"},
        )
    )
    await asyncio.sleep(0.05)
    assert not call.done()
    assert ran == []

    approve.set()
    result = await asyncio.wait_for(call, timeout=10)

    assert result == {"content": "hello from the file", "isError": False}
    assert ran == [("read_file", {"path": "note.txt"})]


@pytest.mark.asyncio
async def test_concurrent_retransmission_and_revocation() -> None:
    import asyncio

    from agere.app_server._acp_children import (
        ChildToolResult,
        McpBinding,
        McpEndpoint,
        McpRefused,
        child_turn_call,
    )

    started = asyncio.Event()
    finish = asyncio.Event()
    ids: list[str] = []

    class Child:
        async def tool(
            self, turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
        ) -> ChildToolResult:
            ids.append(call_id)
            started.set()
            await finish.wait()
            return ChildToolResult(content="ok")

    endpoint = McpEndpoint(
        McpBinding("grant", "C", "T", build_catalog(_session_tools(), plan=True), True),
        child_turn_call(Child(), "T"),
    )

    async def read_file(key: str, path: str) -> dict[str, Any]:
        return await endpoint.tools_call(
            token="grant", request_id=key, name="read_file", arguments={"path": path}
        )

    first = asyncio.create_task(read_file("one", "a"))
    await started.wait()
    duplicate = asyncio.create_task(read_file("one", "a"))
    await asyncio.sleep(0)
    with pytest.raises(McpRefused, match="other arguments"):
        await read_file("one", "b")
    finish.set()
    assert await first == await duplicate
    assert len(ids) == 1
    await read_file("two", "b")
    assert len(set(ids)) == 2
    started.clear()
    finish.clear()
    pending = asyncio.create_task(read_file("three", "c"))
    await started.wait()
    await endpoint.close()
    with pytest.raises(McpRefused, match="revoked"):
        await pending
    with pytest.raises(McpRefused):
        endpoint.tools_list(token="grant")


@pytest.mark.asyncio
async def test_expired_command_cannot_replay_a_cached_file() -> None:
    import asyncio

    from agere.app_server._acp_children import McpRefused

    calls: list[tuple[str, dict[str, Any]]] = []
    endpoint = _endpoint(True, calls)
    active = asyncio.Event()
    endpoint.can_call = active.is_set

    async def request() -> Any:
        return await endpoint.tools_call(
            token="token-1",
            request_id="r",
            name="read_file",
            arguments={"path": "note.txt"},
        )

    with pytest.raises(McpRefused, match="inactive"):
        await request()
    active.set()
    await request()
    active.clear()
    with pytest.raises(McpRefused, match="inactive"):
        await request()
    await endpoint.close()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_loopback_mcp_binds_calls_to_a_turn() -> None:
    import httpx

    from agere.app_server._acp_children._mcp_server import serve_tools

    calls: list[tuple[str, dict[str, Any]]] = []
    endpoint = _endpoint(True, calls)
    async with (
        serve_tools(endpoint) as server,
        httpx.AsyncClient(trust_env=False) as client,
    ):
        request: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {},
        }
        denied = await client.post(server.url, json=request)
        assert denied.status_code == 403
        headers = {
            "Authorization": server.headers[0].value,
            "Accept": "application/json, text/event-stream",
        }
        listed = await client.post(server.url, json=request, headers=headers)
        assert listed.status_code == 200, listed.text
        assert listed.json()["result"]["tools"][0]["name"] == "read_file"
        request.update(
            id=2,
            method="tools/call",
            params={"name": "read_file", "arguments": {"path": "note.txt"}},
        )
        for _ in range(2):
            result = await client.post(server.url, json=request, headers=headers)
            assert (
                result.json()["result"]["content"][0]["text"]
                == "ran read_file on note.txt"
            ), result.text
        assert len(calls) == 1
