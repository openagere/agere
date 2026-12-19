# 03 源码精读 · 把“改好了”拆成四份可核对的证据

[返回本章案例](../03-overview.md) · [全书目录](../README.md)

给这次调用取个纸面编号 W。沿候选回答找到 W，沿批次检查是否产生执行动作，再按 W 找回结果。随后从同一路径独立读取文件，比较完整差异。若还要证明模型知道新值，再检查下一次请求里携带了什么。

1. [回答里有没有待执行的调用](#node-1)
2. [启动记录为何先于实际执行](#node-2)
3. [先用没有工具的回答校准判断](#node-3)
4. [如果回给模型的内容被改写](#node-4)

<a id="node-1"></a>

## 1. 回答里有没有待执行的调用

如果模型把“已完成”与一个真实工具调用写在同一条消息里，决定去向的是解析后的调用列表。顺着 Complete 与 ToolBatch 两条返回路径读，才能判断助手此刻还欠用户什么结果。

实现 · [`harness/core/src/core/turn/completion/candidate.rs`](../../../harness/core/src/core/turn/completion/candidate.rs#L365-L720) · 第 365–720 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
fn resolve_rejection(
    context: &CandidateContext<'_>,
    action_id: String,
    reason: Vec<ContentBlock>,
) -> Result<CompletionResolution, CoreError> {
    let reason = content_blocks_to_text(&reason, "completion rejection reason")?;
    Ok(CompletionResolution::Finish(CompletionFinish::Rejected {
        action_id,
        next_iteration: context.turn.iterations + 1,
        reason,
    }))
}

// 导读 · 下一轮计数先接受上限检查。
// 导读 · 刚好用完最后一次机会和已经超额走不同分支。
fn resolve_accepted(
    context: &CandidateContext<'_>,
    action_id: String,
    candidate: CompletionCandidate,
) -> Result<CompletionResolution, CoreError> {
    let next_iteration = context.turn.iterations + 1;
    if context
        .turn
        .max_iterations
        .is_some_and(|max_iterations| next_iteration > max_iterations)
    {
        return Err(CoreError::invalid_command(
            "maximum completion iterations exceeded",
        ));
    }
    let context_tokens = candidate.usage.as_ref().map(|usage| usage.total_tokens);
    let input_tokens = candidate.usage.as_ref().map(|usage| usage.input_tokens);
    // 导读 · 从消息里取出所有调用。
    // 导读 · 即使正文写着完成，只要列表非空，就还需要进入工具批次。
    let message = Message::assistant(candidate.message.content.clone());
    message.validate()?;
    let tool_calls = candidate.message.tool_calls();
    // The final iteration's tool call runs like any other. The turn stops after
    // the tool result lands, when the loop would otherwise start a completion it
    // has no budget for (see `apply_tool_batch_transition`), so the pending tool
    // is never stranded and the user is never left waiting on a silent turn.
    let continuation = if tool_calls.is_empty() {
        AcceptedCompletionContinuation::Complete {
            output: candidate.message.content_blocks(),
            stop_reason: (candidate.finish_reason == CompletionFinishReason::Length)
                .then_some(TurnStopReason::OutputLimit),
        }
    } else {
        AcceptedCompletionContinuation::ToolBatch(Box::new(start_tool_batch(
            context.tools,
            tool_calls,
            context.determinism,
        )?))
    };
    Ok(CompletionResolution::Accept(AcceptedCompletion {
        action_id,
        next_iteration,
        context_tokens,
        input_tokens,
        usage: candidate.usage.clone().map(Box::new),
        message: StoredMessage::visible(message),
        candidate,
        continuation,
    }))
}

// 导读 · 计算出候选结果后再追踪它如何改变回合。
// 导读 · 把存下来的消息与接下来要做的动作分栏记录。
fn apply_acceptance(
    candidate: &mut CompletionCandidate,
    acceptance: AgentCompletionAcceptance,
) -> Result<(), CoreError> {
    if let AgentCompletionAcceptance::ReplaceAssistantContent { content } = acceptance {
        validate_non_empty_content(&content, "replacement assistant content")?;
        candidate.message.replace_content(content);
        // The next Hook or the commit receives the replaced candidate, so it
        // must already be a valid assistant message.
        validate_assistant_parts(&candidate.message.content)?;
    }
    Ok(())
}

pub(in crate::core::turn) fn parse_completion_result(
    result: CompletionResult,
) -> Result<CompletionCandidate, CoreError> {
    validate_token_usage(Some(&result.usage)).map_err(CoreError::invalid_command)?;
    if result.parts.is_empty() {
        return Err(CoreError::invalid_command(
            "completion result must contain at least one part",
        ));
    }

    let mut tool_call_ids = BTreeSet::new();
    let mut parts = Vec::with_capacity(result.parts.len());
    for part in result.parts {
        let part = match part {
            CompletionResultPart::Content(block) => AssistantPart::Content(block),
            CompletionResultPart::Semantic(CompletionResultSemanticPart::Reasoning {
                content,
                meta,
            }) => {
                if content.is_empty() {
                    return Err(CoreError::invalid_command(
                        "completion reasoning must contain at least one item",
                    ));
                }
                AssistantPart::Semantic(AssistantSemanticPart::Reasoning { content, meta })
            }
            CompletionResultPart::Semantic(CompletionResultSemanticPart::ToolCall {
                id,
                name,
                arguments_json,
                meta,
            }) => {
                if id.trim().is_empty() || name.trim().is_empty() {
                    return Err(CoreError::invalid_command(
                        "tool call IDs and names must not be empty",
                    ));
                }
                if !tool_call_ids.insert(id.clone()) {
                    return Err(CoreError::invalid_command(format!(
                        "duplicate tool call ID {id:?}"
                    )));
                }
                let arguments = match serde_json::from_str(&arguments_json) {
                    // Some providers stream a call to a tool without parameters
                    // as empty arguments. Store `{}` so the call runs and is
                    // replayed as valid JSON to any provider.
                    Err(_) if arguments_json.trim().is_empty() => ToolArguments::Json {
                        raw: "{}".to_string(),
                        value: serde_json::json!({}),
                    },
                    Ok(value) => ToolArguments::Json {
                        raw: arguments_json,
                        value,
                    },
                    Err(error) => ToolArguments::InvalidJson {
                        raw: arguments_json,
                        error: error.to_string(),
                    },
                };
                AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                    id,
                    name,
                    arguments,
                    meta,
                })
            }
        };
        parts.push(part);
    }

    let message = CandidateMessage {
        role: AssistantRole::Assistant,
        content: parts,
    };
    validate_assistant_parts(&message.content)?;
    let has_tool_call = !message.tool_calls().is_empty();
    match result.finish_reason {
        CompletionFinishReason::ToolCall if !has_tool_call => {
            return Err(CoreError::invalid_command(
                "tool_call finish requires at least one tool call",
            ));
        }
        CompletionFinishReason::ToolCall => {}
        // The output limit can stop a completion while it writes a tool call.
        CompletionFinishReason::Length => {}
        _ if has_tool_call => {
            return Err(CoreError::invalid_command(
                "only tool_call finish may contain a tool call",
            ));
        }
        _ => {}
    }

    Ok(CompletionCandidate {
        message,
        finish_reason: result.finish_reason,
        usage: Some(result.usage),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::testing::*;

    fn text_result(text: &str) -> CompletionResult {
        CompletionResult {
            parts: vec![CompletionResultPart::Content(ContentBlock::text(text))],
            finish_reason: CompletionFinishReason::Stop,
            usage: test_usage(),
        }
    }

    #[test]
    // 导读 · 重试场景刻意检查被退回的草稿有没有留在历史里。
    // 导读 · 看见过流式文本不足以证明它已提交。
    fn completion_retry_appends_feedback_without_storing_the_rejected_draft() {
        let step = advance_llm_retry(started(), "add evidence").unwrap();

        let Some(Action::Completion {
            iteration,
            model_input:
                ModelInputUpdate {
                    messages: ModelMessageUpdate::Replace { messages, .. },
                    ..
                },
            ..
        }) = step.effect
        else {
            panic!("expected a completion effect");
        };
        assert_eq!(iteration, 1);
        assert_eq!(iterations(&step.state), 1);
        assert_eq!(
            messages,
            step.state
                .context
                .messages()
                .iter()
                .map(|stored| stored.message.clone())
                .collect::<Vec<_>>()
        );
        assert_eq!(message_role(messages.last().unwrap()), Role::User);
        assert_eq!(message_text(messages.last().unwrap()), "add evidence");
        assert!(
            !messages
                .iter()
                .any(|message| message_text(message) == "rejected draft")
        );
    }

    #[test]
    fn completion_rejection_stores_only_the_rejection_state() {
        let mut state = started();
        edit_config(&mut state, |config| {
            add_always_hook(config, HookPoint::PostLlmCall)
        });
        let messages = state.context.messages().to_vec();
        let action_id = awaiting_action_id(&state);
        let state = advance(
            state,
            HarnessCommand::CompletionSucceeded {
                action_id: action_id.clone(),
                result: text_result("draft"),
            },
        )
        .unwrap()
        .state;
        let hook_action_id = awaiting_action_id(&state);
        let step = advance(
            state,
            HarnessCommand::HookCompleted {
                action_id: hook_action_id,
                result: HookResult::PostLlmCall(CompletionHookOutput::Reject {
                    reason: vec![ContentBlock::text("unsafe")],
                }),
            },
        )
        .unwrap();

        assert_eq!(step.effect, None);
        assert_eq!(step.effects, Vec::new());
        // The rejected draft is not committed: context is untouched, and the turn
        // ends carrying only why it declined.
        assert_eq!(step.state.context.messages(), messages);
        assert_eq!(step.output(), Some(vec![ContentBlock::text("unsafe")]));
        assert_eq!(
            turn_outcome(&step.state),
            Some(&TurnOutcome::Rejected {
                reason: "unsafe".to_string()
            })
        );
    }

    #[test]
    fn completion_retry_rejects_the_final_iteration_transactionally() {
        let mut config = config();
        config.settings.turn.max_iterations = Some(1);
        let mut state = started_with(config);
        edit_config(&mut state, |config| {
            add_always_hook(config, HookPoint::PostLlmCall)
        });
        let action_id = awaiting_action_id(&state);
        state = advance(
            state,
            HarnessCommand::CompletionSucceeded {
                action_id: action_id.clone(),
                result: text_result("draft"),
            },
        )
        .unwrap()
        .state;
        let before = state.clone();
        let hook_action_id = awaiting_action_id(&state);
        let error = advance_in_place(
            &mut state,
            HarnessCommand::HookCompleted {
                action_id: hook_action_id,
                result: HookResult::PostLlmCall(CompletionHookOutput::Retry {
                    feedback: vec![ContentBlock::text("try again".to_string())],
                }),
            },
            test_determinism(),
        )
        .unwrap_err();

        assert_eq!(
            error.detail(),
            "completion retry would exceed the maximum completion iterations"
        );
        assert_eq!(state, before);
    }

    #[test]
    // 导读 · 最后一轮仍能派发工具。
    // 导读 · 工具完成后可能没有预算再生成一句总结。
    fn final_iteration_tool_call_dispatches_the_tool() {
        let mut config = config();
        config.settings.turn.max_iterations = Some(1);
        let state = advance(
            initial_state(config).unwrap(),
            user_message("work", UserMessageMode::Queue),
        )
        .unwrap()
        .state;

        let step = advance_llm(
            state,
            assistant_tool("read_file", json!({"path": "notes.txt"})),
        );

        // The final iteration's tool call runs like any other rather than being
        // rejected: the turn is still active with a tool Action to dispatch.
        assert!(step.effect.is_some());
        assert_eq!(turn_outcome(&step.state), None);
        assert_eq!(iterations(&step.state), 1);
        assert_eq!(
            message_role(&step.state.context.messages().last().unwrap().message),
            Role::Assistant
        );
    }

    #[test]
    fn exceeded_iteration_limit_completes_with_rejection() {
        let mut config = config();
        config.settings.turn.max_iterations = Some(1);
        let mut state = started_with(config);
        state.require_active_mut().unwrap().iterations = 1;

        let before = state.clone();
        let action_id = awaiting_action_id(&state);
        let error = advance(
            state,
            HarnessCommand::CompletionSucceeded {
                action_id,
                result: text_result("too late"),
            },
        )
        .unwrap_err();

        assert_eq!(error.detail(), "maximum completion iterations exceeded");
        assert_eq!(iterations(&before), 1);
    }
}
````

</details>

<a id="node-2"></a>

## 2. 启动记录为何先于实际执行

给批次放入 wait 和另一项调用。两者都有启动观察，但 wait 会就地得到错误。用这个例子把 observations、effects 和 executions 三列拆开，便能看出事件数量为何不能当作执行次数。

实现 · [`harness/core/src/core/tools/execution/batch.rs`](../../../harness/core/src/core/tools/execution/batch.rs#L40-L412) · 第 40–412 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
pub(crate) enum ToolBatchResolution {
    AwaitingActions {
        batch: ToolBatch,
        actions: Vec<Action>,
    },
    ContinueTurn {
        messages: Vec<Message>,
    },
}

pub(crate) struct ToolBatchTransition {
    pub(crate) resolution: ToolBatchResolution,
    pub(crate) observations: Vec<Observation>,
    pub(crate) program_calls: Vec<ProgramCalls>,
}

// 导读 · 先为整批调用构造启动观察，再逐个决定如何处理。
// 导读 · 读日志时要继续找对应效果。
pub(crate) fn start_tool_batch(
    tools: ToolContext<'_>,
    calls: Vec<ToolCall>,
    determinism: DeterminismContext,
) -> Result<ToolBatchTransition, CoreError> {
    let mut executions = Vec::with_capacity(calls.len());
    let mut effects = Vec::new();
    let mut observations = calls
        .iter()
        .map(|call| {
            let executed_by_core = core_tool(tools, call).is_some();
            tool_execution_started(tools.turn_id, &call.id, executed_by_core)
        })
        .collect::<Vec<_>>();
    // 导读 · 把 wait 和别的调用塞进一批，会在这里形成无效调用结果。
    // 导读 · 这个反例无需等待任何外部进程。
    let mixed_batch = calls.len() > 1;
    let mut program_calls = Vec::new();
    for call in calls {
        let (execution, mut call_effects, call_observations) = if mixed_batch && call.name == "wait"
        {
            completed_execution(
                tools.turn_id,
                call,
                invalid_tool_call_result("Call wait alone.".to_string()),
                Vec::new(),
            )
        } else {
            let earlier = if core_tool(tools, &call) == Some(CoreTool::Program) {
                earlier_siblings(tools, &executions, &program_calls)
            } else {
                Vec::new()
            };
            start_tool_execution(tools, call, determinism, &earlier, &mut program_calls)?
        };
        executions.push(execution);
        effects.append(&mut call_effects);
        observations.extend(call_observations);
    }
    Ok(ToolBatchTransition {
        resolution: resolve_tool_batch(ToolBatch { executions }, effects),
        observations,
        program_calls,
    })
}

/// What the model sees for arguments that are not JSON: the parse error, what
/// Core expects instead, and, when the arguments simply stop, the likely cause.
// 导读 · 区分无法解析的参数和解析后不符合工具约束的参数，二者需要不同修复。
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

// 导读 · 顺着每个提前返回点看有没有产生外部动作。
// 导读 · 一个批次可以同时容纳成功和失败。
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
    let core_tool = core_tool(tools, &call);
    if core_tool == Some(CoreTool::ToolDiscovery)
        && let Some(result) = tool_discovery::dispatch(&call, |request| tools.search(request))
    {
        let observations = result
            .summary
            .map(|summary| Observation::ToolDiscoveryFinished {
                turn_id: tools.turn_id.to_string(),
                call_id: call.id.clone(),
                summary,
            })
            .into_iter()
            .collect();
        return Ok(completed_execution(
            tools.turn_id,
            call,
            result.result,
            observations,
        ));
    }
    let mut accepted_results = Vec::new();
    if core_tool == Some(CoreTool::Program)
        && let Some(result) = tools.with_program_context_after(earlier_siblings, |context| {
            dispatch_program(context, &call, determinism, &mut accepted_results)
        })
    {
        let (outcome, effects) = result?;
        let mut observations = accepted_program_results(tools.turn_id, accepted_results);
        return match outcome {
            ProgramOutcome::Pending(execution) => Ok((
                ToolExecution {
                    call,
                    state: ToolExecutionState::ProgramPending { execution },
                },
                effects,
                observations,
            )),
            ProgramOutcome::Completed(completed) => {
                if !effects.is_empty() {
                    return Err(CoreError::invariant(
                        "completed program execution produced pending actions",
                    ));
                }
                program_calls.extend(completed.calls.clone());
                let finalized = finalize_top_level_result(
                    tools,
                    &call,
                    LargeOutputSource::RunTypescript,
                    *completed,
                )?;
                observations.extend(finalized.observations);
                Ok((
                    ToolExecution {
                        call,
                        state: finalized.state,
                    },
                    finalized.actions,
                    observations,
                ))
            }
        };
    }
    let mut pending = match direct_tool_execution_from_resolved_tools(tools, &call, determinism) {
        Ok(pending) => pending,
        Err(error) => {
            return Ok(completed_execution(
                tools.turn_id,
                call,
                invalid_tool_call_result(error.detail().to_string()),
                Vec::new(),
            ));
        }
    };
    if matches!(pending.stage, ExternalCallStage::Pending { .. }) {
        match tools.admit(&pending.call) {
            Admission::Run => {}
            Admission::Deny(result) => {
                let completed = completed_top_level_result(
                    tools,
                    &call,
                    LargeOutputSource::Direct {
                        call: pending.call,
                        duration_ms: None,
                    },
                    result,
                );
                return Ok((
                    ToolExecution {
                        call,
                        state: completed.state,
                    },
                    completed.actions,
                    completed.observations,
                ));
            }
            Admission::Ask(grant_key) => {
                pending = PendingExternalCall::awaiting_approval(
                    pending.call,
                    grant_key,
                    ApprovalName::Direct,
                );
            }
        }
    }
    let action = pending.action(tools.turn_id);
    Ok((
        ToolExecution {
            call,
            state: ToolExecutionState::Direct(pending),
        },
        vec![action],
        Vec::new(),
    ))
}

/// The reply's calls before a program, `None` where one ends the identical-failure run.
// 导读 · 同批中先出现的调用会影响程序能引用什么。
// 导读 · 排列顺序与实际完成顺序需要分别记录。
fn earlier_siblings(
    tools: ToolContext<'_>,
    executions: &[ToolExecution],
    finished_now: &[ProgramCalls],
) -> Vec<Option<ProgramCalls>> {
    if !tools.counts_repeated_failures() {
        return Vec::new();
    }
    executions
        .iter()
        .map(|execution| {
            if core_tool(tools, &execution.call) != Some(CoreTool::Program) {
                return None;
            }
            match &execution.state {
                ToolExecutionState::ProgramPending { execution: program } => tools
                    .with_program_context(|context| {
                        running_program_calls(context, &execution.call.id, program)
                    }),
                _ => finished_now
                    .iter()
                    .rev()
                    .find(|calls| calls.call_id == execution.call.id)
                    .cloned()
                    .or_else(|| tools.stored_program_calls(&execution.call.id)),
            }
        })
        .collect()
}

fn advance_program(
    tools: ToolContext<'_>,
    execution: &mut ToolExecution,
    input: ProgramInput,
    determinism: DeterminismContext,
    actions: &mut Vec<Action>,
    observations: &mut Vec<Observation>,
    earlier_siblings: &[Option<ProgramCalls>],
) -> Result<Option<ProgramCalls>, CoreError> {
    let parent_call = execution.call.clone();
    let ProgramTransition {
        advance,
        accepted_results,
        warning,
    } = {
        let ToolExecutionState::ProgramPending { execution: program } = &mut execution.state else {
            return Err(CoreError::invariant(
                "program advance requires a pending program execution",
            ));
        };
        tools.with_program_context_after(earlier_siblings, |context| {
            program.advance(context, &parent_call, input, determinism)
        })?
    };
    observations.extend(warning);
    observations.extend(accepted_program_results(tools.turn_id, accepted_results));
    match advance {
        ProgramAdvance::Pending {
            actions: next_actions,
        } => {
            actions.extend(next_actions);
            Ok(None)
        }
        ProgramAdvance::Completed { completed } => {
            let calls = completed.calls.clone();
            let finalized = finalize_top_level_result(
                tools,
                &parent_call,
                LargeOutputSource::RunTypescript,
                *completed,
            )?;
            execution.state = finalized.state;
            actions.extend(finalized.actions);
            observations.extend(finalized.observations);
            Ok(calls)
        }
    }
}

struct FinalizedTopLevelResult {
    state: ToolExecutionState,
    actions: Vec<Action>,
    observations: Vec<Observation>,
}

fn finalize_top_level_result(
    tools: ToolContext<'_>,
    model_call: &ToolCall,
    source: LargeOutputSource,
    completed: CompletedProgramResult,
) -> Result<FinalizedTopLevelResult, CoreError> {
    finalize_tool_result(tools, model_call, source, completed.result, false)
}

/// `error_in_front`: the model reads the result's error in front of its
/// blocks, as for a failure without content that post-tool-call hooks added
/// blocks to. Only while large-output handling leaves that error as it is: a
/// result it replaced with a receipt, inline or in a file, already says why,
/// and showing the error's output again would undo the limit.
// 导读 · 结果进入收尾时仍可能经过钩子。
// 导读 · 比较原始返回和后续交付的内容。
fn finalize_tool_result(
    tools: ToolContext<'_>,
    model_call: &ToolCall,
    source: LargeOutputSource,
    result: ToolResult,
    error_in_front: bool,
) -> Result<FinalizedTopLevelResult, CoreError> {
    // A file read already returns a bounded page and names the offset to read
    // on from; saving that page to another file would only add a detour.
    let excluded = matches!(
        &source,
        LargeOutputSource::Direct { call, .. }
            if call.call.is_skill_read() || call.call.is_file_read()
    );
    let kept_error = match &result {
        ToolResult::Failure { error, .. } if error_in_front => Some(error.clone()),
        _ => None,
    };
    let evaluated = (!excluded)
        .then(|| {
            evaluate_result(
                tools.large_output_policy(),
                &model_call.name,
                &model_call.id,
                result.clone(),
            )
        })
        .transpose()?
        .flatten();
    let Some(evaluated) = evaluated else {
        let error = error_kept_in_front(&result, kept_error.as_ref());
        let mut completed = completed_top_level_result(tools, model_call, source, result);
        put_error_in_front(&mut completed.state, error);
        return Ok(completed);
    };
    let observation = Observation::LargeOutputSerialized {
        turn_id: tools.turn_id.to_string(),
        call_id: model_call.id.clone(),
        tool_name: model_call.name.clone(),
        serialized_char_count: evaluated.serialized_char_count,
    };
    match evaluated.disposition {
        ResultDisposition::Inline(result) => {
            let error = error_kept_in_front(&result, kept_error.as_ref());
            let mut completed = completed_top_level_result(tools, model_call, source, result);
            put_error_in_front(&mut completed.state, error);
            completed.observations.insert(0, observation);
            Ok(completed)
        }
        ResultDisposition::Write(pending) => {
            let origin = match source {
                LargeOutputSource::Direct { .. } => "direct",
                LargeOutputSource::RunTypescript => "run_typescript",
            };
            let action_id = action_id::filesystem("write", origin, &model_call.id);
            let action = Action::filesystem_write(
                action_id.clone(),
                tools.turn_id,
                pending.relative_path().to_string(),
                pending.serialized().to_string(),
            );
            Ok(FinalizedTopLevelResult {
                state: ToolExecutionState::AwaitingLargeOutputWrite {
                    action_id,
                    source,
                    pending,
                },
                actions: vec![action],
                observations: vec![observation],
            })
        }
    }
}
````

</details>

<a id="node-3"></a>

## 3. 先用没有工具的回答校准判断

先在无工具样例里找到正常回合结束的位置，再查第二个样例多出的程序提交。测试用固定答案消除了模型随机性，适合验证先后关系。

测试 · [`harness/core/src/tests/acceptance_scenarios/completion_and_tools.rs`](../../../harness/core/src/tests/acceptance_scenarios/completion_and_tools.rs#L1-L56) · 第 1–56 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use super::*;
use crate::core::{BackgroundProcessMode, BashDescriptions, CommandEnvironment};

///
/// *Prepare*: A fresh Core session receives one user message without configured hooks.
/// *Do*: Resolve the single model action with a text completion.
/// *Assert*: Runtime sees the turn start, the assistant message commit, and the completed turn with no tools or retained actions.
///
#[test]
// 导读 · 纯文字路径提供零调用基线。
// 导读 · 观察回合结束时缺少哪些工具事件。
fn plain_completion_ends_one_turn_without_tools() {
    // Prepare
    let turn_id = "turn-plain-completion";
    let mut runtime = SynchronousRuntime::new(config());
    let completion_action = runtime.start_turn(turn_id, "summarize the repository");

    // Do
    runtime.finish_turn_with_text(turn_id, &completion_action, "repository summarized");

    // Assert
    assert_eq!(completion_action["type"], "llm_call");
    assert_eq!(completion_action["iteration"], 0);
}

///
/// *Prepare*: A completion contains only a private program call.
/// *Do*: Accept the completion through the Step Protocol and finish the next model call.
/// *Assert*: The completion commits its candidate with the Action identity before its tool lifecycle.
///
#[test]
// 导读 · 加入私有程序调用后检查提交与工具生命周期的先后。
// 导读 · 这个测试验证顺序，无法证明某个文件存在。
fn private_program_completion_commits_before_its_tool_lifecycle() {
    // Prepare
    let turn_id = "turn-private-program-completion";
    let mut runtime = SynchronousRuntime::new(config());
    let completion = runtime.start_turn(turn_id, "calculate privately");
    let source = "async function main() { return 42; }";

    // Do
    let next = runtime
        .apply(
            run_typescript_completion(action_id(&completion), "program", source),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_program_committed(
                    turn_id,
                    &completion,
                    "program",
                    source,
                ))
                .observe(core_tool_execution_started(turn_id, "program"))
                .observe_tool_execution_finished("program", run_typescript_success(json!(42))),
        )
        .only_action();

    // Assert
    runtime.finish_turn_with_text(turn_id, &next, "42");
}
````

</details>

<a id="node-4"></a>

## 4. 如果回给模型的内容被改写

假设结构化结果仍是 2，文本却被钩子写成 3。人读文字、程序取字段，就可能各自给出不同答案。看各个测试保留了哪一份内容、何时警告，最后才决定应该修哪个消费者。

测试 · [`harness/core/src/tests/acceptance_scenarios/post_tool_results.rs`](../../../harness/core/src/tests/acceptance_scenarios/post_tool_results.rs#L1-L325) · 第 1–325 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use super::*;
use crate::core::{ProvidedToolDefinition, ProvidedToolExposure, ToolGroupDefinition};

/// *Prepare*: A post-tool hook is bound, and a direct MCP-style call returns its value as JSON text and as structured content.
/// *Do*: The Runtime restarts from a checkpoint while the hook runs; the hook rewrites the text and returns the original structured content unchanged.
/// *Assert*: Core warns that the two views disagree and commits the result exactly as the hook returned it.
#[test]
// 导读 · 先只动文本。
// 导读 · 对照警告和最终保留的内容，判断消费者拿到哪个版本。
fn post_tool_hook_content_only_rewrite_is_kept_and_warns() {
    // Prepare
    let turn_id = "turn-redact-direct";
    let call_id = "lookup";
    let mut runtime = SynchronousRuntime::new(customer_config(&["redact"]));
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = mcp_result(json!({"ssn": "123-45-6789", "name": "Ada"}));
    let post_hook = runtime
        .apply(
            tool_succeeded(&lookup, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["redact"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    runtime.restart_from_checkpoint();
    let hooked_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": r#"{"ssn":"***","name":"Ada"}"#}],
        "structured_content": raw_result["structured_content"],
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": hooked_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(inconsistent_result_warning(turn_id, call_id, &["redact"]))
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, hooked_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, hooked_result)),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &final_completion,
        "replace",
        &[
            model_system(),
            model_user_text("look up the customer"),
            model_assistant_tool_calls(&calls),
            model_tool_text(call_id, "get_customer", r#"{"ssn":"***","name":"Ada"}"#),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &final_completion, "redacted");
}

/// *Prepare*: A post-tool hook is bound, and a direct MCP-style call returns its value as JSON text and as structured content.
/// *Do*: The hook appends a note as a new text block and keeps the JSON text and the structured content.
/// *Assert*: Core commits the result as returned, with no warning.
#[test]
// 导读 · 在 JSON 文本后面附上说明，和直接改动原值做对照，观察告警条件。
fn post_tool_hook_note_after_the_json_text_gets_no_warning() {
    // Prepare
    let turn_id = "turn-note-direct";
    let call_id = "lookup";
    let mut runtime = SynchronousRuntime::new(customer_config(&["note"]));
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = mcp_result(json!({"name": "Ada"}));
    let post_hook = runtime
        .apply(
            tool_succeeded(&lookup, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["note"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    let noted_result = json!({
        "type": "success",
        "content": [
            raw_result["content"][0],
            {"type": "text", "text": "The customer asked for no calls."},
        ],
        "structured_content": raw_result["structured_content"],
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": noted_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, noted_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, noted_result)),
        )
        .only_action();

    // Assert
    runtime.finish_turn_with_text(turn_id, &final_completion, "noted");
}

/// *Prepare*: Two post-tool hooks are bound, and a direct MCP-style call returns its value as JSON text and as structured content.
/// *Do*: The hooks change the structured content and keep the old JSON text.
/// *Assert*: Core warns, naming both bindings, and commits the result as returned.
#[test]
// 导读 · 反过来只动结构化数据。
// 导读 · 跟踪依赖这个结果的绑定，找出为什么一处不一致会影响多个读者。
fn post_tool_hook_structured_only_rewrite_warns_and_names_every_binding() {
    // Prepare
    let turn_id = "turn-rewrite-structured";
    let call_id = "lookup";
    let mut runtime = SynchronousRuntime::new(customer_config(&["mask", "audit"]));
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = mcp_result(json!({"ssn": "123-45-6789"}));
    let post_hook = runtime
        .apply(
            tool_succeeded(&lookup, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["mask", "audit"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    let hooked_result = json!({
        "type": "success",
        "content": raw_result["content"],
        "structured_content": {"ssn": "***"},
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": hooked_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(inconsistent_result_warning(
                    turn_id,
                    call_id,
                    &["mask", "audit"],
                ))
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, hooked_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, hooked_result)),
        )
        .only_action();

    // Assert
    runtime.finish_turn_with_text(turn_id, &final_completion, "looked up");
}

/// *Prepare*: A post-tool hook is bound, and a program looks up two customers whose MCP-style results hold JSON text and structured content.
/// *Do*: The hook rewrites only the text of the first result, and both the text and the structured content of the second.
/// *Assert*: Core warns only for the first result, and the program reads each structured content as the hook returned it.
#[test]
fn post_tool_hook_results_reach_the_program_as_returned() {
    // Prepare
    let turn_id = "turn-redact-program";
    let call_id = "program";
    let source = r#"async function main() {
      const first = await tools.crm.get_customer({ id: 1 });
      const second = await tools.crm.get_customer({ id: 2 });
      return [first, second];
    }"#;
    let mut runtime = SynchronousRuntime::new(customer_config(&["redact"]));
    let completion = runtime.start_turn(turn_id, "look up both customers");
    let first_lookup = runtime
        .apply(
            run_typescript_completion(action_id(&completion), call_id, source),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 1})))
                .observe(assistant_program_committed(
                    turn_id,
                    &completion,
                    call_id,
                    source,
                ))
                .observe(core_tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let first_raw = mcp_result(json!({"ssn": "111-11-1111"}));
    let first_hook = runtime
        .apply(
            tool_succeeded(&first_lookup, &first_raw),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["redact"],
                json!({
                    "tool_call": {"call_id": first_lookup["call_id"], "call": first_lookup["call"]},
                    "tool_result": first_raw,
                }),
            )),
        )
        .only_action();
    let first_hooked = json!({
        "type": "success",
        "content": [{"type": "text", "text": r#"{"ssn":"***"}"#}],
        "structured_content": first_raw["structured_content"],
    });

    // Do
    let second_lookup = runtime
        .apply(
            hook_completed(
                &first_hook,
                "post_tool_call",
                json!({"tool_result": first_hooked}),
            ),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 2})))
                .observe(inconsistent_result_warning(
                    turn_id,
                    first_lookup["call_id"].as_str().expect("call id"),
                    &["redact"],
                ))
                .observe(with_duration(
                    tool_result_committed(turn_id, &first_lookup, first_hooked.clone()),
                    1,
                )),
        )
        .only_action();
    let second_raw = mcp_result(json!({"ssn": "222-22-2222"}));
    let second_hook = runtime
        .apply(
            tool_succeeded(&second_lookup, &second_raw),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["redact"],
                json!({
                    "tool_call": {"call_id": second_lookup["call_id"], "call": second_lookup["call"]},
                    "tool_result": second_raw,
                }),
            )),
        )
        .only_action();
    let second_hooked = mcp_result(json!({"ssn": "***"}));
    let program_value = json!([{"ssn": "111-11-1111"}, {"ssn": "***"}]);
    let final_completion = runtime
        .apply(
            hook_completed(
                &second_hook,
                "post_tool_call",
                json!({"tool_result": second_hooked}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &second_lookup, second_hooked.clone()),
                    1,
                ))
                .observe_tool_execution_finished(
                    call_id,
                    run_typescript_success(program_value.clone()),
                ),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &final_completion,
        "append",
        &[
            model_assistant_typescript(call_id, source),
            model_tool_text(call_id, "run_typescript", &program_value.to_string()),
        ],
    );
}
````

</details>

## 回到案例

让一个结果钩子只改显示文字，保持结构化值不变。两份材料出现分歧时先定位改写发生在哪一步，再用文件核验业务结果。

[回到第 03 章](../03-overview.md)
