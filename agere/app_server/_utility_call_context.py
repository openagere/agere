"""What a session's utility completion needs: config, attribution and credentials."""

from __future__ import annotations

from dataclasses import dataclass

from agere.core.config import AgereConfigSchema
from agere.core.llm.utility_credentials import UtilityCredentials


@dataclass(frozen=True, slots=True)
class UtilityCallContext:
    config: AgereConfigSchema
    session_id: str
    launch_context: object | None
    telemetry: object | None
    credentials: UtilityCredentials | None
    http_transport_pool: object | None = None
