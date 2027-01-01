# Agere 与 Mistral Vibe 对比分析

**对比对象**

- 本仓库：`D:\Github\agere`（Agere 0.0.1，最近提交 `1bc8918`，2026-12-17）
- 上游参照：`D:\Github\mistral-vibe`（Mistral Vibe 3.2.3，最近提交 `35af010`，2026-12-11）

**测量口径**：2026-12-17 在两个工作区直接统计（`find` / `wc` / `grep` / `diff`），不含 `.git`、`.venv`、`.native-build`、`dist` 等构建产物，也不算 `agere_local_harness/` 这种由 `harness/` 生成的副本。文中所有数字都是仓库内可复现的静态计数，不是运行时测量。

> **历史基线**：本文记录的是 2026-12-17 的测量结果，其中「品牌残留」一节（`MISTRAL_API_KEY`、`mistral-medium-3-5`、`author: Mistral AI` 等）已在此后的一次全仓库改名中处理完毕，现仅 `LICENSE`、`NOTICE` 与 README 的上游致谢保留上游名称。阅读残留清单时请以该说明为准。

---

## 1. 结论速览

Agere 是 **Mistral Vibe 3.2.3 的派生工程**，不是另起炉灶的实现：

- 两份仓库的 `docs/adr/` 目录**逐字节同名同序**（22 份 ADR，编号 0001–0023，缺 0010）。
- Rust「Unified Harness」内核几乎完全一致：两边都是 226 个 `.rs` 文件，行数 103,233 vs 103,098（差 135 行）。
- App server 协议层规模一致：`protocol.py` 5,296 行 vs 5,291 行，`"family/name"` 形式的方法字面量两边都是 173 个。
- 配置文件、`~/.agere` ↔ `~/.vibe` 路径体系、hooks、MCP、skill 发现顺序、审批策略、会话 append-only 日志，都属于同一套设计。

Agere 做的改动集中在**四件事**：

1. **去掉 Mistral 账号与商业化层**：登录/OIDC、组织管理配置、计费、身份、平台凭据、实验开关、反馈、模型目录服务全部删除。
2. **去掉 Mistral 自家 LLM SDK**：`mistralai==3.5.0` 被完全移除（0 处 import，Vibe 侧 210 个文件引用），供应商改为纯通用适配器（Anthropic / OpenAI Chat / OpenAI Responses / Bedrock / Vertex）。
3. **终端界面外置**：仓库内 1,524 个 `.rs` / 251,616 行的 `cli-rust` TUI 被整体移出，改由独立仓库 `openagere/agere-tui` 提供，本仓库只保留 232 行的启动器。
4. **分发方式改为 npm 优先**：`@openagere/agere` + 6 个平台包，内置 `agere-tui` 二进制与 PyInstaller 冻结的 `agere-app-server`，用户不需要 Python 或 Rust。

同时，Agere 保留了 Vibe 的大量「品牌残留」：`MISTRAL_API_KEY`、`action.yml` 的 `author: Mistral AI`、`.vibe/skills` 目录、`.agents/skills/vibe-*`、默认 `active_model = "mistral-medium-3-5"`、语音配置仍指向 Mistral 音频模型名（见第 12 节）。

---

## 2. 仓库元数据

| 维度 | Agere | Mistral Vibe |
| --- | --- | --- |
| `pyproject` 版本 | 0.0.1 | 3.2.3 |
| 项目描述 | `CLI coding agent with external agere-tui host` | `Minimal CLI coding agent by Mistral` |
| 作者字段 | Agere | Mistral AI |
| 许可证 | Apache-2.0 | Apache-2.0 |
| git 提交数 | 12 | 113（浅历史） |
| 早期提交 | — | 历史完整，含 `v3.2.3 (#1847)` 等 PR 号 |
| CHANGELOG | 802 字节，单条 0.0.1 记录 | 271 KB，完整版本史 |
| 包名 / 主包目录 | `agere` / `agere/` | `mistral-vibe` / `vibe/` |
| 用户配置目录 | `~/.agere`（`AGERE_HOME`） | `~/.vibe`（`VIBE_HOME`） |
| 项目配置目录 | `.agere/` | `.vibe/` |
| 环境变量前缀 | `AGERE_*` | `VIBE_*` |

