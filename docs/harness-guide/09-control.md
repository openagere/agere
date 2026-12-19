# 第 09 章 控制：取消、排队与事件顺序

## 跟着案例走 · 排队后改口，旧草稿还能覆盖新决定吗

第一轮正在读文件。你排了一条“改成 3”，随后开始把它改成“先只给差异”。这时另一个窗口还握着旧编辑页面。要判断最后哪句话会执行，先给队列项和编辑操作各取一个编号。

**先画出路径**

纸上写 Q1 指向排队内容，E1 指向第一次编辑。保存 E1，再开 E2。此时让延迟的 E1 取消请求到达。先问 E1 是否已经结束，再核对当前编辑属于谁。最后检查 Q1 是仍在等待还是已经被消费。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| Q1 开始 E1 | 活动编辑为 E1 | 草稿与已提交文字分开记录 |
| 保存 E1 成功 | E1 进入已结束集合 | 核对队列里的新文字 |
| 尚未消费 Q1，开始 E2 | 活动编辑换为 E2 | 同一条消息可有不同编辑身份 |
| 旧窗口取消 E1 | 命中已结束集合，返回 False | E2 仍是当前编辑 |

**只改一个条件**

把取消编辑换成中断当前回合。前者处理草稿身份，后者涉及执行任务。若写入已发生，取消不会自动生成一笔反向编辑。

**带着这张表读源码**

