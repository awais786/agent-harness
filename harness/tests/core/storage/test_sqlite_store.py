"""SQLite storage backend (H-03, ADR-02)."""

import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentic_harness_core.core.enums import ApprovalStatus, CommandStatus, EventType, RunState
from agentic_harness_core.core.models import Agent, ExecutionEvent, Run
from agentic_harness_core.core.storage import (
    IntegrityError,
    SchemaVersionError,
    StorageError,
)
from agentic_harness_core.core.storage.migrations import Migration, load_migrations
from agentic_harness_core.core.storage.sqlite import SqliteStore, _enable_wal, _statements

from .factories import HUMAN, SYSTEM, build_graph, insert_graph


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "harness.db"


@pytest.fixture
def store(db_path: Path) -> Iterator[SqliteStore]:
    s = SqliteStore(db_path, require_events=False)
    yield s
    s.close()


def pragma(store: SqliteStore, name: str) -> object:
    return store.connection.execute(f"PRAGMA {name}").fetchone()[0]


# --- connection settings (ADR-02) ----------------------------------------------


def test_connection_pragmas(store: SqliteStore) -> None:
    assert pragma(store, "journal_mode") == "wal"
    assert pragma(store, "busy_timeout") == 5000
    assert pragma(store, "foreign_keys") == 1
    assert pragma(store, "synchronous") == 1  # NORMAL


def test_durable_transaction_uses_full_sync_then_restores(store: SqliteStore) -> None:
    with store.transaction(durable=True):
        assert pragma(store, "synchronous") == 2  # FULL
    assert pragma(store, "synchronous") == 1


def test_nested_transactions_are_refused(store: SqliteStore) -> None:
    with store.transaction(), pytest.raises(StorageError), store.transaction():
        pass


# --- migrations ----------------------------------------------------------------


def test_migrations_are_packaged_and_contiguous() -> None:
    migrations = load_migrations()
    assert migrations[0].version == 1
    assert [m.version for m in migrations] == list(range(1, len(migrations) + 1))


def test_schema_version_recorded_and_not_reapplied(db_path: Path) -> None:
    SqliteStore(db_path).close()
    SqliteStore(db_path).close()  # second open must be a no-op
    rows = sqlite3.connect(db_path).execute("SELECT version FROM schema_version").fetchall()
    assert rows == [(m.version,) for m in load_migrations()]


def test_newer_database_than_code_is_refused(db_path: Path) -> None:
    SqliteStore(db_path).close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO schema_version VALUES (999, 'future', '2030-01-01')")
    with pytest.raises(SchemaVersionError):
        SqliteStore(db_path)


def test_failed_migration_is_rolled_back(db_path: Path) -> None:
    bad = [
        *load_migrations(),
        Migration(
            version=len(load_migrations()) + 1,
            name="broken",
            sql="CREATE TABLE extra (x INTEGER);\nTHIS IS NOT SQL;",
        ),
    ]
    with pytest.raises(sqlite3.Error):
        SqliteStore(db_path, migrations=bad)
    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "extra" not in tables
    assert conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == bad[-2].version


def test_non_contiguous_migrations_are_refused(db_path: Path) -> None:
    with pytest.raises(SchemaVersionError):
        SqliteStore(db_path, migrations=[Migration(version=2, name="x", sql="SELECT 1;")])


# --- repositories: round trip for every entity -----------------------------------


ENTITIES = [
    ("agents", "agent", {"id"}),
    ("runs", "run", {"id"}),
    ("budgets", "budget", {"run_id"}),
    ("action_definitions", "definition", {"name", "version"}),
    ("action_executions", "execution", {"id"}),
    ("sensitive_arguments", "sensitive", {"action_execution_id"}),
    ("policies", "policy", {"name", "version"}),
    ("policy_decisions", "decision", {"id"}),
    ("approvals", "approval", {"id"}),
    ("commands", "command", {"id"}),
    ("events", "event", {"event_id"}),
    ("verifications", "verification", {"id"}),
]


@pytest.mark.parametrize(("repo", "attr", "key"), ENTITIES, ids=[e[0] for e in ENTITIES])
def test_round_trip(store: SqliteStore, repo: str, attr: str, key: set[str]) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
    model = getattr(g, attr)
    with store.read() as tx:
        loaded = getattr(tx, repo).get(**{k: getattr(model, k) for k in key})
    assert loaded == model


