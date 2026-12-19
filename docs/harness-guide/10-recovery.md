# 第 10 章 恢复：持久化、重开与回退

## 跟着案例走 · 写到一半进程退出，重开后该不该再写一次

再次打开项目，文件已经是 3，最后一条可见消息却是准备写入。先把手从重试键上移开。日志、命令回执、可恢复状态和工作区可以停在不同位置。只凭最后一行无法排列它们的先后。

**先画出路径**

先只读核对目标文件与完整差异，再查客户端命令标识和回执状态。若需要恢复，确认快照和日志所属代次。若用户实际想撤销，再单独调查回退选项、文件记录和回退后的磁盘内容。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 日志末尾缺换行 | 只取最后完整行之前及该行 | 尾部残片不能证明命令完成 |
| 命令仍为 reserved | 看是否保存了可恢复参数 | 仅有摘要不能重建原请求 |
| 磁盘已经是 3 | 比较超时、注释和其他差异 | 先排除重复写入的必要 |
| 明确要回退且启用 restore_files=True | 检查 restored_paths 与 restore_errors | 最后仍需核对真实路径和内容 |

**只改一个条件**

把原来存在的文件换成这轮新建的文件。撤销覆盖时需要找回旧内容，撤销新建时原状态是不存在。两种情况都不能只检查聊天记录少了一条。

**带着这张表读源码**

