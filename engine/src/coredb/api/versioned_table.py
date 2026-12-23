"""VersionedTable: multi-version rows on top of logged NSM pages.

Stored record:  <Q xmin><Q xmax><I next page><I next slot> + row
  xmin   transaction that created the version
  xmax   transaction that ended it (0: nobody)
  next   the version that replaced it (page INVALID_PAGE_ID: none, i.e. the row was deleted)

An UPDATE appends a version and ends the old one; a DELETE only ends it.  A record id therefore names
one version for ever, and following `next` leads from any old record id to the current version, which
is how a writer that waited for a lock finds the row its predecessor left behind.

Reads use the snapshot of the calling thread's transaction (`TransactionManager.snapshot`).  Writes
take an exclusive lock on the current version and always work on it:
  READ COMMITTED     the latest committed version is changed (callers re-check their predicate);
  REPEATABLE READ    `SerializationError` if the row changed after the transaction's snapshot;
  SERIALIZABLE       shared / exclusive table locks, held to the end, on top of that.
Old versions are not reclaimed.
"""
from __future__ import annotations

import struct
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..catalog.codec import decode_row, encode_row
from ..errors import RecordNotFoundError, SerializationError, TransactionError
from ..storage.layouts.base import StorageLayout
from ..storage.layouts.nsm import NSMTable
from ..storage.layouts.slotted_page import LoggedSlottedPage
from ..storage.page import INVALID_PAGE_ID
from ..transaction.mvcc import visible
from ..transaction.transaction import Transaction
from ..transaction.transaction_manager import TransactionManager

RID = Tuple[int, int]
_PREFIX = struct.Struct("<QQII")
_NO_SLOT = 0xFFFFFFFF


