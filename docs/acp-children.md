# ACP 子代理执行与原生交接

> **文档版本基准**：`agere v0.1.0` / `agere-tui v0.1.0` / `agy-plugin v0.2.0` · 关联文档：[生态全景架构](agere-ecosystem-architecture.md) · [插件与技能系统](plugins-and-skills.md) · [审批与安全边界](approvals-and-security.md)

当前支持本地 Session API。用户在主会话输入插件命令（如 `/agy`），Agere 直接在当前工作区以只读模式启动受信任的 ACP 适配器，并将过程与结果以原生方式呈现于主会话与 ACP 子会话。

关于任务分工与四档审批策略，见[ACP 任务和审批策略设计](acp-approval-design.md)。

## 命令与行为

- `/agy`（无参数）：在主会话显示英文状态与用法卡片（启动器状态、只读模式与子命令列表），不依赖原生模型可用性。
- `/agy <task>`：在当前工作区（`cwd = workspace`）以只读模式启动 AGY：
  - 主会话先出现一条原生 `SubagentEffectDetail` 提示行（`tool_name="acp.delegate"`）：运行中显示 `● Running AGY (plan)` 及淡灰 `→ <当前工具>` 单行进度；完成后自动持久化（支持 `agere --resume`）并随原生 `Worked for` 折叠；在主会话 `Ctrl+X` 导航到该行按 `Enter` 可直接跳进对应 ACP 子会话。
  - 主会话回复为干净的标准 Markdown 流式输出（无自定义横幅或特殊加载行样式）。
  - 纯分析、问答或没有识别出明确写操作的任务直接结束。自然语言判断使用启发式规则，可用显式的 `plan` 子命令保证只读。
  - 含显式修改/修复/实现指令的任务：结束后弹出确认框（默认首选 **Implement once**，插件支持 `review` 时增加两种复审选项，最后是 **Done**）。
- `/agy plan <task>`：只读规划，结束后不弹出实施交接框。
- `/agy review [scope]`：独立只读代码审查（默认审查当前分支相对 `main` 的改动），结束后不弹出实施交接框。

- `/agy ask <task>` 强制只读问答。`/agy implement <task>` 明确要求生成计划并提供实施选项，两者均跳过自然语言意图判断。
- `/agy continue <task>` 在新的只读 ACP 会话中追问。仅引用本次打开的会话中首组和最近两组公开问答，每组保留问题前 2,048 字符与答复前 8,192 字符。不会传递思考、工具记录或授权。普通任务成功后替换旧的问答上下文。
- `/agy resume <task>` 请求适配器加载上一会话。只使用本次 Agere 会话中适配器返回的 ID，支持 `session/load` 且重新确认只读模式后才发送任务。回放消息不重复计入答复。若不支持恢复或会话失效，可用 `/agy continue <task>` 追问。
- `/agy refine <task>` 使用公开问答和新约束调整计划，修改前再次展示实施选项。
- `/agy retry` 在新只读会话中重试最近一次失败或未完成的请求。连续失败时保留原始问题和追问上下文，重试提示仅在内存中保存，最多 64 KiB。重试不恢复任务级授权，也不重复实施。自动复审的重试只返回审查结果，不覆盖普通问答上下文或恢复 ID。
- `/agy doctor` 连接启动器并验证协议、创建会话和切换只读模式，同时显示原生实施模型可用性及适配器模型/思考深度信息。不会发送任务或发起交互登录。
- `/agy model` 通过专用 RPC（`acp/models/read`、`acp/models/update`）打开与内置 `/model` 一致的底部选择器，不启动对话 Turn、不显示 Turn 转圈。首次探测或 `/agy model refresh` 在**单个 ACP 会话内**一次性拉取全部模型及其 `thought_level`，并按 `(runner 路径, mtime, size)` 持久化缓存在 `$AGERE_HOME/acp_model_cache.json`；后续打开秒出，选择模型后若该模型返回多个 `thought_level` 选项则零等待切换到二级思考深度选择（`Esc` 返回上一级），否则直接保存为适配器默认（例如部分编排器模型不提供 `thought_level`）。
- `/agy model refresh` 重新探测并更新目录缓存。`/agy model reset` 仅清除偏好并保留目录缓存。偏好写入默认可写配置层的 `[acp_adapters.<adapter>]`，通常是用户配置文件。反馈显示实际保存位置或仅在内存中生效的状态。管理员强制配置优先。后续任务、恢复会话和复审都读取合并后的配置。
- 受信任的 ACP 启动器仍要求位于普通项目工作区之外；当工作区为用户主目录（或其上层目录）时，允许位于标准用户级安装目录（如 Windows `%LOCALAPPDATA%` / `%APPDATA%`、Unix `~/.local/bin` / `~/.cargo/bin` / `~/Library/Application Support`）内的启动器，但仍拒绝主目录根目录或 `Downloads` 等非安装目录下的裸可执行文件。
- `/agy permissions` 显示当前主会话审批策略、执行者、工作区、弹窗模式、会话授权与拒绝记录。`/agy permissions revoke <id>` 撤销一条决定，`/agy permissions reset` 清除授权。`/agy reset` 同时清除续问上下文、恢复 ID 和重试提示。已有会话历史保持原样。
- `/agy permissions detailed` 在后续可记忆的请求上显示站点、命令、读取程序、会话允许及拒绝选项。`/agy permissions simple` 恢复简洁弹窗，保留已有授权。重置权限时一并恢复简洁模式。

