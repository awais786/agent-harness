"""Approval wait (H-14, ADR-07: block mode).

A call that needs approval waits, polling, until the approval is decided or expires. On
approval the action runs (after the decision is verified) and the agent gets its result;
on rejection or expiry the agent gets a structured `rejected` / `expired` result and
nothing runs. While it waits the run is WAITING_APPROVAL, and it resumes afterwards.
"""

import asyncio
import contextlib
import json
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from agentic_harness_core import Harness, RunContext
from agentic_harness_core.connectors.tool_schema import dispatch_openai
from agentic_harness_core.core.approvals import DecisionResult
from agentic_harness_core.core.enums import (
    ActionState,
    ApprovalStatus,
    CommandStatus,
    EventType,
    FailureCategory,
    RunState,
)
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus
from agentic_harness_core.core.models import (
    HARNESS_ACTOR,
    Approval,
    ArgumentLimit,
    Policy,
)
from agentic_harness_core.core.runs import transition_run

BIG = {"amount": 500, "to": "ACME"}
LIMIT = 10  # seconds: no waiting call in these tests may take longer


def build(db: Path, *, timeout: float = 30, approvers: bool = True) -> tuple[Harness, list[int]]:
    harness = Harness.sqlite(db, approval_timeout_seconds=timeout)
    harness.gateway.approval_poll_seconds = 0.01
    harness.register_agent(name="payer")
    if approvers:
        harness.add_approver("alice")
    sent: list[int] = []

    @harness.action()
    async def transfer(amount: int, to: str) -> dict[str, object]:
        """Send money."""
        sent.append(amount)
        return {"sent": amount, "to": to}

    harness.add_policy(
        Policy(
            name="payments", action="transfer", limits=(ArgumentLimit(argument="amount", max=100),)
        )
    )
    return harness, sent


async def pending_approval(harness: Harness) -> Approval:
    for _ in range(500):
        found = harness.approvals.pending()
        if found:
            return found[0]
        await asyncio.sleep(0.005)
    raise AssertionError("no approval was requested")


Step = Callable[[Harness, Approval, RunContext], Awaitable[object] | object]


def scenario(
    harness: Harness, step: Step, *, max_executions: int | None = None
) -> tuple[GatewayResult, str, RunState]:
    """The agent asks for a big transfer; `step` runs while the call is waiting."""

    async def main() -> tuple[GatewayResult, str, RunState]:
        async with harness.run(agent="payer", max_executions=max_executions) as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            assert run.run.id == approval.run_id
            with harness.store.read() as tx:
                stored_run = tx.runs.get(id=run.id)
            assert stored_run is not None and stored_run.state is RunState.WAITING_APPROVAL
            outcome = step(harness, approval, run)
            if asyncio.iscoroutine(outcome):
                await outcome
            result = await asyncio.wait_for(call, LIMIT)  # a hang is a failure
            with harness.store.read() as tx:
                after = tx.runs.get(id=run.id)
            assert after is not None
            return result, approval.id, after.state

    return asyncio.run(main())


def approve(harness: Harness, approval: Approval, run: RunContext) -> DecisionResult:
    result = harness.approvals.decide(approval.id, "approve", "alice")
    assert result.applied
    return result


def reject(harness: Harness, approval: Approval, run: RunContext) -> DecisionResult:
    result = harness.approvals.decide(approval.id, "reject", "alice")
    assert result.applied
    return result


def action_of(harness: Harness, approval_id: str) -> tuple[ActionState, FailureCategory | None]:
    with harness.store.read() as tx:
        approval = tx.approvals.get(id=approval_id)
        assert approval is not None
        execution = tx.action_executions.get(id=approval.action_execution_id)
    assert execution is not None
    return execution.state, execution.failure_category


# --- the three outcomes ---------------------------------------------------------------------


