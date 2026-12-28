"""One authenticated loopback MCP listener owned by an external turn."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager, contextmanager
import json
import secrets
import socket
from typing import Any

from acp import schema
from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
import uvicorn

from agere.app_server._acp_children._mcp_binding import McpEndpoint, McpRefused


class _LoopbackServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        # The app server owns the process signals, even with several children.
        yield


def _application(endpoint: McpEndpoint) -> ASGIApp:
    credential = endpoint.binding.token

    async def tools(
        _context: ServerRequestContext[dict[str, Any]],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool.model_validate(item)
                for item in endpoint.tools_list(token=credential)
            ]
        )

    async def call(
        context: ServerRequestContext[dict[str, Any]],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            if context.request_id is None:
                raise McpRefused("Missing request identity")
            result = await endpoint.tools_call(
                token=credential,
                request_id=json.dumps(context.request_id),
                name=params.name,
                arguments=params.arguments or {},
            )
            if result.get("isError") or not isinstance(result.get("content"), str):
                raise McpRefused("Result not available")
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=result["content"])]
            )
        except Exception:
            # Do not forward native errors containing host paths or arguments.
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text="Tool unavailable for this request"
                    )
                ],
                is_error=True,
            )

    server = Server[dict[str, Any]]("agere", on_list_tools=tools, on_call_tool=call)
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=65536
    )
    expected = f"Bearer {credential}".encode()

    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if b"origin" in headers or not secrets.compare_digest(
                headers.get(b"authorization", b""), expected
            ):
                await Response(status_code=403)(scope, receive, send)
                return
        await app(scope, receive, send)

    return authenticated


@asynccontextmanager
async def serve_tools(endpoint: McpEndpoint) -> AsyncIterator[schema.HttpMcpServer]:
    if not endpoint.binding.token:
        raise McpRefused("A credential is required")
    config = uvicorn.Config(
        _application(endpoint),
        host="127.0.0.1",
        port=0,
        access_log=False,
        log_config=None,
        proxy_headers=False,
        ws="none",
        lifespan="on",
        timeout_graceful_shutdown=2,
        timeout_keep_alive=2,
    )
    server = _LoopbackServer(config)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise McpRefused("MCP listener did not start")
                    await asyncio.sleep(0.01)
            yield schema.HttpMcpServer(
                name="agere",
                url=f"http://127.0.0.1:{port}/mcp",
                headers=[
                    schema.HttpHeader(
                        name="Authorization", value=f"Bearer {endpoint.binding.token}"
                    )
                ],
            )
        finally:
            server.should_exit = True
            await endpoint.close()
            async with asyncio.timeout(5):
                await task
