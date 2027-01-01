# Agent 与 Sub-agent 的处理流程

> 本文由四个只读探索子代理并行分析本仓库后汇总，所有结论都带源码出处。
> 代码基准：当前 `main`（commit `303fb8e`）。标注「未确认」的条目未在源码中直接证实。

---

## 0. 一句话结论

在本项目里，**sub-agent 不是「一个函数调用」，而是一个独立的子 Session**：
父 Session 的模型通过 `run_typescript` 里的 `agents.spawn` 声明一个子代理，
Runtime 为它新建一个拥有独立 `session_id`、独立 store、独立 Core 的 Session，
子 Turn 跑完后由 **watcher** 以 notification 的形式把结果送回父 Session。
嵌套深度被硬编码限制为 1 层，子代理无法再开子代理。

```
模型 run_typescript(code: tools.agents.spawn(...))
  → Core programmatic tool: agents.spawn
  → runtime_builtin_tool_call Action
  → DurableSessionRuntime._resolve_action
  → SubagentController.execute_core_action → _spawn
  → ChildSessionHost.create_or_restore_child → 子 Session 的 DurableSessionRuntime
  → child Turn 完成 → watcher → RustHarnessNotification(source=subagent)
  → 父 Runtime.deliver_notification → 父 Core 的后续输入
```

---

## 1. 分层与关键目录

| 层 | 路径 | 职责 |
| --- | --- | --- |
| Core 配置/定义 | `agere/core/agents/`（`models.py` 257 行、`registry.py` 622 行、`manager.py` 472 行、`diagnostics.py`） | `AgentProfile` 模型、TOML 发现与校验、agent 选择与过滤 |
| Core 配置 schema | `agere/core/config/agere_schema.py` | `enable_subagents`、`max_subagents`、`agent_paths` 等字段 |
| Unified Harness Core（Rust） | `harness/core/src/core/features/subagents/`（`tools.rs` 938 行、`prompts.rs` 252 行、`settings.rs`、`agent_types.rs`） | 模型侧工具 schema、`Mode` 开关、提示词段 |
| Runtime（Python） | `harness/runtimes/python/python/agere_local_harness/agere/_subagents/`（`_controller.py` 2898 行，整包 5261 行） | `SubagentController`：admission、child Session 生命周期、watcher、通知、恢复 |
| app server | `agere/app_server/_subagent_runs.py`、`_session_api_subagents.py`、`_subagent_permissions.py` | 对外 RPC、用量与成本、权限收紧 |
| ACP | `agere/acp/session_updates.py`、`agere/acp/agent.py` | 把子代理投影为 ACP 的 tool call |

> 注意：仓库根目录的 `agere_local_harness/` 是 `harness/runtimes/python/python/agere_local_harness/` 的构建产物副本（`diff -rq` 只差 `__pycache__` 与 `_native.pyd`）。改代码请改 `harness/runtimes/...` 那一份。

---

## 2. 概念模型

### 2.1 两个枚举

`agere/agents.py` **只有**两个 `StrEnum`，不是 schema（`agere/agents.py:8-18`）：

- `AgentType`：`agent` / `subagent`
- `AgentSafety`：`safe` / `neutral` / `destructive` / `smart` / `yolo`

### 2.2 `AgentProfile`

真正的数据模型是 `agere/core/agents/models.py:27-47` 的冻结 dataclass：

| 字段 | TOML 默认 | 作用 |
| --- | --- | --- |
| `name` | 文件名 stem | 身份；`main` 保留给 hook 匹配，不可用（`models.py:11-13`） |
| `display_name` | stem 转 Title Case | 展示名 |
| `description` | `""` | 描述；声明为 subagent 时要求非空 |
| `safety` | `neutral` | 普通 `agent` 文件强制为 `NEUTRAL`，只有 subagent / policy 分支才读 `safety`（`models.py:64-73`） |
| `agent_type` | `agent` | 主 Agent 与 sub-agent 的唯一区分 |
| `overrides` | `{}` | 配置覆盖载体（不是独立的 `model` / `permissions` 字段） |
| `instructions` | `None` | 自定义提示词 |
| `source_path` | TOML 路径 | 定义文件来源，会 advertise 给模型 |
| `ignored_settings` | `()` | 被丢弃的非法设置键 |
| `config_error` | `None` | 配置错误；profile 仍被「发现」，选中时才报错 |

### 2.3 内置 profile

`BUILTIN_AGENTS` 只有两个（`models.py:233-248`）：

| 名称 | 类型 / 安全级别 | 说明 |
| --- | --- | --- |
| `default` | `AGENT` / `NEUTRAL` | 无 profile-specific overrides，走会话有效配置 |
| `explore` | `SUBAGENT` / `SAFE` | 只启用 `grep`、`read_file`、`skill`，`system_prompt_id = "explore"` |

`ask` / `accept-edits` / `smart-approve` / `auto-approve` 属于 `BUILTIN_APPROVAL_POLICIES`，
**不是 agent**（`models.py:199-231, 252-257`）。同名的 agent 文件会被当作 policy 覆盖来处理。

