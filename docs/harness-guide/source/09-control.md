# 09 源码精读 · 排队后改口，旧草稿还能覆盖新决定吗

[返回本章案例](../09-control.md) · [全书目录](../README.md)

纸上写 Q1 指向排队内容，E1 指向第一次编辑。保存 E1，再开 E2。此时让延迟的 E1 取消请求到达。先问 E1 是否已经结束，再核对当前编辑属于谁。最后检查 Q1 是仍在等待还是已经被消费。

1. [沿一条队列记录追踪身份](#node-1)
2. [为什么按了停止还要等一会儿](#node-2)
3. [旁观者如何收到变化](#node-3)
4. [另一个时序问题，离开的回合由谁接手](#node-4)

<a id="node-1"></a>

## 1. 沿一条队列记录追踪身份

旧窗口重试取消与新窗口提交保存可能交错。用已结束集合识别旧编辑，用当前编辑校验归属，这样旧取消才不会把新草稿清掉。记录 Q1 时务必同时记下 E1 或 E2。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_turn_queue.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_turn_queue.py#L26-L395) · 第 26–395 行

<details>
<summary>展开带中文注释的源码</summary>

````python
@dataclass(frozen=True, slots=True)
class PreparedTurnEntry:
    role: Literal["context", "user"]
    content: tuple[RustContentBlock, ...]


@dataclass(frozen=True, slots=True)
class QueuedTurnRecord:
    params: TurnEnqueueParams
    queued_turn: QueuedTurn
    prepared_entries: tuple[PreparedTurnEntry, ...]


@dataclass(frozen=True, slots=True)
class TurnQueueEnqueueResult:
    record: QueuedTurnRecord
    duplicate: bool


@dataclass(frozen=True, slots=True)
class TurnQueueSteerReceipt:
    queue_item_id: str
    turn_id: str


@dataclass(frozen=True, slots=True)
class QueuedTurnEdit:
    queue_item_id: str
    edit_id: str


class SessionTurnQueue:
    """Own queued input and process-local idempotency receipts for one Session."""

    # 导读 · 记录列表、完成编辑集合、幂等索引和插话回执分别回答不同问题。
    # 导读 · 先给每个容器写一个示例键。
    def __init__(
        self,
        *,
        max_items: int = TURN_QUEUE_MAX_ITEMS,
        item_id_factory: Callable[[], str] | None = None,
    ) -> None:
        if max_items < 1:
            raise ValueError("max_items must be positive")
        self._max_items = max_items
        self._item_id_factory = item_id_factory or _new_item_id
        self._items: list[QueuedTurnRecord] = []
        self._paused = False
        self._edit: QueuedTurnEdit | None = None
        self._finished_edit_ids: set[str] = set()
        self._idempotency: dict[str, QueuedTurnRecord] = {}
        # Keep successful receipts for the live Session so a retry after a
        # disconnect cannot submit the same queued content twice.
        self._steer_receipts: dict[str, TurnQueueSteerReceipt] = {}

    def __bool__(self) -> bool:
        return bool(self._items)

    @property
    def paused(self) -> bool:
        return self._paused

    def holds_block(self, predicate: Callable[[RustContentBlock], bool]) -> bool:
        """Whether any block of queued input matches ``predicate``."""
        return any(
            predicate(block)
            for record in self._items
            for entry in record.prepared_entries
            for block in entry.content
        )

    @property
    def state(self) -> TurnQueue:
        return TurnQueue(
            items=[record.queued_turn.model_copy(deep=True) for record in self._items],
            paused=self._paused,
            max_items=self._max_items,
            editing=(
                TurnQueueEditState(queue_item_id=self._edit.queue_item_id)
                if self._edit is not None
                else None
            ),
        )

    # 导读 · 重发时检查已有记录，再看容量条件。
    # 导读 · 判断是否重复不能只比较两段文字。
    def enqueue(
        self,
        params: TurnEnqueueParams,
        prepared_entries: Sequence[PreparedTurnEntry],
        *,
        created_at: int,
    ) -> TurnQueueEnqueueResult:
        stored_params = params.model_copy(deep=True)
        key = stored_params.idempotency_key
        if key is not None:
            existing = self._idempotency.get(key)
            if existing is not None:
                if existing.params != stored_params:
                    raise HarnessTurnQueueIdempotencyConflictError(key)
                return TurnQueueEnqueueResult(existing, duplicate=True)
        if len(self._items) >= self._max_items:
            raise HarnessTurnQueueFullError(self._max_items)

        stored_entries = tuple(
            PreparedTurnEntry(
                role=entry.role,
                content=tuple(block.model_copy(deep=True) for block in entry.content),
            )
            for entry in prepared_entries
        )
        queued_turn = QueuedTurn(
            id=self._item_id_factory(),
            created_at=created_at,
            entries=[entry.model_copy(deep=True) for entry in stored_params.entries],
        )
        record = QueuedTurnRecord(
            params=stored_params,
            queued_turn=queued_turn,
            prepared_entries=stored_entries,
        )
        self._items.append(record)
        if key is not None:
            self._idempotency[key] = record
        return TurnQueueEnqueueResult(record, duplicate=False)

    def replace(
        self,
        queue_item_id: str,
        params: TurnEnqueueParams,
        prepared_entries: Sequence[PreparedTurnEntry],
    ) -> TurnQueueEnqueueResult:
        self._reject_edit_conflict(queue_item_id)
        return self._replace(queue_item_id, params, prepared_entries)

    # 导读 · 已完成的编辑编号不可重新开工。
    # 导读 · 当前有编辑时，目标与编辑编号都要对上。
    def start_edit(self, queue_item_id: str, edit_id: str) -> QueuedTurnEdit:
        if edit_id in self._finished_edit_ids:
            raise HarnessTurnQueueEditConflictError(queue_item_id)
        self.require_record(queue_item_id)
        edit = self._edit
        if edit is not None and (
            edit.queue_item_id != queue_item_id or edit.edit_id != edit_id
        ):
            raise HarnessTurnQueueEditConflictError(queue_item_id)

        started = QueuedTurnEdit(queue_item_id=queue_item_id, edit_id=edit_id)
        self._edit = started
        return started

    # 导读 · 保存先校验身份，再替换内容，成功后清除活动编辑并登记结束。
    # 导读 · 若替换抛错，后两步尚未发生。
    def save_edit(
        self,
        queue_item_id: str,
        edit_id: str,
        params: TurnEnqueueParams,
        prepared_entries: Sequence[PreparedTurnEntry],
    ) -> TurnQueueEnqueueResult:
        self._require_edit(queue_item_id, edit_id)
        result = self._replace(queue_item_id, params, prepared_entries)
        self._edit = None
        self._finished_edit_ids.add(edit_id)
        return result

    # 导读 · 迟到的取消命中已结束集合就返回 False。
    # 导读 · 它不能顺手清掉下一次编辑。
    def cancel_edit(self, queue_item_id: str, edit_id: str) -> bool:
        if edit_id in self._finished_edit_ids:
            return False
        edit = self._edit
        if edit is None:
            return False
        if edit.queue_item_id != queue_item_id or edit.edit_id != edit_id:
            raise HarnessTurnQueueEditConflictError(queue_item_id)
        self._edit = None
        self._finished_edit_ids.add(edit_id)
        return True

    def abandon_edit(self, queue_item_id: str, edit_id: str) -> bool:
        edit = self._edit
        if (
            edit is not None
            and edit.edit_id == edit_id
            and edit.queue_item_id != queue_item_id
        ):
            return False
        # A start still in transit must not recreate a disconnected edit.
        self._finished_edit_ids.add(edit_id)
        if edit is None or edit.edit_id != edit_id:
            return False
        self._edit = None
        self.pause()
        return True

    def abandon_active_edit(self) -> bool:
        edit = self._edit
        if edit is None:
            return False
        return self.abandon_edit(edit.queue_item_id, edit.edit_id)

    def _require_edit(self, queue_item_id: str, edit_id: str) -> QueuedTurnEdit:
        edit = self._edit
        if (
            edit is None
            or edit.queue_item_id != queue_item_id
            or edit.edit_id != edit_id
        ):
            raise HarnessTurnQueueEditConflictError(queue_item_id)
        return edit

    def _reject_edit_conflict(self, queue_item_id: str) -> None:
        edit = self._edit
        if edit is not None and edit.queue_item_id == queue_item_id:
            raise HarnessTurnQueueEditConflictError(queue_item_id)

    def _replace(
        self,
        queue_item_id: str,
        params: TurnEnqueueParams,
        prepared_entries: Sequence[PreparedTurnEntry],
    ) -> TurnQueueEnqueueResult:
        stored_params = params.model_copy(deep=True)
        index = next(
            (
                index
                for index, record in enumerate(self._items)
                if record.queued_turn.id == queue_item_id
            ),
            None,
        )
        if index is None:
            raise HarnessTurnQueueItemNotFoundError(queue_item_id)

        key = stored_params.idempotency_key
        if key is not None:
            existing = self._idempotency.get(key)
            if existing is not None:
                if (
                    existing.params != stored_params
                    or existing.queued_turn.id != queue_item_id
                ):
                    raise HarnessTurnQueueIdempotencyConflictError(key)
                return TurnQueueEnqueueResult(existing, duplicate=True)

        stored_entries = tuple(
            PreparedTurnEntry(
                role=entry.role,
                content=tuple(block.model_copy(deep=True) for block in entry.content),
            )
            for entry in prepared_entries
        )
        previous = self._items[index]
        queued_turn = previous.queued_turn.model_copy(
            update={
                "entries": [
                    entry.model_copy(deep=True) for entry in stored_params.entries
                ]
            },
            deep=True,
        )
        record = QueuedTurnRecord(
            params=stored_params,
            queued_turn=queued_turn,
            prepared_entries=stored_entries,
        )
        self._items[index] = record
        if key is not None:
            self._idempotency[key] = record
        return TurnQueueEnqueueResult(record, duplicate=False)

    def require_record(self, queue_item_id: str) -> QueuedTurnRecord:
        record = next(
            (
                record
                for record in self._items
                if record.queued_turn.id == queue_item_id
            ),
            None,
        )
        if record is None:
            raise HarnessTurnQueueItemNotFoundError(queue_item_id)
        return record

    def require_steerable_record(self, queue_item_id: str) -> QueuedTurnRecord:
        self._reject_edit_conflict(queue_item_id)
        return self.require_record(queue_item_id)

    def steer_receipt(self, queue_item_id: str) -> TurnQueueSteerReceipt | None:
        return self._steer_receipts.get(queue_item_id)

    def retire_steered(
        self, record: QueuedTurnRecord, *, turn_id: str
    ) -> TurnQueueSteerReceipt:
        queue_item_id = record.queued_turn.id
        self._reject_edit_conflict(queue_item_id)
        index = next(
            (
                index
                for index, current in enumerate(self._items)
                if current.queued_turn.id == queue_item_id
            ),
            None,
        )
        if index is None:
            raise HarnessTurnQueueItemNotFoundError(queue_item_id)
        if self._items[index] is not record:
            raise RuntimeError(
                f"Queued turn changed before steering completed: {queue_item_id}"
            )

        self._items.pop(index)
        self._reset_pause_if_empty()
        receipt = TurnQueueSteerReceipt(queue_item_id=queue_item_id, turn_id=turn_id)
        self._steer_receipts[queue_item_id] = receipt
        return receipt

    def peek_next(self) -> QueuedTurnRecord | None:
        if self._paused or not self._items:
            return None
        record = self._items[0]
        edit = self._edit
        if edit is not None and edit.queue_item_id == record.queued_turn.id:
            return None
        return record

    def pop_next(self) -> QueuedTurnRecord | None:
        if self.peek_next() is None:
            return None
        record = self._items.pop(0)
        self._reset_pause_if_empty()
        return record

    def remove(self, queue_item_id: str) -> bool:
        self._reject_edit_conflict(queue_item_id)
        index = next(
            (
                index
                for index, record in enumerate(self._items)
                if record.queued_turn.id == queue_item_id
            ),
            None,
        )
        if index is None:
            return False
        self._items.pop(index)
        self._reset_pause_if_empty()
        return True

    def pause(self) -> bool:
        if not self._items or self._paused:
            return False
        self._paused = True
        return True

    def resume(self) -> bool:
        if not self._paused:
            return False
        self._paused = False
        return True

    def _reset_pause_if_empty(self) -> None:
        if not self._items:
            self._paused = False
            self._edit = None


def _new_item_id() -> str:
    return str(uuid4())


__all__ = [
    "PreparedTurnEntry",
    "QueuedTurnEdit",
    "QueuedTurnRecord",
    "SessionTurnQueue",
    "TurnQueueEnqueueResult",
    "TurnQueueSteerReceipt",
]
````

</details>

<a id="node-2"></a>

## 2. 为什么按了停止还要等一会儿

shield 用来保护内部任务。外层先记住取消，等待内部工作结束，再把取消传给调用方。若内部工作也失败，附加说明能保留第二个线索。只适合等待时间有界的工作。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_cancellation.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_cancellation.py#L1-L35) · 第 1–35 行

<details>
<summary>展开带中文注释的源码</summary>

````python
"""Finish work that must not be abandoned halfway when its caller is cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine


# 导读 · 这段辅助函数专门用于需要完成的工作。
# 导读 · 先确认调用点使用了它，再讨论取消语义。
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
        # 导读 · 区分外部等待者被取消和内部任务自身取消。
        # 导读 · 最终仍可能把取消抛给上层，清理完成并不表示正常返回。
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
````

</details>

<a id="node-3"></a>

## 3. 旁观者如何收到变化

发布者把事件交给订阅者，后者再逐条消费。排查缺失时先确认订阅的起止时间。若涉及压缩，还要看事件是否在等待补齐信息。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_session_events.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_session_events.py#L16-L157) · 第 16–157 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class SessionEventSubscriptions:
    """Fan out future Session events to each subscription independently."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[JsonObject | None]] = set()
        self._closed = False

    # 导读 · 先找订阅创建的位置，再看发布时有哪些接收者。
    # 导读 · 订阅关闭后缺少事件不能推出工作没发生。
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
        subscribers = tuple(self._subscribers)
        self._subscribers.clear()
        for queue in subscribers:
            queue.put_nowait(None)

    # 导读 · 事件流退出时要检查清理逻辑，避免重复连接后同一变化显示两遍。
    async def _event_stream(
        self, queue: asyncio.Queue[JsonObject | None]
    ) -> AsyncIterator[JsonObject]:
        try:
            while True:
                event = await queue.get()
                if event is None:
                    return
                yield event
        finally:
            self._subscribers.discard(queue)


@dataclass
class CompactionEvents:
    """During manual compaction only updates up to the new checkpoint are visible
    before the reply.
    """

    visible_state: PublicSessionState
    watermark: int
    pending: list[JsonObject] = field(default_factory=list, init=False)
    _started: bool = field(default=False, init=False)

    # A lost reply no longer fences publication. Admission still belongs to the
    # operation until the summary settles; a late writer callback owns neither.
    detached: bool = field(default=False, init=False)
    settled: bool = field(default=False, init=False)

    # 导读 · 压缩事件有单独的暂存逻辑。
    # 导读 · 观察时间可能晚于内部发生时间，别用屏幕刷新顺序推导因果。
    def hold(
        self,
        event: JsonObject,
        *,
        next_id: Callable[[], int],
        current: Callable[[], PublicSessionState],
    ) -> list[JsonObject]:
        """The events to publish now; the rest waits in ``pending``.

        ``current`` reads the session's state as of ``event``.
        """
        if self._started or event.get("type") != "session_state_updated":
            self.pending.append(event)
            return []
        state = event["state"]
        assert isinstance(state, dict)
        entries = _entries(state)
        checkpoint = self._new_start(entries)
        if checkpoint is None:
            self.pending.append(event)
            return []

        self._started = True
        # Updates from before the start are not this compaction's. They go out
        # first, so clients add entries in the session's order, and the start
        # shows the session as they left it, up to the new checkpoint.
        earlier, self.pending = self.pending, []
        latest = current()
        history = history_copy(latest.history.entries)
        checkpoint_id = checkpoint["id"]
        assert isinstance(checkpoint_id, str)
        index = entry_index(history, checkpoint_id)
        if index is None:
            history.append(checkpoint)
        else:
            del history[index + 1 :]
        self.visible_state = latest.model_copy(
            update={"history": latest.history.model_copy(update={"entries": history})}
        )
        cursor = event["eventId"]
        assert isinstance(cursor, int)
        self.watermark = cursor
        progress = state_updated_event(
            self.visible_state, session_id=latest.session.id, event_id=cursor
        )
        if event != progress:
            self.pending.append({**event, "eventId": next_id()})
        return [*earlier, progress]

    def _new_start(self, entries: list[JsonValue]) -> JsonObject | None:
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or entry.get("type") != "checkpoint"
                or entry.get("kind") != "compaction"
                or entry.get("generationStatus") != "in_progress"
            ):
                continue
            details = entry.get("details")
            if (
                not isinstance(details, dict)
                or details.get("trigger") != "manual"
                or details.get("attempt") != 1
            ):
                continue
            entry_id = entry.get("id")
            if (
                isinstance(entry_id, str)
                and entry_index(self.visible_state.history.entries, entry_id) is None
            ):
                return entry
        return None


def _entries(state: JsonObject) -> list[JsonValue]:
    history = state["history"]
    assert isinstance(history, dict)
    entries = history["entries"]
    assert isinstance(entries, list)
    return entries


__all__ = ["CompactionEvents", "SessionEventSubscriptions"]
````

</details>

<a id="node-4"></a>

## 4. 另一个时序问题，离开的回合由谁接手

想复现竞争条件，关键是能控制任务停在哪一步。这里用测试替身暂停恢复，让多次请求在同一时刻重叠，再放行检查次数。仅靠随机等待很难稳定检出重复恢复。

测试 · [`tests/app_server/test_left_turns.py`](../../../tests/app_server/test_left_turns.py#L32-L423) · 第 32–423 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class _Token:
    def __init__(self, sessions: _Sessions, session_id: str) -> None:
        self.sessions = sessions
        self.session_id = session_id

    def runs_turn(self) -> bool:
        return self.session_id not in self.sessions.loops_only

    def ended_left_turn(self) -> bool:
        return self.session_id in self.sessions.ended


class _Sessions:
    """What the process holds: a parked token per session, as a resume left it."""

    def __init__(self) -> None:
        self.tokens: dict[str, object] = {}
        self.held: set[str] = set()
        self.resuming_ids: list[str] = []
        # Parked with no turn running, kept open for their scheduled loops.
        self.loops_only: set[str] = set()
        # Whose resume ended the turn a stopped process left.
        self.ended: set[str] = set()

    def parked(self, session_id: str) -> _Token | None:
        return _Token(self, session_id) if session_id in self.tokens else None

    def held_open(self, session_id: str) -> bool:
        return session_id in self.held

    def resuming(self, session_id: str) -> bool:
        return session_id in self.resuming_ids

    async def begin_resume(self, session_id: str) -> asyncio.Future[None]:
        self.resuming_ids.append(session_id)
        return asyncio.get_running_loop().create_future()

    def end_resume(self, session_id: str, claim: asyncio.Future[None]) -> None:
        self.resuming_ids.remove(session_id)


# 导读 · 测试用可控制的恢复动作制造重叠。
# 导读 · 读并发测试时先找谁负责放行，再看谁在等待。
class _Resumes:
    """Resumes that run until released. A plain resume parks its session; an
    interrupt ends it, unless told to leave it running. A loop session's
    reopen (``loops``) interrupts and stays open, as a plain resume.
    """

    def __init__(self, sessions: _Sessions) -> None:
        self.sessions = sessions
        self.calls: list[tuple[str, LeftTurnAction]] = []
        self.release: dict[str, asyncio.Event] = {}
        self.running = 0
        self.peak = 0
        self.fail: set[str] = set()
        self.hang: set[str] = set()
        self.keep_running: set[str] = set()
        self.loops: set[str] = set()
        self.gone: set[str] = set()
        self.refused: set[str] = set()
        self.busy: set[str] = set()

    async def __call__(self, session_id: str, left_turn: LeftTurnAction) -> None:
        self.calls.append((session_id, left_turn))
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if session_id in self.hang:
                await asyncio.Event().wait()
            if session_id in self.fail:
                raise RuntimeError("replay failed")
            if session_id in self.gone:
                raise _gone(session_id)
            if session_id in self.busy:
                raise _busy(session_id)
            if session_id in self.refused:
                raise AppServerResponseError(
                    ProtocolError(
                        code=ProtocolErrorCode.NOT_FOUND,
                        message="Session logging is disabled",
                    )
                )
            if left_turn == "carry_on" or session_id in self.loops:
                await self.release.setdefault(session_id, asyncio.Event()).wait()
                self.sessions.tokens[session_id] = object()
            elif session_id in self.keep_running:
                self.sessions.tokens[session_id] = object()
            else:
                self.sessions.tokens.pop(session_id, None)
        finally:
            self.running -= 1


_durable = SignsInItself()


async def _listed(*ids: str) -> list[str]:
    return list(ids)


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _start(*ids: str) -> tuple[LeftTurns, _Sessions, _Resumes]:
    turns, sessions = LeftTurns(), _Sessions()
    resumes = _Resumes(sessions)
    turns.resume_once(OWNER, lambda: _listed(*ids), resumes, sessions, lender=_durable)
    return turns, sessions, resumes


async def _until_listed(turns: LeftTurns) -> None:
    async with asyncio.timeout(2):
        while (await turns.read(OWNER)).status == "listing":
            await asyncio.sleep(0.01)


def _release(resumes: _Resumes, *ids: str) -> None:
    for session_id in ids:
        resumes.release.setdefault(session_id, asyncio.Event()).set()


@pytest.mark.asyncio
# 导读 · 三个并发恢复的限制属于这里的恢复场景，不能据此推断工具批次的并行上限。
async def test_at_most_three_left_turns_resume_at_once() -> None:
    turns, _sessions, resumes = _start(*(f"s{i}" for i in range(6)))
    await _settle()

    read = await turns.read(OWNER)

    assert resumes.peak == 3
    assert (
        sorted(turn.state for turn in read.turns) == ["queued"] * 3 + ["resuming"] * 3
    )
    _release(resumes, *(f"s{i}" for i in range(6)))
    await turns.close()


@pytest.mark.asyncio
# 导读 · 同一所有者与同一进程是断言里的限定条件。
# 导读 · 跨进程重试要另查持久记录。
async def test_a_left_turn_is_resumed_once_per_owner_per_process() -> None:
    turns, sessions, resumes = _start("a")
    turns.resume_once(OWNER, lambda: _listed("a"), resumes, sessions, lender=_durable)
    _release(resumes, "a")
    await _settle()

    assert resumes.calls == [("a", "carry_on")]
    await turns.close()


@pytest.mark.asyncio
async def test_a_listing_that_fails_reads_so_and_is_tried_again() -> None:
    turns, sessions = LeftTurns(), _Sessions()
    resumes = _Resumes(sessions)

    async def failing() -> list[str]:
        raise RuntimeError("host closed")

    turns.resume_once(OWNER, failing, resumes, sessions, lender=_durable)
    await _settle()
    failed = (await turns.read(OWNER)).status
    turns.resume_once(OWNER, lambda: _listed("a"), resumes, sessions, lender=_durable)
    _release(resumes, "a")
    await _settle()

    assert failed == "listing_failed"
    assert resumes.calls == [("a", "carry_on")]
    await turns.close()


@pytest.mark.asyncio
async def test_an_owner_nothing_resumes_for_reads_and_stops_as_not_resuming() -> None:
    turns = LeftTurns()

    stopped = await turns.interrupt(OWNER)

    assert (await turns.read(OWNER)).status == "not_resuming"
    assert stopped.status == "not_resuming"


@pytest.mark.asyncio
async def test_a_stop_whose_listing_hangs_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_left_turns, "RESUME_TIMEOUT_S", 0.1)
    turns, sessions = LeftTurns(), _Sessions()

    async def hanging() -> list[str]:
        await asyncio.Event().wait()
        return []

    turns.resume_once(OWNER, hanging, _Resumes(sessions), sessions, lender=_durable)

    stopped = await asyncio.wait_for(turns.interrupt(OWNER), 2)

    assert (stopped.status, stopped.turns) == ("listing_timed_out", [])
    await turns.close()


@pytest.mark.asyncio
async def test_read_says_whether_the_listing_is_still_running() -> None:
    turns, sessions = LeftTurns(), _Sessions()
    listed = asyncio.Event()

    async def slow() -> list[str]:
        await listed.wait()
        return []

    turns.resume_once(OWNER, slow, _Resumes(sessions), sessions, lender=_durable)
    await _settle()
    listing = (await turns.read(OWNER)).status
    listed.set()
    await _settle()

    assert (listing, (await turns.read(OWNER)).status) == ("listing", "listed")
    await turns.close()


@pytest.mark.asyncio
async def test_a_resumed_turn_reads_as_running_while_it_runs_with_no_client() -> None:
    turns, sessions, resumes = _start("a", "b")
    _release(resumes, "a", "b")
    await _settle()
    del sessions.tokens["b"]

    read = await turns.read(OWNER)

    assert [(turn.session_id, turn.state) for turn in read.turns] == [("a", "running")]
    await turns.close()


@pytest.mark.asyncio
async def test_a_turn_a_client_took_since_is_neither_read_nor_stopped() -> None:
    turns, sessions, resumes = _start("a")
    _release(resumes, "a")
    await _settle()
    sessions.tokens.pop("a")
    sessions.held.add("a")

    read = await turns.read(OWNER)
    stopped = (await turns.interrupt(OWNER)).turns

    assert read.turns == []
    assert [(item.session_id, item.outcome) for item in stopped] == [
        ("a", "taken_by_client")
    ]
    assert resumes.calls == [("a", "carry_on")]
    await turns.close()


@pytest.mark.asyncio
async def test_another_owner_reads_and_stops_nothing() -> None:
    turns, _sessions, resumes = _start("a")
    _release(resumes, "a")
    await _settle()

    assert (await turns.read(BOB)).turns == []
    assert (await turns.interrupt(BOB)).turns == []
    await turns.close()


@pytest.mark.asyncio
# 导读 · 观察停止发生时还有哪些恢复动作在途。
# 导读 · 把停止请求与所有任务都结束分成两个时间点。
async def test_stopping_ends_queued_turns_without_running_them_and_interrupts_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_left_turns, "_CONCURRENCY", 1)
    turns, _sessions, resumes = _start("a", "b")
    await _settle()

    stopping = asyncio.create_task(turns.interrupt(OWNER))
    await _settle()
    _release(resumes, "a")
    stopped = (await asyncio.wait_for(stopping, 1)).turns

    assert ("b", "interrupt") in resumes.calls
    assert ("b", "carry_on") not in resumes.calls
    assert sorted((item.session_id, item.outcome) for item in stopped) == [
        ("a", "interrupted"),
        ("b", "ended_before_running"),
    ]
    await turns.close()


@pytest.mark.asyncio
async def test_a_queued_turn_still_running_after_its_interrupt_is_reported_and_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_left_turns, "_CONCURRENCY", 1)
    turns, _sessions, resumes = _start("a", "b")
    resumes.keep_running.add("b")
    await _settle()

    stopping = asyncio.create_task(turns.interrupt(OWNER))
    await _settle()
    _release(resumes, "a")
    stopped = (await asyncio.wait_for(stopping, 1)).turns

    assert resumes.calls.count(("b", "interrupt")) == 2
    assert sorted((item.session_id, item.outcome) for item in stopped) == [
        ("a", "interrupted"),
        ("b", "still_running"),
    ]
    assert [
        (turn.session_id, turn.state) for turn in (await turns.read(OWNER)).turns
    ] == [("b", "running")]
    await turns.close()


@pytest.mark.asyncio
async def test_a_turn_that_runs_on_after_its_interrupt_is_reported_and_kept() -> None:
    turns, _sessions, resumes = _start("a")
    _release(resumes, "a")
    await _settle()
    resumes.keep_running.add("a")

    stopped = (await turns.interrupt(OWNER)).turns

    assert [(item.session_id, item.outcome) for item in stopped] == [
        ("a", "still_running")
    ]
    assert [turn.state for turn in (await turns.read(OWNER)).turns] == ["running"]
    await turns.close()


@pytest.mark.asyncio
async def test_a_resume_that_fails_reads_as_failed() -> None:
    turns, _sessions, resumes = _start("a")
    resumes.fail.add("a")
    await _settle()

    read = await turns.read(OWNER)
    stopped = (await turns.interrupt(OWNER)).turns

    assert [(turn.session_id, turn.state) for turn in read.turns] == [("a", "failed")]
    assert [(item.session_id, item.outcome) for item in stopped] == [("a", "failed")]
    await turns.close()


@pytest.mark.asyncio
async def test_a_hung_resume_gives_up_so_a_stop_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_left_turns, "RESUME_TIMEOUT_S", 0.1)
    turns, sessions = LeftTurns(), _Sessions()
    resumes = _Resumes(sessions)
    resumes.hang.add("a")
    turns.resume_once(OWNER, lambda: _listed("a"), resumes, sessions, lender=_durable)

    stopped = (await asyncio.wait_for(turns.interrupt(OWNER), 2)).turns

    assert [(item.session_id, item.outcome) for item in stopped] == [("a", "failed")]
    assert sessions.resuming_ids == []
    await turns.close()


