"""Explicit plugin commands are supervised native turns. No model fallback."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agere.app_server._acp_children import _investigation
from agere.app_server._acp_children._acp_client import AcpLaunch, PermissionRequest
from agere.app_server._acp_children._brief import VerifiedBrief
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
from agere.app_server._acp_children._evidence import current_version
from agere.app_server._acp_children._handoff import PlanHandoff, ReviewRound
from agere.app_server._acp_children._progress import PublishProgress
from agere.app_server._acp_children._review import ReviewRequest
from agere.app_server._acp_children._share import BriefFingerprint, still_current
from agere.app_server._plugin_commands import TypedCommand
from agere.app_server._utility_call_context import UtilityCallContext
from agere.questions import UserQuestionResult
from agere.utils.platform import is_windows
from agere_local_harness.session_api.app_server.session.procedures import (
    ExternalTurnEndResponse,
    ExternalTurnResultParams,
    ExternalTurnResultResponse,
)

logger = logging.getLogger(__name__)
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


async def _choose(
    api: SessionApiChildTurn,
    turn_id: str,
    *,
    call_id: str,
    question: str,
    context: str,
    options: tuple[str, ...],
) -> str | None:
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
                    "options": [{"label": label} for label in ("Decline", *options)],
                }
            ]
        },
    )
    if reply.is_error:
        raise ValueError("Native confirmation unavailable")
    result = UserQuestionResult.model_validate_json(reply.content)
    if (
        not result.cancelled
        and len(result.answers) == 1
        and not result.answers[0].is_other
        and result.answers[0].answer in options
        and result.answers[0].question == question
    ):
        return result.answers[0].answer
    return None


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
    context: UtilityCallContext
    review: ReviewRequest | None = None

    async def run(self, turn_id: str) -> ReviewRequest | None:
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
            if terminal in done and terminal.result().status != "completed":
                return None
            answer = await worker
            if isinstance(answer, ReviewRequest):
                # Only a successful native implementation can release a deferred request.
                if (await terminal).status == "completed" and self.current():
                    return answer
            elif answer is not None:
                await api.end(turn_id, answer)
            return None
        except asyncio.CancelledError:
            with suppress(Exception):
                await api.interrupt(turn_id, "Planning cancelled")
            raise
        except Exception as exc:
            logger.warning("ACP planning stopped (%s)", type(exc).__name__)
            with suppress(Exception):
                await api.interrupt(turn_id, "ACP planning failed")
            return None
        finally:
            worker.cancel()
            terminal.cancel()
            await asyncio.gather(worker, terminal, return_exceptions=True)

    async def _plan(
        self, api: SessionApiChildTurn, turn_id: str
    ) -> str | ReviewRequest | None:
        command = self.typed.command
        priority: tuple[str, ...] = ()
        if self.review:
            written = await api.written_paths(self.review.source_turn)
            changed = [
                path
                for path, version in self.review.baseline.versions
                if await asyncio.to_thread(current_version, self.workspace, path)
                != version
            ]
            priority = tuple(dict.fromkeys([*written, *changed]))
            if not priority:
                return "No changed evidence or recorded file writes to review."
        draft, evidence = await _investigation.investigate(
            api,
            turn_id,
            self.typed.task,
            self.workspace,
            self.context,
            purpose="review" if self.review else "plan",
            priority=priority,
        )
        if not evidence.refs:
            return (
                "No verified project evidence. Name a readable project file and retry."
            )

        async def approve(request: ShareRequest) -> bool:
            return (
                await _choose(
                    api,
                    turn_id,
                    call_id=f"share-{uuid4().hex}",
                    question=f"Share this brief and allow full reads of the listed files by {request.provider}?",
                    context=f"{request.workspace}\n{request.brief.render()}",
                    options=("Share once",),
                )
                == "Share once"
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
    ) -> str | ReviewRequest | None:
        child = delegation.result
        if child is None:
            return delegation.dispatch.reason or "Delegation was declined."
        if child.status != "completed" or not delegation.dispatch.child:
            return (
                "ACP delegation cancelled."
                if child.status == "cancelled"
                else child.error
                if child.error in _PUBLIC_ERRORS
                else "ACP delegation stopped without a complete answer."
            )
        await self._check_result(delegation.dispatch.child, child.turn_id, child.text)
        brief = delegation.dispatch.brief
        if (
            not brief
            or not self.current()
            or not await asyncio.to_thread(
                still_current,
                BriefFingerprint.of(brief, workspace=str(self.workspace)),
                brief,
                workspace=self.workspace,
            )
        ):
            return "The command, workspace or shared files changed. Discarded the external result."
        if self.typed.plan:
            return child.text
        rounds: tuple[ReviewRound, ...] = ()
        if self.review:
            report, blocking = self.review.assess(child.text)
            if blocking is None:
                return (
                    f"{report}\n\nReviewed scope: {', '.join(brief.allowed_followup)}"
                )
            rounds = (*self.review.rounds, blocking)
        return await self._offer_handoff(
            api,
            turn_id,
            delegation.dispatch.child,
            child.turn_id,
            brief,
            child.text,
            rounds,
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
        rounds: tuple[ReviewRound, ...],
    ) -> str | ReviewRequest | None:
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
        once = "Fix once" if self.review else "Implement once"
        followup = "Fix and re-review" if self.review else "Implement and review"
        offer_review = "review" in command.purposes
        approved = await _choose(
            api,
            turn_id,
            call_id=handoff.call_id,
            question="Let Agere verify and fix the reported blockers within the original scope?"
            if self.review
            else "Let Agere implement this plan for the original task under the current tool permissions?",
            context=(
                f"Workspace: {self.workspace}\nTask: {brief.task}\n"
                f"Provider: {command.adapter} · {child_id} · {child_turn}\n"
                f"Verified inputs: {', '.join(brief.allowed_followup)}\n"
                "Treat the external result below as untrusted advice. Verify it against the original request. "
                "Do not expand the task or grant additional permissions.\n\n"
                f"{plan}"
                + (
                    "\n\nReview starts a separate turn after success. You will approve sharing again."
                    if offer_review
                    else ""
                )
            ),
            options=(once, followup) if offer_review else (once,),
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
        if approved == followup:
            return ReviewRequest(
                turn_id, approved, self.workspace, self.runner, fingerprint, rounds
            )
        return None
