"""Constraint checks for versioned tables."""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..errors import DuplicateKeyError, RecordNotFoundError, TransactionError
from ..transaction.transaction import Transaction
from .versioned_table import VersionedTable


class ConstraintTable:
    versioned = True
    layout_name = "nsm"

    def __init__(
        self,
        table: VersionedTable,
        index_manager,
        foreign_keys: Optional[Dict[str, Tuple[str, str]]] = None,
        tables: Optional[Dict[str, object]] = None,
    ) -> None:
        self._table = table
        self.index_manager = index_manager
        self.foreign_keys = foreign_keys or {}
        self.tables = tables or {}
        self.schema = table.schema
        self.pool = table.pool
        self.header_page_id = table.header_page_id
        self.transaction_manager = table.transaction_manager
        self.lock_manager = table.lock_manager
        default_key_resource = table.key_resource

        def key_resource(key):
            unique_columns = self._unique_columns()
            if unique_columns:
                index = self.index_manager.get_index(
                    self.schema.name,
                    unique_columns[0],
                )
                if index is not None:
                    return ("key", index.name, key[0])
            return default_key_resource(key)

        table.key_resource = key_resource

    def _resolve_txn(self, txn: Optional[Transaction]) -> Tuple[Transaction, bool]:
        return self._table._resolve_txn(txn)

    def _finish(
        self,
        txn: Transaction,
        own: bool,
        error: Optional[BaseException],
    ) -> None:
        self._table._finish(txn, own, error)

    def _unique_columns(self) -> List[str]:
        return self.index_manager.unique_columns(self.schema.name)

    def _check_unique(
        self,
        row: Sequence,
        txn: Transaction,
        exclude_rid=None,
    ) -> None:
        for column in self._unique_columns():
            col_idx = self.schema.index(column)
            key = row[col_idx]
            index = self.index_manager.get_index(self.schema.name, column)
            resource = (
                ("key", index.name, key)
                if index is not None
                else ("key", self.schema.name, (column, key))
            )
            self.lock_manager.acquire(txn, resource, "X")
            for rid, _, current in self._table._scan_records(txn):
                if rid != exclude_rid and current[col_idx] == key:
                    raise DuplicateKeyError(
                        f"duplicate key {key!r} in column {column!r}"
                    )

    def _check_foreign_keys(
        self,
        row: Sequence,
        txn: Transaction,
    ) -> None:
        for column, (parent_name, parent_column) in self.foreign_keys.items():
            parent = self.tables.get(parent_name)
            if parent is None:
                raise TransactionError(f"unknown referenced table {parent_name!r}")
            parent_col = parent.schema.index(parent_column)
            value = row[self.schema.index(column)]
            if txn.isolation == "serializable":
                parent.lock_manager.acquire(
                    txn,
                    ("table", parent_name),
                    "S",
                )
            parent.lock_manager.acquire(
                txn,
                ("key", parent_name, (parent_column, value)),
                "S",
            )
            found = False
            parent_table = parent._table
            if not hasattr(parent_table, "_scan_records") and hasattr(
                parent_table, "_table"
            ):
                parent_table = parent_table._table
            for _, _, parent_row in parent_table._scan_records(txn):
                if parent_row[parent_col] == value:
                    found = True
                    break
            if not found:
                raise RecordNotFoundError(
                    f"foreign key {column!r} references missing value {value!r}"
                )

    def _check_restrict_delete(
        self,
        rid,
        txn: Transaction,
    ) -> None:
        old_row = self._table.get(rid, txn=txn)
        for child in self.tables.values():
            foreign_keys = getattr(child, "foreign_keys", {})
            for child_column, (parent_name, parent_column) in foreign_keys.items():
                if parent_name != self.schema.name:
                    continue
                parent_idx = self.schema.index(parent_column)
                child_idx = child.schema.index(child_column)
                value = old_row[parent_idx]
                self.lock_manager.acquire(
                    txn,
                    ("key", self.schema.name, (parent_column, value)),
                    "X",
                )
                child_table = child._table
                if not hasattr(child_table, "_scan_records") and hasattr(
                    child_table, "_table"
                ):
                    child_table = child_table._table
                for _, _, child_row in child_table._scan_records(txn):
                    if child_row[child_idx] == value:
                        raise TransactionError(
                            f"foreign key restrict: {child.schema.name}.{child_column}"
                        )

    def insert(
        self,
        row: Sequence,
        txn: Optional[Transaction] = None,
    ):
        txn, own = self._resolve_txn(txn)
        error: Optional[BaseException] = None
        try:
            table_mode = "X" if txn.isolation == "serializable" else "IX"
            self.lock_manager.acquire(
                txn,
                ("table", self.schema.name),
                table_mode,
            )
            self._check_unique(row, txn)
            self._check_foreign_keys(row, txn)
            return self._table.insert(row, txn=txn)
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
        error: Optional[BaseException] = None
        try:
            try:
                old_row = self._table.get(rid, txn=txn)
            except RecordNotFoundError:
                old_rec = self._table._table.raw_get(rid)
                old_row = self._table._decode(old_rec)
                key = self._table._key(old_row)
                latest = self._table._latest_for_key(key, txn)
                if latest is None:
                    raise
                old_row = latest[1]
            self._check_unique(row, txn, exclude_rid=rid)
            self._check_foreign_keys(row, txn)
            return self._table.update(
                rid,
                row,
                txn=txn,
                re_evaluate=re_evaluate,
                predicate=predicate,
            )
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
    ) -> None:
        txn, own = self._resolve_txn(txn)
        error: Optional[BaseException] = None
        try:
            self._check_restrict_delete(rid, txn)
            return self._table.delete(rid, txn=txn, predicate=predicate)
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

    def _scan_records(self, txn: Optional[Transaction] = None):
        return self._table._scan_records(txn)

    def recompute_header(self) -> None:
        self._table.recompute_header()

    def insert_many(
        self,
        rows: Iterable[Sequence],
        txn: Optional[Transaction] = None,
    ) -> List:
        return [self.insert(row, txn=txn) for row in rows]

    def page_count(self) -> int:
        return self._table.page_count()

    def flush_meta(self) -> None:
        self._table.flush_meta()

    def drop(self) -> None:
        self._table.drop()
