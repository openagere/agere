"""Turns the host drives itself, instead of a model.

An externally driven Turn runs in a Session like any other Turn: the same
identity, history, tools, permissions, hooks and effects. Only its model steps
are answered by the host through ``ExternalTurnDriver``: the host submits the
Turn's public text, the typed tool calls it wants run, and the text that ends
the Turn. The Runtime reads nothing into those submissions: it does not know
what drives them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, auto
import json

from pydantic import JsonValue

from agere_local_harness.agere._runtime_config import (
    CompletionDelta,
    CompletionDeltaSink,
)
from agere_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultPart,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustContentBlock,
    RustInterruptEvent,
    RustLLMCallAction,
    RustTextContentBlock,
    RustTokenUsage,
    RustToolFailedEvent,
    RustToolSucceededEvent,
)

EXTERNAL_USAGE = RustTokenUsage(input_tokens=0, output_tokens=0, total_tokens=0)
"""A host answers a model step with no provider usage of its own."""


@dataclass(frozen=True, slots=True)
class ExternalToolCall:
    """One typed tool call the host submits into an externally driven Turn."""

    call_id: str
    name: str
    arguments: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class ExternalToolResult:
    """One submitted tool call's result, as the Session itself ran it."""

    call_id: str
    content: str
    is_error: bool


class ExternalTurnError(RuntimeError):
    """A submission that does not belong to the Session's external Turn."""


@dataclass(slots=True)
class _TextBuffer:
    """Coalesced consecutive text chunks occupying one queue slot."""

    chunks: list[str]


@dataclass(frozen=True, slots=True)
class _Step:
    """What the next model step of the Turn answers with."""

    text: str
    tool_call: ExternalToolCall | None


EXTERNAL_TURN_PREFIX = "turn-external-"
_MAX_BUFFERED_TEXT_BYTES = 2_000_000


class _Phase(Enum):
    DRIVING = auto()
    ENDING = auto()
    SAVING_HANDOFF = auto()
    NATIVE = auto()
    CLOSED = auto()