结论：Agere 的 git 历史不是从 Vibe 克隆下来的（无共同祖先），是一次**快照式派生**——12 个提交里包含「适配四个测试到本 build 的行为」「从启动基准里去掉私有 build 的 mistral provider」这类收尾提交。

---

## 3. 代码规模

### 3.1 总量

| 指标 | Agere | Mistral Vibe | 差额 |
| --- | --- | --- | --- |
| 主包 Python 文件 | 578 | 746 | −168 |
| 主包 Python 行数 | 223,390 | 287,707 | −64,317 |
| Harness Rust（`.rs`） | 226 文件 / 103,233 行 | 226 文件 / 103,098 行 | +135 行 |
| Harness Python runtime | 158 文件 / 97,141 行 | 164 文件 / 100,045 行 | −6 文件 / −2,904 行 |
| 仓库内 Rust TUI | 0 | 1,524 文件 / 251,616 行 | 全部移出 |
| 测试文件（`test_*.py`） | 589 | 799 | −210 |
| 测试函数（`def test_`） | 9,635 | 15,135 | −5,500 |
| 直接依赖条数 | 97 | 102 | −5 |

Python 主包少掉的 64k 行里，最大块是 `app_server`（−38k）与 `core`（−14k），其余来自被删除的 `cli`（TUI）与 `setup`（引导向导）。

### 3.2 子包级对比

| 子包 | Agere 文件 / 行 | Vibe 文件 / 行 |
| --- | --- | --- |
| `app_server` | 300 / 151,543 | 352 / 189,654 |
| `core` | 213 / 60,765 | 275 / 74,681 |
| `utils` | 29 / 4,367 | 29 / 4,481 |
| `acp` | 20 / 5,253 | 21 / 6,713 |
| `cli` | 2 / 232 | 31 / 2,654 |
| `setup` | 2 / 277 | 23 / 7,995 |
| `observability` | 2 / 272 | 3 / 719 |
| `plugins` | 2 / 0 | 4 / 129 |
| `cli-rust` | — | 1,524 `.rs` / 251,616 |

`utils` 几乎相等（29 文件，差异 114 行），说明基础设施层是原样搬过来的。

---

## 4. 架构对比

两边是同一条四层链路：

```
Agere:  agere-tui (独立仓库, Ratatui)                ← 客户端
          │ stdio / 本地 socket / Windows 命名管道
        agere/app_server  (会话宿主, 产品 RPC)
          │ Session API
        agere_local_harness (Python 运行时: 副作用、I/O、持久化)
          │ PyO3 `_native` (abi3-py312)
        harness/core (Rust crate `agere-unified-harness`: 真正的 agent loop)

Vibe:   vibe/cli-rust (仓库内, Ratatui)  →  vibe/app_server  →  mistralai_vibe_local_harness  →  harness/core (`mistralai-unified-harness`)
```

共同点（均已在代码中核对）：

- agent loop 在 Rust，Python 只做副作用执行与持久化；`deno_core` / `deno_ast`（V8）内嵌于内核，承载 `run_typescript` 编程式工具编排。
- 同一个 Rust crate 同时导出 Python（PyO3）、Node（napi）、以及 benchmark 可执行文件。
- 构建入口都是自定义 PEP 517 后端 `build_backend/maturin_backend.py`（`maturin==1.14.1`），把 `harness/core` 暂存到 `.native-build/harness-core` 再编译，musl 走 `ziglang`。
- 进程服务、共享 app server（锁文件选举 + 0700 run 目录 + socket/命名管道）、事件重放缓冲、`connection/resync` 背压，两边结构一致。
- 启动成本守门也一并继承：`scripts/check_import_contracts.py`、`scripts/check_startup_import_cost.py`、`suggest_lazy_imports.py`、`startup_import_cost.{agere,vibe}.toml`。

结构性差异：

