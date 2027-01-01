"""Probe and select model-dependent ACP session options."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from agere.app_server._acp_children._acp_client import (
    AcpConfigChoice,
    AcpLaunch,
    AcpResult,
    AcpSelectOption,
    PermissionRequest,
    run_prompt,
)
from agere.app_server._acp_children._child_run import SessionApiChildTurn
from agere.app_server._acp_children._questions import choose_options
from agere.app_server._plugin_commands import PluginCommand
from agere.core.paths import AGERE_HOME
from agere.observability.logging import logger
from agere.utils.io import read_safe

_MIN_OPTIONS = 2


@dataclass(frozen=True, slots=True)
class AcpAdapterPrefs:
    """User-selected model and thinking level for one ACP adapter."""

    model: str | None = None
    thought_level: str | None = None


def _choice(
    choices: tuple[AcpConfigChoice, ...], category: str
) -> AcpConfigChoice | None:
    return next((choice for choice in choices if choice.category == category), None)


def _model_key(
    choices: tuple[AcpConfigChoice, ...], requested: str | None = None
) -> str | None:
    if requested:
        return requested
    model = _choice(choices, "model")
    return model.current_value if model is not None and model.current_value else None


@dataclass(frozen=True, slots=True)
class AcpConfigCacheEntry:
    """Cached ACP ``configOptions`` choices for one resolved launcher path."""

    runner: Path
    choices: tuple[AcpConfigChoice, ...]
    by_model: dict[str, tuple[AcpConfigChoice, ...]] = field(default_factory=dict)

    def choices_for(self, model_value: str) -> tuple[AcpConfigChoice, ...] | None:
        if model_value in self.by_model:
            return self.by_model[model_value]
        model = _choice(self.choices, "model")
        if model is not None and model.current_value == model_value:
            return self.choices
        return None


def _cache_file() -> Path:
    return AGERE_HOME.path / "acp_model_cache.json"


def _runner_stamp(runner: Path) -> tuple[str, int, int] | None:
    try:
        stat = runner.stat()
    except OSError:
        return None
    return (str(runner), stat.st_mtime_ns, stat.st_size)


def _serialize_choice(choice: AcpConfigChoice) -> dict[str, Any]:
    return {
        "config_id": choice.config_id,
        "category": choice.category,
        "name": choice.name,
        "current_value": choice.current_value,
        "options": [
            {"value": opt.value, "name": opt.name, "description": opt.description}
            for opt in choice.options
        ],
    }


def _deserialize_choice(raw: object) -> AcpConfigChoice | None:
    if not isinstance(raw, dict):
        return None
    config_id = raw.get("config_id")
    category = raw.get("category")
    name = raw.get("name")
    current_value = raw.get("current_value")
    raw_options = raw.get("options")
    if (
        not isinstance(config_id, str)
        or not isinstance(category, str)
        or not isinstance(name, str)
        or not isinstance(current_value, str)
        or not isinstance(raw_options, list)
    ):
        return None
    options: list[AcpSelectOption] = []
    for item in raw_options:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        opt_name = item.get("name")
        description = item.get("description")
        if not isinstance(value, str) or not isinstance(opt_name, str):
            continue
        options.append(
            AcpSelectOption(
                value=value,
                name=opt_name,
                description=description if isinstance(description, str) else None,
            )
        )
    if not options:
        return None
    return AcpConfigChoice(
        config_id=config_id,
        category=category,
        name=name,
        current_value=current_value,
        options=tuple(options),
    )


def _deserialize_choices(raw: object) -> tuple[AcpConfigChoice, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        choice for item in raw if (choice := _deserialize_choice(item)) is not None
    )


def _read_cache_entry(adapter: str, runner: Path) -> dict[str, Any] | None:
    stamp = _runner_stamp(runner)
    cache_path = _cache_file()
    if stamp is None or not cache_path.is_file():
        return None
    try:
        payload = json.loads(read_safe(cache_path).text)
    except (OSError, ValueError):
        return None
    entry = payload.get(adapter) if isinstance(payload, dict) else None
    if (
        not isinstance(entry, dict)
        or entry.get("runner") != stamp[0]
        or entry.get("mtime_ns") != stamp[1]
        or entry.get("size") != stamp[2]
    ):
        return None
    return entry


def load_disk_cache(adapter: str, runner: Path) -> AcpConfigCacheEntry | None:
    entry = _read_cache_entry(adapter, runner)
    if entry is None:
        return None
    choices = _deserialize_choices(entry.get("choices"))
    if not choices:
        return None
    by_model: dict[str, tuple[AcpConfigChoice, ...]] = {}
    raw_by_model = entry.get("by_model")
    if isinstance(raw_by_model, dict):
        for model_key, raw_choices in raw_by_model.items():
            if isinstance(model_key, str) and (
                deserialized := _deserialize_choices(raw_choices)
            ):
                by_model[model_key] = deserialized
    return AcpConfigCacheEntry(runner, choices, by_model)


def save_disk_cache(adapter: str, runner: Path, entry: AcpConfigCacheEntry) -> None:
    stamp = _runner_stamp(runner)
    if stamp is None or not entry.choices:
        return
    cache_path = _cache_file()
    payload: dict[str, Any] = {}
    if cache_path.is_file():
        try:
            loaded = json.loads(read_safe(cache_path).text)
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, ValueError):
            payload = {}
    payload[adapter] = {
        "runner": stamp[0],
        "mtime_ns": stamp[1],
        "size": stamp[2],
        "choices": [_serialize_choice(choice) for choice in entry.choices],
        "by_model": {
            model_key: [_serialize_choice(choice) for choice in choices]
            for model_key, choices in entry.by_model.items()
        },
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f".{cache_path.name}.{uuid4().hex}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(cache_path)
    except OSError as exc:
        logger.debug("Could not write ACP model cache (%s)", type(exc).__name__)


def _question(
    choice: AcpConfigChoice, current: str | None, label: str, notice: str
) -> tuple[dict[str, Any], dict[str, str]]:
    names = Counter(opt.name.strip() or opt.value for opt in choice.options)
    options: list[dict[str, Any]] = []
    values: dict[str, str] = {}
    for opt in choice.options:
        base = opt.name.strip() or opt.value
        name = f"{base} ({opt.value})" if names[base] > 1 else base
        if name in values:
            name = f"{name} [{len(values) + 1}]"
            while name in values:
                name += "*"
        values[name] = opt.value
        selected = opt.value == (current or choice.current_value)
        parts = [opt.value, opt.description, "(current)" if selected else None]
        options.append({
            "label": name,
            "description": " · ".join(p for p in parts if p),
            "recommended": selected,
        })
    options.sort(key=lambda item: not item["recommended"])
    model = choice.category == "model"
    title = "Model" if model else "Thinking"
    subject = "model" if model else "thinking level"
    return {
        "header": f"{label[:9]} · {title}",
        "question": f"Which {subject} should {label} use?",
        "context": notice,
        "options": options,
    }, values


@dataclass(frozen=True, slots=True)
class ModelPicker:
    command: PluginCommand
    runner: Path
    workspace: Path
    label: str
    prefs: AcpAdapterPrefs
    cache: dict[str, AcpConfigCacheEntry] | None

    def load_cached(self) -> AcpConfigCacheEntry | None:
        if self.cache is not None:
            existing = self.cache.get(self.command.adapter)
            if existing is not None and existing.runner == self.runner:
                return existing
        disk = load_disk_cache(self.command.adapter, self.runner)
        if disk is not None and self.cache is not None:
            self.cache[self.command.adapter] = disk
        return disk

    def remember_catalog(
        self,
        choices: tuple[AcpConfigChoice, ...],
        model_choices: tuple[tuple[str, tuple[AcpConfigChoice, ...]], ...] = (),
    ) -> AcpConfigCacheEntry | None:
        if not choices:
            if self.cache is not None:
                self.cache.pop(self.command.adapter, None)
            return None
        by_model: dict[str, tuple[AcpConfigChoice, ...]] = dict(model_choices)
        if (base_key := _model_key(choices)) is not None:
            by_model.setdefault(base_key, choices)
        entry = AcpConfigCacheEntry(self.runner, choices, by_model)
        if self.cache is not None:
            self.cache[self.command.adapter] = entry
        save_disk_cache(self.command.adapter, self.runner, entry)
        return entry

    def remember(
        self, choices: tuple[AcpConfigChoice, ...], *, model: str | None = None
    ) -> None:
        if self.cache is None:
            return
        if not choices:
            if model is None:
                self.cache.pop(self.command.adapter, None)
            return
        existing = self.cache.get(self.command.adapter)
        if existing is not None and existing.runner != self.runner:
            existing = None
        by_model = dict(existing.by_model) if existing is not None else {}
        if existing is not None and existing.choices:
            if (prev_key := _model_key(existing.choices)) is not None:
                by_model.setdefault(prev_key, existing.choices)
        if (key := _model_key(choices, model)) is not None:
            by_model[key] = choices
        base_choices = (
            existing.choices
            if model is not None and existing is not None and existing.choices
            else choices
        )
        self.cache[self.command.adapter] = AcpConfigCacheEntry(
            self.runner, base_choices, by_model
        )

    def _cached_choices_for(
        self, model_value: str, fallback: tuple[AcpConfigChoice, ...]
    ) -> tuple[AcpConfigChoice, ...] | None:
        if self.cache is not None:
            entry = self.cache.get(self.command.adapter)
            if entry is not None and entry.runner == self.runner:
                if (found := entry.choices_for(model_value)) is not None:
                    return found
        fallback_model = _choice(fallback, "model")
        if fallback_model is not None and fallback_model.current_value == model_value:
            return fallback
        return None

    async def _ask_choice(
        self,
        api: SessionApiChildTurn,
        turn_id: str,
        choice: AcpConfigChoice,
        current: str | None,
        notice: str,
    ) -> str | None:
        question, values = _question(choice, current, self.label, notice)
        answers = await choose_options(
            api,
            turn_id,
            call_id=f"model-{uuid4().hex}",
            questions=[question],
            footer_note=f"Use /{self.command.command} model reset to clear your preferences.",
        )
        return values[answers[0]] if answers else None

    async def probe(
        self, model: str | None = None, *, probe_all_models: bool = False
    ) -> AcpResult:
        async def ignore(_item: object) -> None:
            pass

        async def deny(_request: PermissionRequest) -> None:
            return None

        if model is None:
            self.remember(())
        result = await run_prompt(
            AcpLaunch(
                provider=self.label,
                program=str(self.runner),
                arguments=self.command.arguments,
                cwd=self.workspace,
                model=model,
                probe_only=True,
                probe_all_models=probe_all_models,
            ),
            message="",
            plan_mode=self.command.plan_mode,
            on_update=ignore,
            on_permission=deny,
        )
        if result.status == "completed":
            if probe_all_models:
                self.remember_catalog(result.config_choices, result.model_choices)
            else:
                self.remember(result.config_choices, model=model)
        return result

    async def probe_catalog(self) -> AcpResult:
        return await self.probe(probe_all_models=True)

    async def select(
        self, api: SessionApiChildTurn, turn_id: str, arg: str | None
    ) -> AcpAdapterPrefs | str:
        cached = self.load_cached() if arg != "refresh" else None
        if cached is not None:
            choices = cached.choices
        else:
            result = await self.probe_catalog()
            if result.status != "completed":
                return result.error or "Probe cancelled."
            choices = result.config_choices
        model = _choice(choices, "model")
        if model is None:
            return f"{self.label} did not advertise any selectable models via ACP configOptions."
        notice = ""
        if arg and arg != "refresh":
            matches = [
                opt
                for opt in model.options
                if arg.casefold() in {opt.name.casefold(), opt.value.casefold()}
            ]
            if len(matches) == 1:
                value = matches[0].value
                if value != self.prefs.model:
                    return AcpAdapterPrefs(value, None)
                cached_for_model = self._cached_choices_for(value, choices)
                thought = (
                    _choice(cached_for_model, "thought_level")
                    if cached_for_model is not None
                    else None
                )
                level = self.prefs.thought_level
                return AcpAdapterPrefs(
                    value,
                    level
                    if level
                    and thought
                    and any(opt.value == level for opt in thought.options)
                    else None,
                )
            notice = f"Unknown or ambiguous model: {arg}."
        return await self._pick(api, turn_id, model, choices, notice)

    async def _pick(
        self,
        api: SessionApiChildTurn,
        turn_id: str,
        model: AcpConfigChoice,
        choices: tuple[AcpConfigChoice, ...],
        notice: str,
    ) -> AcpAdapterPrefs | str:
        if len(model.options) >= _MIN_OPTIONS:
            picked_model = await self._ask_choice(
                api, turn_id, model, self.prefs.model, notice
            )
            if picked_model is None:
                return "Model selection cancelled. Current settings unchanged."
            value = picked_model
            asked_model = True
            thought_notice = ""
        else:
            value = model.options[0].value
            asked_model = False
            thought_notice = notice

        model_choices = self._cached_choices_for(value, choices)
        if model_choices is None:
            result = await self.probe(value)
            if result.status != "completed":
                return result.error or "Probe cancelled."
            model_choices = result.config_choices

        thought = _choice(model_choices, "thought_level")
        if thought is None or len(thought.options) < _MIN_OPTIONS:
            if not asked_model:
                only = model.options[0]
                return f"{self.label} advertises only one model: **{only.name}** ({only.value})."
            return AcpAdapterPrefs(value, None)

        available_levels = {opt.value for opt in thought.options}
        current_thought = (
            self.prefs.thought_level
            if value == self.prefs.model
            and self.prefs.thought_level in available_levels
            else None
        )
        level = await self._ask_choice(
            api, turn_id, thought, current_thought, thought_notice
        )
        if level is None:
            return "Model selection cancelled. Current settings unchanged."
        return AcpAdapterPrefs(value, level)


def build_model_option_views(
    entry: AcpConfigCacheEntry,
) -> tuple[str | None, list[Any]]:
    from agere.app_server.protocol import AcpModelOptionView, AcpThinkingLevelOptionView

    model_choice = _choice(entry.choices, "model")
    if model_choice is None:
        return None, []
    items: list[AcpModelOptionView] = []
    for opt in model_choice.options:
        model_choices = entry.choices_for(opt.value) or ()
        thought = _choice(model_choices, "thought_level")
        levels = (
            [
                AcpThinkingLevelOptionView(
                    value=level.value, name=level.name, description=level.description
                )
                for level in thought.options
            ]
            if thought is not None
            else []
        )
        items.append(
            AcpModelOptionView(
                value=opt.value,
                name=opt.name,
                description=opt.description,
                default_thought_level=(
                    thought.current_value if thought is not None else None
                ),
                thought_levels=levels,
            )
        )
    return model_choice.current_value, items


def resolve_model_query(
    entry: AcpConfigCacheEntry, query: str, current_prefs: AcpAdapterPrefs
) -> AcpAdapterPrefs | str:
    model_choice = _choice(entry.choices, "model")
    if model_choice is None:
        return "Adapter did not advertise any selectable models."
    needle = query.strip().casefold()
    matches = [
        opt
        for opt in model_choice.options
        if needle in {opt.name.casefold(), opt.value.casefold()}
    ]
    if len(matches) != 1:
        return f"Unknown or ambiguous model: {query}."
    value = matches[0].value
    if value != current_prefs.model:
        return AcpAdapterPrefs(value, None)
    thought = _choice(entry.choices_for(value) or (), "thought_level")
    level = current_prefs.thought_level
    valid_level = (
        level
        if level
        and thought is not None
        and any(opt.value == level for opt in thought.options)
        else None
    )
    return AcpAdapterPrefs(value, valid_level)
