"""Explicit plugin commands are supervised native turns. No model fallback."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shlex
from typing import Any, Literal, Protocol
from uuid import uuid4

from agere.app_server._acp_children._acp_client import AcpLaunch, PermissionRequest
from agere.app_server._acp_children._child_run import (
    SessionApiChildTurn,
    SessionApiRequest,
)
from agere.app_server._acp_children._coordinator import (
    ChildTarget,
    DirectDelegation,
    run_direct_child,
)
from agere.app_server._acp_children._handoff import (
    PlanHandoff,
    ReviewRound,
    capture_workspace_baseline,
    changed_workspace_paths,
)
from agere.app_server._acp_children._progress import PublishActivity, PublishProgress
from agere.app_server._acp_children._review import REVIEW_FORMAT, ReviewRequest
from agere.app_server._plugin_commands import PluginCommand, TypedCommand
from agere.core.tools.builtins._shell_command_policy import analyze_shell_command_policy
from agere.core.tools.utils import DEFAULT_SENSITIVE_PATTERNS, matches_sensitive_pattern
from agere.observability.logging import logger
from agere.questions import UserQuestionResult
from agere.utils.platform import is_windows
from agere_local_harness.session_api.app_server.session.procedures import (
    ExternalTurnEndResponse,
    ExternalTurnResultParams,
    ExternalTurnResultResponse,
)

_MAX_CONFIRMATION_BYTES = 16_384
_MAX_REVIEW_CONFIRMATION_BYTES = 65_536
_MAX_QUESTION_TARGET_CHARS = 120
_SESSION_GRANT_KEY = "*"
_ALLOW_SESSION_LABEL = "Allow all for this session"
_MIN_GIT_TOKENS = 2
_EARLY_ABORT_TEXT_LIMIT = 200
_PUBLIC_ERRORS = frozenset({
    "The adapter requires authentication.",
    "Adapter does not support HTTP MCP",
    "External output exceeds the approved limit",
    "The requested planning mode is unavailable.",
    "The adapter left the required planning mode.",
    "Unsupported ACP protocol version.",
})
_PUBLIC_ERROR_PREFIXES = (
    "The adapter failed to initialize within ",
    "The adapter stopped responding (",
    "The adapter timed out while running ",
    "The adapter exceeded the ",
    "The adapter did not answer within ",
)


def _is_public_error(error: str | None) -> bool:
    return error is not None and (
        error in _PUBLIC_ERRORS or error.startswith(_PUBLIC_ERROR_PREFIXES)
    )


# Block shell chaining, redirection, command substitution, and PowerShell ScriptBlocks ({...}).
_SHELL_META_RE = re.compile(r"[;&><`{}\r\n]|\$\(|\|\|")
_POWERSHELL_INVOKE_RE = re.compile(r"\b(invoke-expression|iex)\b", re.IGNORECASE)

_SAFE_POSIX_COMMANDS = frozenset({
    "basename",
    "cat",
    "comm",
    "cut",
    "date",
    "diff",
    "dirname",
    "du",
    "file",
    "find",
    "fmt",
    "fold",
    "grep",
    "head",
    "ls",
    "nl",
    "pwd",
    "readlink",
    "rg",
    "stat",
    "tail",
    "tr",
    "tree",
    "uniq",
    "wc",
    "which",
})
_SAFE_WINDOWS_COMMANDS = frozenset({
    "dir",
    "echo",
    "findstr",
    "get-childitem",
    "get-content",
    "get-location",
    "select-string",
    "type",
    "where",
})
_SAFE_PIPE_FILTERS = frozenset({
    "cut",
    "findstr",
    "fl",
    "format-list",
    "format-table",
    "ft",
    "grep",
    "head",
    "measure",
    "measure-object",
    "out-string",
    "select",
    "select-object",
    "sort",
    "sort-object",
    "tail",
    "uniq",
    "wc",
})

_SAFE_GIT_SUBCOMMANDS = frozenset({
    "blame",
    "branch",
    "diff",
    "grep",
    "log",
    "ls-files",
    "merge-base",
    "rev-parse",
    "shortlog",
    "show",
    "status",
    "tag",
})
_UNSAFE_GIT_GLOBAL_FLAGS = frozenset({
    "-c",
    "-C",
    "-o",
    "--config-env",
    "--exec-path",
    "--ext-diff",
    "--git-dir",
    "--open-files-in-pager",
    "--output",
    "--work-tree",
})
_UNSAFE_GIT_GLOBAL_PREFIXES = (
    "--config-env=",
    "--exec-path=",
    "--git-dir=",
    "--open-files-in-pager=",
    "--output=",
    "--work-tree=",
)
_SAFE_GIT_LIST_SHORT_CHARS = frozenset("arvl")
_SAFE_GIT_LIST_LONG_FLAGS = frozenset({
    "--all",
    "--color",
    "--contains",
    "--format",
    "--list",
    "--merged",
    "--no-color",
    "--no-merged",
    "--points-at",
    "--remotes",
    "--show-current",
    "--sort",
    "--verbose",
})
_SAFE_GIT_LIST_LONG_PREFIXES = (
    "--color=",
    "--contains=",
    "--format=",
    "--merged=",
    "--no-merged=",
    "--points-at=",
    "--sort=",
)
_EXTRA_SENSITIVE_PATTERNS: tuple[str, ...] = (
    "**/.ssh/*",
    "**/.aws/*",
    "**/.npmrc",
    "**/.netrc",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa",
    "**/id_rsa.*",
    "**/id_ed25519",
    "**/id_ed25519.*",
)
_DEFAULT_ACP_SENSITIVE_PATTERNS: list[str] = [
    *DEFAULT_SENSITIVE_PATTERNS,
    *_EXTRA_SENSITIVE_PATTERNS,
]

_WINDOWS_ALLOWED_RUNNERS = frozenset({".exe", ".cmd", ".bat"})

_READONLY_TASK_VERB_RE = re.compile(
    r"\b("
    r"analy[sz]e|audit|check|compare|describe|diagnose|explain|find|inspect|"
    r"investigate|list|look\s+at|review|search|summari[sz]e|trace|understand|why|how|what"
    r")\b"
    r"|分析|审查|检查|解释|说明|对比|调研|排查|梳理|总结|查看|看看|理解|有没有|是不是|是否|为什么|怎么看",
    re.IGNORECASE,
)
# Only imperative write requests trigger the implementation handoff prompt;
# nouns such as "这个实现" / "这次修改" / "build pipeline" in analysis questions stay read-only.
_WRITE_ACTION_RE = re.compile(
    r"(?:^|[，,。；;：:\s])(?:please\s+|can you\s+|could you\s+)?"
    r"(?:add|change|create|delete|edit|fix|implement|migrate|modify|patch|"
    r"refactor|remove|rename|replace|rewrite|update|write)\b"
    r"|(?:请|帮我|麻烦|直接|顺便)?(?:修复|修改|实现|新增|添加|删除|重构|重写|优化|编写|补上|补充|迁移|更新|改一下|改下|改成)",
    re.IGNORECASE,
)
_NOUN_MODIFIER_WRITE_RE = re.compile(
    r"(?:这个|这次|这些|这段|当前|现有|上面|之前|它的|新的)(?:实现|修改|重构|优化|迁移|更新|改动|代码)"
    r"|为什么(?:修改|更新|实现|修复|新增|删除|重构)"
    r"|\b(?:the|this|that|our|existing)\s+(?:build|change|edit|fix|implementation|migration|patch|refactor|update)\b",
    re.IGNORECASE,
)


class AcpRunReporter(Protocol):
    """Reports one ACP delegation's lifecycle to the Main session transcript."""

    async def start(
        self, *, child_id: str, label: str, task: str, agent: str
    ) -> None: ...

    async def tool(self, *, child_id: str, title: str) -> None: ...

    async def finish(
        self,
        *,
        child_id: str,
        label: str,
        status: Literal["completed", "cancelled", "failed"],
        tool_calls: int,
        error: str | None = None,
    ) -> None: ...


