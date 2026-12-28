"""Ephemeral activity for one child turn. No adapter text enters the status line."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from agere.app_server._acp_children._acp_client import AcpUpdate
from agere.app_server.models import ChildProgress

type PublishProgress = Callable[[str, str, ChildProgress | None], Awaitable[None]]
_MAX_TOOLS = 256


@dataclass(slots=True)
class TurnProgress:
    child_id: str
    turn_id: str
    publish: PublishProgress
    _tools: dict[str, str] = field(default_factory=dict, init=False)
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
            if self._tools.get(key) in {"failed", "completed"}:
                return
            self._tools[key] = item.status or self._tools.get(key, "pending")
        else:
            return
        progress = ChildProgress(
            completed_steps=self._completed,
            total_steps=self._steps,
            running_tools=sum(
                status in {"pending", "in_progress"} for status in self._tools.values()
            ),
            failed_tools=sum(status == "failed" for status in self._tools.values()),
        )
        if progress != self._last:
            await self.publish(self.child_id, self.turn_id, progress)
            self._last = progress

    async def clear(self) -> None:
        if self._last is not None:
            await self.publish(self.child_id, self.turn_id, None)
