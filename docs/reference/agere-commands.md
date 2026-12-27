# agere 命令参考

`agere` 是 Rust 终端界面（`openagere/agere-tui` 仓库的 `agere-tui` 二进制）。`agere/cli/launcher.py` 只负责找到该二进制并原样转发参数，因此命令行为以 agere-tui 为准。

**版本基准**：agere-tui 远端 `main` 为 `08d20c9`（2026-12-23 核对，在 `v0.0.8` 之后只多一处选择逻辑改动）。本项目 `scripts/ci/tui.lock` 锁定的发布版是 `v0.0.8`（`c58b5b2`）。CLI 参数（`cli.rs`）、`mcp`/`config` 子命令在这三者之间没有变化；斜杠命令（`commands/`）在 `v0.0.5` 新增了 `/usage`、`/scratchpad`、`/btw`，见第 5 节，`v0.0.6`、`v0.0.7`、`v0.0.8` 未改动命令注册表。2026-12-17 用当前工作区（含未提交的 UI 改动）重新构建的 `agere-tui --help`、`mcp --help`、`mcp add --help`、`config --help` 与安装版输出一致；`cli.rs`、`mcp_command/`、`config_command.rs` 在 `v0.0.3` 之后未改动。

同一安装里还有两个入口：`agere-acp`（`agere.acp.entrypoint:main`，ACP 桥接，`--setup` 运行引导向导）和 `agere-app-server`（`agere.app_server.stdio:main`）。

---

## 1. 启动形式

```text
agere [选项] [INITIAL_PROMPT]        交互式终端，INITIAL_PROMPT 作为首条消息
agere [选项] -p [TEXT]               无头模式：发送提示、输出结果、退出
agere mcp ...                        管理 MCP 配置，不启动会话
agere config schema                  打印 config.toml 的 JSON Schema
agere logout                         退出登录并清除保存的凭据
agere --version | -v                 显示版本
agere --help | -h                    显示帮助
```

`INITIAL_PROMPT` 为空时读取管道输入：`echo hi | agere ""` 会发送 `hi`。

---

## 2. 会话选项（交互式与无头通用）

| 选项 | 说明 |
| --- | --- |
| `--workdir <DIR>` | 启动前切换到该目录。环境变量 `AGERE_CWD` 等价。 |
| `-c`, `--continue` | 继续当前终端在本目录的最近会话，没有则取本目录最近的会话。与 `--resume` 互斥。 |
| `--resume [SESSION_ID]` | 恢复会话；不带 ID 时打开交互式选择器（无头模式下必须带 ID）。 |
| `--session-id <UUID>` | 以指定 UUID 新建会话，之后可用 `--resume` 恢复。已存在则拒绝。与 `-c`、`--resume` 互斥。 |
| `--agent <NAME>` | 使用的 agent（内置 `default`，或 `~/.agere/agents/NAME.toml`）。审批策略名也可传入，效果同 `--approval-policy`。 |
| `--approval-policy <NAME>` | 审批策略：`ask`、`accept-edits`、`smart-approve`、`auto-approve`。默认取 `default_approval_policy`。 |
| `--smart-approve` | 自动分类工具调用，安全的自动执行，风险的才询问。与 `--approval-policy` 互斥。 |
| `--auto-approve`, `--yolo` | 所有工具调用不询问。新建或恢复的会话会运行并保存 auto-approve 策略；配置 `enable_auto_approve = false` 时忽略。 |
| `--model <ALIAS>` | 本次新会话使用的模型别名，不保存为默认。只对新会话生效，与 `-c`/`--resume` 同用会报错。 |
| `--thinking <LEVEL>` | 思考级别（`off`、`low`、`medium`、`high`、`xhigh`、`max` 或模型列出的级别），只对新会话生效，不保存。 |
| `--enabled-tools <NAME>` | 只启用指定工具，可重复。无头模式下会禁用其他所有工具。 |
| `--disabled-tools <NAME>` | 在 `--enabled-tools` 过滤之后再禁用指定工具，可重复。 |
| `--trust` | 仅本次调用信任工作目录。使用 `--worktree` 时隐含。 |
| `--worktree [NAME]` | 在 `$AGERE_HOME/worktrees` 下的 git worktree 中运行。给 NAME 则创建或复用同名 worktree 和分支；不给则以提示词命名，或随机命名。可与 `-c`/`--resume` 同用。 |
| `--add-dir <DIR>` | 额外允许访问的目录，可重复。路径必须存在。 |
| `--connect <URI>` | 连接已运行的 ATP 端点（`unix:///...` 或 `tcp://127.0.0.1:PORT`）。 |
| `--mock-server` | 使用内置的进程内模拟 ATP 服务器。 |
| `--server-cmd <CMD>` | 通过 stdio 启动 agent app-server 的命令。环境变量 `AGERE_AGENT_CMD` 等价。 |
| `--setup` | 配置 API Key 后退出。 |
| `--agent-socket <PATH>` | 通过该 Unix socket 上的 agent 服务器运行工具（实验性，隐藏）。 |