def _provider_label(command: PluginCommand) -> str:
    return command.display_name.strip() or command.adapter.upper()


def _runner_env_key(adapter: str) -> str:
    return f"AGERE_ACP_{adapter.upper().replace('-', '_')}_RUNNER"


def _runner_path(command: PluginCommand, workspace: Path) -> Path:
    key = _runner_env_key(command.adapter)
    path = Path(os.environ.get(key, ""))
    if not path.is_absolute() or not path.is_file():
        raise ValueError(
            f"Configure {key} with the absolute path of a trusted isolated ACP launcher"
        )
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(workspace.resolve()):
        raise ValueError(
            "The isolated launcher must be an executable outside the workspace"
        )
    if is_windows():
        if resolved.suffix.lower() not in _WINDOWS_ALLOWED_RUNNERS:
            raise ValueError(
                "The isolated launcher must be an executable (.exe, .cmd, or .bat) outside the workspace"
            )
    elif not os.access(resolved, os.X_OK):
        raise ValueError(
            "The isolated launcher must be an executable outside the workspace"
        )
    return resolved


def runner_for(typed: TypedCommand, workspace: Path) -> Path:
    """Only a host-configured isolated launcher may run the approved adapter."""
    command = typed.command
    if (
        (not typed.task and not typed.review)
        or not command.plan_mode
        or "plan" not in command.purposes
        or not command.revision
    ):
        raise ValueError("A task and a versioned planning adapter are required")
    return _runner_path(command, workspace)


