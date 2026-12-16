"""The credentials manifest agere-tui reads before any app server runs."""

from __future__ import annotations

from pathlib import Path
import tomllib

import pytest

from agere.app_server._credentials_manifest import (
    FILE_NAME,
    render_credentials_manifest,
    write_credentials_manifest,
)
from agere.core.config import ModelConfig, ProviderConfig
from tests.conftest import build_test_agere_config


def _config(
    *, credential_command: list[str] | None = None, env_var: str = "ACME_API_KEY"
):
    return build_test_agere_config(
        providers=[
            ProviderConfig(
                name="acme",
                api_base="https://acme.example/v1",
                api_key_env_var=env_var,
                credential_command=credential_command or [],
            )
        ],
        models=[ModelConfig(name="acme-small", provider="acme", alias="acme")],
        active_model="acme",
    )


def test_the_manifest_names_the_active_providers_key_and_keyring_services() -> None:
    text = render_credentials_manifest(_config())

    assert text is not None
    assert tomllib.loads(text) == {
        "version": 1,
        "provider": "acme",
        "api_key_env_var": "ACME_API_KEY",
        "keyring_services": ["ai.agere.app", "agere"],
    }


@pytest.mark.parametrize(
    ("credential_command", "env_var"), [(["print-token"], "ACME_API_KEY"), ([], "")]
)
def test_a_provider_whose_start_checks_no_key_names_none(
    credential_command: list[str], env_var: str
) -> None:
    text = render_credentials_manifest(
        _config(credential_command=credential_command, env_var=env_var)
    )

    assert text is not None
    assert tomllib.loads(text)["api_key_env_var"] == ""


def test_the_write_replaces_the_file_only_when_its_content_changes(
    tmp_path: Path,
) -> None:
    path = tmp_path / FILE_NAME
    write_credentials_manifest(_config(), tmp_path)
    first = path.stat().st_mtime_ns
    path.touch()
    touched = path.stat().st_mtime_ns

    write_credentials_manifest(_config(), tmp_path)
    assert path.stat().st_mtime_ns == touched != 0 and first != 0

    write_credentials_manifest(_config(env_var="OTHER_API_KEY"), tmp_path)
    assert tomllib.loads(path.read_text(encoding="utf-8"))["api_key_env_var"] == (
        "OTHER_API_KEY"
    )
    assert [entry.name for entry in tmp_path.iterdir()] == [FILE_NAME]


def test_a_failed_write_is_ignored(tmp_path: Path) -> None:
    home = tmp_path / "not-a-directory"
    home.write_text("", encoding="utf-8")

    write_credentials_manifest(_config(), home)
