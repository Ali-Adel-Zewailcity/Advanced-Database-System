"""Transaction guard for tables that are not versioned."""
from __future__ import annotations

from typing import Iterable, Optional, Sequence

from ..errors import TransactionError


class TransactionGuardTable:
    versioned = False

    def __init__(self, table, transaction_manager) -> None:
        self._table = table
        self.transaction_manager = transaction_manager
        self.schema = table.schema
        self.header_page_id = table.header_page_id
        self.pool = table.pool
        self.layout_name = table.layout_name

    def _check_write(self) -> None:
        if self.transaction_manager.current is not None:
            raise TransactionError(
                f"table {self.schema.name!r} does not support explicit transactions"
            )

    def insert(self, row: Sequence):
        self._check_write()
        return self._table.insert(row)

    def insert_many(self, rows: Iterable[Sequence]):
        self._check_write()
        return self._table.insert_many(rows)

    def get(self, rid):
        return self._table.get(rid)

    def update(self, rid, row: Sequence):
        self._check_write()
        return self._table.update(rid, row)

    def delete(self, rid) -> None:
        self._check_write()
        return self._table.delete(rid)

    def scan(self, columns: Optional[Sequence[str]] = None):
        return self._table.scan(columns)

    def count(self) -> int:
        return self._table.count()

    def page_count(self) -> int:
        return self._table.page_count()

    def flush_meta(self) -> None:
        self._table.flush_meta()

    def drop(self) -> None:
        self._table.drop()
