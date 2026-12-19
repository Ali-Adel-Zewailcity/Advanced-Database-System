"""LSM Tree index: WAL + MemTable + immutable SSTables + compaction.

An entry is the pair (key, rid).  Every change is an operation on a pair: PUT adds it, DELETE
(a tombstone) hides every older copy of it.  Newer sources win: MemTable, then SSTables from
newest to oldest.

Files, all in one directory per index:
  MANIFEST     JSON: live SSTables oldest -> newest, next file number, entry count.  Replaced
               atomically (write temp file, then os.replace), so a crash never leaves a
               half-flushed or half-compacted state; unlisted sst_* files are orphans and are
               deleted on open.
  wal.log      one record per operation:  <I crc32(payload)> <B op><H klen> key rid(8).  On open
               valid records are replayed; a damaged or incomplete tail is cut off (the file is
               truncated there, so later appends are never lost behind garbage).  Reset after
               every successful flush.
  sst_N.sst    entries sorted by (key, rid): <B op><H klen> key rid(8) ...; then a sparse index
               (every `sparse_interval`-th pair and its offset), the last pair, and a footer
               <8s magic><Q entries><Q index_off><I n_index><Q max_off>.  The sparse index is
               searched by the full pair, so equal keys that span index samples are all found.

Reads merge the sources lazily (heapq.merge); nothing is loaded into memory as a whole.

Compaction is size-tiered and only merges a *contiguous* run of SSTables (so the newest-wins order
of versions is preserved).  `compaction_threshold` similar-sized neighbours trigger a streaming merge
into one table; tombstones are dropped only when the run includes the oldest table, because only
then no older copy can exist.

Unique indexes are not supported: enforcing uniqueness needs a read before every write, which
removes the reason to use an LSM Tree (the index manager always uses the B+ Tree for them).
After a clean close `entry_count` is exact.  `insert` / `delete` do not check whether the pair
exists (that would be a read before the write): insert and delete must pair up, which the table
layer guarantees.
"""
from __future__ import annotations

import heapq
import json
import os
import shutil
import struct
import time
import zlib
from bisect import bisect_left, bisect_right, insort
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from ..errors import CorruptDatabaseError, IndexOperationError
from .base import MAX_RID, MIN_RID, RID_BYTES, Entry, Index, IndexStats

OP_PUT, OP_DEL = 1, 2

_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_OPHDR = struct.Struct("<BH")                 # op, key length
_FOOTER = struct.Struct("<8sQQIQ")
_SST_MAGIC = b"CDBSST02"
_CHUNK = 4 * 1024                  # first read of a scan; doubles up to _CHUNK_MAX
_CHUNK_MAX = 64 * 1024
_MANIFEST = "MANIFEST"
_WAL_FILE = "wal.log"


def _sst_name(n: int) -> str:
    return f"sst_{n:08d}.sst"


def _fsync_file(f) -> None:
    f.flush()
    os.fsync(f.fileno())


def _publish_file(source: str, target: str) -> None:
    """Atomically publish a file, tolerating brief Windows sharing violations."""
    for attempt in range(6):
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(0.01 * 2 ** attempt)


# ---- write-ahead log ---------------------------------------------------------------------
class _WAL:
    def __init__(self, path: str, fsync: bool):
        self.path, self.fsync = path, fsync
        self._fp = None

    def recover(self) -> List[Tuple[int, bytes, bytes]]:
        """Return the valid operations, cut off a damaged tail, and open the log for appending."""
        ops: List[Tuple[int, bytes, bytes]] = []
        good = 0
        if os.path.exists(self.path):
            with open(self.path, "rb") as f:
                data = f.read()
            pos = 0
            while pos + 4 + _OPHDR.size <= len(data):
                crc = _U32.unpack_from(data, pos)[0]
                op, kl = _OPHDR.unpack_from(data, pos + 4)
                end = pos + 4 + _OPHDR.size + kl + RID_BYTES
                if end > len(data) or op not in (OP_PUT, OP_DEL):
                    break
                if zlib.crc32(data[pos + 4:end]) != crc:
                    break
                body = pos + 4 + _OPHDR.size
                ops.append((op, data[body:body + kl], data[body + kl:end]))
                pos = good = end
            if good != len(data):
                with open(self.path, "r+b") as f:
                    f.truncate(good)
        self._fp = open(self.path, "ab", buffering=0)
        return ops

    def append(self, op: int, key: bytes, rid: bytes) -> int:
        payload = _OPHDR.pack(op, len(key)) + key + rid
        rec = _U32.pack(zlib.crc32(payload)) + payload
        self._fp.write(rec)
        if self.fsync:
            os.fsync(self._fp.fileno())
        return len(rec)

    def sync(self) -> None:
        if self._fp and self.fsync:
            os.fsync(self._fp.fileno())

    def reset(self) -> None:
        self._fp.close()
        with open(self.path, "wb") as f:
            if self.fsync:
                _fsync_file(f)
        self._fp = open(self.path, "ab", buffering=0)

    def size(self) -> int:
        return os.path.getsize(self.path) if os.path.exists(self.path) else 0

    def close(self) -> None:
        if self._fp and not self._fp.closed:
            self._fp.close()


