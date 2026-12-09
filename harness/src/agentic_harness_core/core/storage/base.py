"""Storage interface (ADR-02): what the rest of core may rely on, independent of the backend.

All access happens inside a transaction:

    with store.transaction() as tx:          # write: takes the write lock up front
        tx.runs.insert(run)
        tx.events.insert(event)              # same transaction as the state change (FR-11)

    with store.read() as tx:                 # read-only snapshot
        tx.runs.get(id=run_id)

Keep transactions short and never hold one across an `await` on external I/O (ADR-02).
Use `transaction(durable=True)` for the write-ahead EXECUTING commit (ADR-08).
"""

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Protocol, TypeVar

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
)

M = TypeVar("M", bound=BaseModel)


class ReadRepository(Protocol[M]):
    """Read access to one entity type."""

    def get(self, **key: object) -> M | None:
        """The record with this key (all key columns, by name), or None."""
        ...

    def find(
        self,
        where: Mapping[str, object] | None = None,
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[M]:
        """Records whose indexed columns equal `where`. `order_by` is a column name, prefixed
        with `-` for descending; default is insertion order."""
        ...


class AppendOnlyRepository(ReadRepository[M], Protocol[M]):
    """Insert-only access: records can never be changed or removed."""

    def insert(self, model: M) -> None:
        """Add a record. Raises IntegrityError on a duplicate key or missing reference."""
        ...


class Repository(AppendOnlyRepository[M], Protocol[M]):
    """Insert and update access to one entity type."""

    def update(self, model: M, *, expect: Mapping[str, object] | None = None) -> bool:
        """Replace the record with `model`'s key.

        With `expect`, only if the stored indexed columns still equal those values
        (compare-and-set). Returns False if no record matched.
        """
        ...


class EventRepository(AppendOnlyRepository[ExecutionEvent], Protocol):
    """Append-only event history (FR-11)."""

    def list_for_run(
        self, run_id: str, *, after_seq: int = 0, limit: int | None = None
    ) -> list[ExecutionEvent]:
        """A run's events with seq > after_seq, in seq order."""
        ...

    def last_seq(self, run_id: str) -> int:
        """The highest seq recorded for the run, or 0."""
        ...

    def query(
        self,
        *,
        run_id: str | None = None,
        action_execution_id: str | None = None,
        types: Sequence[EventType] | None = None,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[ExecutionEvent]:
        """Events matching every given filter: in seq order when `run_id` is given,
        otherwise in insertion order."""
        ...


class Transaction(Protocol):
    """One unit of work. Repositories are only usable while it is open."""

    @property
    def agents(self) -> Repository[Agent]: ...
    @property
    def runs(self) -> Repository[Run]: ...
    @property
    def budgets(self) -> Repository[Budget]: ...
    @property
    def action_definitions(self) -> Repository[ActionDefinition]: ...
    @property
    def action_executions(self) -> Repository[ActionExecution]: ...
    @property
    def sensitive_arguments(self) -> Repository[SensitiveArguments]: ...
    @property
    def policies(self) -> Repository[Policy]: ...
    @property
    def policy_decisions(self) -> AppendOnlyRepository[PolicyDecision]: ...
    @property
    def approvals(self) -> Repository[Approval]: ...
    @property
    def commands(self) -> Repository[Command]: ...
    @property
    def events(self) -> EventRepository: ...
    @property
    def verifications(self) -> AppendOnlyRepository[Verification]: ...


class Store(Protocol):
    """A storage backend."""

    def transaction(self, *, durable: bool = False) -> AbstractContextManager[Transaction]:
        """A write transaction. Commits on normal exit, rolls back on exception.

        `durable=True` guarantees the commit is on disk before returning (ADR-08 write-ahead).
        """
        ...

    def read(self) -> AbstractContextManager[Transaction]:
        """A read-only transaction with a consistent snapshot. Writes raise StorageError."""
        ...

    def close(self) -> None: ...


__all__: Sequence[str] = [
    "AppendOnlyRepository",
    "EventRepository",
    "ReadRepository",
    "Repository",
    "Store",
    "Transaction",
]
