from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

from git import Repo
import pytest

from agere.app_server import (
    _pr_auto_fix as pr_auto_fix_module,
    _unified_harness_backend_adapter as adapter_module,
    _unified_subscriptions as subscriptions_module,
)
from agere.app_server._context_turn import ContextTurnStartParams
from agere.app_server._pull_request_cache import CachedPullRequest, Read
from agere.app_server._session_artifacts import AutoMergeError, PullRequestAttachError
from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server._stored_subscriptions import set_stored_subscription
from agere.app_server._subscription_attention import SubscriptionAttention
from agere.app_server._subscription_index import subscription_index
from agere.app_server._subscription_index_rebuild import SubscriptionIndexRebuild
from agere.app_server._subscription_jobs import scan_sessions
from agere.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendHostAdapter,
)
from agere.app_server._wake_entry import wake_turns_since_user
from agere.app_server.events import ClientProjection, SubscriptionsUpdated
from agere.app_server.models import IdleSessionStatus, PublicSession, PublicSessionState
from agere.app_server.protocol import (
    Notification,
    PublicSubscription,
    SubscriptionsSetParams,
    SubscriptionsUpdatedParams,
)
from agere.core.git.forge_sync import (
    ForgeSyncError,
    GitHubPullRequestRef,
    PullRequestActivity,
    PullRequestSnapshot,
    Review,
    ReviewComment,
    ReviewThread,
)
from agere.core.session.artifacts import (
    ChecksSummary,
    CheckStatus,
    GitHubPullRequestDetails,
)
from agere.core.subscriptions import wake_progress

KEY = "github.com/o/r/pull/1"
KEY2 = "github.com/o/r/pull/2"


async def _nothing() -> None:
    pass


def _details(number: int = 1) -> GitHubPullRequestDetails:
    return GitHubPullRequestDetails(
        repo_host="github.com",
        repo_owner="o",
        repo_name="r",
        pull_request_number=number,
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        state="open",
        provider_created_at=None,
        provider_updated_at=None,
        provider_closed_at=None,
        provider_merged_at=None,
        merge_commit_sha=None,
    )


def _snapshot(
    *,
    failing: tuple[str, ...] = ("lint",),
    conflicting: bool = False,
    comments: tuple[ReviewComment, ...] = (),
    head_sha: str = "abc123",
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        state="open",
        title="Fix login",
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        source_repository="o/r",
        created_at="2026-12-08T12:00:00Z",
        checks=ChecksSummary(
            state="fail",
            checked_at="T",
            checks=[CheckStatus(name=name, status="fail", url="") for name in failing],
        ),
        merge_status="conflicting" if conflicting else "mergeable",
        activity=PullRequestActivity(
            head_sha=head_sha,
            threads=(ReviewThread(resolved=False, comments=comments),)
            if comments
            else (),
        ),
    )


def _comment(comment_id: int, association: str) -> ReviewComment:
    return ReviewComment(
        id=comment_id,
        body="Please rename this.",
        url=f"https://github.com/o/r/pull/1#discussion_r{comment_id}",
        author_login="someone",
        author_type="User",
        author_association=association,
    )


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.history: list[dict[str, object]] = []
        self.entries_per_wake = 1
        self.busy = False
        self.active_turn_id: str | None = None

    def start_event_turn(self, params: Any) -> bool:
        assert params.__class__ is ContextTurnStartParams
        assert params.as_context is True
        [marker] = params.user_display_content.content
        self.calls.append(("start", f"{marker['eventKind']}: {params.message[0].text}"))
        if self.busy:
            return False
        turn_id = f"wake-{len(self.history)}"
        self.history.append({
            "id": f"context-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {"content": [marker]},
        })
        self.history.extend(
            {"type": "message", "role": "assistant", "turnId": turn_id}
            for _ in range(self.entries_per_wake)
        )
        return True

    def user_turn(self, turn_id: str, *, from_session: bool = False) -> None:
        self.history.append({
            "id": f"user-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "turn_start",
            "turnId": turn_id,
            **(
                {
                    "userDisplayContent": {
                        "content": [
                            {"type": "agere.session_message", "sessionId": "peer"}
                        ]
                    }
                }
                if from_session
                else {}
            ),
        })