---

## 3. Agent 定义：TOML，不是 Markdown

`AgentRegistry` 只扫描 `*.toml`（`registry.py:469-480`），`from_toml()` 用 `tomllib.load()` 读顶层键，
`name` 取文件名 stem，其余键进 `overrides`（`models.py:49-84`）。

```toml
# .agere/agents/reviewer.toml
display_name = "Reviewer"
description = "Read-only source review"
agent_type = "subagent"
safety = "safe"
instructions = """Review the requested code and report findings."""
active_model = "gpt-4.1"
enabled_tools = ["grep", "read_file", "skill"]

[tools.bash]
permission = "never"
```

### 3.1 普通 agent 允许覆盖的键

`_AGENT_KEYS`（`models.py:114-169`）：`active_model`、`models`、`providers`、`allowed_models`、
`compaction_model`、`vision_model`、`auto_compact_threshold`、`enabled_tools`、`disabled_tools`、
`enabled_skills`、`disabled_skills`、`skill_paths`、`system_prompt_id`、`system_prompt_behavior`、`tools`。

每条工具只保留 `default_timeout`、`max_timeout_seconds`，以及**收紧方向**的 `permission`（`ask` / `never`）。
`safety`、`approval_policy`、`bypass_tool_permissions` 以及 `permission = "always"` 都不由 agent 决定
——「什么可以不问就执行」属于 approval policy。

### 3.2 插件提供的 sub-agent

另一套更严格的 schema：`<plugin>/com.openagere.app/agents/<slug>.toml`
（`agere/core/plugins/_native.py:351-380, 1896-2015`）：

- 必需 `schema_version = 1`、`agent_type = "subagent"`、非空 `description`
- 其余可选：`display_name`、`safety`、`active_model`、`instructions`、`enabled_tools`、`disabled_tools`、`tools`
- 名称会带 plugin component prefix；与 workspace agent 同名时**插件名优先**，workspace 项被拒绝（`agere/app_server/_plugins.py:851-895`）
- foreign 插件格式（Claude / Codex）只适配 skills 与 MCP，不提供 agents

---

## 4. 发现顺序与覆盖优先级

`AgentRegistry.search_paths`（`registry.py:454-460`）：

```
有效配置里的 agent_paths
  → 项目根 .agere/agents        （harness_files.project_agents_dirs，只查根、不递归）
  → $AGERE_HOME/agents          （默认 ~/.agere/agents）
  → dedup_paths() 保留首次出现顺序
```

覆盖规则（`registry.py:462-520`）：

1. 普通自定义名：先加载者占位，后续同名直接跳过。
2. `default` / `explore`：**有效的**同名文件可以覆盖内置 profile；后续有效文件还能再覆盖（内置被自定义覆盖是有日志的）。
3. 坏掉的内置覆盖：保留内置，记 warning（保证会话还能以默认模式启动）。
4. 文件名是 `ask` / `accept-edits` / `smart-approve` / `auto-approve`：按 policy 处理；
   项目级 policy 覆盖被忽略（仓库不能决定什么不用问就执行），非项目级第一个有效覆盖替换内置 policy。
5. TOML 解析失败的文件直接丢弃；配置语义错误的自定义 profile 保留在发现结果里，选中时才抛错。
6. 同目录内文件顺序由 `Path.glob` 决定，**代码没有排序**，同名候选顺序无保证。

发现结果还会经过 `enabled_agents` / `disabled_agents` 过滤，`default_agent` 决定默认选中项
（`agere/core/agents/manager.py:147-216, 293-298`）。

---

## 5. 相关配置字段与默认值

`agere/core/config/agere_schema.py`（已逐条核对）：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `enable_subagents` | `True` | 关掉后模型侧完全没有 `agents.*`（`agere_schema.py:1201-1207`） |
| `max_subagents` | `32` | 同时存活的子代理上限；超出时关闭等待最久的那一个，没有可关的就失败（`:1208-1216`） |
| `max_concurrent_subagents` | `32` | 同时跑 Turn 的上限；超出时 spawn/message 直接失败，不排队（`:1217-1226`） |
| `agent_paths` | `[]` | 追加的 agent 搜索目录 |
| `enabled_agents` / `disabled_agents` | `[]` | 过滤可用 agent |
| `default_agent` | `"default"` | 默认选中 |
| `default_approval_policy` | `"accept-edits"` | 与 agent 相互独立 |
| `agent_max_output_tokens` | `0` | 0 表示不限制 |
| `enable_background_processes` | `True` | 相邻能力 |

配置层叠顺序（`docs/reference/configuration.md:47-73`）：
`默认 → 目录配置 → 环境 → 会话覆盖 → agent-profile → approval-policy → AdminConfigLayer`。
policy 不能放宽 agent 已设的 `ask` / `never`。

---

## 6. 模型侧接口

模型看到的入口是 **`run_typescript`**，`agents.*` 是其中可调用的 programmatic function，
不是独立的顶层工具（`harness/core/src/core/tools/resolved/program.rs:29-40, 215-228, 399-415`）。

