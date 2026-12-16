"""Build the Agere wheel containing the Unified Harness native module and runtime.

An editable install with ``AGERE_EXTERNAL_HARNESS=1`` leaves the Harness out
instead: it builds pure-Python ``agere`` from source and expects
``agere-local-harness`` to be installed separately.
Wheel builds ignore the variable: a wheel always carries the Harness.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import hashlib
import importlib
import os
from pathlib import Path
import platform
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from types import ModuleType
from typing import IO, Any
import zipfile

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import maturin

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PUBLIC_HARNESS_ROOT = _PROJECT_ROOT / "harness"
_BUILD_ROOT = _PROJECT_ROOT / ".native-build"
_STAGED_CORE = _BUILD_ROOT / "harness-core"
_HARNESS_TARGET = _BUILD_ROOT / "harness-target"
_RUNTIME_PACKAGE = Path("runtimes/python/python/agere_local_harness")
_BUNDLED_RUNTIME = _PROJECT_ROOT / "agere_local_harness"
_SDIST_HARNESS_PARTS = (
    "core/Cargo.toml",
    "core/Cargo.lock",
    "core/src",
    "rust-toolchain.toml",
    _RUNTIME_PACKAGE.as_posix(),
)
_EXTERNAL_HARNESS_ENV = "AGERE_EXTERNAL_HARNESS"
_PREBUILT_HARNESS_ENV = "AGERE_PREBUILT_HARNESS_WHEEL"
_UV_BUILD_REQUIREMENT = "uv_build>=0.9.7,<0.10.0"
_UV_BUILD_SDIST_REQUIREMENT = "uv_build==0.9.30"
_BUILD_LOCK_NAME = "build.lock"
_ZIG_ARCHITECTURES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}
_ELFCLASS32 = 1
_ELFCLASS64 = 2
_PT_INTERP = 3
_COMPATIBILITY_FLAGS = frozenset({"--compatibility", "--manylinux"})
_LEGACY_MANYLINUX_GLIBC = {
    "manylinux1": (2, 5),
    "manylinux2010": (2, 12),
    "manylinux2014": (2, 17),
}
_RUNTIME_WHEEL_MARKERS = (
    "agere_local_harness/__init__.py",
    "agere_local_harness/protocol.py",
    "agere_local_harness/runtime.py",
    "agere_local_harness/session_protocol.py",
    "agere_local_harness/agere/__init__.py",
)
_CARGO_MISSING = (
    "Building from source requires the Rust toolchain, but `cargo` was not "
    "found on PATH. Install it with rustup, then open a new shell and retry."
)


class NativeBuildError(RuntimeError):
    """The combined native wheel inputs cannot be prepared."""


def get_requires_for_build_wheel(
    config_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    if _prebuilt_harness() is not None:
        return [_UV_BUILD_REQUIREMENT]
    return _maturin_requirements(config_settings, editable=False)


def get_requires_for_build_editable(
    config_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    if _external_harness():
        return [_UV_BUILD_REQUIREMENT]
    return _maturin_requirements(config_settings, editable=True)


def _maturin_requirements(
    config_settings: Mapping[str, Any] | None, *, editable: bool
) -> list[str]:
    hook = (
        maturin.get_requires_for_build_editable
        if editable
        else maturin.get_requires_for_build_wheel
    )
    portable = not editable and not _from_sdist()
    if shutil.which("rustc") is None:
        requirements = hook(config_settings)
        arguments = list(maturin.get_maturin_pep517_args(config_settings))
        if "--" in arguments:
            arguments = arguments[: arguments.index("--")]
        target = _cargo_target_triple(arguments) or os.environ.get("CARGO_BUILD_TARGET")
        if not target and sys.platform.startswith("linux"):
            libc = "musl" if _interpreter_uses_musl() else "gnu"
            target = f"{platform.machine().lower()}-unknown-linux-{libc}"
        arguments = _wheel_arguments(arguments, target, portable)
        if "--zig" in arguments:
            requirements.append("ziglang==0.16.0")
        return requirements
    with _maturin_environment(
        config_settings, portable_linux_wheel=portable
    ) as settings:
        requirements = hook(settings)
        if "--zig" in shlex.split(os.environ["MATURIN_PEP517_ARGS"]):
            requirements.append("ziglang==0.16.0")
        return requirements


def get_requires_for_build_sdist(
    config_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    del config_settings
    return [_UV_BUILD_SDIST_REQUIREMENT]


def prepare_metadata_for_build_wheel(
    metadata_directory: str, config_settings: Mapping[str, Any] | None = None
) -> str:
    if _prebuilt_harness() is not None:
        return _uv_build().prepare_metadata_for_build_wheel(
            metadata_directory, config_settings
        )
    with (
        _require_cargo(),
        _maturin_environment(config_settings) as settings,
        _wheel_harness(),
    ):
        return maturin.prepare_metadata_for_build_wheel(metadata_directory, settings)


def prepare_metadata_for_build_editable(
    metadata_directory: str, config_settings: Mapping[str, Any] | None = None
) -> str:
    if _external_harness():
        return _uv_build().prepare_metadata_for_build_editable(
            metadata_directory, config_settings
        )
    with (
        _require_cargo(),
        _maturin_environment(config_settings) as settings,
        _exclusive_build_lock(),
    ):
        _stage_harness()
        return maturin.prepare_metadata_for_build_editable(metadata_directory, settings)


def build_wheel(
    wheel_directory: str,
    config_settings: Mapping[str, Any] | None = None,
    metadata_directory: str | None = None,
) -> str:
    prebuilt = _prebuilt_harness()
    if prebuilt is not None:
        return _assemble_wheel(prebuilt, Path(wheel_directory), config_settings)
    with (
        _require_cargo(),
        _maturin_environment(
            config_settings, portable_linux_wheel=not _from_sdist()
        ) as settings,
        _wheel_harness(),
    ):
        wheel_name = maturin.build_wheel(wheel_directory, settings, metadata_directory)
    _validate_wheel_contents(Path(wheel_directory) / wheel_name)
    return wheel_name


def build_editable(
    wheel_directory: str,
    config_settings: Mapping[str, Any] | None = None,
    metadata_directory: str | None = None,
) -> str:
    if _external_harness():
        return _uv_build().build_editable(
            wheel_directory, config_settings, metadata_directory
        )
    with (
        _require_cargo(),
        _maturin_environment(config_settings) as settings,
        _exclusive_build_lock(),
    ):
        _stage_harness()
        return maturin.build_editable(wheel_directory, settings, metadata_directory)


def _external_harness() -> bool:
    return os.environ.get(_EXTERNAL_HARNESS_ENV) == "1"


def _from_sdist() -> bool:
    return (_PROJECT_ROOT / "PKG-INFO").is_file()


def _uv_build() -> ModuleType:
    return importlib.import_module("uv_build")


def _prebuilt_harness() -> Path | None:
    harness_wheel = os.environ.get(_PREBUILT_HARNESS_ENV)
    return Path(harness_wheel) if harness_wheel else None


def _assemble_wheel(
    harness_wheel: Path,
    wheel_directory: Path,
    config_settings: Mapping[str, Any] | None,
) -> str:
    """Package pure-Python package with prebuilt Harness wheel."""
    tag = harness_wheel.name.removesuffix(".whl").split("-", 2)[2]
    with tempfile.TemporaryDirectory() as scratch:
        pure_name = _uv_build().build_wheel(scratch, config_settings)
        if not pure_name.endswith("-py3-none-any.whl"):
            raise NativeBuildError(f"expected a pure-Python wheel, got {pure_name}")
        name = pure_name.replace("-py3-none-any.whl", f"-{tag}.whl")
        with (
            zipfile.ZipFile(Path(scratch) / pure_name) as python,
            zipfile.ZipFile(harness_wheel) as harness,
            zipfile.ZipFile(wheel_directory / name, "w") as wheel,
        ):
            dist_info = next(
                path.split("/")[0]
                for path in python.namelist()
                if path.split("/")[0].endswith(".dist-info")
            )
            records: list[str] = []

            def add(path: str, data: bytes, mode: int = 0o644) -> None:
                info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
                info.external_attr = (0o100000 | mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                wheel.writestr(info, data)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                records.append(
                    f"{path},sha256={digest.rstrip(b'=').decode()},{len(data)}"
                )

            skipped = (f"{dist_info}/RECORD", f"{dist_info}/WHEEL")
            for path in python.namelist():
                if not path.endswith("/") and not path.startswith(skipped):
                    add(path, python.read(path))
            for info in harness.infolist():
                if not info.is_dir() and ".dist-info/" not in info.filename:
                    mode = (info.external_attr >> 16) & 0o777 or 0o644
                    add(info.filename, harness.read(info), mode)
            python_tag, abi_tag, platform_tag = tag.split("-")
            tags = [
                f"Tag: {py}-{abi}-{platform}"
                for py in python_tag.split(".")
                for abi in abi_tag.split(".")
                for platform in platform_tag.split(".")
            ]
            metadata = ["Wheel-Version: 1.0", "Generator: agere"]
            metadata += ["Root-Is-Purelib: false", *tags, ""]
            add(f"{dist_info}/WHEEL", "\n".join(metadata).encode())
            wheel.writestr(
                f"{dist_info}/RECORD",
                "\n".join([*records, f"{dist_info}/RECORD,,", ""]),
            )
    return name


def build_sdist(
    sdist_directory: str, config_settings: Mapping[str, Any] | None = None
) -> str:
    harness = _harness_root()
    with tempfile.TemporaryDirectory() as scratch:
        name = _uv_build().build_sdist(scratch, config_settings)
        root = name.removesuffix(".tar.gz")
        with (
            tarfile.open(Path(scratch) / name) as base,
            tarfile.open(Path(sdist_directory) / name, "w:gz") as sdist,
        ):
            for member in base.getmembers():
                sdist.addfile(member, base.extractfile(member))
            for part in _SDIST_HARNESS_PARTS:
                source_only = (
                    _runtime_source_only
                    if part == _RUNTIME_PACKAGE.as_posix()
                    else _source_only
                )
                sdist.add(harness / part, f"{root}/harness/{part}", filter=source_only)
    return name


def _source_only(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if member.name.endswith(("/__pycache__", ".pyc", ".so", ".pyd")):
        return None
    return member


def _runtime_source_only(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if member.isdir() or member.name.endswith((".py", ".pyi", "/py.typed")):
        return member
    return None


@contextmanager
def _require_cargo() -> Iterator[None]:
    if os.environ.get("MATURIN_NO_INSTALL_RUST") and shutil.which("cargo") is None:
        raise NativeBuildError(_CARGO_MISSING)
    environment = maturin._get_env()
    original = {name: os.environ.get(name) for name in environment or {}}
    if environment:
        os.environ.update(environment)
    try:
        yield
    finally:
        for name, value in original.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _harness_root() -> Path:
    if (_PUBLIC_HARNESS_ROOT / "core" / "Cargo.toml").is_file():
        return _PUBLIC_HARNESS_ROOT
    raise NativeBuildError("Unified Harness source is missing")


def _stage_harness() -> None:
    harness_root = _harness_root()
    _stage_core(harness_root)
    source_runtime = _runtime_source(harness_root)
    if source_runtime is None:
        return
    _replace_runtime(source_runtime)


def _stage_core(harness_root: Path) -> None:
    source_core = harness_root / "core"
    toolchain = harness_root / "rust-toolchain.toml"
    if not toolchain.is_file():
        raise NativeBuildError(f"Harness Rust toolchain pin is missing: {toolchain}")
    shutil.rmtree(_STAGED_CORE, ignore_errors=True)
    _STAGED_CORE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source_core,
        _STAGED_CORE,
        symlinks=True,
        ignore=shutil.ignore_patterns("target", ".cache"),
    )
    shutil.copy2(toolchain, _STAGED_CORE / toolchain.name)


def _runtime_source(harness_root: Path) -> Path | None:
    source_runtime = harness_root / _RUNTIME_PACKAGE
    if source_runtime.is_dir():
        return source_runtime
    if (_BUNDLED_RUNTIME / "__init__.py").is_file():
        return None
    raise NativeBuildError(
        f"Harness Python runtime is missing: no source at {source_runtime} and "
        f"no complete bundled copy at {_BUNDLED_RUNTIME}."
    )


def _copy_runtime(source_runtime: Path, destination: Path) -> None:
    shutil.copytree(
        source_runtime,
        destination,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_native.*"),
    )


def _prepare_runtime(source_runtime: Path) -> tuple[Path, Path]:
    _BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    swap_root = Path(tempfile.mkdtemp(prefix="runtime-swap-", dir=_BUILD_ROOT))
    staged_runtime = swap_root / "staged"
    try:
        _copy_runtime(source_runtime, staged_runtime)
    except Exception:
        shutil.rmtree(swap_root, ignore_errors=True)
        raise
    return swap_root, staged_runtime


def _replace_runtime(source_runtime: Path) -> None:
    swap_root, staged_runtime = _prepare_runtime(source_runtime)
    backup = swap_root / "original"
    moved_original = False
    activation_started = False
    try:
        if _BUNDLED_RUNTIME.is_dir():
            shutil.move(_BUNDLED_RUNTIME, backup)
            moved_original = True
        activation_started = True
        shutil.move(staged_runtime, _BUNDLED_RUNTIME)
    except Exception:
        if activation_started:
            shutil.rmtree(_BUNDLED_RUNTIME, ignore_errors=True)
        if moved_original:
            shutil.move(backup, _BUNDLED_RUNTIME)
        raise
    finally:
        shutil.rmtree(swap_root, ignore_errors=True)


def _validate_wheel_contents(wheel: Path) -> None:
    if not wheel.is_file():
        raise NativeBuildError(f"Maturin did not produce {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        names = frozenset(archive.namelist())
    missing = [entry for entry in _RUNTIME_WHEEL_MARKERS if entry not in names]
    if missing:
        raise NativeBuildError(
            f"Combined wheel is missing bundled components {', '.join(missing)} in {wheel}"
        )


@contextmanager
def _exclusive_build_lock() -> Iterator[None]:
    _BUILD_ROOT.mkdir(parents=True, exist_ok=True)
    with open(_BUILD_ROOT / _BUILD_LOCK_NAME, "a+b") as lock_file:
        _acquire_build_lock(lock_file)
        try:
            yield
        finally:
            _release_build_lock(lock_file)


def _acquire_build_lock(lock_file: IO[bytes]) -> None:
    if os.name == "nt":
        while True:
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:
                time.sleep(0.5)
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)


def _release_build_lock(lock_file: IO[bytes]) -> None:
    if os.name == "nt":
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextmanager
def _wheel_harness() -> Iterator[None]:
    with _exclusive_build_lock():
        harness_root = _harness_root()
        _stage_core(harness_root)
        source_runtime = _runtime_source(harness_root)
        if source_runtime is None:
            yield
            return

        swap_root, staged_runtime = _prepare_runtime(source_runtime)
        backup = swap_root / "original"
        had_bundled_runtime = _BUNDLED_RUNTIME.is_dir()
        moved_original = False
        activation_started = False
        try:
            if had_bundled_runtime:
                shutil.move(_BUNDLED_RUNTIME, backup)
                moved_original = True
            activation_started = True
            shutil.move(staged_runtime, _BUNDLED_RUNTIME)
            yield
        finally:
            if activation_started:
                shutil.rmtree(_BUNDLED_RUNTIME, ignore_errors=True)
            if moved_original:
                shutil.move(backup, _BUNDLED_RUNTIME)
            shutil.rmtree(swap_root, ignore_errors=True)


def _cargo_target_triple(arguments: list[str]) -> str | None:
    targets = []
    for index, argument in enumerate(arguments):
        if argument == "--":
            break
        if argument.startswith("--target="):
            targets.append(argument.removeprefix("--target="))
        elif argument == "--target":
            value = arguments[index + 1 : index + 2]
            if not value or value[0].startswith("-"):
                raise NativeBuildError("--target needs a Rust target triple")
            targets.append(value[0])
    if len(targets) > 1 or targets == [""]:
        raise NativeBuildError("Set exactly one nonempty --target")
    return targets[0] if targets else None


def _interpreter_uses_musl() -> bool:
    try:
        with open(sys.executable, "rb") as executable:
            header = executable.read(64)
            if (
                len(header) < 52  # noqa: PLR2004 -- ELF32 header size
                or header[:4] != b"\x7fELF"
                or header[4] not in {_ELFCLASS32, _ELFCLASS64}
            ):
                return False
            endian = "<" if header[5] == 1 else ">"
            if header[4] == _ELFCLASS64:
                offset = struct.unpack_from(endian + "Q", header, 32)[0]
                size, count = struct.unpack_from(endian + "HH", header, 54)
                program_format = endian + "IIQQQQQQ"
            else:
                offset = struct.unpack_from(endian + "I", header, 28)[0]
                size, count = struct.unpack_from(endian + "HH", header, 42)
                program_format = endian + "IIIIIIII"
            for index in range(count):
                executable.seek(offset + index * size)
                program = struct.unpack(program_format, executable.read(size))
                if program[0] == _PT_INTERP:
                    executable.seek(
                        program[2] if header[4] == _ELFCLASS64 else program[1]
                    )
                    loader = executable.read(
                        program[5] if header[4] == _ELFCLASS64 else program[4]
                    )
                    return b"ld-musl-" in loader
    except (OSError, struct.error):
        pass
    return False


def _native_target() -> str | None:
    try:
        result = subprocess.run(
            ["rustc", "-vV"],
            cwd=_PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        for line in result.stdout.splitlines():
            if line.startswith("host: "):
                return line.removeprefix("host: ").strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    if sys.platform.startswith("linux"):
        arch = _ZIG_ARCHITECTURES.get(platform.machine().lower())
        if arch:
            libc = "musl" if _interpreter_uses_musl() else "gnu"
            return f"{arch}-unknown-linux-{libc}"
        raise NativeBuildError(
            "Cannot resolve the native Rust target. Install rustc or set --target."
        )
    return None


def _resolved_target(arguments: list[str]) -> str | None:
    target = _cargo_target_triple(arguments) or os.environ.get("CARGO_BUILD_TARGET")
    if target and (target.endswith(".json") or "/" in target or "\\" in target):
        raise NativeBuildError(
            f"Cannot consistently resolve custom Cargo target {target!r}."
        )
    interpreter_target = _cargo_target_triple(maturin._additional_pep517_args())
    if interpreter_target:
        if target and target != interpreter_target:
            raise NativeBuildError(
                f"Maturin's interpreter target {interpreter_target!r} conflicts "
                f"with {target!r}."
            )
        return interpreter_target
    return target or _native_target()


@contextmanager
def _maturin_environment(
    config_settings: Mapping[str, Any] | None = None,
    *,
    portable_linux_wheel: bool = False,
) -> Iterator[dict[str, Any]]:
    original_arguments = os.environ.get("MATURIN_PEP517_ARGS")
    original_target = os.environ.get("CARGO_TARGET_DIR")
    original_strip = os.environ.get("CARGO_PROFILE_RELEASE_STRIP")
    original_build_target = os.environ.get("CARGO_BUILD_TARGET")
    arguments = list(maturin.get_maturin_pep517_args(config_settings))
    rustc_arguments = []
    if "--" in arguments:
        boundary = arguments.index("--")
        rustc_arguments = arguments[boundary:]
        arguments = arguments[:boundary]
    target = _resolved_target(arguments)
    interpreter_target = _cargo_target_triple(maturin._additional_pep517_args())
    if interpreter_target:
        if explicit_target := _cargo_target_triple(arguments):
            if "--target" in arguments:
                index = arguments.index("--target")
                del arguments[index : index + 2]
            else:
                arguments.remove(f"--target={explicit_target}")
    elif target and not _cargo_target_triple(arguments):
        arguments.extend(["--target", target])
    arguments = _wheel_arguments(arguments, target, portable_linux_wheel)
    arguments.extend(rustc_arguments)
    settings = dict(config_settings or {})
    settings.pop("maturin.build-args", None)
    settings.pop("build-args", None)
    os.environ["MATURIN_PEP517_ARGS"] = shlex.join(arguments)
    os.environ["CARGO_TARGET_DIR"] = str(_HARNESS_TARGET)
    if interpreter_target:
        os.environ["CARGO_BUILD_TARGET"] = interpreter_target
    if sys.platform == "darwin" and original_strip is None:
        os.environ["CARGO_PROFILE_RELEASE_STRIP"] = "none"
    try:
        yield settings
    finally:
        for name, original in (
            ("MATURIN_PEP517_ARGS", original_arguments),
            ("CARGO_TARGET_DIR", original_target),
            ("CARGO_PROFILE_RELEASE_STRIP", original_strip),
            ("CARGO_BUILD_TARGET", original_build_target),
        ):
            if original is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = original


def _wheel_arguments(
    arguments: list[str], target: str | None, portable_linux_wheel: bool
) -> list[str]:
    arguments = [
        part
        for argument in arguments
        for part in (
            argument.split("=", 1)
            if argument.partition("=")[0] in _COMPATIBILITY_FLAGS
            else [argument]
        )
    ]
    if "--locked" not in arguments and "--frozen" not in arguments:
        arguments.append("--locked")
    if not target or "-linux-" not in target:
        return arguments
    musl = "-linux-musl" in target
    tags = _compatibility_tags(arguments)
    if (musl and any(tag.startswith("manylinux") for tag in tags)) or (
        not musl and any(tag.startswith("musllinux") for tag in tags)
    ):
        raise NativeBuildError(f"Wheel compatibility contradicts target {target!r}.")
    if not portable_linux_wheel:
        return arguments
    if not _has_compatibility(arguments):
        arguments.extend([
            "--compatibility",
            "musllinux_1_2" if musl else "manylinux_2_28",
        ])
    native_linux_wheel = "linux" in tags
    if not musl and not native_linux_wheel and "--zig" not in arguments:
        arguments.append("--zig")
    return arguments


def _has_compatibility(arguments: list[str]) -> bool:
    return any(
        argument in _COMPATIBILITY_FLAGS
        or argument.startswith(tuple(f"{flag}=" for flag in _COMPATIBILITY_FLAGS))
        for argument in arguments
    )


def _compatibility_tags(arguments: list[str]) -> list[str]:
    tags = []
    reading_tags = False
    for argument in arguments:
        if argument == "--":
            break
        flag, equals, value = argument.partition("=")
        if flag in _COMPATIBILITY_FLAGS:
            reading_tags = True
            if equals:
                tags.append(value)
        elif argument.startswith("-"):
            reading_tags = False
        elif reading_tags:
            tags.append(argument)
    return tags
