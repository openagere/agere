"""Persist ACP preferences and report the effective session configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agere.app_server._acp_children._model_picker import AcpAdapterPrefs
from agere.core.config.layers.overrides import OverridesLayer
from agere.core.config.layers.project import ProjectConfigLayer
from agere.core.config.layers.user import UserConfigLayer
from agere.observability.logging import logger

if TYPE_CHECKING:
    from agere.core.config.agere_schema import AgereConfigSchema
    from agere.core.config.orchestrator import ConfigOrchestrator


def adapter_prefs(
    orchestrator: ConfigOrchestrator[AgereConfigSchema], adapter: str
) -> AcpAdapterPrefs:
    configured = orchestrator.config.acp_adapters.get(adapter)
    if configured is None:
        return AcpAdapterPrefs()
    return AcpAdapterPrefs(configured.model, configured.thought_level)


async def _write(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
    adapter: str,
    prefs: AcpAdapterPrefs,
    target: str,
) -> str | None:
    def update(current: dict[str, Any]) -> dict[str, Any]:
        entry = {"model": prefs.model, "thought_level": prefs.thought_level}
        if target != OverridesLayer.NAME:
            entry = {key: value for key, value in entry.items() if value is not None}
        if entry:
            current[adapter] = entry
        else:
            current.pop(adapter, None)
        return current

    try:
        result = await orchestrator.mutate_field(
            "/acp_adapters",
            update,
            default={},
            target_layer=target,
            reason=f"update ACP adapter {adapter} model preference",
        )
        return type(result.failures[0]).__name__ if result.failures else None
    except Exception as exc:
        logger.warning(
            "Could not save ACP preferences for %s (%s)", adapter, type(exc).__name__
        )
        return type(exc).__name__


def format_adapter_summary(
    provider_label: str, effective: AcpAdapterPrefs, status_line: str
) -> str:
    clean_status = status_line.replace("`", "")
    model = effective.model or "adapter default"
    thought = effective.thought_level or "adapter default"
    return f"{provider_label} model: {model} · thinking: {thought} · {clean_status}"


async def save_adapter_prefs_detail(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
    adapter: str,
    prefs: AcpAdapterPrefs,
    *,
    provider_label: str | None = None,
) -> tuple[AcpAdapterPrefs, str, str]:
    target = orchestrator.writable_layer_name
    layer = orchestrator.get_layer(target)
    failure = await _write(orchestrator, adapter, prefs, target)
    if failure:
        status = f"Could not save preferences ({failure})."
    elif isinstance(layer, (UserConfigLayer, ProjectConfigLayer)):
        status = f"Saved to `{layer.file_path}`."
    else:
        status = "Saved in memory only."

    # A session fallback must still pass through the profile and managed layers.
    if target != OverridesLayer.NAME and (
        failure or adapter_prefs(orchestrator, adapter) != prefs
    ):
        if any(item.name == OverridesLayer.NAME for item in orchestrator.layers):
            error = await _write(orchestrator, adapter, prefs, OverridesLayer.NAME)
            if error:
                status += f" Session update failed ({error})."
            elif failure:
                status += " Applied in memory only."

    effective = adapter_prefs(orchestrator, adapter)
    if effective != prefs:
        status += " The requested settings did not take effect. Check higher-priority configuration."
    message = (
        f"**{adapter} ACP settings**\n\n"
        f"- Model: {effective.model or 'adapter default'}\n"
        f"- Thinking level: {effective.thought_level or 'adapter default'}\n"
        f"- {status}"
    )
    summary = format_adapter_summary(provider_label or adapter, effective, status)
    return effective, message, summary


async def save_adapter_prefs(
    orchestrator: ConfigOrchestrator[AgereConfigSchema],
    adapter: str,
    prefs: AcpAdapterPrefs,
) -> str:
    _, message, _ = await save_adapter_prefs_detail(orchestrator, adapter, prefs)
    return message
