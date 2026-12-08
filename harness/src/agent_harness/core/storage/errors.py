"""Backend-independent storage errors. Backends translate their driver errors into these."""


class StorageError(Exception):
    """Base class for storage failures."""


class IntegrityError(StorageError):
    """A uniqueness or foreign-key constraint was violated."""


class SchemaVersionError(StorageError):
    """The database schema doesn't match what this version of the code can use."""
