"""A plugin agent that names an approved external execution adapter.

The agent document's ``[execution]`` binding is what the host turns into an
ACP child later: the document names an adapter from the approved table, never
a program of its own, and an unknown adapter or a conflicting binding disables
that agent with a diagnostic instead of falling back to a model.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError
import pytest

from agere.core.plugins import NativePluginResolver

_BINDING: dict[str, Any] = {
    "kind": "acp",
    "adapter": "agy",
    "command": "agy",
    "plan_mode": "plan",
    "purposes": ["plan", "review"],
}

_AGENT_DOCUMENT = """\
schema_version = 1
agent_type = "subagent"
display_name = "AGY"
description = "Plans from Agere's verified context, and reviews read-only"

[execution]
kind = "acp"
adapter = "agy"
command = "agy"
plan_mode = "plan"
purposes = ["plan", "review"]
"""


def _plugin(root: Path, name: str, agents: dict[str, str]) -> Path:
    """Mount a native plugin with the given ``ai.agere.app/agents`` documents."""
    plugin = root / "plugins" / name
    (plugin / "ai.agere.app" / "agents").mkdir(parents=True)
    manifest: dict[str, object] = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name,
        "version": "0.1.0",
        "description": f"{name} plugin.",
        "extensions": {
            "ai.agere.app": {"schemaVersion": 1, "displayName": name.upper()}
        },
    }
    (plugin / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    for stem, document in agents.items():
        (plugin / "ai.agere.app" / "agents" / f"{stem}.toml").write_text(
            document, encoding="utf-8"
        )
    return plugin


def _resolve(root: Path) -> Any:
    return NativePluginResolver(user_roots=[root / "plugins"]).resolve()


def test_an_agent_declares_an_execution_binding(tmp_path: Path) -> None:
    """*Prepare*: A plugin whose agent names the approved AGY adapter.
    *Do*: Resolve the plugin.
    *Assert*: The agent carries the adapter's program and fixed arguments, its
        entry word, its plan mode and its purposes, and no diagnostic.
    """
    _plugin(tmp_path, "agy", {"agy": _AGENT_DOCUMENT})

    resolution = _resolve(tmp_path)

    [agent] = resolution.agents
    assert agent.name == "agy:agy"
    assert agent.execution is not None
    assert agent.execution.kind == "acp"
    assert agent.execution.adapter == "agy"
    assert agent.execution.command == "agy"
    assert agent.execution.program == "agy"
    assert agent.execution.arguments == ("acp", "--sandbox", "--disable-telemetry")
    assert agent.execution.plan_mode == "plan"
    assert agent.execution.purposes == ("plan", "review")
    assert [issue.code for issue in resolution.issues if "agent" in issue.code] == []


@pytest.mark.parametrize(
    "document",
    [
        _AGENT_DOCUMENT.replace('plan_mode = "plan"', 'plan_mode = "auto"'),
        _AGENT_DOCUMENT.replace('plan_mode = "plan"', ""),
        _AGENT_DOCUMENT.replace('["plan", "review"]', '["review"]'),
    ],
)
def test_plugin_cannot_choose_a_more_permissive_mode(
    tmp_path: Path, document: str
) -> None:
    _plugin(tmp_path, "agy", {"agy": document})
    resolution = _resolve(tmp_path)
    assert not resolution.agents
    assert "plugin.agent.invalid_plan_mode" in {
        issue.code for issue in resolution.issues
    }


def test_an_agent_without_a_binding_keeps_its_model(tmp_path: Path) -> None:
    """*Prepare*: A plugin whose agent names no adapter.
    *Do*: Resolve the plugin.
    *Assert*: The agent has no execution binding and stays a model agent.
    """
    document = (
        'schema_version = 1\nagent_type = "subagent"\n'
        'description = "Reads files."\nactive_model = "small"\n'
    )
    _plugin(tmp_path, "reader", {"reader": document})

    resolution = _resolve(tmp_path)

    [agent] = resolution.agents
    assert agent.execution is None
    assert agent.profile.name == "reader:reader"


def test_an_unknown_adapter_disables_the_agent(tmp_path: Path) -> None:
    """*Prepare*: A plugin whose agent names an adapter the host does not know.
    *Do*: Resolve the plugin.
    *Assert*: The agent is left out and a diagnostic names the adapter.
    """
    document = _AGENT_DOCUMENT.replace('adapter = "agy"', 'adapter = "codex"')
    _plugin(tmp_path, "agy", {"agy": document})

    resolution = _resolve(tmp_path)

    assert resolution.agents == ()
    unknown = [
        issue for issue in resolution.issues if issue.code.endswith("unknown_adapter")
    ]
    assert [issue.message for issue in unknown] == [
        "Unknown execution adapter 'codex'; the agent is disabled"
    ]


def test_two_agents_cannot_share_an_entry_word(tmp_path: Path) -> None:
    """*Prepare*: One plugin whose two agents declare the same command.
    *Do*: Resolve the plugin.
    *Assert*: The first agent stays, the second is disabled with a diagnostic.
    """
    _plugin(tmp_path, "agy", {"agy": _AGENT_DOCUMENT, "plan": _AGENT_DOCUMENT})

    resolution = _resolve(tmp_path)

    assert [agent.name for agent in resolution.agents] == ["agy:agy"]
    duplicates = [
        issue for issue in resolution.issues if issue.code.endswith("duplicate_command")
    ]
    assert len(duplicates) == 1
    assert "'agy' is already declared" in duplicates[0].message


def test_a_binding_and_a_model_cannot_be_declared_together() -> None:
    """A document naming both an adapter and its own model is refused."""
    document = (
        'schema_version = 1\nagent_type = "subagent"\n'
        'description = "Plans."\nactive_model = "large"\n'
        '\n[execution]\nkind = "acp"\nadapter = "agy"\ncommand = "agy"\n'
    )
    import tomllib

    from agere.core.plugins._native import _PluginAgentDocument

    with pytest.raises(ValidationError, match="cannot also set active_model"):
        _PluginAgentDocument.model_validate(tomllib.loads(document))


def test_a_binding_names_a_command_word_not_a_command_line() -> None:
    """The entry word is a single word: no slash, no arguments, no spaces."""
    from agere.core.plugins._native import _PluginAgentDocument

    for command in ("/agy", "agy acp", "agy --flag", ""):
        with pytest.raises(ValidationError):
            _PluginAgentDocument.model_validate({
                "schema_version": 1,
                "agent_type": "subagent",
                "description": "Plans.",
                "execution": {"kind": "acp", "adapter": "agy", "command": command},
            })


def test_a_binding_rejects_duplicate_purposes() -> None:
    from agere.core.plugins._native import _PluginAgentDocument

    with pytest.raises(ValidationError, match="cannot contain duplicates"):
        _PluginAgentDocument.model_validate({
            "schema_version": 1,
            "agent_type": "subagent",
            "description": "Plans.",
            "execution": {
                "kind": "acp",
                "adapter": "agy",
                "command": "agy",
                "purposes": ["plan", "plan"],
            },
        })


def test_a_bound_agent_is_not_offered_to_the_model(tmp_path: Path) -> None:
    """*Prepare*: A plugin whose agent names an execution adapter.
    *Do*: Turn the plugin's agent definitions into the agent types a model sees.
    *Assert*: The bound agent is not among them, so no model delegates to it.
    """
    from agere.app_server._plugins import plugin_agent_sources

    _plugin(tmp_path, "agy", {"agy": _AGENT_DOCUMENT})

    resolution = _resolve(tmp_path)

    assert resolution.agents, "the agent did not resolve"
    assert plugin_agent_sources(resolution.agents) == []


def test_a_bound_child_projects_its_execution_kind(tmp_path: Path) -> None:
    """*Prepare*: A resolved plugin whose agent is bound to an adapter.
    *Do*: Ask how a child of that agent type runs, and how a model child does.
    *Assert*: The bound child reads as ``acp`` with the agent's display name;
        any other agent type reads as a model subagent.
    """
    from agere.app_server._plugin_commands import child_execution

    _plugin(tmp_path, "agy", {"agy": _AGENT_DOCUMENT})
    resolution = _resolve(tmp_path)
    assert child_execution(resolution.agents, "agy:agy") == ("acp", "AGY")
    assert child_execution(resolution.agents, "other") == (None, None)
    assert child_execution(resolution.agents, None) == (None, None)
