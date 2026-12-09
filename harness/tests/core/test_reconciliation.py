"""Unknown outcomes, reconciliation and retries (H-16, FR-09, ADR-08).

An action whose outcome is unknown is never resent blindly. A reconciler (one per action,
written by the application) asks the external system what happened, and the harness records
the answer. Retries happen only after a definite failure, and only as far as the action's
`max_retries` and the run's budget allow.
"""

import asyncio
from pathlib import Path

import pytest

from agentic_harness_core import Harness, ReconcileRequest, Reconciliation
from agentic_harness_core.core.enums import (
    ActionState,
    ActorKind,
    Channel,
    CommandStatus,
    EventType,
    FailureCategory,
    RunState,
)
from agentic_harness_core.core.errors import HarnessError
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus
from agentic_harness_core.core.models import Policy, Principal

ORDER = {"amount": 50, "to": "ACME"}
OPERATOR = Principal(kind=ActorKind.HUMAN, id="ops", channel=Channel.CLI)


class Bank:
    """A fake bank that can record a transfer and then not answer in time."""

    def __init__(self) -> None:
        self.ledger: dict[str, dict[str, object]] = {}  # reference -> transfer
        self.calls = 0
        self.hang_after_booking = False
        self.refuse = False
        self.down_for_lookups = False


