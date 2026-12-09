"""Action Gateway (H-08): the only execution path for registered actions."""

import asyncio
import sqlite3
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from agentic_harness_core import Harness, RunContext
from agentic_harness_core.core.actions import Secret
from agentic_harness_core.core.enums import (
    ActionState,
    EventType,
    FailureCategory,
    PolicyOutcome,
    RunState,
)
from agentic_harness_core.core.gateway import GatewayStatus
from agentic_harness_core.core.harness import HARNESS_ACTOR
from agentic_harness_core.core.models import ActionDefinition, Agent, Run
from agentic_harness_core.core.policy import ALLOW_ALL, DENY_ALL, PolicyVerdict, StaticPolicy
from agentic_harness_core.core.runs import transition_run

E = EventType


class SpyPolicy:
    """Records calls and returns a fixed verdict."""

    def __init__(self, outcome: PolicyOutcome = PolicyOutcome.ALLOW) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.outcome = outcome

    def evaluate(
        self, *, run: Run, agent: Agent, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        self.calls.append((action.name, dict(arguments)))
        return PolicyVerdict(
            outcome=self.outcome, reason="spy", policy_name="spy", policy_version=3
        )


class BrokenPolicy:
    def evaluate(
        self, *, run: Run, agent: Agent, action: ActionDefinition, arguments: Mapping[str, object]
    ) -> PolicyVerdict:
        raise RuntimeError("policy bug")


class Calls:
    """Counts real executions of the registered functions."""

    def __init__(self) -> None:
        self.count = 0


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "harness.db"


def make_harness(db_path: Path, policy: Any = ALLOW_ALL) -> tuple[Harness, Calls]:
    harness = Harness.sqlite(db_path, policy=policy)
    harness.register_agent(name="demo-agent")
    calls = Calls()

    @harness.action(timeout_seconds=0.2)
    async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict[str, Any]:
        calls.count += 1
        return {"transferred": amount, "to": to_account}

    @harness.action(timeout_seconds=0.05)
    async def slow(seconds: float) -> dict[str, Any]:
        calls.count += 1
        await asyncio.sleep(seconds)
        return {}

    @harness.action()
    async def explode(message: str) -> dict[str, Any]:
        calls.count += 1
        raise ValueError(message)

    @harness.action()
    async def not_a_dict() -> Any:
        calls.count += 1
        return ["a", "list"]

    return harness, calls


@pytest.fixture
def setup(db_path: Path) -> Iterator[tuple[Harness, Calls]]:
    harness, calls = make_harness(db_path)
    yield harness, calls
    harness.close()


ARGS = {"amount": 100, "to_account": "PK-1", "api_key": "sk-SECRET"}


async def call_once(harness: Harness, action: str, arguments: dict[str, Any]) -> Any:
    async with harness.run(agent="demo-agent") as run:
        return await run.call(action, arguments)


def events(harness: Harness, **filters: Any) -> list[Any]:
    with harness.store.read() as tx:
        return tx.events.query(**filters)


def executions(harness: Harness) -> list[Any]:
    with harness.store.read() as tx:
        return tx.action_executions.find()


# --- success path -----------------------------------------------------------------------


def test_successful_call(setup: tuple[Harness, Calls]) -> None:
    harness, calls = setup
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))

    assert result.status is GatewayStatus.SUCCEEDED
    assert result.result == {"transferred": 100, "to": "PK-1"}
    assert calls.count == 1
    [execution] = executions(harness)
    assert execution.state is ActionState.SUCCEEDED
    assert execution.result == result.result
    assert execution.redacted_arguments == {**ARGS, "api_key": "***"}
    assert [e.type for e in events(harness, action_execution_id=execution.id)] == [
        E.ACTION_REQUESTED, E.ACTION_POLICY_EVALUATED, E.ACTION_STARTED, E.ACTION_COMPLETED,
    ]  # fmt: skip
    with harness.store.read() as tx:
        plain = tx.sensitive_arguments.get(action_execution_id=execution.id)
        [decision] = tx.policy_decisions.find(where={"action_execution_id": execution.id})
    assert plain is not None
    assert plain.arguments["api_key"] == "sk-SECRET"  # only in the access-controlled table
    assert decision.outcome is PolicyOutcome.ALLOW
    assert "sk-SECRET" not in str([e.model_dump_json() for e in events(harness)])


def test_executing_is_committed_before_the_call(db_path: Path) -> None:
    """ADR-08 write-ahead: another process sees EXECUTING while the function runs."""
    harness = Harness.sqlite(db_path, policy=ALLOW_ALL)
    harness.register_agent(name="demo-agent")
    seen: list[str] = []

    @harness.action()
    async def peek() -> dict[str, Any]:
        other = sqlite3.connect(db_path)
        seen.append(other.execute("SELECT state FROM action_executions").fetchone()[0])
        other.close()
        return {}

    asyncio.run(call_once(harness, "peek", {}))
    harness.close()
    assert seen == ["EXECUTING"]


