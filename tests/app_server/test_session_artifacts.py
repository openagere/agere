"""Tests for the session artifact service (agere.app_server._session_artifacts)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Literal, NoReturn, cast
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import pytest

from agere.app_server._config_changes import ConfigChanges
from agere.app_server._dispatch import RequestFailure
from agere.app_server._listed_rows import ListedRows
from agere.app_server._mcp_auth import MCPAuthenticationService
from agere.app_server._plugin_mcp import PluginMCPCatalog
from agere.app_server._session_artifacts import (
    ArtifactRequestHandler,
    PullRequestAttachError,
    SessionArtifactService,
    to_public_artifact,
)
from agere.app_server._session_backend_port import (
    ResolvedMCPCatalog,
    SessionBackendError,
)
from agere.app_server._session_hosts import NO_SESSION_HOSTS
from agere.app_server._session_lease_poll import SharedSessionLeases
from agere.app_server._skill_watch import SharedSkillWatch
from agere.app_server.events import (
    ArtifactCreated,
    ArtifactUpdated,
    ClientProjection,
    _parse_event_params,
)
from agere.app_server.models import IdleSessionStatus, PublicSession, PublicSessionState
from agere.app_server.protocol import (
    ArtifactCreatedParams,
    ArtifactsListResponse,
    ArtifactsRunActionParams,
    DismissArtifactAction,
    EmptyResponse,
    Notification,
    ProtocolErrorCode,
    PublicGitHubPullRequestDetails,
    PublicGitLabMergeRequestDetails,
    SubscriptionsSetParams,
)
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.git.forge_sync import GitHubPullRequestRef
from agere.core.session.artifact_detector import (
    CheckedOutPullRequest,
    DetectedPullRequest,
)
from agere.core.session.artifacts import (
    ChecksSummary,
    GitHubPullRequestArtifact,
    GitHubPullRequestDetails,
    GitLabMergeRequestArtifact,
    SessionArtifact,
)
from agere.core.session.session_loader import SessionLoader
from agere.core.tools.mcp.registry import MCPRegistry
from agere.core.tools.permissions import PermissionStore
from agere.core.trusted_folders import TrustedFoldersManager
from agere.core.types import SessionMetadata
from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.conftest import build_test_agere_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.process_services import fake_process_services

SESSION_ID = "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5b"

GH_COMMAND = "gh pr create --title 'Fix login' --body 'details'"
GH_STDOUT = "https://github.com/mistralai/agere/pull/123\n"
GLAB_COMMAND = "glab mr create -t 'Add feature'"
GLAB_STDOUT = "https://gitlab.com/team/project/-/merge_requests/7\n"


def _write_metadata(
    session_dir: Path, *, artifacts: list | None = None, session_id: str = SESSION_ID
) -> SessionMetadata:
    metadata = SessionMetadata(
        session_id=session_id,
        start_time="2026-10-13T10:00:00+00:00",
        end_time=None,
        git_commit=None,
        git_branch=None,
        environment={},
        username="tester",
        artifacts=artifacts or [],
    )
    (session_dir / "meta.json").write_text(
        json.dumps(metadata.model_dump(mode="json"), indent=2), encoding="utf-8"
    )
    return metadata


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    session_dir = tmp_path / "sessions" / SESSION_ID
    session_dir.mkdir(parents=True)
    _write_metadata(session_dir)
    return session_dir


@pytest.fixture
def service(session_dir: Path) -> SessionArtifactService:
    return SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)


class _GitHub:
    """GitHub as the pull request cache reads it: every PR answers
    ``snapshot``, or fails when it is ``None`` (as when the CLI is missing).

    Every check answers a new fingerprint, so each read is a full read.
    """

    def __init__(self) -> None:
        from agere.core.git.forge_sync import PullRequestSnapshot

        self.snapshot: PullRequestSnapshot | None = None
        self.reads = 0
        self._fingerprints = iter(range(1_000_000))

    def checks(self, gh_path, host, refs, subscribed=frozenset()):
        from agere.core.git.forge_sync import PullRequestFingerprint

        return {
            ref: PullRequestFingerprint(f"fingerprint-{next(self._fingerprints)}")
            for ref in refs
        }, None

    def full(self, gh_path, host, refs, checked_at, subscribed=frozenset()):
        from agere.core.git.forge_sync import ForgeSyncError

        self.reads += len(refs)
        snapshot = self.snapshot
        return {
            ref: ForgeSyncError("stubbed: no provider read")
            if snapshot is None
            else snapshot
            for ref in refs
        }, None


@pytest.fixture(autouse=True)
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    """Keep real provider reads out of the tests: every new artifact is read
    from its provider, and the default answer is a failed read (the artifact
    stands with its partial data). Tests that need a status set
    ``github.snapshot``.
    """
    from agere.app_server import _pull_request_cache as cache_module

    fake = _GitHub()
    monkeypatch.setattr(cache_module, "read_github_checks", fake.checks)
    monkeypatch.setattr(cache_module, "read_github_pull_requests", fake.full)
    monkeypatch.setattr(cache_module, "find_cli_binary", lambda name: name)
    return fake


class TestCreatesArtifact:
    @pytest.mark.asyncio
    async def test_the_title_comes_from_the_provider(
        self, service: SessionArtifactService, github: _GitHub
    ):
        # The command passes the title through a heredoc: only the provider
        # knows it.
        github.snapshot = _snapshot(title="feat: heredoc title")
        command = "gh pr create --title \"$(cat <<'EOF'\nfeat: heredoc title\nEOF\n)\""
        [artifact] = await service.on_shell_effect(command, GH_STDOUT, "", "completed")
        assert to_public_artifact(artifact).display_title == "feat: heredoc title"

    @pytest.mark.asyncio
    async def test_github_pr(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert isinstance(artifact, GitHubPullRequestArtifact)
        assert artifact.provider == "github"
        assert artifact.session_id == SESSION_ID
        assert artifact.external_key == "github.com/mistralai/agere/pull/123"
        assert artifact.external_url == "https://github.com/mistralai/agere/pull/123"
        # The provider read fails in these tests: no title until it succeeds.
        assert artifact.display_title is None
        assert artifact.viewed_at is None
        assert artifact.details is not None
        assert artifact.details.repo_host == "github.com"
        assert artifact.details.repo_owner == "mistralai"
        assert artifact.details.repo_name == "agere"
        assert artifact.details.pull_request_number == 123
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_loop_creating_two_prs_records_both(
        self, service: SessionArtifactService
    ):
        artifacts = await service.on_shell_effect(
            "for b in a b; do gh pr create --head $b; done",
            "https://github.com/mistralai/agere/pull/1\n"
            "https://github.com/mistralai/agere/pull/2\n",
            "",
            "completed",
        )
        assert [a.external_key for a in artifacts] == [
            "github.com/mistralai/agere/pull/1",
            "github.com/mistralai/agere/pull/2",
        ]
        assert len(service.list_artifacts()) == 2

    @pytest.mark.asyncio
    async def test_listed_prs_before_a_creation_are_not_recorded(
        self, service: SessionArtifactService
    ):
        artifacts = await service.on_shell_effect(
            "gh pr list --json url --jq '.[].url' && gh pr create --fill",
            "https://github.com/mistralai/agere/pull/1\n"
            "https://github.com/mistralai/agere/pull/2\n"
            "https://github.com/mistralai/agere/pull/3\n",
            "",
            "completed",
        )
        assert [a.external_key for a in artifacts] == [
            "github.com/mistralai/agere/pull/3"
        ]

    @pytest.mark.asyncio
    async def test_github_pr_draft(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            "gh pr create --draft", GH_STDOUT, "", "completed"
        )
        assert artifact.details is not None
        assert artifact.details.state == "draft"

    @pytest.mark.asyncio
    async def test_github_enterprise_host(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND,
            "https://github.mycompany.com/org/repo/pull/9\n",
            "",
            "completed",
        )
        assert artifact.external_key == "github.mycompany.com/org/repo/pull/9"
        assert artifact.details is not None
        assert artifact.details.repo_host == "github.mycompany.com"

    @pytest.mark.asyncio
    async def test_gitlab_mr_with_repo_id(
        self, service: SessionArtifactService, monkeypatch
    ):
        """repo_id resolved via glab api → external key uses the numeric id."""
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        [artifact] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert isinstance(artifact, GitLabMergeRequestArtifact)
        assert artifact.provider == "gitlab"
        assert artifact.external_key == "gitlab.com/4242/merge_requests/7"
        assert artifact.display_title is None
        assert artifact.details is not None
        assert artifact.details.repo_host == "gitlab.com"
        assert artifact.details.repo_id == 4242
        assert artifact.details.project_path == "team/project"
        assert artifact.details.merge_request_iid == 7
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_gitlab_mr_repo_id_fallback(
        self, service: SessionArtifactService, monkeypatch
    ):
        """glab unavailable → external key falls back to project_path."""
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=None),
        )
        [artifact] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert isinstance(artifact, GitLabMergeRequestArtifact)
        assert artifact.external_key == "gitlab.com/team/project/-/merge_requests/7"
        assert artifact.details is not None
        assert artifact.details.repo_id is None

    @pytest.mark.asyncio
    async def test_gitlab_dash_d_is_description_not_draft(
        self, service: SessionArtifactService, monkeypatch
    ):
        """glab -d means --description; the MR is not a draft."""
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=None),
        )
        [artifact] = await service.on_shell_effect(
            'glab mr create -d "my description"', GLAB_STDOUT, "", "completed"
        )
        assert artifact.details is not None
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_github_enterprise_uppercase_host_lowercased(
        self, service: SessionArtifactService
    ):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, "https://GitHub.COM/Org/Repo/pull/5\n", "", "completed"
        )
        assert artifact.external_key == "github.com/org/repo/pull/5"

    @pytest.mark.asyncio
    async def test_artifact_id_is_uuid(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert UUID(artifact.id).version == 5

    @pytest.mark.asyncio
    async def test_two_services_give_the_same_pr_the_same_id(self, session_dir: Path):
        first = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)
        second = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)

        [a] = await first.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        [b] = await second.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert a.id == b.id

    @pytest.mark.asyncio
    async def test_another_session_gets_another_id(self, tmp_path: Path):
        ids = []
        for session_id in (SESSION_ID, "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5c"):
            session_dir = tmp_path / session_id
            session_dir.mkdir()
            service = SessionArtifactService(
                session_id=session_id, session_dir=session_dir
            )
            [artifact] = await service.on_shell_effect(
                GH_COMMAND, GH_STDOUT, "", "completed"
            )
            ids.append(artifact.id)

        assert ids[0] != ids[1]

    @pytest.mark.asyncio
    async def test_url_in_stderr(self, service: SessionArtifactService):
        """gh prints the URL on stderr in some flows."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND,
            "",
            "remote: View the PR at https://github.com/org/repo/pull/3\n",
            "completed",
        )
        assert artifact.external_key == "github.com/org/repo/pull/3"

    @pytest.mark.asyncio
    async def test_no_title_in_command(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            "gh pr create --fill", GH_STDOUT, "", "completed"
        )
        assert artifact.display_title is None


