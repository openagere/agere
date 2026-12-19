# 08 源码精读 · 批准了一次编辑，为什么文件还是 2

[返回本章案例](../08-tools-permissions.md) · [全书目录](../README.md)

沿规则找第一条命中的工具，再按参数判断。若需要用户响应，追到回答被交给 Runtime 的位置。最后沿文件工具检查执行环境和路径策略，回到同一环境读文件。不要把宿主目录和沙箱内的同名文件混作一份。

1. [先选规则，再看参数](#node-1)
2. [一次等待怎样得到回答](#node-2)
3. [获准后文件请求还要过哪些关](#node-3)
4. [让替身记录回答和中断](#node-4)

<a id="node-1"></a>

## 1. 先选规则，再看参数

规则求值有三道容易混淆的分叉。先选首条工具规则，再比较参数拒绝与敏感模式，最后才看非空允许列表。未列入允许列表时需要询问，这与明确拒绝产生不同的用户体验。

实现 · [`harness/core/src/core/features/permissions/policy.rs`](../../../harness/core/src/core/features/permissions/policy.rs#L1-L338) · 第 1–338 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize, Serializer};
use serde_json::Value;

use crate::core::features::permissions::public_arguments::{
    FilterTexts, PublicArguments, mixes_separator_spellings,
};
use crate::core::tools::external::ExternalToolCall;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PermissionDecision {
    Allow,
    Deny,
    Ask,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(try_from = "PermissionPolicySource")]
pub(crate) struct PermissionPolicy {
    pub(super) default: PermissionDecision,
    pub(super) rules: Vec<PermissionRule>,
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(super) struct PermissionRule {
    pub(super) tools: Vec<PermissionPattern>,
    pub(super) decision: PermissionDecision,
    pub(super) allowlist: Vec<PermissionPattern>,
    pub(super) denylist: Vec<PermissionPattern>,
    pub(super) sensitive: Vec<PermissionPattern>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct PermissionPattern {
    pattern: glob::Pattern,
}

impl PermissionPattern {
    // 导读 · 看模式从字符串变成匹配器时做了哪些检查。
    // 导读 · 写规则和读旧规则可能走不同入口。
    pub(super) fn new(source: &str) -> Result<Self, glob::PatternError> {
        Ok(Self {
            pattern: glob::Pattern::new(source)?,
        })
    }

    pub(super) fn for_authoring(
        source: &str,
        field: PermissionPatternField,
    ) -> Result<Self, String> {
        let pattern = Self::new(source).map_err(|error| format!("is not a valid glob: {error}"))?;

        if field == PermissionPatternField::Arguments && mixes_separator_spellings(source) {
            return Err(
                "has a space after some JSON ':' or ',' separators but not after others, \
                 so it matches no arguments. Use one spelling for the whole pattern"
                    .to_owned(),
            );
        }

        Ok(pattern)
    }

    pub(super) fn matches(&self, value: &str) -> bool {
        self.pattern.matches(value)
    }

    fn matches_arguments(&self, texts: &FilterTexts) -> bool {
        self.matches(&texts.spaced) || self.matches(&texts.compact)
    }

    /// The namespace a `tools` pattern names: its literal text before the
    /// first `.` separator, which may also be written `[.]`. `None` when a
    /// wildcard or a class of more than one character comes first, or when the
    /// pattern has no separator: then the pattern does not name one namespace.
    fn literal_namespace(&self) -> Option<String> {
        let mut namespace = String::new();
        let mut characters = self.pattern.as_str().chars();
        while let Some(character) = characters.next() {
            let literal = match character {
                '*' | '?' => return None,
                '[' => single_character_class(&mut characters)?,
                other => other,
            };
            if literal == '.' {
                return Some(namespace);
            }
            namespace.push(literal);
        }
        None
    }
}

/// The one character a glob class matches, read after its opening `[`, or
/// `None` for a class that can match more than one character.
fn single_character_class(characters: &mut std::str::Chars<'_>) -> Option<char> {
    let first = characters.next()?;
    if first == '!' || characters.next()? != ']' {
        return None;
    }
    Some(first)
}

/// A `tools` pattern that names a namespace of a tool catalog but matches none
/// of its tools, so its rule never applies to them.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct UnmatchedToolPattern {
    pub(crate) rule_index: usize,
    pub(crate) pattern: String,
    pub(crate) namespace: String,
    pub(crate) namespace_tool_ids: Vec<String>,
}

/// The field of a permission rule that a pattern belongs to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum PermissionPatternField {
    /// `tools`, matched against stable tool IDs.
    Tools,
    /// `allowlist`, `denylist` or `sensitive`, matched against the filter
    /// texts of the call's arguments.
    Arguments,
}

/// Checks one pattern before a Session reads it. An error is the rest of a
/// sentence that starts with the pattern, so the caller can name the rule and
/// field first.
///
/// Policy loading only rejects an invalid glob. This check also rejects an
/// argument pattern that mixes the two separator spellings, which loads but
/// matches no arguments.
// 导读 · 校验通过只能说明模式可用，是否真的命中要用实际工具标识验证。
pub(crate) fn validate_permission_pattern(
    source: &str,
    field: PermissionPatternField,
) -> Result<(), String> {
    PermissionPattern::for_authoring(source, field).map(|_| ())
}

/// The namespace that a `tools` pattern names, read as
/// [`PermissionPolicy::unmatched_tool_patterns`] reads it: the literal text
/// before its first `.` separator. `None` when the pattern does not name one
/// namespace. An invalid glob is an error, worded as for
/// [`validate_permission_pattern`].
pub(crate) fn permission_tool_pattern_namespace(source: &str) -> Result<Option<String>, String> {
    PermissionPattern::for_authoring(source, PermissionPatternField::Tools)
        .map(|pattern| pattern.literal_namespace())
}

impl Serialize for PermissionPattern {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        serializer.serialize_str(self.pattern.as_str())
    }
}

/// Wire form of [`PermissionPolicy`]. Patterns are compiled after decoding so
/// that an invalid pattern error can name its rule and field.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PermissionPolicySource {
    default: PermissionDecision,
    rules: Vec<PermissionRuleSource>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PermissionRuleSource {
    tools: Vec<String>,
    decision: PermissionDecision,
    allowlist: Vec<String>,
    denylist: Vec<String>,
    sensitive: Vec<String>,
}

impl TryFrom<PermissionPolicySource> for PermissionPolicy {
    type Error = String;

    fn try_from(source: PermissionPolicySource) -> Result<Self, Self::Error> {
        let rules = source
            .rules
            .into_iter()
            .enumerate()
            .map(|(index, rule)| PermissionRule::compile(index, rule))
            .collect::<Result<_, _>>()?;
        Ok(Self {
            default: source.default,
            rules,
        })
    }
}

impl PermissionRule {
    fn compile(index: usize, source: PermissionRuleSource) -> Result<Self, String> {
        let compile_field = |field: &str, patterns: &[String]| {
            patterns
                .iter()
                .map(|pattern| {
                    PermissionPattern::new(pattern).map_err(|error| {
                        format!(
                            "permission rule {index} for tools {tools:?}: invalid {field} \
                             pattern {pattern:?}: {error}",
                            tools = source.tools,
                        )
                    })
                })
                .collect::<Result<Vec<_>, _>>()
        };
        Ok(Self {
            tools: compile_field("tools", &source.tools)?,
            decision: source.decision,
            allowlist: compile_field("allowlist", &source.allowlist)?,
            denylist: compile_field("denylist", &source.denylist)?,
            sensitive: compile_field("sensitive", &source.sensitive)?,
        })
    }
}

impl PermissionPolicy {
    /// The `tools` patterns that name a namespace of `tool_ids` but match none
    /// of its tool IDs. A namespace in `open_namespaces` is not checked: its
    /// tools are known only when a Session lists them. Neither is a pattern
    /// that names no namespace of `tool_ids`.
    // 导读 · 找不到对应工具的模式值得单独列出。
    // 导读 · 升级后权限表现变化时先比对工具目录。
    pub(crate) fn unmatched_tool_patterns(
        &self,
        tool_ids: &[String],
        open_namespaces: &[String],
    ) -> Vec<UnmatchedToolPattern> {
        let open_namespaces: BTreeSet<&str> = open_namespaces.iter().map(String::as_str).collect();
        let mut ids_by_namespace: BTreeMap<&str, BTreeSet<&str>> = BTreeMap::new();
        for tool_id in tool_ids {
            let Some((namespace, _)) = tool_id.split_once('.') else {
                continue;
            };
            if !open_namespaces.contains(namespace) {
                ids_by_namespace
                    .entry(namespace)
                    .or_default()
                    .insert(tool_id);
            }
        }
        let mut unmatched = Vec::new();
        for (rule_index, rule) in self.rules.iter().enumerate() {
            for pattern in &rule.tools {
                let Some(namespace) = pattern.literal_namespace() else {
                    continue;
                };
                let Some(namespace_ids) = ids_by_namespace.get(namespace.as_str()) else {
                    continue;
                };
                if namespace_ids.iter().any(|tool_id| pattern.matches(tool_id)) {
                    continue;
                }
                unmatched.push(UnmatchedToolPattern {
                    rule_index,
                    pattern: pattern.pattern.as_str().to_owned(),
                    namespace,
                    namespace_tool_ids: namespace_ids.iter().map(|id| (*id).to_owned()).collect(),
                });
            }
        }
        unmatched
    }

    // 导读 · 把外部工具与应用提供的工具分开追踪，确认各自交给判定函数的标识。
    pub(crate) fn evaluate(&self, call: &ExternalToolCall) -> PermissionDecision {
        let stable_tool_id = call.hook_tool_key().qualified_name;
        self.decide(&stable_tool_id, || {
            PublicArguments::from_call(call).to_filter_texts()
        })
    }

    /// The decision for a call of a provided tool, by its stable ID and its
    /// arguments, as `evaluate` reaches it for the same call in a Turn. A
    /// Runtime asks it for a call it runs outside the Turns, such as an MCP
    /// App's.
    pub(crate) fn evaluate_provided_tool(
        &self,
        stable_tool_id: &str,
        arguments: &Value,
    ) -> PermissionDecision {
        self.decide(stable_tool_id, || {
            PublicArguments::from_arguments(arguments).to_filter_texts()
        })
    }

    // 导读 · find 取第一条匹配工具的规则。
    // 导读 · 若没有才用默认决定，后面更具体的规则未必有机会参与。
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

        // 导读 · 参数拒绝列表先检查。
        // 导读 · 用同时命中两张表的样本验证优先级，比只试一个允许样本更可靠。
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
}

#[cfg(test)]
mod tests;
````

</details>

<a id="node-2"></a>

## 2. 一次等待怎样得到回答

先把审批看成一个还未完成的问题。规则、用户回答和回合结束都可能改变它。跟踪同一个问题何时被移除，能解释为什么用户稍后点击时可能已经无法答复。

实现 · [`agere/app_server/approvals/gate.py`](../../../agere/app_server/approvals/gate.py#L316-L750) · 第 316–750 行

<details>
<summary>展开带中文注释的源码</summary>

````python
@dataclass(slots=True)
class ApprovalGate:
    """Decides the approvals of one root Session on the target runtime."""

    root_session_id: str
    transport: ApprovalTransport
    rules: ApprovalRules
    prompts: ApprovalPrompts
    mode: SessionMode
    record: ApprovalRecorder
    facts: FactsReader
    policy: ToolCallPolicy | None = None
    timeouts: ApprovalTimeoutState | None = None
    on_timeout: Callable[[OpenApproval, bool], None] | None = None
    on_headless_deny: Callable[[OpenApproval, bool], None] | None = None
    """Told of a prompt denied because nobody can answer it, once the runtime
    took the denial, with whether it would have offered an answer that
    outlives the call: the local runtime reports it as the user's denial."""
    opened_at_lookup: Callable[[str, str], int | None] | None = None
    timeout_retry_delay_s: float = 5.0
    _prompt_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _profiles: dict[str, ListedSubagent] = field(default_factory=dict)
    _tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    _answering: set[str] = field(default_factory=set)
    """Approvals whose answer or interrupt is on its way: the runtime closes
    them as a result, and their record and settlement must still follow."""
    _sessions: set[str] = field(default_factory=set)
    _closed: bool = False

    # 导读 · 打开审批时记录它归属哪个会话和调用。
    # 导读 · 并发弹窗不能靠出现顺序配对。
    def opened(self, approval: OpenApproval) -> None:
        """Take one approval the runtime opened; decide it in the background."""
        if self._closed or approval.callback_id in self._tasks:
            return
        self._sessions.add(approval.session_id)
        task = asyncio.create_task(self._settle(approval))
        self._tasks[approval.callback_id] = task
        task.add_done_callback(lambda _: self._forget(approval.callback_id))

    def _forget(self, callback_id: str) -> None:
        self._tasks.pop(callback_id, None)
        self._answering.discard(callback_id)

    def resolved(self, callback_id: str) -> None:
        """The runtime closed an approval: stop deciding it (a Turn interrupt, a timeout).

        An approval the gate is answering is left alone: the runtime closes it
        because of that answer.
        """
        if callback_id in self._answering:
            return
        task = self._tasks.pop(callback_id, None)
        if task is not None:
            task.cancel()

    # 导读 · 客户端连接状态会影响等待中的任务。
    # 导读 · 排查断线后没有提示时，先查谁仍然订阅。
    async def attach(self) -> None:
        """Pick up open approvals ready for reconciliation."""
        if self._closed:
            return
        for approval in await self.transport.open_approvals(self.root_session_id):
            if approval.opened_at_ms is None and self.opened_at_lookup is not None:
                opened_at = self.opened_at_lookup(
                    approval.session_id, approval.callback_id
                )
                if opened_at is None:
                    # A retained baseline may predate this tree callback.
                    continue
                approval = replace(approval, opened_at_ms=opened_at)
            self.opened(approval)

    def _cancel_tasks(self) -> list[asyncio.Task[None]]:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        return tasks

    def detach(self) -> None:
        """Cancel the deciding tasks and close the policy sessions, without waiting.

        Safe in a ``finally`` that runs under cancellation, where ``close`` cannot
        be awaited. The gate takes no approval after it.
        """
        self._closed = True
        self._cancel_tasks()
        self._tasks.clear()
        self._close_policy_sessions()

    async def close(self) -> None:
        self._closed = True
        tasks = self._cancel_tasks()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._close_policy_sessions()

    def _close_policy_sessions(self) -> None:
        if self.policy is not None:
            for session_id in {self.root_session_id, *self._sessions}:
                self.policy.close_session(session_id)

    async def wait_idle(self) -> None:
        """Wait until every approval taken so far is settled (for tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)

    # 导读 · 收尾时区分成功交付与等待被取消，特别留心异常后仍会做的清理。
    async def _settle(self, approval: OpenApproval) -> None:
        # An answer or interrupt that fails for another reason is logged and
        # left to the runtime's deadline: the approval stays open, unprompted.
        try:
            decided = await self._decide(approval)
            if decided is None:
                return
            await self._deliver(approval, decided)
        except asyncio.CancelledError:
            raise
        except ApprovalClosedError:
            # The runtime closed it (a Turn interrupt, its deadline): nothing
            # to record or grant.
            logger.info("Approval %s was already closed", approval.callback_id)
            return
        except Exception:
            # The approval stays open: the runtime never runs a call nobody allowed.
            logger.exception("Approval %s could not be settled", approval.callback_id)
            return
        if decided.headless_prompt is not None and self.on_headless_deny is not None:
            try:
                self.on_headless_deny(approval, decided.headless_prompt)
            except Exception:
                logger.warning(
                    "Headless denial of %s not reported",
                    approval.tool_call_id,
                    exc_info=True,
                )
        await self._finish(approval, decided)

    async def _deliver(self, approval: OpenApproval, decided: _Decided) -> None:
        self._answering.add(approval.callback_id)
        try:
            if decided.interrupt_turn:
                await self._cancel_turn(approval)
            elif decided.output is not None:
                await self._answer(approval, decided.output)
        except BaseException:
            self._answering.discard(approval.callback_id)
            raise
        if decided.grant is not None:
            try:
                await self.rules.grant(
                    decided.grant.route,
                    decided.grant.required_permissions,
                    permanent=decided.grant.permanent,
                )
            except Exception:
                # The answer already reached the runtime; keep the record and
                # settlement, and let the next call ask again.
                logger.warning(
                    "Grant for %s not saved", approval.tool_call_id, exc_info=True
                )

    async def _remember_call(
        self, approval: OpenApproval, tool: GatedTool, *, grant_follows: bool
    ) -> None:
        try:
            await self.rules.remember_call(
                approval.session_id,
                tool.route,
                approval.arguments,
                grant_follows=grant_follows,
            )
        except Exception:
            # The answer still reaches the runtime; the next call asks again.
            logger.warning(
                "Approved call %s not remembered", approval.tool_call_id, exc_info=True
            )

    async def _finish(self, approval: OpenApproval, decided: _Decided) -> None:
        if decided.line is not None:
            await self._write(decided.line)
        if self.policy is not None and decided.settlement is not None:
            try:
                await self.policy.settled(
                    self._gated_call(approval), decided.settlement
                )
            except Exception:
                # The answer already reached the runtime; only the policy's
                # bookkeeping is lost.
                logger.warning(
                    "Settlement of %s not delivered to the tool call policy",
                    approval.tool_call_id,
                    exc_info=True,
                )

    # 导读 · 回答审批与请求中断回合有不同入口。
    # 导读 · 选择取消整轮可能没有普通的拒绝答复。
    async def _answer(
        self, approval: OpenApproval, output: Mapping[str, JsonValue]
    ) -> None:
        try:
            await self.transport.answer(
                approval.session_id, approval.callback_id, output
            )
        except AnswerRejectedError:
            if "reason" not in output:
                raise
            # A runtime older than the deny reason refuses the field.
            await self.transport.answer(
                approval.session_id, approval.callback_id, {"decision": "deny"}
            )

    async def _cancel_turn(self, approval: OpenApproval) -> None:
        try:
            await self.transport.interrupt(
                approval.session_id, approval.turn_id, APPROVAL_CANCEL_TURN_REASON
            )
        except TurnEndedError:
            # Deny rather than interrupt a Turn the user did not cancel. Any
            # other failure leaves the approval open, so the call never runs.
            logger.info(
                "The Turn of approval %s is not running; denying the call",
                approval.callback_id,
            )
            await self._answer(approval, _deny(USER_DENIAL_REASON))

    # 导读 · 沿提前返回的分支判断是否需要问用户。
    # 导读 · 规则已给出结论时，没弹窗可以完全正常。
    async def _decide(self, approval: OpenApproval) -> _Decided | None:  # noqa: PLR0911 - one return per outcome
        tool = gated_tool(approval.tool_id, builtin=approval.builtin)
        line = _LineFor(approval)
        if tool.gate is ToolGate.NEVER and not (
            # A process read or stop follows its family's live mode, as on the
            # local runtime: tool flags that leave no shell refuse it.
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
                approval,
                tool,
                RuleAnswer("ask", grantable=False),
                UNLISTED_SUBAGENT_REASON,
            )
        profile = subagent.profile if subagent is not None else None
        if tool.gate is ToolGate.PROVIDED and mode == "allow" and profile is None:
            return _Decided(_ALLOW_ONCE, line.make("execute", "always", "config"))
        # Builtins always consult the per-call rules (denylists, .env, path/command
        # rules), and a subagent's profile may ask about or refuse what the session
        # allows.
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
                # The local runtime asks its rules only in the ``ask`` mode:
                # an ``allow`` mode's call reports no reason there.
                return _Decided(
                    _ALLOW_ONCE,
                    line.make("execute", "always", "config")
                    if mode == "allow"
                    else line.allowed(rules),
                )
            return await self._ask_user(
                approval,
                tool,
                rules,
                rules.reason if tool.gate is ToolGate.PROVIDED else None,
            )
        return await self._decide_with_policy(approval, tool, rules, profile)

    async def _decide_with_policy(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        profile: str | None,
    ) -> _Decided | None:
        assert self.policy is not None
        call = self._gated_call(approval)
        memorable = rules.git_hold is None or rules.git_hold.can_remember
        allowed_by: Literal["rules", "session_grant"] | None = None
        if memorable and approval.session_id in rules.remembered_by:
            allowed_by = "session_grant"
        elif rules.decision == "allow":
            allowed_by = "rules"
        writable, project = self.rules.roots
        outcome = RuleOutcome(
            allowed_by=allowed_by,
            shell_write_paths=rules.shell_write_paths,
            unplaced_shell_writes=rules.unplaced_shell_writes,
            writable_roots=writable,
            project_roots=project,
            shell_read_allowlisted=rules.shell_read_allowlisted,
            secret_dump=rules.secret_dump,
            powershell=rules.powershell,
            git_hold=rules.git_hold,
        )
        try:
            answer = await self.policy.decide(
                call, outcome, self.facts(approval.session_id)
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "The tool call policy failed; asking the user", exc_info=True
            )
            answer = PolicyAnswer(AskUser(POLICY_FAILURE_REASON), None)
        line = _LineFor(approval)
        match answer.decision:
            case Allow(note=note):
                return _Decided(
                    _ALLOW_ONCE,
                    line.make("execute", "always", "smart", note=note),
                    Settlement("allowed", "policy", None),
                )
            case Deny(reason=reason):
                return _Decided(
                    _deny(reason),
                    line.make("skip", "never", "smart"),
                    Settlement("denied", "policy", None),
                )
            case AskUser(reason=reason):
                if not call.can_ask_user:
                    return _Decided(
                        _deny(reason),
                        line.make("skip", "ask", "smart"),
                        Settlement("denied", "headless", None),
                    )
                return await self._ask_user(approval, tool, rules, reason)

    # 导读 · 真正向用户提问时再追踪超时与结果。
    # 导读 · 界面点击的时间和服务器收到回答的时间可能不同。
    async def _ask_user(
        self,
        approval: OpenApproval,
        tool: GatedTool,
        rules: RuleAnswer,
        reason: str | None,
    ) -> _Decided | None:
        # A tool call policy's prompt has reasons of its own (a classifier's,
        # a guard's), which the gate does not report yet.
        policy_asks = self._uses_policy_for(tool)
        line = _LineFor(approval, None if policy_asks else "plain_ask")
        if not self.mode.can_ask_user():
            # Nobody can answer a headless prompt; deny as the headless CLI does.
            # The local runtime asks the headless client, which denies, so its
            # line keeps the prompt's reason.
            return _Decided(
                _deny(USER_DENIAL_REASON),
                line.make("skip", "ask", "user"),
                Settlement("denied", "headless", None),
                # The prompt's answers, as ``ApprovalPrompts.ask`` would offer
                # them: a git hold limits them only when a policy asks, as the
                # gate drops it before any other prompt.
                headless_prompt=(
                    not policy_asks
                    or rules.git_hold is None
                    or rules.git_hold.can_remember
                ),
            )
        # Rules an earlier answer turned to "allow" while this call waited.
        allowed: tuple[RuleAnswer, str | None] | None = None
        decided: _Decided | None = None
        pending_timeout: tuple[int | None, tuple[str, bool] | None, int] | None = None
        wait_started_ms = self.timeouts.now_ms() if self.timeouts is not None else None
        async with self._prompt_lock:
            waited_ms = (
                max(0, self.timeouts.now_ms() - wait_started_ms)
                if self.timeouts is not None and wait_started_ms is not None
                else 0
            )
            uses_policy = self._uses_policy_for(tool)
            early, allowed, rules = await self._recheck_rules(
                approval, tool, rules, line, uses_policy=uses_policy
            )
            if early is not None:
                return early
            if allowed is None:
                if not uses_policy and rules.git_hold is not None:
                    rules = replace(rules, git_hold=None)
                effective_opened_at_ms = (
                    approval.opened_at_ms + waited_ms
                    if approval.opened_at_ms is not None
                    else None
                )
                plan = (
                    self.timeouts.remaining_for(effective_opened_at_ms)
                    if self.timeouts is not None
                    else None
                )
                if plan is not None and plan[0] <= 0.0:
                    assert self.timeouts is not None
                    generation = self.timeouts.activity_generation
                    self.timeouts.record_timeout()
                    pending_timeout = (effective_opened_at_ms, None, generation)
                else:
                    prompt_reason = (
                        rules.reason
                        if not uses_policy and tool.gate is ToolGate.PROVIDED
                        else reason
                    )
                    decided, expired = await self._prompt_for_answer(
                        approval,
                        tool,
                        rules,
                        prompt_reason,
                        line,
                        effective_opened_at_ms=effective_opened_at_ms,
                    )
                    if expired is not None:
                        assert self.timeouts is not None
                        self._mark_expired(approval.callback_id, expired[0])
                        generation = self.timeouts.activity_generation
                        self.timeouts.record_timeout()
                        pending_timeout = (effective_opened_at_ms, expired, generation)
                    elif self.timeouts is not None:
                        self.timeouts.record_user_activity()
        if pending_timeout is not None:
            return await self._deliver_timeout(
                approval, tool, rules, reason, line, *pending_timeout
            )
        if allowed is not None:
            # The rules allow it now, which the policy still guards (a
            # protected write, a secret print): it decides again, outside the
            # lock, as for any call the rules allow.
            return await self._decide_with_policy(approval, tool, *allowed)
        if decided is not None:
            await self._finish(approval, decided)
        return None
````

</details>

<a id="node-3"></a>

## 3. 获准后文件请求还要过哪些关

同一串路径在两个文件系统中可能指向不同对象。尤其是额外可读目录，读取可以走宿主机，而写入仍走沙箱。先确认执行地点，再讨论为什么回读结果不同。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_file_tools.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_file_tools.py#L47-L413) · 第 47–413 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class ReadFileArgs(BaseModel):
    path: str
    offset: int = 0
    limit: int | None = Field(default=DEFAULT_LINE_LIMIT, ge=1)


class ReadFileResult(BaseModel):
    path: str
    content: str
    file_size_bytes: int
    returned_bytes: int
    offset: int = 0
    lines_read: int
    total_lines: int | None = None
    next_offset: int | None = None
    was_truncated: bool = False


# 导读 · 对照写入与编辑的参数。
# 导读 · 整份替换必须保留未改字段，局部编辑要验证目标片段。
class WriteFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    content: str


class WriteFileResult(BaseModel):
    path: str
    bytes_written: int
    file_existed: bool


class WriteFileAnnotations(BaseModel):
    """What the write replaced.

    An annotation rather than a result: the model wrote the new content, it does
    not need the old one read back to it.
    """

    previous_content: str


class EditArgs(BaseModel):
    file_path: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    old_string: str = Field(min_length=1)
    new_string: str
    replace_all: bool = False


class EditResult(BaseModel):
    file: str
    lines_changed: int
    warnings: list[str] = Field(default_factory=list)


class EditPreviewBlock(BaseModel):
    old_start_line: int
    new_start_line: int
    old_lines: list[str]
    new_lines: list[str]


class EditAnnotations(BaseModel):
    """Applied replacement previews and the text the edit replaced.

    ``previous_content`` is the file's whole pre-edit text, carried so readers
    that need the before-state (diffing, restore) can take it exactly instead
    of reversing the previews. It is None when the file did not decode as
    UTF-8 or was larger than the write annotation cap.
    """

    blocks: list[EditPreviewBlock]
    previous_content: str | None = None


class ReadFileImage(BaseModel):
    data: str
    mime_type: str


class ReadFileResponse(BaseModel):
    result: ReadFileResult
    annotations: None = None
    image: ReadFileImage | None = None

    def meta(self) -> dict[str, JsonValue] | None:
        return None

    def content(self) -> list[RustContentBlock]:
        """What the model reads: the image a read returned, after the result."""
        if self.image is None:
            return []
        return [
            RustTextContentBlock(text=self.result.model_dump_json()),
            RustImageContentBlock(data=self.image.data, mime_type=self.image.mime_type),
        ]


class WriteFileResponse(BaseModel):
    result: WriteFileResult
    annotations: str | None = None

    def meta(self) -> dict[str, JsonValue] | None:
        if self.annotations is None:
            return None
        previous = WriteFileAnnotations(previous_content=self.annotations)
        return {WRITE_FILE_ANNOTATION_KEY: previous.model_dump(mode="json")}

    def content(self) -> list[RustContentBlock]:
        return []


class EditResponse(BaseModel):
    result: EditResult
    annotations: list[EditPreviewBlock]
    previous_content: str | None = None

    def meta(self) -> dict[str, JsonValue] | None:
        previews = EditAnnotations(
            blocks=self.annotations, previous_content=self.previous_content
        )
        return {SEARCH_REPLACE_ANNOTATION_KEY: previews.model_dump(mode="json")}

    def content(self) -> list[RustContentBlock]:
        return []


@dataclass(frozen=True, slots=True)
class FileTool:
    """How one file tool's arguments and helper response are read."""

    name: FileToolName
    arguments: type[ReadFileArgs] | type[WriteFileArgs] | type[EditArgs]
    response: type[ReadFileResponse] | type[WriteFileResponse] | type[EditResponse]


FILE_TOOLS: Mapping[str, FileTool] = {
    "file_system.read_file": FileTool("read_file", ReadFileArgs, ReadFileResponse),
    "file_system.write_file": FileTool("write_file", WriteFileArgs, WriteFileResponse),
    "file_system.edit": FileTool("edit", EditArgs, EditResponse),
}


# 导读 · 查执行入口接收了哪些上下文。
# 导读 · 只复制模型给出的参数无法复现授权路径与工作目录。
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
            tool,
            arguments,
            config,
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


def _file_tool(action: RustRuntimeBuiltinToolCallAction) -> FileTool:
    tool = FILE_TOOLS.get(action.call.name)
    if tool is None:
        raise ValueError(f"Unsupported file tool: {action.call.name}")
    return tool


# 导读 · 开启沙箱后留意额外读取根的特例。
# 导读 · 读的例外不能直接推到写。
async def _run_file_tool(
    tool: FileTool,
    arguments: dict[str, JsonValue],
    config: LocalRuntimeAdapterConfig,
    *,
    additional_read_roots: tuple[Path, ...],
    workspace_read_roots: tuple[Path, ...],
    authorized_path: Path | None,
) -> JsonValue:
    sandbox = config.sandbox
    raw_path = arguments[_sandbox_helper.FILE_TOOL_PATH_KEYS[tool.name]]
    on_host = sandbox is None or (
        tool.name == "read_file"
        and _is_within(
            authorized_path or sandbox_path(str(raw_path), cwd=config.workspace.cwd),
            additional_read_roots,
        )
    )
    request = {
        "tool": tool.name,
        "arguments": arguments,
        # A new file's default line ending comes from the platform on the
        # user's machine, and from nearby files in a sandbox.
        "sandbox": not on_host,
        "policy": _path_policy(
            config,
            authorized_path,
            # The Host's resolver approves a sandbox path as written, unable to
            # see the sandbox's links, so the helper follows them itself.
            authorized_as_written=sandbox is not None and not on_host,
            additional_roots=_read_roots(
                tool,
                sandbox=sandbox,
                on_host=on_host,
                host=additional_read_roots,
                workspace=workspace_read_roots,
            ),
        ),
    }
    # The provider is asked for parallel tool calls, so two calls can target
    # one file in the same turn. Both read the pre-edit text before either
    # writes, and the atomic rename makes the loser's edit vanish without an
    # error, so writes to one path are serialised. Reads share the lock too:
    # one that interleaves a write returns either the whole before-state or
    # the whole after-state, never a torn one.
    async with _file_tool_lock(raw_path, config, authorized_path):
        if on_host or sandbox is None:
            return await asyncio.to_thread(_sandbox_helper.run_file_tool, request)
        return await run_helper(
            sandbox,
            "file",
            request,
            timeout=SANDBOX_FILE_TOOL_TIMEOUT_SECONDS,
            crashes=config.helper_crashes,
        )


_FILE_TOOL_LOCKS: dict[str, asyncio.Lock] = {}
_FILE_TOOL_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


# 导读 · 找到锁覆盖的范围，判断同一路径的两个操作会在哪里等待。
def _file_tool_lock(
    raw_path: JsonValue, config: LocalRuntimeAdapterConfig, authorized: Path | None
) -> asyncio.Lock:
    # Locks belong to one event loop; a stale lock from another loop is never
    # taken, so the table is rebuilt when the loop changes.
    global _FILE_TOOL_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _FILE_TOOL_LOCK_LOOP is not loop:
        _FILE_TOOL_LOCKS.clear()
        _FILE_TOOL_LOCK_LOOP = loop
    if authorized is not None:
        key = str(authorized)
    elif config.sandbox is None:
        raw = str(raw_path)
        if os.name == "nt":
            raw = _sandbox_helper.normalize_windows_drive_path(raw)
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = Path(config.workspace.cwd) / target
        key = str(target.resolve())
    else:
        # This host's file system may not hold the path, or may link it
        # elsewhere, so the key is the sandbox-normalized path as written,
        # the same normalization the sandbox applies. A ``~`` path stays
        # unexpanded because the sandbox's home is unknown here, so ``~/a``
        # and its expanded spelling still take different locks.
        key = str(sandbox_path(str(raw_path), cwd=config.workspace.cwd))
    lock = _FILE_TOOL_LOCKS.get(key)
    if lock is None:
        lock = _FILE_TOOL_LOCKS[key] = asyncio.Lock()
    return lock


def _read_roots(
    tool: FileTool,
    *,
    sandbox: SandboxAdapter | None,
    on_host: bool,
    host: tuple[Path, ...],
    workspace: tuple[Path, ...],
) -> tuple[Path, ...]:
    if tool.name != "read_file":
        return ()
    if sandbox is None:
        return (*workspace, *host)
    # Host and sandbox roots are paths in different file systems.
    return host if on_host else workspace


# 导读 · 将授权路径与根目录约束分开标注。
# 导读 · 即使用户同意，仍要核对最终访问的对象。
def _path_policy(
    config: LocalRuntimeAdapterConfig,
    authorized: Path | None,
    *,
    authorized_as_written: bool,
    additional_roots: tuple[Path, ...],
) -> dict[str, JsonValue]:
    return {
        "cwd": str(config.workspace.cwd),
        "roots": [str(root) for root in (*config.workspace.roots, *additional_roots)],
        "roots_are_a_boundary": _roots_are_a_boundary(config),
        "authorized": None if authorized is None else str(authorized),
        "authorized_as_written": authorized_as_written,
    }


def _roots_are_a_boundary(config: LocalRuntimeAdapterConfig) -> bool:
    """False when a command reads the path anyway and no one is left to ask.

    Host-shell commands carry the Host process's permissions (harness ADR 0009),
    sandboxed commands reach the whole sandbox, and bypassed approvals retire
    the resolver, so the refusal would only pick which tool the model uses.
    """
    commands_read_anyway = (
        config.process_authority == "host_shell" or config.sandbox is not None
    )
    return not (commands_read_anyway and config.bypass_approval)


def _is_within(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _succeeded(
    action: RustRuntimeBuiltinToolCallAction,
    structured_content: dict[str, JsonValue],
    *,
    content: list[RustContentBlock],
    meta: dict[str, JsonValue] | None = None,
) -> RustToolSucceededEvent:
    result: dict[str, JsonValue] = {
        "content": [block.model_dump(mode="json") for block in content],
        "structured_content": cast(JsonValue, structured_content),
    }
    if meta is not None:
        result["_meta"] = cast(JsonValue, meta)
    return RustToolSucceededEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolSuccessResult.model_validate(result),
    )


# 导读 · 对照成功分支看错误怎样返回。
# 导读 · 失败文字可以进入下一轮模型输入。
def _failed(
    action: RustRuntimeBuiltinToolCallAction, message: str
) -> RustToolFailedEvent:
    return RustToolFailedEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolFailureResult(
            error=RustProtocolError(
                code="tool_failed", message=message, retryable=False, details=None
            )
        ),
    )


__all__ = ["FILE_SYSTEM", "execute_file_tool"]
````

</details>

<a id="node-4"></a>

## 4. 让替身记录回答和中断

把审批替身当作记录员。它可以告诉你收到了哪个答案、有没有发出中断，却不会真的替你编辑文件。验证审批逻辑后，还需要单独验证文件工具的结果。

测试 · [`tests/app_server/approvals/test_gate.py`](../../../tests/app_server/approvals/test_gate.py#L226-L488) · 第 226–488 行

<details>
<summary>展开带中文注释的源码</summary>

````python
@dataclass
class Harness:
    transport: FakeTransport = field(default_factory=FakeTransport)
    rules: FakeRules = field(default_factory=FakeRules)
    prompts: FakePrompts = field(default_factory=FakePrompts)
    lines: list[ApprovalLine] = field(default_factory=list)
    bypass: bool = False
    smart: bool = False
    headless: bool = False
    policy: FakePolicy | None = None
    timeouts: Any = None
    on_timeout: Any = None
    headless_denials: list[tuple[str, bool]] = field(default_factory=list)

    # 导读 · 区分真实审批逻辑与替代的传输、规则和提问界面。
    # 导读 · 断言能覆盖到哪里由这条边界决定。
    def gate(self) -> ApprovalGate:
        async def record(line: ApprovalLine) -> None:
            self.lines.append(line)

        return ApprovalGate(
            root_session_id=ROOT,
            transport=self.transport,
            rules=self.rules,
            prompts=self.prompts,
            mode=SessionMode(
                bypass=lambda: self.bypass,
                smart_approve=lambda: self.smart,
                can_ask_user=lambda: not self.headless,
            ),
            record=record,
            facts=lambda _: ConversationFacts("do it", ()),
            policy=self.policy,
            timeouts=self.timeouts,
            on_timeout=self.on_timeout,
            on_headless_deny=lambda approval, remembers: self.headless_denials.append((
                approval.callback_id,
                remembers,
            )),
        )


def approval(
    tool_id: str = "file_system.bash",
    *,
    number: int = 1,
    session_id: str = ROOT,
    arguments: Mapping[str, JsonValue] | None = None,
    builtin: bool | None = None,
    opened_at_ms: int | None = None,
) -> OpenApproval:
    """``builtin`` defaults to whether ``tool_id`` is in a runtime namespace."""
    namespace = tool_id.partition(".")[0]
    return OpenApproval(
        callback_id=f"callback-{number}",
        session_id=session_id,
        turn_id="turn-1",
        tool_call_id=f"call-{number}",
        tool_id=tool_id,
        arguments=arguments if arguments is not None else {"command": "npm test"},
        builtin=(
            builtin
            if builtin is not None
            else namespace in {"file_system", "process", "skill", "agents", "self"}
        ),
        opened_at_ms=opened_at_ms,
    )


async def settle(gate: ApprovalGate, *approvals: OpenApproval) -> None:
    for item in approvals:
        gate.opened(item)
    await gate.wait_idle()


ALLOW_ONCE = {"decision": "allow", "scope": "once"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "granted", "line_grant"),
    [
        ("approve", [], "once"),
        (
            "approve_for_session",
            [("file_system.bash", (COMMAND_PERMISSION,), False)],
            "session",
        ),
        (
            "approve_permanently",
            [("file_system.bash", (COMMAND_PERMISSION,), True)],
            "always",
        ),
    ],
)
# 导读 · 分别检查本次发出的答案和以后保留的授权。
# 导读 · 两者的作用时间不同。
async def test_an_approval_answers_the_runtime_allow_once_and_keeps_the_grant(
    choice: Any, granted: list[Any], line_grant: Any
) -> None:
    """*Prepare*: The rules ask about a shell command.
    *Do*: The user answers once, for this Session or always.
    *Assert*: The runtime only ever gets "allow once"; the gate keeps the grant,
      scoped to the call, and records the user's answer.
    """
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer(choice)]))

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [(ROOT, "callback-1", ALLOW_ONCE)]
    assert harness.rules.granted == granted
    assert harness.lines == [
        ApprovalLine(
            ROOT,
            "call-1",
            "execute",
            "ask",
            "user",
            grant=line_grant,
            reason="plain_ask",
        )
    ]


@pytest.mark.asyncio
# 导读 · 拒绝理由会影响模型和用户读到的解释。
# 导读 · 只断言拒绝标志会漏掉文字丢失。
async def test_a_deny_reaches_the_model_with_the_text_the_headless_cli_reads() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("deny")]))

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [
        (
            ROOT,
            "callback-1",
            {
                "decision": "deny",
                "reason": "Tool execution denied by approval callback",
            },
        )
    ]
    assert harness.lines == [
        ApprovalLine(ROOT, "call-1", "skip", "ask", "user", reason="plain_ask")
    ]


