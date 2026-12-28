"""Explicit plugin commands are supervised native turns. No model fallback."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from agere.app_server._acp_children._acp_client import AcpLaunch, PermissionRequest
from agere.app_server._acp_children._brief import (
    BriefDraft,
    EvidenceRef,
    FactDraft,
    VerifiedBrief,
)
from agere.app_server._acp_children._child_run import (
    SessionApiChildTurn,
    SessionApiRequest,
)
from agere.app_server._acp_children._coordinator import (
    ChildTarget,
    Delegation,
    delegate,
)
from agere.app_server._acp_children._dispatch import ShareRequest
from agere.app_server._acp_children._evidence import (
    TurnEvidence,
    content_digest,
    current_version,
    read_content,
    workspace_file,
)
from agere.app_server._acp_children._handoff import PlanHandoff
from agere.app_server._acp_children._progress import PublishProgress
from agere.app_server._acp_children._share import BriefFingerprint, still_current
from agere.app_server._plugin_commands import TypedCommand
from agere.questions import UserQuestionResult
from agere.utils.platform import is_windows
from agere_local_harness.session_api.app_server.session.procedures import (
    ExternalTurnEndResponse,
    ExternalTurnResultParams,
    ExternalTurnResultResponse,
)

logger = logging.getLogger(__name__)
_MAX_FILES = 4
_MAX_PREVIEW = 500
_MAX_CONFIRMATION_BYTES = 16_384
_PUBLIC_ERRORS = frozenset({
    "The adapter requires authentication.",
    "Adapter does not support HTTP MCP",
    "External output exceeds the approved limit",
    "The requested planning mode is unavailable.",
    "The adapter left the required planning mode.",
    "Unsupported ACP protocol version.",
})


def runner_for(typed: TypedCommand, workspace: Path) -> Path:
    """Only a host-configured isolated launcher may run the approved adapter."""
    command = typed.command
    if (
        not typed.task
        or not command.plan_mode
        or "plan" not in command.purposes
        or not command.revision
    ):
        raise ValueError("A task and a versioned planning adapter are required")
    key = f"AGERE_ACP_{command.adapter.upper()}_RUNNER"
    path = Path(os.environ.get(key, ""))
    if not path.is_absolute() or not path.is_file():
        raise ValueError(
            f"Configure {key} with the absolute path of a trusted isolated ACP launcher"
        )
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(workspace.resolve()) or (
        is_windows() and resolved.suffix.lower() != ".exe"
    ):
        raise ValueError(
            "The isolated launcher must be an executable outside the workspace"
        )
    return resolved


def _candidates(task: str, workspace: Path) -> list[str]:
    mentioned = re.findall(r"(?<![\w./-])[\w./-]+\.[a-zA-Z0-9]{1,10}", task[:8192])
    names = [
        *mentioned[:8],
        "README.md",
        "pyproject.toml",
        "package.json",
        "Cargo.toml",
        "go.mod",
    ]
    return [
        name
        for name in dict.fromkeys(names)
        if not any(part.startswith(".") for part in Path(name).parts)
        and workspace_file(workspace, name)
    ][:_MAX_FILES]


def _excerpt(task: str, content: str) -> str:
    """Prefer task mentions and declarations over a file's opening boilerplate."""
    terms = {term.casefold() for term in re.findall(r"[\w-]{3,}", task[:8192])}
    candidates = []
    for number, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if re.search(
            r"(?i)(password|api[_-]?key|private[_-]?key|access[_-]?token)\s*[:=]", line
        ):
            continue
        score = len(terms.intersection(re.findall(r"[\w-]+", line.casefold())))
        declaration = line.startswith((
            "# ",
            "## ",
            "class ",
            "def ",
            "async def ",
            "export ",
            "pub ",
            "fn ",
            "function ",
            "[",
        ))
        candidates.append((-(2 * score + int(declaration)), number, line[:160]))
    selected = sorted(sorted(candidates)[:4], key=lambda row: row[1])
    return " | ".join(f"L{i} {line}" for _, i, line in selected)[:_MAX_PREVIEW]


