# 05 源码精读 · 手推一次读、改、验循环

[返回本章案例](../05-minimal-loop.md) · [全书目录](../README.md)

第一张背面写 2 和 10，第二张写编辑结果，第三张写 3 和 10，第四张留空。每翻一张都问下一次请求依赖哪条新信息。第二张只能证明工具怎样报告，第三张才提供独立观察。

1. [先认清循环交换的几种对象](#node-1)
2. [真正把下一步变成异步任务](#node-2)
3. [如果连续读取失败](#node-3)

<a id="node-1"></a>

## 1. 先认清循环交换的几种对象

同一份返回值里，observations 便于理解发生了什么，next 告诉调度器还要做什么。把两者混用，会把“看见工具启动”误读成“现在再启动一次工具”。

实现 · [`harness/core/src/core/step_protocol/mod.rs`](../../../harness/core/src/core/step_protocol/mod.rs#L45-L399) · 第 45–399 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
/// The largest integer every JSON reader holds exactly (2**53 - 1). Core refuses
/// a client's integer above it rather than let another reader round it.
pub(crate) const MAX_SAFE_JSON_INTEGER: u64 = 9_007_199_254_740_991;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
// 导读 · 输入编号属于这一步。
// 导读 · 把它与命令内部的回合标识分别抄在纸上。
pub(crate) struct HarnessInput {
    pub(super) protocol_version: u8,
    pub(super) input_id: u64,
    pub(super) determinism: DeterminismContext,
    pub(super) command: HarnessCommand,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
// 导读 · 返回值携带本步结果和下一步安排。
// 导读 · 找下一次工作时直接看 next。
pub(crate) struct SessionTransition {
    pub(super) protocol_version: u8,
    pub(super) input_id: u64,
    pub(super) next: HarnessNextAction,
    pub(super) observations: Vec<Observation>,
    pub(super) turn: Turn,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
// 导读 · 动作指令还要继续拆开。
// 导读 · 只有调度器识别为 Dispatch 的分支才新建执行任务。
pub(crate) enum HarnessActionDirective {
    Dispatch { action: Action },
    Keep { action_id: String },
    Refresh { action: Action },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessNextAction {
    None,
    Actions {
        directives: Vec<HarnessActionDirective>,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessApplyResult {
    Accepted { transition: Box<SessionTransition> },
    Rejected { rejection: HarnessCommandRejection },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "code", rename_all = "snake_case")]
// 导读 · 被拒绝的输入要看拒绝原因。
// 导读 · 它和一次已经执行但返回失败的工具有不同的重试条件。
pub(crate) enum HarnessCommandRejection {
    QueueFull,
    StaleInput {
        received_input_id: u64,
        last_accepted_input_id: u64,
    },
    OutOfOrderInput {
        received_input_id: u64,
        expected_input_id: u64,
    },
    InputConflict {
        input_id: u64,
    },
    InvalidState {
        command_type: String,
        state: CommandState,
    },
    InvalidCorrelation {
        received_action_id: String,
        pending_action_ids: Vec<String>,
    },
    InvalidCommand {
        error: Box<ProtocolError>,
    },
}

pub(crate) fn invalid_command(message: impl Into<String>) -> HarnessCommandRejection {
    coded_invalid_command("invalid_command", message)
}

/// The code of a steer whose output type is not the active Turn's.
pub(crate) const OUTPUT_TYPE_MISMATCH_CODE: &str = "output_type_mismatch";

pub(crate) fn coded_invalid_command(
    code: &str,
    message: impl Into<String>,
) -> HarnessCommandRejection {
    rejection(code, message.into(), Value::Null)
}

/// A refused configuration: `details.field` names the refused setting, so a
/// Runtime can tell which one without reading the message.
pub(crate) fn invalid_configuration(
    field: &str,
    message: impl Into<String>,
) -> HarnessCommandRejection {
    rejection(
        "invalid_command",
        message.into(),
        serde_json::json!({ "field": field }),
    )
}

fn rejection(code: &str, message: String, details: Value) -> HarnessCommandRejection {
    HarnessCommandRejection::InvalidCommand {
        error: Box::new(ProtocolError {
            code: code.to_string(),
            message,
            retryable: false,
            details,
        }),
    }
}

#[derive(Clone, Debug, Serialize, PartialEq)]
pub(crate) struct Inspection {
    pub(super) has_pending_model_input: bool,
    pub(super) protocol_version: u8,
    pub(super) status: SessionStatus,
    pub(super) active_turn_id: Option<String>,
    pub(super) last_turn_id: Option<String>,
    pub(super) pending_actions: Vec<PendingActionInspection>,
    pub(super) message_count: usize,
    pub(super) context_revision: u64,
    pub(super) tool_catalog_revision: u64,
    pub(super) last_input_id: u64,
    /// Tokens of the committed replies and successful compactions; absent
    /// until one reports usage.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) token_usage: Option<CommittedTokenUsage>,
    /// Input plus output tokens of the latest committed reply: the size the
    /// compaction check compares with its threshold. Absent when there is no
    /// measurement: before the first reply, after a reply without usage or
    /// reporting no input, after a compaction, or after a change of model
    /// facts, of the compaction model's window or of image delivery.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) context_tokens: Option<u64>,
    /// Tokens of the current or latest Turn's committed replies and of the
    /// automatic compactions inside it; absent until that Turn reports usage.
    /// A compaction between Turns counts only in `token_usage`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) turn_token_usage: Option<CommittedTokenUsage>,
    /// The keys of the live instructions a Runtime set, sorted; absent when
    /// none is live.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) instruction_keys: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessConfigurationChange {
    SystemInstructions { value: String },
    Settings { value: Box<HarnessSettings> },
    Capabilities { value: HarnessCapabilitySet },
    SkillCatalogFingerprint { value: String },
    Plugins { value: Vec<PluginContextDefinition> },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
// 导读 · 找到用户消息，再找对应完成事件。
// 导读 · 两者都可以作为输入推动同一台状态机。
pub(crate) enum HarnessCommand {
    ApprovalCompleted {
        action_id: String,
        outcome: ApprovalOutcome,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
    },
    ApprovalFailed {
        action_id: String,
        reason: ApprovalFailureReason,
    },
    AgentMessage {
        turn_id: String,
        message: crate::core::helpers::AgentMessageContext,
        mode: UserMessageMode,
    },
    UserMessage {
        turn_id: String,
        content: Vec<ContentBlock>,
        mode: UserMessageMode,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        output_type: Option<OutputType>,
    },
    ContextMessage {
        content: Vec<ContentBlock>,
    },
    ContextInput {
        turn_id: String,
        mode: UserMessageMode,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        content: Vec<ContentBlock>,
    },
    InstructionsUpsert {
        key: String,
        content: String,
    },
    InstructionsDelete {
        key: String,
    },
    Notification {
        notification: Notification,
    },
    Compact {
        extra_instructions: String,
    },
    Reconfigure {
        changes: Vec<HarnessConfigurationChange>,
    },
    CompletionModelInputResyncRequested {
        action_id: String,
    },
    CompletionSucceeded {
        action_id: String,
        result: CompletionResult,
    },
    CompletionFailed {
        action_id: String,
        error: ProtocolError,
    },
    HookCompleted {
        action_id: String,
        result: HookResult,
    },
    HookFailed {
        action_id: String,
        error: ProtocolError,
    },
    ToolSucceeded {
        action_id: String,
        call_id: String,
        result: ToolResult,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
    },
    ToolFailed {
        action_id: String,
        call_id: String,
        result: ToolResult,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
    },
    FilesystemSucceeded {
        action_id: String,
        result: FilesystemResult,
    },
    FilesystemFailed {
        action_id: String,
        error: ProtocolError,
    },
    FailTurn {
        expected_turn_id: String,
        action_id: String,
        error: ProtocolError,
    },
    Interrupt {
        expected_turn_id: String,
        #[serde(default)]
        reason: Option<String>,
    },
}

impl HarnessCommand {
    pub(crate) fn command_type(&self) -> &'static str {
        match self {
            Self::ApprovalCompleted { .. } => "approval_completed",
            Self::ApprovalFailed { .. } => "approval_failed",
            Self::UserMessage { .. } => "user_message",
            Self::AgentMessage { .. } => "agent_message",
            Self::ContextMessage { .. } => "context_message",
            Self::ContextInput { .. } => "context_input",
            Self::InstructionsUpsert { .. } => "instructions_upsert",
            Self::InstructionsDelete { .. } => "instructions_delete",
            Self::Notification { .. } => "notification",
            Self::Compact { .. } => "compact",
            Self::Reconfigure { .. } => "reconfigure",
            Self::CompletionModelInputResyncRequested { .. } => {
                "completion_model_input_resync_requested"
            }
            Self::CompletionSucceeded { .. } => "completion_succeeded",
            Self::CompletionFailed { .. } => "completion_failed",
            Self::HookCompleted { .. } => "hook_completed",
            Self::HookFailed { .. } => "hook_failed",
            Self::ToolSucceeded { .. } => "tool_succeeded",
            Self::ToolFailed { .. } => "tool_failed",
            Self::FilesystemSucceeded { .. } => "filesystem_succeeded",
            Self::FilesystemFailed { .. } => "filesystem_failed",
            Self::FailTurn { .. } => "fail_turn",
            Self::Interrupt { .. } => "interrupt",
        }
    }

    /// Every content block the command gives Core, in order.
    pub(crate) fn content_blocks(&self) -> Vec<&ContentBlock> {
        match self {
            Self::UserMessage { content, .. }
            | Self::ContextMessage { content }
            | Self::ContextInput { content, .. } => content.iter().collect(),
            Self::AgentMessage { message, .. } => match message {
                AgentMessageContext::Task { content, .. }
                | AgentMessageContext::Message { content, .. } => content.iter().collect(),
                AgentMessageContext::Result { .. } => Vec::new(),
            },
            Self::Notification { notification } => notification.content.iter().collect(),
            Self::CompletionSucceeded { result, .. } => result
                .parts
                .iter()
                .filter_map(|part| match part {
                    CompletionResultPart::Content(block) => Some(block),
                    CompletionResultPart::Semantic(_) => None,
                })
                .collect(),
            Self::HookCompleted { result, .. } => hook_result_content(result),
            Self::ToolSucceeded { result, .. } | Self::ToolFailed { result, .. } => {
                result.content().iter().collect()
            }
            Self::ApprovalCompleted { .. }
            | Self::ApprovalFailed { .. }
            | Self::InstructionsUpsert { .. }
            | Self::InstructionsDelete { .. }
            | Self::Compact { .. }
            | Self::Reconfigure { .. }
            | Self::CompletionModelInputResyncRequested { .. }
            | Self::CompletionFailed { .. }
            | Self::HookFailed { .. }
            | Self::FilesystemSucceeded { .. }
            | Self::FilesystemFailed { .. }
            | Self::FailTurn { .. }
            | Self::Interrupt { .. } => Vec::new(),
        }
    }

    // 导读 · 结果靠关联标识回到原动作。
    // 导读 · 并发情况下不能靠第几个返回来配对。
    pub(crate) fn correlated_action_id(&self) -> Option<&str> {
        match self {
            Self::ApprovalCompleted { action_id, .. }
            | Self::ApprovalFailed { action_id, .. }
            | Self::CompletionModelInputResyncRequested { action_id }
            | Self::CompletionSucceeded { action_id, .. }
            | Self::CompletionFailed { action_id, .. }
            | Self::HookCompleted { action_id, .. }
            | Self::HookFailed { action_id, .. }
            | Self::ToolSucceeded { action_id, .. }
            | Self::ToolFailed { action_id, .. }
            | Self::FilesystemSucceeded { action_id, .. }
            | Self::FilesystemFailed { action_id, .. }
            | Self::FailTurn { action_id, .. } => Some(action_id),
            Self::UserMessage { .. }
            | Self::AgentMessage { .. }
            | Self::ContextMessage { .. }
            | Self::ContextInput { .. }
            | Self::InstructionsUpsert { .. }
            | Self::InstructionsDelete { .. }
            | Self::Notification { .. }
            | Self::Compact { .. }
            | Self::Reconfigure { .. }
            | Self::Interrupt { .. } => None,
        }
    }
}
````

</details>

<a id="node-2"></a>

## 2. 真正把下一步变成异步任务

假设两项读取同时结束。wait 恢复时 completed 里可以有两项，循环必须逐一取结果并调度后继。即使其中一项没有新的 Dispatch，另一项仍然可能产生活动任务。

实现 · [`harness/runtimes/python/python/agere_local_harness/runtime.py`](../../../harness/runtimes/python/python/agere_local_harness/runtime.py#L198-L727) · 第 198–727 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class InMemoryHarnessRuntime:
    def __init__(
        self,
        config: RustHarnessConfig,
        *,
        initial_history: list[RustMessage],
        model_handler: ModelHandler,
        runtime_builtin_handlers: RuntimeBuiltinToolHandlers,
        provided_tool_handler: ProvidedToolHandler,
        filesystem_handler: FilesystemHandler | None = None,
        hook_handlers: Mapping[str, HookHandler] | None = None,
        completion_observer: CompletionObserver | None = None,
    ) -> None:
        self._session = HarnessSession.create(
            config.model_dump_json(exclude_none=True),
            json.dumps([
                message.model_dump(by_alias=True, exclude_none=True)
                for message in initial_history
            ]),
        )
        self._model_handler = model_handler
        expected_builtins = set(RUNTIME_BUILTIN_TOOL_NAMES)
        missing = (
            expected_builtins
            - DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES
            - runtime_builtin_handlers.keys()
        )
        if missing:
            raise ValueError(
                "Harness Runtime does not implement built-ins: "
                + ", ".join(sorted(missing))
            )
        unexpected = runtime_builtin_handlers.keys() - expected_builtins
        if unexpected:
            raise ValueError(
                "Harness Runtime registered unknown built-ins: "
                + ", ".join(sorted(unexpected))
            )
        self._runtime_builtin_handlers = dict(runtime_builtin_handlers)
        self._provided_tool_handler = provided_tool_handler
        self._filesystem_handler = filesystem_handler
        self._hook_handlers = dict(hook_handlers or {})
        self._completion_observer = completion_observer
        hook_bindings = [
            binding
            for capabilities in [
                config.capabilities,
                *(plugin.capabilities for plugin in config.plugins),
            ]
            for binding in capabilities.hook_bindings
        ]
        if set(self._hook_handlers) != {binding.id for binding in hook_bindings}:
            raise ValueError(
                "hook handler IDs must exactly match configured hook binding IDs"
            )
        self._hook_bindings: dict[str, RustHarnessHookBinding] = {
            binding.id: binding for binding in hook_bindings
        }
        self._buffer_completion_output = any(
            binding.point in {"post_llm_call", "post_agent_turn"}
            for binding in hook_bindings
        )
        self._next_input_id = 1
        self._model_context: list[RustMessage] = []
        self._model_context_revision: int | None = None
        self._model_context_update_key: str | None = None
        self._model_tool_catalog: list[RustToolDefinition] = []
        self._model_tool_catalog_revision: int | None = None
        self._model_tool_catalog_update_key: str | None = None

    @property
    def checkpoint(self) -> str:
        return self._session.checkpoint()

    @property
    def inspection(self) -> RustSessionInspection:
        return self._inspection()

    # 导读 · 先决定回合身份。
    # 导读 · 插话必须找到当前活动回合，新排队的消息可以使用新身份。
    async def run_turn(
        self,
        content: str | list[RustContentBlock],
        *,
        mode: Literal["queue", "steer"] = "queue",
        turn_id: str | None = None,
    ) -> list[RustContentBlock]:
        if turn_id is None:
            turn_id = (
                f"turn-{secrets.token_hex(16)}"
                if mode == "queue"
                else self._required_active_turn_id()
            )
        transition = self._apply(
            RustUserMessageEvent(
                turn_id=turn_id,
                content=(
                    [RustTextContentBlock(text=content)]
                    if isinstance(content, str)
                    else content
                ),
                mode=mode,
            )
        )
        # 导读 · 把 pending 想成尚未取回结果的一组任务。
        # 导读 · 它能同时容纳多个工具。
        pending: set[asyncio.Task[RustSessionTransition]] = set()

        def schedule(next_transition: RustSessionTransition) -> None:
            if not isinstance(next_transition.next, RustActionsNextAction):
                return
            for directive in next_transition.next.directives:
                if isinstance(directive, RustDispatchActionDirective):
                    pending.add(asyncio.create_task(self._execute(directive.action)))

        # 导读 · FIRST_COMPLETED 只规定何时唤醒。
        # 导读 · 恢复执行时可能已有多项完成，所以还要遍历 completed。
        schedule(transition)
        while pending:
            completed, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in completed:
                transition = task.result()
                schedule(transition)
        return _terminal_output(transition)

    def interrupt(
        self, reason: str | None = None, *, expected_turn_id: str | None = None
    ) -> RustSessionTransition:
        return self._apply(
            RustInterruptEvent(
                expected_turn_id=(
                    self._required_active_turn_id()
                    if expected_turn_id is None
                    else expected_turn_id
                ),
                reason=reason,
            )
        )

    def notify(self, notification: RustHarnessNotification) -> RustSessionTransition:
        """Deliver Runtime-owned async information without driving a new action."""
        return self._apply(RustNotificationEvent(notification=notification))

    # 导读 · 找出动作类型与执行器的对应关系。
    # 导读 · 沿异常路径确认哪些失败被包装成事件，哪些继续向外抛。
    async def _execute(self, action: RustAction) -> RustSessionTransition:  # noqa: PLR0911 - one return per action kind
        if isinstance(action, RustLLMCallAction):
            return await self._execute_completion(action)
        if isinstance(
            action,
            RustPreAgentTurnHookAction
            | RustPreLlmCallHookAction
            | RustPostLlmCallHookAction
            | RustPostAgentTurnHookAction
            | RustPreToolCallHookAction
            | RustPostToolCallHookAction,
        ):
            return await self._execute_hook(action)
        if isinstance(
            action, RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction
        ):
            if (
                isinstance(action, RustRuntimeBuiltinToolCallAction)
                and action.call.name in DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES
            ):
                return self._apply(deprecated_tool_failure(action))
            try:
                if isinstance(action, RustRuntimeBuiltinToolCallAction):
                    result = await _resolve_tool(
                        self._runtime_builtin_handlers[action.call.name](action)
                    )
                else:
                    result = await _resolve_tool(self._provided_tool_handler(action))
            except Exception as error:
                return self._apply(
                    RustToolFailedEvent(
                        action_id=action.action_id,
                        call_id=action.call_id,
                        result=RustToolFailureResult(
                            error=RustProtocolError(
                                code="tool_executor_failed",
                                message=str(error),
                                retryable=False,
                                details=None,
                            )
                        ),
                    )
                )
            if result.error is not None:
                failure = (
                    RustToolFailureResult(
                        content=result.content,
                        structured_content=result.output,
                        error=RustProtocolError(
                            code="tool_failed",
                            message=result.error,
                            retryable=False,
                            details=None,
                        ),
                    )
                    if "output" in result.model_fields_set
                    else RustToolFailureResult(
                        content=result.content,
                        error=RustProtocolError(
                            code="tool_failed",
                            message=result.error,
                            retryable=False,
                            details=None,
                        ),
                    )
                )
                return self._apply(
                    RustToolFailedEvent(
                        action_id=action.action_id,
                        call_id=action.call_id,
                        result=failure,
                    )
                )
            success = (
                RustToolSuccessResult(
                    content=result.content, structured_content=result.output
                )
                if "output" in result.model_fields_set
                else RustToolSuccessResult(content=result.content)
            )
            return self._apply(
                RustToolSucceededEvent(
                    action_id=action.action_id, call_id=action.call_id, result=success
                )
            )
        if isinstance(action, RustFilesystemAction):
            try:
                handler = self._filesystem_handler
                if handler is None:
                    raise RuntimeError("filesystem support is not configured")
                model_path = handler(action)
                model_path = (
                    await model_path
                    if isinstance(model_path, Awaitable)
                    else model_path
                )
                if not isinstance(model_path, str) or not model_path:
                    raise TypeError(
                        "filesystem handler must return a non-empty model path"
                    )
                return self._apply(
                    RustFilesystemSucceededEvent(
                        action_id=action.action_id,
                        result=RustFilesystemWriteResult(model_path=model_path),
                    )
                )
            except Exception as error:
                return self._apply(
                    RustFilesystemFailedEvent(
                        action_id=action.action_id,
                        error=RustProtocolError(
                            code="filesystem_write_failed",
                            message=str(error),
                            retryable=False,
                            details=None,
                        ),
                    )
                )
        raise AssertionError(f"unsupported harness action: {action!r}")

    # 导读 · 一次模型请求可以产生多个增量。
    # 导读 · 把最后的完成事件和中间文本分开计数。
    async def _execute_completion(
        self, action: RustLLMCallAction
    ) -> RustSessionTransition:
        action = self._prepare_completion_action(action)
        request = ModelRequest(
            action_id=action.action_id,
            turn_id=action.turn_id,
            purpose=action.purpose,
            iteration=action.iteration,
            max_iterations=action.max_iterations,
            messages=list(self._model_context),
            tools=list(self._model_tool_catalog),
        )
        assembler = _CompletionResultAssembler()
        result: RustCompletionResult | None = None
        try:
            async for item in self._model_handler(request):
                if result is not None:
                    raise RuntimeError(
                        "model stream emitted data after its finished item"
                    )
                if isinstance(item, ModelCompletionFinished):
                    result = assembler.finish(
                        finish_reason=item.finish_reason, usage=item.usage
                    )
                    continue
                assembler.push(item)
                if (
                    action.purpose == "agent"
                    and not self._buffer_completion_output
                    and self._completion_observer is not None
                ):
                    await _resolve_completion_observer(
                        self._completion_observer(
                            action.action_id, action.purpose, item
                        )
                    )
        except Exception as error:
            return self._apply(
                RustCompletionFailedEvent(
                    action_id=action.action_id,
                    error=RustProtocolError(
                        code="model_stream_failed",
                        # Transport timeouts render as an empty string.
                        message=str(error) or type(error).__name__,
                        retryable=False,
                        details=None,
                    ),
                )
            )
        if result is None:
            return self._apply(
                RustCompletionFailedEvent(
                    action_id=action.action_id,
                    error=RustProtocolError(
                        code="model_stream_incomplete",
                        message="model stream ended without a finished item",
                        retryable=False,
                        details=None,
                    ),
                )
            )
        return self._apply(
            RustCompletionSucceededEvent(action_id=action.action_id, result=result)
        )

    def _select_hook_handlers(
        self, action: RustHookCallAction
    ) -> list[tuple[str, HookHandler]]:
        """Validate the complete selected-ID list before any hook executes.

        Runtime validation is limited to registry membership, uniqueness, point
        compatibility, and order. Only the Core decides which selectors match.
        """
        selected: list[tuple[str, HookHandler]] = []
        seen: set[str] = set()
        previous_order = -1
        for binding_id in action.hook_binding_ids:
            if binding_id in seen:
                raise RuntimeError(
                    f"core selected duplicate hook binding {binding_id!r}"
                )
            seen.add(binding_id)
            binding = self._hook_bindings.get(binding_id)
            handler = self._hook_handlers.get(binding_id)
            if binding is None or handler is None:
                raise RuntimeError(f"core selected unknown hook binding {binding_id!r}")
            if binding.point != action.hook:
                raise RuntimeError(
                    f"hook binding {binding_id!r} belongs to {binding.point!r}, not {action.hook!r}"
                )
            if binding.order <= previous_order:
                raise RuntimeError("core selected hook bindings out of pipeline order")
            previous_order = binding.order
            selected.append((binding_id, handler))
        return selected

    async def _execute_hook(self, action: RustHookCallAction) -> RustSessionTransition:
        try:
            selected = self._select_hook_handlers(action)
            current = action
            result = _identity_hook_result(action)
            for binding_id, handler in selected:
                value = handler(current)
                result = await value if isinstance(value, Awaitable) else value
                if result.hook != action.hook:
                    raise RuntimeError(
                        f"hook binding {binding_id!r} returned {result.hook!r} for {action.hook!r}"
                    )
                current, terminal = _continue_hook_pipeline(current, result)
                if terminal:
                    break
            return self._apply(
                RustHookCompletedEvent(action_id=action.action_id, result=result)
            )
        except Exception as error:
            return self._apply(
                RustHookFailedEvent(
                    action_id=action.action_id,
                    error=RustProtocolError(
                        code="hook_pipeline_failed",
                        message=str(error),
                        retryable=False,
                        details=None,
                    ),
                )
            )

    # 导读 · 应用输入后校验回显编号。
    # 导读 · 若编号不符，继续推进会把后续结果挂到错误位置。
    def _apply(self, command: RustEvent) -> RustSessionTransition:
        payload = RustHarnessInput(
            input_id=self._next_input_id,
            determinism=RustDeterminismContext(
                time_unix_ms=time.time_ns() // 1_000_000,
                random_seed=secrets.randbits(32),
            ),
            command=command,
        )
        result = parse_apply_result(
            self._session.apply(
                payload.model_dump_json(exclude_none=False, by_alias=True)
            )
        )
        if isinstance(result, RustRejectedApplyResult):
            raise HarnessCommandRejected(result)
        if not isinstance(result, RustAcceptedApplyResult):
            raise TypeError(f"unsupported apply result: {result!r}")
        transition = result.transition
        if transition.input_id != self._next_input_id:
            raise RuntimeError("harness returned a transition for the wrong input")
        self._next_input_id += 1
        return transition

    def _prepare_completion_action(
        self, action: RustLLMCallAction
    ) -> RustLLMCallAction:
        try:
            self._apply_model_input_update(action)
            return action
        except _ModelInputRevisionMismatch:
            transition = self._apply(
                RustCompletionModelInputResyncRequestedEvent(action_id=action.action_id)
            )
            refreshed = (
                next(
                    (
                        directive
                        for directive in transition.next.directives
                        if isinstance(directive, RustRefreshActionDirective)
                        and directive.action.action_id == action.action_id
                    ),
                    None,
                )
                if isinstance(transition.next, RustActionsNextAction)
                else None
            )
            if refreshed is None:
                raise TypeError(
                    "harness model-input resync did not return a refresh action"
                ) from None
            refreshed_action = refreshed.action
            if refreshed_action.action_id != action.action_id:
                raise RuntimeError(
                    "harness context refresh changed the completion action id"
                ) from None
            self._apply_model_input_update(
                refreshed_action, allow_replace_same_revision=True
            )
            return refreshed_action

    # 导读 · 追踪本地输入副本怎样接受更新。
    # 导读 · 版本对不上时，盲目追加可能让下次请求重复携带一段历史。
    def _apply_model_input_update(
        self, action: RustLLMCallAction, *, allow_replace_same_revision: bool = False
    ) -> None:
        message_update = action.model_input.messages
        message_update_key = message_update.model_dump_json(exclude_none=False)
        if isinstance(message_update, RustModelMessageReplace):
            if (
                self._model_context_revision == message_update.revision
                and self._model_context_update_key != message_update_key
                and not allow_replace_same_revision
            ):
                raise _ModelInputRevisionMismatch(
                    f"message revision {message_update.revision} was reused with a different update"
                )
            next_messages = list(message_update.messages)
            next_message_revision = message_update.revision
        elif isinstance(message_update, RustModelMessageAppend):
            if self._model_context_revision == message_update.revision:
                if self._model_context_update_key != message_update_key:
                    raise _ModelInputRevisionMismatch(
                        f"message revision {message_update.revision} was reused "
                        "with a different update"
                    )
                next_messages = self._model_context
                next_message_revision = self._model_context_revision
            else:
                if self._model_context_revision != message_update.base_revision:
                    raise _ModelInputRevisionMismatch(
                        f"message append expected revision {message_update.base_revision}, "
                        f"got {self._model_context_revision}"
                    )
                next_messages = [*self._model_context, *message_update.messages]
                next_message_revision = message_update.revision
        else:
            raise AssertionError(
                f"unsupported model message update: {message_update!r}"
            )

        tool_update = action.model_input.tool_catalog
        if isinstance(tool_update, RustModelToolCatalogKeep):
            if self._model_tool_catalog_revision != tool_update.revision:
                raise _ModelInputRevisionMismatch(
                    f"tool catalog keep expected revision {tool_update.revision}, "
                    f"got {self._model_tool_catalog_revision}"
                )
            next_tools = self._model_tool_catalog
            next_tool_revision = self._model_tool_catalog_revision
            next_tool_update_key = self._model_tool_catalog_update_key
        elif isinstance(tool_update, RustModelToolCatalogReplace):
            tool_update_key = tool_update.model_dump_json(exclude_none=False)
            if (
                self._model_tool_catalog_revision == tool_update.revision
                and self._model_tool_catalog_update_key != tool_update_key
                and not allow_replace_same_revision
            ):
                raise _ModelInputRevisionMismatch(
                    f"tool catalog revision {tool_update.revision} was reused "
                    "with a different update"
                )
            next_tools = list(tool_update.tools)
            next_tool_revision = tool_update.revision
            next_tool_update_key = tool_update_key
        else:
            raise AssertionError(
                f"unsupported model tool-catalog update: {tool_update!r}"
            )

        self._model_context = next_messages
        self._model_context_revision = next_message_revision
        self._model_context_update_key = message_update_key
        self._model_tool_catalog = next_tools
        self._model_tool_catalog_revision = next_tool_revision
        self._model_tool_catalog_update_key = next_tool_update_key

    def _inspection(self) -> RustSessionInspection:
        return RustSessionInspection.model_validate_json(self._session.inspect())

    def _required_active_turn_id(self) -> str:
        turn_id = self._inspection().active_turn_id
        if turn_id is None:
            raise RuntimeError("harness has no active turn")
        return turn_id
````

</details>

<a id="node-3"></a>

## 3. 如果连续读取失败

如果在接近失败阈值时插入一次成功，后面的失败还沿用旧计数吗？找 a_success_restarts_the_failure_count。这个对照能区分连续失败保护和整个会话累计失败上限。

测试 · [`harness/core/src/tests/acceptance_scenarios/repeated_tool_failure.rs`](../../../harness/core/src/tests/acceptance_scenarios/repeated_tool_failure.rs#L1-L311) · 第 1–311 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use super::*;

const READ_ERROR: &str = "notes.txt: no such file";
const LIMIT: u32 = 3;
const STOP_MESSAGE: &str = "Stopped this turn because the same tool call failed repeatedly. Send a new message to try a different approach.";

// 导读 · 先看测试把上限设成多少，别把夹具值抄成产品默认值。
fn limited_config() -> HarnessConfig {
    let mut harness_config = config();
    harness_config.settings.turn.max_iterations = None;
    harness_config.settings.turn.max_identical_tool_failures = Some(LIMIT);
    harness_config
}

fn file_read_failure(action: &Value, message: &str) -> Value {
    json!({
        "type": "tool_failed",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "failure",
            "content": [{"type": "text", "text": message}],
            "error": {
                "code": "file_not_found",
                "message": message,
                "retryable": false,
                "details": null,
            },
        },
    })
}

fn turn_completed_at_repeated_failure(turn_id: &str) -> Value {
    json!({
        "type": "turn_completed",
        "turn_id": turn_id,
        "output": [{"type": "text", "text": STOP_MESSAGE}],
        "stop_reason": "repeated_tool_failure",
    })
}

/// Has the model call `read_file` with `arguments`, and returns the tool Action.
// 导读 · 固定工具与目标，排除换文件造成的干扰。
fn call_read_file(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
    call_id: &str,
    arguments: Value,
) -> Value {
    runtime
        .complete_with_tool_calls(
            turn_id,
            completion,
            &[tool_call(call_id, "read_file", arguments.clone())],
            [runtime_tool("file_system.read_file", arguments)],
        )
        .only_action()
}

/// Fails the tool call, `duration_ms` after it was sent, and requires Core to ask the model again.
// 导读 · 失败后仍能继续和失败后停止用两组辅助函数表达。
// 导读 · 对照它们期待的下一步。
fn fail_and_continue(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    tool: &Value,
    message: &str,
    next_iteration: u64,
    duration_ms: u64,
) -> Value {
    let failure = file_read_failure(tool, message);
    runtime
        .apply(
            failure.clone(),
            running(turn_id)
                .dispatch(llm_call(next_iteration))
                .observe_completed_tool_result(tool, &failure, duration_ms),
        )
        .only_action()
}

/// Fails the tool call, `duration_ms` after it was sent, and requires Core to complete the turn
/// with `repeated_tool_failure`.
fn fail_and_stop(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    tool: &Value,
    message: &str,
    duration_ms: u64,
) {
    let failure = file_read_failure(tool, message);
    runtime.apply(
        failure.clone(),
        completed(turn_id, vec![json!({"type": "text", "text": STOP_MESSAGE})])
            .observe_completed_tool_result(tool, &failure, duration_ms)
            .observe(turn_completed_at_repeated_failure(turn_id)),
    );
}

/// Starts a turn in which the same `read_file` call fails the same way `LIMIT - 1` times, and
/// returns the completion Action that follows.
// 导读 · 把计数推到距离阈值还差一次的位置。
// 导读 · 这个边界最容易暴露提前停止的问题。
fn fail_one_short_of_the_limit(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    arguments: &Value,
) -> Value {
    let mut completion = runtime.start_turn(turn_id, "read the notes");
    for iteration in 1..u64::from(LIMIT) {
        let call_id = format!("call-{iteration}");
        let tool = call_read_file(runtime, turn_id, &completion, &call_id, arguments.clone());
        completion = fail_and_continue(runtime, turn_id, &tool, READ_ERROR, iteration, 1);
    }
    completion
}

///
/// *Prepare*: The model has called `read_file` with the same arguments twice, failing the same
/// way each time.
/// *Do*: The call fails the same way a third time. The user then sends a new message, and the
/// model makes the same call, which fails the same way.
/// *Assert*: Core completes the turn with `repeated_tool_failure` and the fixed message instead
/// of asking the model again. The user message restarts the count, so in the next turn Core asks
/// the model again after the same failure.
///
#[test]
// 导读 · 接着读断言，核对到达阈值时回合是否结束，以及还有没有下一次模型动作。
fn identical_failures_up_to_the_limit_complete_the_turn_and_the_next_turn_counts_again() {
    // Prepare
    let turn_id = "turn-repeated-failure";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-3",
        arguments.clone(),
    );

    // Do
    fail_and_stop(&mut runtime, turn_id, &tool, READ_ERROR, 1);
    let next_turn_id = "turn-after-repeated-failure";
    let completion = runtime
        .apply(
            user_message(next_turn_id, "try again", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "try again")),
        )
        .only_action();
    let tool = call_read_file(&mut runtime, next_turn_id, &completion, "call-4", arguments);

    // Assert
    fail_and_continue(&mut runtime, next_turn_id, &tool, READ_ERROR, 1, 1);
}

///
/// *Prepare*: One `read_file` call has failed.
/// *Do*: The same call fails twice more with a different error, then a fourth time with that
/// new error.
/// *Assert*: The different error restarts the count, so Core asks the model again until the
/// new error has repeated three times in a row, then completes the turn.
///
#[test]
fn a_different_error_restarts_the_failure_count() {
    // Prepare
    let turn_id = "turn-different-error";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = runtime.start_turn(turn_id, "read the notes");
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-1",
        arguments.clone(),
    );
    let mut completion = fail_and_continue(&mut runtime, turn_id, &tool, READ_ERROR, 1, 1);

    // Do
    for (iteration, call_id) in [(2, "call-2"), (3, "call-3")] {
        let tool = call_read_file(
            &mut runtime,
            turn_id,
            &completion,
            call_id,
            arguments.clone(),
        );
        completion = fail_and_continue(
            &mut runtime,
            turn_id,
            &tool,
            "permission denied",
            iteration,
            1,
        );
    }
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-4", arguments);

    // Assert
    fail_and_stop(&mut runtime, turn_id, &tool, "permission denied", 1);
}

///
/// *Prepare*: The same `read_file` call has failed the same way twice.
/// *Do*: The model calls `read_file` with other arguments, and it fails with the same error.
/// *Assert*: A call with other arguments is a different call, so Core asks the model again.
///
#[test]
fn a_call_with_other_arguments_does_not_count() {
    // Prepare
    let turn_id = "turn-other-arguments";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let completion =
        fail_one_short_of_the_limit(&mut runtime, turn_id, &json!({"path": "notes.txt"}));

    // Do
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-3",
        json!({"path": "docs/notes.txt"}),
    );

    // Assert
    fail_and_continue(&mut runtime, turn_id, &tool, READ_ERROR, 3, 1);
}

///
/// *Prepare*: A `read_file` call has failed with an error that quotes what a large-output
/// receipt says about `old.json`, then the same call failed with one that quotes it about
/// `new.json`.
/// *Do*: The same call fails a third time with the `new.json` error.
/// *Assert*: Only a receipt that Core wrote compares without its file, so the `old.json` error
/// is a different failure and Core asks the model again.
///
#[test]
fn an_error_that_quotes_a_receipt_keeps_its_file() {
    let quotes: [fn(&str) -> String; 2] = [
        |file| {
            format!("Report validation failed.\nRemember: The full content was saved to {file}.\n")
        },
        |file| format!("Report validation failed, but saving it to {file} failed.\n"),
    ];
    for quote in quotes {
        // Prepare
        let turn_id = "turn-quoted-receipt";
        let mut runtime = SynchronousRuntime::new(limited_config());
        let arguments = json!({"path": "report.json"});
        let mut completion = runtime.start_turn(turn_id, "read the report");
        for (iteration, file) in [(1, "/reports/old.json"), (2, "/reports/new.json")] {
            let call_id = format!("call-{iteration}");
            let tool = call_read_file(
                &mut runtime,
                turn_id,
                &completion,
                &call_id,
                arguments.clone(),
            );
            completion =
                fail_and_continue(&mut runtime, turn_id, &tool, &quote(file), iteration, 1);
        }

        // Do
        let tool = call_read_file(&mut runtime, turn_id, &completion, "call-3", arguments);

        // Assert
        fail_and_continue(
            &mut runtime,
            turn_id,
            &tool,
            &quote("/reports/new.json"),
            3,
            1,
        );
    }
}

///
/// *Prepare*: The same `read_file` call failed twice, then succeeded.
/// *Do*: The model calls it again, and it fails the same way as before.
/// *Assert*: The success restarted the count, so Core asks the model again.
///
#[test]
fn a_success_restarts_the_failure_count() {
    // Prepare
    let turn_id = "turn-success-between";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-3",
        arguments.clone(),
    );
    let success = text_tool_success(&tool, "the notes");
    let completion = runtime
        .apply(
            success.clone(),
            running(turn_id)
                .dispatch(llm_call(3))
                .observe_completed_tool_result(&tool, &success, 1),
        )
        .only_action();

    // Do
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-4", arguments);

    // Assert
    fail_and_continue(&mut runtime, turn_id, &tool, READ_ERROR, 4, 1);
}
````

</details>

## 回到案例

把两项互不依赖的读取合并到第一张。工具数增一，纸张数不变。反过来，模型重试也能增加请求数。不要把依赖旧值的编辑与首次读取随意并发。

[回到第 05 章](../05-minimal-loop.md)
