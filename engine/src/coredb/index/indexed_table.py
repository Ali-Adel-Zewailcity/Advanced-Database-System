"""IndexedTable: a table whose indexes can never go out of step with its rows.

It wraps any storage layout (NSM or DSM) and implements the same `StorageLayout` interface, so
`Database.table()` returns it for every table.  Because the maintenance lives here and not in the
query layer, every write path - the direct API, SQL, bulk loaders - updates all indexes.

Statement atomicity: everything that can fail for a reason the caller causes (a bad value, a key
that is too large, a unique violation) is checked BEFORE the row is written, so a rejected
statement leaves neither a row nor an index entry behind.  If an index operation still fails
after the row was written (an I/O error), the entries already made are undone, the row change
is reverted when possible, and otherwise the table's indexes are rebuilt from the rows.

Index entries of a deleted row are removed immediately, i.e. before its slot can be reused by a
later insert.  Rows with a NULL (or NaN) in a key column are not indexed.

Layout-specific operations are forwarded to the wrapped table: `sort_by` (DSM) renumbers every
row, so all indexes of the table are rebuilt afterwards; `update_column` (DSM) maintains the
indexes that contain that column.
"""
from __future__ import annotations

from typing import Any, Callable, Iterator, List, Optional, Sequence, Tuple

from ..errors import DuplicateKeyError, MutationRecoveryError, RecordNotFoundError
from ..storage.layouts.base import StorageLayout
from .manager import IndexManager, ManagedIndex

_OWN = ("inner", "name", "manager", "schema", "header_page_id")


