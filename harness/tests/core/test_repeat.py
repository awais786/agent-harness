"""Intentional repeats (H-36): `run.call(..., idempotency_key=key, repeat=N)`.

A key never runs twice (ADR-08). To do the same thing again on purpose, application code passes
`repeat=2`, `3`, ...: the call then uses key `<key>#N`, a new execution with the full rules and a
new approval, recorded as a repeat. The agent can't set it, and nothing repeats automatically.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import pytest

from agentic_harness_core import (
    ArgumentLimit,
    GatewayResult,
    Harness,
    OutcomeUnknownError,
    Policy,
    PolicyOutcome,
    current_idempotency_key,
)
from agentic_harness_core.core.enums import EventType
from agentic_harness_core.core.gateway import GatewayStatus

ORDER = {"amount": 50, "to": "ACME"}
BIG = {"amount": 500, "to": "ACME"}  # above 100: needs approval
HUGE = {"amount": 5000, "to": "ACME"}  # above 1000: denied


class Bank:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str | None]] = []
        self.fail_with: Exception | None = None


def build(db: Path) -> tuple[Harness, Bank]:
    harness = Harness.sqlite(db)
    harness.gateway.approval_poll_seconds = 0.01
    harness.register_agent(name="payer")
    harness.add_approver("alice")
    bank = Bank()

    @harness.action()
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money; the key goes to the bank as its client reference."""
        if bank.fail_with is not None:
            raise bank.fail_with
        bank.sent.append((amount, current_idempotency_key()))
        return {"sent": amount}

    harness.add_policy(Policy(name="payments", action="transfer", limits=(
        ArgumentLimit(argument="amount", max=100),  # above: approval
    )))  # fmt: skip
    harness.add_policy(Policy(name="ceiling", action="transfer", limits=(
        ArgumentLimit(argument="amount", max=1000, exceeded=PolicyOutcome.DENY),
    )))  # fmt: skip
    return harness, bank


Call = tuple[dict[str, object], str | None, int]


def call(
    harness: Harness, *calls: Call, decide: Literal["approve", "reject"] | None = None
) -> list[GatewayResult]:
    """Run the calls in one run; `decide` answers any approval they ask for."""

    async def answer(decision: Literal["approve", "reject"]) -> None:
        while True:
            for approval in harness.approvals.pending():
                harness.approvals.decide(approval.id, decision, "alice")
            await asyncio.sleep(0.01)

    async def main() -> list[GatewayResult]:
        answering = asyncio.create_task(answer(decide)) if decide else None
        try:
            async with harness.run(agent="payer") as run:
                return [
                    await run.call("transfer", args, idempotency_key=key, repeat=repeat)
                    for args, key, repeat in calls
                ]
        finally:
            if answering is not None:
                answering.cancel()

    return asyncio.run(main())


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[Harness, Bank]]:
    harness, bank = build(tmp_path / "h.db")
    yield harness, bank
    harness.close()


