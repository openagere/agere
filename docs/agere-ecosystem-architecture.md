# Agere 生态全景架构与模块交互指南

> **文档版本基准**：`agere v0.1.0` / `agere-tui v0.1.0`（含 `agy-plugin v0.2.0` 宿主托管 ACP 绑定）
>
> 覆盖仓库：`D:\Github\agere-tui`（Rust 终端客户端）、`D:\Github\agere`（Python App Server / Local Runtime / Rust Unified Harness Core）、`D:\Github\agy-plugin`（声明式 AGY ACP 插件）。
>
> 阅读顺序：**术语与边界速查 → 第一层：宏观全景图 → 第二层：6 大模块内部细化 → 第三层：端到端核心逻辑与异常恢复 → 第四层：工程门禁与源码导航**。
>
> 配套专题文档：[文档总导航](README.md) · [插件与技能系统](plugins-and-skills.md) · [审批与安全边界](approvals-and-security.md) · [ACP 子代理执行与交接](acp-children.md) · [Harness 源码导读](harness-guide/README.md)

---

## 0. 核心术语与双轨对照速查

在进入架构图之前，先明确四个容易混淆的边界概念：

| 概念 | 含义与定位 |
| :--- | :--- |
| **4 条协议总线** | **ATP**（Client ↔ App Server，JSON-RPC 2.0）；**Session API**（App Server ↔ Runtime，进程内类型化契约）；**Step Protocol v1**（Python Runtime ↔ Rust Harness Core，PyO3 FFI）；**ACP**（App Server ↔ 外部 `agy acp` 进程，stdio JSON-RPC） |
| **客户端两轨并行** | `agere-tui` 当前默认走 **Legacy 轨**（`app.rs` + `event_handler.rs` + `ui/*`）；目标白标内核为 **Rust Core 轨**（`agere-tui-core` 的 `Store/reduce/Effect` + `agere-tui-ui` 的无状态 `Renderer`） |
| **Runtime 双路径** | App Server 经 Session API（ADR 0020）支持 `local`（默认 `agere_local_harness`）与 `target` 两种运行时，创建会话时写入 `meta.json` 持久化锁定 |
| **AGY 插件三代形态** | **v0.2.0 现役版**（纯声明式 `agy.toml`，由宿主 `_acp_children` 全托管）；**v1 遗留版**（`route.py`/`planner.py`/`state.py`，`install.py` 已排除）；**v2 提案**（`docs/agy-v2-design.md`，stdio MCP + 本地取证脱敏外发） |

---

## 第一层：系统宏观全景图（大模块与模块间交互）

本层刻意隐藏内部文件名，只保留 **6 个粗粒度大模块** 与它们之间的 **协议和核心数据流向**，便于快速建立全局心智模型。

```mermaid
flowchart TB
  User["终端用户"]

  subgraph L1["Layer 1：客户端层（agere-tui）"]
    TUI["1. TUI 客户端<br/>终端渲染 / 本地交互态 / ATP 通信"]
  end

  subgraph L2["Layer 2：宿主中枢层（agere/app_server）"]
    AS["2. App Server 会话中枢<br/>多端共享 / 会话与队列真值 / 产品能力"]
    EXT["3. 扩展管理体系<br/>Plugins 插件 / Skills 技能"]
    GATE["4. 审批与安全网关<br/>规则 / 记忆授权 / Smart Approve / Git 基线"]
    ACP["6A. ACP 子代理编排器<br/>_acp_children 托管工作流"]
  end

  subgraph L3["Layer 3 & 4：执行引擎层（agere_local_harness + harness/core）"]
    RT["5A. Python Local Runtime<br/>副作用执行（LLM / 工具 / 沙箱 / Hooks / MCP / 存储）"]
    HC["5B. Rust Harness Core<br/>纯确定性状态机与 Action 规划内核"]
  end

  subgraph L4["外部代理插件（agy-plugin）"]
    AGY["6B. AGY 声明式插件 & 只读 ACP 进程<br/>agy.toml + agy acp --sandbox"]
  end

  User <-->|"键鼠输入 / 60fps 终端画面"| TUI
  TUI <-->|"ATP (JSON-RPC 2.0)<br/>请求 / 流式通知 / 反向审批 callback"| AS

  AS <-->|"命令菜单 / 技能目录 / 扩展挂载"| EXT
  AS <-->|"权限裁决 / 记忆授权 / Git 快照"| GATE
  EXT -->|"Execution Binding 路由 /agy"| ACP
  ACP <-->|"ACP 只读门禁 & Git 交接基线"| GATE
  ACP <-->|"主会话进度 + 子会话镜像"| AS

  AS <-->|"Session API<br/>类型化会话控制与事件流"| RT
  GATE <-->|"ApprovalCallback<br/>仅回传 allow once / deny"| RT
  EXT -.->|"注入 Hooks / MCP / Skill 正文"| RT

  RT <-->|"PyO3 Step Protocol v1<br/>喂入事件 → 返回 Action 计划"| HC
  EXT -.->|"扫描发现与 revision 校验"| AGY
  ACP <-->|"ACP (stdio JSON-RPC)<br/>只读任务 / 权限请求 / 流式输出"| AGY
```

