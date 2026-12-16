from __future__ import annotations

from typing import TYPE_CHECKING

from agere.core.llm.completion import complete_once

if TYPE_CHECKING:
    from collections.abc import Sequence

    from agere.core.config import ModelConfig, ProviderConfig
    from agere.core.llm.completion import CompletionTransport
    from agere.core.types import LLMMessage
    from agere_local_harness.agere import ProviderCredentialProvider, UtilityReply

MAX_DESCRIPTION_TOKENS = 2_048


# A model whose levels are unknown gets no reasoning field for "off", which
# leaves the server default (reasoning on) in charge on Mistral; any other
# configured level lets the lowest request send off there.
async def complete_vision(
    *,
    model: ModelConfig,
    provider: ProviderConfig,
    messages: Sequence[LLMMessage],
    transport: CompletionTransport,
    session_id: str | None,
    credentials: ProviderCredentialProvider | None = None,
) -> UtilityReply:
    # Reasoning off whatever the model config says: transcribing an image is
    # not a reasoning task, and the trace is charged against max_tokens -- a
    # dense screenshot exhausts the budget mid-trace and comes back with no
    # content at all.
    describing = model.model_copy(update={"thinking": "off"})
    return await complete_once(
        provider=provider,
        model=describing,
        messages=messages,
        max_tokens=MAX_DESCRIPTION_TOKENS,
        metadata={"session_id": session_id} if session_id is not None else {},
        transport=transport,
        request_thinking="lowest",
        credentials=credentials,
    )
