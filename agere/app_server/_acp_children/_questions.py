"""Validated native choices for ACP turns."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agere.app_server._acp_children._child_run import SessionApiChildTurn
from agere.questions import UserQuestionResult


async def choose_options(
    api: SessionApiChildTurn,
    turn_id: str,
    *,
    call_id: str,
    questions: Sequence[dict[str, Any]],
    footer_note: str | None = None,
) -> list[str] | None:
    valid_by_question: list[tuple[str, set[str]]] = [
        (str(q["question"]), {str(opt["label"]) for opt in q["options"]})
        for q in questions
    ]
    payload: dict[str, Any] = {
        "questions": [
            {**q, "header": str(q.get("header", ""))[:20], "hideOther": True}
            for q in questions
        ]
    }
    if footer_note:
        payload["footerNote"] = footer_note
    reply = await api.tool(
        turn_id, call_id=call_id, name="ask_user_question", arguments=payload
    )
    if reply.is_error:
        raise ValueError("Native confirmation unavailable")
    result = UserQuestionResult.model_validate_json(reply.content)
    if result.cancelled or len(result.answers) != len(valid_by_question):
        return None
    by_question = {ans.question: ans for ans in result.answers if not ans.is_other}
    selected: list[str] = []
    for q_text, valid_labels in valid_by_question:
        ans = by_question.get(q_text)
        if ans is None or ans.answer not in valid_labels:
            return None
        selected.append(ans.answer)
    return selected