### 四层所有权红线（ADR 0002）与模块交互总表

| 交互链路 | 通信协议 / 机制 | 传递的核心内容 | 不可逾越的架构红线 |
| :--- | :--- | :--- | :--- |
| **TUI ↔ App Server** | ATP（JSON-RPC 2.0 / NDJSON） | 向下：用户输入、斜杠命令、审批决策；向上：流式历史增量、状态快照、反向 `callback/call` | TUI 为瘦客户端，不持有会话真值、不算 Token、不直连 LLM、不做安全裁决 |
| **App Server ↔ Local Runtime** | Session API（ADR 0020） | 向下：回合输入、取消信号、一次性审批结果；向上：事件流、工具活动、外部子会话记录 | 屏蔽 `local`/`target` 差异；App Server 不绕过 API 读私有日志；Runtime 不自持会话级永久授权 |
| **Local Runtime ↔ Rust Harness Core** | PyO3 FFI `step_protocol` v1 | 向下：`HarnessInput`（用户/模型/工具/Hook/审批结果）；向上：`Action` 计划与有序 `Observation` | Rust Core 纯确定性无 I/O；Python Runtime 承接全部网络、进程、沙箱与存储副作用 |
| **App Server ↔ `agy-plugin` / `agy acp`** | 声明发现 + ACP（stdio JSON-RPC） | 发现期：读取 `agy.toml` 计算 `revision`；运行期：只读任务、流式思考与工具调用、权限请求、JSON 复审 | 插件不自起进程；宿主强制白名单环境变量、工作区只读模式与一次性权限选项 |

---

## 第二层：6 大模块内部细化交互

### 模块 1：`agere-tui` 客户端内部交互（外壳循环 + 双轨状态 + ATP 底座）

```mermaid
flowchart LR
  subgraph Shell["外壳与事件循环（crates/agere-tui）"]
    Boot["启动编排 startup/*<br/>5级目标解析 + 首帧缓存"]
    Input["输入路由<br/>terminal_read → 焦点栈 → commands/plugins"]
    Loop["稳态循环 event_loop/steady<br/>biased select! + 双时钟 + work + replay_fence"]
  end

  subgraph DualTrack["状态与渲染（两轨并行）"]
    subgraph Legacy["现役默认轨（Legacy App）"]
      EH["event_handler + resync"]
      App["app.rs + transcript/* + subagents/*"]
      UI90["ui/*（约90渲染模块）"]
      EH --> App --> UI90
    end
    subgraph CoreTrack["目标纯内核轨（Core + UI）"]
      Red["agere-tui-core<br/>Action → reduce(&mut Store) → Vec(Effect)"]
      Rend["agere-tui-ui<br/>Renderer(&Store) → HitMap"]
      Red <-->|"Store / SetHitMap"| Rend
    end
  end

  subgraph Net["通信底座（agere-client + agere-protocol）"]
    Mux["6种传输 + MuxClient + Pending 表<br/>+ callback/call 反向路由"]
    Proto["agere-protocol<br/>117方法 / 28通知 / 宽容解析"]
    Mux <--> Proto
  end

  Boot --> Loop
  Input --> Loop
  Loop <--> Legacy
  Loop -.->|"演进目标"| CoreTrack
  Loop <--> Mux
```

