from __future__ import annotations

from dataclasses import replace

import pytest

from agere_local_harness.agere._host import _core_assistant_part
from agere_local_harness.agere.adapters.generic import _execute
from agere_local_harness.agere.adapters.generic._model import (
    FunctionCall,
    LLMMessage,
    Role,
    ToolCall,
)
from agere_local_harness.agere.adapters.generic._provider import ProviderView
from agere_local_harness.protocol import (
    RustAssistantMessage,
    RustJsonToolArguments,
    RustModelToolCallPart,
    RustReasoningPart,
    RustReasoningSummaryContent,
    RustTextContentBlock,
)


@pytest.mark.parametrize("style", ["openai", "openai-responses"])
def test_private_history_only_replays_to_its_original_destination(style: str) -> None:
    provider = ProviderView("sample", "https://example.org/private-path", style)
    scope = provider.replay_scope()
    reasoning = _execute._reasoning_part(
        LLMMessage(
            role=Role.assistant,
            reasoning_content="private-thought",
            reasoning_payloads=[
                {
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": "private-blob",
                }
            ]
            if style == "openai-responses"
            else None,
        ),
        scope,
    )
    assert reasoning is not None
    (call,) = _execute._tool_call_parts(
        [
            ToolCall(
                id="call-1",
                function=FunctionCall(name="read", arguments="{}"),
                extra_content={"google": {"thought_signature": "private-signature"}},
            )
        ],
        scope,
    )
    history = RustAssistantMessage(
        content=[
            reasoning,
            RustTextContentBlock(text="visible-reply"),
            RustModelToolCallPart(
                id=call.id,
                name=call.name,
                arguments=RustJsonToolArguments(raw="{}", value={}),
                _meta=call.meta,
            ),
        ]
    )
    stored = history.model_dump_json(by_alias=True)
    assert "private-path" not in stored
    restored = RustAssistantMessage.model_validate_json(stored)
    for part in restored.content:
        if part.meta is not None:
            part.meta["foreign_runtime_id"] = "do-not-copy"
    resumed = RustAssistantMessage.model_validate({
        "content": [
            _core_assistant_part(part, keep_interop_metadata=False)
            for part in restored.content
        ]
    })
    assert "do-not-copy" not in resumed.model_dump_json(by_alias=True)
    for target, same in [
        (replace(provider, api_base=provider.api_base + "/"), True),
        (replace(provider, name="other"), False),
        (replace(provider, api_base="https://example.org/other"), False),
        (replace(provider, api_base="https://other.example/private-path"), False),
        (
            replace(
                provider,
                api_style="openai"
                if style == "openai-responses"
                else "openai-responses",
            ),
            False,
        ),
        (replace(provider, project_id="other"), False),
        (replace(provider, region="other"), False),
    ]:
        message = _execute._to_llm_message(resumed, target.replay_scope())
        assert bool(message.reasoning_content) == same
        assert bool(message.reasoning_payloads) == (
            same and style == "openai-responses"
        )
        assert message.tool_calls and bool(message.tool_calls[0].extra_content) == same
        request = _execute._get_adapter(target.api_style).prepare_request(
            model_name="sample",
            provider=target,
            messages=[message],
            tools=None,
            temperature=1.0,
            max_tokens=None,
            tool_choice=None,
            enable_streaming=True,
            thinking=None,
            api_key="fake",
        )
        assert b"visible-reply" in request.body and b"call-1" in request.body
        assert (b"private-" in request.body) == same


@pytest.mark.parametrize(
    "meta", [None, {"agere_reasoning_payloads": {"provider": "sample"}}]
)
def test_unattributed_summary_is_not_sent(meta) -> None:
    history = RustAssistantMessage(
        content=[
            RustReasoningPart(
                content=[RustReasoningSummaryContent(text="private")], _meta=meta
            ),
            RustTextContentBlock(text="visible"),
        ]
    )
    message = _execute._to_llm_message(
        history, ProviderView("sample", "https://example.org").replay_scope()
    )
    assert message.reasoning_content is None
    assert message.content == "visible"
