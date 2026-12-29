"""Direct-workspace ACP child delegation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from agere.app_server._acp_children._acp_client import (
    AcpLaunch,
    AcpUpdate,
    OnPermission,
)
from agere.app_server._acp_children._child_run import (
    ChildTurnResult,
    SessionApiChildTurn,
    SessionApiRequest,
    run_acp_child,
)
from agere.app_server._acp_children._progress import (
    ChildActivityFeed,
    PublishActivity,
    PublishProgress,
    TurnProgress,
)


@dataclass(frozen=True, slots=True)
class ChildTarget:
    request: SessionApiRequest
    parent_id: str
    agent_name: str
    agent_type: str | None = None
    publish_progress: PublishProgress | None = None
    publish_activity: PublishActivity | None = None
    current: Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class DirectDelegation:
    child_id: str
    result: ChildTurnResult


@asynccontextmanager
async def _watch_child(
    target: ChildTarget, child_id: str, turn_id: str, cancel: asyncio.Event | None
) -> AsyncIterator[asyncio.Event]:
    stopped = asyncio.Event()
    if cancel and cancel.is_set():
        stopped.set()
    api = SessionApiChildTurn(target.request, child_id)

    async def watch() -> None:
        while not stopped.is_set():
            if cancel and cancel.is_set():
                stopped.set()
                return
            if target.current and not target.current():
                stopped.set()
                return
            try:
                if await api.ended(turn_id):
                    stopped.set()
                    return
            except Exception:
                stopped.set()
                return
            await asyncio.sleep(0.25)

    watcher = asyncio.create_task(watch())
    try:
        yield stopped
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def run_direct_child(
    *,
    launch: AcpLaunch,
    message: str,
    purpose: str,
    target: ChildTarget,
    on_permission: OnPermission,
    plan_mode: str,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    on_started: Callable[[str], Awaitable[None]] | None = None,
    on_tool_activity: Callable[[str], Awaitable[None]] | None = None,
    cancel: asyncio.Event | None = None,
) -> DirectDelegation:
    """Run an ACP child directly against the workspace in read-only mode."""
    if not plan_mode:
        raise ValueError("A read-only mode is required")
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
            purpose=purpose,
            message=message,
        ),
        ExternalChildCreateResponse,
    )
    child_id = admitted.child_session_id
    api = SessionApiChildTurn(target.request, child_id)
    if on_started is not None:
        await on_started(child_id)
    progress = (
        TurnProgress(child_id, admitted.turn_id, target.publish_progress)
        if target.publish_progress
        else None
    )
    activity = (
        ChildActivityFeed(child_id, admitted.turn_id, target.publish_activity)
        if target.publish_activity
        else None
    )

    async def handle_activity(item: AcpUpdate) -> None:
        if progress is not None:
            await progress.update(item)
        if activity is not None:
            await activity.update(item)
        if (
            on_tool_activity is not None
            and item.kind == "tool"
            and item.title.strip()
            and item.status in {None, "pending", "in_progress"}
        ):
            await on_tool_activity(item.title.strip())

    async def handle_text(chunk: str) -> None:
        if activity is not None:
            await activity.append_text(chunk)
        if on_text is not None:
            await on_text(chunk)

    result: ChildTurnResult | None = None
    try:
        async with _watch_child(target, child_id, admitted.turn_id, cancel) as stopped:
            result = await run_acp_child(
                api,
                launch,
                on_activity=handle_activity
                if (progress or activity or on_tool_activity)
                else None,
                on_text=handle_text if (activity or on_text) else None,
                admitted_turn_id=admitted.turn_id,
                message=message,
                plan_mode=plan_mode,
                on_permission=on_permission,
                cancel=stopped,
            )
    finally:
        if activity is not None:
            final_status = result.status if result is not None else "cancelled"
            await activity.finish(
                committed=(final_status == "completed"), status=final_status
            )
        if progress is not None:
            await progress.clear()
    assert result is not None
    return DirectDelegation(child_id=child_id, result=result)


__all__ = ["ChildTarget", "DirectDelegation", "run_direct_child"]