class ExternalTurnDriver:
    """Answers a Session's model steps from the host, one Turn at a time.

    The host starts a Turn, submits its tool calls and its ending text, and
    reads each tool call's result. A submission that names another Turn than
    the one this driver serves is refused: an earlier generation's result can
    never land in a later Turn.
    """

    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self._phase = _Phase.DRIVING
        self._steps: asyncio.Queue[_TextBuffer | _Step | None] = asyncio.Queue(
            maxsize=4096
        )
        self._open_text: _TextBuffer | None = None
        self._buffered_text_bytes = 0
        self._waiting: dict[str, asyncio.Future[ExternalToolResult]] = {}
        self._submitted: set[str] = set()
        self._last_result: str | None = None
        self._pending_output = False

    def finish(self) -> None:
        if self._phase is _Phase.CLOSED:
            return
        self._phase = _Phase.CLOSED
        self._open_text = None
        self._buffered_text_bytes = 0
        while not self._steps.empty():
            self._steps.get_nowait()
        self._steps.put_nowait(None)
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(
                    ExternalTurnError("Turn ended before its tool ran")
                )
        self._waiting.clear()

    def _enqueue(self, value: _TextBuffer | _Step) -> None:
        if self._phase is not _Phase.DRIVING:
            raise ExternalTurnError("Turn no longer accepts input")
        if self._steps.full():
            raise ExternalTurnError("External turn input limit reached")
        self._steps.put_nowait(value)

    def output(self, text: str) -> None:
        if not text:
            return
        if self._phase is not _Phase.DRIVING:
            raise ExternalTurnError("Turn no longer accepts input")
        size = len(text.encode())
        if self._buffered_text_bytes + size > _MAX_BUFFERED_TEXT_BYTES:
            raise ExternalTurnError("External turn input limit reached")
        if self._open_text is not None:
            self._open_text.chunks.append(text)
        else:
            buf = _TextBuffer([text])
            self._enqueue(buf)
            self._open_text = buf
        self._buffered_text_bytes += size
        self._pending_output = True

    def submit_tool(self, call: ExternalToolCall) -> asyncio.Future[ExternalToolResult]:
        if call.call_id in self._submitted:
            raise ExternalTurnError("Tool call already submitted")
        self._enqueue(_Step(text="", tool_call=call))
        self._open_text = None
        self._pending_output = False
        self._last_result = None
        self._submitted.add(call.call_id)
        waiting: asyncio.Future[ExternalToolResult] = (
            asyncio.get_running_loop().create_future()
        )
        self._waiting[call.call_id] = waiting
        return waiting

    def end(self, text: str) -> None:
        if not text and not self._pending_output:
            raise ExternalTurnError("An external turn needs a final answer")
        self._enqueue(_Step(text=text, tool_call=None))
        self._open_text = None
        self._phase = _Phase.ENDING

    def reserve_handoff(self) -> str:
        """Freeze input at a completed tool boundary before saving the receipt."""
        if (
            self._phase is not _Phase.DRIVING
            or self._waiting
            or self._pending_output
            or not self._last_result
        ):
            raise ExternalTurnError("Handoff requires a settled successful tool call")
        self._phase = _Phase.SAVING_HANDOFF
        return self._last_result

    def abort_handoff(self) -> None:
        """Roll back a failed receipt save so the turn can still settle cleanly."""
        if self._phase is _Phase.SAVING_HANDOFF:
            self._phase = _Phase.DRIVING

    def resume_model(self) -> None:
        if self._phase is not _Phase.SAVING_HANDOFF:
            raise ExternalTurnError("External turn no longer accepts a handoff")
        self._phase = _Phase.NATIVE
        self._steps.put_nowait(None)

    async def complete(
        self, action: RustLLMCallAction, delta_sink: CompletionDeltaSink | None
    ) -> RustCompletionSucceededEvent | RustInterruptEvent | None:
        if action.turn_id != self.turn_id:
            raise ExternalTurnError("Model step belongs to a different turn")
        if self._phase is _Phase.CLOSED:
            return RustInterruptEvent(
                expected_turn_id=self.turn_id, reason="External driver disconnected"
            )
        if self._phase is _Phase.NATIVE:
            return None
        chunks: list[str] = []
        while True:
            step = await self._steps.get()
            if step is None:
                if self._phase is _Phase.NATIVE:
                    return None
                return RustInterruptEvent(
                    expected_turn_id=self.turn_id, reason="External driver disconnected"
                )
            if isinstance(step, _Step):
                break
            if self._open_text is step:
                self._open_text = None
            text = "".join(step.chunks)
            self._buffered_text_bytes = max(
                0, self._buffered_text_bytes - len(text.encode())
            )
            chunks.append(text)
            if delta_sink is not None:
                await delta_sink(
                    CompletionDelta(
                        action_id=action.action_id, turn_id=self.turn_id, text=text
                    )
                )
        parts: list[RustCompletionResultPart] = []
        if text := "".join(chunks) + step.text:
            parts.append(RustTextContentBlock(text=text))
        call = step.tool_call
        if call is not None:
            parts.append(
                RustCompletionResultToolCallPart(
                    id=call.call_id,
                    name=call.name,
                    arguments_json=json.dumps(call.arguments),
                )
            )
        if not parts:
            raise ExternalTurnError("An external turn needs a final answer")
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=parts,
                finish_reason="tool_call" if call is not None else "stop",
                usage=EXTERNAL_USAGE,
            ),
        )

    def record_result(self, event: object) -> None:
        """Answer the host waiting on the tool call ``event`` reports."""
        if isinstance(event, RustToolSucceededEvent):
            result = ExternalToolResult(
                call_id=event.call_id,
                content=_tool_content(
                    event.result.content, event.result.structured_content
                ),
                is_error=False,
            )
        elif isinstance(event, RustToolFailedEvent):
            result = ExternalToolResult(
                call_id=event.call_id,
                content=_tool_content(
                    event.result.content, event.result.structured_content
                )
                or event.result.error.message,
                is_error=True,
            )
        else:
            return
        waiting = self._waiting.pop(result.call_id, None)
        if waiting is not None and not waiting.done():
            self._last_result = result.call_id if not result.is_error else None
            waiting.set_result(result)


def _content_text(blocks: Sequence[RustContentBlock]) -> str:
    return "\n".join(
        block.text for block in blocks if isinstance(block, RustTextContentBlock)
    )


def _tool_content(blocks: Sequence[RustContentBlock], structured: JsonValue) -> str:
    """What a tool call's caller reads: its content, else its structured result."""
    text = _content_text(blocks)
    if text or structured is None:
        return text
    return json.dumps(structured)


__all__ = [
    "EXTERNAL_TURN_PREFIX",
    "EXTERNAL_USAGE",
    "ExternalToolCall",
    "ExternalToolResult",
    "ExternalTurnDriver",
    "ExternalTurnError",
]