**核心细节与约束**：
- **5-Crate 严格单向依赖**：`agere-tui` → `agere-tui-ui` → `agere-tui-core` → `agere-client` → `agere-protocol`（由 `scripts/check_crate_deps.py` 强制校验；全仓禁止 `sentry`；Core 与 UI 禁止引入 `reqwest`/`tokio-tungstenite`）。
- **5 级后端目标解析（`agent_registry::resolve_target`）**：`--mock-server` > `--connect <URI>` > `--server-cmd`（`AGERE_AGENT_CMD`）> `agents.toml`（存在重放或强制 App Server 环境变量时跳过）> 默认拉起 `agere-app-server --cli-plugins`。
- **首帧加速缓存**：启动时先读 `ui_startup_config.json`（schema 10，7 天 / 1 MiB）渲染未就绪降级首帧，后台并行执行 `initialize` → `workspace/trust` → `session/start` → `runtime/read` + `config/read`。
- **稳态事件循环优先级（`event_loop/steady.rs` 的 `biased select!`）**：
  1. `shutdown.wait()`（退出信号最高优）
  2. 选区自动滚动 / 鼠标追踪翻页（50 ms 真实时钟）
  3. `redraw_tick`（16.667 ms / 60 fps 惰性合帧；慢绘帧时 `reset` 让位输入）
  4. `work::finished()` + `replay_fence` ack（`work::idle()` 且通道排空、帧稳定时确认，E2E 零 `sleep`）
  5. 动画帧（`clock::interval` UI 虚拟时钟，重放时冻结）
  6. 启动事件、服务端通知、键鼠输入、语音与遥测
- **输入焦点分层（`focus.rs`）**：`terminal_read::read` 归一化平台事件（clippy 禁止原生 `crossterm::event::read`）并合并指针突发（每帧 ≤64），按 `Trust 弹窗 → 优先键/Ctrl+C 梯 → 侧边栏 Rail → 审批/提问弹窗 → Composer` 逐级路由。插件命令由 `commands/submission.rs` 附带 `commandId + revision` 提交或入队。
- **目标 Rust Core 纯内核（`agere-tui-core` + `agere-tui-ui`）**：
  - `Store` 持有 9 大纯字段：`branding`、`capabilities`、`SharingState`、`CommandRegistry`、`CatalogState`、`FormState`、`PanelStore`（上限 32）、`NoticeQueue`（上限 16）、`HitMap`。
  - `SharingState::apply_seq(seq)` 出现跳号（`seq > last_seq + 1`）立刻发射 `Effect::RequestResync`；收到 `ForbiddenNotHolder` / `SessionParked` 自动降级为只读 `Observer` 并拦截写操作（`Effect::NotifyBlockedReadOnly`），直到 `/takeover` 成功后恢复 `Holder`。
  - `Renderer` 无状态绘制并产出 `HitMap`，经 `Action::SetHitMap` 回写 `Store` 供鼠标点击命中判定。
- **ATP 传输纪律**：支持 stdio（Windows Job Object）、Unix Socket、回环 TCP（非回环拒绝）、`wss://`（`Sec-WebSocket-Protocol: atp.v1` + `atpHello` + Bearer）、`InProcTransport`、`agere-tui-replay`；单帧与读积压上限 8 MiB，待处理通知队列 512；`id` 必须为 `u64` 整数（字符串 `id` 整帧丢弃）；`stdout` 严禁输出非 JSON 内容；协议无版本号，靠全字段可选与 `lenient` / `null_default` 向后兼容（ADR 0014）。

---

### 模块 2：`agere/app_server` 宿主中枢内部交互（Shared Server、会话托管与产品域）

```mermaid
flowchart LR
  subgraph MultiClient["多端接入与共享服（ADR 0023）"]
    Rend["Rendezvous 选主 + OS 锁"]
    Chan["本地 Socket/Named Pipe<br/>Hello v1 + 一连接一信道"]
    Own["Holder 写权校验 + holdToken"]
    Rend --> Chan --> Own
  end

  subgraph CoreHost["会话与队列真值"]
    Srv["server.py + session.py"]
    Q["_prompt_queue + _turns_in_flight<br/>+ _left_turns（断连续跑）"]
    Proj["_event_replay_buffer<br/>+ _pending_callbacks"]
    SAPI["_session_api_path / _commands / _subagents"]
    Srv <--> Q
    Srv <--> Proj
    Srv <--> SAPI
  end

  subgraph Features["模块化产品能力域（ADR 0018/0019）"]
    F1["Goals（目标与成本）"]
    F2["Scheduled Loops & Cron"]
    F3["Worktree & PR 自动化"]
    F4["Context 压缩 / Artifacts / Auth / Config"]
  end

  Own --> Srv
  Srv <--> Features
```

