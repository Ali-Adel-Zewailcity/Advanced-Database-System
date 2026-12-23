"""Index manager: creates, opens, rebuilds and drops the indexes of a database and picks the
index structure for a workload.

* `RidCodec`            converts a layout's rid (NSM: (page, slot), DSM: row position) to the
                        8 bytes the index structures store, in an order-preserving way.
* `WorkloadProfile`     what the user expects of an index (read/write mix, range share, rows).
* `IndexSelectionPolicy`  turns a profile into B+ Tree or LSM Tree and records why.  Its default
                        thresholds are provisional; they are replaced by the values measured in
                        quality/benchmarks/index_structures (`IndexSelectionPolicy.from_dict`).
* `IndexDef`            the catalog form of an index (persisted by `Database`).
* `ManagedIndex`        an index structure + key codec + rid codec of one table; turns predicates
                        into key ranges.
* `IndexManager`        the registry.  The table layer (`IndexedTable`) calls it on every write.

Unique indexes are always B+ Trees (an LSM Tree would need a read before every write).
LSM files live in `<database file>.idx/<index name>/` and are created only when an LSM index exists.
"""
from __future__ import annotations

import os
import re
import struct
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..buffer.buffer_pool import BufferPool
from ..errors import CatalogError, CorruptDatabaseError, DuplicateKeyError, IndexOperationError
from .base import Entry, Index
from .btree import BPlusTree
from .keys import ALL_ROWS, NO_ROWS, KeyCodec, normalize_bound, prefix_successor
from .lsm import LSMTree

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
KINDS = ("btree", "lsm", "auto")


class RidCodec:
    """Record id <-> 8 bytes whose byte order equals the rid order."""

    def __init__(self, kind: str):
        if kind not in ("tuple", "int"):
            raise IndexOperationError(f"unknown rid kind {kind!r}")
        self.kind = kind

    @staticmethod
    def kind_for_layout(layout_name: str) -> str:
        return "tuple" if layout_name == "nsm" else "int"

    def to_bytes(self, rid: Any) -> bytes:
        if self.kind == "tuple":
            page, slot = rid
            return struct.pack(">II", page, slot)
        return struct.pack(">Q", rid)

    def from_bytes(self, b: bytes) -> Any:
        if self.kind == "tuple":
            return struct.unpack(">II", b)
        return struct.unpack(">Q", b)[0]


@dataclass
class WorkloadProfile:
    read_ratio: float = 0.5          # share of operations that are reads (the rest are writes)
    range_ratio: float = 0.2         # share of the reads that are range scans
    expected_rows: int = 100_000

    def validate(self) -> "WorkloadProfile":
        if not (0.0 <= self.read_ratio <= 1.0 and 0.0 <= self.range_ratio <= 1.0):
            raise IndexOperationError("read_ratio and range_ratio must be between 0 and 1")
        if self.expected_rows < 0:
            raise IndexOperationError("expected_rows must be >= 0")
        return self

    @property
    def write_ratio(self) -> float:
        return 1.0 - self.read_ratio


@dataclass
class SelectionDecision:
    kind: str
    reason: str
    inputs: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class IndexSelectionPolicy:
    write_threshold: float = 0.6     # LSM needs at least this share of writes ...
    max_range_ratio: float = 0.3     # ... and at most this share of range scans among the reads
    min_rows: int = 1000             # small indexes: the B+ Tree always wins
    calibrated: bool = False         # True once the thresholds come from the index benchmark

    @classmethod
    def from_dict(cls, d: dict) -> "IndexSelectionPolicy":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    @classmethod
    def from_calibration_file(cls, path: str) -> "IndexSelectionPolicy":
        """Thresholds measured by quality/benchmarks/index_structures/run.py
        (analysis/results/index_structures.json)."""
        import json
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        try:
            return cls.from_dict(data["calibration"]["policy"])
        except (KeyError, TypeError):
            raise IndexOperationError(f"{path} holds no calibration (run the index benchmark first)") from None

    def choose(self, profile: WorkloadProfile, unique: bool) -> SelectionDecision:
        profile.validate()
        inputs = {"read_ratio": profile.read_ratio, "range_ratio": profile.range_ratio,
                  "expected_rows": profile.expected_rows, "unique": unique,
                  "write_threshold": self.write_threshold, "max_range_ratio": self.max_range_ratio,
                  "min_rows": self.min_rows, "calibrated": self.calibrated}
        if unique:
            return SelectionDecision("btree", "unique indexes need a read before every write, "
                                              "which removes the LSM Tree's write advantage", inputs)
        if profile.expected_rows < self.min_rows:
            return SelectionDecision("btree", f"only {profile.expected_rows} rows expected: "
                                              "the B+ Tree is as fast to write and faster to read", inputs)
        if profile.write_ratio >= self.write_threshold and profile.range_ratio <= self.max_range_ratio:
            return SelectionDecision("lsm", f"write-heavy workload ({profile.write_ratio:.0%} writes) "
                                            f"with few range scans ({profile.range_ratio:.0%} of reads)", inputs)
        why = ("read-heavy or mixed workload" if profile.write_ratio < self.write_threshold
               else f"range scans make up {profile.range_ratio:.0%} of the reads")
        return SelectionDecision("btree", why + ": the B+ Tree gives the best reads", inputs)