| 项 | Agere | Vibe |
| --- | --- | --- |
| harness 来源 | 内置在本仓库 `harness/` 并随包编译 | 同样是本仓库 `harness/`，但另外在依赖里带 `mistralai-vibe-harness==0.1.40` |
| 依赖注入方式 | `AGERE_EXTERNAL_HARNESS=1`、`AGERE_PREBUILT_HARNESS_WHEEL` | `VIBE_EXTERNAL_HARNESS`、`VIBE_PREBUILT_HARNESS_WHEEL`、`VIBE_PREBUILT_RUST_TUI` |
| TUI 二进制来源 | `AGERE_TUI_BIN` → `agere/_bin` → `PATH`，版本由 `scripts/ci/tui.lock` 锁定（当前 `v0.1.0` / `d311f06`） | wheel 内打包 `vibe/_bin/vibe-rs`，与主包同版本 |
| 排行榜/基准二进制 | 保留 `benchmark-engine`、`benchmark-tool-discovery` | 保留 `vibe-replay` 回放工具 |

---

## 5. App server 与协议

| 指标 | Agere | Vibe |
| --- | --- | --- |
| `protocol.py` 行数 | 5,296 | 5,291 |
| `server.py` 行数 | 4,621 | 5,769 |
| `app_server` 顶层模块 | 259 | 313 |
| 方法字面量（`"family/name"` 去重） | 173 | 173 |
| 协议版本 | 1 | 1 |
| 传输 | 进程内有界队列、换行分隔 stdio、本地 socket / Windows 命名管道、`multiplex.py` | 同 |

**只在 Vibe 出现的 `app_server` 模块**（58 个），按功能归类：

- 账号与商业化：`_account.py`、`_billing.py`、`_identity.py`、`_org_config_service.py`、`_admin_config.py`、`_auth_context.py`、`_sign_in_endpoints.py`、`_setup_oidc.py`、`_credential_selection.py`、`_platform_credentials.py`、`_platform_credential_headers.py`、`_platform_credential_lenders.py`、`_connection_credentials.py`
- 实验与远程配置：`_experiments_service.py`、`_remote_value_service.py`、`_cached_layers.py`、`_missing_layers.py`
- 模型目录：`_model_catalog_service.py`
- 语音与旁白：`_voice_controller.py`、`_narration.py`
- 聊天机器人：`_vibe_bot.py`、`_vibe_bot_start.py`、`_vibe_bot_tools.py`、`_vibe_bot_session_policy.py`
- 连接器：`connector_catalog.py`、`_connector_observability.py`
- registry skill 存储：`_registry_skill_sync.py`、`_skill_store_jobs.py`、`_skill_store_cleanup.py`
- 其他：`_feedback.py`、`_launch_context.py`、`_legacy_import.py`、`_service_resources.py`、`_continue_target.py`，以及 20 个 `_target_*.py`（目标 runtime 适配；Agere 侧合并为 `_runtime.py` / `_runtime_host.py` / `_runtime_session_port.py` 等 5 个文件）

**只在 Agere 出现的模块**（4 个，纯改名与小幅重构）：

- `_agere_annotations.py`（对应 `_vibe_annotations.py`）
- `_agere_home_access.py`（对应 `_vibe_home_access.py`）
- `_agere_projects.py`（对应 `_vibe_projects.py`）
- `_credentials_manifest.py`（新增）

结论：Agere 的协议面**形状不变但收敛**——删掉的是产品化 RPC 家族（账号、计费、组织、实验、模型目录、连接器、语音控制器、机器人），保留的是会话、轮次、配置、审批、技能、hooks、MCP、存储、目标（`goal/*`）、定时循环（`loops/*`）、项目（`projects/*`）。

---

## 6. 供应商与模型层

这是两者最实质的能力差异。

