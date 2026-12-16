from __future__ import annotations

import logging

import httpx2
from pydantic import ValidationError
import pytest

from agere.core.config.models import ProviderConfig


class TestProviderEnvHttpHeaders:
    def test_resolves_set_env_vars_and_skips_unset_or_empty(self) -> None:
        provider = ProviderConfig(
            name="gateway",
            api_base="https://gateway.example.com/v1",
            extra_headers={"X-Static": "keep"},
            env_http_headers={
                "x-project-id": "PROJECT_ID",
                "x-empty": "EMPTY_VAR",
                "x-missing": "MISSING_VAR",
            },
        )
        resolved = provider.resolved_headers({
            "PROJECT_ID": "internal-agere",
            "EMPTY_VAR": "",
        })
        assert resolved == {"X-Static": "keep", "x-project-id": "internal-agere"}

    def test_env_header_overrides_static_header_case_insensitively(self) -> None:
        provider = ProviderConfig(
            name="gateway",
            api_base="https://gateway.example.com/v1",
            extra_headers={"X-Project-Id": "fallback-id"},
            env_http_headers={"x-project-id": "PROJECT_ID"},
        )
        assert provider.resolved_headers({"PROJECT_ID": "live-id"}) == {
            "x-project-id": "live-id"
        }
        assert provider.resolved_headers({}) == {"X-Project-Id": "fallback-id"}

    def test_skips_and_warns_on_env_values_containing_newlines(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = ProviderConfig(
            name="gateway",
            api_base="https://gateway.example.com/v1",
            env_http_headers={"x-project-id": "PROJECT_ID", "x-other": "OTHER_ID"},
        )
        with caplog.at_level(logging.WARNING, logger="agere.core.config.models"):
            resolved = provider.resolved_headers({
                "PROJECT_ID": "ok\nAuthorization: evil",
                "OTHER_ID": "bad\rvalue",
            })
        assert resolved == {}
        assert "x-project-id" in caplog.text
        assert "x-other" in caplog.text
        assert "evil" not in caplog.text
        assert "bad" not in caplog.text

    @pytest.mark.parametrize("value", ["équipe", "a\x00b", "a\x0bb", "a\x7fb"])
    def test_skips_env_values_httpx_cannot_send(self, value: str) -> None:
        provider = ProviderConfig(
            name="gateway",
            api_base="https://gateway.example.com/v1",
            env_http_headers={"x-project-id": "PROJECT_ID"},
        )
        assert provider.resolved_headers({"PROJECT_ID": value}) == {}

    def test_trims_spaces_and_skips_blank_env_values(self) -> None:
        provider = ProviderConfig(
            name="gateway",
            api_base="https://gateway.example.com/v1",
            env_http_headers={"x-project-id": "PROJECT_ID", "x-blank": "BLANK"},
        )
        resolved = provider.resolved_headers({
            "PROJECT_ID": " \tmy project\t ",
            "BLANK": "   ",
        })
        assert resolved == {"x-project-id": "my project"}
        httpx2.Request("GET", "https://gateway.example.com", headers=resolved)

    def test_rejects_invalid_or_duplicate_header_names_and_bad_env_vars(self) -> None:
        with pytest.raises(ValidationError, match="Invalid HTTP header name"):
            ProviderConfig(
                name="gateway",
                api_base="https://gateway.example.com/v1",
                env_http_headers={"bad header": "VALID_VAR"},
            )
        with pytest.raises(ValidationError, match="Duplicate HTTP header"):
            ProviderConfig(
                name="gateway",
                api_base="https://gateway.example.com/v1",
                env_http_headers={"X-Project-Id": "VAR_A", "x-project-id": "VAR_B"},
            )
        with pytest.raises(ValidationError, match="valid environment variable name"):
            ProviderConfig(
                name="gateway",
                api_base="https://gateway.example.com/v1",
                env_http_headers={"x-project-id": "not-valid-env"},
            )
