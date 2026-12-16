from __future__ import annotations

import pytest

from agere.app_server._loop_prompt import LOOP_INSTRUCTIONS, project_loop_preview


@pytest.mark.parametrize(
    "preview",
    [
        "",
        "/loop",
        "/loop explain <loop_instructions>",
        "/loop explain <loop_instructions> literally",
        "/loop explain <loop_instructions> literally…",
        "/loop explain <loop_other…",
        "/loop   keep\ttabs and  spaces",
        "/loop " + "x" * 194 + "…",
        "Explain <loop_instructions> to me",
        " ".join(LOOP_INSTRUCTIONS.splitlines()),
    ],
)
def test_preview_projection_preserves_literal_input(preview: str) -> None:
    assert project_loop_preview(preview) == preview


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize(
    "prompt", ["/loop", "/loop explain <loop_instructions> literally"]
)
def test_preview_projection_removes_only_appended_instructions(
    prompt: str, truncated: bool
) -> None:
    preview = prompt + " " + " ".join(LOOP_INSTRUCTIONS.splitlines())
    if truncated:
        preview = preview[:200].rstrip() + "…"
    projected = project_loop_preview(preview)
    assert projected == prompt
    assert project_loop_preview(projected) == projected


@pytest.mark.parametrize("marker_chars", range(1, len("<loop_instructions>") + 1))
def test_preview_truncated_inside_opening_marker(marker_chars: int) -> None:
    prompt = "/loop " + "x" * (193 - marker_chars)
    preview = (prompt + " " + LOOP_INSTRUCTIONS.replace("\n", " "))[:200] + "…"
    assert project_loop_preview(preview) == prompt
