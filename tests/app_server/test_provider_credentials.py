"""``ProviderCredentialService``: the Agere side of the Harness credential port."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import PropertyMock, patch

import keyring
from keyring.errors import KeyringError
import pytest

from agere.core.config import AgereConfigSchema, ModelConfig, ProviderConfig
from agere.utils.api_keys import ApiKeyOrigin, ApiKeySource
import agere.utils.keyring as keyring_utils
import agere.utils.keyring_reads as keyring_reads
from tests.conftest import build_test_agere_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator

if TYPE_CHECKING:
    from agere.core.config.orchestrator import ConfigOrchestrator

pytest.importorskip("agere_local_harness.agere")

# Both imports sit below the skip because both reach the Harness credential
# port at module scope -- the service implements it, so importing the service
# is importing it. `agere-local-harness` is an optional extra, and an
# environment without it must skip this module rather than fail to collect it.
from agere.app_server._provider_credentials import ProviderCredentialService
from agere_local_harness.agere import (
    ProviderAuthRequired,
    ProviderCredentialSnapshot,
    invalid_api_key_message,
)
from agere_local_harness.agere.adapters.generic._vertex import (
    VERTEX_CREDENTIALS,
    VertexAnthropicAdapter,
    VertexCredentials,
)
from agere_local_harness.agere.completion_profile import ANTHROPIC_VERSION


def _provider(name: str, *, api_style: str = "openai", **kwargs: Any) -> ProviderConfig:
    kwargs.setdefault("api_key_env_var", f"{name.upper()}_KEY")
    return ProviderConfig(
        name=name, api_base=f"https://{name}.example/v1", api_style=api_style, **kwargs
    )


def _vertex_provider() -> ProviderConfig:
    # No key environment variable: Vertex mints a Google ADC token and ignores
    # whatever is configured.
    return _provider(
        "vertex",
        api_style="vertex-anthropic",
        api_key_env_var="",
        project_id="a-project",
        region="us-central1",
    )


def _config(
    *providers: ProviderConfig, active: str | None = None, **kwargs: Any
) -> AgereConfigSchema:
    models = [
        ModelConfig(
            name=f"{provider.name}-model",
            provider=provider.name,
            alias=f"{provider.name}-model",
        )
        for provider in providers
    ]
    return build_test_agere_config(
        providers=list(providers),
        models=models,
        active_model=f"{active or providers[0].name}-model",
        **kwargs,
    )


def _orchestrator(config: AgereConfigSchema) -> ConfigOrchestrator[AgereConfigSchema]:
    return FakeConfigOrchestrator(config)


@pytest.fixture(autouse=True)
def _provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMARY_KEY", "primary-secret")
    monkeypatch.setenv("SECONDARY_KEY", "secondary-secret")


@pytest.mark.asyncio
async def test_resolution_reads_the_orchestrator_on_every_call() -> None:
    """*Prepare*: Two configured providers, the first one active.
    *Do*: Resolve, switch the active model, resolve again.
    *Assert*: The second resolution carries the second provider's key.
    """
    # Prepare
    orchestrator = _orchestrator(
        _config(_provider("primary"), _provider("secondary"), active="primary")
    )
    service = ProviderCredentialService(orchestrator)

    # Do
    before = await service.resolve()
    await orchestrator.set_field("/active_model", "secondary-model")
    after = await service.resolve()

    # Assert
    assert isinstance(before, ProviderCredentialSnapshot)
    assert isinstance(after, ProviderCredentialSnapshot)
    assert before.token == "primary-secret"
    assert after.token == "secondary-secret"
    # A session opened against one provider must not keep speaking to it after
    # ``/config`` switches models mid-session.
    assert before.revision != after.revision


@pytest.mark.asyncio
async def test_a_utility_route_keeps_its_providers_key_after_a_switch() -> None:
    """The route's endpoint is fixed at derivation; its key must not follow the
    live selection to another provider.
    """
    from agere.app_server._runtime import _named_provider

    orchestrator = _orchestrator(
        _config(_provider("primary"), _provider("secondary"), active="primary")
    )
    service = ProviderCredentialService(
        orchestrator, select_provider=_named_provider("primary")
    )

    await orchestrator.set_field("/active_model", "secondary-model")
    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "primary-secret"


def test_a_utility_routes_provider_gone_from_config_raises() -> None:
    from agere.app_server._runtime import _named_provider

    select = _named_provider("removed")

    with pytest.raises(ValueError, match="no longer configured"):
        select(_config(_provider("primary"), active="primary"))


@pytest.mark.asyncio
async def test_select_provider_resolves_a_non_active_provider() -> None:
    """*Prepare*: Two providers, the first active; a service bound to the second.
    *Do*: Resolve.
    *Assert*: The second provider's key is returned, not the active one's.

    Background title generation uses this to run on the Mistral utility provider
    while the session's active provider is something else.
    """
    orchestrator = _orchestrator(
        _config(_provider("primary"), _provider("secondary"), active="primary")
    )
    service = ProviderCredentialService(
        orchestrator,
        select_provider=lambda config: next(
            provider for provider in config.providers if provider.name == "secondary"
        ),
    )

    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "secondary-secret"


@pytest.mark.asyncio
async def test_a_missing_key_is_a_state_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider whose key environment variable is unset.
    *Do*: Resolve.
    *Assert*: An authorization-required state naming the provider and variable.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    # Unset after the config is built: the schema itself refuses to validate a
    # provider whose key is missing, which is the session-open path, not this one.
    monkeypatch.delenv("PRIMARY_KEY")

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert result.provider == "primary"
    assert "PRIMARY_KEY" in result.message


@pytest.mark.asyncio
async def test_an_unreadable_keyring_is_named_instead_of_a_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    monkeypatch.delenv("PRIMARY_KEY")

    def _locked(service_name: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked)

    result = await service.resolve()

    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "Can't read PRIMARY_KEY from the system keyring" in result.message
    assert "keychain locked" in result.message
    assert "Missing PRIMARY_KEY" not in result.message


@pytest.mark.asyncio
async def test_a_turn_after_the_keyring_is_unlocked_reads_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    monkeypatch.delenv("PRIMARY_KEY")
    elapsed = [0.0]
    real_monotonic = keyring_utils.time.monotonic
    monkeypatch.setattr(
        keyring_utils.time, "monotonic", lambda: real_monotonic() + elapsed[0]
    )
    locked = True

    def _get(service_name: str, username: str) -> str | None:
        if locked:
            raise KeyringError("keychain locked")
        return "unlocked-key"

    monkeypatch.setattr(keyring, "get_password", _get)
    assert isinstance(await service.resolve(), ProviderAuthRequired)

    locked = False
    elapsed[0] = keyring_utils.READ_FAILURE_TTL_SECONDS

    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert keyring_utils.keyring_read_failure("PRIMARY_KEY") is None


@pytest.mark.asyncio
async def test_a_provider_without_a_key_requirement_resolves_empty_credentials() -> (
    None
):
    """A keyless local provider resolves without asking the client to sign in."""
    provider = _provider("local", api_key_env_var="")
    service = ProviderCredentialService(_orchestrator(_config(provider)))

    result = await service.resolve()

    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token is None
    assert dict(result.headers) == {}
    assert result.api_key_source is None


@pytest.mark.asyncio
async def test_a_rejected_credential_is_not_offered_again() -> None:
    """*Prepare*: A resolved credential the provider then refuses.
    *Do*: Report the rejection and resolve again.
    *Assert*: The same material is withheld rather than re-sent.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)

    # Do
    await service.reject(
        observed_revision=resolved.revision, reason="http_unauthorized"
    )
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"
    assert result.provider == "primary"
    # Nothing recoverable about the key itself reaches the client.
    assert "primary-secret" not in result.message


