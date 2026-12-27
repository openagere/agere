"""Declarative actions in a native plugin's commands/*.json files."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

type CommandName = Annotated[
    str, Field(max_length=32, pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
]
type Label = Annotated[
    str,
    Field(
        min_length=1,
        max_length=120,
        pattern=r"^[^\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]+$",
    ),
]
type Body = Annotated[
    str,
    Field(
        min_length=1,
        max_length=8192,
        pattern=r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+$",
    ),
]


class _Definition(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )


class PromptAction(_Definition):
    type: Literal["prompt"]
    text: Body


class SkillAction(_Definition):
    type: Literal["skill"]
    name: str = Field(max_length=64, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")


class ViewAction(_Definition):
    type: Literal["view"]
    title: Label
    body: Body


def _finite_arguments(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    # JsonValue's recursive validator accepts non-finite floats, even with allow_inf_nan=False.
    pending = list(arguments.values())
    while pending:
        value = pending.pop()
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("Tool arguments must contain only finite numbers")
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return arguments


CommandArguments = Annotated[dict[str, JsonValue], AfterValidator(_finite_arguments)]


class ToolAction(_Definition):
    type: Literal["tool"]
    server: Label
    tool: Label
    arguments: CommandArguments = Field(default_factory=dict)


class WorkflowAction(_Definition):
    type: Literal["workflow"]
    steps: list[ToolAction] = Field(min_length=1, max_length=8)


type CommandAction = Annotated[
    PromptAction | SkillAction | ViewAction | ToolAction | WorkflowAction,
    Field(discriminator="type"),
]


class _Entry(_Definition):
    name: CommandName
    description: Label
    argument_hint: Label | None = Field(
        default=None, alias="argumentHint", max_length=64
    )
    required: bool = False

    @field_validator("description", "argument_hint")
    @classmethod
    def visible(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Expected visible text")
        return value


class Subcommand(_Entry):
    action: CommandAction

    @model_validator(mode="after")
    def check_arguments(self) -> Subcommand:
        _check_arguments(self, self.action)
        return self


class PluginCommand(_Entry):
    action: CommandAction | None = None
    subcommands: list[Subcommand] = Field(default_factory=list, max_length=31)

    @property
    def paths(self) -> tuple[str, ...]:
        """Declared paths, including groups, before session visibility filtering."""
        return (self.name, *(f"{self.name} {sub.name}" for sub in self.subcommands))

    @field_validator("subcommands")
    @classmethod
    def unique_names(cls, children: list[Subcommand]) -> list[Subcommand]:
        if len({child.name for child in children}) != len(children):
            raise ValueError("Duplicate subcommand")
        return children

    @model_validator(mode="after")
    def require_action_or_children(self) -> PluginCommand:
        if self.action is None and not self.subcommands:
            raise ValueError("A command needs an action or subcommands")
        _check_arguments(self, self.action)
        return self


def _check_arguments(entry: _Entry, action: CommandAction | None) -> None:
    if (entry.required or entry.argument_hint) and (
        action is None or isinstance(action, ViewAction | WorkflowAction)
    ):
        raise ValueError("This command cannot accept arguments")