## 一次确认的两种范围

任务确认与工具授权相互独立。选择自动修复仍遵守原生模型的工具审批策略。

| 实施选项 | 当前任务会执行的操作 |
| --- | --- |
| **Implement once** | 只实施和验证 |
| **Implement and review** | 实施并复审，遇到阻塞项时再询问是否修复 |
| **Implement, review and fix** | 实施并复审，原生模型独立核实阻塞项后最多修复一次，最后再审一次，全程只确认一次实施范围 |
| **Done** | 保留答复并结束 |

只有当前任务的有效阻塞报告才能触发已授权的修复。取消、部分完成、证据不足、权限被拒、报告无效或任务已被其他工作取代时停止。手动确认实施或修复后、自动修复和后续复审开始前，宿主都会重新解析启动器。启动器路径发生变化、不可用，或工作区、插件版本发生变化时，停止旧任务的交接。重启后不会自动恢复执行。

默认弹窗提供 **Allow once**、**Allow for this task**、**Deny**。无法安全复用的操作只显示单次允许和拒绝。详细模式在可记忆的请求上提供会话选项。切换弹窗模式不会改变主会话的审批策略。

| 主会话策略 | AGY 规划和审查 | Agere 实施和验证 |
| --- | --- | --- |
| Ask | 已验证的基础读取自动处理，其他未授权请求询问 | 按原生工具规则询问 |
| Accept Edits | 与 Ask 相同 | 按原生编辑工具规则批准编辑 |
| Smart Approve | 需要确认且能验证的只读 Shell 检查交给原生分类器。分类失败时询问，网页读取沿用独立规则 | 使用原生智能审批 |
| Auto Approve | 自动覆盖可记忆的只读检查和简单网页读取，无需再选 Allow all | 使用原生自动审批 |

每个请求都按当前模式和权限重新检查。宿主将可识别的文件、命令和网页请求交给主会话权限解析器，禁用工具与明确拒绝优先。敏感或越界操作、脚本、测试运行器、格式化工具和未知工具不能凭外部会话授权自动运行。明确的编辑、删除、移动和切换模式请求在 AGY 规划或审查阶段直接拒绝。适配器仅接收单次决定。组织禁用自动审批时，详细模式也不提供 Allow all，已有的全局读取许可暂停生效。

- **Allow for this task** 覆盖本任务的规划与后续复审，授权同一读取程序或同一网站。仅可精确授权的检查绑定原命令与工作目录。下个任务重新询问。
- **Allow this site for session** 按协议、主机和实际端口限定。任务授权、会话授权和拒绝记录都忽略域名大小写，省略默认端口和显式指定默认端口（HTTP 80、HTTPS 443）视为同一网站。不同协议、子域名和非默认端口分别处理。
- **Deny for session** 记住对原命令或当前网站的拒绝决定，优先于更宽的任务级和会话级许可。命令按完整命令文本匹配。适配器更换命令字段、显式指定同一工作区根目录、补充安全的文件位置或已知的展示和超时元数据时，原决定仍然有效。

