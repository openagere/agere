# 插件与技能系统（Plugins & Skills）

> **版本基准**：`agere v0.1.0` / `agere-tui v0.1.0`
>
> 规范依据：[ADR 0007 扩展机制](adr/0007-extension-mechanisms.md)、[ADR 0020 Session API](adr/0020-runtime-access-through-the-session-api.md)、[ADR 0021 Registry Skills](adr/0021-registry-skills-resolution-and-store.md)。

Agere 将外部能力统一抽象为 **Plugins（打包式能力集合）** 与 **Skills（可按需注入的领域指令）** 两套正交机制，遵循**确定性懒加载、失败隔离、内容指纹防漂移与内置保留名防遮蔽**原则。

## 1. 整体交互架构

```mermaid
flowchart TB
  subgraph Plugins["Plugins 插件子系统（agere/core/plugins + app_server/_plugins*）"]
    P_Src["多生态发现来源<br/>内置 plugins/builtins / ~/.agere/plugins / 项目 plugins<br/>兼容格式：Agere 原生 / Claude / Codex / Kimi"]
    P_Adapt["适配与安全校验<br/>_native / _claude / _codex / _kimi / _foreign<br/>→ _canonical + _paths（路径收口）+ _redaction（脱敏）"]
    P_Snap["快照与物化<br/>_snapshot（计算内容摘要 revision）+ _drift + _enablement + _materialize"]
    P_Mnt["5 大运行期挂载点<br/>1. Slash 命令（_plugin_commands）<br/>2. 附带 Skills<br/>3. 生命周期 Hooks<br/>4. 插件 MCP Servers（_plugin_mcp）<br/>5. Execution Binding（_execution → _acp_children）"]
    P_Src --> P_Adapt --> P_Snap --> P_Mnt
  end

  subgraph Skills["Skills 技能子系统（agere/core/skills + app_server/_skills*）"]
    S_Src["4 类 Skill 来源<br/>内置保留（agere:agere, agere-cli:cli）<br/>用户与项目本地目录（.agents/skills 等）<br/>插件附带 Skills / Registry 远端存储（ADR 0021）"]
    S_Gov["解析与治理<br/>parser / models / manager<br/>+ _skill_shadows（禁止覆盖内置名）+ _skill_toggles + _skill_watch"]
    S_Run["运行期低开销激活<br/>系统提示词仅注 name + description<br/>→ /skill 或模型 _skill_tools 按需加载全文 + _sandbox_skills 只读同步"]
    S_Src --> S_Gov --> S_Run
  end

  P_Mnt -.->|"插件附带技能并入"| S_Src
```

## 2. Plugins 插件系统详解

### 2.1 多生态发现与防漂移校验
- **多格式统一规范化**：`agere/core/plugins/` 不仅解析原生插件清单（`_native.py`），还通过 `_claude.py`、`_codex.py`、`_kimi.py`、`_foreign.py` 适配外部主流生态的插件包，统一输出为 `_canonical.py` 规范模型。
- **路径与内容安全**：`_paths.py` 强制校验所有声明文件路径处于插件根目录内（防符号链接或目录穿越）；`_redaction.py` 清理敏感凭据字段；`_snapshot.py` 对插件内容计算摘要作为 `revision`，用于检测运行期漂移（`_drift.py`）。
- **单点故障隔离**：单个可选插件解析失败或格式不合法时，由 `_diagnostics.py` 上报诊断信息，不阻断会话启动或其他插件加载。

### 2.2 五大运行期挂载点

| 挂载点 | 宿主与运行时模块 | 运行机制与安全约束 |
| :--- | :--- | :--- |
| **1. Slash 命令** | `app_server/_plugin_commands.py` + `agere-tui/src/commands/submission.rs` | 宿主下发至 `commands/list` 与 `pluginCommands`；TUI 提交或排队时携带 `commandId` 与 `revision`，插件重载导致摘要变更时由宿主要求重新确认 |
| **2. 附带 Skills** | `app_server/_skills_service.py` | 自动汇入 Skill 目录，沿用防遮蔽与延迟加载规则 |
| **3. 生命周期 Hooks** | `agere_local_harness/_hook_runner.py` / `_foreign_hooks.py` | 绑定至 Rust Harness Core 的 5 大 `HookPoint`（`pre/post_agent_turn`、`pre/post_llm_call`、`pre_tool_call`），受超时与进程清理约束 |
| **4. 插件 MCP Servers** | `app_server/_plugin_mcp.py` + Runtime `_mcp_runtime.py` | 接入宿主受控 stdio/HTTP MCP 池，默认启动超时 10s、单次工具超时 60s，工具调用仍走统一审批网关 |
| **5. Execution Binding** | `core/plugins/_execution.py` + `app_server/_acp_children/` | 声明 `[execution] kind = "acp"`（如 `agy-plugin`），仅允许映射至宿主白名单受控适配器，且**自动从原生模型的自由委派名单中剔除**；详见 [ACP 子代理执行与原生交接](acp-children.md) |

## 3. Skills 技能系统详解

### 3.1 四类来源与防遮蔽规则
1. **内置保留技能**：随安装包自带（如 `agere:agere` 描述通用能力、`agere-cli:cli` 描述 CLI 参数与快捷键）。
2. **用户与项目本地技能**：从用户目录与项目 `.agents/skills/` 等约定路径按确定性顺序发现。
3. **插件附带技能**：由已启用的插件自动贡献。
4. **Registry 远端技能（ADR 0021）**：同步至本机 Skill Store，由租约（lease）与垃圾回收机制管理生命周期。

`_skill_shadows.py` 强制保护内置保留名称：**项目级或外部技能不得隐式覆盖内置技能**；`_skill_toggles.py` 控制启用/禁用状态；`_skill_watch.py` 监听本地目录变化实现热刷新。

### 3.2 延迟加载与沙箱只读同步
- **轻量目录注入**：会话启动时仅将可见 Skill 的 `name` 与 `description` 写入系统提示词，避免大量全文占用上下文预算。
- **按需激活**：用户通过 `/skill` 显式调用，或模型在回合中调用 Runtime 的 `_skill_tools.py`（经 `_skill_invocation.py`），才将完整 `SKILL.md` 正文注入当前回合。
- **沙箱只读同步**：`_sandbox_skills.py` 在启用沙箱执行时向沙箱工作区同步只读副本，确保工具环境可读取所需资源而不污染宿主目录。

## 4. 常用操作与排障

- **重载插件**：安装或更新插件后（如 `agy-plugin`），在会话中执行 `/reload-plugins` 或开启新会话生效；修改环境变量（如 `AGERE_ACP_AGY_RUNNER`）需重启 App Server。
- **关联文档**：
  - 外部 ACP 插件托管机制：[acp-children.md](acp-children.md)
  - 审批与工具权限裁决：[approvals-and-security.md](approvals-and-security.md)
  - 分层配置与插件开关：[reference/configuration.md](reference/configuration.md)
