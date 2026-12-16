from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agere.core.skills.manager import SkillManager
    from agere.core.skills.models import SkillConfigIssue, SkillInfo, SkillMetadata
    from agere.core.skills.parser import SkillParseError

__all__ = [
    "SkillConfigIssue",
    "SkillInfo",
    "SkillManager",
    "SkillMetadata",
    "SkillParseError",
]

_MAPPING: dict[str, tuple[str, str]] = {
    "SkillManager": ("agere.core.skills.manager", "SkillManager"),
    "SkillConfigIssue": ("agere.core.skills.models", "SkillConfigIssue"),
    "SkillInfo": ("agere.core.skills.models", "SkillInfo"),
    "SkillMetadata": ("agere.core.skills.models", "SkillMetadata"),
    "SkillParseError": ("agere.core.skills.parser", "SkillParseError"),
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
