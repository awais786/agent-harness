"""Budgets and the cooperative run deadline (H-11, spec FR-07).

    async with harness.run(agent="bot", max_action_calls=20, max_executions=10,
                           max_duration_seconds=300) as run:
        ...

- `max_action_calls`: every gateway call counts, even refused or invalid ones. When reached,
  that call is refused; the run goes on.
- `max_executions`: calls that passed policy and are about to run. When reached, the call is
  refused before it runs.
- `max_duration_seconds`: time since the run started. When reached, the run becomes
  TIMED_OUT and every later call is refused.

Each refusal records `budget.exceeded` and has the `budget` failure category.

The deadline is cooperative: the harness can't stop an agent that is thinking, or one that
uses tools that bypass the gateway. It refuses the first governed call after the deadline
and ends the run, so every later call is refused too. Likewise the limits count governed
actions only: the harness never sees non-gateway tool calls or the model's tokens.

`max_retries` is stored on `Budget` and counted once retries exist (H-16).
"""

from dataclasses import dataclass

from agentic_harness_core.core.enums import EventType
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import Budget, JsonObject, Principal, Run, utc_now
from agentic_harness_core.core.storage import Transaction

__all__ = ["Breach", "charge_call", "charge_execution", "record_breach"]

DEADLINE = "max_duration_seconds"


@dataclass(frozen=True)
class Breach:
    """A limit that a call would exceed."""

    limit: str
    max: float
    used: float

    @property
    def reason(self) -> str:
        if self.limit == DEADLINE:
            return f"run deadline of {self.max:g}s passed"
        return f"budget exceeded: {self.limit} is {self.max:g}"


def charge_call(tx: Transaction, run: Run) -> Breach | None:
    """Check the deadline and the call limit; count the call if it is within budget."""
    budget = tx.budgets.get(run_id=run.id)
    if budget is None:  # runs created before budgets existed
        return None
    if budget.max_duration_seconds is not None and run.started_at is not None:
        elapsed = (utc_now() - run.started_at).total_seconds()
        if elapsed >= budget.max_duration_seconds:
            return Breach(DEADLINE, budget.max_duration_seconds, round(elapsed, 3))
    if budget.max_action_calls is not None and budget.action_calls >= budget.max_action_calls:
        return Breach("max_action_calls", budget.max_action_calls, budget.action_calls)
    _save(tx, budget, action_calls=budget.action_calls + 1)
    return None


def charge_execution(tx: Transaction, run: Run) -> Breach | None:
    """Check the execution limit; count the execution if it is within budget."""
    budget = tx.budgets.get(run_id=run.id)
    if budget is None:
        return None
    if budget.max_executions is not None and budget.executions >= budget.max_executions:
        return Breach("max_executions", budget.max_executions, budget.executions)
    _save(tx, budget, executions=budget.executions + 1)
    return None


def charge_retry(tx: Transaction, run: Run) -> Breach | None:
    """Check the retry limit; count the retry if it is within budget (H-16)."""
    budget = tx.budgets.get(run_id=run.id)
    if budget is None:
        return None
    if budget.max_retries is not None and budget.retries >= budget.max_retries:
        return Breach("max_retries", budget.max_retries, budget.retries)
    _save(tx, budget, retries=budget.retries + 1)
    return None


def record_breach(
    tx: Transaction,
    run: Run,
    breach: Breach,
    *,
    actor: Principal,
    action_execution_id: str | None = None,
) -> None:
    payload: JsonObject = {"limit": breach.limit, "max": breach.max, "used": breach.used}
    record_event(
        tx,
        type=EventType.BUDGET_EXCEEDED,
        run=run,
        actor=actor,
        action_execution_id=action_execution_id,
        payload=payload,
    )


def _save(tx: Transaction, budget: Budget, **counts: int) -> None:
    tx.budgets.update(budget.model_copy(update=counts))
