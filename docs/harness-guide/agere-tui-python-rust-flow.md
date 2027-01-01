# Agere 全栈交互流程源码级全景指南（TUI → Python → Rust）

> **文档版本基准**：`agere v0.1.0` / `agere-tui v0.1.0`（下文 43 帧 JSON-RPC 2.0 抓包 `#01–#43` 采自 `v0.0.8` 实测基线，主线协议与四层边界在 `v0.1.0` 保持一致；`v0.1.0` 新增的 ACP 子代理托管、插件/Skill 与审批网关专题请配合阅读 [生态全景架构指南](../agere-ecosystem-architecture.md)、[ACP 子代理执行与交接](../acp-children.md)、[插件与技能系统](../plugins-and-skills.md) 与 [审批与安全边界](../approvals-and-security.md)）。

## 1. 全局分层架构、进程拓扑与跨语言边界

Agere 并非简单的单进程命令行包装器，而是一套由 Rust 终端前端、Python 异步编排服务与 Rust 确定性内核组成的四层跨语言代理运行时。理解全链路交互的关键，在于先看清“谁持有终端”、“谁负责 I/O 编排”以及“谁裁决状态机演进”。

### 1.1 四层职责与边界划分

| 层次 | 所在仓库 / 核心模块 | 语言 | 核心职责 |
| --- | --- | --- | --- |
| L1 终端交互层 | agere-tui / agere-client / agere-tui-core | Rust | 终端渲染、输入合成、Store 状态归约、审批弹窗、JSON-RPC 客户端 |
| L2 协议服务层 | agere/app_server (protocol.py / server.py) | Python | JSON-RPC 2.0 路由、会话表管理、事件重放缓冲、共享 Daemon 多路复用 |
| L3 本地运行时层 | agere_local_harness/agere (\_runtime.py) | Python | 并发动作执行器、LLM SSE 客户端、MCP 池、子代理树、Hooks 与权限漏斗 |
| L4 确定性内核层 | harness/core (python_binding.rs / v8.rs) | Rust | HarnessSession 状态机、Step Protocol、V8 沙箱、压缩预算、Checkpoint V1 |

### 1.2 两条跨语言通信边界的本质差异

整个系统存在两条截然不同的跨语言边界，二者在序列化格式、线程模型与故障隔离策略上完全不同：

* 边界 A（Rust TUI <-> Python App Server）：跨操作系统进程，承载于全双工 stdio（或共享 Daemon 模式下的 Unix Domain Socket）上的 JSON-RPC 2.0 NDJSON 换行分隔帧。支持双向请求（TUI 发起 turn/start，服务端反向发起 callback/call 审批请求）与单向通知（session/updated、history/entryAdded 等）。
* 边界 B（Python Local Harness <-> Rust Core \_native）：同进程内通过 PyO3（abi3 稳定 ABI）调用编译好的 \_native.abi3.so 动态库。关键设计在于“无共享可变对象”——Python 侧将 StepInput 序列化为 JSON 字符串传入 HarnessSession::apply()，Rust 侧释放 GIL（py.allow_threads）执行纯确定性状态推进后再返回 JSON 字符串。

> **为什么状态机放在 Rust，而 I/O 放在 Python？**：Rust 内核不直接碰网络、文件系统或子进程，只负责纯函数式的 Step Protocol 推进、Token 预算与 V8 隔离；所有异步 HTTP/SSE、MCP stdio/HTTP 连接、Git Worktree 与审批回调都交由 Python asyncio 执行。这样既保证了核心状态可 100% 确定性重放，又保留了 Python 生态接入模型与工具的灵活性。

### 1.3 本地实测环境与抓包验证口径

本文所有帧序号（#01 至 #43）与字段结构均来自本地源码编译后的真实启动链路：在 openagere/agere（v0.0.8，Python 3.12 + PyO3 \_native）与 openagere/agere-tui（v0.0.8）环境中，运行官方命令 uv run agere -p "Say hello" --trust --output json，通过透明 stdio 代理截取 TUI 与 agere-app-server 之间的全部 43 帧实时通信，并逐行对照两仓源码还原每一帧的发送者、解析函数与下游状态变更。

### 1.4 跨进程与跨 FFI 数据流转全视角对照

| 流转环节 | 载荷形态 | 同步/异步 | 错误处理与背压 |
| --- | --- | --- | --- |
| TUI -> App Server | JSON-RPC 2.0 NDJSON | 全双工异步 | 写背压；EOF 检测断线 |
| Server -> Harness | Python 协程 + EventBus | 单循环并发 | 转为 JSON-RPC Error |
| Harness -> Rust | UTF-8 JSON (PyO3) | 释放 GIL 同步 | PyErr (session_error) |
| Rust -> Harness | StepOutput JSON | 不可变返回 | 版本检查拦截旧内核 |
| Server -> TUI | 增量通知 + callback/call | 服务端推送 | 环形缓冲支持断线追帧 |

## 2. 正式启动链路与全双工传输管道

用户在终端敲下 agere 命令时，控制权并非直接进入 Python 代理循环，而是经历一次“Python 入口 -> Rust TUI 接管 -> Python App Server 孵化”的三段式接力。这种倒置结构让 Rust TUI 拥有完整的 TTY 原始模式控制权与零延迟渲染能力。

### 2.1 三段式进程孵化路径

1. 入口路由（agere CLI）：Python 入口解析命令行参数（如 -p、--trust、--output json、--resume），定位预编译或本地构建的 agere-tui 可执行文件，透传环境变量与参数后 exec/spawn 启动 TUI 进程。
2. 服务端孵化（agere-client/src/server.rs）：TUI 进程启动后，根据配置决定连接已运行的共享 Daemon（\_shared_server.py），或通过 child_env.rs 清理/注入环境变量后直接拉起子进程 agere-app-server（stdio 模式）。
3. 全双工 NDJSON 管道建立：TUI 持有子进程的 stdin（写通道）与 stdout（读通道），stderr 单独重定向到诊断日志缓冲区，防止 Python 侧的告警输出污染 JSON-RPC 帧流。

### 2.2 启动与传输层核心伪代码

```text
# 1. Python CLI 入口 -> 拉起 Rust TUI
def agere_cli_main(argv):
    tui_bin = locate_agere_tui_binary()
    env = prepare_runtime_env(os.environ)
    os.execvpe(tui_bin, [tui_bin, *argv], env)

# 2. Rust TUI (agere-client/src/server.rs) -> 拉起 App Server
async fn spawn_app_server(cfg: ServerConfig) -> Client {
    let env = child_env::build_sanitized_env(&cfg);
    let child = Command::new(cfg.server_cmd)
        .args(["--stdio"]).envs(env)
        .stdin(Stdio::piped()).stdout(Stdio::piped())
        .spawn()?;
    // 启动独立读写协程：
    // writer_task: 从 mpsc 通道取 JSON-RPC 帧 -> 序列化 + "\n" -> flush
    // reader_task: 逐行读 stdout -> 解析 JSON-RPC -> 按 id 匹配 PendingMap
    //              若无 id 则作为 Notification 推入事件通道
    //              若带 id 且含 method 则作为 ServerRequest(如 callback/call) 派发
    Client::from_stdio(child.stdin, child.stdout)
}
```

### 2.3 Headless 模式与 Interactive 模式的启动分叉

agere-tui 在 cli.rs 解析完参数后，根据是否携带 -p / --output 等非交互标记进入两条不同的驱动管线，但二者共用完全一致的 agere-client 与 agere-protocol（atp.rs）协议层：

| 维度 | Interactive TUI (event_loop.rs) | Headless CLI (headless_run.rs) |
| --- | --- | --- |
| 启动模块 | event_loop.rs::replay_startup + run | headless_startup.rs + headless_trust.rs |
| clientInfo.entrypoint | "tui"（交互式终端） | "programmatic"（程序化调用） |
| 默认禁用工具 | 无（交互式支持 ask_user_question 等） | disabledTools: \["ask_user_question", "cron"\] |
| 信任校验 | 弹窗提示或展示危险目录警告 | 检查 --trust 参数或 workspace/trust/status |
| 退出条件 | 用户主动退出或终端丢失 (is_terminal_loss) | turn/completed + session/subagents/wait 收敛后发 session/stop |

在 Interactive 模式下，为了消除冷启动白屏，event_loop.rs::replay_startup() 会先读取本地启动缓存（startup_cache）快速绘制骨架与历史工作目录（replay.rs::footer_cwd），随后在后台并行完成 initialize 与 session/start，待服务端就绪后再由 event_handler.rs::apply_ready() 无缝切换为实时数据。

### 2.4 启动环境变量隔离与协议帧边界防护

