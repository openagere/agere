"""ACP children: the host's side of an externally executed child Session.

An ACP child is a child Session of the main Session whose model steps are
driven by an approved external adapter instead of a model: Agere explores and
verifies the context, asks the user when the material leaves the machine, runs
the adapter as a child Session, and takes the result back once.
"""

from __future__ import annotations

from agere.app_server._acp_children._brief import (
    BriefDraft,
    BriefRefused,
    EvidenceRef,
    FactDraft,
    Purpose,
    VerifiedBrief,
    VerifiedFact,
    allowed_followup_paths,
    verify_brief,
)
from agere.app_server._acp_children._child_run import (
    ChildToolResult,
    ChildTurnApi,
    ChildTurnResult,
    SessionApiChildTurn,
    SessionApiRequest,
    run_acp_child,
)
from agere.app_server._acp_children._dispatch import (
    AcpDispatch,
    AskUser,
    DispatchOutcome,
    DispatchResult,
    StartChild,
)
from agere.app_server._acp_children._evidence import (
    READ_TOOLS,
    TurnEvidence,
    collect_evidence,
)
from agere.app_server._acp_children._handoff import (
    REVIEW_ROUNDS,
    ChildResult,
    Handoff,
    HandoffDecision,
    HandoffRefused,
    ParentIntent,
    ResultLedger,
    ReviewRound,
    review_decision,
    take_result,
)
from agere.app_server._acp_children._mcp_binding import (
    McpBinding,
    McpEndpoint,
    McpRefused,
    NativeCall,
    child_turn_call,
)
from agere.app_server._acp_children._mcp_catalog import (
    PLAN_ALLOWED_TOOLS,
    CatalogExclusion,
    McpCatalog,
    McpCatalogError,
    McpToolSpec,
    build_catalog,
    mcp_name_of,
    native_name_of,
)
from agere.app_server._acp_children._share import (
    BriefFingerprint,
    ShareDecision,
    ShareGrant,
    share_decision,
    still_current,
    text_digest,
)

__all__ = [
    "PLAN_ALLOWED_TOOLS",
    "READ_TOOLS",
    "REVIEW_ROUNDS",
    "AcpDispatch",
    "AskUser",
    "BriefDraft",
    "BriefFingerprint",
    "BriefRefused",
    "CatalogExclusion",
    "ChildResult",
    "ChildToolResult",
    "ChildTurnApi",
    "ChildTurnResult",
    "DispatchOutcome",
    "DispatchResult",
    "EvidenceRef",
    "FactDraft",
    "Handoff",
    "HandoffDecision",
    "HandoffRefused",
    "McpBinding",
    "McpCatalog",
    "McpCatalogError",
    "McpEndpoint",
    "McpRefused",
    "McpToolSpec",
    "NativeCall",
    "ParentIntent",
    "Purpose",
    "ResultLedger",
    "ReviewRound",
    "SessionApiChildTurn",
    "SessionApiRequest",
    "ShareDecision",
    "ShareGrant",
    "StartChild",
    "TurnEvidence",
    "VerifiedBrief",
    "VerifiedFact",
    "allowed_followup_paths",
    "build_catalog",
    "child_turn_call",
    "collect_evidence",
    "mcp_name_of",
    "native_name_of",
    "review_decision",
    "run_acp_child",
    "share_decision",
    "still_current",
    "take_result",
    "text_digest",
    "verify_brief",
]
