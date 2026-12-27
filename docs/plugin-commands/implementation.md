# 插件命令的发现与执行

## 组件职责

1. `agere/core/plugins/commands.py` 定义文件模型。原生插件解析器在加载插件时读取显式声明的文件，检查路径边界、大小、文件名和数量。插件检查结果中的 `commands` 只列出路径，内容摘要覆盖声明且可安全读取的命令文件，包括无效 JSON。
2. `agere/app_server/plugin_commands/` 下的 `_catalog.py` 合并插件和技能目录，处理冲突并向 `RuntimeSnapshot.pluginCommands` 投影最多 512 行。超限时保留完整组，通过 `runtime.issues` 报告跳过的插件及命令。`_resolver.py` 核对绑定、参数和提示词，`_policy.py` 负责会话准入和 MCP 授权，`_executor.py` 负责执行、去重与步骤结果。
3. `agere-tui` 的 `commands/plugin.rs` 过滤内置命令和别名，处理分组、参数和草稿。`completion_manager.rs` 将命令与原有候选合并，输入根命令和空格后仅搜索本组。
4. 服务端通过命令路径、插件名、动作类型、修订摘要和输入文本重新解析动作。客户端不能提交动作定义。插件重载后，引用旧版本的草稿和通过方向键选中的候选项必须重新确认。

## 执行路径

- `prompt` 和 `skill` 使用现有用户输入和 `agere.plugin_command` 标记。用户看到原始输入，模型接收本轮指令或技能正文。队列编辑重新检查绑定。普通用户文本中的斜杠不会单独触发插件动作。
- `view`、`tool` 和 `workflow` 通过 `plugin/command` 请求。服务端复用会话启动轮次的门控和插件重载锁，同时检查手动 Shell、活动目标、待执行队列和历史重写状态。暂停的队列允许执行。工具逐次检查所属插件及授权，整个调用限时 60 秒，返回正文最多 16,384 个字符。
- 工具和工作流要求 `idempotencyKey`。存活的会话只在内存保留最近 64 个请求的指纹和结果。插件重载后，相同请求重试仍会复用结果，包括首步拒绝的结构化错误数据。复用键但改变参数会被拒绝。会话关闭或记录被淘汰后不再保证去重。手动再次回车会产生新键，重试前应核实已完成步骤。
- MCP 调用超时和服务端等待工具超时都将执行中的步骤标记为 `unknown`。结果在工作线程中按步骤分配的字符预算输出。终端使用已有会话操作编号匹配回复，等待上限为 75 秒，超时后释放操作，忽略已失效的回复。
- 编辑器快照保留命令名、插件、版本和动作类型。历史记录只保存文本，因此召回工具和工作流后必须按 Tab 确认。此操作不改变历史文件格式。
- 未声明命令的插件沿用现有加载方式。空目录在运行时快照中省略，旧服务端不提供该字段时，终端仍提供内置命令和技能。

- `plugin_command.run` 记录工具和工作流的插件名、命令路径、类型、结果和耗时。命中已有执行记录时不重复记录，日志不包含参数、幂等键或输出。

## 验证

在 Agere 仓库运行以下测试，覆盖示例、非法声明、队列编辑、双后端路径、冲突重载及 MCP 权限。

```sh
uv run pytest tests/core/plugins/test_commands.py tests/app_server/plugin_commands tests/app_server/test_plugin_commands.py tests/app_server/backend_contract/test_plugin_commands.py
```

两端都使用 [grammar.json](grammar.json) 中的完整命令语法样例。终端仓库独立构建，修改语法时同步更新 `crates/agere-tui/tests/fixtures/plugin_command_grammar.json`。`tests/units/plugin_commands.rs` 验证解析、补全、启动和草稿。`e2e/scenarios/slash_command/plugin_command*.py` 及其 golden 记录候选列表、请求标记、只读视图、重载和工作流失败提示。