class IndexedTable(StorageLayout):
    def __init__(self, inner: StorageLayout, name: str, manager: IndexManager):
        self.inner = inner
        self.name = name
        self.manager = manager
        self.schema = inner.schema
        self.header_page_id = inner.header_page_id

    # ---- plumbing ---------------------------------------------------------------------
    @property
    def layout_name(self) -> str:                      # type: ignore[override]
        return self.inner.layout_name

    def __getattr__(self, item: str):                  # layout-specific extras (rebuild_free_space_map, ...)
        if item in _OWN:
            raise AttributeError(item)
        return getattr(self.inner, item)

    @classmethod
    def create(cls, pool, schema):                     # pragma: no cover - tables are created by Database
        raise NotImplementedError("create the table with Database.create_table")

    @classmethod
    def open(cls, pool, schema, header_page_id):       # pragma: no cover
        raise NotImplementedError("open the table with Database.table")

    def indexes(self) -> List[ManagedIndex]:
        return list(self.manager.for_table(self.name))

    def indexes_on(self, column: str) -> List[ManagedIndex]:
        """Indexes whose first column is `column` (usable for predicates on it)."""
        return [m for m in self.indexes() if m.columns[0] == column]

    # ---- index scans (used by the query layer) ----------------------------------------------
    def index_scan(self, index_name: str, equals: Sequence[Any] = (),
                   conditions: Sequence[Tuple[str, Any]] = (), reverse: bool = False) -> List[Any]:
        return self.manager.get(index_name).rids_for(equals, conditions, reverse)

    def index_estimate(self, index_name: str, equals: Sequence[Any] = (),
                       conditions: Sequence[Tuple[str, Any]] = ()) -> int:
        return self.manager.get(index_name).estimate(equals, conditions)

    # ---- writes -----------------------------------------------------------------------------------
    def insert(self, row: Sequence) -> Any:
        idxs = self.indexes()
        if not idxs:
            return self.inner.insert(row)
        self.schema.check_row(row)
        keys = [m.key_for_row(row) for m in idxs]                  # validates values and key sizes
        for m, k in zip(idxs, keys):
            if m.unique and k is not None and m.index.contains(k):
                raise DuplicateKeyError(f"duplicate key in unique index {m.name!r}")
        rid = self.inner.insert(row)
        try:
            for m, k in zip(idxs, keys):
                if k is not None:
                    m.index.insert(k, m.rid_bytes(rid))
        except BaseException as original:
            rolled_back = self._undo_insert(rid, original)
            if rolled_back:
                raise
        return rid

    def insert_many(self, rows) -> List[Any]:
        if not self.indexes():                                     # keep the layout's own bulk path (DSM: column at a time)
            return self.inner.insert_many(rows)
        return [self.insert(r) for r in rows]

    def _rebuild_after_failure(self, original: BaseException, operation: str) -> None:
        """Rebuild from the table's actual contents, preserving the original error.

        If rebuilding also fails, the caller cannot know whether the row mutation
        committed. ``MutationRecoveryError`` lets outer wrappers retain references
        conservatively rather than accidentally freeing an object still in use.
        """
        try:
            self.rebuild_indexes()
        except BaseException as recovery_error:
            raise MutationRecoveryError(
                f"{operation} failed ({original!r}) and index recovery also failed "
                f"({recovery_error!r}); table/index state requires recovery",
                committed=None,
            ) from recovery_error

    def _undo_insert(self, rid: Any, original: BaseException) -> bool:
        """Undo a row insert. Return False only if the insert had to be kept."""
        try:
            self.inner.delete(rid)
        except BaseException:
            # The delete may have failed before or after the row was removed.
            # Rebuild first, then inspect the actual table state to decide whether
            # the insert was rolled back or must be treated as committed.
            try:
                self.rebuild_indexes()
            except BaseException as recovery_error:
                raise MutationRecoveryError(
                    f"insert failed ({original!r}); row rollback and index recovery "
                    f"also failed ({recovery_error!r})", committed=None,
                ) from recovery_error
            try:
                self.inner.get(rid)
            except RecordNotFoundError:
                return True
            return False
        self._rebuild_after_failure(original, "insert rollback")
        return True

    def _modify(self, rid: Any, new_row: Sequence, mutate: Callable[[], Any],
                only_column: Optional[str] = None) -> Any:
        idxs = [m for m in self.indexes() if only_column is None or only_column in m.columns]
        if not idxs:
            return mutate()
        old = self.inner.get(rid)
        old_keys = [m.key_for_row(old) for m in idxs]
        new_keys = [m.key_for_row(new_row) for m in idxs]
        for m, ok, nk in zip(idxs, old_keys, new_keys):
            if m.unique and nk is not None and nk != ok and m.index.contains(nk):
                raise DuplicateKeyError(f"duplicate key in unique index {m.name!r}")
        new_rid = mutate()                                         # may move the row to a new RID
        try:
            for m, ok, nk in zip(idxs, old_keys, new_keys):
                if ok == nk and new_rid == rid:
                    continue
                if ok is not None:
                    m.index.delete(ok, m.rid_bytes(rid))
                if nk is not None:
                    m.index.insert(nk, m.rid_bytes(new_rid))
        except BaseException as original:
            # The row mutation is already committed and may have changed its RID.
            # Do not attempt a compensating update here: restoring a larger old row
            # can itself relocate it and make the caller's RID stale. Rebuild from
            # the actual rows and treat the update as successful if recovery works.
            try:
                self.rebuild_indexes()
            except BaseException as recovery_error:
                raise MutationRecoveryError(
                    f"update index maintenance failed ({original!r}) and index "
                    f"rebuild failed ({recovery_error!r}); run index recovery",
                    committed=True,
                ) from recovery_error
        return new_rid

    def update(self, rid: Any, row: Sequence) -> Any:
        if not self.indexes():
            return self.inner.update(rid, row)
        self.schema.check_row(row)
        return self._modify(rid, row, lambda: self.inner.update(rid, row))

    def update_column(self, rid: Any, column: str, value: Any) -> None:
        fn = getattr(self.inner, "update_column")                  # AttributeError for layouts without it
        affected = [m for m in self.indexes() if column in m.columns]
        if not affected:
            return fn(rid, column, value)
        new_row = list(self.inner.get(rid))
        new_row[self.schema.index(column)] = value
        self._modify(rid, new_row, lambda: (fn(rid, column, value), rid)[1], only_column=column)

    def delete(self, rid: Any) -> None:
        idxs = self.indexes()
        if not idxs:
            return self.inner.delete(rid)
        old = self.inner.get(rid)
        keys = [m.key_for_row(old) for m in idxs]
        # Remove index entries while the row still exists. If an index operation
        # fails, rebuilding sees the unchanged row; no row restoration or RID
        # substitution is necessary. Only delete the slot after every index has
        # accepted its deletion.
        try:
            for m, k in zip(idxs, keys):
                if k is not None:
                    m.index.delete(k, m.rid_bytes(rid))
        except BaseException as original:
            self._rebuild_after_failure(original, "delete index maintenance")
            raise
        try:
            self.inner.delete(rid)
        except BaseException as original:
            self._rebuild_after_failure(original, "row delete")
            try:
                self.inner.get(rid)
            except RecordNotFoundError:
                # The row was removed even though the storage call reported an
                # error. Treat it as committed so ObjectTable releases its refs.
                return
            raise

    def sort_by(self, column: str, descending: bool = False) -> None:
        fn = getattr(self.inner, "sort_by")
        fn(column, descending)
        self.rebuild_indexes()                                     # every row position changed

    def rebuild_indexes(self) -> None:
        """Recreate every index of this table from its rows."""
        for m in self.indexes():
            self.manager.rebuild(m, self.inner)

    # ---- reads and the rest of the interface -----------------------------------------------------------
    def get(self, rid: Any) -> Tuple:
        return self.inner.get(rid)

    def get_projected(self, rid: Any, columns: Sequence[str]) -> Tuple:
        return self.inner.get_projected(rid, columns)

    def scan(self, columns: Optional[Sequence[str]] = None) -> Iterator[Tuple[Any, Tuple]]:
        return self.inner.scan(columns)

    def count(self) -> int:
        return self.inner.count()

    def page_count(self) -> int:
        return self.inner.page_count()

    def flush_meta(self) -> None:
        self.inner.flush_meta()

    def drop(self) -> None:
        self.manager.drop_table(self.name)
        self.inner.drop()
