from __future__ import annotations

from pathlib import Path
import sys

import pytest

from agere.app_server._skill_shadows import ShadowWarnings
from agere.core.skills.manager import SkillManager
from agere.core.trusted_folders import trusted_folders_manager
from tests.conftest import build_test_agere_config
from tests.skills.conftest import create_skill

pytestmark = [
    pytest.mark.timeout(60),
    pytest.mark.skipif(
        sys.platform == "win32", reason="shares the POSIX sandbox test fixtures"
    ),
]


def _write_skill(root: Path, name: str, description: str) -> None:
    skill = root / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nBody.\n",
        encoding="utf-8",
    )


def test_a_shadowed_skill_is_a_warning_once_per_process(
    tmp_working_directory: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    trusted_folders_manager.add_trusted(tmp_working_directory)
    skills_dir = tmp_path / "skills"
    create_skill(skills_dir, "deploy", "configured path")
    create_skill(tmp_working_directory / ".agere" / "skills", "deploy", "project file")
    config = build_test_agere_config(
        skill_paths=[skills_dir], experimental_enable_registry_skills=True
    )
    warnings = ShadowWarnings()

    with caplog.at_level("WARNING", logger="agere"):
        managers = [SkillManager(lambda: config) for _ in range(2)]
        assert not [r for r in caplog.records if "shadowed" in r.getMessage()]
        for manager in managers:
            warnings.warn(manager.shadowed)

    (record,) = [r for r in caplog.records if "shadowed" in r.getMessage()]
    assert str(skills_dir / "deploy" / "SKILL.md") in record.getMessage()
