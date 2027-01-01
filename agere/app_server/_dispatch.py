from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, JsonValue, ValidationError

from agere.app_server._model import ProtocolModel
from agere.app_server.protocol import (
    InvalidParamsData,
    InvalidParamsIssue,
    ProtocolErrorCode,
)


@dataclass(frozen=True, slots=True)
class DispatchResult:
    response: ProtocolModel
    after_response: Callable[[], None] | None = None
    on_response_abandoned: Callable[[], None] | None = None
    runtime_updated: bool = False
    session_attached: bool = False
    # The attach checked the client could answer the session's open callbacks.
    callbacks_checked: bool = False
    events_flushed: bool = False


class RequestFailure(Exception):
    def __init__(
        self, code: ProtocolErrorCode, message: str, data: JsonValue = None
    ) -> None:
        self.code = code
        self.data = data
        super().__init__(message)


def method_not_found(method: str) -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.METHOD_NOT_FOUND, f"Method not found: {method}"
    )


INVALID_PARAMS_MESSAGE = "Invalid request parameters"


def validate_params[ModelT: BaseModel](
    model: type[ModelT], value: object, *, strict: bool = False, wire: bool = True
) -> ModelT:
    """A request's parameters, or a value built from them, as ``model``; one
    that does not fit is the client's ``invalid_params``, with each issue.
    ``strict`` refuses unknown fields in nested models that ignore them;
    ``wire=False`` takes field names too, for a runtime's own models.

    Only for what the client sent: a failure to validate anything else is the
    server's, which the dispatcher answers as ``internal_error`` and reports.
    """
    try:
        return model.model_validate(
            value, by_alias=True, by_name=not wire, extra="forbid" if strict else None
        )
    except ValidationError as exc:
        raise invalid_params(exc) from exc


def invalid_params(exc: ValidationError) -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.INVALID_PARAMS,
        INVALID_PARAMS_MESSAGE,
        data=InvalidParamsData(
            error_count=exc.error_count(),
            issues=[
                InvalidParamsIssue(path=list(issue["loc"]), message=issue["msg"])
                for issue in exc.errors()
            ],
        ).model_dump(mode="json", by_alias=True),
    )