class TestIgnoresNonArtifacts:
    @pytest.mark.asyncio
    async def test_non_pr_command(self, service: SessionArtifactService):
        assert (
            await service.on_shell_effect(
                "git push origin main", GH_STDOUT, "", "completed"
            )
            == []
        )

    @pytest.mark.asyncio
    async def test_pr_list_command(self, service: SessionArtifactService):
        assert (
            await service.on_shell_effect("gh pr list", GH_STDOUT, "", "completed")
            == []
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["running", "pending", "cancelled", "skipped"])
    async def test_non_terminal_status(
        self, service: SessionArtifactService, status: str
    ):
        assert await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", status) == []

    @pytest.mark.asyncio
    async def test_failed_status_still_detected(self, service: SessionArtifactService):
        """A non-zero exit can still carry the URL (e.g. wrapper post-hook failed)."""
        [artifact] = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "failed")

    @pytest.mark.asyncio
    async def test_no_url_in_output(self, service: SessionArtifactService):
        assert (
            await service.on_shell_effect(
                GH_COMMAND, "Creating pull request...", "", "completed"
            )
            == []
        )

    @pytest.mark.asyncio
    async def test_empty_command(self, service: SessionArtifactService):
        assert await service.on_shell_effect("", GH_STDOUT, "", "completed") == []


class TestDedup:
    @pytest.mark.asyncio
    async def test_duplicate_pr_not_recreated(self, service: SessionArtifactService):
        [first] = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        second = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        assert second == []
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_pr_stored_under_another_key_form_not_recreated(
        self, service: SessionArtifactService
    ):
        [first] = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        legacy = first.model_copy(
            update={"external_key": "github.com/MistralAI/agere/pull/123"}
        )
        service._artifacts = {legacy.external_key: legacy}

        second = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert second == []
        assert [a.id for a in service.list_artifacts()] == [first.id]

    @pytest.mark.asyncio
    async def test_same_pr_different_title_not_recreated(
        self, service: SessionArtifactService
    ):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        second = await service.on_shell_effect(
            "gh pr create --title 'Other'", GH_STDOUT, "", "completed"
        )
        assert second == []

    @pytest.mark.asyncio
    async def test_two_different_prs_both_recorded(
        self, service: SessionArtifactService
    ):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        [_] = await service.on_shell_effect(
            GH_COMMAND, "https://github.com/mistralai/agere/pull/124\n", "", "completed"
        )
        assert len(service.list_artifacts()) == 2

    @pytest.mark.asyncio
    async def test_gitlab_path_then_repo_id_key_is_same_mr(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        """A later glab api success must not store the same MR twice."""
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(side_effect=[None, 4242]),
        )
        [first] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        second = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert first.external_key == "gitlab.com/team/project/-/merge_requests/7"
        assert second == []
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_gitlab_repo_id_then_path_key_is_same_mr(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        """A later unresolved glab api must not store the same MR twice."""
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(side_effect=[4242, None]),
        )
        [first] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        second = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        assert first.external_key == "gitlab.com/4242/merge_requests/7"
        assert second == []
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_enriched_new_artifact_is_not_its_own_duplicate(
        self, service: SessionArtifactService, github: _GitHub
    ):
        """Enrich-from-birth must not defeat the dedup check.

        The birth enrichment applies the provider snapshot before the dedup
        check runs; applying it used to insert the artifact as a side
        effect, so the check found the artifact itself and skipped the
        recording — no persist, no created notification.
        """
        github.snapshot = _snapshot()
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        # The enrichment fetch succeeded, so the snapshot really applies.
        details = to_public_artifact(artifact).details
        assert details is not None
        assert details.source_branch == "fix/login"
        assert len(service.list_artifacts()) == 1
        # A genuine duplicate is still deduplicated.
        second = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        assert second == []
        assert len(service.list_artifacts()) == 1


class TestLoadAndList:
    @pytest.mark.asyncio
    async def test_list_artifacts_sorted_by_discovered_at(
        self, service: SessionArtifactService
    ):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        await service.on_shell_effect(
            GH_COMMAND, "https://github.com/mistralai/agere/pull/124\n", "", "completed"
        )
        artifacts = service.list_artifacts()
        assert len(artifacts) == 2
        assert artifacts[0].discovered_at <= artifacts[1].discovered_at


class TestPersistence:
    @pytest.mark.asyncio
    async def test_persistence_preserves_other_metadata_fields(
        self, service: SessionArtifactService, session_dir: Path
    ):
        """Read-modify-write must not clobber unrelated meta.json fields."""
        metadata_path = session_dir / "meta.json"
        raw = json.loads(metadata_path.read_text(encoding="utf-8"))
        raw["title"] = "My session"
        metadata_path.write_text(json.dumps(raw), encoding="utf-8")

        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        after = json.loads(metadata_path.read_text(encoding="utf-8"))
        assert after["title"] == "My session"
        assert after["session_id"] == SESSION_ID
        assert len(after["artifacts"]) == 1

    @pytest.mark.asyncio
    async def test_corrupted_meta_json_does_not_raise(self, session_dir: Path):
        """B9: a corrupted meta.json must not break artifact creation."""
        (session_dir / "meta.json").write_text("not json {{{", encoding="utf-8")
        service = SessionArtifactService(session_id=SESSION_ID, session_dir=session_dir)

        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        # In-memory copy survives even though persistence failed.
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_missing_meta_json_skips_persist(self, tmp_path: Path):
        """Session not yet persisted → artifact kept in memory, no raise."""
        empty_dir = tmp_path / "empty-session"
        empty_dir.mkdir()
        service = SessionArtifactService(session_id=SESSION_ID, session_dir=empty_dir)

        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_persisted_shape_matches_contract(
        self, service: SessionArtifactService, session_dir: Path
    ):
        """The persisted JSON carries the Code Web contract field names."""
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        raw = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        (entry,) = raw["artifacts"]
        assert entry["kind"] == "pull_request"
        assert entry["provider"] == "github"
        assert entry["session_id"] == SESSION_ID
        assert entry["external_key"] == "github.com/mistralai/agere/pull/123"
        assert entry["external_url"] == "https://github.com/mistralai/agere/pull/123"
        assert entry["display_title"] is None
        assert entry["viewed_at"] is None
        details = entry["details"]
        assert details["kind"] == "pull_request"
        assert details["schema_version"] == 1
        assert details["repo_host"] == "github.com"
        assert details["repo_owner"] == "mistralai"
        assert details["repo_name"] == "agere"
        assert details["pull_request_number"] == 123
        assert details["state"] == "open"


def _require_session(session_id: str) -> None:
    if session_id != SESSION_ID:
        raise SessionBackendError(
            ProtocolErrorCode.NOT_FOUND, f"Session not found: {session_id}"
        )


class TestToPublicArtifact:
    @pytest.mark.asyncio
    async def test_github(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        public = to_public_artifact(artifact)
        assert public.id == artifact.id
        assert public.session_id == SESSION_ID
        assert public.kind == "pull_request"
        assert public.provider == "github"
        assert public.external_key == "github.com/mistralai/agere/pull/123"
        assert public.external_url == "https://github.com/mistralai/agere/pull/123"
        assert public.display_title is None
        assert public.viewed_at is None
        assert isinstance(public.details, PublicGitHubPullRequestDetails)
        assert public.details.repo_host == "github.com"
        assert public.details.repo_owner == "mistralai"
        assert public.details.repo_name == "agere"
        assert public.details.pull_request_number == 123
        assert public.details.state == "open"

    @pytest.mark.asyncio
    async def test_gitlab(self, service: SessionArtifactService, monkeypatch):
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        [artifact] = await service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )
        public = to_public_artifact(artifact)
        assert public.provider == "gitlab"
        assert isinstance(public.details, PublicGitLabMergeRequestDetails)
        assert public.details.repo_id == 4242
        assert public.details.project_path == "team/project"
        assert public.details.merge_request_iid == 7

    @pytest.mark.asyncio
    async def test_wire_dump_is_camel_case(self, service: SessionArtifactService):
        """The serialized wire form uses the Code Web contract's camelCase keys."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        wire = to_public_artifact(artifact).model_dump(mode="json", by_alias=True)
        assert wire["sessionId"] == SESSION_ID
        assert wire["externalKey"] == "github.com/mistralai/agere/pull/123"
        assert wire["externalUrl"] == "https://github.com/mistralai/agere/pull/123"
        assert wire["displayTitle"] is None
        assert wire["discoveredAt"] == artifact.discovered_at
        assert wire["viewedAt"] is None
        details = wire["details"]
        assert details["schemaVersion"] == 1
        assert details["repoHost"] == "github.com"
        assert details["repoOwner"] == "mistralai"
        assert details["repoName"] == "agere"
        assert details["pullRequestNumber"] == 123

    @pytest.mark.asyncio
    async def test_raw_status_fields_reach_the_wire(
        self, service: SessionArtifactService, github: _GitHub
    ):
        """The raw provider-neutral statuses ride the wire projection."""
        github.snapshot = _snapshot(
            state="open",
            is_in_merge_queue=True,
            checks=ChecksSummary(state="fail"),
            review_decision="APPROVED",
            merge_status="blocked",
            optional_checks_state="pass",
        )
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )

        wire = to_public_artifact(artifact).model_dump(mode="json", by_alias=True)
        assert wire["details"]["state"] == "open"
        assert wire["details"]["isInMergeQueue"] is True
        assert wire["details"]["prStatus"] == "action_needed"
        assert wire["details"]["prStatusReason"] == "checks_failing"
        assert wire["details"]["checksStatus"] == "failing"
        assert wire["details"]["optionalChecksStatus"] == "passing"
        assert wire["details"]["reviewDecision"] == "approved"
        assert wire["details"]["mergeStatus"] == "blocked"
        assert wire["details"]["providerUpdatedAt"] is not None
        # The status is a read of the provider, not session state.
        stored = json.loads((service._session_dir / "meta.json").read_text())
        assert stored["artifacts"][0]["details"]["checks_status"] is None
        assert stored["artifacts"][0]["details"]["is_in_merge_queue"] is False

    @pytest.mark.asyncio
    async def test_details_none(self, service: SessionArtifactService):
        """An artifact stored without details projects without details."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        stripped = artifact.model_copy(update={"details": None})
        assert to_public_artifact(stripped).details is None


