# 13 源码精读 · 明明改了 Runtime，为什么测试还是旧行为

[返回本章案例](../13-dev-test.md) · [全书目录](../README.md)

先打印导入位置，再找构建后端从哪里取源文件、怎样替换运行副本。跑一致性测试，然后才跑业务测试。若一致性失败，先解决装配问题。若一致性通过，回到具体分支核对测试到底触发了哪种错误。

1. [一份源码怎样进入可导入的包](#node-1)
2. [用目录和文件内容证明装配正确](#node-2)

<a id="node-1"></a>

## 1. 一份源码怎样进入可导入的包

沿构建入口画出三份目录。源目录提供可编辑内容，暂存目录服务构建，根目录的运行副本供导入。读到复制或替换时写下源与目标，尤其注意退出临时作用域后的恢复。

实现 · [`build_backend/maturin_backend.py`](../../../build_backend/maturin_backend.py#L85-L704) · 第 85–704 行

<details>
<summary>展开带中文注释的源码</summary>

````python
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


# 导读 · 区分构建依赖解析与真正构建。
# 导读 · 还没进入构建阶段就失败时，检查依赖和环境。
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


# 导读 · 对照普通 wheel 与可编辑安装的入口，标出两者共享的准备工作。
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


# 导读 · 组装 wheel 时把原生部分和 Python 文件分开核对，缺失任何一边都可能导致导入失败。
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


# 导读 · 先准备 Core，再选择 Runtime 来源。
# 导读 · 找不到来源时沿返回分支检查当前目录布局。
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


# 导读 · 先准备新副本再替换，注意失败路径对已有环境的保护。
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
# 导读 · 并发构建会触及同一份临时材料。
# 导读 · 观察锁在哪个作用域释放。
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
# 导读 · 打包期间临时替换的文件要在离开作用域后恢复。
# 导读 · 对照下一节的原生文件断言。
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
# 导读 · 交叉构建要分清当前解释器所在平台与目标平台。
# 导读 · 定位导入问题时记下构建产物面向哪个目标。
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
````

</details>

<a id="node-2"></a>

## 2. 用目录和文件内容证明装配正确

测试给文件放入不同的标记值。比较标记比检查路径存在更有辨识力，因为陈旧副本同样存在。再看故意让复制失败时，原生文件与旧内容是否仍然完好。

测试 · [`tests/test_maturin_backend.py`](../../../tests/test_maturin_backend.py#L22-L481) · 第 22–481 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 测试加载后端后通过替换路径构造隔离目录。
# 导读 · 请在测试夹具里做失败实验。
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


# 导读 · 两份来源并存时让内容不同，这样才能从结果反推选了哪一份。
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


# 导读 · 这是排查旧副本的首选测试。
# 导读 · 读内部文件枚举，确认比较覆盖哪些源码文件。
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
# 导读 · 打包成功还要检查产物里的文件。
# 导读 · 只检查构建函数正常返回会放过空包。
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


# 导读 · 两个进程争用同一把锁时，关注第二个何时获准进入。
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


# 导读 · 在打包作用域内外各验一次。
# 导读 · 新源码应出现在包里，旧的可编辑环境在结束后应恢复。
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
# 导读 · 人为让复制失败，验证原有副本仍可用。
# 导读 · 这解释了构建失败后旧行为为何还能运行。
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
````

</details>

## 回到案例

令临时复制在中途失败。旧副本可能被有意保留以避免损坏环境。能继续导入模块无法证明刚才的修改已经进入测试。

[回到第 13 章](../13-dev-test.md)
