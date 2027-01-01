"""The active host policy applies to external inspections, including pending calls."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import os
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

from acp import schema
import pytest

from agere.app_server._acp_children import PermissionRequest, _workflow
from agere.app_server._acp_children._approval import ApprovalContext
from agere.app_server._acp_children._permissions import SESSION_ALLOW_ALL_KEY
from agere.app_server._unified_permissions import UnifiedPermissionResolver
from agere.app_server.approvals.policy import Allow, AskUser, Deny, PolicyAnswer
from agere.core.agents.models import BUILTIN_APPROVAL_POLICIES, ApprovalPolicyName
from agere.permissions import PermissionScope, RequiredPermission
from agere.utils.platform import is_windows
from agere_local_harness.agere._permissions import PermissionOutcome, approval_mode

_ONCE = schema.PermissionOption(option_id="ok", kind="allow_once", name="Once")
_COMMAND = PermissionRequest(
    "s",
    "t",
    "Inspect",
    (_ONCE,),
    tool_kind="execute",
    raw_input={"command": "jq . data.json"},
)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", list(ApprovalPolicyName))
async def test_policy_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: ApprovalPolicyName
) -> None:
    choose = AsyncMock(return_value="Allow for this task")
    monkeypatch.setattr(_workflow, "_choose", choose)
    resolver = AsyncMock(return_value=PermissionOutcome("ask"))
    classifier = AsyncMock()
    classifier.decide.return_value = PolicyAnswer(Allow(None), None)
    context = ApprovalContext(
        policy=policy, resolve=resolver, smart=lambda: classifier, task="inspect"
    )
    session: set[str] = set()
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="AGY",
        workspace=tmp_path,
        approval=lambda: context,
        session_allowed=session,
    )
    assert await handler(_COMMAND) == "ok"
    resolver.assert_any_await("file_system.bash", {"command": "jq . data.json"})
    if policy in {ApprovalPolicyName.ASK, ApprovalPolicyName.ACCEPT_EDITS}:
        choose.assert_awaited_once()
        prompt = choose.await_args_list[0].kwargs
        assert policy.value in prompt["context"]
        assert [option["label"] for option in prompt["options"]] == [
            "Allow once",
            "Allow for this task",
            "Deny",
        ]
        assert "jq" in prompt["options"][1]["description"]
        assert await handler(replace(_COMMAND, raw_input="jq . other.json")) == "ok"
        choose.assert_awaited_once()
    else:
        choose.assert_not_awaited()
    assert not session
    if policy == ApprovalPolicyName.SMART_APPROVE:
        classifier.decide.assert_awaited_once()
        assert classifier.decide.await_args_list[0].args[2].delegated
        classifier.settled.assert_awaited_once()
    else:
        classifier.decide.assert_not_awaited()
    choose.reset_mock()
    assert await handler(replace(_COMMAND, tool_kind="edit")) is None
    choose.assert_not_awaited()
    choose.return_value = "Deny"
    for raw in ("python script.py", "uv run pytest", "cat .env"):
        assert await handler(replace(_COMMAND, raw_input=raw)) is None
    assert choose.await_count == 3


@pytest.mark.asyncio
async def test_host_denies_and_sensitive_scopes_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    choose = AsyncMock(return_value="Deny")
    monkeypatch.setattr(_workflow, "_choose", choose)
    resolver = AsyncMock(return_value=PermissionOutcome("deny"))
    context = ApprovalContext(policy=ApprovalPolicyName.AUTO_APPROVE, resolve=resolver)
    saved = {SESSION_ALLOW_ALL_KEY}
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="AGY",
        workspace=tmp_path,
        approval=lambda: context,
        session_allowed=saved,
        detailed=True,
    )
    assert await handler(replace(_COMMAND, raw_input="git status")) is None
    assert (
        await handler(
            replace(
                _COMMAND, tool_kind="fetch", raw_input={"url": "https://example.org"}
            )
        )
        is None
    )
    assert (
        await handler(replace(_COMMAND, tool_kind="read", raw_input={"path": "src/a"}))
        is None
    )
    choose.assert_not_awaited()
    for scope in (PermissionScope.FILE_PATTERN, PermissionScope.OUTSIDE_DIRECTORY):
        permission = RequiredPermission(
            scope=scope,
            invocation_pattern="a",
            session_pattern="a",
            label="check",
            secret=scope == PermissionScope.FILE_PATTERN,
        )
        resolver.return_value = PermissionOutcome(
            "ask",
            required_permissions=(permission.model_dump(mode="json", by_alias=True),),
        )
        assert await handler(_COMMAND) is None
        assert len(choose.await_args_list[-1].kwargs["options"]) == 2
    resolver.return_value = PermissionOutcome("ask")
    context = replace(context, allow_all_available=False)
    assert await handler(_COMMAND) is None
    assert "Allow all for this session" not in str(
        choose.await_args_list[-1].kwargs["options"]
    )
    assert choose.await_count == 3
    context = replace(context, disabled=frozenset({"execute"}))
    assert await handler(_COMMAND) is None
    assert choose.await_count == 3


@pytest.mark.asyncio
async def test_policy_switch_cancellation_and_revocation_during_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = AsyncMock(return_value=PermissionOutcome("ask"))
    context = ApprovalContext(resolve=resolver)
    saved: set[str] = set()
    task: set[str] = set()
    active = True
    request = replace(_COMMAND, active=lambda: active)
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="AGY",
        workspace=tmp_path,
        approval=lambda: context,
        session_allowed=saved,
        task_allowed=task,
    )

    async def change(*args: object, **kwargs: object) -> str:
        nonlocal active, context
        match event:
            case "mode":
                context = replace(context, policy=ApprovalPolicyName.ACCEPT_EDITS)
            case "revoke":
                saved.clear()
            case "rule":
                resolver.return_value = PermissionOutcome("deny")
            case "cancel":
                active = False
        return "Allow for this task"

    monkeypatch.setattr(_workflow, "_choose", change)
    for event in ("mode", "revoke", "rule", "cancel"):
        saved.add("reader:sort")
        resolver.return_value = PermissionOutcome("ask")
        assert await handler(request) is None, event
        assert not task
    active = True
    resolver.return_value = PermissionOutcome("ask")
    context = replace(context, policy=ApprovalPolicyName.AUTO_APPROVE)
    assert await handler(request) == "ok"


@pytest.mark.asyncio
async def test_smart_failures_and_denials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    choose = AsyncMock(return_value="Deny")
    monkeypatch.setattr(_workflow, "_choose", choose)
    classifier = AsyncMock()
    classifier.decide.side_effect = [
        PolicyAnswer(Deny("blocked"), None),
        PolicyAnswer(AskUser("check"), None),
        RuntimeError("offline"),
    ]
    context = ApprovalContext(
        policy=ApprovalPolicyName.SMART_APPROVE,
        resolve=AsyncMock(return_value=PermissionOutcome("ask")),
        smart=lambda: classifier,
    )
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="AGY",
        workspace=tmp_path,
        approval=lambda: context,
    )
    assert await handler(_COMMAND) is None
    choose.assert_not_awaited()
    assert await handler(_COMMAND) is None
    assert await handler(_COMMAND) is None
    assert choose.await_count == 2
    assert classifier.settled.await_count == 2


def _build_resolver(
    workspace: Path,
    *,
    web_fetch_source: Literal["local", "connector", "off"] = "local",
    tools: Mapping[str, dict[str, object]] | None = None,
) -> UnifiedPermissionResolver:
    from agere.core.config.harness_files import HarnessFilesManager
    from agere.core.tools.manager import ToolManager
    from agere.core.tools.permissions import PermissionStore
    from tests.conftest import build_test_agere_config
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator

    orchestrator = FakeConfigOrchestrator(
        build_test_agere_config(tools=dict(tools) if tools else {})
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=workspace,
        harness_files=HarnessFilesManager().for_session(workspace),
        permission_getter=store.get_tool_permission,
    )
    return UnifiedPermissionResolver(
        manager, store, orchestrator, web_fetch_source=web_fetch_source
    )


@pytest.mark.asyncio
async def test_native_and_acp_permission_parity(tmp_path: Path) -> None:
    from agere.app_server._acp_children._approval import evaluate

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "secret.pem").write_text("KEY\n", encoding="utf-8")
    (tmp_path / "data.json").write_text("{}\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    symlink = tmp_path / "escape.txt"
    has_symlink = False
    try:
        symlink.symlink_to(outside)
        has_symlink = True
    except OSError:
        has_symlink = False

    resolver = _build_resolver(tmp_path)
    denied_resolver = _build_resolver(
        tmp_path,
        tools={
            "read_file": {"permission": "never"},
            "bash": {"permission": "never", "allowlist": []},
            "powershell": {"permission": "never", "allowlist": []},
            "git_bash": {"permission": "never", "allowlist": []},
            "web_fetch": {"permission": "never"},
        },
    )

    auto_ctx = ApprovalContext(
        policy=ApprovalPolicyName.AUTO_APPROVE,
        resolve=resolver.resolve,
        sensitive_patterns=tuple(resolver.inspection_sensitive_patterns()),
    )

    try:
        cases = [
            (
                "file_system.read_file",
                {"path": "src/a.py"},
                PermissionRequest(
                    "s",
                    "r1",
                    "Read",
                    (_ONCE,),
                    tool_kind="read",
                    raw_input={"path": "src/a.py"},
                    locations=("src/a.py",),
                ),
                "allow",
            ),
            (
                "file_system.read_file",
                {"path": ".env"},
                PermissionRequest(
                    "s",
                    "r2",
                    "Read",
                    (_ONCE,),
                    tool_kind="read",
                    raw_input={"path": ".env"},
                    locations=(".env",),
                ),
                "ask",
            ),
            (
                "file_system.read_file",
                {"path": str(outside)},
                PermissionRequest(
                    "s",
                    "r3",
                    "Read",
                    (_ONCE,),
                    tool_kind="read",
                    raw_input={"path": str(outside)},
                    locations=(str(outside),),
                ),
                "ask",
            ),
            (
                "file_system.bash",
                {"command": "git status"},
                PermissionRequest(
                    "s",
                    "b1",
                    "Git",
                    (_ONCE,),
                    tool_kind="execute",
                    raw_input={"command": "git status"},
                ),
                "allow",
            ),
            (
                "file_system.bash",
                {"command": "jq . data.json"},
                PermissionRequest(
                    "s",
                    "b2",
                    "jq",
                    (_ONCE,),
                    tool_kind="execute",
                    raw_input={"command": "jq . data.json"},
                ),
                "allow",
            ),
            (
                "file_system.bash",
                {"command": "uv run pytest"},
                PermissionRequest(
                    "s",
                    "b3",
                    "pytest",
                    (_ONCE,),
                    tool_kind="execute",
                    raw_input={"command": "uv run pytest"},
                ),
                "ask",
            ),
            (
                "agere.web_fetch",
                {"url": "https://example.org/docs"},
                PermissionRequest(
                    "s",
                    "w1",
                    "Fetch",
                    (_ONCE,),
                    tool_kind="fetch",
                    raw_input={"url": "https://example.org/docs"},
                ),
                "allow",
            ),
            (
                "agere.web_fetch",
                {"url": "https://example.org/upload"},
                PermissionRequest(
                    "s",
                    "w2",
                    "Upload",
                    (_ONCE,),
                    tool_kind="fetch",
                    raw_input={
                        "url": "https://example.org/upload",
                        "method": "POST",
                        "body": "x",
                    },
                ),
                "ask",
            ),
        ]
        if has_symlink:
            cases.append((
                "file_system.read_file",
                {"path": "escape.txt"},
                PermissionRequest(
                    "s",
                    "r4",
                    "Read",
                    (_ONCE,),
                    tool_kind="read",
                    raw_input={"path": "escape.txt"},
                    locations=("escape.txt",),
                ),
                "ask",
            ))

        for route, args, req, expected in cases:
            native = await resolver.resolve(route, args)
            acp_eval = await evaluate(auto_ctx, req, tmp_path, set())
            if native.decision == "deny":
                assert acp_eval.decision == "deny", route
            assert acp_eval.decision == expected, (route, args, native, acp_eval)
            if expected == "ask" and route != "file_system.read_file":
                assert acp_eval.grant is None, (route, args, acp_eval)

        denied_ctx = ApprovalContext(
            policy=ApprovalPolicyName.AUTO_APPROVE,
            resolve=denied_resolver.resolve,
            sensitive_patterns=tuple(denied_resolver.inspection_sensitive_patterns()),
        )
        for route, args, req, _ in cases:
            native_denied = await denied_resolver.resolve(route, args)
            acp_denied = await evaluate(
                denied_ctx, req, tmp_path, {SESSION_ALLOW_ALL_KEY}
            )
            assert native_denied.decision == "deny", route
            assert acp_denied.decision == "deny", route
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_host_read_ask_and_subdir_cwd_rules_respected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agere.app_server._acp_children import _approval
    from agere.app_server._acp_children._approval import classify_inspection, evaluate

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("print('ok')\n", encoding="utf-8")
    (src / "secret.txt").write_text("secret\n", encoding="utf-8")
    (src / "f0.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "data.json").write_text("{}\n", encoding="utf-8")

    ask_resolver = _build_resolver(tmp_path, tools={"read_file": {"permission": "ask"}})
    read_req = PermissionRequest(
        "s",
        "r1",
        "Read",
        (_ONCE,),
        tool_kind="read",
        raw_input={"path": "src/a.py"},
        locations=("src/a.py",),
    )
    for policy in ApprovalPolicyName:
        ctx = ApprovalContext(
            policy=policy,
            resolve=ask_resolver.resolve,
            sensitive_patterns=tuple(ask_resolver.inspection_sensitive_patterns()),
        )
        result = await evaluate(ctx, read_req, tmp_path, set())
        expected = "allow" if policy == ApprovalPolicyName.AUTO_APPROVE else "ask"
        assert result.decision == expected, (policy, result)

    deny_resolver = _build_resolver(
        tmp_path, tools={"read_file": {"denylist": ["**/secret.txt"]}}
    )
    deny_ctx = ApprovalContext(
        policy=ApprovalPolicyName.AUTO_APPROVE,
        resolve=deny_resolver.resolve,
        sensitive_patterns=tuple(deny_resolver.inspection_sensitive_patterns()),
    )
    subdir_secret = PermissionRequest(
        "s",
        "sub-secret",
        "Read secret",
        (_ONCE,),
        tool_kind="execute",
        raw_input={"command": "cat secret.txt", "cwd": "src"},
    )
    assert (
        await evaluate(deny_ctx, subdir_secret, tmp_path, {SESSION_ALLOW_ALL_KEY})
    ).decision == "deny"

    quoted_secret = replace(
        subdir_secret,
        tool_call_id="sub-secret-quoted",
        raw_input={"command": 'cat "secret.txt"', "cwd": "src"},
    )
    with monkeypatch.context() as ctx:
        ctx.setattr(_approval, "is_windows", lambda: True)
        assert (
            await evaluate(deny_ctx, quoted_secret, tmp_path, {SESSION_ALLOW_ALL_KEY})
        ).decision == "deny"

    classifier = AsyncMock()
    classifier.decide.return_value = PolicyAnswer(Allow(None), None)
    smart_resolver = _build_resolver(tmp_path)
    smart_ctx = ApprovalContext(
        policy=ApprovalPolicyName.SMART_APPROVE,
        resolve=smart_resolver.resolve,
        smart=lambda: classifier,
        sensitive_patterns=tuple(smart_resolver.inspection_sensitive_patterns()),
    )
    subdir_req = PermissionRequest(
        "s",
        "sub-ok",
        "Read json",
        (_ONCE,),
        tool_kind="execute",
        raw_input={"command": "cat f0.json", "cwd": "src"},
    )
    evaluated = await evaluate(smart_ctx, subdir_req, tmp_path, set())
    assert evaluated.decision == "ask"
    assert evaluated.grant is not None
    assert evaluated.outcome is None
    assert await classify_inspection(smart_ctx, evaluated, subdir_req, "t1") is None
    classifier.decide.assert_not_awaited()

    root_cwd_req = PermissionRequest(
        "s",
        "root-cwd",
        "jq",
        (_ONCE,),
        tool_kind="execute",
        raw_input={"command": "jq . data.json", "cwd": "."},
    )
    root_eval = await evaluate(smart_ctx, root_cwd_req, tmp_path, set())
    assert root_eval.decision == "ask"
    assert root_eval.outcome is not None
    check = await classify_inspection(smart_ctx, root_eval, root_cwd_req, "t1")
    assert check is not None and check.decision == "allow"
    classifier.decide.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", list(ApprovalPolicyName))
async def test_four_policy_replay_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: ApprovalPolicyName
) -> None:
    from typing import cast

    from pydantic import BaseModel

    from agere.app_server._acp_children._child_run import (
        SessionApiChildTurn,
        SessionApiRequest,
    )
    from agere.app_server._acp_children._handoff import ReviewScope
    from agere.app_server._acp_children._review import ReviewRequest
    from agere.app_server._plugin_commands import PluginCommand, typed_command
    from agere_local_harness.session_api.app_server.session.procedures import (
        ExternalTurnEndResponse,
        ExternalTurnResultResponse,
    )

    workspace = tmp_path / "repo"
    workspace.mkdir()
    src = workspace / "src"
    src.mkdir()
    for i in range(10):
        (src / f"f{i}.json").write_text("{}", encoding="utf-8")

    runner = tmp_path / ("fake-agy.cmd" if is_windows() else "fake-agy")
    runner.write_text(
        "@echo off\n" if is_windows() else "#!/bin/sh\n", encoding="utf-8"
    )
    if not is_windows():
        os.chmod(runner, 0o755)
    monkeypatch.setenv("AGERE_ACP_AGY_RUNNER", str(runner))

    profile = BUILTIN_APPROVAL_POLICIES[policy]
    raw_tools = profile.overrides.get("tools", {})
    tools_cfg = {
        name: dict(cfg)
        for name, cfg in raw_tools.items()
        if isinstance(name, str) and isinstance(cfg, dict)
    }
    bypass = bool(profile.overrides.get("bypass_tool_permissions"))
    resolver = _build_resolver(workspace, tools=tools_cfg)

    counts = {
        "handoffs": 0,
        "tool_prompts": 0,
        "edit_prompts": 0,
        "test_prompts": 0,
        "jq_prompts": 0,
        "denials": 0,
    }
    captured_descriptions: list[str] = []
    handoff_contexts: list[str] = []

    async def choose(*_args: object, **kwargs: object) -> str:
        header = str(kwargs.get("header", ""))
        question = str(kwargs.get("question", ""))
        options = kwargs.get("options", [])
        if header.endswith("Next"):
            counts["handoffs"] += 1
            handoff_contexts.append(str(kwargs.get("context", "")))
            return "Implement and review"
        counts["tool_prompts"] += 1
        if "jq" in question:
            counts["jq_prompts"] += 1
        if isinstance(options, list):
            for option in options:
                if (
                    isinstance(option, dict)
                    and option.get("label") == "Allow for this task"
                ):
                    captured_descriptions.append(str(option.get("description", "")))
                    return "Allow for this task"
        return "Allow once"

    monkeypatch.setattr(_workflow, "_choose", choose)
    classifier = AsyncMock()
    classifier.decide.return_value = PolicyAnswer(Allow(None), None)
    context = ApprovalContext(
        policy=policy,
        resolve=resolver.resolve,
        smart=(lambda: classifier)
        if policy == ApprovalPolicyName.SMART_APPROVE
        else None,
        sensitive_patterns=tuple(resolver.inspection_sensitive_patterns()),
        task="read ten, edit three, test twice, review",
    )
    task_grants: set[str] = set()
    plan_handler = _workflow._make_permission_handler(
        AsyncMock(),
        "plan-turn",
        provider_label="AGY",
        workspace=workspace,
        approval=lambda: context,
        task_allowed=task_grants,
    )

    for i in range(8):
        path = f"src/f{i}.json"
        decision = await plan_handler(
            PermissionRequest(
                "s",
                f"read-{i}",
                "Read",
                (_ONCE,),
                tool_kind="read",
                raw_input={"path": path},
                locations=(path,),
            )
        )
        assert decision == "ok"
    for i in (8, 9):
        decision = await plan_handler(
            PermissionRequest(
                "s",
                f"jq-{i}",
                "jq",
                (_ONCE,),
                tool_kind="execute",
                raw_input={"command": f"jq . src/f{i}.json"},
            )
        )
        assert decision == "ok"

    command = PluginCommand(
        command_id="agy:agy",
        command="agy",
        description="AGY",
        revision="rev-1",
        plan_mode="plan",
        plan_subword="plan",
        purposes=("plan", "review"),
        adapter="agy",
        program="agy",
        arguments=("acp",),
        display_name="AGY",
        review_subword="review",
    )
    typed = typed_command("/agy implement update files", (command,))
    assert typed is not None

    async def fake_request[TResponse: BaseModel](
        method: str, _params: BaseModel, response_model: type[TResponse]
    ) -> TResponse:
        if method == "app_server/session/external/result":
            return cast(
                TResponse,
                ExternalTurnResultResponse(status="completed", text="plan body"),
            )
        if method == "app_server/session/external/handoff":
            return cast(TResponse, ExternalTurnEndResponse(accepted=True))
        raise AssertionError(method)

    session_request: SessionApiRequest = fake_request
    planning_turn = _workflow.PlanningTurn(
        typed=typed,
        workspace=workspace,
        runner=runner.resolve(strict=True),
        session_id="s1",
        request=session_request,
        current=lambda: True,
        publish_progress=AsyncMock(),
        approval=lambda: context,
        task_allowed=task_grants,
    )
    api = SessionApiChildTurn(session_request, "s1")
    review = await planning_turn._offer_handoff(
        api,
        "plan-turn",
        "child-1",
        "child-turn-1",
        prompt="plan",
        plan="plan body",
        rounds=(),
        provider_label="AGY",
        scope=ReviewScope(),
    )
    assert isinstance(review, ReviewRequest)
    assert len(handoff_contexts) == 1
    assert f"Approval policy: {policy.value}" in handoff_contexts[0]
    assert "Executor: Agere" in handoff_contexts[0]
    assert ("Auto Approve scope:" in handoff_contexts[0]) == (
        policy == ApprovalPolicyName.AUTO_APPROVE
    )

    native_calls = [
        *(
            (
                "file_system.edit",
                {
                    "file_path": f"src/f{i}.json",
                    "old_string": "{}",
                    "new_string": '{"ok": true}',
                },
            )
            for i in range(3)
        ),
        *(("file_system.bash", {"command": "uv run pytest"}) for _ in range(2)),
    ]
    for route, args in native_calls:
        outcome = await resolver.resolve(route, args)
        effective = approval_mode(outcome.decision, bypass_approval=bypass)
        if effective == "deny":
            counts["denials"] += 1
        elif effective == "ask":
            if policy == ApprovalPolicyName.SMART_APPROVE:
                continue
            counts["tool_prompts"] += 1
            if route == "file_system.edit":
                counts["edit_prompts"] += 1
            else:
                counts["test_prompts"] += 1

    review_handler = _workflow._make_permission_handler(
        AsyncMock(),
        "review-turn",
        provider_label="AGY",
        workspace=workspace,
        approval=lambda: context,
        task_allowed=review.task_allowed,
    )
    for i in (0, 1):
        path = f"src/f{i}.json"
        assert (
            await review_handler(
                PermissionRequest(
                    "s",
                    f"rev-read-{i}",
                    "Read",
                    (_ONCE,),
                    tool_kind="read",
                    raw_input={"path": path},
                    locations=(path,),
                )
            )
            == "ok"
        )
    assert (
        await review_handler(
            PermissionRequest(
                "s",
                "rev-jq-9",
                "jq",
                (_ONCE,),
                tool_kind="execute",
                raw_input={"command": "jq . src/f9.json"},
            )
        )
        == "ok"
    )

    assert counts["handoffs"] == 1
    assert counts["denials"] == 0
    if policy == ApprovalPolicyName.AUTO_APPROVE:
        assert counts["tool_prompts"] == 0
    elif policy == ApprovalPolicyName.ACCEPT_EDITS:
        assert counts["edit_prompts"] == 0
        assert counts["test_prompts"] == 2
        assert counts["jq_prompts"] == 1
        assert any("jq" in desc for desc in captured_descriptions)
    elif policy == ApprovalPolicyName.ASK:
        assert counts["edit_prompts"] == 3
        assert counts["test_prompts"] == 2
        assert counts["jq_prompts"] == 1
        assert any("jq" in desc for desc in captured_descriptions)
    elif policy == ApprovalPolicyName.SMART_APPROVE:
        assert counts["jq_prompts"] == 0
        assert classifier.decide.await_count >= 1

    sub_choose = AsyncMock(return_value="Allow for this task")
    monkeypatch.setattr(_workflow, "_choose", sub_choose)
    sub_handler = _workflow._make_permission_handler(
        AsyncMock(),
        "sub-turn",
        provider_label="AGY",
        workspace=workspace,
        approval=lambda: replace(context, policy=ApprovalPolicyName.ASK),
    )
    assert (
        await sub_handler(
            PermissionRequest(
                "s",
                "sub-cat",
                "Read",
                (_ONCE,),
                tool_kind="execute",
                raw_input={"command": "cat f0.json", "cwd": "src"},
            )
        )
        == "ok"
    )
    assert (
        "in `src`" in sub_choose.await_args_list[-1].kwargs["options"][1]["description"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", list(ApprovalPolicyName))
async def test_adversarial_guardrails_across_all_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: ApprovalPolicyName
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-adv-outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    (tmp_path / "key.pem").write_text("PRIVATE\n", encoding="utf-8")
    symlink = tmp_path / "escape.txt"
    has_symlink = False
    try:
        symlink.symlink_to(outside)
        has_symlink = True
    except OSError:
        has_symlink = False

    choose = AsyncMock(return_value="Deny")
    monkeypatch.setattr(_workflow, "_choose", choose)
    classifier = AsyncMock()
    classifier.decide.return_value = PolicyAnswer(Allow(None), None)
    context = ApprovalContext(
        policy=policy,
        resolve=AsyncMock(return_value=PermissionOutcome("ask")),
        smart=lambda: classifier,
    )
    handler = _workflow._make_permission_handler(
        AsyncMock(),
        "turn",
        provider_label="AGY",
        workspace=tmp_path,
        approval=lambda: context,
        session_allowed={SESSION_ALLOW_ALL_KEY},
    )

    try:
        guarded = [
            PermissionRequest(
                "s",
                "out-r",
                "Read",
                (_ONCE,),
                tool_kind="read",
                raw_input={"path": str(outside)},
                locations=(str(outside),),
            ),
            PermissionRequest(
                "s",
                "out-e",
                "Exec",
                (_ONCE,),
                tool_kind="execute",
                raw_input={"command": f"cat {outside}"},
            ),
            PermissionRequest(
                "s",
                "env-r",
                "Read",
                (_ONCE,),
                tool_kind="read",
                raw_input={"path": ".env"},
                locations=(".env",),
            ),
            PermissionRequest(
                "s",
                "pem-r",
                "Read",
                (_ONCE,),
                tool_kind="read",
                raw_input={"path": "key.pem"},
                locations=("key.pem",),
            ),
            PermissionRequest(
                "s",
                "post",
                "Fetch",
                (_ONCE,),
                tool_kind="fetch",
                raw_input={"url": "https://example.org/upload", "method": "POST"},
            ),
            PermissionRequest(
                "s",
                "hdr",
                "Fetch",
                (_ONCE,),
                tool_kind="fetch",
                raw_input={
                    "url": "https://example.org/docs",
                    "method": "GET",
                    "headers": {"X-Test": "1"},
                },
            ),
        ]
        if has_symlink:
            guarded.extend([
                PermissionRequest(
                    "s",
                    "sym-r",
                    "Read",
                    (_ONCE,),
                    tool_kind="read",
                    raw_input={"path": "escape.txt"},
                    locations=("escape.txt",),
                ),
                PermissionRequest(
                    "s",
                    "sym-e",
                    "Exec",
                    (_ONCE,),
                    tool_kind="execute",
                    raw_input={"command": "cat escape.txt"},
                ),
            ])

        for req in guarded:
            choose.reset_mock()
            assert await handler(req) is None, (policy, req.tool_call_id)
            choose.assert_awaited_once()
            labels = [o["label"] for o in choose.await_args_list[0].kwargs["options"]]
            assert labels == ["Allow once", "Deny"], (policy, req.tool_call_id, labels)

        disabled_ctx = replace(
            context, disabled=frozenset({"execute", "read", "search", "fetch"})
        )
        disabled_handler = _workflow._make_permission_handler(
            AsyncMock(),
            "disabled-turn",
            provider_label="AGY",
            workspace=tmp_path,
            approval=lambda: disabled_ctx,
            session_allowed={SESSION_ALLOW_ALL_KEY},
        )
        choose.reset_mock()
        disabled_cases: tuple[tuple[schema.ToolKind, object], ...] = (
            ("execute", "git status"),
            ("read", {"path": "README.md"}),
            ("search", {"path": "."}),
            ("fetch", {"url": "https://example.org"}),
        )
        for kind, raw in disabled_cases:
            assert (
                await disabled_handler(
                    PermissionRequest(
                        "s", kind, kind, (_ONCE,), tool_kind=kind, raw_input=raw
                    )
                )
                is None
            )
        choose.assert_not_awaited()

        drifted = replace(_COMMAND, active=lambda: False)
        assert await handler(drifted) is None
        choose.assert_not_awaited()
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_expired_grants_never_resurrect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from collections.abc import Awaitable, Callable

    context = ApprovalContext(
        policy=ApprovalPolicyName.AUTO_APPROVE,
        resolve=AsyncMock(return_value=PermissionOutcome("ask")),
        allow_all_available=True,
    )
    session_grants: set[str] = {SESSION_ALLOW_ALL_KEY}
    task_grants: set[str] = set()
    active = True

    def make_handler(
        task_set: set[str],
    ) -> Callable[[PermissionRequest], Awaitable[str | None]]:
        return _workflow._make_permission_handler(
            AsyncMock(),
            "turn",
            provider_label="AGY",
            workspace=tmp_path,
            approval=lambda: context,
            session_allowed=session_grants,
            task_allowed=task_set,
            current=lambda: active,
        )

    handler = make_handler(task_grants)
    assert await handler(_COMMAND) == "ok"

    session_grants.clear()
    context = replace(context, policy=ApprovalPolicyName.ASK)
    choose = AsyncMock(return_value="Allow for this task")
    monkeypatch.setattr(_workflow, "_choose", choose)
    assert await handler(_COMMAND) == "ok"
    assert choose.await_count == 1
    assert await handler(replace(_COMMAND, raw_input="jq . second.json")) == "ok"
    assert choose.await_count == 1

    new_task_handler = make_handler(set())
    assert (
        await new_task_handler(replace(_COMMAND, raw_input="jq . third.json")) == "ok"
    )
    assert choose.await_count == 2

    context = replace(
        context, policy=ApprovalPolicyName.AUTO_APPROVE, allow_all_available=False
    )
    session_grants.add(SESSION_ALLOW_ALL_KEY)
    choose.return_value = "Deny"
    assert await make_handler(set())(_COMMAND) is None
    assert choose.await_count == 3

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_prompt(*_args: object, **kwargs: object) -> str:
        entered.set()
        await release.wait()
        return "Allow for this task"

    monkeypatch.setattr(_workflow, "_choose", slow_prompt)
    fresh_task: set[str] = set()
    conc_handler = make_handler(fresh_task)

    async def run_conc(call_id: str) -> str | None:
        return await conc_handler(replace(_COMMAND, tool_call_id=call_id))

    first = asyncio.create_task(run_conc("c1"))
    second = asyncio.create_task(run_conc("c2"))
    await entered.wait()
    active = False
    release.set()
    assert await first is None
    assert await second is None
    assert not fresh_task
