from __future__ import annotations

from contextlib import contextmanager, nullcontext
import importlib.util
import os
from pathlib import Path
import shlex
import struct
import subprocess
import sys
import tarfile
from types import ModuleType
import zipfile

import maturin as real_maturin
from maturin import get_maturin_pep517_args
import pytest

BACKEND_PATH = Path(__file__).parents[1] / "build_backend/maturin_backend.py"


def _load_backend(
    monkeypatch: pytest.MonkeyPatch, *, mock_native: bool = True
) -> ModuleType:
    # The Agere CI lanes run with it set; each test opts in explicitly instead.
    monkeypatch.delenv("AGERE_EXTERNAL_HARNESS", raising=False)
    maturin = ModuleType("maturin")

    monkeypatch.setattr(
        maturin, "get_maturin_pep517_args", get_maturin_pep517_args, raising=False
    )
    monkeypatch.setattr(
        maturin,
        "_additional_pep517_args",
        real_maturin._additional_pep517_args,
        raising=False,
    )
    monkeypatch.setattr(maturin, "_get_env", lambda: None, raising=False)
    monkeypatch.setitem(sys.modules, "maturin", maturin)
    spec = importlib.util.spec_from_file_location(
        "agere_combined_maturin_backend", BACKEND_PATH
    )
    assert spec is not None and spec.loader is not None
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    if mock_native:
        monkeypatch.setattr(
            backend,
            "_native_target",
            lambda: (
                "x86_64-unknown-linux-gnu" if backend.sys.platform == "linux" else None
            ),
        )
    return backend


def _write_wheel(path: Path, entries: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for entry in entries:
            archive.writestr(entry, "stub")


def test_linux_wheel_build_environment_provides_zig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(
        backend.maturin,
        "get_requires_for_build_wheel",
        lambda _settings: ["maturin-runtime"],
        raising=False,
    )

    assert backend.get_requires_for_build_wheel() == [
        "maturin-runtime",
        "ziglang==0.16.0",
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        "--compatibility linux",
        "--compatibility=linux",
        "--manylinux linux",
        "--manylinux=linux",
    ],
)
def test_native_linux_intermediate_wheel_uses_the_image_toolchain(
    monkeypatch: pytest.MonkeyPatch, arguments: str
) -> None:
    """*Prepare*: A Linux image requests a wheel for local PyInstaller consumption.
    *Do*: Resolve the native build arguments.
    *Assert*: The image compiler is used and the explicit wheel tag is retained.
    """
    # Prepare
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setenv("MATURIN_PEP517_ARGS", arguments)

    # Do
    with backend._maturin_environment(portable_linux_wheel=True):
        resolved = os.environ["MATURIN_PEP517_ARGS"]

        # Assert
        assert "--zig" not in resolved
        assert arguments.replace("=", " ") in resolved
        assert "--locked" in resolved
    assert os.environ["MATURIN_PEP517_ARGS"] == arguments


