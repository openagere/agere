"""The native tools a child Turn offers its ACP agent, as an MCP catalogue.

The catalogue is built from the same definitions the Session gives its model,
so the agent is offered the same names, descriptions and input schemas. A plan
child reaches read-only tools only: writing, editing, the shell, delegation
and anything that leaves the machine are left out with a recorded reason. Two
tools that would share one MCP name is an error, never a silent overwrite.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from agere_local_harness.session_api.app_server.session.models import ToolDefinition

MAX_QUERY = 128
MAX_MATCHES = 20
PLAN_ALLOWED_TOOLS = frozenset({"read_file", "file_system.read_file"})
"""The native tools a planning child may reach: reading, nothing else."""


class McpCatalogError(ValueError):
    """A catalogue the host will not publish."""


@dataclass(frozen=True, slots=True)
class McpToolSpec:
    """One native tool as the ACP agent sees it."""

    name: str
    """The MCP tool name: stable, and the one the host maps back."""
    native_name: str
    """The name the Session's own model knows the tool by."""
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    literal_search: bool = False


@dataclass(frozen=True, slots=True)
class CatalogExclusion:
    """A tool left out of the catalogue, and why."""

    native_name: str
    reason: str


@dataclass(frozen=True, slots=True)
class McpCatalog:
    """What one child Turn's MCP endpoint publishes."""

    tools: tuple[McpToolSpec, ...]
    excluded: tuple[CatalogExclusion, ...]

    def by_name(self) -> dict[str, McpToolSpec]:
        return {tool.name: tool for tool in self.tools}


def native_name_of(definition: ToolDefinition) -> str:
    """The name the Session's own model calls ``definition`` by."""
    if definition.namespace:
        return f"{definition.namespace}.{definition.name}"
    return definition.name


def mcp_name_of(definition: ToolDefinition) -> str:
    """The MCP tool name for ``definition``: its namespace, then its name."""
    if definition.namespace:
        return f"{definition.namespace}__{definition.name}"
    return definition.name


def build_catalog(
    definitions: Sequence[ToolDefinition],
    *,
    plan: bool,
    allowed_paths: tuple[str, ...] | None = None,
) -> McpCatalog:
    """The tools one child Turn publishes, and the ones it leaves out."""
    tools: list[McpToolSpec] = []
    excluded: list[CatalogExclusion] = []
    seen: dict[str, str] = {}
    for definition in sorted(definitions, key=native_name_of):
        native = native_name_of(definition)
        if definition.required_session_input_ids:
            excluded.append(
                CatalogExclusion(native, "needs an input only the root Session has")
            )
            continue
        if plan and native not in PLAN_ALLOWED_TOOLS:
            excluded.append(CatalogExclusion(native, "a planning child is read-only"))
            continue
        name = mcp_name_of(definition)
        owner = seen.get(name)
        if owner is not None:
            raise McpCatalogError(
                f"Tools {owner!r} and {native!r} would share the MCP name {name!r}"
            )
        seen[name] = native
        schema = dict(definition.input_schema or {})
        if plan and allowed_paths is not None and native in PLAN_ALLOWED_TOOLS:
            schema = {
                "type": "object",
                "properties": {"path": {"type": "string", "enum": list(allowed_paths)}},
                "required": ["path"],
                "additionalProperties": False,
            }
        tools.append(
            McpToolSpec(
                name=name,
                native_name=native,
                description=definition.description,
                input_schema=schema,
                output_schema=(
                    dict(definition.output_schema)
                    if definition.output_schema is not None
                    else None
                ),
            )
        )
    if plan and allowed_paths and tools:
        # A projection of the same scoped native read, never a shell or a
        # workspace-wide grep. Only the adapter-facing schema adds a query.
        read = tools[0]
        tools.append(
            McpToolSpec(
                name="search_file",
                native_name=read.native_name,
                description=f"Find a literal, case-sensitive string in one approved file. Returns up to {MAX_MATCHES} numbered lines.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": read.input_schema["properties"]["path"],
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_QUERY,
                        },
                    },
                    "required": ["path", "query"],
                    "additionalProperties": False,
                },
                output_schema=None,
                literal_search=True,
            )
        )
    return McpCatalog(tools=tuple(tools), excluded=tuple(excluded))


__all__ = [
    "PLAN_ALLOWED_TOOLS",
    "CatalogExclusion",
    "McpCatalog",
    "McpCatalogError",
    "McpToolSpec",
    "build_catalog",
    "mcp_name_of",
    "native_name_of",
]