@dataclass
class IndexDef:
    name: str
    table: str
    columns: List[str]
    kind: str                        # "btree" | "lsm"
    unique: bool
    rid_kind: str                    # "tuple" | "int"
    meta_page: Optional[int] = None  # B+ Tree meta page
    options: dict = field(default_factory=dict)       # LSM options
    decision: dict = field(default_factory=dict)
    versioned: bool = False          # entries of all row versions; uniqueness is checked by the table

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "IndexDef":
        return cls(**d)


class ManagedIndex:
    """One index of one table."""

    latch = nullcontext()                    # held around each use of the structure; see IndexManager.latch

    def __init__(self, defn: IndexDef, index: Index, codec: KeyCodec, rids: RidCodec):
        self.defn, self.index, self.codec, self.rids = defn, index, codec, rids

    @property
    def name(self) -> str:
        return self.defn.name

    @property
    def columns(self) -> List[str]:
        return self.defn.columns

    @property
    def kind(self) -> str:
        return self.defn.kind

    @property
    def unique(self) -> bool:
        return self.defn.unique

    def key_for_row(self, row: Sequence) -> Optional[bytes]:
        return self.codec.key_for_row(row)

    def key_for_values(self, values: Sequence[Any]) -> Optional[bytes]:
        """The key of a row with these values in the index columns (None: no row can have them)."""
        return self._prefix(values)

    def key_resource(self, key: bytes) -> tuple:
        """What a transaction locks to keep this key as it is."""
        return ("key", self.name, key)

    def rid_bytes(self, rid: Any) -> bytes:
        return self.rids.to_bytes(rid)

    # ---- predicates -> key ranges -------------------------------------------------------
    def _prefix(self, equals: Sequence[Any]) -> Optional[bytes]:
        if len(equals) > len(self.codec):
            raise IndexOperationError("more equality values than index columns")
        prefix = b""
        for i, v in enumerate(equals):
            nb = normalize_bound(self.codec.columns[i], "=", v)
            if nb == NO_ROWS:
                return None
            prefix += self.codec.encode_component(i, nb[1])
        return prefix

    def bounds(self, equals: Sequence[Any] = (), conditions: Sequence[Tuple[str, Any]] = ()
               ) -> Optional[Tuple[Optional[bytes], Optional[bytes]]]:
        """Half-open key range [low, high) holding exactly the keys that satisfy the predicates.

        `equals` fixes the leading columns; `conditions` are (op, literal) comparisons
        (=, <, <=, >, >=) on the next column.  None means that no row can match.
        """
        prefix = self._prefix(equals)
        if prefix is None:
            return None
        low: Optional[bytes] = prefix
        high: Optional[bytes] = prefix_successor(prefix) if prefix else None
        if conditions:
            i = len(equals)
            if i >= len(self.codec):
                raise IndexOperationError("conditions need a column after the equality prefix")
            col = self.codec.columns[i]
            for op, lit in conditions:
                nb = normalize_bound(col, op, lit)
                if nb == NO_ROWS:
                    return None
                if nb == ALL_ROWS:
                    continue
                op2, v = nb
                key = prefix + self.codec.encode_component(i, v)
                lo = hi = None
                if op2 == "=":
                    lo, hi = key, prefix_successor(key)
                elif op2 == ">":
                    lo = prefix_successor(key)
                    if lo is None:
                        return None
                elif op2 == ">=":
                    lo = key
                elif op2 == "<":
                    hi = key
                else:                                          # "<="
                    hi = prefix_successor(key)
                if lo is not None and (low is None or lo > low):
                    low = lo
                if hi is not None and (high is None or hi < high):
                    high = hi
        if low is not None and high is not None and low >= high:
            return None
        return low, high

    def rids_for(self, equals: Sequence[Any] = (), conditions: Sequence[Tuple[str, Any]] = (),
                 reverse: bool = False) -> List[Any]:
        """Rids of the rows satisfying the predicates, in key order (descending if `reverse`)."""
        if not conditions and len(equals) == len(self.codec) and not reverse:
            prefix = self._prefix(equals)
            if prefix is None:
                return []
            with self.latch:
                return [self.rids.from_bytes(r) for r in self.index.search(prefix)]
        b = self.bounds(equals, conditions)
        if b is None:
            return []
        with self.latch:
            return [self.rids.from_bytes(r) for _, r in self.index.range(b[0], b[1], True, False, reverse)]

    def estimate(self, equals: Sequence[Any] = (), conditions: Sequence[Tuple[str, Any]] = ()) -> int:
        b = self.bounds(equals, conditions)
        if b is None:
            return 0
        with self.latch:
            return self.index.estimate_range(b[0], b[1], True, False)

    def describe(self) -> dict:
        return {"name": self.name, "table": self.defn.table, "columns": list(self.columns),
                "kind": self.kind, "unique": self.unique, "decision": self.defn.decision,
                "statistics": self.index.statistics(), "counters": self.index.stats.snapshot()}


