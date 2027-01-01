from __future__ import annotations

import json

from agere.core.config.agere_schema import DEFAULT_MODELS, DEFAULT_PROVIDERS
from agere_local_harness.agere.adapters.generic._openai_responses import (
    OpenAIResponsesAdapter,
)
from agere_local_harness.agere.adapters.generic._provider import ProviderView
from agere_local_harness.agere.completion_profile.known_models import find_known_model


def test_default_models_have_matching_provider_and_model_facts() -> None:
    assert [model.name for model in DEFAULT_MODELS] == [
        "deepseek-flash",
        "deepseek-v4-pro",
    ]
    provider = next(p for p in DEFAULT_PROVIDERS if p.name == "deepseek")
    assert provider.api_key_env_var == "DEEPSEEK_API_KEY"
    assert provider.api_style == "openai-responses"
    assert (
        provider.api_base + OpenAIResponsesAdapter.endpoint
        == "https://api.deepseek.com/responses"
    )
    for model in DEFAULT_MODELS:
        facts = find_known_model(model.name)
        assert facts is not None
        assert model.provider == provider.name
        assert model.max_context_length == facts.context_window
        assert facts.input_modalities is not None
        assert model.supports_images == ("image" in facts.input_modalities)
    assert find_known_model("agere-large-4") is None


def test_plain_reasoning_survives_streaming_and_tool_call_replay() -> None:
    adapter = OpenAIResponsesAdapter()
    provider = ProviderView(
        name="deepseek",
        api_base="https://api.deepseek.com",
        api_style="openai-responses",
    )
    reasoning = {
        "type": "reasoning",
        "encrypted_content": None,
        "summary": [],
        "content": [{"type": "reasoning_text", "text": "inspect"}],
    }
    call = {"type": "function_call", "call_id": "a", "name": "read", "arguments": "{}"}
    response = {"output": [reasoning, call]}
    delta = adapter.parse_response(
        {"type": "response.reasoning_text.delta", "delta": "inspect"}, provider
    )
    assert delta.message.reasoning_content == "inspect"
    done = adapter.parse_response(
        {"type": "response.completed", "response": response}, provider
    )
    assert done.message.reasoning_payloads == [reasoning]
    message = adapter.parse_response(response, provider).message
    assert message.reasoning_content == "inspect"
    request = adapter.prepare_request(
        model_name="deepseek-flash",
        provider=provider,
        messages=[message],
        tools=None,
        temperature=1.0,
        max_tokens=None,
        tool_choice=None,
        enable_streaming=True,
        thinking="high",
        api_key="test-key",
    )
    payload = json.loads(request.body)
    assert payload["input"] == [reasoning, call]
    assert payload["reasoning"] == {"effort": "high"}
    assert "store" not in payload
    assert "include" not in payload
    assert payload["temperature"] == 1.0


def test_responses_gateway_keeps_openai_fields_for_a_deepseek_model() -> None:
    adapter = OpenAIResponsesAdapter()
    provider = ProviderView(
        name="deepseek",
        api_base="https://gateway.example.com/v1",
        api_style="openai-responses",
    )
    payload = adapter.build_payload(
        model_name="deepseek-flash",
        provider=provider,
        input_items=[{"role": "user", "content": "hello"}],
        tools=None,
        temperature=1.0,
        max_tokens=None,
        tool_choice=None,
        enable_streaming=False,
        thinking=None,
    )
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
