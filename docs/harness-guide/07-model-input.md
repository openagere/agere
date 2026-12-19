# 第 07 章 模型输入：投影、预算与流式

## 跟着案例走 · 同事看见截图，模型却答不出新值

编辑后你只贴了一张终端截图，问重试次数现在是多少。聊天窗口里清清楚楚写着 3。换成不接收图片的模型后，它却只知道这里曾经有张图。先别猜是记忆丢了。

**先画出路径**

从历史里的图片块开始，标出模型支持的输入类型，再画出投影后的块。继续查预算副本怎样计价，最后检查请求构造。历史、预算副本、实际请求分别回答保存了什么、估计多大、发出了什么。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 历史里有截图 | 区分原生图片与资源链接 | 链接可用性需要另查 |
| 模型不接收图片 | 普通图片可能变成占位文字 | 不能据此知道图中数字 |
| 模型能接收图片 | 检查来源与实际交付 | 只有引用时还得拿到字节 |
| 加入两行文本证据 | 查后续请求是否带上它 | 能读懂旧记录仍不代表磁盘未变 |

**只改一个条件**

把截图换成两行纯文本，保留问题和模型。若文本能回答而截图不能，优先检查投影和图片交付。即便模型读懂截图，截图也只证明截取时的内容。

**带着这张表读源码**

