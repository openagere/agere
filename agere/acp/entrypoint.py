from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import os
import selectors
import stat
import sys
from typing import TYPE_CHECKING

from agere import __version__
from agere._experimental_harness import (
    ExperimentalHarnessUnavailableError,
    require_experimental_harness,
)
from agere.cli.launcher import exec_rust_cli
from agere.core.config.default_orchestrator import build_default_orchestrator
from agere.core.config.harness_files import init_harness_files_manager
from agere.core.paths import LOG_FILE, bootstrap_agere_home
from agere.core.utils.windows_asyncio import (
    silence_proactor_transport_teardown_warnings,
)
from agere.observability.logging import init_file_logging
from agere.utils.platform import is_windows

if TYPE_CHECKING:
    from agere.core.config import AgereConfigSchema

SETUP_ENTRYPOINT_ENV = "AGERE_SETUP_ENTRYPOINT"
# Hidden mode the bundled agere-tui spawns for `--setup`: only setup/* RPCs work, the
# bundle lacks agere-app-server's built-in skills and backend adapter.
SETUP_APP_SERVER_FLAG = "--setup-app-server"
# The harness re-executes sys.executable with it to start PTY processes.
POSIX_PTY_HELPER_FLAG = "--internal-posix-pty-helper"


@dataclass
class Arguments:
    setup: bool


def parse_arguments() -> Arguments:
    parser = argparse.ArgumentParser(description="Run Agere in ACP mode")
    parser.add_argument(
        "-v", "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Configure the active model provider and its API key, then exit",
    )
    args = parser.parse_args()
    return Arguments(setup=args.setup)


def _run_setup() -> None:
    exec_rust_cli(
        ["--setup"],
        extra_env={SETUP_ENTRYPOINT_ENV: "acp"},
        app_server_cmd=(
            [sys.executable, SETUP_APP_SERVER_FLAG]
            if getattr(sys, "frozen", False)
            else None
        ),
    )


def _start_crash_reporting(config: AgereConfigSchema) -> None:
    del config


def _selector_accepts(fd: int) -> bool:
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
    except (OSError, ValueError):
        return False
    return True


def _unusable_stdio() -> str | None:
    # Windows serves ACP stdio from threads, which accept any handle.
    if is_windows():
        return None
    for name, stream in (("stdin", sys.stdin), ("stdout", sys.stdout)):
        try:
            mode = os.fstat(stream.fileno()).st_mode
        except (AttributeError, OSError, ValueError):
            return f"{name} is closed"
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISCHR(mode)):
            return f"{name} is a file"
    # Devices such as /dev/null pass the mode check but cannot be polled.
    if not _selector_accepts(sys.stdin.fileno()):
        return "stdin cannot be polled"
    return None


def main() -> None:
    from agere.app_server._background_worker_process import (
        FLAG as BACKGROUND_WORKER_FLAG,
    )

    if sys.argv[1:2] == [POSIX_PTY_HELPER_FLAG]:
        from agere_local_harness.agere._processes._posix_helper import (
            main as pty_helper_main,
        )

        raise SystemExit(pty_helper_main(sys.argv[2:]))
    # A frozen bundle runs itself as the background worker of its in-process
    # app server: it has no interpreter to start one with.
    if sys.argv[1:2] == [BACKGROUND_WORKER_FLAG]:
        from agere.app_server._background_worker_process import (
            main as background_worker_main,
        )

        background_worker_main(sys.argv[1:])
        return
    if sys.argv[1:2] == [SETUP_APP_SERVER_FLAG]:
        from agere.app_server.stdio import main as app_server_main

        app_server_main(sys.argv[2:])
        return
    args = parse_arguments()
    if args.setup:
        # Before the dotenv load: agere-tui must tell ~/.agere/.env keys from real env.
        _run_setup()
        return
    if (problem := _unusable_stdio()) is not None:
        print(
            "Error: agere-acp must be launched by an ACP client, such as an editor, "
            f"over stdio pipes ({problem}).",
            file=sys.stderr,
        )
        sys.exit(1)

    from agere._thread_stack import configure_thread_stack

    try:
        configure_thread_stack()
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    # Configure line buffering for subprocess communication
    sys.stdout.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
    sys.stderr.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
    sys.stdin.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
    silence_proactor_transport_teardown_warnings()

    # The gate must run before the harness files manager and file logging:
    # their mkdir(parents=True) calls are otherwise the first to materialize
    # ~/.agere, at permissive modes.
    bootstrap_agere_home()
    init_harness_files_manager("user", "project")
    init_file_logging(LOG_FILE.path)

    from agere.acp.agent import run_acp_server
    from agere.core.config import load_dotenv_values

    environ_before_dotenv_load = os.environ.copy()
    load_dotenv_values()

    try:
        orchestrator = asyncio.run(build_default_orchestrator())
        config = orchestrator.config
    except Exception:
        config = None

    if config is not None:
        _start_crash_reporting(config)

    # The Unified Harness is the required default runtime. Fail before the
    # ACP server starts serving: a missing or incompatible Runtime must abort
    # startup with an actionable error, not surface as a per-session failure
    # on the live protocol.
    try:
        require_experimental_harness()
        run_acp_server(environ_before_dotenv_load=environ_before_dotenv_load)
    except ExperimentalHarnessUnavailableError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
