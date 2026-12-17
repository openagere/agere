from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import sys

# Kept intentionally tiny: the `agere` console script lands here and only execs
# the Rust TUI, so it must not import the rest of the Python package.

if sys.platform == "win32":
    _BIN_NAME = "agere-tui.exe"
    _APP_SERVER_SCRIPT = "agere-app-server.exe"
else:
    _BIN_NAME = "agere-tui"
    _APP_SERVER_SCRIPT = "agere-app-server"

# agere/
#   _bin/                <-- Exists if the Rust CLI is bundled in the wheel.
#     agere-tui(.exe)
#   cli/
#     launcher.py        <-- This file
_PKG_ROOT = Path(__file__).resolve().parents[1]
_BUNDLED_BIN = _PKG_ROOT / "_bin" / _BIN_NAME
_PROJECT_ROOT = _PKG_ROOT.parent
_TUI_BIN_ENV = "AGERE_TUI_BIN"
# NTSTATUS for a process Windows could not load because a DLL it imports is missing.
_STATUS_DLL_NOT_FOUND = 0xC0000135
_APP_SERVER_ENV_KEYS = (
    "AGERE_APP_SERVER_CMD",
    "AGERE_APP_SERVER_BIN",
    "AGERE_APP_SERVER_CWD",
    "AGERE_APP_SERVER_BUILD",
)
# The shared app server (ADR 0023): the build id `agere-tui` keys it by, set only
# when no app-server override reached the launcher.
_BUILD_ENV = "AGERE_APP_SERVER_BUILD"
_MANUAL_OVERRIDES = (
    "AGERE_APP_SERVER_CMD",
    "AGERE_APP_SERVER_BIN",
    "AGERE_REPLAY_BIN",
    "AGERE_REPLAY_FIXTURE",
)
_FROM_SOURCE_ENV = "AGERE_SHARED_APP_SERVER_FROM_SOURCE"
_FLAG_ENV = "AGERE_EXPERIMENTAL_SHARED_APP_SERVER"
_STARTUP_CACHE = "ui_startup_config.json"
_TRUE = frozenset({"1", "true", "yes", "on", "t", "y"})
_INVOCATION_BIN_ENV = "AGERE_INVOCATION_BIN"


def main() -> None:
    exec_rust_cli(sys.argv[1:])


def exec_rust_cli(
    passthrough: list[str],
    *,
    extra_env: dict[str, str] | None = None,
    app_server_cmd: list[str] | None = None,
) -> None:
    """Run the Rust TUI in the caller's cwd; `app_server_cmd` sets its app-server."""
    env = {**os.environ, **(extra_env or {})}
    invocation = env.get(_INVOCATION_BIN_ENV) or _invocation_bin(env)
    if invocation:
        env[_INVOCATION_BIN_ENV] = invocation
    binary = _rust_cli_binary(env)
    bundled = binary == _BUNDLED_BIN
    selected = _app_server_env(env, app_server_cmd, bundled=bundled)
    if app_server_cmd is None:
        selected.update(_shared_build_env(env, bundled=bundled))
    # Stale values from the parent env must not shadow the selected app-server.
    for name in _APP_SERVER_ENV_KEYS:
        env.pop(name, None)
    env.update(selected)
    if sys.platform == "win32":
        # execvpe does not overlay the process on Windows; run and forward the code.
        import signal
        import subprocess

        argv = [str(binary), *passthrough]
        # Both processes receive console Ctrl+C. Only the TUI should act on it.
        previous = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            returncode = subprocess.run(argv, env=env).returncode
        finally:
            signal.signal(signal.SIGINT, previous)
        # Windows reports the NTSTATUS unsigned here and signed in shells.
        if returncode & 0xFFFFFFFF == _STATUS_DLL_NOT_FOUND:
            print(
                f"{binary} could not start: Windows could not find a DLL it needs.",
                file=sys.stderr,
            )
        sys.exit(returncode)
    # Preserve the user-facing invocation as argv[0] across exec so tools
    # inspecting /proc/<pid>/cmdline see the launched command rather than _bin/agere-tui.
    argv = [invocation or str(binary), *passthrough]
    os.execvpe(str(binary), argv, env)


def _invocation_bin(env: dict[str, str]) -> str | None:
    if not sys.argv:
        return None
    raw = sys.argv[0]
    if not raw or raw.startswith("-"):
        return None
    if "/" in raw or "\\" in raw:
        path = Path(raw)
        if not path.is_absolute():
            path = Path.cwd() / path
        normalized = os.path.normpath(str(path))
        # Console scripts receive their resolved path in sys.argv[0] even when
        # invoked by bare name on PATH; prefer the bare name when PATH resolves
        # back to the exact same entry.
        if bare := _bare_name_on_path(normalized, env.get("PATH")):
            return bare
        return normalized
    return raw


