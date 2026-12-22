"""TransactionalTable: the outermost layer of every versioned table.

It decides which transaction an operation belongs to - the one passed as `txn`, else the thread's
current one, else a new one that is committed when the operation succeeds - and binds it to the thread,
so the layers below (constraints, indexes, versions) all work in it.  A failing write aborts the whole
transaction; a failing read does not.

Writes first lock the row and find its current version.  `re_evaluate` and `predicate` are then applied
to that version, so a change computed from an older one cannot overwrite a concurrent update.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, List, Optional, Sequence, Tuple

from ..storage.layouts.base import StorageLayout


class TransactionalTable(StorageLayout):
    versioned = True

    def __init__(self, wrapped, name: str, transaction_manager) -> None:
        self.wrapped, self.name, self.transaction_manager = wrapped, name, transaction_manager
        self.lock_manager = transaction_manager.lock_manager

    @property
    def schema(self):
        return self.wrapped.schema

    @property
    def header_page_id(self):
        return self.wrapped.header_page_id

    @property
    def layout_name(self):
        return self.wrapped.layout_name

    def __getattr__(self, name):
        if name == "wrapped":
            raise AttributeError(name)
        return getattr(self.wrapped, name)

    @classmethod
    def create(cls, pool, schema):
        raise NotImplementedError("create the table with Database.create_table")

    @classmethod
    def open(cls, pool, schema, header_page_id):
        raise NotImplementedError("open the table with Database.table")

    @contextmanager
    def _write(self, txn):
        manager = self.transaction_manager
        txn = txn or manager.current
        own = txn is None
        if own:
            txn = manager.begin()
        with manager.bind(txn):
            try:
                self.wrapped.lock_table(write=True)
                yield
            except BaseException:
                manager.abort_if_active(txn)
                raise
            if own:
                manager.commit(txn)

    @contextmanager
    def _read(self, txn):
        if txn is None:
            yield
        else:
            with self.transaction_manager.bind(txn):
                yield

    # ---- writes ---------------------------------------------------------------------------------
    def insert(self, row: Sequence, txn=None) -> Any:
        with self._write(txn):
            return self.wrapped.insert(row)

    def insert_many(self, rows, txn=None) -> List[Any]:
        with self._write(txn):
            return self.wrapped.insert_many(rows)

    def update(self, rid, row: Sequence, txn=None, re_evaluate: Optional[Callable] = None,
               predicate: Optional[Callable] = None) -> Any:
        """Returns the new rid, or None when the current version no longer satisfies `predicate`."""
        with self._write(txn):
            rid, latest = self.wrapped.lock_current(rid)
            if predicate is not None and not predicate(latest):
                return None
            return self.wrapped.update(rid, row if re_evaluate is None else re_evaluate(latest))

    def delete(self, rid, txn=None, predicate: Optional[Callable] = None) -> bool:
        """Returns False when the current version no longer satisfies `predicate`."""
        with self._write(txn):
            rid, latest = self.wrapped.lock_current(rid)
            if predicate is not None and not predicate(latest):
                return False
            self.wrapped.delete(rid)
            return True

    def truncate(self, txn=None) -> int:
        with self._write(txn):
            self.lock_manager.acquire(self.transaction_manager.current, ("table", self.name), "X")
            return self.wrapped.truncate()

    # ---- reads ----------------------------------------------------------------------------------
    def get(self, rid, txn=None) -> Tuple:
        with self._read(txn):
            return self.wrapped.get(rid)

    def fetch(self, rids, columns=None, txn=None):
        with self._read(txn):
            return self.wrapped.fetch(rids, columns)

    def scan(self, columns: Optional[Sequence[str]] = None, txn=None):
        with self._read(txn):
            return self.wrapped.scan(columns)

    def count(self, txn=None) -> int:
        with self._read(txn):
            return self.wrapped.count()

    def lookup(self, column: str, key, txn=None) -> List[Tuple[Any, Tuple]]:
        """Visible (rid, row) pairs with column = key, through an index on `column`."""
        return self._index_read(column, [("=", key)], txn)

    def range_lookup(self, column: str, low=None, high=None, include_low: bool = True,
                     include_high: bool = True, txn=None) -> List[Tuple[Any, Tuple]]:
        conditions = []
        if low is not None:
            conditions.append((">=" if include_low else ">", low))
        if high is not None:
            conditions.append(("<=" if include_high else "<", high))
        return self._index_read(column, conditions, txn)

    def _index_read(self, column, conditions, txn):
        indexes = [m for m in self.wrapped.indexes_on(column) if len(m.columns) == 1]
        with self._read(txn):
            if indexes:
                return list(self.wrapped.fetch(indexes[0].rids_for((), conditions)))
            raise LookupError(f"no index on {self.name}.{column}")

    def page_count(self) -> int:
        return self.wrapped.page_count()

    def flush_meta(self) -> None:
        self.wrapped.flush_meta()

    def drop(self) -> None:
        self.wrapped.drop()