**核心细节与约束**：
- **Shared App Server（ADR 0023）**：按 `user + AGERE_HOME + build_id + machine_id + boot_id`（及挂载命名空间/登录会话）选主，由 OS 锁保证唯一实例，脱离启动终端独立存活（不绑定 `kill_on_drop` 或 Job Object）。新连接必须通过 `Hello v1` 同用户与非后代进程校验；每个连接独立上报环境变量，每会话子进程（命令/Hooks/MCP/`git`/`gh`）仅继承该会话环境，绝不继承服务端进程自身的密钥。
- **多端写权与升级隔离**：共享服上默认所有会话变更请求均为写操作，仅 `Holder` 连接可执行；`initialize` 预留 `holdToken` 供断线重连认领；版本升级后 `build_id` 变化，旧服自动停止接收新连接，待现有连接与在途回合全部结束后优雅退出。
- **会话与队列真值**：多端连接时由服务端唯一决定队列执行顺序、暂停状态与断连后的后台续跑（`_left_turns.py`），并借 `_event_replay_buffer.py` 支撑客户端断线重同步（`resync`）。
- **产品能力与进程级服务（ADR 0018/0019）**：跨会话共享状态（远端刷新、PR 缓存、连接池等）统一由 `_process_services.py` 管理；业务能力模块化拆分在目标与成本（`_goal*`）、定时循环（`_scheduled_loop_registry`）、工作树与 PR 自动修复/合并（`_worktree_*` / `_pr_*`）、上下文压缩（`_compact_context`）、制品/草稿箱（`_session_artifacts` / `_scratch_folders`）与 OIDC/凭据管理（`_provider_auth` / `_provider_credentials`）。

---

### 模块 3：扩展管理体系内部交互（Plugins 插件 + Skills 技能）

```mermaid
flowchart TB
  subgraph Plugins["Plugins 插件子系统（core/plugins + _plugins*）"]
    P_Src["多生态来源<br/>内置 / ~/.agere/plugins / Claude, Codex, Kimi"]
    P_Pipe["多生态适配 → 路径安全与脱敏 → 计算 revision 防漂移 → 按需物化"]
    P_Mnt["5大挂载点<br/>1.Slash命令 / 2.Skills / 3.Hooks / 4.MCP / 5.Execution Binding"]
    P_Src --> P_Pipe --> P_Mnt
  end

  subgraph Skills["Skills 技能子系统（core/skills + _skills*）"]
    S_Src["4类来源<br/>内置保留 / 本地目录 / 插件附带 / Registry 租约(ADR 0021)"]
    S_Gov["SKILL.md 解析 → _skill_shadows(禁遮蔽内置) → 启停与热监听"]
    S_Run["提示词仅注轻量目录(name+desc) → /skill 或模型按需加载全文 + 沙箱只读同步"]
    S_Src --> S_Gov --> S_Run
  end

  P_Mnt -.->|"插件附带技能并入"| S_Src
```

**核心细节与约束**：
- **插件多生态与防漂移（ADR 0007）**：`core/plugins/` 通过 `_native.py` 与外部适配（`_claude.py` / `_codex.py` / `_kimi.py` / `_foreign.py`）统一归口为 `_canonical.py` 规范视图；经 `_paths.py` 校验路径 containment、`_redaction.py` 脱敏、`_snapshot.py` 计算内容指纹 `revision`、`_drift.py` 检测漂移。单个可选扩展损坏仅输出诊断，不破坏其他功能。
- **插件 5 大挂载点**：
  1. **Slash 命令**：`_plugin_commands.py` 下发至 TUI `commands/list`，执行时严格校验 `commandId + revision`；
  2. **附带 Skills**：自动并入 Skill 发现池；
  3. **生命周期 Hooks**：注入 Runtime `_hook_runner` / `_foreign_hooks`；
  4. **MCP Servers**：经 `_plugin_mcp.py` 纳入 Runtime `_mcp_runtime` stdio 池；
  5. **Execution Binding**：经 `_execution.py` 映射到受控外部适配器（`agy-plugin` 走此通道，并自动从模型自由委派列表中排除）。
- **Skill 延迟加载与治理**：启动阶段仅将 `name + description` 注入系统提示词；运行期由用户 `/skill` 或模型调 `_skill_tools.py` 按需加载完整 `SKILL.md`；`_skill_shadows.py` 禁止项目技能隐式覆盖内置保留名（如 `agere:agere`、`agere-cli:cli`）；`_skill_watch.py` 监听本地热更新；Registry 远端技能使用本机 Skill Store 同步与租约清理（ADR 0021），沙箱内仅同步只读副本（`_sandbox_skills.py`）。

---

### 模块 4：审批与安全网关内部交互（原生 5 级裁决 + Smart Approve + ACP 门禁）

