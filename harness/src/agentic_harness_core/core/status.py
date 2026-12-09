"""Display status (ADR-04): the single place that turns raw states into what humans see.

The Management API returns this value; the dashboard never derives it from raw states.
"""

from agentic_harness_core.core.enums import ActionState, DisplayStatus, VerificationStatus

_BY_STATE: dict[ActionState, DisplayStatus] = {
    ActionState.DENIED: DisplayStatus.BLOCKED,
    ActionState.REJECTED: DisplayStatus.BLOCKED,
    ActionState.EXPIRED: DisplayStatus.BLOCKED,
    ActionState.PENDING: DisplayStatus.WAITING,
    ActionState.WAITING_APPROVAL: DisplayStatus.WAITING,
    ActionState.AUTHORIZED: DisplayStatus.WAITING,
    ActionState.EXECUTING: DisplayStatus.WAITING,
    ActionState.FAILED: DisplayStatus.FAILED,
    ActionState.OUTCOME_UNKNOWN: DisplayStatus.UNKNOWN,
    ActionState.REQUIRES_RECONCILIATION: DisplayStatus.UNKNOWN,
    ActionState.CANCELLED: DisplayStatus.CANCELLED,
}

_SUCCEEDED_BY_VERIFICATION: dict[VerificationStatus | None, DisplayStatus] = {
    None: DisplayStatus.EXECUTED,
    VerificationStatus.PENDING: DisplayStatus.EXECUTED,
    VerificationStatus.PASSED: DisplayStatus.VERIFIED,
    VerificationStatus.FAILED: DisplayStatus.FAILED,
}


def display_status(
    state: ActionState, verification: VerificationStatus | None = None
) -> DisplayStatus:
    """Return the ADR-04 display status for an action.

    `verification` is the latest verification result, or None when the action has no verifier.
    It only matters for SUCCEEDED actions: executed is not the same as verified.
    """
    if state is ActionState.SUCCEEDED:
        return _SUCCEEDED_BY_VERIFICATION[verification]
    return _BY_STATE[state]