[先用一段残缺的日志练手](source/10-recovery.md#node-1) → [找到这一代状态和未决命令](source/10-recovery.md#node-2) → [Core 从什么材料恢复](source/10-recovery.md#node-3) → [回退究竟能恢复哪些文件](source/10-recovery.md#node-4)

---

> **本章只回答一个问题**：历史里说的、内存里记的、磁盘上的，为什么可以同时成立且互不相同？
> **前置知识**：[第 09 章 控制](09-control.md)。
> **本章在全书的位置**：第 03 章的 ④ 回填，会落到磁盘上。这一章讲那一步怎么落地、重开时怎么接上。

---

## 1. 先猜

分支 E：你把 `retries` 改成了 `3`，然后关掉终端。期间你用编辑器把 `settings.toml` 改成 `4`。现在重新打开会话。

**预测**：

1. 对话里最后一句说的是几？
2. 你问"现在是几"，模型第一次回答会基于什么？
3. 磁盘上此刻是几？

---

## 2. 三层，各管各的

| 层 | 是什么 | 谁写 | 关了之后还在吗 |
| :--- | :--- | :--- | :--- |
| **完整历史** | 会话里发生过的全部消息与工具结果 | Runtime 追加写 | 在（落盘） |
| **检查点** | Core 状态机的可序列化快照 | Core `capture` | 在（落盘） |
| **磁盘文件** | 你那个 `settings.toml` | 执行器 | 在（但**别人也能改**） |

**答案**：对话里说 `3`（历史记录）；磁盘是 `4`（外部改的）；模型要回答"现在是几"，**必须重新读一次**才知道。

---

## 3. 检查点：把状态机存下来

```rust
// harness/core/src/core/checkpoint.rs
use serde::{Deserialize, Serialize};

use crate::core::config::{ContextSettings, HarnessConfig};
use crate::core::error::RestoreError;
use crate::core::state::HarnessState;

mod v1;

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(transparent)]
pub(crate) struct Checkpoint(CheckpointVersion);

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(untagged)]
enum CheckpointVersion {
    V1(v1::CheckpointV1),
}

impl Checkpoint {
    pub(crate) fn capture(state: &HarnessState) -> Result<Self, String> {
        v1::CheckpointV1::capture(state).map(|checkpoint| Self(CheckpointVersion::V1(checkpoint)))
    }

    /// Restores the checkpoint under `config` without a move.
    #[cfg(test)]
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
            /* … */
        }
    }
}
```

**三个设计点**：

1. **版本化**：`CheckpointVersion` 目前只有 `V1`。带版本号是为了以后能读旧快照。
2. **`restore_moved_from(config, moved_from)`**：恢复时要把**当前配置**一起传进去——因为配置可能变了（比如换了模型），快照里的上下文设置也要跟着迁移。
3. **只存状态机**：快照里**不含**磁盘文件的内容。

### 3.1 为什么恢复要带 config

`restore_moved_from` 的那句注释是关键：

> `With moved_from, the context settings the checkpoint was taken under, the Session first moves to config by the rule a reconfiguration applies.`

**意思**：如果快照是在"模型 A + 上下文设置 X"下取的，而你现在换成了"模型 B + 上下文设置 Y"，那么恢复不是简单套用旧状态，而是**按重配置的规则先迁移一次**。

**为什么**：上下文设置（比如预算、图片投递方式）会影响模型输入的投影。用旧设置恢复新模型，会算出错的预算。

---

## 4. 追加式日志：一行一条，写完才算

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session_log.py
"""Files and lines of an append-only session log.

A log session keeps its records in ``logs/<first sequence>-<log id>.jsonl``.
Each record is one line; a line counts once its ``\\n`` is on disk, so a reader
samples the committed length first and never looks past it. This module knows
files and bytes only: ``_storage`` parses the records.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import os
from pathlib import Path
import re

LOGS_DIRNAME = "logs"
READ_BLOCK_BYTES = 64 * 1024
MAX_LINE_BYTES = 64 * 1024 * 1024
_LOG_FILE_PATTERN = re.compile(r"^([0-9]{16})-([0-9a-f]{32})\.jsonl$")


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


def log_file_name(first_sequence: int, log_id: str) -> str:
    name = f"{first_sequence:016d}-{log_id}.jsonl"
    if _LOG_FILE_PATTERN.fullmatch(name) is None:
        raise ValueError(f"invalid session log name: {name}")
```

**读那段 docstring 的两句话**：

- `Each record is one line; a line counts once its \n is on disk` —— **换行符落盘才算数**；
- `a reader samples the committed length first and never looks past it` —— 读之前先取"已提交长度"，**绝不越过它**。

**这就是"写到一半"不会污染读的原因**：半行没有 `\n`，就不算一条。

**三个常量也值得注意**：

| 常量 | 值 | 作用 |
| :--- | :--- | :--- |
| `READ_BLOCK_BYTES` | 64 KiB | 读文件时的块大小 |
| `MAX_LINE_BYTES` | 64 MiB | 单行上限（防坏数据把内存吃爆） |
| `_LOG_FILE_PATTERN` | 16 位数字 + 32 位 hex | 文件名校验 |

**文件名带信息**：`<16 位序号>-<32 位 log id>.jsonl`——序号单调，日志可以滚动切分。

---

## 5. 原子替换：`durable_replace`

```python
# harness/runtimes/python/python/agere_local_harness/agere/_storage.py
def durable_replace(source: Path, target: Path) -> None:
    """Move ``source`` over ``target``, retrying Windows sharing violations."""
    _durable_replace(source, target)


def _durable_replace(source: Path, target: Path) -> None:
    if not _is_windows():
        os.replace(source, target)
        return
    _windows_replace(source, target)


def _windows_replace(source: Path, target: Path) -> None:
    # Antivirus scanners and indexers briefly hold freshly written files open.
    for attempt in range(_WINDOWS_REPLACE_ATTEMPTS):
        try:
            _move_file_ex(source, target)
            return
        except OSError as exc:
            transient = getattr(exc, "winerror", None) in _WINDOWS_TRANSIENT_ERRORS
            if not transient or attempt == _WINDOWS_REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_WINDOWS_REPLACE_BASE_DELAY_SECONDS * 2**attempt)
```

**要点**：

- POSIX 上直接 `os.replace`（原子）；
- Windows 上杀毒软件/索引器会短暂占住刚写的文件，所以要**重试**（指数退避）；
- 只有"瞬态错误"才重试（`_WINDOWS_TRANSIENT_ERRORS`），其它错误立刻抛。

**这解释了一个常见现象**：Windows 上"写文件偶尔失败一次"，不是逻辑 bug，是文件被别的进程短暂占用。

---

## 6. 会话所有者：谁能接管这个会话

```python
# harness/runtimes/python/python/agere_local_harness/agere/_session_owner.py
"""The client that last opened a root Session, which alone may resume a turn
a stopped process left running in it.

The owner is an opaque JSON object the Host compares for equality. It is kept
beside the store, not in it, so it can be written while another process holds
the Session's lease and no reader of the store sees it.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile

from pydantic import JsonValue

from agere_local_harness.agere._storage import durable_replace

logger = logging.getLogger(__name__)

_FILE_NAME = "owner.json"


def read_owner(session_root: Path) -> JsonValue:
    """The stamped owner, or None when the Session was never stamped."""
    try:
        return json.loads((session_root / _FILE_NAME).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Unreadable session owner", exc_info=True)
        return None
```

**三个要点**：

1. **owner 是不透明的 JSON**，Host 只做相等比较；
2. **放在 store 外面**（旁边的 `owner.json`）——这样别的进程还持有会话租约时也能写它，而且读 store 的人看不到它；
3. 谁写谁读：`write_owner` 原子写（`mkstemp` + `durable_replace`），`read_owner` 读不出来就返回 `None`（**不会抛异常**）。

**它管什么**：进程停掉之后，会话里可能留着一个没跑完的回合（left turn）。只有**同一个 owner** 才能让服务端接管它。换个客户端打开，就不会被自动接管。

### 6.1 为什么放在 store 外面

那句注释说得直白：

> `It is kept beside the store, not in it, so it can be written while another process holds the Session's lease and no reader of the store sees it.`

**两条理由**：

1. 另一个进程持有租约时，写 store 会被挡；写旁边的文件不受影响；
2. 读 store 的人不应该看到 owner——它属于"谁能操作"的元信息，不属于会话内容。

---

## 7. 回退：`rewind`

```python
# harness/runtimes/python/python/agere_local_harness/agere/_host.py
    async def rewind(
        self,
        session_id: str,
        entry_id: str,
        *,
        turn_id: str | None = None,
        before_entry_id: str | None = None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> UnifiedHarnessSessionBackend:
        """Cut the session back to before the user entry ``entry_id``, in place.

        ``entry_id`` names a user message by its client message id. With
        ``turn_id``, it names the host-injected message that opened that Turn:
        such a Turn has no user entry, so its own entries start it, or, when it
        published none, the public entry ``before_entry_id`` that followed it.

        A rewind replaces the context the session's background processes are
        tracked in, so running ones either refuse the rewind or are stopped
        first. The model is told about each stopped process whose start the
        rewound history keeps.
        """
        session, runtime = await self._quiescent_root_session(session_id, "rewound")
        stopped = await _stop_or_refuse_running_processes(
            session,
            "rewind",
            entry_id,
            stop=running_processes == "stop",
            turn_id=turn_id,
            before_entry_id=before_entry_id,
        )
        await self._cut_at_user_entry(
            session, runtime, entry_id, None, stopped=stopped,
            turn_id=turn_id, before_entry_id=before_entry_id,
        )
        return session
```

**两个细节**：

- **原地截断**（`in place`）——不是复制一份新历史；
- **后台进程要么拒绝回退，要么先被停掉**（`running_processes: "refuse" | "stop"`）。

**分叉（fork）**是另一回事：它复制出一段新历史，原会话不变。

**为什么后台进程要处理**：`A rewind replaces the context the session's background processes are tracked in`——回退会换掉"进程被追踪的上下文"，正在跑的进程会失去归属。

---

## 8. 反例：历史说 3，磁盘是 4

把三件事摆在一起：

| 证据 | 值 | 它能证明什么 |
| :--- | :--- | :--- |
| 对话最后一句 | `3` | 当时模型读到的是 3 |
| 检查点里的会话状态 | `3` | 关掉时状态机里记的是 3 |
| 磁盘当前值 | `4` | 现在文件里是 4 |

**三个都成立**，因为它们是**三个不同的东西**。

**要回答"现在是几"**，只有一个办法：**重新读一次文件**，让新值进上下文。

**这就是分支 E 的全部意义**：历史 ≠ 现状。

---

## 9. 一次重开的完整流程

把前面几节串起来，`agere --resume <id>` 大致走这几步：

| # | 步骤 | 用到哪节 | 失败会怎样 |
| ---: | :--- | :--- | :--- |
| 1 | 找到会话目录 | — | 报"会话不存在" |
| 2 | 读 `owner.json` | §6 | 读不出来 → 当作没标记过 |
| 3 | 读会话日志（已提交长度） | §4 | 只读到 `\n` 为止 |
| 4 | 解析日志，重建历史 | `_storage.py` | 坏行被跳过或报错 |
| 5 | 取检查点，`restore_moved_from(config, …)` | §3 | 版本不兼容 → 拒绝恢复 |
| 6 | 若有 left turn 且 owner 相同 → 接管 | §6 | owner 不同 → 不接管 |
| 7 | 恢复会话，开始新回合 | — | — |

**"版本不兼容"是什么**：检查点带版本号（`CheckpointVersion::V1`）。如果快照的版本比当前 Core 能读的新，就会拒绝恢复——而不是读一半。

**"owner 不同"是什么**：另一个客户端最后打开的会话，你不该悄悄接管它遗留的回合。

---

## 10. `rewind` / `fork` / `resume` 的区别

三个词很像，但做的是三件事：

| 操作 | 对历史做什么 | 对会话身份做什么 | 入口 |
| :--- | :--- | :--- | :--- |
| `resume` | 不动 | 同一个会话 | `agere --resume <id>`、`-c` |
| `rewind` | **原地截断**到某条用户消息之前 | 同一个会话 | `/rewind` |
| `fork` | **复制**出一段新历史 | **新的**可恢复会话，原会话不变 | `/branch`、`/fork` |

**关键差别**：

- `rewind` 是**破坏性**的——截断之后原来的后续消息没了（虽然可以再问）；
- `fork` 是**非破坏性**的——原会话原封不动。

**`rewind` 还有一个参数**：`running_processes: "refuse" | "stop"` —— 遇到正在跑的后台进程，要么拒绝回退，要么先停掉它们。

**仅回退对话时，工作区文件保持原状。**要撤销文件得靠 `restore_files=True` 的那条路径（见 `tests/app_server/backend_contract/test_rewind.py`）。

---

## 11. 自测

1. 为什么检查点的 `restore_moved_from` 要接受一份 `config`？
2. 追加式日志为什么靠"换行符落盘"来判断一条记录是否完整？
3. `owner.json` 为什么放在 store 外面？
4. `durable_replace` 在 Windows 上为什么要重试？
5. `rewind` 遇到正在跑的后台进程怎么办？
6. `read_owner` 读不出来时返回什么？为什么不是抛异常？

### 答案

1. 因为恢复时配置可能已经变了（比如换了模型、改了上下文设置）。快照里存的是旧配置下的上下文，恢复时要按当前 `config` 迁移一次。
2. 因为写文件可能被中断（进程被杀、断电）。半行没有 `\n`，读的时候就不会被当成一条记录——不需要额外的"提交标记"。
3. 因为要能在**别的进程持有会话租约时**写入它，且读 store 的人不应该看到它。放在 store 里会破坏"追加式日志"的语义。
4. 因为杀毒软件、索引器会短暂占住刚写的文件（Windows 共享冲突）。只有瞬态错误才重试。
5. 要么**拒绝**回退（`refuse`，默认），要么先**停掉**它们（`stop`）。因为回退会换掉进程被追踪的上下文。
6. 返回 `None`。因为"读不出来"在这个语境里等同于"从没标记过 owner"——抛异常会让会话打不开。

---

## 12. 本章要记住的三句话

1. **历史、检查点、磁盘是三个独立的东西**，可以同时成立且互相矛盾。
2. **日志一行一条，换行符落盘才算数**；读之前先取已提交长度。
3. **区分对话回退与文件恢复**。启用文件恢复时核对恢复清单与错误。无论选择哪种方式，回答当前值前都要重新读取。

---

**上一章**：[第 09 章 控制](09-control.md) ｜ **下一章**：[第 11 章 上下文：压缩与等待](11-context.md)