# ---- memtable ---------------------------------------------------------------------------------
class _MemTable:
    def __init__(self):
        self.ops: Dict[Entry, int] = {}
        self.keys: List[Entry] = []          # sorted
        self.bytes = 0

    def __len__(self) -> int:
        return len(self.keys)

    def put(self, key: bytes, rid: bytes, op: int) -> None:
        e = (key, rid)
        if e not in self.ops:
            insort(self.keys, e)
            self.bytes += len(key) + RID_BYTES + 48
        self.ops[e] = op

    def clear(self) -> None:
        self.ops.clear()
        self.keys.clear()
        self.bytes = 0

    def lookup(self, key: bytes) -> List[Tuple[bytes, int]]:
        out = []
        i = bisect_left(self.keys, (key, MIN_RID))
        while i < len(self.keys) and self.keys[i][0] == key:
            out.append((self.keys[i][1], self.ops[self.keys[i]]))
            i += 1
        return out

    def iter_from(self, start: Optional[Entry]) -> Iterator[Tuple[bytes, bytes, int]]:
        i = 0 if start is None else bisect_left(self.keys, start)
        keys, ops = self.keys, self.ops
        while i < len(keys):
            e = keys[i]
            yield e[0], e[1], ops[e]
            i += 1

    def items(self) -> Iterator[Tuple[bytes, bytes, int]]:
        return self.iter_from(None)

    def net_in(self, lo: Optional[Entry], hi: Optional[Entry]) -> int:
        a = 0 if lo is None else bisect_left(self.keys, lo)
        b = len(self.keys) if hi is None else bisect_right(self.keys, hi)
        return sum(1 if self.ops[self.keys[i]] == OP_PUT else -1 for i in range(a, b))


# ---- sstable ------------------------------------------------------------------------------------
def _write_sst(path: str, items: Iterable[Tuple[bytes, bytes, int]], interval: int, fsync: bool):
    """Write the sorted entries to `path` (temp file + rename).  Returns (entries, file size)."""
    tmp = path + ".tmp"
    n, flushed = 0, 0
    sparse: List[Tuple[bytes, bytes, int]] = []
    last: Optional[Entry] = None
    buf = bytearray()
    with open(tmp, "wb") as f:
        for k, r, op in items:
            if n % interval == 0:
                sparse.append((k, r, flushed + len(buf)))
            buf += _OPHDR.pack(op, len(k)) + k + r
            n += 1
            last = (k, r)
            if len(buf) >= 64 * 1024:
                f.write(buf)
                flushed += len(buf)
                buf = bytearray()
        f.write(buf)
        flushed += len(buf)
        index_off = flushed
        ib = b"".join(_U16.pack(len(k)) + k + r + _U64.pack(o) for k, r, o in sparse)
        f.write(ib)
        max_off = index_off + len(ib)
        mb = b"" if last is None else _U16.pack(len(last[0])) + last[0] + last[1]
        f.write(mb)
        f.write(_FOOTER.pack(_SST_MAGIC, n, index_off, len(sparse), max_off))
        size = max_off + len(mb) + _FOOTER.size
        if fsync:
            _fsync_file(f)
    _publish_file(tmp, path)
    return n, size


