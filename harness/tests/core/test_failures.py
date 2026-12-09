"""Failure classification (H-10, spec FR-08).

Every exception an action raises gets a category. If the request may already have reached
the external system, the action becomes OUTCOME_UNKNOWN, never FAILED: it must not be
retried blindly. Errors from HTTP libraries are recognised by class name and status code,
since the core never imports them.
"""

import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_harness_core import ExternalServiceError, Harness, OutcomeUnknownError
from agentic_harness_core.core.enums import ActionState, FailureCategory
from agentic_harness_core.core.failures import classify_exception
from agentic_harness_core.core.gateway import GatewayStatus
from agentic_harness_core.core.models import Policy

C = FailureCategory
S = ActionState


# Stand-ins named like the real httpx / requests exceptions (same names, same shape).
class ReadTimeout(Exception):
    pass


class ConnectError(Exception):
    pass


class RemoteProtocolError(Exception):
    pass


class TransportError(Exception):
    pass


class HTTPStatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.response = SimpleNamespace(status_code=status)


class APIError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__("api")
        self.status_code = status


class RemoteDisconnected(TransportError):
    """A subclass: the name check walks the whole class hierarchy."""


CASES = [
    (OutcomeUnknownError("bank did not confirm"), C.UNKNOWN_EXTERNAL_OUTCOME, S.OUTCOME_UNKNOWN),
    (ExternalServiceError("insufficient funds"), C.EXTERNAL_SERVICE, S.FAILED),
    (TimeoutError(), C.TIMEOUT, S.OUTCOME_UNKNOWN),
    (ReadTimeout(), C.TIMEOUT, S.OUTCOME_UNKNOWN),
    (HTTPStatusError(404), C.EXTERNAL_SERVICE, S.FAILED),
    (HTTPStatusError(503), C.EXTERNAL_SERVICE, S.OUTCOME_UNKNOWN),
    (APIError(422), C.EXTERNAL_SERVICE, S.FAILED),
    (APIError(500), C.EXTERNAL_SERVICE, S.OUTCOME_UNKNOWN),
    (ConnectionRefusedError(), C.NETWORK, S.FAILED),
    (socket.gaierror(), C.NETWORK, S.FAILED),
    (ConnectError(), C.NETWORK, S.FAILED),
    (ConnectionResetError(), C.NETWORK, S.OUTCOME_UNKNOWN),
    (BrokenPipeError(), C.NETWORK, S.OUTCOME_UNKNOWN),
    (RemoteProtocolError(), C.NETWORK, S.OUTCOME_UNKNOWN),
    (RemoteDisconnected(), C.NETWORK, S.OUTCOME_UNKNOWN),
    (ValueError("bug"), C.ACTION_FAILURE, S.FAILED),
    (KeyError("bug"), C.ACTION_FAILURE, S.FAILED),
]


@pytest.mark.parametrize(("exc", "category", "state"), CASES, ids=lambda v: type(v).__name__)
def test_classify_exception(exc: Exception, category: C, state: S) -> None:
    classified = classify_exception(exc)
    assert (classified.category, classified.state) == (category, state)


def test_messages_name_the_type_and_never_echo_library_text() -> None:
    assert classify_exception(ValueError("card 4111-1111")).message == "ValueError"
    assert classify_exception(HTTPStatusError(404)).message == "HTTPStatusError: HTTP 404"
    unknown = classify_exception(HTTPStatusError(502)).message
    assert unknown == "HTTPStatusError: HTTP 502; the action may have taken effect"
    assert classify_exception(ConnectError("x")).message == (
        "ConnectError: could not reach the service"
    )


def test_the_actions_own_errors_keep_their_message() -> None:
    assert classify_exception(OutcomeUnknownError("no reply")).message == (
        "outcome unknown: no reply"
    )
    assert classify_exception(ExternalServiceError("insufficient funds")).message == (
        "external service error: insufficient funds"
    )
    assert classify_exception(OutcomeUnknownError()).message == "outcome unknown"


def test_a_status_code_that_is_not_a_number_is_ignored() -> None:
    exc = APIError(500)
    exc.status_code = "500"  # type: ignore[assignment]
    assert classify_exception(exc).category is C.ACTION_FAILURE


