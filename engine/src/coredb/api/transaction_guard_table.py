"""Outermost layer, in a transaction-enabled database, of the tables that are not versioned.

DSM tables, tables with object columns and tables created before transactions were enabled change their
pages in place, without versions or log records.  They cannot be rolled back, so writing to them inside
an explicit transaction is refused.  When a key constraint connects such a table to others, each write
still runs in a short transaction of its own, which holds the key locks the constraint checks need.
"""
from __future__ import annotations

from ..errors import TransactionError
from ..storage.layouts.base import StorageLayout

_WRITES = ("update_column", "sort_by", "truncate")


class TransactionGuardTable(StorageLayout):
    versioned = False

    def __init__(self, wrapped, name: str, transaction_manager, has_keys) -> None:
        self.wrapped, self.name, self.transaction_manager = wrapped, name, transaction_manager
        self._has_keys = has_keys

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
        value = getattr(self.wrapped, name)
        return (lambda *args, **kwargs: self._write(value, *args, **kwargs)) if name in _WRITES else value

    @classmethod
    def create(cls, pool, schema):
        raise NotImplementedError("create the table with Database.create_table")

    @classmethod
    def open(cls, pool, schema, header_page_id):
        raise NotImplementedError("open the table with Database.table")

    def _write(self, operation, *args, **kwargs):
        manager = self.transaction_manager
        if manager.current is not None:
            raise TransactionError(f"table {self.name!r} does not support explicit transactions")
        if not self._has_keys(self.name):
            return operation(*args, **kwargs)
        txn = manager.begin()
        try:
            result = operation(*args, **kwargs)
        except BaseException:
            manager.abort_if_active(txn)
            raise
        manager.commit(txn)
        return result

    def insert(self, row):
        return self._write(self.wrapped.insert, row)

    def insert_many(self, rows):
        return self._write(self.wrapped.insert_many, rows)

    def update(self, rid, row):
        return self._write(self.wrapped.update, rid, row)

    def delete(self, rid):
        return self._write(self.wrapped.delete, rid)

    def get(self, rid):
        return self.wrapped.get(rid)

    def get_projected(self, rid, columns):
        return self.wrapped.get_projected(rid, columns)

    def scan(self, columns=None):
        return self.wrapped.scan(columns)

    def count(self):
        return self.wrapped.count()

    def page_count(self):
        return self.wrapped.page_count()

    def flush_meta(self):
        self.wrapped.flush_meta()

    def drop(self):
        self.wrapped.drop()