Allow all 开启后，仍需确认的请求会在弹窗中说明原因。可记忆的检查包括根目录中的两条简单 Git 状态或差异检查（如 `git status; git diff --stat`）、带引号的简单正则搜索（如 `rg -n "class (A|B)" src`）和已验证子目录中的简单文件读取与 Git 检查。Windows 下此类正则搜索使用双引号。组合检查逐段校验，子目录检查使用实际工作目录，均不提供按程序名扩大授权的选项。

网站授权复用内置网页工具的 URL 校验。只有 URL 字符串或仅包含 URL 和可选 GET、HEAD 方法的请求能复用授权。请求体、自定义请求头和其他额外字段仍需确认。带凭据、端口无效或超过 2,048 个字符的地址不能使用记忆授权。符合策略的 HTTP(S) 请求可以选择 **Allow all for this session**，后续符合条件的网页请求无需逐次确认。对通过只读检查但默认需要询问的命令（如 `jq . data.json`），**Allow this command for session** 仅记住原命令和参数，**Allow this reader for session** 允许同一读取程序使用不同参数。每次都重新检查选项、文件路径与敏感模式。通用脚本、无法确认目标的操作、敏感或越界读取保持逐次审批。会话授权仅保存在宿主内存中，关闭、回退、切换工作区或重新绑定插件与启动器后清除。

## 权限桥接与安全边界

- [ACP 客户端](../agere/app_server/_acp_children/_acp_client.py)：
  - 遵循 ACP 1.0：判空 `initialized.agent_capabilities`，支持 `modes` 与 `configOptions`（`category="mode"`）+ `ConfigOptionUpdate` 模式漂移拦截（`set_config_option` 返回值必须回显请求的模式，否则视为不可用；`required_mode` 在发起切换前设置，切换期间到达的漂移通知同样拦截，设置模型和思考深度后逐次确认只读模式，发送任务前再次检查取消和错误状态），识别 `-32000`（`AUTH_REQUIRED`）错误码，读取真实 `agere.__version__`，使用无弃用警告的连接协议类型。
  - 创建会话遇到 `-32000` 时，用户可选择适配器声明的登录方法。仅调用所选 ID 的 `authenticate` 一次，然后重试创建会话一次。取消、未声明方法或仅提供终端登录时停止，不执行第三方终端命令。
  - `max_turn_requests` 保留已经输出的内容，标明部分完成，不交接实施或触发下一轮复审。
  - 子会话展示计划、上下文用量和最终 token 统计，图片使用内联附件，音频和二进制资源显示类型或资源引用。活动视图保留最近更新的 256 个工具。启用会话日志时，已结算的委派在根会话的 `tool-calls.jsonl` 中按子会话 ID 记录展示内容，包括工具类型、状态、耗时、计划、图片和用量。原始思考和工具参数、标题、输出仅供实时展示，不写入新增的子会话活动记录。旧记录恢复时同样过滤，不改写旧文件。恢复时按子会话读取，跳过损坏的行。主回复沿用运行时历史。分叉不会复制源子会话的展示记录，回退后只显示仍可访问的子会话，删除会话时随工具记录一起清理。
  - 适配器声明 `sessionCapabilities.close` 时，在关闭子进程前发送 `session/close`；未知的 `_` 扩展通知静默忽略（不回报 `method_not_found`），扩展请求返回带真实方法名的 `-32601`。
  - 子进程环境使用显式白名单（系统/区域/终端变量、代理与 CA 根、`XDG_*`），宿主凭据（`DEEPSEEK_API_KEY`、云与 VCS 令牌等）不传入第三方适配器；启动器需要更多变量时自行设置。
  - 宿主只发送 `allow_once` 或 `reject_once`，适配器缺少对应选项时拒绝，绝不扩大为永久授权；权限回调异常或回合取消时返回 `DeniedOutcome()`，绝不向子进程抛出 `-32603`。
  - 透传 `AgentThoughtChunk`、`ToolCallStart`/`ToolCallProgress`（含 `raw_input` / `raw_output` / `content` / `locations`，`diff` 与 `terminal` 内容块同样解析）与 `ResourceLink` / `EmbeddedResource`，并在 `_progress.py` 中映射为强类型 `ShellEffectDetail` / `FileReadEffectDetail` / `FileSearchEffectDetail` / `WebFetchEffectDetail`；增量更新缺少 `status` 时保持已知状态，已结算工具不会回到运行中。
  - **活跃感知分层超时**：初始化 `60s`、无工具空闲 `180s`、有运行中工具无输出 `600s`、总活跃时长上限 `1800s`；`timeout_seconds` 为可选的统一上限（未设置时使用分层默认值，设置时对各层取 `min(layer, timeout_seconds)`）；等待用户点击审批弹窗期间暂停所有空闲/总时长计时，且超时后精确返回失败原因（如正在运行的工具名）并发送 `session/cancel`。
  - 分块持续读取 `stderr`，仅在失败日志中保留有界尾部。正常结束、异常和取消都清理本次启动的进程树。Windows 使用 Job Object，POSIX 使用独立进程组。
