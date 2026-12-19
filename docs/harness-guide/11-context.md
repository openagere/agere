# 第 11 章 上下文：压缩与等待

## 跟着案例走 · 长日志把窗口挤满，最新一次回读会被总结掉吗

助手读完几千行构建日志，刚拿到 retries 为 3 的回读结果。下一次请求却装不下。你最担心的是摘要把旧值 2 写进结论，覆盖了刚才那条精确结果。

**先画出路径**

在纸上把消息按时间排开。用括号圈出送去总结的范围，单独标出保留在外面的新结果。再把摘要和保留内容拼回去，检查恢复请求里的顺序、原文与预算。下面的测试只对特定输入布局给出保证。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 旧日志很长 | 标出预计参与总结的范围 | 先判断哪些材料要缩短 |
| 新工具结果刚返回 | 在保留区标出精确文本 | 此处以 rebuild 测试布局为例 |
| 摘要请求过长 | 检查缩小后的估计 | 不要把它算作普通回答失败 |
| 重新组合输入 | 摘要之后找回新结果 | 核对值、顺序和出现次数 |

**只改一个条件**

假设本地估计 800，实际报告 1000，比例为 1.25。相同校正下另一份估计 400 的输入按 500 计算。若服务直接拒绝并未报告用量，就要走拒绝后的缩减逻辑。

**带着这张表读源码**