@pytest.mark.asyncio
async def test_a_replaced_credential_clears_the_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A rejected credential.
    *Do*: Re-export the environment variable with new material and resolve.
    *Assert*: The new key is offered without reopening the session.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    await service.reject(
        observed_revision=resolved.revision, reason="http_unauthorized"
    )

    # Do
    monkeypatch.setenv("PRIMARY_KEY", "repaired-secret")
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "repaired-secret"


@pytest.mark.asyncio
async def test_a_stale_rejection_does_not_discard_fresh_material(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A credential resolved before the user replaced it.
    *Do*: Report the rejection of the superseded revision, then resolve.
    *Assert*: The replacement survives — a late 401 cannot revoke it.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    in_flight = await service.resolve()
    assert isinstance(in_flight, ProviderCredentialSnapshot)
    monkeypatch.setenv("PRIMARY_KEY", "repaired-secret")

    # Do
    await service.reject(
        observed_revision=in_flight.revision, reason="http_unauthorized"
    )
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.token == "repaired-secret"


@pytest.mark.asyncio
async def test_a_client_key_refused_after_its_request_is_not_offered_again() -> None:
    """*Prepare*: A shared server whose process exports its own key, and a
      session of a client with another key, resolved outside its requests as
      model calls are.
    *Do*: Report a 401 for the client's key, outside its requests too, and
      resolve again.
    *Assert*: The client's key is withheld, never taken as replaced by the
      process's.
    """
    from agere.utils.session_environment import SessionEnvironment

    # Prepare
    service = ProviderCredentialService(
        _orchestrator(_config(_provider("primary"))),
        environment=SessionEnvironment.from_client({"PRIMARY_KEY": "client-secret"}),
    )
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.token == "client-secret"

    # Do
    await service.reject(
        observed_revision=resolved.revision, reason="http_unauthorized"
    )
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "rejected"


@pytest.mark.asyncio
async def test_a_vertex_rejection_drops_the_shared_google_credential() -> None:
    """*Prepare*: A Vertex provider whose process-wide credential is minted.
    *Do*: Report a rejection of the minted token.
    *Assert*: The shared credential is cleared so the next call re-mints.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()
        assert isinstance(resolved, ProviderCredentialSnapshot)
        VERTEX_CREDENTIALS._credentials = object()  # pyright: ignore[reportAttributeAccessIssue]

        # Do
        await service.reject(
            observed_revision=resolved.revision, reason="http_unauthorized"
        )

    # Assert
    assert VertexAnthropicAdapter().credentials is VERTEX_CREDENTIALS
    assert VERTEX_CREDENTIALS._credentials is None


@pytest.mark.asyncio
async def test_a_refused_request_keeps_the_credential() -> None:
    """*Prepare*: A resolved API key the provider then refuses with a 403.
    *Do*: Report the refusal and resolve again.
    *Assert*: The same key is offered again: a 403 refuses the account or the
      request, so another model or request may pass with it.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)

    # Do
    await service.reject(observed_revision=sent.revision, reason="http_forbidden")
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderCredentialSnapshot)
    assert result.revision == sent.revision