| 项 | Agere | Mistral Vibe |
| --- | --- | --- |
| `mistralai` SDK 依赖 | **无** | `mistralai==3.5.0` |
| 引用 `mistralai` 的 Python 文件 | 0 | 210 |
| 后端枚举 | 无 `Backend`（`MISTRAL`/`GENERIC` 已删） | `vibe/core/types.py:44` `Backend = MISTRAL \| GENERIC` |
| 适配器 | `agere_local_harness/agere/adapters/generic/`：`_anthropic`、`_openai_chat`、`_openai_responses`、`_bedrock`、`_vertex`（+ `_sse`、`_sigv4`、`_retry`、`_image`） | Mistral 走 SDK，通用后端走同一套 generic 适配器 |
| `api_style` 取值 | `openai`（默认）、`reasoning`、`openai-responses`、`anthropic`、`vertex-anthropic`、`bedrock-anthropic` | 同上，外加 `Backend.MISTRAL` 路径 |
| 已知模型表 | `completion_profile/known_models.py`（Claude、GPT‑5.x、Gemini、Mistral Large 4 / Medium 3.5 / GLM…） | 同一张表 + 服务端模型目录 |
| 模型目录服务 | 无 `model_catalog` 子包、无 `_model_catalog_service.py`、无 `model_catalog` 配置层 | `vibe/core/model_catalog/` + `enable_model_catalog` |
| 模型可用性探测 | 无 `model_availability_port.py` / `model_probe.py` | 有 |
| 默认活跃模型 | 仍是 `mistral-medium-3-5`（`core/config/schema.py:196`） | 同 |
| 凭据解析 | `agere/utils/api_keys.py`：会话 → 环境变量 → 进程内 → `$AGERE_HOME/.env` → keyring 五级 | 同结构 + `platform_credentials` 借贷链 |

也就是说：**Agere 不再是 Mistral 专用客户端**，它变成一个只用通用 HTTP 适配器的多供应商 agent；但默认值、模型表、`MISTRAL_API_KEY` 仍然留着。

---

## 7. 配置系统

| 项 | Agere | Vibe |
| --- | --- | --- |
| 有效 schema | `agere/core/config/agere_schema.py`（1,863 行） | `vibe_schema.py` |
| 层级模块 | 8 个：`default`、`discovered`、`fragments`、`environment`、`overrides`、`project`、`user`、`agent_profile` | 11 个：同上 + `admin`、`growthbook`、`model_catalog` |
| 配置来源 | `~/.agere/config.toml`、`~/.agere/config.d/*.toml`、`~/.agere/.env`、项目 `.agere/config.toml`（需信任）、`.agere/agents/*.toml` | `~/.vibe/config.toml`、`~/.vibe/config.d/*.toml`、`~/.vibe/.env`、`.vibe/config.toml`、`.vibe/agents/*.toml` |
| 管理端配置 | 无 | `vibe/core/config/admin_config.py` + 组织配置服务 |
| 合并策略 | `REPLACE` / `UNION` / `CONCAT` / `SHALLOW` / `DEEP` | 同 |

Agere 的 `docs/reference/configuration.md` 把层级写成 9 层栈（含审批策略与 agent profile 覆盖），与代码里 8 个 layer 文件对应；Vibe 侧多出的 `admin` / `growthbook` / `model_catalog` 三层在 Agere 中被整体摘除。

---

## 8. 工具与权限

两边内置工具几乎一一对应（`core/tools/builtins/`）：

| 工具 | Agere | Vibe |
| --- | --- | --- |
| `read_file` / `write_file` / `edit` | 有 | 有 |
| `bash` / `git_bash` / `windows_shell`(PowerShell) / `experimental_bash` | 有 | 有 |
| `managed_shell/`（`bash`+`output`/`stdin`/`sessions`/`log_file` 变体） | 有 | 有 |
| `grep`、`todo`、`skill`、`task`（子代理）、`ask_user_question`、`web_fetch` | 有 | 有 |
| `web_search` | **无** | 有 |
| 连接器工具目录 `core/tools/connectors/` | **无** | 有 |

权限模型完全一致：`ToolPermission = ALWAYS | ASK | NEVER`，每工具的 `allowlist` / `allowlist_extra` / `denylist` / `sensitive_patterns` / `outside_workdir`，类型化授权 `PermissionScope = COMMAND_PATTERN | OUTSIDE_DIRECTORY | FILE_PATTERN | URL_PATTERN` 与 `PathGrantScope`，shell 侧 `_shell_permission_analysis.py`、`_powershell_lexer.py`、`_shell_secret_dumps.py`。

