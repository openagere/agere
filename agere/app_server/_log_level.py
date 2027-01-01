"""Project the process log level for settings clients."""

from __future__ import annotations

from agere.app_server.protocol import LogLevelResponse
from agere.observability.logging import get_log_level_chain


def log_level_response() -> LogLevelResponse:
    """This process's log-level chain, projected to the settings wire."""
    chain = get_log_level_chain()
    return LogLevelResponse(
        session=chain.session,
        env=chain.env,
        config=chain.config,
        effective=chain.effective,
    )
