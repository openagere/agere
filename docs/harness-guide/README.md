# Agere Harness 源码导读

> **版本基准**：`agere v0.1.0` / `agere-tui v0.1.0`
>
> 本目录面向希望从源码层彻底读懂 Agere 四层跨语言运行时的工程师。如果你只需要先建立全局架构认知，请优先阅读 [Agere 生态全景架构与模块交互指南](../agere-ecosystem-architecture.md)。

## 推荐阅读路线

| 目标 | 推荐顺序 | 重点收获 |
| :--- | :--- | :--- |
| **15 分钟建立全局心智模型** | 1. [生态全景架构指南](../agere-ecosystem-architecture.md)（第一层 + 第二层） | 理解 4 层所有权（ADR 0002）、4 条协议总线与 6 大核心模块边界 |
| **理解安全、扩展与 ACP 托管** | 1. [审批与安全边界](../approvals-and-security.md)<br>2. [插件与技能系统](../plugins-and-skills.md)<br>3. [ACP 子代理执行与交接](../acp-children.md) | 掌握 `default: ask` 审批流水线、多生态插件/Skill 挂载、`/agy` 只读门禁与 Git 基线复审 |
| **逐帧深挖源码与 PyO3 边界** | 1. [全栈交互流程源码级全景指南](agere-tui-python-rust-flow.md) | 通过 43 帧 JSON-RPC 实测抓包与核心伪代码，掌握 TUI → App Server → Local Runtime → Rust Harness Core 细节 |

## 本目录文档

- **[agere-tui-python-rust-flow.md](agere-tui-python-rust-flow.md)** — 全栈交互流程源码级全景指南（含三段式进程孵化、43 帧抓包、PyO3 `step_protocol`、V8 沙箱、Hooks、压缩自愈、MCP、子代理与 Checkpoint V1）。

## 关联权威参考

- [App Server 协议参考](../reference/app-server-protocol.md)
- [配置参考](../reference/configuration.md)
- [命令参考](../reference/agere-commands.md)
- [ADR 0002 所有权边界](../adr/0002-core-engine-and-delivery-surfaces.md) / [ADR 0020 Session API](../adr/0020-runtime-access-through-the-session-api.md) / [ADR 0023 Shared App Server](../adr/0023-shared-app-server.md)
