"""Resolves the active provider's credential for a live Unified session.

The Harness is forbidden to read a keyring, a ``.env`` file, or a
``ProviderConfig``, so it holds a port and Agere holds this service. Resolution
happens at the point of a model call rather than at session open, because a
credential that can expire mid-session cannot be a value frozen into a
derivation: a Google ADC token outlives its session by roughly an hour, and a
re-exported environment variable or a ``/config`` provider switch has no
derivation to ride in on.
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractContextManager, nullcontext
from hashlib import sha256
from typing import TYPE_CHECKING

from agere.app_server._credential_command import (
    CREDENTIAL_COMMANDS,
    CredentialCommandError,
    CredentialCommandUnavailable,
)
from agere.core.config.models import MissingAPIKeyError
from agere.observability.logging import logger
from agere.utils.api_keys import (
    credential_set,
    resolve_api_key_with_origin,
    session_credentials,
)
from agere.utils.keyring import keyring_read_failure
from agere.utils.session_environment import (
    SessionEnvironment,
    current_session_environment,
    using_session_environment,
)
from agere_local_harness.agere import (
    AwsCredentials,
    ProviderAuthRequired,
    ProviderCredentialResult,
    ProviderCredentialSnapshot,
    invalid_api_key_message,
)
from agere_local_harness.agere.completion_profile import ANTHROPIC_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from agere.core.config import AgereConfigSchema, ProviderConfig
    from agere.core.config.orchestrator import ConfigOrchestrator
    from agere_local_harness.agere import ProviderRejectionReason

    ProviderSelector = Callable[[AgereConfigSchema], ProviderConfig]

__all__ = ["ProviderCredentialService"]

_BEARER_STYLES = frozenset({"openai", "openai-responses", "reasoning"})


# The standard AWS variables, read for a Bedrock provider with neither a
# command nor a key variable.
_AWS_ACCESS_KEY_ID = "AWS_ACCESS_KEY_ID"
_AWS_SECRET_ACCESS_KEY = "AWS_SECRET_ACCESS_KEY"
_AWS_SESSION_TOKEN = "AWS_SESSION_TOKEN"


class ProviderCredentialService:
    """Agere's implementation of the Harness provider credential port.

    Reads the orchestrator on every resolution, so a provider switch, a
    re-exported environment variable and a Google ADC refresh are all picked up
    at the next model call without reopening the session.
    """

    def __init__(
        self,
        orchestrator: ConfigOrchestrator[AgereConfigSchema],
        *,
        select_provider: ProviderSelector | None = None,
        credentials: Mapping[str, str] | None = None,
        environment: SessionEnvironment | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self._credentials = credentials
        self._environment = environment or current_session_environment()
        self._select_provider = select_provider or _active_provider
        self._rejected: dict[str, str] = {}
        self._lock = asyncio.Lock()

    @property
    def session_environment(self) -> SessionEnvironment | None:
        return self._environment

    def _in_environment(self) -> AbstractContextManager[None]:
        """Run inside the environment of the client that opened the session:
        model calls, and the 401s they get back, arrive outside its requests.
        """
        if self._environment is None:
            return nullcontext()
        return using_session_environment(self._environment)

    async def resolve(self) -> ProviderCredentialResult:
        try:
            with self._in_environment():
                return await self._resolve()
        except CredentialCommandUnavailable as exc:
            # The helper failed or timed out, which may pass on its own. The
            # Harness waits for it, then fails the turn as one worth retrying.
            return ProviderAuthRequired(
                reason="unavailable", provider=self._provider_name(), message=str(exc)
            )
        except Exception as exc:
            # Never propagate: an exception out of here reaches the action
            # executor and fails the turn with an untyped error instead of the
            # typed "sign in" state the client knows how to act on.
            provider_name = self._provider_name()
            return ProviderAuthRequired(
                reason="missing", provider=provider_name, message=str(exc)
            )

    async def _resolve(self) -> ProviderCredentialResult:
        config = self._orchestrator.config
        try:
            provider = self._select_provider(config)
        except ValueError as exc:
            return ProviderAuthRequired(reason="missing", provider="", message=str(exc))

        if (
            not provider.api_key_env_var
            and not provider.uses_vertex
            and not provider.uses_credential_command
            and not provider.uses_bedrock
        ):
            return await self._keyless_snapshot(provider)

        snapshot = await self._current_snapshot(provider)
        if isinstance(snapshot, ProviderAuthRequired):
            return snapshot
        if snapshot is None:
            return _missing_credential(provider)

        async with self._lock:
            withheld = self._rejected.get(provider.name) == snapshot.revision
        # HTTP header values are ASCII, so no request can carry a credential
        # that is not: it reads as refused, without spending a turn on a call
        # the provider is sure to reject.
        sendable = _sendable(snapshot)
        if not sendable:
            withheld = True
        if not withheld:
            return snapshot
        # The provider refused exactly this material and nothing has changed
        # since. Re-sending it would only spend another turn, and some
        # providers count a repeat against a lockout.
        if provider.uses_credential_command:
            # No request carries the withheld output, so nothing else would
            # drop it from the cache: the next resolution runs the command
            # again and picks up a credential its user has renewed since.
            await asyncio.to_thread(
                CREDENTIAL_COMMANDS.invalidate, provider.credential_command
            )
        return ProviderAuthRequired(
            reason="rejected",
            provider=provider.name,
            message=(
                self._rejected_message(
                    provider, snapshot.revision, api_key_source=snapshot.api_key_source
                )
                if sendable
                else (
                    f"The {provider.name} credential was rejected. "
                    "Update the API key and retry."
                )
            ),
        )

    def _rejected_message(
        self,
        provider: ProviderConfig,
        revision: str,
        *,
        api_key_source: str | None = None,
    ) -> str:
        """What to change after ``provider`` refused ``revision``, named after
        where that credential came from.
        """
        del revision
        if provider.uses_credential_command:
            return (
                f"The {provider.name} credential printed by its credential "
                "command was rejected, and the command printed it again. "
                "Check the command and retry."
            )
        if _uses_aws_environment(provider):
            return (
                f"The {provider.name} AWS credentials were rejected. Update "
                f"{_AWS_ACCESS_KEY_ID} and {_AWS_SECRET_ACCESS_KEY} (and "
                f"{_AWS_SESSION_TOKEN} for temporary credentials), and retry."
            )
        return invalid_api_key_message(api_key_source)

    async def _keyless_snapshot(
        self, provider: ProviderConfig
    ) -> ProviderCredentialResult:
        return _snapshot(provider, None, {}, api_key_source=None)

    async def reject(
        self, *, observed_revision: str, reason: ProviderRejectionReason
    ) -> None:
        if reason != "http_unauthorized":
            return
        with self._in_environment():
            await self._reject(observed_revision)

    async def _reject(self, observed_revision: str) -> None:
        config = self._orchestrator.config
        try:
            provider = self._select_provider(config)
        except ValueError:
            return

        try:
            current = await self._current_snapshot(provider)
        except Exception:
            current = None
        if (
            isinstance(current, ProviderCredentialSnapshot)
            and current.revision != observed_revision
        ):
            return

        if provider.uses_vertex:
            await asyncio.to_thread(_clear_vertex_credentials)
        elif provider.uses_credential_command:
            await asyncio.to_thread(
                CREDENTIAL_COMMANDS.invalidate, provider.credential_command
            )
            async with self._lock:
                self._rejected[provider.name] = observed_revision
        else:
            async with self._lock:
                self._rejected[provider.name] = observed_revision
        logger.info("Provider %s rejected the active credential", provider.name)

    async def _current_snapshot(
        self, provider: ProviderConfig
    ) -> ProviderCredentialSnapshot | ProviderAuthRequired | None:
        return await asyncio.to_thread(_resolve_snapshot, provider, self._credentials)

    def _provider_name(self) -> str:
        try:
            return self._select_provider(self._orchestrator.config).name
        except Exception:
            return ""


def _uses_aws_environment(provider: ProviderConfig) -> bool:
    """Whether ``provider`` signs with the standard AWS variables: a Bedrock
    provider with neither a command nor a key variable.
    """
    return (
        provider.uses_bedrock
        and not provider.uses_credential_command
        and not provider.api_key_env_var
    )


def _missing_credential(provider: ProviderConfig) -> ProviderAuthRequired:
    """Why ``provider`` has no credential, in terms of what it can be given."""
    if _uses_aws_environment(provider):
        message = (
            f"No AWS credentials for {provider.name}. Set credential_command "
            "(for example aws configure export-credentials --profile <name> "
            "--format process), api_key_env_var for a Bedrock API key, or the "
            f"{_AWS_ACCESS_KEY_ID} and {_AWS_SECRET_ACCESS_KEY} environment "
            "variables."
        )
    else:
        env_var = provider.api_key_env_var or "OPENAI_API_KEY"
        message = str(
            MissingAPIKeyError(
                env_var, provider.name, keyring_error=keyring_read_failure(env_var)
            )
        )
    return ProviderAuthRequired(
        reason="missing", provider=provider.name, message=message
    )


def _active_provider(config: AgereConfigSchema) -> ProviderConfig:
    return config.get_provider_for_model(config.get_active_model())


def _resolve_snapshot(
    provider: ProviderConfig, credentials: Mapping[str, str] | None = None
) -> ProviderCredentialSnapshot | None:
    """Resolve one credential for ``provider``, or ``None`` when none exists."""
    if credentials:
        with session_credentials(credentials):
            return _resolve_snapshot(provider)
    if provider.uses_vertex:
        token = _vertex_access_token()
        return _snapshot(
            provider, token, {"Authorization": f"Bearer {token}"}, api_key_source=None
        )
    if provider.uses_credential_command:
        return _command_snapshot(provider)
    if _uses_aws_environment(provider):
        aws = _aws_environment()
        return (
            None
            if aws is None
            else _aws_snapshot(
                provider, aws, api_key_source=f"env var {_AWS_ACCESS_KEY_ID}"
            )
        )

    resolved = resolve_api_key_with_origin(provider.api_key_env_var)
    if not resolved:
        return None
    token, origin = resolved
    return _snapshot(
        provider, token, _headers(provider, token), api_key_source=origin.describe()
    )


def _sendable(snapshot: ProviderCredentialSnapshot) -> bool:
    """Whether the credential can ride in a request: HTTP headers are ASCII.

    AWS keys are left out: the Bedrock adapter decodes them itself, and a
    snapshot that carries none has no header to check.
    """
    return all(value.isascii() for value in snapshot.headers.values())


def _headers(provider: ProviderConfig, token: str) -> Mapping[str, str]:
    """The scheme-correct authorization headers for ``provider``."""
    if provider.api_style in _BEARER_STYLES:
        return {"Authorization": f"Bearer {token}"}
    if provider.api_style == "anthropic":
        return {"x-api-key": token, "anthropic-version": ANTHROPIC_VERSION}
    if provider.api_style == "bedrock-anthropic":
        return {"x-api-key": token}
    return {"Authorization": f"Bearer {token}"}


def _snapshot(
    provider: ProviderConfig,
    token: str | None,
    headers: Mapping[str, str],
    *,
    api_key_source: str | None,
    follow_redirects: bool = True,
) -> ProviderCredentialSnapshot:
    return ProviderCredentialSnapshot(
        token=token,
        headers=headers,
        revision=_revision(provider.name, token),
        api_key_source=api_key_source,
        follow_redirects=follow_redirects,
    )


def _command_snapshot(provider: ProviderConfig) -> ProviderCredentialSnapshot:
    """What ``provider``'s credential command printed: a token, or AWS keys."""
    printed = CREDENTIAL_COMMANDS.read(provider.credential_command)
    source = "the provider's credential_command"
    if printed.aws is None:
        token = printed.token or ""
        return _snapshot(
            provider, token, _headers(provider, token), api_key_source=source
        )
    if not provider.uses_bedrock:
        # No adapter of this provider's api_style signs requests, so AWS keys
        # would be sent nowhere and the call would go out unauthenticated.
        raise CredentialCommandError(
            "The credential command printed AWS credentials, which the "
            f"{provider.api_style!r} api_style cannot use. Print a bearer "
            "token, or use the bedrock-anthropic api_style."
        )
    return _aws_snapshot(provider, printed.aws, api_key_source=source)