[沿一条队列记录追踪身份](source/09-control.md#node-1) → [为什么按了停止还要等一会儿](source/09-control.md#node-2) → [旁观者如何收到变化](source/09-control.md#node-3) → [另一个时序问题，离开的回合由谁接手](source/09-control.md#node-4)

---

> **本章只回答一个问题**：界面已经显示"已停止"，为什么外部文件仍可能变化？那些迟到的结果去哪了？
> **前置知识**：[第 08 章 工具与权限](08-tools-permissions.md)。
> **本章在全书的位置**：第 08 章讲"写之前的三层关卡"。这一章讲"写到一半被打断会怎样"。

---

## 1. 先猜

分支 D：模型提出了写请求，界面正在等你审批。你按下"停止"。

**预测**：

1. 按下的瞬间，磁盘上的 `settings.toml` 会变吗？
2. 如果那一刻写处理器已经在跑，它会被"撤回"吗？
3. 你 2 秒后迟到的那个"允许"点击，会怎样？

---

## 2. 四条泳道，五种顺序

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as App Server
    participant R as Runtime
    participant K as Core
    C->>S: turn/interrupt
    S->>R: interrupt
    R->>R: 关闭回调
    R->>R: 撤任务
    R->>K: InterruptEvent
    K-->>R: Interrupted + 观测
    R-->>S: 事件
    S-->>C: 通知
```

*文字等价*：客户端发中断 → 服务端转给 Runtime → Runtime **先关回调、再撤任务、最后通知 Core** → Core 返回中断后的状态 → 事件回推给客户端。

**关键点**：这是**执行顺序**，不是**通知顺序**。客户端看到"已停止"的时候，Runtime 可能才刚走完前两步。

---

## 3. 取消的代码顺序

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session.py
    async def _interrupt_core_turn(
        self, runtime: DurableSessionRuntime, expected_turn_id: str, *, reason: str
    ) -> None:
        """Interrupt a Core turn, waiting briefly for a start still in flight."""
        await self._wait_for_core_turn(runtime)
        await self._cancel_active_work()
        await runtime.interrupt(expected_turn_id=expected_turn_id, reason=reason)
        await self._settle_recovery()
```

**四步，顺序不能换**：

| 步骤 | 做什么 | 为什么是这个位置 |
| :--- | :--- | :--- |
| `_wait_for_core_turn` | 等 Core 回合真正开始 | 否则中断会落空 |
| `_cancel_active_work` | 关回调 + 撤任务 | 必须在通知 Core 之前，否则 Core 会先派发新动作 |
| `runtime.interrupt` | 告诉 Core 中断 | Core 收尾，产出 `Interrupted` |
| `_settle_recovery` | 收尾恢复 | 处理被打断时留下的中间态 |

### 3.1 先关回调，再撤任务

```python
# 同一文件
    async def _cancel_active_work(self, *, keep_open: bool = False) -> None:
        """Close open callbacks and stop the active Turn's task.

        ``keep_open`` leaves questions to the user and approvals pending in the
        store, as a stopping Session does: the Turn that resumes asks them
        again under the same callback.
        """
        # Approvals are asked one at a time, so the Turn's other calls may still
        # be waiting to ask: they must not open a prompt once this one is closed.
        # A stopping Session keeps them, like the approvals already open.
        if not keep_open:
            self._approvals_closed_turn_id = self.active_turn_id
        await self._close_open_callbacks("Turn interrupted", keep_open=keep_open)
        task = self._active_turn_task
        if (
            task is not None
            and not task.done()
            and self._task_has_terminal_projection(task)
        ):
            self._settling_turn_tasks.add(task)
            self._active_turn_task = None
            self._reserved_turn_id = None
            self._active_queue_item_id = None
            return
        self._active_turn_task = None
        self._reserved_turn_id = None
        self._active_queue_item_id = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
```

**两句注释是精华**：

> `Approvals are asked one at a time, so the Turn's other calls may still be waiting to ask: they must not open a prompt once this one is closed.`

**意思**：审批是串行的，这个回合里其它调用可能正排队等着弹窗。**关了之后它们不能再弹**。

**`keep_open` 参数**：`True` 时**保留**未决的问题与审批在 store 里——这是"停止会话"的语义：下次恢复时，同一个 callback 再问一次。

**`_task_has_terminal_projection(task)`**：如果任务已经产出了终态投影，就不取消它，只是把它移出活跃集合——因为它的结果已经生效了，取消反而会丢。

---

## 4. 不可半途而废：落盘护盾

有些工作不能因为"调用方被取消"就丢在半路——比如写磁盘。

```python
# harness/runtimes/python/python/agere_local_harness/agere/_cancellation.py
"""Finish work that must not be abandoned halfway when its caller is cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine


async def finish_despite_cancellation[T](
    work: Coroutine[object, object, T], *, name: str
) -> T:
    """Run ``work`` to its end even when the caller is cancelled meanwhile, however often.

    The caller's first cancellation is raised once ``work`` has finished; a
    failure of ``work`` is then noted on it. Only use it for work that cannot
    wait indefinitely, such as local storage I/O: the caller cannot stop
    waiting for it.
    """
    task = asyncio.create_task(work, name=name)
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            # Only the work's own cancellation is its outcome; any other is the
            # caller's, even one that arrives just as the work finishes.
            if cancellation is None and not task.cancelled():
                cancellation = error
        except BaseException:
            break
    if cancellation is None:
        return task.result()
    if not task.cancelled() and (failure := task.exception()) is not None:
        cancellation.add_note(f"The work also failed: {failure!r}")
    raise cancellation
```

**它在做什么**：

- `asyncio.shield(task)`：即使外层被取消，也不取消里面这个 task；
- 记录第一次取消，**等 work 跑完**再抛出去；
- 如果 work 自己也失败了，把失败信息 `add_note` 到取消异常上。

**那句 docstring 的限定很重要**：

> `Only use it for work that cannot wait indefinitely, such as local storage I/O: the caller cannot stop waiting for it.`

**意思是**：只用在"不能无限等"的工作上（比如本地存储 I/O）。否则调用方会被一个永不结束的任务拖住。

**这解释了第 1 个预测**：按停止的瞬间，磁盘可能已经在写——因为写盘这类工作被"护盾"保护着，不会半途而废。

---

## 5. 迟到的结果：三重拦截

你在中断之后 2 秒点了"允许"。这条迟到的输入会怎样？

**第 1 重：Core 的关联校验**（第 06 章见过）：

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

中断之后，原来的 `action_id` 已经不在 `pending_action_ids` 里了 → 返回 `InvalidCorrelation` → **拒绝**。

**第 2 重：Runtime 的前置过滤**——旧回合的回调被关掉之后，那个 callback ID 已经失效。

**第 3 重：客户端侧**——界面上的那个按钮已经随回合结束而消失。

**所以第 3 个预测的答案**：迟到的"允许"会被判为非法输入，不产生任何动作。

---

## 6. 中断之后，Core 做了什么

```python
# harness/runtimes/python/python/agere_local_harness/agere/_runtime.py
    async def interrupt(
        self, *, expected_turn_id: str, reason: str | None = None
    ) -> RustSessionTransition:
        # A stranded turn is failed rather than interrupted: settling it leaves
        # Core idle with the turn as its last, which Core takes this interrupt
        # for as a late one and answers without effect.
        async with self._lock_after_settling_stranded_turn():
            self._guard_open()
            await self._catch_up_projection()
            pending_completion = any(
                isinstance(action, RustPendingCompletionAction)
                for action in self.inspection.pending_actions
            )
            transition = await self._apply(
                RustInterruptEvent(expected_turn_id=expected_turn_id, reason=reason)
            )
            if pending_completion:
                self._model_input_resync_required = True
            await self._close_cancelled_command_receipts()
            if not self.inspection.pending_actions:
                await self._compact_store()
        await self._reconcile_subagent_receipts()
        return transition
```

**看这三句**：

| 代码 | 为什么 |
| :--- | :--- |
| `expected_turn_id=...` | 中断要**指名道姓**：只能中断你看到的那个回合 |
| `if pending_completion: self._model_input_resync_required = True` | 打断了正在进行的模型请求 → 模型输入要重新同步 |
| `await self._close_cancelled_command_receipts()` | 被取消的命令还占着回执位，要关掉 |

**`_close_cancelled_command_receipts` 的注释说清了为什么**：

```python
# 同一文件
    async def _close_cancelled_command_receipts(self) -> None:
        """Answer the reservations of the commands an interrupt cancelled.

        A command reserves its receipt before it starts and resolves it once it
        is through, so the task an interrupt cancels leaves its reservation
        open. Nothing closes it afterwards: the caller is gone, and a client
        that re-sent the same command would only be told the work it asked to
```

**读法**：命令在执行前先"占位"（reserve），执行完再"兑现"（resolve）。被中断取消的任务会留下一个没兑现的占位——没人会来关它，所以这里补上。

**`expected_turn_id` 是干什么的**：`_session.py` 里有一句明确的校验：

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session.py
            active_turn_id = self.active_turn_id or self._reserved_turn_id
            if active_turn_id != expected_turn_id:
                if runtime is not None:
                    await runtime.hold_idle_starts_for_stale_stop(expected_turn_id)
                raise HarnessStaleTurnError(active_turn_id)
```

**意思**：你点停止时看到的那个回合，如果已经不是当前回合了，就抛 `HarnessStaleTurnError`。**不会误停别的回合。**

---

## 7. 排队：回合队列

你在回合进行中又发了一条消息，它不会立刻开始，而是进队列：

```python
# harness/runtimes/python/python/agere_local_harness/agere/_turn_queue.py
"""Process-local FIFO queue for future Harness Turns."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from agere_local_harness.protocol import RustContentBlock
from agere_local_harness.session_protocol import (
    TURN_QUEUE_MAX_ITEMS,
    QueuedTurn,
    TurnEnqueueParams,
    TurnQueue,
    TurnQueueEditState,
)
from agere_local_harness.agere._errors import (
    HarnessTurnQueueEditConflictError,
    HarnessTurnQueueFullError,
    HarnessTurnQueueIdempotencyConflictError,
    HarnessTurnQueueItemNotFoundError,
)
```

**要点**：

- **进程内 FIFO**：队列只在内存里，不跨进程；
- 有上限 `TURN_QUEUE_MAX_ITEMS`，满了抛 `HarnessTurnQueueFullError`；
- 有幂等键：同一幂等键但内容不同 → `HarnessTurnQueueIdempotencyConflictError`；
- 支持**编辑**：`TurnQueueEditState`、编辑冲突 `HarnessTurnQueueEditConflictError`；
- 条目不存在 → `HarnessTurnQueueItemNotFoundError`。

**中断会暂停队列**（第 3.1 节 `_cancel_active_work` 的注释）：被打断的回合如果排在队列前面，队列会重新被"按住"，等你决定是继续还是放弃。

---

## 8. 事件顺序：扇出是独立的

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session_events.py
"""Live event delivery for one loaded Harness Session."""

class SessionEventSubscriptions:
    """Fan out future Session events to each subscription independently."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[JsonObject | None]] = set()
        self._closed = False

    def subscribe(self) -> AsyncIterator[JsonObject]:
        queue: asyncio.Queue[JsonObject | None] = asyncio.Queue()
        if self._closed:
            queue.put_nowait(None)
        else:
            self._subscribers.add(queue)
        return self._event_stream(queue)

    def publish(self, event: JsonObject) -> None:
        if self._closed:
            return
        for queue in tuple(self._subscribers):
            queue.put_nowait(event)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
```

**每个订阅者一个独立队列**——这就是"广播"的实现。好处是慢订阅者不会拖住别人；代价是**每个订阅者的观察进度不同**。

**三种顺序要分清**：

| 顺序 | 是什么 | 谁决定 |
| :--- | :--- | :--- |
| **执行顺序** | 代码真的按这个顺序跑了 | 调度器 |
| **通知顺序** | 事件被 `publish` 的顺序 | 发布方 |
| **显示顺序** | 客户端最终渲染的顺序 | 客户端（去重、合并、防回滚） |

**它们不必一致**。所以"日志里看着像先 A 后 B"，不能推出"A 一定先执行"。

---

## 9. 反例：取消 ≠ 回滚

`interrupt` 只让 Core 停下、让回调关闭、让队列暂停。它**不会**：

- 撤销已经写进磁盘的字节；
- 撤销已经发出去的 HTTP 请求；
- 撤销已经启动的子进程。

**所以**：判断"停止之后文件会不会变"，要看**那一刻执行器是不是已经在跑**。

**怎么查**：看执行侧的调用记录与时间戳，而不是看界面上那句"已停止"。

---

## 10. 自测

1. 中断的顺序是"先撤任务还是先关回调"？为什么不能反过来？
2. 为什么写盘这类工作要包在 `finish_despite_cancellation` 里？
3. 中断后迟到的审批结果，在哪一层被拦？拦下来是什么结果？
4. `keep_open=True` 是什么语义？
5. `expected_turn_id` 对不上会怎样？
6. 为什么 `_close_cancelled_command_receipts` 是必需的？

### 答案

1. **先关回调**（`_close_open_callbacks`），再 `task.cancel()`。因为审批是串行的：如果先撤任务，其它还在排队等弹窗的调用可能会在取消之后才弹出提示。
2. 因为写盘是"不能半途而废"的工作：取消调用方不能把已经写了一半的文件留在那。护盾让 work 跑完，再把取消抛给调用方。
3. 在 **Core 的 `validate_correlation`** 那一层被拦（`InvalidCorrelation`）。因为中断之后原 `action_id` 已经不在 `pending_action_ids` 里了。
4. `keep_open=True` 是"停止会话"的语义：**保留**未决的问题与审批在 store 里，下次恢复时用同一个 callback 再问一次。
5. 抛 `HarnessStaleTurnError(active_turn_id)`——**不会误停别的回合**。
6. 因为命令执行前先"占位"、执行完才"兑现"。被中断取消的任务会留下一个没兑现的占位，没人会来关它，所以中断后要补上。

---

## 11. 本章要记住的三句话

1. **中断的顺序是：等回合开始 → 关回调 → 撤任务 → 通知 Core → 收尾。**
2. **写盘有落盘护盾**：取消调用方，但不取消已经开始的写。
3. **迟到结果靠 Core 的关联校验挡住**；取消不会回滚已经发生的外部副作用。

---

**上一章**：[第 08 章 工具与权限](08-tools-permissions.md) ｜ **下一章**：[第 10 章 恢复：持久化、重开与回退](10-recovery.md)
