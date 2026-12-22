"""Enforce catalog key constraints on every ordinary table write.

Checks look at the latest state of the other rows, not at the transaction's snapshot.  Inside a
transaction `Database._key_rids` locks each key it looks up until the transaction ends (shared for a
foreign key that needs its parent, exclusive for a primary key that is added or removed), so two
transactions cannot invalidate each other's checks.
"""
from __future__ import annotations

from typing import Any, Sequence

from ..errors import ConstraintError, DuplicatePrimaryKeyError
from ..storage.layouts.base import StorageLayout


class ConstraintTable(StorageLayout):
    def __init__(self, wrapped: StorageLayout, name: str, database):
        self.wrapped, self.name, self.database = wrapped, name, database

    @property
    def schema(self):
        return self.wrapped.schema

    @property
    def header_page_id(self):
        return self.wrapped.header_page_id

    @property
    def layout_name(self):
        return self.wrapped.layout_name

    @property
    def versioned(self):
        return self.wrapped.versioned

    def __getattr__(self, name):
        if name in ("wrapped", "name", "database"):
            raise AttributeError(name)
        return getattr(self.wrapped, name)

    @classmethod
    def create(cls, pool, schema):
        raise NotImplementedError("create the table with Database.create_table")

    @classmethod
    def open(cls, pool, schema, header_page_id):
        raise NotImplementedError("open the table with Database.table")

    def _key(self, row, cols):
        result = []
        for name in cols:
            i = self.schema.index(name)
            col, value = self.schema.columns[i], row[i]
            result.append(None if value is None else col.from_storage(col.to_storage(value)))
        return tuple(result)

    def _check(self, row, rid=None):
        primary, foreign = self.database.constraints(self.name)
        if not primary and not foreign:
            return
        self.schema.check_row(row)
        key = self._key(row, primary)
        if primary:
            if any(v is None or v != v for v in key):
                raise ConstraintError("primary key cannot contain NULL or NaN")
            matches = self.database._key_rids(self.name, key, "X")
            if any(existing != rid for existing in matches):
                raise DuplicatePrimaryKeyError(f"duplicate primary key in {self.name!r}")
        for fk in foreign:
            values = self._key(row, fk.columns)
            if any(v is None for v in values):
                continue
            if fk.table == self.name and values == key:
                continue
            matches = self.database._key_rids(fk.table, values, "S")
            if not matches or (fk.table == self.name and matches == [rid]):
                raise ConstraintError(f"foreign key {fk.columns} has no matching row in {fk.table!r}")

    def _restrict(self, rid, old, new=None, *, skip_self=False):
        primary, _ = self.database.constraints(self.name)
        if not primary:
            return
        key = self._key(old, primary)
        if new is not None and self._key(new, primary) == key:
            return
        self.database._key_rids(self.name, key, "X")            # waits for transactions using this key
        for child, fk in self.database._referencing(self.name):
            if child == self.name and skip_self:
                continue
            table = self.database.table(child)
            rows = table.scan_live(fk.columns) if table.versioned else table.scan(fk.columns)
            for child_rid, values in rows:
                if child == self.name and child_rid == rid:
                    # The same row may be removed or change its own foreign key.
                    if new is None or self._key(new, fk.columns) != key:
                        continue
                if values == key:
                    raise ConstraintError(f"row in {child!r} references this primary key")

    def _stored(self, rid):
        """The row about to be changed (for a versioned table: its locked, current version)."""
        return self.wrapped.current_row(rid) if self.versioned else self.get(rid)

    def insert(self, row: Sequence) -> Any:
        self._check(row)
        return self.wrapped.insert(row)

    def insert_many(self, rows):
        primary, foreign = self.database.constraints(self.name)
        if not primary and not foreign:
            return self.wrapped.insert_many(rows)
        return [self.insert(row) for row in rows]

    def update(self, rid, row):
        self._check(row, rid)
        primary, _ = self.database.constraints(self.name)
        if primary:
            self._restrict(rid, self._stored(rid), row)
        return self.wrapped.update(rid, row)

    def update_column(self, rid, column, value):
        primary, foreign = self.database.constraints(self.name)
        if primary or foreign:
            old = self.get(rid)
            row = list(old)
            row[self.schema.index(column)] = value
            self._check(row, rid)
            self._restrict(rid, old, row)
        return self.wrapped.update_column(rid, column, value)

    def delete(self, rid):
        primary, _ = self.database.constraints(self.name)
        if primary:
            self._restrict(rid, self._stored(rid))
        self.wrapped.delete(rid)

    def truncate(self):
        rows = self.wrapped.scan_live if self.versioned else self.scan
        primary, _ = self.database.constraints(self.name)
        if primary:
            for rid, row in rows(self.schema.names):
                self._restrict(rid, row, skip_self=True)
        rids = [rid for rid, _ in rows([])]
        for rid in rids:
            self.wrapped.delete(rid)
        return len(rids)

    def get(self, rid):
        return self.wrapped.get(rid)

    def get_projected(self, rid, columns):
        return self.wrapped.get_projected(rid, columns)

    def fetch(self, rids, columns=None):
        return self.wrapped.fetch(rids, columns)

    def estimated_count(self):
        return self.wrapped.estimated_count()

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
