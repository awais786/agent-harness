"""Failure classification (H-10, spec FR-08).

Every exception an action raises is mapped to a `FailureCategory` and a final action state.
The safety rule: if the request may already have reached the external system, the state is
OUTCOME_UNKNOWN, never FAILED, so nothing retries it blindly (FR-09).

| Raised by the action                                | Category                 | State           |
|-----------------------------------------------------|--------------------------|-----------------|
| `OutcomeUnknownError`                               | unknown_external_outcome | OUTCOME_UNKNOWN |
| `ExternalServiceError`                              | external_service         | FAILED          |
| `TimeoutError`, or a class named *Timeout*          | timeout                  | OUTCOME_UNKNOWN |
| an HTTP error with a status code, 4xx               | external_service         | FAILED          |
| an HTTP error with a status code, 5xx               | external_service         | OUTCOME_UNKNOWN |
| refused, DNS failure, a class named `ConnectError`  | network                  | FAILED          |
| other connection, transport or protocol errors      | network                  | OUTCOME_UNKNOWN |
| anything else                                       | action_failure           | FAILED          |

HTTP libraries are recognised without importing them (the core imports no client library):
by class names anywhere in the exception's class hierarchy (httpx `ReadTimeout`,
`ConnectError`, `RemoteProtocolError`; requests `Timeout`, `ConnectionError`) and by a
numeric `status_code` on the exception or its `response` (httpx `HTTPStatusError`, requests
`HTTPError`, most SDK API errors). When unsure, the safer state wins: a `ConnectTimeout` is a
timeout, so OUTCOME_UNKNOWN.

Messages name the exception type, never a library's own text, which may echo inputs. The two
harness exceptions are the action author's own words and keep their message (the gateway
still scrubs secrets from it).
"""

import socket
from dataclasses import dataclass

from agentic_harness_core.core.enums import ActionState, FailureCategory

__all__ = ["Classified", "ExternalServiceError", "OutcomeUnknownError", "classify_exception"]

_MAY_HAVE_HAPPENED = "the action may have taken effect"


class OutcomeUnknownError(Exception):
    """Raise from an action when the request may have taken effect but you can't tell,
    e.g. the bank accepted the connection and then went silent. The action becomes
    OUTCOME_UNKNOWN and is never retried blindly."""


class ExternalServiceError(Exception):
    """Raise from an action when the external service refused the request, so nothing
    happened, e.g. "insufficient funds". The action becomes FAILED."""


@dataclass(frozen=True)
class Classified:
    category: FailureCategory
    state: ActionState
    message: str


def _names(exc: BaseException) -> list[str]:
    return [cls.__name__ for cls in type(exc).__mro__]


def _status_code(exc: BaseException) -> int | None:
    for holder in (exc, getattr(exc, "response", None)):
        code = getattr(holder, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def classify_exception(exc: BaseException) -> Classified:
    """The category, final state and a safe message for an exception raised by an action."""
    kind = type(exc).__name__
    names = _names(exc)

    if isinstance(exc, OutcomeUnknownError):
        text = f"outcome unknown: {exc}" if str(exc) else "outcome unknown"
        return Classified(FailureCategory.UNKNOWN_EXTERNAL_OUTCOME, ActionState.OUTCOME_UNKNOWN,
                          text)  # fmt: skip
    if isinstance(exc, ExternalServiceError):
        text = f"external service error: {exc}" if str(exc) else "external service error"
        return Classified(FailureCategory.EXTERNAL_SERVICE, ActionState.FAILED, text)

    if isinstance(exc, TimeoutError) or any("Timeout" in name for name in names):
        return Classified(FailureCategory.TIMEOUT, ActionState.OUTCOME_UNKNOWN,
                          f"{kind}: {_MAY_HAVE_HAPPENED}")  # fmt: skip

    code = _status_code(exc)
    if code is not None:
        if code >= 500:
            return Classified(FailureCategory.EXTERNAL_SERVICE, ActionState.OUTCOME_UNKNOWN,
                              f"{kind}: HTTP {code}; {_MAY_HAVE_HAPPENED}")  # fmt: skip
        return Classified(FailureCategory.EXTERNAL_SERVICE, ActionState.FAILED,
                          f"{kind}: HTTP {code}")  # fmt: skip

    if isinstance(exc, ConnectionRefusedError | socket.gaierror) or "ConnectError" in names:
        return Classified(FailureCategory.NETWORK, ActionState.FAILED,
                          f"{kind}: could not reach the service")  # fmt: skip
    if any(  # also matches the built-in ConnectionError and its subclasses
        part in name
        for name in names
        for part in ("ConnectionError", "NetworkError", "TransportError", "ProtocolError")
    ):
        return Classified(FailureCategory.NETWORK, ActionState.OUTCOME_UNKNOWN,
                          f"{kind}: connection lost; {_MAY_HAVE_HAPPENED}")  # fmt: skip

    return Classified(FailureCategory.ACTION_FAILURE, ActionState.FAILED, kind)