@pytest.mark.asyncio
async def test_a_deny_reason_an_older_runtime_refuses_is_sent_again_without_it() -> (
    None
):
    harness = Harness(
        transport=FakeTransport(refuse_reason=True),
        prompts=FakePrompts(replies=[UserAnswer("deny")]),
    )

    await settle(harness.gate(), approval())

    assert harness.transport.answers == [(ROOT, "callback-1", {"decision": "deny"})]


@pytest.mark.asyncio
# 导读 · 对照回合仍在运行、已经结束和中断失败三种时序。
async def test_cancel_the_turn_interrupts_without_answering() -> None:
    harness = Harness(prompts=FakePrompts(replies=[UserAnswer("cancel_turn")]))

    await settle(harness.gate(), approval())

    assert harness.transport.answers == []
    assert harness.transport.interrupts == [(ROOT, "turn-1", "approval cancel_turn")]
    assert harness.lines == [
        ApprovalLine(
            ROOT,
            "call-1",
            "skip",
            "ask",
            "user",
            grant="cancel_turn",
            reason="plain_ask",
        )
    ]


@pytest.mark.asyncio
async def test_cancel_the_turn_denies_the_call_when_its_turn_has_ended() -> None:
    harness = Harness(
        transport=FakeTransport(interrupt_error=TurnEndedError("no active Turn")),
        prompts=FakePrompts(replies=[UserAnswer("cancel_turn")]),
    )

    await settle(harness.gate(), approval())

    assert [output["decision"] for _, _, output in harness.transport.answers] == [
        "deny"
    ]


