"""Unit coverage for the runtime snapshot's auto-approve (YOLO) policy clamp and
the session-start credential gate.
"""

from __future__ import annotations

from pathlib import Path
import threading
import tomllib
from typing import Any, cast

import pytest

from agere.app_server import _runtime as runtime_module
from agere.app_server._process_services import ProcessServices
from agere.app_server._runtime import (
    HarnessProcess,
    _effective_bypass_tool_permissions,
    build_unified_runtime_snapshot,
)
from agere.app_server.protocol import SessionOptions
from agere.core.agents.manager import AgentManager
from agere.core.config import AgereConfigSchema, MissingAPIKeyError
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.system_prompt import ProjectContextProvider
from agere.utils.api_keys import process_keyring_reads
from agere.utils.keyring import clear_api_key_keyring_cache
from tests.conftest import build_test_agere_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.slow_keyring import SlowKeyring


def _snapshot(config: AgereConfigSchema, *, auto_approve: bool = False):
    orchestrator = FakeConfigOrchestrator(config)
    return build_unified_runtime_snapshot(
        cast(Any, orchestrator),
        AgentManager(cast(Any, orchestrator)),
        auto_approve=auto_approve,
    )


class TestEffectiveBypassToolPermissions:
    def test_default_allows_the_flag(self) -> None:
        config = build_test_agere_config()
        assert _effective_bypass_tool_permissions(config, True) is True

    def test_disabled_mode_clamps_the_flag(self) -> None:
        config = build_test_agere_config(enable_auto_approve=False)
        assert _effective_bypass_tool_permissions(config, True) is False

    def test_disabled_mode_clamps_the_config_field(self) -> None:
        config = build_test_agere_config(
            enable_auto_approve=False, bypass_tool_permissions=True
        )
        assert _effective_bypass_tool_permissions(config, False) is False

    def test_disabled_mode_keeps_normal_prompts(self) -> None:
        config = build_test_agere_config(enable_auto_approve=False)
        assert _effective_bypass_tool_permissions(config, False) is False


class TestRuntimeSnapshotBypass:
    def test_snapshot_reports_the_flag(self) -> None:
        snapshot = _snapshot(build_test_agere_config(), auto_approve=True)
        assert snapshot.bypass_tool_permissions is True

    def test_snapshot_reports_the_clamp_and_explains_it(self) -> None:
        config = build_test_agere_config(enable_auto_approve=False)
        snapshot = _snapshot(config, auto_approve=True)

        assert snapshot.bypass_tool_permissions is False
        assert any("enable_auto_approve" in issue.message for issue in snapshot.issues)
        assert not any("admin-managed" in issue.message for issue in snapshot.issues)

    def test_snapshot_without_the_flag_has_no_clamp_issue(self) -> None:
        config = build_test_agere_config(enable_auto_approve=False)
        snapshot = _snapshot(config)

        assert snapshot.bypass_tool_permissions is False
        assert not any(
            "enable_auto_approve" in issue.message for issue in snapshot.issues
        )


@pytest.mark.asyncio
async def test_opening_a_session_rebuilds_its_config_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    rebuilt_on: list[int] = []
    rebuild = ConfigOrchestrator.rebuild

    def recording_rebuild(self: ConfigOrchestrator[Any]) -> None:
        rebuilt_on.append(threading.get_ident())
        rebuild(self)

    monkeypatch.setattr(ConfigOrchestrator, "rebuild", recording_rebuild)
    process = HarnessProcess(services=process_services)
    try:
        await process.build_unified_session_context(SessionOptions(cwd=str(tmp_path)))
    finally:
        await process.close()

    assert rebuilt_on
    assert threading.get_ident() not in rebuilt_on


@pytest.mark.asyncio
async def test_opening_a_session_reads_git_and_skills_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    ran_on: dict[str, list[int]] = {"git status": [], "skill discovery": []}
    get_git_status = ProjectContextProvider.get_git_status
    discover_session_skills = runtime_module.discover_session_skills

    def recording_get_git_status(self: ProjectContextProvider) -> str:
        ran_on["git status"].append(threading.get_ident())
        return get_git_status(self)

    def recording_discover_session_skills(*args: Any, **kwargs: Any) -> Any:
        ran_on["skill discovery"].append(threading.get_ident())
        return discover_session_skills(*args, **kwargs)

    monkeypatch.setattr(
        ProjectContextProvider, "get_git_status", recording_get_git_status
    )
    monkeypatch.setattr(
        runtime_module, "discover_session_skills", recording_discover_session_skills
    )
    process = HarnessProcess(services=process_services)
    try:
        await process.build_unified_session_context(SessionOptions(cwd=str(tmp_path)))
    finally:
        await process.close()

    assert all(ran_on.values()), ran_on
    on_loop = [
        call for call, threads in ran_on.items() if threading.get_ident() in threads
    ]
    assert on_loop == []


@pytest.mark.asyncio
async def test_opening_a_session_waits_for_a_cold_keyring_read_before_the_key_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: the key lives only in a keyring the loop leaves to a thread.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    clear_api_key_keyring_cache()
    SlowKeyring("MISTRAL_API_KEY", "keyring-key", delay_s=0.2).install(monkeypatch)
    process = HarnessProcess(services=process_services)

    # Do: the gate must not read the cold cache as a missing key.
    try:
        with process_keyring_reads().off_loop(on_read=lambda: None):
            await process.build_unified_session_context(
                SessionOptions(cwd=str(tmp_path))
            )
    finally:
        await process.close()
        clear_api_key_keyring_cache()


@pytest.mark.asyncio
async def test_opening_a_session_writes_the_credentials_manifest_before_the_key_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
) -> None:
    # Prepare: no key anywhere, so the gate refuses the session.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("AGERE_TEST_DISABLE_KEYRING", "1")
    clear_api_key_keyring_cache()
    process = HarnessProcess(services=process_services)

    # Do
    try:
        with pytest.raises(MissingAPIKeyError):
            await process.build_unified_session_context(
                SessionOptions(cwd=str(tmp_path))
            )
    finally:
        await process.close()

    # Assert: the next launch can tell at once that onboarding is owed.
    manifest = tomllib.loads(
        (config_dir / "credentials-manifest.toml").read_text(encoding="utf-8")
    )
    assert manifest["api_key_env_var"] == "MISTRAL_API_KEY"
