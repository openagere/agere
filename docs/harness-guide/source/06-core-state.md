# 06 源码精读 · 网络断开后，编号 42 能不能再发

[返回本章案例](../06-core-state.md) · [全书目录](../README.md)

第一轮原样重发，命中最近回执。第二轮只改合法时间戳，序列化比较不再相等。第三轮先让 43 成功，再发 42，这时最近回执已经换人。最后模拟恢复，只带游标 42，再问一遍。

1. [先按顺序判定这一步是否新鲜](#node-1)
2. [比较重放与第一次执行的路径](#node-2)
3. [同一编号过关后还要校验什么](#node-3)
4. [把恢复边界放进测试](#node-4)

<a id="node-1"></a>

## 1. 先按顺序判定这一步是否新鲜

比较回执发生在过期检查之前，因此等于游标的输入有两种命运。有最近回执时可能复用，恢复后只剩游标时则按过期处理。关键差别是内存里还保留了什么。

实现 · [`harness/core/src/core/session/delivery.rs`](../../../harness/core/src/core/session/delivery.rs#L1-L346) · 第 1–346 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use std::collections::BTreeMap;

use crate::core::config::ImageDeliverySettings;
use crate::core::model_context::{ModelContext, ModelContextCursor};
use crate::core::model_input_projection::project_model_input_messages;
use crate::core::step_protocol::DeterminismContext;
use crate::core::step_protocol::Transition;
use crate::core::step_protocol::{
    Action, CompletionPurpose, ModelInputUpdate, ModelMessageUpdate, ModelToolCatalogUpdate,
    ToolDefinition,
};
use crate::core::step_protocol::{
    HarnessActionDirective, HarnessCommand, HarnessCommandRejection, HarnessInput,
    HarnessNextAction, MAX_SAFE_JSON_INTEGER, STEP_PROTOCOL_VERSION, SessionTransition, Turn,
    invalid_command,
};
use crate::core::wire::message::StoredMessage;

#[derive(Clone)]
struct InputReceipt {
    input_id: u64,
    input_json: String,
    transition: SessionTransition,
}

#[derive(Clone, Default)]
pub(super) struct StepDelivery {
    last_input_id: u64,
    last_receipt: Option<InputReceipt>,
    model_context_cursor: Option<ModelContextCursor>,
    tool_catalog_revision: Option<u64>,
}

pub(super) enum PreparedInput {
    Replay(SessionTransition),
    Fresh {
        receipt: PendingReceipt,
        command: HarnessCommand,
        determinism: DeterminismContext,
    },
}

pub(super) struct PendingReceipt {
    input_id: u64,
    input_json: String,
}

#[derive(Clone, Copy)]
pub(super) struct ModelInputSource<'a> {
    pub(super) context: &'a ModelContext,
    pub(super) compaction: Option<CompactionInputSource<'a>>,
    pub(super) image_delivery: ImageDeliverySettings,
    pub(super) tools: &'a [ToolDefinition],
    pub(super) tool_catalog_revision: u64,
}

#[derive(Clone, Copy)]
pub(super) struct CompactionInputSource<'a> {
    pub(super) action_id: &'a str,
    pub(super) messages: &'a [StoredMessage],
}

impl StepDelivery {
    /// Resumes the accepted-input sequence a previous resident session reached.
    ///
    /// Only the cursor carries over. Receipts and model-input caches stay
    /// resident transport state that the checkpoint deliberately omits, so a
    /// resumed session replays nothing and still opens with a full model-input
    /// replacement. The Runtime supplies the cursor from its own durable
    /// records, which is where ADR 0002 puts accepted-command receipts.
    // 导读 · 恢复入口只重建游标，其余字段取默认值。
    // 导读 · 旧编号不会因此变回可用。
    pub(super) fn resumed(last_input_id: u64) -> Result<Self, String> {
        if last_input_id > MAX_SAFE_JSON_INTEGER {
            return Err("resumed input ID must be a JSON safe integer".to_string());
        }
        Ok(Self {
            last_input_id,
            ..Self::default()
        })
    }

    pub(super) fn prepare(
        &self,
        mut input: HarnessInput,
        normalize: impl FnOnce(&mut HarnessCommand),
    ) -> Result<PreparedInput, HarnessCommandRejection> {
        // 导读 · 版本和时间范围在比较回执之前检查。
        // 导读 · 非法输入未必能走到冲突判断。
        if input.protocol_version != STEP_PROTOCOL_VERSION {
            return Err(invalid_command(format!(
                "unsupported harness input version {}",
                input.protocol_version
            )));
        }
        if input.determinism.time_unix_ms > MAX_SAFE_JSON_INTEGER {
            return Err(invalid_command(
                "determinism time_unix_ms must be a JSON safe integer",
            ));
        }

        // 导读 · 比较对象包含规范化命令与确定性参数。
        // 导读 · 界面显示的文本相同仍可能冲突。
        normalize(&mut input.command);
        let input_json = serde_json::to_string(&(&input.determinism, &input.command))
            .map_err(|error| invalid_command(error.to_string()))?;
        if let Some(receipt) = &self.last_receipt
            && receipt.input_id == input.input_id
        {
            if receipt.input_json == input_json {
                return Ok(PreparedInput::Replay(receipt.transition.clone()));
            }
            return Err(HarnessCommandRejection::InputConflict {
                input_id: input.input_id,
            });
        }
        // 导读 · 最近回执没有命中才检查过期。
        // 导读 · 把这两个分支交换会破坏原样重放。
        if input.input_id <= self.last_input_id {
            return Err(HarnessCommandRejection::StaleInput {
                received_input_id: input.input_id,
                last_accepted_input_id: self.last_input_id,
            });
        }
        // A resumed cursor no longer restarts at zero once per generation, so the
        // sequence now has a session lifetime. Bound it where the wire does: the
        // 导读 · checked_add 防止溢出，还要满足 JSON 安全整数范围。
        // 导读 · 在正常范围内只接受紧邻的下一个编号。
        // next ID must stay a JSON safe integer.
        let expected_input_id = self
            .last_input_id
            .checked_add(1)
            .filter(|next| *next <= MAX_SAFE_JSON_INTEGER)
            .ok_or_else(|| invalid_command("input ID sequence is exhausted"))?;
        if input.input_id != expected_input_id {
            return Err(HarnessCommandRejection::OutOfOrderInput {
                received_input_id: input.input_id,
                expected_input_id,
            });
        }

        Ok(PreparedInput::Fresh {
            receipt: PendingReceipt {
                input_id: input.input_id,
                input_json,
            },
            command: input.command,
            determinism: input.determinism,
        })
    }

    pub(super) fn finish(
        &mut self,
        receipt: PendingReceipt,
        mut transition: Transition,
        pending_action_ids: Vec<String>,
        turn: Turn,
        source: ModelInputSource<'_>,
    ) -> Result<SessionTransition, HarnessCommandRejection> {
        self.synchronize_model_input(&mut transition.effects, source)
            .map_err(invalid_command)?;
        let next = next_action(transition.effects, pending_action_ids).map_err(invalid_command)?;
        let transition = SessionTransition {
            protocol_version: STEP_PROTOCOL_VERSION,
            input_id: receipt.input_id,
            next,
            observations: transition.observations,
            turn,
        };
        Ok(self.commit(receipt, transition))
    }

    pub(super) fn finish_resync(
        &mut self,
        receipt: PendingReceipt,
        mut action: Action,
        turn: Turn,
        source: ModelInputSource<'_>,
    ) -> Result<SessionTransition, HarnessCommandRejection> {
        let Action::Completion {
            effect_id,
            kind,
            model_input,
            ..
        } = &mut action
        else {
            unreachable!("completion action pattern was matched")
        };
        let action_id = effect_id.clone();
        let purpose = kind.purpose();
        self.replace_model_input(&action_id, purpose, model_input, source)
            .map_err(invalid_command)?;
        let transition = SessionTransition {
            protocol_version: STEP_PROTOCOL_VERSION,
            input_id: receipt.input_id,
            next: HarnessNextAction::Actions {
                directives: vec![HarnessActionDirective::Refresh { action }],
            },
            observations: Vec::new(),
            turn,
        };
        Ok(self.commit(receipt, transition))
    }

    pub(super) fn last_input_id(&self) -> u64 {
        self.last_input_id
    }

    // 导读 · 提交时再追踪哪些字段被更新。
    // 导读 · 准备阶段得到候选回执不等于已接受。
    fn commit(
        &mut self,
        receipt: PendingReceipt,
        transition: SessionTransition,
    ) -> SessionTransition {
        self.last_input_id = receipt.input_id;
        self.last_receipt = Some(InputReceipt {
            input_id: receipt.input_id,
            input_json: receipt.input_json,
            transition: transition.clone(),
        });
        transition
    }

    // 导读 · 模型输入同步还有自己的版本状态。
    // 导读 · 恢复序列号不代表接收端持有旧输入副本。
    fn synchronize_model_input(
        &mut self,
        actions: &mut [Action],
        source: ModelInputSource<'_>,
    ) -> Result<(), String> {
        let mut updated = false;
        let mut used_compaction_projection = false;
        for action in actions {
            let Action::Completion {
                effect_id,
                kind,
                model_input,
                ..
            } = action
            else {
                continue;
            };
            model_input.messages = match kind.purpose() {
                CompletionPurpose::Agent => source
                    .context
                    .message_update_since(self.model_context_cursor, source.image_delivery.agent),
                CompletionPurpose::Compaction => {
                    let projection = source.compaction.ok_or_else(|| {
                        "pending compaction action has no model-input projection".to_string()
                    })?;
                    if projection.action_id != effect_id {
                        return Err("pending compaction projection does not match its action ID"
                            .to_string());
                    }
                    used_compaction_projection = true;
                    ModelMessageUpdate::Replace {
                        revision: source.context.revision(),
                        messages: project_model_input_messages(
                            projection.messages,
                            source.image_delivery.compaction,
                        ),
                    }
                }
            };
            model_input.tool_catalog =
                if self.tool_catalog_revision == Some(source.tool_catalog_revision) {
                    ModelToolCatalogUpdate::Keep {
                        revision: source.tool_catalog_revision,
                    }
                } else {
                    ModelToolCatalogUpdate::Replace {
                        revision: source.tool_catalog_revision,
                        tools: source.tools.to_vec(),
                    }
                };
            updated = true;
        }
        if updated {
            self.model_context_cursor =
                (!used_compaction_projection).then(|| source.context.cursor());
            self.tool_catalog_revision = Some(source.tool_catalog_revision);
        }
        Ok(())
    }

    fn replace_model_input(
        &mut self,
        action_id: &str,
        purpose: CompletionPurpose,
        model_input: &mut ModelInputUpdate,
        source: ModelInputSource<'_>,
    ) -> Result<(), String> {
        let messages = match purpose {
            CompletionPurpose::Agent => source.context.replace_all(source.image_delivery.agent),
            CompletionPurpose::Compaction => {
                let projection = source.compaction.ok_or_else(|| {
                    "pending compaction action has no model-input projection".to_string()
                })?;
                if projection.action_id != action_id {
                    return Err(
                        "pending compaction projection does not match its action ID".to_string()
                    );
                }
                ModelMessageUpdate::Replace {
                    revision: source.context.revision(),
                    messages: project_model_input_messages(
                        projection.messages,
                        source.image_delivery.compaction,
                    ),
                }
            }
        };
        *model_input = ModelInputUpdate {
            messages,
            tool_catalog: ModelToolCatalogUpdate::Replace {
                revision: source.tool_catalog_revision,
                tools: source.tools.to_vec(),
            },
        };
        self.model_context_cursor =
            matches!(purpose, CompletionPurpose::Agent).then(|| source.context.cursor());
        self.tool_catalog_revision = Some(source.tool_catalog_revision);
        Ok(())
    }
}

fn next_action(
    actions: Vec<Action>,
    pending_action_ids: Vec<String>,
) -> Result<HarnessNextAction, String> {
    if pending_action_ids.is_empty() {
        if actions.is_empty() {
            return Ok(HarnessNextAction::None);
        }
        return Err("transition emitted actions while the Core has no pending action".to_string());
    }
    let mut new_actions = BTreeMap::new();
    for action in actions {
        let action_id = action.action_id().to_string();
        if new_actions.insert(action_id.clone(), action).is_some() {
            return Err(format!(
                "transition emitted duplicate action ID {action_id:?}"
            ));
        }
    }
    let mut directives = Vec::with_capacity(pending_action_ids.len());
    for action_id in pending_action_ids {
        directives.push(match new_actions.remove(&action_id) {
            Some(action) => HarnessActionDirective::Dispatch { action },
            None => HarnessActionDirective::Keep { action_id },
        });
    }
    if let Some((action_id, _)) = new_actions.into_iter().next() {
        return Err(format!(
            "transition emitted action {action_id:?} that is absent from Core state"
        ));
    }
    Ok(HarnessNextAction::Actions { directives })
}
````

</details>

<a id="node-2"></a>

## 2. 比较重放与第一次执行的路径

拿一支笔沿 Replay 的返回路径走。它不会重新做一次业务决策，但返回的迁移仍然描述原先的下一步。外部执行者还需要识别已经处理过的动作，才能避免重复副作用。

实现 · [`harness/core/src/core/session.rs`](../../../harness/core/src/core/session.rs#L28-L348) · 第 28–348 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
    pub(crate) fn create(config: HarnessConfig) -> Result<Self, String> {
        Self::create_with_history(config, Vec::new())
    }

    #[cfg(any(test, feature = "benchmark"))]
    pub(crate) fn create_with_history(
        config: HarnessConfig,
        initial_history: Vec<Message>,
    ) -> Result<Self, String> {
        Self::create_with_conversation(config, initial_history, None, None)
            .map_err(|error| error.to_string())
    }

    /// Creates a Session from `initial_history` or from a `conversation` seed.
    ///
    /// A seeded Session must be able to carry its conversation under its own
    /// model facts and compaction model window, by the rules a model switch
    /// applies: a seed the first Turn could not compact to fit is refused with
    /// `ContextDoesNotFit`.
    ///
    /// `token_usage`, when given, is the usage the Session committed before
    /// this Core, such as one a Runtime kept for a Session it continues. The
    /// Session total starts from it; the Turn total and the context size start
    /// absent, since no reply of this Core has measured them yet.
    pub(crate) fn create_with_conversation(
        config: HarnessConfig,
        initial_history: Vec<Message>,
        conversation: Option<ConversationSeed>,
        token_usage: Option<CommittedTokenUsage>,
    ) -> Result<Self, RestoreError> {
        if conversation.is_some() && !initial_history.is_empty() {
            return Err(RestoreError::Invalid(
                "initial history and conversation seed cannot both be supplied".into(),
            ));
        }
        let imported = conversation.map(ConversationSeed::import).transpose()?;
        let initial_history = imported.as_ref().map_or(initial_history, |messages| {
            messages.iter().map(|item| item.message.clone()).collect()
        });
        let mut state = initial_state_with_history(config, initial_history)?;
        state.committed_token_usage = token_usage;
        if let Some(imported) = imported {
            let mut messages = state.context.messages().to_vec();
            messages.retain(StoredMessage::is_generated_system);
            messages.extend(imported);
            state.context = crate::core::model_context::ModelContext::new(messages);
            crate::core::validate_seeded_create(
                state.config(),
                state.resolved_tools(),
                state.context.messages(),
                crate::core::features::compaction::RequestMeasurements::of(&state),
            )?;
        }
        Ok(Self::from_state(state))
    }

    pub(crate) fn export_conversation(
        &self,
        context: crate::core::SpawnContext,
    ) -> Result<ConversationSeed, String> {
        let finished_results = match &self.state.turn {
            TurnState::Active(ActiveTurn {
                phase: ActivePhase::AwaitingToolBatch { batch },
                ..
            }) => batch.completed_messages(),
            _ => Vec::new(),
        };
        crate::core::conversation::export(
            self.state.context.messages(),
            context,
            &finished_results,
            &self
                .state
                .config()
                .settings
                .prompts
                .agent_messages
                .inherited_pending_call,
        )
    }

    /// Rewinds the idle conversation in place to just before a user message, as `cut` places
    /// it. Everything else Core holds stays: system messages, instructions notes and their
    /// keys, and the Session's counters. The next model input replaces the whole conversation.
    // 导读 · 回退对话和重新发送协议输入解决不同问题。
    // 导读 · 先确认用户意图是恢复内容还是找回确认。
    pub(crate) fn rewind_conversation(
        &mut self,
        cut: crate::core::conversation::ConversationCut,
    ) -> Result<(), String> {
        if !matches!(
            self.state.turn,
            TurnState::Idle | TurnState::Terminal { .. }
        ) || !self.state.pending_input.is_empty()
        {
            return Err("Core rewinds only an idle conversation".to_string());
        }
        let mut messages = crate::core::conversation::rewound(self.state.context.messages(), cut)?;
        // A new Session holds no system prompt before its first message: neither does one
        // rewound to it.
        if messages.iter().all(StoredMessage::is_generated_system) {
            messages.clear();
        }
        self.state.context.replace_messages(messages);
        // The Turn that ended is gone with the conversation it ended.
        self.state.turn = TurnState::Idle;
        // Both describe the longer conversation the rewind removed.
        self.state.last_reported_context_tokens = None;
        self.state.exact_request_tokens = None;
        self.delivery = StepDelivery::resumed(self.delivery.last_input_id())?;
        Ok(())
    }

    /// Restores like [`Self::restore_moved_from`], without a move.
    #[cfg(test)]
    pub(crate) fn restore(
        config: HarnessConfig,
        checkpoint: Checkpoint,
        resume_input_id: u64,
    ) -> Result<Self, String> {
        Self::restore_moved_from(config, checkpoint, resume_input_id, None)
            .map_err(|error| error.to_string())
    }

    /// Restores Core continuation state and resumes the Runtime's input sequence.
    ///
    /// The checkpoint carries no delivery state, so `resume_input_id` is the last
    /// input ID the Runtime durably accepted for this session. Zero starts a
    /// fresh sequence.
    ///
    /// A Runtime that restores a checkpoint under another configuration than the
    /// one it was taken under passes that one's context settings as `moved_from`:
    /// a move reads nothing else of it. The Session then moves by the rule a
    /// reconfiguration applies, before it fits any pending work: new model facts
    /// reset the estimate correction, and are refused when the next Turn could not
    /// carry the context under them.
    pub(crate) fn restore_moved_from(
        config: HarnessConfig,
        checkpoint: Checkpoint,
        resume_input_id: u64,
        moved_from: Option<&ContextSettings>,
    ) -> Result<Self, RestoreError> {
        Ok(Self {
            state: checkpoint.restore_moved_from(config, moved_from)?,
            delivery: StepDelivery::resumed(resume_input_id)?,
        })
    }

    fn from_state(state: HarnessState) -> Self {
        Self {
            state,
            delivery: StepDelivery::default(),
        }
    }

    // 导读 · 从 prepare 的结果分两条线画箭头。
    // 导读 · 重放拿已有迁移，新输入才继续处理。
    pub(crate) fn apply(&mut self, input: HarnessInput) -> HarnessApplyResult {
        let mut candidate = self.clone();
        match candidate.apply_accepted(input) {
            Ok(transition) => {
                *self = candidate;
                HarnessApplyResult::Accepted {
                    transition: Box::new(transition),
                }
            }
            Err(rejection) => HarnessApplyResult::Rejected { rejection },
        }
    }

    // 导读 · 沿每一个可能返回错误的位置标记此时有没有提交回执。
    // 导读 · 判断失败后能否重用编号要看这里。
    fn apply_accepted(
        &mut self,
        input: HarnessInput,
    ) -> Result<SessionTransition, HarnessCommandRejection> {
        let state = &self.state;
        let prepared = self.delivery.prepare(input, |command| {
            crate::core::router::normalize_command(state, command);
        })?;
        let (receipt, command, determinism) = match prepared {
            PreparedInput::Replay(transition) => return Ok(transition),
            PreparedInput::Fresh {
                receipt,
                command,
                determinism,
            } => (receipt, command, determinism),
        };
        let command_type = command.command_type();

        let result = match command {
            HarnessCommand::CompletionModelInputResyncRequested { action_id } => {
                let action = self.current_completion_action(&action_id)?;
                let turn = self.state.turn_view().map_err(|error| {
                    core_rejection(error, "completion_model_input_resync_requested")
                })?;
                let settings = &self.state.config().settings;
                let source = ModelInputSource {
                    context: &self.state.context,
                    compaction: self.state.pending_compaction().map(|pending| {
                        CompactionInputSource {
                            action_id: pending.action_id(),
                            messages: pending.projection().model_messages(),
                        }
                    }),
                    image_delivery: settings.context.effective_image_delivery(),
                    tools: self.state.resolved_tools().top_level_tools(),
                    tool_catalog_revision: self.state.tool_catalog.revision,
                };
                return self.delivery.finish_resync(receipt, action, turn, source);
            }
            command => advance_in_place(&mut self.state, command, determinism),
        };
        match result {
            Ok(transition) => {
                let turn = self
                    .state
                    .turn_view()
                    .map_err(|error| invalid_command(error.detail()))?;
                let pending_action_ids = self
                    .state
                    .pending_actions()
                    .into_iter()
                    .map(|action| action.action_id().to_string())
                    .collect();
                let settings = &self.state.config().settings;
                let source = ModelInputSource {
                    context: &self.state.context,
                    compaction: self.state.pending_compaction().map(|pending| {
                        CompactionInputSource {
                            action_id: pending.action_id(),
                            messages: pending.projection().model_messages(),
                        }
                    }),
                    image_delivery: settings.context.effective_image_delivery(),
                    tools: self.state.resolved_tools().top_level_tools(),
                    tool_catalog_revision: self.state.tool_catalog.revision,
                };
                self.delivery
                    .finish(receipt, transition, pending_action_ids, turn, source)
            }
            Err(error) => Err(core_rejection(error, command_type)),
        }
    }

    // 导读 · 检查当前模型动作时，区分读取待办和启动新动作。
    fn current_completion_action(
        &self,
        received_action_id: &str,
    ) -> Result<Action, HarnessCommandRejection> {
        self.state
            .pending_completion(received_action_id)
            .map_err(|error| core_rejection(error, "completion_model_input_resync_requested"))
    }

    pub(crate) fn inspect(&self) -> Inspection {
        let StateInspection {
            has_pending_model_input,
            status,
            active_turn_id,
            last_turn_id,
            pending_actions,
            message_count,
            token_usage,
            context_tokens,
            turn_token_usage,
        } = self.state.inspection();
        Inspection {
            has_pending_model_input,
            protocol_version: STEP_PROTOCOL_VERSION,
            status,
            active_turn_id,
            last_turn_id,
            pending_actions,
            message_count,
            context_revision: self.state.context.revision(),
            tool_catalog_revision: self.state.tool_catalog.revision,
            last_input_id: self.delivery.last_input_id(),
            token_usage,
            context_tokens,
            turn_token_usage,
            instruction_keys: crate::core::features::instructions::live_runtime_keys(&self.state),
        }
    }

    pub(crate) fn checkpoint(&self) -> Result<Checkpoint, String> {
        Checkpoint::capture(&self.state)
    }

    /// Read-only: what the active Turn admitted that the model has not seen yet. See
    /// `HarnessState::pending_model_input`.
    pub(crate) fn pending_model_input(&self) -> Vec<Message> {
        self.state.pending_model_input()
    }
}

/// Renders a Core failure as a Session Protocol rejection.
///
/// Core owns state and action-correlation decisions. This interface adds the
/// wire command name and maps all other Core failures to `invalid_command`; a
/// refused configuration names its setting in `details.field`.
fn core_rejection(error: CoreError, command_type: &'static str) -> HarnessCommandRejection {
    match error {
        CoreError::QueueFull => HarnessCommandRejection::QueueFull,
        CoreError::InvalidState { state } => HarnessCommandRejection::InvalidState {
            command_type: command_type.to_string(),
            state,
        },
        CoreError::InvalidCorrelation {
            received_action_id,
            pending_action_ids,
        } => HarnessCommandRejection::InvalidCorrelation {
            received_action_id,
            pending_action_ids,
        },
        CoreError::OutputTypeMismatch => {
            coded_invalid_command(OUTPUT_TYPE_MISMATCH_CODE, error.detail())
        }
        CoreError::InvalidConfiguration { field, detail }
        | CoreError::ContextDoesNotFit { field, detail } => invalid_configuration(field, detail),
        CoreError::InvalidCommand { detail } | CoreError::Invariant { detail } => {
            invalid_command(detail)
        }
    }
}

#[cfg(test)]
mod tests;
````

</details>

<a id="node-3"></a>

## 3. 同一编号过关后还要校验什么

步骤号、回合号和动作号分别回答第几步、属于哪轮、完成哪件事。新步骤里塞入旧动作的结果，可能通过编号检查却无法通过关联检查。

实现 · [`harness/core/src/core/router.rs`](../../../harness/core/src/core/router.rs#L18-L315) · 第 18–315 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
// 导读 · 在命令分支中找出用户输入与动作结果。
// 导读 · 它们修改状态所需的前置条件不同。
pub(crate) fn reduce(
    state: &mut HarnessState,
    command: HarnessCommand,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    validate_correlation(state, &command)?;
    validate_image_sources(command.content_blocks())?;

    match command {
        HarnessCommand::ApprovalCompleted {
            action_id,
            outcome,
            reason,
        } => dispatch(
            state,
            TurnEvent::Approval {
                action_id,
                resolution: Ok(outcome),
                reason,
            },
            determinism,
        ),
        HarnessCommand::ApprovalFailed { action_id, reason } => dispatch(
            state,
            TurnEvent::Approval {
                action_id,
                resolution: Err(reason),
                reason: None,
            },
            determinism,
        ),
        HarnessCommand::AgentMessage {
            turn_id,
            message,
            mode,
        } => dispatch(
            state,
            TurnEvent::UserMessage {
                turn_id,
                content: crate::core::helpers::render_agent_message(
                    message,
                    &state.config().settings.prompts.agent_messages,
                    state
                        .config()
                        .settings
                        .tools
                        .subagents
                        .messages_resume_idle_children(),
                )?,
                mode,
                output_type: None,
            },
            determinism,
        ),
        HarnessCommand::UserMessage {
            turn_id,
            content,
            mode,
            output_type,
        } => dispatch(
            state,
            TurnEvent::UserMessage {
                turn_id,
                content,
                mode,
                output_type,
            },
            determinism,
        ),
        HarnessCommand::ContextMessage { content } => {
            dispatch(state, TurnEvent::ContextMessage { content }, determinism)
        }
        HarnessCommand::ContextInput {
            turn_id,
            mode,
            content,
        } => dispatch(
            state,
            TurnEvent::ContextInput {
                turn_id,
                mode,
                content,
            },
            determinism,
        ),
        HarnessCommand::InstructionsUpsert { key, content } => dispatch(
            state,
            TurnEvent::InstructionsUpsert { key, content },
            determinism,
        ),
        HarnessCommand::InstructionsDelete { key } => {
            dispatch(state, TurnEvent::InstructionsDelete { key }, determinism)
        }
        HarnessCommand::Notification { notification } => state.receive_notification(notification),
        HarnessCommand::Compact { extra_instructions } => dispatch(
            state,
            TurnEvent::ManualCompaction { extra_instructions },
            determinism,
        ),
        HarnessCommand::Reconfigure { changes } if state.pending_action_ids().is_empty() => {
            let update = configuration_update(changes).map_err(CoreError::invalid_command)?;
            crate::core::reconfigure_in_place(state, update)?;
            Ok(Outcome::quiet())
        }
        HarnessCommand::Reconfigure { .. } => Err(invalid_state(state)),
        HarnessCommand::CompletionModelInputResyncRequested { .. } => Err(CoreError::invariant(
            "model-input resynchronization must be handled by HarnessSession",
        )),
        HarnessCommand::Interrupt {
            expected_turn_id,
            reason,
        } => dispatch(
            state,
            TurnEvent::Interrupt {
                expected_turn_id,
                reason,
            },
            determinism,
        ),
        HarnessCommand::CompletionSucceeded { action_id, result } => dispatch(
            state,
            TurnEvent::Completion {
                action_id,
                result: Ok(result),
            },
            determinism,
        ),
        HarnessCommand::CompletionFailed { action_id, error } => dispatch(
            state,
            TurnEvent::Completion {
                action_id,
                result: Err(error),
            },
            determinism,
        ),
        HarnessCommand::HookCompleted { action_id, result } => dispatch(
            state,
            TurnEvent::Hook {
                action_id,
                result: Ok(result),
            },
            determinism,
        ),
        HarnessCommand::HookFailed { action_id, error } => dispatch(
            state,
            TurnEvent::Hook {
                action_id,
                result: Err(error),
            },
            determinism,
        ),
        HarnessCommand::ToolSucceeded {
            action_id,
            call_id,
            result,
            duration_ms,
        } => dispatch(
            state,
            TurnEvent::Tool {
                action_id,
                call_id,
                report: ReportedToolResult::Succeeded(result),
                reported_duration_ms: duration_ms,
            },
            determinism,
        ),
        HarnessCommand::ToolFailed {
            action_id,
            call_id,
            result,
            duration_ms,
        } => dispatch(
            state,
            TurnEvent::Tool {
                action_id,
                call_id,
                report: ReportedToolResult::Failed(result),
                reported_duration_ms: duration_ms,
            },
            determinism,
        ),
        HarnessCommand::FilesystemSucceeded { action_id, result } => dispatch(
            state,
            TurnEvent::Filesystem {
                action_id,
                result: Ok(result),
            },
            determinism,
        ),
        HarnessCommand::FilesystemFailed { action_id, error } => dispatch(
            state,
            TurnEvent::Filesystem {
                action_id,
                result: Err(error),
            },
            determinism,
        ),
        HarnessCommand::FailTurn {
            expected_turn_id,
            action_id,
            error,
        } => dispatch(
            state,
            TurnEvent::FailTurn {
                expected_turn_id,
                action_id,
                error,
            },
            determinism,
        ),
    }
}

/// Normalizes Core-owned runtime tool output before Step duplicate detection.
///
/// The normalized command is what the receipt stores, preserving the existing
/// rule that replaying an invalid successful result is equivalent to replaying
/// the Core-generated failure for that result.
// 导读 · 规范化发生在回执比较之前。
// 导读 · 排查同号冲突时用处理后的参数推理。
pub(crate) fn normalize_command(state: &HarnessState, command: &mut HarnessCommand) {
    let HarnessCommand::ToolSucceeded {
        action_id,
        call_id,
        result,
        duration_ms,
    } = command
    else {
        return;
    };
    let Some(name) = state
        .pending_actions()
        .into_iter()
        .find_map(|action| match action {
            Action::RuntimeBuiltinTool {
                effect_id, call, ..
            } if effect_id == *action_id => Some(call.name),
            Action::Completion { .. }
            | Action::Approval { .. }
            | Action::RuntimeBuiltinTool { .. }
            | Action::ProvidedTool { .. }
            | Action::Hook { .. }
            | Action::Filesystem { .. } => None,
        })
    else {
        return;
    };
    let Some(value) = result.structured_content() else {
        return;
    };
    if value.is_null() {
        return;
    }
    let Err(error) = state
        .resolved_tools()
        .validate_runtime_builtin_output(name, value)
    else {
        return;
    };
    *command = HarnessCommand::ToolFailed {
        action_id: action_id.clone(),
        call_id: call_id.clone(),
        result: ToolResult::Failure {
            content: Vec::new(),
            structured_content: StructuredContent::Absent,
            meta: None,
            error: ProtocolError {
                code: "runtime_builtin_output_schema_mismatch".to_string(),
                message: format!(
                    "Runtime built-in {} returned structured content that does not satisfy its Core-owned output schema: {error}",
                    name.as_str()
                ),
                retryable: false,
                details: Value::Null,
            },
        },
        duration_ms: *duration_ms,
    };
}

// 导读 · 新编号也可能携带旧动作的结果。
// 导读 · 关联检查防止上一轮的迟到响应完成这一轮。
fn validate_correlation(state: &HarnessState, command: &HarnessCommand) -> Result<(), CoreError> {
    let Some(received_action_id) = command.correlated_action_id() else {
        return Ok(());
    };
    let pending_action_ids = state.pending_action_ids();
    if pending_action_ids
        .iter()
        .any(|action_id| action_id == received_action_id)
    {
        return Ok(());
    }
    Err(CoreError::invalid_correlation(
        received_action_id,
        pending_action_ids,
    ))
}

fn invalid_state(state: &HarnessState) -> CoreError {
    CoreError::invalid_state(state.command_state())
}
````

</details>

<a id="node-4"></a>

## 4. 把恢复边界放进测试

在恢复点上有两种刚好相反的需要。编号要接着上次往后走，模型输入副本却需要从完整内容重新建立。把这两个测试并排读，可以避免把恢复理解成所有缓存都延续。

测试 · [`harness/core/src/core/session/tests.rs`](../../../harness/core/src/core/session/tests.rs#L1011-L1152) · 第 1011–1152 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
fn context_message(text: &str) -> HarnessCommand {
    HarnessCommand::ContextMessage {
        content: vec![ContentBlock::text(text)],
    }
}

// 导读 · 两步输入造出非空历史，避免初始游标恰好为零掩盖错误。
fn checkpoint_after_two_inputs(config: HarnessConfig) -> Checkpoint {
    let mut session = HarnessSession::create(config).unwrap();
    for input_id in 1..=2 {
        assert!(matches!(
            session.apply(input(input_id, context_message("background"))),
            HarnessApplyResult::Accepted { .. }
        ));
    }
    session.checkpoint().unwrap()
}

///
/// *Prepare*: A session accepted two inputs and produced a checkpoint the Runtime stored beside its own input cursor.
/// *Do*: Restore that checkpoint at the recorded cursor and send both a consumed ID and the next one.
/// *Assert*: The restored session reports the cursor, rejects what the Runtime already consumed, and continues the sequence.
///
#[test]
// 导读 · 对照恢复前后的期望编号。
// 导读 · 若实现从头计数，这组断言会失败。
fn restore_resumes_the_input_sequence_the_runtime_recorded() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());

    // Do
    let mut restored = HarnessSession::restore(config, checkpoint, 2).unwrap();
    let consumed = restored.apply(input(2, context_message("already accepted")));
    let next = restored.apply(input(3, context_message("resumed")));

    // Assert
    assert!(matches!(
        consumed,
        HarnessApplyResult::Rejected {
            rejection: HarnessCommandRejection::StaleInput {
                received_input_id: 2,
                last_accepted_input_id: 2,
            },
        }
    ));
    assert!(matches!(next, HarnessApplyResult::Accepted { .. }));
    assert_eq!(restored.inspect().last_input_id, 3);
}

///
/// *Prepare*: A checkpoint is restored at a cursor a previous resident session reached.
/// *Do*: Take the first turn of the resumed session.
/// *Assert*: The completion carries a full model-input replacement, because the checkpoint restores no delivery caches.
///
#[test]
// 导读 · 看首次模型输入更新采用哪种形式。
// 导读 · 新接收者不能凭空应用依赖旧副本的增量。
fn a_resumed_session_still_opens_with_a_full_model_input_replacement() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());
    let mut restored = HarnessSession::restore(config, checkpoint, 2).unwrap();

    // Do
    let result = restored.apply(input(
        3,
        HarnessCommand::UserMessage {
            turn_id: "turn-resumed".to_string(),
            content: vec![ContentBlock::text("carry on")],
            mode: UserMessageMode::Queue,
            output_type: None,
        },
    ));

    // Assert
    let HarnessApplyResult::Accepted { transition } = result else {
        panic!("expected the resumed input to be accepted, got {result:?}")
    };
    let HarnessNextAction::Actions { directives } = &transition.next else {
        panic!("expected the turn to dispatch a completion")
    };
    let [
        HarnessActionDirective::Dispatch {
            action: Action::Completion { model_input, .. },
        },
    ] = directives.as_slice()
    else {
        panic!("expected a single dispatched completion, got {directives:?}")
    };
    assert!(matches!(
        model_input.messages,
        ModelMessageUpdate::Replace { .. }
    ));
    assert!(matches!(
        model_input.tool_catalog,
        ModelToolCatalogUpdate::Replace { .. }
    ));
}

///
/// *Prepare*: A checkpoint and a resumed cursor one past the largest ID the wire can carry.
/// *Do*: Restore the checkpoint at that cursor.
/// *Assert*: The restore fails rather than seating a session whose next ID cannot round-trip through JSON.
///
#[test]
// 导读 · 越界游标在恢复时就有问题。
fn restore_rejects_a_resumed_input_id_outside_the_json_safe_range() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());

    // Do
    let result = HarnessSession::restore(config, checkpoint, 9_007_199_254_740_992);

    // Assert
    let Err(error) = result else {
        panic!("expected the restore to reject a cursor outside the JSON safe range")
    };
    assert_eq!(error, "resumed input ID must be a JSON safe integer");
}

///
/// *Prepare*: A session resumed at the largest input ID the wire can carry.
/// *Do*: Send the input that would follow it.
/// *Assert*: The sequence reports itself exhausted instead of advancing past a JSON safe integer.
///
#[test]
// 导读 · 恰在上界又是另一种情况，游标能表示，但下一步没有可用的编号。
fn a_session_resumed_at_the_json_safe_limit_reports_an_exhausted_sequence() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());
    let mut restored = HarnessSession::restore(config, checkpoint, 9_007_199_254_740_991).unwrap();
    let mut overflowing = input(1, context_message("one too many"));
    overflowing.input_id = 9_007_199_254_740_992;

    // Do
    let result = restored.apply(overflowing);

    // Assert
    let HarnessApplyResult::Rejected {
        rejection: HarnessCommandRejection::InvalidCommand { error },
    } = result
    else {
        panic!("expected an invalid-command rejection, got {result:?}")
    };
    assert_eq!(error.message, "input ID sequence is exhausted");
}
````

</details>

## 回到案例

恢复后的 42 已经被占用，但驻留回执没有跟着恢复。此时应查 Runtime 的持久记录。直接换成 43 重做写入，有重复产生副作用的风险。

[回到第 06 章](../06-core-state.md)
