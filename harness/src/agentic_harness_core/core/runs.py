"""Run state machine (FR-02, ADR-04).

`RUN_TRANSITIONS[current][target]` is the event recorded for that change. A pair that isn't
in the table is not allowed. `transition_run` is the only way core code changes a run's state.
"""

from collections.abc import Mapping
from types import MappingProxyType

from agentic_harness_core.core.enums import EventType, RunState
from agentic_harness_core.core.errors import InvalidTransitionError, StaleStateError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import JsonObject, Principal, Run, utc_now
from agentic_harness_core.core.storage import Transaction

__all__ = ["RUN_TRANSITIONS", "TERMINAL_RUN_STATES", "transition_run"]

S = RunState
E = EventType

RUN_TRANSITIONS: Mapping[RunState, Mapping[RunState, EventType]] = MappingProxyType(
    {
        S.CREATED: MappingProxyType(
            {S.RUNNING: E.RUN_STARTED, S.FAILED: E.RUN_FAILED, S.CANCELLED: E.RUN_CANCELLED}
        ),
        S.RUNNING: MappingProxyType(
            {
                S.COMPLETED: E.RUN_COMPLETED,
                S.FAILED: E.RUN_FAILED,
                S.CANCELLED: E.RUN_CANCELLED,
                S.TIMED_OUT: E.RUN_TIMED_OUT,
                S.WAITING_APPROVAL: E.RUN_WAITING_APPROVAL,
                S.RECOVERY_REQUIRED: E.RUN_RECOVERY_REQUIRED,
            }
        ),
        S.WAITING_APPROVAL: MappingProxyType(
            {
                S.RUNNING: E.RUN_RESUMED,
                S.REJECTED: E.RUN_REJECTED,
                S.FAILED: E.RUN_FAILED,
                S.CANCELLED: E.RUN_CANCELLED,
                S.TIMED_OUT: E.RUN_TIMED_OUT,
            }
        ),
        S.RECOVERY_REQUIRED: MappingProxyType(
            {S.RUNNING: E.RUN_RESUMED, S.FAILED: E.RUN_FAILED, S.CANCELLED: E.RUN_CANCELLED}
        ),
        S.COMPLETED: MappingProxyType({}),
        S.FAILED: MappingProxyType({}),
        S.REJECTED: MappingProxyType({}),
        S.CANCELLED: MappingProxyType({}),
        S.TIMED_OUT: MappingProxyType({}),
    }
)

TERMINAL_RUN_STATES: frozenset[RunState] = frozenset(
    state for state, targets in RUN_TRANSITIONS.items() if not targets
)


def transition_run(
    tx: Transaction,
    run: Run,
    target: RunState,
    *,
    actor: Principal,
    claimed_result: JsonObject | None = None,
    failure_reason: str | None = None,
    payload: JsonObject | None = None,
) -> Run:
    """Move `run` to `target` and record the transition's event, in `tx`.

    Raises InvalidTransitionError if ADR-04 doesn't allow it (nothing is written), and
    StaleStateError if the stored run is no longer in `run.state` (another process changed it).
    Returns the updated run.
    """
    event_type = RUN_TRANSITIONS[run.state].get(target)
    if event_type is None:
        raise InvalidTransitionError(f"run {run.id}: {run.state} -> {target} is not allowed")

    now = utc_now()
    changes: dict[str, object] = {"state": target}
    if target is S.RUNNING and run.started_at is None:
        changes["started_at"] = now
    if target in TERMINAL_RUN_STATES:
        changes["ended_at"] = now
    if claimed_result is not None:
        changes["claimed_result"] = claimed_result
    if failure_reason is not None:
        changes["failure_reason"] = failure_reason
    updated = Run.model_validate({**run.model_dump(), **changes})

    if not tx.runs.update(updated, expect={"state": run.state}):
        raise StaleStateError(f"run {run.id} is no longer {run.state}")

    event_payload: JsonObject = {"from": run.state.value, "to": target.value}
    if claimed_result is not None:
        event_payload["claimed_result"] = claimed_result
    if failure_reason is not None:
        event_payload["failure_reason"] = failure_reason
    event_payload.update(payload or {})
    record_event(tx, type=event_type, run=updated, actor=actor, payload=event_payload)
    return updated
