"""MVCC wrapper for versioned NSM tables."""
from __future__ import annotations

import struct
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..catalog.codec import decode_row, encode_row
from ..errors import RecordNotFoundError, SerializationError, TransactionError
from ..storage.layouts.nsm import NSMTable
from ..storage.layouts.slotted_page import LoggedSlottedPage
from ..transaction.mvcc import visible
from ..transaction.transaction import Transaction
from ..transaction.transaction_manager import TransactionManager

RID = Tuple[int, int]
_PREFIX = struct.Struct("<QQ")


class VersionedTable:
    layout_name = "nsm"
    versioned = True

    def __init__(
        self,
        table: NSMTable,
        transaction_manager: TransactionManager,
        key_columns: Optional[Sequence[str]] = None,
    ) -> None:
        if not table.versioned:
            raise TransactionError("VersionedTable requires a versioned NSM table")
        self._table = table
        self.pool = table.pool
        self.schema = table.schema
        self.header_page_id = table.header_page_id
        self.transaction_manager = transaction_manager
        self.lock_manager = transaction_manager.lock_manager
        self.key_columns = tuple(key_columns or (self.schema.columns[0].name,))

    def key_resource(self, key: Tuple) -> Tuple:
        return ("key", self.schema.name, key)

    @classmethod
    def create(
        cls,
        pool,
        schema,
        transaction_manager: TransactionManager,
        key_columns: Optional[Sequence[str]] = None,
    ) -> "VersionedTable":
        table = NSMTable.create_versioned(pool, schema)
        result = cls(table, transaction_manager, key_columns)
        txn = transaction_manager.begin()
        try:
            for page_id in (table._first,):
                lsn = transaction_manager.record_write(
                    txn,
                    {
                        "type": "PAGE_INIT",
                        "page_id": page_id,
                        "after": b"",
                    },
                    undo=False,
                )
                with table.pool.pin(page_id, write=True, lsn=lsn) as frame:
                    LoggedSlottedPage(frame.data).page_lsn = lsn
            transaction_manager.commit(txn)
        except BaseException:
            transaction_manager.abort(txn)
            raise
        return result

    @classmethod
    def open(
        cls,
        pool,
        schema,
        header_page_id: int,
        transaction_manager: TransactionManager,
        key_columns: Optional[Sequence[str]] = None,
    ) -> "VersionedTable":
        table = NSMTable.open_versioned(pool, schema, header_page_id)
        return cls(table, transaction_manager, key_columns)

    def _resolve_txn(self, txn: Optional[Transaction]) -> Tuple[Transaction, bool]:
        current = txn or self.transaction_manager.current
        if current is not None:
            return current, False
        return self.transaction_manager.begin(), True

    def _finish(self, txn: Transaction, own: bool, error: Optional[BaseException]) -> None:
        if error is None:
            if own:
                self.transaction_manager.commit(txn)
        elif txn.state.value == "ACTIVE":
            self.transaction_manager.abort(txn)

    def _snapshot(self, txn: Transaction) -> int:
        if txn.isolation == "repeatable read":
            return txn.snapshot_ts
        if txn.isolation == "read committed" and txn.snapshot_ts:
            return txn.snapshot_ts
        return self.transaction_manager.current_timestamp()

    def _visible_record(
        self,
        rec: bytes,
        txn: Optional[Transaction],
        snapshot: Optional[int] = None,
    ) -> bool:
        xmin, xmax = _PREFIX.unpack_from(rec, 0)
        current = txn or self.transaction_manager.current
        if current is None:
            snapshot = snapshot or self.transaction_manager.current_timestamp()
            return visible(xmin, xmax, snapshot, self.transaction_manager)
        snapshot = snapshot or self._snapshot(current)
        return visible(xmin, xmax, snapshot, current)

    def _decode(self, rec: bytes) -> Tuple:
        return decode_row(self.schema, rec, off=_PREFIX.size)

    def _key(self, row: Sequence) -> Tuple:
        indices = [self.schema.index(name) for name in self.key_columns]
        return tuple(row[i] for i in indices)

    def _scan_records(
        self,
        txn: Optional[Transaction],
        snapshot: Optional[int] = None,
    ) -> Iterator[Tuple[RID, bytes, Tuple]]:
        current = txn or self.transaction_manager.current
        snapshot = snapshot or (
            self._snapshot(current)
            if current is not None
            else self.transaction_manager.current_timestamp()
        )
        for rid, rec in self._table.scan_raw():
            if self._visible_record(rec, current, snapshot):
                yield rid, rec, self._decode(rec)

    def _latest_for_key(
        self,
        key: Tuple,
        txn: Optional[Transaction],
        snapshot: Optional[int] = None,
    ) -> Optional[Tuple[RID, Tuple]]:
        found = None
        for rid, _, row in self._scan_records(txn, snapshot):
            if self._key(row) == key:
                found = (rid, row)
        return found

    def _lock_write(self, txn: Transaction, rid: Optional[RID], key: Any = None) -> None:
        table_mode = "X" if txn.isolation == "serializable" else "IX"
        self.lock_manager.acquire(txn, ("table", self.schema.name), table_mode)
        if rid is not None:
            self.lock_manager.acquire(txn, ("row", self.schema.name, rid), "X")
        if key is not None:
            self.lock_manager.acquire(txn, self.key_resource(key), "X")

    def _append(
        self,
        txn: Transaction,
        record_type: str,
        *,
        page_id: int = 0xFFFFFFFF,
        slot: int = 0xFFFFFFFF,
        before: bytes = b"",
        after: bytes = b"",
        undo: bool = True,
    ) -> int:
        return self.transaction_manager.record_write(
            txn,
            {
                "type": record_type,
                "page_id": page_id,
                "slot": slot,
                "before": before,
                "after": after,
            },
            undo=undo,
        )

    def _page_callback(
        self,
        txn: Transaction,
        kind: str,
        page_id: int,
        next_page: int = 0,
    ) -> int:
        after = b"" if kind == "PAGE_INIT" else next_page.to_bytes(8, "little")
        return self._append(
            txn,
            kind,
            page_id=page_id,
            after=after,
            undo=False,
        )

    def insert(self, row: Sequence, txn: Optional[Transaction] = None) -> RID:
        txn, own = self._resolve_txn(txn)
        error: Optional[BaseException] = None
        try:
            self._lock_write(txn, None)
            rec = encode_row(self.schema, row)
            version = _PREFIX.pack(txn.id, 0) + rec
            def record_callback(page_id, slot, rec):
                return self._append(
                    txn,
                    "INSERT",
                    page_id=page_id,
                    slot=slot,
                    after=rec,
                )

            rid = self._table.raw_insert(
                version,
                record_callback=record_callback,
                page_callback=lambda kind, pid, *args: self._page_callback(
                    txn,
                    kind,
                    pid,
                    args[0] if args else 0,
                ),
            )
            return rid
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._finish(txn, own, error)

    def get(self, rid: RID, txn: Optional[Transaction] = None) -> Tuple:
        current = txn or self.transaction_manager.current
        if current is not None and current.isolation == "serializable":
            self.lock_manager.acquire(
                current,
                ("table", self.schema.name),
                "S",
            )
        snapshot = self._snapshot(current) if current is not None else None
        rec = self._table.raw_get(rid)
        if not self._visible_record(rec, current, snapshot):
            raise RecordNotFoundError(f"no visible record at {rid}")
        return self._decode(rec)

    def update(
        self,
        rid: RID,
        row: Sequence,
        txn: Optional[Transaction] = None,
        re_evaluate=None,
        predicate=None,
    ) -> RID:
        txn, own = self._resolve_txn(txn)
        error: Optional[BaseException] = None
        try:
            old_rec = self._table.raw_get(rid)
            old_row = self._decode(old_rec)
            key = self._key(old_row)
            self._lock_write(txn, rid, key)
            snapshot = (
                self.transaction_manager.current_timestamp()
                if txn.isolation == "read committed"
                else self._snapshot(txn)
            )
            latest = self._latest_for_key(key, txn, snapshot)
            if latest is None:
                raise RecordNotFoundError(f"no visible record at {rid}")
            latest_rid, latest_row = latest
            if latest_rid != rid:
                old_rec = self._table.raw_get(latest_rid)
                old_row = latest_row
            if predicate is not None and not predicate(latest_row):
                return None
            if txn.isolation == "repeatable read":
                xmin, xmax = _PREFIX.unpack_from(old_rec, 0)
                if xmax and xmax != txn.id:
                    raise SerializationError("record changed after the snapshot")

            before = old_rec
            xmax_lsn = self._append(
                txn,
                "SET_XMAX",
                page_id=latest_rid[0],
                slot=latest_rid[1],
                before=before,
                after=before[:8] + txn.id.to_bytes(8, "little") + before[16:],
            )
            self._table.raw_set_xmax(latest_rid, txn.id, xmax_lsn)

            if re_evaluate is not None:
                row = re_evaluate(latest_row)
            rec = encode_row(self.schema, row)
            version = _PREFIX.pack(txn.id, 0) + rec
            def record_callback(page_id, slot, rec):
                return self._append(
                    txn,
                    "INSERT",
                    page_id=page_id,
                    slot=slot,
                    after=rec,
                )

            return self._table.raw_insert(
                version,
                record_callback=record_callback,
                page_callback=lambda kind, pid, *args: self._page_callback(
                    txn,
                    kind,
                    pid,
                    args[0] if args else 0,
                ),
            )
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._finish(txn, own, error)

    def delete(
        self,
        rid: RID,
        txn: Optional[Transaction] = None,
        predicate=None,
    ) -> None:
        txn, own = self._resolve_txn(txn)
        error: Optional[BaseException] = None
        try:
            old_rec = self._table.raw_get(rid)
            old_row = self._decode(old_rec)
            key = self._key(old_row)
            self._lock_write(txn, rid, key)
            latest = self._latest_for_key(key, txn)
            if latest is None:
                raise RecordNotFoundError(f"no visible record at {rid}")
            latest_rid, _ = latest
            latest_rec = self._table.raw_get(latest_rid)
            if txn.isolation == "repeatable read":
                _, xmax = _PREFIX.unpack_from(latest_rec, 0)
                if xmax and xmax != txn.id:
                    raise SerializationError("record changed after the snapshot")
            if predicate is not None and not predicate(self._decode(
                latest_rec
            )):
                return False
            before = latest_rec
            after = before[:8] + txn.id.to_bytes(8, "little") + before[16:]
            lsn = self._append(
                txn,
                "SET_XMAX",
                page_id=latest_rid[0],
                slot=latest_rid[1],
                before=before,
                after=after,
            )
            self._table.raw_set_xmax(latest_rid, txn.id, lsn)
            return True
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._finish(txn, own, error)

    def scan(
        self,
        columns: Optional[Sequence[str]] = None,
        txn: Optional[Transaction] = None,
    ) -> Iterator[Tuple[RID, Tuple]]:
        current = txn or self.transaction_manager.current
        if current is not None and current.isolation == "serializable":
            self.lock_manager.acquire(
                current,
                ("table", self.schema.name),
                "S",
            )
        idx = None if columns is None else [self.schema.index(c) for c in columns]
        for rid, _, row in self._scan_records(txn):
            yield rid, row if idx is None else tuple(row[i] for i in idx)

    def count(self, txn: Optional[Transaction] = None) -> int:
        current = txn or self.transaction_manager.current
        if current is not None and current.isolation == "serializable":
            self.lock_manager.acquire(
                current,
                ("table", self.schema.name),
                "S",
            )
        return sum(1 for _ in self._scan_records(txn))

    def insert_many(
        self,
        rows: Iterable[Sequence],
        txn: Optional[Transaction] = None,
    ) -> List[RID]:
        return [self.insert(row, txn=txn) for row in rows]

    def page_count(self) -> int:
        return self._table.page_count()

    def flush_meta(self) -> None:
        self._table.flush_meta()

    def drop(self) -> None:
        self._table.drop()

    def rebuild_free_space_map(self) -> None:
        self._table.rebuild_free_space_map()

    def recompute_header(self) -> None:
        self._table.recompute_header()