def test_get_missing_returns_none(store: SqliteStore) -> None:
    with store.read() as tx:
        assert tx.agents.get(id="nope") is None


def test_get_with_wrong_key_is_refused(store: SqliteStore) -> None:
    with store.read() as tx, pytest.raises(ValueError, match="key"):
        tx.agents.get(name="demo-agent")


# --- constraints -----------------------------------------------------------------


def test_agent_names_are_unique(store: SqliteStore) -> None:
    with store.transaction() as tx:
        tx.agents.insert(Agent(name="dup"))
    with pytest.raises(IntegrityError), store.transaction() as tx:
        tx.agents.insert(Agent(name="dup"))


def test_foreign_keys_are_enforced(store: SqliteStore) -> None:
    with pytest.raises(IntegrityError), store.transaction() as tx:
        tx.runs.insert(Run(agent_id="no-such-agent"))


def test_idempotency_key_unique_per_action(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
    dup = g.execution.model_copy(update={"id": "another-id", "step_seq": 2})
    with pytest.raises(IntegrityError), store.transaction() as tx:
        tx.action_executions.insert(dup)


def test_event_seq_unique_per_run(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
    dup = g.event.model_copy(update={"event_id": "another-id"})
    with pytest.raises(IntegrityError), store.transaction() as tx:
        tx.events.insert(dup)


# --- transactions ------------------------------------------------------------------


def test_exception_rolls_back_the_whole_transaction(store: SqliteStore) -> None:
    class Boom(Exception):
        pass

    agent = Agent(name="a")
    with pytest.raises(Boom), store.transaction() as tx:
        tx.agents.insert(agent)
        raise Boom
    with store.read() as tx:
        assert tx.agents.get(id=agent.id) is None


def test_read_transaction_refuses_writes(store: SqliteStore) -> None:
    with store.read() as tx, pytest.raises(StorageError, match="read-only"):
        tx.agents.insert(Agent(name="a"))


def test_repository_unusable_after_transaction_ends(store: SqliteStore) -> None:
    with store.transaction() as tx:
        pass
    with pytest.raises(StorageError):
        tx.agents.insert(Agent(name="a"))


# --- update with compare-and-set ---------------------------------------------------


def test_update_replaces_the_record(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
        assert tx.runs.update(g.run.model_copy(update={"state": RunState.RUNNING}))
    with store.read() as tx:
        loaded = tx.runs.get(id=g.run.id)
    assert loaded is not None
    assert loaded.state is RunState.RUNNING
    with store.read() as tx:
        assert tx.runs.find(where={"state": RunState.RUNNING}) == [loaded]


def test_compare_and_set_applies_once(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
    decided = g.approval.model_copy(
        update={
            "status": ApprovalStatus.APPROVED,
            "decided_by": HUMAN,
            "decided_at": g.approval.requested_at,
        }
    )
    expect = {"status": ApprovalStatus.PENDING}
    with store.transaction() as tx:
        assert tx.approvals.update(decided, expect=expect) is True
    with store.transaction() as tx:
        assert tx.approvals.update(decided, expect=expect) is False


def test_update_of_missing_record_returns_false(store: SqliteStore) -> None:
    with store.transaction() as tx:
        assert tx.agents.update(Agent(name="ghost")) is False


def test_update_rejects_unknown_expect_column(store: SqliteStore) -> None:
    with store.transaction() as tx, pytest.raises(ValueError, match="column"):
        tx.agents.update(Agent(name="a"), expect={"bogus": 1})


# --- find ---------------------------------------------------------------------------


def test_find_filters_orders_and_limits(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
        for i in range(3):
            tx.commands.insert(
                g.command.model_copy(update={"id": f"c{i}", "status": CommandStatus.APPLIED})
            )
    with store.read() as tx:
        pending = tx.commands.find(where={"run_id": g.run.id, "status": CommandStatus.PENDING})
        applied = tx.commands.find(where={"status": CommandStatus.APPLIED}, limit=2)
        newest_first = tx.commands.find(order_by="-created_at")
    assert [c.id for c in pending] == [g.command.id]
    assert len(applied) == 2
    assert len(newest_first) == 4


def test_find_refuses_unknown_columns(store: SqliteStore) -> None:
    with store.read() as tx:
        with pytest.raises(ValueError, match="column"):
            tx.agents.find(where={"data; DROP TABLE agents": 1})
        with pytest.raises(ValueError, match="column"):
            tx.agents.find(order_by="bogus")


def test_timestamps_sort_chronologically(store: SqliteStore) -> None:
    """Index columns use a fixed-width format; '...:00Z' must not sort after '...:00.5Z'."""
    with store.transaction() as tx:
        tx.agents.insert(Agent(name="late", created_at=datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC)))
        tx.agents.insert(
            Agent(name="early", created_at=datetime(2026, 1, 1, 0, 0, 0, 500000, tzinfo=UTC))
        )
        tx.agents.insert(Agent(name="earliest", created_at=datetime(2026, 1, 1, tzinfo=UTC)))
    with store.read() as tx:
        names = [a.name for a in tx.agents.find(order_by="created_at")]
    assert names == ["earliest", "early", "late"]


def test_events_for_run_after_seq(store: SqliteStore) -> None:
    g = build_graph()
    with store.transaction() as tx:
        insert_graph(tx, g)
        for seq in (3, 2, 4):
            tx.events.insert(
                ExecutionEvent(
                    seq=seq,
                    type=EventType.RUN_STARTED,
                    run_id=g.run.id,
                    agent_id=g.agent.id,
                    actor=SYSTEM,
                )
            )
    with store.read() as tx:
        assert [e.seq for e in tx.events.list_for_run(g.run.id)] == [1, 2, 3, 4]
        assert [e.seq for e in tx.events.list_for_run(g.run.id, after_seq=2)] == [3, 4]
        assert [e.seq for e in tx.events.list_for_run(g.run.id, after_seq=1, limit=1)] == [2]


def test_events_have_no_update_method(store: SqliteStore) -> None:
    with store.transaction() as tx:
        assert not hasattr(tx.events, "update")


# --- acceptance: data survives process restart ------------------------------------


def test_data_survives_process_restart(db_path: Path) -> None:
    g = build_graph()
    store = SqliteStore(db_path, require_events=False)
    with store.transaction() as tx:
        insert_graph(tx, g)
    store.close()

    code = (
        "import sys; from agentic_harness_core.core.storage.sqlite import SqliteStore; "
        "s = SqliteStore(sys.argv[1]); "
        "tx_ctx = s.read(); tx = tx_ctx.__enter__(); "
        "print(tx.runs.get(id=sys.argv[2]).model_dump_json()); tx_ctx.__exit__(None, None, None)"
    )
    out = subprocess.run(  # noqa: S603 - fixed interpreter and code
        [sys.executable, "-c", code, str(db_path), g.run.id],
        capture_output=True,
        text=True,
        check=True,
    )
    assert Run.model_validate_json(out.stdout) == g.run


# --- error paths ------------------------------------------------------------------------


def test_statement_splitter() -> None:
    script = "CREATE TABLE a (x TEXT DEFAULT ';');\n-- trailing comment\n"
    assert list(_statements(script)) == ["CREATE TABLE a (x TEXT DEFAULT ';');"]
    assert list(_statements("SELECT 1;\nSELECT 2")) == ["SELECT 1;", "SELECT 2"]


def test_in_memory_database_is_refused() -> None:
    with pytest.raises(StorageError, match="WAL"):
        SqliteStore(":memory:")


def test_driver_errors_become_storage_errors(db_path: Path) -> None:
    store = SqliteStore(db_path)
    store.close()
    with pytest.raises(StorageError), store.read():
        pass


class _FlakyConnection:
    """Stands in for sqlite3.Connection: fails the WAL switch `failures` times."""

    def __init__(self, failures: int, message: str = "database is locked") -> None:
        self.failures = failures
        self.message = message

    def execute(self, sql: str) -> "_FlakyConnection":
        if sql == "PRAGMA journal_mode":
            self.result = "delete"
        elif self.failures > 0:
            self.failures -= 1
            raise sqlite3.OperationalError(self.message)
        else:
            self.result = "wal"
        return self

    def fetchone(self) -> tuple[str]:
        return (self.result,)


def test_wal_switch_retries_while_locked() -> None:
    conn = _FlakyConnection(failures=3)
    _enable_wal(conn)  # type: ignore[arg-type]
    assert conn.failures == 0


def test_wal_switch_does_not_retry_other_errors() -> None:
    with pytest.raises(StorageError, match="disk I/O"):
        _enable_wal(_FlakyConnection(failures=1, message="disk I/O error"))  # type: ignore[arg-type]
