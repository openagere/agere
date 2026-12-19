# 第 01 章 环境与配置：Agere 有哪些配置，各管什么

## 跟着案例走 · 保存成功，重开项目却还是旧值

你准备让助手修重试次数，先想固定它使用的模型。在用户配置写入新模型后，同一项目依然显示旧模型。先把两个文件分开。项目里的 settings.toml 是本次编辑的业务数据，Agere 自己的配置才决定助手如何运行。

**先画出路径**

画两支箭头。一支从所有输入层指向最终值，另一支从保存操作指向一个可写层。若两支箭头落在不同文件，保存成功与显示不变完全可以同时成立。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 用户层写入 A | 项目层已有 B | 先假设没有更高覆盖，读到 B |
| 默认保存 C | 检查用户文件是否成为 C | 用户文件变化能证明写入落点 |
| 回到项目读取 | 仍然看到 B | 同名标量仍由项目层提供 |
| 移除样例中的 B | 现在出现 C | 这才把原因缩小到项目覆盖 |

**只改一个条件**

保留用户层和项目层，只在隔离样例里撤去项目的同名标量。若仍然没有露出用户值，检查环境、临时覆盖和当前代理。不要为了验证猜想删除真实配置。

**带着这张表读源码**

[从哪里读，默认往哪里写](source/01-environment.md#node-1) → [同一个终端里为什么可能读到不同变量](source/01-environment.md#node-2) → [用两个不同值验证层次](source/01-environment.md#node-3) → [让一个坏变量与一个好变量共存](source/01-environment.md#node-4)

---

> **本章只回答一个问题**：装好 Agere 之后，它的东西放在哪、配置分几层、有哪些开关，各自管什么？
> **前置知识**：会用命令行。**不需要**读源码。
> **本章在全书的位置**：这是全书的第 1 章，也是后面 13 章的地基。第 02 章讲怎么用，第 03 章开始拆实现。这一章只做一件事——把"Agere 的配置长什么样"摸清楚，因为后面每一章都会提到"配置里的某某开关"。

---

## 0. 先给一张地图

```text
~/.agere/                       ← Agere home（可用 AGERE_HOME 改）
  config.toml                   用户配置（唯一会被默认写回的层）
  config.d/*.toml               只读片段，config.toml 在它之上细化
  skills/<名>/SKILL.md          用户级技能
  agents/<名>.toml              用户级 agent 配置
  tools/                        用户级自定义工具
  plugins/<名>/plugin.json      用户级插件
  prompts/                      提示词覆盖
  trusted_folders.toml          哪些项目目录被信任
  worktrees/                    worktree 存放处
  logs/                         日志（logs/session/ 是会话日志）
  scratch/                      无项目会话的工作目录（永不信任）
  plugin-data/                  插件自己的数据（跨会话保留）
  mcp_oauth_tokens.json         MCP 的 OAuth 令牌
  .env                          全局环境变量文件
  cache.toml / local_projects.toml / agerehistory / utility_model_cache.json

<项目>/.agere/                  ← 项目级，只读该目录本身，不递归
  config.toml                   项目配置（必须被信任才参与合并）
  hooks.toml                    钩子
  skills/<名>/SKILL.md          项目技能
  plugins/                      项目插件
  tools/                        项目工具
  agents/                       项目 agent
  config.d/                     项目级片段

<仓库>/                         ← 源码（开发者才关心）
  agere/  harness/  tests/  docs/
```

这张地图不是画出来的，是从常量里读出来的。`agere/core/paths/_agere_home.py`：

```python
# agere/core/paths/_agere_home.py
AGERE_HOME = GlobalPath(get_agere_home)
GLOBAL_ENV_FILE = GlobalPath(lambda: AGERE_HOME.path / ".env")
MCP_OAUTH_TOKENS_FILE = GlobalPath(lambda: AGERE_HOME.path / "mcp_oauth_tokens.json")
SESSION_LOG_DIR = GlobalPath(lambda: AGERE_HOME.path / "logs" / "session")
WORKTREES_DIR = GlobalPath(lambda: AGERE_HOME.path / "worktrees")
# Every plugin's ``${PLUGIN_DATA}``: one folder per installed plugin, kept
# between sessions and across updates (Agent Plugins 1.0 §9.1).
PLUGIN_DATA_DIR = GlobalPath(lambda: AGERE_HOME.path / "plugin-data")
# The working folders of projectless sessions, never trusted.
SCRATCH_DIR = GlobalPath(lambda: AGERE_HOME.path / "scratch")
TRUSTED_FOLDERS_FILE = GlobalPath(lambda: AGERE_HOME.path / "trusted_folders.toml")
LOG_FILE = GlobalPath(lambda: AGERE_HOME.path / "logs" / "agere.log")
CACHE_FILE = GlobalPath(lambda: AGERE_HOME.path / "cache.toml")
LOCAL_PROJECTS_FILE = GlobalPath(lambda: AGERE_HOME.path / "local_projects.toml")
HISTORY_FILE = GlobalPath(lambda: AGERE_HOME.path / "agerehistory")
```

以及 `agere/core/config/harness_files/_paths.py`：

```python
# agere/core/config/harness_files/_paths.py
GLOBAL_TOOLS_DIR = GlobalPath(lambda: AGERE_HOME.path / "tools")
GLOBAL_SKILLS_DIR = GlobalPath(lambda: AGERE_HOME.path / "skills")
GLOBAL_PLUGINS_DIR = GlobalPath(lambda: AGERE_HOME.path / "plugins")
GLOBAL_REGISTRY_SKILLS_CACHE_DIR = GlobalPath(
    lambda: AGERE_HOME.path / "skills-registry-cache"
)
GLOBAL_AGENTS_DIR = GlobalPath(lambda: AGERE_HOME.path / "agents")
GLOBAL_PROMPTS_DIR = GlobalPath(lambda: AGERE_HOME.path / "prompts")
GLOBAL_AGENTS_SKILLS_DIR = GlobalPath(lambda: AGENTS_HOME.path / "skills")
```

**`AGERE_HOME` 怎么定**（`agere/utils/agere_home.py`）：

```python
# agere/utils/agere_home.py
_DEFAULT_AGERE_HOME = Path.home() / ".agere"

def get_agere_home() -> Path:
    if agere_home := os.getenv("AGERE_HOME"):
        return _resolve(agere_home)
    return _DEFAULT_AGERE_HOME

# Every path under the Agere home is derived from this, many times per request.
@lru_cache(maxsize=8)
def _resolve(agere_home: str) -> Path:
    return Path(agere_home).expanduser().resolve()
```

**自己验证一下**：

```bash
python -c "import os; print(os.path.expanduser('~/.agere'))"
ls ~/.agere
```

如果 `~/.agere` 不存在，第一次启动会自动创建，并且（在非 Windows 上）**只有属主可读**：

```python
# agere/core/paths/_agere_home.py
def restrict_agere_home_permissions() -> None:
    """Create the Agere home owner-only and strip group/other bits from it.

    Failures never block startup.
    """
    if is_windows():
        return
    try:
        ensure_private_dir(AGERE_HOME.path)
    except OSError as e:
        logger.debug("Could not restrict home permissions: %s", e)
```

> 注意 `Failures never block startup`——权限收紧失败不会阻止启动。这是一条贯穿全仓的设计习惯：**非关键路径的失败不阻断主流程**。

---

## 1. 配置文件只有两个名字

尽管层很多，真正的**文件**只有两个：

| 文件 | 层名 | 谁写 | 是否需要信任 |
| :--- | :--- | :--- | :--- |
| `~/.agere/config.toml` | `user-toml` | 用户 / `config/write` RPC 的默认落点 | 不需要（永远可信） |
| `<项目>/.agere/config.toml` | `project-toml` | 项目 | **需要**，记录在 `~/.agere/trusted_folders.toml` |

外加一个只读的片段目录：

| 目录 | 层名 | 说明 |
| :--- | :--- | :--- |
| `~/.agere/config.d/*.toml` | `user-fragments-toml` | 只读片段，`config.toml` 在它之上细化 |

**项目配置是向上找的**。`agere/core/config/layers/project.py` 的类文档：

```python
# agere/core/config/layers/project.py
class ProjectConfigLayer(BaseTomlConfigLayer):
    """Reads a project-level TOML config file.
    If no file is found in the current working directory, walks up parent directories
    until a trusted .agere/config.toml is found.
    """

    NAME = "project-toml"
```

**读法**：从当前目录开始，一层层往上找 `.agere/config.toml`，**直到找到一个已信任的**。这解释了两个现象：

1. 你在仓库子目录里跑 Agere，也能读到仓库根的 `.agere/config.toml`；
2. 如果一个目录没被信任，它会继续往上找——而不是"读到了但不生效"。

---

## 2. 配置分几层：谁覆盖谁

`agere/core/config/default_orchestrator.py` 的文档字符串把顺序写死了：

```python
# agere/core/config/default_orchestrator.py —— build_default_orchestrator 文档字符串
"""Build the CLI ConfigOrchestrator with the standard layer stack.

Priority order (lowest to highest): schema defaults, the model catalog,
GrowthBook experiments, read-only user config fragments
(``config.d/*.toml``), user TOML, project TOML, AGERE_* env vars, runtime
overrides, agent profile overrides, enforced admin config. The agent-profile
slot ships empty and is
filled in place by AgentManager; the admin layer stays on top so an enforced
org config shadows every layer below it. Both the user and project TOML
layers are installed together when
their sources are enabled, so a trusted project config inherits unspecified
values from the user config and both TOML layers override GrowthBook
assignments. The default persistence target is the user layer, otherwise a
trusted project layer, otherwise an ephemeral fallback. ...
"""
```

画成表：

| 顺序 | 层 | 来源 | 层名（代码里的 `NAME`） |
| ---: | :--- | :--- | :--- |
| 1 | schema 默认值 | 代码 | `default` |
| 2 | 模型目录 | 远端目录 | — |
| 3 | GrowthBook 实验 | 远端 | — |
| 4 | 用户片段 | `~/.agere/config.d/*.toml` | `user-fragments-toml` |
| 5 | 用户 TOML | `~/.agere/config.toml` | `user-toml` |
| 6 | 项目 TOML | `<项目>/.agere/config.toml` | `project-toml` |
| 7 | 环境变量 | `AGERE_*` | `environment` |
| 8 | 运行期覆盖 | 会话级 | `overrides` |
| 9 | agent profile | `--agent <名>` | `agent-profile` |
| 10 | 组织强制配置 | admin | 最高 |

这些层名在代码里是一组常量（`agere/core/config/layers/*.py` 的 `NAME`）：

```python
# agere/core/config/layers/*.py
NAME = "agent-profile"        # layers/agent_profile.py
NAME = "default"              # layers/default.py
NAME = "discovered"           # layers/discovered.py
NAME = "environment"          # layers/environment.py
NAME = "user-fragments-toml"  # layers/fragments.py
NAME = "overrides"            # layers/overrides.py
NAME = "project-toml"         # layers/project.py
NAME = "user-toml"            # layers/user.py
NAME = "user-supplied"        # layers/user.py（内存里塞进来的一份）
```

### 三条必须记住的规则

1. **环境变量压过项目，项目压过用户。** 你在 `config.toml` 里改的值，可能被 shell 里的 `AGERE_*` 顶掉。
2. **项目层要信任。** 未信任的 `.agere/config.toml` 不参与合并。
3. **admin 永远在最顶。** 组织强制配置会压住下面每一层。

### 一条容易忽略的规则：默认写回谁

文档字符串里那句 `The default persistence target is the user layer, otherwise a trusted project layer, otherwise an ephemeral fallback.`

**意思**：你通过 `/config` 或 `config/write` 改配置时，默认写到**用户层**（`~/.agere/config.toml`）；如果用户层不可写，才考虑已信任的项目层；再不行就写到一个临时的内存层（重启就没了）。

**这条很关键**：在项目里改配置，不会悄悄改到项目里——除非用户层写不了。

---

## 3. 合并不是字典 update

每个字段自己声明怎么合。`agere/core/config/agere_schema.py` 里长这样：

```python
# agere/core/config/agere_schema.py
providers: Annotated[list[ProviderConfig], WithUnionMerge(merge_key="name")] = ...
agent_paths: Annotated[list[Path], WithConcatMerge()] = Field(...)
compaction_model: Annotated[ModelConfig | None, WithShallowMerge()] = None
enable_mcp: Annotated[bool, WithReplaceMerge()] = True
```

| 注解 | 语义 | 例子 |
| :--- | :--- | :--- |
| `WithReplaceMerge()` | 高层整体替换低层 | `enable_mcp`、`auto_compact_threshold` |
| `WithShallowMerge()` | 对象浅合并（键级别） | `compaction_model`、`utility_models` |
| `WithUnionMerge(merge_key="name")` | 按 `merge_key` 做并集，同 key 取高层 | `providers`、`mcp_servers` |
| `WithConcatMerge()` | 列表拼接 | `agent_paths`、`enabled_skills`、`disabled_skills` |

### 跑一遍看差异

下面这段只用标准库，把四种语义都演示一遍：

```python
# merge_demo.py —— 教学模拟：四种合并语义
import json

def merge(low, high, rule):
    out = dict(low)
    for k, v in high.items():
        r = rule.get(k, "replace")
        if r == "replace" or k not in out:
            out[k] = v
        elif r == "shallow":
            out[k] = {**out[k], **v}
        elif r == "concat":
            out[k] = list(out[k]) + list(v)
        elif r == "union_name":
            by = {i["name"]: i for i in out[k]}
            for i in v:
                by[i["name"]] = i
            out[k] = list(by.values())
    return out

RULES = {"providers": "union_name", "agent_paths": "concat", "compaction_model": "shallow"}
default = {"providers": [{"name": "mistral", "base_url": "https://api.mistral.ai"}],
           "agent_paths": [], "compaction_model": {"name": "small", "thinking": "off"},
           "auto_compact_threshold": None}
user = {"providers": [{"name": "local", "base_url": "http://127.0.0.1:8080"}],
        "agent_paths": ["~/agere-agents"], "compaction_model": {"thinking": "low"},
        "auto_compact_threshold": 500}
project = {"agent_paths": ["./.agere/agents"], "auto_compact_threshold": 800}

state = merge(default, user, RULES)
state = merge(state, project, RULES)
print(json.dumps(state, ensure_ascii=False, indent=2))
```

跑出来是：

```json
{
  "providers": [
    { "name": "mistral", "base_url": "https://api.mistral.ai" },
    { "name": "local",   "base_url": "http://127.0.0.1:8080" }
  ],
  "agent_paths": ["~/agere-agents", "./.agere/agents"],
  "compaction_model": { "name": "small", "thinking": "low" },
  "auto_compact_threshold": 800
}
```

**逐条读结果**：

| 字段 | 语义 | 结果说明了什么 |
| :--- | :--- | :--- |
| `providers` | union by name | 两条都留下了——**用户加了一个提供商，默认的没被覆盖** |
| `agent_paths` | concat | 两个路径拼在一起——**不是替换** |
| `compaction_model` | shallow | `name` 来自默认，`thinking` 来自用户——**键级合并** |
| `auto_compact_threshold` | replace | 项目层的 `800` 压过用户层的 `500` |

**如果误以为是"字典 update"**：`providers` 会只剩 `local`，`agent_paths` 会只剩项目那个，`compaction_model` 会整个丢掉 `name`。

---

## 4. 配置项全景（按用途分七组）

下面是 `AgereConfigSchema` 的顶层字段，按用途归类。**完整清单以 `agere config schema` 的输出为准**。

### 4.1 模型与提供商

| 字段 | 管什么 | 备注 |
| :--- | :--- | :--- |
| `active_model` | 当前默认模型别名 | |
| `providers` | 提供商列表 | `WithUnionMerge(merge_key="name")` |
| `models` | 模型清单 | |
| `allowed_models` | 允许使用的模型 | 支持 glob 与 `re:` 正则 |
| `compaction_model` | 压缩摘要用哪个模型 | `WithShallowMerge()` |
| `vision_model` | 看图用哪个模型 | |
| `utility_models` | 标题生成等杂活模型 | |
| `catalog_default_model` / `catalog_recommended_model` / `catalog_model_aliases` | 目录推荐与别名 | |
| `api_timeout` | 单次请求超时 | |
| `api_retry_max_elapsed_time` | 重试总时长上限 | |
| `api_stream_idle_timeout` | 流式空闲超时 | |
| `api_connect_timeout` / `api_write_timeout` / `api_pool_timeout` | 连接、写入、连接池超时 | |

**为什么这几个超时要分开**：连不上、写不进去、池子满了，是三种完全不同的故障，混成一个超时就没法定位。

### 4.2 工具与权限

| 字段 | 默认 | 管什么 |
| :--- | :--- | :--- |
| `tools` | — | 每个工具自己的设置段（`[tools.file_system]` 等） |
| `enabled_tools` / `disabled_tools` | — | 工具过滤（先启用后禁用） |
| `outside_workdir` | — | 工作目录外的访问策略 |
| `default_approval_policy` | `accept-edits` | `ask` / `accept-edits` / `smart-approve` / `auto-approve` |
| `approval_timeout_seconds` | `None` | 审批等待超时；`0` 关闭；不写则按策略默认（smart-approve 300s） |
| `enable_auto_approve` | `true` | 是否允许 auto-approve（YOLO）策略与 `--auto-approve` |
| `bypass_tool_permissions` | `false` | 绕过工具权限（admin 管理场景） |
| `smart_approve_available` / `smart_approve_in_app_server` | — | 智能审批的可用性与位置 |

**`default_approval_policy` 的默认值是 `accept-edits` 而不是 `ask`**——这一点很多人会惊讶。它的字段说明里写着：

> `Approval policy to use when no --approval-policy flag is passed and the agent names none. Builtin: ask, accept-edits, smart-approve, auto-approve. Applies in both interactive and programmatic (-p/--prompt) mode.`

### 4.3 扩展：技能、插件、MCP、agent

| 字段 | 管什么 |
| :--- | :--- |
| `mcp_servers` / `enable_mcp` | MCP 服务器列表与总开关 |
| `skill_paths` / `enabled_skills` / `disabled_skills` | 技能目录与开关（支持 glob 与 `re:`） |
| `enabled_plugins` / `disabled_plugins` | 插件开关 |
| `agent_paths` / `enabled_agents` / `disabled_agents` / `default_agent` | agent 配置 |

### 4.4 会话、上下文与子代理

| 字段 | 默认 | 管什么 |
| :--- | :--- | :--- |
| `auto_compact_threshold` | `None` | 自动压缩的 token 阈值；不写则按模型上下文窗口推算 |
| `compaction_prompt_id` | — | 压缩摘要用的提示词 |
| `title_prompt_id` | 内置 | 会话标题提示词 |
| `context_warnings` | — | 上下文告警 |
| `session_logging` | — | 会话日志开关（`SessionLoggingConfig`） |
| `project_context` | — | 项目上下文（`ProjectContextConfig`） |
| `include_project_context` | `true` | 系统提示里是否带项目上下文 |
| `enable_subagents` | `true` | 是否给 agent 子代理能力 |
| `max_subagents` | `32` | 同时存活的子代理上限 |
| `max_concurrent_subagents` | `32` | 同时跑 turn 的子代理上限 |
| `enable_background_processes` | `true` | 是否给 agent 后台进程能力 |
| `managed_shell_tools_enabled` | `false` | 是否用 OS 原生 shell 工具 |
| `agent_max_output_tokens` | — | 单次回答输出上限 |
| `compaction_max_output_tokens` | — | 压缩摘要输出上限 |
| `compaction_reasoning_limit_tokens` | — | 压缩摘要的推理上限 |
| `output_limit_retries` | — | 输出被截断后重试几次 |

`max_subagents` 与 `max_concurrent_subagents` 的差别值得注意：

- `max_subagents`：**同时活着**的子代理数；超了会关掉等得最久的那个，没有可关的就失败。
- `max_concurrent_subagents`：**同时跑 turn** 的子代理数；超了直接失败，等有人跑完才能再派。

### 4.5 运行时开关

| 字段 | 默认 | 管什么 |
| :--- | :--- | :--- |
| `experimental_local_runtime_session_api` | `true` | 新开的本地会话走 Session API 路径 |
| `experimental_shared_app_server` | `false` | 同一安装的多个终端共享一个 app server |
| `enable_telemetry` | `false` | 遥测 |
| `enable_otel` / `otel_endpoint` / `otel_redaction` | — | OpenTelemetry 导出 |
| `enable_system_trust_store` | `true` | 出站 TLS 是否用系统信任库 |
| `client_cert` / `client_key` / `client_key_passphrase` | — | mTLS 客户端证书 |
| `strict_config` | — | 严格配置校验 |
| `enable_update_checks` / `enable_auto_update` | `true` | 更新检查与自动更新 |
| `max_goal_token_budget` | — | Goal 的 token 预算 |

### 4.6 界面（TUI 侧）

| 字段 | 管什么 |
| :--- | :--- |
| `theme` | 主题 |
| `vim_keybindings` | vim 键位 |
| `cursor_blink` / `disable_welcome_banner_animation` / `disable_selection_animation` | 动效 |
| `autocopy_to_clipboard` | 自动复制 |
| `enable_mouse_capture` / `enable_sticky_prompt` / `enable_user_hints` | 交互细节 |
| `collapse_turn_details` / `show_thinking_nodes` / `show_subagent_status_list` | 显示 |
| `enable_file_autocomplete` / `file_watcher_for_autocomplete` | 补全 |
| `ask_confirmation_on_exit` | 退出确认 |
| `displayed_workdir` / `context_warnings` | 显示与告警 |
| `voice_mode_enabled` | 语音 |
| `log_level` | 日志级别 |

### 4.7 工作树与 PR

| 字段 | 管什么 |
| :--- | :--- |
| `worktree_limit` / `auto_worktree` / `worktree_copy_on_write` | worktree 行为 |
| `enable_pr_monitoring` / `experimental_enable_pr_auto_fix` | PR 监控与自动修 |
| `pr_auto_fix_new_prs` / `pr_archive_on_merge_new_prs` / `pr_auto_merge_new_prs` | 新 PR 的默认开关 |
| `include_commit_signature` / `include_model_info` / `include_prompt_detail` | 提交与信息 |
| `include_project_context` | 是否带项目上下文 |

---

## 5. 环境变量：比配置更高一层

`AGERE_` 前缀 + `__` 表示嵌套，由 `pydantic-settings` 读取：

```python
# agere/core/config/layers/environment.py
env_prefix="AGERE_",
env_nested_delimiter="__",
```

所以：

```bash
# 等价于配置里的 session_logging.enabled = true
export AGERE_SESSION_LOGGING__ENABLED=1
```

文档字符串里还有一句很实用的：

```python
# agere/core/config/layers/environment.py
"""Reads AGERE_* env vars via pydantic-settings, which handles type coercion
...
unrelated tool exporting a colliding ``AGERE_*`` name cannot block startup. A
nested field such as ``AGERE_SESSION_LOGGING__ENABLED`` drops its whole
``AGERE_SESSION_LOGGING`` group.
"""
```

**意思是**：如果某个不相关的工具导出了一个撞名的 `AGERE_*` 变量，**不会导致启动失败**——它只会丢掉那一组。这是一个很贴心的容错。

常用变量（来自 `docs/reference/agere-commands.md`）：

| 变量 | 作用 |
| :--- | :--- |
| `AGERE_HOME` | Agere 数据目录（默认 `~/.agere`） |
| `AGERE_CWD` | 等价于 `--workdir` |
| `AGERE_TUI_BIN` | 启动器用哪个 `agere-tui` 二进制 |
| `AGERE_AGENT_CMD` | 等价于 `--server-cmd` |
| `AGERE_APPROVAL_TIMEOUT_SECONDS` | 审批超时（秒），`0` 禁用 |
| `AGERE_EXPERIMENTAL_SHARED_APP_SERVER` | 覆盖共享 app-server 开关（仅本次启动） |
| `AGERE_CLIENT_CERT` / `AGERE_CLIENT_KEY` / `AGERE_CLIENT_KEY_PASSPHRASE` | mTLS |

---

## 6. 怎么查看与修改

| 你想干什么 | 怎么做 |
| :--- | :--- |
| 看完整 schema（含每个内置工具的设置） | `agere config schema` |
| 在界面里改配置项 | 斜杠命令 `/config` |
| 改完让配置重新生效 | 斜杠命令 `/reload`（重新从磁盘加载配置、agent 指令和技能） |
| 看哪个值来自哪一层 | `config/effective/read` RPC |
| 程序化写配置 | `config/write` RPC |

源码位置：

- 读：`agere/app_server/_config_introspect.py`（`config/read`、`config/effective/read`，返回里带每个字段的 `ConfigLayerValueWire`）
- 写：`agere/app_server/_config_write.py`（`config/write`）

`config/write` 有个细节值得知道——它**只落"必填字段 + 被改的那个字段"**：

```python
# agere/app_server/_config_write.py
# Only these fields are required for a valid persisted model entry; all other
# ModelConfig fields have defaults. Writing only required fields + the changed
# field avoids baking in values from higher-priority layers (admin, agent
# profiles) into the user's writable config.
_REQUIRED_MODEL_FIELDS = {"name", "provider", "alias"}
```

**为什么**：如果你在界面里改了一个模型，而把 admin 层的值也一起写进用户配置，那等于把"组织策略"复制成了"个人选择"——下次策略改了，你的副本还在。所以只写必需的。

---

## 7. 五个常见场景配方

### 场景 1：换默认模型

```toml
# ~/.agere/config.toml
active_model = "my-fast-model"

[[providers]]
name = "local"
base_url = "http://127.0.0.1:8080"

[[models]]
alias = "my-fast-model"
provider = "local"
name = "qwen2.5-coder"
```

> 注意 `providers` 是 union 合并——加一个不会顶掉原有的。

### 场景 2：关掉遥测

```toml
# ~/.agere/config.toml
enable_telemetry = false
```

或一次性的：

```bash
AGERE_ENABLE_TELEMETRY=0 agere
```

### 场景 3：限制可用工具

```toml
# ~/.agere/config.toml
enabled_tools = ["read_file", "write_file", "edit"]
```

### 场景 4：加一个 MCP 服务器

```bash
agere mcp add fs --transport stdio --command npx \
  --arg -y --arg @modelcontextprotocol/server-filesystem --arg .
```

### 场景 5：让多个终端共享一个 app server

```toml
# ~/.agere/config.toml
experimental_shared_app_server = true
```

> 设了手动覆盖（`AGERE_APP_SERVER_CMD` 等）之后，这条**不生效**——启动器会退回私有进程（见第 04 章）。

---

## 8. 配置没生效？四步排查

| 步骤 | 查什么 | 怎么查 |
| ---: | :--- | :--- |
| 1 | 是不是被环境变量盖了 | `env \| grep AGERE_` |
| 2 | 项目层是不是没被信任 | 看 `~/.agere/trusted_folders.toml` |
| 3 | 是不是写到了别的层 | 调 `config/effective/read`，看 `origin` |
| 4 | 是不是字段合并语义搞错了 | 看 schema 上的 `Annotated[...]` 注解 |

**一个具体的坑**：你在 `~/.agere/config.toml` 设了 `auto_compact_threshold = 500`，在项目里设了 `800`，又 `export AGERE_AUTO_COMPACT_THRESHOLD=1000`。生效值是 `1000`——因为环境变量在项目之上。

---

## 9. 一个必须知道的坑：`[tools.grep]` 没用

统一 Harness 里没有 `grep` 和 `task` 这两个工具。`agere/core/config/_setting_keys.py` 写得很直接：

```python
# agere/core/config/_setting_keys.py
TOOLS_WITHOUT_EFFECT: Mapping[str, str] = {
    "grep": (
        "there is no grep tool, and the agent searches through the shell, so `rg`"
        " and `grep` follow your shell tool's settings, such as [tools.bash]"
    ),
    "task": "subagents are started with the built-in `agents.spawn` tool",
}
```

同一个文件里还有 `RETIRED_TOOL_NAMES`（已退役的工具名，写了不会报错也不会生效）。**所以**：按老文档写的 `[tools.grep]` 是静默失效的。

---

## 10. 自测

1. 你在 `~/.agere/config.toml` 设了 `auto_compact_threshold = 500`，在项目 `.agere/config.toml` 设了 `800`（项目已信任），shell 里还有 `AGERE_AUTO_COMPACT_THRESHOLD=1000`。生效值是几？
2. 如果项目目录**没被信任**呢？
3. `providers` 的合并语义是什么？为什么不是替换？
4. `config/write` 为什么只写"必填字段 + 被改的字段"？
5. `AGERE_SESSION_LOGGING__ENABLED=1` 等价于配置里的什么？
6. 为什么 `[tools.grep]` 写了没反应？

### 答案

1. **`1000`。** 环境变量在项目层之上。
2. **`500`。** 未信任的项目层不参与合并，退回到用户层。
3. **按 `name` 并集**（`WithUnionMerge(merge_key="name")`）。因为用户经常要"加一个提供商"，如果替换，加一个就会把默认的全清掉。
4. 避免把高层（admin、agent profile）的值"烤进"用户的 `config.toml`——否则组织策略改了，用户配置里的副本还在。
5. `session_logging.enabled = true`。`__` 表示嵌套。
6. 因为统一 Harness 没有 grep 工具（`TOOLS_WITHOUT_EFFECT`）。agent 通过 shell 搜索，跟着 `[tools.bash]` 的设置。

---

## 11. 本章要记住的三句话

1. **用户配置在 `~/.agere/config.toml`，项目配置在 `<项目>/.agere/config.toml`，环境变量 `AGERE_*` 压在最上面。**
2. **项目配置必须先被信任；admin 配置永远在顶；默认写回用户层。**
3. **合并方式由字段自己声明**（替换 / 浅合并 / 并集 / 拼接），不是字典 update。

---

**下一章**：[第 02 章 怎么用：技能、斜杠命令与工具清单](02-usage.md)
