"""The ``agere.*`` keys of Session API history entry annotations, in one place.

Agere data that belongs to a history entry and cannot be recomputed travels as
optional annotations on the request that creates the entry (ADR 0020). This
module names every key the app server reads, and will write, so they keep one
spelling and one owner. Today the local runtime writes these keys on the
entries it projects; once the app server sends them as annotations on
``turn/start``, ``turn/steer`` and ``message/send``, the local runtime only
translates entries it saved before.

A target Session keeps no entry annotations, so its user display content rides
whole in the first content block's ``meta`` under ``USER_DISPLAY_CONTENT``, and
the app server works out ``INPUT_ENTRY_ID`` from its history instead
(``_session_api_projection``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final

from pydantic import JsonValue

__all__ = [
    "AGERE_ANNOTATION_PREFIX",
    "CHECKPOINT_KIND",
    "EFFECT",
    "INPUT_ENTRY_ID",
    "NOTICE_DETAILS_KEY",
    "OUTCOME",
    "PLUGIN_COMMAND_MARKER",
    "RELATED_ENTRY_ID",
    "SOURCE",
    "USER_DISPLAY_CONTENT",
    "agere_fields",
    "annotation",
]

AGERE_ANNOTATION_PREFIX: Final = "agere."

RELATED_ENTRY_ID: Final = "agere.relatedEntryId"
INPUT_ENTRY_ID: Final = "agere.inputEntryId"
SOURCE: Final = "agere.source"
PLUGIN_COMMAND_MARKER: Final = "agere.plugin_command"
USER_DISPLAY_CONTENT: Final = "agere.userDisplayContent"
OUTCOME: Final = "agere.outcome"
NOTICE_DETAILS_KEY: Final = "agere.noticeDetailsKey"
CHECKPOINT_KIND: Final = "agere.checkpointKind"
EFFECT: Final = "agere.effect"


def annotation(annotations: Mapping[str, JsonValue], key: str) -> JsonValue:
    """The value of one ``agere.*`` key, or None."""
    _require_agere_key(key)
    return annotations.get(key)


def agere_fields(
    annotations: Mapping[str, JsonValue], keys: Iterable[str]
) -> dict[str, JsonValue]:
    """The present ``agere.*`` keys, by their name without the prefix."""
    fields: dict[str, JsonValue] = {}
    for key in keys:
        _require_agere_key(key)
        if key in annotations:
            fields[key.removeprefix(AGERE_ANNOTATION_PREFIX)] = annotations[key]
    return fields


def _require_agere_key(key: str) -> None:
    if not key.startswith(AGERE_ANNOTATION_PREFIX):
        raise ValueError(f"Not a Agere annotation key: {key}")
