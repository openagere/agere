"""Native plugin command files and the published authoring example."""

from __future__ import annotations

import json
from pathlib import Path
import shutil

from pydantic import ValidationError
import pytest

from agere.core.plugins.commands import PluginCommand
from agere.core.plugins.inspection import inspect_plugin

_DOCS = Path(__file__).resolve().parents[3] / "docs/plugin-commands"
_EXAMPLE = _DOCS / "example/repo-kit"


def test_example_and_published_schema_match_the_loader(tmp_path: Path) -> None:
    assert (
        json.loads((_DOCS / "commands.schema.json").read_text(encoding="utf8"))
        == PluginCommand.model_json_schema()
    )
    root = shutil.copytree(_EXAMPLE, tmp_path / "repo-kit")
    before = inspect_plugin(root)
    assert before.valid and not before.diagnostics
    assert before.commands == ("review", "git", "git review", "git summary")
    path = root / "commands/review.json"
    data = json.loads(path.read_text(encoding="utf8"))
    data["action"]["text"] = "Review just the staged files"
    path.write_text(json.dumps(data), encoding="utf8")
    assert inspect_plugin(root).content_digest != before.content_digest


@pytest.mark.parametrize(
    "bad",
    [
        ["commands/../review.json"],
        ["commands/review.json", "commands/review.json"],
        ["commands/missing.json"],
        ["commands/git.json"] * 33,
        [{"path": ["review"], "skill": "review"}],
    ],
)
def test_invalid_declarations_do_not_disable_skills(
    tmp_path: Path, bad: list[object]
) -> None:
    root = shutil.copytree(_EXAMPLE, tmp_path / "repo-kit")
    path = root / "plugin.json"
    manifest = json.loads(path.read_text(encoding="utf8"))
    manifest["extensions"]["ai.agere.app"]["commands"] = bad
    path.write_text(json.dumps(manifest), encoding="utf8")
    info = inspect_plugin(root)
    assert info.valid and len(info.skills) == 2 and not info.commands
    assert any(
        d.code == "plugin.command.invalid" and not d.fatal for d in info.diagnostics
    )


@pytest.mark.parametrize(
    "invalid",
    [
        "{",
        " " * 65537,
        '{"name":"wrong","description":"x","action":{"type":"prompt","text":"ok"}}',
    ],
)
def test_bad_file_keeps_other_commands(tmp_path: Path, invalid: str) -> None:
    root = shutil.copytree(_EXAMPLE, tmp_path / "repo-kit")
    (root / "commands/git.json").write_text(invalid, encoding="utf8")
    info = inspect_plugin(root)
    assert info.commands == ("review",)
    assert any(d.code == "plugin.command.invalid" for d in info.diagnostics)


@pytest.mark.parametrize(
    "action",
    [
        {"type": "shell", "command": "echo test"},
        {"type": "workflow", "steps": []},
        {"type": "view", "title": "Test", "body": "\x1b[1m"},
        {"type": "skill", "name": "other:review"},
        {"type": "prompt", "text": "Review", "extra": 1},
    ],
)
def test_rejects_invalid_action(action: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PluginCommand.model_validate({
            "name": "report",
            "description": "Report",
            "action": action,
        })


def test_only_two_levels_with_unique_names() -> None:
    row = {
        "name": "review",
        "description": "Review",
        "action": {"type": "prompt", "text": "Review changes"},
    }
    for children in ([row, row], [{**row, "subcommands": [row]}], []):
        with pytest.raises(ValidationError):
            PluginCommand.model_validate({
                "name": "git",
                "description": "Repo",
                "subcommands": children,
            })


def test_command_symlink_loop_is_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = shutil.copytree(_EXAMPLE, tmp_path / "repo-kit")
    original = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if strict and self == root / "commands/git.json":
            raise RuntimeError("Symlink loop")
        return original(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    info = inspect_plugin(root)
    assert info.valid and len(info.skills) == 2 and info.commands == ("review",)
    assert any(
        d.code == "plugin.command.invalid" and not d.fatal for d in info.diagnostics
    )


def test_inspection_hashes_invalid_command_content(tmp_path: Path) -> None:
    root = shutil.copytree(_EXAMPLE, tmp_path / "repo-kit")
    path = root / "commands/review.json"
    path.write_text("{", encoding="utf8")
    before = inspect_plugin(root)
    path.write_text("[]", encoding="utf8")
    after = inspect_plugin(root)
    assert before.valid and after.valid and before.commands == after.commands
    assert before.content_digest != after.content_digest


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_fixed_tool_arguments_reject_nested_nonfinite_numbers(number: str) -> None:
    data = '{"name":"report","description":"Report","action":{"type":"workflow","steps":[{"type":"tool","server":"kit","tool":"run","arguments":{"rows":[{"amount":NUMBER}]}}]}}'
    with pytest.raises(ValidationError):
        PluginCommand.model_validate_json(data.replace("NUMBER", number))