审批策略也一致：`ask`、`accept-edits`、`smart-approve`（LLM 分类器）、`auto-approve`，外加 `AGERE_APPROVAL_TIMEOUT_SECONDS` 与「记住的批准」。

Rust 侧的策略接线同样保留：`agere_local_harness/agere/_tool_policy.py` 的 `classify → decide → settled`。

---

## 9. 会话与存储

一致的 append-only 设计（ADR 0022）：

- `logs/<16 位序号>-<32 位 log id>.jsonl`，64 KiB 读块，64 MiB 单行上限，`.jsonl.gz` 封存后不再恢复。
- 每个会话目录含 `meta.json`、`messages.jsonl`、`.session_index.json`，以及 app server 独占的 `tool-calls.jsonl`、`host-effects.jsonl`。
- 租约：`<store>/active/<id>.lock` + `.registry` 文件锁（`core/session/session_lease.py`、`utils/file_lock.py`，`flock` / `msvcrt`）。
- RPC 面：`session/{start,resume,continue,fork,rewind,rewind/read,rewind/summarize,history/*,log/read,move,relocate}`。
- 唯一可见差别是路径根：`~/.agere/logs/session` vs `~/.vibe/logs/session`（Agere 另有 `worktrees/`、`plugin-data/`、`plugin-staging/`、`scratch/`、`local_projects.toml`）。

---

## 10. 扩展机制

| 机制 | Agere | Vibe |
| --- | --- | --- |
| Skills | `core/skills/`，5 个内置 skill；registry skill 存储（ADR 0021 保留），19 个 `skills/*` RPC | 同 + registry skill 同步/清理服务文件 |
| Agents / 子代理 | `core/agents/`，内置 `default` + `explore`，TOML 定义 | 同 |
| Hooks | 9 种 `HookType`、6 种 `HookSource`，`hooks.toml`，JSON-on-stdin 协议 | 同 |
| MCP | `core/tools/mcp/`、`app_server/_mcp_*`（约 15 个模块）、Rust 侧 `rmcp` | 同 |
| Connectors | 仅保留 `connector_catalog/*`、`connectors/*` RPC 表面 | 完整实现（`core/tools/connectors/`、`connector_catalog.py`、`_connector_observability.py`） |
| 插件格式 | Agent Plugins 1.0（`ai.agere.app`），兼容 Claude / Codex / Kimi / OpenCode 外来格式 | Agent Plugins 1.0（`ai.mistral.vibe`），同样兼容 |
| 内置插件 | 只有 `plugins/builtins/agere`（5 个 skill） | `builtins/vibe`（5 个 skill）+ `cli/vibe-cli`（CLI 技能）+ `cli/herdr`（含 hooks 与上报脚本） |

**CLI 技能文档缺失**：Vibe 的 `vibe/plugins/cli/vibe-cli/skills/cli/SKILL.md` 有约 46 条斜杠命令，且 AGENTS.md 声明「斜杠命令未写入该文档时单测会失败」。Agere 的 `agere/plugins/cli/` **目录不存在**，但本仓库 `AGENTS.md` 仍指向 `agere/plugins/cli/agere-cli/skills/cli/SKILL.md` —— 这是遗留的失效引用（见第 13 节）。

---

## 11. 界面与 CLI 表面