---

## 3. 无头（programmatic）模式

有 `-p` 或 `--prompt-file` 即进入无头模式。提示词来源优先级：`--prompt-file` 内容 > `-p TEXT` > 标准输入。`-p` 与 `--prompt-file` 不能同时给出。

| 选项 | 说明 |
| --- | --- |
| `-p [TEXT]`, `--prompt [TEXT]` | 提示词。为空时读取标准输入。 |
| `--prompt-file <PATH>` | 从文件读取提示词，路径相对调用时的目录。 |
| `--system-prompt-file <PATH>` | 替换 Agere 自带的系统提示（仅无头）。项目上下文和 AGENTS.md 仍然生效。 |
| `--output <FORMAT>` | `text`（默认）、`json`、`streaming`。 |
| `--output-dir <DIR>` | 每次退出都写入 `export.json`（版本、生效配置、token 用量、费用、停止原因、结果）以及会话日志副本 `session/`。 |
| `--max-turns <N>` | 最多 assistant 轮数。 |
| `--max-price <USD>` | 根会话与子 agent 累计费用上限。价格为 0 的模型免费；上限为 0 时，只要有调用产生费用就在下次调用前停止。 |
| `--max-tokens <N>` | 根会话与子 agent 累计 prompt + completion token 上限。 |
| `--time-limit <SECONDS>` | 超时后中断运行，写出导出文件并以退出码 3 结束。SIGTERM 效果相同。 |

退出码（完整说明见 [programmatic-mode.md](programmatic-mode.md)）：

| 退出码 | 含义 |
| --- | --- |
| `0` | agent 正常完成（`finished`）。 |
| `1` | 参数或配置错误，运行未能开始（`usage_error`、`config_error`）。 |
| `2` | 模型 API（重试后）或运行时基础设施故障（`infrastructure_failure`）。 |
| `3` | agent 未完成就停止：轮数、token、费用上限、超时（`--time-limit`，即 `deadline`）、`terminated`、`length`、`refusal`。 |
| `4` | 实验性的 agent socket 服务器中止了运行（`aborted`）。 |

示例：

```bash
agere -p "总结 README" --output json
cat task.md | agere -p --output-dir ./run-out --max-price 1.5
agere -p --prompt-file prompt.txt --system-prompt-file sys.txt --max-turns 20
agere -p "继续修复" -c --time-limit 600
```

---

## 4. 子命令

| 命令 | 说明 |
| --- | --- |
| `agere mcp add <NAME_OR_URL>` | 添加 MCP 服务器到用户配置。 |
| `agere mcp remove <NAME>` | 从用户配置移除 MCP 服务器。 |
| `agere config schema` | 打印 config.toml 的 JSON Schema，包含每个内置工具的设置。 |
| `agere logout` | 退出登录并清除保存的凭据。 |
| `agere status` | 隐藏。显示共享 app-server 及其中的会话。仅在共享 app-server 启用时可用。 |
| `agere stop [--yes] [--force]` | 隐藏。停止共享 app-server；有会话在执行回合时会先询问。`--yes` 直接停止（回合可恢复），`--force` 还会结束无响应的进程。仅在共享 app-server 启用时可用。 |
| `agere run-server [--max-runs N] [--runs-per-app-server K]` | 隐藏，实验性。通过标准输入输出的 JSON-RPC 服务多个无头运行。 |

### `agere mcp add` 参数

| 参数 | 说明 |
| --- | --- |
| `NAME_OR_URL` | 位置参数。远程服务器给 URL，`stdio` 或与 `--url` 同用时给名称。 |
| `--url <URL>` | 远程服务器地址。 |
| `--name <NAME>` | 旧版 URL 优先写法中的别名。 |
| `--transport <T>` | `http`、`streamable-http`（默认）、`stdio`。`stdio` 必须同时给 `--command`。 |
| `--scope <SCOPE>` | OAuth scope，可重复。 |
| `--no-login` | 保存 OAuth 服务器但不立即打开浏览器登录。 |
| `--allow-insecure-http` | 允许向非 localhost 主机发送明文 HTTP（凭据不加密）。 |
| `--header NAME=VALUE` | 静态请求头，明文保存。密钥请用 `--api-key-env`。 |
| `--api-key-env <VAR>` | 保存 API Key 的环境变量名，别名 `--bearer-token-env-var`。 |
| `--api-key-header <HEADER>` | API Key 所在请求头，默认 `Authorization`。需要 `--api-key-env`。 |
| `--api-key-format <FORMAT>` | 请求头格式，含 `{token}`，默认 `Bearer {token}`。需要 `--api-key-env`。 |
| `--command <CMD>` | stdio 服务器的可执行文件。 |
| `--arg <VALUE>` | stdio 可执行文件的参数，可重复。 |
| `--env NAME=VALUE` | stdio 进程的环境变量，可重复。 |
| `--startup-timeout-sec <S>` | 启动超时（秒）。 |
| `--tool-timeout-sec <S>` | 工具执行超时（秒）。 |

