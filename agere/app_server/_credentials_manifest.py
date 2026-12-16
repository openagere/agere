"""The credentials manifest the Rust TUI reads before any app server runs.

``$AGERE_HOME/credentials-manifest.toml`` names the variable that holds the
active provider's API key and the keyring services that hold it, so the next
launch knows at once whether it opens onboarding. The TUI defines the format
(agere-tui ``docs/credentials-manifest.md``); this side only writes it, once
per session start, and never a secret. A failed write is logged and ignored:
the manifest is a hint the session handshake still checks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from agere.core.config import AgereConfigSchema
from agere.core.paths import AGERE_HOME
from agere.observability.logging import logger
from agere.utils.keyring import API_KEY_KEYRING_SERVICES

FILE_NAME = "credentials-manifest.toml"
_VERSION = 1


def render_credentials_manifest(config: AgereConfigSchema) -> str | None:
    """The manifest for ``config``'s active provider; ``None`` when it has none."""
    try:
        provider = config.get_active_provider()
    except ValueError:
        return None
    # Mirrors ``require_active_provider_api_key``: no key is checked for these.
    needs_no_key = provider.uses_credential_command or (
        provider.uses_bedrock and not provider.api_key_env_var
    )
    env_var = "" if needs_no_key else (provider.api_key_env_var or "")
    services = API_KEY_KEYRING_SERVICES
    # JSON strings are valid TOML basic strings.
    return (
        "# Written by the Agere app server at each session start; read by agere-tui.\n"
        f"version = {_VERSION}\n"
        f"provider = {json.dumps(provider.name)}\n"
        f"api_key_env_var = {json.dumps(env_var)}\n"
        f"keyring_services = [{', '.join(json.dumps(s) for s in services)}]\n"
    )


def write_credentials_manifest(
    config: AgereConfigSchema, home: Path | None = None
) -> None:
    """Write ``config``'s manifest under ``home`` (default ``AGERE_HOME``),
    atomically and only when its content changes. Never raises.
    """
    text = render_credentials_manifest(config)
    if text is None:
        return
    try:
        directory = home if home is not None else AGERE_HOME.path
        path = directory / FILE_NAME
        try:
            if path.read_text(encoding="utf-8") == text:
                return
        except FileNotFoundError:
            pass
        directory.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{FILE_NAME}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
                file.write(text)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except Exception:
        logger.debug("Could not write the credentials manifest", exc_info=True)


__all__ = ["FILE_NAME", "render_credentials_manifest", "write_credentials_manifest"]
