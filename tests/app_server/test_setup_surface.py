"""Session-less ``setup/status`` and ``setup/submit-choices`` wire tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import tomllib

import keyring
import pytest
import tomli_w

from agere.app_server._model import validate_wire
from agere.app_server._process_services import ProcessServices
from agere.app_server.client import AppServerClient
from agere.app_server.protocol import (
    SERVER_METHODS,
    AppServerResponseError,
    ProtocolErrorCode,
    SetupProviderView,
    SetupStatusParams,
    SetupStatusResponse,
    SetupSubmitChoicesParams,
    SetupSubmitChoicesResponse,
)
from agere.app_server.provider_auth import ProviderCredentialSourceKind
from agere.core.config import load_dotenv_values
from agere.core.paths import GLOBAL_ENV_FILE
from agere.utils.keyring import clear_api_key_keyring_cache
from tests.app_server._helpers import setup_client
from tests.conftest import get_base_config


async def _status(client: AppServerClient) -> SetupStatusResponse:
    return validate_wire(
        SetupStatusResponse, await client.request("setup/status", SetupStatusParams())
    )


@pytest.mark.asyncio
async def test_setup_status_has_api_key_true_from_keyring_only(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: "keyring-key"
    )
    clear_api_key_keyring_cache()
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.has_api_key is True


@pytest.fixture
def restore_env_value_origins() -> Iterator[None]:
    import agere.core.config.agere_schema as agere_schema

    snapshot = dict(agere_schema._ENV_VALUE_ORIGINS)
    yield
    agere_schema._ENV_VALUE_ORIGINS.clear()
    agere_schema._ENV_VALUE_ORIGINS.update(snapshot)


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_env_value_origins")
async def test_setup_status_reports_a_shell_key_over_a_different_env_file_key(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """The shell key wins over ``.env``: a key setup saves would be shadowed."""
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=file-key\n")
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    load_dotenv_values(GLOBAL_ENV_FILE.path)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.active_credential_source is ProviderCredentialSourceKind.PROCESS_ENV


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_env_value_origins")
async def test_setup_status_reports_a_key_loaded_from_the_env_file(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=file-key\n")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    load_dotenv_values(GLOBAL_ENV_FILE.path)

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    assert (
        response.active_credential_source
        is ProviderCredentialSourceKind.AGERE_HOME_ENV_FILE
    )


@pytest.mark.asyncio
async def test_setup_status_carries_the_pinned_console_url(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # The admin pin is normalized to an origin (the trailing slash drops).
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "https://console.acme.internal/")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.pinned_console_url == "https://console.acme.internal"


@pytest.mark.asyncio
async def test_setup_status_normalizes_a_scheme_less_pinned_console_url(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # A bare domain is upgraded to https:// before it rides the wire.
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.pinned_console_url == "https://console.acme.internal"


@pytest.mark.asyncio
async def test_setup_status_pinned_console_url_defaults_to_none(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.delenv("AGERE_CUSTOM_CONSOLE_URL", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.pinned_console_url is None


@pytest.mark.asyncio
async def test_setup_status_ignores_an_invalid_pinned_console_url(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "not a url")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.pinned_console_url is None


def _write_console_base_url(config_dir: Path, console_base_url: str) -> str:
    config_file = config_dir / "config.toml"
    base = tomllib.loads(config_file.read_text(encoding="utf-8"))
    base["console_base_url"] = console_base_url
    content = tomli_w.dumps(base)
    config_file.write_text(content, encoding="utf-8")
    return content


@pytest.mark.asyncio
async def test_setup_status_signs_in_on_the_configured_console(
    config_dir: Path, process_services: ProcessServices
) -> None:
    _write_console_base_url(config_dir, "https://console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.provider.browser_auth_base_url == "https://console.acme.internal"
    assert response.provider.browser_auth_api_base_url == (
        "https://console.acme.internal/api"
    )
    assert response.provider.browser_auth_allow_origin_rewrite is False
    assert response.sign_in_urls_derived is True


@pytest.mark.asyncio
async def test_setup_submit_choices_persists_only_drifted_fields(
    config_dir: Path, process_services: ProcessServices
) -> None:
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = await _status(client)
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices",
                SetupSubmitChoicesParams(
                    provider=status.provider.model_copy(
                        update={"browser_auth_base_url": "https://custom.example"}
                    ),
                    console_base_url="https://custom.example",
                    theme=status.theme,
                ),
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    # Keyed upsert by name: the provider entry is replaced, not appended.
    assert [provider["name"] for provider in persisted["providers"]] == ["mistral"]
    assert persisted["providers"][0]["browser_auth_base_url"] == (
        "https://custom.example"
    )
    assert persisted["console_base_url"] == "https://custom.example"
    assert persisted["theme"] == status.theme
    # No agere_base_url drift, so the field is never pinned into config.toml.
    assert "agere_base_url" not in persisted


@pytest.mark.asyncio
async def test_setup_submit_choices_unknown_provider_persists_fresh_view(
    config_dir: Path, process_services: ProcessServices
) -> None:
    """A provider name absent from config starts a fresh provider merged from
    the six wizard-visible fields; exclude_defaults pins nothing else.
    """
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices",
                SetupSubmitChoicesParams(
                    provider=SetupProviderView(
                        name="acme",
                        api_base="https://acme.example/v1",
                        api_key_env_var="ACME_API_KEY",
                        browser_auth_base_url="https://console.acme.example",
                    )
                ),
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    providers = {provider["name"]: provider for provider in persisted["providers"]}
    # The fresh provider carries exactly the wizard's view: the untouched
    # settings (backend, api_style, ...) stay out of the payload entirely.
    assert providers["acme"] == {
        "name": "acme",
        "api_base": "https://acme.example/v1",
        "api_key_env_var": "ACME_API_KEY",
        "browser_auth_base_url": "https://console.acme.example",
    }


@pytest.mark.asyncio
async def test_setup_submit_choices_preserves_pinned_api_base_with_other_drift(
    config_dir: Path, process_services: ProcessServices
) -> None:
    """With preserve_api_base = true and another view field drifting, the
    provider persist still runs, keeps the pinned api_base, and round-trips
    the flag itself.
    """
    config_file = config_dir / "config.toml"
    base = tomllib.loads(config_file.read_text(encoding="utf-8"))
    base["providers"][0]["api_base"] = "https://connector.internal.example:443/v1"
    base["providers"][0]["preserve_api_base"] = True
    config_file.write_text(tomli_w.dumps(base), encoding="utf-8")

    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = await _status(client)
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices",
                SetupSubmitChoicesParams(
                    provider=status.provider.model_copy(
                        update={
                            "api_base": "https://api.tenant.example/v1",
                            "browser_auth_base_url": "https://console.internal.example",
                        }
                    )
                ),
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads(config_file.read_text(encoding="utf-8"))
    assert persisted["providers"][0]["api_base"] == (
        "https://connector.internal.example:443/v1"
    )
    assert persisted["providers"][0]["preserve_api_base"] is True
    assert persisted["providers"][0]["browser_auth_base_url"] == (
        "https://console.internal.example"
    )


@pytest.mark.asyncio
async def test_setup_submit_choices_pin_wins_over_a_drifted_console_url(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    # A drifted client cannot persist another deployment: the pin is forced
    # over the submitted console URL (and derived onto the provider).
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "https://console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = await _status(client)
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices",
                SetupSubmitChoicesParams(
                    provider=status.provider, console_base_url="https://evil.example"
                ),
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    assert persisted["console_base_url"] == "https://console.acme.internal"
    assert persisted["providers"][0]["browser_auth_base_url"] == (
        "https://console.acme.internal"
    )
    assert persisted["providers"][0]["browser_auth_api_base_url"] == (
        "https://console.acme.internal/api"
    )
    # The pin never touches the LLM API base.
    assert persisted["providers"][0]["api_base"] == "https://api.mistral.ai/v1"


@pytest.mark.asyncio
async def test_setup_submit_choices_pin_wins_over_drifted_provider_urls(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    # The provider view's browser-auth URLs are pinned too: they choose where
    # the browser sign-in lands. A scheme-less pin upgrades to https://.
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = await _status(client)
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices",
                SetupSubmitChoicesParams(
                    provider=status.provider.model_copy(
                        update={
                            "browser_auth_base_url": "https://evil.example",
                            "browser_auth_api_base_url": "https://evil.example/api",
                            "browser_auth_allow_origin_rewrite": True,
                        }
                    ),
                    console_base_url="https://evil.example",
                ),
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    assert persisted["console_base_url"] == "https://console.acme.internal"
    assert persisted["providers"][0]["browser_auth_base_url"] == (
        "https://console.acme.internal"
    )
    assert persisted["providers"][0]["browser_auth_api_base_url"] == (
        "https://console.acme.internal/api"
    )
    # Same-origin pin: no rewrite, so the default is simply not written.
    assert (
        persisted["providers"][0].get("browser_auth_allow_origin_rewrite") is not True
    )


@pytest.mark.asyncio
async def test_setup_submit_choices_pin_forces_the_console_url_when_absent(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    # Even a client that submits no console URL lands on the pin: the admin
    # pin is the deployment, not a prefill suggestion.
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "https://console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request("setup/submit-choices", SetupSubmitChoicesParams()),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    assert persisted["console_base_url"] == "https://console.acme.internal"
    # No provider view: the merged seed provider still gets the pin's
    # browser-auth URLs, so the persisted config points at the pin end to end.
    assert persisted["providers"][0]["browser_auth_base_url"] == (
        "https://console.acme.internal"
    )


@pytest.mark.asyncio
async def test_setup_submit_choices_pin_preserves_a_split_horizon_api_base(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    # A split-horizon deployment behind the pin keeps its CLI-reachable
    # connector: the pin fixes the browser sign-in host, not the API base.
    config = get_base_config()
    config["providers"][0].update({
        "browser_auth_base_url": "https://console.acme.internal",
        "browser_auth_api_base_url": "https://connector.acme.internal/api",
        "browser_auth_allow_origin_rewrite": True,
    })
    (config_dir / "config.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    monkeypatch.setenv("AGERE_CUSTOM_CONSOLE_URL", "https://console.acme.internal")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        status = await _status(client)
        response = validate_wire(
            SetupSubmitChoicesResponse,
            await client.request(
                "setup/submit-choices",
                SetupSubmitChoicesParams(provider=status.provider),
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.outcome == "completed"
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    provider = persisted["providers"][0]
    assert provider["browser_auth_base_url"] == "https://console.acme.internal"
    assert (
        provider["browser_auth_api_base_url"] == "https://connector.acme.internal/api"
    )
    assert provider["browser_auth_allow_origin_rewrite"] is True
    # Account calls keep the CLI-reachable connector origin, not the
    # browser-only console host.
    assert persisted["console_base_url"] == "https://connector.acme.internal"
    # The pin never touches the LLM API base.
    assert provider["api_base"] == "https://api.mistral.ai/v1"


@pytest.mark.asyncio
async def test_setup_status_seeds_the_named_provider_not_the_active_one(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """The failed session's handshake names the provider on ``setup/status``.

    The wizard must seed for the provider that actually lacks a key (an
    ``--agent`` run's config layering can differ from the active provider),
    resolved through the runtime's own ``_named_provider`` path.
    """
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = validate_wire(
            SetupStatusResponse,
            await client.request(
                "setup/status", SetupStatusParams(provider="llamacpp")
            ),
        )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.provider.name == "llamacpp"
    assert response.provider.api_base == "http://127.0.0.1:8080/v1"
    assert response.supports_browser_sign_in is False


@pytest.mark.asyncio
async def test_setup_status_offers_mistral_next_to_a_non_mistral_active_provider(
    config_dir: Path, process_services: ProcessServices
) -> None:
    config = get_base_config()
    config["providers"].append({
        "name": "litellm",
        "api_base": "http://localhost:4000/v1",
        "api_key_env_var": "LITELLM_API_KEY",
    })
    config["models"].append({
        "name": "gpt-5",
        "provider": "litellm",
        "alias": "litellm-gpt",
    })
    config["active_model"] = "litellm-gpt"
    (config_dir / "config.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.provider.name == "litellm"
    assert response.supports_browser_sign_in is False
    assert response.mistral_provider is not None
    assert response.mistral_provider.name == "mistral"
    assert response.mistral_provider.browser_auth_base_url == (
        "https://console.mistral.ai"
    )


@pytest.mark.asyncio
async def test_setup_status_offers_mistral_on_the_configured_console(
    config_dir: Path, process_services: ProcessServices
) -> None:
    config = get_base_config()
    config["console_base_url"] = "https://console.acme.internal"
    config["providers"].append({
        "name": "litellm",
        "api_base": "http://localhost:4000/v1",
        "api_key_env_var": "LITELLM_API_KEY",
    })
    config["models"].append({
        "name": "gpt-5",
        "provider": "litellm",
        "alias": "litellm-gpt",
    })
    config["active_model"] = "litellm-gpt"
    (config_dir / "config.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.sign_in_urls_derived is False
    assert response.mistral_provider is not None
    assert response.mistral_provider.browser_auth_base_url == (
        "https://console.acme.internal"
    )
    assert response.mistral_sign_in_urls_derived is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_env_value_origins")
async def test_setup_status_reports_the_offered_mistral_provider_shell_key(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """The offered Mistral provider's own shell key, not the seeded one's."""
    config = get_base_config()
    config["providers"].append({
        "name": "litellm",
        "api_base": "http://localhost:4000/v1",
        "api_key_env_var": "LITELLM_API_KEY",
    })
    config["models"].append({
        "name": "gpt-5",
        "provider": "litellm",
        "alias": "litellm-gpt",
    })
    config["active_model"] = "litellm-gpt"
    (config_dir / "config.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    monkeypatch.setenv("MISTRAL_API_KEY", "shell-key")
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.active_credential_source is None
    assert (
        response.mistral_active_credential_source
        is ProviderCredentialSourceKind.PROCESS_ENV
    )


@pytest.mark.asyncio
async def test_setup_status_offers_no_extra_provider_for_mistral(
    process_services: ProcessServices,
) -> None:
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        response = await _status(client)
    finally:
        await client_transport.close()
        await server_transport.close()

    assert response.mistral_provider is None


@pytest.mark.asyncio
async def test_setup_status_rejects_an_unknown_named_provider(
    process_services: ProcessServices,
) -> None:
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request(
                "setup/status", SetupStatusParams(provider="no-such-provider")
            )
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_server_without_setup_methods_answers_method_not_found(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, process_services: ProcessServices
) -> None:
    """The old-server half of the ``setup/*`` version skew (ADR 0014).

    ``setup/*`` is additive: an old server never advertised the methods, so a
    newer client's request dies as a typed method-not-found error and nothing
    is written. The client surfaces that as setup-unavailable; it never falls
    back to writing credentials locally.
    """
    monkeypatch.setattr(
        "agere.app_server.server.SERVER_METHODS",
        tuple(method for method in SERVER_METHODS if not method.startswith("setup/")),
    )
    client, client_transport, server_transport = await setup_client(
        process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError) as exc_info:
            await client.request("setup/status", SetupStatusParams())
    finally:
        await client_transport.close()
        await server_transport.close()

    assert exc_info.value.error.code is ProtocolErrorCode.METHOD_NOT_FOUND
    assert tomllib.loads((config_dir / "config.toml").read_text()) == get_base_config()
