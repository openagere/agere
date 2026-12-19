# 第 03 章 总览：一次写入的四个关口

## 跟着案例走 · 把“改好了”拆成四份可核对的证据

助手先说准备编辑，又返回一个工具调用，最后复述了新值。把这三句话逐句划掉，只保留能证明外部变化的材料。你会发现即使工具启动记录齐全，仍然缺了文件本身。

**先画出路径**

给这次调用取个纸面编号 W。沿候选回答找到 W，沿批次检查是否产生执行动作，再按 W 找回结果。随后从同一路径独立读取文件，比较完整差异。若还要证明模型知道新值，再检查下一次请求里携带了什么。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 候选消息提出 W | 调用参数含目标值 3 | 模型表达了意图 |
| 观察到 W 启动 | 继续查审批与派发 | 启动记录可以先于参数失败 |
| W 返回成功 | 记录路径、结果和改动范围 | 此时掌握的是执行器报告 |
| 重新读取并比较 | 唯一差异应为 2 → 3 | 只在这个观察时点确认内容 |
| 检查后续模型请求 | 定位回读结果所在的消息 | 回答碰巧正确也可能是猜中 |

**只改一个条件**

让一个结果钩子只改显示文字，保持结构化值不变。两份材料出现分歧时先定位改写发生在哪一步，再用文件核验业务结果。

**带着这张表读源码**