@pytest.mark.asyncio
async def test_a_refused_request_keeps_the_vertex_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Vertex provider whose process-wide credential is minted.
    *Do*: Report a 403 for the minted token.
    *Assert*: The shared credential is kept: a new token cannot lift a refusal
      of the project or the request.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))
    minted = object()
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()
        assert isinstance(resolved, ProviderCredentialSnapshot)
        monkeypatch.setattr(VERTEX_CREDENTIALS, "_credentials", minted)

        # Do
        await service.reject(
            observed_revision=resolved.revision, reason="http_forbidden"
        )

    # Assert
    assert VERTEX_CREDENTIALS._credentials is minted


@pytest.mark.asyncio
async def test_resolution_never_raises() -> None:
    """*Prepare*: A provider whose credential lookup raises.
    *Do*: Resolve.
    *Assert*: The failure arrives as a state, not as an exception.

    An exception here would reach the Harness action executor and fail the turn
    with an untyped error instead of the "sign in" state a client can act on.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))

    # Do
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        side_effect=RuntimeError("no application default credentials"),
    ):
        result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert result.provider == "vertex"


@pytest.mark.asyncio
async def test_an_unresolvable_active_model_is_reported_not_raised() -> None:
    """*Prepare*: A config whose active model names an absent provider.
    *Do*: Resolve.
    *Assert*: An authorization-required state carrying the config's own message.
    """
    # Prepare
    config = _config(_provider("primary"))
    config.providers.clear()
    service = ProviderCredentialService(_orchestrator(config))

    # Do
    result = await service.resolve()

    # Assert
    assert isinstance(result, ProviderAuthRequired)
    assert result.reason == "missing"
    assert "not found in configuration" in result.message


@pytest.mark.asyncio
async def test_a_credential_says_which_source_it_came_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A provider key in the environment, then only in the keyring.
    *Do*: Resolve each.
    *Assert*: The snapshot names the source that answered.

    The variable keys both sources, so it alone cannot say which one did. The
    Harness cannot read Agere's config, and this is what it puts in the message
    a refused credential produces.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))

    # Do
    from_env = await service.resolve()
    monkeypatch.delenv("PRIMARY_KEY")
    monkeypatch.setattr(
        keyring_reads, "get_api_key_from_keyring", lambda _key: "from-the-keyring"
    )
    from_keyring = await service.resolve()

    # Assert
    assert isinstance(from_env, ProviderCredentialSnapshot)
    assert isinstance(from_keyring, ProviderCredentialSnapshot)
    assert from_env.api_key_source == "env var PRIMARY_KEY"
    assert from_keyring.api_key_source == "the keyring"


@pytest.mark.asyncio
async def test_each_session_resolves_its_own_credentials_before_the_process_key() -> (
    None
):
    """*Prepare*: Three services on one config: two with credentials of their
    own for the provider's variable, one without.
    *Do*: Resolve all three at once.
    *Assert*: Each with credentials sends its own, named as the run's; the
    other sends the process's key.
    """
    # Prepare
    orchestrator = _orchestrator(_config(_provider("primary")))
    first = ProviderCredentialService(
        orchestrator, credentials={"PRIMARY_KEY": "run-a-secret"}
    )
    second = ProviderCredentialService(
        orchestrator, credentials={"PRIMARY_KEY": "run-b-secret"}
    )
    plain = ProviderCredentialService(orchestrator)

    # Do
    results = await asyncio.gather(first.resolve(), second.resolve(), plain.resolve())

    # Assert
    assert all(isinstance(result, ProviderCredentialSnapshot) for result in results)
    tokens = [cast(ProviderCredentialSnapshot, result).token for result in results]
    assert tokens == ["run-a-secret", "run-b-secret", "primary-secret"]
    first_result = cast(ProviderCredentialSnapshot, results[0])
    assert first_result.api_key_source == "the run's credential PRIMARY_KEY"


@pytest.mark.asyncio
async def test_the_revision_carries_nothing_of_the_credential() -> None:
    """*Prepare*: A resolved credential.
    *Do*: Read its revision.
    *Assert*: It names the provider and a digest, and never the key.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    provider, _, digest = resolved.revision.partition(":")
    assert provider == "primary"
    assert len(digest) == 16
    assert "primary-secret" not in resolved.revision
    # Nor through the default repr, which is what a traceback prints.
    assert "primary-secret" not in repr(resolved)


