from __future__ import annotations

import pytest

from agere.core.config import ModelConfig, ProviderConfig
from agere.core.llm.utility_completion import (
    run_utility_completion,
    select_utility_model,
)
from tests.conftest import build_test_agere_config
from tests.stubs.fake_utility_completion import FakeUtilityCompletion


class TestSelectUtilityModel:
    def test_uses_active_model_on_default_config(self) -> None:
        config = build_test_agere_config()
        model, provider = select_utility_model(config)

        assert model.alias == config.get_active_model().alias
        assert provider.name == config.get_active_provider().name

    def test_uses_active_model_when_utility_model_not_configured(self) -> None:
        config = build_test_agere_config(
            providers=[
                ProviderConfig(
                    name="anthropic",
                    api_base="https://api.anthropic.com",
                    api_key_env_var="ANTHROPIC_API_KEY",
                )
            ],
            models=[
                ModelConfig(name="claude-test", provider="anthropic", alias="anthropic")
            ],
            active_model="anthropic",
        )

        model, provider = select_utility_model(config)

        assert provider.name == "anthropic"
        assert model.alias == "anthropic"


class TestRunUtilityCompletion:
    @pytest.mark.asyncio
    async def test_returns_message_content(self, monkeypatch) -> None:
        config = build_test_agere_config()
        FakeUtilityCompletion("the answer").install(monkeypatch)

        content = await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
        )

        assert content == "the answer"

    @pytest.mark.asyncio
    async def test_forwards_budgets_to_the_harness(self, monkeypatch) -> None:
        config = build_test_agere_config()
        completion = FakeUtilityCompletion("ok").install(monkeypatch)

        await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.5,
            retry_budget_seconds=7.0,
        )

        [request] = completion.requests
        assert request.config.timeout_s == 1.5
        assert request.config.retry_max_elapsed_time_s == 7.0

    @pytest.mark.asyncio
    async def test_follows_the_system_trust_store_setting(self, monkeypatch) -> None:
        config = build_test_agere_config(enable_system_trust_store=True)
        completion = FakeUtilityCompletion("ok").install(monkeypatch)

        await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
        )

        [request] = completion.requests
        assert request.config.enable_system_trust_store is True

    @pytest.mark.asyncio
    async def test_propagates_completion_errors(self, monkeypatch) -> None:
        config = build_test_agere_config()
        FakeUtilityCompletion(error=RuntimeError("boom")).install(monkeypatch)

        with pytest.raises(RuntimeError, match="boom"):
            await run_utility_completion(
                config=config,
                system_prompt="system",
                user_content="user",
                max_tokens=24,
                request_timeout_seconds=1.0,
                retry_budget_seconds=0.0,
            )

    @pytest.mark.asyncio
    async def test_skip_if_no_key_returns_none_without_a_request(
        self, monkeypatch
    ) -> None:
        config = build_test_agere_config()
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

        FakeUtilityCompletion(error=AssertionError("no request without a key")).install(
            monkeypatch
        )

        content = await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
            skip_if_no_key=True,
        )

        assert content is None

    @pytest.mark.asyncio
    async def test_skip_if_no_key_runs_for_keyless_local_provider(
        self, monkeypatch
    ) -> None:
        # A local provider declares no api_key_env_var; it needs no key, so the
        # skip must not fire even though resolve_api_key("") is always None.
        config = build_test_agere_config(
            providers=[
                ProviderConfig(
                    name="local",
                    api_base="http://localhost:8080/v1",
                    api_key_env_var="",
                )
            ],
            models=[ModelConfig(name="local-model", provider="local", alias="local")],
            active_model="local",
        )
        FakeUtilityCompletion("named").install(monkeypatch)

        content = await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
            skip_if_no_key=True,
        )

        assert content == "named"

    @pytest.mark.asyncio
    async def test_skip_if_no_key_runs_when_key_present(self, monkeypatch) -> None:
        config = build_test_agere_config()
        monkeypatch.setenv("OPENAI_API_KEY", "present")
        FakeUtilityCompletion("named").install(monkeypatch)

        content = await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
            skip_if_no_key=True,
        )

        assert content == "named"

    @pytest.mark.asyncio
    async def test_call_type_rides_the_request_metadata(self, monkeypatch) -> None:
        completion = FakeUtilityCompletion("ok").install(monkeypatch)
        config = build_test_agere_config()

        await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
            call_type="worktree_title",
            session_id="session-123",
        )

        metadata = completion.requests[0].metadata
        assert metadata is not None
        assert metadata["call_type"] == "worktree_title"
        assert metadata["session_id"] == "session-123"
        # Worktree naming runs before a session exists: no telemetry client, so
        # the call rides the request metadata alone.
        completion = FakeUtilityCompletion("ok").install(monkeypatch)
        config = build_test_agere_config()

        await run_utility_completion(
            config=config,
            system_prompt="system",
            user_content="user",
            max_tokens=24,
            request_timeout_seconds=1.0,
            retry_budget_seconds=0.0,
            call_type="worktree_title",
        )

        metadata = completion.requests[0].metadata
        assert metadata is not None
        assert metadata["call_type"] == "worktree_title"