def test_repeated_calls_get_distinct_steps_and_keys(setup: tuple[Harness, Calls]) -> None:
    harness, _ = setup

    async def twice() -> None:
        async with harness.run(agent="demo-agent") as run:
            await run.call("transfer_money", ARGS)
            await run.call("transfer_money", ARGS)

    asyncio.run(twice())
    first, second = executions(harness)
    assert (first.step_seq, second.step_seq) == (1, 2)
    assert first.idempotency_key != second.idempotency_key


# --- acceptance: unregistered and disabled actions never execute ---------------------------


def test_unregistered_action_is_denied(setup: tuple[Harness, Calls]) -> None:
    harness, calls = setup
    result = asyncio.run(call_once(harness, "delete_everything", {}))
    assert result.status is GatewayStatus.DENIED
    assert result.error is not None
    assert result.error.category is FailureCategory.POLICY
    assert calls.count == 0
    assert executions(harness) == []
    [denied] = events(harness, types=[E.ACTION_DENIED])
    assert denied.payload["action"] == "delete_everything"


def test_garbage_action_name_is_not_echoed(setup: tuple[Harness, Calls]) -> None:
    harness, _ = setup
    asyncio.run(call_once(harness, "x" * 500 + " sk-SECRET", {}))
    [denied] = events(harness, types=[E.ACTION_DENIED])
    assert denied.payload["action"] == "<invalid name>"


def test_disabled_action_never_executes(setup: tuple[Harness, Calls]) -> None:
    harness, calls = setup
    harness.actions.set_enabled("transfer_money", enabled=False)
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0
    [execution] = executions(harness)
    assert execution.state is ActionState.DENIED


def test_action_disabled_by_another_process_never_executes(db_path: Path) -> None:
    harness, calls = make_harness(db_path)
    operator, _ = make_harness_view(db_path)
    operator.actions.set_enabled("transfer_money", enabled=False)  # e.g. the CLI
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    harness.close()
    operator.close()
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0


def make_harness_view(db_path: Path) -> tuple[Harness, Calls]:
    """A second process registering the same code (same versions and schemas)."""
    view = Harness.sqlite(db_path, policy=ALLOW_ALL)
    calls = Calls()

    @view.action(timeout_seconds=0.2)
    async def transfer_money(amount: int, to_account: str, api_key: Secret) -> dict[str, Any]:
        calls.count += 1
        return {}

    return view, calls


# --- input validation happens before policy (H-07 acceptance) ------------------------------


def test_invalid_arguments_never_reach_policy_or_function(db_path: Path) -> None:
    spy = SpyPolicy()
    harness, calls = make_harness(db_path, policy=spy)
    result = asyncio.run(
        call_once(harness, "transfer_money", {**ARGS, "amount": "sk-LEAK", "extra": 1})
    )
    harness.close()
    assert result.status is GatewayStatus.FAILED
    assert result.error is not None
    assert result.error.category is FailureCategory.INPUT_VALIDATION
    assert spy.calls == []
    assert calls.count == 0
    assert "sk-LEAK" not in result.model_dump_json()


# --- policy outcomes --------------------------------------------------------------------


def test_policy_deny(db_path: Path) -> None:
    harness, calls = make_harness(db_path, policy=DENY_ALL)
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0
    [execution] = executions(harness)
    assert execution.state is ActionState.DENIED
    with harness.store.read() as tx:
        [decision] = tx.policy_decisions.find()
    harness.close()
    assert decision.outcome is PolicyOutcome.DENY


def test_harness_without_policy_denies_everything(db_path: Path) -> None:
    """Fail closed: until policies are configured (H-09), nothing executes."""
    harness = Harness.sqlite(db_path)
    harness.register_agent(name="demo-agent")
    ran: list[bool] = []

    @harness.action()
    async def ping() -> dict[str, Any]:
        ran.append(True)
        return {}

    result = asyncio.run(call_once(harness, "ping", {}))
    harness.close()
    assert result.status is GatewayStatus.DENIED
    assert ran == []


def test_policy_error_fails_closed(db_path: Path) -> None:
    harness, calls = make_harness(db_path, policy=BrokenPolicy())
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    with harness.store.read() as tx:
        [decision] = tx.policy_decisions.find()
    harness.close()
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0
    assert decision.outcome is PolicyOutcome.DENY
    assert "error" in decision.reason


def test_policy_sees_plain_validated_arguments(db_path: Path) -> None:
    spy = SpyPolicy()
    harness, _ = make_harness(db_path, policy=spy)
    asyncio.run(call_once(harness, "transfer_money", ARGS))
    with harness.store.read() as tx:
        [decision] = tx.policy_decisions.find()
    harness.close()
    assert spy.calls == [("transfer_money", ARGS)]
    assert decision.policy_name == "spy"
    assert decision.policy_version == 3


