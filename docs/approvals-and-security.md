# 审批、智能裁决与安全边界（Approvals & Security）

> **版本基准**：`agere v0.1.0` / `agere-tui v0.1.0`
>
> 规范依据：[ADR 0002 所有权边界](adr/0002-core-engine-and-delivery-surfaces.md)、[ADR 0004 类型化权限工具](adr/0004-typed-permissioned-tools.md)、[ADR 0015 出站 TLS 信任策略](adr/0015-outbound-tls-trust-policy.md)、[ADR 0020 Session API](adr/0020-runtime-access-through-the-session-api.md)。

Agere 的权限架构遵循一条核心安全不变量：**Runtime 永远保持无状态 `permission_policy = {default: "ask"}`，App Server 垄断全部规则评估、记忆授权、智能审批与人工交互裁决；Runtime 与外部 ACP 子进程永远只收到一次性的 `"allow once"` 或 `"deny"`。**

## 1. 全链路审批裁决架构

```mermaid
flowchart LR
  subgraph Native["原生工具 5 级裁决流水线（app_server/approvals/gate.py）"]
    N0["Runtime 挂起 ApprovalCallback<br/>(强制 default: ask)"]
    N1["1. 免审白名单 / Auto-approve 模式"]
    N2["2. 静态策略规则（_rules.py + policy.py）<br/>+ 受保护路径拦截（_protected_paths.py）"]
    N3["3. 记忆授权匹配（_remembered_approvals.py）<br/>会话/永久授权 + PathGrantScope"]
    N4["4. Smart Approve（smart_approve/）<br/>_classifier + ConversationFacts + 路径扫描"]
    N5["5. 人工串行审批（每根会话每次 1 个）<br/>_pending_callbacks → ATP callback/call → TUI approval.rs"]
    N0 --> N1 --> N2 --> N3 --> N4 --> N5
  end

  subgraph AcpSec["ACP 只读门禁（app_server/_acp_children/_permissions.py）"]
    A0["agy acp 发送 session/request_permission"]
    A1["工作区内安全只读（read/search/think/安全 git）→ 自动 allow_once"]
    A2["变更操作（edit/delete/move/switch_mode）→ 强制 reject_once"]
    A3["外网抓取 / 敏感路径 / 通配符脚本 → callback/call 弹审批 + 会话内存表"]
    A0 --> A1 & A2 & A3
  end

  Out["单一权威回传：仅允许返回一次性 allow once / deny（或 Cancel Turn 中断回合）"]
  N1 & N2 & N3 & N4 & N5 --> Out
  A1 & A2 & A3 --> Out
```

## 2. 原生工具 5 级裁决流水线详解

1. **免审白名单与 Auto-approve 模式**：属于 Agere 永不拦截的工具、或当前会话处于 `--auto-approve` / `--yolo`（且 `enable_auto_approve` 未禁用）时直接放行 `allow once`。
2. **静态规则与受保护路径（`_rules.py` / `_protected_paths.py`）**：
   - 命中显式拒绝规则直接返回 `deny` 并附带规则原因。
   - 敏感文件模式（默认 `.env` 族、`~/.ssh/*`、`*.pem` 等）即使在允许的读取命令中也会强制触发按文件作用域的审批（详见 [托管 Shell 工具](managed-shell-tools.md)）。
3. **记忆授权与路径作用域（`_remembered_approvals.py` / `agere/permissions.py`）**：
   - 所有“本会话允许”和“总是允许”的记录由 App Server 持有并按 `PathGrantScope` 绑定作用域；Runtime 侧授权表保持为空，因此每次调用都必经 `gate.py` 复核。
4. **智能审批（`smart_approve/`）**：
   - 仅当开启 `--smart-approve`（或 `--approval-policy smart-approve`）且前三级未决时介入。
   - 由 `_classifier.py`、`_policy.py` 与 `_protected_paths_main_scan.py` 结合当前 `ConversationFacts` 评估风险。
   - 任何无法确认安全（`POLICY_FAILURE_REASON`）、未知工具（`UNKNOWN_TOOL_REASON`）或未登记子代理（`UNLISTED_SUBAGENT_REASON`）一律降级回人工审批。
5. **人工串行交互（`callback/call` → TUI `approval.rs`）**：
   - 每根会话同一时刻只展示一个审批弹窗，支持按次、按会话、按路径作用域授权或拒绝。
   - 选择 **Cancel the Turn** 会直接中断当前回合关闭挂起回调，不向工具返回许可。
   - 人工拒绝统一携带 `USER_DENIAL_REASON`，便于模型、Headless CLI 与会话投影区分“用户拒绝”与“策略拦截”。

## 3. ACP 外部子代理的只读门禁与隔离

外部规划和审查沿用主会话实时策略，实施经确认后由 Agere 原生工具执行。`_acp_children/_approval.py` 将已识别的请求交给宿主权限解析器，结合 `_acp_children/_permissions.py` 的只读检查裁决。分类器只评估可验证的未决 Shell 检查。具体范围见 [ACP 审批策略](acp-approval-design.md)。

- **硬拒绝写操作**：`edit`、`delete`、`move`、`switch_mode` 直接回复 `reject_once`，既守住只读边界又允许分析回合继续。
- **命令与路径检查**：复用 `analyze_shell_command_policy`，拒绝 PowerShell `{}`/`()` 脚本块、管道链 `;`/`&&`/`||`/重定向、递归读取参数、`git` 写操作与本地配置可执行辅助程序；仅对[限定的 Git 双命令和带引号的搜索表达式](acp-children.md)提供经校验的例外授权。命令标题仅作展示，绝不作为放行依据。
- **会话内存授权隔离**：ACP 审批记忆仅驻留宿主内存（可通过 `/agy permissions` 查看、单条撤销或重置），关闭会话、回退、切换工作区或更换启动器后立即清空。
- **环境与 Git 基线保护**：仅透传白名单环境变量（宿主 API Key 绝不传入外部进程）；进入实施交接前强制锁定 Git index 快照（含 staged OID、mode、merge stage），详见 [ACP 子代理执行与原生交接](acp-children.md)。

## 4. 目录信任与传输安全边界

- **工作目录信任（`workspace/trust/status`）**：首次在未信任目录启动交互会话时，TUI 强制拦截并要求用户确认（无头模式需显式 `--trust`，使用 `--worktree` 时隐含信任）。
- **传输信任边界**：
  - `stdio` / 本机 Unix Socket / Named Pipe：无应用层鉴权，依赖 OS 文件权限与同用户/非后代进程校验（Shared App Server 见 [ADR 0023](adr/0023-shared-app-server.md)）。
  - 回环 TCP（`tcp://127.0.0.1:PORT`）：仅限回环地址，非回环直接拒绝。
  - 远端 WebSocket（`wss://`）：强制 `Sec-WebSocket-Protocol: atp.v1` + `atpHello` + `Authorization: Bearer`。
  - 出站 TLS 证书策略遵循 [ADR 0015](adr/0015-outbound-tls-trust-policy.md) 与 [代理配置指南](proxy-setup.md)。