class TestArtifactRequestHandler:
    @pytest.mark.asyncio
    async def test_list_with_service(self, service: SessionArtifactService):
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")
        handler = ArtifactRequestHandler(service, _require_session)
        result = await handler.dispatch("artifacts/list", {"sessionId": SESSION_ID})
        assert isinstance(result.response, ArtifactsListResponse)
        artifacts = result.response.artifacts
        assert len(artifacts) == 1
        assert artifacts[0].provider == "github"
        assert artifacts[0].external_key == "github.com/mistralai/agere/pull/123"

    @pytest.mark.asyncio
    async def test_list_without_service_answers_empty(self):
        """Feature flag off → the namespace exists and answers empty."""
        handler = ArtifactRequestHandler(None, _require_session)
        result = await handler.dispatch("artifacts/list", {"sessionId": SESSION_ID})
        assert isinstance(result.response, ArtifactsListResponse)
        assert result.response.artifacts == []

    @pytest.mark.asyncio
    async def test_list_rejects_other_session(self, service: SessionArtifactService):
        handler = ArtifactRequestHandler(service, _require_session)
        with pytest.raises(SessionBackendError):
            await handler.dispatch("artifacts/list", {"sessionId": "another-session"})

    @pytest.mark.asyncio
    async def test_unknown_method(self, service: SessionArtifactService):
        handler = ArtifactRequestHandler(service, _require_session)
        with pytest.raises(RequestFailure):
            await handler.dispatch("artifacts/nope", {"sessionId": SESSION_ID})

    @pytest.mark.asyncio
    async def test_mark_viewed_marks_persists_and_emits(
        self, service: SessionArtifactService, session_dir: Path
    ):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        emitted: list[SessionArtifact] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        result = await handler.dispatch(
            "artifacts/markViewed",
            {"sessionId": SESSION_ID, "artifactIds": [artifact.id]},
        )
        assert isinstance(result.response, EmptyResponse)

        (updated,) = service.list_artifacts()
        assert updated.viewed_at is not None
        assert [a.id for a in emitted] == [artifact.id]
        assert emitted[0].viewed_at == updated.viewed_at

        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["artifacts"][0]["viewed_at"] == updated.viewed_at

    @pytest.mark.asyncio
    async def test_mark_viewed_idempotent_keeps_original_viewed_at(
        self, service: SessionArtifactService
    ):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        emitted: list[SessionArtifact] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        params = {"sessionId": SESSION_ID, "artifactIds": [artifact.id]}
        await handler.dispatch("artifacts/markViewed", params)
        (first,) = service.list_artifacts()
        assert first.viewed_at is not None

        result = await handler.dispatch("artifacts/markViewed", params)
        assert isinstance(result.response, EmptyResponse)
        (second,) = service.list_artifacts()
        assert second.viewed_at == first.viewed_at
        assert len(emitted) == 1  # already viewed: no new update announced

    @pytest.mark.asyncio
    async def test_mark_viewed_ignores_unknown_ids(
        self, service: SessionArtifactService
    ):
        """Cloud parity: markViewedByIds runs with ignoreNotFound."""
        emitted: list[SessionArtifact] = []

        async def emit_updated(updated: SessionArtifact) -> None:
            emitted.append(updated)

        handler = ArtifactRequestHandler(
            service, _require_session, emit_updated=emit_updated
        )
        result = await handler.dispatch(
            "artifacts/markViewed",
            {"sessionId": SESSION_ID, "artifactIds": ["no-such-artifact"]},
        )
        assert isinstance(result.response, EmptyResponse)
        assert emitted == []

    @pytest.mark.asyncio
    async def test_mark_viewed_without_service_answers_empty(self):
        """Feature flag off → the write no-ops instead of failing."""
        handler = ArtifactRequestHandler(None, _require_session)
        result = await handler.dispatch(
            "artifacts/markViewed", {"sessionId": SESSION_ID, "artifactIds": ["any"]}
        )
        assert isinstance(result.response, EmptyResponse)

    @pytest.mark.asyncio
    async def test_mark_viewed_rejects_other_session(
        self, service: SessionArtifactService
    ):
        handler = ArtifactRequestHandler(service, _require_session)
        with pytest.raises(SessionBackendError):
            await handler.dispatch(
                "artifacts/markViewed",
                {"sessionId": "another-session", "artifactIds": ["any"]},
            )