- [权限策略](../agere/app_server/_acp_children/_permissions.py)：
  - 命令标题仅供展示。自动放行和复用授权都要求适配器提供明确的命令字符串或唯一的命令字段。默认自动审批和按读取程序授权要求工作目录解析为工作区根目录。明确授权的部分简单检查支持已存在且通过校验的工作区子目录。只允许经过校验的已知展示和超时元数据。字段冲突、未知参数或目录无法确认时逐次询问。
  - 复用 `analyze_shell_command_policy` 与默认敏感文件模式。除上文限定的 Git 双命令和带引号的搜索表达式外，禁止自动放行 `{}`（PowerShell ScriptBlock）、`()`（PowerShell 子表达式）、`;`、`&&`、`||`、`>`、`<`、`$()`、反引号、`@`、`^`、控制字符、`Invoke-Expression`/`iex`，统一剥离引号后再解析命令与参数。每个命令段（含管道过滤器，如 `sort`）都执行策略检查：拒绝 `requires_approval`（`rg --pre`、`sort -o`/合并短选项/长选项缩写、`find -exec/-delete`、`git show/log/diff --textconv/--show-signature/--remerge-diff/--help/--output` 等）与 `reads_recursively`（`rg --hidden`、`grep -r`、`diff -r`），校验 `option_path_values`（如 `grep -f/etc/passwd`、`git diff -O/etc/passwd`、`git grep -f/etc/passwd`）与 PowerShell `-Flag:value` 冒号绑定参数，并对放行的全部 `git` 子命令（含 `show`/`blame`/`grep`/`branch`/`tag` 等）检查仓库本地配置中的可执行辅助程序；`git branch/tag` 写操作、`git diff --no-index`、`git grep -O` 以及工作区外或敏感文件路径（`.env`、`~/.ssh/*`、`*.pem` 等）同样拒绝；Windows 下放行安全的 `dir /b` 与 `findstr /i /n` 等简单开关，但拒绝 `findstr /s` 与 `/g:/f:/d:`；`echo` 不再自动放行。带通配符、变量展开、PowerShell 递归参数或显式可执行路径的命令也需要确认。
  - 只读模式下硬拒绝 `edit` / `delete` / `move` / `switch_mode`；`read` 未提供可校验路径（`locations` 与已识别的 `raw_input` 路径字段均为空）时降级为确认，且会校验 `raw_input` 中的字符串路径与敏感模式。**禁止** `auto_approve` 未经确认自动放行不安全的 `execute` / `fetch` / `other`。审批弹窗展示命令、路径或去掉查询参数和片段的 URL。在 TUI 中，已审批的 `perm-*` 行默认折叠并直接展示目标与结果，连续审批自动归组为 `Answered N approvals`，回合结束后随原生 `Worked for` 收起。
