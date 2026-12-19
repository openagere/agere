# 第 02 章 怎么用：技能、斜杠命令与工具清单

## 跟着案例走 · 写好了检查清单，为什么助手还不能改文件

团队反复要求只改 retries，保留 timeout_seconds。你把步骤写进一个技能。第一天技能无法解析，第二天助手能复述步骤，却仍没有需要的操作入口。分两次调查，别同时改提示词和权限。

**先画出路径**

先用最短正文固定流程，依次写下读取旧值、定位键、核对差异。检查解析结果能否把技能名称与正文分开，再查目标工具由谁提供、是否被过滤。最后才去第 08 章判断这次调用能否执行。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 发现技能文件 | 检查名称与目录 | 文件存在只是起点 |
| 解析头部 | 检查名称、描述、正文 | 语法错误先在本地复现 |
| 按清单提出读请求 | 查本轮实际提供的工具 | 技能能说出工具名并不保证它可用 |
| 收到结果 | 对照两行原文 | 保留超时需要独立验证 |

**只改一个条件**

保留正文，把头部的结束分隔线拿掉。解析失败发生在工具执行之前。恢复分隔线后，即使技能能读出来，也要独立核对工具目录。

**带着这张表读源码**

[一份 Markdown 怎样变成技能](source/02-usage.md#node-1) → [从最小有效文档开始删字段](source/02-usage.md#node-2) → [从能力声明追到筛选条件](source/02-usage.md#node-3)

---

> **本章只回答一个问题**：Agere 装好之后，日常怎么用——怎么起、怎么加技能、斜杠命令有哪些、模型能调哪些工具？
> **前置知识**：[第 01 章 环境与配置](01-environment.md)。
> **本章在全书的位置**：第 01 章讲了"配置长什么样"，这一章讲"拿它干什么"。从第 03 章开始就要拆实现了，所以这一章也是你之后回查"这个命令到底干什么"的索引页。

---

## 1. 从零到第一次写入：一条完整走查

假设你刚装好 Agere。按顺序做这五步：

```bash
# 1. 建一个绝对安全的实验目录
mkdir -p ~/agere-first-lab && cd ~/agere-first-lab

# 2. 写一个待改的文件
printf 'retries = 2\ntimeout_seconds = 10\n' > settings.toml

# 3. 确认工作目录
pwd

# 4. 启动（第一次）
agere

# 5. 在界面里输入：
#    读一下 settings.toml，告诉我重试次数。
```

**你该看到什么**：Agere 读文件、回答 `2`；此时再 `cat settings.toml`，内容没变。

接着输入：

```text
把 settings.toml 里的 retries 从 2 改成 3，保留 timeout_seconds。
```

**你该看到什么**：

- 模型**提出**一个写文件的请求（界面上显示成一次工具调用）；
- 按默认策略（`accept-edits`）它可能直接执行；想看到弹窗就用 `agere --approval-policy ask` 重开一个会话；
- 允许后，文件变成 `retries = 3`、`timeout_seconds = 10`；
- 再 `cat settings.toml` 独立确认。

**如果第 4 步报 `agere-tui binary not found`**：去看 [第 14 章 §1](14-troubleshooting.md#1-启动失败)。

---

## 2. 五种启动形式

```text
agere [选项] [INITIAL_PROMPT]        交互式终端，INITIAL_PROMPT 作为首条消息
agere [选项] -p [TEXT]               无头模式：发送提示、输出结果、退出
agere mcp ...                        管理 MCP 配置，不启动会话
agere config schema                  打印 config.toml 的 JSON Schema
agere logout                         退出登录并清除保存的凭据
agere --version | -v                 显示版本
agere --help | -h                    显示帮助
```

`INITIAL_PROMPT` 为空时读取管道输入：

```bash
echo "读一下 settings.toml" | agere ""
```

同一安装里还有两个入口：

| 命令 | 指向 | 用途 |
| :--- | :--- | :--- |
| `agere-acp` | `agere.acp.entrypoint:main` | ACP 桥接（给编辑器/IDE 用），`--setup` 运行引导向导 |
| `agere-app-server` | `agere.app_server.stdio:main` | 单独跑 app server |

---

## 3. 会话选项：日常最常用的十几个

| 选项 | 说明 |
| :--- | :--- |
| `--workdir <DIR>` | 启动前切到该目录（`AGERE_CWD` 等价） |
| `-c`, `--continue` | 继续本目录最近会话；与 `--resume` 互斥 |
| `--resume [SESSION_ID]` | 恢复会话；不带 ID 时开选择器（无头模式必须带 ID） |
| `--session-id <UUID>` | 用指定 UUID 新建会话 |
| `--agent <NAME>` | 用哪个 agent（内置 `default`，或 `~/.agere/agents/NAME.toml`） |
| `--approval-policy <NAME>` | `ask`、`accept-edits`、`smart-approve`、`auto-approve` |
| `--smart-approve` | 自动分类工具调用；与 `--approval-policy` 互斥 |
| `--auto-approve`, `--yolo` | 所有工具调用不询问 |
| `--model <ALIAS>` | 本次新会话用的模型（不保存） |
| `--thinking <LEVEL>` | `off`/`low`/`medium`/`high`/`xhigh`/`max` |
| `--enabled-tools` / `--disabled-tools` | 工具过滤，可重复 |
| `--trust` | 仅本次调用信任工作目录 |
| `--worktree [NAME]` | 在 `$AGERE_HOME/worktrees` 的 git worktree 里跑；隐含 `--trust` |
| `--add-dir <DIR>` | 额外允许访问的目录 |
| `--setup` | 配置 API Key 后退出 |

### 互斥关系（踩过的坑）

| 组合 | 结果 |
| :--- | :--- |
| `--model` / `--thinking` + `-c` / `--resume` | 报错：只对新会话生效 |
| `--smart-approve` + `--approval-policy` | 报错：互斥 |
| `-c` + `--resume` | 报错：互斥 |
| `--session-id` + `-c` / `--resume` | 报错：互斥 |
| 无头模式下裸 `--resume` | 用法错误，必须给 ID |
| `--add-dir` 路径不存在 | 启动前报错 |
| `--max-price` 等上限 + 交互模式 | 只在无头模式有效 |

### 四种审批策略

| 策略 | 行为 | 什么时候用 |
| :--- | :--- | :--- |
| `ask` | 每个工具调用都问 | 第一次上手、做危险操作 |
| `accept-edits` | **默认**；编辑类自动接受，其它照规则 | 日常写代码 |
| `smart-approve` | 自动分类：安全的自动执行，风险的才问 | 想少被打断 |
| `auto-approve` | 全放行（YOLO） | 沙箱里、一次性脚本 |

超时由 `approval_timeout_seconds` 控制：不写则按策略默认（smart-approve 300 秒），`0` 关闭。

> `enable_auto_approve = false` 时，`auto-approve` 策略与 `--auto-approve` 都不可用。

---

## 4. 无头模式：一条命令跑完一个任务

有 `-p` 或 `--prompt-file` 就进无头模式。提示词优先级：`--prompt-file` 内容 > `-p TEXT` > 标准输入。

| 选项 | 说明 |
| :--- | :--- |
| `-p [TEXT]` | 提示词；为空读标准输入 |
| `--prompt-file <PATH>` | 从文件读提示词 |
| `--system-prompt-file <PATH>` | 替换系统提示（项目上下文与 AGENTS.md 仍生效） |
| `--output <FORMAT>` | `text`（默认）、`json`、`streaming` |
| `--output-dir <DIR>` | 每次退出写 `export.json` 与会话日志副本 |
| `--max-turns <N>` | 最多 assistant 轮数 |
| `--max-price <USD>` | 根会话与子 agent 累计费用上限 |
| `--max-tokens <N>` | 累计 prompt + completion token 上限 |
| `--time-limit <SECONDS>` | 超时中断，写导出文件，退出码 3 |

### 四个能直接抄的例子

```bash
# 1. 最简单的：拿一段文字回来
agere -p "总结 README"

# 2. 要结构化输出
agere -p "列出仓库里的 Python 包" --output json

# 3. 从文件读提示词，带费用上限
agere -p --prompt-file task.md --max-price 1.5

# 4. 继续上次的会话，带超时
agere -p "继续修复" -c --time-limit 600
```

### 退出码

| 码 | 含义 |
| ---: | :--- |
| `0` | 正常完成（`finished`） |
| `1` | 参数或配置错误，运行没开始（`usage_error`、`config_error`） |
| `2` | 模型 API（重试后）或运行时基础设施故障（`infrastructure_failure`） |
| `3` | 未完成就停止：轮数、token、费用、超时、`terminated`、`length`、`refusal` |
| `4` | 实验性 agent socket 服务器中止了运行（`aborted`） |

**读法**：`1` 是"根本没跑起来"，`2` 是"跑起来但基础设施坏了"，`3` 是"跑了一半被上限停了"。脚本里可以据此决定重试策略。

---

## 5. 斜杠命令：交互式终端里能干什么

标注 *忙时可用* 的在模型回合进行中也能执行；标注 *排队会丢弃* 的会清空排队中的提示词。

### 5.1 会话与对话

| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/clear [prompt]` | `/new` | 开始新对话（排队会丢弃） |
| `/compact [instructions]` | | 总结压缩历史，可给总结指令（排队会丢弃） |
| `/retry [instructions]` | | 重试失败或中断的回复 |
| `/rewind` | | 回退到之前的消息（也可连按两次 Esc） |
| `/branch` | `/fork` | 把当前对话分叉成新的可恢复会话，原会话不变（忙时可用） |
| `/rename <title>` | | 重命名当前会话（忙时可用） |
| `/resume` | `/continue` | 打开 Sessions 页面恢复已保存会话 |
| `/sessions` | | 按项目分组查看全部会话（忙时可用） |
| `/cd [path]` | | 把当前会话移到别的目录，保留对话 |
| `/goal [...]` | | 设置或查看持续推进的目标（忙时可用） |
| `/loop [schedule] [prompt]` | | 管理定时循环（忙时可用） |
| `/find [query]` | | 在对话和工具输出里搜索（忙时可用） |
| `/copy` | | 复制最后一条 agent 消息到剪贴板（忙时可用） |
| `/raw [on\|off]` | | 以原始 Markdown 显示 agent 消息（忙时可用） |
| `/paste-image` | | 粘贴剪贴板图片（仅桌面环境） |

**几个值得试一次的**：

- `/rewind` —— 回退是**原地截断**（第 10 章），不是复制；
- `/branch` —— 分叉出新的可恢复会话，用 `agere --resume <id>` 打开；
- `/compact` —— 会真的走一次模型请求，所以别指望它是瞬时的。

### 5.2 模型与 agent

| 命令 | 说明 |
| :--- | :--- |
| `/model` | 选当前模型（忙时可用） |
| `/thinking [level]`（`/effort`） | 选思考级别（忙时可用） |
| `/agent [name]` | 列出或切换 agent |
| `/status` | 显示 agent 统计、模型和提供方详情 |
| `/context` | 显示上下文窗口里有什么（系统提示、技能、对话） |
| `/whoami` | 显示当前登录用户、工作区和套餐 |

**`/context` 是排查"模型到底看见了什么"的第一工具**——它列的就是第 07 章说的"投影"。

### 5.3 配置与设置

| 命令 | 说明 |
| :--- | :--- |
| `/config` | 编辑配置项 |
| `/reload` | 重新从磁盘加载配置、agent 指令和技能 |
| `/theme` | 选主题 |
| `/log-level` | 改本终端日志级别，或保存到 config.toml |
| `/proxy-setup` | 配置代理和 SSL 证书 |
| `/voice` | 配置语音设置 |
| `/trusted-folders` | 浏览、切换或忘记受信任目录 |
| `/data-retention` | 显示数据保留说明 |

**`/reload` 和 `/config` 是一对**：`/config` 改的是运行中的配置对象；`/reload` 才是重新读盘。改完文件不 reload，可能看不到效果。

### 5.4 扩展

| 命令 | 别名 | 说明 |
| :--- | :--- | :--- |
| `/mcp [name]` | `/connectors` | 列出 MCP 服务器与连接器；子命令 `add`/`status`/`login`/`logout` |
| `/plugins` | | 显示本会话正在运行的插件 |
| `/reload-plugins` | | 重新固定本会话的插件 |
| `/skills` | | 浏览和管理技能（忙时可用） |
| `/hooks` | | 浏览、添加、编辑或删除本会话运行的钩子（忙时可用） |

### 5.5 工具、存储与诊断

| 命令 | 说明 |
| :--- | :--- |
| `/storage` | 查看占用的磁盘，归档或删除旧会话（需 StorageUsage 开启） |
| `/pr` | 显示本会话的 PR/MR（需 PR 监控开启） |
| `/log` | 显示当前交互日志文件路径 |
| `/debug` | 切换调试控制台 |
| `/stress [entries]` | 重复渲染历史条目做压力测试 |
| `/help` | 显示帮助 |

### 5.6 退出

| 命令 | 别名 |
| :--- | :--- |
| `/logout` | 退出登录并清除凭据 |
| `/exit` | `/quit`、`exit`、`quit`、`:q`、`:quit` |

> 已移除的命令：`/teleport`、`/remote-project`（3.1.1）、`/leanstall`、`/unleanstall`（3.2.1）。输入这些命令会给移除提示，而不是当作普通提示词。

---

## 6. 技能（Skill）：怎么加一个

技能是**指令包**，不是新工具。它只把一段指令塞进模型上下文。

### 6.1 最小可用样例

```markdown
---
name: toml-review
description: 检查 settings.toml / config.toml 的字段是否合法。Use when the user asks to review a TOML config.
user-invocable: true
---

# TOML 复核

1. 读取目标文件；
2. 用 `tomllib` 解析，报出第一个语法错误；
3. 只读，不修改。
```

放成 `~/.agere/skills/toml-review/SKILL.md`。

### 6.2 三个要点

1. **front matter 必须是 `---` 包起来的 YAML 映射**（`agere/core/skills/parser.py` 的 `_load_frontmatter`）；解析失败抛 `SkillParseError`。
2. **`name` 与 `description` 是模型判断"要不要加载它"的依据**，写清楚。
3. **模型通过顶层工具 `skill` 加载它**——加载后内容进入上下文。

### 6.3 放哪、怎么关

| 位置 | 说明 |
| :--- | :--- |
| `~/.agere/skills/<名>/SKILL.md` | 用户级 |
| `<项目>/.agere/skills/<名>/SKILL.md` | 项目级 |
| `<项目>/.agents/skills/<名>/SKILL.md` | 兼容 `.agents` 目录 |
| `~/.agere/plugins/<插件>/skills/...` | 随插件分发 |

开关在配置里：`enabled_skills` / `disabled_skills`，支持 glob（`search-*`）与 `re:` 正则前缀。

### 6.4 怎么验证它被加载了

```text
# 在交互界面里
/skills          → 看列表里有没有 toml-review
/context         → 看上下文里有没有它的内容
```

或者直接问模型："加载 toml-review 这个技能，然后复核 settings.toml"。

参考实现：`agere/plugins/builtins/agere/skills/worktree/SKILL.md`（内置的 worktree 技能）。

---

## 7. MCP：加一个外部工具来源

```bash
# 远程 HTTP 服务器（带 API Key 环境变量）
agere mcp add mistralai --url https://api.mistral.ai/mcp \
  --transport streamable-http --api-key-env MISTRAL_API_KEY

# 本地 stdio 服务器
agere mcp add fs --transport stdio --command npx \
  --arg -y --arg @modelcontextprotocol/server-filesystem --arg .

# 移除
agere mcp remove fs
```

常用参数：

| 参数 | 说明 |
| :--- | :--- |
| `--transport http\|streamable-http\|stdio` | 传输方式；`stdio` 必须同时给 `--command` |
| `--api-key-env <VAR>` | 保存 API Key 的环境变量名（别名 `--bearer-token-env-var`） |
| `--api-key-header` / `--api-key-format` | Key 放在哪个请求头、什么格式（默认 `Authorization` / `Bearer {token}`） |
| `--header NAME=VALUE` | 静态请求头（明文保存，密钥请用 `--api-key-env`） |
| `--scope` | OAuth scope，可重复 |
| `--no-login` | 保存 OAuth 服务器但不立即打开浏览器 |
| `--allow-insecure-http` | 允许向非 localhost 发送明文 HTTP |
| `--startup-timeout-sec` / `--tool-timeout-sec` | 启动与工具超时 |

配置里的落点是 `mcp_servers`（按 `name` 并集合并，重名校验失败），总开关 `enable_mcp`。

---

## 8. 模型能调哪些工具

清单来自生成出来的提示词快照，不用猜：

`harness/core/src/core/prompt/snapshots/_native__core__prompt__instruction_snapshots__built_in_tools_unix.snap`

### 8.1 顶层工具（8 个）

| 工具 | 一句话 | 什么时候用 |
| :--- | :--- | :--- |
| `search_tool_functions` | 在 `run_typescript` 里发现可调用的工具函数 | 编排脚本前先查有哪些函数 |
| `run_typescript` | 在沙箱里执行 TypeScript，用来编排工具调用 | 一次要串多个工具调用 |
| `wait` | 等待新输入（子代理、后台任务） | 等子代理跑完 |
| `read_file` | 读文本文件，支持 `offset` / `limit` | 读配置、读代码 |
| `write_file` | 创建或覆盖 UTF-8 文件 | 写文件 |
| `edit` | 精确字符串替换 | 改一小段 |
| `bash` | 跑 shell 命令，拿 stdout / stderr / 返回码 | 跑测试、搜文件 |
| `skill` | 加载一个技能的指令 | 加载 SKILL.md |

### 8.2 程序化工具（15 个，按命名空间）

| 命名空间 | 工具 |
| :--- | :--- |
| `file_system` | `read_file`、`write_file`、`edit`、`bash` |
| `self` | `sleep` |
| `process` | `start`、`output`、`write`、`list`、`stop` |
| `agents` | `list_configs`、`list`、`spawn`、`send_message`、`interrupt` |

> 快照有 5 个变体：`unix`、`git_bash`、`powershell`、`in_memory_bash`、`disabled`。
> 前四个的工具集合相同；`disabled` 里 **`bash` 与整个 `process.*` 组消失**，其余保留。

**自己验证**（不用读快照文件也能看）：

```bash
python - <<'PY'
import json, pathlib
p = pathlib.Path("harness/core/src/core/prompt/snapshots/"
                 "_native__core__prompt__instruction_snapshots__built_in_tools_unix.snap")
body = p.read_text(encoding="utf-8").split("---", 2)[2]
d = json.loads(body)
print([t["name"] for t in d["top_level_tools"]])
print([f'{t["programmatic_name"]["namespace"]}.{t["programmatic_name"]["name"]}'
       for t in d["programmatic_tools"]])
PY
```

### 8.3 App Server 提供的工具组

`agere.*` 组（路由名 → 配置名）：

| 配置名 | 路由名 |
| :--- | :--- |
| `todo` | `agere.todo` |
| `cron` | `agere.cron` |
| `web_fetch` | `agere.web_fetch` |
| `unified_harness_scratchpad` | `agere.unified_harness_scratchpad` |
| `compact_context` | `agere.compact_context` |
| `enter_worktree` | `agere.enter_worktree` |
| `list_projects` / `move_to_project` | `agere.list_projects` / `agere.move_to_project` |
| `get_goal` / `create_goal` / `update_goal` | `agere.get_goal` 等 |
| `start_session` / `list_sessions` / `read_session` / `rename_session` / `send_to_session` / `request_answer` / `archive_sessions` / `restore_sessions` / `mark_sessions_seen` / `pin_sessions` | `agere.*` 同名 |
| `set_pr_auto_fix` / `set_pr_archive_on_merge` / `set_pr_auto_merge` | `agere.*` 同名 |

`ui` 组：`ui.ask_user_question`（向用户提问，不受门控）。

源码：`agere/app_server/_provided_tools.py` 的 `AGERE_PROVIDED_TOOL_NAMES`。

**默认审批模式**（同一文件的 `AGERE_PROVIDED_TOOL_MODES`）：`todo`、`cron`、会话管理类默认 `ask`；`request_answer`、`unified_harness_scratchpad`、三个 goal 工具、`enter_worktree` 默认 `allow`。

### 8.4 一个必须知道的坑

`agere/core/tools/builtins/` 里有 `grep.py`、`task.py`，但**统一 Harness 里没有这两个工具**：

```python
# agere/core/config/_setting_keys.py
TOOLS_WITHOUT_EFFECT: Mapping[str, str] = {
    "grep": "there is no grep tool, and the agent searches through the shell, ...",
    "task": "subagents are started with the built-in `agents.spawn` tool",
}
```

---

## 9. 自测

1. 你想让模型"每次写文件前先校验 TOML"，该加技能、加钩子，还是加工具？为什么？
2. `agere --model foo -c` 为什么会报错？
3. 模型能不能调用 `grep` 工具？如果不能，它怎么搜索？
4. `/config` 改完为什么不生效？还要做什么？
5. `--output json` 和 `--output streaming` 的区别是什么？
6. 无头模式下退出码 `3` 意味着什么？

### 答案

1. **钩子**（`PRE_TOOL` 型 + `strict = true`）。技能只是把指令塞进上下文，拦不住；工具是新增能力，不是拦截。详见 [第 12 章](12-extensions.md)。
2. 因为 `--model` 只对**新会话**生效，与 `-c`/`--resume`（恢复已有会话）同用会冲突。
3. **不能。** 统一 Harness 没有 grep 工具（`TOOLS_WITHOUT_EFFECT`），它通过 `bash` 里的 `rg` / `grep` 搜索，走 `[tools.bash]` 的设置。
4. 因为 `/config` 改的是运行中的配置对象，磁盘文件还没变；要 `/reload` 才会重新读盘。
5. `json` 是**一次性**输出结构化结果；`streaming` 是边跑边输出增量事件流。
6. 说明 agent **没完成就被停了**：轮数、token、费用、超时、`terminated`、`length`、`refusal` 之一。

---

## 10. 本章要记住的三句话

1. **技能是指令包，不是新工具**；模型用 `skill` 工具加载它。
2. **斜杠命令分六组**：会话、模型、配置、扩展、诊断、退出；标 *忙时可用* 的在回合中也能执行。
3. **工具清单以提示词快照为准**，不是以 `builtins/` 目录为准。

---

**上一章**：[第 01 章 环境与配置](01-environment.md) ｜ **下一章**：[第 03 章 总览：一次写入的四个关口](03-overview.md)