```mermaid
flowchart LR
  subgraph Native["原生工具 5 级裁决（approvals/gate.py）"]
    N0["Runtime 挂起 ApprovalCallback<br/>(强制 default: ask)"]
    N1["1. 免审白名单 / Auto-approve"]
    N2["2. 静态规则(_rules) + 受保护路径"]
    N3["3. 记忆授权(_remembered_approvals + PathGrantScope)"]
    N4["4. Smart Approve(_classifier + ConversationFacts)"]
    N5["5. 人工串行审批(callback/call → TUI approval.rs)"]
    N0 --> N1 --> N2 --> N3 --> N4 --> N5
  end

  subgraph AcpSec["ACP 只读门禁（_acp_children/_permissions.py）"]
    A0["agy acp 发送 session/request_permission"]
    A1["安全只读 → 自动 allow_once"]
    A2["变更类(edit/delete/move/switch_mode) → 强制 reject_once"]
    A3["外网抓取 / 敏感路径 / 通配符脚本 → callback/call 弹审批 + 会话内存表"]
    A0 --> A1 & A2 & A3
  end

  Out["统一回传不变量：仅返回一次性 allow once / deny（或中断 Turn）"]
  N1 & N2 & N3 & N4 & N5 --> Out
  A1 & A2 & A3 --> Out
```

**核心细节与约束**：
- **单一权威不变量**：App Server 启动每个目标会话时强制设置 `permission_policy = {default: "ask"}`，使每次受控调用都必经 `gate.py`；所有“本会话允许 / 总是允许”的授权均保存在 App Server（`_remembered_approvals.py`），Runtime 永远只收到 `"allow once"` 或 `"deny"`。
- **Smart Approve（`smart_approve/`）**：仅对静态规则未决的调用生效，由 `_classifier.py` 结合 `ConversationFacts` 与受保护路径扫描（`_protected_paths_main_scan.py`）评估风险；凡无法确认安全（`POLICY_FAILURE_REASON`）、遇到未知工具（`UNKNOWN_TOOL_REASON`）或未登记子代理（`UNLISTED_SUBAGENT_REASON`），一律退回人工弹窗审批。
- **人工审批与拒绝语义**：每根会话同一时刻只弹 1 个审批框；用户选择 `Cancel the Turn` 直接中断当前回合关闭回调；人工拒绝统一返回 `USER_DENIAL_REASON`，确保模型、Headless CLI 与会话投影准确区分“用户拒绝”和“策略拦截”。

---

### 模块 5：执行引擎内部交互（Python Local Runtime ↔ `step_protocol` v1 ↔ Rust Harness Core）

```mermaid
flowchart TB
  subgraph PyRT["Python Local Runtime（agere_local_harness）"]
    API["Session API 承接（local|target 路由 + session/external/*）"]
    Sched["单会话调度（_runtime / _session / _turn_queue / _cancellation）"]
    Exec["5大副作用执行器<br/>LLM 补全 / 本地与沙箱工具 / Hook 进程 / MCP stdio 池 / 子代理与存储"]
    API <--> Sched <--> Exec
  end

  subgraph Step["PyO3 Step Protocol v1（_native.pyd）"]
    In["HarnessInput<br/>(protocol_version=1, input_id<=2^53-1, DeterminismContext, HarnessCommand)"]
    Guard["幂等与状态门禁 → 失败返回 7 类 HarnessCommandRejection"]
    Out["Accepted → SessionTransition<br/>(Dispatch/Keep/Refresh 指令 + 6类 Action + Vec(Observation))"]
  end

  subgraph HCore["Rust Unified Harness Core（harness/core）"]
    SM["确定性状态机（state / session / turn / router）<br/>支持 Steer 纠偏、Interrupt、重复失败熔断"]
    Ctx["上下文预算裁剪（model_context / model_input_budget）<br/>产出增量 ModelInputUpdate(Append|Replace)"]
    Life["checkpoint/v1 状态快照 + 5大生命周期 HookPoint"]
    SM <--> Ctx
    SM <--> Life
  end

  Sched -->|"喂入命令/结果"| In --> Guard
  Guard -->|"通过"| SM --> Out -->|"驱动副作用"| Sched
```

**核心细节与约束**：
- **7 类严格拒绝码（`HarnessCommandRejection`）**：`QueueFull`、`StaleInput`、`OutOfOrderInput`、`InputConflict`、`InvalidState`、`InvalidCorrelation`、`InvalidCommand`，保障跨 PyO3 边界的严格有序与幂等。
- **3 种动作指令（`HarnessActionDirective`）**：`Dispatch { action }`（新派发）、`Keep { action_id }`（保持在途动作，常用于多工具并发或 Steer 期间）、`Refresh { action }`（刷新在途动作）。
- **6 大规划 Action（`step_protocol/action.rs`）**：
  1. `Approval`（带 `grant_key` 与 `tool_id`）
  2. `Completion`（`llm_call`，分 `Agent` 与 `Compaction` 两种，携带按 `revision` 增量的 `ModelInputUpdate`：`ModelMessageUpdate::Append|Replace` + `ModelToolCatalogUpdate::Keep|Replace`）
  3. `RuntimeBuiltinTool`（支持 `parent_call_id` 标识 `run_typescript` 发起的嵌套调用）
  4. `ProvidedTool`（宿主/插件/MCP 外部工具）
  5. `Hook`（5 大生命周期：`pre_agent_turn`、`pre_llm_call`、`pre_tool_call`、`post_llm_call`、`post_agent_turn`）
  6. `Filesystem`（`FilesystemOperation::Write`）