class _Services:
    def __init__(self) -> None:
        self.notified: list[tuple[str, Any]] = []

    async def notify(self, method: str, params: Any) -> None:
        self.notified.append((method, params))


@pytest.fixture
def on_branch(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    checkout = {"matches": True}
    monkeypatch.setattr(
        subscriptions_module,
        "_checkout_matches",
        lambda _cwd, _snapshot, _trust: checkout["matches"],
    )
    return checkout


CHECKOUT = "pull_request.checkout_mismatch"


def _cached_open() -> CachedPullRequest:
    return CachedPullRequest(
        external_key=KEY, snapshot=_snapshot(failing=()), read_at="T", full_read_at="T"
    )


def _wake(turn_id: str) -> list[dict[str, object]]:
    return [
        {
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {
                "content": [{"type": "agere.subscription_event", "eventKind": "ci"}]
            },
        },
        {"type": "message", "role": "assistant", "turnId": turn_id},
    ]


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param([], (0, False), id="empty"),
        pytest.param(
            [
                *_wake("w1"),
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "u",
                },
                {"type": "message", "role": "assistant", "turnId": "u"},
                *_wake("w2"),
            ],
            (1, True),
            id="since-the-user-wrote",
        ),
        pytest.param(
            [
                *_wake("w1"),
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "loop",
                    "userDisplayContent": {
                        "content": [{"type": "agere.scheduled_loop"}]
                    },
                },
                *_wake("w2"),
            ],
            (2, False),
            id="a-scheduled-loop-is-not-the-user",
        ),
        pytest.param(
            [
                {
                    "type": "message",
                    "role": "user",
                    "source": "turn_start",
                    "turnId": "u",
                },
                *_wake("w1"),
                {"type": "message", "role": "assistant", "turnId": "continuation"},
                {"type": "message", "role": "assistant", "turnId": "retry"},
            ],
            (1, True),
            id="a-turn-without-input-is-not-a-wake",
        ),
    ],
)
def test_wake_turns_count_the_auto_fix_turns_since_the_user_wrote(
    entries: list[dict[str, object]], expected: tuple[int, bool]
) -> None:
    assert wake_turns_since_user(entries) == expected


