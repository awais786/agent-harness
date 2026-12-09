"""Idempotency and write-ahead execution (H-15, ADR-08).

Keys come from the application (`run.call(..., idempotency_key=...)`) or are derived by the
gateway; the agent never supplies one. A key is used once per action: a repeat returns the
stored result if the first attempt succeeded, and is refused otherwise. An action left in
EXECUTING by a crash becomes REQUIRES_RECONCILIATION at recovery and is never resent.
"""

import asyncio
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agentic_harness_core import (
    ExternalServiceError,
    Harness,
    OutcomeUnknownError,
    current_idempotency_key,
)
from agentic_harness_core.core.enums import (
    ActionState,
    EventType,
    FailureCategory,
    RunState,
)
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus, idempotency_key
from agentic_harness_core.core.models import ArgumentLimit, Policy

ORDER = {"amount": 50, "to": "ACME"}


class Bank:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str | None]] = []
        self.fail_with: Exception | None = None


def build(db: Path) -> tuple[Harness, Bank]:
    harness = Harness.sqlite(db)
    harness.register_agent(name="payer")
    harness.register_agent(name="other")
    bank = Bank()

    @harness.action()
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money; the key goes to the bank as its client reference."""
        if bank.fail_with is not None:
            raise bank.fail_with
        bank.sent.append((amount, current_idempotency_key()))
        return {"sent": amount, "reference": current_idempotency_key()}

    @harness.action(idempotency="required")
    async def place_order(symbol: str) -> dict[str, object]:
        """An action that may only run with an application key."""
        return {"placed": symbol}

    harness.add_policy(
        Policy(
            name="payments", action="transfer", limits=(ArgumentLimit(argument="amount", max=100),)
        )
    )
    harness.add_policy(Policy(name="orders", action="place_order"))
    return harness, bank


def call(
    harness: Harness, *calls: tuple[str, dict[str, object], str | None], agent: str = "payer"
) -> list[GatewayResult]:
    async def main() -> list[GatewayResult]:
        async with harness.run(agent=agent) as run:
            return [await run.call(a, args, idempotency_key=key) for a, args, key in calls]

    return asyncio.run(main())


# --- keys -----------------------------------------------------------------------------------


def test_derived_keys_make_identical_calls_distinct(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    first, second = call(harness, ("transfer", ORDER, None), ("transfer", ORDER, None))
    assert first.status is second.status is GatewayStatus.SUCCEEDED
    assert len(bank.sent) == 2  # two deliberate orders, two keys
    assert first.idempotency_key != second.idempotency_key
    assert not first.duplicate and not second.duplicate
    harness.close()


def test_the_derived_key_is_passed_to_the_action(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    (result,) = call(harness, ("transfer", ORDER, None))
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=result.action_execution_id or "")
    assert execution is not None
    assert execution.idempotency_key == idempotency_key(execution.run_id, "transfer", 1)
    assert bank.sent == [(50, execution.idempotency_key)]
    assert result.idempotency_key == execution.idempotency_key
    assert current_idempotency_key() is None  # only set while an action runs
    harness.close()


def test_an_application_key_is_stored_and_passed_through(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    (result,) = call(harness, ("transfer", ORDER, "invoice-42"))
    assert result.status is GatewayStatus.SUCCEEDED
    assert result.idempotency_key == "invoice-42"
    assert bank.sent == [(50, "invoice-42")]
    harness.close()


@pytest.mark.parametrize("key", ["", "x" * 257])
def test_invalid_application_keys_are_refused(tmp_path: Path, key: str) -> None:
    harness, bank = build(tmp_path / "h.db")
    (result,) = call(harness, ("transfer", ORDER, key))
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None and "idempotency key" in result.error.message
    assert bank.sent == []
    harness.close()


def test_required_idempotency_refuses_calls_without_an_application_key(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    without, with_key = call(
        harness, ("place_order", {"symbol": "PSO"}, None), ("place_order", {"symbol": "PSO"}, "o-1")
    )
    assert without.status is GatewayStatus.DENIED
    assert without.error is not None
    assert without.error.message == "place_order needs an idempotency key from the application"
    assert with_key.status is GatewayStatus.SUCCEEDED
    harness.close()


# --- duplicates -----------------------------------------------------------------------------


def test_a_duplicate_of_a_success_returns_the_stored_result_without_running(
    tmp_path: Path,
) -> None:
    harness, bank = build(tmp_path / "h.db")
    first, again = call(harness, ("transfer", ORDER, "inv-1"), ("transfer", ORDER, "inv-1"))
    assert again.status is GatewayStatus.SUCCEEDED
    assert again.duplicate and not first.duplicate
    assert again.result == first.result
    assert again.action_execution_id == first.action_execution_id
    assert len(bank.sent) == 1  # acceptance: not executed twice
    harness.close()


def test_duplicates_are_caught_across_runs_and_restarts(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, bank = build(db)
    call(harness, ("transfer", ORDER, "inv-1"))
    harness.close()
    restarted, bank_after = build(db)
    (again,) = call(restarted, ("transfer", ORDER, "inv-1"))
    assert again.status is GatewayStatus.SUCCEEDED and again.duplicate
    assert bank.sent and bank_after.sent == []
    restarted.close()


def test_a_duplicate_is_recorded_on_the_original_execution(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    first, _again = call(harness, ("transfer", ORDER, "inv-1"), ("transfer", ORDER, "inv-1"))
    run_id = first_run_id(harness)
    with harness.store.read() as tx:
        events = [
            e for e in tx.events.list_for_run(run_id)
            if e.action_execution_id == first.action_execution_id
            and e.type is EventType.ACTION_REQUESTED
        ]  # fmt: skip
    assert [e.payload.get("duplicate", False) for e in events] == [False, True]
    assert events[1].payload["outcome"] == "returned the stored result"
    harness.close()


def first_run_id(harness: Harness) -> str:
    with harness.store.read() as tx:
        return tx.runs.find(order_by="created_at")[0].id


def test_a_key_reused_with_different_arguments_is_refused(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    _, changed = call(
        harness, ("transfer", ORDER, "inv-1"), ("transfer", {"amount": 99, "to": "ACME"}, "inv-1")
    )
    assert changed.status is GatewayStatus.DENIED
    assert changed.error is not None
    assert (
        changed.error.message == "idempotency key inv-1 was already used with different arguments"
    )
    assert len(bank.sent) == 1
    harness.close()


def test_a_key_of_another_agent_is_refused(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    call(harness, ("transfer", ORDER, "inv-1"))
    (theirs,) = call(harness, ("transfer", ORDER, "inv-1"), agent="other")
    assert theirs.status is GatewayStatus.DENIED
    assert theirs.result is None  # nothing of the first agent's result leaks
    assert theirs.error is not None and "another agent" in theirs.error.message
    assert len(bank.sent) == 1
    harness.close()


def test_a_duplicate_of_a_failure_is_not_retried(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    bank.fail_with = ExternalServiceError("bank said no")
    first, again = call(harness, ("transfer", ORDER, "inv-1"), ("transfer", ORDER, "inv-1"))
    assert first.status is again.status is GatewayStatus.FAILED
    assert again.duplicate
    assert again.error is not None
    assert again.error.category is FailureCategory.EXTERNAL_SERVICE
    assert again.error.message.startswith("an earlier attempt with this key failed")
    harness.close()


def test_a_duplicate_of_an_unknown_outcome_is_refused_until_reconciled(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    bank.fail_with = OutcomeUnknownError("connection dropped after sending")
    first, again = call(harness, ("transfer", ORDER, "inv-1"), ("transfer", ORDER, "inv-1"))
    assert first.status is again.status is GatewayStatus.OUTCOME_UNKNOWN
    assert again.error is not None
    assert again.error.category is FailureCategory.UNKNOWN_EXTERNAL_OUTCOME
    assert "must be reconciled" in again.error.message
    harness.close()


def test_a_duplicate_of_a_call_that_never_ran_is_refused(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")
    big = {"amount": 500, "to": "ACME"}
    first, again = call(harness, ("transfer", big, "inv-1"), ("transfer", big, "inv-1"))
    assert first.status is GatewayStatus.EXPIRED  # no approvers registered
    assert again.status is GatewayStatus.DENIED and again.duplicate
    assert again.error is not None
    assert again.error.message == (
        "an earlier attempt with this key ended EXPIRED; use a new key to try again"
    )
    assert bank.sent == []
    harness.close()


def test_a_duplicate_while_the_first_is_running_is_refused(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    started, release = asyncio.Event(), asyncio.Event()

    @harness.action()
    async def slow(n: int) -> dict[str, object]:
        """Takes a while."""
        started.set()
        await release.wait()
        return {"n": n}

    harness.add_policy(Policy(name="slow", action="slow"))

    async def main() -> tuple[GatewayResult, GatewayResult]:
        async with harness.run(agent="payer") as run:
            first = asyncio.create_task(run.call("slow", {"n": 1}, idempotency_key="k"))
            await started.wait()
            again = await run.call("slow", {"n": 1}, idempotency_key="k")
            release.set()
            return await first, again

    first, again = asyncio.run(main())
    assert first.status is GatewayStatus.SUCCEEDED
    assert again.status is GatewayStatus.DENIED
    assert again.error is not None and "still in progress" in again.error.message
    harness.close()


# --- crashes and recovery -------------------------------------------------------------------

CRASHING_AGENT = textwrap.dedent(
    """
    import asyncio, os, sys
    from agentic_harness_core import Harness
    from agentic_harness_core.core.models import ArgumentLimit, Policy

    harness = Harness.sqlite(sys.argv[1])
    harness.register_agent(name="payer")

    @harness.action()
    async def transfer(amount: int, to: str) -> dict:
        os._exit(17)  # the process dies after EXECUTING was committed

    harness.add_policy(Policy(name="payments", action="transfer",
                              limits=(ArgumentLimit(argument="amount", max=100),)))

    async def main():
        async with harness.run(agent="payer") as run:
            await run.call("transfer", {"amount": 50, "to": "ACME"}, idempotency_key="inv-9")

    asyncio.run(main())
    """
)


def crash(tmp_path: Path) -> Path:
    db = tmp_path / "h.db"
    script = tmp_path / "agent.py"
    script.write_text(CRASHING_AGENT)
    done = subprocess.run([sys.executable, str(script), str(db)], check=False, timeout=60)  # noqa: S603 - our own script
    assert done.returncode == 17
    return db


def test_a_crash_after_the_write_ahead_commit_requires_reconciliation(tmp_path: Path) -> None:
    db = crash(tmp_path)
    harness, bank = build(db)
    (found,) = harness.recover()

    assert found.state is ActionState.REQUIRES_RECONCILIATION
    assert found.failure_category is FailureCategory.UNKNOWN_EXTERNAL_OUTCOME
    assert found.failure_message is not None and "may have taken effect" in found.failure_message
    with harness.store.read() as tx:
        run = tx.runs.get(id=found.run_id)
    assert run is not None and run.state is RunState.RECOVERY_REQUIRED
    assert harness.recover() == []  # idempotent

    (again,) = call(harness, ("transfer", ORDER, "inv-9"))  # never resent blindly
    assert again.status is GatewayStatus.OUTCOME_UNKNOWN
    assert bank.sent == []
    harness.close()


def test_before_recovery_an_interrupted_attempt_still_blocks_its_key(tmp_path: Path) -> None:
    db = crash(tmp_path)
    harness, bank = build(db)
    (again,) = call(harness, ("transfer", ORDER, "inv-9"))
    assert again.status is GatewayStatus.DENIED
    assert again.error is not None
    assert "still in progress, or was interrupted" in again.error.message
    assert bank.sent == []
    harness.close()


def test_recover_can_be_limited_to_one_agent(tmp_path: Path) -> None:
    db = crash(tmp_path)
    harness, _ = build(db)
    assert harness.recover(agent="other") == []
    assert len(harness.recover(agent="payer")) == 1
    harness.close()


def test_recover_never_touches_this_process_s_running_actions(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    started, release = asyncio.Event(), asyncio.Event()

    @harness.action()
    async def slow(n: int) -> dict[str, object]:
        """Takes a while."""
        started.set()
        await release.wait()
        return {"n": n}

    harness.add_policy(Policy(name="slow", action="slow"))

    async def main() -> tuple[GatewayResult, int]:
        async with harness.run(agent="payer") as run:
            task = asyncio.create_task(run.call("slow", {"n": 1}))
            await started.wait()
            recovered = len(harness.recover())
            release.set()
            return await task, recovered

    result, recovered = asyncio.run(main())
    assert recovered == 0
    assert result.status is GatewayStatus.SUCCEEDED
    harness.close()


def test_recovery_keeps_a_run_that_was_ended_after_the_crash(tmp_path: Path) -> None:
    from agentic_harness_core.core.enums import ActorKind, Channel
    from agentic_harness_core.core.models import Principal

    db = crash(tmp_path)
    harness, _ = build(db)
    run_id = first_run_id(harness)
    operator = Principal(kind=ActorKind.HUMAN, id="ops", channel=Channel.CLI)
    harness.commands.cancel(run_id, operator)
    (found,) = harness.recover()
    assert found.state is ActionState.REQUIRES_RECONCILIATION  # still needs settling
    with harness.store.read() as tx:
        run = tx.runs.get(id=run_id)
    assert run is not None and run.state is RunState.CANCELLED
    harness.close()


def test_the_key_is_set_only_while_the_action_runs(tmp_path: Path) -> None:
    harness, bank = build(tmp_path / "h.db")

    async def main() -> tuple[str | None, str | None]:
        async with harness.run(agent="payer") as run:
            await run.call("transfer", ORDER, idempotency_key="inv-1")
            after_success = current_idempotency_key()  # same task as the call
            bank.fail_with = ExternalServiceError("down")
            await run.call("transfer", ORDER, idempotency_key="inv-2")
            return after_success, current_idempotency_key()

    assert asyncio.run(main()) == (None, None)
    assert harness.gateway._in_flight == set()  # nothing is left marked as running
    harness.close()