- **5 类标准终止原因（`TurnStopReason`）**：`IterationLimit`、`Skipped`（Hook 跳过）、`Rejected`（Hook 拒绝）、`OutputLimit`（长度截断且无恢复重试）、`RepeatedToolFailure`（连续相同工具失败熔断）。
- **源码与构建同步**：Runtime Python 源码编辑于 `harness/runtimes/python/python/agere_local_harness/`，经 `uv sync --all-extras` 随 `_native.pyd` 同步到根目录 `agere_local_harness/`，`tests/test_maturin_backend.py` 强制校验一致。

---

### 模块 6：`agy-plugin` 与 `_acp_children` 托管执行交互

```mermaid
flowchart LR
  subgraph Plug["agy-plugin（v0.2.0 声明式发布）"]
    Files["plugin.json + instructions.md + agy.toml"]
    Inst["install.py（原子暂存 + 防符号链接 + 强校验 + 回滚）"]
    Files --> Inst
  end

  subgraph HostAcp["agere/app_server/_acp_children/（9模块托管）"]
    WF["_workflow（/agy 全命令状态机）"]
    Run["_coordinator + _child_run + _acp_client<br/>（AGERE_ACP_AGY_RUNNER + 白名单环境隔离）"]
    Proj["_progress + _reporter<br/>（主会话 SubagentEffectDetail + 子会话镜像）"]
    Hand["_handoff + _review + _git_hold<br/>（Git index 快照 + 交接选项 + JSON 复审）"]
    WF --> Run --> Proj
    WF --> Hand
  end

  Proc["agy acp --sandbox --disable-telemetry（工作区只读）"]

  Inst -.->|"~/.agere/plugins/agy"| WF
  Run <-->|"ACP stdio"| Proc
```

**核心细节与约束**：
- **命令族职责划分**：
  - 状态与管理：裸 `/agy`（仅输出状态卡，不启 ACP、不依赖原生模型）、`/agy doctor`（诊断连通与模式）、`/agy permissions [revoke <id> | reset]`（管理会话内存授权）、`/agy reset`（清上下文与授权，不删聊天历史）。
  - 纯只读分析（展示即止）：`/agy plan`、`/agy review [scope]`（默认对比 `main`）、`/agy ask`、`/agy continue`（首轮 + 最近两轮摘要追问）、`/agy resume`（尝试原生加载并复核只读）、`/agy retry`（上限 64 KiB）。
  - 变更交接类（结束后弹实施选项）：`/agy <change task>`、`/agy implement`、`/agy refine`。
- **隔离与双路投影**：`AGERE_ACP_AGY_RUNNER` 必须指向工作区外可信路径；宿主仅透传白名单环境变量（系统、locale、终端、代理、CA 根证书、`XDG_*`），绝不泄露宿主 API Key；主会话经 `app_server/session/external/*` 写入 `SubagentEffectDetail`（`acp.delegate`）并流式输出 Markdown，子会话镜像思考/工具/Token（日志上限 256 条工具摘要，不落盘原始命令参数与输出）。
- **Git 基线与复审闭环**：实施前校验模型/工作区/启动器一致性与字节上限（Plan 16 KiB / Review 64 KiB），并绑定当前 Git index 快照（含 staged OID、mode、merge stage）；复审要求严格 JSON（`verdict: pass|fail`、`blocking`、`advisory`），仅当 `blocking` 为空才算 `pass`；选择自动修复时最多执行 1 轮原生修复 + 1 轮终审。

---

## 第三层：全链路核心运行逻辑与异常恢复闭环

### 逻辑 1：启动、连接与多端共享逻辑
1. `agere-tui` 按 5 级优先级解析目标后端并建立传输；若启用 Shared App Server，按 Rendezvous Key 选主或连接同版本共享服，完成 `Hello v1` 同用户/非后代校验并建立独立信道（上报本会话环境）。
2. 客户端读取 `ui_startup_config.json` 立即绘制降级首帧，同时后台顺序执行 `initialize` → `initialized` → `workspace/trust/status`（未信任则弹确认）→ `session/start`（恢复时先热重绑引擎再挂载历史）→ `runtime/read` + `config/read`。
3. 宿主扫描 Plugins（含 `agy.toml` 计算 `revision`）与 Skills（仅元数据目录）下发给客户端，TUI 进入 60fps `biased select!` 稳态循环；退出时严格按“停语音 → 恢复终端 → 读退出摘要 → Worktree 清理 → `session/stop`(4s) → 关 stdin → 兜底 `SIGKILL`(2s)”执行。