def build(db: Path, *, reconciler: bool = True, max_retries: int = 0) -> tuple[Harness, Bank]:
    harness = Harness.sqlite(db)
    harness.register_agent(name="payer")
    harness.register_agent(name="other")
    bank = Bank()

    @harness.action(timeout_seconds=0.05, max_retries=max_retries)
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money, referenced by the idempotency key."""
        from agentic_harness_core import ExternalServiceError, current_idempotency_key

        bank.calls += 1
        if bank.refuse:
            raise ExternalServiceError("insufficient funds")
        reference = current_idempotency_key() or "?"
        bank.ledger[reference] = {"amount": amount, "to": to}
        if bank.hang_after_booking:
            await asyncio.sleep(10)  # booked, but the answer never arrives in time
        return {"reference": reference}

    if reconciler:

        @harness.reconciler("transfer")
        async def find_transfer(request: ReconcileRequest) -> Reconciliation:
            if bank.down_for_lookups:
                raise ConnectionError("bank lookup API unreachable")
            booked = bank.ledger.get(request.idempotency_key)
            if booked is None:
                return Reconciliation.not_found("no transfer with this reference")
            assert request.arguments == {"amount": booked["amount"], "to": booked["to"]}
            return Reconciliation.succeeded({"reference": request.idempotency_key}, "found it")

    harness.add_policy(Policy(name="payments", action="transfer"))
    return harness, bank


def call(
    harness: Harness, *calls: tuple[dict[str, object], str | None], agent: str = "payer"
) -> list[GatewayResult]:
    async def main() -> list[GatewayResult]:
        async with harness.run(agent=agent) as run:
            return [await run.call("transfer", args, idempotency_key=key) for args, key in calls]

    return asyncio.run(main())


def state_of(harness: Harness, execution_id: str) -> ActionState:
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=execution_id)
    assert execution is not None
    return execution.state


# --- the critical case ----------------------------------------------------------------------


def test_a_timeout_after_external_success_is_never_resubmitted_without_reconciliation(
    tmp_path: Path,
) -> None:
    harness, bank = build(tmp_path / "h.db")
    bank.hang_after_booking = True
    first, model_retry, app_retry = call(harness, (ORDER, "inv-1"), (ORDER, None), (ORDER, "inv-1"))
    assert first.status is GatewayStatus.OUTCOME_UNKNOWN
    assert model_retry.status is GatewayStatus.OUTCOME_UNKNOWN  # the agent just tries again
    assert model_retry.error is not None and "reconcile" in model_retry.error.message
    assert app_retry.status is GatewayStatus.OUTCOME_UNKNOWN and app_retry.duplicate
    assert bank.calls == 1 and len(bank.ledger) == 1  # sent once, never resent

    outcome = asyncio.run(harness.reconcile(first.action_execution_id or ""))
    assert outcome.state is ActionState.SUCCEEDED
    assert state_of(harness, first.action_execution_id or "") is ActionState.SUCCEEDED

    bank.hang_after_booking = False
    (again,) = call(harness, (ORDER, "inv-1"))
    assert again.status is GatewayStatus.SUCCEEDED and again.duplicate
    assert again.result == {"reference": "inv-1"}  # the reconciled result
    assert bank.calls == 1
    harness.close()


def test_other_actions_and_other_runs_are_not_blocked(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")

    @harness.action()
    async def balance() -> dict[str, object]:
        """Read the balance."""
        return {"balance": 1}

    harness.add_policy(Policy(name="reads", action="balance"))
    bank.hang_after_booking = True

    async def main() -> tuple[GatewayResult, GatewayResult]:
        async with harness.run(agent="payer") as run:
            await run.call("transfer", ORDER)
            return await run.call("balance"), await run.call("balance")

    read, _ = asyncio.run(main())
    assert read.status is GatewayStatus.SUCCEEDED
    bank.hang_after_booking = False
    (fresh,) = call(harness, (ORDER, None))  # a new run: a deliberate new order
    assert fresh.status is GatewayStatus.SUCCEEDED
    harness.close()


# --- reconciler outcomes --------------------------------------------------------------------


def unknown_transfer(harness: Harness, bank: Bank, key: str | None = "inv-1") -> str:
    bank.hang_after_booking = True
    (first,) = call(harness, (ORDER, key))
    bank.hang_after_booking = False
    assert first.status is GatewayStatus.OUTCOME_UNKNOWN
    return first.action_execution_id or ""


def test_not_found_marks_it_failed_and_records_why(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    execution_id = unknown_transfer(harness, bank)
    bank.ledger.clear()  # the bank never booked it after all
    outcome = asyncio.run(harness.reconcile(execution_id, by=OPERATOR))
    assert outcome.state is ActionState.FAILED
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=execution_id)
        events = tx.events.list_for_run(execution.run_id if execution else "")
    assert execution is not None
    assert execution.failure_message == "reconciled: no transfer with this reference"
    assert execution.failure_category is FailureCategory.TIMEOUT  # the original cause stays
    types = [e.type for e in events]
    assert types.index(EventType.RECONCILIATION_STARTED) < types.index(EventType.RECOVERY_COMPLETED)
    started = next(e for e in events if e.type is EventType.RECONCILIATION_STARTED)
    assert started.actor.id == "ops"
    harness.close()


def test_still_unknown_keeps_it_blocked(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    execution_id = unknown_transfer(harness, bank)
    bank.down_for_lookups = True
    outcome = asyncio.run(harness.reconcile(execution_id))
    assert outcome.state is ActionState.REQUIRES_RECONCILIATION
    assert "bank lookup API unreachable" in outcome.reason
    outcome = asyncio.run(harness.reconcile(execution_id))  # again, still down
    assert outcome.state is ActionState.REQUIRES_RECONCILIATION
    (again,) = call(harness, (ORDER, "inv-1"))
    assert again.status is GatewayStatus.OUTCOME_UNKNOWN
    bank.down_for_lookups = False
    assert asyncio.run(harness.reconcile(execution_id)).state is ActionState.SUCCEEDED
    harness.close()


def test_a_reconciler_may_answer_unknown_itself(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", reconciler=False)

    @harness.reconciler("transfer")
    async def not_sure(request: ReconcileRequest) -> Reconciliation:
        return Reconciliation.unknown("bank says: try again in an hour")

    execution_id = unknown_transfer(harness, bank)
    outcome = asyncio.run(harness.reconcile(execution_id))
    assert outcome.state is ActionState.REQUIRES_RECONCILIATION
    assert outcome.reason == "bank says: try again in an hour"
    harness.close()


def test_a_reconciler_must_return_a_reconciliation(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", reconciler=False)

    @harness.reconciler("transfer")
    async def sloppy(request: ReconcileRequest) -> Reconciliation:
        return {"found": True}  # type: ignore[return-value]

    execution_id = unknown_transfer(harness, bank)
    outcome = asyncio.run(harness.reconcile(execution_id))
    assert outcome.state is ActionState.REQUIRES_RECONCILIATION
    assert "must return a Reconciliation" in outcome.reason
    harness.close()


def test_without_a_reconciler_nothing_changes(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", reconciler=False)
    execution_id = unknown_transfer(harness, bank)
    outcome = asyncio.run(harness.reconcile(execution_id))
    assert outcome.state is ActionState.OUTCOME_UNKNOWN
    assert outcome.reason == "no reconciler is registered for transfer"
    harness.close()


def test_nothing_to_reconcile_and_unknown_ids(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    (done,) = call(harness, (ORDER, None))
    outcome = asyncio.run(harness.reconcile(done.action_execution_id or ""))
    assert outcome.state is ActionState.SUCCEEDED
    assert outcome.reason == "nothing to reconcile: the action is SUCCEEDED"
    with pytest.raises(HarnessError, match="unknown action execution"):
        asyncio.run(harness.reconcile("nope"))
    with pytest.raises(HarnessError, match="already registered"):

        @harness.reconciler("transfer")
        async def twice(request: ReconcileRequest) -> Reconciliation:
            raise AssertionError

    with pytest.raises(HarnessError, match="unknown action"):

        @harness.reconciler("teleport")
        async def nowhere(request: ReconcileRequest) -> Reconciliation:
            raise AssertionError

    harness.close()


def test_a_settlement_made_elsewhere_meanwhile_wins(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", reconciler=False)
    execution_id = unknown_transfer(harness, bank)

    @harness.reconciler("transfer")
    async def slow(request: ReconcileRequest) -> Reconciliation:
        with harness.store.transaction() as tx:  # someone settles it while we look
            from agentic_harness_core.core.action_states import transition_action
            from agentic_harness_core.core.models import HARNESS_ACTOR

            execution = tx.action_executions.get(id=execution_id)
            run = tx.runs.get(id=execution.run_id) if execution else None
            assert execution is not None and run is not None
            transition_action(tx, execution, ActionState.FAILED, run=run, actor=HARNESS_ACTOR,
                              failure_message="settled by hand")  # fmt: skip
        return Reconciliation.succeeded({"reference": "late"})

    outcome = asyncio.run(harness.reconcile(execution_id))
    assert outcome.state is ActionState.FAILED
    assert outcome.reason == "settled elsewhere meanwhile: the action is FAILED"
    harness.close()


# --- after a crash, and by command ----------------------------------------------------------


def interrupted_unknown(harness: Harness, bank: Bank, key: str) -> str:
    """An unknown transfer in a run left RECOVERY_REQUIRED, as after a crash."""
    from agentic_harness_core.core.models import HARNESS_ACTOR
    from agentic_harness_core.core.runs import transition_run

    run = harness.create_run("payer")
    with harness.store.transaction() as tx:
        transition_run(tx, run, RunState.RUNNING, actor=HARNESS_ACTOR)
    bank.hang_after_booking = True
    agent = Principal(kind=ActorKind.AGENT, id="payer")
    result = asyncio.run(harness.gateway.call(run.id, "transfer", ORDER, agent=agent,
                                              idempotency_key=key))  # fmt: skip
    bank.hang_after_booking = False
    assert result.status is GatewayStatus.OUTCOME_UNKNOWN
    with harness.store.transaction() as tx:
        stored = tx.runs.get(id=run.id)
        assert stored is not None
        transition_run(tx, stored, RunState.RECOVERY_REQUIRED, actor=HARNESS_ACTOR,
                       failure_reason="process stopped")  # fmt: skip
    return result.action_execution_id or ""


def test_reconcile_all_settles_every_open_action_and_ends_interrupted_runs(
    tmp_path: Path,
) -> None:
    harness, bank = build(tmp_path / "h.db")
    found = interrupted_unknown(harness, bank, "inv-1")  # its process "crashed"
    missing = unknown_transfer(harness, bank, key="inv-2")
    del bank.ledger["inv-2"]

    outcomes = asyncio.run(harness.reconcile_all())
    assert {o.execution_id: o.state for o in outcomes} == {
        found: ActionState.SUCCEEDED,
        missing: ActionState.FAILED,
    }
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=found)
        run = tx.runs.get(id=execution.run_id) if execution else None
    assert run is not None and run.state is RunState.FAILED
    assert run.failure_reason == "the run was interrupted; its actions were reconciled"
    assert asyncio.run(harness.reconcile_all()) == []
    assert asyncio.run(harness.reconcile_all(agent="other")) == []
    harness.close()


def test_a_reconcile_command_is_applied_by_the_agent_process(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, bank = build(db)
    execution_id = unknown_transfer(harness, bank)
    cli = Harness.sqlite(db)  # another process: no reconcilers here
    command = cli.commands.reconcile(execution_id, OPERATOR)
    assert command.status is CommandStatus.PENDING
    assert cli.commands.apply_pending() == []  # it can't reconcile; left for the agent
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=execution_id)
        events = [e.type for e in tx.events.list_for_run(execution.run_id if execution else "")]
    assert EventType.RECONCILIATION_REQUESTED in events

    (other_call,) = call(harness, (ORDER, None))  # any governed call applies it
    assert other_call.status is GatewayStatus.SUCCEEDED
    assert state_of(harness, execution_id) is ActionState.SUCCEEDED
    stored = harness.commands.get(command.id)
    assert stored is not None and stored.status is CommandStatus.APPLIED
    cli.close()
    harness.close()


def test_reconcile_all_applies_pending_commands_too(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    execution_id = unknown_transfer(harness, bank)
    command = harness.commands.reconcile(execution_id, OPERATOR)
    asyncio.run(harness.reconcile_all())
    stored = harness.commands.get(command.id)
    assert stored is not None and stored.status is CommandStatus.APPLIED
    harness.close()


def test_a_reconcile_command_that_cannot_settle_is_rejected_with_the_reason(
    tmp_path: Path,
) -> None:
    harness, bank = build(tmp_path / "h.db")
    execution_id = unknown_transfer(harness, bank)
    bank.down_for_lookups = True
    command = harness.commands.reconcile(execution_id, OPERATOR)
    asyncio.run(harness.reconcile_pending())
    stored = harness.commands.get(command.id)
    assert stored is not None and stored.status is CommandStatus.REJECTED
    assert stored.rejection_reason is not None and "unreachable" in stored.rejection_reason
    harness.close()


def test_reconcile_commands_need_a_known_execution(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    with pytest.raises(HarnessError, match="unknown action execution"):
        harness.commands.reconcile("nope", OPERATOR)
    harness.close()


def test_pending_commands_for_actions_without_a_reconciler_here_are_left(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, bank = build(db)
    execution_id = unknown_transfer(harness, bank)
    command = harness.commands.reconcile(execution_id, OPERATOR)
    plain = Harness.sqlite(db)  # knows no reconcilers
    asyncio.run(plain.reconcile_pending())
    stored = plain.commands.get(command.id)
    assert stored is not None and stored.status is CommandStatus.PENDING
    plain.close()
    harness.close()


# --- retries --------------------------------------------------------------------------------


def test_a_definite_failure_is_retried_up_to_max_retries(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", max_retries=1)
    bank.refuse = True
    first, retry, too_many = call(harness, (ORDER, "inv-1"), (ORDER, "inv-1"), (ORDER, "inv-1"))
    assert first.status is retry.status is GatewayStatus.FAILED
    assert not retry.duplicate and retry.idempotency_key == "inv-1#2"  # a new attempt
    assert too_many.status is GatewayStatus.FAILED and too_many.duplicate
    assert bank.calls == 2
    harness.close()


def test_a_successful_retry_answers_later_duplicates(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", max_retries=2)
    bank.refuse = True
    (first,) = call(harness, (ORDER, "inv-1"))
    bank.refuse = False
    retry, again = call(harness, (ORDER, "inv-1"), (ORDER, "inv-1"))
    assert first.status is GatewayStatus.FAILED
    assert retry.status is GatewayStatus.SUCCEEDED and retry.result == {"reference": "inv-1#2"}
    assert again.status is GatewayStatus.SUCCEEDED and again.duplicate
    assert again.result == retry.result
    assert bank.calls == 2
    harness.close()


def test_an_unknown_outcome_is_never_retried_even_with_retries_allowed(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", max_retries=3)
    unknown_transfer(harness, bank)
    (again,) = call(harness, (ORDER, "inv-1"))
    assert again.status is GatewayStatus.OUTCOME_UNKNOWN
    assert bank.calls == 1
    harness.close()


def test_retries_count_against_the_run_budget(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", max_retries=5)
    harness.run_defaults = harness.run_defaults.model_copy(update={"max_retries": 1})
    bank.refuse = True
    results = call(harness, (ORDER, "inv-1"), (ORDER, "inv-1"), (ORDER, "inv-1"))
    assert [r.status for r in results] == [GatewayStatus.FAILED] * 2 + [GatewayStatus.DENIED]
    assert results[2].error is not None
    assert results[2].error.category is FailureCategory.BUDGET
    assert bank.calls == 2
    harness.close()


def test_a_retry_still_needs_the_same_arguments(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", max_retries=1)
    bank.refuse = True
    _, changed = call(harness, (ORDER, "inv-1"), ({"amount": 60, "to": "ACME"}, "inv-1"))
    assert changed.status is GatewayStatus.DENIED
    assert bank.calls == 1
    harness.close()


def test_a_reconciler_result_must_be_json(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db", reconciler=False)

    @harness.reconciler("transfer")
    async def odd(request: ReconcileRequest) -> Reconciliation:
        return Reconciliation.succeeded({"when": object()})  # type: ignore[dict-item]

    execution_id = unknown_transfer(harness, bank)
    outcome = asyncio.run(harness.reconcile(execution_id))
    assert outcome.state is ActionState.REQUIRES_RECONCILIATION
    assert outcome.reason == "the reconciler's result must be a JSON object"
    harness.close()


def test_an_interrupted_run_stays_open_while_any_action_is_unknown(tmp_path: Path) -> None:
    from agentic_harness_core.core.models import HARNESS_ACTOR
    from agentic_harness_core.core.runs import transition_run

    harness, bank = build(tmp_path / "h.db")

    @harness.action(timeout_seconds=0.05)
    async def refund(amount: int) -> dict[str, object]:
        """Never answers in time; no reconciler."""
        await asyncio.sleep(10)
        return {}

    harness.add_policy(Policy(name="refunds", action="refund"))
    run = harness.create_run("payer")
    with harness.store.transaction() as tx:
        transition_run(tx, run, RunState.RUNNING, actor=HARNESS_ACTOR)
    agent = Principal(kind=ActorKind.AGENT, id="payer")
    bank.hang_after_booking = True

    async def calls() -> str:
        sent = await harness.gateway.call(run.id, "transfer", ORDER, agent=agent)
        await harness.gateway.call(run.id, "refund", {"amount": 5}, agent=agent)
        return sent.action_execution_id or ""

    transfer_id = asyncio.run(calls())
    with harness.store.transaction() as tx:
        stored = tx.runs.get(id=run.id)
        assert stored is not None
        transition_run(tx, stored, RunState.RECOVERY_REQUIRED, actor=HARNESS_ACTOR)
    assert asyncio.run(harness.reconcile(transfer_id)).state is ActionState.SUCCEEDED
    with harness.store.read() as tx:
        after = tx.runs.get(id=run.id)
    assert after is not None and after.state is RunState.RECOVERY_REQUIRED  # refund still open
    harness.close()


def test_reconcile_pending_skips_other_commands_and_finish_is_once(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    run = harness.create_run("payer")
    cancel = harness.commands.cancel(run.id, OPERATOR, apply=False)
    assert asyncio.run(harness.reconcile_pending()) == []
    pending = harness.commands.get(cancel.id)
    assert pending is not None and pending.status is CommandStatus.PENDING
    applied = harness.commands.apply(cancel.id)
    again = harness.commands.finish(cancel.id, applied=False, reason="late")
    assert again.status is applied.status is CommandStatus.APPLIED  # unchanged
    harness.close()


def test_retries_are_unlimited_for_runs_without_a_budget(tmp_path: Path) -> None:
    from agentic_harness_core.core.budgets import charge_retry
    from agentic_harness_core.core.models import Run

    harness, _ = build(tmp_path / "h.db")
    with harness.store.transaction() as tx:
        assert charge_retry(tx, Run(agent_id="nobody")) is None
    harness.close()
