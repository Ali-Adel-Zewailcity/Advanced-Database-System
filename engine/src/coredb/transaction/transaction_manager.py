"""Transaction lifecycle and WAL integration."""
from __future__ import annotations

import time
from threading import local
from threading import RLock
from typing import Dict, Mapping, Optional, Tuple

from ..errors import TransactionError, TransactionStateError
from ..recovery.wal import WAL
from .lock_manager import LockManager
from .transaction import Transaction, TransactionState

_ISOLATIONS = {"read committed", "repeatable read", "serializable"}


class TransactionManager:
    def __init__(
        self,
        wal: WAL,
        lock_manager: Optional[LockManager] = None,
    ) -> None:
        self.wal = wal
        self.lock_manager = lock_manager or LockManager()
        self._transactions: Dict[int, Transaction] = {}
        self._next_txn_id = 1
        self._timestamp = time.time_ns()
        self._lock = RLock()
        self._local = local()
        for record in wal.iterate():
            self._next_txn_id = max(self._next_txn_id, record.txn_id + 1)
        self.lock_manager.set_deadlock_callback(self._abort_deadlock_victim)

    def _next_timestamp(self) -> int:
        self._timestamp = max(time.time_ns(), self._timestamp + 1)
        return self._timestamp

    def current_timestamp(self) -> int:
        with self._lock:
            return self._next_timestamp()

    @property
    def current(self) -> Optional[Transaction]:
        return getattr(self._local, "transaction", None)

    def _normalize_isolation(self, isolation: str) -> str:
        value = isolation.lower().replace("_", " ").replace("-", " ").strip()
        if value not in _ISOLATIONS:
            raise TransactionError(f"unsupported isolation level {isolation!r}")
        return value

    def _append(
        self,
        txn: Transaction,
        record_type: str,
        *,
        page_id: int = 0xFFFFFFFF,
        slot: int = 0xFFFFFFFF,
        undo_next_lsn: int = 0,
        before: bytes = b"",
        after: bytes = b"",
    ) -> int:
        lsn = self.wal.append({
            "type": record_type,
            "prev_lsn": txn.last_lsn,
            "txn_id": txn.id,
            "page_id": page_id,
            "slot": slot,
            "undo_next_lsn": undo_next_lsn,
            "before": before,
            "after": after,
        })
        txn.last_lsn = lsn
        return lsn

    def begin(
        self,
        isolation: str = "read committed",
        session: bool = False,
    ) -> Transaction:
        with self._lock:
            if (
                session
                and getattr(self._local, "transaction", None) is not None
            ):
                raise TransactionStateError(
                    "a transaction is already active on this thread"
                )
            isolation = self._normalize_isolation(isolation)
            txn = Transaction(
                id=self._next_txn_id,
                isolation=isolation,
                start_ts=self._next_timestamp(),
                snapshot_ts=(
                    self._timestamp
                    if isolation == "repeatable read"
                    else 0
                ),
                manager=self,
            )
            self._next_txn_id += 1
            self._transactions[txn.id] = txn
            self._append(txn, "BEGIN")
            self._local.transaction = txn
            return txn

    def record_write(
        self,
        txn: Transaction,
        record: Mapping,
        undo: bool = True,
    ) -> int:
        with self._lock:
            if txn.state != TransactionState.ACTIVE:
                raise TransactionStateError(
                    f"transaction {txn.id} is not active"
                )
            item = dict(record)
            item["txn_id"] = txn.id
            item["prev_lsn"] = txn.last_lsn
            lsn = self.wal.append(item)
            txn.last_lsn = lsn
            if undo:
                txn.write_set.append(lsn)
            return lsn

    def commit(self, txn: Transaction) -> None:
        with self._lock:
            if txn.state != TransactionState.ACTIVE:
                raise TransactionStateError(
                    f"transaction {txn.id} is not active"
                )
            self._append(txn, "COMMIT")
            self.wal.flush()
            txn.commit_ts = self._next_timestamp()
            txn.state = TransactionState.COMMITTED
            self.lock_manager.release_all(txn)
            txn.held_locks.clear()
            self._append(txn, "END")
            if getattr(self._local, "transaction", None) is txn:
                self._local.transaction = None

    def abort(self, txn: Transaction) -> None:
        with self._lock:
            if txn.state != TransactionState.ACTIVE:
                raise TransactionStateError(
                    f"transaction {txn.id} is not active"
                )
            write_set = list(txn.write_set)
            for index, lsn in enumerate(reversed(write_set)):
                record = self.wal.read(lsn)
                next_index = len(write_set) - index - 2
                undo_next_lsn = write_set[next_index] if next_index >= 0 else 0
                self._append(
                    txn,
                    "CLR",
                    page_id=record.page_id,
                    slot=record.slot,
                    undo_next_lsn=undo_next_lsn,
                    before=record.before,
                    after=record.after,
                )
            self._append(txn, "ABORT")
            self._append(txn, "END")
            self.wal.flush()
            txn.state = TransactionState.ABORTED
            self.lock_manager.release_all(txn)
            txn.held_locks.clear()
            if getattr(self._local, "transaction", None) is txn:
                self._local.transaction = None

    def _abort_deadlock_victim(self, txn_id: int) -> None:
        txn = self._transactions.get(txn_id)
        if txn is not None and txn.state == TransactionState.ACTIVE:
            self.abort(txn)

    def get(self, txn_id: int) -> Transaction:
        with self._lock:
            try:
                return self._transactions[txn_id]
            except KeyError:
                raise TransactionError(f"unknown transaction {txn_id}") from None

    def status(self, txn_id: int) -> Tuple[str, int]:
        with self._lock:
            txn = self._transactions.get(txn_id)
            if txn is None:
                return "COMMITTED", 0
            if txn.state == TransactionState.ACTIVE:
                return "ACTIVE", 0
            if txn.state == TransactionState.ABORTED:
                return "ABORTED", 0
            return "COMMITTED", txn.commit_ts

    @property
    def active_transactions(self) -> Dict[int, Transaction]:
        with self._lock:
            return {
                txn_id: txn
                for txn_id, txn in self._transactions.items()
                if txn.state == TransactionState.ACTIVE
            }
