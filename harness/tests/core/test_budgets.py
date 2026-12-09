"""Budgets and the cooperative run deadline (H-11, spec FR-07).

Limits are enforced at the gateway, so they cover governed actions only: the harness never
sees tool calls that bypass it, or the model's tokens.
"""

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from agentic_harness_core import Harness, RunContext
from agentic_harness_core.core.enums import ActionState, EventType, FailureCategory, RunState
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus
from agentic_harness_core.core.models import Policy, utc_now


def build(tmp_path: Path) -> tuple[Harness, list[int]]:
    harness = Harness.sqlite(tmp_path / "h.db")
    harness.register_agent(name="bot")
    ran: list[int] = []

    @harness.action()
    async def ping(n: int) -> dict[str, object]:
        """Ping."""
        ran.append(n)
        return {"n": n}

    @harness.action()
    async def forbidden(n: int) -> dict[str, object]:
        """Never allowed."""
        return {}

    harness.add_policy(Policy(name="ping_ok", action="ping"))
    harness.add_policy(Policy(name="no", action="forbidden", deny=True))
    return harness, ran


def statuses(results: list[GatewayResult]) -> list[str]:
    return [
        f"{r.status.value}:{r.error.category.value}" if r.error else r.status.value for r in results
    ]


def events(harness: Harness, run_id: str) -> list[EventType]:
    with harness.store.read() as tx:
        return [e.type for e in tx.events.list_for_run(run_id)]


def test_max_action_calls_counts_every_call_even_refused_ones(tmp_path: Path) -> None:
    harness, ran = build(tmp_path)

    async def main() -> tuple[str, list[GatewayResult]]:
        async with harness.run(agent="bot", max_action_calls=3) as run:
            results = [
                await run.call("forbidden", {"n": 0}),  # denied, still counts
                await run.call("ping", {"n": "not a number"}),  # invalid, still counts
                await run.call("ping", {"n": 1}),
                await run.call("ping", {"n": 2}),  # over the limit
                await run.call("nope", {}),  # over the limit
            ]
            return run.id, results

    run_id, results = asyncio.run(main())
    assert statuses(results) == [
        "denied:policy", "failed:input_validation", "succeeded", "denied:budget", "denied:budget",
    ]  # fmt: skip
    assert ran == [1]
    with harness.store.read() as tx:
        budget = tx.budgets.get(run_id=run_id)
        run = tx.runs.get(id=run_id)
    assert budget is not None and budget.action_calls == 3
    assert run is not None and run.state is RunState.COMPLETED  # the run itself goes on
    assert events(harness, run_id).count(EventType.BUDGET_EXCEEDED) == 2
    harness.close()


def test_max_executions_counts_only_what_ran(tmp_path: Path) -> None:
    harness, ran = build(tmp_path)

    async def main() -> tuple[str, list[GatewayResult]]:
        async with harness.run(agent="bot", max_executions=2) as run:
            results = [
                await run.call("forbidden", {"n": 0}),  # denied: not an execution
                await run.call("ping", {"n": 1}),
                await run.call("ping", {"n": 2}),
                await run.call("ping", {"n": 3}),  # would be the third execution
            ]
            return run.id, results

    run_id, results = asyncio.run(main())
    assert statuses(results) == ["denied:policy", "succeeded", "succeeded", "denied:budget"]
    assert ran == [1, 2]
    with harness.store.read() as tx:
        budget = tx.budgets.get(run_id=run_id)
        executions = tx.action_executions.find(where={"run_id": run_id, "action_name": "ping"})
    assert budget is not None and budget.executions == 2
    (execution,) = [e for e in executions if e.step_seq == 3]
    assert execution.state is ActionState.DENIED
    assert execution.failure_category is FailureCategory.BUDGET
    harness.close()


