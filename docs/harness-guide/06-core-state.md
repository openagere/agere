# 第 06 章 Core 状态机：一步迁移、重放与冲突

## 跟着案例走 · 网络断开后，编号 42 能不能再发

假设同一驻留会话已接受 42，回执未送到客户端。把原命令、确定性输入和编号留在桌上。你想重发，但同事建议顺手换个时间戳。这一个小改动就能改变结果。

**先画出路径**

第一轮原样重发，命中最近回执。第二轮只改合法时间戳，序列化比较不再相等。第三轮先让 43 成功，再发 42，这时最近回执已经换人。最后模拟恢复，只带游标 42，再问一遍。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 最近接受 42，原样再发 | 与最近回执内容一致 | Replay，复用已有迁移 |
| 仍是 42，换合法时间 | 确定性输入发生变化 | InputConflict |
| 最近接受 42，直接发 44 | 跳过期望的 43 | OutOfOrderInput |
| 已经接受 43，再发 42 | 回执已更新，42 小于游标 | StaleInput |
| 以游标 42 恢复，再发 42 | 没有驻留回执可重放 | StaleInput，另查持久命令回执 |

**只改一个条件**

恢复后的 42 已经被占用，但驻留回执没有跟着恢复。此时应查 Runtime 的持久记录。直接换成 43 重做写入，有重复产生副作用的风险。

**带着这张表读源码**

[先按顺序判定这一步是否新鲜](source/06-core-state.md#node-1) → [比较重放与第一次执行的路径](source/06-core-state.md#node-2) → [同一编号过关后还要校验什么](source/06-core-state.md#node-3) → [把恢复边界放进测试](source/06-core-state.md#node-4)

---

> **本章只回答一个问题**：同一条输入重复投递、以及同号不同内容的冲突投递，为什么结局完全不同？
> **前置知识**：[第 03 章 总览](03-overview.md)、[第 05 章 最小循环](05-minimal-loop.md)。
> **本章在全书的位置**：第 05 章讲"循环怎么转"，这一章讲"每次 `apply` 内部发生了什么"。后面所有章都建立在 `apply` 的语义上。

---

## 1. 先猜：四种投递

假设 Core 刚接受了 `input_id = 1`（用户提问），现在 Runtime 准备投递 `input_id = 2`。出现下面四种情况之一：

1. 正常首次提交 `input_id = 2`；
2. 把**完全相同**的 `input_id = 2` 再发一次；
3. 用**相同的 `input_id = 2`**，但换了不同的命令内容；
4. `input_id = 2` 已接受后，又迟来一条 `input_id = 1`。

**预测**：哪几种会被接受？哪几种会产生新的待办动作？被拒绝时，Core 内存里的旧状态会被改坏一半吗？

---

## 2. 状态机长什么样

Core 的回合状态只有四种：

```rust
// harness/core/src/core/state.rs
pub(crate) enum TurnState {
    Idle,
    Compacting {
        pending: PendingCompaction,
    },
    Active(ActiveTurn),
    Terminal {
        turn_id: String,
        outcome: TurnOutcome,
    },
}
```

活动回合里还有"此刻在等谁"的细分：

```rust
// 同一文件
pub(crate) enum ActivePhase {
    AwaitingCompletion { action_id: String },
    AwaitingCompaction { pending: PendingCompaction },
    AwaitingToolBatch { batch: ToolBatch },
    AwaitingHook { pending: PendingLifecycleHook },
}
```

画成图：

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Active: UserMessage
    Active --> Terminal: CompletionSucceeded(纯文本)
    Terminal --> Idle: 下一个 UserMessage
    Active --> Compacting: 触发压缩
    Compacting --> Active: 摘要返回
    Active --> Idle: Interrupt
```

*文字等价*：空闲收到用户消息 → 进入活动回合 → 模型给出纯文本回答 → 进入终态 → 下一个用户消息回到活动。中途可能因为压缩进入 `Compacting`，被中断则直接回 `Idle`。

**四个 `ActivePhase` 对应四种待办**：

| phase | 在等什么 | 谁来填 |
| :--- | :--- | :--- |
| `AwaitingCompletion` | 模型回答 | `CompletionSucceeded` / `CompletionFailed` |
| `AwaitingToolBatch` | 一批工具结果 | `ToolSucceeded` / `ToolFailed` |
| `AwaitingHook` | 钩子结果 | hook 结果事件 |
| `AwaitingCompaction` | 压缩摘要 | 摘要完成 |

**这就是"为什么 1 句话会多次请求模型"的状态机解释**：每次进入一个 phase，Core 就派发一个待办；待办回来，`ActivePhase` 换下一个；直到回合终结。

---

## 3. 入口：`apply` 与 `apply_accepted`

```rust
// harness/core/src/core/session.rs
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
```

`apply` 只负责"副本 + 成功才替换"。真正的迁移在 `apply_accepted`：

```rust
// 同一文件
    fn apply_accepted(
        &mut self,
        input: HarnessInput,
    ) -> Result<SessionTransition, HarnessCommandRejection> {
        let state = &self.state;
        let prepared = self.delivery.prepare(input, |command| {
            crate::core::router::normalize_command(state, command);
        })?;
        let (receipt, command, determinism) = match prepared {
            PreparedInput::Replay(transition) => return Ok(transition),   // ← 重放：直接返回旧结果
            PreparedInput::Fresh { receipt, command, determinism } => (receipt, command, determinism),
        };
        let command_type = command.command_type();

        let result = match command {
            HarnessCommand::CompletionModelInputResyncRequested { action_id } => {
                /* … 模型输入重同步的特殊路径 … */
            }
            command => advance_in_place(&mut self.state, command, determinism),
        };
        match result {
            Ok(transition) => { /* 组装 ModelInputSource，调 delivery.finish */ }
            Err(error) => Err(core_rejection(error, command_type)),
        }
    }
```

**三句话**：

1. `prepare` 决定这条输入是**重放**、**新输入**还是**拒绝**；
2. 重放直接把上次的 `transition` 原样返回（`PreparedInput::Replay`）；
3. 新输入才真正走 `advance_in_place`（真正的状态迁移）。

**注意 `normalize_command`**：在算指纹之前，先按当前状态把命令归一化。为什么？因为有些命令在不同状态下语义一样但字段不同（比如自动补全的 `turn_id`）。不归一化的话，"同一个命令"会被算成不同的指纹。

---

## 4. `prepare`：五道判断，一条不漏

```rust
// harness/core/src/core/session/delivery.rs
    pub(super) fn prepare(
        &self,
        mut input: HarnessInput,
        normalize: impl FnOnce(&mut HarnessCommand),
    ) -> Result<PreparedInput, HarnessCommandRejection> {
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
        if input.input_id <= self.last_input_id {
            return Err(HarnessCommandRejection::StaleInput {
                received_input_id: input.input_id,
                last_accepted_input_id: self.last_input_id,
            });
        }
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
            receipt: PendingReceipt { input_id: input.input_id, input_json },
            command: input.command,
            determinism: input.determinism,
        })
    }