class _SSTable:
    def __init__(self, path: str, interval: int):
        self.path, self.interval = path, interval
        self._fp = None
        self.size = os.path.getsize(path)
        if self.size < _FOOTER.size:
            raise CorruptDatabaseError(f"{path}: file too small for an SSTable")
        with open(path, "rb") as f:
            f.seek(self.size - _FOOTER.size)
            magic, self.n, self.index_off, n_index, max_off = _FOOTER.unpack(f.read(_FOOTER.size))
            if magic != _SST_MAGIC:
                raise CorruptDatabaseError(f"{path}: bad SSTable magic")
            f.seek(self.index_off)
            blob = f.read(self.size - _FOOTER.size - self.index_off)
        self._pairs: List[Entry] = []
        self._offs: List[int] = []
        p = 0
        for _ in range(n_index):
            kl = _U16.unpack_from(blob, p)[0]
            self._pairs.append((blob[p + 2:p + 2 + kl], blob[p + 2 + kl:p + 10 + kl]))
            self._offs.append(_U64.unpack_from(blob, p + 10 + kl)[0])
            p += 18 + kl
        self.min_pair = self._pairs[0] if self._pairs else None
        self.max_pair: Optional[Entry] = None
        if self.n:
            p = max_off - self.index_off
            kl = _U16.unpack_from(blob, p)[0]
            self.max_pair = (blob[p + 2:p + 2 + kl], blob[p + 2 + kl:p + 10 + kl])

    def _handle(self):
        if self._fp is None:
            self._fp = open(self.path, "rb")
        return self._fp

    def close(self) -> None:
        if self._fp is not None:
            self._fp.close()
            self._fp = None

    def iter_from(self, start: Optional[Entry] = None) -> Iterator[Tuple[bytes, bytes, int]]:
        if not self.n:
            return
        if start is not None and start > self.max_pair:
            return
        off = 0
        if start is not None:
            i = bisect_right(self._pairs, start) - 1
            off = self._offs[max(i, 0)]
        f = self._handle()
        file_pos, end = off, self.index_off
        data, p = b"", 0
        chunk_size = _CHUNK
        skipping = start is not None
        while True:
            while len(data) - p >= 3:
                op, kl = _OPHDR.unpack_from(data, p)
                need = 3 + kl + RID_BYTES
                if len(data) - p < need:
                    break
                k, r = data[p + 3:p + 3 + kl], data[p + 3 + kl:p + need]
                p += need
                if skipping:
                    if (k, r) < start:
                        continue
                    skipping = False
                yield k, r, op
            if file_pos >= end:
                return
            f.seek(file_pos)
            chunk = f.read(min(chunk_size, end - file_pos))
            chunk_size = min(chunk_size * 2, _CHUNK_MAX)
            if not chunk:
                raise CorruptDatabaseError(f"{self.path}: truncated SSTable")
            file_pos += len(chunk)
            data, p = data[p:] + chunk, 0

    def lookup(self, key: bytes) -> List[Tuple[bytes, int]]:
        if not self.n or key < self.min_pair[0] or key > self.max_pair[0]:
            return []
        out = []
        for k, r, op in self.iter_from((key, MIN_RID)):
            if k != key:
                break
            out.append((r, op))
        return out

    def estimate_in(self, lo: Optional[Entry], hi: Optional[Entry]) -> int:
        a = 0 if lo is None else bisect_left(self._pairs, lo)
        b = len(self._pairs) if hi is None else bisect_right(self._pairs, hi)
        est = (b - a) * self.interval
        if est == 0 and self.n and (hi is None or hi >= self.min_pair) and (lo is None or lo <= self.max_pair):
            est = self.interval // 2
        return min(est, self.n)


