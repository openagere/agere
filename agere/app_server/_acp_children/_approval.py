"""Apply the live host policy inside an external planning turn's capabilities."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
import shlex
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue

from agere.app_server._acp_children._acp_client import PermissionRequest
from agere.app_server._acp_children._permissions import (
    SESSION_ALLOW_ALL_KEY,
    SessionGrant,
    classify_with_grant,
    command_directory,
    display_command,
    extract_input_paths,
)
from agere.app_server.approvals.policy import (
    Allow,
    ConversationFacts,
    Deny,
    GatedCall,
    RuleOutcome,
    Settlement,
    ToolCallPolicy,
)
from agere.core.agents.models import ApprovalPolicyName
from agere.observability.logging import logger
from agere.permissions import PermissionScope, RequiredPermission
from agere.utils.platform import is_windows
from agere_local_harness.agere._permissions import PermissionOutcome

_MAX_TARGETS = 128
_MIN_QUOTED_LEN = 2
_SUBDIR_READ_COMMANDS = frozenset({"cat", "get-content", "get-childitem"})

type Decision = Literal["allow", "ask", "deny"]
type Resolver = Callable[[str, Mapping[str, JsonValue]], Awaitable[PermissionOutcome]]


@dataclass(frozen=True, slots=True)
class ApprovalContext:
    policy: ApprovalPolicyName = ApprovalPolicyName.ASK
    session_id: str = ""
    task: str = ""
    resolve: Resolver | None = None
    smart: Callable[[], ToolCallPolicy] | None = None
    disabled: frozenset[str] = frozenset()
    allow_all_available: bool = True
    sensitive_patterns: tuple[str, ...] = ()
    roots: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())


@dataclass(frozen=True, slots=True)
class Evaluation:
    decision: Decision
    grant: SessionGrant | None = None
    command: str | None = None
    outcome: PermissionOutcome | None = None


def _strip_quotes(token: str) -> str:
    if (
        len(token) >= _MIN_QUOTED_LEN
        and token[0] == token[-1]
        and token[0] in {"'", '"'}
    ):
        return token[1:-1]
    return token


def _is_workspace_root_cwd(cwd: str, workspace: Path) -> bool:
    try:
        return (workspace / cwd).resolve(strict=True) == workspace.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False


def _execute_read_paths(
    command: str, cwd: str | None, locations: tuple[str, ...]
) -> list[str]:
    paths: list[str] = []
    for loc in locations:
        candidate = Path(loc)
        paths.append(
            str(Path(cwd) / candidate) if cwd and not candidate.is_absolute() else loc
        )
    if cwd:
        try:
            tokens = [
                _strip_quotes(tok)
                for tok in shlex.split(command, posix=not is_windows())
            ]
        except ValueError:
            tokens = []
        if tokens and tokens[0].lower().removesuffix(".exe") in _SUBDIR_READ_COMMANDS:
            for token in tokens[1:]:
                if not token or token == "-" or token.startswith("-"):
                    continue
                candidate = Path(token)
                paths.append(
                    str(candidate)
                    if candidate.is_absolute()
                    else str(Path(cwd) / candidate)
                )
    return list(dict.fromkeys(paths))


def _calls(request: PermissionRequest) -> list[tuple[str, dict[str, JsonValue]]]:
    match request.tool_kind:
        case "execute":
            if command := display_command(request.raw_input):
                args: dict[str, JsonValue] = {"command": command}
                cwd = command_directory(request)
                if cwd:
                    args["cwd"] = cwd
                calls: list[tuple[str, dict[str, JsonValue]]] = [
                    ("file_system.bash", args)
                ]
                for path in _execute_read_paths(command, cwd, request.locations):
                    calls.append(("file_system.read_file", {"path": path}))
                return calls
        case "fetch":
            raw = request.raw_input
            url = raw.get("url") if isinstance(raw, dict) else raw
            if isinstance(url, str):
                return [("agere.web_fetch", {"url": url})]
        case "read" | "search":
            paths = (*request.locations, *extract_input_paths(request.raw_input))
            return [
                ("file_system.read_file", {"path": path})
                for path in dict.fromkeys(paths or (".",))
            ]
    return []


_SCOPE_BY_TOOL = {
    "file_system.bash": PermissionScope.COMMAND_PATTERN,
    "file_system.read_file": PermissionScope.FILE_PATTERN,
    "agere.web_fetch": PermissionScope.URL_PATTERN,
}


def _requires_user(route: str, outcome: PermissionOutcome) -> bool:
    if (
        outcome.secret_dump
        or outcome.git_hold
        or outcome.shell_write_paths
        or outcome.unplaced_shell_writes
    ):
        return True
    for raw in outcome.required_permissions:
        permission = RequiredPermission.model_validate(raw)
        if (
            permission.secret
            or permission.scope == PermissionScope.OUTSIDE_DIRECTORY
            or permission.scope != _SCOPE_BY_TOOL[route]
        ):
            return True
    return False


async def evaluate(
    context: ApprovalContext,
    request: PermissionRequest,
    workspace: Path,
    grants: set[str],
) -> Evaluation:
    if request.tool_kind in context.disabled:
        return Evaluation("deny")
    decision, grant = await asyncio.to_thread(
        classify_with_grant,
        request,
        read_only=True,
        auto_approve=context.policy == ApprovalPolicyName.AUTO_APPROVE
        and context.allow_all_available,
        allowed_kinds=grants
        if context.allow_all_available
        else grants - {SESSION_ALLOW_ALL_KEY},
        workspace=workspace,
        sensitive_patterns=list(context.sensitive_patterns),
    )
    if decision == "deny":
        return Evaluation("deny")
    return await _host_decision(context, request, workspace, decision, grant)


async def _host_decision(
    context: ApprovalContext,
    request: PermissionRequest,
    workspace: Path,
    decision: Decision,
    grant: SessionGrant | None,
) -> Evaluation:
    calls = _calls(request)
    if len(calls) > _MAX_TARGETS:
        return Evaluation("deny")
    needs_user = False
    shell = None
    auto_approve = (
        context.policy == ApprovalPolicyName.AUTO_APPROVE
        and context.allow_all_available
    )
    try:
        if context.resolve:
            for route, args in calls:
                result = await context.resolve(route, args)
                if result.decision == "deny":
                    return Evaluation("deny")
                needs_user |= _requires_user(route, result)
                if (
                    request.tool_kind in {"read", "search"}
                    and route == "file_system.read_file"
                    and result.decision == "ask"
                    and not auto_approve
                ):
                    needs_user = True
                if route == "file_system.bash":
                    shell = result
    except Exception as exc:
        logger.warning("ACP host permission check failed (%s)", type(exc).__name__)
        return Evaluation("deny")
    if needs_user:
        return Evaluation("ask")
    if grant and shell and context.policy == ApprovalPolicyName.SMART_APPROVE:
        cwd = command_directory(request)
        if cwd is None or await asyncio.to_thread(
            _is_workspace_root_cwd, cwd, workspace
        ):
            return Evaluation("ask", grant, display_command(request.raw_input), shell)
    return Evaluation(decision, grant)


@dataclass(frozen=True, slots=True)
class SmartCheck:
    policy: ToolCallPolicy
    call: GatedCall
    decision: Decision


async def classify_inspection(
    context: ApprovalContext,
    evaluation: Evaluation,
    request: PermissionRequest,
    turn_id: str,
) -> SmartCheck | None:
    # Native web fetch is pinned to Ask under Smart Approve. Only a verified
    # shell inspection has both a classifier route and matching arguments.
    result = evaluation.outcome
    if not context.smart or not result or not evaluation.command:
        return None
    args: dict[str, JsonValue] = {"command": evaluation.command}
    if cwd := command_directory(request):
        args["cwd"] = cwd
    call = GatedCall(
        session_id=context.session_id,
        root_session_id=context.session_id,
        turn_id=turn_id,
        tool_call_id=f"acp-{uuid4().hex}",
        tool_name="bash",
        tool_id="file_system.bash",
        arguments=args,
        can_ask_user=True,
    )
    rules = RuleOutcome(
        allowed_by="rules" if result.allow_source == "rule" else None,
        shell_write_paths=(),
        unplaced_shell_writes=(),
        writable_roots=context.roots[0],
        project_roots=context.roots[1],
        shell_read_allowlisted=result.shell_read_allowlisted,
        powershell=result.powershell,
    )
    try:
        policy = context.smart()
        answer = await policy.decide(
            call, rules, ConversationFacts(context.task or None, (), delegated=True)
        )
    except Exception as exc:
        logger.warning("ACP Smart Approve unavailable (%s)", type(exc).__name__)
        return None
    match answer.decision:
        case Allow():
            return SmartCheck(policy, call, "allow")
        case Deny():
            return SmartCheck(policy, call, "deny")
        case _:
            return SmartCheck(policy, call, "ask")


async def settle(check: SmartCheck, *, approved: bool) -> None:
    await check.policy.settled(
        check.call,
        Settlement(
            decision="allowed" if approved else "denied",
            by="user" if check.decision == "ask" else "policy",
            grant="once" if approved else None,
        ),
    )
