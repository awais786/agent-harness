"""Event recorder (H-04): per-run seq, same-transaction writes, append-only history."""

import multiprocessing as mp
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from agentic_harness_core.core.enums import (
    ActionState,
    CommandType,
    EventType,
    RunState,
)
from agentic_harness_core.core.events import record_event
from agentic_harness_core.core.models import ActionExecution, Agent, Command, Run
from agentic_harness_core.core.storage import StorageError
from agentic_harness_core.core.storage.sqlite import SqliteStore

from .storage.factories import HUMAN, SYSTEM, Graph, build_graph


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "harness.db"


@pytest.fixture
def store(db_path: Path) -> Iterator[SqliteStore]:
    s = SqliteStore(db_path)
    yield s
    s.close()


def new_run(store: SqliteStore, name: str = "demo-agent") -> tuple[Agent, Run]:
    agent = Agent(name=name)
    run = Run(agent_id=agent.id)
    with store.transaction() as tx:
        tx.agents.insert(agent)
        tx.runs.insert(run)
        record_event(tx, type=EventType.RUN_CREATED, run=run, actor=SYSTEM)
    return agent, run


# --- seq ----------------------------------------------------------------------------


def test_seq_starts_at_one_and_increments_per_run(store: SqliteStore) -> None:
    _, run_a = new_run(store, "a")
    _, run_b = new_run(store, "b")
    with store.transaction() as tx:
        e2 = record_event(tx, type=EventType.RUN_STARTED, run=run_a, actor=SYSTEM)
        e3 = record_event(tx, type=EventType.BUDGET_EXCEEDED, run=run_a, actor=SYSTEM)
        b2 = record_event(tx, type=EventType.RUN_STARTED, run=run_b, actor=SYSTEM)
    assert (e2.seq, e3.seq, b2.seq) == (2, 3, 2)


def test_recorded_event_is_persisted_with_actor(store: SqliteStore) -> None:
    agent, run = new_run(store)
    with store.read() as tx:
        [event] = tx.events.list_for_run(run.id)
    assert event.type is EventType.RUN_CREATED
    assert event.agent_id == agent.id
    assert event.actor == SYSTEM


def _record_many(db_path: str, run_dict: dict[str, str], n: int, start_at: float) -> None:
    store = SqliteStore(Path(db_path))
    run = Run.model_validate(run_dict)
    while time.time() < start_at:
        time.sleep(0.001)
    for _ in range(n):
        with store.transaction() as tx:
            record_event(tx, type=EventType.RUN_STARTED, run=run, actor=SYSTEM)
    store.close()