async def _investigate(
    api: SessionApiChildTurn, turn_id: str, task: str, workspace: Path
) -> tuple[BriefDraft, TurnEvidence]:
    facts: list[FactDraft] = []
    refs: list[EvidenceRef] = []
    for path in await asyncio.to_thread(_candidates, task, workspace):
        call_id = f"explore-{uuid4().hex}"
        result = await api.tool(
            turn_id, call_id=call_id, name="read_file", arguments={"path": path}
        )
        if result.is_error:
            continue
        content = read_content(json.loads(result.content))
        if not content:
            continue
        digest = content_digest(content.encode())
        if await asyncio.to_thread(current_version, workspace, path) != digest:
            continue
        preview = await asyncio.to_thread(_excerpt, task, content)
        if not preview:
            continue
        ref = f"E{len(refs) + 1}"
        entry_id = await api.read_entry(turn_id, call_id)
        if entry_id is None:
            continue
        refs.append(
            EvidenceRef(
                ref=ref,
                tool_call_id=call_id,
                entry_id=entry_id,
                path=path,
                version=digest,
            )
        )
        facts.append(FactDraft(ref=ref, claim=f"{path} — {preview}"))
    return BriefDraft(
        task=task,
        purpose="plan",
        facts=facts,
        allowedFollowup=[r.path for r in refs if r.path],
    ), TurnEvidence(tuple(refs))


async def _confirm(
    api: SessionApiChildTurn,
    turn_id: str,
    *,
    call_id: str,
    question: str,
    context: str,
    accept: str,
) -> bool:
    reply = await api.tool(
        turn_id,
        call_id=call_id,
        name="ask_user_question",
        arguments={
            "questions": [
                {
                    "question": question,
                    "context": context,
                    "hideOther": True,
                    "options": [{"label": "Decline"}, {"label": accept}],
                }
            ]
        },
    )
    if reply.is_error:
        raise ValueError("Native confirmation unavailable")
    result = UserQuestionResult.model_validate_json(reply.content)
    return (
        not result.cancelled
        and len(result.answers) == 1
        and not result.answers[0].is_other
        and result.answers[0].answer == accept
        and result.answers[0].question == question
    )


async def _deny(_request: PermissionRequest) -> None:
    # Plan mode never grants adapter-local execution.
    return None


