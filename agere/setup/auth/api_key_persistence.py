from __future__ import annotations

import os
import stat

from dotenv import dotenv_values, set_key, unset_key
from keyring.errors import KeyringError, NoKeyringError, PasswordDeleteError

from agere.core.config import AgereConfigSchema, ProviderConfig
from agere.core.config.default_orchestrator import build_default_orchestrator
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.paths import GLOBAL_ENV_FILE
from agere.core.utils.concurrency import run_sync
from agere.observability.logging import logger
from agere.utils.api_keys import (
    forget_keyring_api_key_for_children,
    hold_process_api_key,
    note_api_key_saved_to_env_file,
    note_api_key_saved_to_keyring,
    release_process_api_key,
)
from agere.utils.env_names import lookup
from agere.utils.keyring import (
    delete_api_key_from_keyring,
    is_keyring_disabled,
    set_api_key_in_keyring,
)
from agere.utils.platform import is_windows

_GROUP_OTHER = 0o077


def _save_api_key_to_env_file(env_key: str, api_key: str) -> None:
    path = GLOBAL_ENV_FILE.path
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to write API key to non-regular file: {path}")
    # python-dotenv creates the file at the umask default, so pre-create it
    # owner-only; a pre-existing permissive copy is tightened before the write
    # (so it never briefly holds the new key world-readable) and again after.
    path.touch(mode=0o600, exist_ok=True)
    _restrict_env_file_permissions()
    set_key(path, env_key, api_key)
    _restrict_env_file_permissions()


def _is_non_regular_or_unstatable_env_file() -> bool:
    """Whether ``$AGERE_HOME/.env`` exists as a symlink/non-regular file or could
    not be stat'd, meaning cleanup skipped it and a stale copy may still shadow
    a newly saved keyring key.
    """
    try:
        st = os.lstat(GLOBAL_ENV_FILE.path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)


def has_unremovable_env_file_api_key(env_key: str) -> bool:
    """Whether ``$AGERE_HOME/.env`` was intentionally left untouched by
    ``remove_stored_api_key`` and may still supply ``env_key``.

    Never opens FIFOs or other non-regular files. Fails closed (returns
    ``True``) when an existing symlink/non-regular file or unreadable target
    cannot be verified to lack ``env_key``.
    """
    path = GLOBAL_ENV_FILE.path
    try:
        link_st = os.lstat(path)
        if stat.S_ISREG(link_st.st_mode):
            return False
        if not stat.S_ISLNK(link_st.st_mode):
            return True
        target_st = os.stat(path)
        if not stat.S_ISREG(target_st.st_mode):
            return True
        values = dotenv_values(path)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return bool((lookup(values, env_key) or "").strip())


def _restrict_env_file_permissions() -> None:
    """Keep the plaintext ``.env`` fallback owner-only (create-or-tighten 0600).

    The directory itself is already covered by ``bootstrap_agere_home``'s 0700;
    this closes the file-mode gap python-dotenv's umask default leaves open.
    """
    if is_windows():
        return
    path = GLOBAL_ENV_FILE.path
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return
        mode = stat.S_IMODE(st.st_mode)
        if mode & _GROUP_OTHER:
            os.chmod(path, mode & ~_GROUP_OTHER)
    except OSError as err:
        logger.warning("Could not restrict .env file permissions: %s", err)


def _remove_api_key_from_env_file(env_key: str) -> bool:
    path = GLOBAL_ENV_FILE.path
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as err:
        logger.warning(
            "Skipping API key removal from %s: could not stat file (%s)", path, err
        )
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        logger.warning(
            "Skipping API key removal from %s: path is not a regular file", path
        )
        return False
    values = dotenv_values(path)
    if env_key not in values:
        return False
    existed = bool((values.get(env_key) or "").strip())
    unset_key(path, env_key)
    return existed


async def apply_provider_to_config(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
    provider: ProviderConfig,
    *,
    reason: str = "onboarding",
) -> bool:
    payload = provider.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    failures = await orchestrator.upsert_field(
        "/providers", key_field="name", value=payload, reason=reason
    )
    if failures:
        for failure in failures:
            logger.error(
                "Failed to persist provider to config name=%s",
                provider.name,
                exc_info=failure,
            )
        return False
    return True


def persist_provider_to_config(provider: ProviderConfig) -> bool:
    """Sync wrapper around ``apply_provider_to_config``."""
    orchestrator = run_sync(build_default_orchestrator())
    return run_sync(apply_provider_to_config(orchestrator, provider))


