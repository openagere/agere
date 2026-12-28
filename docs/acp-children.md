# ACP 子代理规划与原生执行交接

当前支持本地 Session API。用户手输插件命令，Agere 先调查并确认外发内容，ACP 子代理交回计划。`/agy plan` 始终在计划处结束。`/agy` 支持单独确认后在同一主回合交给 Agere 实施。未验证的执行器、缺少模式或工具能力的适配器，以及过期的授权均应终止本次委派。

## 边界

~~~mermaid
flowchart TD
    T[agere-tui · Main / Agents / ACP] <-->|会话协议与审批| A[App Server]
    P[插件 agent TOML] --> B[宿主适配器注册表与命令解析]
    B --> A
    A --> W[PlanningTurn · 调查与外发确认]
    W --> D[delegate · 核验与子回合管理]
    D --> C[ACP Client]
    C <-->|stdio| X[受信任启动器中的 ACP 进程]
    X -->|带回合凭证的本机 HTTP| M[MCP 服务]
    M -->|调用前后核对路径与版本| S[Session API]
    W --> S
    D --> S
    S --> R[Runtime · 子会话控制器与回合驱动]
    R --> F[原生工具 · 权限 · hooks · 历史]
    R -->|注册与状态事件| A
    C -->|计划计数和脱敏工具状态| A
    W -->|核对已提交的子回合答案| H{实施确认}
    H -->|仅计划或拒绝| E[显示计划并结束]
    H -->|确认并复核通过| S
    R -->|交接回执写入后| N[原生主模型继续当前回合]
    N --> F
    N -->|用户已选择复审且实施成功| Q{会话空闲且仍是最新回合}
    Q -->|是| V[新的复审回合 · 重新读取变更并询问共享]
    V --> D
    Q -->|否| E
~~~

- [命令解析](../agere/app_server/_plugin_commands.py)使用会话实际加载的插件。commands/list 中的 cwd 不参与命令选择。手输和客户端引用都重新解析。队列保存命令标识与版本，编辑时重新绑定，提升时复核。其他会话发来的消息不能发起委派。
- 服务端在本地 Session API 的 runtime 快照中发布 pluginCommands，重载后整体替换。TUI 从中构建菜单，提交时附带 commandRef。旧客户端仍可手输。
- [调查](../agere/app_server/_acp_children/_investigation.py)优先看用户点名的相对路径和项目说明。目录扫描最多检查 2,048 个条目，选取最多 96 个源文件名，跳过隐藏路径、链接和常见敏感文件，在 Git 仓库中核对忽略规则。每轮最多读六个文件，每个限 256 KiB。会话当前模型通过辅助请求从候选名称及首批摘录中挑选后续文件，再汇总假设、问题和验收条件。两次请求均使用当前会话的模型提供方，发生在向 ACP 共享之前。模型失败时保留已核验的本地摘录。
- 文件正文通过原生 read_file 获取。服务端核对结果摘要与文件版本，引用对应回合的工具历史。模型无权自行提供引用、扩大文件范围或批准授权。
- [委派](../agere/app_server/_acp_children/_coordinator.py)逐次询问是否把摘要和所列完整文件交给指定接收方。批准后复核工作区、插件和文件版本。空摘要、外发拒绝或证据过期时，启动次数为零。
- [子回合](../harness/runtimes/python/python/agere_local_harness/agere/_subagents/_controller.py)沿用子代理配额、登记、回执及终态观察。首个模型步骤之前绑定外部驱动。ACP 运行期间，子会话不会再启动原生模型。原生子任务仍由原来的通知路径交接。
- search_file 使用同一受限 read_file，单次查一个已授权文件，查询为 1 至 128 个字符的区分大小写的字面串。最多返回 20 行带行号的片段。适配器不能传入正则、目录或 shell 命令。
- [工具端点](../agere/app_server/_acp_children/_mcp_server.py)只在本回合监听回环地址。握手期间可发现工具，只在指定模式下运行提示时接受调用。MCP 输入 schema 只列出已批准的路径。调用前和返回时检查会话绑定，即便命中重试缓存也要复核。原生工具仍要经过子会话权限。核验返回正文和文件版本后只传输文本，拒绝原生错误及其他字段。结束时撤销令牌、取消在途调用并关闭监听。适配器自身提出的本地操作请求在此规划路径下拒绝。
- [结果提交](../agere/app_server/_acp_children/_child_run.py)逐块提交正文。正常结束要求 end_turn 和非空答案。主回合回读该子回合的已提交答案并与流式内容核对，按最终状态决定交接。原生中断会通知 ACP，初始化未完成时也可取消。失败或取消不会授权执行。

## 交接与恢复

