"""ObjectTable: keeps object reference counts equal to what the rows of a table point at.

A table can declare some of its VARCHAR / TEXT columns as *object columns*; such a column holds either
NULL or an object reference (`obj://...`, see `coredb.objects`).  The wrapper
  * rejects a row whose reference is malformed or names an object that does not exist (before anything
    is written),
  * adds a reference when a row starts pointing at an object and releases it when the row is deleted or
    the reference is replaced; the object is freed when its last reference goes,
  * releases the references of every row when the table is dropped.

Order of operations.  A reference is added BEFORE the row is written and released AFTER the row is
gone, so an interruption can only leave a count too high (the object is kept until the next recount),
never too low (which could free an object a row still uses).  If the row write itself fails the added
references are taken back without freeing anything: the object the caller just stored stays available.

The wrapper sits outside `IndexedTable`, so rows, indexes and references change together; everything
it does not handle (index scans, layout-specific methods) is forwarded to the wrapped table.
"""
from __future__ import annotations

from typing import Any, Callable, Iterator, List, Optional, Sequence, Tuple

from ..errors import MutationRecoveryError, SchemaError
from ..objects.store import ObjectStore
from ..storage.layouts.base import StorageLayout

_OWN = ("wrapped", "name", "columns", "_store", "_pos", "schema", "header_page_id")


class ObjectTable(StorageLayout):
    def __init__(self, wrapped: StorageLayout, name: str, columns: Sequence[str],
                 store: Callable[[], ObjectStore]):
        self.wrapped = wrapped
        self.name = name
        self.columns = list(columns)
        self._store = store
        self.schema = wrapped.schema
        self.header_page_id = wrapped.header_page_id
        self._pos = [self.schema.index(c) for c in self.columns]

    @property
    def layout_name(self) -> str:                       # type: ignore[override]
        return self.wrapped.layout_name

    def __getattr__(self, item: str):
        if item in _OWN:
            raise AttributeError(item)
        return getattr(self.wrapped, item)

    @classmethod
    def create(cls, pool, schema):                      # pragma: no cover
        raise NotImplementedError("create the table with Database.create_table")

    @classmethod
    def open(cls, pool, schema, header_page_id):        # pragma: no cover
        raise NotImplementedError("open the table with Database.table")

    # ---- references of a row ---------------------------------------------------------------------
    def _refs(self, row: Sequence) -> List[str]:
        out = []
        for pos, col in zip(self._pos, self.columns):
            v = row[pos]
            if v is not None:
                if not isinstance(v, str):
                    raise SchemaError(f"column {col!r} holds object references (strings), not {v!r}")
                out.append(v)
        return out

    def _validated(self, row: Sequence) -> List[str]:
        refs = self._refs(row)
        if refs:
            store = self._store()
            for r in refs:
                store.check(r)                          # malformed -> ObjectStoreError, missing -> ObjectNotFoundError
        return refs

    def _take(self, refs: List[str]) -> List[str]:
        store = self._store()
        taken: List[str] = []
        try:
            for r in refs:
                store.add_reference(r)
                taken.append(r)
        except BaseException:
            self._give_back(taken)
            raise
        return taken

    def _give_back(self, refs: List[str]) -> None:
        store = self._store()
        for r in refs:
            try:
                store.release_reference(r, free_when_unreferenced=False)
            except Exception:                           # noqa: BLE001 - best effort; a recount repairs it
                pass

    def _release(self, refs: List[str]) -> None:
        store = self._store()
        for r in refs:
            store.release_reference(r)

    # ---- writes -------------------------------------------------------------------------------------
    def insert(self, row: Sequence) -> Any:
        refs = self._validated(row)
        if not refs:
            return self.wrapped.insert(row)
        taken = self._take(refs)
        try:
            return self.wrapped.insert(row)
        except MutationRecoveryError as exc:
            if exc.committed is False:
                self._give_back(taken)
            # Unknown outcome: keep the new reference as well as any old one.
            # This can leak temporarily, but cannot free an object still in use.
            raise
        except BaseException:
            self._give_back(taken)
            raise

    def insert_many(self, rows) -> List[Any]:
        rows = list(rows)
        if not any(self._refs(r) for r in rows):
            return self.wrapped.insert_many(rows)
        return [self.insert(r) for r in rows]

    def update(self, rid: Any, row: Sequence) -> Any:
        new_refs = self._validated(row)
        old_refs = self._refs(self.wrapped.get(rid))
        if not new_refs and not old_refs:
            return self.wrapped.update(rid, row)
        taken = self._take(new_refs)
        try:
            new_rid = self.wrapped.update(rid, row)
        except MutationRecoveryError as exc:
            if exc.committed is False:
                self._give_back(taken)
            elif exc.committed is True:
                self._release(old_refs)
            # Unknown outcome: retain both old and new references until recount.
            raise
        except BaseException:
            self._give_back(taken)
            raise
        self._release(old_refs)
        return new_rid

    def update_column(self, rid: Any, column: str, value: Any) -> None:
        fn = getattr(self.wrapped, "update_column")     # AttributeError for layouts without it
        if column not in self.columns:
            return fn(rid, column, value)
        pos = self.schema.index(column)
        old = self.wrapped.get(rid)[pos]
        new_row = list(self.wrapped.get(rid))
        new_row[pos] = value
        if value is not None:
            self._validated(new_row)                    # malformed / missing object: nothing is changed
        taken = self._take([value] if value is not None else [])
        try:
            fn(rid, column, value)
        except MutationRecoveryError as exc:
            if exc.committed is False:
                self._give_back(taken)
            elif exc.committed is True and old is not None:
                self._release([old])
            raise
        except BaseException:
            self._give_back(taken)
            raise
        if old is not None:
            self._release([old])

    def delete(self, rid: Any) -> None:
        old_refs = self._refs(self.wrapped.get(rid))
        self.wrapped.delete(rid)
        if old_refs:
            self._release(old_refs)

    def drop(self) -> None:
        refs: List[str] = []
        for _, vals in self.wrapped.scan(self.columns):
            refs.extend(v for v in vals if v is not None)
        self.wrapped.drop()
        if refs:
            self._release(refs)

    def references(self) -> List[str]:
        """Every reference the rows of this table hold (with repeats)."""
        out: List[str] = []
        for _, vals in self.wrapped.scan(self.columns):
            out.extend(v for v in vals if v is not None)
        return out

    # ---- reads and the rest of the interface ------------------------------------------------------------
    def get(self, rid: Any) -> Tuple:
        return self.wrapped.get(rid)

    def get_projected(self, rid: Any, columns: Sequence[str]) -> Tuple:
        return self.wrapped.get_projected(rid, columns)

    def estimated_count(self) -> int:
        return self.wrapped.estimated_count()

    def scan(self, columns: Optional[Sequence[str]] = None) -> Iterator[Tuple[Any, Tuple]]:
        return self.wrapped.scan(columns)

    def count(self) -> int:
        return self.wrapped.count()

    def page_count(self) -> int:
        return self.wrapped.page_count()

    def flush_meta(self) -> None:
        self.wrapped.flush_meta()
