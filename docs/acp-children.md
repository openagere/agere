# ACP 子代理执行与原生交接

当前支持本地 Session API。用户在主会话输入插件命令（如 `/agy`），Agere 直接在当前工作区以只读模式启动受信任的 ACP 适配器，并将过程与结果以原生方式呈现于主会话与 ACP 子会话。

## 命令与行为

- `/agy`（无参数）：在主会话显示英文状态与用法卡片（启动器状态、只读模式与子命令列表），不依赖原生模型可用性。
- `/agy <task>`：在当前工作区（`cwd = workspace`）以只读模式启动 AGY：
  - 主会话先出现一条原生 `SubagentEffectDetail` 提示行（`tool_name="acp.delegate"`）：运行中显示 `● Running AGY (plan)` 及淡灰 `→ <当前工具>` 单行进度；完成后自动持久化（支持 `agere --resume`）并随原生 `Worked for` 折叠；在主会话 `Ctrl+X` 导航到该行按 `Enter` 可直接跳进对应 ACP 子会话。
  - 主会话回复为干净的标准 Markdown 流式输出（无自定义横幅或特殊加载行样式）。
  - 纯分析 / 问答 / 检查类任务：直接结束，不强制弹出实施交接框。
  - 含显式修改/修复/实现指令的任务：结束后弹出确认框（默认首选 **Implement once**，插件支持 `review` 时提供 **Implement and review**，最后是 **Done**）。
- `/agy plan <task>`：只读规划，结束后不弹出实施交接框。
- `/agy review [scope]`：独立只读代码审查（默认审查当前分支相对 `main` 的改动），结束后不弹出实施交接框。

## 权限桥接与安全边界

- [ACP 客户端](../agere/app_server/_acp_children/_acp_client.py)：
  - 遵循 ACP 1.0：判空 `initialized.agent_capabilities`，支持 `modes` 与 `configOptions`（`category="mode"`）+ `ConfigOptionUpdate` 模式漂移拦截，识别 `-32000`（`AUTH_REQUIRED`）错误码，读取真实 `agere.__version__`，使用无弃用警告的连接协议类型。
  - 显式传入宿主环境快照（规避 SDK `default_environment()` 剥离 `HTTP_PROXY` / `SSL_CERT_FILE` / `NODE_EXTRA_CA_CERTS` / 凭证环境变量的问题）。
  - 单次工具拒绝优先选择 `reject_once`（回退 `reject_always`）；权限回调异常或回合取消时返回 `DeniedOutcome()`，绝不向子进程抛出 `-32603`。
  - 透传 `AgentThoughtChunk`、`ToolCallStart`/`ToolCallProgress`（含 `raw_input` / `raw_output` / `content` / `locations`）与 `ResourceLink` / `EmbeddedResource`，并在 `_progress.py` 中映射为强类型 `ShellEffectDetail` / `FileReadEffectDetail` / `FileSearchEffectDetail` / `WebFetchEffectDetail`。
  - **活跃感知分层超时**：初始化 `60s`、无工具空闲 `180s`、有运行中工具无输出 `600s`、总活跃时长上限 `1800s`；等待用户点击审批弹窗期间暂停所有空闲/总时长计时，且超时后精确返回失败原因（如正在运行的工具名）并发送 `session/cancel`。
  - `stderr` 在退出子进程上下文后有界排空并记录告警；`ChildActivityFeed.finish()` 会结算所有仍在运行中的工具条目并始终发布清空过期流式消息。
- [权限策略](../agere/app_server/_acp_children/_workflow.py)：
  - 复用 `analyze_shell_command_policy` 与默认敏感文件模式，严格拒绝 `{}`（PowerShell ScriptBlock）、`;`、`&&`、`||`、`>`、`<`、`$()`、反引号、`Invoke-Expression`/`iex`，统一剥离引号后再解析命令与参数，拦截 `rg --pre`、`sort -o`、`find -exec/-delete`、`git branch/tag` 写操作与合并短选项、`git diff --no-index`、`git grep -O` 以及工作区外或敏感文件路径（`.env`、`~/.ssh/*`、`*.pem` 等）。
  - 只读模式下硬拒绝 `edit` / `delete` / `move` / `switch_mode`；且**禁止** `auto_approve` 未经确认自动放行不安全的 `execute` / `fetch` / `other`。审批弹窗标题会直接展示具体命令或目标（单行截断），并提供 **Allow once** / **Allow all for this session** / **Deny**；选择 **Allow all for this session** 后，本会话后续非写操作请求全部自动放行（写操作与模式切换仍硬拒绝）。在 TUI 中，已审批的 `perm-*` 行默认折叠并直接展示目标与结果，连续审批自动归组为 `Answered N approvals`，回合结束后随原生 `Worked for` 收起。
- 隔离启动器通过 `AGERE_ACP_<ADAPTER>_RUNNER` 配置（连字符规范为下划线，工作区外可执行文件绝对路径；Windows 支持 `.exe`/`.cmd`/`.bat`，POSIX 校验 `X_OK`）。

## 实施交接与复审

- 实施交接前记录真实 Git 工作区基线快照（`HEAD` + `status --porcelain` 文件摘要）。
- **Implement and review** 复审范围同时汇总翻页后的 `written_paths` 与相对基线的 `git diff` / 未跟踪变更文件；`_review.py` 支持剥离 Markdown JSON 代码块围栏，确认上限为 64 KiB。
- 若原生模型不可用，只读 `/agy` 与用法卡片仍可正常执行；仅在用户确认移交原生模型实施时才校验模型可用性。
- 底层 `app_server/session/external/*` 能力族已按 [ADR 0020](adr/0020-runtime-access-through-the-session-api.md) 正式注册到 `procedures/session.py`；原未使用的预取证 / 回环 MCP 死代码已移除。

## 验收

1. 单元测试与运行时集成测试：`tests/app_server/test_acp_child_*.py`、`tests/core/plugins/test_plugin_agent_execution.py`、`tests/test_maturin_backend.py`。
2. `agere-tui` 展示：主会话通过原生 `SubagentEffectDetail` 提示行呈现并可按 `Enter` 直达子会话；底部 Rail 保留独立 `● N ACP` 入口与圆角列表框；子会话增量刷新保留运行中命令预览、计时与工具组折叠，与主会话一致。
