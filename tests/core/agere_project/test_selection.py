from __future__ import annotations

from agere.utils.repository import normalize_repo_url, repo_url_label

CURRENT_REPO_URL = "https://github.com/mistralai/agere.git"


def test_normalize_repo_url_matches_common_github_forms() -> None:
    assert normalize_repo_url("https://github.com/MistralAI/agere.git") == (
        "github.com/mistralai/agere"
    )
    assert normalize_repo_url("git@github.com:mistralai/agere.git") == (
        "github.com/mistralai/agere"
    )
    assert normalize_repo_url("https://github.com/mistralai/agere/") == (
        "github.com/mistralai/agere"
    )


def test_repo_url_label_strips_transport_without_assuming_provider() -> None:
    assert repo_url_label("https://github.com/MistralAI/agere.git") == (
        "github.com/MistralAI/agere"
    )
    assert repo_url_label("git@github.com:mistralai/agere.git") == (
        "github.com/mistralai/agere"
    )
    assert repo_url_label("ssh://git@gitlab.com/mistralai/agere.git") == (
        "gitlab.com/mistralai/agere"
    )