### 逻辑 2：原生编码回合完整执行逻辑（含步进协议与审批）

```mermaid
sequenceDiagram
  participant TUI as agere-tui
  participant Host as App Server
  participant Gate as Approvals & Smart Approve
  participant RT as Python Local Runtime
  participant Core as Rust Harness Core

  TUI->>Host: ATP session/turn/enqueue（消息或 /skill）
  Host->>Host: 校验 Holder 写权 + 按需解析 Skill 正文
  Host->>RT: Session API 提交回合（permission_policy={default: ask}）
  RT->>Core: PyO3 HarnessInput(UserMessage)
  Core-->>RT: Dispatch(Action::Hook[pre_agent_turn]) → 执行后回传
  Core-->>RT: Dispatch(Action::Completion[增量 ModelInputUpdate])
  RT->>RT: 流式调用 LLM（增量实时经 Session API → ATP 推回 TUI）
  RT->>Core: PyO3 HarnessInput(CompletionResult[含工具调用])
  Core-->>RT: Dispatch(Action::Approval[grant_key])
  RT->>Gate: 挂起 ApprovalCallback
  Gate->>Gate: 白名单 → 静态规则/受保护路径 → 记忆授权 → Smart Approve
  opt 需人工裁决
    Gate->>TUI: ATP callback/call（弹 approval.rs）
    TUI-->>Gate: 用户裁决（写入 _remembered_approvals）
  end
  Gate-->>RT: 仅回传一次性 allow once 或 deny
  RT->>Core: PyO3 HarnessInput(ApprovalOutcome)
  Core-->>RT: Dispatch(RuntimeBuiltinTool | ProvidedTool)
  RT->>RT: 沙箱/本地/MCP 执行 + post Hooks → 回传 ToolResult
  Core-->>RT: 规划下一轮 llm_call 或结束回合 + Observation
  RT-->>Host: 持久化 _storage & checkpoint/v1 → 推回 TUI 刷新
```

### 逻辑 3：`/agy` 托管 ACP 回合与 Git 基线实施复审逻辑

```mermaid
sequenceDiagram
  participant User as 用户
  participant TUI as agere-tui
  participant Acp as Host _acp_children
  participant Gate as _permissions & _git_hold
  participant Native as 原生引擎（逻辑 2）
  participant AGY as agy acp 只读子进程

  User->>TUI: 输入 /agy <task>
  TUI->>Acp: session/turn/enqueue（携带 commandId + revision）
  Acp->>Acp: 校验插件摘要与 AGERE_ACP_AGY_RUNNER（白名单环境隔离）
  Acp->>AGY: 工作区只读启动 acp --sandbox --disable-telemetry
  Acp-->>TUI: 主会话写入 SubagentEffectDetail（acp.delegate）
  loop 流式执行与只读权限桥接
    AGY->>Gate: session/request_permission
    alt 安全只读
      Gate-->>AGY: 自动 allow_once
    else 变更类操作
      Gate-->>AGY: 强制 reject_once（保持只读继续分析）
    else 外网 / 敏感路径 / 脚本通配符
      Gate->>TUI: ATP callback/call（弹审批并记入会话内存表）
      TUI-->>Gate: 用户决策 → 回传一次性裁决
    end
    AGY-->>Acp: 思考 / 工具 / Markdown 流 → 投影主会话与子会话镜像
  end
  opt 变更/修复/实现类任务
    Acp->>Gate: 校验启动器与上限并锁定 Git index 快照
    Acp->>TUI: 展示交接选项（Implement once / Implement and review / Implement, review and fix / Done）
    User-->>TUI: 确认实施策略
    Acp->>Native: 交回控制权在当前会话执行修改（走逻辑 2 完整原生审批）
    opt 启用 Review
      Acp->>Gate: 采集修改后 Git index 增量快照
      Acp->>AGY: 针对变更文件发起只读复审（严格 JSON：verdict/blocking/advisory）
      AGY-->>Acp: 返回结论（存在 blocking 且选自动修复时，最多 1 轮修复 + 终审）
    end
  end
```

### 异常、中断与断线恢复全景矩阵

