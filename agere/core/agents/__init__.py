from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agere.core.agents.manager import AgentManager
    from agere.core.agents.models import (
        ACCEPT_EDITS,
        ASK,
        AUTO_APPROVE,
        BUILTIN_AGENTS,
        EXPLORE,
        SMART_APPROVE,
        AgentProfile,
        AgentSafety,
        AgentType,
        BuiltinAgentName,
    )

__all__ = [
    "ACCEPT_EDITS",
    "ASK",
    "AUTO_APPROVE",
    "BUILTIN_AGENTS",
    "EXPLORE",
    "SMART_APPROVE",
    "AgentManager",
    "AgentProfile",
    "AgentSafety",
    "AgentType",
    "BuiltinAgentName",
]

_MAPPING: dict[str, tuple[str, str]] = {
    "AgentManager": ("agere.core.agents.manager", "AgentManager"),
    "ACCEPT_EDITS": ("agere.core.agents.models", "ACCEPT_EDITS"),
    "ASK": ("agere.core.agents.models", "ASK"),
    "AUTO_APPROVE": ("agere.core.agents.models", "AUTO_APPROVE"),
    "BUILTIN_AGENTS": ("agere.core.agents.models", "BUILTIN_AGENTS"),
    "EXPLORE": ("agere.core.agents.models", "EXPLORE"),
    "SMART_APPROVE": ("agere.core.agents.models", "SMART_APPROVE"),
    "AgentProfile": ("agere.core.agents.models", "AgentProfile"),
    "AgentSafety": ("agere.core.agents.models", "AgentSafety"),
    "AgentType": ("agere.core.agents.models", "AgentType"),
    "BuiltinAgentName": ("agere.core.agents.models", "BuiltinAgentName"),
}


def __getattr__(name: str) -> object:
    if name in _MAPPING:
        import importlib

        module_name, attr_name = _MAPPING[name]
        module = importlib.import_module(module_name)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