示例：

```bash
agere mcp add mistralai --url https://api.mistral.ai/mcp --transport streamable-http --api-key-env MISTRAL_API_KEY
agere mcp add fs --transport stdio --command npx --arg -y --arg @modelcontextprotocol/server-filesystem --arg .
agere mcp remove fs
```

---

## 5. 斜杠命令（交互式终端内）

标注 *忙时可用* 的命令在模型回合进行中也能执行（ADR 0012）；标注 *排队会丢弃* 的命令会清空排队中的提示词。

### 会话与对话

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/clear [prompt]` | `/new` | 开始新对话，可附带提示词。排队会丢弃。 |
| `/compact [instructions]` | | 总结压缩历史，可给出总结指令。排队会丢弃。 |
| `/retry [instructions]` | | 重试失败或中断的回复，可附加指令。 |
| `/rewind` | | 回退到之前的消息（也可连按两次 Esc）。排队会丢弃。 |
| `/branch` | `/fork` | 把当前对话分叉为新的可恢复会话，原会话不变。恢复副本用 `agere --resume <id>`。忙时可用。 |
| `/rename <title>` | | 重命名当前会话。忙时可用。 |
| `/resume` | `/continue` | 打开 Sessions 页面恢复已保存会话。排队会丢弃。 |
| `/sessions` | | 打开 Sessions 页面，按项目分组查看全部会话（在空输入框按 ← 也可）。忙时可用。 |
| `/cd [path]` | | 把当前会话移动到其他目录，保留对话。 |
| `/goal [<objective>\|edit\|pause\|resume\|clear]` | | 设置或查看 Agere 持续推进的目标。忙时可用。 |
| `/loop [schedule] [prompt]` | | 管理定时循环，或新建一个。忙时可用。 |
| `/find [query]` | | 在对话和工具输出中搜索。忙时可用。 |
| `/copy` | | 把最后一条 agent 消息复制到剪贴板。忙时可用。 |
| `/raw [on\|off]` | | 以原始 Markdown 显示 agent 消息，便于复制。忙时可用。 |
| `/btw [question]` | | 提一个旁支问题，不打断正在运行的 agent，也不加入对话。忙时可用。 |
| `/paste-image` | | 把操作系统剪贴板中的图片粘贴进输入框（仅桌面环境）。 |

### 模型与 agent

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/model` | | 选择当前模型。忙时可用。 |
| `/thinking [level]` | `/effort` | 选择思考级别。忙时可用。 |
| `/agent [name]` | | 列出 agent，或切换会话到指定 agent。 |
| `/status` | | 显示 agent 统计、模型和提供方详情。忙时可用。 |
| `/usage` | | 显示本会话的 token 用量和估算费用。忙时可用。 |
| `/context` | | 显示上下文窗口中的内容（系统提示、技能、对话）。忙时可用。 |
| `/whoami` | | 显示当前登录用户、工作区和套餐。忙时可用。 |

### 配置与设置

| 命令 | 说明 |
| --- | --- |
| `/config` | 编辑配置项。 |
| `/reload` | 重新从磁盘加载配置、agent 指令和技能。 |
| `/theme` | 选择主题。忙时可用。 |
| `/log-level` | 修改本终端的日志级别，或保存到 config.toml 供新终端使用。忙时可用。 |
| `/proxy-setup` | 配置代理和 SSL 证书。忙时可用。 |
| `/voice` | 配置语音设置。忙时可用。 |
| `/trusted-folders` | 浏览、切换或忘记受信任/不受信任的目录。忙时可用。 |
| `/data-retention` | 显示数据保留说明。忙时可用。 |

