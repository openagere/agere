# 插件自定义斜杠命令

原生插件可以直接声明 `/review` 和 `/git review`。插件命令与技能各自注册，只有动作明确写成 `skill` 时才加载对应技能。已有的 `/repo-kit:review` 仍按技能规则执行。

## 试用

将 [repo-kit](example/repo-kit) 目录复制到 `~/.agere/plugins/` 或受信任项目的 `.agere/plugins/` 下。在支持插件命令的 Agere CLI 中新开会话或执行 `/reload-plugins`。

| 输入 | 结果 |
| --- | --- |
| `/` | 同时列出内置命令、技能、插件一级命令和完整二级路径。插件命令旁显示来源和说明。 |
| `/rev` | 同时匹配 `/review` 和 `/git review`，也可能匹配同名技能。 |
| `/git` 回车，或 `/git ` | 展开该组的 `review` 和 `summary`。 |
| `/git re` 后按 Tab | 补全为 `/git review `，显示参数提示。 |
| `/git review src/` | 带着插件定义的审查指令发起对话，保留原始用户输入。 |
| `/git summary HEAD~3..HEAD` | 显式调用本插件的 `summary` 技能。 |
| `/git oops` | 提示未知子命令，保留输入。 |

用上下键选择，Tab 补全，Esc 收起。也可以直接输入完整命令后回车。可在浏览器打开[交互原型](preview.html)体验查找和补全，原型只模拟示例，不执行动作。

启动时命令目录尚未加载，终端会保留未解析的斜杠输入，待就绪后再次按回车确认。暂存、撤销和恢复草稿会保留命令的原始绑定。若插件重载更换了命令，按 Tab 确认当前版本后再执行。从输入历史召回工具或工作流时也需要按 Tab 确认。确认完整命令会保留已填参数。

## 编写命令

在 `plugin.json` 的 `extensions["ai.agere.app"]` 中列出文件。每个文件声明一个根命令，未列出的文件不会加载。只需要一级命令时，整个插件可以只有下面两个文件。

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "my-reviewer",
  "extensions": {
    "ai.agere.app": {
      "schemaVersion": 1,
      "commands": ["commands/review.json"]
    }
  }
}
```

`commands/review.json`

```json
{
  "name": "review",
  "description": "审查范围内的变更",
  "argumentHint": "[范围]",
  "action": {"type": "prompt", "text": "只读审查变更，列出可复现的问题和文件位置。"}
}
```

二级命令见 [commands/git.json](example/repo-kit/commands/git.json)。根命令可以只有 `subcommands`，也可同时声明默认 `action`。两者共存时，`/git` 执行默认动作，`/git ` 展开列表，`/git -- src/` 将 `src/` 作为默认动作的参数，避免把拼错的子命令当作参数。

在 `/plugins` 详情中查看插件声明的全部命令路径。可执行性以当前会话的 `/` 菜单为准。服务端保留 `/loop`，客户端还会过滤各自的内置命令和别名。

### 字段约束

- `name` 省略斜杠，以小写英文字母开头，可含数字和单个连接符，最长 32 字符。根名称须与文件名一致，子命令名在组内唯一，最多两级。
- `description` 必填，最长 120 字符。`argumentHint` 最长 64 字符，`required` 默认 `false`。这两个参数字段适用于 `prompt`、`skill`、`tool`。
- 每个文件最多 64 KiB，每个插件最多 32 条命令，组和子命令均计数。内容格式见 [JSON Schema](commands.schema.json)，路径、唯一性、动作组合和权限由加载器和会话进一步校验。
- 同名内置命令及别名优先，其次是已有技能。多个插件占用同一根名称时整组停用，不按加载顺序选择。用 `/help` 查看冲突来源，改名后重新加载。
- 文件无效时检查 `plugin.command.invalid` 诊断。无效文件不会让插件的其他独立组件失效。
- 每个会话最多展示 512 行插件命令。剩余空间不足以容纳整组时，`plugin.command.limit` 诊断会列出被跳过的插件和命令组。

### 五种动作

| `action.type` | 其他字段 | 行为 |
| --- | --- | --- |
| `prompt` | `text` | 将指令附加到本次请求。原始命令和参数作为用户输入保留，无需技能。 |
| `skill` | `name` | 加载本插件可由用户调用的技能，填写局部名称。目标不可用时隐藏该动作。 |
| `view` | `title`、`body` | 直接在终端显示只读 Markdown，不调用模型。 |
| `tool` | `server`、`tool`、可选 `arguments` | 调用本插件 MCP 服务中允许应用调用的工具。命令行可追加 JSON 对象，不能覆盖固定参数。 |
| `workflow` | `steps` | 顺序运行 1 至 8 个固定的 `tool` 动作，失败即停。已执行步骤不会回滚。 |

`prompt` 和 `skill` 沿用对话队列。其余动作需要空闲会话。工具仍受 MCP 来源、工具可见性、参数校验、钩子和权限策略约束，只有明确允许时才执行。工作流和视图不接受附加参数。命令文件不能声明 shell 脚本。

固定参数和命令行参数中的数字都必须是有限值，嵌套对象和数组也遵循此规则。

工作流失败时，终端显示执行 ID 和每一步的状态。工具超时后，当前步骤的结果标记为未知，后续步骤跳过。如果终端等待 75 秒仍未收到回复，它会结束等待。此时工具可能已经执行，终端不会自动重试。手动再次提交会发起新的执行，请先核实已有操作的影响。

例如，插件已在 `mcp.json` 中提供名为 `reports` 的服务，且 `list` 工具已获允许时，可使用以下动作。输入 `/reports {"limit":5}` 将补充 `limit`，固定的 `scope` 保持不变。

```json
{
  "name": "reports",
  "description": "列出当前项目的报告",
  "action": {
    "type": "tool",
    "server": "reports",
    "tool": "list",
    "arguments": {"scope": "project"}
  }
}
```

[实现与验证](implementation.md) · [App Server 协议](../reference/app-server-protocol.md)
