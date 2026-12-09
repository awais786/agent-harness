"""Command records (H-18, ADR-01).

The CLI and the API never call into the agent process: they write command records to the
shared database. A cancel takes effect at once (the agent's next governed call is refused,
and a waiting call stops). An approve/reject goes through the same `decide()` path as H-13;
it is applied by the writer if it knows the approver's key, otherwise by the agent's gateway
at its next boundary. Every command is applied at most once and is audited.
"""

import asyncio
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core.approvals import new_private_key, public_key_text, sign_decision
from agentic_harness_core.core.enums import (
    ActionState,
    ActorKind,
    ApprovalStatus,
    Channel,
    CommandStatus,
    CommandType,
    EventType,
    RunState,
)
from agentic_harness_core.core.errors import HarnessError
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus
from agentic_harness_core.core.models import Approval, ArgumentLimit, Policy, Principal

ALICE = new_private_key()
OPERATOR = Principal(kind=ActorKind.HUMAN, id="ops", channel=Channel.CLI)
BIG = {"amount": 500, "to": "ACME"}
LIMIT = 10


def agent_harness(db: Path, *, approvers: bool = True) -> tuple[Harness, list[int]]:
    """The agent's process: owns the actions, and verifies decisions."""
    harness = Harness.sqlite(db)
    harness.gateway.approval_poll_seconds = 0.01
    harness.register_agent(name="payer")
    if approvers:
        harness.add_approver("alice", public_key_text(ALICE))
    sent: list[int] = []

    @harness.action()
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money."""
        sent.append(amount)
        return {"sent": amount}

    harness.add_policy(
        Policy(
            name="payments", action="transfer", limits=(ArgumentLimit(argument="amount", max=100),)
        )
    )
    return harness, sent


def cli(db: Path, *, approvers: bool = False) -> Harness:
    """Another process sharing the database, like the CLI."""
    harness = Harness.sqlite(db)
    if approvers:
        harness.add_approver("alice", public_key_text(ALICE))
    return harness


async def pending_approval(harness: Harness) -> Approval:
    for _ in range(500):
        found = harness.approvals.pending()
        if found:
            return found[0]
        await asyncio.sleep(0.005)
    raise AssertionError("no approval was requested")


def events(harness: Harness, run_id: str) -> list[EventType]:
    with harness.store.read() as tx:
        return [e.type for e in tx.events.list_for_run(run_id)]


# --- cancel ---------------------------------------------------------------------------------


def test_cancel_from_another_process_stops_further_actions(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = agent_harness(db)
    other = cli(db)

    async def main() -> tuple[str, list[GatewayResult]]:
        async with harness.run(agent="payer") as run:
            first = await run.call("transfer", {"amount": 5, "to": "ACME"})
            command = other.commands.cancel(run.id, OPERATOR)
            assert command.status is CommandStatus.APPLIED
            second = await run.call("transfer", {"amount": 6, "to": "ACME"})
            return run.id, [first, second]

    run_id, (first, second) = asyncio.run(main())  # leaving the block raises nothing
    assert first.status is GatewayStatus.SUCCEEDED
    assert second.status is GatewayStatus.DENIED
    assert second.error is not None and second.error.message == "run is CANCELLED"
    assert sent == [5]
    with harness.store.read() as tx:
        run = tx.runs.get(id=run_id)
    assert run is not None and run.state is RunState.CANCELLED
    types = events(harness, run_id)
    assert types.index(EventType.RUN_CANCEL_REQUESTED) < types.index(EventType.RUN_CANCELLED)
    assert EventType.COMMAND_APPLIED in types
    other.close()
    harness.close()


def test_a_written_cancel_is_applied_at_the_next_gateway_call(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = agent_harness(db)
    other = cli(db)

    async def main() -> GatewayResult:
        async with harness.run(agent="payer") as run:
            command = other.commands.cancel(run.id, OPERATOR, apply=False)
            assert command.status is CommandStatus.PENDING
            return await run.call("transfer", {"amount": 5, "to": "ACME"})

    result = asyncio.run(main())
    assert result.status is GatewayStatus.DENIED
    assert sent == []
    assert other.commands.pending() == []
    other.close()
    harness.close()


def test_cancelling_an_ended_run_is_refused_and_recorded(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, _ = agent_harness(db)

    async def main() -> str:
        async with harness.run(agent="payer") as run:
            return run.id

    run_id = asyncio.run(main())
    command = harness.commands.cancel(run_id, OPERATOR)
    assert command.status is CommandStatus.REJECTED
    assert command.rejection_reason == "run is COMPLETED"
    assert EventType.COMMAND_RECEIVED in events(harness, run_id)
    harness.close()


def test_cancel_of_an_unknown_run(tmp_path: Path) -> None:
    harness, _ = agent_harness(tmp_path / "h.db")
    with pytest.raises(HarnessError, match="unknown run"):
        harness.commands.cancel("no-such-run", OPERATOR)
    harness.close()


def test_commands_are_applied_once(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, _ = agent_harness(db)
    run = harness.create_run("payer")
    command = harness.commands.cancel(run.id, OPERATOR, apply=False)
    assert [c.id for c in harness.commands.apply_pending()] == [command.id]
    assert harness.commands.apply_pending() == []
    assert harness.commands.apply(command.id).status is CommandStatus.APPLIED  # no-op
    stored = harness.commands.get(command.id)
    assert stored is not None and stored.status is CommandStatus.APPLIED  # unchanged
    harness.close()


def test_apply_of_an_unknown_command(tmp_path: Path) -> None:
    harness, _ = agent_harness(tmp_path / "h.db")
    with pytest.raises(HarnessError, match="unknown command"):
        harness.commands.apply("nope")
    harness.close()


def test_cancel_stops_a_call_waiting_for_approval(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = agent_harness(db)
    other = cli(db)

    async def main() -> tuple[GatewayResult, Approval]:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            other.commands.cancel(run.id, OPERATOR)
            return await asyncio.wait_for(call, LIMIT), approval

    result, approval = asyncio.run(main())
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None and result.error.message == "run is CANCELLED"
    assert sent == []
    stored = harness.approvals.get(approval.id)
    assert stored is not None and stored.status is ApprovalStatus.EXPIRED  # withdrawn
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=approval.action_execution_id)
    assert execution is not None and execution.state is ActionState.CANCELLED
    other.close()
    harness.close()


# --- approve / reject -----------------------------------------------------------------------


def test_a_decision_written_by_a_process_without_keys_is_applied_by_the_gateway(
    tmp_path: Path,
) -> None:
    db = tmp_path / "h.db"
    harness, sent = agent_harness(db)
    other = cli(db, approvers=False)

    async def main() -> GatewayResult:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            command = other.commands.decide(sign_decision(ALICE, approval, "approve", "alice"))
            assert command.status is CommandStatus.PENDING  # this process can't verify it
            return await asyncio.wait_for(call, LIMIT)

    result = asyncio.run(main())
    assert result.status is GatewayStatus.SUCCEEDED
    assert sent == [500]
    (command,) = harness.commands.find()
    assert command.type is CommandType.APPROVE and command.status is CommandStatus.APPLIED
    other.close()
    harness.close()


def test_a_process_with_the_key_applies_the_decision_itself(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = agent_harness(db)
    other = cli(db, approvers=True)

    async def main() -> GatewayResult:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            command = other.commands.decide(sign_decision(ALICE, approval, "reject", "alice"))
            assert command.status is CommandStatus.APPLIED
            return await asyncio.wait_for(call, LIMIT)

    result = asyncio.run(main())
    assert result.status is GatewayStatus.REJECTED
    assert sent == []
    other.close()
    harness.close()


def test_a_bad_decision_command_is_rejected_by_the_gateway(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = agent_harness(db)
    other = cli(db)
    mallory = new_private_key()

    async def main() -> tuple[GatewayResult, str]:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            command = other.commands.decide(sign_decision(mallory, approval, "approve", "alice"))
            for _ in range(500):  # the gateway picks it up while waiting
                if harness.commands.get(command.id).status is not CommandStatus.PENDING:  # type: ignore[union-attr]
                    break
                await asyncio.sleep(0.005)
            harness.approvals.decide(sign_decision(ALICE, approval, "reject", "alice"))
            return await asyncio.wait_for(call, LIMIT), command.id

    result, command_id = asyncio.run(main())
    stored = harness.commands.get(command_id)
    assert stored is not None and stored.status is CommandStatus.REJECTED
    assert stored.rejection_reason == "invalid signature"
    assert result.status is GatewayStatus.REJECTED  # the forged approve never counted
    assert sent == []
    other.close()
    harness.close()


def test_decision_for_an_unknown_approval(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, _ = agent_harness(db)
    harness.gateway.wait_for_approval = False

    async def main() -> str | None:
        async with harness.run(agent="payer") as run:
            return (await run.call("transfer", BIG)).approval_id

    approval = harness.approvals.get(asyncio.run(main()) or "")
    assert approval is not None
    signed = sign_decision(ALICE, approval, "approve", "alice").model_copy(
        update={"approval_id": "nope"}
    )
    with pytest.raises(HarnessError, match="unknown approval"):
        harness.commands.decide(signed)
    harness.close()


def test_pending_and_find_filter_by_run(tmp_path: Path) -> None:
    harness, _ = agent_harness(tmp_path / "h.db")
    one, two = harness.create_run("payer"), harness.create_run("payer")
    harness.commands.cancel(one.id, OPERATOR, apply=False)
    harness.commands.cancel(two.id, OPERATOR, apply=False)
    assert [c.run_id for c in harness.commands.pending(one.id)] == [one.id]
    assert len(harness.commands.find()) == 2
    applied = harness.commands.apply_pending(two.id)
    assert [c.run_id for c in applied] == [two.id]
    assert [c.run_id for c in harness.commands.pending()] == [one.id]
    harness.close()


def test_a_process_without_the_key_leaves_a_decision_pending(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, _ = agent_harness(db)
    harness.gateway.wait_for_approval = False
    other = cli(db, approvers=False)

    async def main() -> str | None:
        async with harness.run(agent="payer") as run:
            return (await run.call("transfer", BIG)).approval_id

    approval = harness.approvals.get(asyncio.run(main()) or "")
    assert approval is not None
    command = other.commands.decide(sign_decision(ALICE, approval, "approve", "alice"))
    assert other.commands.apply_pending() == []  # can't verify: left for the gateway
    assert other.commands.get(command.id).status is CommandStatus.PENDING  # type: ignore[union-attr]
    other.close()
    harness.close()


def test_reconcile_commands_are_refused_until_reconciliation_exists(tmp_path: Path) -> None:
    from agentic_harness_core.core.events import record_event
    from agentic_harness_core.core.models import Command

    harness, _ = agent_harness(tmp_path / "h.db")
    run = harness.create_run("payer")
    command = Command(type=CommandType.RECONCILE, run_id=run.id, target_id=run.id,
                      principal=OPERATOR)  # fmt: skip
    with harness.store.transaction() as tx:
        tx.commands.insert(command)
        record_event(tx, type=EventType.COMMAND_RECEIVED, run=run, actor=OPERATOR)
    result = harness.commands.apply(command.id)
    assert result.status is CommandStatus.REJECTED
    assert result.rejection_reason == "reconcile commands are not supported yet"
    harness.close()


def test_a_stale_read_cannot_apply_a_command_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentic_harness_core.core.enums import CommandStatus as Status
    from agentic_harness_core.core.models import Command
    from agentic_harness_core.core.storage import sqlite as sqlite_store

    harness, _ = agent_harness(tmp_path / "h.db")
    run = harness.create_run("payer")
    applied = harness.commands.cancel(run.id, OPERATOR)
    assert applied.status is Status.APPLIED
    real_get = sqlite_store._Repository.get
    stale_reads = [True]  # only the first read of the command is stale

    def get(self: object, **key: object) -> object:
        found = real_get(self, **key)  # type: ignore[arg-type]
        if isinstance(found, Command) and stale_reads:
            stale_reads.pop()
            return found.model_copy(update={"status": Status.PENDING, "applied_at": None})
        return found

    monkeypatch.setattr(sqlite_store._Repository, "get", get)
    again = harness.commands.apply(applied.id)  # sees PENDING; the run is already CANCELLED
    monkeypatch.undo()
    assert again.status is Status.APPLIED  # the stored outcome wins
    stored = harness.commands.get(applied.id)
    assert stored is not None and stored.status is Status.APPLIED
    harness.close()