在 agere-client/src/child_env.rs 中，TUI 启动 agere-app-server 前会对环境变量做精确裁剪与注入：透传模型 API 密钥、代理配置与工作目录，同时隔离终端控制序列变量，确保子进程 stdout 绝对纯净——每一行都严格是合法的 UTF-8 JSON-RPC 2.0 帧。

| 通道 | 发送端控制 | 接收端与异常恢复 |
| --- | --- | --- |
| stdin (TUI->PY) | 单行 JSON + 换行 + flush | asyncio StreamReader 逐行解析；EPIPE 通知 UI |
| stdout (PY->TUI) | ProtocolWriter 串行加锁写出 | agere-client 按 atp.rs 反序列化；脏行告警不崩溃 |
| stderr (PY->TUI) | Python logging / traceback | 收集至 debug_console.rs，与协议通道物理隔离 |

## 3. TUI 客户端内核：事件循环、Store Reducer 与终端渲染

agere-tui 并非把服务端 JSON 直接打印到终端，而是采用类似 Elm/Redux 的单向数据流架构，将“状态演化（agere-tui-core）”与“终端绘制（agere-tui-ui）”严格解耦。

### 3.1 Store 单向状态机（agere-tui-core/src/store.rs）

所有外部输入——无论是用户的按键（KeyEvent）、粘贴突发（key_burst.rs / collapsed_pastes.rs）、窗口缩放，还是来自 Python 服务端的 session/updated、history/entryAdded、callback/call——都会被归一化为 Action 枚举，送入纯函数 reduce(store: &mut Store, action: Action) -> Vec<Effect>。

```text
// agere-tui-core/src/store.rs
pub fn reduce(store: &mut Store, action: Action) -> Vec<Effect> {
    let mut effects = Vec::new();
    match action {
        Action::SubmitPrompt(text) => {
            store.composer.clear();
            store.turn_queue_pending += 1;
            effects.push(Effect::SendRpc("turn/start", build_turn_params(text)));
        }
        Action::ServerNotification(notif) => {
            apply_session_patch(store, notif); // 合并 history / stats / status
            effects.push(Effect::ScheduleRender);
        }
        Action::ApprovalKey(decision) => {
            if let Some(cb) = store.approval.finish_active() {
                effects.push(Effect::ReplyCallback(cb.id, decision));
            }
        }
    }
    effects
}
```

### 3.2 主事件循环与背压排空（event_loop.rs::run）

event_loop.rs::run() 内部运行一个 tokio::select! 多路复用循环，同时监听终端输入流、服务端通知流、定时器（防抖与动画帧）以及后台工作通道（background_work.rs）。当服务端高频推送流式 Token 时，循环通过 notifications_parked 与 is_drained() 机制合并多帧 Patch 后再触发单次重绘，避免终端闪烁与 CPU 飙升。

| TUI 核心模块 | 关键方法 | 交互职责 |
| --- | --- | --- |
| event_loop.rs | run() / is_drained() / stop_session() | 异步多路复用、流式通知批处理、优雅停机 |
| event_handler.rs | apply_startup_event() / apply_ready() | 处理启动事件、同步 runtime/read、触发首条初始 Prompt |
| event_handler.rs | apply_runtime_value() / sync_session_log() | 同步模型、权限策略、上下文用量与本地会话日志 |
| chat_input.rs | 输入编辑 / slash 补全 / 历史回溯 | 处理 @文件引用、长粘贴折叠、草稿暂存 (composer_stash) |
| approval.rs | on_callback_call() / typing_debounce() | 排队管理反向审批回调，检测打字停顿后再弹出确认框 |
| renderer.rs | 增量布局与终端差分绘制 | 渲染 Markdown、代码 Diff、折叠工具卡片与底部状态栏 |

### 3.3 启动就绪后的事件衔接（event_handler.rs）

当 session/ready/wait 返回后，event_handler.rs::apply_ready() 会按序执行四项收尾动作：合并最终启动配置（apply_final_startup_config）、检查危险目录并决定是否展示警告（show_dangerous_directory_warning）、刷新启动遥测（flush_startup_telemetry），最后调用 process_initial_prompt() 自动提交命令行携带的初始问题。

### 3.4 输入合成、长粘贴折叠与多模态占位符管线

用户在终端中粘贴大段日志或拖入图片时，agere-tui 会经过专门的前端预处理管线：key_burst.rs 检测高频按键流识别粘贴，long_paste.rs 与 collapsed_pastes.rs 将超长文本折叠为紧凑芯片，image_placeholders.rs 与 inline_images.rs 管理图片引用，直到回车才展开组装为 turn/start 载荷。

```text
// agere-tui 输入合成与粘贴折叠管线伪代码
fn on_terminal_key(store: &mut Store, key: KeyEvent) -> Vec<Effect> {
    if key_burst::is_paste_burst(&key) {
        let paste_id = store.collapsed_pastes.record(key.text);
        store.composer.insert_placeholder(paste_id); // 显示 [Pasted 120 lines]
        return vec![Effect::ScheduleRender];
    }
    if key == Key::Enter && !store.completion_manager.is_open() {
        let expanded = store.collapsed_pastes.expand_all(&store.composer.text());
        return reduce(store, Action::SubmitPrompt(expanded));
    }
    store.composer.handle_edit_key(key)
}
```

## 4. 能力握手、工作区信任与 Rust 建会话（实测 #01–#14 帧）

进程管道建立后，TUI 不会立刻发送用户输入，而是严格按照协议完成 7 组请求-响应（共 14 帧，#01 至 #14）的冷启动握手，将客户端能力、工作区安全边界与 Rust 内核会话一次性对齐。

### 4.1 实测 #01–#14 帧完整因果链

| 帧号 | 方向 | JSON-RPC 方法 / ID | 因果触发与核心载荷 |
| --- | --- | --- | --- |
| #01 | TUI->PY | REQ id=1 initialize | 上报 clientInfo、callbackKinds(\[approval, user_input\]) 与 clientTools |
| #02 | PY->TUI | RES id=1 | 返回 serverInfo(agere-app-server 0.0.8)、protocolVersion=1、capabilities 开关表 |
| #03 | TUI->PY | NOTIF initialized | 确认握手完成，通知服务端可开始推送异步告警与通知 |
| #04 | TUI->PY | REQ id=2 session/start | 携带 cwd、trustWorkspace=true、headless=true、disabledTools、historyLimit=200 |
| #05 | PY->TUI | RES id=2 | 返回新会话 UUID、harness="unified"、turnQueue(maxItems=32) 与 25 项能力位 |
| #06 | PY->TUI | NOTIF warning | 服务端在后台扫描目录/配置时主动下发的非致命告警（如插件或配置提示） |
| #07 | TUI->PY | REQ id=3 session/ready/wait | 阻塞等待后台异步初始化（如 MCP 首轮发现、Skills 加载、Worktree 检查）收敛 |
| #08 | PY->TUI | RES id=3 | 返回会话就绪状态，解除前端输入阻塞 |
| #09 | TUI->PY | REQ id=4 workspace/trust/status | 查询当前 cwd 的信任状态与安全策略来源 |
| #10 | PY->TUI | RES id=4 | 确认当前目录已受信任，允许执行本地工具与项目级配置 |
| #11 | TUI->PY | REQ id=5 runtime/read | 拉取当前活跃模型、reasoningEffort、上下文窗口上限与审批策略 |
| #12 | PY->TUI | RES id=5 | 返回运行时快照，TUI 调用 apply_runtime_value() 更新底栏 |
| #13 | TUI->PY | REQ id=6 config/effective/read | 拉取合并后的生效配置（用户全局 + 项目局部 + CLI 覆盖） |
| #14 | PY->TUI | RES id=6 | 返回最终生效配置，触发 apply_final_startup_config() |

### 4.2 关键帧 #04 / #05 穿透 Python 到 Rust 的内部创建逻辑

当 Python App Server 收到 #04 session/start 后，协议路由层会创建一个 Session 实例，并穿透 Local Harness 调用 Rust 的 HarnessSession::create()，在内存中构造出真正的确定性会话对象。

```text
# agere/app_server/protocol.py -> SessionManager -> LocalHarness
async def handle_session_start(params):
    session_id = generate_uuid_v7()
    cfg = build_agent_config(params["agentConfig"])
    # 1. 初始化存储与工作区上下文
    store = SessionStorage.open(session_id, cfg.cwd)
    # 2. 穿透 PyO3 调用 Rust 内核构造确定性会话
    rust_cfg_json = serialize_core_config(cfg, mcp_tools=[], skills=[])
    rust_session = _native.HarnessSession.create(rust_cfg_json)
    # 3. 包装为 Python LocalHarnessRuntime，启动后台 MCP/Skills 发现任务
    runtime = LocalHarnessRuntime(session_id, rust_session, store, cfg)
    asyncio.create_task(runtime.warm_up_background_catalogs())
    # 4. 返回 public-session-state/v1 快照（即实测 #05 帧）
    return {"lastEventId": 0, "state": runtime.build_public_state()}
```