def test_stage_harness_prefers_public_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    public = tmp_path / "public-harness"
    dashboard = tmp_path / "dashboard-harness"
    staged_core = tmp_path / "staged-core"
    bundled_runtime = tmp_path / "agere_local_harness"
    runtime = public / backend._RUNTIME_PACKAGE
    (public / "core/src").mkdir(parents=True)
    runtime.mkdir(parents=True)
    (public / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (public / "core/src/lib.rs").write_text("// public\n")
    (public / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    (public / "core/target/ignored").mkdir(parents=True)
    (runtime / "__init__.py").write_text("SOURCE = 'public'\n")
    (dashboard / "core").mkdir(parents=True)
    (dashboard / "core/Cargo.toml").write_text("[package]\nname='dashboard'\n")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", public)
    monkeypatch.setattr(backend, "_STAGED_CORE", staged_core)
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)

    backend._stage_harness()

    assert (staged_core / "src/lib.rs").read_text() == "// public\n"
    assert "1.97.1" in (staged_core / "rust-toolchain.toml").read_text()
    assert not (staged_core / "target").exists()
    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'public'\n"


def test_stage_harness_accepts_public_root_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    public = tmp_path / "harness"
    staged_core = tmp_path / "staged-core"
    bundled_runtime = tmp_path / "agere_local_harness"
    (public / "core/src").mkdir(parents=True)
    (public / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (public / "core/src/lib.rs").write_text("// public\n")
    (public / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    bundled_runtime.mkdir()
    (bundled_runtime / "__init__.py").write_text("SOURCE = 'public-root'\n")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", public)
    monkeypatch.setattr(backend, "_STAGED_CORE", staged_core)
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)

    backend._stage_harness()

    assert (staged_core / "src/lib.rs").read_text() == "// public\n"
    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'public-root'\n"


def test_the_staged_runtime_matches_its_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """*Prepare*: The Harness Python source the build stages, and the copy at
    the project root the tests import.
    *Do*: Compare the two trees, ignoring what the staging leaves out.
    *Assert*: Same files, same bytes. A Harness Python edit reaches the tests
    only through the restaged copy, which ``uv sync`` makes.
    """
    backend = _load_backend(monkeypatch)
    source = backend._PUBLIC_HARNESS_ROOT / backend._RUNTIME_PACKAGE
    staged = backend._BUNDLED_RUNTIME
    if not source.is_dir() or not staged.is_dir():
        pytest.skip("the Harness runtime is not staged in this checkout")

    def files(root: Path) -> dict[str, bytes]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file()
            and "__pycache__" not in path.parts
            and path.suffix != ".pyc"
            and not path.name.startswith("_native.")
        }

    staged_files, source_files = files(staged), files(source)
    assert staged_files.keys() == source_files.keys()
    assert [
        name for name, body in source_files.items() if staged_files[name] != body
    ] == []


@pytest.mark.parametrize("from_sdist", [False, True])
def test_build_wheel_stages_native_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, from_sdist: bool
) -> None:
    backend = _load_backend(monkeypatch)
    calls: list[str] = []
    if from_sdist:
        (tmp_path / "PKG-INFO").write_text("")
    monkeypatch.setattr(backend, "_PROJECT_ROOT", tmp_path)

    @contextmanager
    def wheel_harness():
        calls.append("harness")
        yield

    monkeypatch.setattr(backend, "_HARNESS_TARGET", tmp_path / "harness-target")
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend, "_require_cargo", nullcontext)

    def build_wheel(*args: object) -> str:
        calls.append("wheel")
        assert "--locked" in os.environ["MATURIN_PEP517_ARGS"]
        portable = not from_sdist
        assert ("manylinux_2_28" in os.environ["MATURIN_PEP517_ARGS"]) == portable
        assert ("--zig" in os.environ["MATURIN_PEP517_ARGS"]) == portable
        assert os.environ["CARGO_TARGET_DIR"].endswith("harness-target")
        entries = [
            *backend._RUNTIME_WHEEL_MARKERS,
            "agere_local_harness/_native.abi3.so",
        ]
        _write_wheel(tmp_path / "dist" / "agere.whl", entries)
        return "agere.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    assert backend.build_wheel(str(tmp_path / "dist")) == "agere.whl"
    assert calls == ["harness", "wheel"]


@pytest.mark.parametrize(
    "missing_entry",
    ["agere_local_harness/protocol.py", "agere_local_harness/agere/__init__.py"],
)
def test_build_wheel_rejects_wheel_missing_harness_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing_entry: str
) -> None:
    backend = _load_backend(monkeypatch)

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)

    def build_wheel(wheel_directory: str, *_args: object) -> str:
        entries = [
            *backend._RUNTIME_WHEEL_MARKERS,
            "agere_local_harness/_native.abi3.so",
        ]
        entries.remove(missing_entry)
        _write_wheel(Path(wheel_directory) / "wheel.whl", entries)
        return "wheel.whl"

    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    with pytest.raises(backend.NativeBuildError, match="missing bundled components"):
        backend.build_wheel(str(tmp_path))


def test_build_wheel_rejects_missing_wheel_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)

    @contextmanager
    def wheel_harness():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(
        backend.maturin, "build_wheel", lambda *_args: "wheel.whl", raising=False
    )

    with pytest.raises(backend.NativeBuildError, match="did not produce"):
        backend.build_wheel(str(tmp_path))


def test_stage_harness_rejects_bundled_runtime_without_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    public = tmp_path / "harness"
    (public / "core").mkdir(parents=True)
    (public / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (public / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    bundled_runtime = tmp_path / "agere_local_harness"
    bundled_runtime.mkdir()
    (bundled_runtime / "_native.abi3.so").write_bytes(b"stray-native")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", public)
    monkeypatch.setattr(backend, "_STAGED_CORE", tmp_path / "staged-core")
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")

    with pytest.raises(backend.NativeBuildError, match="no complete bundled copy"):
        backend._stage_harness()


_LOCK_PROBE = """
import os
import sys

with open(sys.argv[1], "a+b") as handle:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(1)
"""


def test_build_lock_excludes_other_processes_while_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    build_root = tmp_path / "build"
    monkeypatch.setattr(backend, "_BUILD_ROOT", build_root)
    lock_path = build_root / backend._BUILD_LOCK_NAME
    probe = [sys.executable, "-c", _LOCK_PROBE, str(lock_path)]

    with backend._exclusive_build_lock():
        # The probe locks byte 0 without writing: on Windows the build lock
        # covers that byte of an empty file, past its end.
        assert lock_path.stat().st_size == 0
        assert subprocess.run(probe).returncode == 1

    assert subprocess.run(probe).returncode == 0
    assert lock_path.read_bytes() == b""


def test_windows_build_lock_uses_byte_range_locking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.os, "name", "nt")
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self) -> None:
            self.calls: list[tuple[int, int, int]] = []

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            self.calls.append((fd, mode, nbytes))

    fake_msvcrt = FakeMsvcrt()
    monkeypatch.setattr(backend, "msvcrt", fake_msvcrt, raising=False)

    with backend._exclusive_build_lock():
        pass

    assert [call[1:] for call in fake_msvcrt.calls] == [
        (FakeMsvcrt.LK_NBLCK, 1),
        (FakeMsvcrt.LK_UNLCK, 1),
    ]
    assert (tmp_path / "build" / backend._BUILD_LOCK_NAME).read_bytes() == b""