class VersionedTable(StorageLayout):
    layout_name = "nsm"
    versioned = True

    def __init__(self, table: NSMTable, name: str, transaction_manager: TransactionManager) -> None:
        if not table.versioned:
            raise TransactionError("VersionedTable requires a versioned NSM table")
        self._table = table
        self.name = name
        self.pool = table.pool
        self.schema = table.schema
        self.header_page_id = table.header_page_id
        self.transaction_manager = transaction_manager
        self.lock_manager = transaction_manager.lock_manager
        self.latch = transaction_manager.latch

    @classmethod
    def create(cls, pool, schema, name: str, transaction_manager: TransactionManager) -> "VersionedTable":
        table = NSMTable.create_versioned(pool, schema)
        txn = transaction_manager.begin()
        try:
            with transaction_manager.latch:
                lsn = transaction_manager.record_write(
                    txn, {"type": "PAGE_INIT", "page_id": table._first}, undo=False)
                with pool.pin(table._first, write=True, lsn=lsn) as frame:
                    LoggedSlottedPage(frame.data).page_lsn = lsn
            transaction_manager.commit(txn)
        except BaseException:
            transaction_manager.abort_if_active(txn)
            raise
        return cls(table, name, transaction_manager)

    @classmethod
    def open(cls, pool, schema, header_page_id: int, name: str,
             transaction_manager: TransactionManager) -> "VersionedTable":
        return cls(NSMTable.open_versioned(pool, schema, header_page_id), name, transaction_manager)

    # ---- locks and versions ---------------------------------------------------------------------
    def _writer(self) -> Transaction:
        txn = self.transaction_manager.current
        if txn is None:
            raise TransactionError(f"a write to {self.name!r} needs a transaction")
        return txn

    def lock_table(self, write: bool) -> None:
        """Table locks: writers announce themselves (IX); SERIALIZABLE locks the whole table (S / X)."""
        txn = self.transaction_manager.current
        if txn is None:
            return
        if txn.isolation == "serializable":
            self.lock_manager.acquire(txn, ("table", self.name), "X" if write else "S")
        elif write:
            self.lock_manager.acquire(txn, ("table", self.name), "IX")

    def _raw(self, rid: RID) -> bytes:
        with self.latch:
            return self._table.raw_get(rid)

    def _decode(self, rec: bytes) -> Tuple:
        return decode_row(self.schema, rec, off=_PREFIX.size)

    def _visible(self, rec: bytes, snapshot: int, txn: Optional[Transaction]) -> bool:
        xmin, xmax, _, _ = _PREFIX.unpack_from(rec, 0)
        return visible(xmin, xmax, snapshot, txn or self.transaction_manager)

    def lock_current(self, rid: RID) -> Tuple[RID, Tuple]:
        """Lock the row `rid` belongs to and return its current version (rid, row)."""
        txn = self._writer()
        repeatable = txn.isolation == "repeatable read"
        status = self.transaction_manager.status
        while True:
            self.lock_manager.acquire(txn, ("row", self.name, tuple(rid)), "X")
            rec = self._raw(rid)
            xmin, xmax, next_page, next_slot = _PREFIX.unpack_from(rec, 0)
            state, created = status(xmin)
            if xmin != txn.id:
                if state != "COMMITTED":
                    raise RecordNotFoundError(f"no visible record at {rid}")
                if repeatable and created > txn.snapshot_ts:
                    raise SerializationError("record changed after the snapshot")
            if not xmax or (xmax != txn.id and status(xmax)[0] == "ABORTED"):
                return rid, self._decode(rec)
            if repeatable and xmax != txn.id and status(xmax)[1] > txn.snapshot_ts:
                raise SerializationError("record changed after the snapshot")
            if next_page == INVALID_PAGE_ID:
                raise RecordNotFoundError(f"the record at {rid} was deleted")
            rid = (next_page, next_slot)

    def current_row(self, rid: RID) -> Tuple:
        """The row at `rid` for a writer that already locked it (see `lock_current`)."""
        return self._decode(self._raw(rid))

    def is_live(self, rid: RID) -> bool:
        """Whether the version exists in the latest state, whatever the snapshot.

        Used for constraints: the caller holds the lock on the key, so no other transaction can be in
        the middle of adding or removing it.
        """
        txn = self.transaction_manager.current
        own = txn.id if txn is not None else 0
        xmin, xmax, _, _ = _PREFIX.unpack_from(self._raw(rid), 0)
        status = self.transaction_manager.status
        if xmin != own and status(xmin)[0] != "COMMITTED":
            return False
        return not xmax or (xmax != own and status(xmax)[0] != "COMMITTED")

    # ---- logged changes ---------------------------------------------------------------------------
    def _log(self, txn: Transaction, kind: str, page_id: int, slot: int = _NO_SLOT,
             before: bytes = b"", after: bytes = b"", undo: bool = True) -> int:
        return self.transaction_manager.record_write(
            txn, {"type": kind, "page_id": page_id, "slot": slot, "before": before, "after": after}, undo=undo)

    def _add_version(self, txn: Transaction, encoded: bytes) -> RID:
        def page_change(kind, page_id, next_page=0):
            after = b"" if kind == "PAGE_INIT" else next_page.to_bytes(8, "little")
            return self._log(txn, kind, page_id, after=after, undo=False)

        with self.latch:
            return self._table.raw_insert(
                _PREFIX.pack(txn.id, 0, INVALID_PAGE_ID, _NO_SLOT) + encoded,
                record_callback=lambda page_id, slot, rec: self._log(txn, "INSERT", page_id, slot, after=rec),
                page_callback=page_change)

    def _end_version(self, txn: Transaction, rid: RID, successor: RID = (INVALID_PAGE_ID, _NO_SLOT)) -> None:
        with self.latch:
            before = self._table.raw_get(rid)
            after = _PREFIX.pack(_PREFIX.unpack_from(before, 0)[0], txn.id, *successor) + before[_PREFIX.size:]
            lsn = self._log(txn, "SET_XMAX", rid[0], rid[1], before, after)
            self._table.raw_replace(rid, after, lsn)

    # ---- writes (inside a transaction) ------------------------------------------------------------
    def insert(self, row: Sequence) -> RID:
        txn = self._writer()
        encoded = encode_row(self.schema, row)
        self.lock_table(write=True)
        return self._add_version(txn, encoded)

    def update(self, rid: RID, row: Sequence) -> RID:
        txn = self._writer()
        encoded = encode_row(self.schema, row)
        self.lock_table(write=True)
        rid, _ = self.lock_current(rid)
        new_rid = self._add_version(txn, encoded)
        self._end_version(txn, rid, new_rid)
        return new_rid

    def delete(self, rid: RID) -> None:
        txn = self._writer()
        self.lock_table(write=True)
        rid, _ = self.lock_current(rid)
        self._end_version(txn, rid)

    # ---- reads ----------------------------------------------------------------------------------------
    def get(self, rid: RID) -> Tuple:
        self.lock_table(write=False)
        rec = self._raw(rid)
        if not self._visible(rec, self.transaction_manager.snapshot(), self.transaction_manager.current):
            raise RecordNotFoundError(f"no visible record at {rid}")
        return self._decode(rec)

    def fetch(self, rids: Iterable[RID], columns: Optional[Sequence[str]] = None) -> Iterator[Tuple[RID, Tuple]]:
        """The visible versions among `rids`: an index also lists versions this reader may not see."""
        self.lock_table(write=False)
        return self._read(((rid, self._raw(rid)) for rid in rids), columns)

    def scan(self, columns: Optional[Sequence[str]] = None) -> Iterator[Tuple[RID, Tuple]]:
        self.lock_table(write=False)
        with self.latch:
            end = self._table.end_position()
        return self._read(self._table.scan_raw(self.latch, end), columns)

    def _read(self, records, columns) -> Iterator[Tuple[RID, Tuple]]:
        # Called eagerly, so the snapshot is the one of the statement and not of the first row fetched.
        txn, snapshot = self.transaction_manager.current, self.transaction_manager.snapshot()
        idx = None if columns is None else [self.schema.index(c) for c in columns]

        def rows():
            for rid, rec in records:
                if self._visible(rec, snapshot, txn):
                    row = self._decode(rec)
                    yield rid, row if idx is None else tuple(row[i] for i in idx)

        return rows()

    def scan_versions(self) -> Iterator[Tuple[RID, Tuple]]:
        """Every stored version; indexes are built from this so that old snapshots can use them too."""
        for rid, rec in self._table.scan_raw(self.latch):
            yield rid, self._decode(rec)

    def scan_live(self, columns: Sequence[str]) -> Iterator[Tuple[RID, Tuple]]:
        """The latest state, whatever the snapshot (constraint checks)."""
        idx = [self.schema.index(c) for c in columns]
        for rid, row in self.scan_versions():
            if self.is_live(rid):
                yield rid, tuple(row[i] for i in idx)

    def count(self) -> int:
        return sum(1 for _ in self.scan([]))

    def estimated_count(self) -> int:
        """Stored versions: a free upper bound of `count` for the optimizer."""
        return self._table.count()

    def page_count(self) -> int:
        return self._table.page_count()

    # ---- maintenance ------------------------------------------------------------------------------------
    def flush_meta(self) -> None:
        self._table.flush_meta()

    def recompute_header(self) -> None:
        self._table.recompute_header()

    def rebuild_free_space_map(self) -> None:
        self._table.rebuild_free_space_map()

    def drop(self) -> None:
        self._table.drop()
