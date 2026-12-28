# ACP 子代理的只读规划路径

当前支持本地 Session API。用户手输插件命令，Agere 先调查并确认外发内容，ACP 子代理交回计划。未验证的执行器、缺少模式或工具能力的适配器，以及过期的授权均应终止本次委派。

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
~~~

- [命令解析](../agere/app_server/_plugin_commands.py)使用会话实际加载的插件。commands/list 中的 cwd 不参与命令选择。手输和客户端引用都重新解析。队列保存命令标识与版本，编辑时重新绑定，提升时复核。其他会话发来的消息不能发起委派。
- [主回合](../agere/app_server/_acp_children/_workflow.py)通过原生 read_file 检查提示中指定的相对路径和常见项目说明。最多检查四个文件，按任务关键词与声明位置提取有限行。文件摘要来自读取结果，引用指向当次工具调用的历史条目。摘要为规则提取，尚未接入主模型的多轮探索。
- [委派](../agere/app_server/_acp_children/_coordinator.py)逐次询问是否把摘要和所列完整文件交给指定接收方。批准后复核工作区、插件和文件版本。空摘要、外发拒绝或证据过期时，启动次数为零。
- [子回合](../harness/runtimes/python/python/agere_local_harness/agere/_subagents/_controller.py)沿用子代理配额、登记、回执及终态观察。首个模型步骤之前绑定外部驱动。主模型和子模型都不需要进行额外推理。原生子任务仍由原来的通知路径交接。
- [工具端点](../agere/app_server/_acp_children/_mcp_server.py)只在本回合监听回环地址。只接受清单中的文件路径，原生工具仍要经过子会话权限。核验返回正文和文件版本后只传输文本，拒绝原生错误及其他字段。结束时撤销令牌、取消在途调用并关闭监听。适配器自身提出的本地操作请求在此规划路径下拒绝。
- [结果提交](../agere/app_server/_acp_children/_child_run.py)逐块提交正文。正常结束要求 end_turn 和非空答案。主回合回读该子回合的已提交答案并与流式内容核对，只展示一次。原生中断会通知 ACP，初始化未完成时也可取消。失败或取消不会授权执行。

## 接入适配器

在[受信任描述表](../agere/core/plugins/_execution.py)登记适配器名、程序和固定参数。插件只能引用已批准的适配器。入口子词 plan 是宿主语法，适配器实际模式 ID 由 plan_mode 映射。后续接 Codex 或 Claude Code 时，先验证它们所用 ACP 适配器的模式 ID、鉴权、HTTP MCP、取消及隐藏推理处理，再增加描述和插件样例。

配置宿主进程环境变量 AGERE_ACP_&lt;ADAPTER&gt;_RUNNER，提供工作区外受信任程序的绝对路径。Windows 要求 exe。AGY 使用 AGERE_ACP_AGY_RUNNER，固定参数为 acp --sandbox --disable-telemetry。运行目录为空的临时目录。临时目录、参数以及 MCP 的文件清单都不能代替操作系统隔离。隔离启动器需要自行限制文件访问、网络和凭据。此仓库没有交付经过验证的系统级隔离实现。设置启动器意味着信任其执行这些限制。

## 验收与后续

1. [运行时集成测试](../tests/app_server/test_acp_child_runtime.py)覆盖直接输入、队列、审批、拒绝、真实 HTTP MCP、跨工具的流式文本、首条子会话事件和中断。测试使用临时文件和本地模拟 ACP。适配器进程无需真实账号。
2. 在 agere-tui 的 POSIX 终端测试中检查 conversation/acp_* 场景。界面场景使用测试服务端。宿主实际审批与子会话订阅另由 Python 集成测试验证。
3. 在可隔离环境里完成已登录 AGY 的全链路测试。分别验证拒绝、同意、补读、取消、断线和权限撤销。当前尚未验证真实厂商的完整模型回合。
4. 实施前持久化父委派、子回合、代次、已批准计划和作用范围，原子消费结果并验证崩溃恢复。在这之前，两个入口都停在计划。后续再开放搜索、写入和复审。独立计划进度与适配器本地工具卡片、客户端动态命令菜单也未完成。
