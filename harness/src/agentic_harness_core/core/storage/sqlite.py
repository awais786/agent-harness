"""SQLite storage backend (ADR-02).

One `SqliteStore` per process (agent application, CLI, API), all sharing one database file:

- WAL journal mode, so readers never block the writer.
- `busy_timeout` of 5 s: a process waits for the write lock rather than failing.
- Write transactions start with `BEGIN IMMEDIATE`, taking the write lock up front. A deferred
  transaction that reads and then writes can fail with "database is locked" without waiting,
  because SQLite can't wait for a lock upgrade inside a WAL snapshot.
- `synchronous=NORMAL`, switched to FULL for durable transactions (the ADR-08 write-ahead commit).

A store is not thread-safe: use one per thread. Calls are synchronous and fast; never hold a
transaction across an `await` on external I/O.
"""

import sqlite3
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from pydantic import BaseModel

from agentic_harness_core.core.enums import EventType
from agentic_harness_core.core.models import (
    ActionDefinition,
    ActionExecution,
    Agent,
    Approval,
    Budget,
    Command,
    ExecutionEvent,
    Policy,
    PolicyDecision,
    Run,
    SensitiveArguments,
    Verification,
    utc_now,
)
from agentic_harness_core.core.storage.errors import (
    IntegrityError,
    SchemaVersionError,
    StorageError,
)
from agentic_harness_core.core.storage.migrations import Migration, load_migrations

__all__ = ["BUSY_TIMEOUT_MS", "SqliteStore", "apply_migrations"]

BUSY_TIMEOUT_MS = 5000


# --- value conversion ------------------------------------------------------------