def persist_api_key(provider: ProviderConfig, api_key: str) -> str:
    """Store ``api_key`` in the keyring, else in ``$AGERE_HOME/.env``.

    Never writes the process environment: credential resolution reads the
    stores, so every connection of the process uses the new key at its next
    model call. Commands get it at once (``child_process_environ``), as when
    this wrote the process environment, unless the shell exports the
    variable.
    """
    env_key = provider.api_key_env_var
    if not env_key:
        return "env_var_error:<empty>"
    if not _is_env_var_name(env_key):
        return f"env_var_error:{env_key}"
    release_process_api_key(env_key)
    try:
        set_api_key_in_keyring(env_key, api_key)
    except KeyringError:
        try:
            _save_api_key_to_env_file(env_key, api_key)
        except (OSError, ValueError) as err:
            # Nothing persisted, so the key lasts as long as this process;
            # /status reports it as the process environment.
            hold_process_api_key(env_key, api_key)
            return f"save_error:{err}"
        note_api_key_saved_to_env_file(env_key)
    else:
        note_api_key_saved_to_keyring(env_key, api_key)
        # The key is safely stored in the keyring; drop any stale plaintext copy.
        try:
            removed_env_file = _remove_api_key_from_env_file(env_key)
        except (OSError, ValueError) as err:
            logger.error(
                "Failed to remove stale plaintext API key from env file", exc_info=err
            )
            # Resolution reads .env before the keyring: hold the new key so the
            # stale copy does not shadow it in this process.
            hold_process_api_key(env_key, api_key)
        else:
            if not removed_env_file and _is_non_regular_or_unstatable_env_file():
                hold_process_api_key(env_key, api_key)
    return "completed"


def load_api_key(provider: ProviderConfig, api_key: str) -> str:
    """Make a key another process already stored usable in this one.

    Nothing is written: writing the keyring again from several processes at
    once can fail and fall back to a plaintext copy in the ``.env`` file, and
    the process environment would reach every connection and command of the
    process. The key is held in this process's memory instead
    (``hold_process_api_key``) until setup stores or removes it again; a key
    the parent environment exports keeps priority over it. Commands started
    after it get it (``child_process_environ``). Returns the same outcomes as
    ``persist_api_key``.
    """
    env_key = provider.api_key_env_var
    if not env_key:
        return "env_var_error:<empty>"
    if not _is_env_var_name(env_key):
        return f"env_var_error:{env_key}"
    hold_process_api_key(env_key, api_key)
    return "completed"


def _is_env_var_name(name: str) -> bool:
    """Whether ``name`` can name an environment variable, as ``os.putenv``
    requires: commands and other tools read the key under that name.
    """
    return "=" not in name and "\0" not in name


def remove_stored_api_key(env_key: str) -> bool:
    """Remove ``env_key`` from OS keyring and ``$AGERE_HOME/.env``, and forget
    the copies setup keeps in this process (the key it holds, and the copies
    for children). Never writes the process
    environment: a key the parent shell exports stays, as it is the user's.

    Returns ``True`` when at least one copy (keyring, ``.env``, or the one
    setup held in this process) was removed: a held key is the active
    credential, so forgetting it signs out.
    """
    if not env_key:
        raise ValueError("Cannot remove API key without an environment variable name")
    keyring_error: KeyringError | None = None
    removed_keyring = False
    keyring_disabled = is_keyring_disabled()

    try:
        delete_api_key_from_keyring(env_key)
    except (NoKeyringError, PasswordDeleteError):
        # No keyring backend, or nothing stored to remove: both are no-ops for sign-out.
        pass
    except KeyringError as exc:
        # Deletion was attempted but failed: still clear the other copies, then
        # surface the failure so sign-out does not look successful while the
        # credential is still in the keyring.
        keyring_error = exc
    else:
        removed_keyring = not keyring_disabled
    # Even when ``.env`` below cannot be read: the keyring no longer holds it.
    forget_keyring_api_key_for_children(env_key)

    removed_env_file = _remove_api_key_from_env_file(env_key)
    released_held = release_process_api_key(env_key)
    if keyring_error is not None:
        raise keyring_error
    return removed_keyring or removed_env_file or released_held


def remove_api_key(provider: ProviderConfig) -> None:
    remove_stored_api_key(provider.api_key_env_var)
