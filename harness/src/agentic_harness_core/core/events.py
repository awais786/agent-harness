"""Event recorder (H-04, FR-11, ADR-03).

Every state change is written together with its event, in the same transaction:

    with store.transaction() as tx:
        tx.runs.update(running)
        record_event(tx, type=EventType.RUN_STARTED, run=running, actor=SYSTEM)

The store refuses to commit a transaction that changes a run, action execution, approval or
command state without recording an event, so the history can't silently miss a change.

`seq` is assigned here as last seq + 1 for the run. Write transactions hold SQLite's write
lock from their first statement (BEGIN IMMEDIATE), so concurrent processes can't assign the
same number; the UNIQUE(run_id, seq) constraint backs this up.
"""

from agentic_harness_core.core.enums import EventType
from agentic_harness_core.core.models import ExecutionEvent, JsonObject, Principal, Run
from agentic_harness_core.core.storage import Transaction

__all__ = ["record_event"]


def record_event(
    tx: Transaction,
    *,
    type: EventType,
    run: Run,
    actor: Principal,
    action_execution_id: str | None = None,
    correlation_id: str | None = None,
    payload: JsonObject | None = None,
) -> ExecutionEvent:
    """Append an event for `run` inside `tx` and return it.

    `payload` must already be redacted: it never holds secret values (ADR-05).
    """
    event = ExecutionEvent(
        seq=tx.events.last_seq(run.id) + 1,
        type=type,
        run_id=run.id,
        agent_id=run.agent_id,
        action_execution_id=action_execution_id,
        correlation_id=correlation_id,
        actor=actor,
        payload=payload or {},
    )
    tx.events.insert(event)
    return event
