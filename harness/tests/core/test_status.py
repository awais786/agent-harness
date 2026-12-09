"""ADR-04 display status, computed from action state and verification state."""

import pytest

from agentic_harness_core.core.enums import ActionState, DisplayStatus, VerificationStatus
from agentic_harness_core.core.status import display_status

S = ActionState
V = VerificationStatus
D = DisplayStatus


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (S.DENIED, D.BLOCKED),
        (S.REJECTED, D.BLOCKED),
        (S.EXPIRED, D.BLOCKED),
        (S.PENDING, D.WAITING),
        (S.WAITING_APPROVAL, D.WAITING),
        (S.AUTHORIZED, D.WAITING),
        (S.EXECUTING, D.WAITING),
        (S.FAILED, D.FAILED),
        (S.OUTCOME_UNKNOWN, D.UNKNOWN),
        (S.REQUIRES_RECONCILIATION, D.UNKNOWN),
        (S.CANCELLED, D.CANCELLED),
    ],
)
def test_non_success_states_ignore_verification(
    state: ActionState, expected: DisplayStatus
) -> None:
    for verification in (None, *VerificationStatus):
        assert display_status(state, verification) is expected


@pytest.mark.parametrize(
    ("verification", "expected"),
    [
        (None, D.EXECUTED),
        (V.PENDING, D.EXECUTED),
        (V.PASSED, D.VERIFIED),
        (V.FAILED, D.FAILED),
    ],
)
def test_succeeded_depends_on_verification(
    verification: VerificationStatus | None, expected: DisplayStatus
) -> None:
    assert display_status(S.SUCCEEDED, verification) is expected


def test_every_action_state_is_mapped() -> None:
    for state in ActionState:
        for verification in (None, *VerificationStatus):
            display_status(state, verification)  # must not raise
