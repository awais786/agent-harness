"""Hold while unknown, across runs, and a person's resolution (ADR-08 amendment, #117).

Within one run, an unknown outcome already blocks the same action (FR-09). An application
that starts a new run per command (a CLI, one order per invocation) needs the same guard
across runs: `@harness.action(hold_while_unknown=("symbol", "side"))` refuses a new call while
an earlier call of that action, in any run, with the same values for those arguments, has an
unknown outcome. A person who checked the real system records what happened with
`harness.resolve(...)` (the CLI's `actions resolve`), which settles it and lifts the hold.
"""

import asyncio
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentic_harness_core import Harness, OutcomeUnknownError, Secret
from agentic_harness_core.core.enums import (
    ActionState,
    Channel,
    CommandStatus,
    EventType,
    FailureCategory,
    RunState,
)
from agentic_harness_core.core.errors import ActionRegistrationError, HarnessError
from agentic_harness_core.core.gateway import GatewayResult, GatewayStatus
from agentic_harness_core.core.models import ArgumentLimit, Policy


class Broker:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, int]] = []
        self.silent = False


def build(
    db: Path, *, hold: tuple[str, ...] = ("symbol", "side", "account")
) -> tuple[Harness, Broker]:
    harness = Harness.sqlite(db)
    harness.register_agent(name="trader")
    harness.register_agent(name="other")
    harness.add_approver("alice")
    broker = Broker()

    @harness.action(hold_while_unknown=hold)
    async def place_order(
        symbol: str, side: str, quantity: int, account: Secret
    ) -> dict[str, object]:
        """Send one order."""
        broker.sent.append((symbol, side, quantity))
        if broker.silent:
            raise OutcomeUnknownError("the broker went silent after the order left")
        return {"placed": True}

    harness.add_policy(Policy(name="orders", action="place_order"))
    return harness, broker


def order(
    symbol: str = "HBL", side: str = "BUY", quantity: int = 1, account: str = "A-1"
) -> dict[str, object]:
    return {"symbol": symbol, "side": side, "quantity": quantity, "account": account}


def one_run(harness: Harness, arguments: dict[str, object], agent: str = "trader") -> GatewayResult:
    """One command, one run: how a CLI app uses the harness."""

    async def main() -> GatewayResult:
        async with harness.run(agent=agent) as run:
            return await run.call("place_order", arguments)

    return asyncio.run(main())


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[Harness, Broker]]:
    harness, broker = build(tmp_path / "h.db")
    yield harness, broker
    harness.close()


def unknown_one(
    harness: Harness, broker: Broker, arguments: dict[str, object] | None = None
) -> str:
    broker.silent = True
    result = one_run(harness, arguments or order())
    broker.silent = False
    assert result.status is GatewayStatus.OUTCOME_UNKNOWN
    assert result.action_execution_id is not None
    return result.action_execution_id


# --- the hold ----------------------------------------------------------------------------


