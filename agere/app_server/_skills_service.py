"""The ``skills/*`` API, written once for both session backends.

Every method below is backend-agnostic: it reads the layered config, talks to
the skill registry, and projects the result onto the wire. The four things that
*do* differ between the legacy agent loop and the Unified Harness — where the
config comes from, what counts as the skill roots, how a session is refreshed
after a mutation, and how the catalogue is projected — are the members of
``SkillsHost``. Adding a ``skills/*`` method here reaches both backends; adding
one to a backend reaches half the users.

This follows ``IdentityController``/``IdentityHost``: the controller owns the
behaviour, the host owns the session.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Protocol

from agere.app_server._dispatch import DispatchResult, RequestFailure, method_not_found
from agere.app_server._local_skills import (
    ENTRY_FILE,
    delete_skill_folder,
    listed_skill_folder,
)
from agere.app_server._model import ProtocolModel, validate_wire
from agere.app_server._skill_toggles import set_skill_enabled
from agere.app_server.models import SkillSummary
from agere.app_server.protocol import (
    ProtocolErrorCode,
    RuntimeMutationResponse,
    SkillsDeleteLocalParams,
    SkillsInstalledParams,
    SkillsInstalledResponse,
    SkillsListParams,
    SkillsListResponse,
    SkillsSetEnabledParams,
)
from agere.core.config import AgereConfigSchema
from agere.core.config.orchestrator import ConfigOrchestrator

__all__ = ["SkillsController", "SkillsHost"]


class SkillsHost(Protocol):
    """What ``SkillsController`` needs of its session.

    ``ResourceRequestHandler`` satisfies it from its ``AgentLoop``; the Unified
    backend satisfies it from its session context, so both backends reach one
    implementation.
    """

    @property
    def config(self) -> AgereConfigSchema:
        """The layered config the registry calls read."""
        ...

    @property
    def config_orchestrator(self) -> ConfigOrchestrator[AgereConfigSchema]:
        """The orchestrator a skill toggle persists ``disabled_skills`` through."""
        ...

    @property
    def local_skill_dirs(self) -> list[Path]:
        """The folders local skills are read from, as configured, links unresolved."""
        ...

    @property
    def sandboxed(self) -> bool:
        """A sandboxed session runs only the skills copied in as it opened."""
        ...

    def require_no_session_rewrite(self) -> None:
        """Raise while a compaction or a relocation rewrites the session."""
        ...

    def require_session(self, session_id: str) -> None:
        """Raise if ``session_id`` is not this session."""
        ...

    def list_skills(self) -> list[SkillSummary]:
        """The catalogue behind ``/skill-name``, de-duped, project-wins."""
        ...

    def installed_skills(self) -> SkillsInstalledResponse:
        """Rows for the browser: one per name, scope and source, each marked
        active when its name resolves to it, and the skills that failed to load.
        """
        ...

    async def refresh(self) -> RuntimeMutationResponse:
        """Re-read the workspace after a mutation and return the new snapshot.

        During a turn the change is held until the turn ends: ``status`` is then
        ``PENDING``, and ``runtime`` already shows the change.
        """
        ...


class SkillsController:
    def __init__(self, host: SkillsHost) -> None:
        self._host = host

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> DispatchResult:
        match method:
            case "skills/list":
                response: ProtocolModel = self._list(
                    validate_wire(SkillsListParams, raw_params)
                )
                runtime_updated = False
            case "skills/installed":
                response = self._installed(
                    validate_wire(SkillsInstalledParams, raw_params)
                )
                runtime_updated = False
            case "skills/deleteLocal":
                response = await self._delete_local(
                    validate_wire(SkillsDeleteLocalParams, raw_params)
                )
                runtime_updated = True
            case "skills/setEnabled":
                response = await self._set_enabled(
                    validate_wire(SkillsSetEnabledParams, raw_params)
                )
                runtime_updated = True
            case _:
                raise method_not_found(method)
        return DispatchResult(response, runtime_updated=runtime_updated)

    def _list(self, params: SkillsListParams) -> SkillsListResponse:
        if params.session_id is None:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, "skills/list needs a sessionId here"
            )
        self._host.require_session(params.session_id)
        return SkillsListResponse(skills=self._host.list_skills())

    def _installed(self, params: SkillsInstalledParams) -> SkillsInstalledResponse:
        self._host.require_session(params.session_id)
        return self._host.installed_skills()

    async def _set_enabled(
        self, params: SkillsSetEnabledParams
    ) -> RuntimeMutationResponse:
        self._begin_mutation(params.session_id)
        self._require_toggleable(params.name)
        await set_skill_enabled(
            self._host.config_orchestrator,
            params.name,
            params.enabled,
            reason="toggle a skill from the skills browser",
        )
        return await self._refreshed()

    async def _delete_local(
        self, params: SkillsDeleteLocalParams
    ) -> RuntimeMutationResponse:
        """Only a local skill file the session lists can be deleted, never a plugin's,
        a built-in or a registry copy, so ``path`` cannot reach anything else.
        """
        self._begin_mutation(params.session_id)
        if self._host.sandboxed:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "skills of a sandboxed session are deleted inside the sandbox",
            )
        installed = self._host.installed_skills().skills
        row = next(
            (s for s in installed if s.source == "local" and s.path == params.path),
            None,
        )
        if row is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"no local skill at {params.path!r}"
            )
        folder = listed_skill_folder(Path(params.path), self._host.local_skill_dirs)
        if folder is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"no local skill at {params.path!r}"
            )
        try:
            await asyncio.to_thread(delete_skill_folder, folder / ENTRY_FILE)
        except OSError as exc:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR, f"Cannot delete {row.name!r}: {exc}"
            ) from exc
        return await self._refreshed()

    def _require_toggleable(self, name: str) -> None:
        """Refuse a name the browser itself would not offer a toggle for.

        Without this an SDK or extension client can misspell a skill and get a
        success back while the typo is written into the user's config, where
        only hand-editing removes it. The browser already enforces this; the
        server has to as well, since it is the shared entry point.
        """
        installed = self._host.installed_skills().skills
        row = next((s for s in installed if s.name == name), None)
        if row is None:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, f"no installed skill named {name!r}"
            )
        if row.locked:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"{name!r} is fixed by configuration and cannot be toggled here",
            )

    def _begin_mutation(self, session_id: str) -> None:
        self._host.require_session(session_id)
        self._host.require_no_session_rewrite()

    async def _refreshed(self) -> RuntimeMutationResponse:
        return await self._host.refresh()
