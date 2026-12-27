"""Cross-client grammar, admission, and direct action failure semantics."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import threading

from pydantic import JsonValue
import pytest

from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server._turn_start_gate import TurnStartGate
from agere.app_server.plugin_commands import PluginCommandSession
from agere.app_server.plugin_commands._executor import CommandExecutor
from agere.app_server.plugin_commands._resolver import parse_arguments
from agere.app_server.protocol import (
    McpAppToolResult,
    PluginCommandParams,
    PluginCommandSummary,
    ProtocolErrorCode,
)
from agere.core.plugins.commands import ToolAction, WorkflowAction


def test_command_grammar_matches_terminal_contract() -> None:
    path = Path(__file__).resolve().parents[3] / "docs/plugin-commands/grammar.json"
    fixture = json.loads(path.read_text(encoding="utf8"))
    rows = [
        PluginCommandSummary(plugin="kit", revision="r1", description="Command", **row)
        for row in fixture["rows"]
    ]
    for text, path_name, args in fixture["cases"]:
        matches: list[tuple[str, str]] = []
        for row in rows:
            with suppress(SessionBackendError):
                matches.append((row.name, parse_arguments(row, text)))
        assert matches == ([] if path_name is None else [(path_name, args)]), text


@pytest.mark.asyncio
async def test_reservation_checks_both_directions_and_releases_on_cancel() -> None:
    session = PluginCommandSession()
    gate = TurnStartGate()
    reload_lock = asyncio.Lock()
    busy = True

    def reserve():
        return session.reserve(
            turns=gate,
            reloading=reload_lock,
            require_idle=lambda: None,
            busy=lambda: busy,
        )

    with pytest.raises(SessionBackendError, match="idle"):
        async with reserve():
            pytest.fail("busy work was admitted")
    busy = False
    async with reload_lock:
        with pytest.raises(SessionBackendError, match="idle"):
            async with reserve():
                pytest.fail("reload overlapped")
    with pytest.raises(asyncio.CancelledError):
        async with reserve():
            with pytest.raises(SessionBackendError):
                session.require_available()
            assert reload_lock.locked()
            async with gate.admit_now() as admitted:
                assert not admitted
            raise asyncio.CancelledError
    session.require_available()
    assert not reload_lock.locked()
    async with gate.admit_now() as admitted:
        assert admitted


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [True, False])
async def test_failure_keeps_prior_steps_and_truncation(
    timeout: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="agere.app_server.plugin_commands._executor")
    executor = CommandExecutor()
    params = PluginCommandParams(
        session_id="s",
        name="run",
        text="/run",
        plugin="kit",
        revision="one",
        idempotency_key="once",
    )
    step = ToolAction(type="tool", tool="peek", server="test")
    workflow = WorkflowAction(type="workflow", steps=[step] * 3)
    calls: list[str] = []

    async def execute(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        calls.append(action.tool)
        if len(calls) == 1:
            return McpAppToolResult(content=[{"text": "x" * 30000}])
        if timeout:
            raise TimeoutError
        return McpAppToolResult(content=[{"text": "failed"}], is_error=True)

    result = await executor.run(params, lambda: (workflow, ""), execute)
    assert result.status == "partial_failure" and result.truncated
    assert len(result.body) <= 16384
    assert result.error and result.error.code == (
        "timeout" if timeout else "tool_error"
    )
    assert [s.status for s in result.steps] == [
        "success",
        "unknown" if timeout else "failed",
        "skipped",
    ]
    assert await executor.run(params, lambda: (workflow, ""), execute) == result
    assert len(calls) == 2
    assert caplog.text.count("plugin_command.run") == 1
    assert "outcome=partial_failure" in caplog.text
    assert "once" not in caplog.text and "xxxx" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_tool_is_never_restarted_by_a_transport_retry() -> None:
    executor = CommandExecutor()
    request = PluginCommandParams(
        session_id="s", name="run", text="/run", plugin="kit", revision="one"
    )
    step = ToolAction(type="tool", server="kit", tool="save")
    calls: list[str] = []

    async def interrupted(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        calls.append(action.tool)
        raise asyncio.CancelledError

    with pytest.raises(SessionBackendError, match="idempotencyKey"):
        await executor.run(request, lambda: (step, ""), interrupted)
    request.idempotency_key = "interrupted"
    with pytest.raises(asyncio.CancelledError):
        await executor.run(request, lambda: (step, ""), interrupted)
    with pytest.raises(SessionBackendError, match="outcome unknown"):
        await executor.run(request, lambda: (step, ""), interrupted)
    assert calls == ["save"]


@pytest.mark.asyncio
async def test_retry_does_not_extend_receipt_retention() -> None:
    executor = CommandExecutor()
    step = ToolAction(type="tool", server="kit", tool="save")
    calls = 0

    async def execute(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        nonlocal calls
        calls += 1
        return McpAppToolResult(content=[])

    async def run(key: int):
        params = PluginCommandParams(
            session_id="s",
            name="run",
            text="/run",
            plugin="kit",
            revision="one",
            idempotency_key=str(key),
        )
        return await executor.run(params, lambda: (step, ""), execute)

    first = await run(0)
    for index in range(1, 64):
        await run(index)
    assert await run(0) == first
    assert calls == 64
    await run(64)
    assert (await run(0)).execution_id != first.execution_id
    assert calls == 66


def _request() -> PluginCommandParams:
    return PluginCommandParams(
        session_id="s",
        name="run",
        text="/run",
        plugin="kit",
        revision="one",
        idempotency_key="repeat",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
async def test_dynamic_arguments_reject_nonfinite_numbers_before_dispatch(
    number: str,
) -> None:
    request = _request()
    args = '{"rows":[{"amount":' + number + "}]}"
    request.text += " " + args
    step = ToolAction(type="tool", server="kit", tool="save")

    async def execute(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        pytest.fail("Invalid JSON reached the tool")

    with pytest.raises(SessionBackendError) as error:
        await CommandExecutor().run(request, lambda: (step, args), execute)
    assert error.value.code == ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_denial_replays_original_structured_error() -> None:
    executor = CommandExecutor()
    step = ToolAction(type="tool", server="kit", tool="save")
    calls = 0

    async def deny(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        nonlocal calls
        calls += 1
        raise SessionBackendError(
            ProtocolErrorCode.FORBIDDEN,
            "Denied",
            {"code": "mcp_app_tool_denied"},
            expected=True,
        )

    for _ in range(2):
        with pytest.raises(SessionBackendError, match="Denied") as error:
            await executor.run(_request(), lambda: (step, ""), deny)
        assert error.value.code == ProtocolErrorCode.FORBIDDEN
        assert error.value.data == {"code": "mcp_app_tool_denied"}
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("successes", [0, 1])
async def test_mcp_timeout_reports_uncertain_step_and_never_repeats(
    successes: int,
) -> None:
    executor = CommandExecutor()
    step = ToolAction(type="tool", server="kit", tool="save")
    workflow = WorkflowAction(type="workflow", steps=[step] * 3)
    calls = 0

    async def execute(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        nonlocal calls
        calls += 1
        if calls <= successes:
            return McpAppToolResult(content=[])
        raise SessionBackendError(
            ProtocolErrorCode.INTERNAL_ERROR,
            "MCP call timed out",
            {"code": "mcp_app_server_failed", "mcpCode": "mcp_timeout"},
            expected=True,
        )

    result = await executor.run(_request(), lambda: (workflow, ""), execute)
    assert result.status == ("partial_failure" if successes else "failed")
    assert result.error and result.error.code == "timeout"
    assert [s.status for s in result.steps] == ["success"] * successes + ["unknown"] + [
        "skipped"
    ] * (2 - successes)
    assert await executor.run(_request(), lambda: (workflow, ""), execute) == result
    assert calls == successes + 1


@pytest.mark.asyncio
async def test_result_formatting_stops_at_budget_off_the_event_loop() -> None:
    loop_thread = threading.get_ident()
    step = ToolAction(type="tool", server="kit", tool="list")

    class Rows(list[JsonValue]):
        def __iter__(self):
            assert threading.get_ident() != loop_thread
            yield "x" * 30000
            pytest.fail("Read the tail beyond the output budget")

    async def execute(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        return McpAppToolResult.model_construct(
            content=[], structured_content={"items": Rows([0])}
        )

    result = await CommandExecutor().run(_request(), lambda: (step, ""), execute)
    assert result.truncated and len(result.body) <= 16384
    assert result.body.endswith(chr(0x2026))


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [-1, 0, 1, 1_000_000])
async def test_result_preserves_json_prefix_at_the_output_boundary(size: int) -> None:
    step = ToolAction(type="tool", server="kit", tool="list")
    header = "kit.list (success)\n"
    available = 16384 - len(header) - 2
    content: list[dict[str, JsonValue]] = [
        {"a\nb": [42, 1.5, False, None, {}, [], 'a"b', "\u6761\u76ee"]},
        {"text": ""},
    ]
    prefix = json.dumps(content, ensure_ascii=False, indent=2)
    content[-1]["text"] = "x" * (available - len(prefix) + size)

    async def execute(
        action: ToolAction, arguments: dict[str, JsonValue]
    ) -> McpAppToolResult:
        return McpAppToolResult(content=content)

    result = await CommandExecutor().run(_request(), lambda: (step, ""), execute)
    expected = json.dumps(content, ensure_ascii=False, indent=2)
    assert result.truncated == (size > 0)
    if size > 0:
        expected = expected[: available - 1] + chr(0x2026)
    assert result.body == header + expected