def _bare_name_on_path(normalized: str, path_env: str | None) -> str | None:
    name = Path(normalized).name
    if not name or name.startswith("-") or not path_env:
        return None
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = os.path.join(entry, name)
        if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
            continue
        try:
            if os.path.samefile(candidate, normalized):
                return name
        except OSError:
            pass
        # First executable match on PATH shadows anything later in PATH.
        return None
    return None


def installed_rust_cli_binary() -> Path | None:
    """The Rust TUI this install execs; None when none is available.

    The shared app server accepts `connect` from this file only.
    """
    if override := os.environ.get(_TUI_BIN_ENV):
        path = Path(override)
        if path.exists():
            return path
    if _BUNDLED_BIN.exists():
        return _BUNDLED_BIN
    if found := shutil.which("agere-tui"):
        return Path(found)
    return None


def _rust_cli_binary(env: dict[str, str]) -> Path:
    if override := env.get(_TUI_BIN_ENV):
        path = Path(override)
        if not path.exists():
            sys.exit(f"{_TUI_BIN_ENV} points to missing binary: {path}")
        return path
    if _BUNDLED_BIN.exists():
        return _BUNDLED_BIN
    if found := shutil.which("agere-tui", path=env.get("PATH")):
        return Path(found)
    sys.exit(
        f"agere-tui binary not found (checked {_TUI_BIN_ENV}, {_BUNDLED_BIN}, and PATH). "
        "Install openagere/agere-tui or set AGERE_TUI_BIN."
    )


def _app_server_env(
    env: dict[str, str], app_server_cmd: list[str] | None, *, bundled: bool
) -> dict[str, str]:
    if app_server_cmd is not None:
        return {"AGERE_APP_SERVER_CMD": shlex.join(app_server_cmd)}
    if bundled:
        # Wheel install: point the Rust client at the installed agere-app-server.
        script = Path(sys.argv[0]).resolve().parent / _APP_SERVER_SCRIPT
        return {"AGERE_APP_SERVER_BIN": str(script)}
    if bin_override := env.get("AGERE_APP_SERVER_BIN"):
        return {"AGERE_APP_SERVER_BIN": bin_override}
    if cmd := env.get("AGERE_APP_SERVER_CMD"):
        return {"AGERE_APP_SERVER_CWD": str(_PROJECT_ROOT), "AGERE_APP_SERVER_CMD": cmd}
    sibling = Path(sys.executable).parent / _APP_SERVER_SCRIPT
    if sibling.exists():
        return {"AGERE_APP_SERVER_BIN": str(sibling)}
    return {"AGERE_APP_SERVER_CWD": str(_PROJECT_ROOT)}


def _shared_build_env(env: dict[str, str], *, bundled: bool) -> dict[str, str]:
    """`AGERE_APP_SERVER_BUILD` for `agere-tui`, which shares a server only with it.

    Empty with an override set by hand, an editable install without the
    bundled runtime, or a source checkout that did not opt in; and when the
    flag cannot be on, so a launch with it off never pays for the hash.
    """
    if any(env.get(name) for name in _MANUAL_OVERRIDES):
        return {}
    if env.get("AGERE_EXTERNAL_HARNESS") == "1":
        return {}
    if not bundled and env.get(_FROM_SOURCE_ENV, "").lower() not in _TRUE:
        return {}
    if not _flag_may_be_on(env):
        return {}
    from agere import __version__
    from agere.core.build_id import compute_build_id

    build = compute_build_id(_PKG_ROOT, __version__)
    return {_BUILD_ENV: build} if build else {}


def _flag_may_be_on(env: dict[str, str]) -> bool:
    """The variable, or the startup cache `agere-tui` decides from, may turn
    the shared server on. `agere-tui` applies the real precedence; a wrong yes
    here only costs the hash.
    """
    if env.get(_FLAG_ENV, "").lower() in _TRUE:
        return True
    home = env.get("AGERE_HOME") or os.path.join(os.path.expanduser("~"), ".agere")
    try:
        with open(os.path.join(os.path.expanduser(home), _STARTUP_CACHE), "rb") as file:
            cache = file.read(1 << 20)
    except OSError:
        return False
    key = b'"sharedAppServer"'
    start = cache.find(key)
    if start < 0:
        return False
    rest = cache[start + len(key) :].lstrip()
    return rest.startswith(b":") and rest[1:].lstrip().startswith(b"true")
