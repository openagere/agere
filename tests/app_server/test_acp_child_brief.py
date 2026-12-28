"""The handoff brief: host-verified facts, a refusal, and a stable prompt.

The model proposes the brief; the host fills in the identity of each piece of
evidence from the tool calls it ran and refuses a fact that cites nothing it
recorded. Only a verified brief becomes the text an ACP child is asked with.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from agere.app_server._acp_children import (
    BriefDraft,
    BriefRefused,
    EvidenceRef,
    collect_evidence,
    verify_brief,
)


def _evidence() -> dict[str, EvidenceRef]:
    return {
        "E1": EvidenceRef(
            ref="E1",
            tool_call_id="call-1",
            entry_id="action-1",
            path="src/search.ts",
            version="sha256:aaaa",
        ),
        "E2": EvidenceRef(
            ref="E2",
            tool_call_id="call-2",
            entry_id="action-2",
            path="tests/search.test.ts",
            version="sha256:bbbb",
        ),
    }


def _draft(**overrides: object) -> BriefDraft:
    return BriefDraft.model_validate({
        "task": "修复清空后旧结果回流，补回归测试",
        "purpose": "plan",
        "constraints": ["只读规划", "Agere 实施"],
        "project": ["搜索逻辑位于 src/search.ts"],
        "facts": [
            {"ref": "E1", "claim": "清空分支未更新请求序号"},
            {"ref": "E2", "claim": "已有用例未覆盖清空后晚到响应"},
        ],
        "hypotheses": ["晚到响应可能覆盖空状态，尚未复现"],
        "questions": ["仅取消请求是否足够"],
        "allowedFollowup": ["src/request.ts"],
        "acceptance": ["A 发起后清空，A 晚到仍为空，B 正常显示"],
        **overrides,
    })


def test_a_brief_needs_a_fact_the_host_recorded() -> None:
    """*Prepare*: A brief with no facts, and one citing a reference the host
        never recorded.
    *Do*: Verify both against the turn's evidence.
    *Assert*: Both are refused; only facts the host recorded are sent.
    """
    with pytest.raises(BriefRefused, match="at least one fact"):
        verify_brief(_draft(facts=[]), _evidence())
    with pytest.raises(BriefRefused, match="never recorded"):
        verify_brief(_draft(facts=[{"ref": "E9", "claim": "编造的引用"}]), _evidence())
    with pytest.raises(BriefRefused, match="used twice"):
        verify_brief(
            _draft(facts=[{"ref": "E1", "claim": "一"}, {"ref": "E1", "claim": "二"}]),
            _evidence(),
        )


def test_a_verified_brief_renders_the_same_text_every_time() -> None:
    """*Prepare*: A brief whose references the host recorded.
    *Do*: Verify it and render the prompt text twice.
    *Assert*: Every fact carries the host's evidence identity, hypotheses stay
        separate from facts, and the text is the same on both renders.
    """
    brief = verify_brief(_draft(), _evidence())

    [first, second] = brief.facts
    assert first.evidence.tool_call_id == "call-1"
    assert first.evidence.path == "src/search.ts"
    assert second.evidence.version == "sha256:bbbb"
    assert brief.hypotheses == ("晚到响应可能覆盖空状态，尚未复现",)
    rendered = brief.render()
    assert rendered == brief.render()
    assert rendered.splitlines()[0] == "用户任务   修复清空后旧结果回流，补回归测试"
    assert "已查事实   E1  清空分支未更新请求序号" in rendered
    assert "待证假设   晚到响应可能覆盖空状态，尚未复现" in rendered
    assert "补查范围   src/request.ts" in rendered
    assert "验收条件   A 发起后清空，A 晚到仍为空，B 正常显示" in rendered


def test_evidence_comes_from_the_turns_own_calls(tmp_path: Path) -> None:
    """*Prepare*: A Turn that read one file successfully and had one call fail.
    *Do*: Collect its evidence and verify a brief citing both calls.
    *Assert*: Only the successful read earns a reference, carrying the file
        and its content digest; a brief citing the failed call is refused.
    """
    from agere_local_harness.session_api.app_server.session.models import (
        ToolCallHistoryEntry,
        ToolResultHistoryEntry,
    )

    note = tmp_path / "note.txt"
    note.write_text("hello", encoding="utf-8")
    entries = [
        ToolCallHistoryEntry.model_validate({
            "id": "entry-1",
            "index": 0,
            "turn_id": "turn-1",
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
            "tool_call_id": "call-1",
            "tool_kind": "local",
            "name": "read_file",
            "arguments": {"path": "note.txt"},
        }),
        ToolResultHistoryEntry.model_validate({
            "id": "entry-2",
            "index": 1,
            "turn_id": "turn-1",
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
            "tool_call_id": "call-1",
            "name": "read_file",
            "result": {"content": "hello"},
        }),
        ToolCallHistoryEntry.model_validate({
            "id": "entry-3",
            "index": 2,
            "turn_id": "turn-1",
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
            "tool_call_id": "call-2",
            "tool_kind": "local",
            "name": "read_file",
            "arguments": {"path": "missing.txt"},
        }),
        ToolResultHistoryEntry.model_validate({
            "id": "entry-4",
            "index": 3,
            "turn_id": "turn-1",
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
            "tool_call_id": "call-2",
            "name": "read_file",
            "result": None,
            "error": {"code": "not_found", "message": "no such file"},
        }),
    ]

    evidence = collect_evidence(entries, workspace=tmp_path, turn_id="turn-1")

    assert not collect_evidence(entries, workspace=tmp_path, turn_id="other").refs
    note.write_text("replaced", encoding="utf-8")
    assert not collect_evidence(entries, workspace=tmp_path, turn_id="turn-1").refs
    [ref] = evidence.refs
    assert ref.ref == "E1"
    assert ref.tool_call_id == "call-1"
    assert ref.entry_id == "entry-1"
    assert ref.path == "note.txt"
    assert ref.version == ("sha256:" + hashlib.sha256(b"hello").hexdigest())
    assert evidence.ref_of("call-2") is None
    verified = verify_brief(
        _draft(facts=[{"ref": "E1", "claim": "note.txt 里是 hello"}]), evidence.by_ref()
    )
    assert verified.facts[0].evidence.path == "note.txt"
    with pytest.raises(BriefRefused, match="never recorded"):
        verify_brief(
            _draft(facts=[{"ref": "E2", "claim": "失败的调用不算证据"}]),
            evidence.by_ref(),
        )


def test_sharing_a_brief_needs_a_grant_for_that_brief() -> None:
    """*Prepare*: A verified brief and a grant given for exactly it.
    *Do*: Ask whether sharing is covered, with no prior leave, with the grant
        that matches, and with a grant given for another purpose or text.
    *Assert*: Only the matching grant, after the user already allowed this
        material, sends without asking again.
    """
    from agere.app_server._acp_children import (
        ShareDecision,
        ShareGrant,
        share_decision,
        text_digest,
    )

    brief = verify_brief(_draft(), _evidence())
    grant = ShareGrant(
        provider="agy",
        purpose="plan",
        workspace="/work",
        allowed_followup=("src/request.ts",),
        text_digest=text_digest(brief),
    )

    def decide(grants: list[ShareGrant], shared_before: bool) -> ShareDecision:
        return share_decision(
            brief,
            provider="agy",
            workspace="/work",
            grants=grants,
            shared_before=shared_before,
        )

    assert decide([grant], shared_before=False) is ShareDecision.ASK
    assert decide([grant], shared_before=True) is ShareDecision.ALLOWED
    assert decide([], shared_before=True) is ShareDecision.ASK
    other_purpose = ShareGrant(
        provider="agy",
        purpose="review",
        workspace="/work",
        allowed_followup=("src/request.ts",),
        text_digest=text_digest(brief),
    )
    assert decide([other_purpose], shared_before=True) is ShareDecision.ASK
    other_text = ShareGrant(
        provider="agy",
        purpose="plan",
        workspace="/work",
        allowed_followup=("src/request.ts",),
        text_digest="sha256:0000",
    )
    assert decide([other_text], shared_before=True) is ShareDecision.ASK


def test_a_brief_is_stale_once_a_file_it_cited_changes(tmp_path: Path) -> None:
    """*Prepare*: A verified brief whose fact cites a file in the workspace.
    *Do*: Fingerprint it, then change the file.
    *Assert*: It still holds before the change and is stale after it.
    """
    from agere.app_server._acp_children import BriefFingerprint, still_current

    note = tmp_path / "note.txt"
    note.write_text("hello", encoding="utf-8")
    brief = verify_brief(
        _draft(facts=[{"ref": "E1", "claim": "note.txt 里是 hello"}]),
        {
            "E1": EvidenceRef(
                ref="E1",
                tool_call_id="call-1",
                entry_id="entry-1",
                path="note.txt",
                version="sha256:" + hashlib.sha256(b"hello").hexdigest(),
            )
        },
    )
    fingerprint = BriefFingerprint.of(brief, workspace=str(tmp_path))
    assert still_current(fingerprint, brief, workspace=tmp_path)

    note.write_text("changed", encoding="utf-8")

    assert not still_current(fingerprint, brief, workspace=tmp_path)


from agere.app_server._acp_children._evidence import TurnEvidence


async def _explored(
    tmp_path: Path, content: str = "hello"
) -> tuple[object, TurnEvidence]:
    """A Turn that read one file of the workspace, and its evidence."""
    from agere_local_harness.session_api.app_server.session.models import (
        ToolCallHistoryEntry,
        ToolResultHistoryEntry,
    )

    note = tmp_path / "note.txt"
    note.write_text(content, encoding="utf-8")
    entries = [
        ToolCallHistoryEntry.model_validate({
            "id": "entry-1",
            "index": 0,
            "turn_id": "turn-1",
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
            "tool_call_id": "call-1",
            "tool_kind": "local",
            "name": "read_file",
            "arguments": {"path": "note.txt"},
        }),
        ToolResultHistoryEntry.model_validate({
            "id": "entry-2",
            "index": 1,
            "turn_id": "turn-1",
            "generation_status": "complete",
            "created_at": 1,
            "updated_at": 1,
            "tool_call_id": "call-1",
            "name": "read_file",
            "result": {"content": content},
        }),
    ]
    return entries, collect_evidence(entries, workspace=tmp_path, turn_id="turn-1")


def _one_fact_draft() -> BriefDraft:
    return _draft(
        allowedFollowup=["note.txt"],
        facts=[{"ref": "E1", "claim": "note.txt 里是 hello"}],
    )


@pytest.mark.asyncio
async def test_explore_before_spawn(tmp_path: Path) -> None:
    """*Prepare*: A Turn that explored one file, and a brief citing it.
    *Do*: Dispatch the brief with the user's leave, recording the order of
        what happened.
    *Assert*: The child is started only after the brief was asked about and
        verified, once, with the brief's own text.
    """
    from agere.app_server._acp_children import AcpDispatch, DispatchOutcome

    _entries, evidence = await _explored(tmp_path)
    order: list[str] = []
    started: list[tuple[str, str]] = []

    async def ask_user(brief: object) -> bool:
        order.append("ask")
        return True

    async def start_child(text: str, brief: object) -> str:
        order.append("start")
        started.append((text, getattr(brief, "task", "")))
        return "child-1"

    dispatch = AcpDispatch(
        workspace=tmp_path, start_child=start_child, ask_user=ask_user
    )
    result = await dispatch.dispatch(
        provider="agy", draft=_one_fact_draft(), evidence=evidence
    )

    assert result.outcome is DispatchOutcome.STARTED, result
    assert result.child == "child-1"
    assert order == ["ask", "start"]
    assert len(started) == 1
    assert (
        started[0][0].splitlines()[0] == "用户任务   修复清空后旧结果回流，补回归测试"
    )
    assert started[0][1] == "修复清空后旧结果回流，补回归测试"


@pytest.mark.asyncio
async def test_share_denied(tmp_path: Path) -> None:
    """*Prepare*: A verified brief and a user who declines to share it.
    *Do*: Dispatch it twice.
    *Assert*: No child is started, and the user is asked again the second
        time: a refusal grants nothing.
    """
    from agere.app_server._acp_children import AcpDispatch, DispatchOutcome

    _entries, evidence = await _explored(tmp_path)
    asked = 0
    started = 0

    async def ask_user(brief: object) -> bool:
        nonlocal asked
        asked += 1
        return False

    async def start_child(text: str, brief: object) -> str:
        nonlocal started
        started += 1
        return "child-1"

    dispatch = AcpDispatch(
        workspace=tmp_path, start_child=start_child, ask_user=ask_user
    )
    first = await dispatch.dispatch(
        provider="agy", draft=_one_fact_draft(), evidence=evidence
    )
    second = await dispatch.dispatch(
        provider="agy", draft=_one_fact_draft(), evidence=evidence
    )

    assert first.outcome is DispatchOutcome.REFUSED, first
    assert second.outcome is DispatchOutcome.REFUSED, second
    assert started == 0
    assert asked == 2


@pytest.mark.asyncio
async def test_stale_brief(tmp_path: Path) -> None:
    """*Prepare*: A brief whose fact cites a file, and a question that waits
        while the file changes.
    *Do*: Dispatch the brief.
    *Assert*: The brief is stale after the approval, and no child is started.
    """
    from agere.app_server._acp_children import AcpDispatch, DispatchOutcome

    _entries, evidence = await _explored(tmp_path)
    started = 0

    async def ask_user(brief: object) -> bool:
        (tmp_path / "note.txt").write_text("changed", encoding="utf-8")
        return True

    async def start_child(text: str, brief: object) -> str:
        nonlocal started
        started += 1
        return "child-1"

    dispatch = AcpDispatch(
        workspace=tmp_path, start_child=start_child, ask_user=ask_user
    )
    result = await dispatch.dispatch(
        provider="agy", draft=_one_fact_draft(), evidence=evidence
    )

    assert result.outcome is DispatchOutcome.STALE, result
    assert started == 0


def test_excerpts_prefer_task_evidence(tmp_path: Path) -> None:
    from agere.app_server._acp_children._investigation import _candidates, _excerpt

    content = "boilerplate\n" * 50 + "def refresh():\n    return await lookup()\n"
    assert "L51 def refresh" in _excerpt("review refresh", content)
    assert "private-value" not in _excerpt("credentials", "api_key=private-value")
    (tmp_path / ".secrets").mkdir()
    (tmp_path / ".secrets" / "notes.txt").write_text("private", encoding="utf8")
    assert not _candidates("see .secrets/notes.txt", tmp_path)
