# 01 源码精读 · 保存成功，重开项目却还是旧值

[返回本章案例](../01-environment.md) · [全书目录](../README.md)

画两支箭头。一支从所有输入层指向最终值，另一支从保存操作指向一个可写层。若两支箭头落在不同文件，保存成功与显示不变完全可以同时成立。

1. [从哪里读，默认往哪里写](#node-1)
2. [同一个终端里为什么可能读到不同变量](#node-2)
3. [用两个不同值验证层次](#node-3)
4. [让一个坏变量与一个好变量共存](#node-4)

<a id="node-1"></a>

## 1. 从哪里读，默认往哪里写

为什么不直接倒着找第一个文件保存？读取时允许项目配置覆盖用户偏好，保存时却要避免改动从父目录发现的共享文件。跟着 default_layer_resolver 逐条排除，能解释这两个选择为什么可以同时成立。

实现 · [`agere/core/config/default_orchestrator.py`](../../../agere/core/config/default_orchestrator.py#L25-L167) · 第 25–167 行

<details>
<summary>展开带中文注释的源码</summary>

````python
async def build_default_orchestrator(
    data: dict[str, Any] | None = None,
    *,
    harness_files: HarnessFilesManager | None = None,
) -> ConfigOrchestrator[AgereConfigSchema]:
    """Build the CLI ConfigOrchestrator with the standard layer stack.

    Priority order (lowest to highest): schema defaults, the model catalog,
    GrowthBook experiments, read-only user config fragments
    (``config.d/*.toml``), user TOML, project TOML, AGERE_* env vars, runtime
    overrides, agent profile overrides, enforced admin config. The agent-profile
    slot ships empty and is
    filled in place by AgentManager; the admin layer stays on top so an enforced
    org config shadows every layer below it. Both the user and project TOML
    layers are installed together when
    their sources are enabled, so a trusted project config inherits unspecified
    values from the user config and both TOML layers override GrowthBook
    assignments. The default persistence target is the user layer, otherwise a
    trusted project layer, otherwise an ephemeral fallback. When the harness
    files carry a ``user_config``, it stands in for the user TOML, and saves to
    it stay in memory.
    """
    manager = harness_files or get_harness_files_manager()
    user_layer = _user_layer(manager) if "user" in manager.sources else None
    # A supplied user config stands in for the whole on-disk user config, so
    # disk fragments ride along only with the file-backed user layer.
    fragments_layer = (
        UserConfigFragmentsLayer(
            path=manager.user_config_fragments_dir, schema=AgereConfigSchema
        )
        if isinstance(user_layer, UserConfigLayer)
        else None
    )
    project_layer = project_config_layer(manager)
    override_layer = OverridesLayer(data=data or {})

    # 导读 · 默认保存先找用户层。
    # 导读 · 只有缺少它时才考虑可信的项目层，最后还有临时覆盖层可接手。
    def default_layer_resolver() -> ConfigLayer[RawConfig]:
        # User config wins by default: a project config discovered by walking up
        # parents is rarely the scope the user meant in a monorepo.
        if user_layer is not None:
            return user_layer
        if project_layer is not None and project_layer.is_trusted:
            return project_layer
        return override_layer

    # 导读 · 展开星号表达式，把不存在的层划掉。
    # 导读 · 项目排在用户之后，读有效值时同名标量可以盖过用户值。
    layers = [
        DefaultConfigLayer(schema=AgereConfigSchema),
        # Read-only split-out user config; config.toml above it refines it.
        *([fragments_layer] if fragments_layer is not None else []),
        *([user_layer] if user_layer is not None else []),
        *([project_layer] if project_layer is not None else []),
        EnvironmentLayer(schema=AgereConfigSchema, environ=_session_variables()),
        override_layer,
        # Empty slot filled in place by AgentManager when a profile is selected
        AgentProfileLayer(),
    ]

    orchestrator = await ConfigOrchestrator.create(
        schema=AgereConfigSchema,
        layers=layers,
        default_layer_resolver=default_layer_resolver,
    )
    await asyncio.to_thread(
        configure_ssl_context,
        enable_system_trust_store=orchestrator.config.enable_system_trust_store,
        client_certificate=orchestrator.config.tls_client_certificate(),
    )
    return orchestrator


def _session_variables() -> Mapping[str, str] | None:
    environment = current_session_environment()
    return None if environment is None else environment.settings_variables()


def project_config_layer(manager: HarnessFilesManager) -> ProjectConfigLayer | None:
    """The project TOML layer a session opened with *manager* reads, if any."""
    if not manager.project_source_enabled:
        return None
    return ProjectConfigLayer(
        path=manager.cwd or fallback_cwd(), trust_store=manager.trust_store
    )


# 导读 · 追踪增加项目层时保留下来的其他层，特别留意原来的覆盖值。
async def with_project_layer(
    base: ConfigOrchestrator[AgereConfigSchema], harness_files: HarnessFilesManager
) -> ConfigOrchestrator[AgereConfigSchema]:
    """A copy of *base*, built without a project, with the project layer a
    session opened with *harness_files* reads, where that session has it.

    Saves building the shared layers (catalog, GrowthBook, user, admin) again
    for each project. The layer goes just above the user's TOML, below the
    environment, overrides and admin, as in ``build_default_orchestrator``.
    """
    orchestrator = base.copy()
    project_layer = project_config_layer(harness_files)
    if project_layer is None:
        return orchestrator
    names = [layer.name for layer in orchestrator.layers]
    if ProjectConfigLayer.NAME in names:
        raise ValueError("The base config already has a project layer")
    below = (EnvironmentLayer.NAME, OverridesLayer.NAME)
    index = next((i for i, name in enumerate(names) if name in below), len(names))
    orchestrator.insert_layer(project_layer, index)
    await orchestrator.arebuild()
    return orchestrator


def _user_layer(manager: HarnessFilesManager) -> ConfigLayer[RawConfig]:
    if manager.user_config is None:
        return UserConfigLayer(path=manager.user_config_file)
    return SuppliedUserConfigLayer(data=manager.user_config)


# 导读 · 这里换成面向用户配置的构造入口。
# 导读 · 排查项目差异前先核实调用方选了哪一个入口。
async def build_user_config_orchestrator() -> ConfigOrchestrator[AgereConfigSchema]:
    """Build a user-config orchestrator that still honors org-enforced config.

    Includes the admin layer so managed-config flags like ``enable_mcp`` are
    visible to sessionless CLI commands (``agere mcp add`` / ``agere mcp remove``).
    The layer starts empty; callers must load the org config into it
    (``apply_held_admin_config``) before relying on the enforced values.
    """
    manager = get_harness_files_manager()
    user_layer = UserConfigLayer(path=manager.user_config_file)
    # Defaults and fragments ride along so a sparse entry refining a built-in
    # or fragment model validates as in the full stack; writes keep targeting
    # config.toml.
    layers: list[ConfigLayer[RawConfig]] = [
        DefaultConfigLayer(schema=AgereConfigSchema),
        UserConfigFragmentsLayer(
            path=manager.user_config_fragments_dir, schema=AgereConfigSchema
        ),
        user_layer,
    ]
    # User-scope view: a project-defined ``local`` is invisible here, so a
    # sparse user entry may still get stamped. Harmless — a higher complete
    # entry wins the merge — and the full stack migrates with cross-file
    # visibility at startup.
    return await ConfigOrchestrator.create(
        schema=AgereConfigSchema,
        layers=layers,
        default_layer_resolver=lambda: user_layer,
    )
````

</details>

<a id="node-2"></a>

## 2. 同一个终端里为什么可能读到不同变量

把同组变量想成一张表单。嵌套字段中有一个值解析失败，可能整组都没有提交。此时旁边那个完全合法的值也会消失。先看告警涉及哪个顶层字段，再查低层配置提供了什么。

实现 · [`agere/core/config/layers/environment.py`](../../../agere/core/config/layers/environment.py#L37-L229) · 第 37–229 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class _VariablesSource(EnvSettingsSource):
    """pydantic-settings' environment source, over ``_parsed_variables``."""

    # 导读 · 变量来自传入的映射。
    # 导读 · 调试长驻进程时，先确认正在看的环境属于哪次会话。
    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {
            name if self.case_sensitive else name.lower(): value
            for name, value in (_parsed_variables.get() or {}).items()
            if not (self.env_ignore_empty and value == "")
        }


class _EnvBase(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGERE_",
        case_sensitive=False,
        env_nested_delimiter="__",
        env_ignore_empty=True,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, _VariablesSource(settings_cls))


# 导读 · 把双下划线看作进入下一层字段的路径。
# 导读 · 嵌套项解析失败时要检查整个顶层组。
class EnvironmentLayer(ConfigLayer[RawConfig]):
    """Reads AGERE_* env vars via pydantic-settings, which handles type coercion
    and validation against the schema.

    A top-level field whose variables do not parse is ignored with a warning, so an
    unrelated tool exporting a colliding ``AGERE_*`` name cannot block startup. A
    nested field such as ``AGERE_SESSION_LOGGING__ENABLED`` drops its whole
    ``AGERE_SESSION_LOGGING`` group.

    ``environ`` is a session's own environment, read instead of the process's.
    """

    NAME = "environment"

    def __init__(
        self,
        *,
        name: str = NAME,
        schema: type[BaseModel],
        environ: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(name=name)

        self._settings_class = _schema_settings_class(schema)
        # A copy: layers are deep-copied with their orchestrator.
        self._environ = None if environ is None else dict(environ)
        self._load_warnings: tuple[str, ...] = ()

    @property
    def load_warnings(self) -> tuple[str, ...]:
        return self._load_warnings

    async def _check_trust(self) -> bool:
        return True

    # 导读 · 快照与告警要配对读。
    # 导读 · 某个值缺席时，下一层的合法值可能恰好接管，造成配置生效的错觉。
    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        data = self._read_environment()
        fingerprint = create_dict_fingerprint(data)
        return LayerConfigSnapshot(data=data, fingerprint=fingerprint)

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError(
            "EnvironmentLayer patch persistence is not implemented yet"
        )

    # 导读 · 顺着异常处理看哪些输入会被剔除。
    # 导读 · 只记录变量名和告警，避免在排障记录里抄入密钥。
    def _read_environment(self) -> dict[str, Any]:
        variables = _agere_variables(
            os.environ if self._environ is None else self._environ
        )
        parse = (
            _parse_environment.__wrapped__
            if _resolves_paths(self._settings_class, variables)
            else _parse_environment
        )
        data, self._load_warnings = parse(self._settings_class, variables)
        return copy.deepcopy(data)


def _agere_variables(environ: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (name, value)
            for name, value in environ.items()
            if name.upper().startswith("AGERE_")
        )
    )


def _resolves_paths(
    settings_class: type[BaseSettings], variables: tuple[tuple[str, str], ...]
) -> bool:
    """Whether a variable sets a field whose validation can resolve a path."""
    fields = _path_fields(settings_class)
    return any(
        name[len("AGERE_") :].lower().split("__", 1)[0] in fields
        for name, _ in variables
    )


@functools.cache
def _path_fields(settings_class: type[BaseSettings]) -> frozenset[str]:
    # A Path or a nested model's validators may follow a symlink, which can be retargeted.
    return frozenset(
        name
        for name, info in settings_class.model_fields.items()
        if _may_resolve_paths(info.annotation)
    )


def _may_resolve_paths(annotation: object) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, PurePath | BaseModel):
        return True
    return any(_may_resolve_paths(arg) for arg in get_args(annotation))


# Every config build reads the environment: the same variables parse once.
@functools.lru_cache(maxsize=16)
def _parse_environment(
    settings_class: type[BaseSettings], variables: tuple[tuple[str, str], ...]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    token = _parsed_variables.set(dict(variables))
    try:
        return _parse_variables(settings_class)
    finally:
        _parsed_variables.reset(token)


def _parse_variables(
    settings_class: type[BaseSettings],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        return settings_class().model_dump(exclude_unset=True), ()
    except (SettingsError, ValidationError):
        pass
    data: dict[str, Any] = {}
    warnings: list[str] = []
    for field_name, info in settings_class.model_fields.items():
        try:
            data |= _settings_class({field_name: info})().model_dump(exclude_unset=True)
        except (SettingsError, ValidationError) as error:
            env_name = f"AGERE_{field_name.upper()}"
            warning = (
                f"Ignoring unparseable {env_name} or {env_name}__* environment"
                f" value{_reasons(error)}"
            )
            logger.warning("%s", warning)
            warnings.append(warning)
    return data, tuple(warnings)


def _reasons(error: SettingsError | ValidationError) -> str:
    if not isinstance(error, ValidationError):
        return ""
    reasons = "; ".join(
        f"{'.'.join(map(str, detail['loc']))}: {_input_free_message(detail)}"
        for detail in error.errors(include_input=False, include_url=False)
    )
    return f": {reasons}"


def _input_free_message(detail: ErrorDetails) -> str:
    # A variable can hold a secret: a message filled from context or written
    # by a validator can quote it, so only pydantic's fixed messages are shown.
    if "ctx" in detail or detail["type"] not in _BUILTIN_ERROR_TYPES:
        return detail["type"]
    return detail["msg"]


_BUILTIN_ERROR_TYPES = frozenset(get_args(ErrorType))


@functools.cache
def _schema_settings_class(schema: type[BaseModel]) -> type[BaseSettings]:
    return _settings_class(schema.model_fields)


def _settings_class(fields: dict[str, FieldInfo]) -> type[BaseSettings]:
    definitions: dict[str, Any] = {
        name: (info.annotation, info) for name, info in fields.items()
    }
    return create_model("_EnvSchema", __base__=_EnvBase, **definitions)
````

</details>

<a id="node-3"></a>

## 3. 用两个不同值验证层次

标量覆盖有前提。找一找 experimental_shared_app_server 的测试，项目层不能随意关掉用户启用的这个选项。先确认某个键允许从项目读取，再套用层次顺序。

测试 · [`tests/core/config/test_default_orchestrator_layers.py`](../../../tests/core/config/test_default_orchestrator_layers.py#L20-L437) · 第 20–437 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 两个辅助函数分别布置用户目录和项目目录。
# 导读 · 复现实验要保持键相同、值不同，才能识别来源。
def _write_user_config(config_dir: Path, extra: dict[str, object]) -> None:
    data = get_base_config()
    data.update(extra)
    with (config_dir / "config.toml").open("wb") as f:
        tomli_w.dump(data, f)


def _write_project_config(
    tmp_working_directory: Path, extra: dict[str, object]
) -> Path:
    project_agere_dir = tmp_working_directory / ".agere"
    project_agere_dir.mkdir(parents=True, exist_ok=True)
    project_config = project_agere_dir / "config.toml"
    with project_config.open("wb") as f:
        tomli_w.dump(extra, f)
    return project_config


def _project_agere_dir(tmp_working_directory: Path) -> Path:
    return tmp_working_directory / ".agere"


class TestBothTomlLayersInstalled:
    @pytest.mark.asyncio
    # 导读 · 先在脑中遮住断言，按装配顺序算一次。
    # 导读 · 这个结论针对标量，不能直接推广到列表合并。
    async def test_project_overrides_user_scalar(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        _write_project_config(tmp_working_directory, {"theme": "project-theme"})
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.theme == "project-theme"
        # Project still wins the merge, but writes default to the user config.
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    # 导读 · 接着看写入后检查的是哪份文件。
    # 导读 · 只断言内存中读回的值，会漏掉写错目录的问题。
    async def test_discovered_project_config_does_not_capture_writes(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        project_config = _write_project_config(
            tmp_working_directory, {"theme": "project-theme"}
        )
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        orch = await build_default_orchestrator()
        assert await orch.set_field("/auto_worktree", True) == []

        with project_config.open("rb") as f:
            assert "auto_worktree" not in tomllib.load(f)
        with (config_dir / "config.toml").open("rb") as f:
            assert tomllib.load(f)["auto_worktree"] is True

    @pytest.mark.asyncio
    # 导读 · 删除一个输入层形成对照，区分项目覆盖与用户文件本身没读到。
    async def test_user_only_field_survives_when_project_absent(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        assert not _project_agere_dir(tmp_working_directory).exists()

        orch = await build_default_orchestrator()

        assert orch.config.theme == "user-theme"
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_concat_merge_concatenates_disabled_tools(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"disabled_tools": ["user-tool"]})
        _write_project_config(
            tmp_working_directory, {"disabled_tools": ["project-tool"]}
        )
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.disabled_tools == ["user-tool", "project-tool"]

    @pytest.mark.asyncio
    async def test_untrusted_project_falls_back_to_user_only(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        _write_project_config(tmp_working_directory, {"theme": "project-theme"})
        # Deliberately do NOT trust the project .agere dir. The untrusted project
        # layer loads empty (so effective config equals the user config) and the
        # write target falls back to the user layer.
        orch = await build_default_orchestrator()

        assert orch.config.theme == "user-theme"
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_project_only_no_file_creates_project_config_on_write(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        reset_harness_files_manager()
        init_harness_files_manager("project")
        try:
            project_config = _project_agere_dir(tmp_working_directory) / "config.toml"
            assert not project_config.exists()

            orch = await build_default_orchestrator()

            assert orch.writable_layer_name == "project-toml"
            failures = await orch.set_field("/theme", "persisted-theme")
            assert failures == []
            assert project_config.is_file()
            with project_config.open("rb") as f:
                assert tomllib.load(f)["theme"] == "persisted-theme"
        finally:
            reset_harness_files_manager()
            init_harness_files_manager("user", "project")

    @pytest.mark.asyncio
    async def test_no_persistent_sources_writes_to_runtime_overrides(
        self, config_dir: Path
    ) -> None:
        reset_harness_files_manager()
        init_harness_files_manager()
        try:
            orch = await build_default_orchestrator()

            assert orch.writable_layer_name == "overrides"
            failures = await orch.set_field("/theme", "runtime-theme")

            assert failures == []
            assert orch.config.theme == "runtime-theme"
            with (config_dir / "config.toml").open("rb") as f:
                assert tomllib.load(f).get("theme") != "runtime-theme"
        finally:
            reset_harness_files_manager()
            init_harness_files_manager("user", "project")

    @pytest.mark.asyncio
    async def test_launched_from_home_does_not_double_user_config(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_user_config(config_dir, {"disabled_tools": ["user-tool"]})
        # cwd == user home, so cwd/.agere is the user config dir itself.
        monkeypatch.chdir(config_dir.parent)

        orch = await build_default_orchestrator()

        assert orch.config.disabled_tools == ["user-tool"]
        layer_names = {layer.name for layer in orch.layers}
        assert "project-toml" not in layer_names
        assert orch.writable_layer_name == "user-toml"

    @pytest.mark.asyncio
    async def test_both_layers_present_in_stack(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"theme": "user-theme"})
        _write_project_config(tmp_working_directory, {"theme": "project-theme"})
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        layer_names = {layer.name for layer in orch.layers}
        assert {"user-toml", "project-toml"}.issubset(layer_names)
        # Order: user before project.
        ordered = [layer.name for layer in orch.layers]
        assert ordered.index("user-toml") < ordered.index("project-toml")


class TestSuppliedUserConfig:
    @pytest.mark.asyncio
    async def test_supplied_config_stands_in_for_the_file_and_saves_in_memory(
        self, config_dir: Path
    ) -> None:
        """*Prepare*: A user config file, and harness files that supply another
        user config.
        *Do*: Build the config from the supplied one and save a field.
        *Assert*: The supplied config is read, the save lands in memory, and the
        file is untouched.
        """
        # Prepare
        _write_user_config(config_dir, {"theme": "file-theme"})
        before = (config_dir / "config.toml").read_bytes()
        supplied = {**get_base_config(), "theme": "supplied-theme"}
        harness_files = HarnessFilesManager(sources=("user",), user_config=supplied)

        # Do
        orch = await build_default_orchestrator(harness_files=harness_files)
        await orch.set_field("/auto_worktree", True)

        # Assert
        assert orch.config.theme == "supplied-theme"
        assert orch.writable_layer_name == "user-supplied"
        assert orch.config.auto_worktree is True
        assert (config_dir / "config.toml").read_bytes() == before
        assert "auto_worktree" not in supplied

    def test_a_session_keeps_the_supplied_config(self, tmp_path: Path) -> None:
        """*Prepare*: Harness files that supply a user config.
        *Do*: Derive the files of a session.
        *Assert*: It keeps the supplied config.
        """
        # Prepare
        supplied = {"theme": "supplied-theme"}
        harness_files = HarnessFilesManager(sources=("user",), user_config=supplied)

        # Do
        session = harness_files.for_session(tmp_path)

        # Assert
        assert session.user_config is supplied


class TestSeededShellTimeout:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bash", "kept"),
        [
            ({"default_timeout": 300, "max_timeout_seconds": 600}, (300, 600)),
            ({"default_timeout": 60, "max_timeout_seconds": 300}, (60, 300)),
        ],
    )
    async def test_shell_timeouts_set_together_are_kept(
        self, config_dir: Path, bash: dict[str, int], kept: tuple[int, int]
    ) -> None:
        """*Prepare*: A user config.toml whose bash default and maximum are both set.
        *Do*: Build the config from it.
        *Assert*: Both are kept as set.
        """
        # Prepare
        _write_user_config(config_dir, {"tools": {"bash": bash}})

        # Do
        orch = await build_default_orchestrator()

        # Assert
        tool = orch.config.tools["bash"]
        assert (tool["default_timeout"], tool["max_timeout_seconds"]) == kept

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user_bash", "project_bash"),
        [
            ({"max_timeout_seconds": 600}, {"default_timeout": 300}),
            ({"default_timeout": 300}, {"max_timeout_seconds": 600}),
        ],
        ids=["project-default", "user-default"],
    )
    async def test_a_300_default_paired_with_another_files_maximum_is_kept(
        self,
        config_dir: Path,
        tmp_working_directory: Path,
        user_bash: dict[str, int],
        project_bash: dict[str, int],
    ) -> None:
        """*Prepare*: A bash `default_timeout = 300` in one config file and
        `max_timeout_seconds = 600` in the other (user and project).
        *Do*: Build the config from both.
        *Assert*: It loads as 300 / 600; the 300 is not taken for the seeded value,
        because the merged config sets both.
        """
        # Prepare
        _write_user_config(config_dir, {"tools": {"bash": user_bash}})
        _write_project_config(tmp_working_directory, {"tools": {"bash": project_bash}})
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        # Do
        orch = await build_default_orchestrator()

        # Assert
        tool = orch.config.tools["bash"]
        assert (tool["default_timeout"], tool["max_timeout_seconds"]) == (300, 600)

    @pytest.mark.asyncio
    async def test_a_project_bash_default_timeout_of_300_alone_is_kept(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        """*Prepare*: A trusted project config with `[tools.bash] default_timeout = 300`
        alone. Agere's first run seeded only the user config.toml.
        *Do*: Build the config.
        *Assert*: It loads with the default as set, and the project file keeps it.
        """
        # Prepare
        _write_user_config(config_dir, {})
        project_config = _write_project_config(
            tmp_working_directory, {"tools": {"bash": {"default_timeout": 300}}}
        )
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        # Do
        orch = await build_default_orchestrator()

        # Assert
        assert orch.config.tools["bash"]["default_timeout"] == 300
        with project_config.open("rb") as f:
            assert tomllib.load(f)["tools"]["bash"] == {"default_timeout": 300}

    @pytest.mark.asyncio
    async def test_a_bash_default_timeout_other_than_the_seeded_one_alone_still_fails(
        self, config_dir: Path
    ) -> None:
        """*Prepare*: A user config.toml with `[tools.bash] default_timeout = 600` alone.
        *Do*: Build the config from it.
        *Assert*: It is a config error naming both settings; the migration leaves a
        value Agere never wrote alone.
        """
        # Prepare
        _write_user_config(config_dir, {"tools": {"bash": {"default_timeout": 600}}})

        # Do / Assert
        with pytest.raises(
            Exception,
            match="tools.bash: default_timeout is set without max_timeout_seconds",
        ):
            await build_default_orchestrator()


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to delete the process cwd"
)
async def test_builds_from_the_user_config_after_the_process_cwd_is_deleted(
    config_dir: Path, tmp_working_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_user_config(config_dir, {"theme": "user-theme"})
    deleted = tmp_working_directory / "deleted"
    deleted.mkdir()
    monkeypatch.chdir(deleted)
    deleted.rmdir()

    orch = await build_default_orchestrator()

    assert orch.config.theme == "user-theme"
    assert orch.writable_layer_name == "user-toml"


class TestSharedAppServerFollowsOnlyTheUsersConfig:
    @pytest.mark.asyncio
    async def test_it_is_off_by_default(self, config_dir: Path) -> None:
        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is False

    @pytest.mark.asyncio
    async def test_the_user_config_turns_it_on(self, config_dir: Path) -> None:
        _write_user_config(config_dir, {"experimental_shared_app_server": True})

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is True
        assert orch.config.origin_of("experimental_shared_app_server") == "user-toml"

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_it_on_and_is_told_so(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_project_config(
            tmp_working_directory, {"experimental_shared_app_server": True}
        )
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is False
        assert any(
            "project's .agere/config.toml sets experimental_shared_app_server"
            in warning
            for warning in orch.config.validation_warnings
        )

    @pytest.mark.asyncio
    async def test_a_project_config_cannot_turn_it_off(
        self, config_dir: Path, tmp_working_directory: Path
    ) -> None:
        _write_user_config(config_dir, {"experimental_shared_app_server": True})
        _write_project_config(
            tmp_working_directory, {"experimental_shared_app_server": False}
        )
        trusted_folders_manager.add_trusted(_project_agere_dir(tmp_working_directory))

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("user", "env"), [(False, "1"), (True, "0")])
    async def test_the_variable_stays_the_clis_and_never_reaches_the_config(
        self, config_dir: Path, monkeypatch: pytest.MonkeyPatch, user: bool, env: str
    ) -> None:
        """The CLI reads AGERE_EXPERIMENTAL_SHARED_APP_SERVER for one launch; the
        config it caches for the next launches must not keep it.
        """
        monkeypatch.setenv("AGERE_EXPERIMENTAL_SHARED_APP_SERVER", env)
        _write_user_config(config_dir, {"experimental_shared_app_server": user})

        orch = await build_default_orchestrator()

        assert orch.config.experimental_shared_app_server is user
        assert orch.config.origin_of("experimental_shared_app_server") == "user-toml"

    @pytest.mark.asyncio
    async def test_an_agent_profile_cannot_turn_it_on(self, config_dir: Path) -> None:
        from agere.core.config.layers.agent_profile import AgentProfileLayer

        orch = await build_default_orchestrator()
        orch.replace_or_append_layer(
            AgentProfileLayer.NAME,
            AgentProfileLayer(
                data={"experimental_shared_app_server": True}, profile_name="x"
            ),
        )
        await orch.reload()

        assert orch.config.experimental_shared_app_server is False
        assert any(
            "agent profile sets experimental_shared_app_server" in warning
            for warning in orch.config.validation_warnings
        )
````

</details>

<a id="node-4"></a>

## 4. 让一个坏变量与一个好变量共存

如果只测“坏变量没有生效”，把所有环境变量都忽略也能通过。放进另一个合法变量并断言它生效，才能证明解析器保住了无关配置。

测试 · [`tests/core/config/test_environment_layer.py`](../../../tests/core/config/test_environment_layer.py#L19-L208) · 第 19–208 行

<details>
<summary>展开带中文注释的源码</summary>

````python
@pytest.mark.asyncio
# 导读 · 从字符串到配置对象之间发生了类型转换。
# 导读 · 对照断言看布尔值和数字最终以什么类型出现。
async def test_reads_env_vars() -> None:
    env = {
        "MISTRAL_API_KEY": "test-key",
        "AGERE_ACTIVE_MODEL": "mistral-large",
        "AGERE_DISABLE_WELCOME_BANNER_ANIMATION": "true",
        "AGERE_ENABLE_TELEMETRY": "0",
        "AGERE_UNKNOWN_VAR": "ignored",
        "AGERE_SESSION_LOGGING__ENABLED": "false",
        "AGERE_SESSION_LOGGING__SESSION_PREFIX": "mysession",
        "AGERE_SESSION_LOGGING__GENERATE_TITLES": "false",
        "AGERE_API_TIMEOUT": ".12",
    }
    with patch.dict(os.environ, env, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        data = await layer.load()

    assert data.model_dump() == {
        "active_model": "mistral-large",
        "disable_welcome_banner_animation": True,
        "enable_telemetry": False,
        "session_logging": {
            "enabled": False,
            "session_prefix": "mysession",
            "generate_titles": False,
        },
        "api_timeout": 0.12,
    }

    assert layer.name == "environment"


@pytest.mark.asyncio
async def test_no_vars_set_returns_empty() -> None:
    with patch.dict(os.environ, {}, clear=True):
        data = await EnvironmentLayer(schema=AgereConfigSchema).load()
    assert data.model_dump() == {}


@pytest.mark.asyncio
# 导读 · 指纹变化可以触发重新判断，但它不包含哪个值最终获胜的证据。
async def test_fingerprint_changes_when_env_changes() -> None:
    with patch.dict(os.environ, {"AGERE_ACTIVE_MODEL": "first-model"}, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        data1 = await layer.load()
        fp1 = layer.fingerprint

        os.environ["AGERE_ACTIVE_MODEL"] = "second-model"
        data2 = await layer.load(force=True)
        fp2 = layer.fingerprint

    assert data1.model_dump() == {"active_model": "first-model"}
    assert data2.model_dump() == {"active_model": "second-model"}
    assert isinstance(fp1, str)
    assert fp1
    assert isinstance(fp2, str)
    assert fp2
    assert fp1 != fp2


@pytest.mark.asyncio
async def test_always_trusted() -> None:
    assert await EnvironmentLayer(schema=AgereConfigSchema).resolve_trust() is True


@pytest.mark.asyncio
# 导读 · 特意让两个变量同时出现。
# 导读 · 若实现遇到第一处错误就放弃整个环境层，合法变量的断言也会失败。
async def test_unparseable_vars_are_ignored_and_the_others_still_apply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {
        "AGERE_MODELS": "mistral-large-latest,mistral-medium-latest",
        "AGERE_API_TIMEOUT": "soon",
        "AGERE_ACTIVE_MODEL": "mistral-large",
        "AGERE_SESSION_LOGGING__ENABLED": "false",
    }
    with patch.dict(os.environ, env, clear=True), caplog.at_level("WARNING"):
        data = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert data.model_dump() == {
        "active_model": "mistral-large",
        "session_logging": {"enabled": False},
    }
    assert "AGERE_MODELS or AGERE_MODELS__*" in caplog.text
    assert "AGERE_API_TIMEOUT or AGERE_API_TIMEOUT__*" in caplog.text
    assert "mistral-large-latest" not in caplog.text


@pytest.mark.asyncio
async def test_an_ignored_var_says_which_fields_are_wrong_without_its_value() -> None:
    env = {"AGERE_MODELS": json.dumps([{"alias": "glm-5-3", "thinking": "max"}])}
    with patch.dict(os.environ, env, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        await layer.load()

    assert layer.load_warnings == (
        "Ignoring unparseable AGERE_MODELS or AGERE_MODELS__* environment value:"
        " models.glm-5-3.name: Field required;"
        " models.glm-5-3.provider: Field required",
    )


@pytest.mark.asyncio
async def test_an_ignored_var_never_quotes_its_value() -> None:
    env = {"AGERE_MCP_SERVERS": json.dumps([{"name": "x", "transport": "s3cr3t"}])}
    with patch.dict(os.environ, env, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        await layer.load()

    assert layer.load_warnings == (
        "Ignoring unparseable AGERE_MCP_SERVERS or AGERE_MCP_SERVERS__* environment"
        " value: mcp_servers.0: union_tag_invalid",
    )


@pytest.mark.asyncio
async def test_an_ignored_var_is_a_config_validation_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGERE_API_TIMEOUT", "soon")

    config = (await build_default_orchestrator()).config

    assert any(
        warning.startswith("Ignoring unparseable AGERE_API_TIMEOUT")
        for warning in config.validation_warnings
    )


@pytest.mark.asyncio
async def test_parseable_vars_leave_no_warning() -> None:
    with patch.dict(os.environ, {"AGERE_ACTIVE_MODEL": "mistral-large"}, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        await layer.load()

    assert layer.load_warnings == ()


@pytest.mark.asyncio
async def test_an_unparseable_nested_var_drops_only_its_group() -> None:
    env = {
        "AGERE_SESSION_LOGGING__ENABLED": "maybe",
        "AGERE_SESSION_LOGGING__SESSION_PREFIX": "mysession",
        "AGERE_ACTIVE_MODEL": "mistral-large",
    }
    with patch.dict(os.environ, env, clear=True):
        data = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert data.model_dump() == {"active_model": "mistral-large"}


@pytest.mark.asyncio
async def test_layers_over_the_same_variables_parse_them_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed: list[str] = []
    original = BaseSettings.__init__

    def counting_init(self: BaseSettings, *args: Any, **kwargs: Any) -> None:
        parsed.append(type(self).__name__)
        original(self, *args, **kwargs)

    model = f"model-{uuid.uuid4()}"
    with patch.dict(os.environ, {"AGERE_ACTIVE_MODEL": model}, clear=True):
        monkeypatch.setattr(BaseSettings, "__init__", counting_init)
        await EnvironmentLayer(schema=AgereConfigSchema).load()
        second = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert parsed.count("_EnvSchema") == 1
    assert second.model_dump() == {"active_model": model}


@pytest.mark.asyncio
async def test_a_retargeted_link_in_a_path_variable_resolves_to_its_new_target(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "skills"
    symlink_or_skip(link, first)

    with patch.dict(
        os.environ, {"AGERE_SKILL_PATHS": json.dumps([str(link)])}, clear=True
    ):
        before = await EnvironmentLayer(schema=AgereConfigSchema).load()
        link.unlink()
        symlink_or_skip(link, second)
        after = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert before.model_dump()["skill_paths"] == [first.resolve()]
    assert after.model_dump()["skill_paths"] == [second.resolve()]
````

</details>

## 回到案例

保留用户层和项目层，只在隔离样例里撤去项目的同名标量。若仍然没有露出用户值，检查环境、临时覆盖和当前代理。不要为了验证猜想删除真实配置。

[回到第 01 章](../01-environment.md)
