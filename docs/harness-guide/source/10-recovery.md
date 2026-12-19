# 10 源码精读 · 写到一半进程退出，重开后该不该再写一次

[返回本章案例](../10-recovery.md) · [全书目录](../README.md)

先只读核对目标文件与完整差异，再查客户端命令标识和回执状态。若需要恢复，确认快照和日志所属代次。若用户实际想撤销，再单独调查回退选项、文件记录和回退后的磁盘内容。

1. [先用一段残缺的日志练手](#node-1)
2. [找到这一代状态和未决命令](#node-2)
3. [Core 从什么材料恢复](#node-3)
4. [回退究竟能恢复哪些文件](#node-4)

<a id="node-1"></a>

## 1. 先用一段残缺的日志练手

如果崩溃发生在 UTF-8 汉字写到一半时，直接解码整个尾块可能失败。这里先按字节找最后一个换行，再确定可读范围。换行只标识行边界，内容是否合法还要另验。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_session_log.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_session_log.py#L23-L164) · 第 23–164 行

<details>
<summary>展开带中文注释的源码</summary>

````python
@dataclass(frozen=True, slots=True)
class LogFile:
    path: Path
    first_sequence: int
    log_id: str


@dataclass(frozen=True, slots=True)
class LogLine:
    offset: int
    data: bytes
    """The line without its ``\\n``."""


# 导读 · 从命名和枚举函数判断有哪些分段。
# 导读 · 不要默认目录里按字符串排序的最后一个文件就是当前段。
def log_file_name(first_sequence: int, log_id: str) -> str:
    name = f"{first_sequence:016d}-{log_id}.jsonl"
    if _LOG_FILE_PATTERN.fullmatch(name) is None:
        raise ValueError(f"invalid session log name: {name}")
    return name


def log_files(session_root: Path) -> list[LogFile]:
    """The session's plain logs, oldest first.

    A sealed log may be compressed (``.jsonl.gz``); no resume reads one, since
    every log starts with a checkpoint, so only plain logs are listed.
    """
    directory = session_root / LOGS_DIRNAME
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    files: list[LogFile] = []
    for name in names:
        match = _LOG_FILE_PATTERN.fullmatch(name)
        if match is None:
            continue
        files.append(
            LogFile(
                path=directory / name,
                first_sequence=int(match.group(1)),
                log_id=match.group(2),
            )
        )
    files.sort(key=lambda file: (file.first_sequence, file.log_id))
    return files


def current_log(session_root: Path) -> LogFile | None:
    files = log_files(session_root)
    return files[-1] if files else None


# 导读 · 纸上写字节序列 A、换行、B。
# 导读 · 长度为 3，但最后一个换行之后的 B 没有提交，返回边界是 2。
def committed_length(path: Path) -> int:
    """Bytes up to and including the last ``\\n``.

    A torn line left by a crash mid-write has no ``\\n`` and was never
    committed, so it lies past this length.
    """
    with path.open("rb") as file:
        end = os.fstat(file.fileno()).st_size
        position = end
        while position > 0:
            size = min(READ_BLOCK_BYTES, position)
            position -= size
            file.seek(position)
            block = file.read(size)
            newline = block.rfind(b"\n")
            if newline >= 0:
                return position + newline + 1
            if end - position > MAX_LINE_BYTES:
                raise ValueError("session log ends in an oversized torn line")
        return 0


# 导读 · 逆向读取适合先找最近记录。
# 导读 · 留意跨块拼接，不能把磁盘读取块当成完整行。
def reverse_lines(path: Path, end: int) -> Iterator[LogLine]:
    """Yield the complete lines before ``end``, newest first.

    ``end`` must be a committed length. Reads ``READ_BLOCK_BYTES`` at a time, so
    stopping early reads only the tail of the file.
    """
    if end <= 0:
        return
    with path.open("rb") as file:
        # The byte at end - 1 is the last line's "\n"; the region before it holds
        # the lines, each ended by the "\n" that starts the next.
        position = end - 1
        carry = b""
        while position > 0:
            size = min(READ_BLOCK_BYTES, position)
            position -= size
            file.seek(position)
            block = file.read(size)
            if len(block) != size:
                raise ValueError("session log shrank while it was read")
            buffer = block + carry
            stop = len(buffer)
            while True:
                newline = buffer.rfind(b"\n", 0, stop)
                if newline < 0:
                    break
                yield LogLine(
                    offset=position + newline + 1, data=buffer[newline + 1 : stop]
                )
                stop = newline
            carry = buffer[:stop]
            if len(carry) > MAX_LINE_BYTES:
                raise ValueError("session log line is too large")
        yield LogLine(offset=0, data=carry)


# 导读 · 正向读取再做一次核对。
# 导读 · 按字节定位时，中文字符数与字节偏移不同。
def forward_lines(path: Path, start: int, end: int) -> Iterator[LogLine]:
    """Yield the complete lines in ``[start, end)``, oldest first.

    ``start`` must begin a line and ``end`` must be a committed length.
    """
    if start >= end:
        return
    with path.open("rb") as file:
        file.seek(start)
        position = start
        carry = b""
        carry_offset = start
        while position < end:
            block = file.read(min(READ_BLOCK_BYTES, end - position))
            if not block:
                raise ValueError("session log shrank while it was read")
            position += len(block)
            buffer = carry + block
            begin = 0
            while True:
                newline = buffer.find(b"\n", begin)
                if newline < 0:
                    break
                yield LogLine(offset=carry_offset + begin, data=buffer[begin:newline])
                begin = newline + 1
            carry = buffer[begin:]
            carry_offset += begin
            if len(carry) > MAX_LINE_BYTES:
                raise ValueError("session log line is too large")
        if carry:
            raise ValueError("session log range does not end at a line boundary")
````

</details>

<a id="node-2"></a>

## 2. 找到这一代状态和未决命令

把预留命令想成已经登记但还没办完的事项。参数摘要可以确认两份申请是否一致，无法独自把事情办完。日志折入快照后，仍未完成的申请需要保留可以继续执行的材料。

实现 · [`harness/runtimes/python/python/agere_local_harness/agere/_storage.py`](../../../harness/runtimes/python/python/agere_local_harness/agere/_storage.py#L582-L813) · 第 582–813 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 从当前指针追到代次，先确定读取的是同一组材料。
# 导读 · 多份旧快照同时存在时别按修改时间拼装。
class CurrentPointerV1(_StoredModel):
    store_format: Literal["agere.unified-session-store/v1"] = STORE_FORMAT
    # Optional so pre-delta (minor-1) pointers restore unambiguously to 1.
    store_format_minor: int = Field(default=1, ge=1)
    session_id: str
    generation: Generation
    snapshot_sequence: int = Field(ge=0)
    manifest_sha256: Sha256

    @classmethod
    def newer_minor(cls, document: JsonValue) -> int | None:
        """Return the pointer minor when it is newer than this reader understands.

        A newer writer records a higher ``store_format_minor`` and may add
        pointer fields alongside it. The minor is read from the raw document
        first so that the reason is the minor rather than whichever unknown field
        happened to appear next to it: a higher minor means the store needs a
        newer reader. A pointer at this reader's minor describes a store it can
        read, so anything recorded beside the minor is carried unread.
        """
        if not isinstance(document, dict):
            return None
        minor = document.get("store_format_minor")
        if isinstance(minor, bool) or not isinstance(minor, int):
            return None
        return minor if minor > READABLE_STORE_FORMAT_MINOR else None


class StoredFileV1(_StoredModel):
    path: str
    sha256: Sha256
    chunks: tuple[Sha256, ...] | None = None
    """Ordered pool chunks whose concatenation refills the document's transcript.

    ``path`` and ``sha256`` then describe the envelope, which holds that list
    empty. Absent on records written before the pool existed and on records
    whose document carries no transcript, both of which are stored whole.
    """

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if value in {"", ".", ".."} or "/" in value or "\\" in value:
            raise ValueError("generation record path must be one file name")
        return value


class StoredCheckpointV1(StoredFileV1):
    checkpoint_version: Literal[1] = 1


# 导读 · 日志段记录起始序列与路径。
# 导读 · 路径通过格式验证后还要核对与快照的衔接。
class RecoveryJournalSegmentV1(_StoredModel):
    path: str
    first_sequence: int = Field(ge=1)

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if _JOURNAL_PATH_PATTERN.fullmatch(value) is None:
            raise ValueError("invalid recovery journal segment path")
        return value


# 导读 · 清单把检查点、运行状态、投影和日志段放在一起。
# 导读 · 只复制一份检查点会缺失其他部分。
class GenerationManifestV1(_StoredModel):
    manifest_version: Literal[1] = 1
    session_id: str
    generation: Generation
    created_at: Timestamp
    snapshot_sequence: int = Field(ge=0)
    execution_state: Literal["quiescent", "recoverable"]
    checkpoint: StoredCheckpointV1
    runtime_state: StoredFileV1
    projection_state: StoredFileV1
    # Only a generation written before minor 3 names an export document; the reader
    # derives that document now, and leaves the record it no longer needs unread.
    interop_export: StoredFileV1 | None = None
    recovery_journal_segment: RecoveryJournalSegmentV1

    @model_validator(mode="after")
    def validate_sequence(self) -> Self:
        if self.recovery_journal_segment.first_sequence != self.snapshot_sequence + 1:
            raise ValueError("journal segment must begin after the snapshot sequence")
        if (
            self.runtime_state.chunks is not None
            and len(self.runtime_state.chunks) != 1
        ):
            # The runtime state has no transcript. Its one poolable field is the
            # capability catalog, which travels as a single item and so always
            # seals into exactly one chunk.
            raise ValueError("a pooled capability catalog must be one chunk")
        # A quiescent generation may or may not name an export, depending on which
        # build wrote it. A recoverable one never had a committed history to export.
        if self.execution_state == "recoverable" and self.interop_export is not None:
            raise ValueError("a recoverable generation cannot have an interop export")
        # Only a build that predates the pool ever named an export, so such a record
        # is always monolithic; the chunk collector relies on that to ignore it.
        if self.interop_export is not None and self.interop_export.chunks is not None:
            raise ValueError("an interop export record predates the chunk pool")
        return self


# 导读 · reserved 表示预留。
# 导读 · 摘要可用于比对参数，却不能反向还原参数。
# 导读 · 旧格式如果缺少原参数，恢复能力会受到限制。
class CommandReceiptV1(_StoredModel):
    client_command_id: str
    method: str
    params_sha256: Sha256
    state: Literal["reserved", "succeeded", "failed"]
    response: JsonValue = None
    params: dict[str, JsonValue] | None = None
    """The parameters a reserved command is resumed from.

    A reservation outlives the journal record that made it: folding the journal
    into a snapshot keeps the receipt and drops the record, so a receipt that
    described its command only by digest left nothing to resume the command
    from. Settled receipts drop the parameters again, and a reserved receipt
    restored from a generation written before this field existed has none --
    that reservation is unresumable and is reported as orphaned instead.
    """
    abandon_on_restart: bool = False
    """Whether recovery settles this reservation as failed if it is still open.

    Set when nothing will ever re-send the command, because the Runtime made
    up its ID from state a restart discards. Kept reserved, it would hold the
    Session off quiescence for good. Unset, a sender that comes back -- a
    client retrying, or a parent recovering its subagent Action -- finds the
    reservation still open and resumes it.
    """

    @model_validator(mode="after")
    # 导读 · 对照参数与摘要的一致性检查。
    # 导读 · 排障时展示命令标识和状态即可，避免泄露原参数。
    def validate_params_digest(self) -> Self:
        if self.params is None:
            return self
        if self.state != "reserved":
            raise ValueError("a settled command receipt carries no parameters")
        if self.params_sha256 != sha256_json(self.params):
            raise ValueError("command parameter digest does not match its content")
        return self


_RELEASABLE_ACTION_KINDS: frozenset[str] = frozenset({
    "completion",
    "tool",
    "hook",
    "process",
    "callback",
    "child",
    "filesystem",
})
"""Kinds ``_release_settled_actions`` may drop once settled and released by Core.

Naming kinds keeps the release fail-closed: a kind added to the Literal is kept
until someone audits its read-back paths and lists it here, and
``test_every_action_kind_is_classified_for_release`` fails until they do.
"""

_BODY_PRUNABLE_ACTION_KINDS: frozenset[str] = _RELEASABLE_ACTION_KINDS - {"process"}
"""Kinds whose entries may carry ``request_pruned`` or ``result_pruned``.

Generations once kept every settled entry and dropped only its bodies, never a
process Action's; such entries still load and are released at the next
publication.
"""


# 导读 · 运行时动作有自己的记录。
# 导读 · 一次客户端命令可能引发多个动作，不能用最终一项替代整轮事实。
class RuntimeActionV1(_StoredModel):
    action_id: str
    kind: Literal[
        "completion", "tool", "hook", "process", "callback", "child", "filesystem"
    ]
    state: Literal["pending", "running", "succeeded", "failed"]
    request_sha256: Sha256
    request: JsonValue
    lease_id: str | None = None
    recovery_mode: Literal[
        "reconnect_or_fail", "redeliver", "idempotent_retry", "reconcile", "fail"
    ]
    process_manager_instance_id: str | None = None
    process_request_sha256: Sha256 | None = None
    prepared_process_start: PreparedProcessStartV1 | None = None
    result: JsonValue = None
    request_pruned: bool = False
    """Whether a settled Action's ``request`` was dropped while its entry was kept.

    ``request_sha256`` still describes the original request. Such entries come
    from generations that dropped bodies rather than whole settled entries; this
    build releases them at its next publication unless recovery still needs them.
    """
    result_pruned: bool = False
    """Whether a settled Action's ``result`` was dropped.

    Only ``_resolve_action``'s redelivery short-circuit reads a result back, and
    only for Actions Core still holds, which were never pruned. The flag separates
    "pruned" from "never produced one" so that an unexpected read fails with an
    explanation instead of validating ``None``.
    """

    @model_validator(mode="after")
    def validate_request_digest(self) -> Self:
        if self.request_pruned:
            if self.request is not None:
                raise ValueError("a pruned action request must be empty")
            if self.kind not in _BODY_PRUNABLE_ACTION_KINDS:
                raise ValueError(f"a {self.kind} action request cannot be pruned")
            if self.state in {"pending", "running"}:
                raise ValueError("an unsettled action request cannot be pruned")
        elif self.request_sha256 != sha256_json(self.request):
            raise ValueError("action request digest does not match its content")
        if self.result_pruned:
            if self.result is not None:
                raise ValueError("a pruned action result must be empty")
            if self.kind not in _BODY_PRUNABLE_ACTION_KINDS:
                raise ValueError(f"a {self.kind} action result cannot be pruned")
            if self.state in {"pending", "running"}:
                raise ValueError("an unsettled action result cannot be pruned")
        dispatch_values = (
            self.process_manager_instance_id,
            self.process_request_sha256,
        )
        if any(value is None for value in dispatch_values) != all(
            value is None for value in dispatch_values
        ):
            raise ValueError("process dispatch identity must be complete")
        if self.prepared_process_start is not None:
            prepared = self.prepared_process_start
            if (
                self.process_manager_instance_id is None
                or prepared.start_action_id != self.action_id
                or prepared.start_call_id != _action_call_id(self.request)
                or prepared.manager_instance_id != self.process_manager_instance_id
                or _action_name(self.request) != "process.start"
            ):
                raise ValueError("prepared process start disagrees with its Action")
        return self
````

</details>

<a id="node-3"></a>

## 3. Core 从什么材料恢复

区分解码失败与恢复状态失败。前者先问读者认识这种格式吗，后者再问状态和配置能否共同成立。不要把所有加载异常都当作磁盘损坏。

实现 · [`harness/core/src/core/checkpoint.rs`](../../../harness/core/src/core/checkpoint.rs#L1-L77) · 第 1–77 行

<details>
<summary>展开带中文注释的源码</summary>

````rust
use serde::{Deserialize, Serialize};

use crate::core::config::{ContextSettings, HarnessConfig};
use crate::core::error::RestoreError;
use crate::core::state::HarnessState;

mod v1;

#[cfg(test)]
mod fixture_tests;

#[cfg(test)]
mod tests;

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(transparent)]
pub(crate) struct Checkpoint(CheckpointVersion);

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(untagged)]
enum CheckpointVersion {
    V1(v1::CheckpointV1),
}

impl Checkpoint {
    // 导读 · 捕获入口只负责它拥有的状态。
    // 导读 · 将工作区文件内容从这份检查清单里单独列出。
    pub(crate) fn capture(state: &HarnessState) -> Result<Self, String> {
        v1::CheckpointV1::capture(state).map(|checkpoint| Self(CheckpointVersion::V1(checkpoint)))
    }

    /// Restores the checkpoint under `config` without a move.
    #[cfg(test)]
    // 导读 · 读取时确认输入来自兼容的写入版本，再跟进解码与恢复。
    pub(crate) fn restore(self, config: HarnessConfig) -> Result<HarnessState, String> {
        self.restore_moved_from(config, None)
            .map_err(|error| error.to_string())
    }

    /// Restores the checkpoint under `config`. With `moved_from`, the context
    /// settings the checkpoint was taken under, the Session first moves to
    /// `config` by the rule a reconfiguration applies.
    pub(crate) fn restore_moved_from(
        self,
        config: HarnessConfig,
        moved_from: Option<&ContextSettings>,
    ) -> Result<HarnessState, RestoreError> {
        match self.0 {
            CheckpointVersion::V1(checkpoint) => checkpoint.restore(config, moved_from),
        }
    }
}

#[derive(Deserialize)]
struct CheckpointVersionProbe {
    checkpoint_version: u64,
}

/// The `checkpoint_version` of the saved checkpoint `value` when a newer build
/// saved it, in a version this build does not restore, so a Runtime can tell it
/// from a damaged one before it restores it. `None` for any other value: one
/// this build restores, an older or a damaged one, which `decode_checkpoint`
/// refuses as before.
// 导读 · 遇到需要更高版本读者的记录，应保留原件。
// 导读 · 改版本字段会掩盖真正的结构差异。
pub(crate) fn checkpoint_requires_newer_reader(value: &str) -> Option<u64> {
    let version = serde_json::from_str::<CheckpointVersionProbe>(value)
        .ok()?
        .checkpoint_version;
    (version > u64::from(v1::CHECKPOINT_VERSION)).then_some(version)
}

pub(crate) fn decode_checkpoint(value: &str) -> Result<Checkpoint, String> {
    let version: CheckpointVersionProbe = serde_json::from_str(value)
        .map_err(|error| format!("invalid session checkpoint JSON: {error}"))?;
    match version.checkpoint_version {
        version if version == u64::from(v1::CHECKPOINT_VERSION) => serde_json::from_str(value)
            .map(|checkpoint| Checkpoint(CheckpointVersion::V1(checkpoint)))
            .map_err(|error| format!("invalid session checkpoint JSON: {error}")),
        version => Err(format!("unsupported session checkpoint version {version}")),
    }
}
````

</details>

<a id="node-4"></a>

## 4. 回退究竟能恢复哪些文件

重点圈出 restore_files=True。测试先建立实际文件变化，随后同时检查返回路径、恢复错误和磁盘状态。若只验证回退接口成功返回，文件留在错误版本也可能漏检。

测试 · [`tests/app_server/backend_contract/test_rewind.py`](../../../tests/app_server/backend_contract/test_rewind.py#L549-L713) · 第 549–713 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 测试先构造文件工具调用。
# 导读 · 这个前提限制了结论范围，不能据此承诺撤销任意外部命令。
def _write_file_tool_call(
    target: Path, content: str, *, call_id: str = "call_write"
) -> dict[str, Any]:
    """One model write of ``target``, in the backend's own tool vocabulary."""
    name = "write_file"
    path_key = "path"
    return {
        "id": call_id,
        "index": 0,
        "function": {
            "name": name,
            "arguments": json.dumps({path_key: str(target), "content": content}),
        },
    }


def _overwrite_tool_call(target: Path, content: str) -> dict[str, Any]:
    """One model overwrite of ``target``."""
    name = "write_file"
    arguments: dict[str, Any] = {"path": str(target), "content": content}
    return {
        "id": "call_overwrite",
        "index": 0,
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


@pytest.mark.one_path
@pytest.mark.asyncio
# 导读 · 新建情形先确认文件出现，再检查回退后是否消失。
# 导读 · 两个断言缺一都会让从未写入的错误蒙混过关。
async def test_in_place_rewind_restores_a_file_the_rewound_turn_created(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    target = tmp_path / "created.txt"
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "", tool_calls=[_write_file_tool_call(target, "created")]
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await act(session, "create the file", "user-1")
        assert target.read_text(encoding="utf-8") == "created"
        entry_id = _user_entry_id(session, "create the file")

        paths = await session.resources.sessions.rewind_preview(entry_id)
        result = await session.resources.sessions.rewind(
            entry_id, restore_files=True, inplace=True
        )

        assert paths == [str(target.resolve())]
        assert result.restored_paths == [str(target.resolve())]
        assert result.restore_errors == []
        assert not target.exists()
    finally:
        await connection.host.close()


@pytest.mark.one_path
@pytest.mark.asyncio
# 导读 · 覆盖情形要保存旧内容，最后比较完整内容。
# 导读 · 只检查文件存在会同时放过新旧两个版本。
async def test_in_place_rewind_restores_a_file_the_rewound_turn_overwrote(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    target = tmp_path / "config.yaml"
    target.write_text("key: original", encoding="utf-8")
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "", tool_calls=[_overwrite_tool_call(target, "key: overwritten")]
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await act(session, "overwrite the config", "user-1")
        assert target.read_text(encoding="utf-8") == "key: overwritten"

        changes = await session.resources.sessions.rewind_has_file_changes(
            _user_entry_id(session, "overwrite the config")
        )
        result = await session.resources.sessions.rewind(
            _user_entry_id(session, "overwrite the config"),
            restore_files=True,
            inplace=True,
        )

        assert changes
        assert result.restored_paths == [str(target.resolve())]
        assert target.read_text(encoding="utf-8") == "key: original"
    finally:
        await connection.host.close()


@pytest.mark.one_path
@pytest.mark.asyncio
# 导读 · 分叉后再查继承回合的文件记录。
# 导读 · 会话身份变化与文件历史能否追溯是两个问题。
async def test_a_fork_restores_files_of_the_turns_it_inherited(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    inherited = tmp_path / "inherited.txt"
    rewound = tmp_path / "rewound.txt"
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "", tool_calls=[_write_file_tool_call(inherited, "first")]
            ),
            backend_contract_mistral_response("Done."),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _write_file_tool_call(rewound, "second", call_id="call_second")
                ],
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await act(session, "create the first file", "user-1")
        await act(session, "create the second file", "user-2")
        await session.resources.sessions.rewind(
            _user_entry_id(session, "create the second file"),
            restore_files=False,
            inplace=False,
        )
        entry_id = _user_entry_id(session, "create the first file")

        paths = await session.resources.sessions.rewind_preview(entry_id)
        result = await session.resources.sessions.rewind(
            entry_id, restore_files=True, inplace=True
        )

        assert paths == [str(inherited.resolve())]
        assert result.restored_paths == [str(inherited.resolve())]
        assert not inherited.exists()
        # The fork never recorded the turn it rewound past.
        assert rewound.read_text(encoding="utf-8") == "second"
    finally:
        await connection.host.close()
````

</details>

## 回到案例

把原来存在的文件换成这轮新建的文件。撤销覆盖时需要找回旧内容，撤销新建时原状态是不存在。两种情况都不能只检查聊天记录少了一条。

[回到第 10 章](../10-recovery.md)
