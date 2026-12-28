"""Ephemeral activity for one child turn. No adapter text enters the status line."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from agere.app_server._acp_children._acp_client import AcpUpdate
from agere.app_server.models import ChildProgress, ChildToolActivity

type PublishProgress = Callable[[str, str, ChildProgress | None], Awaitable[None]]
_MAX_TOOLS = 256


@dataclass(slots=True)
class TurnProgress:
    child_id: str
    turn_id: str
    publish: PublishProgress
    _tools: dict[str, ChildToolActivity] = field(default_factory=dict, init=False)
    _steps: int = 0
    _completed: int = 0
    _last: ChildProgress | None = None

    async def update(self, item: AcpUpdate) -> None:
        if item.kind == "plan":
            self._steps = len(item.plan)
            self._completed = item.completed_steps
        elif item.kind == "tool" and item.tool_call_id:
            key = item.tool_call_id
            if key not in self._tools and len(self._tools) >= _MAX_TOOLS:
                raise ValueError("Adapter tool activity limit reached")
            previous = self._tools.get(key)
            if previous and previous.status in {"failed", "completed"}:
                return
            # Keep stable numbers but show the three most recently active calls.
            self._tools.pop(key, None)
            self._tools[key] = ChildToolActivity(
                number=previous.number if previous else len(self._tools) + 1,
                kind=item.tool_kind or (previous.kind if previous else "other"),
                status=item.status or (previous.status if previous else "pending"),
            )
        else:
            return
        progress = ChildProgress(
            tools=list(self._tools.values())[-3:],
            completed_steps=self._completed,
            total_steps=self._steps,
            running_tools=sum(
                tool.status in {"pending", "in_progress"}
                for tool in self._tools.values()
            ),
            failed_tools=sum(tool.status == "failed" for tool in self._tools.values()),
        )
        if progress != self._last:
            await self.publish(self.child_id, self.turn_id, progress)
            self._last = progress

    async def clear(self) -> None:
        if self._last is not None:
            await self.publish(self.child_id, self.turn_id, None)
