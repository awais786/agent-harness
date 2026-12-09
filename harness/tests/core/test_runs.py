"""Agent registration and run lifecycle (H-05, FR-01, FR-02, ADR-04)."""

import asyncio
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentic_harness_core import Harness
from agentic_harness_core.core.enums import EventType, RunState
from agentic_harness_core.core.errors import (
    AgentDisabledError,
    AgentNotFoundError,
    InvalidTransitionError,
    StaleStateError,
)
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.runs import RUN_TRANSITIONS, TERMINAL_RUN_STATES, transition_run
from agentic_harness_core.core.storage.sqlite import SqliteStore

from .storage.factories import SYSTEM

S = RunState


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "harness.db"


@pytest.fixture
def harness(db_path: Path) -> Iterator[Harness]:
    h = Harness.sqlite(db_path)
    yield h
    h.close()


def events_of(harness: Harness, run_id: str) -> list[EventType]:
    with harness.store.read() as tx:
        return [e.type for e in tx.events.list_for_run(run_id)]


# --- the transition table (ADR-04) -----------------------------------------------------


def test_every_run_state_appears_in_the_table() -> None:
    assert set(RUN_TRANSITIONS) == set(RunState)


def test_terminal_states_have_no_exits() -> None:
    assert {S.COMPLETED, S.FAILED, S.REJECTED, S.CANCELLED, S.TIMED_OUT} == TERMINAL_RUN_STATES
    for state in TERMINAL_RUN_STATES:
        assert RUN_TRANSITIONS[state] == {}


def test_each_transition_maps_to_a_run_event() -> None:
    for targets in RUN_TRANSITIONS.values():
        for event in targets.values():
            assert event.value.startswith("run.")


def test_non_terminal_states_are_reachable_and_can_end() -> None:
    reachable = {t for targets in RUN_TRANSITIONS.values() for t in targets} | {S.CREATED}
    assert reachable == set(RunState)
    for state, targets in RUN_TRANSITIONS.items():
        if state not in TERMINAL_RUN_STATES:
            assert set(targets) & TERMINAL_RUN_STATES, f"{state} can never finish"


# --- acceptance: invalid transitions raise -----------------------------------------------

ALL_PAIRS = [(a, b) for a in RunState for b in RunState]
INVALID = [(a, b) for a, b in ALL_PAIRS if b not in RUN_TRANSITIONS[a]]
VALID = [(a, b) for a, b in ALL_PAIRS if b in RUN_TRANSITIONS[a]]


def put_run_in(harness: Harness, state: RunState) -> str:
    """Create a run and force it into `state` (bypassing the table, for test setup only)."""
    agent = harness.register_agent(name="setup-agent")
    run = harness.create_run(agent.name)
    with harness.store.transaction() as tx:
        forced = run.model_copy(update={"state": state})
        if state is not S.CREATED:
            tx.runs.update(forced)
            record_event(tx, type=EventType.RUN_STARTED, run=forced, actor=SYSTEM)
    return run.id


@pytest.mark.parametrize(("current", "target"), INVALID, ids=[f"{a}->{b}" for a, b in INVALID])
def test_invalid_transition_raises_and_changes_nothing(
    harness: Harness, current: RunState, target: RunState
) -> None:
    run_id = put_run_in(harness, current)
    before = events_of(harness, run_id)
    with harness.store.transaction() as tx:
        run = tx.runs.get(id=run_id)
        assert run is not None
        with pytest.raises(InvalidTransitionError):
            transition_run(tx, run, target, actor=SYSTEM)
    with harness.store.read() as tx:
        stored = tx.runs.get(id=run_id)
    assert stored is not None
    assert stored.state is current
    assert events_of(harness, run_id) == before


@pytest.mark.parametrize(("current", "target"), VALID, ids=[f"{a}->{b}" for a, b in VALID])
def test_valid_transition_updates_state_and_records_its_event(
    harness: Harness, current: RunState, target: RunState
) -> None:
    run_id = put_run_in(harness, current)
    with harness.store.transaction() as tx:
        run = tx.runs.get(id=run_id)
        assert run is not None
        updated = transition_run(tx, run, target, actor=SYSTEM)
    assert updated.state is target
    assert events_of(harness, run_id)[-1] is RUN_TRANSITIONS[current][target]
    if target is S.RUNNING and current is S.CREATED:
        assert updated.started_at is not None
    if target in TERMINAL_RUN_STATES:
        assert updated.ended_at is not None


def test_stale_run_is_refused(harness: Harness) -> None:
    """Two processes holding the same run: the second transition sees a changed state."""
    agent = harness.register_agent(name="a")
    run = harness.create_run(agent.name)
    with harness.store.transaction() as tx:
        transition_run(tx, run, S.RUNNING, actor=SYSTEM)
    with harness.store.transaction() as tx, pytest.raises(StaleStateError):
        transition_run(tx, run, S.CANCELLED, actor=SYSTEM)  # `run` still says CREATED