def test_windows_build_lock_retries_only_on_contention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.os, "name", "nt")
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")
    monkeypatch.setattr(backend.time, "sleep", lambda _seconds: None)

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        def __init__(self, failures: list[OSError]) -> None:
            self.failures = failures
            self.attempts = 0

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            if mode == self.LK_NBLCK:
                self.attempts += 1
                if self.failures:
                    raise self.failures.pop(0)

    contended = FakeMsvcrt([PermissionError(13, "locked"), PermissionError(13, "")])
    monkeypatch.setattr(backend, "msvcrt", contended, raising=False)
    with backend._exclusive_build_lock():
        pass
    assert contended.attempts == 3

    broken = FakeMsvcrt([OSError(9, "bad file descriptor")])
    monkeypatch.setattr(backend, "msvcrt", broken, raising=False)
    with pytest.raises(OSError, match="bad file descriptor"):
        with backend._exclusive_build_lock():
            pass
    assert broken.attempts == 1


def test_wheel_staging_restores_editable_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    source = tmp_path / "source-harness"
    source_runtime = source / backend._RUNTIME_PACKAGE
    staged_core = tmp_path / "staged-core"
    bundled_runtime = tmp_path / "agere_local_harness"
    build_root = tmp_path / "build"
    (source / "core/src").mkdir(parents=True)
    (source / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (source / "core/src/lib.rs").write_text("// core\n")
    (source / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    source_runtime.mkdir(parents=True)
    (source_runtime / "__init__.py").write_text("SOURCE = 'fresh'\n")
    bundled_runtime.mkdir()
    (bundled_runtime / "__init__.py").write_text("SOURCE = 'editable'\n")
    (bundled_runtime / "_native.abi3.so").write_bytes(b"editable-native")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", source)
    monkeypatch.setattr(backend, "_STAGED_CORE", staged_core)
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)
    monkeypatch.setattr(backend, "_BUILD_ROOT", build_root)

    with backend._wheel_harness():
        assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'fresh'\n"
        assert not (bundled_runtime / "_native.abi3.so").exists()

    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'editable'\n"
    assert (bundled_runtime / "_native.abi3.so").read_bytes() == b"editable-native"


@pytest.mark.parametrize("editable", [False, True])
def test_runtime_copy_failure_preserves_existing_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, editable: bool
) -> None:
    backend = _load_backend(monkeypatch)
    source = tmp_path / "source-harness"
    source_runtime = source / backend._RUNTIME_PACKAGE
    bundled_runtime = tmp_path / "agere_local_harness"
    (source / "core/src").mkdir(parents=True)
    (source / "core/Cargo.toml").write_text("[package]\nname='core'\n")
    (source / "core/src/lib.rs").write_text("// core\n")
    (source / "rust-toolchain.toml").write_text("[toolchain]\nchannel='1.97.1'\n")
    source_runtime.mkdir(parents=True)
    (source_runtime / "__init__.py").write_text("SOURCE = 'fresh'\n")
    bundled_runtime.mkdir()
    (bundled_runtime / "__init__.py").write_text("SOURCE = 'editable'\n")
    (bundled_runtime / "_native.abi3.so").write_bytes(b"editable-native")

    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", source)
    monkeypatch.setattr(backend, "_STAGED_CORE", tmp_path / "staged-core")
    monkeypatch.setattr(backend, "_BUNDLED_RUNTIME", bundled_runtime)
    monkeypatch.setattr(backend, "_BUILD_ROOT", tmp_path / "build")

    def fail_copy(_source_runtime: Path, _destination: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(backend, "_copy_runtime", fail_copy)

    with pytest.raises(OSError, match="disk full"):
        if editable:
            backend._stage_harness()
        else:
            with backend._wheel_harness():
                raise AssertionError("context body must not run")

    assert (bundled_runtime / "__init__.py").read_text() == "SOURCE = 'editable'\n"
    assert (bundled_runtime / "_native.abi3.so").read_bytes() == b"editable-native"


def test_require_cargo_fails_clearly_when_rust_install_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")

    with pytest.raises(backend.NativeBuildError, match="rustup"):
        with backend._require_cargo():
            pytest.fail("disabled Rust installation must not enter build")


def test_require_cargo_lets_maturin_install_rust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)

    bootstrap = {**os.environ, "PATH": "/mock/rust/bin"}
    monkeypatch.setattr(backend.maturin, "_get_env", lambda: bootstrap)
    before = os.environ.copy()
    with backend._require_cargo():
        assert os.environ["PATH"] == "/mock/rust/bin"
    assert dict(os.environ) == before