# ---- the index --------------------------------------------------------------------------------------
class LSMTree(Index):
    index_type = "lsm"
    unique = False

    def __init__(self, directory: str, *, memtable_bytes: int = 256 * 1024, compaction_threshold: int = 4,
                 size_ratio: float = 4.0, auto_compact: bool = True, fsync: bool = False,
                 sparse_interval: int = 32, name: str = ""):
        if compaction_threshold < 2 or sparse_interval < 1 or memtable_bytes < 1:
            raise IndexOperationError("bad LSM options")
        self.dir = str(directory)
        self.name = name
        self.memtable_bytes = memtable_bytes
        self.compaction_threshold = compaction_threshold
        self.size_ratio = size_ratio
        self.auto_compact = auto_compact
        self.fsync = fsync
        self.sparse_interval = sparse_interval
        self.stats = IndexStats()
        self._mem = _MemTable()
        self._ssts: List[_SSTable] = []                 # oldest -> newest
        self._next_file = 1
        self._entries = 0
        self._closed = False
        os.makedirs(self.dir, exist_ok=True)
        self._load()

    # ---- open / manifest -------------------------------------------------------------------------
    def _path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def _load(self) -> None:
        mpath = self._path(_MANIFEST)
        live: List[str] = []
        if os.path.exists(mpath):
            with open(mpath, "rb") as f:
                m = json.loads(f.read().decode())
            live, self._next_file, self._entries = m["sstables"], m["next_file"], m["entries"]
        for fn in os.listdir(self.dir):                     # leftovers of an interrupted flush / compaction
            if fn.endswith(".tmp") or (fn.startswith("sst_") and fn not in live):
                try:
                    os.remove(self._path(fn))
                except OSError:
                    pass
        for fn in live:
            self._ssts.append(_SSTable(self._path(fn), self.sparse_interval))
        self._wal = _WAL(self._path(_WAL_FILE), self.fsync)
        for op, k, r in self._wal.recover():
            self._mem.put(k, r, op)
            self._entries = max(0, self._entries + (1 if op == OP_PUT else -1))
        if not os.path.exists(mpath):
            self._write_manifest()

    def _write_manifest(self) -> None:
        data = json.dumps({"version": 1, "next_file": self._next_file, "entries": self._entries,
                           "sstables": [os.path.basename(s.path) for s in self._ssts]}).encode()
        tmp = self._path(_MANIFEST) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            if self.fsync:
                _fsync_file(f)
        _publish_file(tmp, self._path(_MANIFEST))
        self.stats.bytes_written += len(data)

    # ---- modification -----------------------------------------------------------------------------
    def _apply(self, op: int, key: bytes, rid: bytes) -> None:
        key, rid = bytes(key), bytes(rid)
        if len(rid) != RID_BYTES:
            raise IndexOperationError(f"rid must be {RID_BYTES} bytes")
        if len(key) > 0xFFFF:
            raise IndexOperationError("key too long")
        self.stats.bytes_written += self._wal.append(op, key, rid)
        self.stats.logical_bytes += len(key) + RID_BYTES
        self._mem.put(key, rid, op)
        self._entries = max(0, self._entries + (1 if op == OP_PUT else -1))
        if self._mem.bytes >= self.memtable_bytes:
            self.flush_memtable()

    def insert(self, key: bytes, rid: bytes) -> bool:
        self.stats.inserts += 1
        self._apply(OP_PUT, key, rid)
        return True

    def delete(self, key: bytes, rid: bytes) -> bool:
        self.stats.deletes += 1
        self._apply(OP_DEL, key, rid)
        return True

    def flush_memtable(self) -> None:
        """Write the MemTable as a new SSTable, publish it in the manifest, then reset the WAL."""
        if not len(self._mem):
            return
        num = self._next_file
        self._next_file += 1
        path = self._path(_sst_name(num))
        _, size = _write_sst(path, self._mem.items(), self.sparse_interval, self.fsync)
        table = _SSTable(path, self.sparse_interval)
        self._ssts.append(table)
        try:
            self._write_manifest()
        except OSError:
            self._ssts.pop()
            table.close()
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        self._wal.reset()
        self._mem.clear()
        self.stats.flushes += 1
        self.stats.bytes_written += size
        if self.auto_compact:
            self.compact()

    # ---- compaction ----------------------------------------------------------------------------------
    def _find_run(self) -> Optional[Tuple[int, int]]:
        k = self.compaction_threshold
        for end in range(len(self._ssts), k - 1, -1):         # newest runs first
            sizes = [s.size for s in self._ssts[end - k:end]]
            if max(sizes) <= self.size_ratio * max(1, min(sizes)):
                return end - k, end
        return None

    def compact(self) -> int:
        """Run size-tiered compactions until no run qualifies; returns how many ran."""
        n = 0
        while True:
            run = self._find_run()
            if run is None:
                return n
            self._compact_run(*run)
            n += 1

    def compact_all(self) -> None:
        """Major compaction: merge every SSTable into one (tombstones are dropped)."""
        self.flush_memtable()
        if len(self._ssts) > 1 or (self._ssts and self._has_tombstones()):
            self._compact_run(0, len(self._ssts))

    def _has_tombstones(self) -> bool:
        return any(op == OP_DEL for s in self._ssts for _, _, op in s.iter_from(None))

    def _compact_run(self, a: int, b: int) -> None:
        run = self._ssts[a:b]
        drop_tombstones = a == 0
        self.stats.compaction_bytes_read += sum(s.size for s in run)
        merged = self._merge([s.iter_from(None) for s in reversed(run)])
        if drop_tombstones:
            merged = ((k, r, op) for k, r, op in merged if op == OP_PUT)
        num = self._next_file
        self._next_file += 1
        path = self._path(_sst_name(num))
        n, size = _write_sst(path, merged, self.sparse_interval, self.fsync)
        replacement = [_SSTable(path, self.sparse_interval)] if n else []
        if not n:
            os.remove(path)
        self._ssts[a:b] = replacement
        try:
            self._write_manifest()
        except OSError:
            self._ssts[a:a + len(replacement)] = run
            for table in replacement:
                table.close()
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        if n:
            self.stats.bytes_written += size
        for s in run:                                         # only now are the old files unreferenced
            s.close()
            try:
                os.remove(s.path)
            except OSError:
                pass
        self.stats.compactions += 1

    @staticmethod
    def _merge(sources: List[Iterator[Tuple[bytes, bytes, int]]]) -> Iterator[Tuple[bytes, bytes, int]]:
        """Merge sorted sources (newest first); each (key, rid) is yielded once, newest op wins."""
        def tag(it, rank):
            for k, r, op in it:
                yield k, r, rank, op

        last = None
        for k, r, _rank, op in heapq.merge(*[tag(it, i) for i, it in enumerate(sources)]):
            if (k, r) == last:
                continue
            last = (k, r)
            yield k, r, op

    # ---- queries -----------------------------------------------------------------------------------------
    def search(self, key: bytes) -> List[bytes]:
        self.stats.lookups += 1
        seen: Dict[bytes, int] = {}
        for r, op in self._mem.lookup(key):
            seen.setdefault(r, op)
        for s in reversed(self._ssts):
            for r, op in s.lookup(key):
                seen.setdefault(r, op)
        return sorted(r for r, op in seen.items() if op == OP_PUT)

    def _forward(self, low, high, include_low, include_high) -> Iterator[Entry]:
        start = None if low is None else (low, MIN_RID)
        skip_low = low is not None and not include_low
        sources = [self._mem.iter_from(start)] + [s.iter_from(start) for s in reversed(self._ssts)]
        for k, r, op in self._merge(sources):
            if high is not None and (k > high or (k == high and not include_high)):
                return
            if skip_low:
                if k == low:
                    continue
                skip_low = False
            if op == OP_PUT:
                yield k, r

    def range(self, low: Optional[bytes] = None, high: Optional[bytes] = None,
              include_low: bool = True, include_high: bool = True,
              reverse: bool = False) -> Iterator[Entry]:
        self.stats.range_scans += 1
        if reverse:                                  # LSM files are forward-only: materialise the range
            yield from reversed(list(self._forward(low, high, include_low, include_high)))
        else:
            yield from self._forward(low, high, include_low, include_high)

    def estimate_range(self, low=None, high=None, include_low=True, include_high=True) -> int:
        lo = None if low is None else (low, MIN_RID if include_low else MAX_RID)
        hi = None if high is None else (high, MAX_RID if include_high else MIN_RID)
        est = self._mem.net_in(lo, hi) + sum(s.estimate_in(lo, hi) for s in self._ssts)
        return max(0, min(est, self._entries))

    # ---- statistics / lifecycle ------------------------------------------------------------------------------
    @property
    def entry_count(self) -> int:
        return self._entries

    def size_bytes(self) -> int:
        total = self._wal.size() + sum(s.size for s in self._ssts)
        mp = self._path(_MANIFEST)
        return total + (os.path.getsize(mp) if os.path.exists(mp) else 0)

    def statistics(self) -> dict:
        return {"type": "lsm", "entries": self._entries, "distinct_keys": None,
                "height": len(self._ssts), "sstables": len(self._ssts),
                "memtable_entries": len(self._mem), "size_bytes": self.size_bytes()}

    def flush(self) -> None:
        self._wal.sync()

    def close(self) -> None:
        if self._closed:
            return
        self.flush_memtable()
        self._write_manifest()
        self._wal.close()
        for s in self._ssts:
            s.close()
        self._closed = True

    def drop(self) -> None:
        self._wal.close()
        for s in self._ssts:
            s.close()
        self._closed = True
        shutil.rmtree(self.dir, ignore_errors=True)
