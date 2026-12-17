from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch
import uuid

from pydantic_settings import BaseSettings
import pytest

from agere.core.config import build_default_orchestrator
from agere.core.config.agere_schema import AgereConfigSchema
from agere.core.config.layers.environment import EnvironmentLayer
from tests.stubs.symlinks import symlink_or_skip


@pytest.mark.asyncio
async def test_reads_env_vars() -> None:
    env = {
        "MISTRAL_API_KEY": "test-key",
        "AGERE_ACTIVE_MODEL": "mistral-large",
        "AGERE_DISABLE_WELCOME_BANNER_ANIMATION": "true",
        "AGERE_ENABLE_TELEMETRY": "0",
        "AGERE_UNKNOWN_VAR": "ignored",
        "AGERE_SESSION_LOGGING__ENABLED": "false",
        "AGERE_SESSION_LOGGING__SESSION_PREFIX": "mysession",
        "AGERE_SESSION_LOGGING__GENERATE_TITLES": "false",
        "AGERE_API_TIMEOUT": ".12",
    }
    with patch.dict(os.environ, env, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        data = await layer.load()

    assert data.model_dump() == {
        "active_model": "mistral-large",
        "disable_welcome_banner_animation": True,
        "enable_telemetry": False,
        "session_logging": {
            "enabled": False,
            "session_prefix": "mysession",
            "generate_titles": False,
        },
        "api_timeout": 0.12,
    }

    assert layer.name == "environment"


@pytest.mark.asyncio
async def test_no_vars_set_returns_empty() -> None:
    with patch.dict(os.environ, {}, clear=True):
        data = await EnvironmentLayer(schema=AgereConfigSchema).load()
    assert data.model_dump() == {}


@pytest.mark.asyncio
async def test_fingerprint_changes_when_env_changes() -> None:
    with patch.dict(os.environ, {"AGERE_ACTIVE_MODEL": "first-model"}, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        data1 = await layer.load()
        fp1 = layer.fingerprint

        os.environ["AGERE_ACTIVE_MODEL"] = "second-model"
        data2 = await layer.load(force=True)
        fp2 = layer.fingerprint

    assert data1.model_dump() == {"active_model": "first-model"}
    assert data2.model_dump() == {"active_model": "second-model"}
    assert isinstance(fp1, str)
    assert fp1
    assert isinstance(fp2, str)
    assert fp2
    assert fp1 != fp2


@pytest.mark.asyncio
async def test_always_trusted() -> None:
    assert await EnvironmentLayer(schema=AgereConfigSchema).resolve_trust() is True


@pytest.mark.asyncio
async def test_unparseable_vars_are_ignored_and_the_others_still_apply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = {
        "AGERE_MODELS": "mistral-large-latest,mistral-medium-latest",
        "AGERE_API_TIMEOUT": "soon",
        "AGERE_ACTIVE_MODEL": "mistral-large",
        "AGERE_SESSION_LOGGING__ENABLED": "false",
    }
    with patch.dict(os.environ, env, clear=True), caplog.at_level("WARNING"):
        data = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert data.model_dump() == {
        "active_model": "mistral-large",
        "session_logging": {"enabled": False},
    }
    assert "AGERE_MODELS or AGERE_MODELS__*" in caplog.text
    assert "AGERE_API_TIMEOUT or AGERE_API_TIMEOUT__*" in caplog.text
    assert "mistral-large-latest" not in caplog.text


@pytest.mark.asyncio
async def test_an_ignored_var_says_which_fields_are_wrong_without_its_value() -> None:
    env = {"AGERE_MODELS": json.dumps([{"alias": "glm-5-3", "thinking": "max"}])}
    with patch.dict(os.environ, env, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        await layer.load()

    assert layer.load_warnings == (
        "Ignoring unparseable AGERE_MODELS or AGERE_MODELS__* environment value:"
        " models.glm-5-3.name: Field required;"
        " models.glm-5-3.provider: Field required",
    )


@pytest.mark.asyncio
async def test_an_ignored_var_never_quotes_its_value() -> None:
    env = {"AGERE_MCP_SERVERS": json.dumps([{"name": "x", "transport": "s3cr3t"}])}
    with patch.dict(os.environ, env, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        await layer.load()

    assert layer.load_warnings == (
        "Ignoring unparseable AGERE_MCP_SERVERS or AGERE_MCP_SERVERS__* environment"
        " value: mcp_servers.0: union_tag_invalid",
    )


@pytest.mark.asyncio
async def test_an_ignored_var_is_a_config_validation_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGERE_API_TIMEOUT", "soon")

    config = (await build_default_orchestrator()).config

    assert any(
        warning.startswith("Ignoring unparseable AGERE_API_TIMEOUT")
        for warning in config.validation_warnings
    )


@pytest.mark.asyncio
async def test_parseable_vars_leave_no_warning() -> None:
    with patch.dict(os.environ, {"AGERE_ACTIVE_MODEL": "mistral-large"}, clear=True):
        layer = EnvironmentLayer(schema=AgereConfigSchema)
        await layer.load()

    assert layer.load_warnings == ()


@pytest.mark.asyncio
async def test_an_unparseable_nested_var_drops_only_its_group() -> None:
    env = {
        "AGERE_SESSION_LOGGING__ENABLED": "maybe",
        "AGERE_SESSION_LOGGING__SESSION_PREFIX": "mysession",
        "AGERE_ACTIVE_MODEL": "mistral-large",
    }
    with patch.dict(os.environ, env, clear=True):
        data = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert data.model_dump() == {"active_model": "mistral-large"}


@pytest.mark.asyncio
async def test_layers_over_the_same_variables_parse_them_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed: list[str] = []
    original = BaseSettings.__init__

    def counting_init(self: BaseSettings, *args: Any, **kwargs: Any) -> None:
        parsed.append(type(self).__name__)
        original(self, *args, **kwargs)

    model = f"model-{uuid.uuid4()}"
    with patch.dict(os.environ, {"AGERE_ACTIVE_MODEL": model}, clear=True):
        monkeypatch.setattr(BaseSettings, "__init__", counting_init)
        await EnvironmentLayer(schema=AgereConfigSchema).load()
        second = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert parsed.count("_EnvSchema") == 1
    assert second.model_dump() == {"active_model": model}


@pytest.mark.asyncio
async def test_a_retargeted_link_in_a_path_variable_resolves_to_its_new_target(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "skills"
    symlink_or_skip(link, first)

    with patch.dict(
        os.environ, {"AGERE_SKILL_PATHS": json.dumps([str(link)])}, clear=True
    ):
        before = await EnvironmentLayer(schema=AgereConfigSchema).load()
        link.unlink()
        symlink_or_skip(link, second)
        after = await EnvironmentLayer(schema=AgereConfigSchema).load()

    assert before.model_dump()["skill_paths"] == [first.resolve()]
    assert after.model_dump()["skill_paths"] == [second.resolve()]
