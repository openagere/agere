# 第 12 章 扩展：技能、钩子、插件、MCP 与子代理

## 跟着案例走 · 让只读复核员检查差异，它能顺手修一下吗

主助手完成修改后，你把复核任务交给子代理。要求它只报告两行差异。后来它发现超时也变了，想直接修复。现在要查的是这次写入如何被约束，以及父会话怎样拿到复核结果。

**先画出路径**

先把清单放在技能里。若还要在生命周期节点运行命令，检查钩子声明。若确实需要独立会话复核，再分别写出会话规则与代理规则的判定，合并后才决定能否继续。等待结果与授予权限彼此独立。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 父侧 allow，代理 deny | 保留代理拒绝 | 追代理规则的理由 |
| 父侧 deny，代理 allow | 保留父侧拒绝 | 只改代理规则不能放行 |
| 父侧 ask，代理 allow | 仍需询问 | 允许的一侧不能取消提问 |
| 双方都 ask | 检查询问范围是否覆盖两侧 | 合并询问后仍要等实际回答 |

**只改一个条件**

令父侧允许、代理侧拒绝，再交换两侧。两次都应拒绝。若两边都要求询问，就要检查提问覆盖的范围。口头说只读无法替代实际权限配置。

**带着这张表读源码**

[先判断是否真的需要子代理](source/12-extensions.md#node-1) → [手算两侧权限的交集](source/12-extensions.md#node-2) → [父会话怎样等到复核结束](source/12-extensions.md#node-3) → [用权限矩阵检查复核员](source/12-extensions.md#node-4)

---

> **本章只回答一个问题**：加一个"只读复核"功能，该选哪一层？选完怎么落地？
> **前置知识**：[第 08 章 工具与权限](08-tools-permissions.md)。
> **本章在全书的位置**：前面 11 章讲的是"系统怎么运转"。这一章讲"你能往哪儿插东西"。

---

## 1. 先猜

你想让 Agere"每次改完 `settings.toml` 之后，自动做一次只读复核"。

**预测**：

1. 这该用 Skill、Hook、MCP、子代理，还是改 Core？
2. 开一个子代理做复核，就等于"隔离"了吗？
3. 子代理会不会继承你所有的权限？

---

## 2. 决策树：从便宜到贵

```
Q0 现有工具能做完吗？ ── 能 ──► 直接用（成本最低）
        │ 不能
        ▼
Q1 要复用一套流程指令？ ── 是 ──► Skill
        │
        ▼
Q2 要在某个时机自动拦截/插入？ ── 是 ──► Hook
        │
        ▼
Q3 要接外部系统？ ── 是 ──► MCP
        │
        ▼
Q4 要隔离上下文并行干活？ ── 是 ──► 子代理
        │
        ▼
Q5 都不满足 ──► 改产品能力 / Core（最后手段）
```

**答案**：复核流程本身是 Skill；"改完自动触发"是 Hook（`POST_TOOL`）；要隔离上下文才用子代理。

---

## 3. 五种扩展点，五个落点

| 扩展点 | 你写什么 | 放哪 |
| :--- | :--- | :--- |
| **Skill** | `SKILL.md` 文件夹 | `~/.agere/skills/<名>/`、`<项目>/.agere/skills/<名>/`、`.agents/skills/<名>/` |
| **Hook** | `hooks.toml` 一段 | `<项目>/.agere/hooks.toml` |
| **Plugin** | 含 `plugin.json` 的目录 | `~/.agere/plugins/<名>/`、`<项目>/.agere/plugins/<名>/` |
| **MCP** | `config.toml` 里 `mcp_servers` | 配置文件 |
| **自定义工具** | `BaseTool` 子类 | `agere/core/tools/`（内置）或 `.agere/tools/` |

路径常量出处：`agere/core/config/harness_files/_paths.py`（`GLOBAL_SKILLS_DIR = AGERE_HOME/skills` 等）与 `agere/core/paths/_local_config_files.py`（项目级 `.agere/skills`、`.agere/plugins`、`.agere/tools`、`.agents/skills`）。

---

## 4. Skill：一个带 YAML 头的 Markdown 文件夹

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

**三个要点**：

1. front matter 必须是 `---` 包起来的 **YAML 映射**（`agere/core/skills/parser.py` 的 `_load_frontmatter`）；解析失败抛 `SkillParseError`。
2. `name` 与 `description` 是模型判断"要不要加载"的依据。
3. 模型通过**顶层工具 `skill`** 加载它——加载后内容进上下文。**Skill 不给模型新能力。**

开关：`enabled_skills` / `disabled_skills`，支持 glob 与 `re:` 前缀。

---

## 5. Hook：`hooks.toml` 里的一条 `[[hooks]]`

字段（`agere/core/hooks/models.py` 的 `HookConfig`）：

| 字段 | 说明 |
| :--- | :--- |
| `name` | 名字 |
| `type` | `HookType` 之一 |
| `command` | 要执行的命令（不能为空） |
| `match` | 匹配串，可选 |
| `timeout` | 秒，默认 `60.0` |
| `strict` | 仅严格型有效；为真时失败可**阻断** |
| `description` | 说明 |

九种 `HookType` 与两组分类：

```python
# agere/core/hooks/models.py
class HookType(StrEnum):
    POST_AGENT = auto()
    PRE_TOOL = auto()
    POST_TOOL = auto()
    PRE_AGENT = auto()
    NOTIFICATION = auto()
    SESSION_START = auto()
    SESSION_END = auto()
    PRE_LLM = auto()
    POST_LLM = auto()


# Where a failing hook may block instead of letting things through.
STRICT_HOOK_TYPES = frozenset({
    HookType.PRE_TOOL,
    HookType.POST_TOOL,
    HookType.PRE_AGENT,
    HookType.PRE_LLM,
    HookType.POST_LLM,
})

# Hooks the app server fires itself, outside the engine's turn.
HOST_HOOK_TYPES = frozenset({
    HookType.NOTIFICATION,
    HookType.SESSION_START,
    HookType.SESSION_END,
})
```

**两条规则**：

- `strict = true` 只对 `STRICT_HOOK_TYPES` 有效；写在别的类型上会**校验失败**；
- `HOST_HOOK_TYPES` 在引擎回合之外由 app server 触发——`session_start` **不会**为子代理运行。

**校验的实现**（同一文件）：

```python
# agere/core/hooks/models.py（HookConfig 的校验器）
    @model_validator(mode="after")
    def _apply_defaults_and_constraints(self) -> Self:
        if self.strict and self.type not in STRICT_HOOK_TYPES:
            allowed = " / ".join(sorted(STRICT_HOOK_TYPES))
            raise ValueError(f"strict is only valid for {allowed} hooks")
        if self.timeout is None:
            self.timeout = _DEFAULT_HOOK_TIMEOUT
        return self
```

**最小样例**：

```toml
[[hooks]]
name = "block-bad-toml"
type = "PRE_TOOL"
match = "file_system.write_file"
command = "python check_toml.py"
strict = true
timeout = 15
description = "写入前校验 TOML 语法，不合法就阻断"
```

> `hooks.toml` 会被 shell 执行，所以它在受保护路径里——模型不该改它。

---

## 6. Plugin：Agent Plugins 1.0 包

内置插件是最小样板（`agere/plugins/builtins/agere/plugin.json`）：

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "agere",
  "version": "1.0.0",
  "description": "Skills and capabilities shipped with Agere",
  "author": { "name": "Agere" },
  "extensions": {
    "ai.agere.app": { "schemaVersion": 1, "displayName": "Agere", "toolNamespace": "agere" }
  }
}
```

一个插件是一个目录：`plugin.json` 在根，`skills/<名>/SKILL.md` 在下面，还能带 hooks 与 MCP server。

**插件里的 hook 有一条额外约束**（`RuntimeHookDefinition.validate_plugin_source`）：

```python
# agere/core/hooks/models.py
    @model_validator(mode="after")
    def validate_plugin_source(self) -> Self:
        is_plugin = self.source in {HookSource.PROJECT_PLUGIN, HookSource.GLOBAL_PLUGIN}
        if is_plugin and self.plugin_name is None:
            raise ValueError("plugin hook definitions require plugin_name")
        if not is_plugin and self.plugin_name is not None:
            raise ValueError("non-plugin hook definitions cannot set plugin_name")
        return self
