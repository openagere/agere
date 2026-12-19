# 第 05 章 最小循环：一句话为何多次请求模型

## 跟着案例走 · 手推一次读、改、验循环

这次规定一个教学剧本。模型先要求读，看到 2 后要求改，接着要求回读，最后输出一句总结。每次回复只含一个调用或一段结论。先不要启动模型，拿四张纸模拟四次回复。

**先画出路径**

第一张背面写 2 和 10，第二张写编辑结果，第三张写 3 和 10，第四张留空。每翻一张都问下一次请求依赖哪条新信息。第二张只能证明工具怎样报告，第三张才提供独立观察。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 用户消息 | 派发请求 1 | 还不知道文件旧值 |
| 请求 1 提出读取 | 工具返回 2 和 10 | 触发请求 2 |
| 请求 2 提出修改 | 若需审批则等待，再取编辑结果 | 审批本身不计作模型请求 |
| 请求 3 提出回读 | 独立读取 3 和 10 | 触发请求 4 |
| 请求 4 给出总结 | 若没有新动作则收尾 | 本剧本共四次，省去首次读取则为三次 |

**只改一个条件**

把两项互不依赖的读取合并到第一张。工具数增一，纸张数不变。反过来，模型重试也能增加请求数。不要把依赖旧值的编辑与首次读取随意并发。

**带着这张表读源码**

