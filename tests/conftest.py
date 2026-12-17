from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Generator
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any

import keyring
from keyring.backend import KeyringBackend
import keyring.errors
import pytest
import pytest_asyncio
import respx.mocks
import tomli_w

from agere.app_server._process_services import ProcessServices, StartupTiming
from agere.core.config import (
    AgereConfigSchema,
    AgereConfigSchemaType,
    ModelConfig,
    ProviderConfig,
    SessionLoggingConfig,
    build_default_orchestrator,
)
from agere.core.config.agere_schema import DEFAULT_PROVIDERS
from agere.core.config.harness_files import (
    HarnessFilesManager,
    init_harness_files_manager,
    reset_harness_files_manager,
)
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.utils.concurrency import run_sync
from agere.utils import keyring as keyring_utils
from agere.utils.platform import resolve_windows_shell
from agere.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.process_services import fake_process_services
from tests.stubs.respx_httpx2 import HTTPCore2Mocker

respx.mocks.DEFAULT_MOCKER = HTTPCore2Mocker.name

_TESTS_ROOT = Path(__file__).parent
_HOST_PLATFORM = sys.platform
# The `AGERE_<FIELD>` names the environment config layer reads; it also reads
# `AGERE_<FIELD>__<SUBFIELD>`, case-insensitively.
_CONFIG_ENV_NAMES = frozenset(
    f"AGERE_{field.upper()}" for field in AgereConfigSchema.model_fields
)
_LOCAL_XDIST_GROUPS = {
    Path("core/test_history_properties.py"): "history_properties",
    Path("core/test_system_prompt.py"): "git_processes",
    Path("core/test_trusted_folders.py"): "git_processes",
    Path("core/test_worktree.py"): "git_processes",
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    local_run = not os.environ.get("BUILDKITE") and not os.environ.get("GITHUB_ACTIONS")
    relative_paths = [_relative_test_path(item) for item in items]
    # Serialize e2e CLI trees only beside the unit suite, where they would overload the machine.
    serialize_e2e = any(
        path is not None and path.parts[0] != "e2e" for path in relative_paths
    )
    for item, relative_path in zip(items, relative_paths, strict=True):
        if relative_path is None:
            continue
        if local_run and (group := _LOCAL_XDIST_GROUPS.get(relative_path)):
            item.add_marker(pytest.mark.xdist_group(name=group))
            continue
        if relative_path.parts[0] != "e2e" or not serialize_e2e:
            continue
        if relative_path.name == "test_mock_server.py":
            continue
        group = (
            "subprocess_characterization"
            if relative_path.parts[1] == "agent_loop_characterization"
            else "subprocess_cli"
        )
        item.add_marker(pytest.mark.xdist_group(name=group))


def _relative_test_path(item: pytest.Item) -> Path | None:
    try:
        return Path(item.path).relative_to(_TESTS_ROOT)
    except ValueError:
        return None


class _EmptyKeyring(KeyringBackend):
    """A keyring backend that stores nothing, used to keep tests off the real OS keyring."""

    priority = 1  # type: ignore[assignment]

    def get_password(self, service: str, username: str) -> str | None:
        return None

    def set_password(self, service: str, username: str, password: str) -> None:
        return None

    def delete_password(self, service: str, username: str) -> None:
        raise keyring.errors.PasswordDeleteError()


@pytest.fixture(autouse=True, scope="session")
def _skip_fsync() -> Generator[None]:
    # Session storage fsyncs on every journal write, about a hundred times per
    # session test. On CI's shared disks those fsyncs, from every worker at once,
    # pushed whole files of tests past the 10 s timeout. Nothing in-process ever
    # crashes, so tests never rely on the durability fsync buys.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", lambda _fd: None)
        yield


@pytest.fixture(autouse=True)
def _no_generated_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    # A generated title is a real model call, which would take a scripted
    # reply meant for a turn. A title test removes the variable.
    monkeypatch.setenv("AGERE_TEST_DISABLE_AUTO_TITLE", "1")


@pytest.fixture(autouse=True)
def _reset_windows_shell_cache() -> None:
    # resolve_windows_shell is cached for the process; tests vary sys.platform,
    # env, and shutil.which between cases, so clear it before each test.
    resolve_windows_shell.cache_clear()


@pytest.fixture(autouse=True)
def _reset_mcp_manifest_cache() -> None:
    # Keyed by a manifest's path, size and mtime: a test that rewrites one in
    # the same tick with the same size would read another test's answer.
    from agere.core.plugins import unsupported

    unsupported._servers_with_apps.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_process_tls(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    # The process's TLS settings follow every config a test loads, so one
    # test's trust store or client certificate would reach the next test's
    # clients.
    from agere.utils import http as http_module

    monkeypatch.setattr(http_module, "_use_system_trust_store", False)
    monkeypatch.setattr(http_module, "_client_certificate", None)
    monkeypatch.setattr(http_module, "_pinned", False)
    http_module.build_ssl_context.cache_clear()
    yield
    http_module.build_ssl_context.cache_clear()


@pytest.fixture(autouse=True)
def _no_provider_model_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sessions never ask a provider's model catalogue over the network; a test of
    # the catalogue sets its own fetcher factory.
    try:
        from agere.app_server import _completion_facts
        from agere_local_harness.agere.completion_profile import PROCESS_CATALOGUE_CACHE
    except ImportError:
        return
    monkeypatch.setattr(_completion_facts, "catalogue_fetcher_factory", None)
    PROCESS_CATALOGUE_CACHE.clear()


@pytest.fixture(autouse=True)
def _isolate_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off the developer's git config.

    Tests create throwaway repos and real commits; without this, settings from
    ~/.gitconfig leak in: commit.gpgsign=true makes every test commit ping the
    developer's signing agent (and fail where the agent can't prompt). Repos
    that need an identity set user.name/email themselves.

    Redirecting the global/system config is not enough on every git build, so we
    also inject commit.gpgsign=false through GIT_CONFIG_COUNT, which git applies
    after all config files and thus overrides any leaked signing setting.
    """
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GCM_INTERACTIVE", "never")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


@pytest.fixture(autouse=True)
def _disable_os_keyring(_fixture_dirs: Path) -> Generator[None]:
    """Keep the suite off the real OS keyring.

    ``resolve_api_key`` and ``AgereConfigSchema`` API-key validation now consult the keyring, so
    without this every config construction would touch the real Keychain. We install an
    empty backend (rather than patching ``keyring.get_password``) so tests that swap in
    their own backend via ``keyring.set_keyring`` still work. Tests that exercise keyring
    behaviour opt in by patching ``keyring.get_password`` / ``set_password`` directly.

    Uses a private ``MonkeyPatch.context()`` so a test calling ``monkeypatch.undo()``
    cannot re-enable ``/usr/bin/security`` and touch the developer's real macOS Keychain.
    """
    original = keyring.get_keyring()
    with pytest.MonkeyPatch.context() as mp:
        # Pytest creates _fixture_dirs with mode 0700. Give the fake keyring's
        # UID-scoped OIDC locks that private directory, not the OS temp dir.
        mp.setenv("XDG_RUNTIME_DIR", str(_fixture_dirs))
        mp.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        mp.setattr(keyring_utils, "_should_use_macos_security", lambda: False)
        keyring.set_keyring(_EmptyKeyring())
        keyring_utils.clear_api_key_keyring_cache()
        reset_token_store_state()
        from agere.core.config import agere_schema

        agere_schema._ENV_VALUE_ORIGINS.clear()
        try:
            yield
        finally:
            agere_schema._ENV_VALUE_ORIGINS.clear()
            keyring_utils.clear_api_key_keyring_cache()
            reset_token_store_state()
            keyring.set_keyring(original)


def get_base_config() -> dict[str, Any]:
    return {
        "active_model": "devstral-latest",
        # The suite mocks the Mistral chat-completions route, so the model an
        # unpinned config falls back to is that provider's, not the built-in
        # default one.
        "catalog_default_model": "devstral-latest",
        "providers": [
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "MISTRAL_API_KEY",
                "api_style": "openai",
            }
        ],
        "models": [
            {
                "name": "mistral-vibe-cli-latest",
                "provider": "mistral",
                "alias": "devstral-latest",
            }
        ],
        "enable_telemetry": False,
    }


@pytest.fixture(autouse=True)
def _fixture_dirs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Avoid scanning the base for the next number on every test, but keep
    # pytest in charge of cleaning up the base directory.
    return Path(tempfile.mkdtemp(prefix="t-", dir=tmp_path_factory.getbasetemp()))


@pytest.fixture(autouse=True)
def tmp_working_directory(monkeypatch: pytest.MonkeyPatch, config_dir: Path) -> Path:
    # Inside the sandbox home (the folder holding ``.agere``): project discovery
    # stops at that folder's level, so a cwd beside it would walk on up to the
    # developer's real home and read its ``.agere/config.toml``.
    tmp_working_directory = config_dir.parent / "test_cwd"
    tmp_working_directory.mkdir()
    monkeypatch.chdir(tmp_working_directory)
    return tmp_working_directory


@pytest.fixture(autouse=True)
def config_dir(monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path) -> Path:
    tmp_path = _fixture_dirs / "agere"
    config_dir = tmp_path / ".agere"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.toml"
    config_file.write_text(tomli_w.dumps(get_base_config()), encoding="utf-8")

    # Variables exported in the developer's shell would otherwise reach every
    # test: AGERE_HOME points them all at one directory, and config settings
    # override the test config through the environment layer. Other AGERE_*
    # variables, such as CI inputs, are left alone.
    for name in list(os.environ):
        key = name.upper()
        if key == "AGERE_HOME" or key.split("__", 1)[0] in _CONFIG_ENV_NAMES:
            monkeypatch.delenv(name)
    monkeypatch.setattr("agere.utils.agere_home._DEFAULT_AGERE_HOME", config_dir)
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "agere.core.paths._agents_home._DEFAULT_AGENTS_HOME", agents_dir
    )

    return config_dir


@pytest.fixture(autouse=True)
def _reset_trusted_folders_manager(config_dir: Path) -> None:
    """Prevent the singleton from writing to the real ~/.agere/trusted_folders.toml.

    The module-level ``trusted_folders_manager`` captures its file path at import
    time (before any monkeypatch), so it would otherwise target the real home
    directory.  Redirect it to the temp config dir used by the ``config_dir``
    fixture.
    """
    from agere.core.trusted_folders import _PersistedDecisions, trusted_folders_manager

    # Instance monkeypatches can leave restored methods bound to the singleton.
    vars(trusted_folders_manager).clear()
    trusted_folders_manager._decisions = _PersistedDecisions(
        config_dir / "trusted_folders.toml"
    )
    trusted_folders_manager._session_trusted = []


def forget_env_value_origin(env_key: str) -> None:
    """Drop the origin record a test made with ``record_env_value_origin``."""
    from agere.core.config import agere_schema

    agere_schema._ENV_VALUE_ORIGINS.pop(env_key, None)


@pytest.fixture(autouse=True)
def _process_api_keys(
    monkeypatch: pytest.MonkeyPatch, _disable_os_keyring: None
) -> Generator[None]:
    """Each test runs as a process of its own would: with its own API keys.

    A keyring read an app server's loop left to a thread ends before the test
    does: it never reaches the keyring ``_disable_os_keyring``, set up first
    and so torn down after this, restores. One still running fails the test.
    """
    from agere.utils import api_keys

    keys = api_keys._ProcessApiKeys()
    monkeypatch.setattr(api_keys, "_keys", keys)
    yield
    if not keys.keyring_reads.wait_for_reads(timeout=10):
        pytest.fail("A keyring read the loop left to a thread outlived the test")


@pytest.fixture(autouse=True)
def _init_harness_files_manager():
    reset_harness_files_manager()
    init_harness_files_manager("user", "project")
    yield
    reset_harness_files_manager()


@pytest.fixture(autouse=True)
def _scratchpad_dir(
    monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path
) -> Generator[Path]:
    scratchpad_root = _fixture_dirs / "scratchpad"
    scratchpad_root.mkdir()
    _counter = 0

    def _fake_mkdtemp(prefix: str = "") -> str:
        nonlocal _counter
        _counter += 1
        d = scratchpad_root / f"{prefix}{_counter}"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    # Replace Scratchpad's module reference instead of mutating the process-wide
    # tempfile module, which would also affect build-backend tests.
    monkeypatch.setattr(
        "agere.core.scratchpad.tempfile", SimpleNamespace(mkdtemp=_fake_mkdtemp)
    )

    yield scratchpad_root


@pytest.fixture(autouse=True)
def _mock_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "mock")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "mock")
    monkeypatch.setenv("OPENAI_API_KEY", "mock")
    monkeypatch.setenv("VERTEX_API_KEY", "mock")
    monkeypatch.setenv("REASONING_API_KEY", "mock")


@pytest.fixture(autouse=True)
def _offline_production_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """Services an entry point builds itself use isolated test services."""

    def create(
        _cls: type[ProcessServices], *, startup_timing: StartupTiming | None = None
    ) -> ProcessServices:
        return fake_process_services(startup_timing=startup_timing)

    monkeypatch.setattr(ProcessServices, "create", classmethod(create))


@pytest_asyncio.fixture
async def process_services() -> AsyncIterator[ProcessServices]:
    """This test's process services, as an entry point would build them."""
    services = fake_process_services()
    yield services
    await services.close()


@pytest.fixture(autouse=True)
def _mock_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the platform to Linux with /bin/sh on POSIX hosts.

    This keeps platform-specific system prompt generation consistent on the
    Linux CI runners and macOS dev machines. On Windows the real platform
    stays, so the suite exercises the Windows branches there (DSK-1495).
    """
    if _HOST_PLATFORM == "win32":
        return
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SHELL", "/bin/sh")


@pytest.fixture(autouse=True)
def _empty_login_profile(monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path) -> None:
    """Keep the developer's shell startup files out of commands the tests run.

    The Unified Harness picks zsh when no shell is configured and reads its
    login profile once per session; a slow profile made shell tests time out.
    ``ZDOTDIR`` names an empty directory, so zsh reads none of the user's
    files, and the variables naming a startup file for sh and bash are unset.
    ``HOME`` is left alone: tests rely on it for git and tool caches.
    """
    zdotdir = _fixture_dirs / "zdotdir"
    zdotdir.mkdir()
    monkeypatch.setenv("ZDOTDIR", str(zdotdir))
    for name in ("BASH_ENV", "ENV"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def host_platform(_mock_platform: None, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(sys, "platform", _HOST_PLATFORM)
    return _HOST_PLATFORM


@pytest.fixture
def mock_prompts_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    project = tmp_path / "project" / ".agere" / "prompts"
    user = tmp_path / "home" / ".agere" / "prompts"
    project.mkdir(parents=True)
    user.mkdir(parents=True)

    class _MockManager(HarnessFilesManager):
        @property
        def project_prompts_dirs(self) -> list[Path]:
            return [project]

        @property
        def user_prompts_dirs(self) -> list[Path]:
            return [user]

    monkeypatch.setattr(
        "agere.core.prompts.get_harness_files_manager",
        lambda: _MockManager(sources=("user",)),
    )
    return project, user


@pytest.fixture
def agere_config() -> AgereConfigSchema:
    return build_test_agere_config()


@pytest.fixture(params=[AgereConfigSchema], ids=["agere_config_schema"])
def config_cls(request: pytest.FixtureRequest) -> AgereConfigSchemaType:
    return request.param


@pytest.fixture
def make_config(config_cls: AgereConfigSchemaType) -> Callable[..., AgereConfigSchema]:
    def _make(**kwargs: Any) -> AgereConfigSchema:
        return build_test_agere_config(config_cls=config_cls, **kwargs)

    return _make


@pytest.fixture
def make_orchestrator() -> Callable[
    [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
]:
    """Build the default config orchestrator lazily.

    The factory is async because the orchestrator builds its layer stack lazily;
    call it after seeding the on-disk config.
    """

    async def _make() -> ConfigOrchestrator[AgereConfigSchema]:
        return await build_default_orchestrator()

    return _make


# The provider and model the suite's HTTP mocks answer for.
_TEST_PROVIDER = ProviderConfig(
    name="mistral",
    api_base="https://api.mistral.ai/v1",
    api_key_env_var="MISTRAL_API_KEY",
    api_style="openai",
)
_TEST_MODEL = ModelConfig(
    name="mistral-vibe-cli-latest",
    provider="mistral",
    alias="devstral-latest",
    input_price=0.7,
    output_price=2.1,
    cached_input_price=0.07,
)


def _prepare_test_config_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    session_logging = kwargs.pop("session_logging", None)
    kwargs["session_logging"] = (
        SessionLoggingConfig(enabled=False)
        if session_logging is None
        else session_logging
    )
    enable_update_checks = kwargs.pop("enable_update_checks", None)
    kwargs["enable_update_checks"] = (
        False if enable_update_checks is None else enable_update_checks
    )
    if models := kwargs.get("models"):
        if isinstance(models, dict):
            kwargs.setdefault("active_model", next(iter(models)))
        else:
            kwargs.setdefault("active_model", models[0].alias)
    else:
        # The suite mocks the Mistral chat-completions route, so a config built
        # here names that provider's model instead of the built-in default one.
        kwargs.setdefault("providers", [*DEFAULT_PROVIDERS, _TEST_PROVIDER])
        kwargs["models"] = [_TEST_MODEL]
        kwargs.setdefault("active_model", _TEST_MODEL.alias)
    # PR monitoring runs gh/glab against the session's checkout in the
    # background; off in the configs built here so a checkout with a forge
    # remote never reaches the real CLI. Artifact tests pass
    # enable_pr_monitoring=True. Sessions built from config files (api_host,
    # HarnessProcess) keep the schema default, which is on.
    kwargs.setdefault("enable_pr_monitoring", False)
    # Use the lightweight test system prompt unless a test asks for a real one.
    kwargs.setdefault("system_prompt_id", "tests")
    # Keep the test prompt minimal: skip project-context discovery unless a
    # test opts in.
    kwargs.setdefault("include_project_context", False)
    return kwargs


async def wait_until(
    pilot: Any, predicate: Callable[[], bool], timeout: float = 2.0
) -> bool:
    """Poll the Textual app until ``predicate`` holds, returning whether it did.

    Returns ``True`` as soon as ``predicate()`` is truthy, or ``False`` if the
    timeout elapses first. It deliberately does not raise: callers assert the
    result (``assert await wait_until(...)`` to require the state, or
    ``assert not await wait_until(...)`` to require a state stays absent for the
    window).

    The short ``pilot.pause`` delay both yields to the message pump and advances
    wall-clock time so timer/debounce-driven UI state settles. This is *not* a
    substitute for synchronising on real state: wait on *authoritative* signals
    (e.g. server-confirmed queue length via ``app.app_server``) rather than the
    client's optimistic projections (``len(app._queue)`` is set before the enqueue
    RPC lands), which is a common source of ordering flakes.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await pilot.pause(0.05)
    return predicate()