> **为什么需要独立的 #07 session/ready/wait？**：session/start 的设计目标是“秒级返回骨架”，让 TUI 立刻拿到 session.id 与 capabilities 并画出界面；而 MCP 工具发现、本地 Skills 目录扫描与插件重载可能耗时数百毫秒。通过将就绪等待拆成独立的 session/ready/wait，既不阻塞 UI 首屏渲染，又能保证在发送 #15 turn/start 之前工具目录已完整注入 Rust 内核。

### 4.3 实测帧 #01 与 #02 原始 JSON 载荷剖析

以下截取自本次本地实测 /tmp/wire_trace_full.jsonl 的真实握手载荷，展示了客户端能力声明与服务端返回的 11 项顶层协议开关：

```text
// 实测帧 #01 [TUI->PY]
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "initialize",
  "params": {
    "clientInfo": {
      "name": "agere_programmatic",
      "entrypoint": "programmatic",
      "version": "0.0.8",
      "title": "Agere programmatic CLI",
      "terminalEmulator": "unknown"
    },
    "capabilities": {
      "callbackKinds": [
        "approval",
        "user_input"
  // ...（其余字段已按结构摘要）
}
```

```text
// 实测帧 #02 [PY->TUI]
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "serverInfo": {
      "name": "agere-app-server",
      "version": "0.0.8"
    },
    "protocolVersion": 1,
    "processId": 13894,
    "branding": {
      "productName": "Agere",
      "shortName": "agere"
    },
    "capabilities": {
      "session": true,
  // ...（其余字段已按结构摘要）
}
```

### 4.4 实测帧 #04 会话启动参数剖析

在 #05 session/start 响应中，服务端一次性返回 25 个细粒度 capabilities 布尔位（如 supportsWorktrees、supportsHostSkills、supportsSmartApprove、supportsSessionFork、supportsGoals、supportsScheduledLoops），TUI 据此动态决定哪些斜杠命令与弹窗入口对当前会话可见。

```text
// 实测帧 #04 [TUI->PY]
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "session/start",
  "params": {
    "agentConfig": {
      "cwd": "/working_dir/c_d7afe8b08c9c4e33/repos/agere",
      "disabledTools": [
        "ask_user_question",
        "cron"
      ],
      "headless": true,
      "trustWorkspace": true
    },
    "historyLimit": 200
  }
}
```

## 5. 用户提交、Turn 入队、Steer/Interrupt 与并发控制（实测 #15–#22 帧）

握手与就绪完成后，用户输入（或 Headless 模式的 -p 参数）正式进入对话轮次（Turn）生命周期。从 #15 turn/start 发出到 #22 收到 turn/start 响应，仅仅几十毫秒内，服务端已连续推送了 6 条增量通知帧（#16 至 #21），充分体现了 Agere “先广播事件、再返回 RPC 确认”的响应式架构。

### 5.1 实测 #15–#22 帧逐帧因果链

| 帧号 | 方向 | 方法 / 类型 | 状态机内部动作 |
| --- | --- | --- | --- |
| #15 | TUI->PY | REQ id=7 turn/start | 提交 sessionId 与用户消息内容，请求开启新 Turn |
| #16 | PY->TUI | NOTIF session/updated | 会话状态从 idle 切换为 running，更新 updatedAt/bumpedAt |
| #17 | PY->TUI | NOTIF session/updated | 同步会话 preview 预览摘要与活跃 Turn 指针 |
| #18 | PY->TUI | NOTIF session/updated | 更新 turnQueue 队列计数与工作状态 |
| #19 | PY->TUI | NOTIF history/entryAdded | 向公共历史列表追加一条 role=user 的消息条目 |
| #20 | PY->TUI | NOTIF turn/started | 正式宣告 turnId 启动，TUI 渲染加载态与计时器 |
| #21 | PY->TUI | NOTIF session/statsUpdated | 下发本轮初始统计（上下文占用、轮次计数） |
| #22 | PY->TUI | RES id=7 | 返回 turn/start 成功确认（含 turnId），后台 Step 循环继续异步运行 |

### 5.2 Turn 队列、Steer 引导与 Interrupt 中断机制

在实测 #05 帧返回的能力位中，Agere 明确声明支持 turnQueue（maxItems: 32）、supportsQueuedMessageSteering 与 supportsQueuedMessageEditing。这意味着用户无需等待当前 Turn 结束即可继续输入：

* 排队（turnQueue）：当会话处于 running 状态时，新提交的 turn/start 会进入最多 32 项的 FIFO 队列，支持在排队期间被用户编辑或撤回。
* 中途引导（session/steer）：若用户希望立刻纠正正在执行的代理方向，TUI 发送引导请求，Python 运行时将其包装为 InputEvent::UserSteer 注入 Rust Core，在下一个 Step 边界直接插入当前上下文，无需中止整个 Turn。
* 强中断（session/interrupt）：用户按下中断键后，Python 层立即取消正在进行的 asyncio 任务（中断 LLM HTTP 流、向子进程发送 SIGTERM/SIGKILL、级联中断活跃子代理），并向 Rust Core 注入 Interrupt 事件，确保状态机干净收敛到 interrupted/idle 而非留下悬挂的工具调用。

```text
# agere/app_server/session.py — Turn 入口与异步驱动
async def handle_turn_start(session, params):
    if session.is_running():
        return session.turn_queue.enqueue(params) # 最多 32 条，支持编辑/重排
    turn_id = generate_turn_id()
    # 1. 向 Rust Core 注入用户输入事件，触发第一轮 Step 推进
    step_out = await session.runtime.submit_user_input(turn_id, params["input"])
    # 2. 立即把首轮事件（session/updated, history/entryAdded, turn/started）推送给 TUI
    await session.event_bus.emit_all(step_out.events)
    # 3. 后台挂载完整的 Step 驱动协程，不阻塞 #22 RES 返回
    session.active_task = asyncio.create_task(
        session.runtime.drive_until_idle(turn_id, step_out.actions)
    )
    return {"turnId": turn_id, "status": "started"}
```

### 5.3 实测帧 #15、#19 与 #20 载荷对照

对比这三帧可以直观看到 Agere 的“公共状态投影（public-session-state/v1）”设计：#15 提交原始输入，#19 立即下发带唯一条目 ID 的用户消息卡片，#20 宣告 turnId 启动。

```text
// 实测帧 #15 [TUI->PY]
{
  "jsonrpc": "2.0",
  "id": 7,
  "method": "turn/start",
  "params": {
    "idempotencyKey": null,
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "message": [
      {
        "type": "text",
        "text": "Say hello"
      }
    ],
    "injected": false,
    "clientUserMessageId": null,
    "autoTitle": null,
  // ...（其余字段已按结构摘要）
}
```

```text
// 实测帧 #19 [PY->TUI]
{
  "jsonrpc": "2.0",
  "method": "history/entryAdded",
  "params": {
    "eventId": 4,
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "emittedAt": 1798206847958,
    "turnId": "turn-eb608e31a19b4fd9091399211416b749",
    "entry": {
      "id": "user-turn-eb608e31a19b4fd9091399211416b749-1",
      "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
      "turnId": "turn-eb608e31a19b4fd9091399211416b749",
      "inputEntryId": null,
      "createdAt": 1798206847911,
      "updatedAt": 1798206847911,
      "generationStatus": "completed",
  // ...（其余字段已按结构摘要）
}
```

```text
// 实测帧 #20 [PY->TUI]
{
  "jsonrpc": "2.0",
  "method": "turn/started",
  "params": {
    "eventId": 5,
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "emittedAt": 1798206847966,
    "turn": {
      "id": "turn-eb608e31a19b4fd9091399211416b749",
      "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
      "status": "in_progress",
      "inputEntryId": "user-turn-eb608e31a19b4fd9091399211416b749-1",
      "startedAt": 1798206847911,
      "completedAt": null,
      "error": null,
      "stopReason": null,
  // ...（其余字段已按结构摘要）
}
```

## 6. PyO3 FFI 边界与 Rust HarnessSession 接口全景

Python 与 Rust 的全部交互都收敛在单一源码文件 repos/agere/harness/core/src/python_binding.rs 中。该文件向 Python 暴露了一个核心类 HarnessSession 以及近 20 个无状态工具函数，构成了整个 Agere 代理内核的“唯一真相源（Single Source of Truth）”。