@pytest.mark.parametrize("hook", ["wheel", "editable"])
@pytest.mark.parametrize(
    "machine", ["ppc64le", "s390x", "riscv64", "i686", "armv7l", "x86_64"]
)
@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize(
    ("arguments", "zig"),
    [
        ([], True),
        (["--target", "x86_64-unknown-linux-musl"], False),
        (["--zig"], True),
        (["--compatibility", "linux"], False),
    ],
)
def test_missing_rust_requirements_use_maturin_before_target_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hook: str,
    machine: str,
    disabled: bool,
    arguments: list[str],
    zig: bool,
) -> None:
    # Maturin 1.14.1 __init__.py:169-183 returns puccinialin; _get_env:81-91
    # installs it later. Dependency discovery must never bootstrap/query rustc.
    backend = _load_backend(monkeypatch, mock_native=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: machine)
    monkeypatch.setattr(backend.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        backend, "_native_target", lambda: pytest.fail("requirements queried rustc")
    )
    monkeypatch.setattr(
        backend.maturin, "_get_env", lambda: pytest.fail("requirements installed Rust")
    )
    monkeypatch.setattr(
        backend.maturin,
        f"get_requires_for_build_{hook}",
        getattr(real_maturin, f"get_requires_for_build_{hook}"),
        raising=False,
    )
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--jobs 2")
    if disabled:
        monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    else:
        monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)
    settings = {"maturin.build-args": arguments}
    before = os.environ.copy()
    expected = [] if disabled else ["puccinialin"]
    if zig and (hook == "wheel" or "--zig" in arguments):
        expected.append("ziglang==0.16.0")
    assert getattr(backend, f"get_requires_for_build_{hook}")(settings) == expected
    assert dict(os.environ) == before
    assert settings["maturin.build-args"] == arguments


def test_build_editable_requires_cargo_before_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    staged: list[str] = []
    monkeypatch.setattr(backend, "_stage_harness", lambda: staged.append("staged"))

    with pytest.raises(backend.NativeBuildError, match="rustup"):
        backend.build_editable("dist")

    assert staged == []


def test_build_sdist_appends_harness_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    harness = tmp_path / "harness"
    runtime = harness / backend._RUNTIME_PACKAGE
    (harness / "core/src").mkdir(parents=True)
    runtime.mkdir(parents=True)
    for path in ["core/Cargo.toml", "core/Cargo.lock", "core/src/lib.rs"]:
        (harness / path).write_text("")
    (harness / "rust-toolchain.toml").write_text("")
    (runtime / "__init__.py").write_text("")
    (runtime / "_native.abi3.so").write_bytes(b"native")
    (runtime / "README.md").write_text("internal")

    def build_sdist(scratch: str, _settings: object) -> str:
        with tarfile.open(Path(scratch) / "agere-1.0.tar.gz", "w:gz"):
            pass
        return "agere-1.0.tar.gz"

    uv_build = ModuleType("uv_build")
    monkeypatch.setitem(sys.modules, "uv_build", uv_build)
    monkeypatch.setattr(uv_build, "build_sdist", build_sdist, raising=False)
    monkeypatch.setattr(backend, "_PUBLIC_HARNESS_ROOT", harness)

    assert backend.build_sdist(str(tmp_path)) == "agere-1.0.tar.gz"
    with tarfile.open(tmp_path / "agere-1.0.tar.gz") as sdist:
        names = sdist.getnames()
    runtime_name = f"agere-1.0/harness/{backend._RUNTIME_PACKAGE.as_posix()}"
    assert "agere-1.0/harness/core/src/lib.rs" in names
    assert "agere-1.0/harness/rust-toolchain.toml" in names
    assert f"{runtime_name}/__init__.py" in names
    assert f"{runtime_name}/_native.abi3.so" not in names
    assert f"{runtime_name}/README.md" not in names


def _refuse_harness_staging() -> None:
    raise AssertionError("an external-Harness build must not stage the Harness")


def test_external_harness_editable_install_is_pure_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("AGERE_EXTERNAL_HARNESS", "1")
    uv_build = ModuleType("uv_build")
    monkeypatch.setitem(sys.modules, "uv_build", uv_build)
    calls: list[str] = []

    def prepare_metadata_for_build_editable(*args: object) -> str:
        calls.append("metadata")
        return "agere.dist-info"

    def build_editable(*args: object) -> str:
        calls.append("editable")
        return "agere-editable.whl"

    monkeypatch.setattr(
        uv_build,
        "prepare_metadata_for_build_editable",
        prepare_metadata_for_build_editable,
        raising=False,
    )
    monkeypatch.setattr(uv_build, "build_editable", build_editable, raising=False)
    monkeypatch.setattr(backend, "_stage_harness", _refuse_harness_staging)

    assert backend.get_requires_for_build_editable() == [backend._UV_BUILD_REQUIREMENT]
    assert backend.prepare_metadata_for_build_editable("meta") == "agere.dist-info"
    assert backend.build_editable("dist") == "agere-editable.whl"
    assert calls == ["metadata", "editable"]