@pytest.mark.parametrize(
    ("api_style", "expected"),
    [
        ("openai", {"Authorization": "Bearer primary-secret"}),
        ("openai-responses", {"Authorization": "Bearer primary-secret"}),
        ("reasoning", {"Authorization": "Bearer primary-secret"}),
        (
            "anthropic",
            {"x-api-key": "primary-secret", "anthropic-version": ANTHROPIC_VERSION},
        ),
    ],
)
@pytest.mark.asyncio
async def test_headers_follow_each_api_style(
    api_style: str, expected: dict[str, str]
) -> None:
    """*Prepare*: One provider per ``api_style``.
    *Do*: Resolve a credential.
    *Assert*: The credential headers are the ones that style's API expects.
    """
    # Prepare
    provider = _provider("primary", api_style=api_style)
    service = ProviderCredentialService(_orchestrator(_config(provider)))

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert dict(resolved.headers) == expected


@pytest.mark.asyncio
async def test_vertex_headers_carry_the_minted_token() -> None:
    """*Prepare*: A Vertex provider and a pinned Google ADC token.
    *Do*: Resolve a credential.
    *Assert*: The token goes out as a bearer header, and nothing else.
    """
    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_vertex_provider())))

    # Do
    with patch.object(
        VertexCredentials,
        "access_token",
        new_callable=PropertyMock,
        return_value="adc-token",
    ):
        resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert dict(resolved.headers) == {"Authorization": "Bearer adc-token"}