[从触发压缩到继续请求](source/11-context.md#node-1) → [服务端的反馈怎样修正本地估算](source/11-context.md#node-2) → [摘要被截断时有哪些退路](source/11-context.md#node-3) → [用精确文本验证拼回顺序](source/11-context.md#node-4)

---

> **本章只回答一个问题**：压缩之后，哪些内容还在历史里，哪些才会进入下一次模型请求？
> **前置知识**：[第 07 章 模型输入](07-model-input.md)、[第 10 章 恢复](10-recovery.md)。
> **本章在全书的位置**：第 07 章讲"模型看见了什么"，这一章讲"看不见的时候怎么办"。

---

## 1. 先猜

分支 F：长对话后你手动 `/compact`。

**预测**：

1. 压缩会**删掉**历史里的旧消息吗？
2. 压缩之后，客户端还能翻到压缩前的原文吗？
3. 如果摘要里漏了 `timeout_seconds = 10` 这个约束，模型还能知道它吗？

---

## 2. 三个触发条件

```rust
// harness/core/src/core/features/compaction/request_size.rs
//! The size of the next agent request, as the compaction check sees it.
//!
//! Core estimates a request from its bytes and multiplies the estimate by the
//! correction `r` the provider's reports and refusals measure (see
//! [`EstimateCorrection`]). An exact count, when a Runtime gave one, replaces
//! both (see [`ExactRequestTokens`]).

use super::{
    CompactionBudgets, CompactionInputs, CompactionLimits, EstimateCorrection, ExactRequestTokens,
    RequestRevision,
};
use crate::core::config::HarnessSettings;
use crate::core::error::CoreError;
use crate::core::model_input_budget::estimate_model_input_tokens;
use crate::core::state::HarnessState;
use crate::core::step_protocol::ToolDefinition;
use crate::core::wire::message::{Message, StoredMessage};

/// The least share of its corrected estimate a request is counted at when the
/// provider reported the size of the context it extends.
pub(crate) const MIN_FACTOR: f64 = 0.5;

/// What a compaction works with, given the session's settings, tool
/// catalog and estimate correction.
pub(crate) fn compaction_inputs<'a>(
    settings: &'a HarnessSettings,
    tools: &'a [ToolDefinition],
    correction: EstimateCorrection,
) -> CompactionInputs<'a> {
    CompactionInputs {
        tools,
        budgets: CompactionBudgets::from_settings(&settings.context, correction),
        prompts: &settings.prompts.compaction,
    }
}

pub(crate) fn model_input_reaches_compaction_threshold(
    state: &HarnessState,
) -> Result<bool, CoreError> {
    let Some(limits) = CompactionLimits::from_settings(&state.config().settings.context) else {
        return Ok(false);
    };
    Ok(corrected_model_input_tokens(state)? >= limits.threshold)
}

/// Records what the provider reported for the agent request the current
/// context made.
///
/// Call it before the reply joins the context: the correction compares the
/// reported input with the estimate of the request that was sent. Usage
/// reporting no input measures nothing, as a reply without usage.
pub(crate) fn record_reply_size(
    state: &mut HarnessState,
    input_tokens: Option<u64>,
    context_tokens: Option<u64>,
) -> Result<(), CoreError> {
    let input_tokens = input_tokens.filter(|&tokens| tokens > 0);
    let context_tokens = context_tokens.filter(|_| input_tokens.is_some());
```

**三行读完**：

| 行 | 含义 |
| :--- | :--- |
| `CompactionLimits::from_settings(...)` | 从配置算阈值；算不出来（比如没设）就**不压缩** |
| `corrected_model_input_tokens(state)` | **校准过**的估算值 |
| `>= limits.threshold` | 到阈值就触发 |

**`record_reply_size` 的注释很关键**：

> `Call it before the reply joins the context: the correction compares the reported input with the estimate of the request that was sent.`

**意思**：要在**回复加入上下文之前**记录——因为校准比较的是"提供商报告的数"与"当时那次请求的估算"，回复一进上下文，估算就变了。

---

## 3. 校准因子 `r`：Core 承认自己估不准

这是压缩里最精巧的一段。`overflow.rs` 的模块文档把规则写全了：

```rust
// harness/core/src/core/features/compaction/overflow.rs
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
pub(crate) fn is_context_overflow(error: &ProtocolError) -> bool {
    error.code == CONTEXT_OVERFLOW
}
```

**四条规则，按发生频率排**：

| 什么时候 | `r` 怎么变 |
| :--- | :--- |
| 每次成功的回答之后 | `r = 实际报告的 input ÷ 这次的估算`，**不低于 1** |
| 提供商拒绝（太长） | `r = max(r × 4/3, 窗口 ÷ 被拒的估算)`，然后**重新跑一遍检查** |
| 模型事实或图片投递方式变了 | `r` 归 1，并清掉上次报告的大小与精确计数 |
| 运行时给了精确计数 | 直接用精确计数，**替代** `估算 × r` |

**为什么要有 `r`**：Core 用 `4 字节 ≈ 1 token` 估，遇到 base64 这类内容会严重低估。`r` 就是"我上次估低了多少倍"的修正。

**注意 `REFUSAL_GROWTH = 4/3`**：它是个**下界**——即使窗口数字本身是猜的，反复被拒也能靠这个下界收敛。

**还有一条容易漏的**：`Core reads only that code: it never matches provider messages.` —— Core **只认错误码**，不去匹配提供商的错误文案。因为文案各家长得不一样。

### 3.1 把 `r` 算一遍

```python
# correction_demo.py —— 演示校准因子怎么动
r = 1.0
WINDOW = 100_000

# 场景 1：一次成功的回答，提供商报 input=1200，我们估了 1000
estimate, reported = 1000, 1200
r = max(1.0, reported / estimate)      # 1.2
print("成功回答后 r =", r)

# 场景 2：一次被拒，被拒那次估了 90000
estimate, = (90000,)
r = max(r * (4 / 3), WINDOW / estimate)   # max(1.6, 1.111) = 1.6
print("被拒之后 r =", r)

# 场景 3：换了模型 → 归 1
r = 1.0
print("换模型后 r =", r)
```

跑出来：

```text
成功回答后 r = 1.2
被拒之后 r = 1.6
换模型后 r = 1.0
```

**读法**：`r` 只会因为"成功回答"或"被拒"而变；换模型就归零重来——因为旧测量量的是旧模型。

---

## 4. 摘要请求的三种形态

```rust
// harness/core/src/core/features/compaction/projection.rs
/// The shape of one compaction model request, as the Runtime sees it.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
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
```

**两条路线**：

- `InContext`（默认）：复用 agent 请求的前缀，在后面接一段压缩提示；
- `Standalone`：独立摘要提示 + 纯文本转写，**不带工具、不带推理**。

**失败降级**：`InContext` 失败 → `Standalone`；`Standalone` 失败 → `Failed`；被截断 → `CutOffRetry`（只重试 1 次）→ `Truncate`（保留最长的那段截断文本）。

**`A refusal as too long refits the request within the same phase`**：被拒不是换阶段，是**在同一阶段把请求改小**再试。

---

## 5. 压缩期间来的新消息怎么办

压缩要走一次模型请求，这期间你可能又发了消息。

- Core 侧：`turn::dispatch` 在压缩期间有准入守卫；
- App Server 侧：手动 `/compact` 会**暂存**事件流（Hold），等压缩结束再按顺序放出来。

**所以"压缩中途订阅的人恰好收到一次开始通知"这条是有测试的**——它测的正是这个暂存/重放的时序。

---

## 6. 三个问题，别混

| 问题 | 谁回答 |
| :--- | :--- |
| 消息**条数**变了吗 | 变了（8 条 → 3 条） |
| **输入预算**够了吗 | 由 `估算 × r` 判断 |
| **服务端**拒绝了吗 | `context_overflow` 错误码 |
| 通知**等了多久** | App Server 的 Hold 队列 |

**这四个是不同层的事**，不要用一个观察去推另一个。

---

## 7. 反例：摘要漏了 `timeout_seconds = 10`

假设摘要只写了"用户要求把 retries 改成 3"，没提超时约束。

**后果**：下一次请求里，模型看到的只有摘要 + 尾部消息。如果 `timeout_seconds = 10` 既不在摘要里、也不在尾部消息里，**模型就不知道这个约束了**。

**怎么办**：压缩之后**重新读一次文件**，让新值回到上下文。这也是为什么 `read_file` 是可靠的"重新确认事实"的手段。

**这不说明压缩是错的**——摘要本来就有损。它说明的是：**压缩之后，模型对"历史里的事实"的记忆不可靠，要重新取**。

---

## 8. 压缩的入口：自动与手动

压缩有两个入口，都在 `orchestration.rs` 里：

```rust
// harness/core/src/core/features/compaction/orchestration.rs
//! The compaction steps that read and update the session state: starting a
//! compaction, finishing a summary request, and correcting the estimate when
//! the provider refuses a request as too long.
//!
//! `turn.rs` routes completion events here and applies the resolution each
//! step returns to the turn.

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
```

**两个入口的差别**：

| 入口 | 谁触发 | 带什么 |
| :--- | :--- | :--- |
| `start_automatic_compaction` | Core 自己（到阈值了） | `turn_id` + `iterations` |
| `start_manual_compaction` | 用户（`/compact` 或 `HarnessCommand::Compact`） | `extra_instructions` |

**手动入口能带额外指令**：

```rust
// harness/core/src/core/step_protocol/mod.rs
    Compact {
        extra_instructions: String,
    },
```

**这就是 `/compact 只保留结论` 这种用法的实现**——`extra_instructions` 会被塞进摘要请求里。

**自动入口带 `iterations`**：因为自动压缩发生在回合**中途**（第 N 次迭代），摘要请求回来之后要接着跑原来的回合。

---

## 9. 压缩期间的事件暂存（Hold）

压缩要走一次模型请求，这期间你可能又发了消息。**App Server 侧用 Hold 队列兜住顺序**。

`agere/app_server/_session_api_path.py` 里有 `compact` 与 `release_events`：

```python
# agere/app_server/_session_api_path.py（结构示意）
    async def compact(self, ...) -> ...:
        """发起一次手动压缩；期间的会话事件先暂存。"""
        ...

    def release_events(self) -> None:
        """把 Hold 期间暂存的事件按顺序放出去。"""
        ...
```

**为什么要暂存**：压缩会产出一批事件（开始、摘要、完成）。如果这期间新事件直接流出去，客户端会看到"压缩没开始就先有后续消息"——顺序就乱了。

**所以有两层保护**：

| 层 | 做什么 |
| :--- | :--- |
| **Core** | 压缩期间对新输入有准入守卫（`turn::dispatch`） |
| **App Server** | 手动压缩期间把事件流暂存（Hold），结束再放 |

**测试在哪**：`tests/app_server/test_session_api_compaction_hold.py`，其中
`test_a_subscriber_attaching_while_a_compaction_runs_gets_its_start_once` —— 测的是"压缩中途才连上来的订阅者，恰好收到一次开始通知"。

---

## 10. 自测

1. 为什么 Core 不直接用真实 tokenizer 算？
2. `r` 在什么时候会回到 1？
3. 压缩把 8 条消息变成 3 条——这能证明"省了多少 token"吗？
4. `record_reply_size` 为什么要在回复加入上下文**之前**调用？
5. `InContext` 和 `Standalone` 有什么区别？
6. `SUMMARY_CUT_OFF_RETRIES` 是几？

### 答案

1. 因为 Core **不做 I/O**，也不绑定具体模型。它只能估算，再用提供商报告的数字校准。
2. 当**模型事实**（换模型、改模型参数）或**有效图片投递方式**变化时。因为旧报告量的是旧事实下的请求。
3. **不能。** 条数变化只是投影结果，真实 token 数只有提供商知道；要谈"省了多少"，得看校准后的估算或提供商报告的 usage。
4. 因为校准比较的是"报告的数"与"**当时那次请求的估算**"。回复一进上下文，估算就变了，对不上。
5. `InContext` 复用 agent 请求的前缀（共享前缀，省 token）；`Standalone` 是独立摘要提示 + 纯文本转写，**不带工具、不带推理**。
6. `1`——被截断的摘要只重问一次，之后走 `Truncate`（保留最长的那段截断文本）。

---

## 11. 本章要记住的三句话

1. **触发看"校准后的估算 ≥ 阈值"**，不是看条数。
2. **`r` 是 Core 承认自己估不准的产物**：成功回答后重算，被拒后按 4/3 下界增长，换模型归 1。
3. **压缩只改投影，不改历史**；压缩之后模型对历史事实的记忆不可靠，要重新读。

---

**上一章**：[第 10 章 恢复](10-recovery.md) ｜ **下一章**：[第 12 章 扩展：技能、钩子、插件、MCP 与子代理](12-extensions.md)