@pytest.mark.parametrize("value", ["", "0", "true"])
def test_external_harness_needs_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("AGERE_EXTERNAL_HARNESS", value)
    monkeypatch.setattr(
        backend.maturin,
        "get_requires_for_build_editable",
        lambda _settings: ["maturin-runtime"],
        raising=False,
    )

    assert backend.get_requires_for_build_editable() == ["maturin-runtime"]


def test_wheel_build_ignores_external_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("AGERE_EXTERNAL_HARNESS", "1")
    calls: list[str] = []

    @contextmanager
    def wheel_harness():
        calls.append("harness")
        yield

    def build_wheel(wheel_directory: str, *_args: object) -> str:
        calls.append("wheel")
        _write_wheel(
            Path(wheel_directory) / "agere.whl", [*backend._RUNTIME_WHEEL_MARKERS]
        )
        return "agere.whl"

    monkeypatch.setattr(backend, "_HARNESS_TARGET", tmp_path / "harness-target")
    monkeypatch.setattr(backend, "_wheel_harness", wheel_harness)
    monkeypatch.setattr(backend.maturin, "build_wheel", build_wheel, raising=False)

    assert backend.build_wheel(str(tmp_path / "dist")) == "agere.whl"
    assert calls == ["harness", "wheel"]


def _write_file_wheel(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as wheel:
        for name, data in files.items():
            wheel.writestr(name, data)
    return path


def test_prebuilt_natives_assemble_the_combined_layout_without_compiling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = _load_backend(monkeypatch)
    harness = _write_file_wheel(
        tmp_path / "agere_local_harness-0.5.1-cp312-abi3-manylinux_2_28_x86_64.whl",
        {
            "agere_local_harness/__init__.py": b"",
            "agere_local_harness/_native.abi3.so": b"native",
            "agere_local_harness-0.5.1.dist-info/WHEEL": b"Tag: x",
        },
    )
    uv_build = ModuleType("uv_build")
    monkeypatch.setitem(sys.modules, "uv_build", uv_build)

    def build_wheel(directory: str, *args: object) -> str:
        name = "agere-1.0.0-py3-none-any.whl"
        _write_file_wheel(
            Path(directory) / name,
            {
                "agere/__init__.py": b"",
                "agere-1.0.0.dist-info/METADATA": b"Name: agere",
                "agere-1.0.0.dist-info/WHEEL": b"Root-Is-Purelib: true",
                "agere-1.0.0.dist-info/RECORD": b"",
            },
        )
        return name

    monkeypatch.setattr(uv_build, "build_wheel", build_wheel, raising=False)
    monkeypatch.setattr(backend, "_require_cargo", _refuse_harness_staging)
    monkeypatch.setenv("AGERE_PREBUILT_HARNESS_WHEEL", str(harness))

    assert backend.get_requires_for_build_wheel() == [backend._UV_BUILD_REQUIREMENT]
    name = backend.build_wheel(str(tmp_path))

    assert name == "agere-1.0.0-cp312-abi3-manylinux_2_28_x86_64.whl"
    with zipfile.ZipFile(tmp_path / name) as wheel:
        assert sorted(wheel.namelist()) == [
            "agere-1.0.0.dist-info/METADATA",
            "agere-1.0.0.dist-info/RECORD",
            "agere-1.0.0.dist-info/WHEEL",
            "agere/__init__.py",
            "agere_local_harness/__init__.py",
            "agere_local_harness/_native.abi3.so",
        ]
        assert wheel.read("agere-1.0.0.dist-info/WHEEL").decode().splitlines()[2:] == [
            "Root-Is-Purelib: false",
            "Tag: cp312-abi3-manylinux_2_28_x86_64",
        ]
        record = wheel.read("agere-1.0.0.dist-info/RECORD").decode()
        assert "agere_local_harness/_native.abi3.so,sha256=" in record


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (None, ["--target", "x86_64-unknown-linux-musl", "--jobs", "2"]),
        (
            {"build-args": "--target=x86_64-unknown-linux-musl --jobs 3"},
            ["--target=x86_64-unknown-linux-musl", "--jobs", "3"],
        ),
        (
            {
                "maturin.build-args": [
                    "--target",
                    "x86_64-unknown-linux-musl",
                    "--jobs",
                    "4",
                ]
            },
            ["--target", "x86_64-unknown-linux-musl", "--jobs", "4"],
        ),
        (
            {
                "maturin.build-args": '--target x86_64-unknown-linux-musl --config "env.VALUE=hello world"',
                "build-args": "--target x86_64-unknown-linux-gnu",
            },
            [
                "--target",
                "x86_64-unknown-linux-musl",
                "--config",
                "env.VALUE=hello world",
            ],
        ),
        (
            {"build-args": ["--target", "x86_64-unknown-linux-musl"]},
            ["--target", "x86_64-unknown-linux-musl"],
        ),
    ],
)
def test_maturin_args_are_normalized_once_with_actual_helper(
    monkeypatch: pytest.MonkeyPatch, settings, expected: list[str]
) -> None:
    # Producer: Maturin 1.14.1 maturin/__init__.py:35-49. Lists are argv, not
    # repeated strings to split; config replaces env instead of appending.
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setenv(
        "MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl --jobs 2"
    )
    monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-unknown-linux-gnu")
    original = dict(settings or {})
    calls = []

    def resolve(settings):
        calls.append(settings)
        return get_maturin_pep517_args(settings)

    monkeypatch.setattr(backend.maturin, "get_maturin_pep517_args", resolve)
    with backend._maturin_environment(
        settings, portable_linux_wheel=True
    ) as normalized:
        args = get_maturin_pep517_args(normalized)
        assert args == [*expected, "--locked", "--compatibility", "musllinux_1_2"]
        assert not any("zig" in arg or "manylinux" in arg for arg in args)
        assert backend._cargo_target_triple(args) == "x86_64-unknown-linux-musl"
        assert "maturin.build-args" not in normalized
        assert "build-args" not in normalized
    assert calls == [settings]
    assert dict(settings or {}) == original
    assert os.environ["CARGO_BUILD_TARGET"] == "x86_64-unknown-linux-gnu"
    assert os.environ["MATURIN_PEP517_ARGS"].endswith("--jobs 2")


