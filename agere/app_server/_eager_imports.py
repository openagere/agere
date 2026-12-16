"""The modules the shared app server imports in the background soon after it
serves, instead of the first time a session needs them (AGERE-6873).

An update replaces the files of the install the shared server runs from while
it keeps serving the windows it has (``InstallWatch``). A module it imports
after that comes from the new version and may not match the old modules
already loaded: Sentry AGERE-ACP-1EC is a lazy import of
``_subagent_permissions`` that failed in a 3.2.0 process running over 3.2.1
files, so every new session failed. A shared server lives longer and serves
more windows than a private one, so it imports them while nothing has
replaced them yet. The per-version install (AGERE-6432) is the real fix.

``EAGER_IMPORTS`` lists every module that the app server's packages import
inside a function, on every platform; ``PLATFORM_EAGER_IMPORTS`` those of one
platform; ``NOT_EAGER`` the ones left lazy, with the reason.
``tests/app_server/test_eager_imports.py`` fails when a lazy import is in
none of them.

The thread shares the interpreter with the event loop. While it imports a
module, a request that needs the same module waits for that import to finish,
up to about 0.5 s (the MCP SDK). If a session and the thread import two
mutually dependent modules at the same instant, Python raises
``_DeadlockError`` in one of them: the thread skips that module, and a session
start that hits it fails once and works when retried.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import contextlib
import importlib
import sys
import threading
import time

from agere.core.paths import DEFAULT_TOOL_DIR
from agere.observability.logging import logger

# Long enough for the window that started the server to open its session.
EAGER_IMPORT_DELAY_S = 5.0

# The guard sees ``import`` statements, and resolves a name a package serves
# through ``__getattr__`` to the submodule its table names. Any other
# ``importlib.import_module`` load is missed: the builtin tools, which the
# tool manager finds by file name, are listed by ``builtin_tool_modules``.
EAGER_IMPORTS: tuple[str, ...] = (
    "charset_normalizer",
    "croniter",
    "dateutil.tz",
    "dotenv",
    "git",
    "git.exc",
    "git.refs.symbolic",
    "jsonschema",
    "jsonschema.exceptions",
    "keyring.errors",
    "mcp",
    "mcp.client.auth",
    "mcp.client.stdio",
    "mcp.client.streamable_http",
    "mcp.shared.auth",
    "mcp.types",
    "agere_local_harness",
    "agere_local_harness.protocol",
    "agere_local_harness.session_api.app_server.session.models",
    "agere_local_harness.session_api.app_server.session.models.callbacks",
    "agere_local_harness.session_api.app_server.session.procedures",
    "agere_local_harness.session_api.app_server.session.transport",
    "agere_local_harness.session_protocol",
    "agere_local_harness.agere",
    "agere_local_harness.agere._foreign_hooks",
    "agere_local_harness.agere._history",
    "agere_local_harness.agere._hook_matcher",
    "agere_local_harness.agere._mcp_apps",
    "agere_local_harness.agere._mcp_models",
    "agere_local_harness.agere._mcp_naming",
    "agere_local_harness.agere._mcp_runtime",
    "agere_local_harness.agere._mcp_sampling",
    "agere_local_harness.agere._mcp_transport",
    "agere_local_harness.agere._permissions",
    "agere_local_harness.agere._session_api_content",
    "agere_local_harness.agere._session_api_entries",
    "agere_local_harness.agere._session_api_state",
    "agere_local_harness.agere._session_api_transport",
    "agere_local_harness.agere._storage",
    "agere_local_harness.agere._subagents._configuration",
    "agere_local_harness.agere.adapters.generic._anthropic",
    "agere_local_harness.agere.adapters.generic._bedrock",
    "agere_local_harness.agere.adapters.generic._openai_responses",
    "agere_local_harness.agere.adapters.generic._vertex",
    "agere_local_harness.agere.completion_profile",
    "agere_local_harness.agere.plugins",
    "opentelemetry",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.sdk.resources",
    "opentelemetry.sdk.trace",
    "opentelemetry.sdk.trace.export",
    "opentelemetry.semconv._incubating.attributes",
    "opentelemetry.trace",
    "pydantic",
    "referencing",
    "referencing.exceptions",
    "setproctitle",
    "tomlkit",
    "tomlkit.items",
    "agere",
    "agere._thread_stack",
    "agere.app_server._agent_socket",
    "agere.app_server._agents_md_hooks",
    "agere.app_server._completion_attribution",
    "agere.app_server._completion_facts",
    "agere.app_server._context_breakdown",
    "agere.app_server._gc_tuning",
    "agere.app_server._local_mcp_tools",
    "agere.app_server._local_projects",
    "agere.app_server._loop_preview",
    "agere.app_server._mcp_paths",
    "agere.app_server._model",
    "agere.app_server._plugin_mcp",
    "agere.app_server._plugin_mention",
    "agere.app_server._plugins",
    "agere.app_server._process_services",
    "agere.app_server._projection",
    "agere.app_server._provider_auth",
    "agere.app_server._provider_credentials",
    "agere.app_server._run_channel",
    "agere.app_server._runtime",
    "agere.app_server._sandbox_skills",
    "agere.app_server._sandbox_workspace",
    "agere.app_server._serving",
    "agere.app_server._session_api_commands",
    "agere.app_server._session_api_projection",
    "agere.app_server._session_backend_port",
    "agere.app_server._session_config_cache",
    "agere.app_server._shared_server",
    "agere.app_server._shared_serving",
    "agere.app_server._skill_invocation",
    "agere.app_server._skills",
    "agere.app_server._storage_usage.sizes_portable",
    "agere.app_server._subagent_permissions",
    "agere.app_server._subagent_runs",
    "agere.app_server._termination",
    "agere.app_server._tool_bridge",
    "agere.app_server._unified_harness_backend_adapter",
    "agere.app_server._unified_import_writer",
    "agere.app_server._unified_permissions",
    "agere.app_server.approvals.gate",
    "agere.app_server.host",
    "agere.app_server.mcp_catalog",
    "agere.app_server.plugin_catalog",
    "agere.app_server.server",
    "agere.app_server.session",
    "agere.app_server.smart_approve",
    "agere.app_server.transport",
    "agere.cli.launcher",
    "agere.core.agents.models",
    "agere.core.auth._mcp_oauth_provider",
    "agere.core.build_id",
    "agere.core.config._defaults",
    "agere.core.config._migration",
    "agere.core.config._setting_keys",
    "agere.core.config.default_orchestrator",
    "agere.core.config.harness_files._harness_manager",
    "agere.core.config.models",
    "agere.core.config.agere_schema",
    "agere.core.git.errors",
    "agere.core.git.repo",
    "agere.core.llm.completion",
    "agere.core.paths",
    "agere.core.plugins",
    "agere.core.plugins._catalog",
    "agere.core.plugins._compatibility",
    "agere.core.plugins._materialize",
    "agere.core.plugins._native",
    "agere.core.plugins._snapshot",
    "agere.core.prompts",
    "agere.core.skills.models",
    "agere.core.tools.builtins.ask_user_question",
    "agere.core.tools.builtins.bash",
    "agere.core.tools.builtins.experimental_bash",
    "agere.core.tools.manager",
    "agere.core.tools.mcp.registry",
    "agere.core.utils.file_lock",
    "agere.core.utils.windows_asyncio",
    "agere.observability.logging",
    "agere.plugins.builtins",
    "agere.questions",
    "agere.setup.auth.api_key_persistence",
    "agere.utils._truststore_anchors",
    "agere.utils.api_keys",
    "agere.utils.env_names",
    "agere.utils.http",
    "agere.utils.io",
    "agere.utils.keyring",
    "agere.utils.session_environment",
    "agere.utils.tool_presentation",
)

_POSIX: tuple[str, ...] = (
    "agere_local_harness.agere._processes._posix",
    "agere_local_harness.agere._processes._sandbox",
)

PLATFORM_EAGER_IMPORTS: Mapping[str, tuple[str, ...]] = {
    "darwin": (
        *_POSIX,
        "agere.app_server._storage_usage.sizes_darwin",
        "agere.core.git.worktree.copy_on_write._darwin",
    ),
    "linux": (
        *_POSIX,
        "jeepney.wrappers",
        "keyring.backends.SecretService",
        "secretstorage",
        "agere.core.git.worktree.copy_on_write._linux",
    ),
    "win32": (
        "agere_local_harness.agere._processes._windows",
        "agere_local_harness.agere._processes._windows_job",
        "agere.app_server._shared_pipe",
        "agere.app_server._win_security",
        "agere.core.tools.builtins.managed_shell._windows",
    ),
}

NOT_EAGER: Mapping[str, str] = {}


def eager_imports(platform: str) -> tuple[str, ...]:
    """The modules a shared server on ``platform`` imports eagerly."""
    return (*EAGER_IMPORTS, *PLATFORM_EAGER_IMPORTS.get(platform, ()))


def builtin_tool_modules() -> tuple[str, ...]:
    """The builtin tool modules, found as the tool manager finds them. The
    thread imports them itself: the manager's tool cache lasts for the
    process, so a tool that failed to load there would never come back.
    """
    return tuple(
        f"agere.core.tools.builtins.{path.stem}"
        for path in sorted(DEFAULT_TOOL_DIR.path.glob("*.py"))
        if not path.name.startswith("_")
    )


def import_eagerly(
    install_changed: Callable[[], bool],
    stop: threading.Event,
    modules: tuple[str, ...] | None = None,
) -> None:
    """Import ``modules`` (this platform's ``eager_imports`` and
    ``builtin_tool_modules``), until ``stop`` is set. Stops too once the
    install changed: what it would import now is the new version's.
    """
    started = time.monotonic()
    cpu_started = time.thread_time()
    imported = 0
    failed: list[str] = []
    if modules is None:
        modules = (*eager_imports(sys.platform), *builtin_tool_modules())
    for name in modules:
        if stop.is_set():
            return
        if install_changed():
            logger.info("Eager imports stopped: the install changed")
            return
        if name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        # An optional extra (voice) or a platform library may be missing: its
        # feature then fails as it does today, and serving goes on.
        except Exception as e:
            failed.append(f"{name} ({type(e).__name__})")
        else:
            imported += 1
    logger.info(
        "Imported %d modules eagerly in %d ms (%d ms of CPU)",
        imported,
        (time.monotonic() - started) * 1000,
        (time.thread_time() - cpu_started) * 1000,
    )
    if failed:
        logger.info("Could not import eagerly: %s", ", ".join(failed))


@contextlib.contextmanager
def importing_eagerly(
    install_changed: Callable[[], bool], *, delay_s: float = EAGER_IMPORT_DELAY_S
) -> Iterator[None]:
    """Imports the modules in a background thread meanwhile, ``delay_s``
    after it starts: the first window's hello, ``initialize`` and session
    start do not wait for them, nor share the interpreter with them.
    """
    stop = threading.Event()

    def run() -> None:
        if not stop.wait(delay_s):
            import_eagerly(install_changed, stop)

    threading.Thread(target=run, name="agere-eager-imports", daemon=True).start()
    try:
        yield
    finally:
        stop.set()


__all__ = [
    "EAGER_IMPORTS",
    "EAGER_IMPORT_DELAY_S",
    "NOT_EAGER",
    "PLATFORM_EAGER_IMPORTS",
    "builtin_tool_modules",
    "eager_imports",
    "import_eagerly",
    "importing_eagerly",
]
