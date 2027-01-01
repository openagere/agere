from __future__ import annotations

import functools
from pathlib import Path
import sys
from typing import Any

from agere import AGERE_ROOT
from agere.observability.logging import logger
from agere.utils.agere_home import get_agere_home
from agere.utils.paths import GlobalPath
from agere.utils.platform import is_windows

AGERE_HOME = GlobalPath(get_agere_home)
GLOBAL_ENV_FILE = GlobalPath(lambda: AGERE_HOME.path / ".env")
MCP_OAUTH_TOKENS_FILE = GlobalPath(lambda: AGERE_HOME.path / "mcp_oauth_tokens.json")
SESSION_LOG_DIR = GlobalPath(lambda: AGERE_HOME.path / "logs" / "session")
WORKTREES_DIR = GlobalPath(lambda: AGERE_HOME.path / "worktrees")
# Every plugin's ``${PLUGIN_DATA}``: one folder per installed plugin, kept
# between sessions and across updates (Agent Plugins 1.0 §9.1).
PLUGIN_DATA_DIR = GlobalPath(lambda: AGERE_HOME.path / "plugin-data")
# What the host stages from a plugin outside a session (knowledge copies,
# libraries): never in ``${PLUGIN_DATA}``, which is the plugin's own.
PLUGIN_STAGING_DIR = GlobalPath(lambda: AGERE_HOME.path / "plugin-staging")
# The working folders of projectless sessions, never trusted.
SCRATCH_DIR = GlobalPath(lambda: AGERE_HOME.path / "scratch")
TRUSTED_FOLDERS_FILE = GlobalPath(lambda: AGERE_HOME.path / "trusted_folders.toml")
LOG_DIR = GlobalPath(lambda: AGERE_HOME.path / "logs")
LOG_FILE = GlobalPath(lambda: AGERE_HOME.path / "logs" / "agere.log")
CACHE_FILE = GlobalPath(lambda: AGERE_HOME.path / "cache.toml")
LOCAL_PROJECTS_FILE = GlobalPath(lambda: AGERE_HOME.path / "local_projects.toml")
UTILITY_MODEL_CACHE_FILE = GlobalPath(
    lambda: AGERE_HOME.path / "utility_model_cache.json"
)
HISTORY_FILE = GlobalPath(lambda: AGERE_HOME.path / "agerehistory")

DEFAULT_TOOL_DIR = GlobalPath(lambda: AGERE_ROOT / "core" / "tools" / "builtins")


def restrict_agere_home_permissions() -> None:
    """Create the Agere home owner-only and strip group/other bits from it.

    Failures never block startup.
    """
    if is_windows():
        return
    from agere.utils.io import ensure_private_dir

    try:
        ensure_private_dir(AGERE_HOME.path)
    except OSError as e:
        logger.debug("Could not restrict home permissions: %s", e)


def bootstrap_agere_home() -> None:
    """Create the Agere home owner-only and seed the history file."""
    restrict_agere_home_permissions()
    history_file = HISTORY_FILE.path
    if history_file.exists():
        return
    try:
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history_file.touch(mode=0o600, exist_ok=True)
        history_file.write_text("Hello!\n", "utf-8")
    except Exception as e:
        logger.error("Could not create history file: %s", e)


_WINDOWS_PROGRAM_DATA_FALLBACK = Path(r"C:\ProgramData")


def _query_windows_program_data() -> str:
    """Resolve FOLDERID_ProgramData via Win32 SHGetKnownFolderPath without trusting env."""
    if sys.platform != "win32":
        raise OSError("Only Windows has this API")
    import ctypes
    from ctypes import wintypes
    import uuid

    shell32: Any = ctypes.WinDLL("shell32")
    ole32: Any = ctypes.WinDLL("ole32")
    shell32.SHGetKnownFolderPath.restype = wintypes.LONG
    shell32.SHGetKnownFolderPath.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_void_p),
    )
    ole32.CoTaskMemFree.restype = None
    ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    folder_id = uuid.UUID("{62AB5D82-FDC1-4DC3-A9DD-070D1D495D97}").bytes_le
    guid_buf = ctypes.create_string_buffer(folder_id, 16)
    path_ptr = ctypes.c_void_p()
    hr = shell32.SHGetKnownFolderPath(guid_buf, 0, None, ctypes.byref(path_ptr))
    if hr != 0 or not path_ptr.value:
        raise OSError(f"SHGetKnownFolderPath failed with HRESULT {hr:#x}")
    try:
        value = ctypes.wstring_at(path_ptr.value)
    finally:
        ole32.CoTaskMemFree(path_ptr)
    if not value:
        raise OSError("SHGetKnownFolderPath returned an empty path")
    return value


@functools.cache
def _windows_program_data() -> Path:
    """Return Windows ProgramData without consulting the user-mutable ProgramData env var."""
    try:
        return Path(_query_windows_program_data())
    except Exception:
        return _WINDOWS_PROGRAM_DATA_FALLBACK


def default_local_managed_dir() -> Path:
    """Platform-native directory for MDM-deployed local managed Agere files."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/Agere")
    if is_windows():
        return _windows_program_data() / "Agere"
    return Path("/etc/agere")


LOCAL_MANAGED_DIR = GlobalPath(default_local_managed_dir)
LOCAL_MANAGED_CONFIG_FILE = GlobalPath(
    lambda: LOCAL_MANAGED_DIR.path / "managed_config.toml"
)
LOCAL_MANAGED_HOOKS_FILE = GlobalPath(lambda: LOCAL_MANAGED_DIR.path / "hooks.toml")
LOCAL_MANAGED_HOOKS_DIR = GlobalPath(lambda: LOCAL_MANAGED_DIR.path / "hooks.d")