def _aws_snapshot(
    provider: ProviderConfig, aws: AwsCredentials, *, api_key_source: str
) -> ProviderCredentialSnapshot:
    """AWS credentials the Bedrock adapter signs each request with."""
    material = "\0".join((
        aws.access_key_id,
        aws.secret_access_key,
        aws.session_token or "",
    ))
    return ProviderCredentialSnapshot(
        token=None,
        headers={},
        revision=_revision(provider.name, material),
        api_key_source=api_key_source,
        aws=aws,
    )


def _aws_environment() -> AwsCredentials | None:
    """The standard AWS variables, or ``None`` when the key pair is not set.

    Read on every resolution, so credentials a wrapper re-exports are picked up
    at the next model call.
    """
    values = credential_set(
        (_AWS_ACCESS_KEY_ID, _AWS_SECRET_ACCESS_KEY), (_AWS_SESSION_TOKEN,)
    )
    if values is None:
        return None
    return AwsCredentials(
        access_key_id=values[_AWS_ACCESS_KEY_ID],
        secret_access_key=values[_AWS_SECRET_ACCESS_KEY],
        session_token=values.get(_AWS_SESSION_TOKEN),
    )


def _revision(provider_name: str, token: str | None) -> str:
    """An opaque identifier that changes when the material does.

    A truncated digest: stable while the credential is, and carrying nothing
    from which the credential could be recovered.
    """
    material = token or ""
    return f"{provider_name}:{sha256(material.encode()).hexdigest()[:16]}"


def _vertex_access_token() -> str:
    # Imported lazily so ``google.auth`` stays off the CLI startup path for the
    # users who have no Vertex provider configured. The Harness adapter sends
    # this same process-wide token, so clearing it here is what it sends next.
    from agere_local_harness.agere.adapters.generic._vertex import VERTEX_CREDENTIALS

    return VERTEX_CREDENTIALS.access_token


def _clear_vertex_credentials() -> None:
    from agere_local_harness.agere.adapters.generic._vertex import VERTEX_CREDENTIALS

    VERTEX_CREDENTIALS.invalidate()