### 6.1 HarnessSession 核心方法全景表

| Rust PyO3 方法 | 输入 / 输出 | 核心职责与 GIL 行为 |
| --- | --- | --- |
| create(config_json) | JSON -> HarnessSession | 校验配置并初始化全新确定性会话与内部核心状态 |
| restore(checkpoint_json, ...) | JSON -> HarnessSession | 从 Checkpoint V1 快照重建完整会话状态与历史游标 |
| apply(py, input_json) | JSON -> JSON (释放 GIL) | 核心步进入口：注入 InputEvent，返回 StepOutput(actions/events/wait) |
| inspect(py) | () -> JSON (释放 GIL) | 只读导出当前会话内部状态快照，供 runtime/read 与调试使用 |
| checkpoint(py) | () -> JSON (释放 GIL) | 序列化当前确定性状态为 Checkpoint V1 JSON 供持久化落盘 |
| pending_model_input(py) | () -> JSON | 读取等待发往 LLM 的最新模型输入上下文（含预算裁剪后消息） |
| export_conversation(py, ctx) | str -> JSON | 按指定上下文视图导出完整对话历史，用于会话总结或子代理继承 |
| rewind_conversation(py, cut) | str -> () | 将对话状态精确回退到指定检查点截断位置（支持 Rewind/Fork） |
| core_tool_names / offers_tool_discovery | () -> Vec<str> / bool | 查询内置核心工具清单与是否启用动态工具发现（Tool Discovery） |
| direct_tool_keys(config, ...) | JSON -> Vec<str> | 计算可直接暴露给模型的工具键集合，区分延迟发现工具 |
| close(py) / drop() | () -> () | 释放底层 SessionHandle 与关联的 V8 Isolate 资源 |

### 6.2 模块级无状态辅助函数（Rust 规则下沉）

除了会话状态机，python_binding.rs 还将权限语法解析、Hook 强校验、输出截断与后台进程提示词等高一致性逻辑下沉为纯 Rust 函数，避免 Python 与 Rust 出现双份规则漂移：

| 功能域 | 暴露的 PyO3 函数 | 解决的核心问题 |
| --- | --- | --- |
| 权限模式校验 | validate_permission_pattern / provided_tool_permission_decision | 统一解析工具权限通配符与命名空间，裁决 allow/deny/ask |
| Hook 强一致性 | provided_tool_hook_arguments_rejection / post_tool_call_result_inconsistency | 校验 PreTool Hook 改写后的参数合法性及 PostTool 结果一致性 |
| 工具失败与硬限 | skipped_tool_result / hook_failure_tool_result / hard_limited_tool_result | 生成标准化的跳过、Hook 失败或超大输出硬截断结果载荷 |
| Checkpoint 版本 | checkpoint_requires_newer_reader / saved_versions_of_bytes | 在反序列化前快速检测版本兼容性，防止旧版内核误读新版快照 |
| 后台进程引导 | process_tools_timeout_advice / process_tools_shell_guidance / background_advice | 根据当前 Shell 语法与超时状态生成标准化的模型引导文案 |
| 多模态预处理 | normalize_image | 在进入模型上下文前统一标准化图片格式与尺寸 |

```text
// harness/core/src/python_binding.rs 核心步进模式
#[pymethods]
impl HarnessSession {
    fn apply(&self, py: Python<'_>, input_json: &str) -> PyResult<String> {
        let handle = self.required_handle()?;
        let input: StepInput = decode_json(input_json, "step input")?;
        // 关键：释放 Python GIL，允许 asyncio 其他协程（如心跳、TUI 读帧）并发运行
        let output = py.allow_threads(|| core_apply(handle, input))
            .map_err(|e| session_error(py, e))?;
        encode_json(&output)
    }
}
```

### 6.3 为什么 PyO3 边界选择 JSON 字符串而非 PyDict 逐字段转换？

在 python_binding.rs 中，apply()、inspect()、checkpoint() 全部以 &str / String 交换 JSON，而不是用 PyO3 逐层构造 Python 对象，背后有三个关键工程权衡：

* 彻底脱离 GIL：serde_json 的编解码完全在 Rust 原生堆上完成，允许在 py.allow_threads(|| ...) 内释放 GIL，不阻塞 Python asyncio 事件循环。
* 协议与落盘同构：StepInput、StepOutput 与 Checkpoint V1 直接衍生 serde 序列化，抓包、测试夹具与崩溃快照共享同一套 JSON Schema。
* 零跨语言引用泄漏：不存在 Rust 结构体长期持有 PyObject 引用计数的问题，HarnessSession::close() 与 Drop 干净无循环引用。

## 7. Step Protocol 确定性状态机与 \_resolve_action() 7 路动作分发

Agere 整个代理运行时的心脏是 Step Protocol：Rust 内核绝不主动发起任何 I/O，它只接收 InputEvent，经过纯确定性计算后吐出一批待执行的 Action 与待广播的 Event；Python 侧的 \_runtime.py 负责并发执行这些 Action，并将结果封装为新的 InputEvent 喂回 Rust，如此往复直至 Wait 状态或 Turn 完成。

### 7.1 持久化重放屏障（Durability Replay Barrier）

在执行任何外部副作用（调用 LLM、写文件、起子进程、调 MCP 工具）之前，\_runtime.py::\_resolve_action() 会先查询本地 Durable Store（持久化动作账本）。如果当前 action_id 已记录为 durable.state in {"succeeded", "failed"}，运行时会直接返回已落盘的历史结果而跳过真实执行。这一屏障使 Agere 在进程崩溃重启后，能够安全地重放未完成步骤而绝不重复扣费或重复执行破坏性命令。

### 7.2 \_resolve_action() 7 路分发全景（\_runtime.py:4524–4760）

| 优先级 | 分支匹配条件 | 执行器 / 处理函数 | 核心语义 |
| --- | --- | --- | --- |
| 1 | durable.state in {succeeded, failed} | Durable Store 重放屏障 | 直接返回已持久化结果，确保严格一次（Exactly-Once）语义 |
| 2 | action 为已废弃内置工具 | 返回标准化废弃错误 | 兼容旧版 Checkpoint 重放，平滑向模型反馈替代工具 |
| 3 | subagent_controller.handles(action) | SubagentController | 处理 7 个内置子代理工具（spawn/send/wait/stop/list 等） |
| 4 | \_is_model_wait(action) | 模型等待 / 限流退避 | 处理速率限制重试间隔，期间保持可中断与状态可见 |
| 5 | action.kind 以 process.\* 开头 | \_resolve_process_action() | 结合 use_journal_reservation 管理后台常驻进程与输出读取 |
| 6 | recovering 状态 / self.sleep | \_recover() / 可取消休眠 | 处理崩溃后外部状态对齐或定时等待动作 |
| 7 | 其余标准持有动作 | \_execute_held_action() | 分派至 LLM SSE 推理、MCP 工具池、Hooks 校验、本地文件/Shell 执行 |

### 7.3 Step 驱动主循环伪代码

```text
# agere_local_harness/agere/_runtime.py
async def drive_until_idle(self, turn_id, initial_actions):
    pending_actions = list(initial_actions)
    while pending_actions:
        # 1. 并发调度本轮 Rust 下发的所有独立 Action（受并发信号量保护）
        tasks = [asyncio.create_task(self._resolve_action(a)) for a in pending_actions]
        # 2. 按完成顺序回收结果（支持流式早回注与中断取消）
        results = await asyncio.gather(*tasks)
        # 3. 依次将 ActionResult 注入 Rust Core，收集新产生的 Events 与下一批 Actions
        next_actions = []
        for res in results:
            step_out = self._apply_rust_input(res.to_step_input())
            await self._persist_checkpoint_if_needed()
            await self._broadcast_events(step_out.events)
            next_actions.extend(step_out.actions)
        pending_actions = next_actions

async def _resolve_action(self, action):
    # 分支 1：持久化重放屏障
    if (rec := self.durable_store.get(action.id)) and rec.state in {"succeeded", "failed"}:
        return rec.result
    # 分支 2-6：按优先级路由
    if self.subagent_controller.handles(action):
        res = await self.subagent_controller.execute(action)
    elif action.kind.startswith("process."):
        res = await self._resolve_process_action(action)
    elif self._is_model_wait(action):
        res = await self._wait_with_cancel(action.delay_ms)
    else:
        # 分支 7：LLM / MCP / Hooks / 本地工具
        res = await self._execute_held_action(action)
    self.durable_store.record(action.id, state="succeeded", result=res)
    return res
```