当前 Core 暴露的操作集（`harness/core/src/core/features/subagents/tools.rs:194-220`）：

| 操作 | runtime 名 | 参数 |
| --- | --- | --- |
| `agents.spawn` | `agents_spawn` | `name` + `message`，再二选一：`instructions`（generic）或 `config_name`（named） |
| `agents.list` | `agents_list` | 无 |
| `agents.list_configs` | — | 无，返回可用的 `config_name` |
| `agents.send_message` | — | `agent_path` + `message` |
| `agents.interrupt` | — | `agent_path` + 可选 `reason` |

要点：

- `name` 是一个路径段，禁止 `/`、`.`、`..`；子代理路径是父路径 + `/name`（如 `/root/researcher`）。
- 开启 `conversation_forking` 后还会出现 `context`（`fresh` / `forked` + `turns`）与 forked 变体的可选 `instructions`；
  **默认 `conversation_forking = False`**（`settings.rs:44-58`）。
- 没有 `prompt` / `agent` / `description` 这些参数名 —— 那是旧 `Task` 工具的形态。
- 工具组只有在 `settings.tools.subagents.is_enabled()` 时才注册（`program.rs:215-228`）。

### 6.1 旧路径：`Task` 工具

`agere/core/tools/builtins/task.py` 仍然存在，参数是 `task` + `agent`（默认 `explore`），
返回 `response` / `turns_used` / `completed`，`allowlist` 默认只有 `["explore"]`，denylist 优先。
它属于通用 `ToolManager` 的 builtin 扫描路径，**不是** Unified Harness 的 `agents.spawn` Action 链路。

---

## 7. 执行链（按调用顺序）

1. **父 Session 初始化 controller。** Host 解析 subagent bindings，配置启用时调用
   `SubagentController.open(...)`：在父 Runtime state 里初始化 `SubagentRuntimeState`，安装 controller，
   恢复 bindings、预检已有 child、投递待发通知并启动 watcher。
   （`agere_local_harness/agere/_host.py:4929-4983`、`_subagents/_controller.py:264-307`）

2. **Core 产生 Runtime Action。** `run_typescript` 里的 program call 经 `ProgramExecution.pending_actions()`
   变成 Action，带 `action_id`、`call_id`，以及可选的 `parent_call_id`。
   （`harness/core/src/core/tools/execution/mod.rs:93-113`、`core/step_protocol/action.rs:123-135`）

3. **Runtime 路由。** `DurableSessionRuntime._resolve_action` 对 Runtime builtin 调用
   `controller.handles(...)`，`agents.*` 交给 `execute_core_action`，由 `controller_action`
   校验并转换 Core 参数形状（`{name, message, config_name, instructions}`
   → `{agentName, message, agentType, instructions}`）。
   （`_runtime.py:4498-4500, 4657-4671`、`_subagents/_core_adapter.py:91-124`）

4. **`_spawn` 做 admission 并先持久化。** 检查 binding、名字冲突、child 上限与并发上限；
   用 parent session + Action ID + admission sequence 派生 child ID；
   写入 `ReservedChild` 与 operation receipt 后 commit。
   （`_controller.py:1172-1247`、`_subagents/_operations.py:62-74`）

5. **Host 创建/恢复独立 child Session。** Controller 构造 `SubagentSessionIdentity`
   （child/root/parent ID，`depth = 1`），调 `create_or_restore_child`。
   新 child 传空 history `[]`、独立 metadata、child config；已存在的 child 恢复自己的 store。
   （`_controller.py:2214-2242`、`_subagents/_models.py:90-101`、`_host.py:3274-3371`）

6. **child 有自己的 Runtime/Core，但不新建事件循环。** Host 把 child store bind 成
   `UnifiedHarnessSessionBackend`，`DurableSessionRuntime.restore(...)`；
   `_start_parent_turn` 发首条 `RustUserMessageEvent`，`_track_turn_task` 用 `asyncio.create_task` 驱动。
   （`_host.py:4711-4734, 4810-4833`、`_session.py:3528-3570`）

7. **spawn 立即返回，不是最终答案。** child command 被 acknowledge 后，
   Controller 完成 `agents.spawn` 的 success result 并 `_ensure_watcher`；
   watcher 是后台 `asyncio.Task`，等 child generation 结束。
   （`_controller.py:1274-1332, 1932-1964`）
   结果里带 `agere.subagent` annotations（`childSessionId`、`spawnCallId`），
   后面 app server 靠它反查「哪次调用 spawn 了哪个 child」。

8. **结果在 Turn 终止后归并。** Host 从 child 最新 Turn 取 accepted assistant output：
   completed 带 `output` + `final_answer`，失败/中断分别是 `FailedChildTurnOutcome` / `InterruptedChildTurnOutcome`。
   （`_host.py:6575-6649`）

