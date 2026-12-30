from __future__ import annotations

from typing import get_args

from pydantic import ValidationError
import pytest

from agere.app_server._session_api_path import _registration
from agere.app_server._session_api_session import ApiSessionState
from agere_local_harness.agere._session_api_extensions import (
    SUBAGENT_REGISTERED,
    AgereExtensionEvent,
    StreamBatch,
)
from agere_local_harness.session_api.app_server.session.models import (
    Event,
    ExternalExecutionInfo,
    SubagentRegisteredEvent,
)
from agere_local_harness.session_api.app_server.session.procedures import (
    APP_SERVER_CAPABILITY_PROCEDURES,
    APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES,
    ExternalChildCreateResponse,
    HostEffectRecordParams,
    Procedure,
)


def test_external_and_host_effect_capabilities_have_concrete_procedures() -> None:
    for namespace, names in {
        "external": (
            "lead",
            "handoff",
            "create",
            "start",
            "output",
            "tool",
            "end",
            "result",
        ),
        "hostEffect": ("record",),
    }.items():
        family = f"app_server/session/{namespace}"
        methods = {f"{family}/{name}" for name in names}
        assert set(APP_SERVER_CAPABILITY_PROCEDURES[family]) == methods
        assert methods <= set(get_args(Procedure.__value__))
        assert methods <= set(APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES)
    response = ExternalChildCreateResponse(child_session_id="child", turn_id="turn")
    assert response.model_dump() == {"childSessionId": "child", "turnId": "turn"}


def test_registration_round_trip_preserves_order_with_legacy_logs() -> None:
    execution = ExternalExecutionInfo(kind="acp", name="adapter", provider="provider")
    registered = Event(
        event_id="2",
        emitted_at=2,
        session_id="root",
        payload=SubagentRegisteredEvent(
            session_id="child", external_execution=execution
        ),
    )
    wire = registered.model_dump(mode="json", exclude_none=True)
    assert wire["payload"] == {
        "type": "subagent_registered",
        "sessionId": "child",
        "externalExecution": {"kind": "acp", "name": "adapter", "provider": "provider"},
    }
    legacy = AgereExtensionEvent(
        event_id="1",
        emitted_at=1,
        session_id="root",
        type=SUBAGENT_REGISTERED,
        data={"sessionId": "legacy", "externalExecution": {"kind": False}},
    )
    applied = ApiSessionState("root", []).apply(
        StreamBatch(events=(legacy, Event.model_validate(wire)))
    )
    assert not applied.state_changed
    assert [_registration(item) for item in applied.signals] == [
        ("legacy", None),
        ("child", execution),
    ]


def test_host_effect_rejects_in_flight_state() -> None:
    with pytest.raises(ValidationError, match="terminal"):
        HostEffectRecordParams(
            session_id="root",
            id="entry",
            title="tool",
            created_at=1,
            updated_at=2,
            detail={},
            state={"status": "running"},
        )
