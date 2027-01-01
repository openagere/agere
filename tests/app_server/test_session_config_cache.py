from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from agere.app_server._process_services import ProcessServices
import agere.app_server._runtime as runtime_module
from agere.app_server.protocol import SessionOptions
from agere.core.config.harness_files import HarnessFilesManager
from agere.core.trusted_folders import trusted_folders_manager


@pytest.fixture
def process(process_services: ProcessServices) -> runtime_module.HarnessProcess:
    return runtime_module.HarnessProcess(services=process_services)


def _write_user_config(config_dir: Path, **settings: Any) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _write_config_fragment(config_dir: Path, name: str, content: str) -> None:
    fragment = config_dir / "config.d" / name
    fragment.parent.mkdir(exist_ok=True)
    fragment.write_text(content, encoding="utf-8")


def _write_project_config(root: Path) -> Path:
    config_file = root / ".agere" / "config.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text('theme = "project"\n', encoding="utf-8")
    return config_file


@pytest.mark.asyncio
async def test_a_write_to_one_read_does_not_reach_the_next(
    tmp_path: Path, process: runtime_module.HarnessProcess
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    first = await process.build_unified_read_context(options)
    await first.config_orchestrator.set_field(
        "/theme", "changed", target_layer="overrides"
    )

    second = await process.build_unified_read_context(options)

    assert first.config.theme == "changed"
    assert second.config.theme != "changed"


@pytest.mark.asyncio
async def test_a_read_sees_an_edit_to_the_user_config(
    tmp_path: Path, config_dir: Path, process: runtime_module.HarnessProcess
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    _write_user_config(
        config_dir, session_logging={"save_dir": str(tmp_path / "before")}
    )
    before = await process.build_unified_read_context(options)

    _write_user_config(
        config_dir, session_logging={"save_dir": str(tmp_path / "after-the-edit")}
    )
    after = await process.build_unified_read_context(options)

    assert before.storage_root == str(tmp_path / "before")
    assert after.storage_root == str(tmp_path / "after-the-edit")


@pytest.mark.asyncio
async def test_trusting_the_project_config_rebuilds(
    tmp_path: Path, process: runtime_module.HarnessProcess
) -> None:
    _write_project_config(tmp_path)
    options = SessionOptions(cwd=str(tmp_path))
    untrusted = await process.build_unified_read_context(options)

    trusted_folders_manager.add_trusted(tmp_path)
    trusted = await process.build_unified_read_context(options)

    assert untrusted.config.theme != "project"
    assert trusted.config.theme == "project"


@pytest.mark.asyncio
async def test_an_environment_change_rebuilds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: runtime_module.HarnessProcess,
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    await process.build_unified_read_context(options)

    monkeypatch.setenv("AGERE_THEME", "from-the-environment")
    context = await process.build_unified_read_context(options)

    assert context.config.theme == "from-the-environment"


@pytest.mark.asyncio
async def test_session_only_trust_does_not_leak_to_untrusted_channel(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    _write_project_config(tmp_path)
    trusted_files = HarnessFilesManager(
        sources=("user", "project"), trust_store=trusted_folders_manager.for_session()
    )
    untrusted_files = HarnessFilesManager(
        sources=("user", "project"), trust_store=trusted_folders_manager.for_session()
    )
    channel_trusted = runtime_module.HarnessProcess(
        services=process_services, harness_files=trusted_files
    )
    channel_untrusted = runtime_module.HarnessProcess(
        services=process_services, harness_files=untrusted_files
    )

    trusted_ctx = await channel_trusted.build_unified_read_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=True)
    )
    untrusted_ctx = await channel_untrusted.build_unified_read_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=False)
    )

    assert trusted_ctx.config.theme == "project"
    assert untrusted_ctx.config.theme != "project"


@pytest.mark.asyncio
async def test_sources_and_user_config_are_isolated_in_shared_cache(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    _write_project_config(tmp_path)
    trusted_folders_manager.add_trusted(tmp_path)

    user_only = runtime_module.HarnessProcess(
        services=process_services, harness_files=HarnessFilesManager(sources=("user",))
    )
    with_project = runtime_module.HarnessProcess(
        services=process_services,
        harness_files=HarnessFilesManager(sources=("user", "project")),
    )
    supplied_a = runtime_module.HarnessProcess(
        services=process_services,
        harness_files=HarnessFilesManager(sources=("user",)),
        user_config={"theme": "nord"},
    )
    supplied_b = runtime_module.HarnessProcess(
        services=process_services,
        harness_files=HarnessFilesManager(sources=("user",)),
        user_config={"theme": "gruvbox"},
    )

    opts = SessionOptions(cwd=str(tmp_path))
    ctx_user = await user_only.build_unified_read_context(opts)
    ctx_project = await with_project.build_unified_read_context(opts)
    ctx_a = await supplied_a.build_unified_read_context(opts)
    ctx_b = await supplied_b.build_unified_read_context(opts)

    assert ctx_user.config.theme != "project"
    assert ctx_project.config.theme == "project"
    assert ctx_a.config.theme == "nord"
    assert ctx_b.config.theme == "gruvbox"


class _PrincipalCredential:
    """An OIDC session as a ``CachedPrincipal`` that is not an API key, which
    records whether its principal was read.
    """

    def __init__(self) -> None:
        self.reads = 0

    def has_credential(self) -> bool:
        return True

    def cached_principal(self) -> str | None:
        self.reads += 1
        return "user-1"