| 异常 / 边界场景 | 触发位置 | 跨层处理与恢复闭环 |
| :--- | :--- | :--- |
| **事件跳号 / 断线重连** | `agere-tui`（`resync.rs` / `SharingState`） | 检测到 `seq > last_seq + 1` 或传输重连 → 发射 `RequestResync` → 调 `session/read`（10s 超时，最多重试 1 次）从宿主 `_event_replay_buffer` 拉取权威快照并重置水位 |
| **终端意外断开** | Shared App Server（`_left_turns.py`） | 原会话标记为 parked 或由 `_left_turns` 后台续跑；新终端凭 `holdToken` 或用户 `/takeover` 重新取得 `Holder` 写权 |
| **用户中途取消 / 中断** | TUI Ctrl+C 梯或审批选 `Cancel Turn` | 宿主向 Runtime 发取消信号 → Rust Core 将在途动作标记 `ActionAbandonedCause::Interrupt`；若为 ACP 子进程则发 `session/cancel` 并清理进程树 |
| **中途纠偏（Steer）** | 用户在回合运行中追加引导消息 | Rust Core 校验 `output_type` 一致性，通过 `Keep` / `Dispatch` 保留或放弃在途候选（`CandidateDiscardCause::Steer`），无缝转向新目标 |
| **工具连续失败 / 截断** | Rust Harness Core（`turn.rs`） | 连续相同工具错误触发 `TurnStopReason::RepeatedToolFailure` 熔断；输出触及长度上限且无恢复重试时以 `OutputLimit` 收口 |
| **插件重载或启动器漂移** | App Server（`_plugin_commands` / `_handoff`） | 排队命令的 `revision` 失效时宿主要求重新确认；实施交接前若检测到 `AGERE_ACP_AGY_RUNNER` 变化或不可用，立即中止交接 |

---

## 第四层：三仓库工程门禁与源码导航

### 工程门禁与验证体系

| 仓库 | 静态与架构门禁 | 单元与契约测试 | 端到端与同步校验 |
| :--- | :--- | :--- | :--- |
| **`agere-tui`** | `make check_deps`（5-crate 单向依赖）；`clippy` 禁裸 `tokio::spawn` / `Instant::now` / 原生 `crossterm::event::read` | `tests/units`（单进程并行 + `NullClipboard`）；`tests/isolated`（`cargo-nextest` 单测单进程） | `e2e/scenarios/` + `agere-tui-replay` + `pyte`/`rich` 黄金 SVG & RPC 快照（`goldens.lock` 需 Linux/WSL LF 检出） |
| **`agere`** | `uv run pyright` + `ruff check/format` + ADR 0001–0023 所有权边界 | `uv run pytest`（`pytest-xdist` + `Fake*` 替身）；`harness/core` Rust 确定性 `fixture_tests` | `tests/test_maturin_backend.py` 校验 Runtime 源码与构建副本同步；内置 `SKILL.md` 命令覆盖检查 |
| **`agy-plugin`** | `install.py` 校验清单名、`schema_version`、`execution` 绑定与防符号链接注入 | `test_manifest.py` / `test_acp_binding.py` / `test_install.py` | `tests/mock_agy_acp.py` 离线模拟 ACP 进程与边界响应 |

### 源码与 ADR 快速导航索引

| 模块 | 关键源码路径 | 对应核心 ADR |
| :--- | :--- | :--- |
| **M1 · TUI 客户端** | `agere-tui/crates/{agere-protocol,agere-client,agere-tui-core,agere-tui-ui,agere-tui}`、`docs/{architecture,protocol}.md` | ADR 0009, 0012, 0013, 0014, 0016 |
| **M2 · App Server 中枢** | `agere/agere/app_server/{server,session,_shared_server,_session_api_*}.py` | ADR 0002, 0006, 0018, 0019, 0020, 0023 |
| **M3 · Plugins & Skills** | `agere/agere/core/{plugins,skills}/`、`app_server/{_plugins*,_skills*,_skill_*}.py` | ADR 0007, 0021 |
| **M4 · 审批与安全网关** | `agere/agere/app_server/{approvals,smart_approve}/`、`_remembered_approvals.py`、`_git_hold.py` | ADR 0004, 0020 |
| **M5 · 执行引擎** | `agere/harness/core/src/core/{step_protocol,turn,checkpoint,hooks}/`、`harness/runtimes/python/python/agere_local_harness/` | ADR 0002, 0020 |
| **M6 · AGY 插件与 ACP** | `agy-plugin/{plugin.json,instructions.md,install.py,com.openagere.app/agents/agy.toml}`、`agere/agere/app_server/_acp_children/` | ADR 0007, 0020 |