```

**读法**：来自插件的 hook **必须**带 `plugin_name`；不是插件来源的 hook **不许**带。两个方向都校验。

---

## 7. MCP：配置里的一条记录

```python
# agere/core/config/agere_schema.py
mcp_servers: Annotated[
    list[MCPServer],
    WithUnionMerge(merge_key="name"),      # 按 name 并集合并
    AfterValidator(_unique_by("name")),    # 重名校验失败
] = Field(default_factory=list)
enable_mcp: Annotated[bool, WithReplaceMerge()] = True
```

命令行加一条：

```bash
agere mcp add fs --transport stdio --command npx \
  --arg -y --arg @modelcontextprotocol/server-filesystem --arg .
```

---

## 8. 子代理：权限只收不放

这是本章最该记住的一段。子代理的权限**永远不超过父会话**：

```python
# agere/app_server/_subagent_permissions.py
"""Decide a declared subagent's calls under its profile's rules and its session's.

A profile narrows a tool per call: ``[tools.read_file] denylist`` refuses some
paths, ``[tools.bash] allowlist`` runs some commands unattended, ``permission =
"ask"`` prompts for a tool the session runs freely. The Runtime's ceiling holds
one allow/ask/deny per tool, so it cannot carry any of that. The per-call half is
answered here, with the same resolver the session uses, read against the
profile's configuration.

The session's own answer still applies. A profile is a point inside the session's
envelope, as its ceiling is: it can refuse or prompt for what the session allows,
never allow what the session refuses or prompts for. Profiles can come from
plugins, and none of them is a grant.
"""
```

合并两条答案时取**更严**的那个：

```python
# 同一文件
def narrower(
    session: PermissionOutcome, profile: PermissionOutcome
) -> PermissionOutcome:
    """The stricter of two answers about one call.

    A refusal beats a prompt and a prompt beats a pass. Two prompts become one
    asking for both scopes, so the user's answer covers both sides. A prompt for
    the whole tool already covers any scope, so it is kept as is.
```

**一句话**：**拒绝 > 询问 > 放行**。

**为什么 profile 不能放行**：文档字符串那句 `Profiles can come from plugins, and none of them is a grant.` —— 插件可以带 profile，所以**不能**让 profile 成为授权来源。

### 8.1 等待与超时

```python
# agere/app_server/_session_api_subagents.py
    async def wait(self, timeout_ms: int) -> SessionSubagentsWaitResponse:
        """Wait up to ``timeout_ms`` until no subagent has a Turn running.

        Starts no Turn of the root's: a subagent's late result stays queued for
        it. Each round follows every running Turn to its end for up to
        ``RELIST_SECONDS`` and retries only unread subagents on an exponential
        backoff up to ``RELIST_SECONDS``, then lists the subagents again so a
        Turn started meanwhile is waited for too. A subagent that cannot be
        read, or a failed ``subagents/list``, counts as not yet settled and is
        retried with backoff until the deadline. ``running`` names the
        subagents found running by the last successful listing when the time
        ran out.
        """
        found: list[_RunningSubagent | _UnreadSubagent] = []
        unread_delays: dict[str, float] = {}
        list_delay = STREAM_RETRY_SECONDS
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                while True:
                    try:
                        current = await self._running()
                    except Exception as exc:
                        self._record_list_error(exc)
                        await asyncio.sleep(list_delay)
                        list_delay = min(list_delay * 2, RELIST_SECONDS)
                        continue
                    self._logged_list_error = None
                    list_delay = STREAM_RETRY_SECONDS
                    found = current
                    if not found:
                        return SessionSubagentsWaitResponse(settled=True)
                    await self._until_ended(found, unread_delays)
        except TimeoutError:
            return SessionSubagentsWaitResponse(
                settled=False, running=[subagent.ref() for subagent in found]
            )
```

**超时不是"卡死"**：它返回 `settled=False` 并**点名**还在跑的子代理（`running=[...]`）。

**三个细节**：

| 细节 | 含义 |
| :--- | :--- |
| `Starts no Turn of the root's` | 等待不会启动根会话的新回合 |
| 指数退避 `list_delay = min(list_delay * 2, RELIST_SECONDS)` | 列举失败会退避重试，直到 deadline |
| `running` 来自**最后一次成功列举** | 超时时告诉你"我知道还在跑的" |

---

## 9. 反例：子代理不是沙箱

"我开了个子代理，所以它是隔离的"——**错**。

| 隔离的是什么 | 不是隔离的是什么 |
| :--- | :--- |
| 上下文（它有自己的对话） | 文件系统 |
| 会话身份 | 权限（只会更严，不会更松） |
| 并发执行 | 网络、环境变量 |

**证据**：`_subagent_permissions.py` 的文档字符串说得很直接——profile 只能"拒绝或询问"，**不能**"允许会话拒绝的东西"。

---

## 10. 自定义工具：`BaseTool` 子类

内置工具都是 `BaseTool` 的子类。看一个最小的：

```python
# agere/core/tools/builtins/ask_user_question.py
from __future__ import annotations

from typing import ClassVar

from agere.core.tools.base import (
    BaseTool,
    BaseToolConfig,
    BaseToolState,
    ToolPermission,
)
from agere.questions import (
    UserQuestionRequest as AskUserQuestionArgs,
    UserQuestionResult as AskUserQuestionResult,
)


class AskUserQuestionConfig(BaseToolConfig):
    permission: ToolPermission = ToolPermission.ALWAYS
```

**读法**：一个工具由三部分组成——**参数模型**（`AskUserQuestionArgs`）、**结果模型**（`AskUserQuestionResult`）、**配置**（`AskUserQuestionConfig`，里面声明权限）。

**`ToolPermission` 是干什么的**：它决定这个工具在默认策略下的待遇。`ToolPermission.ALWAYS` 表示"总是要问"。

**加一个内置工具的步骤**：

1. 在 `agere/core/tools/builtins/` 新建一个 `.py`；
2. 定义 `BaseTool` 子类 + 配置类；
3. 在工具注册处登记；
4. 跑 `uv sync --all-extras`（因为改了 Python 侧，需要 restage）；
5. 补测试。

> 注意：**内置工具走的是 Core 的 `RuntimeBuiltinToolCall` 路由**。如果你只是想让模型多一个能力，优先考虑 **MCP**（不改仓库）或**客户端声明工具**。

**客户端声明工具**（不改仓库）：

```python
# harness/runtimes/python/python/agere_local_harness/agere/_declared_tools.py
"""Tools a Session API client declares and runs itself.

