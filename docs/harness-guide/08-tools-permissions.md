# 第 08 章 工具与权限：谁决定写、谁真的写

## 跟着案例走 · 批准了一次编辑，为什么文件还是 2

你在审批框里按了允许。下一秒界面出现工具失败。先记下调用的标识、目标相对路径和工作目录。审批回答解决的是能否继续，路径解析、文件锁和写入本身还有各自的失败出口。

**先画出路径**

沿规则找第一条命中的工具，再按参数判断。若需要用户响应，追到回答被交给 Runtime 的位置。最后沿文件工具检查执行环境和路径策略，回到同一环境读文件。不要把宿主目录和沙箱内的同名文件混作一份。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 工具同时命中两条规则 | 先取第一条匹配规则 | 先后顺序影响结果 |
| 参数命中拒绝列表 | Deny | 不会继续用允许列表挽回 |
| 未命中拒绝但命中敏感项 | Ask | 等待审批处理 |
| 非空允许列表未命中 | Ask | 不能把未命中直接写成拒绝 |
| 审批允许后仍失败 | 核对路径、根目录及执行错误 | 从策略排查转到实际操作 |

**只改一个条件**

把允许换成拒绝，保持参数不变。预期模型能得到拒绝信息，同时不会为了这次被拒绝的调用执行文件操作。第 14 章会检查这种负面证据。

**带着这张表读源码**

