# 第 14 章 排障手册：按症状直达

## 跟着案例走 · 值班记录里只有一句“改失败了”

工单里贴了三条信息。模型说未能写入，界面没弹审批，重开后那段历史只能读。把它们当作三个待解释的观察。缺少弹窗既可能来自参数错误，也可能来自明确拒绝。只读历史还可能是另一件事。

**先画出路径**

先找调用参数和对应结果，再看有没有实际派发、待决审批或拒绝原因。另起一列记录会话能否继续写。最后回读目标文件。如果没有足够材料把两个症状连起来，就分别写出尚缺的证据。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 无弹窗，无工具派发 | 查参数校验失败 | 先验证字段名与类型 |
| 参数合法，仍无派发 | 查明确拒绝或待审批 | 结果码和待决状态能区分两者 |
| 历史能读但无法继续 | 查 store_requires_newer_writer | 另列存储兼容问题 |
| 回读文件还是 2 | 保留完整路径和时间 | 只能确认此时未见目标值，不能断言从未被写过 |

**只改一个条件**

把参数换成满足约束的值，其他条件保持不变。若仍然没有派发但出现权限拒绝，说明已经走得更远。继续修参数只会浪费时间。

**带着这张表读源码**

[参数错误能不能直接回到模型](source/14-troubleshooting.md#node-1) → [区分拒绝、待决和中断](source/14-troubleshooting.md#node-2) → [恢复后少一个字段就是损坏吗](source/14-troubleshooting.md#node-3) → [看得到历史，为什么继续不了](source/14-troubleshooting.md#node-4)

---

> **本章只回答一个问题**：出了故障不想从头读，从哪一条开始查？
> **前置知识**：不需要。本章是索引页。
> **用法**：按"现象 → 第一条低成本检查 → 分叉 → 代码入口 → 能排除什么 → 下一步"走。

---

## 症状速查索引

| # | 症状 | 先看 | 多半是 |
| ---: | :--- | :--- | :--- |
| 1 | 启动失败 | [§1](#1-启动失败) | 启动器 / 凭据 |
| 2 | 不读文件 | [§2](#2-不读文件) | 工作目录 |
| 3 | 无审批 | [§3](#3-无审批) | 审批策略 |
| 4 | 批准未写 | [§4](#4-批准未写) | 参数校验 / 执行器 |
| 5 | 重复输出 | [§5](#5-重复输出) | 投递重复 / 渲染重复 |
| 6 | 中断后仍变化 | [§6](#6-中断后仍变化) | 执行器已在跑 |
| 7 | 重开值过期 | [§7](#7-重开值过期) | 磁盘被外部改 |
| 8 | 压缩后遗漏 | [§8](#8-压缩后遗漏) | 摘要丢了约束 |
| 9 | 子代理超时 | [§9](#9-子代理超时) | 子代理还在跑（正常） |

---

## 1. 启动失败

**现象**：敲 `agere` 之后报错退出，或直接没反应。

**第一条低成本检查**：看报错原文属于哪一句。

| 报错 | 含义 | 处置 |
| :--- | :--- | :--- |
| `agere-tui binary not found (checked AGERE_TUI_BIN, ... and PATH)` | 三个检查点都没找到 | 装 `agere-tui`，或设 `AGERE_TUI_BIN` |
| `AGERE_TUI_BIN points to missing binary: <路径>` | 环境变量指错了 | 改对路径 |
| `could not start: Windows could not find a DLL it needs.` | NTSTATUS `0xC0000135` | 装依赖或用 WSL |
| 无有效提供商 / 认证失败 | 凭据问题 | 补凭据 |
| 模型 API 超时 | 网络 / `api_timeout` | 查网络或调大超时 |

**分叉**：

- 报错来自 `launcher.py`（上面几条）→ 是**启动器层**的问题；
- 报错来自 app server / 模型 API → 是**服务端或凭据**的问题；
- 界面渲染异常但能启动 → 属于**外仓 `agere-tui`**，本仓看不到。

**代码入口**：`agere/cli/launcher.py` 的 `_rust_cli_binary`：

```python
# agere/cli/launcher.py
def _rust_cli_binary(env: dict[str, str]) -> Path:
    if override := env.get(_TUI_BIN_ENV):           # 1. 环境变量 AGERE_TUI_BIN
        path = Path(override)
        if not path.exists():
            sys.exit(f"{_TUI_BIN_ENV} points to missing binary: {path}")
        return path
    if _BUNDLED_BIN.exists():                        # 2. wheel 内置的 agere/_bin/agere-tui
        return _BUNDLED_BIN
    if found := shutil.which("agere-tui", path=env.get("PATH")):   # 3. PATH
        return Path(found)
    sys.exit(
        f"agere-tui binary not found (checked {_TUI_BIN_ENV}, {_BUNDLED_BIN}, and PATH). "
        "Install openagere/agere-tui or set AGERE_TUI_BIN."
    )
```

**能排除什么**：能排除"没装 Python 包"这类问题——因为报错原文已经证明启动器跑起来了。

**下一步**：没有 TUI 时用 `uv run agere --prompt "..."` 走程序化模式，或看 [第 02 章](02-usage.md) 的启动形式。

---

## 2. 不读文件

**现象**：你让 Agere 读 `settings.toml`，它说找不到，或者回答的内容不对。

**第一条低成本检查**：确认**工作目录**。

```bash
pwd            # POSIX
Get-Location   # PowerShell
```

Agere 的工具以**启动时的 cwd** 为工作区边界。启动目录不对，就找不到文件。

**分叉**：

| 现象 | 可能 | 检查 |
| :--- | :--- | :--- |
| cwd 对了仍说找不到 | 文件真的不在那儿，或路径写错 | `ls` 一下 |
| cwd 不对 | 用 `--workdir <DIR>` 或先 `cd` | — |
| 权限被拒 | 看 §3 | — |
| 回答的数值不对 | 文件被改过，模型读到的是新值 | `cat settings.toml` |

**代码入口**：工具调用链路见 [第 08 章](08-tools-permissions.md)；参数校验在 `harness/core/src/core/tools/execution/batch.rs`。

**能排除什么**：能排除"模型瞎编"——如果工具结果里写着 `文件不存在`，那是执行器的真实反馈。

**下一步**：确认 cwd 之后重开一个会话（`agere --workdir <路径>`）。

---

## 3. 无审批

**现象**：本来该弹审批的写入，没有弹窗就直接跑了。

**第一条低成本检查**：看当前**审批策略**。

```bash
agere --approval-policy ask        # 或看 config.toml 的 default_approval_policy
```

默认值是 `accept-edits`——**编辑类会自动接受**。

**分叉**：

| 可能 | 判断方法 |
| :--- | :--- |
| 策略是 `auto-approve` / `bypass_tool_permissions` | 看配置与启动参数 |
| 规则直接 `allow` 了 | 查 `[tools.*]` 的 allowlist |
| 工具属于 `ToolGate.NEVER` | 这类工具本来就不打扰用户 |
| 会话被 `--trust` 过 | 信任会影响项目层配置 |
| 子代理 profile 放行了 | 不可能——profile 只能更严 |

**代码入口**：`agere/app_server/approvals/gate.py` 的 `_decide`。

```python
# agere/app_server/approvals/gate.py（摘录）
        tool = gated_tool(approval.tool_id, builtin=approval.builtin)
        line = _LineFor(approval)
        if tool.gate is ToolGate.NEVER and not (
            approval.builtin and self.rules.builtin_mode(tool.route) == "deny"
        ):
            return _Decided(_ALLOW_ONCE, None)
        ...
        mode = self._mode_of(tool)
        if mode == "deny":
            return _Decided(
                _deny(f"Tool '{tool.route}' is disabled"),
                line.make("skip", "never", "never", reason="policy_deny"),
            )
```

**能排除什么**：能排除"审批门控坏了"——如果策略是 `auto-approve`，不弹窗就是正确行为。

**下一步**：不要为了看弹窗而放宽权限；改用 `--approval-policy ask` 起一个新会话验证。

---

## 4. 批准未写

**现象**：你点了"允许一次"，但文件没变。

**第一条低成本检查**：看**工具结果**里写了什么。

| 结果文案 | 说明 | 对应层 |
| :--- | :--- | :--- |
| `tool arguments are not valid JSON` | 参数校验没过（Core 短路，**没到执行器**） | Core |
| `OSError` 之类 | 执行器跑了但失败了 | 执行器 |
| 没有工具结果 | 可能审批没被接受 | App Server |
| `user denied the write` | 被拒了 | 审批 |

**分叉**：

- 参数错误 → 看 [第 07 章](07-model-input.md) 的截断处理；让模型重发一次更小的调用；
- 执行器报错 → 看权限与路径（`authorized_path`）；
- 审批被拒 → 看 §3。

**代码入口**：

- 参数校验：`harness/core/src/core/tools/execution/batch.rs`（`if let Some(error) = &call.argument_error`）
- 执行侧硬门禁：`_local_actions.py` 的 `_gate_tool_call`
- 执行器：`_file_tools.py` 的 `execute_file_tool`

**能排除什么**：如果结果里有 `arguments are not valid JSON`，就能排除"审批没生效"——因为根本还没走到审批。

---

## 5. 重复输出

**现象**：同一段回答出现了两次。

**第一条低成本检查**：看是**重复请求**还是**重复渲染**。

- 日志里同一个 `action_id` 被派发两次 → Core 的问题；
- 只有一个 `action_id`，界面显示两次 → 客户端/投影的问题（外仓或事件流）。

**分叉**：

| 可能 | 检查 |
| :--- | :--- |
| 重复请求 | 是不是把同一条输入投了两次（`input_id` 是否重复） |
| 重复渲染 | 事件去重（`event_id` 是**不透明**标识，只做判等） |
| 重连后重放 | 订阅者重新拉历史时的去重 |

**代码入口**：`harness/core/src/core/session/delivery.rs` 的 `prepare`（重放判定）；`_session_events.py` 的 `SessionEventSubscriptions`。

**能排除什么**：能排除"模型自己重复说"——如果只有一个 `action_id`，那不是模型的问题。

---

## 6. 中断后仍变化

**现象**：点了"停止"，文件还是变了。

**第一条低成本检查**：看中断发生的那一刻，**执行器是不是已经在跑**。

**分叉**：

| 情况 | 结论 |
| :--- | :--- |
| 中断时工具还没被派发 | 不该变——若变了，查是不是别的进程 |
| 中断时执行器已经在跑 | 会变，这是**预期**——取消不回滚副作用 |
| 写盘被护盾保护 | 会变——`finish_despite_cancellation` 会让它跑完 |

**代码入口**：`_session.py` 的 `_interrupt_core_turn`（顺序）、`_cancellation.py` 的 `finish_despite_cancellation`。

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session.py
    async def _interrupt_core_turn(
        self, runtime: DurableSessionRuntime, expected_turn_id: str, *, reason: str
    ) -> None:
        """Interrupt a Core turn, waiting briefly for a start still in flight."""
        await self._wait_for_core_turn(runtime)
        await self._cancel_active_work()
        await runtime.interrupt(expected_turn_id=expected_turn_id, reason=reason)
        await self._settle_recovery()
```

**能排除什么**：能排除"取消没生效"——因为"已停止"只表示**调度停了**，不表示**副作用撤销了**。

---

## 7. 重开值过期

**现象**：重新打开会话后，历史说 `3`，磁盘是 `4`。

**第一条低成本检查**：**重新读一次文件**。

**分叉**：

- 重新读 → 模型拿到 `4` → 正常；
- 重新读还是 `3` → 看是不是读错了文件（cwd 问题，见 §2）。

**代码入口**：`harness/core/src/core/checkpoint.rs`（快照只存状态机，不存磁盘内容）；`_session_log.py`（追加式日志）。

**能排除什么**：能排除"状态没保存"——历史里说 3 就说明保存成功了；问题在**磁盘被外部改了**。

**记住**：历史、检查点、磁盘是三个不同的东西（[第 10 章](10-recovery.md)）。

---

## 8. 压缩后遗漏

**现象**：压缩之后，模型忘了之前说过的约束（比如 `timeout_seconds = 10`）。

**第一条低成本检查**：看**压缩后的投影**里还剩什么。

```text
/context        → 看上下文窗口里现在有什么
```

**分叉**：

- 约束在摘要里 → 没问题；
- 约束只在被压缩掉的旧消息里 → 模型确实不知道了。

**代码入口**：`harness/core/src/core/features/compaction/projection.rs`（`CompactionRequestKind`、`Truncate`）。

**能排除什么**：能排除"模型不听话"——它是**看不见**那条约束了。

**下一步**：压缩后**重新读一次文件**，让新值回到上下文。

---

## 9. 子代理超时

**现象**：`wait` 超时了。

**第一条低成本检查**：看返回里的 `running` 列表。

```python
SessionSubagentsWaitResponse(settled=False, running=[...])
```

**分叉**：

- `running` 非空 → 子代理还在跑，这是**正常**的等待超时；
- 列表失败 → 看是不是 `subagents/list` 出错（会指数退避重试到 deadline）。

**代码入口**：`agere/app_server/_session_api_subagents.py` 的 `wait`。

```python
# agere/app_server/_session_api_subagents.py
        except TimeoutError:
            return SessionSubagentsWaitResponse(
                settled=False, running=[subagent.ref() for subagent in found]
            )
```

**能排除什么**：能排除"子代理挂了"——超时返回 `settled=False` 并**点名**还在跑的，不是假死。

---

## 10. 一张表：症状 → 代码入口

| 症状 | 第一入口 |
| :--- | :--- |
| 启动失败 | `agere/cli/launcher.py` |
| 不读文件 | cwd；`tools/execution/batch.rs` |
| 无审批 | `agere/app_server/approvals/gate.py` |
| 批准未写 | `tools/execution/batch.rs` → `_local_actions.py` → `_file_tools.py` |
| 重复输出 | `session/delivery.rs`（`prepare`） |
| 中断后仍变化 | `_session.py`（`_interrupt_core_turn`）→ `_cancellation.py` |
| 重开值过期 | `checkpoint.rs`、`_session_log.py` |
| 压缩后遗漏 | `features/compaction/projection.rs` |
| 子代理超时 | `agere/app_server/_session_api_subagents.py` |

---

## 11. 一个通用的排查框架

遇到没见过的症状，按这四步走：

| 步骤 | 问什么 | 为什么 |
| ---: | :--- | :--- |
| 1 | 停在**哪一层**？（启动器 / App Server / Runtime / Core） | 每层的证据类型不同 |
| 2 | 是**状态**问题还是**展示**问题？ | 展示层记录不能证明执行层 |
| 3 | **证据**是什么？（日志 / 工具结果 / 磁盘字节 / 调用计数） | 三者能证明的事不同 |
| 4 | 能不能**推翻**我的判断？ | 找一个能证伪的检查 |

**最常犯的错**：只看界面上的字（展示层），不看执行侧证据。

---

## 12. 症状 → 证据类型 对照表

排查时最容易犯的错是**用错证据**。这张表把每个症状的"该看什么"列清楚：

| 症状 | 该看的证据 | **不能**用来证明的 |
| :--- | :--- | :--- |
| 启动失败 | 报错原文 | — |
| 不读文件 | 工具结果里的文案 + `pwd` | 模型说了什么 |
| 无审批 | 审批策略 + 规则配置 | "界面没弹窗" |
| 批准未写 | 工具结果文案（参数错 / OSError） | 审批记录 |
| 重复输出 | `action_id` 出现次数 | 界面看起来重复 |
| 中断后仍变化 | 执行器调用记录 + 时间戳 | "界面显示已停止" |
| 重开值过期 | 重新读文件的结果 | 历史里说的数 |
| 压缩后遗漏 | 压缩后的投影（`/context`） | 压缩前的历史 |
| 子代理超时 | 返回里的 `running` 列表 | "等了好久没反应" |

**三类证据，能证明的事不同**：

| 证据类型 | 能证明 | 不能证明 |
| :--- | :--- | :--- |
| **展示层记录**（对话、审批记录、界面） | 当时给人看了什么 | 机器做了什么 |
| **执行侧记录**（调用计数、执行器日志） | 执行器被调用了没 | 磁盘最终状态 |
| **磁盘事实**（原始字节） | 现在是什么 | 有没有被改过又改回去 |

**所以"没写盘"要两个证据一起看**：调用次数 = 0 **且** 字节未变。

---

## 13. 自测

1. 报 `agere-tui binary not found`，第一步做什么？
2. 点了"允许一次"但文件没变，怎么区分"没到执行器"和"执行器报错"？
3. "停止之后文件还是变了"，该不该当成 bug？
4. 压缩后模型忘了约束，是模型的问题吗？
5. `wait` 超时返回 `settled=False`，说明什么？

### 答案

1. 按报错里的三个检查点走：`AGERE_TUI_BIN` → wheel 内置 `_bin/agere-tui` → `PATH` 上的 `agere-tui`。
2. 看工具结果：`arguments are not valid JSON` 是**没到执行器**；`OSError` 之类是**执行器跑了但失败**。
3. **不一定。** 如果中断时执行器已经在跑（或写盘被护盾保护），文件仍会变——取消不回滚副作用。
4. 不是。摘要本来就丢信息；模型是**看不见**那条约束了。重新读一次文件即可。
5. 说明**还有子代理在跑**——`running` 列表里点名了它们。不是假死。

---

**上一章**：[第 13 章 开发与测试](13-dev-test.md) ｜ **回目录**：[README](README.md)