@pytest.mark.parametrize(
    ("branch", "dirty", "push_url", "expected"),
    [
        pytest.param("fix/login", False, None, True, id="on-branch"),
        pytest.param("main", False, None, False, id="other-branch"),
        pytest.param("fix/login", True, None, False, id="dirty"),
        pytest.param(
            "fix/login",
            False,
            "https://github.com/someone/r.git",
            False,
            id="pushes-to-a-fork",
        ),
        pytest.param(
            "fix/login", False, "git@github-work:o/r.git", True, id="ssh-host-alias"
        ),
        pytest.param(
            "fix/login",
            False,
            "ssh://git@ssh.github.com:443/o/r.git",
            True,
            id="ssh-over-https-port",
        ),
        pytest.param(
            "fix/login", False, "git@gitlab.example:o/r.git", False, id="gitlab-host"
        ),
        pytest.param(
            "fix/login",
            False,
            "https://git.example/o/sub/r.git",
            False,
            id="gitlab-subgroup",
        ),
        pytest.param(
            "fix/login", False, "git@bitbucket.org:o/r.git", False, id="bitbucket"
        ),
    ],
)
def test_the_checkout_guard_reads_the_branch_the_worktree_and_the_push_remote(
    tmp_path: Path, branch: str, dirty: bool, push_url: str | None, expected: bool
) -> None:
    repo = Repo.init(tmp_path, initial_branch=branch)
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    repo.create_remote("origin", "https://github.com/o/r.git")
    if push_url is not None:
        repo.create_remote("fork", push_url)
        repo.config_writer().set_value("remote", "pushDefault", "fork").release()
    (tmp_path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    if dirty:
        (tmp_path / "file.txt").write_text("changed\n")

    assert (
        subscriptions_module._checkout_matches(
            str(tmp_path), _snapshot(), cast(Any, None)
        )
        is expected
    )


class _Attachable:
    def __init__(
        self,
        *,
        held: bool,
        host: str = "github.com",
        shown: list[GitHubPullRequestDetails] | None = None,
    ) -> None:
        self.held = held
        self.host = host
        self.shown = [_details()] if shown is None else shown
        self.asked: list[GitHubPullRequestRef] = []

    def watched(self) -> list[tuple[str, GitHubPullRequestDetails]]:
        return [
            (f"github.com/o/r/pull/{details.pull_request_number}", details)
            for details in self.shown
        ]

    async def attach_github_pull_request(
        self, ref: GitHubPullRequestRef, *, attach_missing: bool = True
    ) -> tuple[Any, bool]:
        number = ref.number
        self.asked.append(ref)
        if not self.held and not attach_missing:
            raise PullRequestAttachError("This session does not show it")
        if not self.held and all(
            details.pull_request_number != number for details in self.shown
        ):
            self.shown.append(_details(number))
        artifact = SimpleNamespace(
            external_key=f"{self.host}/o/r/pull/{number}",
            external_url=f"https://{self.host}/o/r/pull/{number}",
            details=_details(),
        )
        return artifact, not self.held


class _Cache:
    def __init__(self) -> None:
        self.entries: dict[str, CachedPullRequest] = {}
        self.source_repository = "o/r"
        self.reads: list[str] = []

    def get(self, key: str) -> CachedPullRequest | None:
        return self.entries.get(key)

    def set_subscribed(self, _keys: object) -> None:
        pass

    async def read_now(self, key: str, _details: object) -> None:
        self.reads.append(key)
        self.entries[key] = CachedPullRequest(
            external_key=key,
            snapshot=replace(_snapshot(), source_repository=self.source_repository),
            read_at="T",
            full_read_at="T",
        )


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> _Cache:
    fake = _Cache()
    monkeypatch.setattr(subscriptions_module, "pull_request_cache", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def gh_resolves_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pr_auto_fix_module, "find_cli_binary", lambda _name: "gh")
    monkeypatch.setattr(
        pr_auto_fix_module,
        "resolve_github_pull_request_number",
        lambda _gh, _cwd, number: f"https://github.com/o/r/pull/{number}",
    )


def _opened_by_user(monkeypatch: pytest.MonkeyPatch, own: bool) -> list[str]:
    asked: list[str] = []

    def authored(pull_request: str, _cwd: object) -> bool:
        asked.append(pull_request)
        return own

    monkeypatch.setattr(subscriptions_module, "authored_by_gh_account", authored)
    return asked


def _checkout_branch_has(monkeypatch: pytest.MonkeyPatch, number: int | None) -> None:
    def resolve(_gh: str, _cwd: str, asked: int | None) -> str:
        if asked is not None:
            return f"https://github.com/o/r/pull/{asked}"
        if number is None:
            raise ForgeSyncError("gh pr view: no pull requests found for branch")
        return f"https://github.com/o/r/pull/{number}"

    monkeypatch.setattr(
        pr_auto_fix_module, "resolve_github_pull_request_number", resolve
    )


def _committed_repo(
    path: Path, branch: str = "main", origin: str = "git@github.com:o/r.git"
) -> Repo:
    repo = Repo.init(path, initial_branch=branch)
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    repo.create_remote("origin", origin)
    (path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    return repo


_MOVE = "`enter_worktree` and branch `fix/login`"


@pytest.mark.parametrize(
    ("origin", "push_to_fork", "setup", "repository", "advice"),
    [
        pytest.param("o/r", False, "none", "o/r", _MOVE, id="move"),
        pytest.param(
            "o/r", False, "dirty", "o/r", "commit or stash", id="dirty-on-the-branch"
        ),
        pytest.param(
            "o/r", False, "elsewhere", "o/r", "is checked out at", id="other-worktree"
        ),
        pytest.param(
            "o/r", False, "none", "fork/r", "`gh pr checkout`", id="fork-not-origin"
        ),
        pytest.param("fork/r", False, "none", "fork/r", _MOVE, id="fork-is-origin"),
        pytest.param(
            "o/r",
            True,
            "dirty",
            "me/r",
            "commit or stash",
            id="pushes-to-the-fork-dirty-on-the-branch",
        ),
        pytest.param(
            "o/r", True, "local", "me/r", _MOVE, id="pushes-to-the-fork-local-branch"
        ),
        pytest.param(
            "x/y",
            False,
            "local",
            "o/r",
            "`gh pr checkout`",
            id="another-repository-local-branch",
        ),
        pytest.param(
            "x/y",
            False,
            "clean",
            "o/r",
            "`gh pr checkout`",
            id="another-repository-on-the-branch",
        ),
        pytest.param(
            "x/y",
            False,
            "dirty",
            "o/r",
            "`gh pr checkout`",
            id="another-repository-dirty-on-the-branch",
        ),
        pytest.param(
            "o/r",
            True,
            "none",
            "me/r",
            "`gh pr checkout`",
            id="pushes-to-the-fork-no-local-branch",
        ),
    ],
)
def test_the_agent_hears_a_move_that_lets_auto_fix_act(
    tmp_path: Path,
    origin: str,
    push_to_fork: bool,
    setup: str,
    repository: str,
    advice: str,
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    repo = _committed_repo(checkout, origin=f"git@github.com:{origin}.git")
    if push_to_fork:
        repo.create_remote("mine", "git@github.com:me/r.git")
        repo.config_writer().set_value("remote", "pushDefault", "mine").release()
    if setup in ("dirty", "clean"):
        repo.git.checkout("-b", "fix/login")
    if setup == "dirty":
        (checkout / "file.txt").write_text("changed\n")
    if setup == "local":
        repo.git.branch("fix/login")
    if setup == "elsewhere":
        repo.git.worktree("add", "-b", "fix/login", str(tmp_path / "other"))

    message = subscriptions_module._move_advice(
        str(checkout), "fix/login", repository, cast(Any, None)
    )

    assert advice in message
    if advice != _MOVE:
        assert "`enter_worktree` and branch" not in message


def test_a_session_asked_to_reach_the_checkout_hears_to_move_itself(
    tmp_path: Path,
) -> None:
    _committed_repo(tmp_path)

    message = subscriptions_module._move_advice(
        str(tmp_path), "fix/login", "o/r", cast(Any, None), moves_itself=True
    )

    assert message == (
        "Move there with `enter_worktree` and branch `fix/login`, then tell the user."
    )


def test_the_client_projection_reduces_subscriptions_updated() -> None:
    projection = ClientProjection(
        PublicSessionState(
            event_id=0,
            session=PublicSession(
                id="s1", status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
            history=[],
            turns=[],
            active_callbacks=[],
        )
    )
    params = SubscriptionsUpdatedParams(
        event_id=1,
        session_id="s1",
        emitted_at=1,
        available=True,
        subscriptions=[
            PublicSubscription(external_key=KEY, enabled=True, state="active")
        ],
    )

    event = projection.consume(
        Notification(
            method="subscriptions/updated",
            params=params.model_dump(mode="json", by_alias=True),
        )
    )

    assert isinstance(event, SubscriptionsUpdated)
    assert event.available is True
    assert event.subscriptions[0].external_key == KEY
    assert projection.last_event_id == 1


def _read(session_id: str, snapshot: PullRequestSnapshot, key: str = KEY) -> Read:
    return Read(
        session_id=session_id,
        entry=CachedPullRequest(
            external_key=key, snapshot=snapshot, read_at="T", full_read_at="T"
        ),
        changed=False,
        local=True,
    )


async def _attention_asked(
    tmp_path: Path, session_id: str, *, loaded: bool
) -> list[str]:
    asked: list[str] = []
    attention = SubscriptionAttention(
        lambda _method, params: asked.append(params.session_id),
        loaded=lambda _session_id: loaded,
    )
    await attention.scan(
        str(tmp_path),
        lambda _session_id: asyncio.sleep(0, True),
        lambda _session_id: None,
    )
    attention.read(_read(session_id, _snapshot()))
    for task in list(attention._tasks):
        await task
    return asked


def _logging_config(*, enabled: bool) -> Any:
    return SimpleNamespace(session_logging=SimpleNamespace(enabled=enabled))


async def _watch_subscribed(host: SimpleNamespace, attention: object) -> None:
    host._scan_subscribed_sessions = partial(
        UnifiedHarnessBackendHostAdapter._scan_subscribed_sessions, cast(Any, host)
    )
    await UnifiedHarnessBackendHostAdapter._watch_subscribed_sessions(
        cast(Any, host), cast(Any, attention)
    )


@pytest.mark.asyncio
async def test_the_watch_waits_for_a_desktop_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rebuild(_storage_root: str) -> None:
        return None

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    available = iter([False, True])
    calls: list[str] = []

    class _Attention:
        def stop_watching(self, _unwatch: object) -> None:
            calls.append("stop")

        async def scan(
            self, _storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            calls.append("scan")
            raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: next(available),
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=no_rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert calls == ["stop", "scan"]


@pytest.mark.asyncio
async def test_a_failed_scan_does_not_end_the_watch_of_subscribed_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_rebuild(_storage_root: str) -> None:
        return None

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    scans: list[str] = []

    class _Attention:
        async def scan(
            self, storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            scans.append(storage_root)
            if len(scans) == 1:
                raise OSError("index unreadable")
            if len(scans) == 3:
                raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=no_rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert scans == ["/store"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime", "available"), [("local", True), ("target", True), ("future", False)]
)
async def test_an_unloaded_session_offers_auto_fix_on_the_runtimes_agere_opens(
    tmp_path: Path, runtime: str, available: bool
) -> None:
    session_dir = tmp_path / "unified" / "s1"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(json.dumps({"runtime": runtime}))
    host = SimpleNamespace(_auto_fix_available=lambda context: True)

    offered = await UnifiedHarnessBackendHostAdapter._stored_auto_fix_available(
        cast(Any, host), cast(Any, SimpleNamespace(storage_root=str(tmp_path))), "s1"
    )

    assert offered is available


@pytest.mark.asyncio
async def test_a_throwaway_storage_root_leaves_the_index_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuilds: list[str] = []

    async def rebuild(storage_root: str) -> None:
        rebuilds.append(storage_root)

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/tmp/x", config=_logging_config(enabled=False)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=rebuild),
    )

    await _watch_subscribed(host, None)

    assert rebuilds == []


@pytest.mark.asyncio
async def test_a_failed_first_index_rebuild_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuilds: list[str] = []

    async def rebuild(storage_root: str) -> None:
        rebuilds.append(storage_root)
        if len(rebuilds) == 1:
            raise OSError("index locked")

    monkeypatch.setattr(adapter_module, "_SUBSCRIBED_SESSIONS_SCAN_SECONDS", 0)
    scans: list[str] = []

    class _Attention:
        async def scan(
            self, storage_root: str, _watch: object, _unwatch: object
        ) -> None:
            scans.append(storage_root)
            raise asyncio.CancelledError

    async def read_context(_options: object) -> Any:
        return SimpleNamespace(
            storage_root="/store", config=_logging_config(enabled=True)
        )

    host = SimpleNamespace(
        _read_context=read_context,
        _launched_from_desktop=lambda: True,
        _unwatch_subscribed=lambda _session_id: None,
        _subscription_index_rebuild=SimpleNamespace(rebuild_once=rebuild),
    )

    with pytest.raises(asyncio.CancelledError):
        await _watch_subscribed(host, _Attention())

    assert rebuilds == ["/store", "/store"]
    assert scans == ["/store"]


def _closed_as(state: Literal["merged", "closed"]) -> PullRequestSnapshot:
    return replace(_snapshot(failing=()), state=state)


def _cached(key: str, state: Literal["open", "merged", "closed"]) -> CachedPullRequest:
    snapshot = replace(_snapshot(failing=()), state=state)
    return CachedPullRequest(
        external_key=key, snapshot=snapshot, read_at="T", full_read_at="T"
    )


@pytest.mark.asyncio
async def test_a_stored_session_can_be_checked_for_archive_on_merge(
    tmp_path: Path,
) -> None:
    session_dir = tmp_path / "unified" / "s1"

    response = await set_stored_subscription(
        session_dir,
        SubscriptionsSetParams(
            session_id="s1", external_key=KEY, archive_on_merge=True
        ),
        watched=[(KEY, _details())],
        auto_fixable=[],
        archived=False,
    )

    assert response.subscription.archive_on_merge is True
    assert response.subscription.enabled is False
    assert (await subscription_index().subscribed_sessions())["s1"] == frozenset({KEY})
    with pytest.raises(SessionBackendError):
        await set_stored_subscription(
            session_dir,
            SubscriptionsSetParams(
                session_id="s1", external_key=KEY, archive_on_merge=True
            ),
            watched=[(KEY, _details())],
            auto_fixable=[],
            archived=True,
        )


def test_the_scan_lists_every_session_and_the_unarchived_subscribed_ones(
    tmp_path: Path,
) -> None:
    unified = tmp_path / "unified"
    for name in ("plain", "subscribed", "archived"):
        (unified / name).mkdir(parents=True)
    (unified / "subscribed" / "subscriptions.json").write_text("{}")
    (unified / "archived" / "subscriptions.json").write_text("{}")
    (unified / "archived" / "meta.json").write_text(
        json.dumps({
            "session_id": "archived",
            "start_time": "2026-11-03T10:00:00+00:00",
            "end_time": None,
            "git_commit": None,
            "git_branch": None,
            "environment": {},
            "username": "dev",
            "archived_at": "2026-11-03T11:00:00+00:00",
        })
    )

    found = scan_sessions(str(tmp_path))

    assert sorted(Path(folder).name for folder in found["scanned"]) == [
        "archived",
        "plain",
        "subscribed",
    ]
    assert found["subscribed"] == [str(unified / "subscribed")]


@pytest.mark.asyncio
async def test_the_index_is_rebuilt_once_per_storage_root(tmp_path: Path) -> None:
    runs: list[str] = []

    class _Worker:
        def add_jobs(self, _job_set: str) -> None:
            pass

        async def run(self, job: str, args: dict[str, str]) -> dict[str, list[str]]:
            runs.append(job)
            return scan_sessions(args["storage_root"])

    rebuild = SubscriptionIndexRebuild(cast(Any, _Worker()))

    await rebuild.rebuild_once(str(tmp_path))
    await rebuild.rebuild_once(str(tmp_path))

    assert runs == ["subscriptions.scan"]


def _auto_fix_events(
    telemetry_events: list[dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    keys = (
        "session_id",
        "subscription_id",
        "event_kind",
        "verdict",
        "event_kinds",
        "nb_events",
        "pause_reason",
    )
    return [
        (
            event["event_name"].removeprefix("agere.auto_fix."),
            {
                key: event["properties"][key]
                for key in keys
                if key in event["properties"]
            },
        )
        for event in telemetry_events
        if event["event_name"].startswith("agere.auto_fix.")
    ]


LONG_AGO = "2026-11-01T09:00:00Z"


@pytest.fixture
def in_worktree(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool | None]:
    checkout: dict[str, bool | None] = {"linked": True, "authored": True}
    monkeypatch.setattr(
        subscriptions_module,
        "_in_linked_worktree",
        lambda _cwd, _trust: checkout["linked"],
    )
    monkeypatch.setattr(
        subscriptions_module,
        "gh_account_authorship",
        lambda _url, _cwd: checkout["authored"],
    )
    return checkout


def _read_of(
    snapshot: PullRequestSnapshot, *, head_repository_read: bool = True
) -> CachedPullRequest:
    return CachedPullRequest(
        external_key=KEY,
        snapshot=snapshot,
        read_at="T",
        full_read_at="T",
        head_repository_read=head_repository_read,
    )


class _GitHubAutoMerge:
    def __init__(
        self,
        *,
        reads_back: bool | None = None,
        refuses: str = "",
        transient: bool = False,
    ) -> None:
        self.reads_back = reads_back
        self.refuses = refuses
        self.transient = transient
        self.calls: list[tuple[str, bool]] = []
        self.watched_lock: asyncio.Lock | None = None
        self.locked_during_calls: list[bool] = []
        self.answers: asyncio.Event | None = None

    async def __call__(self, artifact: Any, *, enabled: bool) -> Any:
        self.calls.append((artifact.external_key, enabled))
        if self.watched_lock is not None:
            self.locked_during_calls.append(self.watched_lock.locked())
        if self.answers is not None:
            await self.answers.wait()
        if self.refuses:
            raise AutoMergeError(self.refuses, refused=not self.transient)
        read = enabled if self.reads_back is None else self.reads_back
        return SimpleNamespace(details=SimpleNamespace(is_auto_merge_enabled=read))


def _github_auto_merge(
    monkeypatch: pytest.MonkeyPatch, github: _GitHubAutoMerge
) -> _GitHubAutoMerge:
    monkeypatch.setattr(subscriptions_module, "set_auto_merge", github)
    return github


def _checks(**statuses: str) -> ChecksSummary:
    return ChecksSummary(
        state="fail",
        checked_at="T",
        checks=[
            CheckStatus(name=name, status=cast(Any, status), url="")
            for name, status in statuses.items()
        ],
    )


def _review(review_id: int, state: str) -> Review:
    return Review(
        id=review_id,
        body="Please rename this.",
        url=f"https://github.com/o/r/pull/1#pullrequestreview-{review_id}",
        author_login="someone",
        author_type="User",
        author_association="MEMBER",
        state=state,
    )


def _thread(*comments: ReviewComment, resolved: bool = False) -> PullRequestActivity:
    return PullRequestActivity(
        head_sha="abc123", threads=(ReviewThread(resolved=resolved, comments=comments),)
    )


@pytest.mark.parametrize(
    ("handled", "snapshot", "expected"),
    [
        pytest.param([], _snapshot(), None, id="nothing-handled"),
        pytest.param(["check_failed:old:lint"], _snapshot(), False, id="still-failing"),
        pytest.param(
            ["check_failed:old:lint"],
            replace(_snapshot(), checks=None),
            None,
            id="checks-unread",
        ),
        pytest.param(
            ["check_failed:old:lint"],
            _snapshot(failing=("test",)),
            None,
            id="not-reported-yet",
        ),
        pytest.param(
            ["conflicting:old"],
            _snapshot(conflicting=True),
            False,
            id="still-conflicting",
        ),
        pytest.param(["conflicting:old"], _snapshot(), True, id="conflict-lifted"),
        pytest.param(
            ["conflicting:old"],
            replace(_snapshot(), merge_status=None),
            None,
            id="merge-status-unknown",
        ),
        pytest.param(["review:5"], _snapshot(), None, id="review-out-of-reach"),
        pytest.param(
            ["review_comment:5"], _snapshot(), None, id="comment-out-of-reach"
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123", reviews=(_review(5, "DISMISSED"),)
                ),
            ),
            True,
            id="review-no-longer-asks-for-changes",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123",
                    reviews=(_review(5, "CHANGES_REQUESTED"), _review(6, "APPROVED")),
                ),
            ),
            True,
            id="review-superseded-by-its-author",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123",
                    reviews=(_review(5, "CHANGES_REQUESTED"), _review(6, "COMMENTED")),
                ),
            ),
            False,
            id="review-followed-by-a-thread-reply-of-its-author",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123",
                    reviews=(
                        _review(5, "CHANGES_REQUESTED"),
                        _review(6, "CHANGES_REQUESTED"),
                    ),
                ),
            ),
            False,
            id="review-followed-by-another-change-request",
        ),
        pytest.param(
            ["review:5"],
            replace(
                _snapshot(),
                activity=PullRequestActivity(
                    head_sha="abc123", reviews=(_review(5, "CHANGES_REQUESTED"),)
                ),
            ),
            False,
            id="review-still-asks-for-changes",
        ),
        pytest.param(
            ["review_comment:5"],
            replace(_snapshot(), activity=None),
            None,
            id="activity-unread",
        ),
        pytest.param(
            ["unknown:5", "check_failed:old:lint"],
            _snapshot(),
            False,
            id="one-still-failing",
        ),
        pytest.param(
            ["unknown:5", "check_failed:old:lint"],
            replace(_snapshot(), state="closed"),
            True,
            id="closed",
        ),
        pytest.param(["unknown:5"], _snapshot(), None, id="unknown-kind"),
    ],
)
def test_wake_progress_reads_what_the_pull_request_solved(
    handled: list[str], snapshot: PullRequestSnapshot, expected: bool | None
) -> None:
    assert wake_progress(handled, snapshot) is expected