9. **父 Session 收到通知。** Controller 存 outcome、入通知队列，再调父 Runtime 的
   `deliver_notification`；Runtime 以 `RustNotificationEvent` 交给父 Core，
   父 Core 把它渲染进后续 Turn context；`children_wake_idle_parent` 打开时，
   空闲父 Session 也会被唤起一个新 Turn。
   （`_controller.py:1880-1930, 1008-1051`、`_runtime.py:1340-1402`、`harness/core/src/core/turn.rs:1285-1365`）

> 这就是为什么本次分析中，父代理拿到的是「`Subagent ext completed turn 1.`」这类
> `source: subagent` 的通知，而不是一次同步函数返回。

---

## 8. 工具裁剪与权限继承

**禁止嵌套是硬约束**：

- `SubagentLimits.max_depth: Literal[1] = 1`（`_subagents/_models.py:546`）
- child Core config 把 `subagents` 设为 disabled、`agent_types` 清空、过滤掉 root-only 工具组
  （`_subagents/_configuration.py:479-508`）
- Controller 拒绝给 `SubagentSessionIdentity` 安装 subagent controller（`_controller.py:264-268`）
- 唯一例外：`model_wait` 仍对 child 开启 `external_input=True` —— 子代理不能 spawn，
  但父代理可以给它发消息，所以它仍需要 `wait`。

**两种 child 的配置来源不同**（`_subagents/_configuration.py`）：

| | generic child | named child（`config_name`） |
| --- | --- | --- |
| 配置 | 从父 Session 的 Core config / adapter config 派生 | 用 agent type 自己的 profile |
| 指令 | 用调用方传的 `instructions`，**不继承父的** | 用 profile 的 instructions |
| 工具组 | 继承父的 tool groups（去掉 root-only） | 清空 plugins，按 profile 过滤 skills |
| 工具模式 | 继承 | 经 `_narrow(parent, profile ceiling)` 收紧 |
| client tool groups | 继承 | 不继承 |

**权限上限来自父配置**：ceiling 记录 workspace/read/write roots、tool/skill/source/hook grants、
sandbox/network/environment、approval bypass、turn/output 上限（`_configuration.py:531-626`）。
profile resolver 与 session resolver 合并时**取更严格的一方**：deny 胜过 allow/ask，ask 胜过 allow；
两侧都 ask 时合并 permission scope（`agere/app_server/_subagent_permissions.py:38-53, 154-183`、
`agere/app_server/approvals/_rules.py:111-130`）。

---

## 9. 结果回传与事件

- `agents.spawn` 的即时结果是 `{"type": "success"}`，**不含子代理输出**。
- 完成通知的 source 是 `RustSubagentNotificationSource(type="subagent")`，
  状态为 `completed` / `failed` / `interrupted`；成功时 content 放 `final_answer`，
  失败/中断时 message 放原因（`agere_local_harness/protocol.py:1394-1398, 1467-1473`、
  `_subagents/_notifications.py:36-69`）。
- 父 Session 的公开 history 另外生成 `agent_result` 条目：
  `agentPath` / `childSessionId` / `outcome` / `message` / `output`，
  内部 `interrupted` 对外映射为 `cancelled`（`_subagents/_results.py:20-65`、
  `agere/app_server/models.py:1152-1165`）。
- **没有把 child 的 token delta 转发给父模型**：watcher 只等 `wait_for_child_generation`。
  客户端想看过程，走 Session API 单独跟随 child 的 `events/read`，
  以 `TurnTerminatedEvent` / `SessionTerminatedEvent` 判断结束
  （`_controller.py:1949-1964`、`_session_api_subagents.py:527-570`）。

---

## 10. 状态机

Runtime 内部 `ChildLifecycleState`（`_subagents/_models.py:175-233`）：

```
reserved / running / idle / creation_failed / creation_cleanup_pending
        / turn_failed / deleting_running / deleting_idle / tombstone
```

对外的 `SubagentRunStatus` 映射（`agere/app_server/_subagent_runs.py:40-51, 346-360`）：

| 内部状态 | 对外 |
| --- | --- |
| `reserved`、`running` | `running` |
| `idle`（且最后 outcome 是 interrupted） | `interrupted` |
| `idle`（其他） | `idle` |
| `creation_failed`、`creation_cleanup_pending`、`turn_failed` | `failed` |
| `deleting_running`、`deleting_idle`、`tombstone` | `closed` |
| 未知（更新版本的 harness） | `unknown`（只记 warning，仍导出） |

Session API 路径（target runtime）另外按 terminated / active turn / latest termination 映射
（`_session_api_subagents.py:573-609`）。

客户端有两层视图：`session/subagents/read` 给较细的 `SubagentRunStatus`；
嵌在 `PublicSessionState.child_sessions` 里的 `PublicChildSession.status` 是
`idle/running/blocked/failed/archived` 一类的 Session 状态。

---

## 11. 并发、超时、失败与取消

- 默认 `max_children = 32`、`max_concurrent_turns = 32`；Runtime adapter 可用
  `subagent_max_children` / `subagent_max_concurrent_turns` 覆盖（`_configuration.py:84-98`）。