def test_deadline_times_out_the_run_and_refuses_everything_after(tmp_path: Path) -> None:
    harness, ran = build(tmp_path)

    async def main() -> tuple[str, list[GatewayResult]]:
        async with harness.run(agent="bot", max_duration_seconds=0) as run:
            results = [await run.call("ping", {"n": 1}), await run.call("ping", {"n": 2})]
            run.complete(claimed_result={"summary": "all done"})  # too late: no error
            return run.id, results

    run_id, results = asyncio.run(main())
    assert statuses(results) == ["denied:budget", "denied:policy"]  # 2nd: run is TIMED_OUT
    assert results[1].error is not None and "TIMED_OUT" in results[1].error.message
    assert ran == []
    with harness.store.read() as tx:
        run = tx.runs.get(id=run_id)
    assert run is not None and run.state is RunState.TIMED_OUT
    assert run.failure_reason == "run deadline of 0s passed"
    assert run.claimed_result is None  # a claim after the end is not recorded
    types = events(harness, run_id)
    assert EventType.BUDGET_EXCEEDED in types and EventType.RUN_TIMED_OUT in types
    harness.close()


def test_a_deadline_not_yet_reached_changes_nothing(tmp_path: Path) -> None:
    harness, ran = build(tmp_path)

    async def main() -> GatewayResult:
        async with harness.run(agent="bot", max_duration_seconds=3600) as run:
            return await run.call("ping", {"n": 1})

    assert asyncio.run(main()).status is GatewayStatus.SUCCEEDED
    assert ran == [1]
    harness.close()


def test_the_deadline_uses_the_runs_start_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, ran = build(tmp_path)

    async def main() -> list[GatewayResult]:
        async with harness.run(agent="bot", max_duration_seconds=60) as run:
            first = await run.call("ping", {"n": 1})
            later = utc_now() + timedelta(seconds=61)
            monkeypatch.setattr("agentic_harness_core.core.budgets.utc_now", lambda: later)
            return [first, await run.call("ping", {"n": 2})]

    assert statuses(asyncio.run(main())) == ["succeeded", "denied:budget"]
    assert ran == [1]
    harness.close()


def test_budget_exceeded_event_says_which_limit(tmp_path: Path) -> None:
    harness, _ = build(tmp_path)

    async def main() -> str:
        async with harness.run(agent="bot", max_action_calls=0) as run:
            await run.call("ping", {"n": 1})
            return run.id

    run_id = asyncio.run(main())
    with harness.store.read() as tx:
        (event,) = [
            e for e in tx.events.list_for_run(run_id) if e.type is EventType.BUDGET_EXCEEDED
        ]
    assert event.payload == {"limit": "max_action_calls", "max": 0, "used": 0}
    harness.close()


def test_runs_without_limits_are_unlimited_and_still_counted(tmp_path: Path) -> None:
    harness, ran = build(tmp_path)

    async def main() -> str:
        async with harness.run(agent="bot") as run:
            for n in range(5):
                await run.call("ping", {"n": n})
            return run.id

    run_id = asyncio.run(main())
    assert ran == [0, 1, 2, 3, 4]
    with harness.store.read() as tx:
        budget = tx.budgets.get(run_id=run_id)
    assert budget is not None
    assert (budget.action_calls, budget.executions, budget.max_action_calls) == (5, 5, None)
    harness.close()


def test_create_run_takes_the_same_limits(tmp_path: Path) -> None:
    harness, _ = build(tmp_path)
    run = harness.create_run("bot", max_executions=1, max_duration_seconds=1.5)
    with harness.store.read() as tx:
        budget = tx.budgets.get(run_id=run.id)
    assert budget is not None
    assert (budget.max_executions, budget.max_duration_seconds) == (1, 1.5)
    harness.close()


def test_fail_after_the_run_has_ended_is_ignored(tmp_path: Path) -> None:
    harness, _ = build(tmp_path)

    async def main() -> RunContext:
        async with harness.run(agent="bot", max_duration_seconds=0) as run:
            await run.call("ping", {"n": 1})
            run.fail("giving up")
            return run

    run = asyncio.run(main())
    assert run.state is RunState.TIMED_OUT
    harness.close()


def test_a_run_without_a_budget_record_is_unlimited(tmp_path: Path) -> None:
    """Runs created by a harness older than budgets have no Budget record."""
    harness, ran = build(tmp_path)

    async def main() -> GatewayResult:
        async with harness.run(agent="bot", max_action_calls=0, max_executions=0) as run:
            conn = sqlite3.connect(tmp_path / "h.db")
            with conn:
                conn.execute("DELETE FROM budgets")
            conn.close()
            return await run.call("ping", {"n": 1})

    assert asyncio.run(main()).status is GatewayStatus.SUCCEEDED
    assert ran == [1]
    harness.close()