def test_repeat_2_runs_again_with_its_own_key(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    first, second = call(harness, (ORDER, "inv-1", 1), (ORDER, "inv-1", 2))
    assert first.status is second.status is GatewayStatus.SUCCEEDED
    assert not second.duplicate
    assert (first.idempotency_key, second.idempotency_key) == ("inv-1", "inv-1#2")
    assert (first.repeat, second.repeat) == (1, 2)
    assert bank.sent == [(50, "inv-1"), (50, "inv-1#2")]  # the action sees the repeat's key


def test_a_repeat_run_twice_is_a_duplicate(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    results = call(harness, (ORDER, "inv-1", 1), (ORDER, "inv-1", 2), (ORDER, "inv-1", 2))
    assert results[2].duplicate and results[2].status is GatewayStatus.SUCCEEDED
    assert results[2].repeat == 2  # so the application knows the next one is 3
    assert len(bank.sent) == 2


def test_each_repeat_needs_its_own_approval(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    first, second = call(harness, (BIG, "inv-1", 1), (BIG, "inv-1", 2), decide="approve")
    assert first.status is second.status is GatewayStatus.SUCCEEDED
    with harness.store.read() as tx:
        approvals = tx.approvals.find()
    assert len(approvals) == 2
    assert len(bank.sent) == 2


def test_after_a_reject_the_hint_says_how_to_repeat(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    rejected, again = call(harness, (BIG, "inv-1", 1), (BIG, "inv-1", 1), decide="reject")
    assert rejected.status is GatewayStatus.REJECTED
    assert again.duplicate and again.error is not None
    assert "repeat=2" in again.error.message
    (retry,) = call(harness, (BIG, "inv-1", 2), decide="approve")
    assert retry.status is GatewayStatus.SUCCEEDED
    assert bank.sent == [(500, "inv-1#2")]


def test_after_a_failure_the_hint_says_how_to_repeat(setup: tuple[Harness, Bank]) -> None:
    from agentic_harness_core import ExternalServiceError

    harness, bank = setup
    bank.fail_with = ExternalServiceError("bank said no")
    _, again = call(harness, (ORDER, "inv-1", 2), (ORDER, "inv-1", 2))
    assert again.error is not None and "repeat=3" in again.error.message


def test_a_rule_denies_every_repeat(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    results = call(harness, (HUGE, "inv-1", 1), (HUGE, "inv-1", 2), (HUGE, "inv-1", 3))
    assert [r.status for r in results] == [GatewayStatus.DENIED] * 3
    assert bank.sent == []


def test_an_unknown_outcome_blocks_a_repeat(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    bank.fail_with = OutcomeUnknownError("connection dropped after sending")
    first, repeat = call(harness, (ORDER, "inv-1", 1), (ORDER, "inv-1", 2))
    assert first.status is repeat.status is GatewayStatus.OUTCOME_UNKNOWN
    assert not repeat.duplicate  # refused by the unknown-outcome guard, not as a duplicate
    with harness.store.read() as tx:
        assert len(tx.action_executions.find()) == 1  # the repeat never got an execution


@pytest.mark.parametrize(
    ("key", "repeat", "message"),
    [
        ("inv-1", 0, "repeat must be an int of at least 1"),
        ("inv-1", -1, "repeat must be an int of at least 1"),
        ("inv-1", True, "repeat must be an int of at least 1"),
        (None, 2, "repeat needs an idempotency_key"),
    ],
)
def test_misuse_raises_at_once(
    setup: tuple[Harness, Bank], key: str | None, repeat: int, message: str
) -> None:
    harness, bank = setup
    with pytest.raises(ValueError, match=message):
        call(harness, (ORDER, key, repeat))
    assert bank.sent == []
    with harness.store.read() as tx:
        assert tx.action_executions.find() == []


def test_without_repeat_nothing_changes(setup: tuple[Harness, Bank]) -> None:
    harness, _ = setup

    async def main() -> GatewayResult:
        async with harness.run(agent="payer") as run:
            return await run.call("transfer", ORDER, idempotency_key="inv-1")  # no repeat=

    result = asyncio.run(main())
    assert result.idempotency_key == "inv-1" and result.repeat == 1
    with harness.store.read() as tx:
        (requested,) = [e for e in tx.events.find() if e.type == EventType.ACTION_REQUESTED]
    assert "repeat" not in requested.payload


def test_the_repeat_is_recorded(setup: tuple[Harness, Bank]) -> None:
    harness, _ = setup
    _, second = call(harness, (ORDER, "inv-1", 1), (ORDER, "inv-1", 2))
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=second.action_execution_id)
        events = tx.events.find(where={"action_execution_id": second.action_execution_id})
    assert execution is not None and execution.repeat == 2
    (requested,) = [e for e in events if e.type == EventType.ACTION_REQUESTED]
    assert requested.payload["repeat"] == 2


def test_the_derived_key_must_fit(setup: tuple[Harness, Bank]) -> None:
    harness, bank = setup
    (result,) = call(harness, (ORDER, "k" * 255, 2))  # 255 + "#2" is over 256
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None and "1 to 256 characters" in result.error.message
    assert bank.sent == []
