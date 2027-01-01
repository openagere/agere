from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
import ssl
import tomllib
from typing import Literal, TypedDict, Unpack
from unittest.mock import MagicMock, patch

import pytest
import tomli_w

from agere.config_values import THINKING_LEVELS
from agere.core.config import (
    DEFAULT_PROVIDERS,
    AgereConfigSchema,
    MissingAPIKeyError,
    ModelConfig,
    ProviderConfig,
)
from agere.core.config.agere_schema import stored_tool_allowlist_patterns
from agere.core.config.builder import ConfigBuilder as _LayeredConfigBuilder
from agere.core.config.harness_files import (
    HarnessFilesManager,
    init_harness_files_manager,
    reset_harness_files_manager,
)
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.paths import AGERE_HOME
from agere.core.trusted_folders import trusted_folders_manager
from agere.core.types import Backend
from agere.utils.http import ClientCertificate, build_ssl_context, configure_ssl_context
from tests.conftest import ConfigBuilder, build_test_agere_config
from tests.stubs.fake_raw_layer import FakeRawLayer


class _ProviderConfigOverrides(TypedDict, total=False):
    api_key_env_var: str
    api_style: str
    backend: Backend
    reasoning_field_name: str
    project_id: str
    region: str


class _ModelConfigOverrides(TypedDict, total=False):
    temperature: float
    input_price: float
    output_price: float
    thinking: Literal["off", "low", "medium", "high"]
    auto_compact_threshold: int


def _default_provider(name: str) -> ProviderConfig:
    return next(provider for provider in DEFAULT_PROVIDERS if provider.name == name)


def _custom_provider(**overrides: Unpack[_ProviderConfigOverrides]) -> ProviderConfig:
    return ProviderConfig(
        name="custom-provider", api_base="https://custom.example/v1", **overrides
    )


def _custom_model(**overrides: Unpack[_ModelConfigOverrides]) -> ModelConfig:
    return ModelConfig(
        name="custom-model",
        provider="custom-provider",
        alias="custom-model",
        **overrides,
    )


def _custom_provider_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "custom-provider",
        "api_base": "https://custom.example/v1",
        "api_key_env_var": "CUSTOM_API_KEY",
    }
    payload.update(overrides)
    return payload


def _custom_model_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "custom-model",
        "provider": "custom-provider",
        "alias": "custom-model",
    }
    payload.update(overrides)
    return payload


class TestResolveConfigFile:
    def test_resolves_local_config_when_exists_and_folder_is_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        local_config_dir = tmp_path / ".agere"
        local_config_dir.mkdir()
        local_config = local_config_dir / "config.toml"
        local_config.write_text('active_model = "test"', encoding="utf-8")

        monkeypatch.setattr(trusted_folders_manager, "is_trusted", lambda _, **__: True)

        reset_harness_files_manager()
        init_harness_files_manager("user", "project")
        from agere.core.config.harness_files import get_harness_files_manager

        mgr = get_harness_files_manager()
        resolved = mgr.config_file
        assert resolved is not None
        assert resolved == local_config
        assert resolved.is_file()
        assert resolved.read_text(encoding="utf-8") == 'active_model = "test"'

    def test_resolves_global_config_when_folder_is_not_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        local_config_dir = tmp_path / ".agere"
        local_config_dir.mkdir()
        local_config = local_config_dir / "config.toml"
        local_config.write_text('active_model = "test"', encoding="utf-8")

        reset_harness_files_manager()
        init_harness_files_manager("user", "project")
        from agere.core.config.harness_files import get_harness_files_manager

        mgr = get_harness_files_manager()
        assert mgr.config_file == AGERE_HOME.path / "config.toml"

    def test_falls_back_to_global_config_when_local_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        # Ensure no local config exists
        assert not (tmp_path / ".agere" / "config.toml").exists()

        reset_harness_files_manager()
        init_harness_files_manager("user", "project")
        from agere.core.config.harness_files import get_harness_files_manager

        mgr = get_harness_files_manager()
        assert mgr.config_file == AGERE_HOME.path / "config.toml"

    def test_respects_agere_home_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert AGERE_HOME.path != tmp_path
        monkeypatch.setenv("AGERE_HOME", str(tmp_path))
        assert AGERE_HOME.path == tmp_path

    def test_returns_none_when_no_sources(self) -> None:
        mgr = HarnessFilesManager(sources=())
        assert mgr.config_file is None

    def test_user_only_returns_global_config(self) -> None:
        mgr = HarnessFilesManager(sources=("user",))
        assert mgr.config_file == AGERE_HOME.path / "config.toml"