[先认清循环交换的几种对象](source/05-minimal-loop.md#node-1) → [真正把下一步变成异步任务](source/05-minimal-loop.md#node-2) → [如果连续读取失败](source/05-minimal-loop.md#node-3)

---

> **本章只回答一个问题**：你只发了 1 句话，为什么 Runtime 会向模型发起 2 次甚至 4 次请求？
> **前置知识**：[第 03 章 总览](03-overview.md)、[第 04 章 边界](04-boundaries.md)。
> **本章在全书的位置**：第 03 章说"① 提议"这一步会被反复触发。这一章就讲那个"反复"是怎么写的。

---

## 1. 先猜

你问："读一下 `settings.toml`，告诉我重试次数。"

**预测**：

1. 这一次对话里，模型会被调用几次？
2. 如果是多次，是谁在驱动它继续？
3. 什么时候它才会停？

---

## 2. 答案就在 60 行里

Runtime 驱动一个回合的全部代码，就是 `run_turn`：

```python
# harness/runtimes/python/python/agere_local_harness/runtime.py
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
        pending: set[asyncio.Task[RustSessionTransition]] = set()

        def schedule(next_transition: RustSessionTransition) -> None:
            if not isinstance(next_transition.next, RustActionsNextAction):
                return
            for directive in next_transition.next.directives:
                if isinstance(directive, RustDispatchActionDirective):
                    pending.add(asyncio.create_task(self._execute(directive.action)))

        schedule(transition)
        while pending:
            completed, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in completed:
                transition = task.result()
                schedule(transition)
        return _terminal_output(transition)
```

**逐行读**：

| 行 | 在做什么 |
| :--- | :--- |
| `turn_id = f"turn-{secrets.token_hex(16)}"` | 新回合分配一个 ID；`steer` 模式复用当前回合 |
| `self._apply(RustUserMessageEvent(...))` | 把"用户说了这句话"作为**一条输入**投给 Core |
| `pending: set[asyncio.Task] = set()` | 待办任务的集合 |
| `schedule(...)` | 把 Core 派发的每个 `Dispatch` 变成一个 `asyncio.Task` |
| `while pending:` | **循环体**——只要有待办就继续 |
| `await asyncio.wait(..., FIRST_COMPLETED)` | 等任意一个任务先完成 |
| `transition = task.result(); schedule(transition)` | 拿回结果，再投给 Core，可能又派发新待办 |
| `return _terminal_output(transition)` | 没有待办了，取最终输出 |

**核心就一句**：`while pending` —— 每个待办干完，把结果投回 Core，Core 可能又派发新待办，直到它不再派发。

### 2.1 两个模式：queue 与 steer

| 模式 | 含义 | `turn_id` 从哪来 |
| :--- | :--- | :--- |
| `queue`（默认） | 新开一个回合 | `turn-<16 字节 hex>` |
| `steer` | 往**正在跑的**回合里插话 | `self._required_active_turn_id()` |

**`steer` 为什么复用 `turn_id`**：它不是在开新回合，而是往当前回合里加一条消息。用同一个 ID，Core 才知道这是"同一回合的补充"。

**如果当前没有活跃回合**，`_required_active_turn_id()` 会抛错——因为 `steer` 的前提就是"有一个正在跑的回合"。

---

## 3. 投递：每次 `_apply` 都带一个递增的 `input_id`

```python
# harness/runtimes/python/python/agere_local_harness/runtime.py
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
```

**四个细节值得记住**：

| 细节 | 为什么 |
| :--- | :--- |
| `input_id=self._next_input_id` 后自增 | 严格单调递增，是幂等重放的基础 |
| `determinism={time_unix_ms, random_seed}` | 把"时间与随机"显式传进去——Core 自己不做 I/O，拿不到时钟 |
| `payload.model_dump_json(...)` | 跨语言只传 JSON 字符串 |
| `if transition.input_id != self._next_input_id: raise` | Core 会把 `input_id` 回显；对不上说明状态错位 |

**`determinism` 是干什么的**：Core 是纯函数式的状态机，它需要"现在几点""随机种子"这类信息时不能自己去取（那算 I/O），所以 Runtime 每次投递时一起给。这保证同样的输入序列能复现同样的迁移。

---

## 4. 分派：`_execute` 决定每种动作怎么干

Core 派发的 `Action` 有好几种，`_execute` 按类型分派：

```python
# harness/runtimes/python/python/agere_local_harness/runtime.py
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
                ...
```

**四类动作**：

| 动作类型 | 谁处理 | 说明 |
| :--- | :--- | :--- |
| `RustLLMCallAction` | `_execute_completion` | 调模型（第 07 章） |
| 六种 Hook 动作 | `_execute_hook` | 跑钩子（第 12 章） |
| `RustRuntimeBuiltinToolCallAction` | `self._runtime_builtin_handlers[name]` | 内置工具（读文件、写文件、bash） |
| `RustProvidedToolCallAction` | `self._provided_tool_handler` | 外部提供的工具（MCP、`agere.*`、客户端声明） |

**两个防御**：

1. `DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES` —— 已废弃的工具名直接返回失败，不去查 handler（查了会 KeyError）；
2. `except Exception as error` —— 任何执行器异常都变成 `RustToolFailedEvent`（`code: tool_executor_failed`），**不会让整个回合崩掉**。

**注意 `code` 的取值**：`tool_executor_failed` 是"执行器自己抛异常"，与"参数不合法"（Core 侧短路）和"用户拒绝"（审批侧）是三个不同的来源。

---

## 5. 终止：什么时候循环停

循环停的条件是 `pending` 空了。空之前的最后一个 `transition` 决定这一回合是什么结局：

```python
# harness/runtimes/python/python/agere_local_harness/runtime.py
def _terminal_output(transition: RustSessionTransition) -> list[RustContentBlock]:
    if isinstance(transition.turn, RustCompletedTurn):
        return transition.turn.output
    if isinstance(transition.turn, RustInterruptedTurn):
        raise HarnessInterrupted(transition.turn.reason or "Harness turn interrupted")
    if isinstance(transition.turn, RustFailedTurn):
        raise HarnessCompletionFailed(transition.turn.error)
    raise RuntimeError(
        "harness became idle without completing, failing, or interrupting the turn"
    )
```

四种结局：

| `turn` 类型 | 结果 | 调用方看到 |
| :--- | :--- | :--- |
| `RustCompletedTurn` | 正常完成 | 返回 `output` |
| `RustInterruptedTurn` | 被中断 | 抛 `HarnessInterrupted` |
| `RustFailedTurn` | 失败 | 抛 `HarnessCompletionFailed` |
| 其他 | **不该发生** | 抛 `RuntimeError`（这是个 bug） |

**最后那个 `RuntimeError` 很重要**：它把"状态机说闲了但回合没结论"当成 bug 暴露出来，而不是静默返回空。

---

## 6. 谁在驱动循环

Core 每次返回的 `next` 里有 `directives`；只有 `Dispatch` 会产生新任务：

```rust
// harness/core/src/core/step_protocol/mod.rs
pub(crate) enum HarnessActionDirective {
    Dispatch { action: Action },      // 派发一个新待办 → schedule() 会 create_task
    Keep { action_id: String },       // 保持现有待办 → 不产生新任务
    Refresh { action: Action },       // 刷新某个待办 → 同上，不产生新任务
}

pub(crate) enum HarnessNextAction {
    None,                              // 没有待办 → while 循环结束
    Actions { directives: Vec<HarnessActionDirective> },
}
```

**所以循环的形状是**：

```
用户消息 ──apply──► Core
                     │ Dispatch(llm_call)
                     ▼
                Runtime 调模型 ──apply──► Core
                     │ Dispatch(tool_call) 或 Dispatch(llm_call) 或 None
                     ▼
                执行工具 ──apply──► Core
                     │ …
                     ▼
                    None → 结束
```

---

## 7. 把一条回合完整走一遍（分支 A）

把上面几段拼起来，`run_turn("读一下 settings.toml")` 的 `apply` 序列是：

| # | 投递的 command | `input_id` | Core 的 `next` | Runtime 做什么 |
| ---: | :--- | ---: | :--- | :--- |
| 1 | `UserMessage` | 1 | `Dispatch(llm_call)` | 调模型 |
| 2 | `CompletionSucceeded`（模型说要读文件） | 2 | `Dispatch(tool_call)` | 跑 `read_file` |
| 3 | `ToolSucceeded`（文件内容） | 3 | `Dispatch(llm_call)` | 调模型（第 2 次） |
| 4 | `CompletionSucceeded`（回答"2"） | 4 | `None` | 循环结束 |

**数一下**：4 次 `apply`，2 次模型请求。

**如果第 2 步模型直接回答**（DIRECT 分支）：

| # | command | `next` |
| ---: | :--- | :--- |
| 1 | `UserMessage` | `Dispatch(llm_call)` |
| 2 | `CompletionSucceeded`（纯文本） | `None` |

**2 次 `apply`，1 次模型请求。**

**如果分支 B（写 → 允许 → 复读 → 确认）**：

| # | command | `next` |
| ---: | :--- | :--- |
| 1 | `UserMessage` | `Dispatch(llm_call)` |
| 2 | `CompletionSucceeded`（提出写） | `Dispatch(approval)` 或 `Dispatch(tool_call)` |
| 3 | `ApprovalCompleted(allow)` | `Dispatch(tool_call)` |
| 4 | `ToolSucceeded`（写好了） | `Dispatch(llm_call)` |
| 5 | `CompletionSucceeded`（提出复读） | `Dispatch(tool_call)` |
| 6 | `ToolSucceeded`（`retries = 3`） | `Dispatch(llm_call)` |
| 7 | `CompletionSucceeded`（确认） | `None` |

**经过审批时共 7 次 `apply`，3 次模型请求。** 数第 1、4、6 行的 `Dispatch(llm_call)`。若直接允许，跳过第 3 行，共 6 次 `apply`。章首剧本还多了一次首次读取，因此多一次模型请求。

---

## 8. 反例：工具返回"文件不存在"

把 `settings.toml` 删掉，再问同样的问题。

**预测**：模型会在第 1 次请求里就知道 `retries` 是多少吗？

**不会。** 走一遍：

| # | command | 模型看到了什么 |
| ---: | :--- | :--- |
| 1 | `UserMessage` | "读一下 settings.toml" |
| 2 | `CompletionSucceeded`（提出读） | 模型决定要读 |
| 3 | `ToolSucceeded` 或 `ToolFailed`（**文件不存在**） | 错误信息 |
| 4 | `CompletionSucceeded` | "文件不存在" |

**这能说明什么**：模型能知道的只有"上下文里有什么"。错误信息进了上下文，所以模型能说"文件不存在"；但 `retries` 这个值没有进上下文，所以它不能说。

**这不能说明什么**：不能说"模型很聪明，自己猜到了"。它没猜到——它只是把工具结果读了出来。

---

## 9. `steer`：往正在跑的回合里插话

`run_turn` 有个 `mode` 参数：`queue`（默认）与 `steer`。

| 模式 | `turn_id` 从哪来 | 语义 |
| :--- | :--- | :--- |
| `queue` | 新生成 `turn-<hex>` | 新开一个回合 |
| `steer` | `self._required_active_turn_id()` | 往**当前回合**里加一条消息 |

**`steer` 的语义**：模型正在跑（或者正在等你审批），你说"顺便也看看另一个文件"。

```python
# harness/runtimes/python/python/agere_local_harness/runtime.py（run_turn 开头）
        if turn_id is None:
            turn_id = (
                f"turn-{secrets.token_hex(16)}"
                if mode == "queue"
                else self._required_active_turn_id()
            )
```

**三个约束**：

1. **必须有活跃回合**——没有的话 `_required_active_turn_id()` 会抛错；
2. **不是新回合**——所以不产生新的 `turn_started`；
3. **它不能用来"重开"**——想重来用 `/retry` 或新开一个回合。

**为什么 `steer` 要复用 `turn_id`**：Core 靠 `turn_id` 判断"这条消息属于哪个回合"。如果 `steer` 用了新 ID，Core 会认为这是新回合的开始，而当前回合还没结束——状态机就会拒绝（`InvalidState`）。

---

## 10. 一个能跑的 `run_turn` 简化版

把 `run_turn` 的核心逻辑抽出来，写成 40 行可运行的 Python：

```python
# loop_demo.py —— 教学模拟：run_turn 的 while 循环
from __future__ import annotations

class FakeCore:
    """一个只有两步的假 Core：先派发模型请求，再根据回答派发工具或结束。"""

    def __init__(self) -> None:
        self.next_input_id = 1
        self.pending: list[str] = []

    def apply(self, command: str) -> dict:
        """投递一条输入，返回 transition（next + observations）。"""
        self.next_input_id += 1
        if command == "UserMessage":
            return {"next": ["llm_call"], "obs": ["turn_started"]}
        if command == "CompletionSucceeded:tool":
            return {"next": ["tool_call"], "obs": ["tool_call_started"]}
        if command == "CompletionSucceeded:text":
            return {"next": [], "obs": ["turn_completed"]}
        if command == "ToolSucceeded":
            return {"next": ["llm_call"], "obs": ["tool_finished"]}
        raise ValueError(command)


def run_turn(core: FakeCore, script: list[str]) -> list[str]:
    """对应 runtime.py 的 run_turn：一个 while 循环。"""
    pending: list[str] = []
    observations: list[str] = []

    def schedule(transition: dict) -> None:
        for action in transition["next"]:
            pending.append(action)          # create_task 的简化

    first = core.apply("UserMessage")
    observations += first["obs"]
    schedule(first)
    while pending:
        action = pending.pop(0)             # asyncio.wait(FIRST_COMPLETED) 的简化
        if action == "llm_call":
            transition = core.apply(script.pop(0))
        elif action == "tool_call":
            transition = core.apply("ToolSucceeded")
        else:
            raise ValueError(action)
        observations += transition["obs"]
        schedule(transition)
    return observations


print(run_turn(FakeCore(), ["CompletionSucceeded:tool", "CompletionSucceeded:text"]))
```

跑出来：

```text
['turn_started', 'tool_call_started', 'tool_finished', 'turn_completed']
```

**读法**：`while pending` 的骨架与真实 `run_turn` 一模一样——`schedule()` 把 `Dispatch` 变成待办，`while pending` 消费待办，`schedule(transition)` 再把新的待办加进去。

**差别在哪**：真实版本用 `asyncio.create_task` 并行、用 `asyncio.wait(FIRST_COMPLETED)` 取最快完成的那个；这里用 `list.pop(0)` 串行。**骨架相同，调度不同。**

---

## 11. 自测

1. `run_turn` 里 `while pending:` 什么时候结束？
2. 为什么 `_apply` 里要校验 `transition.input_id == self._next_input_id`？
3. 如果把 `schedule()` 里只处理 `Dispatch` 的分支删掉，会发生什么？
4. `steer` 模式为什么复用 `turn_id`？
5. 执行器抛异常时，回合会崩吗？
6. `_terminal_output` 最后的 `RuntimeError` 是给谁看的？

### 答案

1. 当 `pending` 为空时结束。而 `pending` 变空意味着 Core 最近一次返回的 `next` 不再是 `Actions`（即 `HarnessNextAction::None`），或者所有 `directives` 都不是 `Dispatch`。
2. 因为 Core 会把收到的 `input_id` 原样回显。如果对不上，说明状态错位了——这比静默接受一个错的迁移更安全。
3. 循环会在第一次 `apply` 之后就结束，因为再没有新任务被创建。结果就是你只能拿到"用户消息被接受"的那次迁移，拿不到模型回答。
4. 因为 `steer` 不是开新回合，而是往**当前回合**里插话。用同一个 ID，Core 才知道这是同一回合的补充。
5. **不会。** `_execute` 里 `except Exception` 把它转成 `RustToolFailedEvent`（`code: tool_executor_failed`），回合继续。
6. 给**开发者**看的——它是"不该发生"的状态（状态机说闲了但回合没结论）。暴露成异常比静默返回空更好排查。

---

## 12. 本章要记住的三句话

1. **回合 = 一个 `while` 循环**：Core 派发 → Runtime 执行 → 结果投回 → 直到没有待办。
2. **`input_id` 严格递增并回显校验**，这是后面所有幂等/重放逻辑的地基。
3. **按实际派发的模型动作计数**。同一批可以有多个调用。若要统计网络请求，还要单独算提供方重试。

---

**上一章**：[第 04 章 边界](04-boundaries.md) ｜ **下一章**：[第 06 章 Core 状态机：一步迁移、重放与冲突](06-core-state.md)
