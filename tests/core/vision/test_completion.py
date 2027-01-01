from __future__ import annotations

import pytest

from agere.core.config import ModelConfig, ProviderConfig
from agere.core.llm.completion import CompletionTransport
from agere.core.types import Backend
from agere.core.vision import complete_vision
from agere_local_harness.agere.completion_profile import WireFormat
from tests.stubs.fake_utility_completion import (
    FakeUtilityCompletion,
    UtilityCompletionRequest,
)

_PROVIDER = ProviderConfig(
    name="vision-provider",
    api_base="https://api.example.com/v1",
    api_key_env_var="VISION_API_KEY",
    backend=Backend.GENERIC,
    extra_headers={"x-tenant": "acme"},
)

_GENERIC_PROVIDER = ProviderConfig(
    name="gateway",
    api_base="https://gateway.internal/v1",
    api_key_env_var="GATEWAY_API_KEY",
    backend=Backend.GENERIC,
)

_MODEL = ModelConfig(
    name="test-model",
    provider="vision-provider",
    alias="vision",
    supports_images=True,
    temperature=1.0,
    thinking="high",
)


async def _describe(
    monkeypatch: pytest.MonkeyPatch,
    provider: ProviderConfig = _PROVIDER,
    model: ModelConfig = _MODEL,
) -> UtilityCompletionRequest:
    completion = FakeUtilityCompletion("a description").install(monkeypatch)
    await complete_vision(
        model=model,
        provider=provider,
        messages=[],
        transport=CompletionTransport(
            timeout_s=30.0,
            retry_budget_s=60.0,
            stream_idle_timeout_s=None,
            enable_system_trust_store=False,
        ),
        session_id="session-1",
    )
    [request] = completion.requests
    return request


@pytest.mark.asyncio
async def test_the_vision_model_keeps_its_own_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = await _describe(monkeypatch)

    assert request.route.temperature == 1.0


@pytest.mark.asyncio
async def test_describing_an_image_uses_off_for_a_supported_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = _MODEL.model_copy(update={"name": "gpt-5.5"})
    request = await _describe(monkeypatch, model=model)
    assert request.route.reasoning_setting(WireFormat.OPENAI_CHAT) == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["mistral-large-4", "mistral-large-4-0"])
async def test_describing_an_image_on_mistral_large_4_sends_its_lowest_effort(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # Mistral Large 4 rejects reasoning_effort "none", so off would fail every
    # description with a 400.
    large = _MODEL.model_copy(update={"name": name})
    request = await _describe(monkeypatch, model=large)

    assert request.route.reasoning_setting(WireFormat.OPENAI_CHAT) == "low"


@pytest.mark.asyncio
async def test_describing_an_image_never_reasons_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Elsewhere a model of unknown levels gets no reasoning field at all.
    unknown = _MODEL.model_copy(update={"name": "gateway-vision"})
    request = await _describe(monkeypatch, _GENERIC_PROVIDER, unknown)

    assert request.route.reasoning_setting(WireFormat.OPENAI_CHAT) is None


@pytest.mark.asyncio
async def test_the_provider_headers_survive(monkeypatch: pytest.MonkeyPatch) -> None:
    # A custom gateway may route, authenticate or redact on these; a
    # description must not be the one request on the provider that omits them.
    request = await _describe(monkeypatch)

    assert request.config.extra_headers["x-tenant"] == "acme"


@pytest.mark.asyncio
async def test_the_call_is_attributed_to_its_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = await _describe(monkeypatch)

    assert request.metadata is not None
    assert request.metadata["session_id"] == "session-1"