A client declares tools in ``AgentConfig.tools`` with ``config/write``. The
model calls them like any provided tool, and each call becomes a
``client_tool`` callback that the client answers with ``callback/result``.
...
"""
```

**两个约束**（同一文件）：

1. 声明的工具组会**盖在**同名的 Session / MCP / connector 工具组之上；
2. 未回答的调用只在内存里；进程停掉后重开 Session，客户端会**用同一个 ID 再次收到**这个回调。

---

## 11. 五种扩展点对照总表

| | Skill | Hook | Plugin | MCP | 子代理 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 你写什么 | `SKILL.md` | `hooks.toml` 一段 | `plugin.json` 目录 | `mcp_servers` 一条 | 一个 agent 配置 |
| 给模型新能力吗 | **不** | 不 | 看内容 | **是** | 不 |
| 能拦截吗 | 不 | **是**（`strict`） | 看内容 | 不 | 不 |
| 跑在哪 | 上下文里 | 外部进程 | 同左 | 外部服务 | 独立会话 |
| 权限来源 | 继承会话 | 继承会话 | 继承会话 | 继承会话 | **只会更严** |
| 成本 | 最低 | 低 | 中 | 中 | 高 |
| 配置开关 | `enabled_skills` | — | `enabled_plugins` | `enable_mcp` | `enable_subagents` |

**怎么选，一句话**：

- 想复用流程 → Skill；
- 想在某个时机拦一下 → Hook；
- 想打包分发 → Plugin；
- 想接外部系统 → MCP；
- 想隔离上下文并行 → 子代理；
- 都不行 → 改 Core（最后手段）。

---

## 12. 自测

1. 要在写文件前校验 TOML，该用哪种 `HookType`？`strict` 有用吗？
2. 子代理能不能拿到比父会话更宽的权限？
3. `wait(timeout_ms)` 超时返回什么？
4. 插件来源的 hook 有什么额外要求？
5. `Profiles can come from plugins, and none of them is a grant.` 是什么意思？
6. `wait` 超时时 `running` 列表来自哪里？

### 答案

1. `PRE_TOOL`（严格型），`strict = true` 有效。`POST_TOOL` 发生在写入之后，拦不住。
2. **不能。** `narrower()` 取两者中更严的：拒绝 > 询问 > 放行。
3. `SessionSubagentsWaitResponse(settled=False, running=[...])`——`running` 里是**最后一次成功列举**时还在跑的子代理。
4. 必须带 `plugin_name`（`validate_plugin_source` 会校验），且来源必须是 `PROJECT_PLUGIN` 或 `GLOBAL_PLUGIN`。
5. 意思是：**profile 不能作为授权来源**——因为它可以来自插件，而插件是第三方写的。profile 只能收紧，不能放宽。
6. 来自**最后一次成功的 `subagents/list`**。超时时 `running` 列的就是那批。

---

## 13. 本章要记住的三句话

1. **选型从便宜到贵**：现有工具 → Skill → Hook → MCP → 子代理 → 改 Core。
2. **Hook 只有 6 种类型能 `strict`**；宿主型（NOTIFICATION / SESSION_START / SESSION_END）由 app server 触发。
3. **子代理权限只收不放**：`narrower` 取更严者，profile 永远不是 grant。

---

**上一章**：[第 11 章 上下文](11-context.md) ｜ **下一章**：[第 13 章 开发与测试](13-dev-test.md)