| 项 | Agere | Vibe |
| --- | --- | --- |
| TUI 位置 | 独立仓库 `openagere/agere-tui` | 仓库内 `vibe/cli-rust/` |
| TUI 技术 | Ratatui（外部仓库），`Action → reduce → Vec<Effect>` | Ratatui 0.30，`crossterm` 通过 `[patch.crates-io]` vendored |
| 仓库内 `cli` 目录 | 2 文件 232 行（只有 launcher） | 31 文件 2,654 行（launcher + 语音/音频/TTS/转写/旁白模块） |
| 引导向导 | `agere-acp --setup` 交给 `agere-tui --setup`（`AGERE_SETUP_ENTRYPOINT=acp`），本仓库 `setup/` 仅剩 2 文件 277 行 | `vibe/setup/` 23 文件 7,995 行（OIDC、控制台登录、keyring 等） |
| 斜杠命令 | 42 条（`docs/reference/agere-commands.md`，中文） | 约 46 条（`vibe-cli` 技能文档，英文） |
| 入口脚本 | `agere`、`agere-acp`、`agere-app-server` | `vibe`、`vibe-acp`、`vibe-app-server`，另有 `vibe-rs`、`vibe-replay` |

Agere 的 `docs/reference/agere-commands.md` 是一份中文整理稿，明确记录了口径：命令行为以 `agere-tui` 为准，本项目 `scripts/ci/tui.lock` 锁定 `v0.1.0`（`d311f06`），并注明 2026-12-17 核对过 `--help` 与安装版一致。

---

## 12. 遥测、网络与语音

| 项 | Agere | Vibe |
| --- | --- | --- |
| `enable_telemetry` 默认值 | **`False`**（`agere_schema.py:1189`） | **`True`**（`vibe_schema.py:1566`） |
| Sentry | 无（`sentry-sdk==2.73.0` 已移除，Rust 侧无 sentry） | 有（Python + Rust `sentry 0.49.2`，`inject-sentry-dsn.sh`） |
| OTLP 导出 | 有（`opentelemetry-*`、`core/tracing.py`、`telemetry/record`） | 有，另带 `mistralai-otel-observability==0.5.2` |
| 实验开关 | 无 `core/experiments/`、无 `_experiments_service.py`（配置里仍有 GrowthBook 字段与部分引用，10 个文件） | `vibe/core/experiments/`，41 个文件引用 GrowthBook |
| TLS | 单一出站上下文 `agere_local_harness/agere/_ssl.py`（certifi + `truststore`，mTLS），ADR 0015 | 同 + `webpki-root-certs` |
| 代理 | `core/proxy_setup.py`、`config/proxy/read\|write`、`docs/proxy-setup.md` | 同 |
| 语音/TTS | RPC 名只在 `agere/app_server/protocol.py` 里出现，无任何实现模块；`miniaudio==1.73` 依赖**已移除**；`utils/audio.py` 成了无人 import 的孤立文件；无 `voxtral*` 引用 | 完整实现：`cli/{voice_manager,tts,transcribe,narrator_manager,audio_player,audio_recorder}` + Rust `voice/`，vendored miniaudio，`app_server/_voice_controller.py` |

语音这块是一处**半成品状态**：协议里还留着 `voice/narrate`、`voice/narrateCancel`、`voice/transcribe*`、`narration/summarize` 四个方法名和对应配置字段，实现侧已经随 `cli/audio_*`、`_voice_controller.py` 一起消失。Vibe 侧用 `utils/audio.py` 的地方有 `cli/audio_player`、`cli/audio_recorder`、`cli/lazy_audio_managers.py`、`_voice_controller.py`；这些文件在 Agere 都不存在，所以 `utils/audio.py` 成了孤儿——它内部那句 "miniaudio is a default dependency" 的文案在 Agere 里已经不成立。

---

## 13. 测试与 CI

| 项 | Agere | Vibe |
| --- | --- | --- |
| `tests/` 下 `.py` 文件 | 648 | 876 |
| `test_*.py` | 589 | 799 |
| `def test_` | 9,635 | 15,135 |
| 测试目录 | 46 个，含 `e2e`、`mock`、`playground`、`stubs` | 49 个，另有 `audio_*`、`narrator_manager`、`pyinstaller` |
| 自定义 pytest 插件 | `pytest_agere.py`（cgroup CPU 配额感知的 xdist 调度） | `pytest_vibe.py` |
| 关键测试守护 | `test_check_import_contracts.py`、`test_check_startup_import_cost.py`、`test_maturin_backend.py`、`test_install_script.py` | 同 + `client-e2e/`（`pyte` 终端金标） |
| Rust 测试 | `harness/core/src/tests/`（12 项，`insta` + `rstest`） | 同 + `cargo nextest` + libtest `units` 二进制 |
| 已删除的金标套件 | `client-e2e/` 不在仓库（`.pre-commit-config.yaml` 仍在 exclude 它） | `client-e2e/{goldens,scenarios,store_golden.py,test_golden.py}` |

