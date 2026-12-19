# 第 04 章 边界：从 `agere` 命令到 Rust Core

## 跟着案例走 · 同一句话，在哪一层消失了

终端能启动，输入“只读 settings.toml”后却没看见结果。先把路径分段。如果连界面都没起来，查启动器。若界面已收到请求错误，就不必从二进制搜索路径查起。

**先画出路径**

拿一张纸分成启动与会话两栏。左栏记录可执行文件、参数与环境，右栏记录方法、会话标识、输入与迁移。中间由客户端和服务器通信衔接。下面选取不同层的入口，不能把相邻代码块当作直接函数调用。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 执行 agere | 哪一个客户端接管了参数 | 找不到程序时停在启动层 |
| 发送只读请求 | 方法和会话 ID 是否正确 | 服务器错误可早于模型请求 |
| 本地传输处理消息 | 是否命中已有发送回执 | 重复请求可能提前返回 |
| Core 应用输入 | 返回拒绝还是迁移 | 看到迁移后再追下一步动作 |

**只改一个条件**

假设客户端成功启动，但提交时给了一个已经关闭的会话句柄。重装界面不会让旧句柄复活。先查会话创建和关闭的时序。

**带着这张表读源码**

[终端命令怎样找到客户端](source/04-boundaries.md#node-1) → [不启动真实界面也能验证交接](source/04-boundaries.md#node-2) → [进入本地 Session API 后怎样找到处理函数](source/04-boundaries.md#node-3) → [同时打开两份会话时如何定位状态](source/04-boundaries.md#node-4)

---

> **本章只回答一个问题**：你在终端敲下 `agere`，到真正进入 Rust 状态机，中间穿过了几层？谁持有状态、谁能做 I/O？
> **前置知识**：[第 03 章 总览](03-overview.md)。
> **本章在全书的位置**：第 03 章讲了四个关口。这一章回答"这四个关口分别在哪段代码里"。之后每一章都会引用这里的站点名。

---

## 1. 两条链，别混在一起

一次使用分两段完全不同的过程：

```
【启动链】只发生一次
  你敲 agere
      │
      ▼
  agere/cli/launcher.py      ← 瞬态 Python 进程（Unix 上会被 exec 替换）
      │  选二进制、注入 AGERE_APP_SERVER_*
      ▼
  agere-tui（外部 Rust 客户端）
      │  JSON-RPC over stdio
      ▼
  agere-app-server（Python 服务端）

【请求链】每个回合都发生
  TUI ──JSON-RPC──► App Server
                      │ Session API
                      ▼
                 Local Runtime（Python）
                      │ PyO3（同进程）
                      ▼
                 Rust Core（纯内存）
```

**为什么分两条链**：启动链的问题（找不到二进制、端口占用）和请求链的问题（权限、状态）完全不同。排查时先确定是哪条链。

---

## 2. 逐站职责表

| 站点 | 在哪跑 | 传什么 | 持有状态 / 能做 I/O |
| :--- | :--- | :--- | :--- |
| 启动器 `launcher.py` | 瞬态 Python 进程 | 命令行参数 → 环境变量 | 无会话状态；只探测路径、起进程 |
| 终端界面 `agere-tui` | 独立 Rust 进程（**外仓**） | 键盘 ↔ JSON-RPC | 终端渲染状态；**不直接碰 Core** |
| App Server | Python 服务端 | JSON-RPC ↔ Session API 命令 | 连接、会话归属、权限门控、展示投影 |
| Local Runtime | 同一 Python 进程 | `apply` 输入 ↔ `SessionTransition` | **唯一执行工具 / 模型 / 日志 I/O 的层** |
| PyO3 绑定 + Rust Core | 同一进程的原生扩展 | 序列化输入 ↔ 确定性迁移结果 | 内存状态机；**绝对不做 I/O** |

---

## 3. 第 1 站：启动器只有 232 行

`agere/cli/launcher.py` 刻意保持极小。文件头就写着原因：

```python
# agere/cli/launcher.py
# Kept intentionally tiny: the `agere` console script lands here and only execs
# the Rust TUI, so it must not import the rest of the Python package.
```

它的全部工作是**找到二进制并注入环境变量**：

```python
# agere/cli/launcher.py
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
        ...
    argv = [invocation or str(binary), *passthrough]
    os.execvpe(str(binary), argv, env)
```

**逐行**：

| 行 | 在做什么 |
| :--- | :--- |
| `env = {**os.environ, ...}` | 基于当前环境变量 |
| `binary = _rust_cli_binary(env)` | 找到 `agere-tui` 二进制 |
| `selected = _app_server_env(...)` | 算出要注入的 `AGERE_APP_SERVER_*` |
| `for name in _APP_SERVER_ENV_KEYS: env.pop(name, None)` | **清掉父进程残留的旧值**，否则会盖掉刚选好的 |
| `os.execvpe(str(binary), argv, env)` | 把自己**替换成** TUI 进程（Unix）；Windows 走 `subprocess.run` 再转发退出码 |

### 3.1 找二进制的顺序

```python
# agere/cli/launcher.py
def _rust_cli_binary(env: dict[str, str]) -> Path:
    if override := env.get(_TUI_BIN_ENV):           # 1. 环境变量 AGERE_TUI_BIN
        path = Path(override)
        if not path.exists():
            sys.exit(f"{_TUI_BIN_ENV} points to missing binary: {path}")
        return path
    if _BUNDLED_BIN.exists():                        # 2. wheel 内置的 agere/_bin/agere-tui
        return _BUNDLED_BIN
    if found := shutil.which("agere-tui", path=env.get("PATH")):   # 3. PATH
        return Path(found)
    sys.exit(
        f"agere-tui binary not found (checked {_TUI_BIN_ENV}, {_BUNDLED_BIN}, and PATH). "
        "Install openagere/agere-tui or set AGERE_TUI_BIN."
    )
```

**这条报错原文很有用**——遇到 `agere-tui binary not found` 时，它就是三个检查点。

### 3.2 注入哪些环境变量

```python
# agere/cli/launcher.py（文件顶部的常量）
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
```

**共享 App Server 的例外**：如果存在手动覆盖，启动器**不注入**共享会合键，强制退回私有进程，避免调试版本污染共享服务端。

```python
# agere/cli/launcher.py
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
        ...
```

**所以**：`export AGERE_APP_SERVER_CMD="uv run agere-app-server"` 之后，共享 app server 就不生效了——这是设计，不是 bug。

---

## 4. 第 2 站：TUI 在另一个仓库

本仓库只有启动器，**没有** `agere-tui` 的源码（`openagere/agere-tui`）。

所以这些事在本仓看不到：

- 终端排版、快捷键绑定；
- 客户端如何发起共享服务器的 `hello` 握手；
- 断线重连的 UI 逻辑。

遇到纯界面渲染问题，**不能只在本仓下结论**。

---

## 5. 第 3 站：App Server 与 Session API 的边界

App Server 通过 JSON-RPC 接收 TUI 的请求，再通过 **Session API** 转给 Runtime。

### 5.1 一个关键约束：子代理的会话，客户端只能做 9 件事

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session_api_transport.py
_CHILD_PROCEDURES = frozenset({
    "app_server/session/read",
    AGERE_SESSION_READ,
    "app_server/session/history/list",
    "app_server/session/turns/list",
    "app_server/session/turn/interrupt",
    "app_server/session/callback/result",
    "app_server/session/config/read",
    "app_server/session/plugin/info",
    STOP_PROCESS_PROCEDURE,
})
"""What a client may ask of a subagent's Session: read it, interrupt its Turn
and answer its callbacks. Starting, steering or messaging it belongs to its
parent agent (``ChildSessionProcedureRefusedError``)."""
```

拦截发生在路由处：

```python
# 同一文件
session_id = getattr(params, "session_id", self.session_id)
if session_id != self.session_id:
    child = await self._child_transport(session_id, method)
    return await child.request(method, params, result_type)
if self._parent is not None and method not in _CHILD_PROCEDURES:
    raise ChildSessionProcedureRefusedError(method=method, backend=_BACKEND)
response = await handler(params)
```

**读懂这三行**：

1. 如果请求的是**别的会话**（`session_id != self.session_id`），转给子会话的 transport；
2. 如果当前是**子会话**（`self._parent is not None`）且方法不在白名单里 → 直接拒绝；
3. 否则才真正执行 handler。

**所以**：客户端可以"看"子代理会话、打断它的回合、回答它的回调；但**不能**让它开始新回合——那是父代理的事。

### 5.2 transport 自己做什么

`_session_api_transport.py` 的模块文档说清了边界：

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session_api_transport.py
"""A Session API transport over one open Runtime session.

``LocalSessionApiTransport`` implements the Session API's ``SessionTransport``
contract on top of ``UnifiedHarnessSessionBackend``. It reads the Runtime's
public state through ``SessionApiView``, turns the Runtime's state updates into
Session API events, and sends commands to the Runtime session.

The transport serves the procedures that act on one open session. Creating,
forking, clearing, cancelling and deleting sessions belong to the Host and are
refused with ``UnsupportedSessionProcedureError``.

Context messages differ from the Session API's description in two ways. This
Runtime carries a message or context messages, not both: ``message/send`` and
``turn/steer`` with both are refused with ``UnsupportedSessionProcedureError``.
And public history shows no entry for context sent alone, even for a Turn it
starts.

``LocalSessionApiHost`` serves the Host procedures the local Host performs for
any Session it stores, open or not: ``app_server/catalog/delete``.
"""
```

**三段话三件事**：

1. 这个 transport 只管**一个已打开会话**上的操作；
2. **创建、分叉、清空、取消、删除**会话属于 Host，不在 transport 里（调了会 `UnsupportedSessionProcedureError`）；
3. 上下文消息有个约束：**消息和上下文消息不能同时给**。

---

## 6. 第 4 站：PyO3 绑定，跨语言那一跳

Runtime 调 Core 只有一个入口：

```rust
// harness/core/src/python_binding.rs
    fn apply(&self, py: Python<'_>, input_json: &str) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        let value = input_json.to_string();
        py.detach(move || {
            let input = decode_json(&value, "harness input")?;
            let result = engine.apply(handle, input)?;
            encode_json(&result)
        })
        .map_err(PyValueError::new_err)
    }
```

**三个要点**：

| 代码 | 含义 |
| :--- | :--- |
| `input_json: &str` → `String` | 跨语言只传 **JSON 字符串**，不传 Python 对象 |
| `py.detach(...)` | **释放 GIL** 再进 Rust——否则其它 Python 线程会被卡住 |
| `.map_err(PyValueError::new_err)` | Rust 错误转成 Python 异常 |

同一个绑定对象还有另外两个方法，形状完全一样：

```rust
// harness/core/src/python_binding.rs
    fn inspect(&self, py: Python<'_>) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || {
            let inspection = engine.inspect(handle)?;
            encode_json(&inspection)
        })
        .map_err(PyValueError::new_err)
    }

    fn checkpoint(&self, py: Python<'_>) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let handle = self.required_handle()?;
        py.detach(move || {
            let checkpoint = engine.checkpoint(handle)?;
            encode_json(&checkpoint)
        })
        .map_err(PyValueError::new_err)
    }
```

**`inspect` 与 `checkpoint` 的区别**：`inspect` 返回可读的检查信息（待办、消息数、用量），`checkpoint` 返回可序列化的状态快照（第 10 章）。

---

## 7. 第 5 站：`HarnessEngine` 的两级锁

多个会话共享一个引擎，所以要有锁。它用了**两级**：

```rust
// harness/core/src/engine.rs
struct SessionSlot {
    session: Mutex<HarnessSession>,
}

pub(crate) struct HarnessEngine {
    next_handle: AtomicU64,
    sessions: RwLock<HashMap<SessionHandle, Arc<SessionSlot>>>,
}
```

```rust
// 同一文件
    fn with_session<T>(
        &self,
        handle: SessionHandle,
        operation: impl FnOnce(&mut HarnessSession) -> T,
    ) -> Result<T, String> {
        let slot = self
            .sessions
            .read()                                      // ① 全局表：读锁
            .map_err(|_| "Harness Engine session registry is poisoned".to_string())?
            .get(&handle)
            .cloned()
            .ok_or_else(|| unknown_session(handle))?;
        let mut session = slot
            .session
            .lock()                                      // ② 单会话：互斥锁
            .map_err(|_| "Harness Engine session lock is poisoned".to_string())?;
        Ok(operation(&mut session))
    }
```

**为什么要两级**：

- ① 是**读锁**（`RwLock::read`）——多个会话可以同时进入，只在建/删会话时才要写锁；
- ② 是**单会话互斥**（`Mutex`）——同一个会话的两次 `apply` 必须串行。

**结果**：会话 A 的 `apply` 不会挡住会话 B。这就是"多会话不互相阻塞"的出处。

### 7.1 建会话与删会话走写锁

```rust
// 同一文件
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

    pub(crate) fn close(&self, handle: SessionHandle) -> Result<(), String> {
        self.sessions
            .write()
            .map_err(|_| "Harness Engine session registry is poisoned".to_string())?
            .remove(&handle)
            .ok_or_else(|| unknown_session(handle))?;
        Ok(())
    }
```

**注意 `if replaced.is_some()` 就报错**——handle 不许重用。这保证了"一个 handle 永远指向同一个会话"。

### 7.2 全局引擎是单例

```rust
// harness/core/src/engine.rs
#[cfg(any(feature = "node-binding", feature = "python-binding"))]
pub(crate) static SHARED_ENGINE: LazyLock<Arc<HarnessEngine>> =
    LazyLock::new(|| Arc::new(HarnessEngine::new()));
```

**整个进程只有一个 `HarnessEngine`**——所以前面说的"多会话共享一个引擎"是真的。

---

## 8. 一次请求的完整 trace

把上面五站串起来，一次 `apply` 是这样的：

| # | 位置 | 发生了什么 | 类型 |
| ---: | :--- | :--- | :--- |
| 1 | TUI | 用户回车，发 JSON-RPC 请求 | 跨进程 |
| 2 | App Server | 收到请求，转成 Session API 命令 | 进程内 |
| 3 | Local Runtime | 组装 `HarnessInput`（带 `input_id`） | 进程内 |
| 4 | PyO3 | `apply(input_json)`，`py.detach` 释放 GIL | 跨语言 |
| 5 | `HarnessEngine::apply` | 取全局读锁 → 取会话互斥锁 | 锁 |
| 6 | `HarnessSession::apply` | clone → `apply_accepted` → 成功则替换 | 状态迁移 |
| 7 | Core 返回 | `SessionTransition`（`next` + `observations`） | 序列化 |
| 8 | PyO3 | 编码成 JSON 字符串 | 跨语言 |
| 9 | Local Runtime | 按 `next.directives` 派发任务 | 进程内 |
| 10 | App Server | 把 `observations` 投影成客户端事件 | 进程内 |
| 11 | TUI | 收到通知，渲染 | 跨进程 |

**这张表的价值**：出问题时，先确定"停在第几步"。比如：

- 第 5 步卡住 → 锁的问题；
- 第 6 步返回 `Rejected` → 看 `rejection.code`；
- 第 9 步没派发 → 看 `next` 是不是 `None`。

---

## 9. 自测

1. 你 `export AGERE_APP_SERVER_CMD="uv run agere-app-server"` 之后，共享 app server 还生效吗？为什么？
2. 客户端能不能让一个子代理会话开始新回合？在哪一行被拦？
3. 为什么 `apply` 里要先 `py.detach`？
4. `HarnessEngine` 的两级锁分别是什么？为什么第一级用读锁？
5. `insert` 里为什么 `if replaced.is_some()` 就报错？

### 答案

1. **不生效。** `_MANUAL_OVERRIDES` 命中，启动器不注入共享会合键，退回私有进程（第 3.2 节）。
2. **不能。** 在 `_session_api_transport.py` 的 `if self._parent is not None and method not in _CHILD_PROCEDURES:` 那一行抛 `ChildSessionProcedureRefusedError`。`_CHILD_PROCEDURES` 白名单里只有读、打断、回答回调等 9 个。
3. **释放 GIL。** Rust 侧要跑状态迁移，如果不 `detach`，整个 Python 进程的其它线程都会被这个调用挡住。
4. ① `sessions: RwLock<HashMap<...>>` 的**读锁**——多个会话可以同时进入；② 每个 `SessionSlot` 的 `Mutex<HarnessSession>`——同一会话串行。用读锁是因为绝大多数操作是"查表取 slot"，只有建/删会话才需要写锁。
5. 因为 handle 不许重用。如果插入覆盖了一个已有 handle，说明 handle 空间出了 bug，宁可报错也不能让两个会话共用一个 handle。

---

## 10. 本章要记住的三句话

1. **启动器只做两件事**：找 `agere-tui`、注入 `AGERE_APP_SERVER_*`，然后 `exec`。
2. **Session API 是 App Server 与 Runtime 的边界**；子代理会话的客户端权限是白名单制。
3. **PyO3 那一跳只传 JSON 字符串**，且先 `py.detach` 释放 GIL；多会话靠"全局读锁 + 单会话互斥"两级锁隔离。

---

**上一章**：[第 03 章 总览](03-overview.md) ｜ **下一章**：[第 05 章 最小循环：一句话为何多次请求模型](05-minimal-loop.md)
