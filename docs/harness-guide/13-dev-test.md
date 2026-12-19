# 第 13 章 开发与测试：改了源码怎么跑、怎么验

## 跟着案例走 · 明明改了 Runtime，为什么测试还是旧行为

你在源码中改了文件读取的错误提示，测试依然返回旧文案。先不要改第二遍。编辑器里打开的路径、解释器导入的路径、打包时临时使用的路径可能各不相同。

**先画出路径**

先打印导入位置，再找构建后端从哪里取源文件、怎样替换运行副本。跑一致性测试，然后才跑业务测试。若一致性失败，先解决装配问题。若一致性通过，回到具体分支核对测试到底触发了哪种错误。

| 走到哪一步 | 此时查什么 | 能得出什么结论 |
| :--- | :--- | :--- |
| 确认编辑位置 | harness/runtimes/python/python/agere_local_harness/ | 源文件是修改起点 |
| 查看导入位置 | uv run python -c "import agere_local_harness as h; print(h.__file__)" | 确认测试环境加载哪一份 |
| 重新装配 | uv sync --all-extras | 构建报错时先保留第一处错误 |
| 验证副本 | uv run pytest -n 0 tests/test_maturin_backend.py::test_the_staged_runtime_matches_its_source | 一致性通过后再测业务 |

**只改一个条件**

令临时复制在中途失败。旧副本可能被有意保留以避免损坏环境。能继续导入模块无法证明刚才的修改已经进入测试。

**带着这张表读源码**

