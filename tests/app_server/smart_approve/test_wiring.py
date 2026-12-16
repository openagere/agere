"""How a Session hands Smart Approve to the local runtime.

With the switch on and the Session in Smart Approve mode, the derivation binds
the app server's policy as the local runtime's ``tool_policy``; otherwise the
runtime keeps its built-in classifier. The switch is read once, when the Session
opens. The policy reports through the Session's own telemetry and budget.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from agere.app_server import _runtime as runtime_module
from agere.app_server._process_services import ProcessServices
from agere.app_server._session_hosts import NO_SESSION_HOSTS
from agere.app_server.protocol import SessionOptions
from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.app_server.test_unified_harness_backend_adapter import _RecordingSession
from tests.stubs.fake_utility_completion import FakeUtilityCompletion

_SAFE = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "lists"}'
_HIGH_RISK_ASKED_FOR = (
    '{"safe": true, "risk_level": "high", "user_authorization": "high", '
    '"reason": "pushes the branch"}'
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("switch", "policy", "bound"),
    [
        pytest.param(True, "smart-approve", True, id="on-in-smart-approve"),
        pytest.param(False, "smart-approve", False, id="off"),
        pytest.param(True, "ask", False, id="on-in-ask"),
    ],
)
async def test_the_policy_is_bound_only_when_the_switch_is_on_in_smart_approve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    switch: bool,
    policy: str,
    bound: bool,
) -> None:
    """*Prepare*: A Session context with the switch on or off.
    *Do*: Derive its config in Smart Approve or ask mode.
    *Assert*: The runtime gets a ``tool_policy`` only with the switch on in
        Smart Approve mode; the gate stays ``classify`` in Smart Approve either way.
    """
    # Prepare
    context = await _context(tmp_path, monkeypatch, process_services, switch=switch)
    assert context.agents is not None
    context.agents.switch_policy(policy)

    # Do
    derivation = context.derive(_settings())

    # Assert
    assert (derivation.adapter_config.tool_policy is not None) is bound
    expected_mode = "classify" if policy == "smart-approve" else "ask"
    assert derivation.adapter_config.tool_modes["file_system.bash"] == expected_mode


@pytest.mark.asyncio
async def test_a_session_keeps_the_switch_it_opened_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session opened with the switch on, in Smart Approve mode.
    *Do*: Turn the switch off, then derive the Session's config again.
    *Assert*: The Session still decides through the app server.
    """
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from agere.core.config.patch import ReplaceOperationPatch

    # Prepare
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        context.derive(_settings()),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )

    # Do
    await context.config_orchestrator.apply_patch(
        [ReplaceOperationPatch(path="/smart_approve_in_app_server", value=False)],
        reason="test",
    )
    again = context.derive(adapter._settings)

    # Assert
    assert adapter._settings.smart_approve_in_app_server is True
    assert again.adapter_config.tool_policy is not None


