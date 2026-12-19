# 04 源码精读 · 同一句话，在哪一层消失了

[返回本章案例](../04-boundaries.md) · [全书目录](../README.md)

拿一张纸分成启动与会话两栏。左栏记录可执行文件、参数与环境，右栏记录方法、会话标识、输入与迁移。中间由客户端和服务器通信衔接。下面选取不同层的入口，不能把相邻代码块当作直接函数调用。

1. [终端命令怎样找到客户端](#node-1)
2. [不启动真实界面也能验证交接](#node-2)
3. [进入本地 Session API 后怎样找到处理函数](#node-3)
4. [同时打开两份会话时如何定位状态](#node-4)

<a id="node-1"></a>

## 1. 终端命令怎样找到客户端

启动器要同时解决两个位置问题。当前进程要找到要启动的客户端，客户端随后还要知道怎样调用服务器。记录前者的可执行文件与后者的启动配置，可以快速排除找错安装目录。

实现 · [`agere/cli/launcher.py`](../../../agere/cli/launcher.py#L52-L232) · 第 52–232 行

<details>
<summary>展开带中文注释的源码</summary>

````python
def main() -> None:
    exec_rust_cli(sys.argv[1:])


# 导读 · 留意交接给新程序的参数向量。
# 导读 · 用户输入里的空格应属于原来那个参数。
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


# 导读 · 从调用时的名称回推路径。
# 导读 · 裸命令与显式路径携带的信息不同。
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


# 导读 · 在这里辨认安装位置与实际选择结果。
# 导读 · 排查多份安装时写下最终路径。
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


# 导读 · 子进程怎样找到服务器取决于传给它的环境。
# 导读 · 保留变量名即可，无需导出完整环境。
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
````

</details>

<a id="node-2"></a>

## 2. 不启动真实界面也能验证交接

真实 exec 会交出进程，后面的断言没有机会运行。用替身接住程序、参数和环境，测试就能在交接边界检查三者。这种测试没有启动模型。

测试 · [`tests/cli/test_launcher.py`](../../../tests/cli/test_launcher.py#L13-L240) · 第 13–240 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 捕获替身让测试进程留下来，以便检查本来要交出去的命令。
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


# 导读 · 看断言分别约束了哪个程序、哪些参数和哪些环境项。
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


# 导读 · 指定服务器命令时再跑同一组检查，观察客户端与服务器各自的选择。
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


# 导读 · 缺失客户端时的退出路径能把安装问题和模型问题分开。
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
````

</details>

<a id="node-3"></a>

## 3. 进入本地 Session API 后怎样找到处理函数

发送消息前会查既有回执。注意 _send_message 中留下的 TODO，插话已保存、发送回执尚未保存时进程退出，若回合又已结束，重试可能遇到冲突。此处不能承诺任意时刻重发都成功。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_session_api_transport.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_session_api_transport.py#L365-L732) · 第 365–732 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class LocalSessionApiTransport:
    """Serve the Session API for one open Runtime session and its subagents.

    With ``children``, requests that name a subagent of this Session are served
    by a transport over that subagent's own Runtime Session, opened on first use.
    """

    def __init__(
        self,
        session: RuntimeSession,
        view: SessionApiView,
        *,
        clock: Callable[[], int] | None = None,
        children: ChildSessions | None = None,
        parent: "LocalSessionApiTransport | None" = None,
    ) -> None:
        self._session = session
        self._children = children
        self._parent = parent
        self._child_transports: dict[str, LocalSessionApiTransport] = {}
        # The Session owns the view from its creation and its Runtime saves it.
        self._view = view
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._producer = SessionApiEventProducer(session.session_id, self._view)
        self._extensions = AgereExtensionProducer()
        self._log = SessionApiEventLog(
            session.session_id,
            root_session_id=None if parent is None else parent.root_session_id,
            clock=self._clock,
        )
        self._state: PublicSessionState | None = None
        self._chunks: dict[str, StoredHistoryChunk] = {}
        self._pump: asyncio.Task[None] | None = None
        self._observed_watermark = -1
        self._observed = asyncio.Condition()
        self._publications = 0
        self._closed = False

    @property
    def session_id(self) -> str:
        return self._session.session_id

    @property
    def root_session_id(self) -> str:
        """The root Session of this transport's tree: its own, unless a subagent."""
        return (
            self._session.session_id
            if self._parent is None
            else self._parent.root_session_id
        )

    @property
    def view(self) -> SessionApiView:
        return self._view

    # 导读 · 打开和关闭围出资源寿命。
    # 导读 · 订阅事件和发起请求有不同入口。
    async def open(self) -> None:
        """Subscribe to the Runtime session and start producing events."""
        if self._pump is not None:
            return
        subscription = await self._session.subscribe(
            RuntimeReadParams(session_id=self.session_id, history_limit=_FULL_HISTORY)
        )
        state = subscription.snapshot.state
        self._state = state
        self._chunks = chunks_by_digest(state.history.entries)
        self._producer.seed(state)
        self._extensions.seed(state)
        self._observed_watermark = subscription.snapshot.watermark
        self._pump = asyncio.create_task(
            self._consume(subscription.events), name="session-api-events"
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        children, self._child_transports = self._child_transports, {}
        for child in children.values():
            await child.close()
        pump, self._pump = self._pump, None
        if pump is not None:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump
        await self._log.close()

    # 导读 · 先找到请求的方法名，再回查处理表。
    # 导读 · 若方法根本未注册，模型还没有机会理解文本。
    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        if method == "app_server/subagents/list":
            response: SessionModel = await self._list_subagents(
                cast(SubagentsListParams, params)
            )
            return result_type.model_validate(response.model_dump(by_alias=True))
        if method == _CALLBACKS_TREE_PROCEDURE:
            response = await self._callbacks_tree(cast(CallbacksTreeParams, params))
            return result_type.model_validate(response.model_dump(by_alias=True))
        handler = self._handlers().get(method)
        if handler is None:
            raise UnsupportedSessionProcedureError(
                method=method,
                backend=_BACKEND,
                reason=_HOST_PROCEDURES.get(method, "unknown Session procedure"),
            )
        session_id = getattr(params, "session_id", self.session_id)
        if session_id != self.session_id:
            child = await self._child_transport(session_id, method)
            return await child.request(method, params, result_type)
        if self._parent is not None and method not in _CHILD_PROCEDURES:
            raise ChildSessionProcedureRefusedError(method=method, backend=_BACKEND)
        response = await handler(params)
        return result_type.model_validate(response.model_dump(by_alias=True))

    async def watch_callbacks_tree(
        self, params: CallbacksTreeParams
    ) -> AsyncIterator[CallbacksTreeResponse]:
        """Follow ``callbacks/tree``: the full list now, then again on each change.

        The Runtime publishes the events of this Session's subagents on its
        subscription too, so every change in the tree wakes the watch. It ends
        when this transport closes or the Runtime's stream ends.
        """
        previous: CallbacksTreeResponse | None = None
        while True:
            seen = self._publications
            current = await self._callbacks_tree(params)
            if current != previous:
                previous = current
                yield current
            if not await self._wait_for_publication(seen):
                return

    # 导读 · 一边接收事件一边等请求返回时，分别保留两个时间点，避免把回执当最终回答。
    async def read_events(
        self, params: EventsReadParams
    ) -> AsyncIterator[ClientTransportStreamItem]:
        if params.session_id != self.session_id:
            child = await self._child_transport(
                params.session_id, _EVENTS_READ_PROCEDURE
            )
            async for item in child.read_events(params):
                yield item
            return
        yield TransportStreamStarted()
        async for batch in self._log.follow(params.after_event_id, params.batch_size):
            yield cast(ClientTransportStreamItem, batch)
        yield TransportStreamEnded(
            reason="server_closed", latest_event_id=self._log.last_event_id
        )

    async def read_stream(self, params: EventsReadParams) -> AsyncIterator[StreamBatch]:
        """Like ``read_events``, but each batch holds API events and ``agere.*`` events, in order.

        Each batch is exactly the items of one Runtime update, also when catching
        up after the bookmark, so ``params.batch_size`` does not apply.
        """
        if params.session_id != self.session_id:
            child = await self._child_transport(
                params.session_id, _EVENTS_READ_PROCEDURE
            )
            async for batch in child.read_stream(params):
                yield batch
            return
        async for batch in self._log.follow_appends(params.after_event_id):
            yield batch

    def read_background_process_output(
        self, params: BackgroundProcessOutputParams
    ) -> AsyncIterator[BackgroundProcessOutputChunk]:
        read = (
            self._session.read_background_process_output
            if params.session_id == self.session_id
            else partial(
                self._subagents_serving(
                    params.session_id, OUTPUT_PROCEDURE
                ).read_child_background_process_output,
                self.root_session_id,
                params.session_id,
            )
        )
        return output_chunks(read, params)

    async def read_with_extensions(
        self, params: SessionReadParams
    ) -> tuple[SessionReadResponse, AgereSessionReadResponse]:
        """``session/read`` and ``agere/session/read`` taken at the same moment."""
        if params.session_id != self.session_id:
            child = await self._child_transport(params.session_id, _READ_PROCEDURE)
            return await child.read_with_extensions(params)
        state, last_event_id = await self._settled_state()
        return (
            self._session_read(params, state, last_event_id),
            self._agere_session_read(last_event_id),
        )

    # 导读 · 用方法名反查绑定函数。
    # 导读 · 读配置与发送消息虽然共用传输层，后续副作用不同。
    def _handlers(self) -> dict[str, Callable[[Any], Awaitable[SessionModel]]]:
        return {
            "app_server/session/read": self._read,
            AGERE_SESSION_READ: self._read_agere_session,
            "app_server/session/history/list": self._list_history,
            "app_server/session/turns/list": self._list_turns,
            "app_server/session/message/send": self._send_message,
            "app_server/session/turn/start": self._start_turn,
            "app_server/session/turn/steer": self._steer_turn,
            "app_server/session/turn/interrupt": self._interrupt_turn,
            "app_server/session/callback/result": self._callback_result,
            "app_server/session/compact": self._compact,
            "app_server/session/plugin/info": self._plugin_info,
            _CONFIG_READ_PROCEDURE: self._read_config,
            _CONFIG_WRITE_PROCEDURE: self._write_config,
            STOP_PROCESS_PROCEDURE: self._stop_process,
        }

    async def _read_config(self, _params: ConfigReadParams) -> ConfigReadResponse:
        return ConfigReadResponse(
            config=self._current_agent_config(_CONFIG_READ_PROCEDURE)
        )

    async def _write_config(self, params: ConfigWriteParams) -> ConfigWriteResponse:
        core, local = self._runtime_settings(_CONFIG_WRITE_PROCEDURE)
        current = self._current_agent_config(_CONFIG_WRITE_PROCEDURE)
        session_config = session_config_from_agent_config(
            core, local, current, params.config
        )
        # Compared with the groups the Session offers, not with the saved
        # configuration: saved tools this build left out are checked again.
        written_groups = _declared_tool_groups(params.config)
        declared = (
            written_groups
            if tuple(written_groups) != self._session.client_tools.groups
            or params.config.tools != current.tools
            else None
        )
        try:
            await self._session.apply_config(session_config, client_tools=declared)
        except ClientToolsRejectedError as exc:
            raise _tools_rejected(exc) from exc
        except HarnessTurnConflictError as exc:
            raise SessionTurnConflictError(str(exc)) from exc
        self.view.record_agent_config(
            cast(JsonObject, params.config.model_dump(mode="json", by_alias=True))
        )
        await self._session.save_session_api_facts()
        await self._wait_for_runtime_events()
        return ConfigWriteResponse(
            config=self._current_agent_config(_CONFIG_WRITE_PROCEDURE),
            last_event_id=self._log.last_event_id,
        )

    def _current_agent_config(self, method: str) -> AgentConfig:
        core, local = self._runtime_settings(method)
        return agent_config_from_runtime(core, local, saved=self.view.agent_config)

    def _runtime_settings(
        self, method: str
    ) -> tuple[RustHarnessConfig, LocalRuntimeAdapterConfig]:
        core = self._session.core_config
        local = self._session.adapter_config
        if core is None or local is None:
            raise UnsupportedSessionProcedureError(
                method=method,
                backend=_BACKEND,
                reason="this Session was opened without a Runtime configuration",
            )
        return core, local

    async def _read(self, params: SessionReadParams) -> SessionReadResponse:
        state, last_event_id = await self._settled_state()
        return self._session_read(params, state, last_event_id)

    async def _read_agere_session(
        self, _params: AgereSessionReadParams
    ) -> AgereSessionReadResponse:
        _, last_event_id = await self._settled_state()
        return self._agere_session_read(last_event_id)

    def _session_read(
        self, params: SessionReadParams, state: PublicSessionState, last_event_id: str
    ) -> SessionReadResponse:
        api_state = self.view.session_state(
            state, history=params.history, turns=params.turns
        )
        return SessionReadResponse(
            state=api_state.model_copy(
                update={
                    "active_callbacks": [
                        *api_state.active_callbacks,
                        *_client_tool_callbacks(self._session),
                    ]
                }
            ),
            last_event_id=last_event_id,
        )

    def _agere_session_read(self, last_event_id: str) -> AgereSessionReadResponse:
        return AgereSessionReadResponse(
            session_id=self.session_id,
            last_event_id=last_event_id,
            extensions=self._extensions.values(),
        )

    async def _list_history(
        self, params: SessionHistoryListParams
    ) -> SessionHistoryListResponse:
        state, _ = await self._settled_state()
        rows = self.view.history_rows(state)[0]
        if params.turn_id is not None:
            rows = [row for row in rows if row.turn_id == params.turn_id]
        return SessionHistoryListResponse(
            page=self.view.history_page(rows, params.page)
        )

    async def _list_turns(
        self, params: SessionTurnsListParams
    ) -> SessionTurnsListResponse:
        state, _ = await self._settled_state()
        return SessionTurnsListResponse(
            page=page(self.view.turn_states(state), params.page)
        )

    # 导读 · 现在才拿到消息提交参数。
    # 导读 · 沿每个返回分支核实它代表入队、开始还是其他状态。
    async def _send_message(self, params: MessageSendParams) -> MessageSendResponse:
        if params.message is None:
            return await self._send_context(params)
        _refuse_message_with_context(
            "app_server/session/message/send", params.context_messages
        )
        cached = _lookup_receipt(self.view, params.idempotency_key)
        if cached is not None:
            return MessageSendResponse.model_validate(cached)
        # The Runtime names a message entry after the client's ID when it has
        # one, so asking for an ID up front makes the entry findable afterwards.
        entry_id = params.message_entry_id or _minted_entry_id(
            self.session_id, params.idempotency_key
        )
        # A retry whose first attempt started a Turn but saved no send receipt
        # gets that start's reply; steering would reuse the start's key.
        start_saved = (
            _turn_start_key(params.idempotency_key) in self.view.message_receipts
        )
        turn_id = (
            None
            if start_saved
            else await self._steer_running_turn(params, params.message, entry_id)
        )
        # TODO: one order still fails. A steer is saved under this key, the
        # process stops before the send receipt is saved, and the Turn ends; the
        # retry then starts a Turn under the same key, which Core refuses with
        # HarnessCommandConflictError. A settled receipt drops its params, so the
        # fix needs the steer receipt's response to carry the Turn ID.
        if turn_id is None:
            try:
                started = await self._start_turn(
                    TurnStartParams(
                        idempotency_key=params.idempotency_key,
                        session_id=params.session_id,
                        message_entry_id=entry_id,
                        message=params.message,
                    )
                )
            except HarnessTurnConflictError as exc:
                raise SessionTurnConflictError(str(exc)) from exc
            turn_id = started.turn.id
        response = MessageSendResponse(message_entry_id=entry_id, turn_id=turn_id)
        await self._record_receipt(
            params.idempotency_key,
            _fingerprint(params.message, params.message_entry_id),
            response,
        )
        return response
````

</details>

<a id="node-4"></a>

## 4. 同时打开两份会话时如何定位状态

把句柄想成前台发出的取件号。编号只在持有对应会话的引擎里有意义。看到 unknown session 一类错误时，先查句柄是否还归当前引擎管理，再去查消息内容。

实现 · [`harness/core/src/engine.rs`](../../../harness/core/src/engine.rs#L52-L219) · 第 52–219 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
    pub(crate) fn new() -> Self {
        Self {
            next_handle: AtomicU64::new(1),
            sessions: RwLock::new(HashMap::new()),
        }
    }

    #[cfg(any(test, feature = "benchmark"))]
    // 导读 · 区分全新会话、带历史创建和从已有对话创建，三者的起点不同。
    pub(crate) fn create(&self, config: HarnessConfig) -> Result<SessionHandle, String> {
        self.create_with_history(config, Vec::new())
    }

    #[cfg(any(test, feature = "benchmark"))]
    pub(crate) fn create_with_history(
        &self,
        config: HarnessConfig,
        initial_history: Vec<crate::core::Message>,
    ) -> Result<SessionHandle, String> {
        let session = HarnessSession::create_with_history(config, initial_history)?;
        self.insert(session)
    }

    pub(crate) fn create_with_conversation(
        &self,
        config: HarnessConfig,
        initial_history: Vec<crate::core::Message>,
        conversation: Option<crate::core::ConversationSeed>,
        token_usage: Option<crate::core::CommittedTokenUsage>,
    ) -> Result<SessionHandle, RestoreError> {
        let session = HarnessSession::create_with_conversation(
            config,
            initial_history,
            conversation,
            token_usage,
        )?;
        Ok(self.insert(session)?)
    }

    pub(crate) fn export_conversation(
        &self,
        handle: SessionHandle,
        context: &str,
    ) -> Result<crate::core::ConversationSeed, String> {
        let context = crate::core::SpawnContext::from_json(context)?;
        self.with_session(handle, |session| session.export_conversation(context))?
    }

    pub(crate) fn rewind_conversation(
        &self,
        handle: SessionHandle,
        cut: &str,
    ) -> Result<(), String> {
        let cut = serde_json::from_str::<crate::core::ConversationCut>(cut)
            .map_err(|error| format!("invalid conversation cut: {error}"))?;
        self.with_session(handle, |session| session.rewind_conversation(cut))?
    }

    // 导读 · 恢复时追踪传入的游标。
    // 导读 · 第 06 章会用同一编号试探它是否保留上一份回执。
    pub(crate) fn restore(
        &self,
        config: HarnessConfig,
        checkpoint: Checkpoint,
        resume_input_id: u64,
        moved_from: Option<ContextSettings>,
    ) -> Result<SessionHandle, RestoreError> {
        let session = HarnessSession::restore_moved_from(
            config,
            checkpoint,
            resume_input_id,
            moved_from.as_ref(),
        )?;
        Ok(self.insert(session)?)
    }

    // 导读 · 找到句柄对应的会话后才应用输入。
    // 导读 · 外层定位失败时，内部状态机没有消费这条命令。
    pub(crate) fn apply(
        &self,
        handle: SessionHandle,
        input: HarnessInput,
    ) -> Result<HarnessApplyResult, String> {
        self.with_session(handle, |session| session.apply(input))
    }

    pub(crate) fn inspect(&self, handle: SessionHandle) -> Result<Inspection, String> {
        self.with_session(handle, |session| session.inspect())
    }

    pub(crate) fn checkpoint(&self, handle: SessionHandle) -> Result<Checkpoint, String> {
        self.with_session(handle, |session| session.checkpoint())?
    }

    pub(crate) fn pending_model_input(
        &self,
        handle: SessionHandle,
    ) -> Result<Vec<crate::core::Message>, String> {
        self.with_session(handle, |session| session.pending_model_input())
    }

    // 导读 · 关闭改变后续寻址结果。
    // 导读 · 把它与中断正在进行的回合区分开。
    pub(crate) fn close(&self, handle: SessionHandle) -> Result<(), String> {
        self.sessions
            .write()
            .map_err(|_| "Harness Engine session registry is poisoned".to_string())?
            .remove(&handle)
            .ok_or_else(|| unknown_session(handle))?;
        Ok(())
    }

    #[cfg(any(feature = "node-binding", feature = "benchmark", test))]
    pub(crate) fn live_session_count(&self) -> Result<usize, String> {
        self.sessions
            .read()
            .map(|sessions| sessions.len())
            .map_err(|_| "Harness Engine session registry is poisoned".to_string())
    }

    fn insert(&self, session: HarnessSession) -> Result<SessionHandle, String> {
        let raw_handle = self
            .next_handle
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, checked_add_one)
            .map_err(|_| "Harness Engine session handle space is exhausted".to_string())?;
        let handle = SessionHandle(raw_handle);
        let replaced = self
            .sessions
            .write()
            .map_err(|_| "Harness Engine session registry is poisoned".to_string())?
            .insert(
                handle,
                Arc::new(SessionSlot {
                    session: Mutex::new(session),
                }),
            );
        if replaced.is_some() {
            return Err("Harness Engine allocated a duplicate session handle".to_string());
        }
        Ok(handle)
    }

    fn with_session<T>(
        &self,
        handle: SessionHandle,
        operation: impl FnOnce(&mut HarnessSession) -> T,
    ) -> Result<T, String> {
        let slot = self
            .sessions
            .read()
            .map_err(|_| "Harness Engine session registry is poisoned".to_string())?
            .get(&handle)
            .cloned()
            .ok_or_else(|| unknown_session(handle))?;
        let mut session = slot
            .session
            .lock()
            .map_err(|_| "Harness Engine session lock is poisoned".to_string())?;
        Ok(operation(&mut session))
    }
}

fn checked_add_one(value: u64) -> Option<u64> {
    value.checked_add(1)
}

impl Default for HarnessEngine {
    fn default() -> Self {
        Self::new()
    }
}

fn unknown_session(handle: SessionHandle) -> String {
    format!("unknown Harness Engine session handle {}", handle.0)
}
````

</details>

## 回到案例

假设客户端成功启动，但提交时给了一个已经关闭的会话句柄。重装界面不会让旧句柄复活。先查会话创建和关闭的时序。

[回到第 04 章](../04-boundaries.md)
