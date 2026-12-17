from __future__ import annotations

from pathlib import Path

import pytest

from agere.core.paths._local_config_files import LocalConfigDirs, find_local_config_dirs


class TestSubdirs:
    def test_finds_config_at_root(self, tmp_path: Path) -> None:
        (tmp_path / ".agere" / "tools").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agere" / "tools" in result.tools

    def test_does_not_descend_into_subdirectories(self, tmp_path: Path) -> None:
        (tmp_path / "sub" / ".agere" / "tools").mkdir(parents=True)
        (tmp_path / "a" / "b" / ".agere" / "skills").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert result.tools == ()
        assert result.skills == ()
        assert result.agents == ()
        assert result.config_dirs == ()

    def test_finds_agents_skills_at_root(self, tmp_path: Path) -> None:
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agents" / "skills" in result.skills

    def test_finds_all_config_types_at_root(self, tmp_path: Path) -> None:
        (tmp_path / ".agere" / "tools").mkdir(parents=True)
        (tmp_path / ".agere" / "skills").mkdir(parents=True)
        (tmp_path / ".agere" / "agents").mkdir(parents=True)
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        resolved = tmp_path.resolve()
        assert resolved / ".agere" / "tools" in result.tools
        assert resolved / ".agere" / "skills" in result.skills
        assert resolved / ".agere" / "agents" in result.agents
        assert resolved / ".agents" / "skills" in result.skills


class TestConfigDirs:
    def test_finds_agere_with_tools(self, tmp_path: Path) -> None:
        (tmp_path / ".agere" / "tools").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agere" in result.config_dirs

    def test_finds_agere_with_skills(self, tmp_path: Path) -> None:
        (tmp_path / ".agere" / "skills").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agere" in result.config_dirs

    def test_finds_agents_with_skills(self, tmp_path: Path) -> None:
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agents" in result.config_dirs

    def test_ignores_empty_agere_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".agere").mkdir()
        result = find_local_config_dirs(tmp_path)
        assert result.config_dirs == ()

    def test_ignores_empty_agents_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".agents").mkdir()
        result = find_local_config_dirs(tmp_path)
        assert result.config_dirs == ()

    def test_returns_empty_when_empty(self, tmp_path: Path) -> None:
        result = find_local_config_dirs(tmp_path)
        assert result.config_dirs == ()

    def test_finds_agere_with_prompts(self, tmp_path: Path) -> None:
        (tmp_path / ".agere" / "prompts").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agere" in result.config_dirs

    def test_finds_agere_with_config_toml(self, tmp_path: Path) -> None:
        (tmp_path / ".agere").mkdir()
        (tmp_path / ".agere" / "config.toml").write_text("")
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agere" in result.config_dirs

    @pytest.mark.parametrize("filename", ["hooks.toml", "skills.toml"])
    def test_finds_agere_with_trust_gated_file(
        self, tmp_path: Path, filename: str
    ) -> None:
        (tmp_path / ".agere").mkdir()
        (tmp_path / ".agere" / filename).write_text("")
        result = find_local_config_dirs(tmp_path)
        assert tmp_path.resolve() / ".agere" in result.config_dirs

    def test_finds_agere_and_agents_at_same_root(self, tmp_path: Path) -> None:
        (tmp_path / ".agere" / "skills").mkdir(parents=True)
        (tmp_path / ".agents" / "skills").mkdir(parents=True)
        result = find_local_config_dirs(tmp_path)
        resolved = tmp_path.resolve()
        assert resolved / ".agere" in result.config_dirs
        assert resolved / ".agents" in result.config_dirs

    def test_unreadable_config_dirs_do_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_is_dir(self: Path) -> bool:
            raise PermissionError(13, "Permission denied")

        def fake_is_file(self: Path) -> bool:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "is_dir", fake_is_dir)
        monkeypatch.setattr(Path, "is_file", fake_is_file)

        result = find_local_config_dirs(tmp_path)
        assert result == LocalConfigDirs()


class TestLocalConfigDirsOr:
    def test_or_concatenates_each_field(self) -> None:
        a = LocalConfigDirs(
            config_dirs=(Path("/a/.agere"),),
            tools=(Path("/a/.agere/tools"),),
            skills=(Path("/a/.agere/skills"),),
            agents=(Path("/a/.agere/agents"),),
        )
        b = LocalConfigDirs(
            config_dirs=(Path("/b/.agere"),),
            tools=(Path("/b/.agere/tools"),),
            skills=(Path("/b/.agere/skills"),),
            agents=(Path("/b/.agere/agents"),),
        )
        # ``|`` resolves each path, which gives a drive letter on Windows.
        merged = a | b
        assert merged.config_dirs == (
            Path("/a/.agere").resolve(),
            Path("/b/.agere").resolve(),
        )
        assert merged.tools == (
            Path("/a/.agere/tools").resolve(),
            Path("/b/.agere/tools").resolve(),
        )
        assert merged.skills == (
            Path("/a/.agere/skills").resolve(),
            Path("/b/.agere/skills").resolve(),
        )
        assert merged.agents == (
            Path("/a/.agere/agents").resolve(),
            Path("/b/.agere/agents").resolve(),
        )

    def test_or_with_empty_is_identity(self) -> None:
        a = LocalConfigDirs(tools=(Path("/a/.agere/tools").resolve(),))
        assert (a | LocalConfigDirs()) == a
        assert (LocalConfigDirs() | a) == a