def build_test_agere_config(
    config_cls: AgereConfigSchemaType = AgereConfigSchema, **kwargs
) -> AgereConfigSchema:
    return config_cls(**_prepare_test_config_kwargs(kwargs))


def build_test_agere_config_schema(**kwargs) -> AgereConfigSchema:
    return AgereConfigSchema(**_prepare_test_config_kwargs(kwargs))


type ConfigBuilder = Callable[..., AgereConfigSchema]


@pytest.fixture(params=[build_test_agere_config_schema], ids=["agere_config_schema"])
def build_config(request: pytest.FixtureRequest) -> ConfigBuilder:
    return request.param


type ConfigLoader = Callable[[], AgereConfigSchema]


def _load_agere_config_schema() -> AgereConfigSchema:
    return run_sync(build_default_orchestrator()).config


@pytest.fixture(params=[_load_agere_config_schema], ids=["agere_config_schema"])
def load_config(request: pytest.FixtureRequest) -> ConfigLoader:
    """Loader that reads the persisted config through the orchestrator layer stack."""
    return request.param


type OrchestratorLoader[C: AgereConfigSchema] = Callable[[C], ConfigOrchestrator[C]]


async def _load_orchestrator(
    config: AgereConfigSchema,
) -> ConfigOrchestrator[AgereConfigSchema]:
    return FakeConfigOrchestrator(config)


@pytest.fixture
def load_orchestrator() -> OrchestratorLoader[AgereConfigSchema]:
    """Wraps a config into the default orchestrator by injecting its set fields
    into the highest-priority OverridesLayer, exposed via ConfigOrchestrator.
    """

    def load(config: AgereConfigSchema) -> ConfigOrchestrator[AgereConfigSchema]:
        return run_sync(_load_orchestrator(config))

    return load
