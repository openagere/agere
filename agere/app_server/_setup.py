"""Session-less ``setup/*`` methods for API-key and theme persistence."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agere.app_server._dispatch import RequestFailure, method_not_found
from agere.app_server._model import ProtocolModel, validate_wire
from agere.app_server._provider_auth import active_credential_source, exports_same_key
from agere.app_server.protocol import (
    ProtocolErrorCode,
    SetupLoadCredentialParams,
    SetupLogoutParams,
    SetupLogoutResponse,
    SetupProviderView,
    SetupStatusParams,
    SetupStatusResponse,
    SetupStoreCredentialParams,
    SetupStoreCredentialResponse,
    SetupSubmitChoicesParams,
    SetupSubmitChoicesResponse,
)
from agere.core.config import (
    DEFAULT_ACTIVE_MODEL_CONFIG,
    DEFAULT_PROVIDERS,
    AgereConfigSchema,
    ProviderConfig,
    build_default_orchestrator,
)
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.observability.logging import logger
from agere.setup.auth.api_key_persistence import load_api_key, persist_api_key
from agere.utils.api_keys import has_provider_credential
from agere.utils.keyring_reads import after_keyring_reads

if TYPE_CHECKING:
    from agere.app_server._connection_protocol import ClientInfo

_THEME_FIELD = "/theme"


class SetupRequestHandler:
    """The pre-session setup surface: seed snapshot, key store, choice submit."""

    def __init__(
        self,
        harness_files: HarnessFilesManager,
        session_orchestrator: Callable[
            [str | None], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        self._harness_files = harness_files
        self._session_orchestrator = session_orchestrator

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo,
        on_auth_mechanism_selected: object = None,
        clear_oidc: object = None,
        desktop_credentials: bool = False,
    ) -> ProtocolModel:
        del client_info, on_auth_mechanism_selected, clear_oidc, desktop_credentials
        match method:
            case "setup/logout":
                validate_wire(SetupLogoutParams, raw_params)
                return SetupLogoutResponse(
                    signed_out=False,
                    cleared_oidc=False,
                    cleared_api_key=False,
                    env_var_still_set=None,
                )
            case "setup/status":
                params = validate_wire(SetupStatusParams, raw_params)
                return await self._status(params)
            case "setup/store-credential":
                params = validate_wire(SetupStoreCredentialParams, raw_params)
                return await self._store_credential(params)
            case "setup/load-credential":
                params = validate_wire(SetupLoadCredentialParams, raw_params)
                return await self._load_credential(params)
            case "setup/submit-choices":
                params = validate_wire(SetupSubmitChoicesParams, raw_params)
                return await self._submit_choices(params)
            case _:
                raise method_not_found(method)

    async def _orchestrator(self) -> ConfigOrchestrator[AgereConfigSchema]:
        return await build_default_orchestrator(harness_files=self._harness_files)

    async def _status(self, params: SetupStatusParams) -> SetupStatusResponse:
        config = (await self._orchestrator()).config
        provider = (
            _active_provider(config)
            if params.provider is None
            else _named_provider(config, params.provider)
        )
        return SetupStatusResponse(
            provider=_provider_view(provider),
            console_base_url="",
            agere_base_url="",
            active_model=_active_model(config),
            theme=config.theme,
            supports_browser_sign_in=False,
            has_api_key=await after_keyring_reads(
                lambda: has_provider_credential(provider)
            ),
            enable_system_trust_store=config.enable_system_trust_store,
            pinned_console_url=None,
            sign_in_urls_derived=False,
            mistral_provider=None,
            mistral_sign_in_urls_derived=False,
            oidc_enabled=False,
            oidc_flow=None,
            allow_mistral_api_key_setup=None,
            active_credential_source=await active_credential_source(provider),
            mistral_active_credential_source=None,
        )

    async def _store_credential(
        self, params: SetupStoreCredentialParams
    ) -> SetupStoreCredentialResponse:
        orchestrator = await self._credential_orchestrator(params)
        provider = _named_provider(orchestrator.config, params.provider)
        outcome = persist_api_key(provider, params.api_key)
        response = _store_response(outcome)
        if response.outcome == "completed" and exports_same_key(
            provider.api_key_env_var, params.api_key
        ):
            response = response.model_copy(update={"same_as_process_env": True})
        return response

    async def _load_credential(
        self, params: SetupLoadCredentialParams
    ) -> SetupStoreCredentialResponse:
        orchestrator = await self._credential_orchestrator(params)
        provider = _named_provider(orchestrator.config, params.provider)
        return _store_response(load_api_key(provider, params.api_key))

    async def _credential_orchestrator(
        self, params: SetupStoreCredentialParams | SetupLoadCredentialParams
    ) -> ConfigOrchestrator[AgereConfigSchema]:
        if params.cwd is None:
            wizard = await self._orchestrator()
            if _has_provider(wizard.config, params.provider):
                return wizard
        return await self._session_orchestrator(params.cwd)

    async def _submit_choices(
        self, params: SetupSubmitChoicesParams
    ) -> SetupSubmitChoicesResponse:
        failures: list[str] = []
        if params.theme is not None:
            failures.extend(await self._apply_theme(params.theme))
        if failures:
            return SetupSubmitChoicesResponse(
                outcome="provider_config_error", failures=failures
            )
        return SetupSubmitChoicesResponse(outcome="completed")

    async def _apply_theme(self, theme: str) -> list[str]:
        orchestrator = await self._orchestrator()
        failures = await orchestrator.set_field(
            _THEME_FIELD, theme, reason="onboarding"
        )
        if not failures:
            return []
        for failure in failures:
            logger.error("Failed to persist theme to config", exc_info=failure)
        return ["theme"]


def _active_provider(config: AgereConfigSchema) -> ProviderConfig:
    try:
        return config.get_provider_for_model(config.get_active_model())
    except ValueError:
        return config.providers[0] if config.providers else DEFAULT_PROVIDERS[0]


def _provider_view(provider: ProviderConfig) -> SetupProviderView:
    return SetupProviderView(
        name=provider.name,
        api_base=provider.api_base,
        api_key_env_var=provider.api_key_env_var,
        browser_auth_base_url=None,
        browser_auth_api_base_url=None,
        browser_auth_allow_origin_rewrite=False,
        allow_mistral_api_key_setup=None,
    )


def _active_model(config: AgereConfigSchema) -> str:
    try:
        return config.get_active_model().alias
    except ValueError:
        return DEFAULT_ACTIVE_MODEL_CONFIG.alias


def _has_provider(config: AgereConfigSchema, name: str) -> bool:
    return any(p.name == name for p in (*config.providers, *DEFAULT_PROVIDERS))


def _named_provider(config: AgereConfigSchema, name: str) -> ProviderConfig:
    for provider in (*config.providers, *DEFAULT_PROVIDERS):
        if provider.name == name:
            return provider
    raise RequestFailure(
        ProtocolErrorCode.INVALID_PARAMS, f"Unknown setup provider: {name}"
    )


def _store_response(outcome: str) -> SetupStoreCredentialResponse:
    if outcome == "completed":
        return SetupStoreCredentialResponse(outcome="completed")
    if outcome.startswith("env_var_error:"):
        return SetupStoreCredentialResponse(
            outcome="env_var_error", detail=outcome.removeprefix("env_var_error:")
        )
    if outcome.startswith("save_error:"):
        return SetupStoreCredentialResponse(
            outcome="save_error", detail=outcome.removeprefix("save_error:")
        )
    raise RuntimeError(f"Unexpected API key persist outcome: {outcome}")
