"""The connection's credential for utility calls."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agere.utils.api_keys import resolve_api_key, session_credentials

if TYPE_CHECKING:
    from agere.core.config import AgereConfigSchema, ProviderConfig
    from agere.core.config.orchestrator import ConfigOrchestrator
    from agere_local_harness.agere import ProviderCredentialProvider

__all__ = [
    "UtilityCredentials",
    "UtilityCredentialsFactory",
    "credential_identity",
    "holds_credential",
    "resolve_credential_identity",
]


@dataclass(frozen=True, slots=True)
class UtilityCredentials:
    for_provider: Callable[[str], ProviderCredentialProvider]
    run_keys: Mapping[str, str] | None = None
    prepare_config: (
        Callable[[ConfigOrchestrator[AgereConfigSchema]], Awaitable[None]] | None
    ) = None


type UtilityCredentialsFactory = Callable[
    [ConfigOrchestrator[AgereConfigSchema]], UtilityCredentials
]


def holds_credential(
    provider: ProviderConfig, credentials: UtilityCredentials | None
) -> bool:
    return not provider.api_key_env_var or bool(_api_key(provider, credentials))


def credential_identity(
    provider: ProviderConfig, credentials: UtilityCredentials | None
) -> str:
    return _api_key(provider, credentials) or ""


async def resolve_credential_identity(
    provider: ProviderConfig, credentials: UtilityCredentials | None
) -> str:
    return credential_identity(provider, credentials)


def _api_key(
    provider: ProviderConfig, credentials: UtilityCredentials | None
) -> str | None:
    if credentials is not None and credentials.run_keys:
        with session_credentials(credentials.run_keys):
            return resolve_api_key(provider.api_key_env_var)
    return resolve_api_key(provider.api_key_env_var)