差异主要来自被移出的 Rust TUI：Vibe 的终端金标与大量 TUI 单测随 `cli-rust` 一起走了。测试函数少了 5,500 个（−36%），但 Python 侧守护性测试（导入契约、启动成本、构建后端）全部保留。

---

## 14. 打包与分发

| 方式 | Agere | Vibe |
| --- | --- | --- |
| npm | **主渠道**：`@openagere/agere` + 6 个平台包（`scripts/npm/`、`bin/agere.js`、`postinstall.js`、`update.test.mjs`），内置 `agere-tui` 与冻结的 `agere-app-server` | 无 |
| PyInstaller | `agere-app-server.spec`（onedir、禁 UPX、暂存 `gh`/`glab`）；无 ACP spec | `vibe-acp.spec` + `vibe-app-server.spec`；`pyinstaller/rust_tui.py` |
| wheel / musl | `build_backend/maturin_backend.py`（合并 wheel + `_native`、`ziglang` musllinux）、`scripts/ci/build-musl-wheel.sh`、`validate-combined-wheel.py` | 同机制，另含 `vibe-rs` 二进制与 sdist 拆分 |
| Nix | `flake.nix` 441 行（nixpkgs + pyproject-nix + uv2nix + crane） | 同 + `flake.lock`，含 rust-toolchain 接线 |
| 安装脚本 | `scripts/install.sh`（uv，固定安装器版本与 SHA-256，Homebrew 升级路径，Linux/macOS） | 同（uv 或 Homebrew） |
| GitHub Action | `action.yml`（composite，跑 `agere -p`） | `action.yml`（跑 `vibe -p`） |
| 编辑器集成 | `docs/acp-setup.md` | `docs/acp-setup.md` + `distribution/zed/extension.toml` |
| 工作流 | `ci.yml`、`release.yml`、`release-npm.yml`、`issue-labeler.yml` | `ci.yml`、`build-and-upload.yml`、`release.yml`、`issue-labeler.yml` |

`Makefile` 目标也镜像：Agere 多出 `npm`、`npm-tui`，Vibe 多出 `test_rust`、profile 目标。

---

## 15. 文档

| 项 | Agere | Vibe |
| --- | --- | --- |
| ADR | 22 份，编号与文件名与 Vibe **完全一致** | 22 份 |
| `docs/reference/` | `agere-commands.md`（中文）、`app-server-protocol.md`（2,717 行）、`configuration.md`（422 行） | `app-server-protocol.md`、`configuration.md` |
| 额外文档 | `docs/harness-guide-plan.md` | `whats_new/` + `SECURITY.md` 对外链接 |
| `AGENTS.md` | 80 行，ADR 路由表与 Vibe 逐行同构（替换品牌名） | 同 |
| 贡献者 skill | `.agents/skills/` 中并存 `agere-*` 与 `vibe-*` | 只有 `vibe-*` |

---

## 16. Agere 里的 Vibe 残留清单

以下不是「差异」，而是派生后未清理干净的痕迹，值得在后续提交里逐条决定保留或清除：

