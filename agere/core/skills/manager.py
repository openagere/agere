from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
import threading
from types import MappingProxyType
from typing import TYPE_CHECKING

from cachetools import LRUCache

from agere.core.config.harness_files import (
    HarnessFilesManager,
    get_harness_files_manager,
)
from agere.core.skills.models import (
    InstalledSkill,
    RegistryRef,
    SkillConfigIssue,
    SkillInfo,
    SkillMetadata,
    SkillScope,
    SkillSource,
)
from agere.core.skills.parser import (
    SkillParseError,
    load_openai_skill_metadata,
    openai_skill_metadata_path,
    parse_skill_markdown,
)
from agere.core.utils import name_matches
from agere.observability.logging import logger
from agere.utils.io import read_safe

if TYPE_CHECKING:
    from agere.core.config import AgereConfigSchema


@dataclass(frozen=True, slots=True)
class _ParsedSkillFile:
    metadata: SkillMetadata
    prompt: str
    openai_allows_implicit_invocation: bool
    issues: tuple[SkillConfigIssue, ...]
    # Kept with the file's stamp: repointing a link changes the inode it stats.
    skill_dir: Path
    had_io_error: bool = False


type _FileStamp = tuple[int, int, int] | None

# Every derivation of every session in the process re-discovers skills, and
# parsing frontmatter dominates that cost. Keyed by path and invalidated by the
# stat of both files a parse reads, so an edited skill is re-parsed on the next
# discovery. Bounded because each worktree brings its own project skill paths.
_parsed_skill_files: LRUCache[
    Path, tuple[tuple[_FileStamp, _FileStamp], _ParsedSkillFile]
] = LRUCache(maxsize=1024)
_interned_skill_prompts: LRUCache[str, str] = LRUCache(maxsize=1024)
_parsed_skill_files_lock = threading.Lock()


def intern_skill_prompt(text: str) -> str:
    with _parsed_skill_files_lock:
        existing = _interned_skill_prompts.get(text)
        if existing is not None:
            return existing
        _interned_skill_prompts[text] = text
        return text