### 7.4 并发动作调度与取消传播（Cancellation Propagation）

当模型在同一轮并发发出多个独立工具调用时，Rust Core 在单次 StepOutput.actions 中一次性吐出全部 Action。Python 侧并发执行并回注；若期间收到 session/interrupt，未完成协程立即取消，已落盘结果保留在 Durable Store，未完成动作标记 canceled 回注状态机。

| 故障场景 | Durable Store 状态 | 恢复后重放行为 |
| --- | --- | --- |
| 动作发出前崩溃 | 无记录 | 重启后 Rust 重放该 Step，Python 正常首次执行 |
| 动作执行中被杀 | 仅存在预留标记 | 由 \_resynchronize_completion_action() 核对或重试 |
| 完成但未回注 | state == succeeded | 命中第 1 路屏障，直接复用结果绝不重复执行 |
| 报错并已落盘 | state == failed | 直接回注历史错误，保证重放路径 100% 一致 |

## 8. 流式 LLM 推理、增量 append Patch 与双向回调渲染（实测 #23–#33 帧）

当 \_execute_held_action() 收到 Rust 下发的 LLMCallAction 后，Python 异步 HTTP 客户端向模型端点（如 OpenAI Responses/Chat Completions SSE）发起流式请求，并将每一个增量分片转化为轻量级增量更新帧推送到 Rust TUI，形成丝滑的打字机流式体验。

### 8.1 实测 #23–#33 帧逐帧因果链（流式响应到 Turn 收敛）

| 帧号 | 方向 | JSON-RPC 通知类型 | 内部状态演进与 TUI 渲染行为 |
| --- | --- | --- | --- |
| #23 | PY->TUI | runtime/updated | 同步本轮实际选用的模型标识与上下文窗口参数 |
| #24 | PY->TUI | session/updated | 更新会话活跃时间戳与模型推理阶段标记 |
| #25 | PY->TUI | session/updated | 状态同步（准备写入首条助手输出槽位） |
| #26 | PY->TUI | history/entryAdded | 创建空的 assistant 消息占位条目（分配固定 entryId） |
| #27 | PY->TUI | session/statsUpdated | 推送首个 SSE chunk 到达后的首字延迟与输入 Token 统计 |
| #28 | PY->TUI | session/updated | 刷新会话预览文本（preview） |
| #29 | PY->TUI | history/entryUpdated | 携带增量 append Patch，将首批文本分片拼接到 assistant 条目 |
| #30 | PY->TUI | session/updated | 同步流式推进中的会话元数据 |
| #31 | PY->TUI | history/entryUpdated | 继续追加后续文本分片直至 SSE \[DONE\] 结束标记 |
| #32 | PY->TUI | session/statsUpdated | 推送本轮最终输出 Token 数、缓存命中与上下文占比 |
| #33 | PY->TUI | turn/completed | Rust Core 判定无后续工具动作，Turn 正式完结，会话回落 idle |

### 8.2 反向审批回调（callback/call）与防误触机制

如果模型在流式响应中发起了需要人工确认的工具调用（例如执行高危 Shell 命令或修改受保护路径），流程并不会结束在 #33，而是由 Python App Server 反向向 TUI 发起一条带 id 的 JSON-RPC 请求 callback/call，阻塞当前 Action 协程直到用户决策返回。

TUI 侧的 approval.rs 在处理 callback/call 时包含一项非常细致的工程设计——打字防抖（typing_debounce）：如果用户正忙着在底部输入框敲下一条消息，弹窗不会立刻抢占焦点导致误按回车放行高危命令，而是先入队等待（waiting_label），通过 typing_pause_deadline() 检测到用户停顿且 can_wake() 为真时，才调用 show_pending() 弹出审批框。

```text
// agere-tui/src/approval.rs — 反向审批回调处理与防误触逻辑
pub fn on_callback_call(app: &mut App, params: &Value) -> bool {
    let cb = parse_approval_callback(params);
    if app.approval.is_closed(&cb.id) { return false; }
    app.approval.enqueue(cb)?;
    // 若用户正在打字，暂不抢占焦点，等待 typing_debounce() 停顿到期后再唤醒
    if can_wake(app) {
        show_pending(app);
    }
    true
}

fn respond(app: &mut App, client: &Arc<Client>, decision: ApprovalDecisionType) {
    if let Some(cb) = app.approval.finish_active() {
        app.approval.remember_closed(&cb.id, &cb.tool_name);
        // 回发与服务端 callback/call 同 id 的 JSON-RPC Response
        client.reply_callback(cb.rpc_id, decision);
    }
}
```

### 8.3 实测帧 #26、#29 与 #33 流式增量载荷剖析

观察 #26（创建空助手条目）、#29（增量 append Patch）与 #33（turn/completed）三帧，可以看到服务端无需在每个 Token 到达时重传整段历史，显著降低了流式带宽开销：

```text
// 实测帧 #26 [PY->TUI]
{
  "jsonrpc": "2.0",
  "method": "history/entryAdded",
  "params": {
    "eventId": 9,
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "emittedAt": 1798206848002,
    "turnId": "turn-eb608e31a19b4fd9091399211416b749",
    "entry": {
      "id": "assistant-04c50b3f-910f-5315-aa3c-4237e0a2d54e",
      "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
      "turnId": "turn-eb608e31a19b4fd9091399211416b749",
      "inputEntryId": "user-turn-eb608e31a19b4fd9091399211416b749-1",
      "createdAt": 1798206847998,
      "updatedAt": 1798206847998,
      "generationStatus": "in_progress",
  // ...（其余字段已按结构摘要）
}
```

```text
// 实测帧 #29 [PY->TUI]
{
  "jsonrpc": "2.0",
  "method": "history/entryUpdated",
  "params": {
    "eventId": 12,
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "emittedAt": 1798206848008,
    "turnId": "turn-eb608e31a19b4fd9091399211416b749",
    "entryId": "assistant-04c50b3f-910f-5315-aa3c-4237e0a2d54e",
    "patch": [
      {
        "op": "replace",
        "path": "/updatedAt",
        "value": 1798206848003
      },
      {
  // ...（其余字段已按结构摘要）
}
```

```text
// 实测帧 #33 [PY->TUI]
{
  "jsonrpc": "2.0",
  "method": "turn/completed",
  "params": {
    "eventId": 16,
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "emittedAt": 1798206848026,
    "turn": {
      "id": "turn-eb608e31a19b4fd9091399211416b749",
      "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
      "status": "completed",
      "inputEntryId": "user-turn-eb608e31a19b4fd9091399211416b749-1",
      "startedAt": 1798206847911,
      "completedAt": 1798206848012,
      "error": null,
      "stopReason": null,
  // ...（其余字段已按结构摘要）
}
```

## 9. V8 编程式工具调用（Programmatic Tool Calling / Code Mode）

当任务需要循环读取数十个文件或批量串联多个工具时，传统“模型输出一次 tool_call -> 等待返回 -> 再思考一次”的往返会导致上下文爆炸与极高延迟。Agere 在 Rust 内核中直接嵌入了 V8 引擎（harness/core/src/core/features/programmatic_tool_calling/code_mode/v8.rs），允许模型输出一段受控 TypeScript/JavaScript 脚本，在单次沙箱执行中编排多次工具调用。

### 9.1 V8 Isolate 四重内存与时间护栏

| 安全护栏组件 | 源码实现机制 | 防御目标 |
| --- | --- | --- |
| ArrayBufferBudget | 自定义 v8::RustAllocatorVtable | 严格限制脚本分配的 ArrayBuffer 总字节数，防止堆外内存溢出 |
| HeapLimitMonitor | V8 NearHeapLimit 回调监控 | 监测 V8 堆接近上限时主动中止 Isolate，避免宿主进程 OOM |
| 禁用 Wasm 内存 | 启动参数 --wasm-max-mem-pages=0 | 彻底封堵通过 WebAssembly 绕过内存配额或执行未知字节码 |
| Watchdog 超时器 | 独立守护线程触发 terminate_execution | 防止死循环脚本无限期占用 Rust 步进线程 |

### 9.2 脚本内工具调用与 parent_call_id 关联机制

V8 沙箱内没有任何原生文件系统或网络 API，唯一暴露给脚本的宿主能力是受控的工具代理函数。脚本调用某个工具时，Rust 内核将其挂起并生成标准的 ToolCallAction，同时打上 parent_call_id 字段指向外层代码执行调用，交回 Python 侧按正常权限漏斗与 MCP/本地执行器运行，结果返回后再恢复脚本执行并最终汇总为 TypeScriptRunResult。

