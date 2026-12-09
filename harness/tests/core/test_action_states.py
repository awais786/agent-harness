"""Action state machine (ADR-04): table sanity and enforcement."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from agentic_harness_core.core.action_states import (
    ACTION_TRANSITIONS,
    TERMINAL_ACTION_STATES,
    transition_action,
)
from agentic_harness_core.core.enums import ActionState, EventType
from agentic_harness_core.core.errors import InvalidTransitionError, StaleStateError
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import ActionExecution, Run
from agentic_harness_core.core.storage.sqlite import SqliteStore

from .storage.factories import SYSTEM, build_graph

A = ActionState


def test_every_action_state_appears_in_the_table() -> None:
    assert set(ACTION_TRANSITIONS) == set(ActionState)


def test_terminal_states() -> None:
    assert {A.DENIED, A.REJECTED, A.EXPIRED, A.CANCELLED, A.SUCCEEDED, A.FAILED} == (
        TERMINAL_ACTION_STATES
    )


def test_every_state_reachable_and_able_to_end() -> None:
    reachable = {t for targets in ACTION_TRANSITIONS.values() for t in targets} | {A.PENDING}
    assert reachable == set(ActionState)
    for state, targets in ACTION_TRANSITIONS.items():
        if state not in TERMINAL_ACTION_STATES:
            assert set(targets) & TERMINAL_ACTION_STATES, f"{state} can never finish"


def test_uncertain_outcomes_never_become_executing_again() -> None:
    """No blind retry (FR-09): an uncertain action can only be settled by reconciliation."""
    for state in (A.EXECUTING, A.OUTCOME_UNKNOWN, A.REQUIRES_RECONCILIATION):
        assert A.EXECUTING not in ACTION_TRANSITIONS[state]
        assert A.AUTHORIZED not in ACTION_TRANSITIONS[state]
    for state in (A.OUTCOME_UNKNOWN, A.REQUIRES_RECONCILIATION):
        for target in (A.SUCCEEDED, A.FAILED):  # settled only via reconciliation
            assert ACTION_TRANSITIONS[state][target] is EventType.RECOVERY_COMPLETED


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SqliteStore]:
    s = SqliteStore(tmp_path / "h.db")
    yield s
    s.close()


ALL_PAIRS = [(a, b) for a in ActionState for b in ActionState]
INVALID = [(a, b) for a, b in ALL_PAIRS if b not in ACTION_TRANSITIONS[a]]
VALID = [(a, b) for a, b in ALL_PAIRS if b in ACTION_TRANSITIONS[a]]


def seeded(store: SqliteStore, state: ActionState) -> tuple[Run, ActionExecution]:
    g = build_graph()
    execution = g.execution.model_copy(update={"state": state})
    with store.transaction() as tx:
        tx.agents.insert(g.agent)
        tx.runs.insert(g.run)
        record_event(tx, type=EventType.RUN_CREATED, run=g.run, actor=SYSTEM)
        tx.action_executions.insert(execution)
        record_event(tx, type=EventType.ACTION_REQUESTED, run=g.run, actor=SYSTEM)
    return g.run, execution


@pytest.mark.parametrize(("current", "target"), INVALID, ids=[f"{a}->{b}" for a, b in INVALID])
def test_invalid_action_transition_raises(
    store: SqliteStore, current: ActionState, target: ActionState
) -> None:
    run, execution = seeded(store, current)
    with store.transaction() as tx, pytest.raises(InvalidTransitionError):
        transition_action(tx, execution, target, run=run, actor=SYSTEM)


@pytest.mark.parametrize(("current", "target"), VALID, ids=[f"{a}->{b}" for a, b in VALID])
def test_valid_action_transition_records_its_event(
    store: SqliteStore, current: ActionState, target: ActionState
) -> None:
    run, execution = seeded(store, current)
    with store.transaction() as tx:
        updated = transition_action(tx, execution, target, run=run, actor=SYSTEM)
    with store.read() as tx:
        last = tx.events.list_for_run(run.id)[-1]
    assert updated.state is target
    assert last.type is ACTION_TRANSITIONS[current][target]
    assert last.action_execution_id == execution.id


def test_stale_action_is_refused(store: SqliteStore) -> None:
    run, execution = seeded(store, A.PENDING)
    with store.transaction() as tx:
        transition_action(tx, execution, A.AUTHORIZED, run=run, actor=SYSTEM)
    with store.transaction() as tx, pytest.raises(StaleStateError):
        transition_action(tx, execution, A.DENIED, run=run, actor=SYSTEM)