1. `AGENTS.md` 引用 `agere/plugins/cli/agere-cli/skills/cli/SKILL.md`，该路径**不存在**（`agere/plugins/` 下只有 `builtins/`）。
2. `action.yml` 的 `author` 仍是 `Mistral AI`。
3. 依赖与配置里仍出现 `MISTRAL_API_KEY`、默认 `active_model = "mistral-medium-3-5"`、模型表含 `mistral-large-4` / `mistral-medium-3-5`。
4. 语音配置 `AudioClient = Literal["mistral"]` 与 4 个 `voice/*`、`narration/*` RPC 名保留，但实现模块、`miniaudio` 依赖与 `voxtral*` 引用都已删除；`utils/audio.py` 无人 import。
5. 仓库根存在 `.vibe/` 目录与 `.agents/skills/vibe-*` 五个技能（`vibe-async`、`vibe-ci-supply-chain`、`vibe-cross-platform`、`vibe-python-style`、`vibe-rust-tui`）。
6. `.pre-commit-config.yaml` 仍 exclude 不存在的 `client-e2e/` 与 `agere/cli-rust/vendor/`。
7. `docs/adr/0016-rust-cli-delivery-surface.md`、`0017-narration-playback-in-subprocess.md` 描述的对象已不在本仓库（TUI 外置、语音半删）。
8. 工作区里有约 25 个 `.tmp_*.log`、`dist/*.log` 等临时文件（未跟踪或已跟踪视 .gitignore 而定），是本次对比之外的噪声。

---

## 17. 一张表看完差异

| 维度 | 差异性质 | 说明 |
| --- | --- | --- |
| ADR / 架构原则 / 目录布局 | 相同 | ADR 22 份逐字节同名；四层链路一致 |
| agent loop（Rust harness） | 相同（差 135 行） | 226 个 `.rs`，103,233 vs 103,098 行 |
| 协议与 app server 骨架 | 同形收敛 | 173 个方法字面量一致；少 58 个产品化模块 |
| 配置系统 | 瘦身 | 11 层 → 8 层，去 admin / growthbook / model_catalog |
| 模型供应商 | **实质差异** | 无 Mistral SDK、无 `Backend.MISTRAL`、无模型目录服务；只留 5 个通用适配器 |
| 账号与商业化 | **删除** | 登录、OIDC、组织配置、计费、身份、平台凭据、反馈 |
| 终端界面 | **外置** | 251k 行 Rust TUI 移到 `openagere/agere-tui`，由 `tui.lock` 锁版本 |
| 分发 | **改变** | npm 优先（npm 包 + 平台包），用户无需 Python/Rust |
| 内置工具 | 少一个 | 无 `web_search`、无连接器工具目录 |
| 遥测默认值 | 改变 | `enable_telemetry` 默认 `False`，无 Sentry |
| 测试规模 | 缩减 36% | 9,635 vs 15,135 个测试函数，缺口主要来自 Rust TUI |
| 版本与历史 | 全新 | 0.0.1，12 个提交，全新 CHANGELOG |

---

## 18. 判断与建议

**Agere 的定位**：一份「Mistral 去品牌化 + 多供应商 + npm 分发」的 Vibe 分支。它继承了 Vibe 全部工程资产（harness 内核、协议、ADR 体系、启动成本守门、测试双打约定），同时切断了与 Mistral 账号体系和 SDK 的绑定，并把 UI 变成可独立发版的仓库。这让 Agere 可以在没有 Mistral 账号的机器上跑，也允许 UI 与后端各自发版。

**由此带来的两个结构性风险**：

1. **上游不再可合并**：git 历史无共同祖先，而协议、harness、ADR 都在同步演进。后续若要拿 Vibe 的修复，只能人工比对（第 4 节的「差 135 行」说明目前两边还很接近，正是比对的窗口期）。
2. **半删状态**：语音（RPC 在、依赖没了）与 `AGENTS.md` 对 CLI 技能文档的强制要求（文档目录已不在）属于功能或约定层面的空洞，单测不会替你发现。

**如果要继续推进**，优先级建议：

1. 先处理第 16 节的失效引用，尤其是 `AGENTS.md` 中那条会误导后续 agent 的 CLI 技能路径规则。
2. 明确语音的取舍：要么把 `miniaudio` 与语音提供方接回来，要么连 RPC 一起删掉，避免协议面撒谎。
3. 记录一次「与 Vibe 上游的偏离清单」（可作为新的 ADR），把 SDK 移除、连接器移除、TUI 外置、npm 分发四条写清，并固定同步节奏（例如按 `v3.2.x` 打点 diff）。
4. 清理工作区遗留的 `.tmp_*.log` / `dist/*.log`。
