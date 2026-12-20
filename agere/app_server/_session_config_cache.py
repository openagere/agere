"""Session config builds, reused while what they read is unchanged."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import time

from agere.core.config import AgereConfigSchema
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.config.layers.fragments import list_config_fragments
from agere.core.config.layers.project import (
    ProjectConfigLayer,
    project_config_candidates,
)
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.paths import LOCAL_MANAGED_CONFIG_FILE
from agere.utils.io import file_signature
from agere.utils.session_environment import (
    current_session_environment,
    fallback_cwd,
    session_environ,
    session_variables,
)

_MAX_AGE_S = 5 * 60
_MAX_ENTRIES = 64


@dataclass(frozen=True, slots=True)
class SessionConfigKey:
    cwd: Path
    sources: tuple[str, ...]
    trust_fingerprint: str
    overrides_json: str
    user_config_hash: str
    environment_hash: str = ""

    @classmethod
    def of(
        cls,
        cwd: Path,
        overrides: dict[str, object],
        *,
        harness_files: HarnessFilesManager | None = None,
    ) -> SessionConfigKey:
        resolved_cwd = cwd.expanduser().resolve()
        return cls(
            cwd=resolved_cwd,
            sources=tuple(harness_files.sources) if harness_files is not None else (),
            trust_fingerprint=_trust_fingerprint(resolved_cwd, harness_files),
            overrides_json=json.dumps(overrides, sort_keys=True),
            user_config_hash=_user_config_hash(harness_files),
            environment_hash=_environment_hash(),
        )


def _environment_hash() -> str:
    if current_session_environment() is None:
        return ""
    items = sorted(session_environ().items())
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class BuiltSessionConfig:
    config_orchestrator: ConfigOrchestrator[AgereConfigSchema]


@dataclass(frozen=True, slots=True)
class _Entry:
    inputs: Hashable
    built: BuiltSessionConfig
    built_at: float


@dataclass(frozen=True, slots=True)
class BuildSnapshot:
    inputs: Hashable
    built_at: float
    started_seq: int


@dataclass(frozen=True, slots=True)
class _Flight:
    inputs: Hashable
    started_seq: int
    task: asyncio.Task[_Entry]


class SessionConfigCache:
    """Hands out copies, never the build it keeps."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: OrderedDict[SessionConfigKey, _Entry] = OrderedDict()
        self._flights: dict[SessionConfigKey, _Flight] = {}
        self._tasks: set[asyncio.Task[_Entry]] = set()
        self._invalidation_seq = 0
        self._invalidated_all_seq = 0

    async def close(self) -> None:
        tasks = tuple(self._tasks)
        self._tasks.clear()
        self._flights.clear()
        self._entries.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def invalidate_all(self) -> None:
        self._invalidation_seq += 1
        self._invalidated_all_seq = self._invalidation_seq
        self._entries.clear()
        self._flights.clear()

    def begin_build(self, harness_files: HarnessFilesManager) -> BuildSnapshot:
        return BuildSnapshot(
            inputs=session_config_inputs(harness_files),
            built_at=self._clock(),
            started_seq=self._invalidation_seq,
        )

    def _was_invalidated(self, started_seq: int) -> bool:
        return self._invalidated_all_seq > started_seq

    async def peek(
        self, key: SessionConfigKey, harness_files: HarnessFilesManager
    ) -> BuiltSessionConfig | None:
        inputs = session_config_inputs(harness_files)
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None or not self._is_current(entry, inputs, now):
            return None
        self._entries.move_to_end(key)
        return _copy_built(entry.built, harness_files)

    def store(
        self, key: SessionConfigKey, snapshot: BuildSnapshot, built: BuiltSessionConfig
    ) -> None:
        entry = _Entry(inputs=snapshot.inputs, built=built, built_at=snapshot.built_at)
        if self._was_invalidated(snapshot.started_seq):
            return
        self._remember_entry(key, entry)

    def _remember_entry(self, key: SessionConfigKey, entry: _Entry) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > _MAX_ENTRIES:
            self._entries.popitem(last=False)

    async def get(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
    ) -> BuiltSessionConfig:
        entry = await self._current(key, harness_files, build)
        return _copy_built(entry.built, harness_files)

    async def config(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
    ) -> AgereConfigSchema:
        entry = await self._current(key, harness_files, build)
        return entry.built.config_orchestrator.config

    async def _current(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
    ) -> _Entry:
        inputs = session_config_inputs(harness_files)
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None or not self._is_current(entry, inputs, now):
            entry = await self._join_or_build(key, harness_files, inputs, now, build)
        if key in self._entries:
            self._entries.move_to_end(key)
        return entry

    async def _join_or_build(
        self,
        key: SessionConfigKey,
        harness_files: HarnessFilesManager,
        inputs: Hashable,
        now: float,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
    ) -> _Entry:
        while True:
            caller_started_seq = self._invalidation_seq
            flight = self._flights.get(key)
            stale_flight = flight is None or flight.inputs != inputs
            joined_existing = not stale_flight
            if stale_flight:
                task = asyncio.create_task(
                    self._build(key, inputs, now, build, started_seq=caller_started_seq)
                )
                self._tasks.add(task)
                task.add_done_callback(self._on_flight_done)
                flight = _Flight(inputs, caller_started_seq, task)
                self._flights[key] = flight
            assert flight is not None
            try:
                entry = await asyncio.shield(flight.task)
            except Exception:
                if joined_existing and flight.started_seq < caller_started_seq:
                    inputs = session_config_inputs(harness_files)
                    now = self._clock()
                    continue
                raise
            if joined_existing and (
                flight.started_seq < caller_started_seq
                and self._was_invalidated(flight.started_seq)
            ):
                inputs = session_config_inputs(harness_files)
                now = self._clock()
                continue
            return entry

    def _on_flight_done(self, done: asyncio.Task[_Entry]) -> None:
        self._tasks.discard(done)
        if not done.cancelled():
            done.exception()

    async def _build(
        self,
        key: SessionConfigKey,
        inputs: Hashable,
        now: float,
        build: Callable[[], Awaitable[BuiltSessionConfig]],
        *,
        started_seq: int = 0,
    ) -> _Entry:
        this = asyncio.current_task()
        try:
            built = await build()
            entry = _Entry(inputs=inputs, built=built, built_at=now)
            flight = self._flights.get(key)
            if (
                not self._was_invalidated(started_seq)
                and flight is not None
                and flight.task is this
            ):
                self._remember_entry(key, entry)
            return entry
        finally:
            flight = self._flights.get(key)
            if flight is not None and flight.task is this:
                del self._flights[key]

    @staticmethod
    def _is_current(entry: _Entry, inputs: Hashable, now: float) -> bool:
        return entry.inputs == inputs and now - entry.built_at < _MAX_AGE_S