@pytest.mark.parametrize(
    ("api_key_origin", "sentence"),
    [
        (None, "Invalid API key. Please check your API key and try again."),
        (
            ApiKeyOrigin(ApiKeySource.ENVIRONMENT, "PRIMARY_API_KEY"),
            "Invalid API key (from env var PRIMARY_API_KEY). "
            "Please check your API key and try again.",
        ),
    ],
)
def test_the_unauthorized_message_names_the_key_source(
    api_key_origin: ApiKeyOrigin | None, sentence: str
) -> None:
    """*Prepare*: A credential origin, or none.
    *Do*: Read the message the Harness returns for a rejected credential.
    *Assert*: It is the user-facing sentence, naming the source when known.
    """
    # Prepare
    described = api_key_origin.describe() if api_key_origin else None

    # Do
    message = invalid_api_key_message(described)

    # Assert
    assert message == sentence


@pytest.mark.asyncio
async def test_an_api_key_connection_without_a_key_still_asks_for_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An API-key connection and no key anywhere.
    *Do*: Resolve the model credential.
    *Assert*: The message names the missing key, as before.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[AgereConfigSchema]",
            FakeConfigOrchestrator(build_test_agere_config()),
        )
    )

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "missing"
    assert "MISTRAL_API_KEY" in resolved.message


@pytest.mark.asyncio
async def test_a_rejected_api_key_connection_asks_to_update_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An API-key connection whose key the model refused (401).
    *Do*: Resolve the model credential again.
    *Assert*: The user sees the invalid API key message naming its source, not
      that it is missing.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "refused-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[AgereConfigSchema]",
            FakeConfigOrchestrator(build_test_agere_config()),
        )
    )
    sent = await service.resolve()
    assert isinstance(sent, ProviderCredentialSnapshot)
    await service.reject(observed_revision=sent.revision, reason="http_unauthorized")

    # Do
    resolved = await service.resolve()

    # Assert
    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "rejected"
    assert resolved.message == invalid_api_key_message("env var MISTRAL_API_KEY")


@pytest.mark.asyncio
async def test_a_runs_own_key_wins_on_an_api_key_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "process-api-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[AgereConfigSchema]",
            FakeConfigOrchestrator(build_test_agere_config()),
        ),
        credentials={"MISTRAL_API_KEY": "run-key"},
    )
    resolved = await service.resolve()
    assert isinstance(resolved, ProviderCredentialSnapshot)
    assert resolved.headers == {"Authorization": "Bearer run-key"}