class IndexManager:
    def __init__(self, pool: BufferPool, directory: str, fsync: bool = False,
                 policy: Optional[IndexSelectionPolicy] = None):
        self.pool = pool
        self.directory = str(directory)
        self.fsync = fsync
        self.policy = policy or IndexSelectionPolicy()
        self.latch = nullcontext()                         # set by a transaction-enabled database
        self._by_name: Dict[str, ManagedIndex] = {}
        self._by_table: Dict[str, List[ManagedIndex]] = {}
        # called as on_change("set", name) / on_change("drop", name) whenever a definition changes,
        # so the owner (Database) can persist it in the catalog
        self.on_change: Optional[Callable[[str, str], None]] = None

    def _changed(self, what: str, name: str) -> None:
        if self.on_change is not None:
            self.on_change(what, name)

    # ---- registry ------------------------------------------------------------------------------
    def get(self, name: str) -> ManagedIndex:
        try:
            return self._by_name[name]
        except KeyError:
            raise CatalogError(f"no such index {name!r}") from None

    def for_table(self, table: str) -> List[ManagedIndex]:
        return self._by_table.get(table, [])

    def names(self) -> List[str]:
        return sorted(self._by_name)

    def definitions(self) -> Dict[str, dict]:
        return {n: m.defn.to_dict() for n, m in self._by_name.items()}

    def _register(self, m: ManagedIndex) -> None:
        m.latch = self.latch
        self._by_name[m.name] = m
        self._by_table.setdefault(m.defn.table, []).append(m)

    def _unregister(self, m: ManagedIndex) -> None:
        self._by_name.pop(m.name, None)
        lst = self._by_table.get(m.defn.table, [])
        if m in lst:
            lst.remove(m)
        if not lst:
            self._by_table.pop(m.defn.table, None)

    # ---- structures --------------------------------------------------------------------------------
    def _lsm_dir(self, name: str) -> str:
        return os.path.join(self.directory, name)

    def _new_structure(self, defn: IndexDef) -> Index:
        if defn.kind == "btree":
            tree = BPlusTree.create(self.pool, defn.unique and not defn.versioned, defn.name)
            defn.meta_page = tree.meta_page_id
            return tree
        return LSMTree(self._lsm_dir(defn.name), fsync=self.fsync, name=defn.name, **defn.options)

    def _open_structure(self, defn: IndexDef) -> Index:
        if defn.kind == "btree":
            return BPlusTree.open(self.pool, defn.meta_page, defn.name)
        if not os.path.exists(os.path.join(self._lsm_dir(defn.name), "MANIFEST")):
            raise CorruptDatabaseError(f"LSM index {defn.name!r} has no files")
        return LSMTree(self._lsm_dir(defn.name), fsync=self.fsync, name=defn.name, **defn.options)

    @staticmethod
    def _populate(m: ManagedIndex, table) -> None:
        entries: List[Entry] = []
        live = set()                                   # a versioned table may repeat a key in old versions only
        for rid, row in (table.scan_versions() if table.versioned else table.scan()):
            k = m.codec.key_for_row(row)
            if k is not None:
                entries.append((k, m.rid_bytes(rid)))
                if m.unique and table.versioned and table.is_live(rid):
                    if k in live:
                        raise DuplicateKeyError(f"duplicate key in unique index {m.name!r}")
                    live.add(k)
        entries.sort()
        m.index.bulk_load(entries)

    def _make(self, defn: IndexDef, table, structure: Index) -> ManagedIndex:
        codec = KeyCodec(table.schema, defn.columns, self.pool.page_size)
        return ManagedIndex(defn, structure, codec, RidCodec(defn.rid_kind))

    # ---- lifecycle -----------------------------------------------------------------------------------
    def create(self, table_name: str, table, columns: Sequence[str], name: Optional[str] = None,
               kind: str = "auto", unique: bool = False, workload: Optional[WorkloadProfile] = None,
               **options) -> ManagedIndex:
        """Create an index on `table` (the raw layout) and fill it from the existing rows."""
        columns = list(columns)
        if kind not in KINDS:
            raise IndexOperationError(f"kind must be one of {KINDS}")
        name = name or "idx_" + table_name + "_" + "_".join(columns)
        if not _NAME_RE.match(name):
            raise IndexOperationError(f"invalid index name {name!r}")
        if name in self._by_name:
            raise CatalogError(f"index {name!r} already exists")
        codec = KeyCodec(table.schema, columns, self.pool.page_size)
        decision = self.policy.choose((workload or WorkloadProfile()), unique)
        if kind == "auto":
            kind = decision.kind
        else:
            decision = SelectionDecision(kind, "chosen by the user", decision.inputs)
        if kind == "lsm" and unique:
            raise IndexOperationError("a unique index must be a B+ Tree")
        defn = IndexDef(name, table_name, columns, kind, unique,
                        RidCodec.kind_for_layout(table.layout_name), options=dict(options),
                        decision=decision.to_dict(), versioned=table.versioned)
        structure = self._new_structure(defn)
        m = ManagedIndex(defn, structure, codec, RidCodec(defn.rid_kind))
        try:
            self._populate(m, table)
        except BaseException:
            structure.drop()
            raise
        self._register(m)
        self._changed("set", m.name)
        return m

    def open(self, defn: IndexDef, table, rebuild: bool = False, release: bool = True) -> ManagedIndex:
        """Attach a persisted index to its table; rebuild it from the rows if asked to or if it cannot be read.
        `release=False` leaves the pages of the old structure alone: after a crash of a transactional
        database they may be stale and point at pages that now belong to a recovered table."""
        if not rebuild:
            try:
                m = self._make(defn, table, self._open_structure(defn))
                self._register(m)
                return m
            except Exception:                                   # unreadable index: rebuild below
                pass
        return self._rebuilt(defn, table, release)

    def _rebuilt(self, defn: IndexDef, table, release: bool) -> ManagedIndex:
        try:                                                    # release the old structure if it still can be
            if release:
                self._open_structure(defn).drop()
        except Exception:
            pass
        if defn.kind == "lsm":
            import shutil
            shutil.rmtree(self._lsm_dir(defn.name), ignore_errors=True)
        structure = self._new_structure(defn)
        m = self._make(defn, table, structure)
        try:
            self._populate(m, table)
        except BaseException:
            structure.drop()
            raise
        self._register(m)
        self._changed("set", m.name)
        return m

    def rebuild(self, m: ManagedIndex, table) -> ManagedIndex:
        """Rebuild an index from its table (after `sort_by`, or when it may be out of date)."""
        self._unregister(m)
        try:
            m.index.drop()
        except Exception:
            pass
        if m.kind == "lsm":
            import shutil
            shutil.rmtree(self._lsm_dir(m.name), ignore_errors=True)
        structure = self._new_structure(m.defn)
        m.index = structure
        try:
            self._populate(m, table)
        except BaseException:
            structure.drop()
            raise
        self._register(m)
        self._changed("set", m.name)
        return m

    def drop(self, name: str) -> None:
        m = self.get(name)
        m.index.drop()
        self._unregister(m)
        self._changed("drop", name)

    def drop_table(self, table: str) -> List[str]:
        names = [m.name for m in list(self.for_table(table))]
        for n in names:
            self.drop(n)
        return names

    def flush_all(self) -> None:
        for m in self._by_name.values():
            m.index.flush()

    def close_all(self) -> None:
        for m in self._by_name.values():
            m.index.close()

    def stats(self) -> dict:
        return {n: {"kind": m.kind, "size_bytes": m.index.size_bytes(), "entries": m.index.entry_count,
                    "counters": m.index.stats.snapshot()} for n, m in self._by_name.items()}
