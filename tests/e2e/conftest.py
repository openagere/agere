from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
import io
import os
from pathlib import Path
from typing import cast
import zipfile

import pexpect
import pytest

from tests import TESTS_ROOT
from tests.e2e.common import (
    RUST_CLI_ENV,
    TERMINAL_COLUMNS,
    TERMINAL_ROWS,
    write_e2e_config,
)
from tests.e2e.mock_server import ChunkFactory, StreamingMockServer
from tests.offline import keep_offline


@pytest.fixture(autouse=True)
def _offline(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the CLI and app servers every test spawns off the internet; a test
    marked `online_setup` calls `keep_offline` itself once its build and install
    steps are done.
    """
    if request.node.get_closest_marker("online_setup") is None:
        keep_offline(monkeypatch)


@pytest.fixture
def streaming_mock_server(
    request: pytest.FixtureRequest,
) -> Iterator[StreamingMockServer]:
    chunk_factory = cast(ChunkFactory | None, getattr(request, "param", None))
    server = StreamingMockServer(chunk_factory=chunk_factory)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def setup_e2e_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming_mock_server: StreamingMockServer,
) -> None:
    agere_home = tmp_path / "agere-home"
    write_e2e_config(agere_home, streaming_mock_server.api_base)
    monkeypatch.setenv("MISTRAL_API_KEY", "fake-key")
    monkeypatch.setenv("AGERE_HOME", str(agere_home))
    monkeypatch.setenv("AGERE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setenv("AGERE_TEST_DISABLE_AUTO_TITLE", "1")
    monkeypatch.setenv("AGERE_TEST_DISABLE_MODEL_PROBE", "1")
    # Tests send keys only once a dialog shows, so they need no stray-key guards.
    monkeypatch.setenv("AGERE_INPUT_GRACE_PERIOD_MS", "50")
    monkeypatch.setenv("AGERE_TYPING_GRACE_PERIOD_MS", "50")
    monkeypatch.setenv("TERM", "xterm-256color")


@pytest.fixture
def e2e_workdir(tmp_path: Path) -> Path:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    return workdir


type SpawnedAgereContext = Iterator[tuple[pexpect.spawn, io.StringIO]]
type SpawnedAgereContextManager = AbstractContextManager[
    tuple[pexpect.spawn, io.StringIO]
]
type SpawnedAgereFactory = Callable[
    [Path, Sequence[str] | None], SpawnedAgereContextManager
]


@pytest.fixture
def spawned_agere_process(request: pytest.FixtureRequest) -> SpawnedAgereFactory:
    pytest.importorskip("pty")

    @contextmanager
    def spawn(
        workdir: Path, extra_args: Sequence[str] | None = None
    ) -> SpawnedAgereContext:
        captured = io.StringIO()
        env = os.environ.copy()
        env["AGERE_TEST_DISABLE_KEYRING"] = "1"
        env["AGERE_TEST_DISABLE_AUTO_TITLE"] = "1"
        env["AGERE_TEST_DISABLE_MODEL_PROBE"] = "1"
        arguments = ["--workdir", str(workdir), *(extra_args or [])]
        child = pexpect.spawn(
            "uv",
            ["run", "--no-sync", "agere", *arguments],
            cwd=str(TESTS_ROOT.parent),
            env=cast("os._Environ[str]", env),
            encoding="utf-8",
            timeout=30,
            dimensions=(TERMINAL_ROWS, TERMINAL_COLUMNS),
        )
        child.logfile_read = captured

        try:
            yield child, captured
        finally:
            if child.isalive():
                child.terminate(force=True)
            if not child.closed:
                child.close()

    return spawn


# CI's e2e lane has no cargo, but the combined wheel it assembles bundles the CLI.
_PREBUILT_WHEEL_ENV = "AGERE_PREBUILT_WHEEL"
_RUST_CLI_NAME = "agere-tui.exe" if os.name == "nt" else "agere-tui"
_RELEASE_RUST_CLI = (
    TESTS_ROOT.parent / "agere" / "cli-rust" / "target" / "release" / _RUST_CLI_NAME
)


@pytest.fixture(scope="session")
def rust_cli_executable(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The Rust CLI: the one the combined wheel bundles, else a local release build."""
    if prebuilt := os.environ.get(_PREBUILT_WHEEL_ENV):
        member = f"agere/_bin/{_RUST_CLI_NAME}"
        executable = tmp_path_factory.mktemp("rust-cli") / _RUST_CLI_NAME
        with zipfile.ZipFile(prebuilt) as wheel:
            executable.write_bytes(wheel.read(member))
        executable.chmod(0o755)
        return executable
    if _RELEASE_RUST_CLI.exists():
        return _RELEASE_RUST_CLI
    pytest.skip(f"No Rust CLI: set {_PREBUILT_WHEEL_ENV} or run `make build`")


@pytest.fixture
def rust_cli(rust_cli_executable: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make `run_rust_agere` run the Rust CLI."""
    monkeypatch.setenv(RUST_CLI_ENV, str(rust_cli_executable))
    return rust_cli_executable