def _projection() -> ClientProjection:
    return ClientProjection(
        PublicSessionState(
            event_id=0,
            session=PublicSession(
                id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
            history=[],
            turns=[],
            active_callbacks=[],
        )
    )


def _artifact_notification(method: str, artifact, sequence: int) -> Notification:
    params = ArtifactCreatedParams(
        event_id=sequence,
        session_id=SESSION_ID,
        emitted_at=1_760_000_000_000,
        artifact=artifact,
    )
    return Notification(
        method=method, params=params.model_dump(mode="json", by_alias=True)
    )


class TestArtifactEvents:
    @pytest.mark.asyncio
    async def test_parse_artifacts_created(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        notification = _artifact_notification(
            "artifacts/created", to_public_artifact(artifact), sequence=1
        )
        params = _parse_event_params(notification)
        assert isinstance(params, ArtifactCreatedParams)
        assert params.artifact.external_key == "github.com/mistralai/agere/pull/123"

    @pytest.mark.asyncio
    async def test_projection_consume_created(self, service: SessionArtifactService):
        """The sequenced event stream reduces artifacts/created to ArtifactCreated."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        projection = _projection()
        event = projection.consume(
            _artifact_notification(
                "artifacts/created", to_public_artifact(artifact), sequence=1
            )
        )
        assert isinstance(event, ArtifactCreated)
        assert event.artifact.provider == "github"
        assert projection.last_event_id == 1

    @pytest.mark.asyncio
    async def test_projection_consume_updated(self, service: SessionArtifactService):
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        public = to_public_artifact(artifact).model_copy(
            update={"viewed_at": "2026-10-13T11:00:00+00:00"}
        )
        projection = _projection()
        event = projection.consume(
            _artifact_notification("artifacts/updated", public, 1)
        )
        assert isinstance(event, ArtifactUpdated)
        assert event.artifact.viewed_at == "2026-10-13T11:00:00+00:00"

    @pytest.mark.asyncio
    async def test_projection_enforces_sequence(self, service: SessionArtifactService):
        """Artifact notifications participate in the session event sequence."""
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        projection = _projection()
        # A gap (sequence 2 with nothing at 1) is a sequence error, and the
        # client resyncs — same as any other sequenced event.
        from agere.app_server.events import EventSequenceError

        with pytest.raises(EventSequenceError):
            projection.consume(
                _artifact_notification(
                    "artifacts/created", to_public_artifact(artifact), sequence=2
                )
            )

    @pytest.mark.asyncio
    async def test_projection_surfaces_an_unnumbered_artifact(
        self, service: SessionArtifactService
    ):
        """One sent off the session's stream carries ID 0: it is surfaced
        without moving the sequence.
        """
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        projection = _projection()

        event = projection.consume(
            _artifact_notification(
                "artifacts/created", to_public_artifact(artifact), sequence=0
            )
        )

        assert isinstance(event, ArtifactCreated)
        assert projection.last_event_id == 0


# ---------------------------------------------------------------------------
# Harness adapter integration: shell-effect interception, drain, notification.
# ---------------------------------------------------------------------------


def _shell_effect_entry(
    effect_id: str,
    command: str,
    *,
    tool_name: str = "bash",
    status: str = "completed",
    stdout: str = "",
    stderr: str = "",
    output: object = None,
) -> dict[str, Any]:
    """A raw history effect carrying a shell command, as the Harness emits it."""
    if output is None:
        output = {
            "structured_content": {
                "stdout": stdout,
                "stderr": stderr,
                "output": stdout,
                "returncode": 0,
            }
        }
    return {
        "type": "effect",
        "id": effect_id,
        "detail": {
            "kind": "tool",
            "toolName": tool_name,
            "input": {"command": command},
        },
        "state": {"status": status, "output": output},
    }


def _state_with_entries(*entries: object) -> SimpleNamespace:
    """A session-state double exposing only what the collectors read."""
    return SimpleNamespace(history=SimpleNamespace(entries=list(entries)))


def _pending_effect(
    effect_id: str,
    command: str,
    stdout: str = "",
    stderr: str = "",
    status: str = "completed",
) -> Any:
    from agere.app_server._unified_harness_backend_adapter import _PendingShellEffect

    return _PendingShellEffect(
        effect_id=effect_id,
        command=command,
        stdout=stdout,
        stderr=stderr,
        status=status,
    )


def _github_artifact() -> GitHubPullRequestArtifact:
    return GitHubPullRequestArtifact(
        id="01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a5c",
        session_id=SESSION_ID,
        external_key="github.com/mistralai/agere/pull/123",
        external_url="https://github.com/mistralai/agere/pull/123",
        display_title="Fix login",
        discovered_at="2026-10-13T10:05:00+00:00",
        details=GitHubPullRequestDetails(
            repo_host="github.com",
            repo_owner="mistralai",
            repo_name="agere",
            pull_request_number=123,
            state="open",
            source_branch="",
            target_branch="",
            author="",
            provider_created_at=None,
            provider_updated_at=None,
            provider_closed_at=None,
            provider_merged_at=None,
            merge_commit_sha=None,
            pr_status=None,
            checks=None,
        ),
    )


class _ArtifactSession:
    """The Harness session surface the adapter touches at construction time."""

    def __init__(
        self, session_id: str, cwd: str | None = None, *, ephemeral: bool = True
    ) -> None:
        self.session_id = session_id
        self.cwd = cwd
        self.parent_session_id: str | None = None
        self.started_by_session_id: str | None = None
        self.ephemeral = ephemeral
        self.active_turn_id: str | None = None
        self.settle_configuration: Any = None

    @property
    def workspace(self) -> Any:
        from agere_local_harness.agere import SessionWorkspace

        return SessionWorkspace(cwd=Path(self.cwd)) if self.cwd else SessionWorkspace()

    def configure_turn_settlement(self, settle: Any) -> None:
        self.settle_configuration = settle

    def configure_waiting_turn_steer(self, steered: Any) -> None:
        """Unused: no queued input joins a waiting turn here."""

    def pin(self, _pin: Any) -> None:
        return None

    async def read(self, _params: Any) -> Any:
        from agere_local_harness.session_protocol import (
            IdleSessionStatus,
            LatestPublicHistoryPage,
            PublicSession as HarnessPublicSession,
            PublicSessionState as HarnessPublicSessionState,
            SessionSnapshot as HarnessSessionSnapshot,
            TurnQueue as HarnessTurnQueue,
        )

        return SimpleNamespace(
            snapshot=HarnessSessionSnapshot(
                state=HarnessPublicSessionState(
                    session=HarnessPublicSession(
                        id=self.session_id,
                        preview="",
                        status=IdleSessionStatus(),
                        created_at=1,
                        updated_at=1,
                    ),
                    history=LatestPublicHistoryPage(entries=[]),
                    turn_queue=HarnessTurnQueue(items=[], paused=False, max_items=32),
                ),
                history_limit=getattr(_params, "history_limit", 1),
                watermark=0,
            )
        )


class TestTerminalShellEffect:
    """The raw-entry extractor feeding artifact detection."""

    def test_extracts_shell_effect_with_structured_content(self) -> None:
        """*Prepare*: a completed bash effect with nested tool output.
        *Do*: Run it through ``_terminal_shell_effect``.
        *Assert*: id, command, stdout, stderr and status survive the extraction.
        """
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry(
            "effect-1", GH_COMMAND, stdout=GH_STDOUT, stderr="warning"
        )
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.effect_id == "effect-1"
        assert effect.command == GH_COMMAND
        assert effect.stdout == GH_STDOUT
        assert effect.stderr == "warning"
        assert effect.status == "completed"

    @pytest.mark.parametrize(
        "tool_name", ["bash", "file_system.bash", "shell", "git_bash", "powershell"]
    )
    def test_accepts_every_shell_tool_name(self, tool_name: str) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        effect = _terminal_shell_effect(
            _shell_effect_entry("effect-1", GH_COMMAND, tool_name=tool_name)
        )
        assert effect is not None

    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "skipped"])
    def test_accepts_every_terminal_state(self, status: str) -> None:
        """Collection keeps every terminal state; the service filters statuses."""
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        effect = _terminal_shell_effect(
            _shell_effect_entry("effect-1", GH_COMMAND, status=status)
        )
        assert effect is not None
        assert effect.status == status

    def test_skips_non_shell_tool(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, tool_name="read_file")
        assert _terminal_shell_effect(entry) is None

    def test_skips_non_effect_entry(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        assert _terminal_shell_effect({"type": "message", "id": "m-1"}) is None
        assert _terminal_shell_effect("not a mapping") is None

    def test_skips_non_terminal_state(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, status="running")
        assert _terminal_shell_effect(entry) is None

    def test_skips_missing_or_malformed_command(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        def entry_with(tool_input: object) -> dict[str, object]:
            return {
                "type": "effect",
                "id": "effect-1",
                "detail": {"kind": "tool", "toolName": "bash", "input": tool_input},
                "state": {"status": "completed", "output": {}},
            }

        assert _terminal_shell_effect(entry_with({})) is None
        assert _terminal_shell_effect(entry_with("ls")) is None
        assert _terminal_shell_effect(entry_with({"command": 42})) is None

    def test_falls_back_to_state_output_text(self) -> None:
        """A failed compound command keeps the created URL in ``outputText``."""
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, status="failed", output={})
        entry["state"]["outputText"] = GH_STDOUT
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.stdout == GH_STDOUT
        assert effect.status == "failed"

    def test_falls_back_to_the_content_text_of_a_failed_command(self) -> None:
        """A failed compound command saved without ``outputText`` keeps the URL
        in its output's text content.
        """
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry(
            "effect-1",
            GH_COMMAND,
            status="failed",
            output={"content": [{"type": "text", "text": GH_STDOUT}]},
        )
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.stdout == GH_STDOUT
        assert effect.status == "failed"

    def test_output_text_not_duplicated_when_already_in_stdout(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _terminal_shell_effect,
        )

        entry = _shell_effect_entry("effect-1", GH_COMMAND, stdout=GH_STDOUT)
        entry["state"]["outputText"] = GH_STDOUT
        effect = _terminal_shell_effect(entry)
        assert effect is not None
        assert effect.stdout == GH_STDOUT


class TestShellEffectOutputTexts:
    """stdout/stderr extraction from the shell effect's output envelope."""

    def test_structured_content_preferred_over_flat_keys(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        output = {
            "structured_content": {"stdout": "structured", "stderr": "err"},
            "stdout": "flat",
        }
        assert _shell_effect_output_texts(output) == ("structured", "err")

    def test_flat_keys_fallback(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts({"stdout": "out", "stderr": "err"}) == (
            "out",
            "err",
        )

    def test_transcript_fills_stdout(self) -> None:
        """A transcript-only output still surfaces the command's text."""
        from agere.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts({"output": "transcript"}) == (
            "transcript",
            "",
        )

    def test_non_mapping_output_yields_empty_texts(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts("raw text") == ("", "")
        assert _shell_effect_output_texts(None) == ("", "")

    def test_non_string_fields_ignored(self) -> None:
        from agere.app_server._unified_harness_backend_adapter import (
            _shell_effect_output_texts,
        )

        assert _shell_effect_output_texts({"stdout": 42, "stderr": None}) == ("", "")


class TestSubagentShellEffects:
    """Direct path: a subagent's shell effects are detected on the root session."""

    CHILD_ID = "child-1"

    @classmethod
    def _projected_shell_effect(cls) -> dict[str, Any]:
        """``_shell_effect_entry`` with the fields a projected window requires."""
        entry = _shell_effect_entry("e-1", GH_COMMAND, stdout=GH_STDOUT)
        display = {
            "summary": "bash",
            "message": "bash",
            "statusText": "Running bash",
            "verb": "Running",
            "settledVerb": "Ran",
            "settledMessage": "bash",
        }
        entry |= {
            "sessionId": cls.CHILD_ID,
            "turnId": "child-turn-1",
            "title": "bash",
            "createdAt": 1,
            "updatedAt": 2,
            "generationStatus": "completed",
            "relatedEntryId": None,
        }
        entry["detail"]["display"] = display
        entry["state"] |= {
            "outputText": GH_STDOUT,
            "display": {"success": True, "message": "done"},
        }
        return entry

    @classmethod
    def _child_state(cls, *entries: dict[str, Any]) -> dict[str, Any]:
        from agere_local_harness.session_protocol import (
            IdleSessionStatus as HarnessIdleSessionStatus,
            PublicSession as HarnessPublicSession,
            PublicSessionState as HarnessPublicSessionState,
            TurnQueue as HarnessTurnQueue,
        )

        state = HarnessPublicSessionState(
            session=HarnessPublicSession(
                id=cls.CHILD_ID,
                root_session_id=SESSION_ID,
                parent_session_id=SESSION_ID,
                status=HarnessIdleSessionStatus(),
                created_at=1,
                updated_at=1,
            ),
            turn_queue=HarnessTurnQueue(items=[], paused=False, max_items=32),
        ).model_dump(mode="json", by_alias=True)
        state["history"]["entries"] = list(entries)
        return state

    @classmethod
    async def _register_then_update(
        cls,
        adapter: Any,
        registered: list[dict[str, Any]],
        updated: list[dict[str, Any]],
    ) -> None:
        root_state = PublicSessionState(
            event_id=0,
            session=PublicSession(
                id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
            ),
        )
        _events, root_state, _watermark = adapter._register_child_event(
            {
                "type": "child_session_registered",
                "sessionId": cls.CHILD_ID,
                "eventId": 1,
                "snapshot": {
                    "state": cls._child_state(*registered),
                    "historyLimit": 20,
                    "watermark": 0,
                },
            },
            root_state,
        )
        await adapter._translate_child_event(
            {
                "type": "child_session_event",
                "sessionId": cls.CHILD_ID,
                "eventId": 2,
                "event": {
                    "type": "session_state_updated",
                    "sessionId": cls.CHILD_ID,
                    "eventId": 1,
                    "state": cls._child_state(*updated),
                },
            },
            20,
            root_state,
        )


class TestBuildUnifiedSessionMetadata:
    """The metadata carry-over that keeps artifacts across full persists."""

    @staticmethod
    def _harness_session() -> Any:
        from agere_local_harness.session_protocol import (
            IdleSessionStatus,
            PublicSession as HarnessPublicSession,
        )

        return HarnessPublicSession(
            id=SESSION_ID,
            status=IdleSessionStatus(),
            created_at=1_760_000_000_000,
            updated_at=1_760_000_100_000,
            title="Session title",
        )

    def test_artifacts_carried_over_from_previous(self) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        artifact = _github_artifact()
        previous = SessionMetadata(
            session_id=SESSION_ID,
            start_time="2026-10-13T10:00:00+00:00",
            end_time=None,
            git_commit=None,
            git_branch=None,
            environment={},
            username="tester",
            artifacts=[artifact],
        )
        result = _build_unified_session_metadata(
            self._harness_session(), "/tmp/cwd", previous=previous
        )
        assert result.artifacts == [artifact]

    def test_artifacts_default_to_empty_without_previous(self) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        result = _build_unified_session_metadata(
            self._harness_session(), "/tmp/cwd", previous=None
        )
        assert result.artifacts == []

    def test_repository_is_recorded_from_the_folder(self, tmp_path: Path) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        root = tmp_path.resolve()
        (root / ".git").mkdir()
        (root / "src").mkdir()

        result = _build_unified_session_metadata(
            self._harness_session(), str(root / "src"), previous=None
        )
        assert result.repository_root == str(root)
        assert result.checkout_root == str(root)

    def test_recorded_repository_survives_the_folder_going_away(self) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        previous = SessionMetadata(
            session_id=SESSION_ID,
            start_time="2026-10-13T10:00:00+00:00",
            end_time=None,
            git_commit=None,
            git_branch=None,
            environment={"working_directory": "/gone/worktree"},
            username="tester",
            repository_root="/gone/repository",
            checkout_root="/gone/worktree",
        )
        result = _build_unified_session_metadata(
            self._harness_session(), "/gone/worktree", previous=previous
        )
        assert result.repository_root == "/gone/repository"
        assert result.checkout_root == "/gone/worktree"

    def test_repository_is_looked_up_again_when_the_folder_changes(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _build_unified_session_metadata,
        )

        root = tmp_path.resolve()
        (root / ".git").mkdir()
        previous = SessionMetadata(
            session_id=SESSION_ID,
            start_time="2026-10-13T10:00:00+00:00",
            end_time=None,
            git_commit=None,
            git_branch=None,
            environment={"working_directory": "/gone/worktree"},
            username="tester",
            repository_root="/gone/repository",
        )
        result = _build_unified_session_metadata(
            self._harness_session(), str(root), previous=previous
        )
        assert result.repository_root == str(root)


class TestListedFolderFacts:
    """What a listing adds about each row's folder."""

    def test_a_present_folder_reports_its_repository(self, tmp_path: Path) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        root = tmp_path.resolve()
        (root / ".git").mkdir()
        session = _listed_session(cwd=str(root), repository_root="/recorded")

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == str(root)
        assert listed.checkout_root == str(root)
        assert listed.cwd_missing is False

    def test_a_missing_folder_keeps_the_recorded_repository(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        session = _listed_session(
            cwd=str(tmp_path / "removed-worktree"), repository_root="/recorded"
        )

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == "/recorded"
        assert listed.cwd_missing is True

    def test_a_gone_folder_never_recorded_takes_its_siblings_repository(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        root = (tmp_path / "repository").resolve()
        (root / ".git" / "worktrees" / "live").mkdir(parents=True)
        git_dir = root / ".git" / "worktrees" / "live"
        (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
        live = (tmp_path / "worktrees" / "live").resolve()
        live.mkdir(parents=True)
        (live / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        gone = live.parent / "removed"
        session = _listed_session(cwd=str(gone), repository_root=None)

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == str(root)
        assert listed.checkout_root == str(gone)
        assert listed.cwd_missing is True

    def test_gone_folders_sharing_a_parent_scan_it_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )

        root = (tmp_path / "repository").resolve()
        git_dir = root / ".git" / "worktrees" / "live"
        git_dir.mkdir(parents=True)
        (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
        live = (tmp_path / "worktrees" / "live").resolve()
        live.mkdir(parents=True)
        (live / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
        sessions = [
            _listed_session(cwd=str(live.parent / f"removed-{index}"))
            for index in range(5)
        ]
        scanned: list[Path] = []
        iterdir = Path.iterdir

        def counting_iterdir(self: Path) -> Any:
            scanned.append(self)
            return iterdir(self)

        monkeypatch.setattr(Path, "iterdir", counting_iterdir)

        listed = _with_repository_roots(sessions)

        assert scanned == [live.parent]
        assert [session.repository_root for session in listed] == [str(root)] * 5

    def test_a_retained_worktree_keeps_its_recorded_checkout(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("agere_local_harness.agere")
        from agere.app_server._unified_harness_backend_adapter import (
            _with_repository_roots,
        )
        from agere.core.git.worktree.record import WorktreeClaim, WorktreeRecoveryRecord
        from agere.core.paths import WORKTREES_DIR

        project = (tmp_path / "project").resolve()
        project.mkdir()
        worktree = WORKTREES_DIR.path.resolve() / "bucket" / "retained"
        WorktreeClaim(bucket="bucket", name="retained").write_recovery(
            WorktreeRecoveryRecord(
                name="retained",
                branch="agere/retained",
                repo_root=project,
                base_commit="0" * 40,
                snapshot_ref="refs/agere/reaped/retained",
                removed_at=datetime.now(UTC),
            )
        )
        session = _listed_session(
            cwd=str(worktree), repository_root=str(project), checkout_root=str(worktree)
        )

        [listed] = _with_repository_roots([session])

        assert listed.repository_root == str(project)
        assert listed.checkout_root == str(worktree)
        assert listed.cwd_missing is True


def _listed_session(
    *, cwd: str, repository_root: str | None = None, checkout_root: str | None = None
) -> PublicSession:
    return PublicSession(
        id=SESSION_ID,
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=1,
        cwd=cwd,
        repository_root=repository_root,
        checkout_root=checkout_root,
    )


# ---------------------------------------------------------------------------
# Telemetry: agere.artifact_* emission.
# ---------------------------------------------------------------------------


def _snapshot(
    *,
    state: str = "open",
    is_in_merge_queue: bool = False,
    is_auto_merge_enabled: bool | None = None,
    title: str = "Fix login",
    checks: ChecksSummary | None = None,
    review_decision: Literal["APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"]
    | None = None,
    merge_status: Literal["unknown", "mergeable", "blocked", "conflicting"]
    | None = None,
    optional_checks_state: Literal["pass", "fail", "pending", "none"] | None = None,
):
    """A provider snapshot matching the default test artifact."""
    from agere.core.git.forge_sync import PullRequestSnapshot

    return PullRequestSnapshot(
        state=state,  # type: ignore[arg-type]
        is_in_merge_queue=is_in_merge_queue,
        is_auto_merge_enabled=is_auto_merge_enabled,
        title=title,
        source_branch="fix/login",
        target_branch="main",
        author="pierre",
        created_at="2026-10-20T10:00:00+00:00",
        closed_at=None,
        merged_at=None,
        merge_commit_sha=None,
        checks=checks,
        optional_checks_state=optional_checks_state,
        review_decision=review_decision,
        merge_status=merge_status,
    )


def _stored_github_artifact(tmp_path: Path) -> GitHubPullRequestArtifact:
    session_dir = tmp_path / "unified" / SESSION_ID
    session_dir.mkdir(parents=True)
    artifact = _github_artifact()
    _write_metadata(session_dir, artifacts=[artifact])
    return artifact


def _patch_set_auto_merge(
    monkeypatch: pytest.MonkeyPatch, set_auto_merge: Callable[..., None]
) -> None:
    monkeypatch.setattr(
        "agere.app_server._pull_request_cache.set_github_auto_merge", set_auto_merge
    )


async def _close_cache() -> None:
    from agere.app_server._pull_request_cache import pull_request_cache

    await pull_request_cache().aclose()


def _seed_service_with_artifact(service: SessionArtifactService) -> SessionArtifact:
    """Load the default GitHub artifact into the service (as persisted)."""
    artifact = _github_artifact()
    metadata = _write_metadata(service._session_dir, artifacts=[artifact])
    service.load(metadata)
    return artifact


class TestReopenDetection:
    """`gh pr reopen` / `glab mr reopen` produce no URL: the coordinates
    resolve from the session checkout's remote.
    """

    @pytest.mark.asyncio
    async def test_reopen_resolves_coordinates_from_remote(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        fake_repo = MagicMock()
        fake_repo.status.return_value.repo_url = (
            "https://github.com/mistralai/dashboard.git"
        )
        fake_repo.__enter__ = MagicMock(return_value=fake_repo)
        fake_repo.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.WorktreeRepository",
            MagicMock(open=MagicMock(return_value=fake_repo)),
        )

        [artifact] = await service.on_shell_effect(
            "gh pr reopen 67176",
            "✓ Reopened pull request mistralai/dashboard#67176 (Fix bug)\n",
            "",
            "completed",
            cwd="/repo",
        )
        assert artifact.external_url == (
            "https://github.com/mistralai/dashboard/pull/67176"
        )
        assert artifact.external_key == "github.com/mistralai/dashboard/pull/67176"
        assert artifact.display_title is None
        assert artifact.details is not None
        assert artifact.details.state == "open"

    @pytest.mark.asyncio
    async def test_reopen_number_only_output_resolves_owner_and_repo(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        fake_repo = MagicMock()
        fake_repo.status.return_value.repo_url = (
            "https://github.com/mistralai/dashboard.git"
        )
        fake_repo.__enter__ = MagicMock(return_value=fake_repo)
        fake_repo.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.WorktreeRepository",
            MagicMock(open=MagicMock(return_value=fake_repo)),
        )

        [artifact] = await service.on_shell_effect(
            "gh pr reopen 67176", "reopened #67176\n", "", "completed", cwd="/repo"
        )
        assert artifact.external_url == (
            "https://github.com/mistralai/dashboard/pull/67176"
        )

    @pytest.mark.asyncio
    async def test_reopen_without_checkout_is_skipped(
        self, service: SessionArtifactService
    ):
        artifact = await service.on_shell_effect(
            "gh pr reopen 67176",
            "✓ Reopened pull request mistralai/dashboard#67176\n",
            "",
            "completed",
            cwd=None,
        )
        assert artifact == []


_CHECKED_OUT = DetectedPullRequest(
    provider="github",
    url="https://github.com/mistralai/dashboard/pull/42",
    host="github.com",
    owner="mistralai",
    repo="dashboard",
    number=42,
)


def _patch_checkout_resolution(
    monkeypatch: pytest.MonkeyPatch, resolved: DetectedPullRequest | None
) -> AsyncMock:
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(
        "agere.app_server._session_artifacts.resolve_checked_out_pr", resolve
    )
    return resolve


class TestCheckoutDetection:
    @pytest.mark.asyncio
    async def test_checkout_is_resolved_in_the_session_checkout(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        [artifact] = await service.on_shell_effect(
            "gh pr checkout 42",
            "Switched to branch 'fix/login'\n",
            "",
            "completed",
            cwd="/repo",
            returncode=0,
        )

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="42"), "/repo"
        )
        assert isinstance(artifact, GitHubPullRequestArtifact)
        assert artifact.external_url == "https://github.com/mistralai/dashboard/pull/42"
        assert artifact.external_key == "github.com/mistralai/dashboard/pull/42"
        assert [a.id for a in service.list_artifacts()] == [artifact.id]

    @pytest.mark.asyncio
    async def test_checkout_without_an_exit_code_is_recorded(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        [artifact] = await service.on_shell_effect(
            "gh pr checkout 42", "", "", "completed", cwd="/repo", returncode=None
        )

        assert artifact.external_key == "github.com/mistralai/dashboard/pull/42"

    @pytest.mark.asyncio
    async def test_checkout_by_url_needs_no_checkout(
        self, service: SessionArtifactService
    ):
        [artifact] = await service.on_shell_effect(
            "gh pr checkout https://github.com/mistralai/agere/pull/123",
            "",
            "",
            "completed",
            cwd=None,
            returncode=0,
        )

        assert artifact.external_key == "github.com/mistralai/agere/pull/123"
        assert artifact.external_url == "https://github.com/mistralai/agere/pull/123"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "returncode"), [("completed", 1), ("failed", 1), ("failed", None)]
    )
    async def test_unsuccessful_checkout_records_nothing(
        self,
        service: SessionArtifactService,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        returncode: int | None,
    ):
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        created = await service.on_shell_effect(
            "gh pr checkout 42",
            "",
            "GraphQL: Could not resolve to a PullRequest with the number of 42.",
            status,
            cwd="/repo",
            returncode=returncode,
        )

        assert created == []
        assert service.list_artifacts() == []
        resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unresolved_checkout_records_nothing(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_checkout_resolution(monkeypatch, None)

        created = await service.on_shell_effect(
            "gh pr checkout fix/login", "", "", "completed", cwd="/repo", returncode=0
        )

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="fix/login"), "/repo"
        )
        assert created == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_checkout_in_a_creation_command_is_recorded_too(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        created = await service.on_shell_effect(
            f"{GH_COMMAND} --draft && gh pr checkout 42",
            GH_STDOUT,
            "",
            "completed",
            cwd="/repo",
            returncode=0,
        )

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="42"), "/repo"
        )
        assert [
            (a.external_key, a.details.state if a.details else None) for a in created
        ] == [
            ("github.com/mistralai/agere/pull/123", "draft"),
            ("github.com/mistralai/dashboard/pull/42", "open"),
        ]

    @pytest.mark.asyncio
    async def test_checkout_of_a_recorded_pr_is_not_recorded_again(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        [created] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        _patch_checkout_resolution(
            monkeypatch,
            DetectedPullRequest(
                provider="github",
                url="https://github.com/mistralai/agere/pull/123",
                host="github.com",
                owner="mistralai",
                repo="agere",
                number=123,
            ),
        )

        checked_out = await service.on_shell_effect(
            "gh pr checkout 123", "", "", "completed", cwd="/repo", returncode=0
        )

        assert checked_out == []
        assert [a.id for a in service.list_artifacts()] == [created.id]


def _patch_checkout_remote(monkeypatch: pytest.MonkeyPatch, remote_url: str) -> None:
    fake_repo = MagicMock()
    fake_repo.status.return_value.repo_url = remote_url
    fake_repo.__enter__ = MagicMock(return_value=fake_repo)
    fake_repo.__exit__ = MagicMock(return_value=False)
    monkeypatch.setattr(
        "agere.app_server._session_artifacts.WorktreeRepository",
        MagicMock(open=MagicMock(return_value=fake_repo)),
    )


class TestContinuedBranch:
    @pytest.mark.asyncio
    async def test_the_branch_is_resolved_in_the_worktree(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_checkout_remote(monkeypatch, "git@github.com:mistralai/dashboard.git")
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        [artifact] = await service.on_branch_continued("fix/login", "/worktree")

        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="github", ref="fix/login"), "/worktree"
        )
        assert artifact.external_key == "github.com/mistralai/dashboard/pull/42"
        assert [a.id for a in service.list_artifacts()] == [artifact.id]
        assert service.opened_by_session(artifact.external_key) == "continued"

    @pytest.mark.asyncio
    async def test_a_gitlab_remote_resolves_with_glab(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_checkout_remote(monkeypatch, "https://gitlab.com/g/p.git")
        resolve = _patch_checkout_resolution(monkeypatch, None)

        assert await service.on_branch_continued("fix/login", "/worktree") == []
        resolve.assert_awaited_once_with(
            CheckedOutPullRequest(provider="gitlab", ref="fix/login"), "/worktree"
        )

    @pytest.mark.asyncio
    async def test_another_forge_resolves_nothing(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ):
        _patch_checkout_remote(monkeypatch, "https://bitbucket.org/o/r.git")
        resolve = _patch_checkout_resolution(monkeypatch, _CHECKED_OUT)

        assert await service.on_branch_continued("fix/login", "/worktree") == []
        resolve.assert_not_awaited()


class TestWireProjection:
    """The wire projection converts the storage checks model explicitly."""

    def test_to_public_artifact_with_checks(self):
        from agere.app_server._session_artifacts import _to_public_checks
        from agere.app_server.protocol import PublicChecksSummary
        from agere.core.session.artifacts import ChecksSummary, CheckStatus

        checks = ChecksSummary(
            state="fail",
            checked_at="2026-10-21T15:11:56+00:00",
            checks=[
                CheckStatus(name="ci / test", status="fail", url="https://ci/1"),
                CheckStatus(name="lint", status="pass", url=""),
            ],
        )
        projected = _to_public_checks(checks)
        assert isinstance(projected, PublicChecksSummary)
        assert projected.state == "fail"
        assert projected.checked_at == "2026-10-21T15:11:56+00:00"
        assert projected.checks[0].name == "ci / test"

        # And the wire model accepts the projection (no model-class mismatch).
        details = PublicGitHubPullRequestDetails(
            repo_host="github.com",
            repo_owner="mistralai",
            repo_name="agere",
            pull_request_number=123,
            state="open",
            source_branch="fix/login",
            target_branch="main",
            author="pierre",
            provider_created_at=None,
            provider_updated_at=None,
            provider_closed_at=None,
            provider_merged_at=None,
            merge_commit_sha=None,
            pr_status=None,
            checks=projected,
        )
        assert details.checks is not None
        assert details.checks.checks[1].status == "pass"

    def test_to_public_checks_none(self):
        from agere.app_server._session_artifacts import _to_public_checks

        assert _to_public_checks(None) is None


_NO_AUTOMATIONS = {
    "had_auto_fix": False,
    "had_archive_on_merge": False,
    "had_auto_merge": False,
}


class TestDismiss:
    @pytest.mark.asyncio
    async def test_a_dismissed_pr_leaves_the_session_and_is_saved(
        self, service: SessionArtifactService, session_dir: Path
    ) -> None:
        artifact = _seed_service_with_artifact(service)

        dismissed = await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        assert dismissed == artifact
        assert service.list_artifacts() == []
        assert service.watched() == []
        on_disk = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        assert on_disk["artifacts"] == []
        assert [a["id"] for a in on_disk["dismissed_artifacts"]] == [artifact.id]
        reloaded = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir
        )
        reloaded.load(SessionMetadata.model_validate(on_disk))
        assert reloaded.list_artifacts() == []
        assert reloaded.find_dismissed(artifact.id) == artifact

    @pytest.mark.asyncio
    async def test_an_unknown_id_dismisses_nothing(
        self, service: SessionArtifactService
    ) -> None:
        artifact = _seed_service_with_artifact(service)

        assert await service.dismiss("no-such-artifact", **_NO_AUTOMATIONS) is None
        assert service.list_artifacts() == [artifact]

    @pytest.mark.asyncio
    async def test_two_dismisses_waiting_on_a_save_dismiss_once(
        self, session_dir: Path
    ) -> None:
        lock = asyncio.Lock()
        service = SessionArtifactService(
            session_id=SESSION_ID, session_dir=session_dir, metadata_lock=lock
        )
        artifact = _seed_service_with_artifact(service)

        async with lock:
            first = asyncio.create_task(service.dismiss(artifact.id, **_NO_AUTOMATIONS))
            second = asyncio.create_task(
                service.dismiss(artifact.id, **_NO_AUTOMATIONS)
            )
            await asyncio.sleep(0)

        assert await first == artifact
        assert await second is None
        assert service.list_dismissed() == [artifact]

    @pytest.mark.asyncio
    async def test_creating_the_pr_again_does_not_bring_it_back(
        self, service: SessionArtifactService
    ) -> None:
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        again = await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert again == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_checking_the_pr_out_does_not_bring_it_back(
        self, service: SessionArtifactService
    ) -> None:
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        again = await service.on_shell_effect(
            "gh pr checkout https://github.com/mistralai/agere/pull/123",
            "",
            "",
            "completed",
            cwd=None,
            returncode=0,
        )

        assert again == []
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_replacement_session_keeps_the_pr_dismissed(
        self, service: SessionArtifactService, tmp_path: Path
    ) -> None:
        [artifact] = await service.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)
        replacement_id = "01929a3b-7c4d-7e5f-8a9b-0c1d2e3f4a99"
        replacement_dir = tmp_path / "sessions" / replacement_id
        replacement_dir.mkdir(parents=True)
        _write_metadata(replacement_dir, session_id=replacement_id)
        replacement = SessionArtifactService(
            session_id=replacement_id, session_dir=replacement_dir
        )

        await replacement.carry_dismissed(service.list_dismissed())
        again = await replacement.on_shell_effect(
            GH_COMMAND, GH_STDOUT, "", "completed"
        )

        assert again == []
        [carried] = replacement.list_dismissed()
        assert carried.session_id == replacement_id
        assert carried.id != artifact.id
        on_disk = json.loads(
            (replacement_dir / "meta.json").read_text(encoding="utf-8")
        )
        assert [a["id"] for a in on_disk["dismissed_artifacts"]] == [carried.id]


def _dismiss(artifact: SessionArtifact) -> ArtifactsRunActionParams:
    return ArtifactsRunActionParams(
        session_id=SESSION_ID, artifact_id=artifact.id, action=DismissArtifactAction()
    )


async def _auto_fix(host: Any, artifact: SessionArtifact) -> None:
    await host.set_subscription(
        SubscriptionsSetParams(
            session_id=SESSION_ID, external_key=artifact.external_key, enabled=True
        )
    )


async def _archive_on_merge(host: Any, artifact: SessionArtifact) -> None:
    await host.set_subscription(
        SubscriptionsSetParams(
            session_id=SESSION_ID,
            external_key=artifact.external_key,
            archive_on_merge=True,
        )
    )


def _stored_automations(tmp_path: Path) -> list[tuple[bool, bool]]:
    from agere.app_server._session_subscriptions import (
        SUBSCRIPTIONS_FILE,
        read_stored_subscriptions,
    )

    return [
        (item.enabled, item.archive_on_merge is not None)
        for item in read_stored_subscriptions(
            tmp_path / "unified" / SESSION_ID / SUBSCRIPTIONS_FILE
        )
    ]


_REF = GitHubPullRequestRef("mistralai", "dashboard", 86105)


class TestAttachGitHubPullRequest:
    @pytest.fixture(autouse=True)
    def readable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.find_cli_binary", lambda name: name
        )

    @pytest.mark.asyncio
    async def test_a_number_attaches_the_checkouts_pull_request_once(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        from agere.app_server import _pull_request_cache as cache_module

        github.snapshot = _snapshot()

        first, attached = await service.attach_github_pull_request(_REF)
        again, attached_again = await service.attach_github_pull_request(_REF)

        assert first.external_key == "github.com/mistralai/dashboard/pull/86105"
        assert first.external_url == "https://github.com/mistralai/dashboard/pull/86105"
        assert (attached, attached_again) == (True, False)
        assert github.reads == 1
        assert cache_module.pull_request_cache().get(first.external_key) is not None
        assert again.id == first.id
        assert [artifact.id for artifact in service.list_artifacts()] == [first.id]

    @pytest.mark.asyncio
    async def test_a_dismissed_pull_request_is_not_attached_again(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        artifact, _ = await service.attach_github_pull_request(_REF)
        await service.dismiss(artifact.id, **_NO_AUTOMATIONS)

        with pytest.raises(PullRequestAttachError, match="was dismissed"):
            await service.attach_github_pull_request(_REF)

        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_pull_request_github_cannot_read_is_not_attached(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = None

        with pytest.raises(PullRequestAttachError, match="Could not read"):
            await service.attach_github_pull_request(
                GitHubPullRequestRef("mistralai", "dashboard", 99999)
            )

        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_pull_request_is_not_read_while_github_reads_are_paused(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agere.app_server import _pull_request_cache as cache_module
        from agere.core.git.forge_sync import RateLimitedSyncError

        checks: list[object] = []

        def rate_limited(*args: object, **kwargs: object) -> NoReturn:
            checks.append(args)
            raise RateLimitedSyncError("rate limited", reset_at=time.time() + 600)

        monkeypatch.setattr(cache_module, "read_github_checks", rate_limited)

        try:
            for _ in range(2):
                with pytest.raises(PullRequestAttachError, match="rate limiting"):
                    await service.attach_github_pull_request(_REF)
        finally:
            await _close_cache()

        assert len(checks) == 1
        assert service.list_artifacts() == []

    @pytest.mark.asyncio
    async def test_a_pull_request_not_shown_is_not_attached_when_asked_not_to(
        self, service: SessionArtifactService, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()

        with pytest.raises(PullRequestAttachError, match="does not show"):
            await service.attach_github_pull_request(_REF, attach_missing=False)

        assert service.list_artifacts() == []


# github-mcp-server v2.3.0 (pkg/github/pullrequests.go, CreatePullRequest),
# which connector_github_app runs, answers {"id", "url"} with the PR's html_url.
GH_TOOL_OUTPUT = (
    '{"id":"5645630404","url":"https://github.com/mistralai/agere/pull/123"}'
)
GH_TOOL_INPUT: dict[str, object] = {
    "owner": "mistralai",
    "repo": "agere",
    "base": "main",
    "head": "fix/login",
    "title": "Fix login",
    "draft": True,
}


def _tool_effect_entry(
    effect_id: str,
    *,
    tool_name: str = "connector_github_app.create_pull_request",
    tool_input: dict[str, object] | None = None,
    output_text: str = GH_TOOL_OUTPUT,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "type": "effect",
        "id": effect_id,
        "detail": {
            "kind": "tool",
            "toolName": tool_name,
            "input": GH_TOOL_INPUT if tool_input is None else tool_input,
        },
        "state": {
            "status": status,
            "output": {
                "type": "success",
                "content": [{"type": "text", "text": output_text}],
            },
            "outputText": output_text,
        },
    }


class TestToolCreatedPullRequests:
    @pytest.mark.asyncio
    async def test_a_pull_request_the_shell_already_recorded_is_not_recorded_twice(
        self, service: SessionArtifactService
    ) -> None:
        await service.on_shell_effect(GH_COMMAND, GH_STDOUT, "", "completed")

        assert (
            await service.on_tool_effect(
                "mcp_github.create_pull_request", GH_TOOL_INPUT, GH_TOOL_OUTPUT
            )
            == []
        )
        assert len(service.list_artifacts()) == 1

    @pytest.mark.asyncio
    async def test_a_gitlab_merge_request_keeps_its_project_id(
        self, service: SessionArtifactService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolve = AsyncMock(return_value=None)
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id", resolve
        )

        # zereight gitlab-mcp (index.ts, create_merge_request) answers the
        # GitLab merge request as JSON.
        [artifact] = await service.on_tool_effect(
            "mcp_gitlab.create_merge_request",
            {"project_id": "team/project", "source_branch": "fix", "title": "Fix"},
            '{"iid":7,"project_id":42,'
            '"web_url":"https://gitlab.com/team/project/-/merge_requests/7"}',
        )

        assert isinstance(artifact, GitLabMergeRequestArtifact)
        assert artifact.details is not None
        assert artifact.details.repo_id == 42
        assert artifact.details.state == "open"
        resolve.assert_not_awaited()


from agere.app_server._pr_attach import AttachPullRequestArgs, DetachPullRequestArgs
from agere.app_server._pr_auto_fix import PullRequestToolError
from tests.stubs.app_server import FakeSessionBackendServices

_PR_URL = "https://github.com/mistralai/dashboard/pull/86105"


def _artifact_adapter(
    tmp_path: Path,
    *,
    pr_monitoring: bool = True,
    auto_fix: bool = False,
    cwd: str | None = None,
    services: FakeSessionBackendServices | None = None,
    ephemeral: bool = True,
    **config: Any,
) -> Any:
    """A real UnifiedHarnessBackendAdapter over inert context doubles.

    Mirrors the inert adapter of test_unified_harness_backend_adapter with the
    ``enable_pr_monitoring`` setting (gates detection and watching) and the
    session cwd configurable; the artifact service under test is real.
    """
    pytest.importorskip("agere_local_harness.agere")
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )
    from agere_local_harness.agere import LocalRuntimeAdapterConfig
    from agere_local_harness.agere._host import _core_config

    orchestrator = FakeConfigOrchestrator(
        build_test_agere_config(
            enable_pr_monitoring=pr_monitoring,
            experimental_enable_pr_auto_fix=auto_fix,
            **config,
        )
    )
    context = UnifiedSessionContext(
        storage_root=str(tmp_path),
        plugins=cast(Any, object()),
        plugin_provider=cast(Any, object()),
        requested_plugins=(),
        config_orchestrator=orchestrator,
        harness_files=HarnessFilesManager(
            sources=(), trust_store=TrustedFoldersManager()
        ).for_session(Path(cwd) if cwd is not None else tmp_path),
        agents=cast(Any, None),
        derive=cast(Any, None),
        permissions=cast(
            Any,
            SimpleNamespace(
                store=PermissionStore(),
                follow_widened_roots=lambda _roots: None,
                read_saved_outputs=lambda _directory: None,
            ),
        ),
        mcp_catalog=ResolvedMCPCatalog(revision="test", servers=()),
        mcp_authorization_provider=MCPAuthenticationService(),
        plugin_mcp=PluginMCPCatalog(MCPRegistry(), MCPAuthenticationService()),
        mcp_cache_root=str(tmp_path / "mcp-descriptors"),
        mcp_discovery_flights=fake_process_services().mcp_discovery.flights(),
        mcp_enable_system_trust_store=False,
        keep_awake=fake_process_services().keep_awake,
        skill_watch=SharedSkillWatch(),
        config_changes=ConfigChanges(),
    )

    derivation = UnifiedRuntimeDerivation(
        runtime=cast(Any, object()),
        core_config=_core_config(SESSION_ID),
        adapter_config=LocalRuntimeAdapterConfig(),
        skill_payloads={},
        registry_versions={},
    )
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _ArtifactSession(SESSION_ID, cwd=cwd, ephemeral=ephemeral)),
        context,
        derivation,
        services=services,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    return adapter


def _artifact_host(
    tmp_path: Path,
    *,
    pr_monitoring: bool | Callable[[], bool] = False,
    auto_fix: bool = False,
) -> Any:
    """A real host adapter over an inert harness, rooted at ``tmp_path``.

    The cold artifact path reads ``<storage_root>/unified/<session_id>/
    meta.json`` through the read context, so the only context field that
    matters is the storage root. ``pr_monitoring`` may be a callable, read at
    each session read, to change the setting between reads.
    """
    pytest.importorskip("agere_local_harness.agere")
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
        UnifiedReadContext,
    )

    async def build_read_context(options: Any) -> UnifiedReadContext:
        enabled = pr_monitoring() if callable(pr_monitoring) else pr_monitoring
        return UnifiedReadContext(
            storage_root=str(tmp_path),
            config_orchestrator=FakeConfigOrchestrator(
                build_test_agere_config(
                    enable_pr_monitoring=enabled,
                    experimental_enable_pr_auto_fix=auto_fix,
                )
            ),
            harness_files=HarnessFilesManager(
                sources=(), trust_store=TrustedFoldersManager()
            ).for_session(tmp_path),
            build_agents=cast(Any, None),
        )

    host = UnifiedHarnessBackendHostAdapter(
        cast(Any, Mock()),
        cast(Any, None),
        build_read_context=build_read_context,
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    )

    # The stored session's cwd comes from its runtime host, which the inert
    # harness does not have: its context is the host's.
    async def stored_session_context(session_id: str) -> UnifiedReadContext:
        return await build_read_context(None)

    host._stored_session_context = stored_session_context
    return host


class TestAgentPullRequestList:
    @pytest.fixture(autouse=True)
    def readable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.find_cli_binary", lambda name: name
        )

    @pytest.fixture(autouse=True)
    def authored(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, bool | None]:
        author: dict[str, bool | None] = {"mine": True}
        monkeypatch.setattr(
            "agere.app_server._unified_subscriptions.gh_account_authorship",
            lambda _url, _cwd: author["mine"],
        )
        return author

    @pytest.mark.asyncio
    async def test_detaching_turns_off_the_sessions_automations_but_not_github_auto_merge(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=True)
        calls: list[bool] = []
        _patch_set_auto_merge(
            monkeypatch, lambda gh_path, host, ref, *, enabled: calls.append(enabled)
        )
        adapter, _services = self._adapter(tmp_path, auto_fix=True)
        monkeypatch.setattr(adapter, "_runs_in_desktop", lambda: True)
        artifact = _seed_service_with_artifact(adapter._artifact_service)
        adapter._auto_fixable = AsyncMock(return_value=[artifact.external_key])
        host = _artifact_host(tmp_path, pr_monitoring=True, auto_fix=True)
        host._adapters[SESSION_ID] = adapter

        try:
            await _auto_fix(host, artifact)
            await _archive_on_merge(host, artifact)
            result = await adapter.detach_pull_request(
                DetachPullRequestArgs(pull_request=artifact.external_url)
            )
        finally:
            await _close_cache()

        assert calls == []
        assert adapter._artifact_service.list_artifacts() == []
        assert [
            (item.enabled, item.archive_on_merge)
            for item in adapter._subscriptions.snapshot()
        ] == [(False, None)]
        assert "Nothing changed on GitHub" in result.message

    @staticmethod
    def _host_of(tmp_path: Path, adapter: Any) -> Any:
        host = _artifact_host(tmp_path, pr_monitoring=True)
        host._adapters[SESSION_ID] = adapter
        return host

    @staticmethod
    def _adapter(
        tmp_path: Path, **config: Any
    ) -> tuple[Any, FakeSessionBackendServices]:
        services = FakeSessionBackendServices()
        adapter = _artifact_adapter(tmp_path, services=services, **config)
        adapter._artifact_service._session_dir.mkdir(parents=True, exist_ok=True)
        _write_metadata(adapter._artifact_service._session_dir, artifacts=[])
        return adapter, services

    @pytest.mark.asyncio
    async def test_the_agent_attaches_a_pull_request_without_its_automations(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        adapter, services = self._adapter(
            tmp_path,
            auto_fix=True,
            pr_auto_fix_new_prs=True,
            pr_auto_merge_new_prs=True,
            pr_archive_on_merge_new_prs=True,
        )
        host = self._host_of(tmp_path, adapter)

        try:
            result = await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
            await asyncio.gather(*adapter._subscription_tasks)
        finally:
            await _close_cache()

        assert (result.url, result.attached) == (_PR_URL, True)
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            _PR_URL
        ]
        assert [method for method, _ in services.notifications] == ["artifacts/created"]
        assert adapter._subscriptions.snapshot() == []

    @pytest.mark.asyncio
    async def test_a_subagents_call_attaches_to_the_root(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        adapter, services = self._adapter(tmp_path)
        await TestSubagentShellEffects._register_then_update(
            adapter, registered=[], updated=[]
        )
        host = self._host_of(tmp_path, adapter)

        try:
            await host.attach_pull_request(
                TestSubagentShellEffects.CHILD_ID,
                AttachPullRequestArgs(pull_request=_PR_URL),
            )
        finally:
            await _close_cache()

        assert [a.session_id for a in adapter._artifact_service.list_artifacts()] == [
            SESSION_ID
        ]
        (_, created) = services.notifications[-1]
        assert isinstance(created, ArtifactCreatedParams)
        assert created.session_id == SESSION_ID

    @pytest.mark.asyncio
    async def test_a_detached_pull_request_stays_gone_until_the_agent_attaches_it(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        adapter, services = self._adapter(tmp_path)
        host = self._host_of(tmp_path, adapter)

        try:
            await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
            detached = await host.detach_pull_request(
                SESSION_ID, DetachPullRequestArgs(pull_request="#86105")
            )
            metadata = SessionLoader.load_metadata(
                adapter._artifact_service._session_dir
            )
            again = await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
        finally:
            await _close_cache()

        assert detached.url == _PR_URL
        assert metadata.artifacts == []
        assert [a.external_url for a in metadata.dismissed_artifacts] == [_PR_URL]
        assert [
            method
            for method, _ in services.notifications
            if method != "artifacts/updated"
        ] == ["artifacts/created", "artifacts/dismissed", "artifacts/created"]
        assert again.attached is True
        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            _PR_URL
        ]

    @pytest.mark.asyncio
    async def test_a_pull_request_the_session_does_not_show_is_not_detached(
        self, tmp_path: Path
    ) -> None:
        adapter, _services = self._adapter(tmp_path)

        with pytest.raises(PullRequestToolError, match="does not show"):
            await adapter.detach_pull_request(DetachPullRequestArgs(pull_request="7"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("github_listed", "says"),
        [(False, "is a GitLab merge request"), (True, "pass the URL")],
    )
    async def test_a_bare_number_never_detaches_a_github_pr_for_a_listed_gitlab_mr(
        self,
        tmp_path: Path,
        github: _GitHub,
        monkeypatch: pytest.MonkeyPatch,
        github_listed: bool,
        says: str,
    ) -> None:
        github.snapshot = _snapshot()
        monkeypatch.setattr(
            "agere.app_server._session_artifacts.resolve_gitlab_repo_id",
            AsyncMock(return_value=4242),
        )
        adapter, _services = self._adapter(tmp_path)
        await adapter._artifact_service.on_shell_effect(
            GLAB_COMMAND, GLAB_STDOUT, "", "completed"
        )

        try:
            if github_listed:
                await adapter.attach_pull_request(
                    AttachPullRequestArgs(
                        pull_request="https://github.com/mistralai/dashboard/pull/7"
                    )
                )
            with pytest.raises(PullRequestToolError, match=says):
                await adapter.detach_pull_request(
                    DetachPullRequestArgs(pull_request="7")
                )
        finally:
            await _close_cache()

        assert len(adapter._artifact_service.list_artifacts()) == 1 + github_listed

    @pytest.mark.asyncio
    async def test_a_github_url_never_detaches_an_enterprise_pull_request(
        self, tmp_path: Path
    ) -> None:
        adapter, _services = self._adapter(tmp_path)
        github_com = _github_artifact()
        assert github_com.details is not None
        enterprise = github_com.model_copy(
            update={
                "external_key": "ghe.example.com/mistralai/dashboard/pull/86105",
                "external_url": "https://ghe.example.com/mistralai/dashboard/pull/86105",
                "details": github_com.details.model_copy(
                    update={"repo_host": "ghe.example.com"}
                ),
            }
        )
        adapter._artifact_service._artifacts[enterprise.external_key] = enterprise

        with pytest.raises(PullRequestToolError, match="does not show"):
            await adapter.detach_pull_request(
                DetachPullRequestArgs(pull_request=_PR_URL)
            )

        assert adapter._artifact_service.list_artifacts() == [enterprise]

    @pytest.mark.asyncio
    async def test_a_subagent_cannot_detach_its_roots_pull_request(
        self, tmp_path: Path, github: _GitHub
    ) -> None:
        github.snapshot = _snapshot()
        adapter, _services = self._adapter(tmp_path)
        await TestSubagentShellEffects._register_then_update(
            adapter, registered=[], updated=[]
        )
        host = self._host_of(tmp_path, adapter)

        try:
            await host.attach_pull_request(
                SESSION_ID, AttachPullRequestArgs(pull_request=_PR_URL)
            )
            with pytest.raises(PullRequestToolError, match="Only a top-level session"):
                await host.detach_pull_request(
                    TestSubagentShellEffects.CHILD_ID,
                    DetachPullRequestArgs(pull_request=_PR_URL),
                )
        finally:
            await _close_cache()

        assert [a.external_url for a in adapter._artifact_service.list_artifacts()] == [
            _PR_URL
        ]

    @pytest.mark.asyncio
    async def test_a_subscription_store_failure_is_a_tool_error(
        self, tmp_path: Path, github: _GitHub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        github.snapshot = _snapshot(is_auto_merge_enabled=False)
        adapter, _services = self._adapter(tmp_path)

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, "Could not save the subscriptions"
            )

        monkeypatch.setattr(adapter, "dismiss_artifact", refuse)

        try:
            await adapter.attach_pull_request(
                AttachPullRequestArgs(pull_request=_PR_URL)
            )
            with pytest.raises(PullRequestToolError, match="Could not save"):
                await adapter.detach_pull_request(
                    DetachPullRequestArgs(pull_request=_PR_URL)
                )
        finally:
            await _close_cache()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pull_request", "says"),
        [
            ("https://gitlab.com/group/project/-/merge_requests/5", "GitLab merge"),
            ("https://ghe.example.com/o/r/pull/5", "Only github.com"),
        ],
    )
    async def test_only_github_pull_requests_are_attached(
        self, tmp_path: Path, pull_request: str, says: str
    ) -> None:
        adapter, _services = self._adapter(tmp_path)

        with pytest.raises(PullRequestToolError, match=says):
            await adapter.attach_pull_request(
                AttachPullRequestArgs(pull_request=pull_request)
            )

        assert adapter._artifact_service.list_artifacts() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pr_monitoring", "sandbox", "says"),
        [(False, None, "PR monitoring is off"), (True, object(), "sandboxed")],
    )
    async def test_nothing_is_attached_where_agere_does_not_read_pull_requests(
        self, tmp_path: Path, pr_monitoring: bool, sandbox: object, says: str
    ) -> None:
        adapter, _services = self._adapter(tmp_path, pr_monitoring=pr_monitoring)
        if sandbox is not None:
            adapter._adapter_config = cast(Any, SimpleNamespace(sandbox=sandbox))

        with pytest.raises(PullRequestToolError, match=says):
            await adapter.attach_pull_request(
                AttachPullRequestArgs(pull_request=_PR_URL)
            )