1. [ACP 客户端](../agere/app_server/_acp_children/_acp_client.py)串行投递 SDK 通知。结束前等待已收到的更新，拒绝协议版本不符、只读模式不匹配和运行中切换模式。工具状态按调用 ID 合并，每回合最多保留 256 个工具标识。计划快照整体替换。对客户端仅发布可选的 `PublicChildSession.progress`，复用 `session/childSessionUpdated`、快照和原有事件序号。进度不进入回答、模型上下文和持久化历史。
2. 计划命令、拒绝实施、超过 16 KiB 的计划均不会进入实施。原生提问工具向用户显示任务、工作区、已验证输入和计划全文。确认调用 ID 绑定父子会话与回合 ID、命令版本、摘要、文件版本及原文。子回合 ID 标识本次执行，旧代次不可用。确认后再次读取子回合结果，检查工作区、命令及引用文件版本。
3. [Runtime](../harness/runtimes/python/python/agere_local_harness/agere/_session_api_transport.py) 的内部 `app_server/session/external/handoff` 只接受主回合。沿用已有的会话与回合身份请求和接受响应。驱动在已完成的原生工具边界封闭输入，复用 Session API 回执存储记下确认调用 ID，再唤醒原本等待的模型步骤。重复请求被拒绝。计划和确认保留在工具历史中，恢复时不会根据展示数据重新实施。
4. 外部驱动断开后，未交接步骤不得调用模型。重启时以中断结束未完成的委派，包括已交接但仍在运行的主回合。再次实施前需检查工作区。回执保证交接至多一次，无法保证任意外部副作用恰好执行一次。实施沿用原生会话工具权限，证据清单限制向 ACP 共享的文件，不构成原生模型的写入白名单。

## 实施后复审

1. 仅当插件声明 review，实施确认才提供 **Implement and review**。选择 **Implement once** 不安排复审。服务端保留用户所选选项和证据版本，等原生回合成功结束。若已有其他工作、来源回合不再是最新、工作区或绑定变化，复审失效。该请求只保存在内存中，重启不重放。
2. [服务端](../agere/app_server/_unified_harness_backend_adapter.py)用用户选项原文开启独立回合。重新读取原有证据中已变化的文件和源回合历史中已成功写入或编辑的文件。历史检查限前 500 条，无法覆盖任意 shell 写入、删除或未读取的文件。复审仅对本次列出的当前文件有效。再次同意共享后才创建新的 ACP 子会话，沿用只读模式、流式输出、权限和中断路径。
3. [复审报告](../agere/app_server/_acp_children/_review.py)必须提供一致的 verdict、blocking 和 advisory。无效报告不会触发修复。首轮有阻塞时，用户可以拒绝、只修复一次或选择 **Fix and re-review**。第二轮后始终结束并报告未解决项。每次修复和再次共享均独立确认。

## 接入适配器

在[受信任描述表](../agere/core/plugins/_execution.py)登记适配器名、程序和固定参数。插件只能引用已批准的适配器。入口子词 plan 是宿主语法，宿主固定适配器的计划模式 ID，插件的 plan_mode 必须与其一致。后续接 Codex 或 Claude Code 时，先验证它们所用 ACP 适配器的模式 ID、鉴权、HTTP MCP、取消及隐藏推理处理，再增加描述和插件样例。

配置宿主进程环境变量 AGERE_ACP_&lt;ADAPTER&gt;_RUNNER，提供工作区外受信任程序的绝对路径。Windows 要求 exe。AGY 使用 AGERE_ACP_AGY_RUNNER，固定参数为 acp --sandbox --disable-telemetry。运行目录为空的临时目录。临时目录、参数以及 MCP 的文件清单都不能代替操作系统隔离。隔离启动器需要自行限制文件访问、网络和凭据。此仓库没有交付经过验证的系统级隔离实现。设置启动器意味着信任其执行这些限制。

## 验收与后续

1. [运行时集成测试](../tests/app_server/test_acp_child_runtime.py)覆盖直接输入、队列、审批、拒绝、真实 HTTP MCP、跨工具的流式文本、首条子会话事件和中断。测试使用临时文件和本地模拟 ACP。适配器进程无需真实账号。
2. 在 agere-tui 的 POSIX 终端测试中检查 conversation/acp_* 场景。界面场景使用测试服务端。宿主实际审批与子会话订阅另由 Python 集成测试验证。
3. 在可隔离环境里完成已登录 AGY 的全链路测试。分别验证拒绝、同意、补读、取消、断线和权限撤销。当前尚未验证真实厂商的完整模型回合。
4. 已配置隔离启动器且允许发送一次合成测试请求时，可设置 AGERE_TEST_LIVE_AGY=1，运行 `uv run pytest -n 0 tests/app_server/test_acp_child_runtime.py -k test_live_agy_approved_read`。这会调用真实服务，可能产生费用。随机标记只写在临时文件里，须从返回内容中找到该标记。默认测试跳过此项。
