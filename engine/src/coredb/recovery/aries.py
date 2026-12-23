"""ARIES-style analysis, redo, and undo."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Set, Tuple

from ..errors import CorruptDatabaseError
from ..storage.layouts.slotted_page import LoggedSlottedPage
from ..storage.page import INVALID_PAGE_ID, PageType
from .checkpoint import Checkpoint
from .failpoints import fire
from .undo import apply_image, compensation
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
        transactions: Optional[Mapping[int, Mapping]] = None,
        dirty: Optional[Mapping[int, int]] = None,
    ) -> Tuple[Dict[int, Mapping], Dict[int, int], Set[int]]:
        """Scan the log, starting from the checkpoint's tables: a transaction that was active at the
        checkpoint may have no later record at all and still has to be undone."""
        transactions = {txn_id: dict(state) for txn_id, state in (transactions or {}).items()}
        dirty = dict(dirty or {})
        for record in self.wal.iterate(start_lsn):
            known = transactions.get(record.txn_id)
            if known is not None and record.lsn <= known["last_lsn"]:
                continue                              # already covered by the checkpoint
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
                if record.page_id != INVALID_PAGE_ID:
                    dirty.setdefault(record.page_id, record.lsn)
                if record.txn_id in transactions:
                    transactions[record.txn_id]["last_lsn"] = record.lsn
            elif record.type == "COMMIT":
                if record.txn_id in transactions:
                    transactions[record.txn_id]["state"] = "COMMITTED"
                    transactions[record.txn_id]["last_lsn"] = record.lsn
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

    def _page_lsn(self, page_id: int) -> Optional[int]:
        """The page's LSN, or None when it does not (yet) hold a logged page: a freshly allocated page
        still shows whatever its slot in the file held before."""
        with self.pool.pin(page_id) as frame:
            if frame.data[0] != PageType.NSM_VERSIONED:
                return None
            return LoggedSlottedPage(frame.data).page_lsn

    def _redo(self, record: WalRecord) -> bool:
        """Repeat one logged change unless the page already contains it."""
        page_id = record.page_id
        if page_id == INVALID_PAGE_ID or not self.disk.directory.is_allocated(page_id):
            return False
        page_lsn = self._page_lsn(page_id)
        if page_lsn is None:
            if record.type != "PAGE_INIT":
                return False                          # the page now belongs to an unlogged structure
        elif page_lsn >= record.lsn:
            return False
        with self.pool.pin(page_id, write=True, lsn=record.lsn) as frame:
            page = LoggedSlottedPage(frame.data)
            if record.type == "PAGE_INIT":
                page = LoggedSlottedPage.init(frame.data)
            elif record.type == "PAGE_LINK":
                page.next_page = int.from_bytes(record.after, "little")
            elif record.type == "INSERT":
                if page.insert(record.after) != record.slot:
                    raise CorruptDatabaseError(f"redo of LSN {record.lsn} does not match page {page_id}")
            elif not page.update(record.slot, record.after):      # SET_XMAX, CLR
                raise CorruptDatabaseError(f"redo of LSN {record.lsn} does not match page {page_id}")
            page.page_lsn = record.lsn
        return True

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
            start_lsn = min((*dirty.values(), checkpoint_lsn + 1))
        transactions, dirty, losers = self._analysis(start_lsn, transactions, dirty)
        fire("aries-before-redo")

        for record in self.wal.iterate(start_lsn):
            stats.records_scanned += 1
            if record.type in ("INSERT", "SET_XMAX", "PAGE_INIT", "PAGE_LINK", "CLR") and self._redo(record):
                stats.redone += 1
        fire("aries-before-undo")

        # Undo all losers together, always the newest remaining change first.
        last_lsn = {txn_id: transactions[txn_id]["last_lsn"] for txn_id in losers}
        to_undo = dict(last_lsn)
        while to_undo:
            txn_id = max(to_undo, key=to_undo.get)
            record = self.wal.read(to_undo[txn_id])
            following = record.undo_next_lsn if record.type == "CLR" else record.prev_lsn
            if record.type in ("INSERT", "SET_XMAX"):
                image = compensation(record)
                clr_lsn = self.wal.append({
                    "type": "CLR",
                    "txn_id": txn_id,
                    "prev_lsn": last_lsn[txn_id],
                    "page_id": record.page_id,
                    "slot": record.slot,
                    "undo_next_lsn": record.prev_lsn,
                    "before": record.after,
                    "after": image,
                })
                apply_image(self.pool, record.page_id, record.slot, image, clr_lsn)
                last_lsn[txn_id] = clr_lsn
                stats.undone += 1
                fire("aries-during-undo")
            if following:
                to_undo[txn_id] = following
            else:
                del to_undo[txn_id]
        fire("aries-after-undo")
        for txn_id in losers:
            abort_lsn = self.wal.append({
                "type": "ABORT",
                "txn_id": txn_id,
                "prev_lsn": last_lsn[txn_id],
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