@pytest.mark.asyncio
async def test_a_starters_brief_reaches_the_policy_as_delegated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session in Smart Approve mode, and a provider that allows a
        high-risk call the request authorizes highly.
    *Do*: Decide the call on a request the runtime marks delegated.
    *Assert*: The user is asked, as for any high-risk call only a brief asks for.
    """
    from agere_local_harness.agere import (
        ToolPolicyAskUser,
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )

    FakeUtilityCompletion(_HIGH_RISK_ASKED_FOR).install(monkeypatch)
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    policy = context.derive(_settings()).adapter_config.tool_policy
    assert policy is not None

    decision = await policy.decide(
        ToolPolicyCall(
            "session-1",
            "t1",
            "c1",
            "file_system.bash",
            {"command": "git push --force"},
            True,
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts("force-push the branch", (), delegated=True),
    )

    assert isinstance(decision, ToolPolicyAskUser)
    assert decision.reason.startswith(
        "A high-risk call that only another session's brief asks for"
    )


@pytest.mark.asyncio
async def test_the_classifier_is_charged_to_the_sessions_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A Session with a token budget, in Smart Approve mode.
    *Do*: Decide one call.
    *Assert*: The classifier's tokens count against the Session's budget.
    """
    from agere_local_harness.agere import (
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )

    FakeUtilityCompletion(_SAFE).install(monkeypatch)
    context = await _context(
        tmp_path, monkeypatch, process_services, switch=True, max_session_tokens=1000
    )
    assert context.agents is not None
    context.agents.switch_policy("smart-approve")
    policy = context.derive(_settings()).adapter_config.tool_policy
    assert policy is not None

    await policy.decide(
        ToolPolicyCall(
            "session-1", "t1", "c1", "file_system.bash", {"command": "ls"}, True
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts(None, ()),
    )

    budget = context.completion_budget.budget
    assert budget is not None
    assert budget._total_tokens == 15  # the fake provider's usage


@pytest.mark.asyncio
async def test_a_closing_session_drops_its_own_and_its_subagents_counters_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: Counters for a Session, its registered subagent, and another
        Session sharing the context (a ``/clear`` replacement, say).
    *Do*: Close the first Session's adapter.
    *Assert*: Its counters and its subagent's are gone; the other Session's stay.
    """
    from agere.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    # Prepare
    context = await _context(tmp_path, monkeypatch, process_services, switch=True)
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        context.derive(_settings()),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    adapter._child_states["child-1"] = cast(Any, object())
    sessions = context.smart_approve_sessions
    for session_id in (adapter.session_id, "child-1", "replacement"):
        sessions.state(session_id).streak = 2

    # Do
    adapter._close_smart_approve()

    # Assert
    assert sessions.existing(adapter.session_id) is None
    assert sessions.existing("child-1") is None
    replacement = sessions.existing("replacement")
    assert replacement is not None and replacement.streak == 2


async def _decide(derivation: Any) -> None:
    from agere_local_harness.agere import (
        ToolPolicyCall,
        ToolPolicyFacts,
        ToolPolicyRules,
    )

    policy = derivation.adapter_config.tool_policy
    assert policy is not None
    await policy.decide(
        ToolPolicyCall(
            "session-1", "t1", "c1", "file_system.bash", {"command": "ls"}, True
        ),
        ToolPolicyRules(None, (), (), (), ()),
        ToolPolicyFacts(None, ()),
    )


class _GraftDecidingSession(_RecordingSession):
    """Decides a call through a grafted ``tool_policy`` as soon as it lands."""

    def __init__(self) -> None:
        super().__init__()
        self.decided: asyncio.Task[None] | None = None

    def apply_adapter_config(self, adapter_config: object) -> None:
        super().apply_adapter_config(adapter_config)
        policy = cast(Any, adapter_config).tool_policy
        if policy is not None and self.decided is None:
            self.decided = asyncio.get_running_loop().create_task(self._decide(policy))

    async def reconfigure_subagents(self, adapter_config: object) -> None:
        # The switch's first await after the graft: hold it until the call is
        # decided, so the decision runs while the switch is still in flight.
        super_reconfigure = super().reconfigure_subagents(adapter_config)
        if self.decided is not None:
            await self.decided
        await super_reconfigure

    async def _decide(self, policy: Any) -> None:
        from agere_local_harness.agere import ToolPolicySettlement

        call = _call()
        await policy.decide(call, *_rules_and_facts())
        await policy.settled(call, ToolPolicySettlement("allowed", "policy", None))


def _call() -> Any:
    from agere_local_harness.agere import ToolPolicyCall

    return ToolPolicyCall(
        "session-1", "turn-1", "c1", "file_system.bash", {"command": "ls"}, True
    )


def _rules_and_facts() -> tuple[Any, Any]:
    from agere_local_harness.agere import ToolPolicyFacts, ToolPolicyRules

    return ToolPolicyRules(None, (), (), (), ()), ToolPolicyFacts(None, ())


async def _context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    *,
    switch: bool,
    max_session_tokens: int | None = None,
):
    from agere.core.config.patch import AddOperationPatch

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = runtime_module.HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(
            cwd=str(tmp_path),
            approval_policy="ask",
            max_session_tokens=max_session_tokens,
        )
    )
    await context.config_orchestrator.apply_patch(
        [
            AddOperationPatch(path="/smart_approve_available", value=True),
            AddOperationPatch(path="/smart_approve_in_app_server", value=switch),
        ],
        reason="test",
    )
    return context


def _settings():
    from agere.app_server._unified_harness_backend_adapter import UnifiedSessionSettings

    return UnifiedSessionSettings()


class _Telemetry:
    def __init__(self, sent: list[tuple[str, dict[str, Any]]]) -> None:
        self._sent = sent

    def send_telemetry_event(self, name: str, properties: dict[str, Any]) -> None:
        self._sent.append((name, properties))


def test_the_module_is_reached_only_through_its_contract() -> None:
    """*Prepare*: The approval contract and the Smart Approve module.
    *Do*: Read what each imports.
    *Assert*: The contract imports neither the module nor the gate; the module
        imports the contract, never the gate or the adapter.
    """
    root = Path(__file__).resolve().parents[3] / "agere" / "app_server"
    contract = (root / "approvals" / "policy.py").read_text()
    module = "\n".join(
        path.read_text() for path in (root / "smart_approve").glob("*.py")
    )

    assert "smart_approve" not in contract
    assert "approvals.gate" not in module
    assert "_unified_harness_backend_adapter" not in module
    assert "agere.app_server.approvals.policy" in module
