"""External execution adapters a plugin agent may bind to.

An agent document's ``[execution]`` names one of the adapters approved here,
never a program of its own: the host resolves the adapter to the program and
fixed arguments it is approved to start, so a workspace file cannot choose an
arbitrary command, environment or permission. A new adapter is a new
descriptor here and a plugin that names it, not new dispatch logic.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

ExecutionKind = Literal["acp"]
"""How a bound agent is executed. Only an ACP client is defined so far."""


@dataclass(frozen=True, slots=True)
class ExecutionAdapter:
    """One approved adapter: the program and fixed arguments it starts."""

    name: str
    program: str
    arguments: tuple[str, ...]
    plan_mode: str


APPROVED_EXECUTION_ADAPTERS: Mapping[str, ExecutionAdapter] = MappingProxyType({
    "agy": ExecutionAdapter(
        name="agy",
        program="agy",
        arguments=("acp", "--sandbox", "--disable-telemetry"),
        plan_mode="plan",
    )
})
"""The adapters a plugin agent may name, by the name its document uses."""


@dataclass(frozen=True, slots=True)
class PluginAgentExecution:
    """A plugin agent's execution binding, as the host resolved it."""

    kind: ExecutionKind
    adapter: str
    command: str
    """The user's entry word, without its slash."""
    program: str
    """The program the host starts for this adapter."""
    arguments: tuple[str, ...]
    """The fixed arguments the host passes after ``program``."""
    plan_mode: str | None
    """The adapter's read-only mode a planning Turn is held in, when it has one."""
    purposes: tuple[str, ...]
    """What the binding is for: ``plan`` and/or ``review``."""


__all__ = [
    "APPROVED_EXECUTION_ADAPTERS",
    "ExecutionAdapter",
    "ExecutionKind",
    "PluginAgentExecution",
]