def test_seq_is_gapless_with_concurrent_writers(db_path: Path) -> None:
    """Three processes appending to the same run never produce duplicate or missing seqs."""
    store = SqliteStore(db_path)
    _, run = new_run(store)
    ctx = mp.get_context("spawn")
    start_at = time.time() + 2.0
    procs = [
        ctx.Process(
            target=_record_many, args=(str(db_path), run.model_dump(mode="json"), 100, start_at)
        )
        for _ in range(3)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    with store.read() as tx:
        seqs = [e.seq for e in tx.events.list_for_run(run.id)]
    store.close()
    assert seqs == list(range(1, 302))  # run.created + 3 x 100


# --- query ----------------------------------------------------------------------------


def test_query_by_run_action_type_and_after_seq(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        tx.agents.insert(g.agent)
        tx.runs.insert(g.run)
        record_event(tx, type=EventType.RUN_CREATED, run=g.run, actor=SYSTEM)
        tx.action_executions.insert(g.execution)
        record_event(tx, type=EventType.ACTION_REQUESTED, run=g.run, actor=SYSTEM,
                     action_execution_id=g.execution.id)  # fmt: skip
        record_event(tx, type=EventType.ACTION_POLICY_EVALUATED, run=g.run, actor=SYSTEM,
                     action_execution_id=g.execution.id, payload={"outcome": "ALLOW"})  # fmt: skip
    with store.read() as tx:
        by_action = tx.events.query(action_execution_id=g.execution.id)
        by_type = tx.events.query(types=[EventType.RUN_CREATED, EventType.ACTION_REQUESTED])
        after = tx.events.query(run_id=g.run.id, after_seq=1, limit=1)
        everything = tx.events.query()
    assert [e.seq for e in by_action] == [2, 3]
    assert [e.type for e in by_type] == [EventType.RUN_CREATED, EventType.ACTION_REQUESTED]
    assert [e.seq for e in after] == [2]
    assert len(everything) == 3
    assert by_action[1].payload == {"outcome": "ALLOW"}


# --- acceptance: no state change without its event -----------------------------------------


def test_inserting_stateful_record_without_event_is_refused(store: SqliteStore) -> None:
    agent = Agent(name="a")
    run = Run(agent_id=agent.id)
    with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
        tx.agents.insert(agent)
        tx.runs.insert(run)
    with store.read() as tx:  # whole transaction rolled back
        assert tx.agents.get(id=agent.id) is None
        assert tx.runs.get(id=run.id) is None


def test_state_change_without_event_is_refused(store: SqliteStore) -> None:
    _, run = new_run(store)
    running = run.model_copy(update={"state": RunState.RUNNING})
    with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
        tx.runs.update(running)
    with store.read() as tx:
        loaded = tx.runs.get(id=run.id)
    assert loaded is not None
    assert loaded.state is RunState.CREATED


def test_state_change_with_event_commits(store: SqliteStore) -> None:
    _, run = new_run(store)
    running = run.model_copy(update={"state": RunState.RUNNING})
    with store.transaction() as tx:
        assert tx.runs.update(running)
        record_event(tx, type=EventType.RUN_STARTED, run=running, actor=SYSTEM)
    with store.read() as tx:
        loaded = tx.runs.get(id=run.id)
    assert loaded is not None
    assert loaded.state is RunState.RUNNING


def test_each_state_change_needs_its_own_event(store: SqliteStore) -> None:
    _, run = new_run(store)
    cancel = Command(type=CommandType.CANCEL, run_id=run.id, target_id=run.id, principal=HUMAN)
    with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
        tx.runs.update(run.model_copy(update={"state": RunState.RUNNING}))
        tx.commands.insert(cancel)
        record_event(tx, type=EventType.RUN_STARTED, run=run, actor=SYSTEM)


def test_update_that_keeps_state_needs_no_event(store: SqliteStore) -> None:
    _, run = new_run(store)
    with store.transaction() as tx:
        assert tx.runs.update(run.model_copy(update={"claimed_result": {"note": "x"}}))


def test_failed_compare_and_set_needs_no_event(store: SqliteStore) -> None:
    _, run = new_run(store)
    running = run.model_copy(update={"state": RunState.RUNNING})
    with store.transaction() as tx:
        assert tx.runs.update(running, expect={"state": RunState.COMPLETED}) is False


def test_every_stateful_table_is_guarded(store: SqliteStore) -> None:
    """runs, action_executions, approvals and commands all require an event."""
    g = build_graph()
    with store.transaction() as tx:
        tx.agents.insert(g.agent)
        tx.runs.insert(g.run)
        record_event(tx, type=EventType.RUN_CREATED, run=g.run, actor=SYSTEM)
    for repo, model in [
        ("action_executions", g.execution),
        ("approvals", g.approval),
        ("commands", g.command),
    ]:
        with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
            if repo == "approvals":
                tx.action_executions.insert(g.execution)
                record_event(tx, type=EventType.ACTION_REQUESTED, run=g.run, actor=SYSTEM)
            getattr(tx, repo).insert(model)
    with store.transaction() as tx:
        tx.action_executions.insert(g.execution.model_copy(update={"state": ActionState.PENDING}))
        record_event(tx, type=EventType.ACTION_REQUESTED, run=g.run, actor=SYSTEM,
                     action_execution_id=g.execution.id)  # fmt: skip


# --- acceptance: events cannot be updated or deleted ------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE events SET type = 'run.failed'",
        "DELETE FROM events",
        "UPDATE policy_decisions SET data = '{}'",
        "DELETE FROM policy_decisions",
        "UPDATE verifications SET data = '{}'",
        "DELETE FROM verifications",
    ],
)
def test_database_refuses_to_rewrite_evidence(store: SqliteStore, db_path: Path, sql: str) -> None:
    g = build_graph()
    with store.transaction() as tx:
        tx.agents.insert(g.agent)
        tx.runs.insert(g.run)
        record_event(tx, type=EventType.RUN_CREATED, run=g.run, actor=SYSTEM)
        tx.action_executions.insert(g.execution)
        record_event(tx, type=EventType.ACTION_REQUESTED, run=g.run, actor=SYSTEM)
        tx.policy_decisions.insert(g.decision)
        tx.verifications.insert(g.verification)
    raw = sqlite3.connect(db_path)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw.execute(sql)
    raw.close()


def test_event_repository_exposes_no_update_or_delete(store: SqliteStore) -> None:
    with store.read() as tx:
        assert not hasattr(tx.events, "update")
        assert not hasattr(tx.events, "delete")


def _approval_setup(store: SqliteStore) -> tuple[Graph, ActionExecution]:
    g = build_graph()
    pending = g.execution.model_copy(update={"state": ActionState.PENDING})
    with store.transaction() as tx:
        tx.agents.insert(g.agent)
        tx.runs.insert(g.run)
        record_event(tx, type=EventType.RUN_CREATED, run=g.run, actor=SYSTEM)
        tx.action_executions.insert(pending)
        record_event(tx, type=EventType.ACTION_REQUESTED, run=g.run, actor=SYSTEM)
    return g, pending


def test_an_action_transition_describes_the_approval_beside_it(store: SqliteStore) -> None:
    """An approval's status moves with its action's state; that transition's event covers both."""
    g, pending = _approval_setup(store)
    waiting = pending.model_copy(update={"state": ActionState.WAITING_APPROVAL})
    with store.transaction() as tx:
        tx.approvals.insert(g.approval)
        assert tx.action_executions.update(waiting)
        record_event(tx, type=EventType.ACTION_APPROVAL_REQUESTED, run=g.run, actor=SYSTEM)


def test_an_approval_change_alone_still_needs_an_event(store: SqliteStore) -> None:
    g, _ = _approval_setup(store)
    with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
        tx.approvals.insert(g.approval)  # no action transition beside it, no event


def test_one_transition_covers_only_one_approval_change(store: SqliteStore) -> None:
    g, pending = _approval_setup(store)
    waiting = pending.model_copy(update={"state": ActionState.WAITING_APPROVAL})
    second = g.approval.model_copy(update={"id": "second-approval"})
    with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
        tx.approvals.insert(g.approval)
        tx.approvals.insert(second)
        assert tx.action_executions.update(waiting)
        record_event(tx, type=EventType.ACTION_APPROVAL_REQUESTED, run=g.run, actor=SYSTEM)


def test_the_transition_still_needs_its_own_event(store: SqliteStore) -> None:
    g, pending = _approval_setup(store)
    waiting = pending.model_copy(update={"state": ActionState.WAITING_APPROVAL})
    with pytest.raises(StorageError, match="without an event"), store.transaction() as tx:
        tx.approvals.insert(g.approval)
        assert tx.action_executions.update(waiting)