### 扩展：MCP、插件、技能、钩子

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/mcp [name]` | `/connectors` | 列出 MCP 服务器和连接器，传入名称则列出其工具。子命令：`add <url> [--transport http\|streamable-http]`、`status`、`login <alias>`、`logout <alias>`。 |
| `/plugins` | | 显示本会话正在运行的插件。 |
| `/reload-plugins` | | 重新固定本会话的插件，并报告变化。 |
| `/skills` | | 浏览和管理技能。忙时可用。 |
| `/hooks` | | 浏览、添加、编辑或删除本会话运行的钩子。忙时可用。 |

插件也可[自定义一级和二级命令](../plugin-commands/README.md)。输入 `/` 可查看完整路径及来源，输入 `/git ` 可筛选子命令，Tab 补全。例如 `/review` 和 `/git review` 由插件声明，`/repo-kit:review` 保留原有技能语义。提示词和技能动作可以排队，视图、工具和工作流需要会话空闲。

恢复草稿后如果命令绑定已改变，或从输入历史召回工具和工作流，请先按 Tab 确认，再按回车执行。超时后终端不会自动重试，请核实已执行的操作再决定是否重新提交。

### 工具、存储与诊断

| 命令 | 说明 |
| --- | --- |
| `/storage` | 查看 Agere 占用的磁盘，归档或删除旧会话。忙时可用。**仅当 StorageUsage 功能开启时出现。** |
| `/scratchpad` | 显示 agent 保存在 scratchpad 里的笔记，不询问模型。忙时可用。 |
| `/pr` | 显示本会话的 pull request 和 merge request。**仅当 PR 监控功能开启时出现。** |
| `/log` | 显示当前交互日志文件路径。忙时可用。 |
| `/debug` | 切换调试控制台。忙时可用。 |
| `/stress [entries]` | 重复渲染历史条目以做渲染压力测试（默认 100）。忙时可用。 |
| `/help` | 显示帮助。忙时可用。 |

### 退出

| 命令 | 别名 | 说明 |
| --- | --- | --- |
| `/logout` | | 退出登录并清除保存的凭据。排队会丢弃。 |
| `/exit` | `/quit`、`exit`、`quit`、`:q`、`:quit` | 退出程序。忙时可用。 |

### 已移除的命令

| 命令 | 移除版本 |
| --- | --- |
| `/teleport`、`/remote-project` | 3.1.1 |
| `/leanstall`、`/unleanstall` | 3.2.1 |

输入这些命令时会给出移除提示，而不是当作普通提示词。

---

## 6. 相关环境变量

| 变量 | 作用 |
| --- | --- |
| `AGERE_CWD` | 等价于 `--workdir`。 |
| `AGERE_AGENT_CMD` | 等价于 `--server-cmd`。 |
| `AGERE_HOME` | Agere 数据目录，worktree 位于其下的 `worktrees/`。 |
| `AGERE_TUI_BIN` | 启动器使用的 agere-tui 二进制路径。 |
| `AGERE_APPROVAL_TIMEOUT_SECONDS` | 工具审批超时（秒），`0` 表示禁用。 |
| `AGERE_EXPERIMENTAL_SHARED_APP_SERVER` | `1` 或 `0`，覆盖 `config.toml` 中的共享 app-server 开关（仅本次启动）。 |
| `AGERE_CLIENT_CERT`、`AGERE_CLIENT_KEY`、`AGERE_CLIENT_KEY_PASSPHRASE` | mTLS 客户端证书、私钥及其口令。 |

---

## 7. 注意事项

- `--model`、`--thinking` 只对新会话生效；与 `-c` 或 `--resume` 同用会报错。
- `--smart-approve` 与 `--approval-policy` 互斥。
- `-c` 与 `--resume` 互斥；`--session-id` 与 `-c`、`--resume` 互斥。
- 无头模式下裸 `--resume` 是用法错误，需要给出会话 ID。
- `--max-price`、`--max-tokens`、`--max-turns`、`--time-limit`、`--system-prompt-file`、`--output-dir` 仅无头模式有效。
- `--add-dir` 路径不存在会在启动前报错。
- `--worktree` 隐含 `--trust`。
- 隐藏的 `status`、`stop`、`run-server`、`--agent-socket` 属于实验性功能，不出现在 `--help` 中，可能随版本变化。

---

## 8. 维护

- 源头：`openagere/agere-tui` 的 `crates/agere-tui/src/cli.rs`（参数）、`crates/agere-tui/src/commands/commands.rs`（斜杠命令注册表）、`crates/agere-tui/src/mcp_command/add_args.rs`（`mcp add`）、`crates/agere-tui/src/config_command.rs`（`config`）。
- 更新 agere-tui 的参数或斜杠命令时，同步更新本文档。
- 本文档对应 `agere:agere` 技能所说的"CLI 专属"部分；`agere-cli:cli` 技能文件在本仓库中不存在，因此没有改动它。
