"""Utilities package. Re-exports all public and test-used symbols from submodules.

Import read_safe / read_safe_async / decode_safe (returns ReadSafeResult) from agere.utils.io and create_slug from
agere.core.utils.slug when needed to avoid circular imports with config.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agere.core.utils.async_subprocess import kill_async_subprocess
    from agere.core.utils.concurrency import (
        AsyncExecutor,
        ConversationLimitException,
        run_sync,
    )
    from agere.core.utils.matching import name_matches
    from agere.core.utils.merge import MergeConflictError, MergeStrategy
    from agere.core.utils.retry import async_retry
    from agere.core.utils.tags import (
        AGERE_STOP_EVENT_TAG,
        CANCELLATION_TAG,
        KNOWN_TAGS,
        TOOL_ERROR_TAG,
        CancellationReason,
        TaggedText,
        get_user_cancellation_message,
        is_user_cancellation_event,
    )
    from agere.core.utils.time import utc_now
    from agere.utils.paths import is_dangerous_directory
    from agere.utils.platform import (
        WindowsShell,
        WindowsShellKind,
        get_platform_display_name,
        get_platform_id,
        get_platform_version,
        get_windows_bash_path,
        is_windows,
        resolve_windows_shell,
    )

__all__ = [
    "AGERE_STOP_EVENT_TAG",
    "CANCELLATION_TAG",
    "KNOWN_TAGS",
    "TOOL_ERROR_TAG",
    "AsyncExecutor",
    "CancellationReason",
    "ConversationLimitException",
    "MergeConflictError",
    "MergeStrategy",
    "TaggedText",
    "WindowsShell",
    "WindowsShellKind",
    "async_retry",
    "get_platform_display_name",
    "get_platform_id",
    "get_platform_version",
    "get_user_cancellation_message",
    "get_windows_bash_path",
    "is_dangerous_directory",
    "is_user_cancellation_event",
    "is_windows",
    "kill_async_subprocess",
    "name_matches",
    "resolve_windows_shell",
    "run_sync",
    "utc_now",
]

_MAPPING: dict[str, tuple[str, str]] = {
    "kill_async_subprocess": (
        "agere.core.utils.async_subprocess",
        "kill_async_subprocess",
    ),
    "AsyncExecutor": ("agere.core.utils.concurrency", "AsyncExecutor"),
    "ConversationLimitException": (
        "agere.core.utils.concurrency",
        "ConversationLimitException",
    ),
    "run_sync": ("agere.core.utils.concurrency", "run_sync"),
    "name_matches": ("agere.core.utils.matching", "name_matches"),
    "MergeConflictError": ("agere.core.utils.merge", "MergeConflictError"),
    "MergeStrategy": ("agere.core.utils.merge", "MergeStrategy"),
    "async_retry": ("agere.core.utils.retry", "async_retry"),
    "CANCELLATION_TAG": ("agere.core.utils.tags", "CANCELLATION_TAG"),
    "KNOWN_TAGS": ("agere.core.utils.tags", "KNOWN_TAGS"),
    "TOOL_ERROR_TAG": ("agere.core.utils.tags", "TOOL_ERROR_TAG"),
    "AGERE_STOP_EVENT_TAG": ("agere.core.utils.tags", "AGERE_STOP_EVENT_TAG"),
    "CancellationReason": ("agere.core.utils.tags", "CancellationReason"),
    "TaggedText": ("agere.core.utils.tags", "TaggedText"),
    "get_user_cancellation_message": (
        "agere.core.utils.tags",
        "get_user_cancellation_message",
    ),
    "is_user_cancellation_event": (
        "agere.core.utils.tags",
        "is_user_cancellation_event",
    ),
    "utc_now": ("agere.core.utils.time", "utc_now"),
    "is_dangerous_directory": ("agere.utils.paths", "is_dangerous_directory"),
    "WindowsShell": ("agere.utils.platform", "WindowsShell"),
    "WindowsShellKind": ("agere.utils.platform", "WindowsShellKind"),
    "get_platform_display_name": ("agere.utils.platform", "get_platform_display_name"),
    "get_platform_id": ("agere.utils.platform", "get_platform_id"),
    "get_platform_version": ("agere.utils.platform", "get_platform_version"),
    "get_windows_bash_path": ("agere.utils.platform", "get_windows_bash_path"),
    "is_windows": ("agere.utils.platform", "is_windows"),
    "resolve_windows_shell": ("agere.utils.platform", "resolve_windows_shell"),
}


def __getattr__(name: str) -> object:
    if name in _MAPPING:
        import importlib

        module_name, attr_name = _MAPPING[name]
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
