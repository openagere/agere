"""One approved handoff, from native evidence to the committed child result."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import json
from pathlib import Path
import secrets
from typing import Any

from agere.app_server._acp_children._acp_client import AcpLaunch, OnPermission
from agere.app_server._acp_children._brief import BriefDraft, VerifiedBrief
from agere.app_server._acp_children._child_run import (
    ChildTurnResult,
    SessionApiChildTurn,
    SessionApiRequest,
    run_acp_child,
)
from agere.app_server._acp_children._dispatch import (
    AcpDispatch,
    AskUser,
    DispatchResult,
)
from agere.app_server._acp_children._evidence import (
    TurnEvidence,
    content_digest,
    current_version,
    read_content,
)
from agere.app_server._acp_children._mcp_binding import (
    McpBinding,
    McpEndpoint,
    McpRefused,
    child_turn_call,
)
from agere.app_server._acp_children._mcp_catalog import build_catalog
from agere.app_server._acp_children._progress import PublishProgress, TurnProgress
from agere_local_harness.session_api.app_server.session.models import ToolDefinition


@dataclass(frozen=True, slots=True)
class ChildTarget:
    request: SessionApiRequest
    parent_id: str
    agent_name: str
    agent_type: str | None = None
    publish_progress: PublishProgress | None = None
    current: Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class ApprovedChild:
    session_id: str
    api: SessionApiChildTurn
    definitions: list[ToolDefinition]


@dataclass(frozen=True, slots=True)
class Delegation:
    dispatch: DispatchResult
    result: ChildTurnResult | None


@asynccontextmanager
async def _bind_tools(
    launch: AcpLaunch,
    workspace: Path,
    child: ApprovedChild,
    brief: VerifiedBrief,
    turn_id: str,
    current: Callable[[], bool] | None,
    stopped: asyncio.Event,
) -> AsyncIterator[AcpLaunch]:
    if not brief.allowed_followup:
        yield launch
        return
    from agere.app_server._acp_children._mcp_server import serve_tools

    versions = {fact.evidence.path: fact.evidence.version for fact in brief.facts}
    native = child_turn_call(child.api, turn_id)

    async def read(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        path = arguments.get("path")
        if (
            set(arguments) != {"path"}
            or not isinstance(path, str)
            or path not in brief.allowed_followup
        ):
            raise McpRefused("Outside approved scope")
        version = versions.get(path)
        if (
            not version
            or await asyncio.to_thread(current_version, workspace, path) != version
        ):
            raise McpRefused("File changed")
        result = await native(name.removeprefix("file_system."), arguments)
        if result["isError"]:
            raise McpRefused("Read failed")
        text = read_content(json.loads(result["content"]))
        if (
            text is None
            or content_digest(text.encode()) != version
            or await asyncio.to_thread(current_version, workspace, path) != version
        ):
            raise McpRefused("Unexpected file content")
        return {"content": text, "isError": False}

    catalog = build_catalog(
        child.definitions, plan=True, allowed_paths=brief.allowed_followup
    )
    if not catalog.tools:
        raise McpRefused("No native read tool available")
    binding = McpBinding(
        token=secrets.token_urlsafe(32),
        session_id=child.session_id,
        turn_id=turn_id,
        catalog=catalog,
        plan=True,
    )
    active = asyncio.Event()

    def can_call() -> bool:
        return (
            active.is_set() and not stopped.is_set() and (current is None or current())
        )

    async with serve_tools(McpEndpoint(binding, read, can_call)) as server:
        yield replace(launch, mcp_servers=(server,), prompt_active=active)


@asynccontextmanager
async def _watch_child(
    target: ChildTarget, child_id: str, turn_id: str, cancel: asyncio.Event | None
) -> AsyncIterator[asyncio.Event]:
    """Propagate a native child interrupt even while the adapter is silent."""
    from agere_local_harness.session_api.app_server.session.procedures import (
        ExternalTurnResultParams,
        ExternalTurnResultResponse,
    )

    stopped = asyncio.Event()

    async def observe() -> None:
        try:
            terminal = await target.request(
                "app_server/session/external/result",
                ExternalTurnResultParams(session_id=child_id, turn_id=turn_id),
                ExternalTurnResultResponse,
            )
            if terminal.status != "completed":
                stopped.set()
        except Exception:
            stopped.set()

    async def relay(event: asyncio.Event) -> None:
        await event.wait()
        stopped.set()

    tasks = [asyncio.create_task(observe())]
    if cancel is not None:
        tasks.append(asyncio.create_task(relay(cancel)))
    try:
        yield stopped
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def delegate(
    *,
    launch: AcpLaunch,
    workspace: Path,
    draft: BriefDraft,
    evidence: TurnEvidence,
    target: ChildTarget,
    ask_user: AskUser,
    on_permission: OnPermission,
    plan_mode: str,
    cancel: asyncio.Event | None = None,
) -> Delegation:
    """The launcher is host-approved. A plugin cannot supply a workspace or credentials."""
    if not plan_mode or launch.mcp_servers:
        raise ValueError("A read-only mode and host-owned tool bindings are required")
    result = None

    async def start(message: str, brief: VerifiedBrief) -> str:
        nonlocal result
        if cancel and cancel.is_set():
            raise asyncio.CancelledError
        from agere_local_harness.session_api.app_server.session.procedures import (
            ExternalChildCreateParams,
            ExternalChildCreateResponse,
        )

        admitted = await target.request(
            "app_server/session/external/create",
            ExternalChildCreateParams(
                session_id=target.parent_id,
                agent_name=target.agent_name,
                agent_type=target.agent_type,
                execution_kind="acp",
                provider_label=launch.provider,
                purpose=brief.purpose,
                message=message,
            ),
            ExternalChildCreateResponse,
        )
        child = ApprovedChild(
            admitted.child_session_id,
            SessionApiChildTurn(target.request, admitted.child_session_id),
            admitted.native_tools,
        )
        progress = (
            TurnProgress(child.session_id, admitted.turn_id, target.publish_progress)
            if target.publish_progress
            else None
        )
        try:
            async with _watch_child(
                target, child.session_id, admitted.turn_id, cancel
            ) as stopped:
                result = await run_acp_child(
                    child.api,
                    launch,
                    on_activity=progress.update if progress else None,
                    admitted_turn_id=admitted.turn_id,
                    message=message,
                    plan_mode=plan_mode,
                    on_permission=on_permission,
                    cancel=stopped,
                    bind_tools=lambda turn_id: _bind_tools(
                        launch,
                        workspace,
                        child,
                        brief,
                        turn_id,
                        target.current,
                        stopped,
                    ),
                )
        finally:
            if progress:
                await progress.clear()
        return child.session_id

    dispatch = AcpDispatch(workspace=workspace, start_child=start, ask_user=ask_user)
    decision = await dispatch.dispatch(
        provider=launch.provider, draft=draft, evidence=evidence
    )
    return Delegation(decision, result)
