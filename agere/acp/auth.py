from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
import os
from typing import Any, Protocol

from acp.schema import AuthenticateResponse
from keyring.errors import KeyringError

from agere.acp.exceptions import InvalidRequestError
from agere.core.config import (
    DEFAULT_PROVIDERS,
    AgereConfigSchema,
    ProviderConfig,
    build_default_orchestrator,
)
from agere.setup.auth.api_key_persistence import persist_api_key, remove_api_key
from agere.utils.api_keys import ApiKeySource, resolve_api_key_with_origin


class ApiKeyPersister(Protocol):
    def __call__(self, provider: ProviderConfig, api_key: str) -> str: ...


type ApiKeyRemover = Callable[[ProviderConfig], None]
type CredentialsChangedHook = Callable[[], Awaitable[None]]


class AuthStateKind(StrEnum):
    API_KEY = "api_key"
    OS_KEYRING = "os_keyring"
    ENV_FILE = "env_file"
    ENV_VAR = "env_var"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class AuthState:
    kind: AuthStateKind
    can_use_active_provider: bool
    sign_out_available: bool
    provider: ProviderConfig


@dataclass(frozen=True, slots=True)
class AuthStatusReport:
    """Everything the auth/status endpoint reports from local config."""

    state: AuthState
    config_error: str | None = None


class AcpAuthController:
    def __init__(
        self,
        *,
        api_key_persister: ApiKeyPersister = persist_api_key,
        api_key_remover: ApiKeyRemover = remove_api_key,
        environ_before_dotenv_load: Mapping[str, str] | None = None,
        on_credentials_changed: CredentialsChangedHook | None = None,
    ) -> None:
        self._persist_api_key = api_key_persister
        self._remove_api_key = api_key_remover
        self._initial_environment = dict(
            environ_before_dotenv_load
            if environ_before_dotenv_load is not None
            else os.environ
        )
        self._on_credentials_changed = on_credentials_changed

    async def aclose(self) -> None:
        return None

    async def browser_methods(self, *, delegated: bool = False) -> list[Any]:
        del delegated
        return []

    async def authenticate(
        self, method_id: str, arguments: dict[str, Any]
    ) -> AuthenticateResponse:
        if method_id != "api-key":
            raise InvalidRequestError(f"Unsupported auth method: {method_id}")
        api_key = arguments.get("apiKey") or arguments.get("api_key")
        if not isinstance(api_key, str) or not api_key.strip():
            raise InvalidRequestError("API key must be a non-empty string")
        provider, _ = await self._active_provider()
        result = self._persist_api_key(provider, api_key.strip())
        if result != "completed":
            raise InvalidRequestError(f"Could not save API key: {result}")
        await self._credentials_changed()
        return AuthenticateResponse()

    async def status(self) -> AuthState:
        return (await self.status_report()).state

    async def status_report(self) -> AuthStatusReport:
        provider, config_error = await self._active_provider()
        env_key = provider.api_key_env_var
        if not env_key:
            return AuthStatusReport(
                state=AuthState(
                    kind=AuthStateKind.NONE,
                    can_use_active_provider=True,
                    sign_out_available=False,
                    provider=provider,
                ),
                config_error=config_error,
            )
        resolved = await asyncio.to_thread(resolve_api_key_with_origin, env_key)
        if resolved is None:
            return AuthStatusReport(
                state=AuthState(
                    kind=AuthStateKind.NONE,
                    can_use_active_provider=False,
                    sign_out_available=False,
                    provider=provider,
                ),
                config_error=config_error,
            )
        _, origin = resolved
        match origin.source:
            case ApiKeySource.KEYRING:
                kind = AuthStateKind.OS_KEYRING
                sign_out = True
            case ApiKeySource.ENV_FILE:
                kind = AuthStateKind.ENV_FILE
                sign_out = True
            case ApiKeySource.ENVIRONMENT:
                kind = AuthStateKind.ENV_VAR
                sign_out = False
            case _:
                kind = AuthStateKind.API_KEY
                sign_out = False
        return AuthStatusReport(
            state=AuthState(
                kind=kind,
                can_use_active_provider=True,
                sign_out_available=sign_out,
                provider=provider,
            ),
            config_error=config_error,
        )

    async def sign_out(self) -> None:
        report = await self.status_report()
        state = report.state
        if not state.sign_out_available:
            raise InvalidRequestError(
                f"Sign out is not available for auth state: {state.kind.value}"
            )
        try:
            self._remove_api_key(state.provider)
        except KeyringError as exc:
            raise InvalidRequestError(
                f"Failed to remove stored API key: {exc}"
            ) from exc
        await self._credentials_changed()

    async def _credentials_changed(self) -> None:
        if self._on_credentials_changed is not None:
            await self._on_credentials_changed()

    @staticmethod
    async def _active_provider() -> tuple[ProviderConfig, str | None]:
        try:
            orchestrator = await build_default_orchestrator()
            config: AgereConfigSchema = orchestrator.config
            return config.get_active_provider(), None
        except Exception as exc:
            return DEFAULT_PROVIDERS[0], str(exc)