def test_without_an_unknown_every_call_runs(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    for _ in range(3):
        assert one_run(harness, order()).status is GatewayStatus.SUCCEEDED
    assert len(broker.sent) == 3


def test_an_unknown_outcome_holds_the_next_matching_call_in_a_new_run(
    setup: tuple[Harness, Broker],
) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    result = one_run(harness, order(quantity=7))  # quantity is not in the hold
    assert result.status is GatewayStatus.OUTCOME_UNKNOWN and result.action_execution_id is None
    assert result.error is not None and held_by in result.error.message
    assert "agent-harness actions resolve" in result.error.message
    assert "A-1" not in result.error.message  # names the arguments, not values
    assert broker.sent == [("HBL", "BUY", 1)]  # the held call never ran


def test_the_hold_is_recorded(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    one_run(harness, order())
    with harness.store.read() as tx:
        runs = tx.runs.find(order_by="created_at")
        events = tx.events.list_for_run(runs[-1].id)
    [denied] = [e for e in events if e.type is EventType.ACTION_DENIED]
    assert denied.payload["held_by"] == held_by
    assert denied.payload["failure_category"] == "unknown_external_outcome"


@pytest.mark.parametrize(
    "different", [order(symbol="OGDC"), order(side="SELL"), order(account="A-2")]
)
def test_a_call_that_differs_in_a_held_argument_runs(
    setup: tuple[Harness, Broker], different: dict[str, object]
) -> None:
    harness, broker = setup
    unknown_one(harness, broker)
    assert one_run(harness, different).status is GatewayStatus.SUCCEEDED


def test_the_hold_covers_every_agent(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    unknown_one(harness, broker)
    assert one_run(harness, order(), agent="other").status is GatewayStatus.OUTCOME_UNKNOWN


def test_an_action_without_the_option_is_not_held_across_runs(tmp_path: Path) -> None:
    harness, broker = build(tmp_path / "h.db", hold=())
    try:
        unknown_one(harness, broker)
        assert one_run(harness, order()).status is GatewayStatus.SUCCEEDED
    finally:
        harness.close()


CRASHING_TRADER = textwrap.dedent(
    """
    import asyncio, os, sys
    from agentic_harness_core import Harness, Secret
    from agentic_harness_core.core.models import Policy

    harness = Harness.sqlite(sys.argv[1])
    harness.register_agent(name="trader")

    @harness.action(hold_while_unknown=("symbol", "side", "account"))
    async def place_order(symbol: str, side: str, quantity: int, account: Secret) -> dict:
        os._exit(17)  # the process dies after EXECUTING was committed

    harness.add_policy(Policy(name="orders", action="place_order"))

    async def main():
        async with harness.run(agent="trader") as run:
            await run.call("place_order",
                           {"symbol": "HBL", "side": "BUY", "quantity": 1, "account": "A-1"})

    asyncio.run(main())
    """
)


def test_after_a_crash_the_recovered_action_holds_until_resolved(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    script = tmp_path / "trader.py"
    script.write_text(CRASHING_TRADER)
    done = subprocess.run([sys.executable, str(script), str(db)], check=False, timeout=60)  # noqa: S603 - our own script
    assert done.returncode == 17
    harness, broker = build(db)
    try:
        [recovered] = harness.recover(agent="trader")
        assert recovered.state is ActionState.REQUIRES_RECONCILIATION
        result = one_run(harness, order())
        assert result.status is GatewayStatus.OUTCOME_UNKNOWN and broker.sent == []
        assert result.error is not None and recovered.id in result.error.message

        harness.resolve(recovered.id, happened=False, by="alice", reason="not in the order book")
        with harness.store.read() as tx:
            run = tx.runs.get(id=recovered.run_id)
        assert run is not None and run.state is RunState.FAILED  # recovery is over
        assert one_run(harness, order()).status is GatewayStatus.SUCCEEDED
    finally:
        harness.close()


def test_a_held_argument_must_be_a_parameter(tmp_path: Path) -> None:
    harness = Harness.sqlite(tmp_path / "h.db")
    try:
        with pytest.raises(ActionRegistrationError, match="not_there"):

            @harness.action(hold_while_unknown=("not_there",))
            async def act(x: int) -> dict[str, object]:
                return {}
    finally:
        harness.close()


def test_the_hold_still_works_when_the_plain_arguments_were_purged(
    setup: tuple[Harness, Broker], tmp_path: Path
) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    db = sqlite3.connect(tmp_path / "h.db")  # as after a purge (ADR-05): only redacted values left
    with db:
        db.execute("DELETE FROM sensitive_arguments WHERE action_execution_id = ?", (held_by,))
    db.close()
    assert one_run(harness, order()).status is GatewayStatus.OUTCOME_UNKNOWN  # the secret may match
    assert one_run(harness, order(symbol="OGDC")).status is GatewayStatus.SUCCEEDED


# --- a person resolves it ----------------------------------------------------------------


def test_resolving_as_happened_settles_it_and_lifts_the_hold(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    command = harness.resolve(
        held_by, happened=True, by="alice", reason="it is in the broker's order book"
    )
    assert command.status is CommandStatus.APPLIED
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=held_by)
        assert execution is not None
        events = tx.events.list_for_run(execution.run_id)
    assert execution.state is ActionState.SUCCEEDED
    [settled] = [e for e in events if e.type is EventType.RECOVERY_COMPLETED]
    assert settled.actor.id == "alice" and settled.payload["resolution"] == "happened"
    assert settled.payload["reason"] == "it is in the broker's order book"
    assert one_run(harness, order()).status is GatewayStatus.SUCCEEDED


def test_resolving_as_did_not_happen_makes_it_failed(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    harness.resolve(held_by, happened=False, by="alice", reason="not in the order book")
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=held_by)
    assert execution is not None and execution.state is ActionState.FAILED
    assert "did not happen" in (execution.failure_message or "")
    assert one_run(harness, order()).status is GatewayStatus.SUCCEEDED


def test_only_an_approver_may_resolve(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    command = harness.resolve(held_by, happened=True, by="mallory", reason="trust me")
    assert command.status is CommandStatus.REJECTED and "approver" in (
        command.rejection_reason or ""
    )
    assert one_run(harness, order()).status is GatewayStatus.OUTCOME_UNKNOWN


def test_only_an_unknown_outcome_can_be_resolved(setup: tuple[Harness, Broker]) -> None:
    harness, _ = setup
    done = one_run(harness, order())
    assert done.action_execution_id is not None
    command = harness.resolve(done.action_execution_id, happened=False, by="alice", reason="oops")
    assert command.status is CommandStatus.REJECTED and "nothing to resolve" in (
        command.rejection_reason or ""
    )
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=done.action_execution_id)
    assert execution is not None and execution.state is ActionState.SUCCEEDED


def test_a_reason_is_required(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    with pytest.raises(HarnessError, match="reason"):
        harness.resolve(held_by, happened=True, by="alice", reason="  ")


def test_resolving_an_unknown_execution_id_is_an_error(setup: tuple[Harness, Broker]) -> None:
    harness, _ = setup
    with pytest.raises(HarnessError, match="unknown action execution"):
        harness.resolve("nope", happened=True, by="alice", reason="x")


def test_resolving_twice_applies_once(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    assert (
        harness.resolve(held_by, happened=True, by="alice", reason="seen").status
        is CommandStatus.APPLIED
    )
    second = harness.resolve(held_by, happened=False, by="alice", reason="changed my mind")
    assert second.status is CommandStatus.REJECTED


# --- review fixes (#118) -------------------------------------------------------------------


def test_a_call_cut_off_while_executing_holds_without_recover_and_can_be_resolved(
    tmp_path: Path,
) -> None:
    db = tmp_path / "h.db"
    script = tmp_path / "trader.py"
    script.write_text(CRASHING_TRADER)
    done = subprocess.run([sys.executable, str(script), str(db)], check=False, timeout=60)  # noqa: S603 - our own script
    assert done.returncode == 17
    harness, broker = build(db)
    try:
        with harness.store.read() as tx:  # nobody called recover(): it is still EXECUTING
            [stuck] = tx.action_executions.find(where={"state": ActionState.EXECUTING})
        result = one_run(harness, order())
        assert result.status is GatewayStatus.OUTCOME_UNKNOWN and broker.sent == []
        assert result.error is not None and stuck.id in result.error.message

        command = harness.resolve(
            stuck.id, happened=False, by="alice", reason="not in the order book"
        )
        assert command.status is CommandStatus.APPLIED
        assert one_run(harness, order()).status is GatewayStatus.SUCCEEDED
    finally:
        harness.close()


def test_a_matching_call_still_running_in_another_run_holds(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    release = asyncio.Event()
    started = asyncio.Event()
    real = harness.actions.get("place_order").function

    async def slow(**arguments: object) -> dict[str, object]:
        started.set()
        await release.wait()
        result: dict[str, object] = await real(**arguments)
        return result

    harness.actions.get("place_order").function = slow

    async def main() -> tuple[GatewayResult, GatewayResult]:
        async def first() -> GatewayResult:
            async with harness.run(agent="trader") as run:
                return await run.call("place_order", order())

        task = asyncio.create_task(first())
        await started.wait()
        async with harness.run(agent="trader") as run:
            second = await asyncio.wait_for(run.call("place_order", order()), 5)
        release.set()
        return await task, second

    first_result, second = asyncio.run(main())
    assert first_result.status is GatewayStatus.SUCCEEDED
    assert second.status is GatewayStatus.OUTCOME_UNKNOWN and len(broker.sent) == 1


def test_the_hold_is_checked_again_when_an_approval_arrives(tmp_path: Path) -> None:
    harness, broker = build(tmp_path / "h.db")
    harness.add_policy(Policy(name="big", action="place_order",
                              limits=(ArgumentLimit(argument="quantity", max=5),)))  # fmt: skip
    harness.gateway.approval_poll_seconds = 0.01

    async def main() -> GatewayResult:
        async def big() -> GatewayResult:
            async with harness.run(agent="trader") as run:
                return await run.call("place_order", order(quantity=10))

        task = asyncio.create_task(big())
        while not harness.approvals.pending():  # noqa: ASYNC110 - polls the database
            await asyncio.sleep(0.01)
        broker.silent = True  # meanwhile, a matching order in another run goes unknown
        async with harness.run(agent="trader") as run:
            assert (await run.call("place_order", order())).status is GatewayStatus.OUTCOME_UNKNOWN
        broker.silent = False
        [approval] = harness.approvals.pending()
        harness.commands.decide(approval.id, "approve", "alice")
        return await asyncio.wait_for(task, 5)

    try:
        result = asyncio.run(main())
        assert result.status is GatewayStatus.OUTCOME_UNKNOWN
        assert result.error is not None and "held" in result.error.message
        assert broker.sent == [("HBL", "BUY", 1)]  # the approved order never ran
    finally:
        harness.close()


def test_resolving_as_happened_clears_the_unknown_outcomes_error(
    setup: tuple[Harness, Broker],
) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    harness.resolve(held_by, happened=True, by="alice", reason="seen")
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=held_by)
    assert execution is not None and execution.state is ActionState.SUCCEEDED
    assert execution.failure_category is None and execution.failure_message is None
    assert execution.result == {"resolved_by": "alice"}


def test_resolving_as_did_not_happen_says_so_in_its_category(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    harness.resolve(held_by, happened=False, by="alice", reason="not there")
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=held_by)
    assert execution is not None and execution.failure_category is FailureCategory.ACTION_FAILURE


def test_a_secret_typed_into_the_reason_is_redacted(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    held_by = unknown_one(harness, broker)
    harness.resolve(held_by, happened=False, by="alice", reason="not in the order book of A-1")
    with harness.store.read() as tx:
        execution = tx.action_executions.get(id=held_by)
        assert execution is not None
        events = tx.events.list_for_run(execution.run_id)
        [command] = [c for c in tx.commands.find() if c.target_id == held_by]
    stored = [execution.failure_message or "", command.reason or ""]
    stored += [str(e.payload) for e in events]
    assert not any("A-1" in text for text in stored)
    assert "not in the order book of ***" in (execution.failure_message or "")


def test_a_resolve_from_code_names_no_channel_unless_given(setup: tuple[Harness, Broker]) -> None:
    harness, broker = setup
    first = unknown_one(harness, broker)
    assert harness.resolve(first, happened=True, by="alice", reason="x").principal.channel is None
    second = unknown_one(harness, broker, order(symbol="OGDC"))
    command = harness.resolve(second, happened=True, by="alice", reason="x", channel=Channel.API)
    assert command.principal.channel is Channel.API


def test_a_single_name_must_be_given_as_a_tuple(tmp_path: Path) -> None:
    harness = Harness.sqlite(tmp_path / "h.db")
    try:
        with pytest.raises(ActionRegistrationError, match="a tuple of names"):

            @harness.action(hold_while_unknown="x")  # type: ignore[arg-type]
            async def act(x: int) -> dict[str, object]:
                return {}
    finally:
        harness.close()
