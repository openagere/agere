"""Build-time helper for the PyInstaller spec.

The Unified Runtime — the ``agere_local_harness`` Python package and its
native ``_native`` extension — is a required component of the frozen
``agere-app-server``. ``agere-app-server.spec`` collects it through this
helper unconditionally, and the build fails when it cannot be collected, so a
packaging error can never produce a binary without its runtime.

On Windows the helper also collects ``winpty`` (pywinpty), which the Runtime
and the managed shell load through ``importlib.import_module`` and PyInstaller
therefore cannot discover. A Windows build without it fails instead of
producing a binary that silently falls back to the non-PTY shell backend.
"""

from __future__ import annotations

from importlib import import_module, util
import sys
from typing import Any, NoReturn

_RUNTIME_PACKAGE = "agere_local_harness"
_RUNTIME_NATIVE = f"{_RUNTIME_PACKAGE}._native"
_RUNTIME_AGERE = f"{_RUNTIME_PACKAGE}.agere"
_WINDOWS_PTY_PACKAGE = "winpty"


class UnifiedRuntimeRequiredError(SystemExit):
    """The build cannot produce a frozen executable without the Runtime."""


def _fail_build(reason: str) -> NoReturn:
    raise UnifiedRuntimeRequiredError(
        f"The Unified Runtime is a required component of the frozen Agere app "
        f"server, but {reason}. The Runtime Python package and its native "
        f"extension ship inside the agere wheel; install it with "
        f"'uv sync --no-dev --group build' and rebuild."
    )


def require_unified_runtime() -> None:
    """Fail the build unless the Runtime and its host factory load."""
    if util.find_spec(_RUNTIME_PACKAGE) is None:
        _fail_build(f"the {_RUNTIME_PACKAGE!r} package is not installed")
    if util.find_spec(_RUNTIME_NATIVE) is None:
        _fail_build(f"the {_RUNTIME_NATIVE!r} native extension is not installed")
    try:
        runtime_agere = import_module(_RUNTIME_AGERE)
    except Exception as exc:
        _fail_build(f"importing {_RUNTIME_AGERE!r} failed: {type(exc).__name__}: {exc}")
    host_factory = getattr(runtime_agere, "create_harness_host", None)
    if not callable(host_factory):
        _fail_build(f"{_RUNTIME_AGERE!r} has no create_harness_host factory")
    try:
        host_factory()
    except Exception as exc:
        _fail_build(
            f"constructing the Unified Runtime Host failed: {type(exc).__name__}: {exc}"
        )


def require_windows_pty() -> None:
    try:
        import_module(_WINDOWS_PTY_PACKAGE)
    except Exception as exc:
        raise UnifiedRuntimeRequiredError(
            f"Windows builds must bundle pywinpty for the PTY shell backend, but "
            f"importing {_WINDOWS_PTY_PACKAGE!r} failed: {type(exc).__name__}: "
            f"{exc}. Install it with 'uv sync --no-dev --group build' and rebuild."
        ) from exc


def collect_unified_runtime(
    platform: str = sys.platform,
) -> tuple[list[Any], list[Any], list[Any]]:
    """Collect the Runtime, its native extension, and winpty on Windows, or fail."""
    require_unified_runtime()
    if platform == "win32":
        require_windows_pty()
    # PyInstaller is only importable in a packaging environment
    # (uv sync --group build), so it stays a lazy, dev-env-optional import.
    from PyInstaller.utils.hooks import (  # pyright: ignore[reportMissingModuleSource]
        collect_all,
    )

    packages = [_RUNTIME_PACKAGE]
    if platform == "win32":
        packages.append(_WINDOWS_PTY_PACKAGE)
    datas: list[Any] = []
    binaries: list[Any] = []
    hidden_imports: list[Any] = []
    for package in packages:
        package_datas, package_binaries, package_hidden_imports = collect_all(package)
        datas += package_datas
        binaries += package_binaries
        hidden_imports += package_hidden_imports
    return datas, binaries, hidden_imports