def _timestamp(value: datetime) -> str:
    """Fixed-width UTC text that sorts chronologically."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _to_sql(value: object) -> object:
    if isinstance(value, datetime):
        return _timestamp(value)
    if isinstance(value, Enum):
        return value.value
    return value


# --- migrations ----------------------------------------------------------------------


def _statements(sql: str) -> Iterator[str]:
    """Split a script into complete statements (handles `;` inside triggers and strings)."""
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer.strip()
            buffer = ""
    rest = "\n".join(
        line for line in buffer.splitlines() if line.strip() and not line.strip().startswith("--")
    )
    if rest:
        yield rest  # incomplete trailing statement: let SQLite report the error


def apply_migrations(conn: sqlite3.Connection, migrations: Sequence[Migration]) -> None:
    """Apply pending migrations, one transaction each.

    Safe when several processes start at once: each migration re-checks the recorded version
    after taking the write lock.
    """
    expected = list(range(1, len(migrations) + 1))
    if [m.version for m in migrations] != expected:
        raise SchemaVersionError(
            f"migration versions must be 1..N with no gaps, got {[m.version for m in migrations]}"
        )
    latest = len(migrations)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL) STRICT"
    )
    for migration in migrations:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT coalesce(max(version), 0) FROM schema_version").fetchone()
            current = int(row[0])
            if current > latest:
                raise SchemaVersionError(
                    f"database schema version {current} is newer than this code supports "
                    f"({latest}); upgrade agentic-harness-core"
                )
            if migration.version > current:
                for statement in _statements(migration.sql):
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
                    (migration.version, migration.name, _timestamp(utc_now())),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


# --- repositories ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Spec[M: BaseModel]:
    """How a model maps to a table. `columns` are model attribute names stored as columns
    (including the key); everything else lives only in the JSON `data` column."""

    table: str
    model: type[M]
    key: tuple[str, ...]
    columns: tuple[str, ...]
    state_column: str | None = None
    """Set for tables whose rows have a lifecycle; changing it requires an event (H-04)."""
    described_by: str | None = None
    """A table whose state transition, in the same transaction, describes this table's state
    change too. An approval's status always moves with its action execution's state, and that
    transition's event (`action.approval_requested`, `action.approved`, `action.rejected`,
    `approval.expired`) carries the approval ID. Each transition covers one change; a change
    with no transition beside it still needs its own event."""


class _Transaction:
    """An open SQLite transaction; repositories route every statement through it."""

    def __init__(self, conn: sqlite3.Connection, *, writable: bool) -> None:
        self._conn = conn
        self._writable = writable
        self._open = True
        self._state_changes: list[str] = []
        self._transitions: dict[str, int] = {}  # table -> state updates in this transaction
        self._described: list[str] = []  # tables whose changes another transition may cover
        self._events_recorded = 0
        self.agents = _Repository(self, _AGENTS)
        self.runs = _Repository(self, _RUNS)
        self.budgets = _Repository(self, _BUDGETS)
        self.action_definitions = _Repository(self, _ACTION_DEFINITIONS)
        self.action_executions = _Repository(self, _ACTION_EXECUTIONS)
        self.sensitive_arguments = _Repository(self, _SENSITIVE_ARGUMENTS)
        self.policies = _Repository(self, _POLICIES)
        self.policy_decisions = _AppendOnlyRepository(self, _POLICY_DECISIONS)
        self.approvals = _Repository(self, _APPROVALS)
        self.commands = _Repository(self, _COMMANDS)
        self.events = _EventRepository(self, _EVENTS)
        self.verifications = _AppendOnlyRepository(self, _VERIFICATIONS)

    def close(self) -> None:
        self._open = False

    def note_state_change(
        self, description: str, *, table: str, update: bool, described_by: str | None
    ) -> None:
        self._state_changes.append(description)
        if update:
            self._transitions[table] = self._transitions.get(table, 0) + 1
        if described_by is not None:
            self._described.append(described_by)

    def note_event(self) -> None:
        self._events_recorded += 1

    def check_events(self) -> None:
        """No state change without its event (FR-11, ADR-04): each state change in this
        transaction needs at least one event recorded in the same transaction."""
        available = dict(self._transitions)
        covered = 0
        for table in self._described:
            if available.get(table, 0) > 0:
                available[table] -= 1
                covered += 1
        if len(self._state_changes) - covered > self._events_recorded:
            raise StorageError(
                f"state change without an event: {len(self._state_changes)} state change(s) "
                f"({'; '.join(self._state_changes)}) but {self._events_recorded} event(s) "
                "recorded in this transaction; use agentic_harness_core.core.events.record_event"
            )

    def execute(self, sql: str, params: Sequence[object] = (), *, write: bool) -> sqlite3.Cursor:
        if not self._open:
            raise StorageError("transaction is closed")
        if write and not self._writable:
            raise StorageError("read-only transaction: use store.transaction() to write")
        try:
            return self._conn.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            raise IntegrityError(str(exc)) from exc
        except sqlite3.Error as exc:
            raise StorageError(str(exc)) from exc


class _ReadRepository[M: BaseModel]:
    def __init__(self, tx: _Transaction, spec: _Spec[M]) -> None:
        self._tx = tx
        self._spec = spec

    def _check_columns(self, names: Mapping[str, object] | Sequence[str]) -> None:
        unknown = set(names) - set(self._spec.columns)
        if unknown:
            raise ValueError(
                f"unknown column(s) for {self._spec.table}: {sorted(unknown)}; "
                f"indexed columns are {list(self._spec.columns)}"
            )

    def _load(self, rows: list[tuple[str]]) -> list[M]:
        return [self._spec.model.model_validate_json(row[0]) for row in rows]

    def get(self, **key: object) -> M | None:
        if set(key) != set(self._spec.key):
            raise ValueError(f"{self._spec.table} key is {list(self._spec.key)}, got {list(key)}")
        where = " AND ".join(f"{name} = ?" for name in self._spec.key)
        params = [_to_sql(key[name]) for name in self._spec.key]
        rows = self._tx.execute(
            f"SELECT data FROM {self._spec.table} WHERE {where}",  # noqa: S608 - names are fixed
            params,
            write=False,
        ).fetchall()
        loaded = self._load(rows)
        return loaded[0] if loaded else None

    def find(
        self,
        where: Mapping[str, object] | None = None,
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[M]:
        where = where or {}
        self._check_columns(where)
        sql = f"SELECT data FROM {self._spec.table}"  # noqa: S608 - names are fixed
        params: list[object] = []
        if where:
            sql += " WHERE " + " AND ".join(f"{name} = ?" for name in where)
            params += [_to_sql(value) for value in where.values()]
        if order_by:
            column = order_by.removeprefix("-")
            self._check_columns([column])
            sql += f" ORDER BY {column} {'DESC' if order_by.startswith('-') else 'ASC'}, rowid"
        else:
            sql += " ORDER BY rowid"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self._load(self._tx.execute(sql, params, write=False).fetchall())


class _AppendOnlyRepository[M: BaseModel](_ReadRepository[M]):
    def insert(self, model: M) -> None:
        columns = (*self._spec.columns, "data")
        params = [_to_sql(getattr(model, name)) for name in self._spec.columns]
        params.append(model.model_dump_json())
        self._tx.execute(
            f"INSERT INTO {self._spec.table} ({', '.join(columns)}) "  # noqa: S608 - fixed names
            f"VALUES ({', '.join('?' * len(columns))})",
            params,
            write=True,
        )
        if self._spec.state_column:
            self._tx.note_state_change(
                f"new {self._spec.table} row in {getattr(model, self._spec.state_column)}",
                table=self._spec.table,
                update=False,
                described_by=self._spec.described_by,
            )


class _Repository[M: BaseModel](_AppendOnlyRepository[M]):
    def update(self, model: M, *, expect: Mapping[str, object] | None = None) -> bool:
        expect = expect or {}
        self._check_columns(expect)
        settable = [name for name in self._spec.columns if name not in self._spec.key]
        assignments = ", ".join([*(f"{name} = ?" for name in settable), "data = ?"])
        conditions = [*self._spec.key, *expect]
        params: list[object] = [_to_sql(getattr(model, name)) for name in settable]
        params.append(model.model_dump_json())
        params += [_to_sql(getattr(model, name)) for name in self._spec.key]
        params += [_to_sql(value) for value in expect.values()]
        before = self._state_of(model)
        cursor = self._tx.execute(
            f"UPDATE {self._spec.table} SET {assignments} "  # noqa: S608 - names are fixed
            f"WHERE {' AND '.join(f'{name} = ?' for name in conditions)}",
            params,
            write=True,
        )
        updated = cursor.rowcount == 1
        after = (
            _to_sql(getattr(model, self._spec.state_column)) if self._spec.state_column else None
        )
        if updated and before != after:
            self._tx.note_state_change(
                f"{self._spec.table} {before} -> {after}",
                table=self._spec.table,
                update=True,
                described_by=self._spec.described_by,
            )
        return updated

    def _state_of(self, model: M) -> object:
        """The stored state column of `model`'s row, or None if untracked or missing."""
        if not self._spec.state_column:
            return None
        where = " AND ".join(f"{name} = ?" for name in self._spec.key)
        row = self._tx.execute(
            f"SELECT {self._spec.state_column} FROM {self._spec.table} "  # noqa: S608 - fixed
            f"WHERE {where}",
            [_to_sql(getattr(model, name)) for name in self._spec.key],
            write=False,
        ).fetchone()
        return None if row is None else row[0]


