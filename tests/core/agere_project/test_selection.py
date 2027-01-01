from __future__ import annotations

from agere.utils.repository import normalize_repo_url, repo_url_label

CURRENT_REPO_URL = "https://github.com/openagere/agere.git"


def test_normalize_repo_url_matches_common_github_forms() -> None:
    assert normalize_repo_url("https://github.com/openagere/agere.git") == (
        "github.com/openagere/agere"
    )
    assert normalize_repo_url("git@github.com:openagere/agere.git") == (
        "github.com/openagere/agere"
    )
    assert normalize_repo_url("https://github.com/openagere/agere/") == (
        "github.com/openagere/agere"
    )


def test_repo_url_label_strips_transport_without_assuming_provider() -> None:
    assert repo_url_label("https://github.com/openagere/agere.git") == (
        "github.com/openagere/agere"
    )
    assert repo_url_label("git@github.com:openagere/agere.git") == (
        "github.com/openagere/agere"
    )
    assert repo_url_label("ssh://git@gitlab.com/openagere/agere.git") == (
        "gitlab.com/openagere/agere"
    )