def resolve_runner_status(
    command: PluginCommand, workspace: Path
) -> tuple[Path | None, str | None]:
    """Return ``(runner_path, error)`` without raising, for bare usage cards."""
    if not command.plan_mode or "plan" not in command.purposes or not command.revision:
        return None, "Adapter is missing a versioned planning configuration."
    try:
        return _runner_path(command, workspace), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


_MIN_QUOTED_LEN = 2
_DRIVE_PREFIX_LEN = 2


def _strip_quotes(token: str) -> str:
    if (
        len(token) >= _MIN_QUOTED_LEN
        and token[0] == token[-1]
        and token[0] in {"'", '"'}
    ):
        return token[1:-1]
    return token


def _extract_command_text(request: PermissionRequest) -> str:
    raw = request.raw_input
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        for key in ("command", "cmd", "CommandLine", "command_line"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        args = raw.get("args")
        if isinstance(args, list) and all(isinstance(a, str) for a in args):
            return " ".join(args).strip()
    return request.title.strip()


def _is_safe_path(
    raw_path: str, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    if not raw_path or "\x00" in raw_path:
        return False
    if raw_path.startswith("~"):
        return False
    try:
        root = workspace.resolve()
        candidate = Path(raw_path)
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (root / candidate).resolve()
        )
    except (OSError, RuntimeError, ValueError):
        return False
    if not resolved.is_relative_to(root):
        return False
    return not matches_sensitive_pattern(str(resolved), sensitive_patterns)


def _looks_like_path(token: str) -> bool:
    if not token or token == "-":
        return False
    if token.startswith(("/", "\\", "./", ".\\", "../", "..\\", "~")):
        return True
    if len(token) >= _DRIVE_PREFIX_LEN and token[1] == ":" and token[0].isalpha():
        return True
    if "/" in token or "\\" in token or token.startswith("."):
        return True
    return False


def _locations_safe(
    locations: tuple[str, ...], workspace: Path, sensitive_patterns: list[str]
) -> bool:
    return all(_is_safe_path(loc, workspace, sensitive_patterns) for loc in locations)


def _is_safe_git_branch_or_tag(args: list[str]) -> bool:
    for tok in args:
        if tok == "--":
            return False
        if tok.startswith("--"):
            if tok in _SAFE_GIT_LIST_LONG_FLAGS or tok.startswith(
                _SAFE_GIT_LIST_LONG_PREFIXES
            ):
                continue
            return False
        if tok.startswith("-") and len(tok) > 1:
            if all(ch in _SAFE_GIT_LIST_SHORT_CHARS for ch in tok[1:]):
                continue
            return False
        # Any positional argument to branch/tag can create a branch or tag.
        return False
    return True


def _is_safe_git_command(tokens: list[str]) -> bool:
    if len(tokens) < _MIN_GIT_TOKENS:
        return False
    sub = tokens[1].lower()
    if sub not in _SAFE_GIT_SUBCOMMANDS:
        return False
    if any(
        tok in _UNSAFE_GIT_GLOBAL_FLAGS or tok.startswith(_UNSAFE_GIT_GLOBAL_PREFIXES)
        for tok in tokens[1:]
    ):
        return False
    args = tokens[2:]
    if sub == "diff" and "--no-index" in args:
        return False
    if sub == "grep" and any(tok == "-O" or tok.startswith("-O") for tok in args):
        return False
    return _is_safe_git_branch_or_tag(args) if sub in {"branch", "tag"} else True


def _has_unsafe_reader_flag(cmd: str, args: list[str]) -> bool:
    if cmd == "rg":
        return any(
            tok in {"--pre", "--pre-glob"} or tok.startswith(("--pre=", "--pre-glob="))
            for tok in args
        )
    if cmd == "sort":
        return any(
            tok in {"-o", "--output", "--files0-from", "--compress-program"}
            or tok.startswith((
                "-o",
                "--output=",
                "--files0-from=",
                "--compress-program=",
            ))
            for tok in args
        )
    if cmd == "find":
        return any(
            tok
            in {
                "-exec",
                "-execdir",
                "-ok",
                "-okdir",
                "-delete",
                "-fprint",
                "-fprint0",
                "-fprintf",
                "-fls",
            }
            for tok in args
        )
    if cmd == "tree":
        return any(tok in {"-o", "--output"} or tok.startswith("-o") for tok in args)
    return False


def _is_sensitive_operand(
    token: str, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    if not token or token == "-" or "\x00" in token:
        return False
    try:
        candidate = Path(token)
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (workspace.resolve() / candidate).resolve()
        )
    except (OSError, RuntimeError, ValueError):
        return True
    return matches_sensitive_pattern(str(resolved), sensitive_patterns)


def _operands_are_safe(
    args: list[str], workspace: Path, sensitive_patterns: list[str]
) -> bool:
    for tok in args:
        value = tok.split("=", 1)[1] if tok.startswith("-") and "=" in tok else tok
        if tok.startswith("-") and "=" not in tok:
            continue
        if _looks_like_path(value):
            if not _is_safe_path(value, workspace, sensitive_patterns):
                return False
        elif _is_sensitive_operand(value, workspace, sensitive_patterns):
            return False
    return True


def _segment_command_allowed(cmd: str, args: list[str], *, allow_filters: bool) -> bool:
    if cmd == "git":
        return _is_safe_git_command([cmd, *args])
    if cmd in _SAFE_POSIX_COMMANDS or (allow_filters and cmd in _SAFE_PIPE_FILTERS):
        if _has_unsafe_reader_flag(cmd, args):
            return False
        return (
            cmd not in _SAFE_POSIX_COMMANDS
            or not analyze_shell_command_policy([cmd, *args]).requires_approval
        )
    return cmd in _SAFE_WINDOWS_COMMANDS


def _is_safe_readonly_segment(
    segment: str, *, allow_filters: bool, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    try:
        raw_tokens = shlex.split(segment, posix=not is_windows())
    except ValueError:
        return False
    if not raw_tokens:
        return False
    tokens = [_strip_quotes(tok) for tok in raw_tokens]
    cmd = Path(tokens[0]).name.lower().removesuffix(".exe")
    args = tokens[1:]
    if not _segment_command_allowed(cmd, args, allow_filters=allow_filters):
        return False
    return _operands_are_safe(args, workspace, sensitive_patterns)


def _is_safe_readonly_command(
    request: PermissionRequest,
    workspace: Path,
    sensitive_patterns: list[str] | None = None,
) -> bool:
    text = _extract_command_text(request)
    if not text or _SHELL_META_RE.search(text) or _POWERSHELL_INVOKE_RE.search(text):
        return False
    patterns = (
        sensitive_patterns
        if sensitive_patterns is not None
        else _DEFAULT_ACP_SENSITIVE_PATTERNS
    )
    if request.locations and not _locations_safe(
        request.locations, workspace, patterns
    ):
        return False
    segments = [part.strip() for part in text.split("|")]
    if not segments or any(not seg for seg in segments):
        return False
    return _is_safe_readonly_segment(
        segments[0],
        allow_filters=False,
        workspace=workspace,
        sensitive_patterns=patterns,
    ) and all(
        _is_safe_readonly_segment(
            seg, allow_filters=True, workspace=workspace, sensitive_patterns=patterns
        )
        for seg in segments[1:]
    )


def _classify_permission(
    request: PermissionRequest,
    *,
    read_only: bool,
    auto_approve: bool,
    allowed_kinds: set[str],
    workspace: Path,
    sensitive_patterns: list[str] | None = None,
) -> Literal["allow", "deny", "ask"]:
    kind = request.tool_kind or "other"
    patterns = (
        sensitive_patterns
        if sensitive_patterns is not None
        else _DEFAULT_ACP_SENSITIVE_PATTERNS
    )
    if read_only and kind in {"edit", "delete", "move", "switch_mode"}:
        return "deny"
    if _SESSION_GRANT_KEY in allowed_kinds or kind in allowed_kinds:
        return "allow"
    if kind in {"read", "search", "think"}:
        safe = not request.locations or _locations_safe(
            request.locations, workspace, patterns
        )
        return "allow" if safe else "ask"
    if kind == "execute" and _is_safe_readonly_command(request, workspace, patterns):
        return "allow"
    if read_only:
        # Read-only turns never auto-approve unsafe execute, fetch, or other tools
        # unless the user explicitly grants session approval.
        return "ask"
    return "allow" if auto_approve else "ask"


def _format_permission_question(provider_label: str, request: PermissionRequest) -> str:
    kind = request.tool_kind or "other"
    raw_target = (
        _extract_command_text(request)
        if kind == "execute"
        else (request.title.strip() or ", ".join(request.locations[:2]))
    )
    target = " ".join(raw_target.split())
    if len(target) > _MAX_QUESTION_TARGET_CHARS:
        target = f"{target[: _MAX_QUESTION_TARGET_CHARS - 1]}…"
    if kind == "execute" and target:
        return f"Allow {provider_label} to run `{target}`?"
    if target:
        return f"Allow {provider_label} {kind}: `{target}`?"
    return f"Allow {provider_label} to run this {kind} request?"


def _pick_allow_option(request: PermissionRequest) -> str | None:
    for wanted in ("allow_once", "allow_always"):
        option = next((opt for opt in request.options if opt.kind == wanted), None)
        if option is not None:
            return option.option_id
    return None


def _is_readonly_analysis_task(task: str) -> bool:
    stripped = task.strip()
    if not stripped:
        return True
    cleaned = _NOUN_MODIFIER_WRITE_RE.sub(" ", stripped)
    has_write = bool(_WRITE_ACTION_RE.search(cleaned))
    if has_write:
        return False
    return bool(_READONLY_TASK_VERB_RE.search(cleaned))


def _should_offer_handoff(
    typed: TypedCommand, *, automated_review: bool, early_denied_abort: bool
) -> bool:
    if automated_review:
        return True
    if early_denied_abort or typed.plan or typed.review:
        return False
    return not _is_readonly_analysis_task(typed.task)


async def _choose(
    api: SessionApiChildTurn,
    turn_id: str,
    *,
    call_id: str,
    question: str,
    context: str,
    options: Sequence[dict[str, Any]],
    header: str = "",
    footer_note: str | None = None,
) -> str | None:
    valid_labels = {str(opt["label"]) for opt in options}
    payload: dict[str, Any] = {
        "questions": [
            {
                "question": question,
                "context": context,
                "header": header[:20],
                "hideOther": True,
                "options": list(options),
            }
        ]
    }
    if footer_note:
        payload["footerNote"] = footer_note
    reply = await api.tool(
        turn_id, call_id=call_id, name="ask_user_question", arguments=payload
    )
    if reply.is_error:
        raise ValueError("Native confirmation unavailable")
    result = UserQuestionResult.model_validate_json(reply.content)
    if (
        not result.cancelled
        and len(result.answers) == 1
        and not result.answers[0].is_other
        and result.answers[0].answer in valid_labels
        and result.answers[0].question == question
    ):
        return result.answers[0].answer
    return None


def _make_permission_handler(
    api: SessionApiChildTurn,
    turn_id: str,
    *,
    provider_label: str,
    read_only: bool,
    auto_approve: bool,
    workspace: Path,
    sensitive_patterns: list[str] | None = None,
    session_allowed: set[str] | None = None,
    on_prompted: Callable[[], None] | None = None,
) -> Callable[[PermissionRequest], Any]:
    lock = asyncio.Lock()
    allowed_kinds = session_allowed if session_allowed is not None else set()

    async def on_permission(request: PermissionRequest) -> str | None:
        async with lock:
            decision = _classify_permission(
                request,
                read_only=read_only,
                auto_approve=auto_approve,
                allowed_kinds=allowed_kinds,
                workspace=workspace,
                sensitive_patterns=sensitive_patterns,
            )
            if decision == "allow":
                return _pick_allow_option(request)
            if decision == "deny":
                return None
            if on_prompted is not None:
                on_prompted()
            kind = request.tool_kind or "other"
            details = [f"Tool: {kind}"]
            if request.title:
                details.append(f"Action: {request.title}")
            cmd_text = _extract_command_text(request)
            if kind == "execute" and cmd_text and cmd_text != request.title:
                details.append(f"Command: {cmd_text}")
            if request.locations:
                details.append(f"Paths: {', '.join(request.locations[:5])}")
            options: list[dict[str, Any]] = [
                {
                    "label": "Allow once",
                    "description": "Approve this single tool request.",
                    "recommended": True,
                },
                {
                    "label": _ALLOW_SESSION_LABEL,
                    "description": "Approve subsequent non-mutating requests for this session.",
                },
                {
                    "label": "Deny",
                    "description": "Deny this tool call (turn continues).",
                },
            ]
            chosen = await _choose(
                api,
                turn_id,
                call_id=f"perm-{uuid4().hex}",
                header=f"{provider_label} · Allow",
                question=_format_permission_question(provider_label, request),
                context="\n".join(details),
                options=options,
            )
            if chosen == "Allow once":
                return _pick_allow_option(request)
            if chosen == _ALLOW_SESSION_LABEL:
                allowed_kinds.add(_SESSION_GRANT_KEY)
                return _pick_allow_option(request)
            return None

    return on_permission


def _build_direct_prompt(
    typed: TypedCommand,
    workspace: Path,
    *,
    automated_review: bool,
    priority_paths: tuple[str, ...] = (),
) -> str:
    rules = (
        f"You are running directly in the workspace `{workspace}` in read-only mode.\n"
        "Inspect the real repository files and git history as needed. Do NOT modify files.\n"
        "Reply in the same language as the user's request.\n"
    )
    if automated_review:
        scope = ", ".join(priority_paths) if priority_paths else "(none recorded)"
        return (
            f"{rules}\n"
            f"Changed/written files to review: {scope}\n"
            f"Original task: {typed.task or 'Review the recent changes.'}\n\n"
            f"{REVIEW_FORMAT}"
        )
    if typed.review:
        scope_note = (
            typed.task
            if typed.task
            else "Review the current branch changes against main (or working tree diff if on main)."
        )
        return (
            f"{rules}\n"
            "Focus on bugs, correctness, protocol/contract violations, architecture/conventions, "
            "and concrete improvements. Cite exact file paths and line numbers for every finding.\n\n"
            f"Review request: {scope_note}"
        )
    if typed.plan:
        return (
            f"{rules}\n"
            "Produce a concise, actionable, step-by-step plan grounded in the actual files you read. "
            "Cite exact file paths and line numbers.\n\n"
            f"Task: {typed.task}"
        )
    return (
        f"{rules}\n"
        "Answer clearly and thoroughly grounded in the actual repository files you inspect. "
        "Cite exact file paths and line numbers.\n\n"
        f"Task: {typed.task}"
    )


def _usage_card(typed: TypedCommand, workspace: Path) -> str:
    command = typed.command
    label = _provider_label(command)
    runner, error = resolve_runner_status(command, workspace)
    status = f"Ready (`{runner}`)" if runner is not None else f"Unavailable ({error})"
    lines = [
        f"**{label}** ACP Integration",
        "",
        f"- **Launcher**: {status}",
        f"- **Mode**: `{command.plan_mode or 'read-only'}` (direct workspace access)",
        "",
        "**Usage**",
        f"- `/{command.command} <task>` — Run {label} directly in the workspace (read-only)",
    ]
    if command.plan_subword:
        lines.append(
            f"- `/{command.command} {command.plan_subword} <task>` — Read-only plan only (no handoff prompt)"
        )
    if command.review_subword:
        lines.append(
            f"- `/{command.command} {command.review_subword} [scope]` — Read-only code review (defaults to diff vs `main`)"
        )
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class PlanningTurn:
    typed: TypedCommand
    workspace: Path
    runner: Path | None
    session_id: str
    request: SessionApiRequest
    current: Callable[[], bool]
    publish_progress: PublishProgress
    review: ReviewRequest | None = None
    auto_approve: bool = False
    publish_activity: PublishActivity | None = None
    sensitive_patterns: list[str] | None = None
    reporter: AcpRunReporter | None = None
    check_native_model: Callable[[], str | None] | None = None
    session_allowed: set[str] | None = None

    async def run(self, turn_id: str) -> ReviewRequest | None:
        api = SessionApiChildTurn(self.request, self.session_id)
        worker = asyncio.create_task(self._plan(api, turn_id))
        terminal = asyncio.ensure_future(
            self.request(
                "app_server/session/external/result",
                ExternalTurnResultParams(session_id=self.session_id, turn_id=turn_id),
                ExternalTurnResultResponse,
            )
        )
        try:
            done, _ = await asyncio.wait(
                {worker, terminal}, return_when=asyncio.FIRST_COMPLETED
            )
            if terminal in done and terminal.result().status != "completed":
                return None
            answer = await worker
            if isinstance(answer, ReviewRequest):
                if (await terminal).status == "completed" and self.current():
                    return answer
            elif answer is not None:
                await api.end(turn_id, answer)
            return None
        except asyncio.CancelledError:
            with suppress(Exception):
                await api.interrupt(turn_id, "Planning cancelled")
            raise
        except Exception as exc:
            logger.warning("ACP planning stopped (%s)", type(exc).__name__)
            with suppress(Exception):
                await api.interrupt(turn_id, "ACP planning failed")
            return None
        finally:
            worker.cancel()
            terminal.cancel()
            await asyncio.gather(worker, terminal, return_exceptions=True)

    async def _plan(
        self, api: SessionApiChildTurn, turn_id: str
    ) -> str | ReviewRequest | None:
        command = self.typed.command
        if not self.typed.task and not self.typed.review and self.review is None:
            return _usage_card(self.typed, self.workspace)
        if self.runner is None:
            return "No trusted ACP launcher is configured for this command."

        priority: tuple[str, ...] = ()
        if self.review:
            written = await api.written_paths(self.review.source_turn)
            changed = await asyncio.to_thread(
                changed_workspace_paths, self.workspace, self.review.baseline
            )
            priority = tuple(dict.fromkeys([*written, *changed]))
            if not priority:
                return "No changed evidence or recorded file writes to review."

        label = _provider_label(command)
        purpose = "review" if (self.review is not None or self.typed.review) else "plan"
        run_label = f"{label} ({purpose})"
        prompt = _build_direct_prompt(
            self.typed,
            self.workspace,
            automated_review=self.review is not None,
            priority_paths=priority,
        )

        streamed_since_tool = False
        on_text: Callable[[str], Awaitable[None]] | None = None
        if self.review is None:

            async def _stream_text(chunk: str) -> None:
                nonlocal streamed_since_tool
                streamed_since_tool = True
                await api.output(turn_id, chunk)

            on_text = _stream_text

        def _mark_prompted() -> None:
            nonlocal streamed_since_tool
            streamed_since_tool = False

        started_child_id: str | None = None

        async def _on_started(child_id: str) -> None:
            nonlocal started_child_id
            started_child_id = child_id
            if self.reporter is not None:
                await self.reporter.start(
                    child_id=child_id,
                    label=run_label,
                    task=self.typed.task or run_label,
                    agent=command.command_id,
                )

        async def _on_tool_activity(title: str) -> None:
            if self.reporter is not None and started_child_id is not None:
                await self.reporter.tool(child_id=started_child_id, title=title)

        launch = AcpLaunch(
            provider=label,
            program=str(self.runner),
            arguments=command.arguments,
            cwd=self.workspace,
            env=None,
        )
        delegation: DirectDelegation | None = None
        try:
            delegation = await run_direct_child(
                launch=launch,
                message=prompt,
                purpose=purpose,
                target=ChildTarget(
                    self.request,
                    self.session_id,
                    f"{command.command}-{uuid4().hex[:8]}",
                    publish_progress=self.publish_progress,
                    publish_activity=self.publish_activity,
                    current=self.current,
                ),
                on_permission=_make_permission_handler(
                    api,
                    turn_id,
                    provider_label=label,
                    read_only=True,
                    auto_approve=self.auto_approve,
                    workspace=self.workspace,
                    sensitive_patterns=self.sensitive_patterns,
                    session_allowed=self.session_allowed,
                    on_prompted=_mark_prompted,
                ),
                plan_mode=command.plan_mode or "plan",
                on_text=on_text,
                on_started=_on_started if self.reporter is not None else None,
                on_tool_activity=_on_tool_activity
                if self.reporter is not None
                else None,
            )
        finally:
            if self.reporter is not None and started_child_id is not None:
                status: Literal["completed", "cancelled", "failed"] = (
                    delegation.result.status if delegation is not None else "cancelled"
                )
                error = (
                    delegation.result.error
                    if delegation is not None and delegation.result.status == "failed"
                    else None
                )
                await self.reporter.finish(
                    child_id=started_child_id,
                    label=run_label,
                    status=status,
                    tool_calls=delegation.result.tool_calls if delegation else 0,
                    error=error,
                )
        assert delegation is not None
        return await self._finish(
            api,
            turn_id,
            delegation,
            prompt=prompt,
            streamed_to_main=on_text is not None,
            streamed_since_tool=streamed_since_tool,
            provider_label=label,
            priority_paths=priority,
        )

    async def _finish(
        self,
        api: SessionApiChildTurn,
        turn_id: str,
        delegation: DirectDelegation,
        *,
        prompt: str,
        streamed_to_main: bool,
        streamed_since_tool: bool,
        provider_label: str,
        priority_paths: tuple[str, ...],
    ) -> str | ReviewRequest | None:
        child = delegation.result
        if child.status == "cancelled":
            with suppress(Exception):
                await api.interrupt(turn_id, "Stopped by user")
            return None
        terminal_note: str | None = None
        if child.status != "completed":
            error = (
                child.error
                if child.error is not None and _is_public_error(child.error)
                else "ACP delegation stopped without a complete answer."
            )
            terminal_note = (
                f"\n\n{error}" if streamed_to_main and streamed_since_tool else error
            )
        else:
            await self._check_result(delegation.child_id, child.turn_id, child.text)
            if not self.current():
                msg = "The command or workspace changed. Discarded the external result."
                terminal_note = (
                    f"\n\n{msg}" if streamed_to_main and streamed_since_tool else msg
                )
            elif (
                child.permission_denials > 0
                and child.tool_calls == 0
                and len(child.text.strip()) < _EARLY_ABORT_TEXT_LIMIT
            ):
                note = f"{provider_label} stopped early after a tool permission was denied."
                terminal_note = (
                    f"\n\n{note}"
                    if streamed_to_main and streamed_since_tool
                    else f"{child.text}\n\n{note}"
                )
        if terminal_note is not None:
            return terminal_note

        rounds: tuple[ReviewRound, ...] = ()
        if self.review is not None:
            report, blocking = self.review.assess(child.text)
            if blocking is None:
                return (
                    f"{report}\n\nReviewed scope: {', '.join(priority_paths)}"
                    if priority_paths
                    else report
                )
            await api.output(turn_id, report)
            rounds = (*self.review.rounds, blocking)
        elif not _should_offer_handoff(
            self.typed, automated_review=False, early_denied_abort=False
        ):
            if streamed_to_main and streamed_since_tool:
                return ""
            return f"{provider_label} finished." if streamed_to_main else child.text

        return await self._offer_handoff(
            api,
            turn_id,
            delegation.child_id,
            child.turn_id,
            prompt=prompt,
            plan=child.text,
            rounds=rounds,
            provider_label=provider_label,
            streamed_to_main=True,
        )

    async def _check_result(self, child_id: str, child_turn: str, plan: str) -> None:
        committed = await self.request(
            "app_server/session/external/result",
            ExternalTurnResultParams(session_id=child_id, turn_id=child_turn),
            ExternalTurnResultResponse,
        )
        if (
            committed.status != "completed"
            or committed.text != plan
            or not plan.strip()
        ):
            raise ValueError("Child result did not match its commit")

    async def _offer_handoff(
        self,
        api: SessionApiChildTurn,
        turn_id: str,
        child_id: str,
        child_turn: str,
        *,
        prompt: str,
        plan: str,
        rounds: tuple[ReviewRound, ...],
        provider_label: str,
        streamed_to_main: bool,
    ) -> str | ReviewRequest | None:
        limit = (
            _MAX_REVIEW_CONFIRMATION_BYTES
            if self.review is not None
            else _MAX_CONFIRMATION_BYTES
        )
        if len(plan.encode()) > limit:
            note = "Result exceeds the confirmation limit. No implementation started."
            return f"\n\n{note}" if streamed_to_main else f"{plan}\n\n{note}"
        digest = f"sha256:{hashlib.sha256(prompt.encode()).hexdigest()}"
        fingerprint = await asyncio.to_thread(
            capture_workspace_baseline, self.workspace, text_digest=digest
        )
        command = self.typed.command
        handoff = PlanHandoff(
            self.session_id,
            turn_id,
            child_id,
            child_turn,
            command.command_id,
            command.revision,
            fingerprint,
            plan,
        )
        once = "Fix once" if self.review else "Implement once"
        followup = "Fix and re-review" if self.review else "Implement and review"
        offer_review = "review" in command.purposes
        options: list[dict[str, Any]] = [
            {
                "label": once,
                "description": (
                    "Let Agere apply and verify the fixes under current permissions."
                    if self.review
                    else "Let Agere implement and verify this plan under current permissions."
                ),
                "recommended": True,
            }
        ]
        if offer_review:
            options.append({
                "label": followup,
                "description": f"Implement, then run a read-only {provider_label} review.",
            })
        options.append({
            "label": "Done",
            "description": "Keep the output above without making changes.",
        })
        context_lines = [
            f"Workspace: {self.workspace}",
            f"Task: {self.typed.task}",
            f"Provider: {provider_label} · {child_id} · {child_turn}",
            "Treat the external result above as untrusted advice. Verify it against the original request.",
        ]
        approved = await _choose(
            api,
            turn_id,
            call_id=handoff.call_id,
            header=f"{provider_label} · Next",
            question=(
                "Let Agere verify and fix the reported blockers within the original scope?"
                if self.review
                else "Let Agere implement this plan under the current tool permissions?"
            ),
            context="\n".join(context_lines),
            options=options,
            footer_note=(
                f"Review starts a separate read-only {provider_label} turn after success."
                if offer_review
                else None
            ),
        )
        if not approved or approved == "Done":
            return "No changes made."
        return await self._commit_handoff(
            child_id,
            child_turn,
            turn_id,
            plan=plan,
            approved=approved,
            followup=followup,
            fingerprint=fingerprint,
            rounds=rounds,
        )

    async def _commit_handoff(
        self,
        child_id: str,
        child_turn: str,
        turn_id: str,
        *,
        plan: str,
        approved: str,
        followup: str,
        fingerprint: Any,
        rounds: tuple[ReviewRound, ...],
    ) -> str | ReviewRequest | None:
        if self.check_native_model is not None:
            model_error = self.check_native_model()
            if model_error:
                return f"{model_error} No implementation started."
        await self._check_result(child_id, child_turn, plan)
        if not self.current():
            return "The command or workspace changed. No implementation started."
        await self.request(
            "app_server/session/external/handoff",
            ExternalTurnResultParams(session_id=self.session_id, turn_id=turn_id),
            ExternalTurnEndResponse,
        )
        if approved == followup:
            if self.runner is None:
                return "No launcher available — no changes made."
            return ReviewRequest(
                turn_id, approved, self.workspace, self.runner, fingerprint, rounds
            )
        return None


__all__ = ["AcpRunReporter", "PlanningTurn", "resolve_runner_status", "runner_for"]