```text
// harness/core/src/core/features/programmatic_tool_calling/code_mode/v8.rs
fn execute_code_mode_script(script: &str, parent_call_id: &str) -> TypeScriptRunResult {
    let allocator = ArrayBufferBudget::new(MAX_ARRAY_BUFFER_BYTES);
    let mut isolate = v8::Isolate::new(params_with_allocator(allocator, "--wasm-max-mem-pages=0"));
    let _heap_guard = HeapLimitMonitor::attach(&mut isolate, MAX_HEAP_BYTES);
    let _watchdog = Watchdog::spawn(isolate.thread_safe_handle(), SCRIPT_TIMEOUT);

    // 绑定宿主桥接：JS 中 await tools.readFile(...) -> 产出带 parent_call_id 的子 Action
    bind_tool_bridge(&mut isolate, parent_call_id);
    match run_script_until_yield_or_done(&mut isolate, script) {
        RunState::YieldedToolCall(sub_action) => emit_child_action(sub_action, parent_call_id),
        RunState::Completed(stdout, value) => TypeScriptRunResult::ok(stdout, value),
        RunState::Terminated(reason) => TypeScriptRunResult::err(reason),
    }
}
```

### 9.3 V8 编程模式 vs 传统多轮工具调用对比

| 对比维度 | 传统单步 Tool Call | V8 Code Mode (v8.rs) |
| --- | --- | --- |
| LLM 往返 | 每次工具调用需推理往返 | 单次脚本可循环编排数十次调用 |
| 上下文占用 | 全量中间输出写入历史 | V8 内存过滤聚合，仅返回精炼结果 |
| 权限审计 | 单次工具过 6 层漏斗 | 每次子调用带 parent_call_id 过全漏斗 |
| 故障隔离 | 异常直接返回模型 | 内存/超时护栏中止并返回结构化错误 |

## 10. 6 点生命周期 Hooks、6 层权限漏斗与 Smart Approve

在真实工程落地中，团队既需要灵活挂载自定义拦截逻辑，又需要严密的安全边界。Agere 将“可编程 Hooks”与“六层权限漏斗”深度嵌入到 Python 运行时与 Rust 内核校验之间，且用户可通过 JSON-RPC 接口 hooks/list、hooks/save、hooks/delete 动态管理规则。

### 10.1 6 点生命周期 Hooks 与 Rust 强一致性校验

| Hook 挂载点 | Python 调度方法 (\_hook_runner.py) | 触发时机与可干预能力 |
| --- | --- | --- |
| PreAgent | run_pre_agent_hook() | Turn 开始进入代理循环前；可注入额外上下文或拒绝启动 |
| PostAgent | run_post_agent_hook() | Turn 即将收敛结束时；可触发审计日志或要求继续补充检查 |
| PreLlm | run_pre_llm_hook() | 发往模型请求前；可审查/脱敏提示词或修改模型参数 |
| PostLlm | run_post_llm_hook() | 收到模型完整响应后；可检查输出合规性或追加警示 |
| PreTool | run_pre_tool_hook() | 工具执行前；可改写工具参数、直接放行或阻断执行 |
| PostTool | run_post_tool_hook() | 工具返回后；可过滤敏感输出或注入补充提示 |

值得注意的是，PreTool Hook 改写参数或 PostTool Hook 改写结果后，Python 运行时并不会盲信，而是必须调用 Rust PyO3 函数 provided_tool_hook_arguments_rejection() 与 post_tool_call_result_inconsistency()（源码位于 core/hooks/invalid_arguments.rs 与 result_consistency.rs）做 Schema 与工具身份一致性核验，防止错误 Hook 破坏状态机不变量。

### 10.2 6 层权限漏斗与 Smart Approve 自动审批

```text
# agere_local_harness/agere/ — 6 层权限评估伪代码
async def authorize_tool_call(call, session):
    # L1 静态策略：调用 Rust provided_tool_permission_decision 匹配 allow/deny/ask
    decision = _native.provided_tool_permission_decision(session.policy_json, call.json)
    if decision in ("allow", "deny"): return decision
    # L2 受保护路径检查（.git/config、密钥目录、工作区外路径）
    if _protected_paths.is_blocked(call.target_paths):
        return await request_user_approval(call, reason="protected_path")
    # L3 会话内记忆授权（用户此前选择“本次会话始终允许此类操作”）
    if _remembered_approvals.matches(session.id, call):
        return "allow"
    # L4 操作系统沙箱检查（若命令在沙箱内完全隔离且无高危提权，可降级风险）
    if _sandbox.can_run_safely_isolated(call):
        return "allow_sandboxed"
    # L5 Smart Approve：调用轻量分类器评估只读/低风险意图
    if session.capabilities.smart_approve:
        verdict = await _smart_approve.classify_tool_call(call, session.context)
        if verdict == "safe_auto_approve": return "allow"
    # L6 兜底：通过反向 RPC callback/call 弹窗交由人类最终拍板
    return await request_user_approval(call, reason="policy_ask")
```

### 10.3 Hooks 外部进程通信契约与退出码语义

\_hook_runner.py 通过子进程 stdin 传入标准化 JSON 上下文，并解析 stdout 决策与退出码：

| 退出码 / 决策 | 运行时语义 | 后续状态机走向 |
| --- | --- | --- |
| exit 0 + allow | 放行不改载荷 | 继续进入下一层权限或工具执行 |
| exit 0 + updatedArgs | 改写工具参数 | 经 Rust provided_tool_hook_arguments_rejection() 校验 |
| exit 0 + block/deny | 业务拦截 | 跳过执行，调用 skipped_tool_result() 反馈原因 |
| 非 0 / 超时 / 脏 JSON | Hook 异常 | 调用 hook_failure_tool_result() 保护主循环 |

## 11. 后台进程管理、大输出卸载与上下文压缩

长时间编码代理经常面临三大资源瓶颈：开发服务器/测试监听等常驻进程阻塞主循环、单次命令输出数十万字符撑爆上下文窗口、以及多轮长对话触及模型上下文上限。Agere 通过三套协同子系统彻底解决了这些问题。

### 11.1 后台进程与日志预留（Background Processes）

在 \_resolve_action() 第 5 路分支中，所有 process.\* 动作（启动、轮询输出、发送 stdin、停止）由 \_process_actions.py 接管。为了保证崩溃恢复时不重复拉起孤儿进程，启动前会通过 use_journal_reservation 在持久化日志中先占位再 fork 进程；同时 App Server 暴露 session/backgroundProcess/output 与 session/backgroundProcess/stop 供 TUI 面板实时查看与手动终止。当命令超时时，Python 调用 Rust 的 process_tools_timeout_advice() 与 background_advice() 引导模型转为后台运行。

### 11.2 大输出卸载（Large Output Offloading）

任何工具（Shell、MCP、文件读取）返回超大文本时，Python 侧先调用 Rust 的 hard_limited_tool_result(tool, result_json) 判断是否越过硬性阈值。一旦超限，\_saved_outputs.py 将完整原始输出落盘至会话专用目录，仅将头尾预览切片与文件路径指针回注给模型，模型可按需使用分页/正则工具局部检索，避免单次输出耗尽整个上下文窗口。

### 11.3 上下文预算与自动压缩（Compaction）

Rust 内核中的 model_input_budget.rs 在每次构建模型请求前都会动态核算历史消息、工具定义与系统提示词的 Token 占用。当占用跨过阈值（或用户手动触发 session/compact）时，core/features/compaction/ 状态机不会直接丢弃历史，而是下发一条特殊动作 RustLLMCallAction(purpose="compaction")，驱动 Python 调用模型生成结构化摘要，再由 Rust 内核原子化地将旧轮次替换为压缩摘要节点。

```text
// harness/core/src/core/features/compaction/ + model_input_budget.rs
fn prepare_model_turn(state: &mut CoreState) -> StepOutput {
    let usage = model_input_budget::estimate(&state.history, &state.tools);
    if usage.exceeds_compaction_threshold() && !state.compaction_in_flight {
        state.compaction_in_flight = true;
        // 下发 purpose="compaction" 的专用 LLM 动作，复用同一套 Step Protocol
        return StepOutput::action(RustLLMCallAction {
            purpose: "compaction",
            messages: select_compactable_window(&state.history),
        });
    }
    StepOutput::action(RustLLMCallAction { purpose: "turn", messages: state.active_window() })
}
```

### 11.4 后台进程与大输出协同工作流伪代码