- 超过并发上限时 spawn 立刻返回 `subagent_concurrency_limit`，**不排队**。
- child 数量到上限时，Controller 尝试淘汰**最久未活动且已结束**的 child；
  仍有操作或待发通知的会跳过。淘汰只 unload 内存 Session，**store 保留**（供 usage/transcript 用）
  （`_controller.py:1243-1254, 2746-2767`）。
- **没有 spawn 级的 child Turn deadline**：watcher 等 generation 时传
  `2_147_483_647` ms（`_controller.py:1955-1959`）。模型请求自身的重试预算
  （`timeout_s` / `retry_max_elapsed_time_s`，默认 300 秒）沿用 adapter 配置。
- **没有 subagent operation 的自动重试循环**：Controller 用 durable receipts 处理 replay / recovery；
  Core adapter 把 controller 的 `type=error` 转成 `RustToolFailedEvent` 时设 `retryable=False`。
- `agents.interrupt` → ChildHost 调 child Session 的 `_interrupt_parent_turn`，
  取消 child 当前 work 并向 child Runtime 发 `interrupt`，之后父侧收到 interrupted outcome
  （`_controller.py:1574-1655`、`_host.py:3509-3527`）。
- 父 Turn 被中断时 `DurableSessionRuntime.interrupt()` 只 reconcile receipts，**不会**直接
  中断仍在跑的 child；显式 `session/subagents/interrupt` RPC 才会走 `host.interrupt_children`。
- 父 Session 恢复时会重新预检 child 并重启 running child 的 watcher；
  `end_left_turns` 可以选择把残留 child Turn 中断（`_controller.py:248-307, 824-872`）。

---

## 12. 落盘

- 父侧的 `SubagentRuntimeState`（children、operation receipts、通知队列）
  经 `_commit → runtime.update_runtime_state` 写进**父 Session 状态**（`_controller.py:2319-2353`）。
- 每个 child 有独立 `session_id` 和 `UnifiedSessionStore`，
  路径 `<storage-root>/unified/<session_id>`；store 用 `CURRENT` 指向 generation
  （`_storage.py:3375-3428`）。
- generation 里写 `checkpoint.json`、`runtime-state.json`、`projection-state.json`、
  `manifest.json`、`journal/`；child 的 `SessionMetadataV1`（root/parent ID、spawn key、
  template/policy digest）在 Runtime state generation 里（`_storage.py:979-1010, 3552-3621`）。
- 父 Session 另有 append-only 的 `subagents-closed.jsonl` 保存已关闭 child 记录
  （`_subagents/_closed_log.py:1-7, 26-42`）。
- app server 读 child 用量时读的就是 child 自己的 store；child store 没了（例如 spawn 失败）就无 usage。

---

## 13. app server 对外 API

三个 RPC 都在 `EXPERIMENTAL_SERVER_METHODS` 里，客户端要能容忍方法缺失
（`agere/app_server/protocol.py:273-275, 359-361`）：

| 方法 | 请求 | 响应 |
| --- | --- | --- |
| `session/subagents/read` | `sessionId`、`timeoutMs`（默认 5000，0–600000） | `subagents[]`：`sessionId`、`parentSessionId`、`rootSessionId`、`name`、`agentType?`、`spawnActionId`、`spawnCallId?`、`status`、`sessionDir?`、`model?`、`usage?`、`costUsd?`、`pricingModel?`、`pricingFallback`、`steps?`（`protocol.py:1079-1137`） |
| `session/subagents/wait` | `sessionId`、必填 `timeoutMs`（0–86400000） | `settled` + `running[]`（`sessionId`/`name`/`agentType?`）（`protocol.py:785-808`） |
| `session/subagents/interrupt` | `sessionId`、非空 `reason` | `results[]`：`sessionId`/`name`/`outcome`（`interrupted`\|`notRunning`\|`failed`）/`error?`（`protocol.py:811-841`） |

通知与状态：

- `session/childSessionUpdated`：`PublicChildSession{id, name, agentType, agentPath?, model?, status, tokenUsage, contextUsage?, createdAt, updatedAt}`
  （`protocol.py:5080-5083`、`models.py:1357-1372`）。adapter 由 parent `child_sessions` 差异生成，
  server 路由并写入 replay buffer，`ClientProjection` 更新 `child_sessions`
  （`_unified_harness_backend_adapter.py:22242-22272`、`agere/app_server/events.py:557-560`）。
- `session/turnsInFlight/read` 的 state 可以是 `subagent_running`：
  表示 root 的 Turn 已结束但 child 还在跑（`protocol.py:930-972`）。
- `events/read` 的 replay buffer 是**每连接内存有界**的，不是持久化 sub-agent store；
  cursor 出现缺口返回 `stale_cursor` / `event_gap`，客户端应回退到 `session/read`
  （`_event_replay_buffer.py:1-17, 295-314`）。
- child 自己的事件只有客户端声明了 `childSessionEvents` capability 才会被转发
  （`_connection_protocol.py:173-175`、`server.py:811-831`）。

