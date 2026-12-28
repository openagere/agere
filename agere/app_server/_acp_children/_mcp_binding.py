"""One child Turn's MCP binding: its catalogue, its credential, its calls.

The binding is the only way an ACP agent reaches a native tool: the credential
names one Turn, the tool must be one the catalogue published, and the same
request identity answers the same result once — a second request with the
same identity and other arguments is refused, never run. Revoking the
credential ends every later call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import hashlib
import json
import secrets
from typing import Any, Protocol
from uuid import uuid4

from agere.app_server._acp_children._child_run import ChildToolResult
from agere.app_server._acp_children._mcp_catalog import (
    MAX_MATCHES,
    MAX_QUERY,
    McpCatalog,
    McpToolSpec,
)

MAX_CALLS = 256
MAX_RESULT_BYTES = 256 * 1024

type NativeCall = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
"""Run one native tool of the child Turn; answer its result."""


class McpRefused(RuntimeError):
    """A request the binding will not serve, and why."""


@dataclass(frozen=True, slots=True)
class McpBinding:
    """What one child Turn publishes, and the credential it is reached by."""

    token: str = field(repr=False)
    session_id: str
    turn_id: str
    catalog: McpCatalog
    plan: bool


@dataclass
class McpEndpoint:
    """Serves one child Turn's MCP requests under its own credential."""

    binding: McpBinding
    call: NativeCall
    can_call: Callable[[], bool] | None = None
    _requests: dict[str, tuple[str, asyncio.Task[dict[str, Any]]]] = field(
        default_factory=dict, repr=False
    )
    _revoked: bool = False

    def tools_list(self, *, token: str) -> list[dict[str, Any]]:
        """The published tools, as ``tools/list`` answers them."""
        self._require(token)
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in self.binding.catalog.tools
        ]

    async def tools_call(
        self, *, token: str, request_id: str, name: str, arguments: Any
    ) -> dict[str, Any]:
        """Run one published tool once under this Turn's credential."""
        self._require_call(token)
        if not request_id or not isinstance(arguments, dict):
            raise McpRefused("Expected a request identity and a tool argument object")
        digest = _digest(name, arguments)
        if seen := self._requests.get(request_id):
            if digest != seen[0]:
                raise McpRefused("Request already ran with other arguments")
            task = seen[1]
        else:
            spec = self.binding.catalog.by_name().get(name)
            if spec is None:
                raise McpRefused("Tool is not published by this turn")
            if len(self._requests) >= MAX_CALLS:
                raise McpRefused("Tool budget exhausted")
            # The reservation precedes the first await. A disconnected waiter
            # cannot cancel shared work or cause a second invocation.
            task = asyncio.create_task(self._invoke(spec, dict(arguments)))
            self._requests[request_id] = (digest, task)
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            self._require(token)
            raise
        self._require_call(token)
        return dict(result)

    async def _invoke(
        self, spec: McpToolSpec, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_call(self.binding.token)
        query = None
        if spec.literal_search:
            query = arguments.pop("query", None)
            if (
                not isinstance(query, str)
                or not 1 <= len(query) <= MAX_QUERY
                or set(arguments) != {"path"}
                or query.splitlines() != [query]
            ):
                raise McpRefused("Expected one literal query and an approved path")
        result = await self.call(spec.native_name, arguments)
        if query is not None:
            text = result.get("content")
            if result.get("isError") or not isinstance(text, str):
                raise McpRefused("Read failed")
            matches: list[str] = []
            for number, line in enumerate(text.splitlines(), 1):
                offset = line.find(query)
                if offset >= 0:
                    start = max(0, offset - 96)
                    matches.append(f"L{number}: {line[start : start + 320]}")
                    if len(matches) == MAX_MATCHES:
                        break
            result = {"content": "\n".join(matches) or "No matches", "isError": False}
        if len(json.dumps(result, ensure_ascii=False).encode()) > MAX_RESULT_BYTES:
            raise McpRefused("Tool output exceeds the transfer limit")
        return result

    def revoke(self) -> None:
        self._revoked = True
        for _, task in self._requests.values():
            if not task.done():
                task.cancel()

    async def close(self) -> None:
        self.revoke()
        await asyncio.gather(
            *(task for _, task in self._requests.values()), return_exceptions=True
        )
        self._requests.clear()

    def _require_call(self, token: str) -> None:
        self._require(token)
        if self.can_call is not None and not self.can_call():
            raise McpRefused("The approved prompt is inactive")

    def _require(self, token: str) -> None:
        if self._revoked:
            raise McpRefused("This Turn's credential was revoked")
        if not token or not secrets.compare_digest(
            token.encode(), self.binding.token.encode()
        ):
            raise McpRefused("This credential belongs to another Turn")


class NativeToolTurn(Protocol):
    async def tool(
        self, turn_id: str, *, call_id: str, name: str, arguments: dict[str, Any]
    ) -> ChildToolResult: ...


def child_turn_call(api: NativeToolTurn, turn_id: str) -> NativeCall:
    """Run one published tool as a native tool call of the child's Turn.

    The call goes through the Turn's own external tool procedure, so the
    Session's permissions, approvals, hooks and history are the ones that
    apply: the host never runs a tool on the agent's behalf.
    """

    async def call(native_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await api.tool(
            turn_id, call_id=f"mcp-{uuid4().hex}", name=native_name, arguments=arguments
        )
        return {"content": result.content, "isError": result.is_error}

    return call


def _digest(name: str, arguments: Any) -> str:
    payload = json.dumps([name, arguments], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


__all__ = ["McpBinding", "McpEndpoint", "McpRefused", "NativeCall", "child_turn_call"]
