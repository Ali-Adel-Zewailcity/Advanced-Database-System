"""ARIES-style analysis, redo, and undo."""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from ..errors import CorruptDatabaseError
from ..storage.layouts.slotted_page import LoggedSlottedPage
from ..storage.page import INVALID_PAGE_ID
from .checkpoint import Checkpoint
from .failpoints import fire
from .wal import WalRecord


@dataclass
class RecoveryStats:
    records_scanned: int = 0
    redone: int = 0
    undone: int = 0
    duration: float = 0.0


class ARIES:
    def __init__(
        self,
        wal,
        disk,
        pool,
        checkpoint: Optional[Checkpoint] = None,
    ) -> None:
        self.wal = wal
        self.disk = disk
        self.pool = pool
        self.checkpoint = checkpoint

    def _checkpoint_state(
        self,
        checkpoint_lsn: int,
    ) -> Tuple[Dict[int, Mapping], Dict[int, int]]:
        if checkpoint_lsn <= 0:
            return {}, {}
        record = self.wal.read(checkpoint_lsn)
        if record.type != "CHECKPOINT_END":
            return {}, {}
        import json
        try:
            payload = json.loads(record.after)
        except (ValueError, TypeError):
            return {}, {}
        transactions = {
            int(key): value
            for key, value in payload.get("transaction_table", {}).items()
        }
        dirty = {
            int(key): int(value)
            for key, value in payload.get("dirty_page_table", {}).items()
        }
        return transactions, dirty

    def _analysis(
        self,
        start_lsn: int,
    ) -> Tuple[Dict[int, Mapping], Dict[int, int], Set[int]]:
        transactions: Dict[int, Mapping] = {}
        dirty: Dict[int, int] = {}
        winners: Set[int] = set()
        for record in self.wal.iterate(start_lsn):
            if record.type == "BEGIN":
                transactions[record.txn_id] = {
                    "state": "ACTIVE",
                    "last_lsn": record.lsn,
                }
            elif record.type in ("INSERT", "SET_XMAX", "PAGE_INIT", "PAGE_LINK"):
                if record.page_id != INVALID_PAGE_ID:
                    dirty.setdefault(record.page_id, record.lsn)
                if record.txn_id in transactions:
                    transactions[record.txn_id]["last_lsn"] = record.lsn
            elif record.type == "CLR":
                if record.txn_id in transactions:
                    transactions[record.txn_id]["last_lsn"] = record.lsn
            elif record.type == "COMMIT":
                if record.txn_id in transactions:
                    transactions[record.txn_id]["state"] = "COMMITTED"
                    transactions[record.txn_id]["last_lsn"] = record.lsn
                winners.add(record.txn_id)
            elif record.type == "ABORT":
                if record.txn_id in transactions:
                    transactions[record.txn_id]["state"] = "ABORTED"
                    transactions[record.txn_id]["last_lsn"] = record.lsn
        losers = {
            txn_id
            for txn_id, state in transactions.items()
            if state["state"] == "ACTIVE"
        }
        return transactions, dirty, losers

    def _page_lsn(self, page_id: int) -> int:
        try:
            frame = self.pool.fetch_page(page_id)
            try:
                return LoggedSlottedPage(frame.data).page_lsn
            finally:
                self.pool.unpin_page(page_id)
        except Exception:
            return 0

    def _apply(
        self,
        record: WalRecord,
    ) -> None:
        if record.type not in (
            "INSERT",
            "SET_XMAX",
            "PAGE_INIT",
            "PAGE_LINK",
            "CLR",
        ):
            return
        page_id = record.page_id
        if page_id == INVALID_PAGE_ID:
            return
        if not self.disk.directory.is_allocated(page_id):
            return
        page_lsn = self._page_lsn(page_id)
        if page_lsn >= record.lsn:
            return
        frame = self.pool.fetch_page(page_id)
        try:
            page = LoggedSlottedPage(frame.data)
            if page_lsn == 0 and frame.data[0] == 0:
                LoggedSlottedPage.init(frame.data)
                page = LoggedSlottedPage(frame.data)
            if record.type == "INSERT":
                page.insert(record.after)
            elif record.type == "SET_XMAX":
                page.update(record.slot, record.after)
            elif record.type == "CLR":
                page.update(record.slot, record.after)
            elif record.type == "PAGE_LINK":
                page.next_page = int.from_bytes(record.after, "little")
            elif record.type == "PAGE_INIT":
                LoggedSlottedPage.init(frame.data)
            page.page_lsn = record.lsn
        finally:
            self.pool.unpin_page(page_id, True, lsn=record.lsn)

    def recover(self) -> RecoveryStats:
        started = time.perf_counter()
        fire("aries-before-analysis")
        stats = RecoveryStats()
        checkpoint_lsn = (
            self.checkpoint.latest_lsn()
            if self.checkpoint is not None
            else 0
        )
        transactions, dirty = self._checkpoint_state(checkpoint_lsn)
        start_lsn = 1
        if checkpoint_lsn:
            start_lsn = min(dirty.values(), default=checkpoint_lsn + 1)
        analyzed_transactions, analyzed_dirty, losers = self._analysis(start_lsn)
        transactions.update(analyzed_transactions)
        dirty.update(analyzed_dirty)
        fire("aries-before-redo")

        for record in self.wal.iterate(start_lsn):
            stats.records_scanned += 1
            if record.type in ("INSERT", "SET_XMAX", "PAGE_INIT", "PAGE_LINK", "CLR"):
                if record.page_id != INVALID_PAGE_ID:
                    page_lsn = self._page_lsn(record.page_id)
                    if page_lsn < record.lsn:
                        self._apply(record)
                        stats.redone += 1
        fire("aries-before-undo")

        undo_lsn = max(
            (
                state["last_lsn"]
                for txn_id, state in transactions.items()
                if txn_id in losers
            ),
            default=0,
        )
        while undo_lsn:
            record = self.wal.read(undo_lsn)
            if record.type in ("INSERT", "SET_XMAX"):
                if record.before or record.after:
                    if record.type == "INSERT":
                        undo_after = (
                            record.after[:8]
                            + record.txn_id.to_bytes(8, "little")
                            + record.after[16:]
                        )
                    else:
                        undo_after = record.before
                    clr_lsn = self.wal.append({
                        "type": "CLR",
                        "txn_id": record.txn_id,
                        "prev_lsn": record.lsn,
                        "page_id": record.page_id,
                        "slot": record.slot,
                        "undo_next_lsn": record.prev_lsn,
                        "before": record.after,
                        "after": undo_after,
                    })
                    self.wal.flush(clr_lsn)
                    self._apply(
                        WalRecord(
                            type="SET_XMAX",
                            lsn=clr_lsn,
                            txn_id=record.txn_id,
                            page_id=record.page_id,
                            slot=record.slot,
                            before=record.before,
                            after=undo_after,
                        )
                    )
                    stats.undone += 1
            undo_lsn = (
                record.undo_next_lsn
                if record.type == "CLR"
                else record.prev_lsn
            )
        fire("aries-after-undo")
        for txn_id in losers:
            abort_lsn = self.wal.append({
                "type": "ABORT",
                "txn_id": txn_id,
                "prev_lsn": transactions[txn_id]["last_lsn"],
            })
            self.wal.append({
                "type": "END",
                "txn_id": txn_id,
                "prev_lsn": abort_lsn,
            })
        self.wal.flush()

        self.pool.flush_all()
        self.disk.sync(force_fsync=True)
        stats.duration = time.perf_counter() - started
        return stats