三个实现模块：

- `_subagent_runs.py`：把 child records / Session API 读投影成 `SubagentRun`；
  并行读 child 用量（`asyncio.gather`，各自 `deadline`），补 `spawnCallId`（从 root history 里
  扫 `_meta["agere.subagent"]`），算 cost 与 model。`SubagentSteps` 统计本进程看到的
  child agent 模型调用（`purpose == "agent"` 且 turn ID 形如 `<childSessionId>:turn:<generation>`）。
  **steps 和 model 不持久化**（文件头注释明说）。
- `_session_api_subagents.py`：Session API 路径的 list/read/wait/interrupt；
  wait 通过 child `events/read` 跟踪 turn 终止，并定期重新列举，避免漏掉后启动的 child。
- `_subagent_permissions.py`：按 child profile 构造 per-call resolver；配置或 cwd 变化时重建；
  `within_ceiling` 先拒绝 ceiling 里被禁的工具。

所有权：shared app server 的 ownership 检查按 RPC 的 `sessionId` 选 session，
`session/subagents/read` 与 `wait` 在只读白名单，`interrupt` 按写处理，受 root holder 检查
（`_session_ownership.py:31-53, 69-76`、`server.py:3913-3926`）。

---

## 14. 权限审批如何冒泡到客户端

```
child runtime open ApprovalCallback
  → callbacks/tree(root) + subagents/list（profile lookup）
  → ApprovalGate.decide(profile)
  → ApprovalPrompts.ask → agere.approval_shown
  → PublicCallbackEntry → callback/call（client）
  → callback/result（client）
  → app_server/session/callback/result（child runtime）
```

- `SessionApiApprovalTransport.open_approvals` 读 root 的 `callbacks/tree`，保留每个 callback 的
  `session_id`；profile lookup 用 `subagents/list` 分页 BFS 找到 child 的 `config_name`
  （`agere/app_server/approvals/session_api.py:94-135`）。
- `ApprovalGate` 对 child session 取到 profile 后走规则；**profile lookup 失败或 child 未列出时
  fail closed，直接问用户**（`approvals/gate.py:76-82, 534-568, 983-1008`）。
- 只有需要用户决策的 approval 才由 `ApprovalPrompts.ask` 展示，生成 `agere.approval_shown`
  （`_approval_prompts.py:89-117`）。
- 客户端答复经 `callback/result` 回到 gate，再由 `SessionApiApprovalTransport.answer`
  发给 child 的 Session API callback —— 客户端答案不绕过 gate。
- `agents.spawn` 本身列在 never-gated tools；被审批的是 child 里那些受权限检查的工具调用
  （`agere/app_server/approvals/_tools.py:47-63`）。

---

## 15. ACP 路径的差异

- `AgereAcpAgent` 默认通过 `LocalHarnessHost.start()` 持有 `AppServerSession`；
  恢复时先 `replay_session_updates()`，实时事件由 `_forward_unsolicited_events()` 转换
  （`agere/acp/agent.py:698-720, 728-795`）。
- ACP 把 subagent effect 映射为一个 ACP **tool call，kind = `think`**；
  未完成时状态映射为 `failed`，metadata 可带 `agent`、`task`、`child_session_id`、
  `turn_count`、`response`（`agere/acp/session_updates.py:103-121, 371-389, 698-710`）。
- ACP **不**把 child Session 当独立会话流转发：它的 capability 只填 `callback_kinds`、
  `client_tools`，没有 `child_session_events`（`agere/acp/agent.py:835-845`）。
- 另一条独立维度是 Runtime 路径：app server 默认走 Session API，关掉开关才走保留的 direct path
  （`docs/adr/0020-runtime-access-through-the-session-api.md:5-18`）。
  「ACP vs app server」和「Session API vs direct」不是同一层的区别。

---

## 16. Hooks 与扩展

- Hook 类型只有 `post_agent`、`pre_agent`、`pre_tool`、`post_tool`、`notification`、
  `session_start`、`session_end`、`pre_llm`、`post_llm`（`agere/core/hooks/models.py:20-29`），
  **没有独立的 `subagent_*` hook**。
- `post_agent` 在主 agent 和每个 subagent 的 Turn 结束后都触发；`match = "main"` 只匹配 root。
  `session_start` 不为 subagent 运行，`session_end` 只针对 main session
  （`agere/plugins/builtins/agere/skills/agere/SKILL.md:959-969, 982-993`）。
- 想精确匹配 spawn，用工具 hook 的 `match = "agents_spawn"`，再从 `tool_input.config_name`
  区分类型；generic child 没有该字段。子代理继承父的 hook 配置，hook 事件写进子 session log，
  不传播到父 UI（同上 `:1010-1016`）。
- 内置 `_agents_md_hooks.py` 是 `post_tool_call` hook：`read_file` 后延迟注入新发现的子目录
  `AGENTS.md`；绑在 Session Core 上，subagent Core 继承 capability，所以也会执行
  （`agere/app_server/_agents_md_hooks.py:1-21, 279-304`）。