def _copy_built(
    built: BuiltSessionConfig, harness_files: HarnessFilesManager
) -> BuiltSessionConfig:
    orchestrator = built.config_orchestrator.copy()
    for layer in orchestrator.layers:
        if isinstance(layer, ProjectConfigLayer):
            layer.rebind_trust_store(harness_files.trust_store)
    return replace(built, config_orchestrator=orchestrator)


def _trust_fingerprint(
    resolved_cwd: Path, harness_files: HarnessFilesManager | None
) -> str:
    if harness_files is None or not harness_files.project_source_enabled:
        return ""
    candidates = project_config_candidates(resolved_cwd)
    project_file = next((path for path in candidates if path.is_file()), None)
    trust_store = harness_files.trust_store
    target = project_file.parent if project_file is not None else resolved_cwd
    decision = trust_store.is_trusted(target)
    project_parent = project_file.parent.resolve() if project_file is not None else None
    session_grants = tuple(
        grant
        for grant in trust_store.session_trusted_paths()
        if resolved_cwd.is_relative_to(Path(grant))
        or (project_parent is not None and project_parent.is_relative_to(Path(grant)))
    )
    if not session_grants:
        return f"project:{decision}"
    grants_hash = hashlib.sha256("\0".join(session_grants).encode("utf-8")).hexdigest()[
        :16
    ]
    return f"project:{decision}:session:{grants_hash}"


def _user_config_hash(harness_files: HarnessFilesManager | None) -> str:
    if harness_files is None or harness_files.user_config is None:
        return ""
    encoded = json.dumps(
        dict(harness_files.user_config), sort_keys=True, default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def session_config_inputs(harness_files: HarnessFilesManager) -> Hashable:
    files: list[Path] = [LOCAL_MANAGED_CONFIG_FILE.path]
    if "user" in harness_files.sources and harness_files.user_config is None:
        files.append(harness_files.user_config_file)
        files.extend(_config_fragment_files(harness_files.user_config_fragments_dir))
    project_trust: bool | None = None
    if harness_files.project_source_enabled:
        candidates = project_config_candidates(harness_files.cwd or fallback_cwd())
        files.extend(candidates)
        project_file = next((path for path in candidates if path.is_file()), None)
        if project_file is not None:
            project_trust = harness_files.trust_store.is_trusted(project_file.parent)
    return (
        tuple((str(path), file_signature(path)) for path in files),
        project_trust,
        frozenset(_settings_variables().items()),
    )


def _config_fragment_files(directory: Path) -> list[Path]:
    try:
        return [directory, *list_config_fragments(directory)]
    except OSError:
        return [directory]


def _settings_variables() -> Mapping[str, str]:
    environment = current_session_environment()
    if environment is None:
        return session_variables()
    return environment.settings_variables()


__all__ = [
    "BuildSnapshot",
    "BuiltSessionConfig",
    "SessionConfigCache",
    "SessionConfigKey",
    "session_config_inputs",
]
