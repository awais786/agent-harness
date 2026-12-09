"""Persistence for the harness (ADR-02). The interface is in `base`; SQLite is in `sqlite`."""

from agentic_harness_core.core.storage.base import (
    AppendOnlyRepository,
    EventRepository,
    ReadRepository,
    Repository,
    Store,
    Transaction,
)
from agentic_harness_core.core.storage.errors import (
    IntegrityError,
    SchemaVersionError,
    StorageError,
)

__all__ = [
    "AppendOnlyRepository",
    "EventRepository",
    "IntegrityError",
    "ReadRepository",
    "Repository",
    "SchemaVersionError",
    "StorageError",
    "Store",
    "Transaction",
]
