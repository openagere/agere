# Agere Documentation

Welcome to the Agere documentation! For basic setup, see the [main README](https://github.com/openagere/agere#readme).

## Available Documentation

- **[插件自定义斜杠命令](plugin-commands/README.md)** - 一级命令、二级命令、补全、执行与冲突规则，附 JSON Schema、交互原型和示例插件。
- **[Agere Delegate 实施方案](agere-delegate-implementation.md)** - 对照 Agere 与 agere-tui 的代码落点、会话隔离、观察协议、开发批次、验收和回滚（中文，待实现）。
- **[Agere Delegate 1.1 产品设计](agere-delegate-design.md)** - MCP 与 ACP 委派、独立 Agere TUI 多 Agent 切换、会话复用与调度（中文，待实现）。
- **[从零学 Agere，读懂 Harness（中文源码教程）](harness-guide/README.md)** - 三条学习路线（15 分钟离线速通、产品零基础入门、九章主线源码解析）加深读伪代码、排障手册、证据总索引与毕业题。
- **Architecture Decision Records** - Agent-facing architecture decisions in `adr/`; see [AGENTS.md](../AGENTS.md#architecture-decisions) for the routing table.
- **[ACP Setup](acp-setup.md)** - Setup instructions for using Agere with various editors and IDEs that support the Agent Client Protocol.
- **[Proxy Setup](proxy-setup.md)** - Configure proxy and SSL certificate settings for corporate networks or firewalls.
- **[Programmatic Mode](programmatic-mode.md)** - `agere --prompt` options, exit codes, and the experimental agent socket and run server.
- **[Command Reference](reference/agere-commands.md)** - `agere` flags, subcommands, slash commands and related environment variables.
- **[Managed Shell Tools](managed-shell-tools.md)** - OS-native shell tools and their Windows configuration.
- **[Agere vs Mistral Vibe](agere-vs-mistral-vibe.md)** - Where this codebase stands relative to its upstream derivative, `mistral-vibe` 3.2.3: code size, providers, delivery surfaces and leftover branding (Chinese).
