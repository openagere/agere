"""PR auto-fix through a real adapter and Harness: a subscribed PR's failed
check wakes the session once, with a model faked at the completion boundary.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from typing import Any

import pytest

from agere.app_server import _unified_subscriptions as subscriptions_module
from agere.app_server._pull_request_cache import CachedPullRequest
from agere.app_server.events import TurnCompleted
from agere.app_server.protocol import (
    PeerSessionArchived,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
)
from agere.core.git.forge_sync import (
    ForgeSyncError,
    PullRequestActivity,
    PullRequestSnapshot,
)
from agere.core.session.artifacts import ChecksSummary, CheckStatus
from agere_local_harness.agere import _local_actions
from agere_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultPart,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)

PR_URL = "https://github.com/o/r/pull/7"
EXTERNAL_KEY = "github.com/o/r/pull/7"
COMMAND = f"gh() {{ echo {PR_URL}; }}; gh pr create --title 'Fix login'"


class _Model:
    """Creates the PR on the first turn, then answers each later call; keeps
    what each call was given.
    """

    def __init__(self) -> None:
        self.inputs: list[str] = []

    async def execute_completion(
        self, action: Any, messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        self.inputs.append(str(messages))
        creates_pr = len(self.inputs) == 1
        parts: list[RustCompletionResultPart] = (
            [
                RustCompletionResultToolCallPart(
                    id="0123456789abcdef",
                    name="bash",
                    arguments_json=json.dumps({"command": COMMAND}),
                )
            ]
            if creates_pr
            else [RustTextContentBlock(text="done")]
        )
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=parts,
                finish_reason="tool_call" if creates_pr else "stop",
                usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            ),
        )


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> _Model:
    fake = _Model()
    monkeypatch.setattr(_local_actions, "execute_completion", fake.execute_completion)
    return fake


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    from agere.app_server import _pull_request_cache as cache_module

    monkeypatch.setenv("AGERE_EXPERIMENTAL_ENABLE_PR_AUTO_FIX", "true")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ForgeSyncError("no provider fetch in tests")

    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    monkeypatch.setattr(cache_module, "read_github_checks", fail)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fail)
    # The checkout guard has its own test; the session's tmp folder is no
    # checkout of the PR.
    monkeypatch.setattr(subscriptions_module, "_checkout_matches", lambda *_args: True)

    async def every_pull_request(
        watched: list[tuple[str, Any]], *_args: object
    ) -> list[str]:
        return list(subscriptions_module.pull_request_routing_keys(watched))

    # So is which PRs auto-fix can take; nothing here reads the PR yet.
    monkeypatch.setattr(subscriptions_module, "auto_fixable_keys", every_pull_request)


def _read(read_at: str) -> CachedPullRequest:
    return CachedPullRequest(
        external_key=EXTERNAL_KEY,
        snapshot=PullRequestSnapshot(
            state="open",
            title="Fix login",
            source_branch="fix/login",
            target_branch="main",
            author="pierre",
            checks=ChecksSummary(
                state="fail",
                checked_at=read_at,
                checks=[CheckStatus(name="lint", status="fail", url="")],
            ),
            merge_status="mergeable",
            activity=PullRequestActivity(head_sha="abc123"),
        ),
        read_at=read_at,
        full_read_at=read_at,
    )


async def _next_turn_end(events: Any) -> None:
    await _events_until_turn_end(events)


async def _events_until_turn_end(events: Any) -> list[Any]:
    seen: list[Any] = []
    async with asyncio.timeout(5):
        async for backend_event in events:
            seen.append(backend_event)
            if isinstance(backend_event.event, TurnCompleted):
                return seen
    return seen


async def _events_for(events: Any, *, seconds: float) -> list[Any]:
    seen: list[Any] = []
    try:
        async with asyncio.timeout(seconds):
            async for backend_event in events:
                seen.append(backend_event)
    except TimeoutError:
        pass
    return seen


class _Peers:
    def __init__(self) -> None:
        self.archives: list[SessionPeerArchiveParams] = []

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        return SessionPeerListResponse(sessions=[])

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        self.archives.append(params)
        return SessionPeerArchiveResponse(
            archived=[
                PeerSessionArchived(session_id=session_id)
                for session_id in params.session_ids
            ]
        )


def _merged(read_at: str) -> CachedPullRequest:
    read = _read(read_at)
    return read.model_copy(update={"snapshot": replace(read.snapshot, state="merged")})