```text
# _process_actions.py + _saved_outputs.py 协同伪代码
async def _resolve_process_action(self, action):
    if action.kind == "process.start":
        with self.use_journal_reservation(action.id) as resv:
            proc = await spawn_pty_or_pipe_process(action.cmd, cwd=self.cwd)
            resv.commit(pid=proc.pid, proc_id=proc.id)
            return {"processId": proc.id, "status": "running"}
    elif action.kind == "process.read_output":
        raw = self.proc_manager.drain_ring_buffer(action.process_id)
        limited = _native.hard_limited_tool_result("process.read_output", raw)
        if limited is not None:
            path = self.saved_outputs.write(action.id, raw)
            return attach_saved_path(limited, path)
        return raw
```

## 12. Rust 内核三条自愈回路（Output Limit / Text Tool Call / Repeated Failure）

真实生产环境中的大模型经常出现三类非确定性故障：生成超长代码时被 max_tokens 硬截断、把本该结构化发起的工具调用误写成纯文本 Markdown 代码块、或者陷入同一条报错命令的死循环。Agere 没有把这些容错逻辑散落在 Python 业务代码里，而是全部沉淀为 Rust 内核里的三条确定性自愈回路。

### 12.1 三条自愈回路触发条件与策略对比

| 自愈模块 (harness/core) | 触发信号 | 内核自愈动作 | 熔断上限保护 |
| --- | --- | --- | --- |
| output_limit_recovery.rs | LLM stop_reason == max_tokens | 自动保留已生成片段并注入续写引导，触发下一轮续生成 | 受最大连续续写次数约束，超限后向用户返回截断说明 |
| text_tool_call_recovery.rs | 模型未发 tool_call 但正文中出现伪工具调用语法 | 拦截该轮输出不直接结束 Turn，注入纠偏提示要求使用正式工具协议 | 仅允许有限次纠偏重试，防止模型持续输出类似文本导致死循环 |
| repeated_tool_failure.rs | 同一工具/相似参数连续多次返回失败 | 在工具结果后附加策略降级提示，强制模型反思并切换排查思路 | 达到连续失败熔断阈值后中止自动重试，交还控制权给用户 |

### 12.2 自愈回路嵌入 Turn 状态机伪代码

```text
// harness/core/src/core/turn/ — 模型响应回收后的三层自愈判定
fn on_llm_response(state: &mut CoreState, resp: LlmResponse) -> StepOutput {
    if resp.stop_reason == StopReason::MaxTokens {
        if let Some(cont_action) = output_limit_recovery::try_continue(state, &resp) {
            return StepOutput::action(cont_action);
        }
    }
    if resp.tool_calls.is_empty() && text_tool_call_recovery::looks_like_text_call(&resp.text) {
        if let Some(retry_action) = text_tool_call_recovery::build_correction(state) {
            return StepOutput::action(retry_action);
        }
    }
    if !resp.tool_calls.is_empty() {
        return dispatch_tool_calls(state, resp.tool_calls);
    }
    // 工具结果回收时同理调用 repeated_tool_failure::check_and_annotate(state, tool_result)
    StepOutput::complete_turn(resp)
}
```

### 12.3 三条自愈回路的交互边界与可观测性

三条自愈回路触发时都会通过标准 Event 同步到 Python App Server 与 TUI，用户始终可见代理正在自动续写、纠偏或策略降级；一旦达到最大重试预算，Rust 内核立即熔断并输出结构化诊断，将决策权交还给人类。

## 13. 子代理（Subagents）会话树编排与回流（实测 #34–#43 帧）

面对需要并行探索多模块源码或隔离执行子任务的复杂目标，Agere 内置了完整的父子会话树编排体系。Rust 内核（features/subagents/tools.rs）定义了 7 个原生子代理工具契约，Python 侧的 SubagentController（\_subagents/\_controller.py）则负责真实子会话的生命周期管理、邮箱投递与背压控制。

### 13.1 四态生命周期与可靠性原语

* ReservedChild -> RunningChild：父代理调用子代理创建工具后，控制器先原子预留 childSessionId 并写入 SubagentOperationReceipt 持久化回执（保障崩溃重放时不重复孵化双胞胎子代理），再拉起独立 HarnessSession 协程进入 RunningChild。
* IdleChild -> ChildTombstone：子代理完成当前任务后并非立刻销毁，而是进入 IdleChild 保留完整上下文以便父代理二次追问；只有显式关闭或父会话结束时才转为 ChildTombstone 墓碑状态。
* ParentInputFullError 背压保护：当多个并发子代理同时向父会话回传结果导致父输入队列满载时，子代理不会丢弃消息，而是捕获 ParentInputFullError 后按退避策略重试投递。

### 13.2 实测 #34–#43 帧：Turn 收敛后的子代理排空与优雅停机

在本地实测抓取的 43 帧中，#33 turn/completed 之后 TUI 并未立刻退出，而是连续发起了 5 组收尾请求（#34 至 #43），确保所有潜在子代理全部收敛且历史与运行时统计完整落盘后，才发送最终的 #42 session/stop。

| 帧号 | 方向 | JSON-RPC 方法 | 收尾阶段职责 |
| --- | --- | --- | --- |
| #34–#35 | TUI<->PY | id=8 session/subagents/wait | 等待所有活跃子代理进入终态或空闲（SessionApiSubagents 处理） |
| #36–#37 | TUI<->PY | id=9 session/history/list | 拉取最终完整规范化历史记录，供 --output json 汇总输出 |
| #38–#39 | TUI<->PY | id=10 runtime/read | 同步最终模型用量、上下文统计与运行时元数据 |
| #40–#41 | TUI<->PY | id=11 session/subagents/read | 拉取子代理树最终状态快照与产出摘要 |
| #42–#43 | TUI<->PY | id=12 session/stop | 触发优雅停机：清理 MCP 池、落盘最终 Checkpoint 并关闭 Rust Handle |

```text
# agere_local_harness/agere/_subagents/_controller.py
async def execute(self, action):
    if action.tool == "spawn_subagent":
        child_id = self.reserve_child(action.id) # ReservedChild + OperationReceipt
        child_rt = await self.start_child_runtime(child_id, action.args)
        self.children[child_id] = RunningChild(child_rt)
        asyncio.create_task(self._watch_child_completion(child_id))
        return {"childSessionId": child_id, "status": "running"}
    elif action.tool == "send_to_subagent":
        return await self._deliver_with_backpressure(action.child_id, action.message)
    elif action.tool == "stop_subagent":
        return await self._interrupt_and_tombstone(action.child_id)
```

### 13.3 实测帧 #34、#40 与 #42 载荷实录

以下截取自实测抓包末尾的真实帧，展示了 TUI 在主 Turn 完成后如何依次同步子代理队列并优雅关闭会话：

```text
// 实测帧 #34 [TUI->PY]
{
  "jsonrpc": "2.0",
  "id": 8,
  "method": "session/subagents/wait",
  "params": {
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "timeoutMs": 60000
  }
}
```

```text
// 实测帧 #40 [TUI->PY]
{
  "jsonrpc": "2.0",
  "id": 11,
  "method": "session/subagents/read",
  "params": {
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1",
    "timeoutMs": 8989
  }
}
```

```text
// 实测帧 #42 [TUI->PY]
{
  "jsonrpc": "2.0",
  "id": 12,
  "method": "session/stop",
  "params": {
    "sessionId": "7533263c-a7ce-6df0-6094-1491094453d1"
  }
}
```

## 14. MCP 协议全链路：发现、能力推送、池化执行与 OAuth/Sampling

Agere 将 Model Context Protocol（MCP）作为一等公民接入整个架构：App Server 暴露完整的目录管理 RPC（mcp/read、mcp/refresh、mcp/toggle、mcp/add、mcp/login、mcp/logout），Local Harness 负责连接池、鉴权与工具执行，而 Rust 内核则通过快照同步感知动态增减的外部工具。

### 14.1 发现去重（MCPDiscoveryFlights）与快照推送至 Rust

多个会话或高频刷新同时触发 MCP 服务发现时，MCPDiscoveryFlights 会对同一 MCP Server 的探测请求进行在途合并（Single-Flight 去重）；若外部服务暂时不可达，则按指数退避策略重试（最大退避间隔 300.0s），避免雪崩式重连。发现成功后，MCPRuntime 通过 push_snapshot_to_core()（或在会话忙碌时通过 publish_deferred_snapshot() 延迟提交）将最新工具 Schema 注入 Rust Core，使其在下一轮模型推理中立即可见。

### 14.2 双传输执行池、OAuth PKCE 与反向 Sampling

