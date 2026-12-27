"""Direct actions, step outcomes and bounded session-local replay protection."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
import hashlib
import json
import logging
import time
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter, ValidationError

from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server.plugin_commands._resolver import _invalid
from agere.app_server.protocol import (
    McpAppToolResult,
    PluginCommandError,
    PluginCommandParams,
    PluginCommandResponse,
    PluginCommandStep,
    ProtocolErrorCode,
)
from agere.core.plugins.commands import (
    CommandAction,
    CommandArguments,
    ToolAction,
    ViewAction,
    WorkflowAction,
)

logger = logging.getLogger(__name__)

_OUTPUT_LIMIT = 16384
_TIMEOUT_SECONDS = 60
_MAX_EXECUTIONS = 64

type ToolExecutor = Callable[
    [ToolAction, dict[str, JsonValue]], Awaitable[McpAppToolResult]
]


_ARGUMENTS = TypeAdapter(CommandArguments)


@dataclass(slots=True)
class _Execution:
    fingerprint: bytes
    response: PluginCommandResponse | None = None
    refusal: tuple[ProtocolErrorCode, str, JsonValue] | None = None


class CommandExecutor:
    """Called under the session reservation. Never automatically replay an interrupted call."""

    def __init__(self) -> None:
        self._recent: OrderedDict[str, _Execution] = OrderedDict()

    async def run(
        self,
        params: PluginCommandParams,
        resolve: Callable[[], tuple[CommandAction, str]],
        execute: ToolExecutor,
    ) -> PluginCommandResponse:
        key = params.idempotency_key
        fingerprint = hashlib.sha256(params.model_dump_json().encode()).digest()
        if key and (prior := self._recent.get(key)):
            if prior.fingerprint != fingerprint:
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    "Reused idempotency key for another command",
                    expected=True,
                )
            if prior.refusal is not None:
                raise SessionBackendError(*prior.refusal, expected=True)
            if prior.response is None:
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    "Command outcome unknown. Check its effects before retrying.",
                    expected=True,
                )
            return prior.response
        action, args = resolve()
        if isinstance(action, ViewAction):
            return PluginCommandResponse(
                title=action.title,
                body=action.body,
                status="success",
                execution_id=str(uuid4()),
            )
        if not isinstance(action, ToolAction | WorkflowAction):
            _invalid("Submit this command as a user prompt")
        if not key:
            _invalid("Tool and workflow commands require an idempotencyKey")
        extra: dict[str, JsonValue] = {}
        if args and isinstance(action, ToolAction):
            try:
                extra = _ARGUMENTS.validate_json(args)
            except ValidationError:
                _invalid("Tool arguments must be a JSON object")
            if extra.keys() & action.arguments.keys():
                _invalid("Cannot override fixed tool arguments")
        if len(self._recent) >= _MAX_EXECUTIONS:
            self._recent.popitem(last=False)
        record = _Execution(fingerprint)
        self._recent[key] = record
        steps = [action] if isinstance(action, ToolAction) else action.steps
        started = time.monotonic()
        outcome = "unknown"
        try:
            record.response = await _run_steps(params.name, steps, extra, execute)
            outcome = record.response.status
        except SessionBackendError as exc:
            outcome = exc.code.value
            record.refusal = (exc.code, str(exc)[:1024], exc.data)
            raise
        finally:
            # Only resolved identifiers and outcome, never arguments, keys or results.
            logger.info(
                "plugin_command.run plugin=%r command=%r kind=%s outcome=%s duration_ms=%d",
                params.plugin[:128],
                params.name[:65],
                action.type,
                outcome,
                round((time.monotonic() - started) * 1000),
            )
        return record.response


def _json_parts(
    value: JsonValue | list[dict[str, JsonValue]], limit: int, indent: str = ""
) -> Iterator[str]:
    # JSONEncoder.iterencode can still allocate an entire multi-megabyte string token.
    if not isinstance(value, (dict, list)):
        yield json.dumps(
            value[:limit] if isinstance(value, str) else value, ensure_ascii=False
        )
        return
    opening, closing = ("{", "}") if isinstance(value, dict) else ("[", "]")
    yield opening
    if value:
        child_indent = indent + "  "
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for index, (key, item) in enumerate(items):
            yield (",\n" if index else "\n") + child_indent
            if isinstance(key, str):
                yield json.dumps(key[:limit], ensure_ascii=False) + ": "
            yield from _json_parts(item, limit, child_indent)
        yield "\n" + indent
    yield closing


def _format_result(result: McpAppToolResult, limit: int) -> tuple[str, bool]:
    data = (
        result.structured_content
        if result.structured_content is not None
        else result.content
    )
    parts: list[str] = []
    remaining = limit
    for part in _json_parts(data, limit):
        if len(part) > remaining:
            parts.append(part[:remaining])
            return "".join(parts)[:-1] + "…", True
        parts.append(part)
        remaining -= len(part)
    return "".join(parts), False


async def _run_steps(
    name: str,
    steps: list[ToolAction],
    extra: dict[str, JsonValue],
    execute: ToolExecutor,
) -> PluginCommandResponse:
    execution_id = str(uuid4())
    outcomes = [
        PluginCommandStep(server=step.server, tool=step.tool, status="skipped")
        for step in steps
    ]
    output: list[str] = []
    error: PluginCommandError | None = None
    truncated = False
    limit = _OUTPUT_LIMIT // len(steps)
    index = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TIMEOUT_SECONDS
    for index, step in enumerate(steps):
        if loop.time() >= deadline:
            error = PluginCommandError(
                code="timeout", message=f"Command timed out before step {index + 1}."
            )
            break
        try:
            async with asyncio.timeout_at(deadline):
                result = await execute(step, {**step.arguments, **extra})
        except (TimeoutError, SessionBackendError) as exc:
            if isinstance(exc, TimeoutError) or (
                isinstance(exc.data, dict) and exc.data.get("mcpCode") == "mcp_timeout"
            ):
                outcomes[index].status = "unknown"
                error = PluginCommandError(
                    code="timeout",
                    message=f"Step {index + 1} timed out. Its effects are unknown.",
                )
            elif index == 0 and exc.code in {
                ProtocolErrorCode.INVALID_PARAMS,
                ProtocolErrorCode.FORBIDDEN,
                ProtocolErrorCode.NOT_FOUND,
            }:
                raise
            else:
                outcomes[index].status = "failed"
                error = PluginCommandError(code=exc.code.value, message=str(exc)[:1024])
            break
        outcome = outcomes[index]
        outcome.status = "failed" if result.is_error else "success"
        header = f"{step.server}.{step.tool} ({outcome.status})\n"
        body, clipped = await asyncio.to_thread(
            _format_result, result, limit - len(header) - 2
        )
        truncated |= clipped
        output.append(header + body)
        if result.is_error:
            error = PluginCommandError(
                code="tool_error", message=f"Step {index + 1} returned a tool error."
            )
            break
    for remaining in outcomes[len(output) :]:
        output.append(f"{remaining.server}.{remaining.tool} ({remaining.status})")
    return PluginCommandResponse(
        title=f"/{name}",
        body="\n\n".join(output),
        execution_id=execution_id,
        status="success" if error is None else "partial_failure" if index else "failed",
        steps=outcomes,
        error=error,
        truncated=truncated,
    )
