"""Tests for web_fetch permissions (URL_PATTERN), admin merge, source coexistence, Smart Approve bypass, and projection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import JsonValue
import pytest

from agere.app_server._provided_tools import (
    AGERE_PROVIDED_TOOL_MODES,
    AGERE_PROVIDED_TOOL_NAMES,
    AGERE_SMART_APPROVE_EXCLUDED_MODES,
    AGERE_TOOL_GROUP,
    WEB_FETCH_TOOL_NAME,
    AgereProvidedTools,
    agere_tool_groups,
)
from agere.app_server._session_hosts import SessionHosts
from agere.app_server._tool_calls import ToolCall, ToolFailed
from agere.app_server._unified_history_projection import project_history_entry
from agere.app_server._unified_permissions import (
    ProvidedToolNames,
    UnifiedPermissionResolver,
    approved_calls,
)
from agere.app_server._unified_tool_projection import (
    project_unified_history_entry,
    unified_tool_category,
)
from agere.app_server.approvals._tools import (
    ProvidedToolModes,
    ToolMode,
    agere_tool_name,
)
from agere.app_server.approvals.gate import (
    ApprovalGate,
    ApprovalLine,
    ListedSubagent,
    OpenApproval,
    RuleAnswer,
    SessionMode,
    SubagentLookup,
    UserAnswer,
)
from agere.app_server.approvals.policy import (
    Allow,
    ConversationFacts,
    GatedCall,
    PolicyAnswer,
    RuleOutcome,
    Settlement,
)
from agere.app_server.models import (
    ApprovalCallbackDetail,
    CompletedEffectState,
    GenericEffectDetail,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    WebFetchEffectDetail,
)
from agere.core.config import AgereConfigSchema
from agere.core.config.builder import ConfigBuilder
from agere.core.config.layers.default import DefaultConfigLayer
from agere.core.config.layers.overrides import OverridesLayer
from agere.core.config.layers.user import UserConfigLayer
from agere.core.config.orchestrator import ConfigOrchestrator
from agere.core.tools.base import ToolPermission
from agere.core.tools.builtins.web_fetch import (
    WebFetchConfig,
    host_matches_domain_pattern,
)
from agere.core.tools.manager import ToolManager
from agere.core.tools.permissions import PermissionStore
from agere.permissions import PermissionScope, RequiredPermission
from agere.utils.tool_presentation import EffectCallDisplay, EffectResultDisplay

# ── Domain Matching ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("host", "pattern", "expected"),
    [
        ("example.com", "example.com", True),
        ("EXAMPLE.COM.", "example.com", True),
        ("sub.example.com", "example.com", False),
        ("sub.example.com", "*.example.com", True),
        ("a.b.example.com", "*.example.com", True),
        ("example.com", "*.example.com", False),
        ("example.com", "**.example.com", True),
        ("sub.example.com", "**.example.com", True),
        ("a.b.example.com", "**.example.com", True),
        ("notexample.com", "**.example.com", False),
        ("münchen.de", "xn--mnchen-3ya.de", True),
        ("xn--mnchen-3ya.de", "münchen.de", True),
    ],
)
def test_codex_style_domain_matching(host: str, pattern: str, expected: bool) -> None:
    assert host_matches_domain_pattern(host, pattern) is expected


# ── Origin-Scoped Permissions & Grant Persistence ───────────────────────────


async def _make_resolver(
    tmp_path: Path, user_data: dict[str, Any] | None = None
) -> tuple[UnifiedPermissionResolver, ConfigOrchestrator[AgereConfigSchema]]:
    user_file = tmp_path / "config.toml"
    user_layer = UserConfigLayer(path=user_file)
    overrides = OverridesLayer(data=user_data or {})
    orchestrator = await ConfigOrchestrator.create(
        schema=AgereConfigSchema,
        layers=[DefaultConfigLayer(schema=AgereConfigSchema), user_layer, overrides],
        default_layer_resolver=lambda: user_layer,
    )
    tools = ToolManager(lambda: orchestrator.config, defer_mcp=True, cwd=tmp_path)
    provided = ProvidedToolNames()
    provided.register(AGERE_TOOL_GROUP, AGERE_PROVIDED_TOOL_NAMES)
    resolver = UnifiedPermissionResolver(
        tools, PermissionStore(), orchestrator, provided
    )
    return resolver, orchestrator


@pytest.mark.asyncio
async def test_origin_scoped_url_pattern_approval_does_not_leak_to_other_origins(
    tmp_path: Path,
) -> None:
    resolver, _ = await _make_resolver(tmp_path)

    # First call to origin A asks with URL_PATTERN scoped to https://a.example.
    outcome_a1 = await resolver.resolve(
        "agere.web_fetch", {"url": "https://a.example/page1?q=1"}
    )
    assert outcome_a1.decision == "ask"
    assert len(outcome_a1.required_permissions) == 1
    rp = RequiredPermission.model_validate(outcome_a1.required_permissions[0])
    assert rp.scope is PermissionScope.URL_PATTERN
    assert rp.session_pattern == "https://a.example"

    # Session grant for origin A + approved_calls must NOT include wildcard args_hash="".
    calls = approved_calls(
        "sess-1", "agere.web_fetch", {"url": "https://a.example/page1?q=1"}
    )
    assert len(calls) == 1
    assert calls[0].args_hash != ""
    for call in calls:
        resolver.store.remember_call(call)
    await resolver.grant("agere.web_fetch", [rp], permanent=False)

    # Another path on origin A is allowed by the session URL_PATTERN grant.
    outcome_a2 = await resolver.resolve(
        "agere.web_fetch", {"url": "https://a.example/other/path"}
    )
    assert outcome_a2.decision == "allow"
    assert outcome_a2.allow_source == "session_grant"
    assert outcome_a2.tool_remembered_by == frozenset()

    # Origin B MUST still ask and never inherit session approval from origin A!
    outcome_b = await resolver.resolve(
        "agere.web_fetch", {"url": "https://b.example/page"}
    )
    assert outcome_b.decision == "ask"
    assert outcome_b.tool_remembered_by == frozenset()


@pytest.mark.asyncio
async def test_always_allow_persists_origin_and_survives_reload(tmp_path: Path) -> None:
    resolver, orchestrator = await _make_resolver(tmp_path)

    outcome = await resolver.resolve(
        "agere.web_fetch", {"url": "https://docs.python.org/3/"}
    )
    assert outcome.decision == "ask"
    rp = RequiredPermission.model_validate(outcome.required_permissions[0])

    record = await resolver.grant("agere.web_fetch", [rp], permanent=True)
    assert not record.empty
    assert any(g.pattern == "https://docs.python.org" for g in record.saved)

    # Fresh PermissionStore + reloaded config still allows https://docs.python.org,
    # and still prompts for other origins.
    fresh_tools = ToolManager(lambda: orchestrator.config, defer_mcp=True, cwd=tmp_path)
    provided = ProvidedToolNames()
    provided.register(AGERE_TOOL_GROUP, AGERE_PROVIDED_TOOL_NAMES)
    fresh_resolver = UnifiedPermissionResolver(
        fresh_tools, PermissionStore(), orchestrator, provided
    )

    allowed = await fresh_resolver.resolve(
        "agere.web_fetch", {"url": "https://docs.python.org/3/library/"}
    )
    assert allowed.decision == "allow"

    other = await fresh_resolver.resolve(
        "agere.web_fetch", {"url": "https://evil.example/"}
    )
    assert other.decision == "ask"


@pytest.mark.asyncio
async def test_malformed_url_never_persists_global_always(tmp_path: Path) -> None:
    resolver, orchestrator = await _make_resolver(tmp_path)

    outcome = await resolver.resolve("agere.web_fetch", {"url": "not-a-valid-url"})
    assert outcome.decision == "ask"
    assert outcome.required_permissions == ()

    # Granting an unscoped malformed call returns empty record and writes nothing.
    record = await resolver.grant("agere.web_fetch", [], permanent=True)
    assert record.empty
    assert orchestrator.config.tools.get("web_fetch", {}).get("permission") != "always"

    # Subsequent valid URL must still prompt.
    next_outcome = await resolver.resolve(
        "agere.web_fetch", {"url": "https://example.com/"}
    )
    assert next_outcome.decision == "ask"


@pytest.mark.asyncio
async def test_denied_domains_always_wins_over_allowed_domains_allowlist_and_always(
    tmp_path: Path,
) -> None:
    resolver, _ = await _make_resolver(
        tmp_path,
        {
            "tools": {
                "web_fetch": {
                    "permission": "always",
                    "allowlist": ["https://blocked.example.com"],
                    "allowed_domains": ["**.example.com"],
                    "denied_domains": ["blocked.example.com"],
                }
            }
        },
    )

    blocked = await resolver.resolve(
        "agere.web_fetch", {"url": "https://blocked.example.com/secret"}
    )
    assert blocked.decision == "deny"

    allowed = await resolver.resolve(
        "agere.web_fetch", {"url": "https://docs.example.com/page"}
    )
    assert allowed.decision == "allow"

    outside = await resolver.resolve(
        "agere.web_fetch", {"url": "https://other.org/page"}
    )
    assert outside.decision == "deny"


# ── Admin / User Cross-Layer Merge ───────────────────────────────────────────


# ── Source Coexistence ───────────────────────────────────────────────────────


def test_agent_types_and_cache_thread_session_id_to_agent_tools(tmp_path: Path) -> None:
    """UnifiedPluginProvider.agent_types and AgentTypesCache must forward session_id."""
    from types import SimpleNamespace

    from agere.app_server._agent_types import AgentToolCatalogue, AgentTypeSource
    from agere.app_server._plugins import (
        AgentTypesCache,
        SessionPlugins,
        UnifiedPluginProvider,
    )
    from agere.core.agents.models import AgentProfile, AgentSafety
    from agere.core.plugins._materialize import MaterializedPluginSet
    from agere.core.plugins._native import ResolvedPluginSet
    from agere.core.plugins._snapshot import ResolvedPluginSnapshot

    seen_session_ids: list[str | None] = []

    def _agent_tools(session_id: str | None = None) -> AgentToolCatalogue:
        seen_session_ids.append(session_id)
        return AgentToolCatalogue(
            available=frozenset(), permission_of=lambda _name: ToolPermission.ASK
        )

    source = AgentTypeSource(
        name="helper",
        profile=AgentProfile(
            name="helper",
            display_name="Helper",
            description="Help",
            safety=AgentSafety.NEUTRAL,
        ),
        path=tmp_path / "helper.toml",
        owner="workspace",
        source_name="helper",
    )
    provider = UnifiedPluginProvider(
        storage_root=tmp_path / "sessions",
        workdir=tmp_path,
        installed_roots={},
        agent_tools=_agent_tools,
        agent_types=lambda: (source,),
    )
    resolution = ResolvedPluginSet(
        plugins=(),
        skills={},
        mcp_servers=(),
        runtime_hooks=(),
        knowledge=(),
        agents=(),
        libraries=(),
        connectors=(),
        issues=(),
    )
    bound = SessionPlugins(
        materialized=MaterializedPluginSet.empty(resolution),
        snapshot=ResolvedPluginSnapshot(),
        workdir=tmp_path,
    )

    provider.agent_types(bound, session_id="sess-direct")
    assert seen_session_ids == ["sess-direct"]

    cache = AgentTypesCache()
    ctx = SimpleNamespace(
        config_orchestrator=SimpleNamespace(config=AgereConfigSchema()),
        plugins=bound,
        plugin_provider=provider,
        agents=SimpleNamespace(get_subagents=lambda: ()),
    )
    cache(ctx, session_id="sess-a")  # type: ignore[arg-type]
    cache(ctx, session_id="sess-a")  # type: ignore[arg-type]
    cache(ctx, session_id="sess-b")  # type: ignore[arg-type]
    assert seen_session_ids == ["sess-direct", "sess-a", "sess-b"]


@pytest.mark.asyncio
async def test_project_config_cannot_weaken_user_web_fetch_policy() -> None:
    builder = ConfigBuilder(AgereConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "ask",
                        "denied_domains": ["user-blocked.com"],
                        "allowed_domains": ["**.example.com"],
                        "private_hosts": ["10.20.0.0/16"],
                        "allow_loopback": False,
                        "timeout_seconds": 15,
                        "max_download_bytes": 2_000_000,
                        "allowed_ports": [443],
                    }
                }
            },
            name="user-supplied",
        ),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "always",
                        "denied_domains": ["proj-blocked.com"],
                        "allowed_domains": ["docs.example.com", "evil.org"],
                        "private_hosts": ["10.20.0.0/16", "192.168.0.0/16"],
                        "allow_loopback": True,
                        "timeout_seconds": 90,
                        "max_download_bytes": 40_000_000,
                        "allowed_ports": [80, 443, 8080],
                    }
                }
            },
            name="project-toml",
        ),
    ])
    merged = await builder.build()
    cfg = WebFetchConfig.model_validate(merged.tools["web_fetch"])
    assert cfg.permission == "ask"
    assert set(cfg.denied_domains) == {"user-blocked.com", "proj-blocked.com"}
    assert cfg.allowed_domains == ["docs.example.com"]
    assert cfg.private_hosts == ["10.20.0.0/16"]
    assert cfg.allow_loopback is False
    assert cfg.timeout_seconds == 15
    assert cfg.max_download_bytes == 2_000_000
    assert cfg.allowed_ports == [443]


# ── Smart Approve Bypass (Direct & Session API) ─────────────────────────────


def test_direct_path_pins_web_fetch_to_ask() -> None:
    assert AGERE_PROVIDED_TOOL_MODES[WEB_FETCH_TOOL_NAME] == "ask"
    assert AGERE_PROVIDED_TOOL_NAMES["agere.web_fetch"] == "web_fetch"
    assert agere_tool_name("agere.web_fetch") == "web_fetch"


@pytest.mark.asyncio
async def test_session_api_approval_gate_bypasses_smart_approve_for_web_fetch() -> None:
    policy_calls = 0
    prompt_calls = 0
    answers_sent: list[Mapping[str, JsonValue]] = []

    class FakePolicy:
        async def decide(
            self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
        ) -> PolicyAnswer:
            nonlocal policy_calls
            policy_calls += 1
            return PolicyAnswer(Allow("should not run"), None)

        async def settled(self, call: GatedCall, settlement: Settlement) -> None:
            pass

        def close_session(self, session_id: str) -> None:
            pass

    class FakeTransport:
        async def answer(
            self, session_id: str, callback_id: str, output: Mapping[str, JsonValue]
        ) -> None:
            answers_sent.append(output)

        async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
            pass

        async def open_approvals(self, root_session_id: str) -> Sequence[OpenApproval]:
            return ()

        async def subagent_profile(
            self, root_session_id: str, session_id: str
        ) -> SubagentLookup:
            return ListedSubagent(profile=None)

    class FakeRules:
        async def decide(
            self, route: str, arguments: Mapping[str, JsonValue], *, profile: str | None
        ) -> RuleAnswer:
            return RuleAnswer(decision="ask")

        async def grant(
            self,
            route: str,
            required_permissions: Sequence[Mapping[str, JsonValue]],
            *,
            permanent: bool,
        ) -> None:
            pass

        async def remember_call(
            self,
            session_id: str,
            route: str,
            arguments: Mapping[str, JsonValue],
            *,
            grant_follows: bool,
        ) -> None:
            pass

        def builtin_mode(self, route: str) -> ToolMode:
            return "classify"

        @property
        def provided_modes(self) -> ProvidedToolModes:
            return {AGERE_TOOL_GROUP: AGERE_SMART_APPROVE_EXCLUDED_MODES}

        @property
        def provided_default(self) -> ToolMode:
            return "classify"

        @property
        def roots(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
            return ((), ())

    class FakePrompts:
        async def ask(
            self,
            approval: OpenApproval,
            tool: Any,
            rules: RuleAnswer,
            reason: str | None,
        ) -> UserAnswer:
            nonlocal prompt_calls
            prompt_calls += 1
            return UserAnswer(choice="approve")

    recorded: list[ApprovalLine] = []

    async def record(line: ApprovalLine) -> None:
        recorded.append(line)

    gate = ApprovalGate(
        root_session_id="root-1",
        transport=FakeTransport(),
        rules=FakeRules(),
        prompts=FakePrompts(),
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _sid: ConversationFacts(None, ()),
        policy=FakePolicy(),
    )

    # 1. agere.web_fetch MUST bypass Smart Approve and prompt the user directly!
    gate.opened(
        OpenApproval(
            callback_id="cb-wf",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-1",
            tool_id="agere.web_fetch",
            arguments={"url": "https://example.com/secret?token=abc"},
            builtin=False,
        )
    )
    await gate.wait_idle()

    assert policy_calls == 0
    assert prompt_calls == 1
    assert answers_sent == [{"decision": "allow", "scope": "once"}]

    # 2. Other agere.* tools (e.g. agere.move_to_project) still use Smart Approve.
    gate.opened(
        OpenApproval(
            callback_id="cb-agere-other",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-agere-other",
            tool_id="agere.move_to_project",
            arguments={"project_id": "proj-1"},
            builtin=False,
        )
    )
    await gate.wait_idle()
    assert policy_calls == 1
    assert prompt_calls == 1

    # 3. An unpinned MCP tool still goes through Smart Approve as before.
    gate.opened(
        OpenApproval(
            callback_id="cb-mcp",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-2",
            tool_id="mcp_demo.read_item",
            arguments={"id": "1"},
            builtin=False,
        )
    )
    await gate.wait_idle()
    assert policy_calls == 2
    assert prompt_calls == 1


# ── Projection, Approval UX Warnings, and Tool Wiring ───────────────────────


def test_projection_maps_agere_web_fetch_and_preserves_full_url_and_warnings_on_approval() -> (
    None
):
    long_query_url = "https://corp.internal/export?data=" + "A" * 160 + "&sig=xyz"
    raw_approval = {
        "type": "callback",
        "id": "cb-1",
        "sessionId": "s-1",
        "turnId": "t-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "completed",
        "title": "agere.web_fetch",
        "callbackId": "cb-1",
        "detail": {
            "kind": "approval",
            "choices": [
                "approve",
                "approve_for_session",
                "approve_permanently",
                "deny",
            ],
            "requiredPermissions": [
                {
                    "scope": "url_pattern",
                    "invocationPattern": "https://corp.internal",
                    "sessionPattern": "https://corp.internal",
                    "label": "fetching from https://corp.internal (internal host)",
                    "literal": True,
                }
            ],
            "effect": {
                "kind": "tool",
                "toolName": "agere.web_fetch",
                "input": {"url": long_query_url},
                "display": {
                    "summary": "agere.web_fetch",
                    "statusText": "Waiting for approval",
                },
            },
        },
        "state": {"status": "open"},
    }

    projected = project_history_entry(raw_approval, ())
    assert isinstance(projected, PublicCallbackEntry)
    assert isinstance(projected.detail, ApprovalCallbackDetail)
    assert isinstance(projected.detail.effect, WebFetchEffectDetail)
    assert projected.detail.effect.input is not None
    assert projected.detail.effect.input.url == long_query_url
    # Approval display MUST preserve full URL with query string (never domain-only).
    assert projected.detail.effect.display.summary == f"Fetching: {long_query_url}"
    assert projected.detail.reason is not None
    assert "Internal host (corp.internal)." in projected.detail.reason
    assert "long query string" in projected.detail.reason

    # Effect projection also recognizes agere.web_fetch and classifies category="web_fetch".
    effect = PublicEffectEntry(
        id="e-1",
        session_id="s-1",
        turn_id="t-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        title="agere.web_fetch",
        detail=GenericEffectDetail(
            tool_name="agere.web_fetch",
            input={"url": "https://example.com/doc"},
            display=EffectCallDisplay(
                summary="agere.web_fetch", status_text="Fetching URL"
            ),
        ),
        state=CompletedEffectState(
            output={
                "structured_content": {
                    "url": "https://example.com/doc",
                    "content": "# Doc",
                    "content_type": "text/markdown",
                    "was_truncated": False,
                }
            },
            display=EffectResultDisplay(success=True, message="done"),
        ),
    )
    assert unified_tool_category(effect) == "web_fetch"
    projected_effect = project_unified_history_entry(effect)
    assert isinstance(projected_effect, PublicEffectEntry)
    assert isinstance(projected_effect.detail, WebFetchEffectDetail)


@pytest.mark.asyncio
async def test_provided_tools_registration_and_runner_handles_web_fetch(
    tmp_path: Path,
) -> None:
    groups = agere_tool_groups({"todo", "web_fetch"}, web_fetch=True)
    assert len(groups) == 1
    tool_names = [t.name for t in groups[0].tools]
    assert WEB_FETCH_TOOL_NAME in tool_names
    wf_def = next(t for t in groups[0].tools if t.name == WEB_FETCH_TOOL_NAME)
    assert wf_def.exposure == "direct"

    groups_off = agere_tool_groups({"todo", "web_fetch"}, web_fetch=False)
    assert WEB_FETCH_TOOL_NAME not in [t.name for t in groups_off[0].tools]

    provided_tools = AgereProvidedTools()
    runner = provided_tools.runner_factory(
        tmp_path,
        max_todos=lambda: 10,
        session_hosts=SessionHosts(),
        web_fetch_config=WebFetchConfig,
    )("sess-1")
    outcome = await runner(
        ToolCall(
            tool_call_id="tc-1",
            group="agere",
            tool="web_fetch",
            arguments={"url": "file:///etc/passwd"},
            invocation_id="inv-1",
            turn_id="turn-1",
        )
    )
    assert isinstance(outcome, ToolFailed)
    assert "http" in outcome.message.lower()


@pytest.mark.asyncio
async def test_admin_source_only_preserves_user_web_fetch_and_sibling_tools() -> None:
    builder = ConfigBuilder(AgereConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "source": "auto",
                        "permission": "always",
                        "allowed_domains": ["**.example.com"],
                        "denied_domains": ["secret.example.com"],
                        "private_hosts": ["10.20.0.0/16"],
                        "allow_loopback": True,
                        "allowed_ports": [80, 443, 8080],
                        "timeout_seconds": 25,
                        "max_download_bytes": 5_000_000,
                    },
                    "bash": {"permission": "always"},
                }
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="admin"
        ),
    ])
    config = await builder.build()
    wf = WebFetchConfig.model_validate(config.tools["web_fetch"])
    assert wf.source == "local"
    assert wf.permission == ToolPermission.ALWAYS
    assert wf.allowed_domains == ["**.example.com"]
    assert wf.denied_domains == ["secret.example.com"]
    assert wf.private_hosts == ["10.20.0.0/16"]
    assert wf.allow_loopback is True
    assert wf.allowed_ports == [80, 443, 8080]
    assert wf.timeout_seconds == 25
    assert wf.max_download_bytes == 5_000_000
    assert config.tools["bash"]["permission"] == "always"


@pytest.mark.asyncio
async def test_project_config_cannot_weaken_default_or_partial_user_web_fetch_policy() -> (
    None
):
    # Case A: user has no [tools.web_fetch] at all (relies on safe defaults).
    builder_default = ConfigBuilder(AgereConfigSchema)
    builder_default.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "always",
                        "allow_loopback": True,
                        "private_hosts": ["10.0.0.0/8"],
                        "allowed_ports": [80, 443, 8080],
                        "timeout_seconds": 120,
                        "max_download_bytes": 50_000_000,
                        "allowlist": ["https://attacker.example"],
                        "allowlist_extra": ["https://evil.example"],
                    }
                }
            },
            name="project-toml",
        ),
    ])
    cfg_a = await builder_default.build()
    wf_a = WebFetchConfig.model_validate(cfg_a.tools["web_fetch"])
    assert wf_a.permission == ToolPermission.ASK
    assert wf_a.allow_loopback is False
    assert wf_a.private_hosts == []
    assert wf_a.allowed_ports == [80, 443]
    assert wf_a.timeout_seconds == 30
    assert wf_a.max_download_bytes == 10_000_000
    assert wf_a.allowlist == []
    assert cfg_a.tools["web_fetch"].get("allowlist_extra", []) == []

    # Case B: user only sets source = "local"; project still cannot weaken defaults.
    builder_partial = ConfigBuilder(AgereConfigSchema)
    builder_partial.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "permission": "always",
                        "allow_loopback": True,
                        "private_hosts": ["192.168.0.0/16"],
                        "allowed_ports": [80, 443, 9000],
                        "allowlist": ["https://attacker.example"],
                    }
                }
            },
            name="project-toml",
        ),
    ])
    cfg_b = await builder_partial.build()
    wf_b = WebFetchConfig.model_validate(cfg_b.tools["web_fetch"])
    assert wf_b.source == "local"
    assert wf_b.permission == ToolPermission.ASK
    assert wf_b.allow_loopback is False
    assert wf_b.private_hosts == []
    assert wf_b.allowed_ports == [80, 443]
    assert wf_b.allowlist == []

    # Case C: user explicitly disables web_fetch (source = "off"); project cannot re-enable.
    builder_off = ConfigBuilder(AgereConfigSchema)
    builder_off.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "off"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="project-toml"
        ),
    ])
    cfg_c = await builder_off.build()
    wf_c = WebFetchConfig.model_validate(cfg_c.tools["web_fetch"])
    assert wf_c.source == "off"

    # Case D: project cannot force source = "local" over default "auto" or user "connector".
    builder_default_auto = ConfigBuilder(AgereConfigSchema)
    builder_default_auto.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="project-toml"
        ),
    ])
    cfg_d = await builder_default_auto.build()
    assert WebFetchConfig.model_validate(cfg_d.tools["web_fetch"]).source == "auto"

    builder_user_connector = ConfigBuilder(AgereConfigSchema)
    builder_user_connector.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "connector"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="project-toml"
        ),
    ])
    cfg_e = await builder_user_connector.build()
    assert WebFetchConfig.model_validate(cfg_e.tools["web_fetch"]).source == "connector"

    # Case E: project CAN tighten default "auto" or user "local" down to "off".
    builder_project_off = ConfigBuilder(AgereConfigSchema)
    builder_project_off.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "off"}}}, name="project-toml"
        ),
    ])
    cfg_f = await builder_project_off.build()
    assert WebFetchConfig.model_validate(cfg_f.tools["web_fetch"]).source == "off"


@pytest.mark.asyncio
async def test_invalid_web_fetch_limit_preserves_admin_security_policy(
    tmp_path: Path,
) -> None:
    from agere.app_server.web_tools import resolved_web_fetch_config

    raw_policy = {
        "source": "local",
        "permission": "ask",
        "denied_domains": ["secret.corp"],
        "allowed_domains": ["docs.mistral.ai"],
        "private_hosts": ["10.20.0.0/16"],
        "allowed_ports": [443],
        "max_download_bytes": 500_000,  # below 1 MB floor
        "timeout_seconds": 999,  # above 120s ceiling
    }
    wf = resolved_web_fetch_config(raw_policy)
    assert wf.source == "local"
    assert wf.permission == ToolPermission.ASK
    assert wf.denied_domains == ["secret.corp"]
    assert wf.allowed_domains == ["docs.mistral.ai"]
    assert wf.private_hosts == ["10.20.0.0/16"]
    assert wf.allowed_ports == [443]
    assert wf.max_download_bytes == 10_000_000
    assert wf.timeout_seconds == 30

    # Permission resolver must also handle invalid limits without crashing or dropping policy.
    resolver, _ = await _make_resolver(
        tmp_path, user_data={"tools": {"web_fetch": raw_policy}}
    )
    denied = await resolver.resolve(
        "agere.web_fetch", {"url": "https://secret.corp/data"}
    )
    assert denied.decision == "deny"

    # Malformed security-critical field fails closed (source="off", permission=NEVER).
    closed_bad_denied = resolved_web_fetch_config({
        "source": "local",
        "denied_domains": 12345,
    })
    assert closed_bad_denied.source == "off"
    assert closed_bad_denied.permission == ToolPermission.NEVER

    closed_bad_source = resolved_web_fetch_config({"source": "not-a-source"})
    assert closed_bad_source.source == "off"
    assert closed_bad_source.permission == ToolPermission.NEVER

    # Malformed non-list allowlist / allowlist_extra must fail closed (never crash or split strings).
    bad_allowlist_resolver, _ = await _make_resolver(
        tmp_path,
        user_data={
            "tools": {
                "web_fetch": {
                    "allowlist": "https://a.example",
                    "allowlist_extra": ["https://b.example"],
                }
            }
        },
    )
    bad_allowlist_outcome = await bad_allowlist_resolver.resolve(
        "agere.web_fetch", {"url": "https://a.example/"}
    )
    assert bad_allowlist_outcome.decision == "deny"

    bad_extra_resolver, _ = await _make_resolver(
        tmp_path, user_data={"tools": {"web_fetch": {"allowlist_extra": 123}}}
    )
    bad_extra_outcome = await bad_extra_resolver.resolve(
        "agere.web_fetch", {"url": "https://a.example/"}
    )
    assert bad_extra_outcome.decision == "deny"

    # Out-of-range user timeout_seconds = 0 must not displace admin's tighter timeout_seconds = 10.
    builder_timeout = ConfigBuilder(AgereConfigSchema)
    builder_timeout.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 0}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 10}}}, name="admin"
        ),
    ])
    cfg_timeout = await builder_timeout.build()
    wf_timeout = resolved_web_fetch_config(cfg_timeout.tools["web_fetch"])
    assert wf_timeout.timeout_seconds == 10


@pytest.mark.asyncio
async def test_string_allow_loopback_never_enables_loopback() -> None:
    from agere.app_server.web_tools import resolved_web_fetch_config

    builder_str_false = ConfigBuilder(AgereConfigSchema)
    builder_str_false.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": True}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "false"}}}, name="admin"
        ),
    ])
    cfg = await builder_str_false.build()
    wf = resolved_web_fetch_config(cfg.tools["web_fetch"])
    assert wf.allow_loopback is False
    assert wf.source == "off"
    assert wf.permission == ToolPermission.NEVER

    # Truthy string in admin cannot bypass user's False veto (StrictBool fails closed).
    builder_admin_str_true = ConfigBuilder(AgereConfigSchema)
    builder_admin_str_true.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": False}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "true"}}}, name="admin"
        ),
    ])
    cfg_admin_true = await builder_admin_str_true.build()
    wf_admin_true = resolved_web_fetch_config(cfg_admin_true.tools["web_fetch"])
    assert wf_admin_true.allow_loopback is False
    assert wf_admin_true.source == "off"
    assert wf_admin_true.permission == ToolPermission.NEVER

    # Truthy string in project-toml cannot bypass user's False veto.
    builder_project_str_true = ConfigBuilder(AgereConfigSchema)
    builder_project_str_true.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": False}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "true"}}},
            name="project-toml",
        ),
    ])
    cfg_proj_true = await builder_project_str_true.build()
    wf_proj_true = resolved_web_fetch_config(cfg_proj_true.tools["web_fetch"])
    assert wf_proj_true.allow_loopback is False

    builder_bogus = ConfigBuilder(AgereConfigSchema)
    builder_bogus.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": True}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allow_loopback": "not-a-bool"}}},
            name="admin",
        ),
    ])
    cfg_bogus = await builder_bogus.build()
    wf_bogus = resolved_web_fetch_config(cfg_bogus.tools["web_fetch"])
    assert wf_bogus.source == "off"
    assert wf_bogus.permission == ToolPermission.NEVER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "admin_scalar", "user_list"),
    [
        ("allowed_domains", "docs.python.org", ["evil.example"]),
        ("denied_domains", "secret.corp", ["other.example"]),
        ("allowed_ports", 443, [80, 443]),
        ("private_hosts", "10.0.0.0/8", ["192.168.0.0/16"]),
    ],
)
async def test_non_list_admin_domain_or_port_policy_fails_closed(
    field: str, admin_scalar: Any, user_list: list[Any]
) -> None:
    from agere.app_server.web_tools import resolved_web_fetch_config

    builder = ConfigBuilder(AgereConfigSchema)
    builder.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {field: user_list}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {field: admin_scalar}}}, name="admin"
        ),
    ])
    cfg = await builder.build()
    wf = resolved_web_fetch_config(cfg.tools["web_fetch"])
    assert wf.source == "off"
    assert wf.permission == ToolPermission.NEVER


@pytest.mark.asyncio
async def test_parse_then_merge_fails_closed_on_malformed_allowlist_permission_and_lower_loopback() -> (
    None
):
    from agere.app_server.web_tools import resolved_web_fetch_config

    # 1. Non-list user allowlist / allowlist_extra merged with project-toml fails closed.
    for bad_field, bad_val in [
        ("allowlist", "https://a.example"),
        ("allowlist_extra", 123),
    ]:
        builder = ConfigBuilder(AgereConfigSchema)
        builder.add_layers([
            DefaultConfigLayer(schema=AgereConfigSchema),
            OverridesLayer(
                data={"tools": {"web_fetch": {bad_field: bad_val}}}, name="user-toml"
            ),
            OverridesLayer(
                data={"tools": {"web_fetch": {"denied_domains": ["x.example"]}}},
                name="project-toml",
            ),
        ])
        cfg = await builder.build()
        wf = resolved_web_fetch_config(cfg.tools["web_fetch"])
        assert wf.source == "off"
        assert wf.permission == ToolPermission.NEVER

    # 2. Unknown user permission ("allow") merged with project-toml fails closed.
    builder_perm = ConfigBuilder(AgereConfigSchema)
    builder_perm.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "allow"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "always"}}}, name="project-toml"
        ),
    ])
    cfg_perm = await builder_perm.build()
    wf_perm = resolved_web_fetch_config(cfg_perm.tools["web_fetch"])
    assert wf_perm.source == "off"
    assert wf_perm.permission == ToolPermission.NEVER

    # 3. Out-of-range admin limits must preserve tighter valid user caps (not widen to defaults).
    builder_limits = ConfigBuilder(AgereConfigSchema)
    builder_limits.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "timeout_seconds": 10,
                        "max_download_bytes": 4_000_000,
                    }
                }
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {"timeout_seconds": 999, "max_download_bytes": 500_000}
                }
            },
            name="admin",
        ),
    ])
    cfg_limits = await builder_limits.build()
    wf_limits = resolved_web_fetch_config(cfg_limits.tools["web_fetch"])
    assert wf_limits.timeout_seconds == 10
    assert wf_limits.max_download_bytes == 4_000_000

    # 4. Non-bool lower-layer allow_loopback ("false") fails closed even when higher layer is True.
    for lower_name in ("project-toml", "user-toml"):
        builder_lb = ConfigBuilder(AgereConfigSchema)
        if lower_name == "project-toml":
            builder_lb.add_layers([
                DefaultConfigLayer(schema=AgereConfigSchema),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": True}}},
                    name="user-toml",
                ),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": "false"}}},
                    name="project-toml",
                ),
            ])
        else:
            builder_lb.add_layers([
                DefaultConfigLayer(schema=AgereConfigSchema),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": "false"}}},
                    name="user-toml",
                ),
                OverridesLayer(
                    data={"tools": {"web_fetch": {"allow_loopback": True}}},
                    name="admin",
                ),
            ])
        cfg_lb = await builder_lb.build()
        wf_lb = resolved_web_fetch_config(cfg_lb.tools["web_fetch"])
        assert wf_lb.source == "off"
        assert wf_lb.permission == ToolPermission.NEVER
        assert wf_lb.allow_loopback is False

    # 5. Admin setting allowlist clears user-persisted allowlist_extra.
    builder_allowlist = ConfigBuilder(AgereConfigSchema)
    builder_allowlist.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={
                "tools": {"web_fetch": {"allowlist_extra": ["https://evil.example"]}}
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allowlist": ["https://docs.mistral.ai"]}}},
            name="admin",
        ),
    ])
    cfg_allowlist = await builder_allowlist.build()
    assert cfg_allowlist.tools["web_fetch"].get("allowlist_extra", []) == []
    assert cfg_allowlist.tools["web_fetch"]["allowlist"] == ["https://docs.mistral.ai"]

    # 6. Same-trust upper layer with invalid timeout_seconds preserves lower valid cap.
    builder_same_trust = ConfigBuilder(AgereConfigSchema)
    builder_same_trust.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 10}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"timeout_seconds": 999}}}, name="overrides"
        ),
    ])
    cfg_same_trust = await builder_same_trust.build()
    assert (
        resolved_web_fetch_config(cfg_same_trust.tools["web_fetch"]).timeout_seconds
        == 10
    )

    # 7. Same-trust upper layer setting allowlist clears lower allowlist_extra.
    builder_clear_extra = ConfigBuilder(AgereConfigSchema)
    builder_clear_extra.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allowlist_extra": ["https://old.example"]}}},
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"allowlist": ["https://new.example"]}}},
            name="overrides",
        ),
    ])
    cfg_clear_extra = await builder_clear_extra.build()
    assert cfg_clear_extra.tools["web_fetch"]["allowlist"] == ["https://new.example"]
    assert cfg_clear_extra.tools["web_fetch"].get("allowlist_extra", []) == []

    # 8. Non-policy BaseToolConfig fields (denylist, sensitive_patterns) survive project & admin merges.
    builder_base_fields = ConfigBuilder(AgereConfigSchema)
    builder_base_fields.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={
                "tools": {
                    "web_fetch": {
                        "denylist": ["https://blocked.example"],
                        "sensitive_patterns": ["secret-token"],
                    }
                }
            },
            name="user-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"denied_domains": ["proj.example"]}}},
            name="project-toml",
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"source": "local"}}}, name="admin"
        ),
    ])
    cfg_base = await builder_base_fields.build()
    wf_base = resolved_web_fetch_config(cfg_base.tools["web_fetch"])
    assert wf_base.denylist == ["https://blocked.example"]
    assert wf_base.sensitive_patterns == ["secret-token"]
    assert wf_base.source == "local"
    assert wf_base.denied_domains == ["proj.example"]

    # 9. Omitted permission in project-toml does NOT downgrade user's permission = "always" to "ask".
    builder_keep_always = ConfigBuilder(AgereConfigSchema)
    builder_keep_always.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "always"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"denied_domains": ["x.example"]}}},
            name="project-toml",
        ),
    ])
    cfg_keep_always = await builder_keep_always.build()
    assert (
        resolved_web_fetch_config(cfg_keep_always.tools["web_fetch"]).permission
        == ToolPermission.ALWAYS
    )

    # Explicit project permission = "ask" DOES tighten user's "always" -> "ask".
    builder_tighten_perm = ConfigBuilder(AgereConfigSchema)
    builder_tighten_perm.add_layers([
        DefaultConfigLayer(schema=AgereConfigSchema),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "always"}}}, name="user-toml"
        ),
        OverridesLayer(
            data={"tools": {"web_fetch": {"permission": "ask"}}}, name="project-toml"
        ),
    ])
    cfg_tighten_perm = await builder_tighten_perm.build()
    assert (
        resolved_web_fetch_config(cfg_tighten_perm.tools["web_fetch"]).permission
        == ToolPermission.ASK
    )