@pytest.mark.asyncio
async def test_a_resume_s_wait_for_its_session_counts_against_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_left_turns, "RESUME_TIMEOUT_S", 0.4)
    sessions = _Sessions()
    claim = sessions.begin_resume

    async def slow_claim(session_id: str) -> asyncio.Future[None]:
        await asyncio.sleep(0.3)
        return await claim(session_id)

    sessions.begin_resume = slow_claim  # type: ignore[method-assign]
    turns, resumes = LeftTurns(), _Resumes(sessions)
    resumes.hang.add("a")
    turns.resume_once(OWNER, lambda: _listed("a"), resumes, sessions, lender=_durable)
    loop = asyncio.get_running_loop()
    started = loop.time()

    stopped = (await asyncio.wait_for(turns.interrupt(OWNER), 2)).turns

    assert loop.time() - started < 0.6
    assert [(item.session_id, item.outcome) for item in stopped] == [("a", "failed")]
    await turns.close()


@pytest.mark.asyncio
async def test_two_stops_at_once_interrupt_each_turn_once() -> None:
    turns, _sessions, resumes = _start("a")
    _release(resumes, "a")
    await _settle()

    first, second = await asyncio.gather(turns.interrupt(OWNER), turns.interrupt(OWNER))

    assert [call for call in resumes.calls if call[1] == "interrupt"] == [
        ("a", "interrupt")
    ]
    assert [item.outcome for item in first.turns + second.turns] == ["interrupted"]
    await turns.close()
````

</details>

## 回到案例

把取消编辑换成中断当前回合。前者处理草稿身份，后者涉及执行任务。若写入已发生，取消不会自动生成一笔反向编辑。

[回到第 09 章](../09-control.md)