@pytest.mark.asyncio
async def test_cancel_the_turn_leaves_the_approval_open_when_the_interrupt_fails() -> (
    None
):
    """A deny would let a model call follow; an open approval runs nothing."""
    harness = Harness(
        transport=FakeTransport(interrupt_error=RuntimeError("connection lost")),
        prompts=FakePrompts(replies=[UserAnswer("cancel_turn")]),
    )

    await settle(harness.gate(), approval())

    assert harness.transport.answers == []
    assert harness.lines == []


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["approve", "cancel_turn"])
async def test_the_runtime_closing_an_approval_the_gate_answers_keeps_its_record(
    choice: Any,
) -> None:
    """*Prepare*: The runtime reports the approval closed as soon as it gets the
      gate's answer or interrupt.
    *Do*: The user answers.
    *Assert*: The line and the policy's settlement still follow.
    """
    policy = FakePolicy(decision=AskUser("Risky"))
    harness = Harness(
        policy=policy, smart=True, prompts=FakePrompts(replies=[UserAnswer(choice)])
    )
    gate = harness.gate()
    harness.transport.on_answer = lambda _: gate.resolved("callback-1")

    await settle(gate, approval())

    assert len(harness.lines) == 1
    assert len(policy.settled_calls) == 1


@pytest.mark.asyncio
# 导读 · 规则足够明确时检查提问次数。
# 导读 · 一次多余的弹窗也属于行为回归。
async def test_a_call_the_rules_allow_or_refuse_never_reaches_the_user() -> None:
    harness = Harness()
    harness.rules.answers[("file_system.read_file", None)] = RuleAnswer("allow")
    harness.rules.answers[("file_system.edit", None)] = RuleAnswer(
        "deny", reason="outside the working directory"
    )

    await settle(
        harness.gate(),
        approval("file_system.read_file", number=1, arguments={"path": "a"}),
        approval("file_system.edit", number=2, arguments={"path": "/etc/x"}),
    )

    assert harness.prompts.shown == []
    assert sorted(harness.transport.answers) == [
        (ROOT, "callback-1", ALLOW_ONCE),
        (
            ROOT,
            "callback-2",
            {"decision": "deny", "reason": "outside the working directory"},
        ),
    ]


@pytest.mark.asyncio
async def test_a_disabled_builtin_is_denied_by_its_live_mode() -> None:
    harness = Harness()
    harness.rules.builtin_modes["file_system.bash"] = "deny"

    await settle(harness.gate(), approval())

    assert harness.prompts.shown == []
    assert harness.transport.answers[0][2]["decision"] == "deny"
````

</details>

## 回到案例

把允许换成拒绝，保持参数不变。预期模型能得到拒绝信息，同时不会为了这次被拒绝的调用执行文件操作。第 14 章会检查这种负面证据。

[回到第 08 章](../08-tools-permissions.md)