@pytest.mark.parametrize("args", ["", []])
def test_empty_config_replaces_environment_args(
    monkeypatch: pytest.MonkeyPatch, args
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setenv(
        "MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl --zig"
    )
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    with backend._maturin_environment({"maturin.build-args": args}) as normalized:
        assert get_maturin_pep517_args(normalized) == [
            "--target",
            "x86_64-unknown-linux-gnu",
            "--locked",
        ]


def _elf_with_loader(loader: str, *, bits: int = 64, endian: str = "<") -> bytes:
    # ELF PT_INTERP, as found in an Alpine CPython executable. Include a glibc
    # symbol string to ensure symbol heuristics cannot override the loader.
    header = bytearray(64 if bits == 64 else 52)
    header[:6] = b"\x7fELF" + bytes([2 if bits == 64 else 1, 1 if endian == "<" else 2])
    path = loader.encode() + b"\0"
    size = 56 if bits == 64 else 32
    offset = len(header) + size
    if bits == 64:
        struct.pack_into(endian + "Q", header, 32, len(header))
        struct.pack_into(endian + "HH", header, 54, size, 1)
        program = struct.pack(
            endian + "IIQQQQQQ", 3, 4, offset, 0, 0, len(path), len(path), 1
        )
    else:
        struct.pack_into(endian + "I", header, 28, len(header))
        struct.pack_into(endian + "HH", header, 42, size, 1)
        program = struct.pack(
            endian + "IIIIIIII", 3, offset, 0, 0, len(path), len(path), 4, 1
        )
    return bytes(header) + program + path + b"GLIBC_2.2.5\0"


@pytest.mark.parametrize(
    ("loader", "musl"),
    [("/lib/ld-musl-x86_64.so.1", True), ("/lib64/ld-linux-x86-64.so.2", False)],
)
@pytest.mark.parametrize(("bits", "endian"), [(64, "<"), (32, ">")])
def test_interpreter_libc_fallback_reads_the_real_elf_loader(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    loader: str,
    musl: bool,
    bits: int,
    endian: str,
) -> None:
    backend = _load_backend(monkeypatch, mock_native=False)
    interpreter = tmp_path / "python"
    interpreter.write_bytes(_elf_with_loader(loader, bits=bits, endian=endian))
    monkeypatch.setattr(backend.sys, "executable", str(interpreter))
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(backend.platform, "libc_ver", lambda: ("glibc", "2.2.5"))
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)

    def missing_rust(*args, **kwargs):
        raise FileNotFoundError("rustc")

    monkeypatch.setattr(backend.subprocess, "run", missing_rust)
    assert backend._interpreter_uses_musl() == musl
    with backend._maturin_environment(portable_linux_wheel=True):
        args = shlex.split(os.environ["MATURIN_PEP517_ARGS"])
        assert (
            backend._cargo_target_triple(args)
            == f"x86_64-unknown-linux-{'musl' if musl else 'gnu'}"
        )
        assert args[-2:] == (
            ["--compatibility", "musllinux_1_2"]
            if musl
            else ["manylinux_2_28", "--zig"]
        )


