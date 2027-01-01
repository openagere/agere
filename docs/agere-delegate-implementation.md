# Agere Delegate 实施方案 · 从受限会话到 TUI 多 Agent 观察

**状态**　工程设计，尚未实现。基线为 Agere `8292f1d`、同级仓库 openagere/agere-tui `d505318` 和工作区内的 [Delegate 1.1 产品设计](agere-delegate-design.md)。本文补充实现与验收细节，发生差异时按本文的实施决策评审。所有新增命令、方法、能力名和文件均为拟议名称。

**交付目标**　用户在 Codex、Claude Code 或 ACP 编辑器中发起只读调查。Agere 使用用户批准的低成本模型，同一调查链继续使用同一个根 Session。用户随时另开 `agere`，在已有 Agents 列表切换到外部调查，回看工具动作和证据。关掉 TUI 后任务照常完成。主 Agent 只需消费有出处的短答案。

[实现边界](#architecture) · [会话和留存](#session) · [执行与证据](#execution) · [MCP 和 ACP](#adapters) · [观察通道](#observer) · [Rust TUI](#tui) · [开发与发布](#delivery)

## 1. 先做哪些决定


| v1.1 的问题              | 实施决定                                             | 放行证据                          |
| -------------------------- | ------------------------------------------------------ | ----------------------------------- |
| 一个 Host 能否承载多调查 | 单一不可变进程环境，每个绑定一个独立 App Server 连接 | 两个根并发、交错取消、配置不串用  |
| 委派历史能否隔离         | 显式生命周期角色，普通入口默认不可见也不可操作       | 精确 ID、搜索、恢复、异常退出测试 |
| 查看进程身份             | 先做真实发行版双进程验证，无法验证时禁用观察         | Windows、Linux、macOS 分平台记录  |
| 跨轮 S1 重名             | 会话内唯一 ID 与本轮允许集合同时校验                 | 旧 ID、过期文件、伪造引用被拒     |
| TUI 分层                 | 以当前五 crate 工作区为准                            | 依赖检查、交互场景与 golden       |
| 语法检索                 | 字面量窗口为基础能力，语法边界可降级                 | 无 grammar 时仍可完整执行         |
| 结构化提交               | 先验证最终 JSON，终止型工具有独立门槛                | 成功提交后无额外模型请求          |
| 工作区变化               | 显式根优先，动态根必须唯一且可重新鉴权               | 空列表、失败和撤销不回退          |
| 缓存与用量               | 保持历史前缀，按轮核算，区分窗口、读取、写入         | 原始账单字段与归一化结果对照      |
| 同源调查分组             | 可信宿主绑定优先，可选 group_ref 只影响展示          | 分组不能授予续接、查看或控制权    |

**首个可交付闭环**只做固定根 MCP、受限根会话、字面量预取、证据验证、可续接的同步结果。**完整首版**再交付动态根、独立并行、ACP 委派、通用 Skill、只读观察与 TUI。首版不做后台任务找回、写代码、Shell、跨设备共享、向量库或新守护进程。观察的技术验证与首个闭环并行安排，避免到最后才发现平台不可用。

<a id="architecture"></a>

## 2. 进程和模块边界

```mermaid
flowchart LR
    C[Codex / Claude Code] -->|MCP stdio| M[agere-mcp]
    E[ACP 编辑器] -->|ACP stdio| A[agere-acp --delegate]
    M --> H1[执行进程 A · LocalHarnessHost]
    A --> H2[执行进程 B · LocalHarnessHost]
    H1 --> S1[调查 1 · Session A1]
    H1 --> S2[调查 2 · Session A2]
    H2 --> S3[调查 3 · Session B1]
    H1 -. 脱敏事件 .-> V[查看端 App Server]
    H2 -. 脱敏事件 .-> V
    V <-->|公开 JSON-RPC| T[独立 Agere TUI]
```

两条实线入口是替代关系。每个执行进程拥有自己的 ProcessServices。虚线表示数据流，观察连接由查看端主动建立。查看端不持有执行连接，不加入模型上下文。一个进程的并发上限为 2，两个进程合计可能为 4。跨进程硬费用上限依赖 Provider 或已有外部配额。

### 2.1 代码落点


| 现有入口                                                                                                                          | 改动和职责                                                                                                                                                                 |
| ----------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [pyproject.toml](../pyproject.toml)、[ACP 入口](../agere/acp/entrypoint.py)                                                       | 新增 agere-mcp 入口及 ACP 显式委派模式。普通 ACP、现有 MCP 客户端和 CLI 启动不加载委派依赖                                                                                 |
| [local.py](../agere/app_server/local.py)、[host.py](../agere/app_server/host.py)、[client.py](../agere/app_server/client.py)      | 复用内存 JSON-RPC 连接和 Host 关闭路径，按调查绑定独立连接                                                                                                                 |
| [server.py](../agere/app_server/server.py)、[protocol.py](../agere/app_server/protocol.py)                                        | 注册单一 delegation 方法族、能力、公开请求与错误。执行接口仅限可信内部委派连接，不向一般连接开放                                                                           |
| [ProcessServices](../agere/app_server/_process_services.py)                                                                       | 惰性持有进程级准入、绑定与观察服务，在既有 close 流程停止接收并回收。调用方仅注入所需能力                                                                                  |
| 拟新增 agere/app_server/delegation/                                                                                               | models.py 定义领域契约，_service.py 编排，_policy.py 解析授权，_scheduler.py 管理配额，_evidence.py 负责片段与结果，_observation.py 负责公开投影。按阶段加入，避免空壳模块 |
| [配置 Schema](../agere/core/config/agere_schema.py)、[AgentProfile](../agere/core/agents/models.py)                               | 配置只解析一次。建立受限根执行策略，不直接启动 SUBAGENT 类型的 Explore                                                                                                     |
| [后端适配](../agere/app_server/_unified_harness_backend_adapter.py)、[Session API 路径](../agere/app_server/_session_api_path.py) | 仅在现有能力不足时扩展通用隔离或终止语义，不向 Runtime 注入 MCP、ACP 或 TUI 业务逻辑                                                                                       |
| [ACP Agent](../agere/acp/agent.py)、[事件映射](../agere/acp/session_updates.py)                                                   | 独立受限打开路径，共用 ACP 消息编码，不继承普通会话的外部工具或原始回放                                                                                                    |

遵循 [0001](adr/0001-architecture-principles.md)、[0002](adr/0002-core-engine-and-delivery-surfaces.md)、[0004](adr/0004-typed-permissioned-tools.md)、[0005](adr/0005-layered-configuration.md)、[0006](adr/0006-local-sessions.md)、[0007](adr/0007-extension-mechanisms.md)、[0009](adr/0009-app-server-boundary.md)、[0018](adr/0018-modular-app-server-capabilities.md)、[0019](adr/0019-process-services.md)、[0020](adr/0020-runtime-access-through-the-session-api.md) 和 [0023](adr/0023-shared-app-server.md)。保留私有执行路径。新增观察角色及 Runtime 隔离原语须在对应变更前完成边界评审。

### 2.2 Host 复用和连接归属

[LocalHarnessHost._process_for](../agere/app_server/local.py#L125) 约束同一 Host 的 sandbox、client_tools、user_config 对象身份和 project_instructions 值。适配器启动时固定这些参数。不得每轮深拷贝一份配置传给同一 Host，也不能让后创建的工作区覆盖进程级配置。

1. 适配器从同一个 LocalHarnessHost 为新调查调用 connect，得到独立 AppServerHost。每个连接最多附着一个根。进程内的可信角色在构造连接时传入，不接受 wire 参数自称可信。普通 session/start 不得通过传 kind 获得委派待遇。
2. 适配器维护连接级不透明引用到公开客户端的映射。App Server 掌握政策、真实会话归属、序列化与配额。新请求先经准入，再由绑定连接的会话宿主打开受限根。明确区分建立连接、创建根、运行 Turn。不得在服务端处理函数内同步回调自身 RPC。
3. 同一引用复用原连接。每次调用由公开客户端发送 delegation/run。不同调用各自拥有独立请求 ID。若现有连接不能在长 RPC 期间处理取消，采用内部短请求接受 + 事件等待 + 精确取消，外层 MCP 仍只返回一次结果。禁止单个请求占住取消所需的读取循环。
4. 只有会话级差异才能共用 Host。若不同根要求不同进程沙箱或配置，则拒绝不兼容绑定并提示按项目独立注册。不得绕过 _process_for 检查。进程退出先停止准入、停止订阅、取消活动轮、关闭各连接，最后关闭 Host 一次。

<a id="session"></a>

## 3. 会话、配置和权限

### 3.1 三种引用、两个作用域


| 标识                         | 用途                                       | 禁止用途                                    |
| ------------------------------ | -------------------------------------------- | --------------------------------------------- |
| group_ref，可选              | 服务端发放，按当前连接和工作区归组独立调查 | 不授予读取、续接、控制或跨域权限            |
| session_ref                  | 同一调查链的模型历史续接                   | 不能当底层 Session ID、查看凭据或全局查询键 |
| viewId                       | 查看端按连接生成，选择一条授权投影         | 不能用于执行端 API                          |
| run_id / turn_id / effect_id | 一次调用、模型轮次、工具动作               | 不能假设三者一一对应                        |

**MCP 行为表**


| 输入                   | 处理                                                           |
| ------------------------ | ---------------------------------------------------------------- |
| 无任一引用             | 建新调查。可信对话标识存在时沿用该对话的展示组，否则创建匿名组 |
| 仅 session_ref         | 在原组原 Session 串行追加，复核工作区、出站策略和权限版本      |
| 仅 group_ref           | 原组中新建独立调查，允许并行，不复制历史                       |
| 二者都有               | 必须指向同组，冲突时拒绝，不能换组或迁移历史                   |
| 引用失效或来自其他连接 | SESSION_UNAVAILABLE，不猜最近会话，不透露目标是否存在          |

两个引用均由服务端随机生成，至少 128 位。通用 MCP 不保证有对话 ID。两个首次并行请求可能先显示为两个组。要保证归组，第一条完成后再传回其 group_ref。严格隔离环境要求宿主提供可信对话绑定或按对话独占连接。ACP sessionId 直接绑定一条调查；多条独立链使用多个 session/new。不得通过同一目录、来源名或组名自动拼接上下文。

### 3.2 生命周期与持久化

```text
检查授权 → 临时绑定 → 等待同链空闲 → 准入 → 预取
  ├─ 可证明的精确定位或未命中 → 零 Turn 结果
  └─ 需要模型 → 首次打开或复用根 → 运行 → 验证 → 返回
终态 → 保留空闲绑定 → 到期 / 断连 / 授权撤销 → 回收
```

零 Turn 也有 run_id、活动摘要和可续接绑定。尚未开根时返回 session_reused=false。首个模型轮如需前次定位，必须重新验证有界定位记录后再注入，不能假设已经有模型历史。每个绑定最多保留最近 16 次调用摘要，超过部分标示省略，文件正文不进入观察目录。

[SessionKind](../agere/app_server/protocol.py#L564) 当前仅 NORMAL 和 EPHEMERAL，后者承担预热语义。新增 DELEGATED 属于生命周期角色，不能只加枚举或复用预热逻辑。同步检查 [首次使用与启动处理](../agere/app_server/_unified_harness_backend_adapter.py#L3169)。持久化前就确定角色，旧记录缺失字段按原兼容约定处理，未知新角色不能按普通会话放行。


| 路径                                                              | DELEGATED 行为                                                                   |
| ------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| 普通 list、continue、最近会话、标题、搜索、导出、fork、跨会话发送 | 查询源过滤，分页计数不泄漏。按 ID 的直接路径也验证权限                           |
| 普通 resume、恢复中断轮次、后台唤醒                               | 不自动接管或继续。精确恢复仅限仍有效的执行绑定                                   |
| 新会话统计、标题生成、自动摘要、远程同步                          | 普通路径关闭，禁止旁路调用其他模型                                               |
| 外部查看                                                          | 只通过授权投影，禁用原始 transcript、隐藏推理和通用 Session RPC                  |
| 旧版本读取新记录                                                  | 首选独立受限存储命名空间或已有兼容性门禁。不能证明旧客户端不可见时禁用持久化模式 |

**留存选择**　默认 ephemeral。应由 Runtime 明确支持无持久化历史，不能用“退出后删文件”冒充。若只支持临时受限存储，必须明确其磁盘语义，要求无落盘的项目拒绝模型执行。session_ttl 可选，建议默认 24 小时，从末次终态计。空闲引用默认 30 分钟、每进程 8 个，和磁盘 TTL 分开。到期先撤销访问，再由现有存储所有者在启动和周期清理时检查活动租约、删除会话及关联产物；失败记录脱敏诊断并重试。无跨重启自动恢复。崩溃后仍须验证普通入口不可见、不会自动重跑。

### 3.3 可信配置和动态工作区

```toml
[delegation]
enabled = true
allow_local_observation = true
max_concurrency = 2
max_result_tokens = 2400
timeout_ms = 60000

[delegation.routes]
explore = ["cheap-coder"]
trace = ["cheap-coder"]
summarize = ["cheap-long"]

[[delegation.workspaces]]
root = "/work/shop"
allowed_providers = ["approved-eu"]
allow_local_observation = true
retention = "ephemeral"
```

示例依赖用户已有别名，两个别名须解析到获准的 Provider。默认总开关和观察关闭。管理员强制值优先，可信用户配置显式授权，仓库内容不能增加授权。根目录规范化后去重，重叠授权无法唯一确定时拒绝。全局观察、工作区观察和当前查看者权限必须同时允许。校验供应商解析后的真实端点、转发和凭证来源，不能只比较别名。实施时核对 Settings Manager 和 Le Chat Web 托管配置 Schema / allowlist，记录是否需要变更。

- 固定模式取 --root 与授权根、可用宿主 roots 的交集。动态模式只在宿主没有声明 roots 能力时允许使用启动 cwd。声明后返回空、错误、超时或多义结果均不得回退。协议初始化完成后才能请求 roots/list。
- [roots/list_changed](https://modelcontextprotocol.io/specification/2025-11-25/client/roots) 触发授权版本失效。新调用前重查，执行中在读取、模型发送和结果交付前确认授权仍有效。撤销时取消、冻结旧链、清除观察投影，已经发送的数据无法收回。
- 权限不能只靠 system_prompt。[Session 参数](../agere/app_server/protocol.py#L498) 显示 access_roots 不加载项目上下文，但允许读写。原型先用可信空工作目录和授权访问根，配合专用只读 search/read 工具，禁止项目配置、AGENTS.md、Skills、Hooks、外部 MCP、Shell、网络工具、隐式标题和未授权压缩。若启动时仍注入内容，先补 Session API 隔离能力。
- 实际打开文件时复核目标与根身份。覆盖符号链接、Windows junction、UNC、ADS、大小写、非普通文件和并发替换。拒绝敏感文件并在发送前检查片段。使用项目平台工具和路径类型，工作区相对路径在 wire 上统一为 /。诊断不得包含源代码、问题正文、引用或凭证。

<a id="execution"></a>

## 4. 一次调用的执行契约

### 4.1 准入、调度和取消

沿用 [v1.1 §6](agere-delegate-design.md#L566) 的限制。所有阶段共用从收到请求起的单调时钟 deadline，默认 30 秒、上限 60 秒，至少留 2 秒收尾。排队总计最多 8 项，每进程运行 2 项，每 Provider 最多 2 项。等待同链前序最多 min(15 秒，剩余时间 − 2 秒)，资源准入最多 min(3 秒，剩余时间 × 20%)，时间不足立即返回 BUSY。使用单一有界队列，按最早可运行项出队，同链 FIFO。等待同链或 Provider 时不占用全局执行许可。

1. 校验、查绑定、预留队列位置。请求进入后锁定权限版本与用户预算。排队时取消只移除该请求。
2. 预取使用有界本地资源。先估计需要的模型槽位，等待时释放执行槽。不要为不调用模型的精确检索占住 Provider 配额。
3. 首次模型调用按配置顺序过滤权限、窗口、能力和预算，锁定 Provider、模型、工具定义和提示版本。跨意图若当前模型未获准，返回 ROUTE_CONFLICT。已发送历史后不自动切换 Provider。仅明确未发送或被明确限流拒绝时允许一次安全重试，所有尝试计入预算。
4. 同一 Session 同时只有一个活动 Turn。跟进问题不能用 turn/steer 注入正在执行的轮次。取消用预期 Session 与 Turn 定位，stale_turn 结束旧请求处理，不追杀新 Turn。断连和超时走同一取消路径。未确认终态前保留资源占用，隔离无法停止的绑定。
5. 完成、取消、超时通过同一终态提交点竞争。提交结果后迟到事件不得覆盖终态。调用方断连不重放未知计费请求。独立跟进必须使用新 run_id。宿主重复发送新的工具请求不能假设天然幂等。

### 4.2 预取、证据与终止

**起步能力**　复用可约束的本地搜索和读取能力，先按 anchors 字面量匹配，再按精确符号、文件位置与稳定路径顺序去重。每次最多扫描 5000 文件、64 MiB、200 命中，返回正文不超过 64 文件和 2 MiB。另给首轮种子建议 6 个片段、每处 40 行、合计 3000 输入 Token，按剩余窗口缩小。未显式提供关键词时不做无边界全仓库正文注入。

**语法增强**　当前 pyproject 直接声明 tree-sitter 与 Bash grammar，不能推定所有语言可解析。先上线固定窗口，有对应 grammar 时再惰性对齐到含命中行的最小语法块，超长、语法错误、文件过大、加载失败回落固定窗口。优先评估 Python、Rust、TypeScript，新增依赖单独评审。预检索截断不能返回 exhaustive=true。

**精确查找**　原有 anchors 只是提示，不足以证明用户要求纯字面量搜索。补一个可选参数 literal_only，默认 false，仅允许 explore、恰好一个非空 anchor。true 表示用户只需该字面量在指定范围的出现位置。完整扫描零命中才返回 no_match。命中过多返回 partial 并标注截断。普通语义问题即使预取零命中也不能直接断定功能不存在。若维持原 Schema 不加此字段，则关闭自然语言零命中早退。

**证据账本**　在每个逻辑绑定中分配单调递增的 S1、S2……，计数器随绑定存活，不能每轮重置。每个 run 只认可该轮实际提供给模型的 ID。记录规范相对路径、闭区间行号、内容指纹与可选符号。先检查权限并在同一次安全读取中取得内容和指纹，交付前复核。重读成本计入预算。变化、删除、权限收紧或引用不在集合中时撤销依赖的结论。前轮证据重验后重新分配 ID。无法恢复编号高水位时拒绝续接。


| 步骤                       | 正确行为                                                 |
| ---------------------------- | ---------------------------------------------------------- |
| R1 的 S1 指向 auth.py      | 允许引用 S1，回填真实路径和行号                          |
| R2 的首次读取指向 store.py | 分配 S2，引用 S1 返回 unknown_snippet                    |
| R2 重验 auth.py            | 分配 S3，只允许 S2、S3                                   |
| 文件在提交前改变           | 相关证据和结论作废，仍有证据则 partial，否则 NO_EVIDENCE |

**最终提交**　保持 [v1.1 §7](agere-delegate-design.md#L632) 的 Draft、角色规则和安全提示。首个闭环先调用最终文本 JSON 校验器。工具调用能力验证后再启用 submit_report，两个入口共用同一校验器。一次 Turn 最多允许一次结构化修正，错误只含字段和允许的 ID。成功提交必须原子固化结果、关闭后续工具和模型调用、完成正常 Turn 终态。不得把 interrupt 伪造成成功。若 Session API 无此语义，保留 JSON 路径并单独评审通用终止原语。无工具能力且预取不够时只能报告证据不足。

### 4.3 结果、成本和缓存

复用 [v1.1 §4 的 Result](agere-delegate-design.md#L376)，新增可选 group_ref。服务端生成状态、证据、统计、引用和活动计数。summary 不能引入 findings 未支持的事实。observed 和 inferred 分开。引用真实不代表语义正确，主 Agent 修改前复查决定性行。超出上限先删低相关事实、清理孤立证据、重排 refs，再缩短摘要，禁止字符串截断 JSON。


| 情形                         | 输出                                         |
| ------------------------------ | ---------------------------------------------- |
| 已验证且问题已回答           | complete，至少一组证据                       |
| 有可用证据但超时、截断、缺失 | partial，列出具体 gaps                       |
| 授权范围完整字面量搜索无结果 | no_match，注明搜索方法和范围                 |
| 无可靠结论                   | failed，稳定错误码，不能把错误解释成否定结论 |

每次调用最多 6 次模型请求、16 次工具操作、累计 32K 输入和 4K 输出。预留计入历史、工具定义、预取、重试和修正。模型请求前检查实际剩余额度，硬金额不可计算时拒绝。模型未调用可确认用量为零，采集不到填 null。使用 [现有统计](../agere/app_server/models.py) 和 [计价逻辑](../agere/utils/pricing.py)，补齐 Provider 响应解析、Runtime 用量、公开统计和结果字段的缓存写入链路。缓存读取若已包含在总输入内，不能重复加价。写入和推理单价按供应商口径处理，未知费用不得显示为零。

保持系统提示、角色顺序、工具和模型稳定。优先限制新增工具输出，默认不重写旧消息。接近上下文或预算上限时比较保留历史与重算前缀的成本，在 Runtime 支持下才裁剪或压缩，禁止直接篡改历史记录。压缩也须受出站策略和本轮预算约束。无法安全完成则返回 BUDGET_EXCEEDED。缓存读取量、写入量、会话复用分别显示，不能由 Session ID 推断命中。

<a id="adapters"></a>

## 5. 外部接入和用户反馈

### 5.1 MCP 与通用 Skill

拟提供 `agere-mcp --root /work/shop`，动态模式省略 --root。按 [v1.1 §3](agere-delegate-design.md#L269) 注册唯一工具 agere_delegate。沿用 inputSchema 的长度、数组、超时、结果限制和未知参数拒绝规则。新增 group_ref 使用 session_ref 相同字符集和长度，literal_only 为严格布尔。公共输入和输出从唯一类型生成，新增参数随工具发现发布，Skill 先检查宿主实际暴露的字段。

首轮工具参数：

```json
{
  "intent": "trace",
  "question": "从 refresh_session 追到持久化写入，指出每一跳和未能验证的绑定。",
  "paths": ["src/auth"],
  "anchors": ["refresh_session", "save_token"],
  "max_result_tokens": 1200
}
```

假设返回 session_ref 为下列示例值，第二轮只需发送新增问题：

```json
{
  "session_ref": "m2r3V5wQe8Z7dNk4sU6P0x",
  "intent": "explore",
  "question": "沿用上轮入口，定位验证刷新失败的测试。",
  "paths": ["tests/auth"]
}
```

若第一轮目录曾被作为严格信息隔离边界，第二轮不得携带旧历史跨域。本例 paths 只限定本轮新读取和证据，两个目录均需属于同一已授权数据域。

- stdout 仅协议，按 [MCP Tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) 输出 structuredContent 和兼容文本。单份结果默认 1200 Token，硬限 12 KiB，实测双份是否均进入主上下文。元数据不承载秘密。未知方法走协议错误，已识别工具执行失败用 isError=true。
- 只有传入 progressToken 时才按 [Progress](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/progress) 发送阶段、动作计数与脱敏消息，普通更新每秒合并一次，未知总量不报百分比。宿主不渲染也能用最终结果。取消关联原请求，不依赖另加轮询工具。
- 一份通用 SKILL.md 源，使用 [v1.1 §5](agere-delegate-design.md#L504) 的触发条件。追加规则为同链传 session_ref，独立并行仅传 group_ref，不从仓库文本取引用；已知位置一两次短读本地完成；一次用户目标建议最多三次委派、总返回 3600 Token、一次定点补查。权限拒绝不得换通道绕过。工具不存在时按宿主正常许可工作，不自动安装。

### 5.2 ACP 委派入口

拟提供 `agere-acp --delegate [--root PATH]`。当前 [普通 ACP 打开路径](../agere/acp/agent.py#L819) 会传递客户端工具和 MCP servers，因此委派模式在打开前分流。普通 ACP 不发布到观察目录。

1. initialize 只声明真实支持能力。session/new 核验 cwd，创建逻辑绑定。modes 或 configOptions 中只选一种作为意图状态的主来源，避免双写。默认 explore。文本首行 @trace 等只覆盖当次调用，按 v1.1 §0.2 解析。
2. file URI 解码、规范化并按授权根复核。接受授权文件引用，读取经核验的磁盘版本。内嵌正文、编辑器未保存内容与磁盘不一致时明确拒绝或提示保存，禁止悄悄分析错误版本。拒绝远程 URI、二进制及未经批准的附加工具。
3. session/prompt 经相同调度器只启动一次。以 [ACP Tool Calls](https://agentclientprotocol.com/protocol/tool-calls) 发 tool_call 和 tool_call_update，按动作 ID 合并。最终 agent_message_chunk 含结论和证据。session/cancel 只终止本轮。不能恢复受限历史时不声明 load。
4. 沿用 [UsageUpdate](../agere/acp/agent.py#L2049) 的 used=context_tokens、size=context_window。本轮输入、输出、缓存和费用通过命名空间化 _meta 或观察投影传递。对实时和重放同时过滤 rawInput、rawOutput、content，避免原始日志进入宿主。

<a id="observer"></a>

## 6. 跨进程观察协议

### 6.1 平台验证是发布门槛

[现有访问检查](../agere/app_server/_shared_access.py#L277) 和 [启动器](../agere/cli/launcher.py#L179) 的信任对象不同。Python 解释器身份、同用户名、进程名、命令行或自报 build 均不能独立证明查看端是受信任的 Agere。现有 connect 规则保持不变，不让 ACP、MCP 直接接入共享写服务，不使用 loopback token 通道作兜底。

**首选验证路线**　执行端只在授权开启后发布独立只读端点，沿用 [运行目录](../agere/app_server/_run_dir.py)、[对端进程](../agere/app_server/_peer_process.py) 和 [Windows 管道](../agere/app_server/_shared_pipe.py) 的可复用能力。单独的 observe_delegation 握手和方法白名单。双方检查本机用户、登录隔离、受支持构建、进程身份与授权范围，拒绝不满足现有后代检查的进程。对端身份须与实际连接绑定。登记文件只含随机实例、版本和端点定位，不含源码、路径清单或 session_ref。

**原型失败分支**　若 wheel、源码或 Windows 启动方式无法验证 Python 查看进程，只在对应环境关闭观察并展示原因。另行评审由可信原生启动器在创建私有查看端时授予受限观察连接的可行性，含凭证传递、子进程继承、撤销与共享查看端兼容性。评审通过前不启用该备选。不降低现有共享服务校验，不将本机任意 Python 解释器加入白名单。


| 平台    | 必须保留的运行证据                                                                      |
| --------- | ----------------------------------------------------------------------------------------- |
| Windows | 正式 exe 与开发环境实际进程链、命名管道 ACL、用户与连接身份、退出和重启、拒绝未授权查看 |
| Linux   | 私有目录与 socket 权限、对端进程识别能力、缺少所需内核功能时安全退化                    |
| macOS   | 实际发行方式、对端身份与授权校验、断线重连和旧构建拒绝                                  |

发布记录按平台和安装方式分别标记支持、不可用、未验证。即使 TUI 订阅失败，MCP 或 ACP 仍正常交付结果。不得在未通过的平台宣传完整观察功能。

### 6.2 公开数据流和一致性

执行端从已授权公开事件提取动作，补充预取和排队阶段；不复制 Runtime 私有事件日志。查看端按连接再次过滤，生成 viewId。即使查看端 App Server 被多个 TUI 共享，也不得共享未过滤的目录结果。只在当前工作区允许观察时启动发现，空 Main 也可按启动项目查询，项目不明确时不展示全局目录。


| 拟议方法           | 请求                        | 响应或通知                                                |
| -------------------- | ----------------------------- | ----------------------------------------------------------- |
| delegation/list    | project 绑定、cursor、limit | items、nextCursor、目录 watermark，首次查询建立目录通知   |
| delegation/watch   | viewId                      | subscriptionId、最近一页、watermark、beforeCursor         |
| delegation/changed | 服务端通知                  | scope、subscriptionId 或目录版本、seq、变更类型与脱敏内容 |
| delegation/history | viewId、beforeCursor、limit | 早期页面和下一游标                                        |
| delegation/unwatch | subscriptionId              | 幂等解除详情订阅，不停止执行                              |

目录和详情的序号分别维护。跨执行端不能直接比较各自的事件 ID。查看代理为每个投影分配独立递增 seq，过滤无权事件不制造虚假缺口。watch 原子捕获快照、水位和后续流。先到通知短暂缓冲，安装快照后只接受当前订阅且 seq 大于水位的事件；跳号、过载或实例变更重新获取快照。游标绑定连接、视图和版本，失效时从首屏重取。

```json
{
  "jsonrpc": "2.0",
  "method": "delegation/changed",
  "params": {
    "scope": "detail",
    "subscriptionId": "sub_18",
    "seq": 43,
    "kind": "effectUpdated",
    "entry": {
      "runId": "r_3",
      "effectId": "e_7",
      "status": "completed",
      "title": "读取 src/auth/store.py",
      "location": {"path": "src/auth/store.py", "start": 12, "end": 16}
    }
  }
}
```

- 一次只订阅一条详情，其余只更新行摘要。目录每页 50 行，详情每页 100 项，单页最多 256 KiB。订阅缓冲达到 256 项或 512 KiB 时合并更新或重同步。观察者不得反压执行流。
- 保留最近 16 次调用的有界脱敏观察记录，每绑定额外设 1 MiB 上限，按最旧完整调用淘汰。当前轮过大时保留计数和终态，标注省略。分页只取可见保留窗口，不承诺无限历史。观察不延长引用或磁盘寿命。
- 区分断连与撤权。断连显示“离线，状态未知”，保留授权仍有效的最后快照。撤权立即撤回行、缓存和订阅。已退出的生产者不保证能被新开的 TUI 找回。首版不提供观察端写操作。

<a id="tui"></a>

## 7. agere-tui 五 crate 实施图

[ADR 0016](adr/0016-rust-cli-delivery-surface.md) 的薄客户端与单向状态原则仍适用。单 crate 描述与当前同级仓库 Cargo.toml 不一致。按 agere-tui/AGENTS.md 和实际依赖方向实施，不在 Python 仓库复制 Rust 源码。


| 位置，均相对 agere-tui 仓库      | 改动                                                                                        |
| ---------------------------------- | --------------------------------------------------------------------------------------------- |
| crates/agere-protocol            | 仅放跨客户端共享能力或通用协议类型。增加可协商的 delegationObservationV1 能力，缺失视为关闭 |
| crates/agere-client/src/protocol | 定义实际使用的方法、分页、请求和通知类型，客户端归一化传输错误与连接代次                    |
| crates/agere-tui-core            | 新增纯状态、行标识、序号处理与 Action → Effect。无 I/O、无终端依赖                         |
| crates/agere-tui-ui              | 需要共享的只读标签、状态、窄屏布局使用现有主题，避免重复造列表组件                          |
| crates/agere-tui/src             | 结合 subagents、ui_event 和现有 rail，接入异步效果及输入路由。首版不迁移全部旧组件          |

### 7.1 复用视图，不混淆会话类型

目前 `subagents/list.rs` 的 rows 为 Vec<PublicChildSession></publicchildsession>，selected_session_id 为 Option<String></string>，MAX_ROWS 为 7。直接追加外部子项会污染 active_batch、历史读取、停止命令和本地会话生命周期。建议保留现有本地状态，增加只用于显示和选择的组合行模型：

```rust
enum AgentTarget {
    Main,
    Child(String),
    External { connection_epoch: u64, view_id: String },
}
```

- `subagents/list.rs` 继续维护本地 active_batch。组合列表按 Main、本地子项、External 展示。分组标题不可被选中。稳定键跟随选中项，不能仅记数组下标。外部行不加入 known_session_ids 或 batch_session_ids。
- `subagents/view.rs`、`fetch.rs`、`transcripts.rs` 保留 Child 现有 session/read 管线。External 走 watch/history，专门映射公开动作，禁止用 viewId 冒充 session_id。每次切换增加选择代次，忽略旧详情回包，旧订阅若迟到建立则立即释放。
- `subagents/stop.rs`、输入分发、鼠标和快捷键统一检查目标类型。External 禁止发送、停止、审批、原始输出、重试和模型切换。不能因失焦把按键落到 Main。Ctrl+C 遵循本地退出语义，永不向外部派发中断。
- `ui/subagent_list.rs` 和 Agents 入口响应授权外部行，即便无本地子项也可打开。保持原列表视口、滚动、点击、提示和颜色规范。切回 Main 恢复草稿、滚动和焦点。翻看历史时不自动跳到底部。

### 7.2 交互验收稿

```text
Agents · shop
  Main conversation
  Explore · local tests                        running
  External
  Codex · OAuth 调查
    认证调用链                          #2     running
    测试夹具                            #1     complete
  Editor · ACP
    数据库迁移                          #1     idle
```

```text
Codex · 认证调用链                         只读
  ✓ #1 定位刷新入口                        2.1s
  ▾ #2 追踪写入路径                        继续上轮
      ✓ 搜索 save_token                    4 处匹配
      ✓ 读取 src/auth/store.py             12–16 行
      · 核实依赖注入绑定

  本轮输入 6.4K · 缓存读取 4.1K · 写入未知
  在发起端取消任务
```

可信来源缺失时显示 MCP 或 ACP，分组标题只取脱敏短名。区分排队、运行、部分完成、未命中、失败、取消和离线。切换明细不创建 Turn，不收费。列表不有界增长，旧项目切换、策略撤销、断开时清理对应缓存。

<a id="delivery"></a>

## 8. 按可独立验证的变更交付


| 批次 | 仓库 / 依赖                        | 范围                                                      | 合并门槛                                                                |
| ------ | ------------------------------------ | ----------------------------------------------------------- | ------------------------------------------------------------------------- |
| A1   | agere                              | 假 Provider、双 Host 连接、受限根和 SessionKind 验证      | 两链不同根、交错取消、零旁路、历史不可从普通路径读出                    |
| A2   | agere + TUI 发行环境，可与 A1 独立 | 真实进程身份与只读握手验证，不接真实模型                  | 三平台安装矩阵有结论，未证明的组合默认关闭                              |
| B    | agere，A1 后                       | 配置、权限、生命周期、固定根 MCP、JSON 最终输出、单链续接 | 两种宿主真实冒烟，复用证据，取消不误伤，禁用后无启动副作用              |
| C    | agere，B 后                        | 有界队列、动态根、预取、独立链、group_ref、证据校验与提交 | 根撤销、并发、旧引用、重试和限额测试通过。终止型工具与 grammar 分别开关 |
| D    | agere，B 后                        | ACP 模式、通用 Skill、用量与缓存核算                      | 普通 ACP 回归、原生和文本路径一致、无原始回放泄漏                       |
| E    | agere，A2 和 B 后                  | 只读投影、发现、代理、方法能力和协议 fixtures             | 乱序、断线、撤权、慢观察者、协议旧版本回退                              |
| F    | agere-tui，E 契约冻结后            | 五 crate 接线、外部分组、详情、导航、只读与 golden        | 对照真实 Producer 联调，关闭 TUI 不影响调用，旧服务端无 UI 退化         |
| G    | 两仓，C 至 F 后                    | 真实项目对照实验、文档、内置技能、分平台发布              | 功能和费用阈值、兼容矩阵、回滚演练均有记录                              |

A1 失败时只保留本地受限检索原型。A2 失败不阻塞 B 至 D，不能据此宣布完整 TUI 观察已交付。B 必须包含最小证据校验和权限测试。E 的测试先用固定事件驱动，F 不需等所有模型接入。

### 8.1 测试清单


| 测试位置                                   | 必测断言                                                                                                                                                                           |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| tests/app_server/delegation/、tests/stubs/ | FakeProvider 捕获所有出站。仓库指令、私钥、未授权目录、其他会话、伪造片段不出站。测试取消竞争、超时、限流、过期与崩溃清理                                                          |
| tests/mcp_server/                          | 真实 stdio 初始化、发现、Schema、结果双通道、进度 token、断连、空 roots、变更与超时。不向 stdout 打日志                                                                            |
| tests/acp/                                 | session/new、模式切换、资源 URI、文本回退、冲突内容、取消、用量和普通 ACP 回归                                                                                                     |
| tests/app_server/ 观察集成                 | 双进程、两查看者、伪造 viewId、越权写入、分页、重连、权限撤销、慢订阅、跨构建拒绝                                                                                                  |
| TUI units 与 e2e/scenarios/conversation/   | 沿用 subagent_list_navigation、subagent_view_switch_child 基线。新增无 Child 时入口、外部切换、迟到回包、草稿恢复、禁用停止、窄屏鼠标、断线和旧服务端场景。每个可见变化提交 golden |

**端到端必跑脚本**　固定仓库和假 Provider，先由 Codex 路径开 R1，返回引用后续发 R2，同时用 group_ref 开 S2，再由 ACP 新开 S3。独立启动 TUI 应见两组、三条调查，S1 有两次调用。切到 S3 时送达 S1 旧事件，正文不得串台。取消 S2 不影响 S1。退出再打开 TUI，检查历史与模型调用计数不变。修改引用文件后追问只接受重验后的证据。最后撤销观察授权，视图清空，按独立的执行策略决定是否继续原任务。

**工程检查**　Agere 实施代码变更后执行以下检查，记录格式化实际修改的文件。若修改 Harness Python，先在源目录编辑并通过 uv sync --all-extras 重新暂存。平台分支用 Linux 可运行的替身测试，并在目标 OS 执行真实 IPC 验证。

```sh
uv run ruff check --fix .
uv run ruff format .
uv run pyright
uv run pytest
uv run pre-commit run --all-files
```

TUI 仓库按本地 AGENTS.md、e2e/AGENTS.md 和 Makefile 执行 make lint_test、make test。协议 fixtures 由服务器契约生成，Rust 客户端做正反向兼容测试。协议变更先发默认关闭的服务端能力，再发可降级的客户端。

### 8.2 验证节省、发布与回滚

- 固定主模型、仓库快照和宿主版本，对照 A 直接执行、B 仅 MCP、C MCP + Skill。至少 30 题，每组每题 3 次，区分冷暖缓存。再做同一三轮问题新开与续接对照，另测独立任务并行。不能将存在依赖的三轮追问强行并行。
- 采集主模型实际输入、重复回读、Worker 所有尝试、缓存读写、协议双份上下文、总费用、首个可见进度和 P50/P95。重复阅读率按主 Agent 再读取的重叠证据行数除以 Worker 已提供的去重证据行数，区分必要验证和无效重复。统计来源不可用时标未知。
- 沿用 v1.1 候选门槛。越权与伪造引用通过数为零；关键事实正确率相对 A 下降不超过 2 个百分点；重阅读组主输入下降至少 30%；小任务误委派率不高于 10%；重阅读组 P95 不超过基线 1.5 倍。报告配对差异、样本不足及不确定性。费用未实测不能宣称省钱。
- 默认关闭。先测试工作区固定根，再开放动态根和受验证的观察平台。更新 App Server 协议、配置参考、ACP 文档、内置 Agere Skill、CLI Skill 的实际维护位置与两仓发行说明。按 [ADR 0008](adr/0008-feature-instrumentation.md) 评审新增统计，不上传源码或身份引用。
- **回滚顺序**　先关闭观察、撤销订阅和端点，再按需关闭语法增强、结构化提交、并行或整个委派入口。撤销授权立即生效。旧客户端不见新能力，旧版本不得重新暴露委派历史。清理未完成前不得直接降级到无法识别持久化角色的版本。

**完成定义**　两种宿主、ACP 和独立 TUI 在声明支持的平台可走通同一条调查链；可证明用户能看到过程、主模型只接收有限证据、历史与权限隔离成立、观察不产生额外模型请求。未验证能力以关闭或明确降级交付。