def test_approved_while_waiting_runs_the_action(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")
    result, approval_id, run_state = scenario(harness, approve)

    assert result.status is GatewayStatus.SUCCEEDED
    assert result.result == {"sent": 500, "to": "ACME"}
    assert result.approval_id == approval_id
    assert sent == [500]
    assert run_state is RunState.RUNNING  # resumed
    assert action_of(harness, approval_id) == (ActionState.SUCCEEDED, None)
    with harness.store.read() as tx:
        approval = tx.approvals.get(id=approval_id)
        assert approval is not None
        types = [e.type for e in tx.events.list_for_run(approval.run_id)]
    assert types.index(EventType.RUN_WAITING_APPROVAL) < types.index(EventType.ACTION_APPROVED)
    assert types.index(EventType.ACTION_APPROVED) < types.index(EventType.RUN_RESUMED)
    assert types.index(EventType.RUN_RESUMED) < types.index(EventType.ACTION_STARTED)
    harness.close()


def test_rejected_while_waiting_returns_rejected_and_runs_nothing(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")
    result, approval_id, run_state = scenario(harness, reject)

    assert result.status is GatewayStatus.REJECTED
    assert result.error is not None
    assert result.error.category is FailureCategory.APPROVAL_REJECTED
    assert result.error.message == "rejected by alice"
    assert sent == []
    assert run_state is RunState.RUNNING
    assert action_of(harness, approval_id) == (
        ActionState.REJECTED, FailureCategory.APPROVAL_REJECTED,
    )  # fmt: skip
    harness.close()


def test_not_decided_in_time_returns_expired(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db", timeout=0.2)
    started = time.monotonic()
    result, approval_id, run_state = scenario(harness, lambda *_: None)

    assert time.monotonic() - started >= 0.2
    assert result.status is GatewayStatus.EXPIRED
    assert result.error is not None
    assert result.error.category is FailureCategory.APPROVAL_EXPIRED
    assert sent == []
    assert run_state is RunState.RUNNING
    assert harness.approvals.get(approval_id).status is ApprovalStatus.EXPIRED  # type: ignore[union-attr]
    harness.close()


def test_without_any_approver_the_request_expires_at_once(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db", timeout=30, approvers=False)

    async def main() -> GatewayResult:
        async with harness.run(agent="payer") as run:
            return await run.call("transfer", BIG)

    started = time.monotonic()
    result = asyncio.run(main())
    assert time.monotonic() - started < 5  # did not wait out the 30 s
    assert result.status is GatewayStatus.EXPIRED
    assert result.error is not None
    assert "no approvers are registered" in result.error.message
    assert "amount above 100" in result.error.message
    assert sent == []
    harness.close()


def test_the_run_goes_on_after_a_decision(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")

    async def main() -> list[GatewayResult]:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            reject(harness, await pending_approval(harness), run)
            first = await asyncio.wait_for(call, LIMIT)
            second = await run.call("transfer", {"amount": 5, "to": "ACME"})
            return [first, second]

    first, second = asyncio.run(main())
    assert (first.status, second.status) == (GatewayStatus.REJECTED, GatewayStatus.SUCCEEDED)
    assert sent == [5]
    harness.close()


# --- safety ---------------------------------------------------------------------------------


def test_an_approval_forged_in_the_database_is_not_executed(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = build(db)

    def forge(harness: Harness, approval: Approval, run: RunContext) -> None:
        conn = sqlite3.connect(db)
        with conn:
            conn.execute(
                """UPDATE approvals SET status = 'APPROVED', data = json_set(data,
                     '$.status', 'APPROVED',
                     '$.decided_by', json('{"kind": "human", "id": "mallory", "channel": "cli"}'),
                     '$.decided_at', '2026-12-09T10:00:00Z')
                   WHERE id = ?""",
                (approval.id,),
            )
        conn.close()

    result, approval_id, run_state = scenario(harness, forge)
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None
    assert result.error.category is FailureCategory.AUTHORIZATION
    assert result.error.message == "approval failed verification: not executed"
    assert sent == []
    assert run_state is RunState.RUNNING
    assert action_of(harness, approval_id) == (
        ActionState.CANCELLED, FailureCategory.AUTHORIZATION,
    )  # fmt: skip
    harness.close()


def test_arguments_changed_after_approval_are_not_executed(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, sent = build(db)

    def approve_then_tamper(harness: Harness, approval: Approval, run: RunContext) -> None:
        approve(harness, approval, run)
        conn = sqlite3.connect(db)  # before the waiting call looks again
        with conn:
            conn.execute("UPDATE sensitive_arguments SET data = replace(data, '500', '50000')")
        conn.close()

    result, approval_id, _ = scenario(harness, approve_then_tamper)
    assert result.status is GatewayStatus.DENIED
    assert sent == []
    assert action_of(harness, approval_id)[0] is ActionState.CANCELLED
    harness.close()


def test_the_run_ended_elsewhere_while_waiting(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")

    def cancel_then_approve(harness: Harness, approval: Approval, run: RunContext) -> None:
        with harness.store.transaction() as tx:
            stored = tx.runs.get(id=approval.run_id)
            assert stored is not None
            transition_run(tx, stored, RunState.CANCELLED, actor=HARNESS_ACTOR)
        approve(harness, approval, run)

    result, approval_id, run_state = scenario(harness, cancel_then_approve)
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None and result.error.message == "run is CANCELLED"
    assert sent == []
    assert run_state is RunState.CANCELLED
    assert action_of(harness, approval_id)[0] is ActionState.CANCELLED
    harness.close()


def test_the_execution_budget_still_applies_after_approval(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")
    result, approval_id, _ = scenario(harness, approve, max_executions=0)
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None and result.error.category is FailureCategory.BUDGET
    assert sent == []
    assert action_of(harness, approval_id) == (ActionState.CANCELLED, FailureCategory.BUDGET)
    harness.close()


def test_cancelling_the_waiting_agent_withdraws_the_request(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")
    seen: dict[str, str] = {}

    async def main() -> None:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            seen["approval"] = (await pending_approval(harness)).id
            seen["run"] = run.id
            call.cancel()
            await call

    with contextlib.suppress(asyncio.CancelledError):
        asyncio.run(main())
    approval = harness.approvals.get(seen["approval"])
    assert approval is not None and approval.status is ApprovalStatus.EXPIRED
    assert harness.approvals.pending() == []
    assert action_of(harness, seen["approval"]) == (ActionState.CANCELLED, None)
    refused = harness.approvals.decide(approval.id, "approve", "alice")
    assert refused == DecisionResult(applied=False, reason="approval is already EXPIRED")
    assert sent == []
    harness.close()


def test_a_request_no_longer_waiting_cannot_be_decided(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    harness, _ = build(db)
    harness.gateway.wait_for_approval = False  # leave the request pending, nobody waiting

    async def main() -> str | None:
        async with harness.run(agent="payer") as run:
            return (await run.call("transfer", BIG)).approval_id

    approval_id = asyncio.run(main())
    assert approval_id is not None
    approval = harness.approvals.get(approval_id)
    assert approval is not None
    conn = sqlite3.connect(db)  # the action moved on without the approval (inconsistent data)
    with conn:
        conn.execute(
            "UPDATE action_executions SET state = 'CANCELLED', "
            "data = json_set(data, '$.state', 'CANCELLED') WHERE id = ?",
            (approval.action_execution_id,),
        )
    conn.close()
    result = harness.approvals.decide(approval.id, "approve", "alice")
    assert result == DecisionResult(applied=False, reason="the request is no longer waiting")
    harness.close()


# --- through a connector --------------------------------------------------------------------


def test_the_model_sees_a_rejection_as_a_tool_result(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")
    call = {"id": "c1", "type": "function",
            "function": {"name": "transfer", "arguments": json.dumps(BIG)}}  # fmt: skip

    async def main() -> dict[str, object]:
        async with harness.run(agent="payer") as run:
            task = asyncio.create_task(dispatch_openai(run, call))
            reject(harness, await pending_approval(harness), run)
            return await asyncio.wait_for(task, LIMIT)

    message = asyncio.run(main())
    assert json.loads(str(message["content"])) == {
        "status": "rejected",
        "error": {"category": "approval_rejected", "message": "rejected by alice"},
    }
    assert sent == []
    harness.close()


def _decide_then_cancel(tmp_path: Path, decision: str) -> tuple[Harness, list[int], str]:
    harness, sent = build(tmp_path / "h.db")
    harness.gateway.approval_poll_seconds = 60  # the waiting call won't look again by itself
    seen: dict[str, str] = {}

    async def main() -> None:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            seen["approval"] = approval.id
            harness.approvals.decide(approval.id, decision, "alice")  # type: ignore[arg-type]
            call.cancel()  # cancelled before it noticed the decision
            await call

    with contextlib.suppress(asyncio.CancelledError):
        asyncio.run(main())
    return harness, sent, seen["approval"]


def test_cancelled_after_approval_but_before_running_runs_nothing(tmp_path: Path) -> None:
    harness, sent, approval_id = _decide_then_cancel(tmp_path, "approve")
    assert sent == []
    assert action_of(harness, approval_id) == (ActionState.CANCELLED, None)
    assert harness.approvals.get(approval_id).status is ApprovalStatus.APPROVED  # type: ignore[union-attr]
    harness.close()


def test_cancelled_after_rejection_keeps_the_rejection(tmp_path: Path) -> None:
    harness, sent, approval_id = _decide_then_cancel(tmp_path, "reject")
    assert sent == []
    assert action_of(harness, approval_id) == (
        ActionState.REJECTED, FailureCategory.APPROVAL_REJECTED,
    )  # fmt: skip
    harness.close()


def _end_run(harness: Harness, approval: Approval) -> None:
    with harness.store.transaction() as tx:
        stored = tx.runs.get(id=approval.run_id)
        assert stored is not None
        transition_run(tx, stored, RunState.CANCELLED, actor=HARNESS_ACTOR)


def test_run_ended_elsewhere_then_rejected(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")

    def end_then_reject(harness: Harness, approval: Approval, run: RunContext) -> None:
        _end_run(harness, approval)
        reject(harness, approval, run)

    result, approval_id, run_state = scenario(harness, end_then_reject)
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None and result.error.message == "run is CANCELLED"
    assert run_state is RunState.CANCELLED
    assert action_of(harness, approval_id)[0] is ActionState.REJECTED  # kept as decided
    assert sent == []
    harness.close()


def test_run_ended_elsewhere_then_the_waiting_agent_is_cancelled(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")
    seen: dict[str, str] = {}

    async def main() -> None:
        async with harness.run(agent="payer") as run:
            call = asyncio.create_task(run.call("transfer", BIG))
            approval = await pending_approval(harness)
            seen["approval"], seen["run"] = approval.id, run.id
            _end_run(harness, approval)
            call.cancel()
            await call

    with contextlib.suppress(asyncio.CancelledError):
        asyncio.run(main())
    with harness.store.read() as tx:
        run = tx.runs.get(id=seen["run"])
    assert run is not None and run.state is RunState.CANCELLED
    assert action_of(harness, seen["approval"]) == (ActionState.CANCELLED, None)
    assert sent == []
    harness.close()


# --- after a crash: approvals nobody waits for any more ----------------------------------

CRASHING_WAITER = textwrap.dedent(
    """
    import asyncio, os, sys
    from agentic_harness_core import Harness
    from agentic_harness_core.core.models import ArgumentLimit, Policy

    harness = Harness.sqlite(sys.argv[1])
    harness.gateway.approval_poll_seconds = 0.01
    harness.register_agent(name="payer")
    harness.add_approver("alice")

    @harness.action()
    async def transfer(amount: int, to: str) -> dict:
        return {"sent": amount}

    harness.add_policy(Policy(name="payments", action="transfer",
                              limits=(ArgumentLimit(argument="amount", max=100),)))

    async def main():
        async with harness.run(agent="payer") as run:
            asyncio.create_task(run.call("transfer", {"amount": 500, "to": "ACME"}))
            while not harness.approvals.pending():
                await asyncio.sleep(0.01)
            os._exit(17)  # the agent dies while its call waits for approval

    asyncio.run(main())
    """
)


def crash_while_waiting(tmp_path: Path) -> Path:
    db = tmp_path / "h.db"
    script = tmp_path / "agent.py"
    script.write_text(CRASHING_WAITER)
    done = subprocess.run([sys.executable, str(script), str(db)], check=False, timeout=60)  # noqa: S603 - our own script
    assert done.returncode == 17
    return db


def test_recover_closes_an_approval_left_open_by_a_crash(tmp_path: Path) -> None:
    db = crash_while_waiting(tmp_path)
    harness, sent = build(db)
    (approval,) = harness.approvals.pending()
    late = harness.commands.decide(approval.id, "approve", "alice", apply=False)  # after the crash
    other = harness.create_run("payer")
    unrelated = harness.commands.cancel(other.id, HARNESS_ACTOR, apply=False)

    assert harness.recover() == []  # nothing was executing
    stored = harness.approvals.get(approval.id)
    assert stored is not None and stored.status is ApprovalStatus.EXPIRED
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=approval.action_execution_id)
        run = tx.runs.get(id=approval.run_id)
    assert execution is not None and execution.state is ActionState.EXPIRED
    assert execution.failure_category is FailureCategory.APPROVAL_EXPIRED
    assert execution.failure_message == "the agent stopped while waiting for this approval"
    assert run is not None and run.state is RunState.FAILED
    assert run.failure_reason == "the agent stopped while waiting for an approval"
    command = harness.commands.get(late.id)
    assert command is not None and command.status is CommandStatus.REJECTED
    assert command.rejection_reason == "approval is already EXPIRED"
    still = harness.commands.get(unrelated.id)
    assert still is not None and still.status is CommandStatus.PENDING  # not recover's business
    assert harness.approvals.pending() == []
    assert sent == []  # never executed after the restart
    harness.recover()  # idempotent
    harness.close()


def test_recover_can_be_limited_to_one_agent_for_approvals(tmp_path: Path) -> None:
    db = crash_while_waiting(tmp_path)
    harness, _ = build(db)
    harness.recover(agent="other")
    assert len(harness.approvals.pending()) == 1
    harness.recover(agent="payer")
    assert harness.approvals.pending() == []
    harness.close()


def test_recover_leaves_this_process_s_waiting_calls_alone(tmp_path: Path) -> None:
    harness, sent = build(tmp_path / "h.db")

    def recover_then_approve(harness: Harness, approval: Approval, run: RunContext) -> None:
        harness.recover()
        assert harness.approvals.get(approval.id).status is ApprovalStatus.PENDING  # type: ignore[union-attr]
        approve(harness, approval, run)

    result, _, run_state = scenario(harness, recover_then_approve)
    assert result.status is GatewayStatus.SUCCEEDED
    assert run_state is RunState.RUNNING
    assert sent == [500]
    harness.close()


def test_recover_leaves_approvals_nobody_was_blocked_on(tmp_path: Path) -> None:
    harness, _ = build(tmp_path / "h.db")
    harness.gateway.wait_for_approval = False  # the call returned at once; the run went on

    async def main() -> None:
        async with harness.run(agent="payer") as run:
            await run.call("transfer", BIG)

    asyncio.run(main())
    harness.recover()
    assert len(harness.approvals.pending()) == 1
    harness.close()
