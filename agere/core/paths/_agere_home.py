from __future__ import annotations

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