@pytest.mark.asyncio
async def test_a_non_ascii_api_key_asks_to_update_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    monkeypatch.setenv("MISTRAL_API_KEY", "clé-secret")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[AgereConfigSchema]",
            FakeConfigOrchestrator(build_test_agere_config()),
        )
    )

    resolved = await service.resolve()

    assert isinstance(resolved, ProviderAuthRequired)
    assert resolved.reason == "rejected"
    assert "Update the API key" in resolved.message


async def _run_completion_against_response(
    monkeypatch: pytest.MonkeyPatch,
    service: ProviderCredentialService,
    response: Any,
    *,
    backend: str = "mistral",
    provider: str = "mistral",
    model: str = "chat-model",
    api_style: str = "openai",
    base_url: str = "",
    region: str = "",
) -> Any:
    import httpx2

    from agere_local_harness.agere._completion import execute_completion
    from agere_local_harness.agere._runtime_config import (
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
    )
    from agere_local_harness.protocol import (
        RustLLMCallAction,
        RustModelInputUpdate,
        RustModelMessageReplace,
        RustModelToolCatalogReplace,
    )

    async def respond(request: httpx2.Request) -> httpx2.Response:
        return cast(
            "httpx2.Response", response(request) if callable(response) else response
        )

    monkeypatch.setattr(
        httpx2, "AsyncHTTPTransport", lambda **_: httpx2.MockTransport(respond)
    )
    action = RustLLMCallAction(
        action_id="completion-1",
        turn_id="turn-1",
        purpose="agent",
        iteration=0,
        max_iterations=1,
        model_input=RustModelInputUpdate(
            messages=RustModelMessageReplace(messages=[]),
            tool_catalog=RustModelToolCatalogReplace(tools=[]),
        ),
    )
    config = LocalRuntimeAdapterConfig(
        backend=backend,
        provider=provider,
        api_style=api_style,
        base_url=base_url,
        region=region,
        credentials=service,
        active_model=LocalModelRoute(model=model),
        credential_wait_s=0.0,
    )
    return await execute_completion(action, [], [], config)


def _unauthorized_response(correlation_id: str = "corr-401") -> Any:
    import httpx2

    return httpx2.Response(
        401,
        json={"message": "Unauthorized"},
        headers={"mistral-correlation-id": correlation_id},
    )


@pytest.mark.asyncio
async def test_plain_api_key_mid_turn_401_keeps_invalid_api_key_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A plain Mistral API key from the environment whose completion
      call hits HTTP 401 mid-turn.
    *Do*: Execute a completion action through ``agere_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure keeps the exact ``Invalid API key (from env var
      MISTRAL_API_KEY)`` wording, preserved HTTP diagnostics, non-retryable
      ``model_unauthorized`` code, and ACP ``-32000`` error mapping.
    """
    from agere.acp.exceptions import UNAUTHENTICATED, from_public_error
    from agere.app_server.models import PublicError, TurnErrorCode
    from agere_local_harness.protocol import RustCompletionFailedEvent

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "bad-api-key")
    service = ProviderCredentialService(
        cast(
            "ConfigOrchestrator[AgereConfigSchema]",
            FakeConfigOrchestrator(build_test_agere_config()),
        )
    )

    # Do
    event = await _run_completion_against_response(
        monkeypatch, service, _unauthorized_response()
    )

    # Assert
    expected = invalid_api_key_message("env var MISTRAL_API_KEY")
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert event.error.message == expected
    assert isinstance(event.error.details, dict)
    assert event.error.details["httpStatus"] == 401
    assert event.error.details["correlationId"] == "corr-401"
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == expected


@pytest.mark.asyncio
async def test_generic_provider_api_key_mid_turn_401_keeps_invalid_api_key_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A third-party provider using a plain API key from the
      environment whose completion call hits HTTP 401 mid-turn.
    *Do*: Execute a completion action through ``agere_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure keeps the exact ``Invalid API key (from env var
      PRIMARY_KEY)`` wording.
    """
    from agere_local_harness.protocol import RustCompletionFailedEvent

    # Prepare
    service = ProviderCredentialService(_orchestrator(_config(_provider("primary"))))

    # Do
    event = await _run_completion_against_response(
        monkeypatch,
        service,
        _unauthorized_response(),
        backend="generic",
        provider="primary",
        model="primary-model",
    )

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert event.error.message == invalid_api_key_message("env var PRIMARY_KEY")


