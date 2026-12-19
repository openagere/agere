# 11 源码精读 · 长日志把窗口挤满，最新一次回读会被总结掉吗

[返回本章案例](../11-context.md) · [全书目录](../README.md)

在纸上把消息按时间排开。用括号圈出送去总结的范围，单独标出保留在外面的新结果。再把摘要和保留内容拼回去，检查恢复请求里的顺序、原文与预算。下面的测试只对特定输入布局给出保证。

1. [从触发压缩到继续请求](#node-1)
2. [服务端的反馈怎样修正本地估算](#node-2)
3. [摘要被截断时有哪些退路](#node-3)
4. [用精确文本验证拼回顺序](#node-4)

<a id="node-1"></a>

## 1. 从触发压缩到继续请求

一次压缩中可能有两类请求超限。原始请求放不下需要整理历史，整理历史用的摘要请求自己也可能放不下。先判断被拒绝的是谁，才能选对下一条排查路径。

实现 · [`harness/core/src/core/features/compaction/orchestration.rs`](../../../harness/core/src/core/features/compaction/orchestration.rs#L30-L384) · 第 30–384 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
// 导读 · 自动和手动入口都要看传入的上下文。
// 导读 · 记录发起者有助于解释压缩完成后为什么还有后续动作。
pub(crate) fn start_automatic_compaction(
    state: &mut HarnessState,
    turn_id: &str,
    iterations: u32,
) -> Result<CompactionStartResolution, CoreError> {
    start(state, CompactionRequest::automatic(turn_id, iterations))
}

pub(crate) fn start_manual_compaction(
    state: &mut HarnessState,
    extra_instructions: &str,
) -> Result<CompactionStartResolution, CoreError> {
    start(state, CompactionRequest::manual(extra_instructions))
}

fn start(
    state: &mut HarnessState,
    request: CompactionRequest<'_>,
) -> Result<CompactionStartResolution, CoreError> {
    let config = state.config();
    let task_id =
        action_id::task_scope(&config.task_id, config.action_id_namespace.as_deref()).into_owned();
    let generated_system = state.generated_system_message();
    start_compaction(
        &mut state.context,
        &mut state.compaction_count,
        generated_system,
        &task_id,
        request,
        compaction_inputs(
            &state.compiled.config().settings,
            state.compiled.resolved_tools().top_level_tools(),
            state.estimate_correction,
        ),
    )
}

/// Why the next turn could not carry `messages` under `config`, if it could
/// not.
///
/// Context below the compaction threshold needs nothing. Context at or above
/// it is carried by the automatic compaction the next turn starts, so this
/// returns why that compaction could not start. `measurements` are the ones
/// the next turn's check will use, so this sees the size that check sees.
// 导读 · 下一轮能否放下需要事先判断。
// 导读 · 已经没有足够空间时，单纯再次发送同样的内容解决不了问题。
pub(crate) fn next_turn_compaction_unfit(
    config: &HarnessConfig,
    resolved_tools: &ResolvedTools,
    messages: &[StoredMessage],
    measurements: RequestMeasurements,
) -> Result<Option<CompactionTooLarge>, CoreError> {
    let settings = &config.settings;
    let Some(limits) = CompactionLimits::from_settings(&settings.context) else {
        return Ok(None);
    };
    let tools = resolved_tools.top_level_tools();
    if messages.is_empty()
        || corrected_request_tokens(settings, tools, messages, measurements)? < limits.threshold
    {
        return Ok(None);
    }
    let generated_system = StoredMessage::generated_system(Message::system_text(
        generated_system_prompt(config, resolved_tools.tool_group_inventory_prompt_section()),
    ));
    Ok(plan_compaction(
        messages,
        generated_system,
        "",
        compaction_inputs(settings, tools, measurements.correction),
    )?
    .err())
}

/// Finishes the pending summary request with the provider's reply or error.
///
/// Returns what the step observed and the attempt's resolution, which the
/// turn applies.
// 导读 · 拿到摘要后追踪状态变更和下一步安排，别把摘要文本直接当作给用户的最终回答。
pub(crate) fn finish_summary_request(
    state: &mut HarnessState,
    pending: PendingCompaction,
    reply: Result<CompletionCandidate, ProtocolError>,
) -> Result<(Outcome, CompactionAttemptResolution), CoreError> {
    // A Session that has ended no Turn of its own, such as one created from a labelled
    // conversation, labels its compacted group with the latest label the context held.
    let compacted_turn_id = pending
        .in_turn_identity()
        .map(|(turn_id, _)| turn_id.to_owned())
        .or_else(|| state.last_finished_turn_id.clone())
        .or_else(|| state.context.latest_turn_label().map(str::to_owned));
    let (outcome, resolution) = match reply {
        Ok(candidate) => {
            let resolution = finish_compaction(
                &mut state.context,
                pending,
                candidate,
                compaction_inputs(
                    &state.compiled.config().settings,
                    state.compiled.resolved_tools().top_level_tools(),
                    state.estimate_correction,
                ),
            )?;
            (Outcome::quiet(), resolution)
        }
        Err(error) if is_context_overflow(&error) => {
            refit_refused_summary_request(state, pending, error)?
        }
        Err(error) => {
            let resolution = fail_compaction_or_fall_back(
                &mut state.context,
                pending,
                compaction_inputs(
                    &state.compiled.config().settings,
                    state.compiled.resolved_tools().top_level_tools(),
                    state.estimate_correction,
                ),
                error,
            )?;
            (Outcome::quiet(), resolution)
        }
    };
    if let CompactionAttemptResolution::Compacted { usage, .. } = &resolution {
        state
            .context
            .label_compacted_turn(compacted_turn_id.as_deref());
        record_compacted(state);
        record_committed_usage(state, usage.as_ref());
    }
    Ok((outcome, resolution))
}

/// The provider refused a summary request as too long.
///
/// As for an agent request, the refusal is a measurement: the estimate
/// correction grows, and the same phase's request is refitted under the
/// budget the grown correction leaves and under the size the refused request
/// was counted at. An in-context request at its minimal size goes to Standalone;
/// a standalone or cut-off retry request refused at its minimal size fails
/// the compaction. Without automatic compaction there is no budget to refit
/// to, so the refusal is an ordinary failure.
// 导读 · 摘要请求本身也会太长。
// 导读 · 先缩小这份请求，再判断是否能继续原来的工作。
fn refit_refused_summary_request(
    state: &mut HarnessState,
    pending: PendingCompaction,
    error: ProtocolError,
) -> Result<(Outcome, CompactionAttemptResolution), CoreError> {
    let settings = &state.compiled.config().settings;
    let tools = state.compiled.resolved_tools().top_level_tools();
    let inputs = compaction_inputs(settings, tools, state.estimate_correction);
    let Some(limits) = CompactionLimits::from_settings(&settings.context) else {
        let resolution = fail_compaction_or_fall_back(&mut state.context, pending, inputs, error)?;
        return Ok((Outcome::quiet(), resolution));
    };
    let refused_estimate = pending
        .projection()
        .request_estimate(tools, inputs.budgets.request)?;
    // The model that writes summaries refused it, so its window is the measure.
    let correction = state
        .estimate_correction
        .after_refusal(limits.summary_window, refused_estimate);
    state.estimate_correction = correction;
    let mut outcome = Outcome::quiet();
    outcome.observe(request_too_long_warning(
        pending
            .in_turn_identity()
            .map(|(turn_id, _)| turn_id.to_string()),
        refused_estimate,
        correction,
        limits.summary_window,
    ));
    let refit_limit = EstimateCorrection::refit_limit(refused_estimate);
    let resolution = refit_refused_compaction(
        &mut state.context,
        pending,
        refit_limit,
        compaction_inputs(settings, tools, correction),
        error,
    )?;
    Ok((outcome, resolution))
}

/// What the turn does after the provider refused its agent request as too
/// long. Each carries what the step observed.
pub(crate) enum AgentRefusal {
    /// The request fails with `error`.
    Fail {
        outcome: Outcome,
        error: ProtocolError,
    },
    /// The request is discarded and the turn compacts.
    Compact {
        outcome: Outcome,
        start: CompactionStartResolution,
    },
}

/// The provider refused the agent request as too long.
///
/// The refusal is a measurement: the request was at least the context window
/// in size, so the estimate correction grows (see [`EstimateCorrection`]) and
/// the check that sent the request runs again, which now finds it over the
/// threshold and compacts. One case ends the turn with a retryable error
/// instead: the refused request was the first after a compaction rebuilt the
/// history, so compacting again would loop. Without automatic compaction the
/// refusal is an ordinary failure.
// 导读 · 普通助手请求被拒绝走另一个入口。
// 导读 · 排障时先确认失败的是哪一份请求。
pub(crate) fn correct_refused_agent_request(
    state: &mut HarnessState,
    action_id: &str,
    error: ProtocolError,
) -> Result<AgentRefusal, CoreError> {
    let Some(limits) = CompactionLimits::from_settings(&state.config().settings.context) else {
        return Ok(AgentRefusal::Fail {
            outcome: Outcome::quiet(),
            error,
        });
    };
    let refused_estimate = estimate_agent_request_tokens(state)?;
    let correction = state
        .estimate_correction
        .after_refusal(limits.context_window, refused_estimate);
    state.estimate_correction = correction;
    let active = state.require_active()?;
    let turn_id = active.turn_id.clone();
    let iterations = active.iterations;
    let mut outcome = Outcome::quiet();
    outcome.observe(request_too_long_warning(
        Some(turn_id.clone()),
        refused_estimate,
        correction,
        limits.context_window,
    ));
    // The corrected refused request is at least the window, which is above
    // the threshold, so it always reaches the threshold: the one case that
    // cannot compact is a context already rebuilt since the last reply.
    if std::mem::take(&mut state.rebuilt_since_reply) {
        return Ok(AgentRefusal::Fail {
            outcome,
            error: refusal_after_compaction_error(error),
        });
    }
    outcome.observe(Observation::AgentCompletionCandidateDiscarded {
        turn_id: turn_id.clone(),
        action_id: action_id.to_string(),
        cause: CandidateDiscardCause::Retry,
    });
    let start = start_automatic_compaction(state, &turn_id, iterations)?;
    Ok(AgentRefusal::Compact { outcome, start })
}

/// The turn's failure for a refusal Core cannot compact away: the context was
/// rebuilt since the last reply, and compacting again in the same turn would
/// loop. It keeps the provider's code and is retryable: the next request is
/// counted at the grown correction.
fn refusal_after_compaction_error(error: ProtocolError) -> ProtocolError {
    ProtocolError {
        code: error.code,
        message: "The provider refused the request as too long even after compaction. Check \
                  the model's context window."
            .to_string(),
        retryable: true,
        details: serde_json::json!({
            "reason": "after_compaction",
            "provider_message": error.message,
            "provider_details": error.details,
        }),
    }
}

fn request_too_long_warning(
    turn_id: Option<String>,
    refused_estimate: u64,
    correction: EstimateCorrection,
    context_window: u64,
) -> Observation {
    Observation::Warning {
        turn_id,
        code: WarningCode::RequestTooLong,
        message: format!(
            "The model refused a request as too long. Requests are now counted as {:.2} times \
             their estimated size.",
            correction.factor()
        ),
        details: serde_json::json!({
            "refused_estimate": refused_estimate,
            "estimate_correction": correction.factor(),
            "context_window": context_window,
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::testing::*;

    fn refuse_as_too_long(state: HarnessState) -> Step {
        let action_id = awaiting_action_id(&state);
        advance(
            state,
            HarnessCommand::CompletionFailed {
                action_id,
                error: ProtocolError {
                    code: "context_overflow".to_string(),
                    message: "prompt is too long".to_string(),
                    retryable: false,
                    details: Value::Null,
                },
            },
        )
        .unwrap()
    }

    #[test]
    fn a_refused_request_with_nothing_to_compact_away_fails_the_turn() {
        // The refused request was at least the window, which is above the
        // threshold: however small its estimate, the corrected size reaches
        // it. Here the request is only the user's message, which the rebuilt
        // context keeps, so compaction cannot make it fit.
        let mut state = started();
        let estimate = estimate_agent_request_tokens(&state).unwrap();
        edit_config(&mut state, |config| {
            set_threshold(&mut config.settings, estimate * 2)
        });
        let window = state.config().settings.context.model_facts.context_window;

        let refused = refuse_as_too_long(state);

        assert_eq!(
            refused.state.estimate_correction,
            correction(window as f64 / estimate as f64)
        );
        let Some(TurnOutcome::Failed { error }) = turn_outcome(&refused.state) else {
            panic!("the turn fails");
        };
        assert_eq!(error.code, "compaction_replacement_too_large");
    }

    #[test]
    fn a_refused_request_over_the_corrected_threshold_compacts() {
        let mut state = started_with_long_request();
        let estimate = estimate_agent_request_tokens(&state).unwrap();
        edit_config(&mut state, |config| {
            set_threshold(&mut config.settings, estimate + 1);
            // A window just over the request: the growth floor decides.
            let facts = &mut config.settings.context.model_facts;
            facts.compaction_threshold_max = estimate + 1;
            facts.context_window = estimate + 2;
        });

        let refused = refuse_as_too_long(state);

        assert_eq!(refused.state.estimate_correction, correction(4.0 / 3.0));
        assert!(matches!(
            refused.state.active().map(|active| &active.phase),
            Some(ActivePhase::AwaitingCompaction { .. })
        ));
    }
}
````

</details>

<a id="node-2"></a>

## 2. 服务端的反馈怎样修正本地估算

如果估计 1000、报告 800，比例小于 1，代码也不会按 0.8 主动放宽预算。反过来，估计偏低时会向上修正。这个不对称选择有利于减少重复超限。

实现 · [`harness/core/src/core/features/compaction/overflow.rs`](../../../harness/core/src/core/features/compaction/overflow.rs#L1-L293) · 第 1–293 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
//! The estimate correction: how Core learns that its token estimate is short.
//!
//! Core estimates a request's size from its serialized bytes (about four bytes
//! per token, images at the model's image cost). A tokenizer that packs more
//! tokens per byte, or content such as base64, makes the real size larger than
//! the estimate. Core keeps one correction factor `r` per session and
//! multiplies every estimate by it:
//!
//! - After each accepted agent reply, `r` is re-measured as the reported input
//!   divided by the estimate of the request that produced it, never below 1.
//! - When the provider refuses a request as too long (a `context_overflow`
//!   failure), the refused request was at least the context window in size.
//!   `r` grows to `max(r × REFUSAL_GROWTH, window ÷ refused estimate)`, and the
//!   check that sent the request runs again. The growth floor makes repeated
//!   refusals converge even when the window itself is a guess.
//! - A Host's refusal (below) counts bytes, not tokens, so its request can be
//!   far below the window by estimate: two large images and a short text, as
//!   an image costs a fixed number of tokens. `r` grows by the same rule all the
//!   same, and stays that high until the next accepted reply measures it again.
//!   The compaction that follows can then leave out more than the Host needed,
//!   or fail the Turn when the summary and the current Turn do not fit.
//! - When the model facts or the effective image delivery change, `r` goes
//!   back to 1, and the last reported size and any exact count are cleared:
//!   they measured requests under the old facts.
//!
//! The provider adapter in each Runtime recognises its provider's refusal and
//! reports it under [`CONTEXT_OVERFLOW`]. A Host that cannot carry a request
//! that large to the model refuses it under the same code, before sending it.
//! Core reads only that code: it never matches provider messages.
//!
//! Estimate × `r` stands in for the request's real input token count, which
//! Core cannot count itself. [`ExactRequestTokens`] is the room for that
//! count: when it holds a count of the request the check is sizing, the check
//! uses it in place of estimate × `r`.

use crate::core::wire::tool::ProtocolError;

/// The completion failure code for a request the provider refused because its
/// input does not fit the model's context window.
pub(crate) const CONTEXT_OVERFLOW: &str = "context_overflow";

/// The least `r` grows by per refusal.
pub(crate) const REFUSAL_GROWTH: f64 = 4.0 / 3.0;

/// Whether `error`, the failure of a completion, is a refusal as too long.
// 导读 · 先识别是否属于上下文溢出。
// 导读 · 认证失败和网络超时不应该自动套用缩窗推理。
pub(crate) fn is_context_overflow(error: &ProtocolError) -> bool {
    error.code == CONTEXT_OVERFLOW
}

/// An exact count of one agent request's input tokens, taken before it was
/// sent. It holds only for the request it counted, which it names by the
/// committed revisions of the context and the tool catalog (see
/// [`RequestRevision`]); any change to either makes it stale, and the check
/// falls back to the estimate.
// TODO: no Runtime fills this yet. A Runtime that can count a request's input
// tokens (a tokenizer, or a provider count endpoint) fills it by counting the
// agent request before it sends it. The likely shape is a `count_tokens`
// action Core asks for before each agent request, behind a model fact that is
// off by default; the count it returns goes through
// `request_size::record_exact_request_tokens`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct ExactRequestTokens {
    /// The input tokens the request holds.
    pub tokens: u64,
    revision: Option<RequestRevision>,
}

impl ExactRequestTokens {
    /// The count `tokens` of the request at `revision`. A count taken with
    /// changes not yet committed has no revision and describes no request.
    pub(crate) fn new(tokens: u64, revision: Option<RequestRevision>) -> Self {
        Self { tokens, revision }
    }

    /// Whether this is the count of the request at `revision`.
    pub(crate) fn describes(self, revision: Option<RequestRevision>) -> bool {
        self.revision.is_some() && self.revision == revision
    }
}

/// Which agent request the context and tool catalog make: their committed
/// revisions. Each moves on any change to the messages, their projection or
/// the tools, whatever the size of the change.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct RequestRevision {
    pub context: u64,
    pub tool_catalog: u64,
}

/// The session's estimate correction factor `r`, always finite and at least 1.
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) struct EstimateCorrection(f64);

impl Default for EstimateCorrection {
    fn default() -> Self {
        Self::NONE
    }
}

impl EstimateCorrection {
    /// No correction: estimates are taken as they are.
    pub(crate) const NONE: Self = Self(1.0);

    /// Restores a stored factor. A value below 1 or not finite is invalid.
    pub(crate) fn restore(factor: f64) -> Result<Self, String> {
        if !factor.is_finite() || factor < 1.0 {
            return Err(format!(
                "estimate correction must be a finite number of at least 1, got {factor}"
            ));
        }
        Ok(Self(factor))
    }

    pub(crate) fn factor(self) -> f64 {
        self.0
    }

    pub(crate) fn is_none(&self) -> bool {
        *self == Self::NONE
    }

    /// The factor measured from an accepted reply: the input the provider
    /// reported divided by Core's estimate of that request, never below 1.
    // 导读 · 有测量值时计算报告值除以估计值，至少取 1。
    // 导读 · 估计值为零时有单独保护。
    pub(crate) fn measured(reported_input_tokens: u64, estimated_input_tokens: u64) -> Self {
        if estimated_input_tokens == 0 {
            return Self::NONE;
        }
        let ratio = reported_input_tokens as f64 / estimated_input_tokens as f64;
        Self(ratio.max(1.0))
    }

    /// The factor after a refusal as too long of a request whose estimate was
    /// `refused_estimate`: the refused request was at least the window, and the
    /// factor grows by at least [`REFUSAL_GROWTH`].
    // 导读 · 被拒绝时比较两条下界，既要比旧因子更保守，也要考虑窗口与失败估计的比值。
    pub(crate) fn after_refusal(self, context_window: u64, refused_estimate: u64) -> Self {
        let grown = self.0 * REFUSAL_GROWTH;
        let measured = if refused_estimate > 0 {
            context_window as f64 / refused_estimate as f64
        } else {
            1.0
        };
        Self(grown.max(measured))
    }

    /// The largest estimate a request refitted after a refusal may have: the
    /// refused request's estimate shrunk by [`REFUSAL_GROWTH`]. The grown
    /// factor bounds the refit through the corrected budget too; when the
    /// factor jumps to window ÷ refused estimate, that bound is the tighter
    /// one, and this one still makes the request smaller when it does not.
    // 导读 · 重排上限向下取整，校正估计向上取整。
    // 导读 · 两处舍入方向都为了留出空间。
    pub(crate) fn refit_limit(refused_estimate: u64) -> u64 {
        (refused_estimate as f64 / REFUSAL_GROWTH).floor() as u64
    }

    /// `estimate` multiplied by the factor, rounded up.
    pub(crate) fn apply(self, estimate: u64) -> u64 {
        if self.is_none() {
            return estimate;
        }
        let corrected = (estimate as f64 * self.0).ceil();
        if corrected >= u64::MAX as f64 {
            u64::MAX
        } else {
            corrected as u64
        }
    }

    /// The largest estimate whose corrected size stays at or below `limit`.
    pub(crate) fn uncorrected_limit(self, limit: u64) -> u64 {
        if self.is_none() {
            return limit;
        }
        let mut estimate = (limit as f64 / self.0).floor() as u64;
        while estimate > 0 && self.apply(estimate) > limit {
            estimate -= 1;
        }
        estimate
    }
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    use super::*;

    fn error(code: &str) -> ProtocolError {
        ProtocolError {
            code: code.to_string(),
            message: "Prompt 270000 > 262144 maximum context length".to_string(),
            retryable: false,
            details: Value::Null,
        }
    }

    #[test]
    // 导读 · 用测试检查新请求确实变小。
    // 导读 · 只断言系数有变化仍可能漏掉取整后的原地重试。
    fn a_refit_is_smaller_than_the_refused_request_by_the_growth_floor() {
        assert_eq!(EstimateCorrection::refit_limit(40_000), 30_000);
        assert_eq!(EstimateCorrection::refit_limit(4), 3);
        assert_eq!(EstimateCorrection::refit_limit(1), 0);
    }

    #[test]
    fn only_the_context_overflow_code_is_a_refusal_as_too_long() {
        assert!(is_context_overflow(&error(CONTEXT_OVERFLOW)));
        // Classifying the provider's rejection is the provider adapter's job.
        for code in [
            "model_stream_failed",
            "completion_provider",
            "context_window_exceeded",
        ] {
            assert!(!is_context_overflow(&error(code)), "{code}");
        }
    }

    #[test]
    fn a_refusal_from_one_grows_to_the_window_over_the_refused_estimate() {
        // 262k window, the refused request was 150k by estimate.
        let r = EstimateCorrection::NONE.after_refusal(262_144, 150_000);
        assert!((r.factor() - 262_144.0 / 150_000.0).abs() < 1e-9);
        // The corrected refused estimate is at least the window.
        assert!(r.apply(150_000) >= 262_144);
    }

    #[test]
    fn a_refusal_grows_by_at_least_four_thirds() {
        // The window says less than the growth floor.
        let r = EstimateCorrection::NONE.after_refusal(100_000, 99_000);
        assert!((r.factor() - REFUSAL_GROWTH).abs() < 1e-9);
        let r = EstimateCorrection::restore(1.5)
            .expect("valid factor")
            .after_refusal(100_000, 99_000);
        assert!((r.factor() - 2.0).abs() < 1e-9);
    }

    #[test]
    fn the_measured_factor_never_goes_below_one() {
        assert_eq!(
            EstimateCorrection::measured(90_000, 100_000),
            EstimateCorrection::NONE
        );
        assert_eq!(EstimateCorrection::measured(5, 0), EstimateCorrection::NONE);
        let r = EstimateCorrection::measured(133_000, 100_000);
        assert!((r.factor() - 1.33).abs() < 1e-9);
    }

    #[test]
    fn repeated_refusals_converge_with_a_guessed_window() {
        // The host guessed a 262k window; the real one is 131k. Core believes
        // the guess, so each refusal teaches it something, and the 4/3 floor
        // makes the refitted request shrink until the provider accepts it.
        let guessed_window = 262_144;
        let real_window = 131_072;
        let summary_budget = 238_000;
        // For this content the real size is the estimate × 1.2.
        let real_size = |estimate: u64| estimate * 6 / 5;
        let mut r = EstimateCorrection::NONE;
        let mut refusals = 0;
        let mut estimate = r.uncorrected_limit(summary_budget);
        while real_size(estimate) > real_window {
            r = r.after_refusal(guessed_window, estimate);
            refusals += 1;
            estimate = r.uncorrected_limit(summary_budget);
        }
        assert_eq!(refusals, 3);
        // The next accepted reply re-measures r from the real size.
        let measured = EstimateCorrection::measured(real_size(estimate), estimate);
        assert!((measured.factor() - 1.2).abs() < 1e-4);
    }

    #[test]
    fn apply_rounds_up_and_uncorrected_limit_inverts_it() {
        let r = EstimateCorrection::restore(4.0 / 3.0).expect("valid factor");
        assert_eq!(r.apply(3), 4);
        assert_eq!(r.apply(4), 6);
        assert_eq!(EstimateCorrection::NONE.apply(7), 7);
        for limit in [0, 1, 100, 202_000, 238_000] {
            let estimate = r.uncorrected_limit(limit);
            assert!(r.apply(estimate) <= limit);
            assert!(r.apply(estimate + 1) > limit);
        }
    }

    #[test]
    fn restore_rejects_a_factor_below_one_or_not_finite() {
        assert!(EstimateCorrection::restore(0.9).is_err());
        assert!(EstimateCorrection::restore(f64::NAN).is_err());
        assert!(EstimateCorrection::restore(f64::INFINITY).is_err());
        assert_eq!(
            EstimateCorrection::restore(1.0).expect("valid factor"),
            EstimateCorrection::NONE
        );
    }
}
````

</details>

<a id="node-3"></a>

## 3. 摘要被截断时有哪些退路

返回一半摘要与毫无摘要的失败有不同价值。前者至少保有候选文本，在有限重试后还有机会截取可用部分。看状态图中的 Truncate，再找部分文本缺失时的出口。

实现 · [`harness/core/src/core/features/compaction/projection.rs`](../../../harness/core/src/core/features/compaction/projection.rs#L21-L374) · 第 21–374 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
pub(crate) enum CompactionRequestKind {
    /// The agent's fitted history and tool catalog followed by the compaction
    /// prompt, sharing its prefix with the agent request.
    #[default]
    InContext,
    /// A dedicated summarizer prompt and a plain-text transcript of the same
    /// fitted history. The Runtime sends it without tools or reasoning.
    Standalone,
}

impl CompactionRequestKind {
    // 导读 · 先判断请求是否在原上下文内生成。
    // 导读 · 独立摘要和带上下文摘要使用不同的输入布局。
    pub(crate) fn is_in_context(&self) -> bool {
        *self == Self::InContext
    }
}

/// How many times a cut-off summary is asked for again before Core keeps
/// what it has.
pub(crate) const SUMMARY_CUT_OFF_RETRIES: u32 = 1;

/// Which summary request a compaction has out. A checkpoint records it while
/// the request is out.
///
/// ```text
/// (no reply yet) ----------------------------+
///                                            v
/// InContext --failed or minimal--> Standalone --failed--> Failed
///     |                                 |
///     +------------cut off--------------+--> CutOffRetry --cut off or failed--> Truncate
///                                                                                  (Failed without a partial)
/// ```
///
/// A refusal as too long refits the request within the same phase. A
/// complete summary from any phase goes on to replace the history. Truncate
/// keeps the longest cut-off text, cut at a line end to the room and noted,
/// in place of a summary.
#[derive(Clone, Debug, PartialEq)]
// 导读 · 对照上方状态图，把失败、截断、过长拒绝画成三种箭头。
// 导读 · 过长可在同一阶段重新调整。
pub(crate) enum CompactionPhase {
    /// The last accepted agent request, its reply, a placeholder result per
    /// tool call of the reply, then the compaction prompt. The provider can
    /// serve its prefix from the cache of the agent request.
    InContext,
    /// The summarizer prompt and a text transcript of the same history.
    Standalone,
    /// The standalone request again after a cut-off summary, with the
    /// instruction to answer briefly. `partial` is the longest cut-off text
    /// so far; an empty one is `None`.
    CutOffRetry {
        attempt: u32,
        partial: Option<PartialSummary>,
    },
}

/// The text of a cut-off summary and the usage of the call that wrote it, so
/// the compaction that keeps the text counts that call.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct PartialSummary {
    pub(crate) text: String,
    // Boxed: a pending compaction carries its phase, and most phases have no partial.
    usage: Option<Box<TokenUsage>>,
}

impl PartialSummary {
    /// `None` when `text` is empty or only whitespace.
    pub(crate) fn new(text: Option<String>, usage: Option<TokenUsage>) -> Option<Self> {
        text.filter(|text| !text.trim().is_empty())
            .map(|text| Self {
                text,
                usage: usage.map(Box::new),
            })
    }

    pub(crate) fn usage(&self) -> Option<&TokenUsage> {
        self.usage.as_deref()
    }

    pub(crate) fn into_usage(self) -> Option<TokenUsage> {
        self.usage.map(|usage| *usage)
    }
}

impl CompactionPhase {
    pub(crate) fn request_kind(&self) -> CompactionRequestKind {
        match self {
            Self::InContext => CompactionRequestKind::InContext,
            Self::Standalone | Self::CutOffRetry { .. } => CompactionRequestKind::Standalone,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct CompactionProjection {
    /// What the summary covers: the history up to and including the last
    /// reply, a placeholder result per tool call of the reply, then the
    /// compaction prompt. Without a reply, the whole history and the prompt.
    /// Every phase's request derives from it, so it is the only message list
    /// a checkpoint records.
    messages: Vec<StoredMessage>,
    /// The number of summary requests sent before this one in this compaction.
    attempt: u32,
    phase: CompactionPhase,
    /// After a refusal as too long in this compaction, the estimate every
    /// later request stays under. See [`after_refusal`](Self::after_refusal).
    refit_limit: Option<u64>,
    /// The messages this attempt sends.
    request: Vec<StoredMessage>,
}

pub(crate) enum CompactionProjectionFit {
    Fitted(CompactionProjection),
    /// Not even the smallest standalone request fits the budget.
    TooLarge,
}

impl CompactionProjection {
    /// The first summary request of a compaction: in context when the history
    /// has a reply, else standalone.
    // 导读 · 首次生成从这里准备投影。
    // 导读 · 恢复一份已有尝试时再对照 restore 所需的字段。
    pub(crate) fn initial(
        canonical_messages: &[StoredMessage],
        generated_system: StoredMessage,
        extra_instructions: &str,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionProjectionFit, CoreError> {
        let messages = summary_scope(
            canonical_messages,
            generated_system,
            extra_instructions,
            prompts,
        );
        validate_projection(&messages)?;
        let phase = if reply_index(&messages).is_some() {
            CompactionPhase::InContext
        } else {
            CompactionPhase::Standalone
        };
        Self::fit(messages, 0, phase, None, tools, budget, prompts)
    }

    /// Validates a projection a checkpoint recorded and fits the request its
    /// phase sends.
    pub(crate) fn restore(
        messages: Vec<StoredMessage>,
        attempt: u32,
        phase: CompactionPhase,
        refit_limit: Option<u64>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionProjectionFit, CoreError> {
        validate_projection(&messages)?;
        validate_phase(&phase, attempt)?;
        Self::fit(
            messages,
            attempt,
            phase,
            refit_limit,
            tools,
            budget,
            prompts,
        )
    }

    /// What the summary covers, ending with the compaction prompt.
    pub(crate) fn messages(&self) -> &[StoredMessage] {
        &self.messages
    }

    /// The messages the Runtime sends for this attempt.
    pub(crate) fn model_messages(&self) -> &[StoredMessage] {
        &self.request
    }

    pub(crate) fn attempt(&self) -> u32 {
        self.attempt
    }

    pub(crate) fn phase(&self) -> &CompactionPhase {
        &self.phase
    }

    pub(crate) fn refit_limit(&self) -> Option<u64> {
        self.refit_limit
    }

    pub(crate) fn request_kind(&self) -> CompactionRequestKind {
        self.phase.request_kind()
    }

    /// The uncorrected estimate of this attempt's request, as the Runtime
    /// sends it: with the tool catalog in context, without it standalone.
    pub(crate) fn request_estimate(
        &self,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
    ) -> Result<u64, CoreError> {
        estimate_request(&self.request, &self.phase, tools, budget)
    }

    /// The request that follows a failed attempt: Standalone after
    /// InContext. Returns `None` when nothing follows and the compaction
    /// fails.
    // 导读 · 普通失败后能否换路径，取决于当前阶段。
    pub(crate) fn after_failure(
        &self,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        match self.phase {
            CompactionPhase::InContext => {
                self.next_attempt(CompactionPhase::Standalone, None, tools, budget, prompts)
            }
            CompactionPhase::Standalone | CompactionPhase::CutOffRetry { .. } => Ok(None),
        }
    }

    /// The request that follows a cut-off summary whose text so far is
    /// `partial`: a cut-off retry while retries are left, keeping the longer
    /// partial. Returns `None` when no retry is left: the compaction then
    /// keeps the longer partial (see [`Self::kept_partial`]).
    // 导读 · 截断时已有部分文本，先看它有没有被保留，再看重试次数是否用尽。
    pub(crate) fn after_cut_off(
        &self,
        partial: Option<PartialSummary>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        let (attempt, partial) = match &self.phase {
            CompactionPhase::InContext | CompactionPhase::Standalone => (1, partial),
            CompactionPhase::CutOffRetry {
                attempt,
                partial: saved,
            } => {
                if *attempt >= SUMMARY_CUT_OFF_RETRIES {
                    return Ok(None);
                }
                (attempt + 1, longer(saved.clone(), partial))
            }
        };
        self.next_attempt(
            CompactionPhase::CutOffRetry { attempt, partial },
            None,
            tools,
            budget,
            prompts,
        )
    }

    /// The cut-off text kept when nothing follows this attempt: the longer
    /// of the partial saved by a cut-off retry and `partial`, the text of
    /// this attempt's own cut-off response. `None` when both are empty.
    pub(crate) fn kept_partial(&self, partial: Option<PartialSummary>) -> Option<PartialSummary> {
        match &self.phase {
            CompactionPhase::CutOffRetry { partial: saved, .. } => longer(saved.clone(), partial),
            CompactionPhase::InContext | CompactionPhase::Standalone => partial,
        }
    }

    /// The request that follows a refusal as too long of this attempt's
    /// request: the same phase, refitted under both the budget, counted at
    /// the grown correction, and `refit_limit` (see
    /// [`EstimateCorrection::refit_limit`](super::overflow::EstimateCorrection::refit_limit)). The refit is therefore smaller by
    /// at least the correction's floor growth even when the budget is far
    /// above the refused request. An in-context request already at its minimal size
    /// goes to Standalone. Returns `None` when even the minimal request of
    /// the last phase does not fit.
    pub(crate) fn after_refusal(
        &self,
        refit_limit: u64,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        let refit_limit = self
            .refit_limit
            .map_or(refit_limit, |saved| saved.min(refit_limit));
        self.next_attempt(
            self.phase.clone(),
            Some(refit_limit),
            tools,
            budget,
            prompts,
        )
    }

    fn next_attempt(
        &self,
        phase: CompactionPhase,
        refit_limit: Option<u64>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        let attempt = self
            .attempt
            .checked_add(1)
            .ok_or_else(|| CoreError::invariant("compaction request attempt sequence exhausted"))?;
        match Self::fit(
            self.messages.clone(),
            attempt,
            phase,
            refit_limit.or(self.refit_limit),
            tools,
            budget,
            prompts,
        )? {
            CompactionProjectionFit::Fitted(next) => Ok(Some(next)),
            CompactionProjectionFit::TooLarge => Ok(None),
        }
    }

    /// Fits the request `phase` sends under the budget and below every
    /// refused estimate. An in-context request that does not fit even with
    /// the oldest history removed becomes a standalone one.
    // 导读 · 重排完成后检查实际装得下的请求。
    // 导读 · 只有拿到可用投影才有下一次摘要尝试。
    fn fit(
        messages: Vec<StoredMessage>,
        attempt: u32,
        phase: CompactionPhase,
        refit_limit: Option<u64>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionProjectionFit, CoreError> {
        let limit = request_limit(budget.token_threshold, refit_limit);
        let mut phase = phase;
        if phase == CompactionPhase::InContext {
            if let Some(request) = fit_in_context(&messages, tools, budget, limit)? {
                return Ok(CompactionProjectionFit::Fitted(Self {
                    messages,
                    attempt,
                    phase,
                    refit_limit,
                    request,
                }));
            }
            phase = CompactionPhase::Standalone;
        }
        let cut_off_instruction = match &phase {
            CompactionPhase::CutOffRetry { .. } => Some(prompts.cut_off_retry.as_str()),
            CompactionPhase::InContext | CompactionPhase::Standalone => None,
        };
        let Some(request) = standalone_messages(&messages, limit, cut_off_instruction)? else {
            return Ok(CompactionProjectionFit::TooLarge);
        };
        Ok(CompactionProjectionFit::Fitted(Self {
            messages,
            attempt,
            phase,
            refit_limit,
            request,
        }))
    }
}
````

</details>

<a id="node-4"></a>

## 4. 用精确文本验证拼回顺序

用两个搜索词读测试。一处是旧任务说明，另一处是最新工具结果。先在摘要请求里搜索，再在重建请求里搜索。两处结果不同恰好能说明新数据绕过了摘要改写。

测试 · [`harness/core/src/tests/acceptance_scenarios/compaction/rebuild.rs`](../../../harness/core/src/tests/acceptance_scenarios/compaction/rebuild.rs#L1-L342) · 第 1–342 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
//! What the rebuilt history keeps after the summary.

use super::*;

/// *Prepare*: Automatic compaction is enabled with a 20,000-token threshold.
/// An earlier turn left a large request in history, and the current turn
/// calls a tool.
/// *Do*: Complete the tool call with a result that crosses the threshold,
/// then return a summary.
/// *Assert*: Core compacts before the next agent provider call. The summary
/// request ends at the reply that called the tool, with a placeholder for its
/// result. The rebuilt history puts the reply and the real result back after
/// the summary, verbatim.
#[test]
// 导读 · 在摘要请求里找不到刚返回的工具结果可能完全正确。
// 导读 · 继续看重建后的请求里有没有它。
fn a_new_tool_result_stays_out_of_the_summary_request_and_goes_back_after_it() {
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![
            Message::user_text(format!(
                "earlier request {}",
                "0123456789abcdef".repeat(2_500)
            )),
            assistant_text("earlier answer"),
        ],
    );
    let turn_id = "turn-tool-result-preflight-compaction";
    let tool_action = read_large_file(&mut runtime, turn_id);
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(2_500));
    let tool_result = file_read_success(&tool_action, &tool_output);

    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();

    assert_eq!(compaction["purpose"], "compaction");
    let messages = action_messages(&compaction);
    let placeholder = &messages[messages.len() - 2];
    assert_eq!(placeholder["role"], "tool");
    assert_eq!(placeholder["tool_call_id"], "large-read");
    assert_eq!(message_text(placeholder), Some(TOOL_RESULT_PLACEHOLDER));
    let compaction_text = Value::from(messages.to_vec()).to_string();
    assert!(compaction_text.contains("earlier request"));
    assert!(!compaction_text.contains("large file contents"));

    let resumed = runtime
        .apply(
            summary_completion(&compaction, "large file summary"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(
                    turn_id,
                    &compaction,
                    "large file summary",
                )),
        )
        .only_action();
    let resumed_messages = action_messages(&resumed);
    let summary_index = resumed_messages
        .iter()
        .position(|message| {
            message_text(message).is_some_and(|text| text.contains("large file summary"))
        })
        .expect("the rebuilt history has the summary");
    let after_summary = &resumed_messages[summary_index + 1..];
    assert_eq!(after_summary.len(), 2);
    assert_eq!(after_summary[0]["role"], "assistant");
    assert_eq!(after_summary[1]["role"], "tool");
    assert_eq!(after_summary[1]["tool_call_id"], "large-read");
    assert!(after_summary[1].to_string().contains(&tool_output));
    runtime.finish_turn_with_text(turn_id, &resumed, "done");
}

/// *Prepare*: Automatic compaction is enabled with a 20,000-token threshold.
/// The turn's request is long, and the turn calls a tool.
/// *Do*: Complete the tool call with a result that, with the request,
/// crosses the threshold, then return a summary.
/// *Assert*: The summary request carries the whole request. The rebuilt
/// history carries the request truncated to a quarter of the room, with a
/// visible marker, and the new result goes back verbatim after the summary.
/// Nothing after the summary is reduced, so Core does not warn.
#[test]
// 导读 · 长任务说明与新工具结果的保留策略不同。
// 导读 · 对比断言里的长度和完整文本。
fn a_long_request_is_carried_at_a_quarter_of_the_room_and_the_new_tool_result_goes_back_verbatim() {
    let turn_id = "turn-large-request-and-tool-result";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let request = format!(
        "request start {} request end",
        "0123456789abcdef".repeat(3_500)
    );
    let first_agent = runtime
        .apply(
            user_message(turn_id, &request, "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, &request)),
        )
        .only_action();
    let arguments = json!({"path": "large.txt"});
    let calls = vec![tool_call("large-read", "read_file", arguments.clone())];
    let tool_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_agent,
            &calls,
            [runtime_tool("file_system.read_file", arguments)],
        )
        .only_action();
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(2_500));
    let tool_result = file_read_success(&tool_action, &tool_output);

    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();

    let compaction_text = Value::from(action_messages(&compaction).to_vec()).to_string();
    assert!(compaction_text.contains(&request));
    assert!(!compaction_text.contains("large file contents"));

    let resumed = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(turn_id, &compaction, "summary")),
        )
        .only_action();
    let resumed_text = Value::from(action_messages(&resumed).to_vec()).to_string();
    assert!(resumed_text.contains("request start"));
    assert!(resumed_text.contains(TRUNCATION_MARKER_END));
    assert!(!resumed_text.contains(&request));
    assert!(resumed_text.contains(&tool_output));
}

/// *Prepare*: Automatic compaction is enabled with a 20,000-token threshold.
/// The turn's request is far over it, so Core compacts before the first agent
/// call. The agent then reads a file whose result alone is over the threshold.
/// *Do*: Answer both summary requests.
/// *Assert*: Both rebuilds carry the request truncated to a quarter of the
/// room, with a visible marker. The second cannot keep the new exchange whole
/// beside it, so the exchange comes back as a reduced view and Core warns
/// with `compaction_inputs_reduced`. The request does not give way to it.
#[test]
// 导读 · 再把任务说明放大，观察空间不足时哪部分会被截短。
fn a_huge_task_message_and_a_new_tool_result_over_the_threshold_both_give_way() {
    let turn_id = "turn-huge-task-and-tool-result";
    let request = large_text("huge task");
    let mut runtime = SynchronousRuntime::new(automatic_compaction_config_with_threshold(20_000));
    let first = runtime
        .apply(
            user_message(turn_id, &request, "queue"),
            running(turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(turn_id, &request)),
        )
        .only_action();
    let agent = runtime
        .apply(
            summary_completion(&first, "first summary"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(turn_id, &first, "first summary")),
        )
        .only_action();
    let carried = |action: &Value| {
        action_messages(action)
            .iter()
            .filter_map(message_text)
            .find(|text| text.starts_with("huge task"))
            .expect("the request is carried")
            .to_string()
    };
    let first_carried = carried(&agent);
    assert!(first_carried.contains(TRUNCATION_MARKER_END));
    assert!(first_carried.len() < request.len());

    let arguments = json!({"path": "large.txt"});
    let calls = vec![tool_call("large-read", "read_file", arguments.clone())];
    let tool_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &agent,
            &calls,
            [runtime_tool("file_system.read_file", arguments)],
        )
        .only_action();
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let second = runtime
        .apply(
            tool_result.clone(),
            running(turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();

    let resumed = runtime
        .apply(
            summary_completion(&second, "second summary"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(turn_id, &second, "second summary"))
                .observe(inputs_reduced(turn_id, 2, "clipped")),
        )
        .only_action();
    let second_carried = carried(&resumed);
    assert!(second_carried.contains(TRUNCATION_MARKER_END));
    assert!(second_carried.len() * 10 >= first_carried.len() * 9);
    let view = action_messages(&resumed)
        .iter()
        .filter_map(message_text)
        .find(|text| text.starts_with(REDUCED_VIEW_HEADER))
        .expect("the rebuilt history has the reduced view");
    assert!(view.contains("\nread_file("));
    assert!(view.contains("large file contents"));
}

/// *Prepare*: Automatic compaction is enabled with a 20,000-token threshold,
/// and the turn calls a tool after an earlier exchange.
/// *Do*: Complete the tool call with a result that alone exceeds the
/// threshold, then answer the summary request.
/// *Assert*: The new exchange cannot go back whole after the summary, so the
/// rebuilt history shows the call and its result as a reduced view in its
/// place, and Core warns with `compaction_inputs_reduced`.
#[test]
fn new_items_larger_than_the_threshold_come_back_as_a_reduced_view() {
    let turn_id = "turn-tool-result-too-large";
    let config = automatic_compaction_config_with_threshold(20_000);
    let mut runtime = SynchronousRuntime::new_with_history(
        config,
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let tool_action = read_large_file(&mut runtime, turn_id);
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();

    let resumed = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(turn_id, &compaction, "summary"))
                .observe(inputs_reduced(turn_id, 2, "clipped")),
        )
        .only_action();
    let texts = action_messages(&resumed)
        .iter()
        .filter_map(message_text)
        .collect::<Vec<_>>();
    let view = texts
        .iter()
        .find(|text| text.starts_with(REDUCED_VIEW_HEADER))
        .expect("the rebuilt history has the reduced view");
    assert!(view.contains("\nread_file("));
    assert!(view.contains("\n<OK> {\"path\":"));
    assert!(view.contains("large file contents"));
    assert!(view.contains("[CONTENT OMITTED FOR SIZE: "));
    let resumed_text = Value::from(action_messages(&resumed).to_vec()).to_string();
    assert!(!resumed_text.contains(&tool_output));
    assert!(!resumed_text.contains("\"role\":\"tool\""));
}

/// *Prepare*: Automatic compaction is enabled with a 20,000-token threshold,
/// after an earlier exchange.
/// *Do*: Send a message that alone exceeds the threshold, with its request at
/// its start, then answer the summary request.
/// *Assert*: The message is the request the model has to answer, so the
/// rebuilt history puts it back as the last message, cut in the middle to the
/// room left, with its start and its end, rather than as a clipped line of a
/// reduced view. Core warns with `compaction_inputs_reduced`.
#[test]
// 导读 · 新消息改变了边界。
// 导读 · 按角色和位置重新计算，别沿用上一个测试的切分点。
fn a_new_message_larger_than_the_threshold_comes_back_cut_as_the_last_message() {
    let turn_id = "turn-message-too-large";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![
            Message::user_text("Reply with exactly: Output 1"),
            assistant_text("Output 1"),
        ],
    );
    let request = format!(
        "Reply with exactly: Output 2\n{}\nend of the message",
        "0123456789abcdef".repeat(6_000)
    );
    let compaction = runtime
        .apply(
            user_message(turn_id, &request, "queue"),
            running(turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(turn_id, &request)),
        )
        .only_action();

    let resumed = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(turn_id, &compaction, "summary"))
                .observe(inputs_reduced_with_cuts(turn_id, 2, None, 1)),
        )
        .only_action();
    let messages = action_messages(&resumed);
    let texts = messages.iter().filter_map(message_text).collect::<Vec<_>>();
    assert!(
        !texts
            .iter()
            .any(|text| text.starts_with(REDUCED_VIEW_HEADER)),
        "nothing is left for a reduced view: {texts:?}"
    );
    let last = messages.last().expect("the rebuilt history has messages");
    assert_eq!(last["role"], "user");
    let cut = message_text(last).expect("the last message has text");
    assert!(cut.starts_with("Reply with exactly: Output 2\n0123456789abcdef"));
    assert!(cut.ends_with("0123456789abcdef\nend of the message"));
    assert!(cut.contains(TRUNCATION_MARKER_END));
    assert!(
        cut.len() > request.len() / 2,
        "the cut keeps most of the room: {} of {} bytes",
        cut.len(),
        request.len()
    );
}
````

</details>

## 回到案例

假设本地估计 800，实际报告 1000，比例为 1.25。相同校正下另一份估计 400 的输入按 500 计算。若服务直接拒绝并未报告用量，就要走拒绝后的缩减逻辑。

[回到第 11 章](../11-context.md)
