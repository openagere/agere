# Agere Documentation

> **文档版本基准**：`agere v0.1.0` / `agere-tui v0.1.0`（含 `agy-plugin v0.2.0` 宿主托管 ACP 绑定）
>
> 基础安装与快速开始见仓库根目录 [README.md](../README.md)；Agent 开发约束与 ADR 路由表见 [AGENTS.md](../AGENTS.md)。

## 1. 架构与源码全景

- **[Agere 生态全景架构与模块交互指南](agere-ecosystem-architecture.md)** — 三仓库（`agere-tui` + `agere` + `agy-plugin`）四层全景图、6 大模块内部细化交互、3 条全链路时序与异常恢复矩阵（推荐首读）。
- **[Harness 源码深度导读](harness-guide/README.md)** — 面向开发者的源码阅读路线与 [全栈交互流程源码级全景指南](harness-guide/agere-tui-python-rust-flow.md)（TUI → Python → Rust PyO3、43 帧实测抓包与伪代码）。
- **[Agere 与上游 Vibe 对比分析](upstream-vibe-comparison.md)** — 派生关系、代码规模、提供方与交付面对比（历史基线测量记录）。

## 2. 核心子系统专题（现役实现）

- **[插件与技能系统（Plugins & Skills）](plugins-and-skills.md)** — 多生态插件发现（原生 / Claude / Codex / Kimi）、`revision` 防漂移、5 大运行期挂载点、Skill 分层发现、防遮蔽、Registry 租约与沙箱只读同步。
- **[审批、智能裁决与安全边界（Approvals & Security）](approvals-and-security.md)** — `default: ask` 单一权威不变量、原生 5 级裁决流水线、Smart Approve、受保护路径、记忆授权、Managed Shell 策略与 ACP 只读门禁。
- **[ACP 子代理执行与原生交接](acp-children.md)** — `/agy` 全命令族、只读权限桥接、主/子会话双路投影、Git index 基线快照、实施交接与严格 JSON 复审闭环。

## 3. 使用与环境接入

- **[ACP 编辑器接入指南（ACP Setup）](acp-setup.md)** — 在 Zed、JetBrains IDE、Xcode、Neovim（avante.nvim）中配置 `agere-acp`。
- **[代理与证书配置（Proxy Setup）](proxy-setup.md)** — CLI 与 ACP 共享的 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`（含 CIDR）及自定义 CA 证书配置。
- **[无头与编程模式（Programmatic Mode）](programmatic-mode.md)** — `agere -p` / `--prompt-file` 参数、结构化输出、退出码、资源预算与实验性 agent socket。
- **[托管 Shell 工具（Managed Shell Tools）](managed-shell-tools.md)** — POSIX `bash`、Windows `git_bash` / `powershell` 会话化工具与敏感文件模式策略。

## 4. 权威参考与架构决策（Reference & ADR）

- **[命令参考（Command Reference）](reference/agere-commands.md)** — `agere` CLI 参数、子命令、斜杠命令与环境变量速查。
- **[配置参考（Configuration Reference）](reference/configuration.md)** — 分层配置栈（ADR 0005）、模型目录、策略与生效规则。
- **[App Server 协议参考（App Server Protocol）](reference/app-server-protocol.md)** — ATP / JSON-RPC 2.0 完整方法、通知、回调与 Shared App Server 线契约。
- **[架构决策记录（ADR 0001–0023）](adr/)** — 按领域划分的权威架构边界，完整索引见 [AGENTS.md](../AGENTS.md#architecture-decisions)。

## 5. 设计提案与历史计划（非现役规范）

以下文档用于方案评审或历史留档，**不代表当前 `v0.1.0` 已全部落地行为**：

- **[Agere Delegate 1.1 产品设计](agere-delegate-design.md)** — *提案（尚未实现）*：外部委派与 TUI 多 Agent 观察产品设计。
- **[Agere Delegate 实施方案](agere-delegate-implementation.md)** — *提案（尚未实现）*：Delegate 1.1 工程落点与分批验收计划。
- **[Harness 教程一期任务书](harness-guide-plan.md)** / **[二期改造实施书](harness-guide-upgrade-plan.md)** — *历史写作计划*：用于指导中文源码教程编写的内部规划文档。
