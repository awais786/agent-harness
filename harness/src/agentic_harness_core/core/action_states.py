"""Action execution state machine (FR-03, ADR-04).

`ACTION_TRANSITIONS[current][target]` is the event recorded for that change; pairs not in the
table are not allowed. An action whose outcome is uncertain (EXECUTING after a crash,
OUTCOME_UNKNOWN, REQUIRES_RECONCILIATION) can never go back to AUTHORIZED or EXECUTING:
it is settled only by reconciliation (FR-09), never by a blind retry.
"""

from collections.abc import Mapping
from types import MappingProxyType

from agentic_harness_core.core.enums import ActionState, EventType, FailureCategory
from agentic_harness_core.core.errors import InvalidTransitionError, StaleStateError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import ActionExecution, JsonObject, Principal, Run, utc_now
from agentic_harness_core.core.storage import Transaction

__all__ = ["ACTION_TRANSITIONS", "TERMINAL_ACTION_STATES", "transition_action"]

A = ActionState
E = EventType

ACTION_TRANSITIONS: Mapping[ActionState, Mapping[ActionState, EventType]] = MappingProxyType(
    {
        A.PENDING: MappingProxyType(
            {
                A.AUTHORIZED: E.ACTION_POLICY_EVALUATED,
                A.DENIED: E.ACTION_DENIED,
                A.WAITING_APPROVAL: E.ACTION_APPROVAL_REQUESTED,
                A.CANCELLED: E.ACTION_CANCELLED,
            }
        ),
        A.WAITING_APPROVAL: MappingProxyType(
            {
                A.AUTHORIZED: E.ACTION_APPROVED,
                A.REJECTED: E.ACTION_REJECTED,
                A.EXPIRED: E.APPROVAL_EXPIRED,
                A.CANCELLED: E.ACTION_CANCELLED,
            }
        ),
        A.AUTHORIZED: MappingProxyType(
            {A.EXECUTING: E.ACTION_STARTED, A.CANCELLED: E.ACTION_CANCELLED}
        ),
        A.EXECUTING: MappingProxyType(
            {
                A.SUCCEEDED: E.ACTION_COMPLETED,
                A.FAILED: E.ACTION_FAILED,
                A.OUTCOME_UNKNOWN: E.ACTION_OUTCOME_UNKNOWN,
                A.REQUIRES_RECONCILIATION: E.RECOVERY_REQUIRED,
            }
        ),
        A.OUTCOME_UNKNOWN: MappingProxyType(
            {
                A.REQUIRES_RECONCILIATION: E.RECOVERY_REQUIRED,
                A.SUCCEEDED: E.RECOVERY_COMPLETED,
                A.FAILED: E.RECOVERY_COMPLETED,
            }
        ),
        A.REQUIRES_RECONCILIATION: MappingProxyType(
            {A.SUCCEEDED: E.RECOVERY_COMPLETED, A.FAILED: E.RECOVERY_COMPLETED}
        ),
        A.DENIED: MappingProxyType({}),
        A.REJECTED: MappingProxyType({}),
        A.EXPIRED: MappingProxyType({}),
        A.CANCELLED: MappingProxyType({}),
        A.SUCCEEDED: MappingProxyType({}),
        A.FAILED: MappingProxyType({}),
    }
)

TERMINAL_ACTION_STATES: frozenset[ActionState] = frozenset(
    state for state, targets in ACTION_TRANSITIONS.items() if not targets
)


def transition_action(
    tx: Transaction,
    execution: ActionExecution,
    target: ActionState,
    *,
    run: Run,
    actor: Principal,
    result: JsonObject | None = None,
    failure_category: FailureCategory | None = None,
    failure_message: str | None = None,
    payload: JsonObject | None = None,
) -> ActionExecution:
    """Move `execution` to `target` and record the transition's event, in `tx`.

    Raises InvalidTransitionError (nothing written) or StaleStateError (another process
    changed the execution first). Returns the updated execution.
    """
    event_type = ACTION_TRANSITIONS[execution.state].get(target)
    if event_type is None:
        raise InvalidTransitionError(
            f"action execution {execution.id}: {execution.state} -> {target} is not allowed"
        )
    changes: dict[str, object] = {"state": target, "updated_at": utc_now()}
    if result is not None:
        changes["result"] = result
    if failure_category is not None:
        changes["failure_category"] = failure_category
    if failure_message is not None:
        changes["failure_message"] = failure_message
    updated = ActionExecution.model_validate({**execution.model_dump(), **changes})

    if not tx.action_executions.update(updated, expect={"state": execution.state}):
        raise StaleStateError(f"action execution {execution.id} is no longer {execution.state}")

    event_payload: JsonObject = {
        "action": execution.action_name,
        "from": execution.state.value,
        "to": target.value,
    }
    if failure_category is not None:
        event_payload["failure_category"] = failure_category.value
    event_payload.update(payload or {})
    record_event(
        tx,
        type=event_type,
        run=run,
        actor=actor,
        action_execution_id=execution.id,
        payload=event_payload,
    )
    return updated