@pytest.mark.asyncio
async def test_credential_command_repeating_refused_token_mid_turn_surfaces_command_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """*Prepare*: A provider configured with a ``credential_command`` that
      prints the same refused token again after HTTP 401.
    *Do*: Execute a completion action through ``agere_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure surfaces the credential-command rejection wording
      rather than ``Invalid API key``.
    """
    import sys

    from agere.app_server._credential_command import CREDENTIAL_COMMANDS
    from agere_local_harness.protocol import RustCompletionFailedEvent

    # Prepare
    command = [sys.executable, "-c", "print('same-token')", str(tmp_path)]
    provider = _provider("gateway", api_key_env_var="", credential_command=command)
    service = ProviderCredentialService(_orchestrator(_config(provider)))

    try:
        # Do
        event = await _run_completion_against_response(
            monkeypatch,
            service,
            _unauthorized_response(),
            backend="generic",
            provider="gateway",
            model="gateway-model",
        )
    finally:
        CREDENTIAL_COMMANDS.invalidate(command)

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert "credential command" in event.error.message
    assert "Invalid API key" not in event.error.message


@pytest.mark.asyncio
async def test_aws_bedrock_env_mid_turn_expired_token_403_surfaces_aws_message_and_acp_auth_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Bedrock provider using AWS environment variables whose
      completion call hits AWS HTTP 403 ``ExpiredTokenException`` mid-turn.
    *Do*: Execute a completion action through ``agere_local_harness``
      backed by ``ProviderCredentialService``.
    *Assert*: The failure surfaces the AWS credentials wording (never
      ``Invalid API key``) and still maps to ACP ``-32000`` (not forbidden).
    """
    import httpx2

    from agere.acp.exceptions import UNAUTHENTICATED, from_public_error
    from agere.app_server.models import PublicError, TurnErrorCode
    from agere_local_harness.protocol import RustCompletionFailedEvent

    # Prepare
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-example")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    provider = ProviderConfig(
        name="bedrock",
        api_key_env_var="",
        api_style="bedrock-anthropic",
        api_base="https://bedrock-runtime.eu-west-3.amazonaws.com/anthropic",
        region="eu-west-3",
    )
    service = ProviderCredentialService(_orchestrator(_config(provider)))
    aws_403 = httpx2.Response(
        403,
        headers={
            "x-amzn-ErrorType": (
                "ExpiredTokenException:"
                "http://internal.amazon.com/coral/com.amazon.coral.service/"
            )
        },
        json={"message": "The security token included in the request is expired"},
    )

    # Do
    event = await _run_completion_against_response(
        monkeypatch,
        service,
        aws_403,
        backend="generic",
        provider="bedrock",
        model="anthropic.claude-3-5-sonnet",
        api_style="bedrock-anthropic",
        base_url="https://bedrock-runtime.eu-west-3.amazonaws.com/anthropic",
        region="eu-west-3",
    )

    # Assert
    assert isinstance(event, RustCompletionFailedEvent)
    assert event.error.code == "model_unauthorized"
    assert event.error.retryable is False
    assert "AWS_ACCESS_KEY_ID" in event.error.message
    assert "Invalid API key" not in event.error.message
    assert isinstance(event.error.details, dict)
    assert event.error.details["reason"] == "rejected"
    assert event.error.details["httpStatus"] == 403
    acp_error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=event.error.message,
            details=event.error.details,
        )
    )
    assert acp_error.code == UNAUTHENTICATED
    assert str(acp_error) == event.error.message
