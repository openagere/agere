"""Web tools hosted by the app server (local ``web_fetch``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from agere.app_server.web_tools._web_fetch import (
    WEB_FETCH_TOOL_DESCRIPTION,
    WEB_FETCH_TOOL_NAME,
    WebFetchError,
    resolved_web_fetch_config,
    run_web_fetch,
)

if TYPE_CHECKING:
    from agere.core.config import AgereConfigSchema

type ResolvedWebFetchSource = Literal["local", "off"]


def resolve_web_fetch_source(
    config: AgereConfigSchema, _catalog: object = None, _selection: object = None
) -> ResolvedWebFetchSource:
    wf_config = resolved_web_fetch_config(config.tools.get(WEB_FETCH_TOOL_NAME))
    return "off" if wf_config.source == "off" else "local"


__all__ = [
    "WEB_FETCH_TOOL_DESCRIPTION",
    "WEB_FETCH_TOOL_NAME",
    "ResolvedWebFetchSource",
    "WebFetchError",
    "resolve_web_fetch_source",
    "resolved_web_fetch_config",
    "run_web_fetch",
]