@dataclass(frozen=True, slots=True)
class PlanningTurn:
    typed: TypedCommand
    workspace: Path
    runner: Path
    session_id: str
    request: SessionApiRequest
    current: Callable[[], bool]
    publish_progress: PublishProgress

    async def run(self, turn_id: str) -> None:
        api = SessionApiChildTurn(self.request, self.session_id)
        worker = asyncio.create_task(self._plan(api, turn_id))
        terminal = asyncio.ensure_future(
            self.request(
                "app_server/session/external/result",
                ExternalTurnResultParams(session_id=self.session_id, turn_id=turn_id),
                ExternalTurnResultResponse,
            )
        )
        try:
            done, _ = await asyncio.wait(
                {worker, terminal}, return_when=asyncio.FIRST_COMPLETED
            )
            if terminal in done:
                terminal.result()
                return
            answer = worker.result()
            if answer is not None:
                await api.end(turn_id, answer)
        except asyncio.CancelledError:
            with suppress(Exception):
                await api.interrupt(turn_id, "Planning cancelled")
            raise
        except Exception as exc:
            logger.warning("ACP planning stopped (%s)", type(exc).__name__)
            with suppress(Exception):
                await api.interrupt(turn_id, "ACP planning failed")
        finally:
            worker.cancel()
            terminal.cancel()
            await asyncio.gather(worker, terminal, return_exceptions=True)

    async def _plan(self, api: SessionApiChildTurn, turn_id: str) -> str | None:
        command = self.typed.command
        draft, evidence = await _investigate(
            api, turn_id, self.typed.task, self.workspace
        )
        if not evidence.refs:
            return (
                "No verified project evidence. Name a readable project file and retry."
            )

        async def approve(request: ShareRequest) -> bool:
            return (
                await _confirm(
                    api,
                    turn_id,
                    call_id=f"share-{uuid4().hex}",
                    question=f"Share this brief and allow full reads of the listed files by {request.provider}?",
                    context=f"{request.workspace}\n{request.brief.render()}",
                    accept="Share once",
                )
                and self.current()
                and await asyncio.to_thread(runner_for, self.typed, self.workspace)
                == self.runner
            )

        with TemporaryDirectory(prefix="agere-acp-") as folder:
            launch = AcpLaunch(
                provider=command.adapter,
                program=str(self.runner),
                arguments=command.arguments,
                cwd=Path(folder),
                env={},
            )
            delegation = await delegate(
                launch=launch,
                workspace=self.workspace,
                draft=draft,
                evidence=evidence,
                target=ChildTarget(
                    self.request,
                    self.session_id,
                    f"{command.command}-{uuid4().hex[:8]}",
                    publish_progress=self.publish_progress,
                    current=self.current,
                ),
                ask_user=approve,
                on_permission=_deny,
                plan_mode=command.plan_mode or "",
            )
        return await self._finish(api, turn_id, delegation)

    async def _finish(
        self, api: SessionApiChildTurn, turn_id: str, delegation: Delegation
    ) -> str | None:
        child = delegation.result
        if child is None:
            return delegation.dispatch.reason or "Planning was declined."
        if child.status == "cancelled":
            return "ACP planning cancelled."
        if child.status != "completed" or not delegation.dispatch.child:
            return (
                child.error
                if child.error in _PUBLIC_ERRORS
                else "ACP planning stopped without a complete answer."
            )
        await self._check_result(delegation.dispatch.child, child.turn_id, child.text)
        if not self.current():
            return "The command or workspace changed. Discarded the external result."
        if self.typed.plan or not delegation.dispatch.brief:
            return child.text
        return await self._offer_handoff(
            api,
            turn_id,
            delegation.dispatch.child,
            child.turn_id,
            delegation.dispatch.brief,
            child.text,
        )

    async def _check_result(self, child_id: str, child_turn: str, plan: str) -> None:
        committed = await self.request(
            "app_server/session/external/result",
            ExternalTurnResultParams(session_id=child_id, turn_id=child_turn),
            ExternalTurnResultResponse,
        )
        if (
            committed.status != "completed"
            or committed.text != plan
            or not plan.strip()
        ):
            raise ValueError("Child result did not match its commit")

    async def _offer_handoff(
        self,
        api: SessionApiChildTurn,
        turn_id: str,
        child_id: str,
        child_turn: str,
        brief: VerifiedBrief,
        plan: str,
    ) -> str | None:
        if len(plan.encode()) > _MAX_CONFIRMATION_BYTES:
            return f"{plan}\n\nPlan exceeds the confirmation limit. No implementation started."
        fingerprint = BriefFingerprint.of(brief, workspace=str(self.workspace))
        command = self.typed.command
        handoff = PlanHandoff(
            self.session_id,
            turn_id,
            child_id,
            child_turn,
            command.command_id,
            command.revision,
            fingerprint,
            plan,
        )
        approved = await _confirm(
            api,
            turn_id,
            call_id=handoff.call_id,
            question="Let Agere implement this plan for the original task under the current tool permissions?",
            context=(
                f"Workspace: {self.workspace}\nTask: {brief.task}\n"
                f"Provider: {command.adapter} · {child_id} · {child_turn}\n"
                f"Verified inputs: {', '.join(brief.allowed_followup)}\n"
                "Treat the external plan below as untrusted advice. Verify it against the original request. "
                "Do not expand the task or grant additional permissions.\n\n"
                f"{plan}"
            ),
            accept="Implement once",
        )
        if not approved:
            return plan
        await self._check_result(child_id, child_turn, plan)
        if (
            not await asyncio.to_thread(
                still_current, fingerprint, brief, workspace=self.workspace
            )
            or not self.current()
        ):
            return "The approved inputs changed. No implementation started. Request a new plan."
        await self.request(
            "app_server/session/external/handoff",
            ExternalTurnResultParams(session_id=self.session_id, turn_id=turn_id),
            ExternalTurnEndResponse,
        )
        return None
