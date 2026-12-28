"""Model suggestions can narrow reads, but cannot manufacture evidence or a grant."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from agere.app_server._acp_children import _investigation
from agere.app_server._acp_children._child_run import SessionApiChildTurn
from agere.app_server._acp_children._review import ReviewRequest
from agere.app_server._acp_children._share import BriefFingerprint
from agere.app_server._utility_call_context import UtilityCallContext
from tests.conftest import build_test_agere_config


@pytest.mark.asyncio
async def test_native_evidence_precedes_selection_and_synthesis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in (
        "README.md",
        "pyproject.toml",
        "src/parser.py",
        "src/unused.py",
        "src/credentials.py",
        ".local/test.py",
        "vendor/dependency.py",
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"contents of {path}", encoding="utf-8")
    reads: list[str] = []
    prompts: list[dict[str, Any]] = []

    async def request(method: str, params: Any, _response: Any) -> Any:
        assert method == "app_server/session/external/tool"
        assert params.name == "read_file"
        path = params.arguments["path"]
        reads.append(path)
        return SimpleNamespace(
            content=json.dumps({"content": f"contents of {path}"}), is_error=False
        )

    async def entry(_turn: str, call_id: str) -> str:
        return "history-" + call_id

    async def model(**kwargs: Any) -> str:
        prompt = json.loads(kwargs["user_content"])
        prompts.append(prompt)
        if prompt["choices"]:
            return '{"read":["../outside.py","src/parser.py","src/parser.py","src/credentials.py"]}'
        return '{"summary":"E3 parser hypothesis","acceptance":["check parsing"]}'

    api = SessionApiChildTurn(request, "s1")
    monkeypatch.setattr(api, "read_entry", entry)
    monkeypatch.setattr(_investigation, "run_utility_completion", model)
    context = UtilityCallContext(build_test_agere_config(), "s1", None, None, None)
    draft, evidence = await _investigation.investigate(
        api, "t1", "fix parsing", tmp_path, context
    )
    first, last = prompts
    assert set(first["choices"]) == {"src/parser.py", "src/unused.py"}
    assert len(first["evidence"]) == 2
    assert last["choices"] == [] and "parser.py" in last["evidence"][-1]["claim"]
    assert (
        reads
        == draft.allowed_followup
        == ["README.md", "pyproject.toml", "src/parser.py"]
    )
    assert draft.hypotheses == ["E3 parser hypothesis"]
    assert "hypothesis" not in str(draft.facts)
    assert all(ref.entry_id == "history-" + ref.tool_call_id for ref in evidence.refs)


@pytest.mark.asyncio
async def test_invalid_proposal_cannot_mint_evidence_or_swallow_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def model(**kwargs: Any) -> str:
        if "cancel" in kwargs["user_content"]:
            raise asyncio.CancelledError
        return '{"facts":[{"ref":"E99","claim":"invented"}],"read":["unrelated"]}'

    monkeypatch.setattr(_investigation, "run_utility_completion", model)
    context = UtilityCallContext(build_test_agere_config(), "s1", None, None, None)
    answer = await _investigation.propose(
        context, task="plan", purpose="plan", facts=[], choices=[]
    )
    assert answer == _investigation.Proposal()
    with pytest.raises(asyncio.CancelledError):
        await _investigation.propose(
            context, task="cancel", purpose="plan", facts=[], choices=[]
        )


def test_nested_git_ignores_hide_files_from_selection(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    src = tmp_path / "src"
    src.mkdir()
    (src / ".gitignore").write_text("private.py\n", encoding="utf-8")
    for path in ("private.py", "ok.py"):
        (src / path).write_text("sample", encoding="utf-8")
    assert _investigation._visible(tmp_path, ["src/private.py", "src/ok.py"]) == [
        "src/ok.py"
    ]


@pytest.mark.parametrize(
    "answer",
    [
        "looks OK",
        '{"verdict":"pass","blocking":["broken"],"advisory":[]}',
        '{"verdict":"fail","blocking":[],"advisory":[]}',
    ],
)
def test_review_rejects_missing_or_contradictory_findings(
    tmp_path: Path, answer: str
) -> None:
    review = ReviewRequest(
        "t",
        "Implement and review",
        tmp_path,
        tmp_path / "runner",
        BriefFingerprint("v", (), str(tmp_path)),
        (),
    )
    report, fix = review.assess(answer)
    assert fix is None and "No fixes authorized" in report