[先选规则，再看参数](source/08-tools-permissions.md#node-1) → [一次等待怎样得到回答](source/08-tools-permissions.md#node-2) → [获准后文件请求还要过哪些关](source/08-tools-permissions.md#node-3) → [让替身记录回答和中断](source/08-tools-permissions.md#node-4)

---

> **本章只回答一个问题**：用户点了"拒绝"之后，怎么证明写处理器真的一次都没运行？
> **前置知识**：[第 07 章 模型输入](07-model-input.md)。
> **本章在全书的位置**：第 03 章的第 ②③ 个关口，在这里展开成三层代码。这一章也是全书"证据观"的落点：**展示层记录证明不了执行层**。

---

## 1. 先猜

分支 C：模型提出 `write_file(settings.toml, retries=3)`，你在弹窗点了**拒绝**。

**预测**：下面哪些证据能证明"文件没被改过"？

- (a) 对话里最后一句是"已取消"；
- (b) 审批记录里写着 `rejected`；
- (c) 写处理器的调用计数是 `0`；
- (d) 文件的原始字节和一开始完全一样。

---

## 2. 六种情况，逐个回答

| 情况 | 会问用户吗 | 会到执行器吗 | 会有磁盘证据吗 | 结果事件 |
| :--- | :--- | :--- | :--- | :--- |
| 参数不合法 | 不会 | **不会** | 无 | `ToolFailed`（参数错误） |
| 规则直接 `deny` | 不会 | **不会** | 无 | `ToolFailed`（policy deny） |
| 规则 `ask`，用户拒绝 | 会 | **不会** | 无 | `ToolFailed`（approval rejected） |
| 规则 `ask`，用户允许一次 | 会 | 会 | 有 | `ToolSucceeded` |
| 规则直接 `allow` | 不会 | 会 | 有 | `ToolSucceeded` |
| 执行器自己报错 | 看情况 | 会 | 可能半途 | `ToolFailed`（executor failed） |

**答案**：(c) 和 (d) 才是指向"执行侧"的证据。(a)(b) 是**展示层**的记录，不能单独证明。

---

## 3. 一条工具调用的三层关卡

```text
模型提出 tool_call
      │
      ▼
┌──────────────────────────────────────────────┐
│ 第 1 层：Core 的参数校验                      │
│   文件: tools/execution/batch.rs              │
│   判断: if let Some(error) = &call.argument_error │
│   结果: 短路 → 不派发任何 Action               │
└──────────────────────────────────────────────┘
      │ 通过
      ▼
┌──────────────────────────────────────────────┐
│ 第 2 层：权限策略（Core）                      │
│   文件: features/permissions/policy.rs        │
│   判断: PermissionPolicy::decide → allow/deny/ask │
│   结果: deny → 直接拒；ask → 等审批            │
└──────────────────────────────────────────────┘
      │ allow 或 用户批准
      ▼
┌──────────────────────────────────────────────┐
│ 第 3 层：Runtime 的执行侧硬门禁                │
│   文件: _local_actions.py::_gate_tool_call     │
│   结果: 返回 None 才继续；否则 return 一个失败事件 │
└──────────────────────────────────────────────┘
      │ None
      ▼
┌──────────────────────────────────────────────┐
│ 执行器：_file_tools.py::execute_file_tool      │
│   只有这里会碰磁盘                             │
└──────────────────────────────────────────────┘
```

**读这张图的要点**：三层是**串联**的，任何一层说"不"，后面的都不会执行。而且每层的位置不同——所以"没执行"的原因可能是三处之一。

---

## 4. 第 1 层：参数校验，在 Core 里短路

模型给的参数可能是坏的（比如被截断的半截 JSON）。Core 在**派发之前**就挡住：

```rust
// harness/core/src/core/tools/execution/batch.rs
/// What the model sees for arguments that are not JSON: the parse error, what
/// Core expects instead, and, when the arguments simply stop, the likely cause.
fn invalid_json_arguments_reason(error: &str) -> String {
    let mut reason = format!(
        "tool arguments are not valid JSON ({error}). Send the arguments as one JSON object that matches the tool's input schema."
    );
    if error.starts_with("EOF while parsing") {
        reason.push_str(
            " The arguments end early; if they were cut off, split long content into several smaller tool calls.",
        );
    }
    reason
}

fn start_tool_execution(
    tools: ToolContext<'_>,
    call: ToolCall,
    determinism: DeterminismContext,
    earlier_siblings: &[Option<ProgramCalls>],
    program_calls: &mut Vec<ProgramCalls>,
) -> Result<(ToolExecution, Vec<Action>, Vec<Observation>), CoreError> {
    if let Some(error) = &call.argument_error {
        let result = invalid_tool_call_result(invalid_json_arguments_reason(error));
        return Ok(completed_execution(tools.turn_id, call, result, Vec::new()));
    }
    /* … */
}
```

**看第一行判断**：`if let Some(error) = &call.argument_error` → 直接 `completed_execution`，**没有任何 Action 被派发**。

**所以参数错误 = 到不了执行器**，而且这条错误会作为一条工具结果回到模型（模型能看到 "arguments are not valid JSON" 并重试）。

**那句 `if error.starts_with("EOF while parsing")` 是给模型的提示**：如果参数是"说到一半就没了"，它会额外提示"把长内容拆成几个小调用"。

---

## 5. 第 2 层：权限策略求值

`PermissionPolicy::decide` 决定这条调用是 `allow` / `deny` / `ask`：

```rust
// harness/core/src/core/features/permissions/policy.rs
    fn decide(
        &self,
        stable_tool_id: &str,
        filter_texts: impl FnOnce() -> FilterTexts,
    ) -> PermissionDecision {
        let Some(rule) = self.rules.iter().find(|rule| {
            rule.tools
                .iter()
                .any(|pattern| pattern.matches(stable_tool_id))
        }) else {
            return self.default;
        };

        if rule.denylist.is_empty() && rule.sensitive.is_empty() && rule.allowlist.is_empty() {
            return rule.decision;
        }

        let filter_texts = filter_texts();

        if rule
            .denylist
            .iter()
            .any(|pattern| pattern.matches_arguments(&filter_texts))
        {
            return PermissionDecision::Deny;
        }

        if rule
            .sensitive
            .iter()
            .any(|pattern| pattern.matches_arguments(&filter_texts))
        {
            return PermissionDecision::Ask;
        }

        if !rule.allowlist.is_empty() {
            return if rule
                .allowlist
                .iter()
                .any(|pattern| pattern.matches_arguments(&filter_texts))
            {
                PermissionDecision::Allow
            } else {
                PermissionDecision::Ask
            };
        }

        rule.decision
    }
```

**求值顺序**（很重要）：

1. 找到第一条匹配 `stable_tool_id` 的规则；没有就用 `self.default`；
2. 规则没有参数级过滤 → 直接用 `rule.decision`；
3. **denylist 命中 → `Deny`**（最高优先级）；
4. **sensitive 命中 → `Ask`**；
5. 有 allowlist：命中 → `Allow`，否则 `Ask`；
6. 都不匹配 → `rule.decision`。

**这就是"deny 永远赢"的实现**：参数级判断的顺序是 deny → sensitive → allowlist。

**用一句话记**：**先看规则，再看参数；参数里先 deny，再 sensitive，最后 allowlist。**

---

## 6. 第 3 层：`GrantKey`——授权和调用必须对得上

"用户刚才批准过这个工具"不能变成"以后这个工具都随便跑"。授权按**确定性派生的键**绑定：

```rust
// harness/core/src/core/features/permissions/grant_key.rs
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct GrantKey {
    key: String,
}

const GRANT_KEY_DOMAIN: &[u8] = b"mistral-harness/permission-grant/v1\0";

impl GrantKey {
    pub(crate) fn derive(policy: &PermissionPolicy, call: &ExternalToolCall) -> Self {
        let policy =
            serde_json::to_vec(policy).expect("serializing a permission policy cannot fail");
        let stable_tool_id = call.hook_tool_key().qualified_name;
        let arguments = PublicArguments::from_call(call).to_canonical_json();

        let mut input = GRANT_KEY_DOMAIN.to_vec();
        Self::append_component(&mut input, &policy);
        Self::append_component(&mut input, stable_tool_id.as_bytes());
        Self::append_component(&mut input, &arguments);

        Self {
            key: sha256::digest(input),
        }
    }
}
```

**三个输入一起哈希**：策略 + 工具名 + **规范化后的公开参数**。

**结论**：参数不同，`GrantKey` 就不同。你为"写 `retries=3`"点的允许，不会自动覆盖"写 `retries=9`"。

`PublicArguments::to_canonical_json()` 里还有一层：只取**公开**参数（有敏感字段会被排除），且规范化顺序——避免"同一个调用换了个键序就变成另一个键"。

**`append_component` 为什么要加长度前缀**：

```rust
// 同一文件
    fn append_component(target: &mut Vec<u8>, value: &[u8]) {
        let length = u64::try_from(value.len()).expect("grant key component length fits in u64");
        target.extend_from_slice(&length.to_be_bytes());
        target.extend_from_slice(value);
    }
```

**因为**：不加长度前缀，`("ab", "c")` 和 `("a", "bc")` 会拼成同一个字节串。加了长度前缀就区分得开。

---

## 7. App Server 侧：`ApprovalGate` 怎么决策

App Server 的 `ApprovalGate` 负责把"规则结果"变成"问还是不问"：

```python
# agere/app_server/approvals/gate.py（模块文档字符串）
"""The approval gate: Agere's approval decisions for a Session on the target runtime.

The target runtime serves any product, so it knows none of Agere's approval
rules. The app server starts each target Session with ``permission_policy =
{default: "ask"}``: the runtime then opens an ``ApprovalCallback`` for every
permission-checked call, and waits. The gate decides each one:

- calls Agere never gates, calls its rules or grants allow, and every call in
  auto-approve mode are answered "allow once", without a prompt;
- calls the rules refuse are denied with the rule's reason;
- with Smart Approve on, the Session's ``ToolCallPolicy`` decides what the
  rules leave to the user;
- the rest go to the user, one prompt at a time per root Session.

The runtime only ever receives "allow once" or "deny": the gate keeps the "for
this Session" and "always" grants itself, so the runtime's own Session grants
stay empty and every call reaches the gate. "Cancel the Turn" interrupts the
Turn without answering, which closes the approval.

The gate reaches the runtime only through ``ApprovalTransport`` (Session API
procedures), and the rest of the app server only through the ports below.
"""
```

**这段文档字符串里最重要的一句**：

> `The runtime only ever receives "allow once" or "deny": the gate keeps the "for this Session" and "always" grants itself, so the runtime's own Session grants stay empty and every call reaches the gate.`

**意思是**：Runtime 只会收到"允许一次"或"拒绝"两种答复。**"本会话记住"和"永远记住"这两种授权由 gate 自己保管**。这样 Runtime 自己的会话授权永远是空的，**每一次调用都会回到 gate**。

实际决策在 `_decide`：

```python
# agere/app_server/approvals/gate.py
    async def _decide(self, approval: OpenApproval) -> _Decided | None:
        tool = gated_tool(approval.tool_id, builtin=approval.builtin)
        line = _LineFor(approval)
        if tool.gate is ToolGate.NEVER and not (
            approval.builtin and self.rules.builtin_mode(tool.route) == "deny"
        ):
            return _Decided(_ALLOW_ONCE, None)
        if tool.gate is ToolGate.UNKNOWN:
            return await self._ask_user(
                approval, tool, RuleAnswer("ask", grantable=False), UNKNOWN_TOOL_REASON
            )
        mode = self._mode_of(tool)
        if mode == "deny":
            return _Decided(
                _deny(f"Tool '{tool.route}' is disabled"),
                line.make("skip", "never", "never", reason="policy_deny"),
            )
        subagent = await self._profile(approval.session_id)
        if isinstance(subagent, UnlistedSubagent):
            return await self._ask_user(
                approval, tool, RuleAnswer("ask", grantable=False), UNLISTED_SUBAGENT_REASON
            )
        profile = subagent.profile if subagent is not None else None
        if tool.gate is ToolGate.PROVIDED and mode == "allow" and profile is None:
            return _Decided(_ALLOW_ONCE, line.make("execute", "always", "config"))
        rules = await self._rules(tool, approval, profile)
        if rules.decision == "deny":
            return _Decided(
                _deny(rules.reason or "Tool execution denied by approval policy"),
                line.make("skip", "never", "never", reason="policy_deny"),
            )
        if self.mode.bypass():
            return _Decided(_ALLOW_ONCE, line.make("execute", "always", "bypass"))
        if not self._uses_policy_for(tool):
            if rules.decision == "allow":
                return _Decided(_ALLOW_ONCE, line.make("execute", "always", "config")
                                if mode == "allow" else line.allowed(rules))
            return await self._ask_user(
                approval, tool, rules,
                rules.reason if tool.gate is ToolGate.PROVIDED else None,
            )
        return await self._decide_with_policy(approval, tool, rules, profile)
```

**读这段最该记住三行**：

| 代码 | 含义 |
| :--- | :--- |
| `if tool.gate is ToolGate.NEVER ... return _ALLOW_ONCE` | 有类工具根本不过门控（不打扰用户） |
| `if mode == "deny": return _deny("Tool '...' is disabled")` | 工具被禁用 → 直接拒 |
| `if rules.decision == "deny": return _deny(...)` | 规则拒绝 → 直接拒，**不问用户** |

**`ToolGate.NEVER` 是哪些工具**：不需要门控的（比如只读的、或者本来就不碰外部世界的）。这个分类在 `gated_tool(...)` 里。

---

## 8. Runtime 侧：真正的执行侧硬门禁

**这是本章最重要的一段**。Runtime 在真正调执行器之前有一道闸门：

```python
# harness/runtimes/python/python/agere_local_harness/agere/_local_actions.py
    async def _gate_tool_call(
        self, action: GatedToolAction, mode: str
    ) -> RustEvent | None:
        """Apply an approval mode to a pending builtin or provided call.

        Returns a failed tool event to block the call, or ``None`` to let it run.
        ``deny`` blocks, ``ask`` prompts the human, ``classify`` defers to smart
        approve, and ``allow`` (also ``ask`` under ``bypass_approval``) runs it.

        An ``ask`` call is first refined by the Host's per-call permission
        resolver (the Agere rules: .env prompt, denylists, allowlist grants), which
        can lower it to allow/deny before the human is ever asked.

        The human is asked about one call at a time. Parallel calls reach this
        gate together, before any of them is answered, so a call that waited for
        its turn asks the resolver again: an answer that granted more than the
        call it was given for (for the session, or for good) then clears the
        calls it covers instead of prompting for each of them.
        """
        self._resolved_authorized_paths.pop(action.action_id, None)
        mode = approval_mode(mode, bypass_approval=self._config.bypass_approval)
        if mode != "ask":
            return await self._apply_approval_mode(action, mode, None)
        settled = self._settled_prompts
        outcome, held = await self._held_permission(action)
        if outcome.decision != "ask" or self._request_approval is None:
            return await self._apply_approval_mode(action, outcome.decision, outcome)
        async with self._prompt_lock:
            if self._config.bypass_approval:
                return await self._apply_approval_mode(action, "allow", outcome)
            if self._settled_prompts != settled:
                outcome, held = await self._held_permission(action)
            return await self._apply_approval_mode(
                action, outcome.decision, outcome, reason=held
            )
```

**看它的返回值**：`Returns a failed tool event to block the call, or None to let it run.`

调用点就在执行之前：

```python
# 同一文件
        if isinstance(action, RustRuntimeBuiltinToolCallAction):
            denial = await self._gate_tool_call(
                action, self._config.tool_modes.get(action.call.name, "allow")
            )
            if denial is not None:
                return self._with_approval_note(denial, action.action_id)
            if action.call.name in {
                "file_system.read_file",
                "file_system.write_file",
                "file_system.edit",
            }:
                additional_read_roots = (
                    (self._filesystem_root / "attachments",)
                    if self._filesystem_root is not None
                    else ()
                )
                return self._with_approval_note(
                    await execute_file_tool(
                        action,
                        self._config,
                        additional_read_roots=additional_read_roots,
                        workspace_read_roots=self._saved_outputs.read_roots,
                        authorized_path=self._resolved_authorized_paths.pop(
                            action.action_id, None
                        ),
                    ),
                    action.action_id,
                )
            if action.call.name == "file_system.bash":
                return self._with_approval_note(
                    await execute_shell_tool(action, self._config, session=self._shell_session, ...),
                    action.action_id,
                )
```

**这就是"拒绝后写处理器一次都没跑"的证据**：`if denial is not None: return ...` 在 `execute_file_tool` **之前**返回了。`execute_file_tool` 根本没被调用。

**另外注意那句 `if self._settled_prompts != settled:`**：审批是**串行**的（`async with self._prompt_lock`）。等锁期间如果别的调用已经被批准并落下了授权，这里会**重新问一次 resolver**——因为那次批准可能已经覆盖了本次调用，就不用再弹窗了。

---

## 9. 执行器：真正碰磁盘的那一层

```python
# harness/runtimes/python/python/agere_local_harness/agere/_file_tools.py
async def execute_file_tool(
    action: RustRuntimeBuiltinToolCallAction,
    config: LocalRuntimeAdapterConfig,
    *,
    additional_read_roots: tuple[Path, ...] = (),
    workspace_read_roots: tuple[Path, ...] = (),
    authorized_path: Path | None = None,
) -> RustToolSucceededEvent | RustToolFailedEvent:
    """Run one file tool where the workspace lives.

    With a Sandbox Adapter, the tool runs in the sandbox, except reads of the
    host-owned ``additional_read_roots``, such as attachments.
    ``workspace_read_roots`` are directories where the tools run that
    ``read_file`` may read as well, such as the one saved outputs are read
    back from.
    """
    try:
        tool = _file_tool(action)
        arguments = tool.arguments.model_validate(action.call.arguments).model_dump(
            mode="json"
        )
        raw_response = await _run_file_tool(
            tool, arguments, config,
            additional_read_roots=additional_read_roots,
            workspace_read_roots=workspace_read_roots,
            authorized_path=authorized_path,
        )
        response = tool.response.model_validate(raw_response)
    except (OSError, UnicodeError, ValueError) as exc:
        return _failed(action, str(exc))
    return _succeeded(
        action,
        response.result.model_dump(mode="json"),
        content=response.content(),
        meta=response.meta(),
    )
```

**三个细节**：

1. 参数用 pydantic `model_validate` 再校验一遍——这是**第二道**参数校验（第一道在 Core）；
2. 任何 `OSError / UnicodeError / ValueError` 都被转成 `_failed(...)`——**异常不会冒泡成崩溃**，而是变成一条合法的工具失败结果；
3. `authorized_path` 是"用户已经批准过的路径"——文件工具用它来访问工作区外的文件。

---

## 10. 反例：审批记录证明不了什么

`agere/app_server/_tool_approvals.py` 里的审批记录是**终态投影**——它把"用户当时点了什么"画到界面上。

但它**不拦截执行**。拦截发生在第 8 节的 `_gate_tool_call`。

**所以**：

- 想证明"没执行" → 看执行侧的调用计数 / 执行器是否被调用；
- 想证明"没改文件" → 看磁盘原始字节；
- 只看审批记录，等于只看"我按了按钮"，不看"机器做没做"。

**反例**：一个写处理器先写 `3` 再写回 `2`，审批记录是 `allow`，最终字节和拒绝分支一样。此时只有**调用次数**能区分两者。

---

## 11. 自测

1. 参数不是合法 JSON 时，会问用户吗？会到执行器吗？
2. 为什么 `GrantKey` 要把策略、工具名、参数三个一起哈希？
3. "批准了但没写成"，可能的原因有哪些？怎么区分？
4. `_gate_tool_call` 返回非 None 意味着什么？
5. 为什么 gate 只把"允许一次"和"拒绝"传给 Runtime，自己留着长期授权？
6. `append_component` 为什么要加长度前缀？

### 答案

1. **都不会。** `start_tool_execution` 里 `if let Some(error) = &call.argument_error` 直接 `completed_execution`，不派发 Action，也就不会进审批和执行。
2. 因为授权必须精确到"这一次调用"。只哈希工具名 → 一次允许变成永久放行；只哈希参数 → 换策略也能过。三个一起哈希，任一变化都换键。
3. 至少两个：① 参数校验没过（Core 短路）；② 执行器抛了 `OSError` 被转成 `_failed`。区分办法：看返回的工具结果里有没有 `arguments are not valid JSON` 这类文案（→①），还是 `OSError` 文案（→②）。
4. 意味着**调用被阻断**：调用方会立刻 `return` 一个工具失败事件，执行器不会被调用。
5. 因为这样**每一次调用都必须回到 gate**——否则 Runtime 自己记了授权，gate 就看不到后续调用了。所有审批决策集中在一个地方，才能保证规则一致。
6. 因为不加长度前缀，`("ab","c")` 和 `("a","bc")` 会拼成同一个字节串。

---

## 12. 本章要记住的三句话

1. **参数校验在 Core，审批在 App Server，硬门禁在 Runtime**——三层各管一段。
2. **`_gate_tool_call` 返回非 None 就直接 return**，执行器不会被调用；这是"没执行"的执行侧证据。
3. **审批记录只是终态投影**，它不拦执行；判断有没有写盘要看调用次数与原始字节。

---

**上一章**：[第 07 章 模型输入](07-model-input.md) ｜ **下一章**：[第 09 章 控制：取消、排队与事件顺序](09-control.md)