[从保存的消息到可发送的内容块](source/07-model-input.md#node-1) → [为什么图片文件大一倍，估算未必翻倍](source/07-model-input.md#node-2) → [请求发出后，怎样理解屏幕上的片段](source/07-model-input.md#node-3) → [补充背景与直接提问有何区别](source/07-model-input.md#node-4)

---

> **本章只回答一个问题**：模型到底看见了什么？工具参数被拆成半截流时，会不会误执行？
> **前置知识**：[第 06 章 Core 状态机](06-core-state.md)。
> **本章在全书的位置**：第 03 章的 ① 提议、第 06 章的 `AwaitingCompletion` 阶段，说的都是"发一次模型请求"。这一章把这次请求拆开：**发什么、多大、怎么流、怎么收尾**。

---

## 1. 先猜

一次模型请求里，会带上：系统指令、工具声明、历史消息、工具结果。

**预测**：

1. 如果历史里有 5 张图片，但当前模型**不能读图**，它会收到什么？会报错吗？会丢消息吗？
2. 模型把工具参数拆成 5 个流式片段发过来，第 3 片之后网络断了。Core 会不会拿半截参数去执行？
3. 压缩之后，`retries` 这个值还在模型能看到的范围里吗？

---

## 2. 投影：同一份历史，按"看的人"裁剪

历史只有一份（`StoredMessage`），但发出去之前要按**接收者能力**投影：

```rust
// harness/core/src/core/model_input_projection.rs
/// Returns the messages one completion request sends, decided from the image
/// input of the model that serves it. The stored history is never changed.
pub(crate) fn project_model_input_messages(
    messages: &[StoredMessage],
    image_delivery: ImageDeliveryMode,
) -> Vec<Message> {
    messages
        .iter()
        .map(|stored| project_model_input_message(&stored.message, image_delivery))
        .collect()
}
```

关键注释：**`The stored history is never changed.`** 投影是只读的，不会改写历史。

读不了图的模型，会拿到一个占位文本：

```rust
// 同一文件
pub(crate) const IMAGE_PLACEHOLDER: &str = "[Image]";

/// Where an image placeholder is read. Each place names a resource the way it
/// names every other resource.
#[derive(Clone, Copy, Debug)]
pub(crate) enum ImagePlaceholderStyle {
    /// Model input, for a model without image input: `[Image] [resource: <uri>]`,
    /// the text an omitted image and its resource get there too.
    ModelInput,
    /// The compaction transcript: `[Image] [resource <uri>]`, as the transcript
    /// renders every other resource.
    Transcript,
}

/// The text read in place of an image: `[Image]`, followed by the resource
/// that holds its bytes when `uri` names one.
pub(crate) fn image_placeholder(uri: Option<&str>, style: ImagePlaceholderStyle) -> String {
    match (uri, style) {
        (None, _) => IMAGE_PLACEHOLDER.to_string(),
        (Some(uri), ImagePlaceholderStyle::ModelInput) => {
            format!("{IMAGE_PLACEHOLDER} [resource: {uri}]")
        }
        (Some(uri), ImagePlaceholderStyle::Transcript) => {
            format!("{IMAGE_PLACEHOLDER} [resource {uri}]")
        }
    }
}
```

**所以第 1 个预测的答案**：不报错、不丢消息——图片变成 `[Image] [resource: <uri>]`，模型还能用工具去打开那个资源。

### 2.1 两种占位样式为什么不一样

| 样式 | 输出 | 用在哪 |
| :--- | :--- | :--- |
| `ModelInput` | `[Image] [resource: <uri>]` | 发给模型的输入 |
| `Transcript` | `[Image] [resource <uri>]` | 压缩时的转写 |

差一个冒号。为什么？因为**压缩转写是纯文本**，它有自己的排版约定（`as the transcript renders every other resource`）——多一个冒号会和其他资源行的格式不一致。

### 2.2 投影的边界在哪

投影只做"按能力裁剪"，**不做**以下事情：

- 不删消息（只是替换图片）；
- 不改历史（`never changed`）；
- 不裁剪 token（那是预算的事）。

**这三条要分开记**：投影 = 形状；预算 = 大小；压缩 = 历史折叠。三件事。

---

## 3. 预算：token 是估算出来的

```rust
// harness/core/src/core/model_input_budget.rs
pub(crate) const APPROX_BYTES_PER_TOKEN: usize = 4;

pub(crate) fn estimate_model_input_tokens(
    messages: &[StoredMessage],
    tools: &[ToolDefinition],
    image_delivery: ImageDeliveryMode,
    image_cost: ImageCostRule,
) -> Result<u64, CoreError> {
    let mut messages = project_model_input_messages(messages, image_delivery);
    let mut image_tokens = 0u64;
    for message in &mut messages {
        image_tokens = image_tokens.saturating_add(budget_message(message, image_cost));
    }
    let estimate = estimate_serialized_tokens(&(messages, tools), "model input")?;
    Ok(estimate.saturating_add(image_tokens))
}

/// Prepares one content block for estimation. A native image returns the token
/// cost its image cost rule gives and must be dropped from the budget copy, so
/// the image file size cannot influence the estimate. Any other block has its
/// model-hidden fields stripped and returns `None`.
fn budget_block(block: &mut ContentBlock, image_cost: ImageCostRule) -> Option<u64> {
    if matches!(block, ContentBlock::Image(_)) {
        return Some(image_cost.image_tokens());
    }
    strip_model_hidden_content_fields(block);
    None
}
```

**三个要点**：

| 要点 | 含义 |
| :--- | :--- |
| `APPROX_BYTES_PER_TOKEN = 4` | 估算口径是 **4 字节 ≈ 1 token**，不是精确分词 |
| 图片按**固定成本**计 | 图片被从预算副本里丢掉，只加 `image_cost.image_tokens()`——**文件大小不影响估算** |
| `strip_model_hidden_content_fields` | 估算前剥掉模型看不见的字段，否则会算多 |

**为什么是估算**：Core 不调 tokenizer（它不做 I/O，也不依赖具体模型）。真实 token 数只有提供商知道；Core 用估算决定"要不要压缩"。

### 3.1 跑一遍估算口径

```python
# budget_demo.py —— 演示 4 字节/token 的口径
def estimate(payload: str, images: int = 0, image_cost: int = 1000) -> int:
    return len(payload.encode("utf-8")) // 4 + images * image_cost

msg = "读一下 settings.toml，告诉我重试次数。"      # 中文，UTF-8 每字 3 字节
print(estimate(msg))                                  # ≈ 15
print(estimate(msg, images=1))                        # ≈ 1015（图片按固定成本）
print(estimate(msg + "x" * 4000))                     # ≈ 1015（多 4KB 文本 ≈ 多 1000 token）
```

**读法**：中文字符在 UTF-8 里是 3 字节，所以"4 字节 ≈ 1 token"对中文其实偏乐观——这正是第 11 章要讲"校准因子 `r`"的原因。

---

## 4. 增量还是全量：`Replace` 与 `Append`

模型输入不是每次都全量重发。`synchronize_model_input` 决定用哪种：

```rust
// harness/core/src/core/session/delivery.rs
    fn synchronize_model_input(
        &mut self,
        actions: &mut [Action],
        source: ModelInputSource<'_>,
    ) -> Result<(), String> {
        let mut updated = false;
        let mut used_compaction_projection = false;
        for action in actions {
            let Action::Completion { effect_id, kind, model_input, .. } = action else {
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
                    /* … 校验 action_id 后全量 Replace … */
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
                    ModelToolCatalogUpdate::Keep { revision: source.tool_catalog_revision }
                } else {
                    ModelToolCatalogUpdate::Replace { /* … */ }
                };
```

**读法**：

| 分支 | 用什么 | 为什么 |
| :--- | :--- | :--- |
| 普通回合 | `message_update_since(self.model_context_cursor, ...)` | **增量**：从上次游标往后取 |
| 压缩 | `ModelMessageUpdate::Replace` | **全量替换**：投影完全变了 |
| 工具目录 | `revision` 比一下 | 没变就 `Keep`，变了才 `Replace` |

**为什么普通回合能增量**：因为上下文是追加式的——上次发过的消息不会变，只有新消息要补。这就是 `model_context_cursor` 的用处（第 06 章 `StepDelivery` 的字段）。

---

## 5. 流式：75 毫秒的合并窗口

提供商把回答拆成很多小片段。Runtime 不能每个片段都往 UI 推一次，也不能憋到最后才发。

```python
# harness/runtimes/python/python/agere_local_harness/agere/_completion.py
_PROVISIONAL_FLUSH_INTERVAL_S = 0.075


class _ProvisionalDeltaEmitter:
    """Coalesce provider chunks into provisional-publication deltas.

    The sink runs while the provider stream is live, so publication is
    best-effort: a sink error is logged and the fragment dropped, never
    surfaced to the model or the turn as a provider failure.
    """

    def __init__(self, action_id: str, turn_id: str, sink: CompletionDeltaSink) -> None:
        self._action_id = action_id
        self._turn_id = turn_id
        self._sink = sink
        self._text = ""
        self._reasoning = ""
        self._last_flush = 0.0
        self._published = False
        # Two producers reach the sink: the provider's chunks and the pump.
        # Fragments append to the entry the projector already holds, so their
        # order is the answer's order -- serialise here rather than leaning on
        # the fairness of a lock two layers down in the runtime.
        self._lock = asyncio.Lock()
        self._pump = asyncio.create_task(self._drain_buffer())

    async def observe(self, delta: ProviderStreamDelta) -> None:
        if not (delta.text or delta.reasoning):
            return
        self._text += delta.text
        self._reasoning += delta.reasoning
        now = time.monotonic()
        if self._published and now - self._last_flush < _PROVISIONAL_FLUSH_INTERVAL_S:
            return
        await self._flush(now)

    async def _drain_buffer(self) -> None:
        """Publish a buffered tail the stream stopped feeding.

        ``observe`` only flushes when a chunk arrives, so without this the last
        fragment of a stalled or finished stream would sit unpublished for as
        long as the stall lasts -- and be lost outright if the user interrupts
        meanwhile. The window bounds staleness instead of the chunk rate doing it.
        """
        while True:
            await asyncio.sleep(_PROVISIONAL_FLUSH_INTERVAL_S)
            if self._text or self._reasoning:
                await self._flush(time.monotonic())
```

**两个机制**：

1. `observe` 把片段累积到 `_text` / `_reasoning`，**距上次刷新不足 75ms 就先不推**；
2. `_drain_buffer` 每 75ms 醒一次，把缓冲的尾巴推出去——否则流一停，最后的片段就永远发不出去（用户一打断就丢了）。

**为什么是"provisional"（临时）**：这些片段是**还没确认**的展示内容。真正的回答以 Core 收到的 `CompletionSucceeded` 为准。所以文档字符串说 `never surfaced to the model or the turn as a provider failure`——推送失败不影响回合。

**`restart()`** 用来在重试前把失败那次的投影清掉。

---

## 6. 结束原因：提供商说的不算数，对齐过才算

Core 只接受"**带 `tool_call` 的结束原因必须有至少一个工具调用**"这一条规则。提供商经常自相矛盾，所以每个 adapter 都要对齐：

```python
# harness/runtimes/python/python/agere_local_harness/agere/adapters/_tool_call_finish.py
"""Match a completion's finish reason to the tool calls it carries.

Core accepts a ``tool_call`` finish only with at least one tool call part, and
tool call parts only with a ``tool_call`` finish. A provider's finish reason can
disagree with what it sent: it can finish with tool calls without sending any,
send tool calls with another finish reason, or send a tool call without a name,
which cannot be run and is dropped. Every adapter reconciles the two here, so
they cannot disagree about the rule, and records each repair it makes.
"""

def align_finish_reason(
    finish_reason: RustCompletionFinishReason | None,
    *,
    kept_tool_calls: int,
    dropped_tool_calls: int,
    source: CompletionSource,
    record: MalformedToolCalls | None = None,
) -> RustCompletionFinishReason:
    """Return the finish reason Core accepts for the tool calls kept.

    ``finish_reason`` is ``None`` when the provider reported none.
    ``dropped_tool_calls`` counts the calls the provider sent without a name.
    When they are all the provider sent, this raises ``UnusableToolCalls`` so
    the retry policy makes another attempt. A ``length`` finish is kept even
    with tool calls: a call cut off by the output limit lets Core discard it
    and ask again. ...
    """
```

**四种修复**：

| 提供商给的 | 实际有 | 怎么办 |
| :--- | :--- | :--- |
| `tool_call` | 一个工具调用都没有 | 改成别的结束原因 |
| 别的结束原因 | 有工具调用 | 改成 `tool_call` |
| 任何 | 有个没名字的工具调用 | 丢掉它（无法运行） |
| `length` | 有工具调用 | **保留 `length`**——让 Core 决定丢弃并重问 |

**为什么 `length` 要保留**：因为"被截断"和"正常调工具"是两件事。保留 `length`，Core 才知道可以重试（见下一节）。

---

## 7. 截断：半截参数到底会不会被执行

Core 侧的两段判断：

```rust
// harness/core/src/core/turn/completion/candidate.rs
fn recovers_from_output_limit(turn: &CandidateTurn, candidate: &CompletionCandidate) -> bool {
    candidate.finish_reason == CompletionFinishReason::Length
        && turn
            .output_limit_recovery
            .allows_retry(turn.output_limit_retries)
        && turn.has_iteration_for_retry()
}

fn output_limit_retry(
    context: &CandidateContext<'_>,
    action_id: String,
    candidate: &CompletionCandidate,
) -> CompletionResolution {
    let output_tokens = candidate.usage.as_ref().map(|usage| usage.output_tokens);
    CompletionResolution::Retry {
        action_id,
        next_iteration: context.turn.iterations + 1,
        feedback: StoredMessage::injected(Message::user(output_limit_recovery::feedback(
            output_limit_recovery::CutOffAt::of(&candidate.message),
            output_tokens,
        ))),
        output_limit: true,
    }
}

/// Without recovery, a completion cut off inside a tool call keeps its tool
/// calls: each runs or reports its own argument error, as for any tool call
fn settle_cut_off_tool_calls(candidate: &mut CompletionCandidate) {
    if candidate.finish_reason == CompletionFinishReason::Length
        && !candidate.message.tool_calls().is_empty()
    {
        candidate.finish_reason = CompletionFinishReason::ToolCall;
    }
}
```

**第 2 个预测的答案**：**不会误执行**。两条路：

1. **能重试**（`recovers_from_output_limit` 为真）→ `CompletionResolution::Retry`，丢弃这次输出，注入一段反馈再问一次；
2. **不能重试** → `settle_cut_off_tool_calls` 把 `Length` 改成 `ToolCall`，让每个工具调用**各自报参数错误**——它仍然会被派发，但会撞上参数校验（第 08 章），不会真的写盘。

> 注意第 2 条：**半截参数不是"不执行"，而是"执行了也会被参数校验挡住"**。这是两层不同的保护。

### 7.1 那"注入的反馈"长什么样

`output_limit_recovery::feedback(...)` 会把"你在哪里被截断"告诉模型。核心逻辑在 `candidate.rs` 里那句：

```rust
/// Without recovery, a completion cut off inside a tool call keeps its tool
/// calls: each runs or reports its own argument error, as for any tool call
```

**读法**：重试时给模型的反馈是"你被截断了，重来一次，必要时把内容拆小"；不重试时就直接让它去撞参数错误。

---

## 8. 一次模型请求的完整数据流

把上面几段串起来：

```text
① Core 决定要发一次模型请求
   └─ Action::Completion { model_input, kind }
        │
② synchronize_model_input
   ├─ 普通回合 → message_update_since(cursor)   （增量 Append）
   ├─ 压缩     → Replace（全量）
   └─ 工具目录 → Keep / Replace（按 revision）
        │
③ 投影：project_model_input_messages(…, image_delivery)
   └─ 图片 → [Image] [resource: <uri>]
        │
④ 预算：estimate_model_input_tokens
   └─ 4 字节 ≈ 1 token，图片固定成本
        │
⑤ Runtime 调提供商（流式）
   └─ _ProvisionalDeltaEmitter 每 75ms 推一次片段给 UI
        │
⑥ 流结束 → align_finish_reason 对齐结束原因
        │
⑦ 回填 Core：CompletionSucceeded / CompletionFailed
   ├─ Length 且可重试 → Retry（丢弃重问）
   └─ Length 不可重试 → settle_cut_off_tool_calls（改 ToolCall）
```

---

## 9. 反例：只收到半段参数且流中断

假设模型输出 `{"path": "settings.toml", "content": "retries = 3`（没闭合），然后流断了。

| 环节 | 会发生什么 |
| :--- | :--- |
| adapter | `align_finish_reason` 按实际工具调用数对齐结束原因 |
| Core | 若 `finish_reason == Length` 且可重试 → 丢弃重问；否则走 `settle_cut_off_tool_calls` |
| 工具参数校验 | JSON 不合法 → 参数错误，不进入执行器 |
| 执行器 | **不会运行** |

**所以判断"会不会误执行"要看两层**：Core 的截断处理 + 工具的参数校验。只看其中一层都不够。

---

## 10. 自测

1. 历史里有 5 张图，当前模型不能读图，它会收到什么？
2. `estimate_model_input_tokens` 为什么不用真实 tokenizer？
3. `_drain_buffer` 如果去掉，会有什么后果？
4. `align_finish_reason` 为什么保留 `length` 而不改成 `tool_call`？
5. `message_update_since` 为什么能只发增量？
6. `[Image] [resource: <uri>]` 和 `[Image] [resource <uri>]` 差在哪？

### 答案

1. 每张图变成 `[Image] [resource: <uri>]`（`ImagePlaceholderStyle::ModelInput`）。**历史本身不变**，只是这次请求的投影变了。
2. 因为 Core **不做 I/O**，也不绑定具体模型；它用 `4 字节 ≈ 1 token` 的估算口径来决定要不要压缩。真实 token 数只有提供商知道。
3. 流一停（或用户一打断），缓冲区里最后的片段就永远发不出去，UI 上表现为"回答少了最后一句"。
4. 因为 `length` 意味着"被截断"——Core 需要据此决定是否重试（`recovers_from_output_limit`）。改成 `tool_call` 就丢了这个信息。
5. 因为上下文是追加式的：上次发过的消息不会变，只有新消息要补。`model_context_cursor` 记着上次取到哪。
6. 冒号。`ModelInput` 样式多一个冒号，`Transcript` 样式没有——后者是压缩转写用的排版约定，要和其他资源行一致。

---

## 11. 本章要记住的三句话

1. **投影只读**：同一份历史，按接收者能力裁剪；图片对不能读图的模型变成占位文本。
2. **预算是估算**：`4 字节 ≈ 1 token`，图片按固定成本，文件大小不影响估算。
3. **半截参数不会误执行**：先看 Core 的截断处理（重试 or 转成工具调用），再看工具的参数校验。

---

**上一章**：[第 06 章 Core 状态机](06-core-state.md) ｜ **下一章**：[第 08 章 工具与权限：谁决定写、谁真的写](08-tools-permissions.md)