class TestSaveUpdates:
    @pytest.mark.asyncio
    async def test_set_field_replaces_top_level_list_on_both_orchestrators(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        with config_file.open("wb") as f:
            tomli_w.dump({"disabled_skills": ["review", "other"]}, f)

        orch = await make_orchestrator()
        failures = await orch.set_field("/disabled_skills", ["review"])

        assert failures == []
        with config_file.open("rb") as f:
            assert tomllib.load(f)["disabled_skills"] == ["review"]

        await orch.reload()
        assert orch.config.disabled_skills == ["review"]


class TestMouseCaptureConfig:
    @pytest.mark.asyncio
    async def test_defaults_to_capturing_the_mouse(
        self,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        orch = await make_orchestrator()

        assert orch.config.enable_mouse_capture is True

    @pytest.mark.asyncio
    async def test_reads_the_setting_from_toml(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        with config_file.open("rb") as f:
            data = tomllib.load(f)
        data["enable_mouse_capture"] = False
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        orch = await make_orchestrator()

        assert orch.config.enable_mouse_capture is False

    @pytest.mark.asyncio
    async def test_reads_the_setting_from_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        monkeypatch.setenv("AGERE_ENABLE_MOUSE_CAPTURE", "false")

        orch = await make_orchestrator()

        assert orch.config.enable_mouse_capture is False


class TestSystemTrustStoreConfig:
    @pytest.mark.asyncio
    async def test_build_configures_ssl_context_from_toml(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        with config_file.open("rb") as f:
            data = tomllib.load(f)
        data["enable_system_trust_store"] = True
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        with patch(
            "agere.core.config.default_orchestrator.configure_ssl_context"
        ) as configure:
            orch = await make_orchestrator()

        assert orch.config.enable_system_trust_store is True
        configure.assert_called_once_with(
            enable_system_trust_store=True, client_certificate=None
        )

    @pytest.mark.asyncio
    async def test_build_configures_ssl_context_from_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        monkeypatch.setenv("AGERE_ENABLE_SYSTEM_TRUST_STORE", "true")

        with patch(
            "agere.core.config.default_orchestrator.configure_ssl_context"
        ) as configure:
            orch = await make_orchestrator()

        assert orch.config.enable_system_trust_store is True
        configure.assert_called_once_with(
            enable_system_trust_store=True, client_certificate=None
        )

    @pytest.mark.asyncio
    async def test_build_configures_the_client_certificate_from_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        monkeypatch.setenv("AGERE_ENABLE_SYSTEM_TRUST_STORE", "true")
        monkeypatch.setenv("AGERE_CLIENT_CERT", "~/certs/client.pem")
        monkeypatch.setenv("AGERE_CLIENT_KEY", "~/certs/client.key")
        monkeypatch.setenv("AGERE_CLIENT_KEY_PASSPHRASE", "hunter2")

        with patch(
            "agere.core.config.default_orchestrator.configure_ssl_context"
        ) as configure:
            await make_orchestrator()

        home = Path("~").expanduser()
        configure.assert_called_once_with(
            enable_system_trust_store=True,
            client_certificate=ClientCertificate(
                cert_file=str(home / "certs" / "client.pem"),
                key_file=str(home / "certs" / "client.key"),
                key_password="hunter2",
            ),
        )

    @pytest.mark.asyncio
    async def test_build_clears_cached_ssl_context_when_setting_changes(
        self,
        config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        configure_ssl_context(enable_system_trust_store=False)
        build_ssl_context.cache_clear()

        try:
            config_file = config_dir / "config.toml"
            with config_file.open("rb") as f:
                data = tomllib.load(f)

            data["enable_system_trust_store"] = False
            with config_file.open("wb") as f:
                tomli_w.dump(data, f)

            default_ctx = MagicMock(spec=ssl.SSLContext)
            with patch(
                "agere.utils.http.ssl.create_default_context", return_value=default_ctx
            ):
                await make_orchestrator()
                assert build_ssl_context() is default_ctx

            data["enable_system_trust_store"] = True
            with config_file.open("wb") as f:
                tomli_w.dump(data, f)

            truststore_ctx = MagicMock(spec=ssl.SSLContext)
            with patch(
                "agere.utils.http.truststore.SSLContext", return_value=truststore_ctx
            ):
                await make_orchestrator()
                assert build_ssl_context() is truststore_ctx
        finally:
            configure_ssl_context(enable_system_trust_store=False)
            build_ssl_context.cache_clear()

    @pytest.mark.asyncio
    async def test_build_configures_ssl_context_when_the_api_key_is_missing(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("AGERE_API_KEY", raising=False)
        config_file = config_dir / "config.toml"
        with config_file.open("rb") as f:
            data = tomllib.load(f)
        data["enable_system_trust_store"] = True
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        with patch(
            "agere.core.config.default_orchestrator.configure_ssl_context"
        ) as configure:
            orchestrator = await make_orchestrator()

        configure.assert_called_once_with(
            enable_system_trust_store=True, client_certificate=None
        )
        with pytest.raises(MissingAPIKeyError):
            orchestrator.config.require_active_provider_api_key()


class TestModelThinkingFieldUpdate:
    @pytest.mark.asyncio
    async def test_persists_thinking_to_toml(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        data = {
            "active_model": "my-model",
            "models": [{"name": "my-model", "provider": "openai", "alias": "my-model"}],
        }
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        orch = await make_orchestrator()
        await orch.set_field("/models/my-model/thinking", "high")

        with config_file.open("rb") as f:
            result = tomllib.load(f)
        entry = next(m for m in result["models"] if m["alias"] == "my-model")
        assert entry["thinking"] == "high"

    @pytest.mark.asyncio
    async def test_persists_thinking_for_correct_model(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        data = {
            "active_model": "model-b",
            "models": [
                {"name": "model-a", "provider": "openai", "alias": "model-a"},
                {"name": "model-b", "provider": "openai", "alias": "model-b"},
            ],
        }
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        orch = await make_orchestrator()
        await orch.set_field("/models/model-b/thinking", "max")

        with config_file.open("rb") as f:
            result = tomllib.load(f)
        model_a = next(m for m in result["models"] if m["alias"] == "model-a")
        model_b = next(m for m in result["models"] if m["alias"] == "model-b")
        assert model_a.get("thinking") is None
        assert model_b["thinking"] == "max"

    @pytest.mark.asyncio
    async def test_an_unset_thinking_stays_unset_through_load_and_writes(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        """*Prepare*: A config file with one model without `thinking` and one
        with thinking off.
        *Do*: Load it, then write the other model's thinking level.
        *Assert*: The first model's level stays unset in the loaded config and in
        the file, so the session picks the model's lowest setting; off stays set.
        """
        # Prepare
        config_file = config_dir / "config.toml"
        data = {
            "active_model": "glm",
            "models": [
                {"name": "gpt-4o", "provider": "openai", "alias": "glm"},
                {
                    "name": "model-b",
                    "provider": "openai",
                    "alias": "model-b",
                    "thinking": "off",
                },
            ],
        }
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        # Do
        orch = await make_orchestrator()
        loaded = orch.config.models["glm"].thinking_is_set
        await orch.set_field("/models/model-b/thinking", "high")

        # Assert
        with config_file.open("rb") as f:
            result = tomllib.load(f)
        glm = next(m for m in result["models"] if m["alias"] == "glm")
        assert loaded is False
        assert orch.config.models["glm"].thinking_is_set is False
        assert orch.config.models["model-b"].thinking_is_set is True
        assert "thinking" not in glm

    @pytest.mark.asyncio
    async def test_persists_thinking_from_model_mapping_as_legacy_list(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        data = {
            "active_model": "my-model",
            "models": {"my-model": {"name": "my-model", "provider": "openai"}},
        }
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        orch = await make_orchestrator()
        await orch.set_field("/models/my-model/thinking", "high")

        with config_file.open("rb") as f:
            result = tomllib.load(f)
        assert result["models"] == [
            {
                "name": "my-model",
                "provider": "openai",
                "alias": "my-model",
                "thinking": "high",
            }
        ]

    @pytest.mark.asyncio
    async def test_sparse_default_model_update_preserves_effective_defaults(
        self,
        config_dir: Path,
        make_orchestrator: Callable[
            [], Awaitable[ConfigOrchestrator[AgereConfigSchema]]
        ],
    ) -> None:
        config_file = config_dir / "config.toml"
        data = {"active_model": "deepseek-flash"}
        with config_file.open("wb") as f:
            tomli_w.dump(data, f)

        orch = await make_orchestrator()
        await orch.set_field("/models/deepseek-flash/thinking", "low")

        with config_file.open("rb") as f:
            result = tomllib.load(f)
        assert result["models"] == [{"alias": "deepseek-flash", "thinking": "low"}]

        await orch.reload()

        model = orch.config.models["deepseek-flash"]
        assert model.thinking == "low"
        assert model.supports_images is True


class TestThinkingOutsideItsLevelsThroughLayers:
    @pytest.mark.asyncio
    async def test_a_level_outside_the_merged_set_is_kept_as_written(self) -> None:
        """*Prepare*: The level set from a lower layer and a level outside it from
        a higher one, so only the merged entry shows the mismatch (ADR 0005).
        *Do*: Build the config.
        *Assert*: The level is kept as written, not quietly swapped for another:
        it is sent as set, and the provider says whether the model takes it.
        """
        # Prepare
        builder = _LayeredConfigBuilder(AgereConfigSchema)
        builder.add_layer(
            FakeRawLayer(
                name="project",
                data={
                    "active_model": "my-model",
                    "models": [
                        {
                            "name": "my-model",
                            "provider": "agere",
                            "alias": "my-model",
                            "thinking_levels": ["off", "high"],
                        }
                    ],
                },
            )
        )
        builder.add_layer(
            FakeRawLayer(
                name="user",
                data={"models": [{"alias": "my-model", "thinking": "medium"}]},
            )
        )

        # Do
        config = await builder.build()

        # Assert
        assert config.get_active_model().thinking == "medium"

    @pytest.mark.parametrize(
        ("thinking", "levels", "warned"),
        [
            ("turbo", ["low", "turbo"], False),
            ("xhigh", ["low", "turbo"], False),
            ("High", ["low", "turbo"], False),
            ("Turbo", ["low", "turbo"], True),
            ("wat", ["off", "turbo", "high"], True),
        ],
        ids=[
            "listed-own-level",
            "standard-level",
            "standard-other-case",
            "own-level-other-case",
            "neither",
        ],
    )
    @pytest.mark.asyncio
    async def test_a_thinking_level_is_kept_and_warned_only_when_unlisted(
        self, thinking: str, levels: list[str], warned: bool
    ) -> None:
        """*Prepare*: A model listing levels of its own, set to one of them, to a
        standard level it does not list, and to a word that is neither.
        *Do*: Build the config from its layers.
        *Assert*: It loads, with the level and the list kept as written; only the
        word that is neither warns, naming it and the way to fix it.
        """
        # Prepare
        builder = _LayeredConfigBuilder(AgereConfigSchema)
        builder.add_layer(
            FakeRawLayer(
                name="user",
                data={
                    "active_model": "my-model",
                    "providers": [_custom_provider_payload(backend="generic")],
                    "models": [
                        _custom_model_payload(
                            name="my-model",
                            alias="my-model",
                            thinking=thinking,
                            thinking_levels=levels,
                        )
                    ],
                },
            )
        )

        # Do
        config = await builder.build()

        # Assert
        model = config.get_active_model()
        assert model.thinking == (
            thinking.lower() if thinking.lower() in THINKING_LEVELS else thinking
        )
        assert model.thinking_levels == levels
        if warned:
            assert len(config.validation_warnings) == 1
            warning = config.validation_warnings[0]
            assert f"thinking {thinking!r} is neither a standard level" in warning
            assert "Pick another thinking level" in warning
        else:
            assert config.validation_warnings == ()


class TestAutoCompactThresholdFallback:
    def test_model_without_explicit_threshold_inherits_global(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(name="m", provider="p", alias="m")
        cfg = make_config(
            auto_compact_threshold=42_000, models=[model], active_model="m"
        )
        assert cfg.get_active_model().auto_compact_threshold == 42_000

    def test_model_with_explicit_threshold_keeps_own_value(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(
            name="m", provider="p", alias="m", auto_compact_threshold=99_000
        )
        cfg = make_config(
            auto_compact_threshold=42_000, models=[model], active_model="m"
        )
        assert cfg.get_active_model().auto_compact_threshold == 99_000

    def test_threshold_stays_unset_when_nothing_sets_it(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        # Unset reaches the session, which derives it from the model's window.
        model = ModelConfig(
            name="m", provider="p", alias="m", max_context_length=262_144
        )
        cfg = make_config(models=[model], active_model="m")
        assert cfg.get_active_model().auto_compact_threshold is None

    def test_thresholds_past_the_window_are_kept_as_written(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        # The config keeps what the user wrote; the session start moves a
        # threshold the window cannot hold into range, with a warning.
        model = ModelConfig(
            name="m",
            provider="p",
            alias="m",
            max_context_length=128_000,
            auto_compact_threshold=200_000,
        )
        other = ModelConfig(
            name="o", provider="p", alias="o", max_context_length=128_000
        )
        cfg = make_config(
            auto_compact_threshold=400_000, models=[model, other], active_model="m"
        )
        assert cfg.get_active_model().auto_compact_threshold == 200_000
        assert cfg.models["o"].auto_compact_threshold == 400_000

    def test_changed_global_threshold_propagates_on_reload(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(name="m", provider="p", alias="m")

        cfg1 = make_config(
            auto_compact_threshold=50_000, models=[model], active_model="m"
        )
        assert cfg1.get_active_model().auto_compact_threshold == 50_000

        # Simulate config reload with a different global threshold
        cfg2 = make_config(
            auto_compact_threshold=75_000, models=[model], active_model="m"
        )
        assert cfg2.get_active_model().auto_compact_threshold == 75_000


class TestCompactionModel:
    def test_get_compaction_model_returns_active_when_unset(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        cfg = make_config()
        assert cfg.get_compaction_model() == cfg.get_active_model()

    def test_get_compaction_model_returns_configured_model(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        # Compaction only runs on the active model's provider (agere here).
        compaction = ModelConfig(
            name="compact-model", provider="agere", alias="compact"
        )
        cfg = make_config(compaction_model=compaction)
        assert cfg.get_compaction_model().name == "compact-model"

    def test_compaction_model_on_another_provider_falls_back_to_active(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        from agere.core.config import ProviderConfig

        active = ModelConfig(name="active-model", provider="openai", alias="active")
        compaction = ModelConfig(
            name="compact-model", provider="other", alias="compact"
        )
        providers = [
            ProviderConfig(
                name="openai",
                api_base="https://api.openai.com/v1",
                api_key_env_var="OPENAI_API_KEY",
            ),
            ProviderConfig(
                name="other",
                api_base="https://other.ai/v1",
                api_key_env_var="OPENAI_API_KEY",
            ),
        ]
        cfg = make_config(
            compaction_model=compaction,
            providers=providers,
            models=[active],
            active_model="active",
        )
        assert cfg.get_compaction_model() == cfg.get_active_model()

    def test_compaction_model_provider_must_exist(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        compaction = ModelConfig(
            name="compact-model", provider="missing-provider", alias="compact"
        )
        with pytest.raises(
            ValueError,
            match="Provider 'missing-provider' for model 'compact-model' not found in configuration",
        ):
            make_config(compaction_model=compaction)

    def test_compaction_model_excluded_from_model_dump_when_none(self) -> None:
        cfg = build_test_agere_config()
        dumped = cfg.model_dump(exclude_unset=True)
        assert "compaction_model" not in dumped


class TestActiveModelValidation:
    def test_unknown_active_model_falls_back_to_default(
        self, build_config: ConfigBuilder
    ) -> None:
        cfg = build_config(active_model="does-not-exist")

        assert cfg.active_model == ""
        assert cfg.get_active_model().alias == cfg.resolve_default_model_alias()
        assert len(cfg.validation_warnings) == 1
        assert cfg.validation_warnings[0].startswith(
            "Model 'does-not-exist' is not available"
        )

    def test_known_active_model_is_not_overridden(
        self, build_config: ConfigBuilder
    ) -> None:
        models = [
            ModelConfig(name="model-a", provider="agere", alias="a"),
            ModelConfig(name="model-b", provider="agere", alias="b"),
        ]
        cfg = build_config(active_model="b", models=models)
        assert cfg.active_model == "b"
        assert cfg.validation_warnings == ()

    def test_no_models_raises(self) -> None:
        # The test builder fills in a default model for no models, so the
        # schema is built directly to reach the validator. An empty alias map
        # is what a [[models]] list with no entry normalizes to.
        with pytest.raises(ValueError, match="No models are configured"):
            AgereConfigSchema(models={})

    def test_duplicate_model_alias_last_wins(self, build_config: ConfigBuilder) -> None:
        models = [
            ModelConfig(name="model-a", provider="agere", alias="same"),
            ModelConfig(name="model-b", provider="agere", alias="same"),
        ]
        cfg = build_config(models=models)
        assert list(cfg.models) == ["same"]
        assert cfg.models["same"].name == "model-b"


class TestStoredToolAllowlistPatterns:
    def test_strips_bash_wildcard(self) -> None:
        assert stored_tool_allowlist_patterns("bash", ["ls *"]) == ["ls"]

    @pytest.mark.parametrize("shell", ["git_bash", "powershell"])
    def test_strips_the_wildcard_for_every_shell(self, shell: str) -> None:
        """Windows spells the shell ``git_bash`` or ``powershell``, and their
        allowlists match by prefix just as bash's does: a stored ``ls *`` matches no
        command at all, so a permanent approval would quietly never take.
        """
        assert stored_tool_allowlist_patterns(shell, ["ls *"]) == ["ls"]

    def test_keeps_the_wildcard_for_a_tool_that_is_not_a_shell(self) -> None:
        """Only the shells append " *" to mean "any arguments" -- anywhere else a
        trailing wildcard is part of the pattern itself.
        """
        assert stored_tool_allowlist_patterns("edit", ["src/lib *"]) == ["src/lib *"]

    def test_drops_duplicates(self) -> None:
        assert stored_tool_allowlist_patterns(
            "bash", ["ls *", "ls", "cat *", "cat *"]
        ) == ["ls", "cat"]


class TestThinkingLevels:
    def test_model_without_a_set_offers_the_five(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(name="m", provider="p", alias="m", thinking="medium")
        cfg = make_config(models=[model], active_model="m")

        active = cfg.get_active_model()
        assert active.thinking_levels == ["off", "low", "medium", "high", "max"]
        assert active.thinking == "medium"

    def test_narrowed_set_offers_exactly_those_levels(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(
            name="m", provider="p", alias="m", thinking_levels=["off", "high"]
        )
        cfg = make_config(models=[model], active_model="m")

        assert cfg.get_active_model().thinking_levels == ["off", "high"]

    def test_stored_low_stays_on_the_uncurated_set(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(name="m", provider="p", alias="m", thinking="low")
        cfg = make_config(models=[model], active_model="m")

        assert cfg.get_active_model().thinking == "low"

    def test_empty_set_offers_off_only(
        self, make_config: Callable[..., AgereConfigSchema]
    ) -> None:
        model = ModelConfig(
            name="m", provider="p", alias="m", thinking="medium", thinking_levels=[]
        )
        cfg = make_config(models=[model], active_model="m")

        active = cfg.get_active_model()
        assert active.thinking_levels == ["off"]

    def test_a_level_of_the_models_own_is_kept_in_its_place(self) -> None:
        model = ModelConfig.model_validate({
            "name": "m",
            "provider": "p",
            "alias": "m",
            "thinking_levels": ["off", "turbo", "high"],
        })

        assert model.thinking_levels == ["off", "turbo", "high"]

    def test_a_standard_level_in_another_case_is_the_standard_one(self) -> None:
        model = ModelConfig.model_validate({
            "name": "m",
            "provider": "p",
            "alias": "m",
            "thinking_levels": ["Off", " High ", "Turbo", "high"],
            "thinking": "High",
        })

        assert model.thinking_levels == ["off", "high", "Turbo"]
        assert model.thinking == "high"

    def test_a_models_own_level_loses_its_padding(self) -> None:
        model = ModelConfig.model_validate({
            "name": "m",
            "provider": "p",
            "alias": "m",
            "thinking_levels": [" turbo ", "turbo"],
            "thinking": " turbo",
        })

        assert model.thinking_levels == ["turbo"]
        assert model.thinking == "turbo"

    @pytest.mark.parametrize(
        ("field", "value", "kept"),
        [
            ("thinking", " ", None),
            ("thinking", 5, None),
            ("thinking_levels", ["off", "", 3, "turbo"], ["off", "turbo"]),
            ("thinking_levels", [""], None),
        ],
        ids=["blank-thinking", "number-thinking", "mixed-levels", "only-blank"],
    )
    @pytest.mark.asyncio
    async def test_a_value_that_is_not_a_word_is_dropped_with_a_warning(
        self, field: str, value: object, kept: list[str] | None
    ) -> None:
        """*Prepare*: A model whose thinking or thinking_levels holds a blank or a
        number.
        *Do*: Build the config from its layers.
        *Assert*: It loads: the value is dropped with a warning naming it, so the
        pickers can still fix the model.
        """
        # Prepare
        builder = _LayeredConfigBuilder(AgereConfigSchema)
        builder.add_layer(
            FakeRawLayer(
                name="user",
                data={
                    "active_model": "my-model",
                    "models": [
                        {
                            "name": "my-model",
                            "provider": "agere",
                            "alias": "my-model",
                            field: value,
                        }
                    ],
                },
            )
        )

        # Do
        config = await builder.build()

        # Assert
        model = config.get_active_model()
        if field == "thinking":
            assert not model.thinking_is_set
        elif kept is not None:
            assert model.thinking_levels == kept
        else:
            assert not model.thinking_levels_curated
        assert len(config.validation_warnings) == 1
        assert f"Model 'my-model': {field}" in config.validation_warnings[0]

    def test_duplicate_levels_offer_one_picker_row(self) -> None:
        model = ModelConfig(
            name="m", provider="p", alias="m", thinking_levels=["off", "off", "high"]
        )

        assert model.thinking_levels == ["off", "high"]
