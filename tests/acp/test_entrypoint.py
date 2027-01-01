from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import sys
from typing import IO
from unittest.mock import Mock

import pytest

import agere.acp.entrypoint as entrypoint
from agere.utils.platform import is_windows

_POSIX_ONLY = pytest.mark.skipif(
    is_windows(), reason="Windows reads stdio from threads, not the event loop"
)


def _forbid(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("ACP startup ran")


def test_setup_app_server_flag_serves_the_app_server_with_the_rest_of_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served_with: list[list[str]] = []
    monkeypatch.setattr("agere.app_server.stdio.main", served_with.append)
    monkeypatch.setattr(entrypoint, "bootstrap_agere_home", _forbid)
    monkeypatch.setattr("sys.argv", ["agere-acp", "--setup-app-server", "--multiplex"])

    entrypoint.main()

    assert served_with == [["--multiplex"]]


@_POSIX_ONLY
def test_posix_pty_helper_flag_runs_the_harness_pty_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper_argv: list[list[str]] = []

    def _helper(argv: list[str]) -> int:
        helper_argv.append(argv)
        return 127

    monkeypatch.setattr(
        "agere_local_harness.agere._processes._posix_helper.main", _helper
    )
    monkeypatch.setattr(entrypoint, "bootstrap_agere_home", _forbid)
    monkeypatch.setattr(
        "sys.argv", ["agere-acp", "--internal-posix-pty-helper", "3", "4", "5"]
    )

    with pytest.raises(SystemExit) as exit_info:
        entrypoint.main()

    assert helper_argv == [["3", "4", "5"]]
    assert exit_info.value.code == 127


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("exit_code", [0, 1, 130])
def test_setup_delegates_to_tui_and_propagates_exit(
    monkeypatch: pytest.MonkeyPatch, frozen: bool, exit_code: int
) -> None:
    launch = Mock(side_effect=SystemExit(exit_code))
    monkeypatch.setattr(entrypoint, "exec_rust_cli", launch)
    monkeypatch.setattr(entrypoint, "bootstrap_agere_home", _forbid)
    monkeypatch.setattr(sys, "argv", ["agere-acp", "--setup"])
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)

    with pytest.raises(SystemExit) as exit_info:
        entrypoint.main()

    assert exit_info.value.code == exit_code
    launch.assert_called_once_with(
        ["--setup"],
        extra_env={"AGERE_SETUP_ENTRYPOINT": "acp"},
        app_server_cmd=[sys.executable, "--setup-app-server"] if frozen else None,
    )


def test_setup_help_mentions_provider_and_api_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["agere-acp", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        entrypoint.parse_arguments()

    assert exit_info.value.code == 0
    help_output = " ".join(capsys.readouterr().out.split())
    assert (
        "Configure the active model provider and its API key, then exit" in help_output
    )


@pytest.fixture
def pipe() -> Iterator[tuple[IO[str], IO[str]]]:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as reader, os.fdopen(write_fd, "w") as writer:
        yield reader, writer


def test_acp_policy_runs_before_bootstrap(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere import _thread_stack

    calls: list[str] = []
    monkeypatch.setattr(
        _thread_stack, "configure_thread_stack", lambda: calls.append("policy")
    )
    reader, writer = pipe
    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)
    assert calls == ["policy"]


def test_acp_policy_error_stays_off_stdout(
    pipe: tuple[IO[str], IO[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agere import _thread_stack

    def fail() -> None:
        raise ValueError("AGERE_MUSL_THREAD_STACK_SIZE requires decimal bytes")

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", fail)
    reader, writer = pipe
    with pytest.raises(SystemExit) as caught:
        _start_acp(monkeypatch, reader, writer)
    assert caught.value.code == 1
    assert "AGERE_MUSL_THREAD_STACK_SIZE" in capsys.readouterr().err
    writer.close()
    assert reader.read() == ""


@pytest.mark.parametrize(
    "arguments", [["--setup"], ["--setup-app-server"], ["--internal-background-worker"]]
)
def test_acp_special_routes_do_not_apply_normal_policy(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    from agere import _thread_stack

    monkeypatch.setattr(_thread_stack, "configure_thread_stack", _forbid)
    monkeypatch.setattr("sys.argv", ["agere-acp", *arguments])
    monkeypatch.setattr(entrypoint, "_run_setup", lambda: None)
    monkeypatch.setattr("agere.app_server.stdio.main", lambda _: None)
    monkeypatch.setattr(
        "agere.app_server._background_worker_process.main", lambda _: None
    )
    entrypoint.main()


def _start_acp(
    monkeypatch: pytest.MonkeyPatch, stdin: IO[str], stdout: IO[str]
) -> None:
    monkeypatch.setattr("sys.stdin", stdin)
    monkeypatch.setattr("sys.stdout", stdout)
    monkeypatch.setattr("sys.argv", ["agere-acp"])
    monkeypatch.setattr(entrypoint, "bootstrap_agere_home", _forbid)
    entrypoint.main()


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("redirected", "target"),
    [("stdin", "file"), ("stdin", "/dev/null"), ("stdout", "file")],
)
def test_acp_exits_before_startup_when_not_launched_over_stdio_pipes(
    redirected: str,
    target: str,
    pipe: tuple[IO[str], IO[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reader, writer = pipe
    path = Path(target)
    if target == "file":
        path = tmp_path / "stdio.txt"
        path.touch()
    with path.open("r+", encoding="utf-8") as redirect:
        stdin, stdout = (
            (redirect, writer) if redirected == "stdin" else (reader, redirect)
        )
        with pytest.raises(SystemExit) as exit_info:
            _start_acp(monkeypatch, stdin, stdout)

    assert exit_info.value.code == 1
    assert "must be launched by an ACP client" in capsys.readouterr().err


@_POSIX_ONLY
def test_acp_starts_over_stdio_pipes(
    pipe: tuple[IO[str], IO[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, writer = pipe

    with pytest.raises(AssertionError, match="ACP startup ran"):
        _start_acp(monkeypatch, reader, writer)