class _EventRepository(_AppendOnlyRepository[ExecutionEvent]):
    def insert(self, model: ExecutionEvent) -> None:
        super().insert(model)
        self._tx.note_event()

    def last_seq(self, run_id: str) -> int:
        row = self._tx.execute(
            "SELECT coalesce(max(seq), 0) FROM events WHERE run_id = ?", [run_id], write=False
        ).fetchone()
        return int(row[0])

    def query(
        self,
        *,
        run_id: str | None = None,
        action_execution_id: str | None = None,
        types: Sequence[EventType] | None = None,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[ExecutionEvent]:
        conditions = ["seq > ?"]
        params: list[object] = [after_seq]
        if run_id is not None:
            conditions.append("run_id = ?")
            params.append(run_id)
        if action_execution_id is not None:
            conditions.append("action_execution_id = ?")
            params.append(action_execution_id)
        if types:
            conditions.append(f"type IN ({', '.join('?' * len(types))})")
            params += [_to_sql(t) for t in types]
        sql = f"SELECT data FROM events WHERE {' AND '.join(conditions)}"  # noqa: S608 - fixed
        sql += " ORDER BY seq, rowid" if run_id is not None else " ORDER BY rowid"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self._load(self._tx.execute(sql, params, write=False).fetchall())

    def list_for_run(
        self, run_id: str, *, after_seq: int = 0, limit: int | None = None
    ) -> list[ExecutionEvent]:
        sql = "SELECT data FROM events WHERE run_id = ? AND seq > ? ORDER BY seq"
        params: list[object] = [run_id, after_seq]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self._load(self._tx.execute(sql, params, write=False).fetchall())


_AGENTS = _Spec("agents", Agent, ("id",), ("id", "name", "created_at"))
_RUNS = _Spec("runs", Run, ("id",), ("id", "agent_id", "state", "created_at"), "state")
_BUDGETS = _Spec("budgets", Budget, ("run_id",), ("run_id",))
_ACTION_DEFINITIONS = _Spec(
    "action_definitions", ActionDefinition, ("name", "version"), ("name", "version")
)
_ACTION_EXECUTIONS = _Spec(
    "action_executions",
    ActionExecution,
    ("id",),
    ("id", "run_id", "action_name", "state", "idempotency_key", "created_at"),
    "state",
)
_SENSITIVE_ARGUMENTS = _Spec(
    "sensitive_arguments",
    SensitiveArguments,
    ("action_execution_id",),
    ("action_execution_id", "created_at"),
)
_POLICIES = _Spec("policies", Policy, ("name", "version"), ("name", "version"))
_POLICY_DECISIONS = _Spec(
    "policy_decisions", PolicyDecision, ("id",), ("id", "action_execution_id", "decided_at")
)
_APPROVALS = _Spec(
    "approvals",
    Approval,
    ("id",),
    ("id", "run_id", "action_execution_id", "status", "expires_at"),
    "status",
    described_by="action_executions",
)
_COMMANDS = _Spec(
    "commands", Command, ("id",), ("id", "run_id", "type", "status", "created_at"), "status"
)
_EVENTS = _Spec(
    "events",
    ExecutionEvent,
    ("event_id",),
    ("event_id", "run_id", "seq", "type", "action_execution_id", "timestamp"),
)
_VERIFICATIONS = _Spec(
    "verifications", Verification, ("id",), ("id", "action_execution_id", "checked_at")
)


# --- store ------------------------------------------------------------------------------


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch the database to WAL mode, tolerating other processes doing the same.

    Changing the journal mode needs exclusive access, and when several processes open a new
    database at once SQLite reports "database is locked" immediately instead of calling the
    busy handler. So: skip if already WAL (the normal case), otherwise retry up to the
    busy timeout.
    """
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    delay = 0.005
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if mode != "wal":
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise StorageError(f"could not enable WAL mode: {exc}") from exc
            time.sleep(delay)
            delay = min(delay * 2, 0.1)
    if mode != "wal":
        raise StorageError(f"could not enable WAL mode (got {mode!r}); use a file path")


class SqliteStore:
    """SQLite implementation of `agentic_harness_core.core.storage.Store`."""

    def __init__(
        self,
        path: str | Path,
        *,
        migrations: Sequence[Migration] | None = None,
        require_events: bool = True,
    ) -> None:
        """Open (and migrate) the database at `path`.

        `require_events=False` disables the "no state change without its event" check; it
        exists only for tests of the storage mechanics themselves.
        """
        self._require_events = require_events
        self._conn = sqlite3.connect(
            path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=True
        )
        self._in_transaction = False
        try:
            self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            _enable_wal(self._conn)
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            apply_migrations(self._conn, load_migrations() if migrations is None else migrations)
        except BaseException:
            self._conn.close()
            raise

    @property
    def connection(self) -> sqlite3.Connection:
        """The underlying connection, for diagnostics and tests. Don't write through it."""
        return self._conn

    @contextmanager
    def _begin(self, begin: str, *, writable: bool) -> Iterator[_Transaction]:
        if self._in_transaction:
            raise StorageError("a transaction is already open on this store")
        self._in_transaction = True
        tx = _Transaction(self._conn, writable=writable)
        try:
            tx.execute(begin, write=False)
            try:
                yield tx
                if writable and self._require_events:
                    tx.check_events()
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            tx.execute("COMMIT", write=False)
        finally:
            tx.close()
            self._in_transaction = False

    @contextmanager
    def transaction(self, *, durable: bool = False) -> Iterator[_Transaction]:
        if durable and not self._in_transaction:
            self._conn.execute("PRAGMA synchronous = FULL")
        try:
            with self._begin("BEGIN IMMEDIATE", writable=True) as tx:
                yield tx
        finally:
            if durable:
                self._conn.execute("PRAGMA synchronous = NORMAL")

    @contextmanager
    def read(self) -> Iterator[_Transaction]:
        with self._begin("BEGIN DEFERRED", writable=False) as tx:
            yield tx

    def close(self) -> None:
        self._conn.close()