| MCP 子模块 | 核心方法 / 接口 | 工作机制 |
| --- | --- | --- |
| 本地 stdio 池 | MCPStdioPool | 按配置键复用长驻 MCP 子进程，检测管道断开时自动重建并重做初始化握手 |
| 远程 HTTP 传输 | \_call_http() + \_run_authorized() | 支持 SSE / Streamable HTTP，遇 401 时自动刷新 Token 或触发 OAuth PKCE |
| OAuth 浏览器授权 | mcp/login -> 推送 mcp/authUrl | 服务端生成授权链接下发 TUI 引导用户登录，本地回调接收凭证后重放原请求 |
| 反向采样 | \_mcp_sampling.py | 当 MCP Server 反向请求宿主模型推理（sampling/createMessage）时，借用当前会话权限与模型完成采样 |
| MCP Apps | call_server_tool | 支持交互式 MCP 应用资源渲染与工具回调用，打通富 UI 工具流 |

```text
# agere_local_harness/agere/_mcp/ — 工具执行与鉴权重试伪代码
async def execute_mcp_tool(self, server_name, tool_name, args):
    server = self.catalog.get(server_name)
    if server.transport == "stdio":
        conn = await self.stdio_pool.acquire(server)
        return await conn.call_tool(tool_name, args)
    else:
        # HTTP / Streamable HTTP 自动包装 OAuth 鉴权重试
        return await self._run_authorized(
            server,
            lambda token: self._call_http(server.url, tool_name, args, bearer=token),
            on_auth_required=lambda url: self.event_bus.emit("mcp/authUrl", {"url": url}),
        )
```

### 14.3 MCP 完整 RPC 生命周期

| RPC / 事件 | 方向 | 核心动作与状态影响 |
| --- | --- | --- |
| mcp/read | TUI->PY | 读取所有 MCP 连接状态、已发现工具数与报错 |
| mcp/refresh | TUI->PY | 绕过退避计时器，经 DiscoveryFlights 强制重探 |
| mcp/toggle | TUI->PY | 动态启用/禁用指定服务器，更新 Rust 工具集 |
| mcp/add | TUI->PY | 热注册新 stdio/HTTP MCP 配置并启动首轮探测 |
| mcp/login\|logout | TUI->PY | 发起 OAuth PKCE 登录或吊销本地令牌 |
| mcp/authUrl | PY->TUI | 推送浏览器授权链接引导用户完成登录 |

## 15. Skills、Plugins 与动态工具发现（Tool Discovery）

当用户同时挂载了数十个 MCP 服务器、大量本地 Skills 与第三方插件时，如果把所有工具定义和技能说明书一股脑塞进 System Prompt，不仅会消耗数万 Token，还会显著降低模型的工具选择准确率。Agere 用“热监听 Skills + 插件重载 + 延迟工具发现”三件套解决了上下文膨胀问题。

### 15.1 Skills 本地热监听与插件生命周期

* 本地技能控制器（\_local_skills_controller.py + \_skill_watch.py）：启动时扫描用户全局与项目局部 Skills 目录，仅将轻量级名称与描述目录注入 Rust Core（core/features/skills）；同时通过 \_skill_watch.py 监听文件系统变更，用户在编辑 SKILL.md 后无需重启会话即可实时生效。
* 插件热重载（plugins/read、plugin/reload）：App Server 暴露插件查询与重载 RPC，允许在不中断当前对话的情况下重新加载插件贡献的工具、Hooks 与斜杠命令。

### 15.2 动态工具发现（core/features/tool_discovery）

Rust 内核通过 HarnessSession::offers_tool_discovery() 与 direct_tool_keys() 将工具分为两类：高频核心工具直接随每轮模型请求下发完整 JSON Schema；而长尾 MCP 工具或插件工具则被折叠为可检索目录，直到模型显式调用工具发现原语按需展开，再在后续轮次中激活其完整 Schema。

```text
// harness/core/src/core/features/tool_discovery + python_binding.rs
fn build_turn_tool_schemas(session: &CoreState) -> Vec<ToolSchema> {
    let direct_keys = session.direct_tool_keys(); // 高频核心工具 + 已展开工具
    let mut schemas = select_schemas_by_keys(&session.catalog, &direct_keys);
    if session.offers_tool_discovery() {
        // 仅附加一个轻量级 discover_tools 入口，延迟暴露其余长尾 MCP/插件工具
        schemas.push(discover_tools_schema(session.hidden_tool_index()));
    }
    schemas
}
```

### 15.3 Skills 文件热更新与延迟工具发现联动伪代码

```text
# _skill_watch.py + _local_skills_controller.py 热更新联动
async def on_skill_file_changed(self, path):
    parsed = parse_skill_markdown(path)
    self.catalog.upsert(parsed)
    await self.runtime.publish_deferred_skill_snapshot(self.catalog.summary())
    await self.event_bus.emit("runtime/updated", {"skillsRevision": self.catalog.rev})
```

## 16. Checkpoint V1、崩溃恢复、Fork/Worktree、共享 Daemon 与全景映射总表

在单次对话之外，Agere 还构建了完整的会话持久化、安全实验隔离与多端协作底座，使一个代理会话可以跨进程存活、无损分叉、在独立 Git 工作树中试错，并被多个 TUI 或 IDE 客户端同时连接。

### 16.1 Checkpoint V1、崩溃恢复与 Fork / Worktree

| 子系统 | 核心源码文件 | 交互与持久化机制 |
| --- | --- | --- |
| Checkpoint V1 | core/checkpoint/v1/ + \_storage.py | 每个 Step 原子写入版本化状态快照；加载前调用 checkpoint_requires_newer_reader 检查兼容性 |
| 完成态重同步 | \_resynchronize_completion_action() | 进程异常崩溃重启后，比对 Durable Store 与 Rust 状态游标，自动补齐已执行完但未回注的动作 |
| 会话分叉/回退 | \_fork.py + rewind_conversation() | 基于指定历史节点克隆全新会话分支或精确回退状态机，支持多方案并行对比 |
| Git Worktree 隔离 | \_enter_worktree.py / \_worktree_session.py | 一键为代理创建独立 Git Worktree 分支目录执行高风险重构，验证通过后再合并回主工作区 |

### 16.2 共享 Daemon 多路复用与高层工作流编排

在共享 Daemon 模式下，\_shared_server.py::listen() 监听本地套接字，由 multiplex.py 维护多客户端连接路由，并通过 \_session_ownership.py 仲裁当前谁拥有写权限与审批弹窗所有权。为解决客户端短时断线丢帧问题，\_event_replay_buffer.py 为每个会话维护带单调递增 eventId 的环形事件缓冲，客户端重连时携带 lastEventId 调用 events/read 即可无损追平状态。在此之上，App Server 还提供 goal/*（\_goal_engine.py 长周期目标引擎）、loops/*（\_cron.py 定时循环任务）与 review/\*（代码审查编排）三组高层 RPC。

### 16.3 全链路核心协议与源码方法全景映射总表

| 阶段 / 能力域 | JSON-RPC 2.0 协议方法 | Python / Rust 核心落地方法 |
| --- | --- | --- |
| 握手与就绪 | initialize / session/start / session/ready/wait | server.rs -> SessionManager -> HarnessSession::create |
| 配置与信任 | workspace/trust/status / runtime/read / config/effective/read | event_handler.rs::apply_ready -> apply_runtime_value |
| 轮次与流式 | turn/start -> history/entryAdded\|Updated -> turn/completed | \_runtime.py::drive_until_idle -> HarnessSession::apply |
| 交互与控制 | session/steer / session/interrupt / callback/call | approval.rs::on_callback_call / typing_debounce / respond |
| V8 编程工具 | 内部 Code Mode ToolAction (parent_call_id) | code_mode/v8.rs (ArrayBufferBudget / HeapLimitMonitor) |
| Hooks 与权限 | hooks/list\|save\|delete / callback/call | \_hook_runner.py + provided_tool_permission_decision + \_smart_approve.py |
| 后台与压缩 | session/backgroundProcess/output\|stop / session/compact | \_process_actions.py + compaction/ + \_saved_outputs.py |
| 子代理编排 | session/subagents/wait\|read\|interrupt | SubagentController (Reserved/Running/Idle/Tombstone) |
| MCP 与扩展 | mcp/read\|refresh\|login / mcp/authUrl / plugins/read | MCPDiscoveryFlights + MCPStdioPool + \_local_skills_controller.py |
| 持久与多路 | events/read / session/fork / goal/\* / loops/\* / review/\* | \_storage.py + \_shared_server.py + \_event_replay_buffer.py |

### 16.4 断线重连事件重放（events/read）伪代码

```text
# _event_replay_buffer.py + _session_ownership.py
async def handle_events_read(client, params):
    missed, truncated = replay_buffer.read_since(params["sessionId"], params["lastEventId"])
    if truncated:
        return {"mode": "full_snapshot", "state": get_session(params["sessionId"]).build_public_state()}
    return {"mode": "delta", "events": missed}
```