def test_require_approval_with_no_approvers_expires_at_once(db_path: Path) -> None:
    harness, calls = make_harness(
        db_path, policy=StaticPolicy(PolicyOutcome.REQUIRE_APPROVAL, "needs a human")
    )
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    [execution] = executions(harness)
    harness.close()
    assert result.status is GatewayStatus.EXPIRED
    assert result.error is not None
    assert result.error.message == (
        "needs a human; no approvers are registered, so nobody can approve"
    )
    assert calls.count == 0
    assert execution.state is ActionState.EXPIRED


def test_require_approval_without_waiting_leaves_it_pending(db_path: Path) -> None:
    harness, calls = make_harness(
        db_path, policy=StaticPolicy(PolicyOutcome.REQUIRE_APPROVAL, "needs a human")
    )
    harness.gateway.wait_for_approval = False
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    [execution] = executions(harness)
    harness.close()
    assert result.status is GatewayStatus.APPROVAL_REQUIRED
    assert result.approval_id is not None
    assert calls.count == 0
    assert execution.state is ActionState.WAITING_APPROVAL


# --- structured failures -------------------------------------------------------------------


def test_action_exception_is_a_structured_failure(setup: tuple[Harness, Calls]) -> None:
    harness, calls = setup
    result = asyncio.run(call_once(harness, "explode", {"message": "boom sk-SECRET"}))
    assert result.status is GatewayStatus.FAILED
    assert result.error is not None
    assert result.error.category is FailureCategory.ACTION_FAILURE
    assert result.error.message == "ValueError"  # exception text may contain secrets
    assert calls.count == 1
    [execution] = executions(harness)
    assert execution.state is ActionState.FAILED


def test_timeout_after_start_is_outcome_unknown(setup: tuple[Harness, Calls]) -> None:
    """FR-08: once the action has started, a timeout is OUTCOME_UNKNOWN, never FAILED."""
    harness, _ = setup
    result = asyncio.run(call_once(harness, "slow", {"seconds": 5}))
    assert result.status is GatewayStatus.OUTCOME_UNKNOWN
    assert result.error is not None
    assert result.error.category is FailureCategory.TIMEOUT
    [execution] = executions(harness)
    assert execution.state is ActionState.OUTCOME_UNKNOWN


def test_non_object_result_is_a_failure(setup: tuple[Harness, Calls]) -> None:
    harness, _ = setup
    result = asyncio.run(call_once(harness, "not_a_dict", {}))
    assert result.status is GatewayStatus.FAILED
    assert result.error is not None
    assert "JSON object" in result.error.message


def test_cancellation_during_execution_is_outcome_unknown(setup: tuple[Harness, Calls]) -> None:
    harness, _ = setup

    async def body() -> None:
        async with harness.run(agent="demo-agent") as run:
            await run.call("slow", {"seconds": 0.04})

    async def main() -> None:
        task = asyncio.create_task(body())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    [execution] = executions(harness)
    assert execution.state is ActionState.OUTCOME_UNKNOWN


def test_calls_outside_a_running_run_are_denied(setup: tuple[Harness, Calls]) -> None:
    harness, calls = setup

    async def main() -> Any:
        async with harness.run(agent="demo-agent") as run:
            run.complete()
            return await run.call("transfer_money", ARGS)

    result = asyncio.run(main())
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0


def test_run_moved_on_by_another_process_is_respected(setup: tuple[Harness, Calls]) -> None:
    """The gateway reads the stored run state, not the caller's cached copy."""
    harness, calls = setup

    async def main() -> Any:
        async with harness.run(agent="demo-agent") as run:
            with harness.store.transaction() as tx:
                transition_run(tx, run.run, RunState.CANCELLED, actor=HARNESS_ACTOR)
            return await run.call("transfer_money", ARGS)

    result = asyncio.run(main())
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0
    with harness.store.read() as tx:
        [run] = tx.runs.find()
    assert run.state is RunState.CANCELLED  # the context accepted the external cancel


def test_unknown_run_is_denied(setup: tuple[Harness, Calls]) -> None:
    harness, calls = setup
    result = asyncio.run(
        harness.gateway.call("no-such-run", "transfer_money", ARGS, agent=HARNESS_ACTOR)
    )
    assert result.status is GatewayStatus.DENIED
    assert calls.count == 0


# --- acceptance: the agent-facing interface exposes gateway calls only -----------------------


def test_run_context_exposes_only_gateway_calls() -> None:
    public = {name for name in dir(RunContext) if not name.startswith("_")}
    assert public == {"id", "state", "run", "call", "complete", "fail"}


def test_results_carry_no_functions(setup: tuple[Harness, Calls]) -> None:
    harness, _ = setup
    result = asyncio.run(call_once(harness, "transfer_money", ARGS))
    assert all(not callable(v) for v in result.model_dump().values())