[回答里有没有待执行的调用](source/03-overview.md#node-1) → [启动记录为何先于实际执行](source/03-overview.md#node-2) → [先用没有工具的回答校准判断](source/03-overview.md#node-3) → [如果回给模型的内容被改写](source/03-overview.md#node-4)

---

> **本章只回答一个问题**：如果助手说"已经改好了"，你如何证明它真的改过、只改了允许的内容，并且下一次回答用的是新值？
> **前置知识**：[第 01 章](01-environment.md)、[第 02 章](02-usage.md)。
> **本章在全书的位置**：这是概念总览。第 04–12 章会把本章的每一个关口拆开讲。你可以先读完这一章，再按需跳进后面的章节。

---

## 1. 先做一次预测

你让 Agere 把 `settings.toml` 里的重试次数从 `2` 改到 `3`，超时保持 `10` 秒：

```toml
retries = 2
timeout_seconds = 10
```

Agere 已经**提出了写入请求**。先别往下翻，把三个答案写在纸上：

1. 模型刚刚"提出写入请求"时，打开磁盘上的 `settings.toml`，第一行是 `2` 还是 `3`？
2. 你点了"批准"之后、但**执行器还没真正运行**之前，第一行是 `2` 还是 `3`？
3. 你点了"拒绝"之后，为什么对话没有崩溃，模型反而还能给出一句最终回答？

---

## 2. 四个关口：把"改文件"拆成四件互不相干的事

大多数人以为流程是"模型 → 改文件"。真实流程是四个彼此独立的关口：

```
① 提议  ──►  ② 授权  ──►  ③ 执行  ──►  ④ 回填
模型只说               规则与用户           只有这里             结果回到
"我想写"               做决定               会碰磁盘             下一次请求
```

| 关口 | 谁做 | 会不会改磁盘 | 失败/拒绝后会怎样 |
| :--- | :--- | :--- | :--- |
| **① 提议** | 模型输出一段结构化请求 | 不会，**一定不会** | — |
| **② 授权** | 权限规则（`allow`/`deny`/`ask`）+ 用户点击 | 不会 | 拒绝变成一条"工具失败结果" |
| **③ 执行** | 执行器（写处理器、shell） | **只有这里会** | 异常被归一化成合法的结果事件 |
| **④ 回填** | Runtime 把结果送回 Core | 不会 | 下一次模型请求里才看得见 |

**关键结论**：模型提出写请求，**不等于**磁盘变了；用户点了允许，**也不等于**磁盘变了。只有第 ③ 关会碰磁盘。

三个预测的答案：

1. **`2`**——提议只是提议。
2. **`2`**——批准了也还没执行。
3. **因为"拒绝"被包装成一条工具失败结果交回模型**，模型据此给出"未能修改"的回复。

---

## 3. 把四个关口跑出来

下面这段是**教学模拟**，只用标准库、不联网、在临时目录里真的读写文件。模型回答和审批决定由脚本预先安排——它模拟的是"因果结构"，不是真实产品的实现。

```python
# teaching_lab.py —— 教学模拟：四个关口 + 六条分支
# 只用标准库，不联网，每个分支用独立临时目录。
from __future__ import annotations
import pathlib, tempfile

SETTINGS = "retries = 2\ntimeout_seconds = 10\n"


class MiniCore:
    """把一次会话拆成『提议 → 授权 → 执行 → 回填』四步的状态机。

    它不是 Agere 的 Core，只保留同一套因果顺序与观测口径。
    """

    def __init__(self, root: pathlib.Path) -> None:
        self.path = root / "settings.toml"
        self.path.write_text(SETTINGS, encoding="utf-8")
        self.write_calls = 0          # ③ 关口的唯一计数器
        self.read_calls = 0
        self.llm_calls = 0            # 模型请求次数
        self.inbox: list[dict] = []   # ④ 回填进来的工具结果
        self.history: list[str] = []

    # ---- ① 提议：模型说"我想读/写" --------------------------------
    def propose(self, tool: str, **args) -> dict:
        self.llm_calls += 1
        return {"tool": tool, **args}

    # ---- ② 授权：规则 + 用户决定 -----------------------------------
    def authorize(self, decision: str) -> bool:
        return decision == "allow"

    # ---- ③ 执行：只有它碰磁盘 --------------------------------------
    def execute(self, proposal: dict) -> dict:
        if proposal["tool"] == "read_file":
            self.read_calls += 1
            text = self.path.read_text(encoding="utf-8")
            return {"ok": True, "content": text}
        if proposal["tool"] == "write_file":
            self.write_calls += 1
            self.path.write_text(
                f"retries = {proposal['retries']}\n"
                f"timeout_seconds = {proposal['timeout_seconds']}\n",
                encoding="utf-8",
            )
            return {"ok": True}
        raise ValueError(proposal["tool"])

    # ---- ④ 回填：结果进上下文 --------------------------------------
    def backfill(self, result: dict) -> None:
        self.inbox.append(result)
        self.history.append(str(result)[:60])

    def disk(self) -> str:
        return self.path.read_text(encoding="utf-8").splitlines()[0]


def branch_direct(root):
    c = MiniCore(root)
    c.llm_calls += 1                      # 直接回答，不调工具
    return {"llm_calls": c.llm_calls, "read": c.read_calls,
            "write": c.write_calls, "disk": c.disk()}


def branch_a(root):
    c = MiniCore(root)
    p = c.propose("read_file")            # 第 1 次模型请求
    r = c.execute(p); c.backfill(r)
    c.propose("answer", text="2")         # 第 2 次模型请求
    return {"llm_calls": c.llm_calls, "read": c.read_calls,
            "write": c.write_calls, "disk": c.disk()}


def branch_b(root):
    c = MiniCore(root)
    p = c.propose("write_file", retries=3, timeout_seconds=10)
    before = c.disk()
    ok = c.authorize("allow")             # 用户允许
    after_approval = c.disk()
    if ok:
        c.backfill(c.execute(p))          # 写
        c.backfill(c.execute(c.propose("read_file")))  # 复读
    c.propose("answer", text="已改为 3")
    return {"before": before, "after_approval": after_approval,
            "write": c.write_calls, "llm_calls": c.llm_calls, "disk": c.disk()}


def branch_c(root):
    c = MiniCore(root)
    p = c.propose("write_file", retries=3, timeout_seconds=10)
    raw_before = c.path.read_bytes()
    ok = c.authorize("deny")              # 用户拒绝
    if ok:
        c.execute(p)
    else:
        c.backfill({"ok": False, "reason": "user denied the write"})
    c.propose("answer", text="未能修改")
    return {"write": c.write_calls, "llm_calls": c.llm_calls,
            "bytes_unchanged": c.path.read_bytes() == raw_before,
            "disk": c.disk()}


def branch_d(root):
    c = MiniCore(root)
    p = c.propose("write_file", retries=3, timeout_seconds=10)
    # 等待审批时用户点了"停止"：审批被关闭，迟到的决定无效
    late = {"tool": p["tool"], "action_id": "a1", "still_pending": False}
    rejected = not late["still_pending"]  # Core 的关联校验会拒掉
    return {"write": c.write_calls, "late_rejected": rejected,
            "disk": c.disk()}


def branch_e(root):
    c = MiniCore(root)
    c.path.write_text("retries = 3\ntimeout_seconds = 10\n", encoding="utf-8")  # 之前改成 3
    # 关掉重开：内存状态在，磁盘被外部改
    c.path.write_text("retries = 4\ntimeout_seconds = 10\n", encoding="utf-8")
    history_says = "3"
    fresh = c.execute(c.propose("read_file"))     # 重新读一次
    return {"history_says": history_says, "reread": fresh["content"].splitlines()[0],
            "write": c.write_calls, "disk": c.disk()}


def branch_f(root):
    c = MiniCore(root)
    msgs = ["u1", "a1", "u2", "a2", "u3", "a3", "u4", "a4"]
    projected = ["summary(3 条摘要)", "u4", "a4"]   # 压缩后的模型输入投影
    return {"messages_before": len(msgs), "projected_after": len(projected),
            "history_kept": len(msgs), "disk": c.disk()}


BRANCHES = {"DIRECT": branch_direct, "A": branch_a, "B": branch_b,
            "C": branch_c, "D": branch_d, "E": branch_e, "F": branch_f}

if __name__ == "__main__":
    for name, fn in BRANCHES.items():
        with tempfile.TemporaryDirectory() as tmp:
            print(f"{name:7} {fn(pathlib.Path(tmp))}")
```

跑一遍：

```text
DIRECT  {'llm_calls': 1, 'read': 0, 'write': 0, 'disk': 'retries = 2'}
A       {'llm_calls': 2, 'read': 1, 'write': 0, 'disk': 'retries = 2'}
B       {'before': 'retries = 2', 'after_approval': 'retries = 2', 'write': 1, 'llm_calls': 3, 'disk': 'retries = 3'}
C       {'write': 0, 'llm_calls': 2, 'bytes_unchanged': True, 'disk': 'retries = 2'}
D       {'write': 0, 'late_rejected': True, 'disk': 'retries = 2'}
E       {'history_says': '3', 'reread': 'retries = 4', 'write': 0, 'disk': 'retries = 4'}
F       {'messages_before': 8, 'projected_after': 3, 'history_kept': 8, 'disk': 'retries = 2'}
```

---

## 4. 六条分支，逐条读输出

### DIRECT：不调工具，只要 1 次模型请求

```text
DIRECT  {'llm_calls': 1, 'read': 0, 'write': 0, 'disk': 'retries = 2'}
```

**为什么只有 1 次**：模型直接回答了，没有提出任何工具调用，Core 就不再派发新待办，回合结束。

**这就是第 05 章要讲的最小循环**：`while pending` 循环，`pending` 空了就停。

### A：读文件后回答，2 次模型请求

```text
A       {'llm_calls': 2, 'read': 1, 'write': 0, 'disk': 'retries = 2'}
```

**两次是哪两次**：

1. 第 1 次：模型还不知道 `retries` 是多少，于是提出"读文件"；
2. 第 2 次：文件内容已经回填进上下文，模型据此回答 `2`。

**注意 `read: 1`**——读操作也是执行器干的，也会留痕。

### B：允许写入，写处理器被调用 1 次

```text
B       {'before': 'retries = 2', 'after_approval': 'retries = 2',
         'write': 1, 'llm_calls': 3, 'disk': 'retries = 3'}
```

**四个采样点**，这就是"四点采样"：

| 采样点 | 值 | 说明 |
| :--- | :--- | :--- |
| `before`（提出写请求时） | `retries = 2` | 提议只是提议 |
| `after_approval`（批准后、执行前） | `retries = 2` | **批准了也还没写** |
| `write`（写处理器调用次数） | `1` | 执行侧证据 |
| `disk`（结束时） | `retries = 3` | 磁盘真的变了 |

**`llm_calls: 3`**：第 1 次提出写 → 第 2 次复读 → 第 3 次确认。加上写本身是工具调用，不占模型请求。

### C：拒绝写入，写处理器调用 0 次

```text
C       {'write': 0, 'llm_calls': 2, 'bytes_unchanged': True, 'disk': 'retries = 2'}
```

**两个独立证据**：

- `write: 0` —— 执行器**没被调用**（执行侧证据）；
- `bytes_unchanged: True` —— 文件**原始字节没变**（磁盘证据）。

**为什么两个都要**：见第 6 节的反例。

**`llm_calls: 2`**：第 1 次提出写 → 第 2 次给出"未能修改"的回复。拒绝结果被当作一条工具失败结果回填了。

### D：等待审批时点"停止"

```text
D       {'write': 0, 'late_rejected': True, 'disk': 'retries = 2'}
```

**`late_rejected: True`** 对应的是第 09 章要讲的"关联校验"：中断之后，原来那个 `action_id` 已经不在待办列表里了，所以迟到的审批结果会被拒绝（`invalid_correlation`）。

**`write: 0`**：因为审批从没被接受，执行器也就没被调用。

### E：关掉重开，磁盘被外部改成 4

```text
E       {'history_says': '3', 'reread': 'retries = 4', 'write': 0, 'disk': 'retries = 4'}
```

**三个值同时成立**：

| 证据 | 值 |
| :--- | :--- |
| 历史里最后一句 | `3` |
| 重新读文件的结果 | `retries = 4` |
| 磁盘现在 | `retries = 4` |

**这就是第 10 章的主题**：历史、检查点、磁盘是三个不同的东西。

### F：压缩上下文

```text
F       {'messages_before': 8, 'projected_after': 3, 'history_kept': 8, 'disk': 'retries = 2'}
```

**两个数字要分清**：

- `history_kept: 8` —— **历史还是 8 条**，一条没删；
- `projected_after: 3` —— **下一次模型请求**只带 3 条（摘要 + 尾部）。

**这就是第 11 章的主题**：压缩改的是投影，不是历史。

---

## 5. 真实 Agere 里，这四步各自长什么样

教学模拟只是骨架。真实实现里，四个关口分别落在不同的代码位置。

### 5.1 Core 的原子提交入口

整个状态机只有一个入口。它在 `harness/core/src/core/session.rs`：

```rust
// harness/core/src/core/session.rs
impl HarnessSession {
    pub(crate) fn apply(&mut self, input: HarnessInput) -> HarnessApplyResult {
        let mut candidate = self.clone();              // 先在副本上试
        match candidate.apply_accepted(input) {
            Ok(transition) => {
                *self = candidate;                     // 只有成功才整体替换
                HarnessApplyResult::Accepted {
                    transition: Box::new(transition),
                }
            }
            Err(rejection) => HarnessApplyResult::Rejected { rejection }, // 失败：原状态不动
        }
    }
}
```

**逐行看**：

| 行 | 在说什么 | 为什么重要 |
| :--- | :--- | :--- |
| `let mut candidate = self.clone();` | 先复制一份 | 后面所有改动都发生在副本上 |
| `match candidate.apply_accepted(input)` | 在副本上跑真正的迁移 | 可能成功，也可能返回拒绝 |
| `*self = candidate;` | 成功才**整体替换** | 没有"改一半"的中间态 |
| `Err(rejection) => ...` | 失败直接返回拒绝 | `self` 从头到尾没被碰过 |

这一行 `*self = candidate;` 就是"**要么整步生效，要么原地不动**"的全部实现。

### 5.2 被拒绝的七种理由

拒绝不是一种，是七种。它们定义在 `harness/core/src/core/step_protocol/mod.rs`：

```rust
// harness/core/src/core/step_protocol/mod.rs
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessApplyResult {
    Accepted { transition: Box<SessionTransition> },
    Rejected { rejection: HarnessCommandRejection },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum HarnessCommandRejection {
    QueueFull,                                            // 队列满了
    StaleInput { received_input_id: u64, last_accepted_input_id: u64 },  // 太旧
    OutOfOrderInput { received_input_id: u64, expected_input_id: u64 },  // 跳号
    InputConflict { input_id: u64 },                      // 同号不同内容
    InvalidState { command_type: String, state: CommandState },          // 当前状态不接受
    InvalidCorrelation { received_action_id: String, pending_action_ids: Vec<String> }, // 关联 ID 对不上
    InvalidCommand { error: Box<ProtocolError> },         // 命令本身不合法
}
```

**这七种拒绝，一个共同点**：被拒的输入**不改变任何状态**。它们只告诉你"这条输入没被接受"，以及为什么。

### 5.3 一条输入长什么样

`HarnessInput` 是投递给 Core 的唯一载体（同一个文件）：

```rust
// harness/core/src/core/step_protocol/mod.rs
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct HarnessInput {
    pub(super) protocol_version: u8,     // 协议版本
    pub(super) input_id: u64,            // 严格单调递增的输入序号
    pub(super) determinism: DeterminismContext,
    pub(super) command: HarnessCommand,  // 真正要干什么
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum HarnessCommand {
    ApprovalCompleted { action_id: String, outcome: ApprovalOutcome, reason: Option<String> },
    ApprovalFailed { action_id: String, reason: ApprovalFailureReason },
    AgentMessage { turn_id: String, message: AgentMessageContext, mode: UserMessageMode },
    UserMessage { turn_id: String, content: Vec<ContentBlock>, mode: UserMessageMode, output_type: Option<OutputType> },
    ContextMessage { content: Vec<ContentBlock> },
    ContextInput { turn_id: String, mode: UserMessageMode, content: Vec<ContentBlock> },
    InstructionsUpsert { key: String, content: String },
    InstructionsDelete { key: String },
    Notification { notification: Notification },
    Compact { extra_instructions: String },
    Reconfigure { changes: Vec<HarnessConfigurationChange> },
    CompletionModelInputResyncRequested { /* … */ },
    /* … */
}
```

**记住三件事**：

1. 每条输入都带 `input_id`——它是幂等重放与防乱序的依据（第 06 章）。
2. `command` 有十几种，但**没有一种叫"写文件"**。Core 从不知道有文件这回事——它只知道"该派发一次工具调用"或"该派发一次模型请求"。
3. 审批结果是 `ApprovalCompleted { action_id, outcome }`——它是一条**输入**，不是一个函数调用。

### 5.4 Core 吐出来的东西：动作与观测

```rust
// harness/core/src/core/step_protocol/mod.rs
pub(crate) enum HarnessActionDirective {
    Dispatch { action: Action },      // 派发一个新待办
    Keep { action_id: String },       // 保持现有待办
    Refresh { action: Action },       // 刷新某个待办
}

pub(crate) enum HarnessNextAction {
    None,
    Actions { directives: Vec<HarnessActionDirective> },
}

pub(crate) struct SessionTransition {
    pub(super) protocol_version: u8,
    pub(super) input_id: u64,
    pub(super) next: HarnessNextAction,      // 下一步该谁干活
    pub(super) observations: Vec<Observation>, // 发生了什么
    pub(super) turn: Turn,
}
```

**分工**：`Action` 是"请你去干这件事"（去调模型、去等审批、去跑工具），`Observation` 是"刚才发生了这件事"。一个是**指令**，一个是**事实**——别混。

---

## 6. 反例：只改一个条件

把第 3 节 `branch_c` 里的执行器改成"先写 3，再写回 2"：

```python
def execute(self, proposal: dict) -> dict:
    if proposal["tool"] == "write_file":
        self.write_calls += 1
        self.path.write_text(
            f"retries = {proposal['retries']}\n"
            f"timeout_seconds = {proposal['timeout_seconds']}\n", encoding="utf-8")
        self.path.write_text(SETTINGS, encoding="utf-8")   # 又写回 2
        return {"ok": True}
```

再跑一遍 C 分支：`disk` 还是 `retries = 2`，和"拒绝"分支**一模一样**。

**但 `write` 变成了 `1`。**

**结论**：只看最终文件内容，区分不了"被拒绝"和"写了又改回去"。所以判断"有没有执行过"，必须看**执行器调用次数**这种执行侧证据。

---

## 7. 一张图看懂全书

```mermaid
flowchart LR
    U["用户输入"] --> C["② 授权<br/>规则 + 用户"]
    C -->|"允许"| E["③ 执行<br/>写处理器 / shell"]
    C -->|"拒绝"| R["工具失败结果"]
    M["① 提议<br/>模型输出 tool_call"] --> C
    E --> F["④ 回填<br/>工具结果"]
    R --> F
    F --> N["下一次模型请求<br/>看到新值"]
    N --> M
```

*文字等价*：模型先提出一个工具调用；它进不了磁盘，只能进"授权"这一关；允许才会到执行器，拒绝只产生一条失败结果；无论哪种结果都会回填进上下文，成为下一次模型请求的一部分。

---

## 8. 全书导航

| 章 | 讲什么 | 对应本章哪个关口 |
| :--- | :--- | :--- |
| [04 边界](04-boundaries.md) | 从 `agere` 命令到 Rust Core 穿过几层 | 全链路 |
| [05 最小循环](05-minimal-loop.md) | 一句话为何多次请求模型 | ① 提议的循环 |
| [06 Core 状态机](06-core-state.md) | 一步迁移、重放与冲突 | ④ 回填的接收方 |
| [07 模型输入](07-model-input.md) | 模型看见了什么、流式怎么拼 | ① 提议的输入 |
| [08 工具与权限](08-tools-permissions.md) | 谁决定写、谁真的写 | ② 授权 + ③ 执行 |
| [09 控制](09-control.md) | 取消、排队、事件序 | ② 授权的中断 |
| [10 恢复](10-recovery.md) | 持久化、重开与回退 | ④ 回填的持久化 |
| [11 上下文](11-context.md) | 压缩与等待 | ① 提议的上下文 |
| [12 扩展](12-extensions.md) | 技能、钩子、插件、MCP、子代理 | ② 授权 + ① 提议的扩展点 |
| [13 开发与测试](13-dev-test.md) | 改了源码怎么跑 | — |
| [14 排障手册](14-troubleshooting.md) | 按症状直达 | — |

---

## 9. 自测

1. **只给你看**"模型发出了 `write_file(retries=3)`"这条日志，能证明磁盘变成 `3` 了吗？为什么？
2. 在分支 C（拒绝）里，为什么必须**同时**检查"写处理器调用次数 = 0"和"文件原始字节未变"？只看最终文件为什么不够？
3. 为什么你只发了 1 句话，分支 B 却向模型发起了 3 次（或 4 次）请求？
4. 分支 D 里 `late_rejected` 为真，是哪一层做的判断？
5. 分支 F 里 `history_kept: 8` 和 `projected_after: 3` 同时成立，说明了什么？

### 答案

1. **不能。** `write_file` 只是一次**提议**，它还要过"授权"和"执行"两关。日志只能证明模型说了什么，不能证明外部做了什么。
2. **因为两者证明的是不同的事。** 调用次数 = 0 证明"执行器没被调用"；字节未变证明"磁盘没变"。反例见第 6 节：执行器可能被调用过又把文件改回去，那时字节未变但调用次数是 1。
3. **因为一个回合里可以有多次模型请求。** 一次请求得到"我要调工具"，执行完把结果回填，再发一次请求；如此往复直到模型不再提出新动作。
4. **Core 的 `validate_correlation`**（第 06 章 / 第 09 章）。中断之后原 `action_id` 已经不在 `pending_action_ids` 里了，所以判 `InvalidCorrelation`。
5. 说明**压缩改的是模型输入投影，不是完整历史**——历史 8 条一条没删，只是下一次请求只带 3 条。

---

## 10. 本章要记住的三句话

1. **模型只提议，不执行。** 日志里的 `tool_call` 只是请求。
2. **只有第 ③ 关会碰磁盘。** 判断有没有改过，看执行侧证据，不是看终态。
3. **Core 的 `apply` 要么整步生效，要么原地不动。** 这一条支撑了后面所有章节。

---

**上一章**：[第 02 章 怎么用](02-usage.md) ｜ **下一章**：[第 04 章 边界：从 `agere` 命令到 Rust Core](04-boundaries.md)
