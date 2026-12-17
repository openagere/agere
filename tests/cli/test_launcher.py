from __future__ import annotations

from pathlib import Path
import shlex
import signal
import subprocess

import pytest

import agere.cli.launcher as launcher


def _capture_execvpe(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Replace os.execvpe (which never returns) with a recorder."""
    calls: list[dict[str, object]] = []

    def _record(file: str, argv: list[str], env: dict[str, str]) -> None:
        calls.append({"file": file, "argv": argv, "env": env})

    monkeypatch.setattr(launcher.os, "execvpe", _record)
    return calls


def _forbid_execvpe(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("os.execvpe called on the Windows branch")

    monkeypatch.setattr(launcher.os, "execvpe", _fail)


def test_bundled_binary_execs_with_app_server_bin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = tmp_path / "_bin" / "agere-tui"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    console_script = tmp_path / "venv" / "bin" / "agere"
    console_script.parent.mkdir(parents=True)

    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.argv", [str(console_script)])
    monkeypatch.setattr("sys.platform", "linux")
    # Present in the parent env; the bundled path must drop both.
    monkeypatch.setenv("AGERE_APP_SERVER_CWD", "/stale")
    monkeypatch.setenv("AGERE_APP_SERVER_CMD", "uv run agere-app-server")
    calls = _capture_execvpe(monkeypatch)

    launcher.exec_rust_cli(["--version"])

    assert len(calls) == 1
    (call,) = calls
    assert call["file"] == str(bundled)
    assert call["argv"] == [str(console_script), "--version"]
    env = call["env"]
    assert isinstance(env, dict)
    assert env["AGERE_APP_SERVER_BIN"] == str(
        console_script.resolve().parent / launcher._APP_SERVER_SCRIPT
    )
    assert env["AGERE_INVOCATION_BIN"] == str(console_script)
    assert "AGERE_APP_SERVER_CWD" not in env
    assert "AGERE_APP_SERVER_CMD" not in env


def test_app_server_cmd_runs_the_bundled_binary_against_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = tmp_path / "_internal" / "agere" / "_bin" / "agere-tui"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    app_server_cmd = [str(tmp_path / "dir with space" / "agere-acp"), "--serve"]

    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.argv", [])
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("AGERE_APP_SERVER_BIN", "/stale/agere-app-server")
    monkeypatch.setenv("AGERE_APP_SERVER_CWD", "/stale")
    calls = _capture_execvpe(monkeypatch)

    launcher.exec_rust_cli(
        ["--setup"], extra_env={"EXTRA": "1"}, app_server_cmd=app_server_cmd
    )

    (call,) = calls
    assert call["argv"] == [str(bundled), "--setup"]
    env = call["env"]
    assert isinstance(env, dict)
    assert shlex.split(env["AGERE_APP_SERVER_CMD"]) == app_server_cmd
    assert env["EXTRA"] == "1"
    assert "AGERE_APP_SERVER_BIN" not in env
    assert "AGERE_APP_SERVER_CWD" not in env


def test_app_server_cmd_without_rust_cli_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "_bin" / "agere-tui"
    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", missing)
    monkeypatch.setattr(launcher.shutil, "which", lambda *_args, **_kwargs: None)
    _forbid_execvpe(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        launcher.exec_rust_cli(["--setup"], app_server_cmd=["agere-acp"])

    assert str(missing) in str(excinfo.value)
    assert "openagere/agere-tui" in str(excinfo.value)


def test_env_override_execs_agere_tui_and_sets_sibling_app_server_bin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    override_bin = tmp_path / "external" / "agere-tui"
    override_bin.parent.mkdir(parents=True)
    override_bin.touch()
    fake_python_dir = tmp_path / "venv" / "bin"
    fake_python_dir.mkdir(parents=True)
    fake_python = fake_python_dir / "python"
    fake_python.touch()
    sibling_app_server = fake_python_dir / launcher._APP_SERVER_SCRIPT
    sibling_app_server.touch()

    monkeypatch.setenv("AGERE_TUI_BIN", str(override_bin))
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", tmp_path / "_bin" / "missing")
    monkeypatch.setattr("sys.executable", str(fake_python))
    monkeypatch.setattr("sys.argv", [])
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.delenv("AGERE_APP_SERVER_BIN", raising=False)
    monkeypatch.delenv("AGERE_APP_SERVER_CMD", raising=False)
    calls = _capture_execvpe(monkeypatch)

    launcher.exec_rust_cli(["--version"])

    (call,) = calls
    assert call["file"] == str(override_bin)
    assert call["argv"] == [str(override_bin), "--version"]
    env = call["env"]
    assert isinstance(env, dict)
    assert env["AGERE_APP_SERVER_BIN"] == str(sibling_app_server)
    assert "AGERE_APP_SERVER_CWD" not in env


def test_missing_env_override_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing_override = tmp_path / "nope" / "agere-tui"
    monkeypatch.setenv("AGERE_TUI_BIN", str(missing_override))
    _forbid_execvpe(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        launcher.exec_rust_cli([])

    assert str(missing_override) in str(excinfo.value)


def test_path_lookup_execs_agere_tui_and_preserves_app_server_cmd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path_bin = tmp_path / "path" / "agere-tui"
    path_bin.parent.mkdir(parents=True)
    path_bin.touch()
    project_root = tmp_path / "project"
    project_root.mkdir()

    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", tmp_path / "_bin" / "missing")
    monkeypatch.setattr(launcher, "_PROJECT_ROOT", project_root)
    monkeypatch.setattr(
        launcher.shutil, "which", lambda *_args, **_kwargs: str(path_bin)
    )
    monkeypatch.setattr("sys.argv", [])
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.delenv("AGERE_APP_SERVER_BIN", raising=False)
    monkeypatch.setenv("AGERE_APP_SERVER_CMD", "uv run agere-app-server")
    calls = _capture_execvpe(monkeypatch)

    launcher.exec_rust_cli(["some", "arg"])

    (call,) = calls
    assert call["file"] == str(path_bin)
    assert call["argv"] == [str(path_bin), "some", "arg"]
    env = call["env"]
    assert isinstance(env, dict)
    assert env["AGERE_APP_SERVER_CWD"] == str(project_root)
    assert "AGERE_APP_SERVER_BIN" not in env
    assert env["AGERE_APP_SERVER_CMD"] == "uv run agere-app-server"


def test_missing_bundle_and_path_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "_bin" / "missing"
    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", missing)
    monkeypatch.setattr(launcher.shutil, "which", lambda *_args, **_kwargs: None)
    _forbid_execvpe(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        launcher.exec_rust_cli([])

    msg = str(excinfo.value)
    assert str(missing) in msg
    assert "openagere/agere-tui" in msg


def test_windows_leaves_ctrl_c_to_the_tui_and_forwards_returncode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = tmp_path / "_bin" / "agere-tui.exe"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    console_script = tmp_path / "venv" / "Scripts" / "agere.exe"
    console_script.parent.mkdir(parents=True)

    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.argv", [str(console_script)])
    monkeypatch.setattr("sys.platform", "win32")
    _forbid_execvpe(monkeypatch)

    previous = signal.getsignal(signal.SIGINT)
    recorded: list[list[str]] = []

    def _fake_run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
        recorded.append(argv)
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)
        handler(signal.SIGINT, None)
        return subprocess.CompletedProcess(argv, returncode=7)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    with pytest.raises(SystemExit) as excinfo:
        launcher.exec_rust_cli(["--version"])

    assert signal.getsignal(signal.SIGINT) == previous
    assert excinfo.value.code == 7
    assert recorded == [[str(bundled), "--version"]]


@pytest.mark.parametrize("returncode", [0xC0000135, -0x3FFFFECB])
def test_windows_explains_a_missing_dll(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    returncode: int,
) -> None:
    bundled = tmp_path / "_bin" / "agere-tui.exe"
    bundled.parent.mkdir(parents=True)
    bundled.touch()

    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.argv", [str(tmp_path / "agere.exe")])
    monkeypatch.setattr("sys.platform", "win32")
    _forbid_execvpe(monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, env: subprocess.CompletedProcess(argv, returncode=returncode),
    )

    with pytest.raises(SystemExit) as excinfo:
        launcher.exec_rust_cli([])

    assert excinfo.value.code == returncode
    assert f"{bundled} could not start" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args", [[], ["update"], ["--check-upgrade"], ["--", "update"], ["mcp", "list"]]
)
def test_main_passes_argv_to_rust_untouched(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["agere", *args])
    called_with: list[list[str]] = []
    monkeypatch.setattr(launcher, "exec_rust_cli", called_with.append)

    launcher.main()

    assert called_with == [args]


def test_launcher_forwards_bare_invocation_name_and_respects_existing_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = tmp_path / "_bin" / "agere-tui"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("sys.argv", ["agere"])
    monkeypatch.delenv("AGERE_INVOCATION_BIN", raising=False)
    calls = _capture_execvpe(monkeypatch)

    launcher.exec_rust_cli([])
    assert calls[-1]["env"]["AGERE_INVOCATION_BIN"] == "agere"  # type: ignore[index]

    launcher.exec_rust_cli([], extra_env={"AGERE_INVOCATION_BIN": "/custom/agere"})
    assert calls[-1]["env"]["AGERE_INVOCATION_BIN"] == "/custom/agere"  # type: ignore[index]


def test_launcher_uses_bare_name_and_argv0_when_console_script_is_on_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundled = tmp_path / "_bin" / "agere-tui"
    bundled.parent.mkdir(parents=True)
    bundled.touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    console_script = bin_dir / "agere"
    console_script.write_text("#!/bin/sh\n")
    console_script.chmod(0o755)

    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("sys.argv", [str(console_script)])
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("AGERE_INVOCATION_BIN", raising=False)
    calls = _capture_execvpe(monkeypatch)

    launcher.exec_rust_cli(["--trust"])
    (call,) = calls
    assert call["file"] == str(bundled)
    assert call["argv"] == ["agere", "--trust"]
    assert call["env"]["AGERE_INVOCATION_BIN"] == "agere"  # type: ignore[index]


def test_installed_rust_cli_binary_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    override = tmp_path / "override" / "agere-tui"
    bundled = tmp_path / "_bin" / "agere-tui"
    on_path = tmp_path / "path" / "agere-tui"
    monkeypatch.delenv("AGERE_TUI_BIN", raising=False)
    monkeypatch.setattr(launcher, "_BUNDLED_BIN", bundled)
    monkeypatch.setattr(
        launcher.shutil,
        "which",
        lambda *_args, **_kwargs: str(on_path) if on_path.exists() else None,
    )

    assert launcher.installed_rust_cli_binary() is None
    on_path.parent.mkdir(parents=True)
    on_path.write_bytes(b"")
    assert launcher.installed_rust_cli_binary() == on_path

    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"")
    assert launcher.installed_rust_cli_binary() == bundled

    override.parent.mkdir(parents=True)
    override.write_bytes(b"")
    monkeypatch.setenv("AGERE_TUI_BIN", str(override))
    assert launcher.installed_rust_cli_binary() == override