- 隔离启动器通过 `AGERE_ACP_<ADAPTER>_RUNNER` 配置（连字符规范为下划线，工作区外可执行文件绝对路径；Windows 支持 `.exe`/`.cmd`/`.bat`，POSIX 校验 `X_OK`）。

## 实施交接与复审

- 实施交接前记录 Git 工作区基线，包括 `HEAD`、暂存区摘要和已修改、未跟踪文件的内容摘要。暂存区摘要包含工作区内的路径、文件模式、对象 ID、冲突阶段和实际已暂存的变更路径，能区分 `git add -N` 标记的空文件和正式暂存的空文件。普通文件按内容流式计算 SHA-256。
- 确认实施前再次比较工作区与基线。即使磁盘内容不变，等待期间暂存、取消暂存或替换暂存内容也会使原确认失效。每轮复审单独记录实施后的暂存区摘要，复审结束和修复开始前再次核对。暂存区变化本身不能作为任务写入证据。无法获得可靠的 Git 基线时仍可只读复审成功写入的文件，关闭自动修复选项。
- 相对基线的变更只统计**本次新增或再次改动**的路径：交接前已脏且未再改动的文件不再误报，未跟踪目录里的新文件、删除的未跟踪文件和恢复至 HEAD 的文件也能检出。
- 复审范围汇总翻页后的成功写入记录（`write_file.path`、`edit.file_path`）。只将可归因于任务的写入加入修复范围，排除越界和符号链接。只有文件相对实施基线仍有变化，且当前内容摘要与最后一次成功写入的预期内容一致，才允许自动修复。校验兼容不同换行符。文件已恢复、被其他修改覆盖、缺少写入证据或只有 Git 差异时只读复审。仅暂存区有变化时不会自动修复。若基线中干净的文件已暂存删除，同一路径下重新出现的文件也只读复审。新仓库创建第一次提交后仍可识别已跟踪文件。二次复审保留首轮范围和阻塞项。
- 自动复审的 `blocking` 记录包含工作区相对路径 `file`、从 1 开始的行号 `line`、严重程度 `severity`（`high` 或 `critical`）、描述 `description` 和该行原文片段 `evidence`。逐条核对并去重。自由文本、证据不匹配和范围外的报告仅展示，不触发修复。复审结束和修复开始前检查文件摘要，拒绝过期结论。
- `_review.py` 支持 Markdown JSON 代码块，复审报告上限为 64 KiB。证据不足时返回 `inconclusive`。二次复审的 `checks` 按首轮阻塞项顺序逐项标记 `resolved`、`unresolved` 或 `unverifiable`。只有全部明确解决且没有新阻塞项才接受 `pass`。
- 若原生模型不可用，只读 `/agy` 与用法卡片仍可正常执行；实施交接前校验模型可用性。
- 本地运行时通过 Session API 的 `subagent_registered` 事件携带类型化的 `externalExecution`。旧版 `agere.subagent_registered` 仍可回放，旧数据中的元数据损坏时保留子会话 ID。
- 本地 Session API 路径通过 `app_server/session/hostEffect/record` 保存已结束的宿主操作，运行中的进度只通过事件发布。`external/create` 返回子会话和回合 ID，不返回 `nativeTools`。
- Agere 独立维护 [Session API 源定义](../harness/session_api/)。按 [ADR 0020](adr/0020-runtime-access-through-the-session-api.md) 运行 `uv run scripts/refresh_session_api.py` 更新副本，再用 `uv sync --all-extras` 重新构建本地运行时。

## 验收

1. 单元测试与运行时集成测试：`tests/app_server/test_acp_child_*.py`、`tests/core/plugins/test_plugin_agent_execution.py`、`tests/test_maturin_backend.py`。
2. `agere-tui` 展示：主会话通过原生 `SubagentEffectDetail` 提示行呈现并可按 `Enter` 直达子会话；底部 Rail 保留独立 `● N ACP` 入口与圆角列表框；子会话增量刷新保留运行中命令预览、计时与工具组折叠，与主会话一致。