[一份源码怎样进入可导入的包](source/13-dev-test.md#node-1) → [用目录和文件内容证明装配正确](source/13-dev-test.md#node-2)

---

> **本章只回答一个问题**：我想改一行代码或加一个测试，从 `git clone` 到看见结果的最短路径是什么？
> **前置知识**：读过 [第 04 章 边界](04-boundaries.md)。
> **本章在全书的位置**：前面 12 章讲的是"系统怎么运转"。这一章讲"你要动手改它时该怎么做"。

---

## 1. 先认三个事实

这三个事实决定了"为什么我改了代码却看不到效果"：

| 事实 | 含义 | 不看会踩的坑 |
| :--- | :--- | :--- |
| **Rust Core 是原生扩展** | `harness/core` 编译成 Python 扩展 `agere_local_harness._native` | 只改 `.py` 不重新 `uv sync`，跑的还是旧字节码 |
| **Runtime 源码有两份** | 改的是 `harness/runtimes/python/python/agere_local_harness/`；测试导入的是仓库根的 `agere_local_harness/` | 改完没 restage，测试跑的仍是旧副本 |
| **终端界面在另一个仓库** | `openagere/agere-tui`，本仓只有启动器 | 想改界面却在本仓找 |

依据：`AGENTS.md`（Harness Python 段）与 `build_backend/maturin_backend.py`。

`AGENTS.md` 的原话：

> Harness Python is edited in `harness/runtimes/python/python/agere_local_harness/`; the root `agere_local_harness/` is the build's copy that tests import (gitignored, carries `_native.pyd`). `uv sync --all-extras` restages it after a Harness Python change; `tests/test_maturin_backend.py` fails when the two differ.

---

## 2. 一次性准备

```bash
# 1. Python 环境（app server + 开发工具 + 原生扩展）
uv sync --all-extras

# 2. Rust 工具链：版本由仓库根 rust-toolchain.toml 钉死
rustup show
```

`uv sync --all-extras` 会做三件事：

1. 装 Python 依赖；
2. 用 `maturin` 编译 `harness/core` 成 `_native`；
3. 把 Runtime 源码 restage 到仓库根 `agere_local_harness/`。

**验证装好了**：

```bash
uv run agere --help
uv run agere-acp --help
```

---

## 3. 三个入口

`pyproject.toml` 注册了三个脚本入口：

```toml
[project.scripts]
agere = "agere.cli.launcher:main"
agere-acp = "agere.acp.entrypoint:main"
agere-app-server = "agere.app_server.stdio:main"
```

| 命令 | 指向 | 用途 |
| :--- | :--- | :--- |
| `uv run agere` | `agere.cli.launcher:main` | 启动器：找 TUI、注入环境变量后 `exec` |
| `uv run agere-acp` | `agere.acp.entrypoint:main` | ACP 交付面 |
| `uv run agere-app-server` | `agere.app_server.stdio:main` | 单独跑 app server |

`Makefile` 的目标：

| 目标 | 做什么 |
| :--- | :--- |
| `make install` | `uv sync --all-extras` |
| `make tui` | 在 `$(AGERE_TUI_DIR)`（默认 `../agere-tui`）里 release 构建 `agere-tui` |
| `make start` | 构建 TUI 后，用 `AGERE_TUI_BIN=... uv run agere` 从源码启动 |
| `make test` | `uv run pytest` |
| `make lint` | `ruff check` + `ruff format --check` + `pyright` |
| `make app-server` | 用 PyInstaller 打 app-server 目录包 |
| `make clean` | 清 `dist`、`build`、`.native-build/pyinstaller-*` |

---

## 4. 原生扩展是怎么来的

```
harness/core/Cargo.toml            # [lib] name = "_native", crate-type = ["cdylib","rlib"]
        │
        │  maturin（pyproject: build-backend = "maturin_backend"）
        ▼
agere_local_harness/_native.pyd    # Windows；Linux/macOS 为 .so
```

`harness/core/Cargo.toml` 的关键几行：

```toml
[package]
name = "agere-unified-harness"
version = "0.1.0"
edition = "2024"
publish = false

[lib]
name = "_native"
crate-type = ["cdylib", "rlib"]

[features]
default = []
benchmark = []
extension-module = ["python-binding", "pyo3/extension-module"]
node-binding = ["dep:napi", "dep:napi-derive"]
python-binding = ["dep:pyo3"]
```

`pyproject.toml` 里：

```toml
[tool.maturin]
manifest-path = ".native-build/harness-core/Cargo.toml"
module-name = "agere_local_harness._native"
```

构建后端里的关键常量（`build_backend/maturin_backend.py`）：

```python
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PUBLIC_HARNESS_ROOT = _PROJECT_ROOT / "harness"
_BUILD_ROOT = _PROJECT_ROOT / ".native-build"
_STAGED_CORE = _BUILD_ROOT / "harness-core"
_HARNESS_TARGET = _BUILD_ROOT / "harness-target"
_RUNTIME_PACKAGE = Path("runtimes/python/python/agere_local_harness")
_BUNDLED_RUNTIME = _PROJECT_ROOT / "agere_local_harness"
```

**要点**：

- `.native-build/` 是构建中间目录（`harness-core/` 是拷贝、`harness-target/` 是 cargo target），**不入库**；
- **改 `harness/core` 的 `.rs` 后必须重新 `uv sync --all-extras`**；
- 构建后端有个锁文件 `.native-build/build.lock`，防两个构建同时跑。

---

## 5. 两份 `agere_local_harness` 哪个算数

| 路径 | 身份 | 谁读 |
| :--- | :--- | :--- |
| `harness/runtimes/python/python/agere_local_harness/` | **源码**，你在这里改 | 开发者、`git` |
| `agere_local_harness/`（仓库根） | **构建副本**，gitignored，带 `_native.pyd` | 测试、`uv run` 实际导入的是这份 |

`tests/test_maturin_backend.py` 会在两份不一致时报错（`test_the_staged_runtime_matches_its_source`）。

**所以流程是**：改源码 → `uv sync --all-extras` → 跑测试。

**怎么自己确认两份一致**：

```bash
diff -r harness/runtimes/python/python/agere_local_harness agere_local_harness \
  --exclude='*.pyd' --exclude='__pycache__' --exclude='*.pyc'
```

---

## 6. 跑测试

### Python / App Server

```bash
# 全量（pyproject 默认 -n auto 并行 + 10s 超时）
uv run pytest

# 只跑一个节点；-n 0 关掉 xdist
uv run pytest -n 0 tests/app_server/approvals/test_gate.py::test_a_call_the_rules_allow_or_refuse_never_reaches_the_user

# 跑一个文件
uv run pytest -n 0 tests/app_server/test_left_turns.py

# 只重跑上次失败的
uv run pytest --lf
```

`pyproject.toml` 的 `[tool.pytest.ini_options]`：

```toml
addopts = "-p pytest_agere -vvvv -q -n auto --dist=loadgroup --durations=10 --import-mode=importlib --maxschedchunk=1"
timeout = 10
markers = [
    "unified_supported: backend contract behavior implemented by the Unified Harness",
    "unified_default: e2e test spawning the unflagged unified-default binary",
    "both_paths: backend contract test run with the Session API switch off and on",
    "one_path: backend contract test run with the Session API switch on only",
    "target_tail_reads: needs a harness that reopens a Session with only its newest history loaded",
    "online_setup: e2e test that reaches the network to build or install, then goes offline itself",
]
```

**注意 `timeout = 10`**：单测默认 10 秒超时，写慢测试要显式放宽；`-n auto` 是默认值，**单节点调试时记得加 `-n 0`**。

**几个 marker 的意思**：

| marker | 含义 |
| :--- | :--- |
| `unified_supported` | 统一 Harness 实现了的后端契约行为 |
| `both_paths` | 同一测试在 Session API 开关关/开两种情况下各跑一遍 |
| `one_path` | 只在开关开启时跑 |
| `target_tail_reads` | 需要一个只加载最新历史的 harness |

### Rust Core

```bash
cargo test --manifest-path harness/core/Cargo.toml plain_completion_ends_one_turn_without_tools
```

> **当前仓库状态下这条跑不通**：`harness/core/tests/fixtures/` 目录不在仓库里（`git ls-files` 无记录、`git log` 无历史），`include_str!` 找不到文件，crate 的测试目标编译失败（exit 101）。这不是你环境的问题——`ci.yml` 也只跑 `uv run pytest`。

### 测试替身在哪

| 路径 | 内容 |
| :--- | :--- |
| `tests/stubs/` | 手写替身：`fake_client.py`、`fake_agent_server.py`、`fake_config_orchestrator.py`、`fake_filesystem.py`、`fake_checkpoint_capture.py` 等 |
| `tests/conftest.py` | `autouse=True` 的 fixture（隔离配置目录、时钟、环境变量） |
| `tests/app_server/approvals/test_gate.py` | `FakeTransport` + `FakePrompts` + **真实** `ApprovalGate` 的样板 |

---

## 7. Lint 与类型检查

```bash
uv run ruff check --fix .
uv run ruff format .
uv run pyright
uv run pre-commit run --all-files
```

`AGENTS.md` 要求：**每次改完代码都跑 `ruff check --fix` 与 `ruff format`，并报告被修改的文件**。`pyright` 是 strict 模式。

`pyproject.toml` 的 ruff 配置有个边界值得知道：

```toml
[tool.ruff]
include = ["build_backend/**/*.py", "agere/**/*.py", "tests/**/*.py"]
line-length = 88
target-version = "py312"
preview = true
```

**`docs/` 不在 `include` 里**——所以本教程的示例脚本不需要过 ruff。

---

## 8. CI 实际跑什么

`.github/workflows/ci.yml`：

1. 用 `rust-toolchain.toml` 的 channel 装 Rust；
2. `uv sync --all-extras`；
3. 检出并构建外部 `openagere/agere-tui`（按 `scripts/ci/tui.lock` 的 commit），把 `AGERE_TUI_BIN` 写进 `GITHUB_ENV`；
4. `uv run pytest`，失败后 `--lf` 重试两次；
5. **不跑 `cargo test`**。

所以"Rust 测试挂了没人管"在这个仓库是现状，不是你的错。

---

## 9. 常见坑速查

| 现象 | 原因 | 处置 |
| :--- | :--- | :--- |
| 改了 Runtime 的 `.py`，测试还是老行为 | 改的是源码副本 | `uv sync --all-extras` |
| 改了 Rust，Python 侧无变化 | `_native` 没重编 | `uv sync --all-extras` |
| `test_the_staged_runtime_matches_its_source` 失败 | 两份不一致 | `uv sync --all-extras` |
| 单节点跑得慢 / 输出乱 | 默认 `-n auto` 并行 | 加 `-n 0` |
| 测试 10 秒超时 | `timeout = 10` | 显式 `@pytest.mark.timeout(N)` |
| `cargo test` 编译失败 | 缺 `harness/core/tests/fixtures/` | 只能标"环境阻塞" |
| `agere` 启动报找不到 TUI | 没有 `agere-tui` 二进制 | 设 `AGERE_TUI_BIN`，或改用 `--prompt` |
| `ruff` 说 `No Python files found` | `docs/` 不在 include 里 | 正常，不用管 |

---

## 10. 一条改动的完整流程

假设你想改"写文件时先检查一下路径"。按这个顺序走：

```bash
# 1. 先定位：这个行为在哪一层？
#    写文件 → 执行器在 Runtime 层 → harness/runtimes/python/.../agere/_file_tools.py

# 2. 改源码（不是仓库根那份副本！）
$EDITOR harness/runtimes/python/python/agere_local_harness/agere/_file_tools.py

# 3. restage 到测试会导入的那份
uv sync --all-extras

# 4. 跑定向测试（先快后慢）
uv run pytest -n 0 tests/app_server/test_session_api_tool_bridge.py

# 5. 跑全量
uv run pytest

# 6. 格式与类型
uv run ruff check --fix .
uv run ruff format .
uv run pyright

# 7. 收尾检查
git diff --check
git status --short
```

**每一步为什么**：

| 步 | 为什么不能跳 |
| ---: | :--- |
| 1 | 改错层 = 白改（比如把权限判定改到执行器里） |
| 2 | 改副本 = 下次 `uv sync` 被覆盖 |
| 3 | 不 restage，测试跑的是旧副本 |
| 4 | 全量很慢；先确认这一个点 |
| 5 | 定向通过不代表没影响别处 |
| 6 | `AGENTS.md` 明确要求 |
| 7 | 防止空白错误与意外文件 |

---

## 11. 怎么加一个测试

### 11.1 放哪

| 你要测的东西 | 放哪 |
| :--- | :--- |
| App Server 行为 | `tests/app_server/` |
| 后端契约 | `tests/app_server/backend_contract/` |
| 审批门控 | `tests/app_server/approvals/` |
| 端到端 | `tests/e2e/` |
| Rust Core 验收场景 | `harness/core/src/tests/acceptance_scenarios/` |

### 11.2 起手模板

```python
# tests/app_server/test_my_thing.py
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_the_behaviour_i_am_changing(tmp_path) -> None:
    # 用 tmp_path 做隔离：永远不要碰真实目录
    target = tmp_path / "settings.toml"
    target.write_text("retries = 2\ntimeout_seconds = 10\n", encoding="utf-8")

    # 断言具体的行为，不是"看起来对"
    assert target.read_text(encoding="utf-8").startswith("retries = 2")
```

**三条约定**：

1. **用 `tmp_path` 隔离**——不要碰仓库里的真实文件；
2. **断言具体行为**——`assert x == 2` 而不是 `assert x`；
3. **异步测试标 `@pytest.mark.asyncio`**（`asyncio: mode=STRICT`）。

### 11.3 用哪个替身

| 你想隔离 | 用哪个 |
| :--- | :--- |
| 客户端 | `tests/stubs/fake_client.py` |
| 模型服务器 | `tests/stubs/fake_agent_server.py` |
| 配置编排 | `tests/stubs/fake_config_orchestrator.py` |
| 文件系统 | `tests/stubs/fake_filesystem.py` |
| 审批交互 | `FakeTransport` + `FakePrompts`（见 `test_gate.py`） |

**样板**：`tests/app_server/approvals/test_gate.py` 的
`test_a_call_the_rules_allow_or_refuse_never_reaches_the_user` —— 它用 `FakeTransport` + `FakePrompts` + **真实** `ApprovalGate`。

### 11.4 怎么单跑

```bash
uv run pytest -n 0 tests/app_server/test_my_thing.py::test_the_behaviour_i_am_changing
```

**`-n 0` 必须加**——否则 xdist 会并行，单节点调试时输出乱、还慢。

---

## 12. 自测

1. 你改了 `_turn_queue.py` 里的一行。要让它在测试里生效，最少需要几条命令？
2. 为什么 `cargo test` 现在跑不了？是你的环境问题吗？
3. 为什么单节点调试要加 `-n 0`？
4. `uv sync --all-extras` 具体做了三件什么事？
5. 怎么确认两份 `agere_local_harness` 一致？

### 答案

1. **一条**：`uv sync --all-extras`（restage 到仓库根那份），然后再 `uv run pytest ...`。
2. 不是。`harness/core/tests/fixtures/` 不在仓库中，`include_str!` 找不到文件，crate 的测试目标无法编译。CI 也不跑它。
3. 因为 `pyproject.toml` 的 `addopts` 默认带 `-n auto`（xdist 并行）。单节点调试时并行反而慢、输出也乱。
4. 装 Python 依赖、编译 `harness/core` 成 `_native`、把 Runtime 源码 restage 到仓库根 `agere_local_harness/`。
5. `diff -r` 两个目录（排除 `*.pyd`、`__pycache__`、`*.pyc`）；或者跑 `tests/test_maturin_backend.py::test_the_staged_runtime_matches_its_source`。

---

## 13. 本章要记住的三句话

1. **改 `.py` 或 `.rs` 之后都要 `uv sync --all-extras`**——一个 restage，一个重编。
2. **`-n 0` 单节点、`-n auto` 全量**；默认超时 10 秒。
3. **`cargo test` 现在跑不了**（缺 fixtures），不是你的环境问题。

---

**上一章**：[第 12 章 扩展](12-extensions.md) ｜ **下一章**：[第 14 章 排障手册](14-troubleshooting.md)
