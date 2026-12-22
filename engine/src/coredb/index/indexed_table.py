"""Index lookup wrapper for versioned tables."""
from __future__ import annotations

from typing import Optional, Sequence

from ..errors import RecordNotFoundError
from ..transaction.transaction import Transaction


class IndexedTable:
    versioned = True
    handles_indexes = True
    layout_name = "nsm"

    def __init__(self, table, index_manager) -> None:
        self._table = table
        self.index_manager = index_manager
        self.schema = table.schema
        self.pool = table.pool
        self.header_page_id = table.header_page_id
        self.transaction_manager = table.transaction_manager
        self.lock_manager = table.lock_manager
        self.foreign_keys = getattr(table, "foreign_keys", {})

    def _resolve_txn(self, txn):
        current = txn or self.transaction_manager.current
        if current is not None:
            return current, False
        return self.transaction_manager.begin(), True

    def _finish(self, txn, own, error):
        if error is None:
            if own:
                self.transaction_manager.commit(txn)
        elif txn.state.value == "ACTIVE":
            self.transaction_manager.abort(txn)

    def _visible(self, rid, txn):
        try:
            return self._table.get(rid, txn=txn)
        except RecordNotFoundError:
            return None

    def lookup(
        self,
        column: str,
        key,
        txn: Optional[Transaction] = None,
    ):
        index = self.index_manager.get_index(self.schema.name, column)
        if index is None:
            return []
        rows = []
        for rid in index.search(key):
            row = self._visible(rid, txn)
            if row is not None:
                rows.append((rid, row))
        return rows

    def range_lookup(
        self,
        column: str,
        low=None,
        high=None,
        include_low: bool = True,
        include_high: bool = True,
        txn: Optional[Transaction] = None,
    ):
        index = self.index_manager.get_index(self.schema.name, column)
        if index is None:
            return []
        rows = []
        for _, rid in index.range_scan(
            low=low,
            high=high,
            include_low=include_low,
            include_high=include_high,
        ):
            row = self._visible(rid, txn)
            if row is not None:
                rows.append((rid, row))
        return rows

    def insert(self, row: Sequence, txn: Optional[Transaction] = None):
        txn, own = self._resolve_txn(txn)
        error = None
        try:
            rid = self._table.insert(row, txn=txn)
            self.index_manager.on_insert(self.schema.name, rid, row)
            return rid
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._finish(txn, own, error)

    def update(
        self,
        rid,
        row: Sequence,
        txn: Optional[Transaction] = None,
        re_evaluate=None,
        predicate=None,
    ):
        txn, own = self._resolve_txn(txn)
        error = None
        try:
            try:
                old_row = self._table.get(rid, txn=txn)
            except RecordNotFoundError:
                versioned = self._table._table
                old_rec = versioned._table.raw_get(rid)
                old_row = versioned._decode(old_rec)
                key = versioned._key(old_row)
                latest = versioned._latest_for_key(key, txn)
                if latest is None:
                    raise
                old_row = latest[1]
            new_rid = self._table.update(
                rid,
                row,
                txn=txn,
                re_evaluate=re_evaluate,
                predicate=predicate,
            )
            if new_rid is not None:
                new_row_actual = (
                    self._table.get(new_rid, txn=txn)
                    if re_evaluate is not None
                    else row
                )
                self.index_manager.on_update(
                    self.schema.name,
                    rid,
                    old_row,
                    new_rid,
                    new_row_actual,
                )
            return new_rid
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._finish(txn, own, error)

    def delete(
        self,
        rid,
        txn: Optional[Transaction] = None,
        predicate=None,
    ):
        txn, own = self._resolve_txn(txn)
        error = None
        try:
            old_row = self._table.get(rid, txn=txn)
            deleted = self._table.delete(rid, txn=txn, predicate=predicate)
            if deleted:
                self.index_manager.on_delete(self.schema.name, rid, old_row)
            return deleted
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._finish(txn, own, error)

    def get(self, rid, txn: Optional[Transaction] = None):
        return self._table.get(rid, txn=txn)

    def scan(
        self,
        columns: Optional[Sequence[str]] = None,
        txn: Optional[Transaction] = None,
    ):
        return self._table.scan(columns=columns, txn=txn)

    def count(self, txn: Optional[Transaction] = None) -> int:
        return self._table.count(txn=txn)

    def insert_many(
        self,
        rows,
        txn: Optional[Transaction] = None,
    ):
        return [self.insert(row, txn=txn) for row in rows]

    def page_count(self) -> int:
        return self._table.page_count()

    def flush_meta(self) -> None:
        self._table.flush_meta()

    def drop(self) -> None:
        self._table.drop()

    def recompute_header(self) -> None:
        self._table.recompute_header()
