"""Physical, single-writer ARIES with force-at-commit and quiescent checkpoints."""

import base64
import json
import os
import struct
import time
import zlib
from pathlib import Path

from ..errors import CorruptDatabaseError


def sync_directory(path):
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(path, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def files(path):
    """Return the main file and all managed LSM sidecars by relative name."""
    result = {"": path}
    root = Path(str(path) + ".idx")
    if root.exists():
        result.update(
            {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
        )
    return result


def changes(old, new, size):
    """Capture changed physical blocks and file presence/length for both directions."""
    before, after = files(old), files(new)
    for name in sorted(before.keys() | after.keys()):
        a, b = before.get(name), after.get(name)
        lengths = [p.stat().st_size if p else None for p in (a, b)]
        blocks = []
        with open(a or os.devnull, "rb") as left, open(b or os.devnull, "rb") as right:
            for off in range(0, max(n or 0 for n in lengths), size):
                pair = left.read(size), right.read(size)
                if pair[0] != pair[1]:
                    blocks.append([off, *(base64.b64encode(v).decode() for v in pair)])
        if blocks or lengths[0] != lengths[1]:
            yield dict(file=name, lengths=lengths, blocks=blocks)


class Journal:
    def __init__(self, path):
        self.path = Path(path)
        self.log = Path(str(path) + ".wal")
        self.master = Path(str(path) + ".checkpoint")
        self.failpoint = lambda phase: None

    def append(self, kind, tid, **data):
        with self.log.open("ab") as f:
            lsn = f.tell() + 1
            record = dict(lsn=lsn, kind=kind, tid=tid, **data)
            payload = zlib.compress(
                json.dumps(record, separators=(",", ":")).encode(), 1
            )
            f.write(struct.pack("<II", len(payload), zlib.crc32(payload)) + payload)
            f.flush()
            os.fsync(f.fileno())
        if lsn == 1:
            sync_directory(self.path.parent)
        return lsn

    def _checkpoint(self, tid):
        self.append("END", tid)
        tmp = self.master.with_suffix(".checkpoint.new")
        with tmp.open("w") as f:
            f.write(str(self.log.stat().st_size))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.master)
        sync_directory(self.path.parent)

    def _tail(self):
        with self.log.open("r+b") as f:
            if self.master.exists():
                offset = int(self.master.read_text())
                if not 0 <= offset <= self.log.stat().st_size:
                    raise CorruptDatabaseError("invalid WAL checkpoint")
                f.seek(offset)
            while True:
                start = f.tell()
                header = f.read(8)
                if not header:
                    break
                if len(header) == 8:
                    size, crc = struct.unpack("<II", header)
                    raw = f.read(size)
                    if len(raw) == size:
                        if zlib.crc32(raw) != crc:
                            raise CorruptDatabaseError("WAL checksum mismatch")
                        record = json.loads(zlib.decompress(raw))
                        if record["lsn"] != start + 1:
                            raise CorruptDatabaseError("WAL record out of order")
                        yield record
                        continue
                # A partial final frame was never acknowledged.
                f.truncate(start)
                os.fsync(f.fileno())
                break

    def _apply(self, delta, direction):
        name = delta["file"]
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise CorruptDatabaseError("invalid WAL file")
        target = Path(str(self.path) + ".idx") / name if name else self.path
        length = delta["lengths"][direction]
        count = 0
        if length is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("r+b" if target.exists() else "w+b") as f:
                for block in delta["blocks"]:
                    data = base64.b64decode(block[direction + 1])
                    f.seek(block[0])
                    # Physical image equality is the redo guard. No change to
                    # legacy slotted, directory, column or index page headers.
                    if f.read(len(data)) != data:
                        f.seek(block[0])
                        f.write(data)
                        count += 1
                f.truncate(length)
                f.flush()
                os.fsync(f.fileno())
        parent = target.parent
        while parent != self.path.parent:
            if parent.exists():
                sync_directory(parent)
            parent = parent.parent
        sync_directory(parent)
        return count

    def publish(self, txn, shadow, size):
        tid = txn.transaction_id
        txn.last_lsn = self.append("BEGIN", tid)
        for delta in changes(self.path, shadow, size):
            txn.last_lsn = self.append("UPDATE", tid, delta=delta, prev=txn.last_lsn)
            self.failpoint("after_wal")
            self._apply(delta, 1)
        self.failpoint("before_commit")
        txn.last_lsn = self.append("COMMIT", tid, prev=txn.last_lsn)
        txn.state = "COMMITTED"
        self.failpoint("after_commit")
        self._checkpoint(tid)

    def recover(self):
        start = time.perf_counter()
        records = list(self._tail()) if self.log.exists() else []
        states, dirty, compensated = {}, {}, set()
        for r in records:
            kind, tid = r["kind"], r["tid"]
            if kind in ("BEGIN", "COMMIT", "ABORT", "END"):
                states[tid] = kind
            if kind in ("UPDATE", "CLR"):
                for block in r["delta"]["blocks"]:
                    dirty.setdefault((r["delta"]["file"], block[0]), r["lsn"])
                dirty.setdefault((r["delta"]["file"], "length"), r["lsn"])
            if kind == "CLR":
                compensated.add(r["undo"])
        redo_start = min(dirty.values(), default=0)
        redone = undone = 0
        for r in records:
            if r["lsn"] >= redo_start and r["kind"] in ("UPDATE", "CLR"):
                redone += self._apply(r["delta"], int(r["kind"] == "UPDATE"))
        for r in reversed(records):
            if (
                states[r["tid"]] == "BEGIN"
                and r["kind"] == "UPDATE"
                and r["lsn"] not in compensated
            ):
                self.append("CLR", r["tid"], undo=r["lsn"], delta=r["delta"])
                self.failpoint("during_undo")
                undone += self._apply(r["delta"], 0)
        for tid, state in states.items():
            if state == "BEGIN":
                self.append("ABORT", tid)
            self._checkpoint(tid)
        return dict(
            records=len(records),
            dirty=len(dirty),
            redo_start=redo_start,
            redone=redone,
            undone=undone,
            duration=time.perf_counter() - start,
        )
