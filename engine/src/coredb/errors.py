"""Exception hierarchy for coredb."""


class DBError(Exception):
    """Base class for every coredb error."""


class ConfigError(DBError):
    """Invalid configuration value."""


class StorageError(DBError):
    """Low-level storage failure."""


class CorruptDatabaseError(StorageError):
    """The database file does not look like a valid coredb file."""


class PageNotFoundError(StorageError):
    """Page id is unknown, unallocated or already freed."""


class RecordNotFoundError(StorageError):
    """Record id does not point to a live record."""


class RecordTooLargeError(StorageError):
    """A record cannot fit in a single page (values larger than a page are not supported)."""


class BufferPoolFullError(DBError):
    """Every frame is pinned; no victim can be evicted."""


class SchemaError(DBError):
    """Row or schema violates the table definition."""


class CatalogError(DBError):
    """Unknown/duplicate table, bad layout name, ..."""


class IndexOperationError(DBError):
    """An index operation was invalid (bad key, bad option, unsupported request)."""

class DuplicateKeyError(IndexOperationError):
    """A unique index already holds this key."""

class KeyTooLargeError(IndexOperationError):
    """An encoded index key exceeds the maximum key size."""

class ObjectStoreError(DBError):
    """An object store operation was invalid (bad reference, locked store, mode mismatch)."""

class ObjectNotFoundError(ObjectStoreError):
    """The reference names no stored object (never existed, deleted, or stale)."""

class ObjectCorruptError(ObjectStoreError):
    """A stored object is damaged (checksum, length or page chain does not match)."""

class SecurityError(DBError):
    """Invalid use of an encryption hook (bad key size, bad nonce)."""

class DecryptionError(SecurityError):
    """Wrong key, wrong object, or the stored data was changed."""


class MutationRecoveryError(DBError):
    """A table mutation failed and its index state could not be fully recovered.

    ``committed`` is True when the row mutation definitely committed, False when
    it definitely rolled back, and None when the outcome is unknown. Callers that
    maintain external references use this state to commit, undo, or conservatively
    retain both old and new references until a database-wide recount.
    """

    def __init__(self, message: str, *, committed: bool | None = None):
        super().__init__(message)
        self.committed = committed


class QueryError(DBError):
    """Invalid query, expression or execution option."""


class QuerySyntaxError(QueryError):
    """Lexical or grammatical error with a source location."""

    def __init__(self, message: str, line: int, column: int):
        self.line, self.column = line, column
        super().__init__(f"SyntaxError at line {line}, col {column}: {message}")


class ParameterError(QueryError):
    """Missing, extra or unsupported query parameters."""


class ConstraintError(SchemaError):
    """Primary-key or foreign-key constraint violation."""


class DuplicatePrimaryKeyError(ConstraintError, DuplicateKeyError):
    """A row with the same primary key already exists."""


class TransactionError(DBError):
    """Transaction or recovery operation failure."""


class TransactionStateError(TransactionError):
    """Invalid transaction state transition."""


class DeadlockError(TransactionError):
    """A transaction was selected as a deadlock victim."""


class SerializationError(TransactionError):
    """A transaction conflicts with a serialization constraint."""


class LockTimeoutError(TransactionError):
    """A transaction lock request timed out."""
