"""ACP children: the host's side of an externally executed child Session.

An ACP child is a child Session of the main Session whose model steps are
driven by an approved external adapter running directly against the workspace
in read-only mode under host-enforced permission guardrails, with live native
rendering in both the main session and the child session.
"""

from __future__ import annotations

from agere.app_server._acp_children._acp_client import (
    AcpClientError,
    AcpLaunch,
    AcpResult,
    AcpUpdate,
    OnPermission,
    OnStatus,
    OnUpdate,
    PermissionRequest,
    public_update,
    run_prompt,
)
from agere.app_server._acp_children._child_run import (
    ChildToolResult,
    ChildTurnApi,
    ChildTurnResult,
    SessionApiChildTurn,
    SessionApiRequest,
    run_acp_child,
)
from agere.app_server._acp_children._coordinator import (
    ChildTarget,
    DirectDelegation,
    run_direct_child,
)
from agere.app_server._acp_children._handoff import (
    REVIEW_ROUNDS,
    HandoffFingerprint,
    PlanHandoff,
    ReviewRound,
    capture_workspace_baseline,
    changed_workspace_paths,
    review_decision,
)
from agere.app_server._acp_children._progress import (
    ChildActivityFeed,
    PublishActivity,
    PublishProgress,
    TurnProgress,
)
from agere.app_server._acp_children._reporter import (
    AcpEffectHost,
    AcpRunEffectReporter,
    dump_acp_activity,
    filter_persisted_acp_activity,
    merge_child_activity,
    restore_acp_activity,
)
from agere.app_server._acp_children._review import REVIEW_FORMAT, ReviewRequest
from agere.app_server._acp_children._workflow import (
    AcpRunReporter,
    PlanningTurn,
    resolve_runner_status,
    runner_for,
)

__all__ = [
    "REVIEW_FORMAT",
    "REVIEW_ROUNDS",
    "AcpClientError",
    "AcpEffectHost",
    "AcpLaunch",
    "AcpResult",
    "AcpRunEffectReporter",
    "AcpRunReporter",
    "AcpUpdate",
    "ChildActivityFeed",
    "ChildTarget",
    "ChildToolResult",
    "ChildTurnApi",
    "ChildTurnResult",
    "DirectDelegation",
    "HandoffFingerprint",
    "OnPermission",
    "OnStatus",
    "OnUpdate",
    "PermissionRequest",
    "PlanHandoff",
    "PlanningTurn",
    "PublishActivity",
    "PublishProgress",
    "ReviewRequest",
    "ReviewRound",
    "SessionApiChildTurn",
    "SessionApiRequest",
    "TurnProgress",
    "capture_workspace_baseline",
    "changed_workspace_paths",
    "dump_acp_activity",
    "filter_persisted_acp_activity",
    "merge_child_activity",
    "public_update",
    "resolve_runner_status",
    "restore_acp_activity",
    "review_decision",
    "run_acp_child",
    "run_direct_child",
    "run_prompt",
    "runner_for",
]