# --- through the gateway --------------------------------------------------------------------


def run_raising(tmp_path: Path, exc: BaseException) -> tuple[object, ActionState, C | None]:
    harness = Harness.sqlite(tmp_path / "h.db")
    harness.register_agent(name="bot")

    @harness.action()
    async def pay(amount: int) -> dict[str, object]:
        """Pay."""
        raise exc

    harness.add_policy(Policy(name="pay_ok", action="pay"))

    async def main() -> object:
        async with harness.run(agent="bot") as run:
            return await run.call("pay", {"amount": 5})

    reply = asyncio.run(main())
    with harness.store.read() as tx:
        (execution,) = tx.action_executions.find()
    harness.close()
    return reply, execution.state, execution.failure_category


@pytest.mark.parametrize(
    ("exc", "category", "state", "status"),
    [
        (OutcomeUnknownError("no reply"), C.UNKNOWN_EXTERNAL_OUTCOME, S.OUTCOME_UNKNOWN,
         GatewayStatus.OUTCOME_UNKNOWN),
        (HTTPStatusError(503), C.EXTERNAL_SERVICE, S.OUTCOME_UNKNOWN,
         GatewayStatus.OUTCOME_UNKNOWN),
        (ExternalServiceError("refused"), C.EXTERNAL_SERVICE, S.FAILED, GatewayStatus.FAILED),
        (ConnectionRefusedError(), C.NETWORK, S.FAILED, GatewayStatus.FAILED),
        (ConnectionResetError(), C.NETWORK, S.OUTCOME_UNKNOWN, GatewayStatus.OUTCOME_UNKNOWN),
        (ReadTimeout(), C.TIMEOUT, S.OUTCOME_UNKNOWN, GatewayStatus.OUTCOME_UNKNOWN),
        (ValueError("bug"), C.ACTION_FAILURE, S.FAILED, GatewayStatus.FAILED),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, BaseException) else None,
)  # fmt: skip
def test_gateway_records_the_classification(
    tmp_path: Path, exc: Exception, category: C, state: S, status: GatewayStatus
) -> None:
    reply, stored_state, stored_category = run_raising(tmp_path, exc)
    assert (stored_state, stored_category) == (state, category)
    assert reply.status is status  # type: ignore[attr-defined]
    assert reply.error.category is category  # type: ignore[attr-defined]


def test_secrets_in_the_actions_own_message_are_scrubbed(tmp_path: Path) -> None:
    from agentic_harness_core.core.actions import Secret

    harness = Harness.sqlite(tmp_path / "h.db")
    harness.register_agent(name="bot")

    @harness.action()
    async def pay(api_key: Secret) -> dict[str, object]:
        """Pay."""
        raise OutcomeUnknownError(f"bank timed out for key {api_key}")

    harness.add_policy(Policy(name="pay_ok", action="pay"))

    async def main() -> object:
        async with harness.run(agent="bot") as run:
            return await run.call("pay", {"api_key": "sk-123456"})

    reply = asyncio.run(main())
    assert reply.error.message == "outcome unknown: bank timed out for key ***"  # type: ignore[attr-defined]
    harness.close()


# Every category in the spec, and where it is produced. New categories must be added here.
PRODUCED_BY = {
    C.POLICY: "gateway: policy deny, unknown/disabled action, run not running",
    C.AUTHORIZATION: "gateway: approval required",
    C.INPUT_VALIDATION: "gateway: arguments fail the schema",
    C.ACTION_FAILURE: "classify_exception: any other exception",
    C.NETWORK: "classify_exception",
    C.EXTERNAL_SERVICE: "classify_exception",
    C.TIMEOUT: "gateway timeout and classify_exception",
    C.RUNTIME: "gateway: cancelled while executing",
    C.UNKNOWN_EXTERNAL_OUTCOME: "classify_exception: OutcomeUnknownError",
    C.APPROVAL_REJECTED: "H-13 approvals",
    C.APPROVAL_EXPIRED: "H-14 approval wait",
    C.BUDGET: "H-11 budgets",
    C.VERIFICATION: "H-17 outcome verification",
}


def test_every_category_has_a_known_source() -> None:
    assert set(PRODUCED_BY) == set(FailureCategory)