- 插件提供 sub-agent 走 `com.openagere.app/agents/*.toml`（见 §3.2）；`PluginToolDefinition`
  是另一回事，它只提供 tool schema/route，不是 sub-agent profile。
- 旧的自定义 Python tools（`~/.agere/tools/*.py`）已不再加载；`agents.spawn` 的描述
  也不能被旧 `prompts/task.md` 覆盖 —— 委派规则应写在 `AGENTS.md` 或 agent instructions
  （`SKILL.md:70-75, 465-469`）。
- target Runtime 目前不支持 plugins / hooks，调用会以 `target_runtime_unsupported` 拒绝
  （`docs/adr/0020-runtime-access-through-the-session-api.md:29-36`）。

---

## 17. 遥测

Runtime 的 OpenTelemetry instruments（`agere_local_harness/agere/_observability.py:14-22, 45-68, 111-164`）：

| 指标 | 关键属性 |
| --- | --- |
| `agere.harness.subagent.operation.duration` | `operation` = list \| spawn \| wait \| send_message \| interrupt \| close；`outcome` = failure \| success \| timeout；`recovering`；`backend=unified` |
| `agere.harness.subagent.active_turns` | `backend` |
| `agere.harness.subagent.recovery.failure` | `error.type`、recovery phase |
| `agere.harness.subagent.orphan.detected` | `orphan.reason=missing_parent_edge` |
| `agere.harness.subagent.notification.lag` | `outcome=completed\|failed\|interrupted` |

执行 span 名为 `subagent_operation`（`_controller.py:464-515, 2804-2847`）。
app server 侧的 `SubagentSteps` 只做进程内统计，投影为 `SubagentRun.steps` / `.model`。
未确认存在另一套 app-server 专属的 sub-agent analytics event registry
（`telemetry/record` 只有通用的 `sessionId/name/properties`）。

---

## 18. 测试覆盖

直接覆盖 agent/subagent 行为的测试（约 20 个），按层分组：

**Core / 配置**
- `tests/core/agents/test_agents.py` — `explore` 的类型与工具集、primary agent 选择
- `tests/core/agents/test_approval_policies.py` — subagent profile 保留自己的 tool rules，policy 不放宽
- `tests/core/agents/test_profile_layer_merge.py` — 内置 `explore` 的工具与 prompt
- `tests/core/hooks/test_hooks.py` — tool hook `match` 与 `post_agent` 的 agent matcher

**app server**
- `tests/app_server/test_agent_types.py` — 项目 subagent 同时 advertise/bind、plugin 名称冲突
- `tests/app_server/test_session_subagents.py` — 两条 Runtime 路径上的 read/wait/interrupt、状态、usage/cost
- `tests/app_server/test_session_api_subagents.py` — Session API 的并发、超时、重试、spawn 顺序
- `tests/app_server/test_unified_api_subagents.py` — child events、重试、消息留在子 session 序列中
- `tests/app_server/test_unified_api_subagent_reload.py` — 配置 reload 后新增/删除 agent type
- `tests/app_server/test_unified_api_subagent_resume.py` — root 恢复后 child 状态与事件序号
- `tests/app_server/test_subagent_permissions.py` — session 与 profile 取更严格者、审批共享
- `tests/app_server/test_child_session_events.py` — 只有声明 capability 的 client 收到 child events
- `tests/app_server/test_agent_socket.py` — child 调 client tool 时 caller 带 child/parent/root 信息
- `tests/app_server/test_plugin_owners.py` — subagent 的 plugin tool provenance 恢复
- `tests/app_server/test_agents_md_hooks.py` — 嵌套 AGENTS.md 注入
- `tests/app_server/test_host_hooks.py` — session-start context 只注入 main

**端到端 / 性能**
- `tests/e2e/test_programmatic_subagents.py` — `enable_subagents` 控制 `agents.spawn` surface
- `tests/e2e/agent_loop_characterization/test_subagents.py` — child 结果回到 parent model、唤醒等待中的 parent
- `tests/e2e/test_programmatic_agent_socket_subagents.py` — headless run 的等待/中断与 journal 导出
- `tests/scripts/perf/test_perf_shared_subagents.py` — shared-subagent workload 预算回归

相邻（不是 sub-agent 本身，但共享代码路径）：`tests/acp/test_session_updates.py`、
`tests/app_server/test_agent_switch_instructions.py`、`tests/app_server/test_client_tool_plugins.py`、
`tests/app_server/test_plugin_mention.py`。

未确认：是否有专门独立验证 `com.openagere.app/agents/*.toml` loader 的测试文件。

---

## 19. 架构约束（ADR）

