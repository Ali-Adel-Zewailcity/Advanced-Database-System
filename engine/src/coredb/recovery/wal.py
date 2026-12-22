"""Append-only write-ahead log."""
from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass
from threading import RLock
from typing import Iterator, Mapping, Optional

from ..errors import TransactionError
from ..storage.page import INVALID_PAGE_ID

WAL_TYPE_CODES = {
    "BEGIN": 1,
    "COMMIT": 2,
    "ABORT": 3,
    "END": 4,
    "INSERT": 5,
    "SET_XMAX": 6,
    "PAGE_INIT": 7,
    "PAGE_LINK": 8,
    "CLR": 9,
    "CHECKPOINT_BEGIN": 10,
    "CHECKPOINT_END": 11,
}
WAL_TYPES = {code: name for name, code in WAL_TYPE_CODES.items()}

_HEADER = struct.Struct("<IIQQQI I I Q")
_PAYLOAD_LENGTHS = struct.Struct("<II")


@dataclass
class WalRecord:
    type: str
    lsn: int = 0
    prev_lsn: int = 0
    txn_id: int = 0
    page_id: int = INVALID_PAGE_ID
    slot: int = 0xFFFFFFFF
    undo_next_lsn: int = 0
    before: bytes = b""
    after: bytes = b""

    def __getitem__(self, key: str):
        return getattr(self, key)

    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def to_dict(self) -> dict:
        return {
            "lsn": self.lsn,
            "prev_lsn": self.prev_lsn,
            "txn_id": self.txn_id,
            "type": self.type,
            "page_id": self.page_id,
            "slot": self.slot,
            "undo_next_lsn": self.undo_next_lsn,
            "before": self.before,
            "after": self.after,
        }


class WAL:
    """Append-only WAL with checksummed, length-framed records."""

    def __init__(self, path: str):
        self.path = os.fspath(path)
        self._f = open(self.path, "a+b", buffering=0)
        self._records: dict[int, WalRecord] = {}
        self._last_lsn = 0
        self._flushed_lsn = 0
        self._lock = RLock()
        self._scan_and_repair()

    def _scan_and_repair(self) -> None:
        self._f.seek(0)
        valid_end = 0
        expected_lsn = 1
        while True:
            start = self._f.tell()
            raw_header = self._f.read(_HEADER.size)
            if not raw_header:
                break
            if len(raw_header) != _HEADER.size:
                break
            length, crc, lsn, prev_lsn, txn_id, type_code, page_id, slot, undo_lsn = (
                _HEADER.unpack(raw_header)
            )
            if length < _HEADER.size + _PAYLOAD_LENGTHS.size:
                break
            payload = self._f.read(length - _HEADER.size)
            if len(payload) != length - _HEADER.size:
                break
            raw = raw_header + payload
            if zlib.crc32(raw[8:]) & 0xFFFFFFFF != crc:
                break
            if lsn != expected_lsn or type_code not in WAL_TYPES:
                break
            if len(payload) < _PAYLOAD_LENGTHS.size:
                break
            before_len, after_len = _PAYLOAD_LENGTHS.unpack_from(payload, 0)
            if before_len + after_len != len(payload) - _PAYLOAD_LENGTHS.size:
                break
            before = payload[_PAYLOAD_LENGTHS.size:_PAYLOAD_LENGTHS.size + before_len]
            after = payload[_PAYLOAD_LENGTHS.size + before_len:]
            record = WalRecord(
                lsn=lsn,
                prev_lsn=prev_lsn,
                txn_id=txn_id,
                type=WAL_TYPES[type_code],
                page_id=page_id,
                slot=slot,
                undo_next_lsn=undo_lsn,
                before=before,
                after=after,
            )
            self._records[lsn] = record
            valid_end = start + length
            expected_lsn += 1

        if valid_end != os.fstat(self._f.fileno()).st_size:
            self._f.seek(valid_end)
            self._f.truncate(valid_end)
            self._f.flush()
            os.fsync(self._f.fileno())
        self._last_lsn = expected_lsn - 1
        self._flushed_lsn = self._last_lsn

    def _coerce_record(self, record) -> WalRecord:
        if isinstance(record, WalRecord):
            item = record
        elif isinstance(record, Mapping):
            item = WalRecord(**dict(record))
        else:
            raise TypeError("record must be a WalRecord or mapping")
        type_name = item.type.upper()
        if type_name not in WAL_TYPE_CODES:
            raise TransactionError(f"unknown WAL record type {item.type!r}")
        item.type = type_name
        item.before = bytes(item.before)
        item.after = bytes(item.after)
        return item

    def append(self, record) -> int:
        with self._lock:
            item = self._coerce_record(record)
            lsn = self._last_lsn + 1
            item.lsn = lsn
            type_code = WAL_TYPE_CODES[item.type]
            payload = (
                _PAYLOAD_LENGTHS.pack(len(item.before), len(item.after))
                + item.before
                + item.after
            )
            length = _HEADER.size + len(payload)
            raw = bytearray(length)
            _HEADER.pack_into(
                raw,
                0,
                length,
                0,
                lsn,
                item.prev_lsn,
                item.txn_id,
                type_code,
                item.page_id,
                item.slot,
                item.undo_next_lsn,
            )
            raw[_HEADER.size:] = payload
            crc = zlib.crc32(raw[8:]) & 0xFFFFFFFF
            struct.pack_into("<I", raw, 4, crc)
            self._f.seek(0, os.SEEK_END)
            end = self._f.tell()
            written = self._f.write(raw)
            if written != len(raw):
                self._f.seek(end)
                self._f.truncate(end)
                raise OSError("short WAL write")
            self._records[lsn] = item
            self._last_lsn = lsn
            return lsn

    def flush(self, upto_lsn: Optional[int] = None) -> None:
        with self._lock:
            target = self._last_lsn if upto_lsn is None else upto_lsn
            if target < 0 or target > self._last_lsn:
                raise ValueError("upto_lsn is outside the WAL")
            if target <= self._flushed_lsn:
                return
            self._f.flush()
            os.fsync(self._f.fileno())
            self._flushed_lsn = target

    def read(self, lsn: int) -> WalRecord:
        with self._lock:
            try:
                return self._records[lsn]
            except KeyError:
                raise KeyError(f"unknown WAL LSN {lsn}") from None

    def iterate(self, from_lsn: int = 1) -> Iterator[WalRecord]:
        with self._lock:
            records = [
                self._records[lsn]
                for lsn in range(max(1, from_lsn), self._last_lsn + 1)
            ]
        yield from records

    @property
    def flushed_lsn(self) -> int:
        with self._lock:
            return self._flushed_lsn

    def close(self) -> None:
        with self._lock:
            if self._f.closed:
                return
            self.flush()
            self._f.close()


WriteAheadLog = WAL
