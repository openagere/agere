# 07 源码精读 · 同事看见截图，模型却答不出新值

[返回本章案例](../07-model-input.md) · [全书目录](../README.md)

从历史里的图片块开始，标出模型支持的输入类型，再画出投影后的块。继续查预算副本怎样计价，最后检查请求构造。历史、预算副本、实际请求分别回答保存了什么、估计多大、发出了什么。

1. [从保存的消息到可发送的内容块](#node-1)
2. [为什么图片文件大一倍，估算未必翻倍](#node-2)
3. [请求发出后，怎样理解屏幕上的片段](#node-3)
4. [补充背景与直接提问有何区别](#node-4)

<a id="node-1"></a>

## 1. 从保存的消息到可发送的内容块

同一张图片出现在普通消息和工具返回中时，两条路径都要考虑模型能力。若看到链接文字，先分辨它原来就是链接，还是图片退化后留下的线索。

实现 · [`harness/core/src/core/model_input_projection.rs`](../../../harness/core/src/core/model_input_projection.rs#L1-L168) · 第 1–168 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use std::borrow::Cow;

use rmcp::model::ImageContent;

use crate::core::config::ImageDeliveryMode;
use crate::core::wire::content::{
    ContentBlock, IMAGE_SOURCE_META_KEY, ImageSource, ResourceContents,
};
use crate::core::wire::message::{AssistantPart, Message, StoredMessage};

/// What a model that takes no image input receives for an image.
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
// 导读 · 占位文字只记录曾有图片。
// 导读 · 若还留下链接，模型可能另行请求资源，不能从占位符读出像素。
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

/// Returns the messages one completion request sends, decided from the image
/// input of the model that serves it. The stored history is never changed.
// 导读 · 对每条存储消息做投影，留意返回类型已经变化。
pub(crate) fn project_model_input_messages(
    messages: &[StoredMessage],
    image_delivery: ImageDeliveryMode,
) -> Vec<Message> {
    messages
        .iter()
        .map(|stored| project_model_input_message(&stored.message, image_delivery))
        .collect()
}

/// Returns the block a model receives in place of `block`. The same rule
/// holds wherever the block sits, in a message or a tool result:
///
/// - A model that reads images gets an image as is, and an embedded resource
///   that holds an image as that image, without a source key: its bytes are
///   already there.
/// - A model without image input gets `[Image]` for an image, and `[Image]`
///   followed by its link text for an embedded image or a source image, so it
///   can still open the resource with a tool.
/// - A source image stays as is for a model that reads images: the Runtime
///   puts its bytes in.
/// - A resource link stays a link for every model, a web image's included.
///
/// The result borrows `block` unless the rule replaces it.
// 导读 · 按普通图片、内嵌资源、外部来源分三列，再分别填入支持和不支持图片时的分支。
pub(crate) fn project_model_input_content(
    block: &ContentBlock,
    image_delivery: ImageDeliveryMode,
) -> Cow<'_, ContentBlock> {
    match (image_delivery, block) {
        (ImageDeliveryMode::Native, ContentBlock::Resource(resource)) => {
            match embedded_image(&resource.resource) {
                Some((_, blob, mime_type)) => {
                    let mut image = ImageContent::new(blob, mime_type.to_ascii_lowercase());
                    image.annotations = resource.annotations.clone();
                    if let ResourceContents::BlobResourceContents { meta, .. } = &resource.resource
                    {
                        image.meta = meta.clone();
                    }
                    if let Some(outer_meta) = &resource.meta {
                        image
                            .meta
                            .get_or_insert_default()
                            .0
                            .extend(outer_meta.0.clone());
                    }
                    if let Some(meta) = &mut image.meta {
                        meta.0.remove(IMAGE_SOURCE_META_KEY);
                    }
                    image.meta.take_if(|meta| meta.0.is_empty());
                    Cow::Owned(ContentBlock::Image(image))
                }
                None => Cow::Borrowed(block),
            }
        }
        (ImageDeliveryMode::WithoutImageInput, ContentBlock::Image(_)) => {
            Cow::Owned(ContentBlock::text(image_placeholder(
                ImageSource::of(block).map(|ImageSource::Uri(uri)| uri),
                ImagePlaceholderStyle::ModelInput,
            )))
        }
        (ImageDeliveryMode::WithoutImageInput, ContentBlock::Resource(resource)) => {
            match embedded_image(&resource.resource) {
                Some((uri, _, _)) => Cow::Owned(ContentBlock::text(image_placeholder(
                    Some(uri),
                    ImagePlaceholderStyle::ModelInput,
                ))),
                None => Cow::Borrowed(block),
            }
        }
        _ => Cow::Borrowed(block),
    }
}

/// Whether `block` is an image the model would read as one: an image block, or
/// an embedded resource whose content is an image.
pub(crate) fn is_image_content(block: &ContentBlock) -> bool {
    match block {
        ContentBlock::Image(_) => true,
        ContentBlock::Resource(resource) => embedded_image(&resource.resource).is_some(),
        _ => false,
    }
}

/// The uri, base64 data and media type of an embedded resource that holds an
/// image.
// 导读 · 内嵌图片已有字节，追踪转换后是否还需要来源键。
pub(crate) fn embedded_image(resource: &ResourceContents) -> Option<(&str, &str, &str)> {
    match resource {
        ResourceContents::BlobResourceContents {
            uri,
            blob,
            mime_type: Some(mime_type),
            ..
        } if mime_type
            .get(..6)
            .is_some_and(|prefix| prefix.eq_ignore_ascii_case("image/")) =>
        {
            Some((uri, blob, mime_type))
        }
        _ => None,
    }
}

// 导读 · 工具结果内部也可能有图片。
// 导读 · 只检查最外层用户消息会漏掉这一类。
fn project_model_input_message(message: &Message, image_delivery: ImageDeliveryMode) -> Message {
    let mut message = message.clone();
    match &mut message {
        Message::System { content }
        | Message::User { content, .. }
        | Message::Tool { content, .. } => {
            for block in content {
                if let Cow::Owned(projected) = project_model_input_content(block, image_delivery) {
                    *block = projected;
                }
            }
        }
        Message::Assistant { content } => {
            for part in content {
                if let AssistantPart::Content(block) = part
                    && let Cow::Owned(projected) =
                        project_model_input_content(block, image_delivery)
                {
                    *block = projected;
                }
            }
        }
    }
    message
}
````

</details>

<a id="node-2"></a>

## 2. 为什么图片文件大一倍，估算未必翻倍

把估计拆成两笔。第一笔按处理后的消息与工具定义估算，第二笔是单独计算的图片成本。若预算副本仍保留大段图片编码，第一笔就可能重复算入图片。

实现 · [`harness/core/src/core/model_input_budget.rs`](../../../harness/core/src/core/model_input_budget.rs#L1-L343) · 第 1–343 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use serde::Serialize;

use crate::core::config::{ImageCostRule, ImageDeliveryMode};
use crate::core::error::CoreError;
use crate::core::model_input_projection::project_model_input_messages;
use crate::core::step_protocol::ToolDefinition;
use crate::core::wire::content::{ContentBlock, strip_model_hidden_content_fields};
use crate::core::wire::message::{
    AssistantPart, AssistantSemanticPart, Message, StoredMessage, ToolArguments,
};

pub(crate) const APPROX_BYTES_PER_TOKEN: usize = 4;

// 导读 · 先投影再估算。
// 导读 · 工具定义也参加序列化，用户只发几个字仍可能对应较大的输入。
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
// 导读 · 图片按单独规则计价，在预算副本中移除后避免把编码字节重复计价。
fn budget_block(block: &mut ContentBlock, image_cost: ImageCostRule) -> Option<u64> {
    if matches!(block, ContentBlock::Image(_)) {
        return Some(image_cost.image_tokens());
    }
    strip_model_hidden_content_fields(block);
    None
}

/// Prepares a message budget copy and returns the token cost of the native
/// images it removed.
fn budget_message(message: &mut Message, image_cost: ImageCostRule) -> u64 {
    let mut image_tokens = 0u64;
    match message {
        Message::System { content } | Message::User { content, .. } => {
            budget_contents(content, image_cost, &mut image_tokens);
        }
        Message::Assistant { content } => content.retain_mut(|part| match part {
            AssistantPart::Content(block) => {
                keep_budgeted_block(block, image_cost, &mut image_tokens)
            }
            AssistantPart::Semantic(AssistantSemanticPart::Reasoning { meta, .. }) => {
                *meta = None;
                true
            }
            AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                arguments, meta, ..
            }) => {
                // The wire sends `raw`; `value` repeats it parsed.
                if let ToolArguments::Json { value, .. } = arguments {
                    *value = serde_json::Value::Null;
                }
                *meta = None;
                true
            }
        }),
        Message::Tool { content, meta, .. } => {
            budget_contents(content, image_cost, &mut image_tokens);
            *meta = None;
        }
    }
    image_tokens
}

// 导读 · 内容块经过筛选时把保留下来的文本与另计的图片费用分别记账。
fn budget_contents(
    content: &mut Vec<ContentBlock>,
    image_cost: ImageCostRule,
    image_tokens: &mut u64,
) {
    content.retain_mut(|block| keep_budgeted_block(block, image_cost, image_tokens));
}

/// Returns whether the block stays in the budget copy, adding the cost of a
/// removed image to `image_tokens`.
fn keep_budgeted_block(
    block: &mut ContentBlock,
    image_cost: ImageCostRule,
    image_tokens: &mut u64,
) -> bool {
    let Some(tokens) = budget_block(block, image_cost) else {
        return true;
    };
    *image_tokens = image_tokens.saturating_add(tokens);
    false
}

pub(crate) fn estimate_serialized_tokens(
    value: &impl Serialize,
    label: &str,
) -> Result<u64, CoreError> {
    let bytes = serde_json::to_vec(value)
        .map_err(|error| CoreError::invariant(format!("{label} cannot be measured: {error}")))?
        .len();
    Ok(u64::try_from(bytes.div_ceil(APPROX_BYTES_PER_TOKEN)).unwrap_or(u64::MAX))
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    const TEST_IMAGE_COST: ImageCostRule = ImageCostRule::Fixed { tokens: 8_192 };

    #[test]
    // 导读 · 元数据对照实验用来判断哪些字段只服务于本地记录。
    fn excludes_assistant_and_tool_message_metadata() {
        let metadata = "x".repeat(10_000);
        let with_metadata = messages_with_metadata(Some(&metadata));
        let without_metadata = messages_with_metadata(None);

        assert_ne!(with_metadata, without_metadata);

        assert_eq!(
            estimate_model_input_tokens(
                &with_metadata,
                &[],
                ImageDeliveryMode::Native,
                TEST_IMAGE_COST
            )
            .expect("model input with metadata serializes"),
            estimate_model_input_tokens(
                &without_metadata,
                &[],
                ImageDeliveryMode::Native,
                TEST_IMAGE_COST
            )
            .expect("model input without metadata serializes")
        );
    }

    #[test]
    // 导读 · 工具参数会影响后续理解。
    // 导读 · 同样的工具名，参数变长也会改变预算。
    fn counts_tool_call_arguments_as_sent() {
        let call_with = |arguments: serde_json::Value| {
            StoredMessage::visible(
                serde_json::from_value(json!({
                    "role": "assistant",
                    "content": [{
                        "type": "tool_call",
                        "id": "call-1",
                        "name": "lookup",
                        "arguments": arguments,
                    }],
                }))
                .expect("assistant message is valid"),
            )
        };
        let estimate = |message: StoredMessage| {
            estimate_model_input_tokens(&[message], &[], ImageDeliveryMode::Native, TEST_IMAGE_COST)
                .expect("tool call serializes")
        };
        let query = "x".repeat(4_000);
        let value = json!({"query": query});
        let raw = value.to_string();

        let both = estimate(call_with(
            json!({"type": "json", "raw": raw, "value": value}),
        ));
        let empty = estimate(call_with(json!({"type": "json", "raw": "", "value": {}})));
        let escaped = estimate(call_with(json!({
            "type": "json",
            "raw": raw.replace('x', "\\u0078"),
            "value": value,
        })));

        let argument_tokens = both - empty;
        assert!(
            (1_000..1_010).contains(&argument_tokens),
            "{argument_tokens}"
        );
        assert!(escaped - empty > 6 * argument_tokens, "{escaped}");
    }

    #[test]
    fn fixed_image_cost_is_independent_of_image_size() {
        let small = user_message_with_image(&"a".repeat(1_000));
        let large = user_message_with_image(&"a".repeat(5_000_000));

        let small_estimate =
            estimate_model_input_tokens(&[small], &[], ImageDeliveryMode::Native, TEST_IMAGE_COST)
                .expect("small image model input serializes");
        let large_estimate =
            estimate_model_input_tokens(&[large], &[], ImageDeliveryMode::Native, TEST_IMAGE_COST)
                .expect("large image model input serializes");

        assert_eq!(small_estimate, large_estimate);
    }

    #[test]
    fn an_embedded_image_costs_its_image_cost_not_its_base64_length() {
        let embedded = |blob_len: usize| -> ContentBlock {
            serde_json::from_value(json!({
                "type": "resource",
                "resource": {
                    "uri": "file:///workspace/shot.png",
                    "mimeType": "image/png",
                    "blob": "a".repeat(blob_len),
                },
            }))
            .expect("embedded image is valid")
        };

        let estimate = |blob_len: usize| {
            let message = StoredMessage::visible(Message::user(vec![embedded(blob_len)]));
            estimate_model_input_tokens(&[message], &[], ImageDeliveryMode::Native, TEST_IMAGE_COST)
                .expect("embedded image is measured")
        };

        let small = estimate(1_000);
        assert_eq!(small, estimate(5_000_000));
        assert!(small >= TEST_IMAGE_COST.image_tokens());
        assert!(small < TEST_IMAGE_COST.image_tokens() + 100, "{small}");
    }

    #[test]
    fn fixed_image_cost_charges_the_constant_per_native_image() {
        let without_images = user_message_with_image_data(0);
        let one_image = user_message_with_image_data(1);
        let two_images = user_message_with_image_data(2);

        let without_estimate = estimate_model_input_tokens(
            &[without_images],
            &[],
            ImageDeliveryMode::Native,
            TEST_IMAGE_COST,
        )
        .expect("image-free model input serializes");
        let one_estimate = estimate_model_input_tokens(
            &[one_image],
            &[],
            ImageDeliveryMode::Native,
            TEST_IMAGE_COST,
        )
        .expect("single-image model input serializes");
        let two_estimate = estimate_model_input_tokens(
            &[two_images],
            &[],
            ImageDeliveryMode::Native,
            TEST_IMAGE_COST,
        )
        .expect("two-image model input serializes");

        assert_eq!(
            one_estimate - without_estimate,
            TEST_IMAGE_COST.image_tokens()
        );
        assert_eq!(two_estimate - one_estimate, TEST_IMAGE_COST.image_tokens());
    }

    #[test]
    fn each_native_image_costs_what_the_rule_says() {
        let one_image = user_message_with_image_data(1);
        let estimate = |tokens| {
            estimate_model_input_tokens(
                std::slice::from_ref(&one_image),
                &[],
                ImageDeliveryMode::Native,
                ImageCostRule::Fixed { tokens },
            )
            .expect("single-image model input serializes")
        };

        assert_eq!(estimate(9_000) - estimate(1_000), 8_000);
    }

    fn user_message_with_image(data: &str) -> StoredMessage {
        user_message_with_images(data, 1)
    }

    fn user_message_with_image_data(images: usize) -> StoredMessage {
        user_message_with_images(&"a".repeat(1_000), images)
    }

    fn user_message_with_images(data: &str, images: usize) -> StoredMessage {
        let content = (0..images)
            .map(|_| {
                json!({
                    "type": "image",
                    "data": data,
                    "mimeType": "image/png",
                })
            })
            .chain(std::iter::once(
                json!({"type": "text", "text": "look at this"}),
            ))
            .collect::<Vec<_>>();
        StoredMessage::visible(
            serde_json::from_value(json!({
                "role": "user",
                "content": content,
            }))
            .expect("user message is valid"),
        )
    }

    fn messages_with_metadata(metadata: Option<&str>) -> Vec<StoredMessage> {
        let metadata = metadata.map(|value| json!({"provider.example/value": value}));

        vec![
            StoredMessage::visible(
                serde_json::from_value(json!({
                    "role": "assistant",
                    "content": [
                        {
                            "type": "reasoning",
                            "content": [{"type": "text", "text": "thinking"}],
                            "_meta": metadata,
                        },
                        {
                            "type": "tool_call",
                            "id": "call-1",
                            "name": "lookup",
                            "arguments": {"type": "json", "raw": "{}", "value": {}},
                            "_meta": metadata,
                        },
                    ],
                }))
                .expect("assistant message is valid"),
            ),
            StoredMessage::visible(
                serde_json::from_value(json!({
                    "role": "tool",
                    "tool_call_id": "call-1",
                    "name": "lookup",
                    "outcome": "success",
                    "content": [{"type": "text", "text": "result"}],
                    "_meta": metadata,
                }))
                .expect("tool message is valid"),
            ),
        ]
    }
}
````

</details>

<a id="node-3"></a>

## 3. 请求发出后，怎样理解屏幕上的片段

观察一次重试时同时写下请求次数与已交付文本。若服务拒绝旧凭据，代码还要看是否获得了不同版本的替换凭据。盲目用同一凭据反复发送无法解决这类问题。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_completion.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_completion.py#L89-L518) · 第 89–518 行

<details>
<summary>展开带中文注释的源码</summary>

````python
def invalid_api_key_message(api_key_source: str | None) -> str:
    """The rejection sentence, naming where the key came from.

    ``api_key_source`` is the Host's description of the origin, such as
    "env var MISTRAL_API_KEY" or "the keyring": which places a credential can
    come from is the Host's knowledge, not the Harness's.
    """
    if not api_key_source:
        return INVALID_API_KEY_MESSAGE
    return f"Invalid API key (from {api_key_source}). Please check your API key and try again."


_REJECTION_REASONS: dict[int, ProviderRejectionReason] = {
    HTTPStatus.UNAUTHORIZED: "http_unauthorized",
    HTTPStatus.FORBIDDEN: "http_forbidden",
}

# Publication window for provisional completion fragments. The first fragment
# goes out immediately so visible output appears as soon as the model starts
# answering; later fragments coalesce into one sink call per window so the
# projection's cost stays flat no matter how fast the provider chunks.
_PROVISIONAL_FLUSH_INTERVAL_S = 0.075


# 导读 · 暂存的增量可能尚未交给观察者。
# 导读 · 排查延迟要区分提供方产生内容与本地发出内容。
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

    # 导读 · 重试时看哪些缓冲状态被重置。
    # 导读 · 把两次尝试的片段直接拼起来可能得到不存在的回答。
    async def restart(self) -> None:
        """Discard the failed attempt's projected output before a retry."""
        async with self._lock:
            if not self._published and not (self._text or self._reasoning):
                return
            self._text = ""
            self._reasoning = ""
            self._published = False
            self._last_flush = time.monotonic()
            await self._emit(
                CompletionDelta(
                    action_id=self._action_id, turn_id=self._turn_id, restart=True
                )
            )

    async def aclose(self) -> None:
        """Stop the pump and publish whatever it had not yet sent.

        On success the flush is redundant -- the committed entry supersedes the
        projection moments later. On failure or on the interrupt that cancelled
        the stream, it is what keeps the tail of a half-finished answer on
        screen, so the turn settles the whole of what the model produced rather
        than a truncation.
        """
        self._pump.cancel()
        with suppress(asyncio.CancelledError):
            await self._pump
        try:
            await self._flush(time.monotonic())
        finally:
            self._text = ""
            self._reasoning = ""

    async def _flush(self, now: float) -> None:
        async with self._lock:
            self._last_flush = now
            text, reasoning = self._text, self._reasoning
            if not (text or reasoning):
                return
            # The opening fragment resets the action's projection: a recovered or
            # re-dispatched completion carries the same action id, and its stream
            # restates content from the beginning rather than continuing where the
            # abandoned attempt stopped.
            restart = not self._published
            await self._emit(
                CompletionDelta(
                    action_id=self._action_id,
                    turn_id=self._turn_id,
                    text=text,
                    reasoning=reasoning,
                    restart=restart,
                )
            )
            # Dropped from the buffer only once the sink has taken it. A cancel
            # mid-send therefore leaves the fragment for ``aclose`` to resend
            # rather than losing it, and cannot hand back one the projector
            # already applied. ``observe`` appends while the sink runs, so trim
            # the prefix that went out instead of clearing.
            self._text = self._text[len(text) :]
            self._reasoning = self._reasoning[len(reasoning) :]
            self._published = True

    async def _emit(self, delta: CompletionDelta) -> None:
        try:
            await self._sink(delta)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Could not project provisional completion content", exc_info=True
            )


# 导读 · 从请求入口往下追踪模型配置和观察者。
# 导读 · 这里只展示适配器路径，线上载荷还取决于具体提供方。
async def execute_completion(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    config: LocalRuntimeAdapterConfig,
    retry_sink: ProviderRetrySink | None = None,
    delta_sink: CompletionDeltaSink | None = None,
) -> RustCompletionSucceededEvent | RustCompletionFailedEvent:
    route = request_route(action, config)
    request_config = _request_config(action, config, route)
    # A standalone compaction request carries the history as a transcript and
    # runs without tools and without reasoning, so it shares nothing with the
    # in-context request that failed and cannot be answered from its cache.
    if action.purpose == "compaction" and action.request == "standalone":
        tools = []
    try:
        credential = await _wait_for_credential(config, action, retry_sink)
    except Exception as exc:
        # A resolver is not allowed to fail the turn with an untyped error.
        return _logged_failure(
            action,
            _stream_failed_event(action, exc, provider=config.provider, route=route),
            cause=exc,
            elapsed_s=None,
        )
    if isinstance(credential, ProviderAuthRequired):
        return _auth_required_event(action, credential)

    messages = without_oversized_images(messages)

    # Emit before the provider call and outside the try so a sink error is not
    # misclassified as a provider stream failure.
    _emit_request_sent(action, messages, config, route)
    started = time.perf_counter()

    # Built last: the emitter owns a publication task that only ``aclose`` stops,
    # so no return may sit between here and the block whose ``finally`` closes it.
    # ``CompletionDelta.turn_id`` says why a turn is required, and the protocol
    # already guarantees agent calls carry one; this narrows rather than checks.
    emitter = (
        _ProvisionalDeltaEmitter(action.action_id, action.turn_id, delta_sink)
        if delta_sink is not None
        and action.purpose == "agent"
        and action.turn_id is not None
        else None
    )

    reasoning_watch = _reasoning_watch(action, config)
    # Whether this call's retry notice is up, so its end can take it down.
    retry_shown = False

    # 导读 · 记录重试边界。
    # 导读 · 同一次业务提问下可以出现多次发送尝试。
    async def on_retry(retry: ProviderRetry | None) -> None:
        nonlocal retry_shown
        # Only a real retry restarts the projection; a ``None`` payload is the
        # "recovered" signal the adapters send once an attempt succeeds.
        if retry is not None and emitter is not None:
            await emitter.restart()
        if retry is not None and reasoning_watch is not None:
            reasoning_watch.restart()
        if retry_sink is None or action.turn_id is None:
            return
        retry_shown = retry is not None
        try:
            await retry_sink(
                turn_id=action.turn_id, call_id=action.action_id, retry=retry
            )
        except Exception:
            logger.warning("Could not report provider retry", exc_info=True)

    retry_observer = (
        on_retry
        if (retry_sink is not None and action.turn_id is not None)
        or emitter is not None
        or reasoning_watch is not None
        else None
    )
    on_delta = (
        emitter.observe
        if emitter is not None
        else reasoning_watch.observe
        if reasoning_watch is not None
        else None
    )
    malformed = MalformedToolCalls()
    succeeded = False
    # The credential the request carries; a refused one may be replaced once.
    sent = _SentCredential(credential)
    try:
        result = await _call_with_replay(
            lambda current: _call_provider(
                action,
                messages,
                tools,
                request_config,
                current,
                route,
                on_retry=retry_observer,
                on_delta=on_delta,
                malformed=malformed,
            ),
            sent,
            lambda exc: _replacement_after_refusal(
                action,
                exc,
                config,
                sent.credential,
                route,
                retry_sink,
                elapsed_s=time.perf_counter() - started,
            ),
            on_replay=lambda: _before_replay(emitter, reasoning_watch, on_retry),
        )
        if isinstance(result, RustCompletionFailedEvent):
            return result
        succeeded = True
    except CompactionReasoningLimitExceeded as stopped:
        succeeded = True
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=_reasoning_cut_off_result(stopped, messages, tools),
        )
    except Exception as exc:
        if isinstance(exc, ProviderRefusal) and emitter is not None:
            # Text streamed before a refusal is not an answer. Withdraw it, as a
            # retry does, instead of letting the failed turn settle it.
            await emitter.restart()
        return await _call_failure(
            action,
            exc,
            config,
            sent.credential,
            route,
            elapsed_s=time.perf_counter() - started,
        )
    finally:
        if emitter is not None:
            await emitter.aclose()
        # A call that fails for good after announcing a retry is not recovered,
        # so nothing else takes its notice down before the Turn goes on.
        if retry_shown:
            await on_retry(None)
        _report_malformed_tool_calls(
            action, config, route, malformed, succeeded=succeeded
        )
    # Reported once the call succeeded, so the input a Host holds always pairs
    # with the usage this result reports; outside the try so a sink error is not
    # misclassified as a provider stream failure.
    _emit_model_request(action, messages, tools, config)
    return RustCompletionSucceededEvent(action_id=action.action_id, result=result)


@dataclass(slots=True)
class _SentCredential:
    """The credential the current request carries."""

    credential: ProviderCredentialSnapshot


# 导读 · 重新发起请求之前检查触发条件。
# 导读 · 不要将所有失败都归结为输入过长。
async def _call_with_replay(
    call: Callable[[ProviderCredentialSnapshot], Awaitable[RustCompletionResult]],
    sent: _SentCredential,
    replacement_after_refusal: Callable[
        [Exception], Awaitable[ProviderCredentialSnapshot | RustCompletionFailedEvent]
    ],
    *,
    on_replay: Callable[[], Awaitable[None]],
) -> RustCompletionResult | RustCompletionFailedEvent:
    """Run ``call``, replaying it once with a replacement credential when the
    provider refuses the one it sent with HTTP 401.

    Any other failure, and a refusal of the replay, propagates.
    """
    try:
        return await call(sent.credential)
    except Exception as exc:
        if (
            credential_rejection(read_provider_failure(exc), sent.credential)
            != "http_unauthorized"
        ):
            raise
        replacement = await replacement_after_refusal(exc)
    if isinstance(replacement, RustCompletionFailedEvent):
        return replacement
    await on_replay()
    sent.credential = replacement
    return await call(replacement)


async def _before_replay(
    emitter: _ProvisionalDeltaEmitter | None,
    reasoning_watch: _ReasoningWatch | None,
    on_retry: Callable[[ProviderRetry | None], Awaitable[None]],
) -> None:
    """Withdraw a refused attempt's output before its replay, as a retry does,
    and the retry notice it may have left up: a retry that ends in a refusal
    is never recovered, so nothing else clears it.
    """
    if emitter is not None:
        await emitter.restart()
    if reasoning_watch is not None:
        reasoning_watch.restart()
    await on_retry(None)


async def _call_provider(
    action: RustLLMCallAction,
    messages: list[RustMessage],
    tools: Sequence[RustToolDefinition],
    request_config: LocalRuntimeAdapterConfig,
    credential: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    *,
    on_retry: Callable[[ProviderRetry | None], Awaitable[None]] | None,
    on_delta: Callable[[ProviderStreamDelta], Awaitable[None]] | None,
    malformed: MalformedToolCalls,
) -> RustCompletionResult:
    """Run the completion on the configured backend with ``credential``."""
    metadata = provider_metadata(request_config, action.purpose, action.iteration)
    if request_config.backend == "generic":
        return await execute_generic_completion(
            messages,
            tools,
            request_config,
            credential,
            route=route,
            metadata=metadata,
            on_retry=on_retry,
            on_delta=on_delta,
            malformed=malformed,
        )
    raise ValueError(f"Unsupported completion backend: {request_config.backend}")


# 导读 · 替换凭据的路径只需核对是否发生切换，诊断材料中不要记录凭据值。
async def _replacement_after_refusal(
    action: RustLLMCallAction,
    exc: Exception,
    config: LocalRuntimeAdapterConfig,
    sent: ProviderCredentialSnapshot,
    route: LocalModelRoute,
    retry_sink: ProviderRetrySink | None,
    *,
    elapsed_s: float,
) -> ProviderCredentialSnapshot | RustCompletionFailedEvent:
    """The credential to replay a request the provider refused with HTTP 401,
    or the call's failure when there is none.

    A credential can expire while its request is in flight, for example when
    the computer sleeps during a long stream and the retry after the wake
    sends it again. Its owner may already hold a replacement, or issue one
    when told of the refusal. Only a credential whose revision changed is
    replayed, and only once: an unchanged credential, such as a static API
    key, or a second refusal fails the call as before. When the owner instead
    answers ``ProviderAuthRequired``, its typed reason, retryability and
    message are surfaced directly (for example, an expired sign-in or a
    credential that stays unavailable past the wait).
    """
    await config.credentials.reject(
        observed_revision=sent.revision, reason="http_unauthorized"
    )
    try:
        replacement = await _wait_for_credential(config, action, retry_sink)
    except Exception:
        logger.warning("Could not resolve a replacement credential", exc_info=True)
        replacement = None
    if (
        isinstance(replacement, ProviderCredentialSnapshot)
        and replacement.revision != sent.revision
    ):
        logger.info(
            "Provider refused credential revision %s; replaying the request once "
            "with revision %s (turn_id=%s action_id=%s)",
            sent.revision,
            replacement.revision,
            action.turn_id,
            action.action_id,
        )
        return replacement
    failure_event = _refusal_failure_event(
        action,
        exc,
        config,
        sent,
        route,
        "http_unauthorized",
        replacement if isinstance(replacement, ProviderAuthRequired) else None,
    )
    return _logged_failure(action, failure_event, cause=exc, elapsed_s=elapsed_s)
````

</details>

<a id="node-4"></a>

## 4. 补充背景与直接提问有何区别

把“超时保持 10 秒”当作额外背景。空闲时单独送入与执行中补入的生命周期不同。先对照 turn_started，再查钩子拿到的消息，避免从界面缺一行推断背景丢失。

测试 · [`harness/core/src/tests/acceptance_scenarios/context_input.rs`](../../../harness/core/src/tests/acceptance_scenarios/context_input.rs#L1-L192) · 第 1–192 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use super::*;

fn context_input(turn_id: &str, mode: &str, text: Option<&str>) -> Value {
    let mut command = json!({"type": "context_input", "turn_id": turn_id, "mode": mode});
    if let Some(text) = text {
        command["content"] = json!([{"type": "text", "text": text}]);
    }
    command
}

fn context_turn_started(turn_id: &str, content: Value) -> Value {
    json!({
        "type": "turn_started",
        "turn_id": turn_id,
        "content": content,
        "input_kind": "context",
    })
}

/// *Prepare*: An idle session.
/// *Do*: Queue a context input with content.
/// *Assert*: Core starts a context turn with one injected context message.
#[test]
// 导读 · 只带上下文启动回合时，找出开始事件和新增内容。
fn queued_context_input_starts_a_turn() {
    // Prepare
    let turn_id = "turn-ctx-queue";
    let mut runtime = SynchronousRuntime::new(config());

    // Do
    let completion = runtime
        .apply(
            context_input(turn_id, "queue", Some("CI failed on main")),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_turn_started(
                    turn_id,
                    json!([{"type": "text", "text": "CI failed on main"}]),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[model_system(), model_context_text("CI failed on main")],
    );
    runtime.finish_turn_with_text(turn_id, &completion, "looking at CI");
}

/// *Prepare*: A user turn with one model completion in flight.
/// *Do*: Steer it with a context input, restore from checkpoint, then finish the completion.
/// *Assert*: The context survives restore, extends the same turn, and emits no `turn_steered`.
#[test]
// 导读 · 已有回合中补充背景时检查哪些事件没有发出。
// 导读 · 界面缺少普通插话提示不等于背景被丢弃。
fn steered_context_input_extends_the_turn_without_turn_steered() {
    // Prepare
    let turn_id = "turn-ctx-steer";
    let mut runtime = SynchronousRuntime::new(config());
    let original = runtime.start_turn(turn_id, "fix the build");

    // Do
    runtime.apply(
        context_input(turn_id, "steer", Some("CI failed again")),
        running(turn_id).keep(&original),
    );
    runtime.restart_from_checkpoint();
    let follow_up = runtime
        .apply(
            text_completion(&original, "pushed a fix"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(turn_id, &original, "pushed a fix")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &follow_up,
        "replace",
        &[
            model_system(),
            model_user_text("fix the build"),
            model_assistant_text("pushed a fix"),
            model_context_text("CI failed again"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &follow_up, "fixed again");
}

/// *Prepare*: A session with a pre-agent hook.
/// *Do*: Queue a context input, restore from checkpoint mid-hook, and continue with empty content.
/// *Assert*: The hook reads `input_kind: "context"` and `context_messages`, and the turn runs on it.
#[test]
// 导读 · 追到钩子实际读到的消息形态，确认它从哪里取上下文。
fn the_pre_agent_hook_reads_context_sent_alone_as_context_messages() {
    // Prepare
    let turn_id = "turn-hook-context-only";
    let mut harness_config = config();
    crate::core::testing::add_always_hook(&mut harness_config, HookPoint::PreAgentTurn);
    let mut runtime = SynchronousRuntime::new(harness_config);
    let log = json!([{"type": "text", "text": "CI log: 3 failures"}]);
    let call = hook_call(
        "pre_agent_turn",
        &["test-hook-0-PreAgentTurn"],
        json!({
            "user_content": [],
            "input_kind": "context",
            "context_messages": [{"content": log}],
        }),
    );

    // Do
    let hook = runtime
        .apply(
            context_input(turn_id, "queue", Some("CI log: 3 failures")),
            running(turn_id).dispatch(call.clone()),
        )
        .only_action();
    runtime.restart_from_checkpoint();
    let completion = runtime
        .apply(
            hook_completed(
                &hook,
                "pre_agent_turn",
                json!({"type": "continue", "user_content": []}),
            ),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_turn_started(turn_id, log.clone())),
        )
        .only_action();

    // Assert
    assert_eq!(hook["input"], call["input"]);
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[model_system(), model_context_text("CI log: 3 failures")],
    );
}

/// *Prepare*: A context-only turn interrupted before any reply, restored from checkpoint.
/// *Do*: Queue an empty context input.
/// *Assert*: Rejected, because the ended turn's input is not waiting context.
#[test]
fn ended_context_only_turn_is_not_treated_as_waiting_context_for_next_turn() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    let turn_1 = "turn-ctx-1";
    let completion_1 = runtime
        .apply(
            context_input(turn_1, "queue", Some("Turn 1 context")),
            running(turn_1)
                .dispatch(llm_call(0))
                .observe(context_turn_started(
                    turn_1,
                    json!([{"type": "text", "text": "Turn 1 context"}]),
                )),
        )
        .only_action();
    runtime.apply(
        json!({"type": "interrupt", "expected_turn_id": turn_1, "reason": "stopped early"}),
        interrupted(turn_1, "stopped early")
            .observe(json!({
                "type": "agent_completion_candidate_discarded",
                "turn_id": turn_1,
                "action_id": action_id(&completion_1),
                "cause": {"type": "interrupt"},
            }))
            .observe(turn_interrupted(turn_1, "stopped early"))
            .observe(json!({
                "type": "action_abandoned",
                "turn_id": turn_1,
                "action_id": action_id(&completion_1),
                "cause": "interrupt",
            })),
    );
    runtime.restart_from_checkpoint();

    // Do / Assert
    runtime.reject(
        context_input("turn-ctx-empty", "queue", None),
        json!({
            "code": "invalid_command",
            "error": {
                "code": "invalid_command",
                "message": "context input without content needs notifications or context waiting for the turn",
                "retryable": false,
                "details": null,
            },
        }),
    );
}
````

</details>

## 回到案例

把截图换成两行纯文本，保留问题和模型。若文本能回答而截图不能，优先检查投影和图片交付。即便模型读懂截图，截图也只证明截取时的内容。

[回到第 07 章](../07-model-input.md)
