"""A Turn Agere starts from context alone, on a target Session."""

from __future__ import annotations

from typing import ClassVar

from agere.app_server._context_turn import ContextTurnStartParams
from agere.app_server.models import TextContentBlock
from agere_local_harness.session_api.app_server.session.models import (
    TextContentBlock as ApiTextContentBlock,
)
from agere_local_harness.session_api.app_server.session.procedures import (
    MessageSendParams,
    MessageSendResponse,
)


class _Transport:
    def __init__(
        self, send: MessageSendResponse, refusal: Exception | None = None
    ) -> None:
        self.send = send
        self.refusal = refusal
        self.sent: list[MessageSendParams] = []

    async def open(self) -> None:
        pass

    async def send_context_turn(self, params: MessageSendParams) -> MessageSendResponse:
        if self.refusal is not None:
            raise self.refusal
        self.sent.append(params)
        return self.send


class _Session:
    session_id = "s1"
    image_source_roots: ClassVar[list[object]] = []

    async def push_mcp_capabilities(self) -> None:
        pass

    async def push_connector_capabilities(self) -> None:
        pass


def _event() -> ContextTurnStartParams:
    return ContextTurnStartParams(
        session_id="s1", message=[TextContentBlock(text="A CI check failed")]
    )


def _texts(params: MessageSendParams) -> list[str]:
    return [
        block.text
        for message in params.context_messages
        for block in message.content
        if isinstance(block, ApiTextContentBlock)
    ]
