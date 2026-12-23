"""NSM (N-ary Storage Model): row-oriented heap file of slotted pages."""
from __future__ import annotations

import struct
from contextlib import nullcontext
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from ...catalog.codec import decode_row, encode_row
from ...catalog.schema import Schema
from ...errors import CorruptDatabaseError, RecordNotFoundError, RecordTooLargeError
from ..page import INVALID_PAGE_ID
from .base import StorageLayout
from .slotted_page import HEADER_SIZE, SLOT_SIZE, LoggedSlottedPage, SlottedPage

_HDR = struct.Struct("<4sIIQQ")   # magic, first_page, last_page, row_count, page_count
_MAGIC = b"NSMH"

RID = Tuple[int, int]             # (page_id, slot)


class NSMTable(StorageLayout):
    layout_name = "nsm"

    def __init__(self, pool, schema: Schema, header_page_id: int, first: int, last: int,
                 rows: int, pages: int, versioned: bool = False):
        self.pool, self.schema, self.header_page_id = pool, schema, header_page_id
        self._first, self._last, self._rows, self._pages = first, last, rows, pages
        self._fsm: Dict[int, int] = {}      # page id -> free bytes (pages that lost data)
        self.versioned = versioned
        self._page_class = LoggedSlottedPage if versioned else SlottedPage

    # ---- construction ------------------------------------------------------
    @classmethod
    def create(cls, pool, schema: Schema) -> "NSMTable":
        with pool.new() as h:
            hid = h.page_id
        with pool.new() as d:
            SlottedPage.init(d.data)
            first = d.page_id
        t = cls(pool, schema, hid, first, first, 0, 1)
        t.flush_meta()
        return t

    @classmethod
    def create_versioned(cls, pool, schema: Schema) -> "NSMTable":
        with pool.new() as h:
            hid = h.page_id
        with pool.new() as d:
            LoggedSlottedPage.init(d.data)
            first = d.page_id
        t = cls(pool, schema, hid, first, first, 0, 1, versioned=True)
        t.flush_meta()
        return t

    @classmethod
    def open(cls, pool, schema: Schema, header_page_id: int) -> "NSMTable":
        with pool.pin(header_page_id) as h:
            magic, first, last, rows, pages = _HDR.unpack_from(h.data, 0)
        if magic != _MAGIC:
            raise CorruptDatabaseError("bad NSM table header")
        return cls(pool, schema, header_page_id, first, last, rows, pages)

    @classmethod
    def open_versioned(cls, pool, schema: Schema, header_page_id: int) -> "NSMTable":
        with pool.pin(header_page_id) as h:
            magic, first, last, rows, pages = _HDR.unpack_from(h.data, 0)
        if magic != _MAGIC:
            raise CorruptDatabaseError("bad NSM table header")
        return cls(
            pool,
            schema,
            header_page_id,
            first,
            last,
            rows,
            pages,
            versioned=True,
        )

    def flush_meta(self) -> None:
        with self.pool.pin(self.header_page_id, write=True) as h:
            _HDR.pack_into(h.data, 0, _MAGIC, self._first, self._last, self._rows, self._pages)

    # ---- helpers -------------------------------------------------------------
    def _try_page(
        self,
        pid: int,
        rec: bytes,
        lsn: int = 0,
        record_callback=None,
    ) -> Optional[int]:
        f = self.pool.fetch_page(pid)
        slot = None
        try:
            sp = self._page_class(f.data)
            slot = sp.insert(rec)
            if record_callback is not None and slot is not None:
                try:
                    lsn = record_callback(pid, slot, rec)
                except BaseException:
                    sp.delete(slot)               # never keep a record the log does not know about
                    raise
            if self.versioned:
                sp.page_lsn = lsn
            if pid in self._fsm:                      # keep the free-space map accurate
                self._fsm[pid] = sp.free_space()
        finally:
            self.pool.unpin_page(pid, slot is not None, lsn=lsn)
        return slot

    def _append_page(self, lsn: int = 0, page_callback=None) -> int:
        d = self.pool.new_page()
        init_lsn = lsn
        try:
            self._page_class.init(d.data)
            new = d.page_id
            if page_callback is not None:
                init_lsn = page_callback("PAGE_INIT", new)
            if self.versioned:
                d.data[16:24] = init_lsn.to_bytes(8, "little")
        finally:
            self.pool.unpin_page(d.page_id, True, lsn=init_lsn)
        link_lsn = lsn
        if page_callback is not None:
            link_lsn = page_callback("PAGE_LINK", self._last, new)
        with self.pool.pin(self._last, write=True, lsn=link_lsn) as last:
            sp = self._page_class(last.data)
            sp.next_page = new
            if self.versioned:
                sp.page_lsn = link_lsn
        self._last = new
        self._pages += 1
        self.flush_meta()
        return new

    # ---- API ---------------------------------------------------------------------
    def insert(self, row: Sequence) -> RID:
        rec = encode_row(self.schema, row)
        return self.raw_insert(rec)

    def raw_insert(
        self,
        rec: bytes,
        lsn: int = 0,
        record_callback=None,
        page_callback=None,
    ) -> RID:
        need = len(rec) + SLOT_SIZE
        slot = self._try_page(self._last, rec, lsn, record_callback)
        pid = self._last
        if slot is None:
            for cand, free in list(self._fsm.items()):
                if free >= need and cand != self._last:
                    slot = self._try_page(cand, rec, lsn, record_callback)
                    if slot is not None:
                        pid = cand
                        break
        if slot is None:
            pid = self._append_page(lsn, page_callback)
            slot = self._try_page(pid, rec, lsn, record_callback)
        self._rows += 1
        return (pid, slot)

    def get(self, rid: RID) -> Tuple:
        return decode_row(self.schema, self.raw_get(rid))

    def raw_get(self, rid: RID) -> bytes:
        pid, slot = rid
        with self.pool.pin(pid) as f:
            rec = self._page_class(f.data).get(slot)
        if rec is None:
            raise RecordNotFoundError(f"no record at {rid}")
        return rec

    def raw_replace(self, rid: RID, rec: bytes, lsn: int) -> None:
        """Overwrite a version with an image of the same length (end marker, undo)."""
        pid, slot = rid
        with self.pool.pin(pid, write=True, lsn=lsn) as f:
            sp = self._page_class(f.data)
            if sp.get(slot) is None:
                raise RecordNotFoundError(f"no record at {rid}")
            if not sp.update(slot, rec):
                raise CorruptDatabaseError("could not replace the version image")
            sp.page_lsn = lsn

    def delete(self, rid: RID) -> None:
        pid, slot = rid
        with self.pool.pin(pid, write=True) as f:
            sp = SlottedPage(f.data)
            ok = sp.delete(slot)
            free = sp.free_space()
        if not ok:
            raise RecordNotFoundError(f"no record at {rid}")
        self._fsm[pid] = free
        self._rows -= 1

    def update(self, rid: RID, row: Sequence) -> RID:
        pid, slot = rid
        rec = encode_row(self.schema, row)
        if len(rec) > self.pool.page_size - HEADER_SIZE - SLOT_SIZE:
            raise RecordTooLargeError("updated row cannot fit in one page")
        with self.pool.pin(pid, write=True) as f:
            sp = SlottedPage(f.data)
            if sp.get(slot) is None:
                raise RecordNotFoundError(f"no record at {rid}")
            if sp.update(slot, rec):
                return rid
        self.delete(rid)          # does not fit in its page any more: relocate
        return self.insert(row)

    def scan(self, columns: Optional[Sequence[str]] = None) -> Iterator[Tuple[RID, Tuple]]:
        idx = None if columns is None else [self.schema.index(c) for c in columns]
        pid = self._first
        while pid != INVALID_PAGE_ID:
            with self.pool.pin(pid) as f:         # materialise the page, then release the pin
                sp = self._page_class(f.data)
                recs = list(sp.records())
                nxt = sp.next_page
            for slot, rec in recs:
                row = decode_row(self.schema, rec)
                yield (pid, slot), (row if idx is None else tuple(row[i] for i in idx))
            pid = nxt

    def end_position(self) -> RID:
        """(last page, slots used in it): everything appended later lies beyond this position."""
        with self.pool.pin(self._last) as f:
            return self._last, self._page_class(f.data).num_slots

    def scan_raw(self, latch=None, end: Optional[RID] = None) -> Iterator[Tuple[RID, bytes]]:
        """Yield (rid, bytes).  Each page is copied under `latch`; `end` (see `end_position`) stops the
        scan there, so a statement does not meet the versions it appends itself."""
        latch = nullcontext() if latch is None else latch
        pid = self._first
        while pid != INVALID_PAGE_ID:
            with latch, self.pool.pin(pid) as f:
                sp = self._page_class(f.data)
                recs = list(sp.records())
                nxt = sp.next_page
            last = end is not None and pid == end[0]
            for slot, rec in recs:
                if last and slot >= end[1]:
                    break
                yield (pid, slot), rec
            if last:
                return
            pid = nxt

    def count(self) -> int:
        return self._rows

    def page_count(self) -> int:
        return self._pages + 1       # + header page

    def _chain(self) -> List[int]:
        out, pid = [], self._first
        while pid != INVALID_PAGE_ID:
            out.append(pid)
            with self.pool.pin(pid) as f:
                pid = self._page_class(f.data).next_page
        return out

    def rebuild_free_space_map(self) -> None:
        """Walk the heap once and remember every page with usable free space."""
        self._fsm.clear()
        for pid in self._chain():
            with self.pool.pin(pid) as f:
                free = self._page_class(f.data).free_space()
            if free > 32:
                self._fsm[pid] = free

    def recompute_header(self) -> None:
        """Recompute table metadata from the physical heap chain."""
        pages = self._chain()
        self._first = pages[0] if pages else INVALID_PAGE_ID
        self._last = pages[-1] if pages else INVALID_PAGE_ID
        self._pages = len(pages)
        self._rows = sum(1 for _ in self.scan_raw())
        self.flush_meta()

    def drop(self) -> None:
        for pid in self._chain():
            self.pool.delete_page(pid)
        self.pool.delete_page(self.header_page_id)