```

**按顺序过一遍**：

| # | 判断 | 不过会怎样 |
| :-- | :--- | :--- |
| 1 | `protocol_version == 1` | `invalid_command` |
| 2 | `time_unix_ms` 是 JSON 安全整数 | `invalid_command` |
| 3 | 归一化命令后算 `input_json`（determinism + command 的序列化） | — |
| 4 | 和 `last_receipt.input_id` **相同** | 内容相同 → **Replay**；内容不同 → `InputConflict` |
| 5 | `input_id <= last_input_id` | `StaleInput` |
| 6 | `input_id == last_input_id + 1` | `OutOfOrderInput` |
| 7 | 都过了 | `Fresh`（新输入） |

### 4.1 第 4 步的坑：重放比较的是 JSON，不是命令

`input_json` 是 `(determinism, command)` 的序列化。而 `determinism` 里有 `time_unix_ms` 和 `random_seed`。

**所以**：

```text
同一个 input_id，同一个 command，但 time_unix_ms 不同
        ↓
input_json 不同
        ↓
InputConflict（不是 Replay）
```

**这在真实使用中意味着什么**：重放**只在"整条输入逐字节相同"时成立**。如果 Runtime 重新组装了一遍 payload（时间戳变了），即使语义完全一样，也会被判成冲突。

**这是有意的**：宁可判冲突，也不要"猜"它是不是同一条。

### 4.2 为什么要有 JSON 安全整数检查

```rust
// harness/core/src/core/step_protocol/mod.rs
/// The largest integer every JSON reader holds exactly (2**53 - 1). Core refuses
/// a client's integer above it rather than let another reader round it.
pub(crate) const MAX_SAFE_JSON_INTEGER: u64 = 9_007_199_254_740_991;
```

**为什么**：JSON 的数字在不同语言里可能被当成 float 处理。超过 2^53-1 就会丢精度——两个不同的 `input_id` 可能被读成同一个。Core 宁可拒绝，也不让这种情况发生。

---

## 5. 收尾：`finish` 与 `commit`

```rust
// harness/core/src/core/session/delivery.rs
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
```

**`commit` 只做两件事**：推进 `last_input_id`，把这次的收据存进 `last_receipt`。

`last_receipt` 的定义（同一文件）：

```rust
// harness/core/src/core/session/delivery.rs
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
```

**`last_receipt` 只有一条**——这就是"任意历史输入都能安全重放"这句话**不成立**的原因：一旦 `id=3` 被接受，再重发 `id=2` 就落到 `StaleInput`，而不是重放。

**`StepDelivery` 的另外两个字段**：

| 字段 | 干什么 |
| :--- | :--- |
| `model_context_cursor` | 上次给模型的上下文游标（第 07 章的增量投影） |
| `tool_catalog_revision` | 工具目录版本号（变了才 `Replace`） |

---

## 6. `next_action`：Core 不许凭空造待办

```rust
// harness/core/src/core/session/delivery.rs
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
            return Err(format!("transition emitted duplicate action ID {action_id:?}"));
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
```

**它在防三件事**：

| 检查 | 防什么 |
| :--- | :--- |
| `pending_action_ids.is_empty()` 但 `actions` 非空 | 没有待办时却派发了动作 |
| `new_actions.insert(...)` 返回 `Some` | 同一个 `action_id` 派发两次 |
| 最后还有剩的 `new_actions` | 派发了不在 Core 状态里的动作 |

**所以**：`dispatch` 出来的每个动作，必须能对上 `pending_actions` 里的一条。这是一条**内部不变量**检查——防的是 Core 自己的 bug。

---

## 7. `validate_correlation`：结果必须对上号

```rust
// harness/core/src/core/router.rs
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
```

**逐句**：

1. 这条命令没有关联的 `action_id`（比如用户消息）→ 放行；
2. 有 `action_id` 且它**还在待办列表里** → 放行；
3. 不在 → 拒绝，并把当前待办 ID 一起返回。

**这就是"迟到的审批结果被拒"的那一行**（第 09 章会再看到它）。

它被放在 `reduce` 的最开头：

```rust
// harness/core/src/core/router.rs
pub(crate) fn reduce(
    state: &mut HarnessState,
    command: HarnessCommand,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    validate_correlation(state, &command)?;
    validate_image_sources(command.content_blocks())?;

    match command {
        HarnessCommand::ApprovalCompleted { action_id, outcome, reason } => dispatch(
            state,
            TurnEvent::Approval {
                action_id,
                resolution: Ok(outcome),
                reason,
            },
            determinism,
        ),
        /* … */
    }
}
```

**注意它排在第一行**——任何命令进来，先校验关联，再谈别的。这样"迟到的结果"永远走不到业务分支。

---

## 8. 四种投递的结局

| 情况 | 走到哪一步 | 结果 | 会产生新待办吗 |
| :--- | :--- | :--- | :--- |
| 首次 `id=2` | 全过 | `Fresh` → `Accepted` | 会 |
| 完全相同重发 `id=2` | 第 4 步 | `Replay` → `Accepted`（返回**旧 transition**） | **不会** |
| 同号不同内容 | 第 4 步 | `InputConflict` → `Rejected` | 不会 |
| 迟来 `id=1` | 第 5 步 | `StaleInput` → `Rejected` | 不会 |
| 跳号 `id=4` | 第 6 步 | `OutOfOrderInput` → `Rejected` | 不会 |

**关键区别**：`Replay` 是 **Accepted**（状态没变，只是把上次结果再给一遍）；`InputConflict` 是 **Rejected**。

---

## 9. 反例：Core 的原子性不覆盖外部副作用

设一个断点："工具已经改了文件，结果还没送到 Core"。

此时如果 `apply` 被拒（比如关联 ID 不对），Core 的状态**原样不动**——这是对的。但**文件已经改了**，Core 管不到。

**所以**：

- Core 的 `clone-and-swap` 只保证**内存状态**不被改坏一半；
- 它**不保证**外部世界能被回滚。

要回答"文件到底改没改"，必须去看执行侧证据（第 08 章），不能只看 Core 接受了什么。

---

## 10. 自测

1. 重发一个已经接受过的 `input_id`，什么情况下会被判成 `Replay`，什么情况下是 `InputConflict`？
2. 为什么 `last_receipt` 只保留最近一条？如果保留全部历史会怎样？
3. `next_action` 里的三个 `Err` 分别防什么？
4. `MAX_SAFE_JSON_INTEGER` 检查是防什么？
5. `validate_correlation` 为什么放在 `reduce` 的第一行？
6. `StepDelivery` 里的 `model_context_cursor` 是干什么的？

### 答案

1. 比较的是 `input_json`——即 `(determinism, command)` 的序列化。内容完全一致 → `Replay`；`input_id` 相同但序列化不同（例如 `time_unix_ms` 变了）→ `InputConflict`。
2. 因为重放只需要"最近一次"。保留全部历史意味着每条输入都要存一份 `transition`，内存会随回合数线性增长；而实际只需要挡住"网络抖动导致的立刻重发"。代价是：更早的输入重发会被判 `StaleInput`，而不是重放。
3. 分别防：没有待办却派发动作；同一 `action_id` 重复派发；派发了不在状态里的动作。
4. 防 JSON 数字精度丢失：超过 2^53-1 的数字在不同语言的 JSON 实现里可能被读成同一个值，那样两个不同的 `input_id` 就会被当成同一条。
5. 因为它是最便宜也最基础的校验——任何带 `action_id` 的命令都要先确认那个待办还在。放在第一行，迟到的结果就永远走不到业务分支。
6. 记录"上次给模型的上下文取到哪"，用于增量投影（第 07 章的 `message_update_since`）。

---

## 11. 本章要记住的三句话

1. **`apply` = 副本 + 成功才替换**：被拒绝时原状态一个字节都没动。
2. **`prepare` 用 6 道判断分流**：Replay / InputConflict / StaleInput / OutOfOrderInput / Fresh。
3. **只有一条 `last_receipt`**，所以"任意历史输入都能安全重放"是错的。

---

**上一章**：[第 05 章 最小循环](05-minimal-loop.md) ｜ **下一章**：[第 07 章 模型输入：投影、预算与流式](07-model-input.md)