@pytest.mark.parametrize(
    "host",
    ["x86_64-unknown-linux-musl", "x86_64-unknown-linux-gnu", "aarch64-apple-darwin"],
)
def test_native_target_uses_rustc_host_before_interpreter_guess(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    backend = _load_backend(monkeypatch, mock_native=False)

    def rustc(command, **kwargs):
        assert command == ["rustc", "-vV"]
        return subprocess.CompletedProcess(
            command, 0, stdout=f"rustc 1.97.1\nhost: {host}\nrelease: 1.97.1\n"
        )

    monkeypatch.setattr(backend.subprocess, "run", rustc)
    monkeypatch.setattr(
        backend,
        "_interpreter_uses_musl",
        lambda: pytest.fail("loader must not override rustc"),
    )
    assert backend._native_target() == host


@pytest.mark.parametrize("source", ["native", "env", "config"])
def test_musl_wheel_requires_no_zig_build_dependency(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    # This tests installed-compiler target resolution, not bootstrap discovery.
    # The Agere unit CI lane intentionally has no rustc on PATH.
    monkeypatch.setattr(backend.shutil, "which", lambda _: "/mock/rust/bin/rustc")
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    settings = None
    if source == "native":
        monkeypatch.setattr(
            backend, "_native_target", lambda: "x86_64-unknown-linux-musl"
        )
    elif source == "env":
        monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-unknown-linux-musl")
        monkeypatch.setattr(
            backend, "_native_target", lambda: pytest.fail("env overrides host")
        )
    else:
        settings = {"maturin.build-args": "--target x86_64-unknown-linux-musl"}
    monkeypatch.setattr(
        backend.maturin, "get_requires_for_build_wheel", lambda _: [], raising=False
    )
    assert backend.get_requires_for_build_wheel(settings) == []


@pytest.mark.parametrize("hook", ["wheel", "editable"])
def test_missing_rust_native_musl_requirements_use_interpreter_loader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hook: str
) -> None:
    # Maturin 1.14.1 declares puccinialin without Rust; native-musl detection
    # before bootstrap comes from the real ELF PT_INTERP contract, not rustc.
    backend = _load_backend(monkeypatch, mock_native=False)
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    interpreter = tmp_path / "python"
    interpreter.write_bytes(_elf_with_loader("/lib/ld-musl-x86_64.so.1"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.sys, "executable", str(interpreter))
    monkeypatch.setattr(backend.shutil, "which", lambda _: None)
    monkeypatch.setattr(
        backend, "_native_target", lambda: pytest.fail("missing Rust must use loader")
    )
    monkeypatch.setattr(
        backend.maturin,
        f"get_requires_for_build_{hook}",
        getattr(real_maturin, f"get_requires_for_build_{hook}"),
        raising=False,
    )
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    monkeypatch.delenv("MATURIN_NO_INSTALL_RUST", raising=False)
    assert getattr(backend, f"get_requires_for_build_{hook}")() == ["puccinialin"]


@pytest.mark.parametrize(
    "args",
    ["--target", "--target=", "--target custom.json", "--target one --target two"],
)
def test_unresolved_target_reports_actionable_error(
    monkeypatch: pytest.MonkeyPatch, args: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", args)
    with pytest.raises(backend.NativeBuildError, match="target"):
        with backend._maturin_environment():
            pytest.fail("invalid target must not start build")


@pytest.mark.parametrize(
    "hook",
    [
        "prepare_metadata_for_build_wheel",
        "prepare_metadata_for_build_editable",
        "build_editable",
    ],
)
def test_metadata_and_editable_hooks_keep_normalized_config_args(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hook: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--zig --compatibility manylinux_2_28")
    monkeypatch.setenv("CARGO_TARGET_DIR", "original-target")
    settings = {
        "maturin.build-args": ["--target", "x86_64-unknown-linux-musl", "--frozen"]
    }
    before = os.environ.copy()

    @contextmanager
    def staging():
        yield

    monkeypatch.setattr(backend, "_wheel_harness", staging)
    monkeypatch.setattr(backend, "_exclusive_build_lock", staging)
    monkeypatch.setattr(backend, "_stage_harness", lambda: None)

    def build(directory, normalized, *args):
        assert get_maturin_pep517_args(normalized) == [
            "--target",
            "x86_64-unknown-linux-musl",
            "--frozen",
        ]
        assert os.environ["CARGO_TARGET_DIR"] == str(backend._HARNESS_TARGET)
        return "result"

    monkeypatch.setattr(backend.maturin, hook, build, raising=False)
    assert getattr(backend, hook)(str(tmp_path), settings) == "result"
    assert dict(os.environ) == before


@pytest.mark.parametrize("bits", [32, 64])
def test_malformed_interpreter_is_not_treated_as_musl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bits: int
) -> None:
    backend = _load_backend(monkeypatch)
    interpreter = tmp_path / "python"
    interpreter.write_bytes(b"\x7fELF" + bytes([2 if bits == 64 else 1]))
    monkeypatch.setattr(backend.sys, "executable", str(interpreter))
    assert not backend._interpreter_uses_musl()


@pytest.mark.parametrize(
    "flags",
    ["--target=x86_64-unknown-linux-musl", "--target x86_64-unknown-linux-musl"],
)
def test_matching_cli_and_extension_targets_are_allowed(
    monkeypatch: pytest.MonkeyPatch, flags: str
) -> None:
    backend = _load_backend(monkeypatch)
    monkeypatch.setenv("CARGO_BUILD_FLAGS", flags)
    monkeypatch.setenv("MATURIN_PEP517_ARGS", "--target x86_64-unknown-linux-musl")
    with backend._maturin_environment():
        assert (
            backend._cargo_target_triple(shlex.split(os.environ["MATURIN_PEP517_ARGS"]))
            == "x86_64-unknown-linux-musl"
        )


@pytest.mark.parametrize("compatibility", ["musllinux_1_2", "linux"])
@pytest.mark.parametrize("flag", ["--compatibility", "--manylinux"])
@pytest.mark.parametrize("separator", [" ", "="])
def test_musl_explicit_compatibility_is_retained_without_adding_zig(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    compatibility: str,
    flag: str,
    separator: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.maturin]\n")
    monkeypatch.chdir(tmp_path)
    backend = _load_backend(monkeypatch)
    args = f"--target x86_64-unknown-linux-musl {flag}{separator}{compatibility}"
    monkeypatch.setenv("MATURIN_PEP517_ARGS", args)
    monkeypatch.setenv("MATURIN_NO_INSTALL_RUST", "1")
    with backend._maturin_environment(portable_linux_wheel=True) as settings:
        normalized = os.environ["MATURIN_PEP517_ARGS"]
        assert normalized == args.replace(f"{flag}=", f"{flag} ") + " --locked"
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=b"/mock/result.whl\n")

        with monkeypatch.context() as patch:
            patch.setattr(real_maturin.subprocess, "run", run)
            patch.setattr(real_maturin.shutil, "copy2", lambda *args: None)
            assert real_maturin.build_wheel("dist", settings) == "result.whl"
        [command] = commands
        assert "off" not in command
        assert "--zig" not in command
        assert command[command.index(flag) + 1] == compatibility


@pytest.mark.parametrize(
    ("arguments", "target", "valid"),
    [
        (["--compatibility", "musllinux_1_2", "manylinux_2_28"], "musl", False),
        (["--manylinux=musllinux_1_2", "manylinux_2_28"], "musl", False),
        (
            ["--compatibility", "musllinux_1_2", "--manylinux=manylinux_2_28"],
            "musl",
            False,
        ),
        (["--compatibility", "manylinux_2_28", "musllinux_1_2"], "gnu", False),
        (["--compatibility", "linux", "--out", "/tmp/manylinux-wheels"], "musl", True),
        (["--compatibility", "linux", "--out", "/tmp/musllinux-wheels"], "gnu", True),
        (
            ["--compatibility", "linux", "--config", "env.VALUE=musllinux_1_2"],
            "gnu",
            True,
        ),
    ],
)
def test_wheel_libc_validation_reads_only_compatibility_values(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], target: str, valid: bool
) -> None:
    # Maturin 1.14.1 src/build_options.rs:51-58 accepts multiple tag values.
    backend = _load_backend(monkeypatch)
    triple = f"x86_64-unknown-linux-{target}"
    if valid:
        assert backend._wheel_arguments(arguments, triple, True) == arguments + [
            "--locked"
        ]
    else:
        with pytest.raises(backend.NativeBuildError, match="compatibility contradicts"):
            backend._wheel_arguments(arguments, triple, True)


@pytest.mark.parametrize("source", ["env", "config"])
def test_windows_interpreter_conflicting_target_is_actionable(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    backend = _load_backend(monkeypatch)
    # Same private producer shape as Maturin 1.14.1 __init__.py:65-72.
    monkeypatch.setattr(
        backend.maturin,
        "_additional_pep517_args",
        lambda: ["--target", "i686-pc-windows-msvc"],
    )
    monkeypatch.delenv("MATURIN_PEP517_ARGS", raising=False)
    monkeypatch.delenv("CARGO_BUILD_TARGET", raising=False)
    settings = None
    if source == "env":
        monkeypatch.setenv("CARGO_BUILD_TARGET", "x86_64-pc-windows-msvc")
    else:
        settings = {"maturin.build-args": "--target x86_64-pc-windows-msvc"}
    before = os.environ.copy()
    with pytest.raises(backend.NativeBuildError, match="interpreter.*i686"):
        with backend._maturin_environment(settings):
            pytest.fail("conflicting target must fail before building")
    assert dict(os.environ) == before
