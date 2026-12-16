"""Common interface of every index structure.

An index maps an encoded key (``bytes``, see ``keys.py``) to record ids.  A record id is
handed over as exactly ``RID_BYTES`` bytes (``manager.RidCodec`` converts the layout's
rid to and from this form), so the structures know nothing about NSM or DSM.
Entries are the unique pairs (key, rid); equal keys are ordered by rid.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

RID_BYTES = 8
MIN_RID = b"\x00" * RID_BYTES
MAX_RID = b"\xff" * RID_BYTES

Entry = Tuple[bytes, bytes]          # (key, rid)


@dataclass
class IndexStats:
    inserts: int = 0
    deletes: int = 0
    lookups: int = 0
    range_scans: int = 0
    page_modifications: int = 0      # B+ Tree: node pages rewritten
    splits: int = 0                  # B+ Tree: node splits
    merges: int = 0                  # B+ Tree: node merges
    flushes: int = 0                 # LSM: memtable flushes
    compactions: int = 0             # LSM: compactions run
    bytes_written: int = 0           # LSM: WAL + SSTable + manifest bytes written to files
    logical_bytes: int = 0           # LSM: bytes of the entries the caller inserted / deleted
    compaction_bytes_read: int = 0   # LSM: SSTable bytes read by compactions

    @property
    def write_amplification(self) -> float:
        return self.bytes_written / self.logical_bytes if self.logical_bytes else 0.0

    def reset(self) -> None:
        for k in asdict(self):
            setattr(self, k, 0)

    def snapshot(self) -> Dict[str, float]:
        d = asdict(self)
        d["write_amplification"] = self.write_amplification
        return d


class Index(ABC):
    index_type = "base"
    unique = False
    stats: IndexStats

    # ---- modification ---------------------------------------------------------
    @abstractmethod
    def insert(self, key: bytes, rid: bytes) -> bool:
        """Add the entry.  False if the exact entry already exists (B+ Tree only).
        `DuplicateKeyError` if the index is unique and the key exists."""

    @abstractmethod
    def delete(self, key: bytes, rid: bytes) -> bool:
        """Remove the entry; False if it was not present."""

    def bulk_load(self, entries: Iterable[Entry]) -> None:
        """Load entries sorted by (key, rid) into an empty index."""
        for k, r in entries:
            self.insert(k, r)

    # ---- queries --------------------------------------------------------------
    @abstractmethod
    def search(self, key: bytes) -> List[bytes]:
        """All rids stored under exactly `key`, ascending."""

    def contains(self, key: bytes) -> bool:
        return bool(self.search(key))

    @abstractmethod
    def range(self, low: Optional[bytes] = None, high: Optional[bytes] = None,
              include_low: bool = True, include_high: bool = True,
              reverse: bool = False) -> Iterator[Entry]:
        """Entries with low <= key <= high (bounds optional / exclusive), in key order.
        The structure must not be modified while the iterator is being consumed."""

    @abstractmethod
    def estimate_range(self, low: Optional[bytes] = None, high: Optional[bytes] = None,
                       include_low: bool = True, include_high: bool = True) -> int:
        """Cheap estimate of the number of entries in the range (for the query optimizer)."""

    # ---- statistics / lifecycle ------------------------------------------------------
    @property
    @abstractmethod
    def entry_count(self) -> int: ...

    @abstractmethod
    def size_bytes(self) -> int:
        """Storage used by the index (pages or files)."""

    @abstractmethod
    def statistics(self) -> dict:
        """entries, distinct keys (None if unknown), height / levels, size in bytes."""

    @abstractmethod
    def flush(self) -> None:
        """Make the index metadata durable (does not force the buffer pool)."""

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def drop(self) -> None:
        """Free every page / file owned by the index."""
