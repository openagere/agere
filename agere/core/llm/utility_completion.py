from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

from agere.config_values import ThinkingLevel
from agere.core.config import (
    AgereConfigSchema,
    ModelConfig,
    ProviderConfig,
    UtilityFeature,
)
from agere.core.llm.completion import CompletionTransport, complete_once
from agere.core.llm.utility_credentials import UtilityCredentials, holds_credential
from agere.core.types import LLMMessage, Role

__all__ = ["run_utility_completion", "select_utility_model"]


def select_utility_model(
    config: AgereConfigSchema,
    *,
    feature: UtilityFeature | None = None,
    credentials: UtilityCredentials | None = None,
) -> tuple[ModelConfig, ProviderConfig]:
    """The model and provider for a utility completion."""
    del credentials
    if feature is not None and (override := config.get_utility_model(feature)):
        return override, config.get_provider_for_model(override)
    active = config.get_active_model()
    return active, config.get_provider_for_model(active)


async def run_utility_completion(  # noqa: PLR0913
    *,
    config: AgereConfigSchema,
    system_prompt: str,
    user_content: str,
    max_tokens: int,
    request_timeout_seconds: float,
    retry_budget_seconds: float,
    feature: UtilityFeature | None = None,
    skip_if_no_key: bool = False,
    call_type: str | None = None,
    launch_context: object | None = None,
    session_id: str | None = None,
    telemetry: object | None = None,
    credentials: UtilityCredentials | None = None,
    fixed_model: tuple[ModelConfig, ProviderConfig] | None = None,
    use_model_temperature: bool = False,
    temperature: float | None = None,
    thinking: ThinkingLevel | None = None,
    http_transport_pool: object | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
) -> str | None:
    """Run a single completion for a background utility task."""
    del launch_context, telemetry
    effective_call_type = _call_type(feature, call_type)
    model, provider = fixed_model or select_utility_model(
        config, feature=feature, credentials=credentials
    )
    if thinking is not None:
        model = model.model_copy(update={"thinking": thinking})
    if skip_if_no_key and not holds_credential(provider, credentials):
        return None

    metadata: dict[str, str] = {"call_type": effective_call_type}
    if session_id is not None:
        metadata["session_id"] = session_id

    result = await complete_once(
        provider=provider,
        model=model,
        messages=[
            LLMMessage(role=Role.system, content=system_prompt),
            LLMMessage(role=Role.user, content=user_content),
        ],
        temperature=temperature
        if temperature is not None
        else (None if use_model_temperature else 0.0),
        max_tokens=max_tokens,
        metadata=metadata,
        transport=replace(
            CompletionTransport.from_config(
                config, http_transport_pool=http_transport_pool
            ),
            timeout_s=request_timeout_seconds,
            retry_budget_s=retry_budget_seconds,
        ),
        credentials=None
        if credentials is None
        else credentials.for_provider(provider.name),
        on_text=on_text,
    )
    return result.text


def _call_type(feature: UtilityFeature | None, call_type: str | None) -> str:
    if feature is None:
        return call_type or "secondary_call"
    if call_type is not None:
        raise TypeError("pass feature or call_type, not both: the feature is the label")
    match feature:
        case UtilityFeature.TITLE:
            return "title_generation"
        case UtilityFeature.SMART_APPROVE:
            return "smart_approve"
        case UtilityFeature.PROMPT_SUGGESTION:
            return "follow_up"