| 约束 | 出处 |
| --- | --- |
| 扩展发现要 deterministic / lazy；扩展要声明调用、失败、cleanup 生命周期；内置名与 override policy 必须显式 | `docs/adr/0007-extension-mechanisms.md:5-13, 20-25` |
| Runtime 负责单 Session 执行，app server 负责跨 Session 协调与 hosting；每个 child 是独立 Session；Host 管 catalogue/creation/routing/process 资源，禁止另建执行 store/queue/scheduler | `docs/adr/0002-core-engine-and-delivery-surfaces.md:7-12, 23-27` |
| 新 agent capability 放 app-server feature module，复用 Runtime 能力；RPC 各有唯一 owner；改 Runtime/Core 前要说明缺失 primitive 与 scope | `docs/adr/0018-modular-app-server-capabilities.md:5-15, 27-32` |
| 工具 side effect 走声明的 permissions 与 Runtime approval path，不为普通工具调用新增专用 RPC | `docs/adr/0004-typed-permissioned-tools.md:5-7, 13-15` |
| 默认路径是 app-server → Session API；direct runtime path 是 rollback；child 继承 source runtime | `docs/adr/0020-runtime-access-through-the-session-api.md:12-18` |

根 `AGENTS.md:9-18` 要求架构改动先读 0002，新 agent capability 还要读 0018，
agents/subagents/hooks/custom tools/discovery 对应 0007。

使用约定（内置 `agere` skill）：sub-agent 面向模型、由模型自主委派，用户不能直接选；
`description` 的措辞会直接影响模型是否主动委派；profile 的工具与 skill 设置只能**收窄** parent；
审批作用于整个 session（`agere/plugins/builtins/agere/skills/agere/SKILL.md:1248-1327`）。

---

## 20. 读代码时容易踩的几个点

1. **`agere/agents.py` 不是 agent 定义** —— 只有两个枚举，schema 在 `agere/core/agents/models.py`。
2. **agent 文件是 TOML 不是 Markdown** —— 没有 frontmatter，没有 `.md` 解析。
3. **`Task` 工具和 `agents.spawn` 是两套东西** —— 前者是旧的 builtin，参数是 `task`/`agent`；
   后者是 Unified Harness 的 programmatic function，参数是 `name`/`message` + `instructions` 或 `config_name`。
4. **`session/subagents/*` 是 app server RPC，不是模型工具** —— 模型只有 `agents.*`。
5. **spawn 返回成功 ≠ 子代理跑完** —— 结果是后来的 notification。
6. **同名优先级**：`agent_paths` → 项目 `.agere/agents` → `~/.agere/agents`，先到先得；
   但内置 `default`/`explore` 可被有效文件覆盖，policy 覆盖在项目级被忽略。
7. **仓库根 `agere_local_harness/` 是构建产物** —— 源码在 `harness/runtimes/python/python/agere_local_harness/`。
8. **子代理不能开子代理** —— `max_depth: Literal[1]`，child Core config 里 `subagents` 直接 disabled。

---

## 21. 未确认 / 需要进一步核实

- 部署是否真的启用 `conversation_forking`：默认 `False`，且 Python 侧 `CoreSpawnInput`
  没有 `context` 字段、`SubagentModel` 是 `extra="forbid"`，该模式在这条 Runtime 链路上的兼容性需要核实。
- 旧 `Task` 路径能否执行 workspace / plugin 自定义 subagent（`TaskToolConfig.allowlist`
  默认只有 `["explore"]`）。
- 是否有独立测试覆盖 `com.openagere.app/agents/*.toml` 的 loader。
- 子 Session 是否另有一份独立的 app-server client lease。
- remote 插件的注入路径（标准 `from_harness_files` 把 `remote_dirs` / `remote_names` 设为空）。

---

## 22. 主要文件索引

```
agere/agents.py                                              AgentType / AgentSafety 枚举
agere/core/agents/models.py                                  AgentProfile 模型与内置 profile
agere/core/agents/registry.py                                TOML 发现、校验、覆盖规则
agere/core/agents/manager.py                                 agent 选择与过滤
agere/core/config/agere_schema.py                            enable_subagents / max_subagents 等
agere/core/tools/builtins/task.py                            旧 Task 工具
harness/core/src/core/features/subagents/tools.rs            agents.* 的模型侧 schema
harness/core/src/core/features/subagents/settings.rs         Mode（operations / forking / tree policy）
harness/core/src/core/features/subagents/prompts.rs          提示词段
harness/runtimes/python/python/agere_local_harness/agere/_subagents/
    _controller.py                                           SubagentController（2898 行）
    _configuration.py                                        child 配置与权限 ceiling
    _models.py                                               ChildSessionRecord / SubagentLimits
    _core_adapter.py                                         Core 形状 ↔ Runtime 形状
    _notifications.py                                        完成通知
    _results.py                                              agent_result 条目
    _closed_log.py                                           subagents-closed.jsonl
agere/app_server/_subagent_runs.py                           SubagentRun 投影与成本
agere/app_server/_session_api_subagents.py                   Session API 路径
agere/app_server/_subagent_permissions.py                    子代理权限收紧
agere/app_server/approvals/                                  ApprovalGate / session_api / rules
agere/app_server/protocol.py                                 session/subagents/* RPC
agere/acp/session_updates.py                                 ACP 投影（kind=think）
```