# --- agent registration (FR-01) ------------------------------------------------------------


def test_register_agent(harness: Harness) -> None:
    agent = harness.register_agent(
        name="demo-agent", description="Demo", metadata={"team": "x"}, runtime="python"
    )
    assert agent.enabled
    assert harness.get_agent("demo-agent") == agent


def test_register_again_updates_details_but_keeps_identity(harness: Harness) -> None:
    first = harness.register_agent(name="demo-agent", description="v1")
    second = harness.register_agent(name="demo-agent", description="v2", metadata={"k": 1})
    assert second.id == first.id
    assert second.description == "v2"
    assert harness.get_agent("demo-agent") == second


def test_re_registering_does_not_re_enable_a_disabled_agent(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")
    harness.set_agent_enabled("demo-agent", enabled=False)
    assert not harness.register_agent(name="demo-agent").enabled


def test_unknown_agent(harness: Harness) -> None:
    assert harness.get_agent("nobody") is None
    with pytest.raises(AgentNotFoundError):
        harness.create_run("nobody")
    with pytest.raises(AgentNotFoundError):
        harness.set_agent_enabled("nobody", enabled=False)


def test_disabled_agent_cannot_start_runs(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")
    harness.set_agent_enabled("demo-agent", enabled=False)
    with pytest.raises(AgentDisabledError):
        harness.create_run("demo-agent")


# --- async with harness.run(...) -----------------------------------------------------------


def test_run_context_completes(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")

    async def main() -> str:
        async with harness.run(agent="demo-agent") as run:
            assert run.state is S.RUNNING
            assert run.run.started_at is not None
            run.complete(claimed_result={"summary": "did the thing"})
            return run.id

    run_id = asyncio.run(main())
    with harness.store.read() as tx:
        stored = tx.runs.get(id=run_id)
    assert stored is not None
    assert stored.state is S.COMPLETED
    assert stored.claimed_result == {"summary": "did the thing"}
    assert events_of(harness, run_id) == [
        EventType.RUN_CREATED, EventType.RUN_STARTED, EventType.RUN_COMPLETED,
    ]  # fmt: skip


def test_run_context_completes_implicitly(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")

    async def main() -> str:
        async with harness.run(agent="demo-agent") as run:
            return run.id

    run_id = asyncio.run(main())
    assert events_of(harness, run_id)[-1] is EventType.RUN_COMPLETED


def test_exception_fails_the_run_and_propagates(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")
    seen: list[str] = []

    async def main() -> None:
        async with harness.run(agent="demo-agent") as run:
            seen.append(run.id)
            raise ValueError("secret detail sk-123")

    with pytest.raises(ValueError, match="secret detail"):
        asyncio.run(main())
    with harness.store.read() as tx:
        stored = tx.runs.get(id=seen[0])
        [failed] = tx.events.query(run_id=seen[0], types=[EventType.RUN_FAILED])
    assert stored is not None
    assert stored.state is S.FAILED
    assert stored.failure_reason == "ValueError"
    assert "sk-123" not in failed.model_dump_json()  # exception text may hold secrets


def test_task_cancellation_cancels_the_run(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")
    seen: list[str] = []

    async def body() -> None:
        async with harness.run(agent="demo-agent") as run:
            seen.append(run.id)
            await asyncio.sleep(10)

    async def main() -> None:
        task = asyncio.create_task(body())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    with harness.store.read() as tx:
        stored = tx.runs.get(id=seen[0])
    assert stored is not None
    assert stored.state is S.CANCELLED


def test_explicit_fail_inside_context(harness: Harness) -> None:
    harness.register_agent(name="demo-agent")

    async def main() -> str:
        async with harness.run(agent="demo-agent") as run:
            run.fail("gave up")
            return run.id

    run_id = asyncio.run(main())
    assert events_of(harness, run_id)[-1] is EventType.RUN_FAILED


# --- acceptance: history survives restart, basic example runs -------------------------------


def test_run_history_survives_restart(db_path: Path) -> None:
    h = Harness.sqlite(db_path)
    h.register_agent(name="demo-agent")

    async def main() -> str:
        async with h.run(agent="demo-agent") as run:
            return run.id

    run_id = asyncio.run(main())
    h.close()

    reopened = SqliteStore(db_path)
    with reopened.read() as tx:
        stored = tx.runs.get(id=run_id)
        history = [e.type for e in tx.events.list_for_run(run_id)]
    reopened.close()
    assert stored is not None
    assert stored.state is S.COMPLETED
    assert history == [EventType.RUN_CREATED, EventType.RUN_STARTED, EventType.RUN_COMPLETED]


def test_basic_example_runs(tmp_path: Path) -> None:
    example = Path(__file__).parents[2] / "examples" / "basic_run.py"
    out = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(example), str(tmp_path / "example.db")],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "run.completed" in out.stdout
    assert "COMPLETED" in out.stdout