def _file_stamp(path: Path) -> _FileStamp:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def _parse_skill_file(skill_path: Path) -> _ParsedSkillFile:
    stamp = (
        _file_stamp(skill_path),
        _file_stamp(openai_skill_metadata_path(skill_path)),
    )
    with _parsed_skill_files_lock:
        cached = _parsed_skill_files.get(skill_path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    parsed = _read_skill_file(skill_path)
    if not parsed.had_io_error:
        with _parsed_skill_files_lock:
            _parsed_skill_files[skill_path] = (stamp, parsed)
    return parsed


def _read_skill_file(skill_path: Path) -> _ParsedSkillFile:
    try:
        content = read_safe(skill_path).text
    except OSError as e:
        raise SkillParseError(f"Cannot read file: {e}") from e

    frontmatter, body = parse_skill_markdown(content)
    metadata = SkillMetadata.model_validate(frontmatter)

    issues: tuple[SkillConfigIssue, ...] = ()
    had_io_error = False
    try:
        openai_metadata = load_openai_skill_metadata(skill_path)
    except SkillParseError as e:
        if isinstance(e.__cause__, OSError):
            had_io_error = True
        metadata_path = openai_skill_metadata_path(skill_path)
        logger.warning("Failed to parse skill metadata at %s: %s", metadata_path, e)
        allows_implicit_invocation = False
        issues = (
            SkillConfigIssue(
                file=metadata_path, message=f"Model invocation disabled: {e}"
            ),
        )
    else:
        allows_implicit_invocation = (
            openai_metadata is None or openai_metadata.allows_implicit_invocation
        )
    return _ParsedSkillFile(
        metadata=metadata,
        prompt=intern_skill_prompt(body.strip()),
        openai_allows_implicit_invocation=allows_implicit_invocation,
        issues=issues,
        skill_dir=skill_path.parent.resolve(),
        had_io_error=had_io_error,
    )


def _origin(skill: SkillInfo) -> str:
    if skill.skill_path is None:
        return f"the {skill.source.value} skills"
    return f"{skill.scope.value} {skill.source.value} {skill.skill_path}"


@dataclass(frozen=True, slots=True)
class ShadowedSkill:
    message: str
    args: tuple[str, ...]


def _shadowed(loser: SkillInfo, winner: SkillInfo) -> ShadowedSkill | None:
    """None for a file claimed twice under one name, which changes no skill a session
    loads. Claimed under two names, it loads once, under the winner's.
    """
    same_file = loser.skill_path is not None and loser.skill_path == winner.skill_path
    if same_file and loser.name == winner.name:
        return None
    if same_file:
        return ShadowedSkill(
            "Skill '%s' from %s is shadowed by '%s', which loads the same file",
            (loser.name, _origin(loser), winner.name),
        )
    return ShadowedSkill(
        "Skill '%s' from %s is shadowed by the one from %s",
        (loser.name, _origin(loser), _origin(winner)),
    )


class SkillManager:
    def __init__(
        self,
        config_getter: Callable[[], AgereConfigSchema],
        *,
        harness_files: HarnessFilesManager | None = None,
        project_skills: Mapping[str, SkillInfo] | None = None,
    ) -> None:
        """``project_skills``, read in a sandbox, rank first among the project's, ahead
        of the files the host reads for it.
        """
        self._config_getter = config_getter
        self._harness_files = harness_files or get_harness_files_manager()
        self._project_skills = tuple((project_skills or {}).values())
        self._search_paths = self._compute_search_paths(self._config)
        self._config_issues: list[SkillConfigIssue] = []
        self._shadowed: list[ShadowedSkill] = []
        self._claimants = list(self._find_claimants())
        self._discovered = self._discover_skills()
        self.available_skills: Mapping[str, SkillInfo] = MappingProxyType(
            self._apply_filters(self._discovered)
        )

        if self.available_skills:
            logger.info(
                "Discovered %d skill(s) from %d search path(s)",
                len(self.available_skills),
                len(self._search_paths),
            )

    @property
    def _config(self) -> AgereConfigSchema:
        return self._config_getter()

    @property
    def config_issues(self) -> tuple[SkillConfigIssue, ...]:
        return tuple(self._config_issues)

    @property
    def shadowed(self) -> tuple[ShadowedSkill, ...]:
        """Only under the scope-first rule; without it each one is a debug line."""
        return tuple(self._shadowed)

    def _apply_filters(self, skills: dict[str, SkillInfo]) -> dict[str, SkillInfo]:
        if self._config.enabled_skills:
            return {
                name: info
                for name, info in skills.items()
                if name_matches(name, self._config.enabled_skills)
            }
        if self._config.disabled_skills:
            return {
                name: info
                for name, info in skills.items()
                if not name_matches(name, self._config.disabled_skills)
            }
        return dict(skills)

    def _compute_search_paths(
        self, config: AgereConfigSchema
    ) -> list[tuple[Path, SkillScope]]:
        paths: list[tuple[Path, SkillScope]] = []

        for path in config.skill_paths:
            if path.is_dir():
                paths.append((path, SkillScope.GLOBAL))

        mgr = self._harness_files
        paths.extend((p, SkillScope.PROJECT) for p in mgr.project_skills_dirs)
        paths.extend((p, SkillScope.GLOBAL) for p in mgr.user_skills_dirs)

        global_paths = {p.resolve() for p in mgr.user_skills_dirs}
        global_paths.update(
            p.resolve() for p, scope in paths if scope is SkillScope.GLOBAL
        )

        unique: list[tuple[Path, SkillScope]] = []
        seen: set[Path] = set()
        for p, scope in paths:
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            if scope is SkillScope.PROJECT and rp in global_paths:
                scope = SkillScope.GLOBAL
            unique.append((rp, scope))

        return unique

    def _discover_skills(self) -> dict[str, SkillInfo]:
        skills: dict[str, SkillInfo] = {}
        for info in self._claimants:
            winner = skills.get(info.name)
            if winner is not None:
                self._report_shadowed(info, winner, loudly=False)
                continue
            skills[info.name] = info
        return skills

    def _report_shadowed(
        self, loser: SkillInfo, winner: SkillInfo, *, loudly: bool
    ) -> None:
        shadow = _shadowed(loser, winner)
        if shadow is None:
            return
        if loudly:
            self._shadowed.append(shadow)
            return
        logger.debug(shadow.message, *shadow.args)

    def _find_claimants(self) -> Iterator[SkillInfo]:
        """A sandboxed session's own project skills come first among the project's,
        right after ``skill_paths``.
        """
        configured = {path.resolve() for path in self._config.skill_paths}
        yield from self._files(lambda base, _scope: base in configured)
        yield from self._project_skills
        yield from self._files(lambda base, _scope: base not in configured)

    def _files(self, keep: Callable[[Path, SkillScope], bool]) -> Iterator[SkillInfo]:
        for base, scope in self._search_paths:
            if keep(base, scope) and base.is_dir():
                yield from self._discover_skills_in_dir(base, scope)

    def _discover_skills_in_dir(self, base: Path, scope: SkillScope) -> list[SkillInfo]:
        skills: list[SkillInfo] = []
        for skill_dir in base.iterdir():
            if not skill_dir.is_dir():
                continue
            skill_file = skill_dir / "SKILL.md"
            if not skill_file.is_file():
                continue
            skill_info = self._try_load_skill(
                skill_file, source=SkillSource.LOCAL, scope=scope
            )
            if skill_info is not None:
                skills.append(skill_info.model_copy(update={"entry_path": skill_file}))
        return skills

    def installed_skills(self) -> list[InstalledSkill]:
        """Everything installed, one entry per (name, scope, source), in the order
        names resolve.

        Skills matched by ``disabled_skills`` are kept so one turned off can
        be turned back on.

        Reads the discovery done at construction rather than re-walking the
        search paths.
        """
        out: dict[tuple[str, SkillScope, SkillSource], InstalledSkill] = {}
        for info in self._claimants:
            key = (info.name, info.scope, info.source)
            if key not in out:
                out[key] = InstalledSkill(info, self._discovered.get(info.name) is info)
        return list(out.values())

    def _try_load_skill(
        self,
        skill_file: Path,
        *,
        source: SkillSource,
        scope: SkillScope,
        registry: RegistryRef | None = None,
        check_dir_name: bool = True,
    ) -> SkillInfo | None:
        try:
            parsed = _parse_skill_file(skill_file)
            skill_name_from_dir = skill_file.parent.name
            if check_dir_name and parsed.metadata.name != skill_name_from_dir:
                logger.warning(
                    "Skill name '%s' doesn't match directory name '%s' at %s",
                    parsed.metadata.name,
                    skill_name_from_dir,
                    skill_file,
                )
            self._config_issues.extend(parsed.issues)
            return SkillInfo.from_metadata(
                parsed.metadata,
                skill_file,
                prompt=parsed.prompt,
                source=source,
                scope=scope,
                registry=registry,
                model_invocable=parsed.openai_allows_implicit_invocation,
                skill_dir=parsed.skill_dir,
            )
        except Exception as e:
            logger.warning("Failed to parse skill at %s: %s", skill_file, e)
            self._config_issues.append(
                SkillConfigIssue(file=skill_file, message=f"Failed to load: {e}")
            )
            return None

    @property
    def custom_skills_count(self) -> int:
        return len(self.available_skills)

    def get_skill(self, name: str) -> SkillInfo | None:
        return self.available_skills.get(name)
