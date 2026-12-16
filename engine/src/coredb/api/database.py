"""High-level facade: open a database file, create tables with a chosen storage
model, create indexes, and control the buffer pool / replacement policy."""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Union

from ..buffer.buffer_pool import BufferPool
from ..buffer.policies import available_policies
from ..catalog.schema import Schema
from ..catalog.store import CatalogStore
from ..catalog.types import Column
from ..config import Config
from ..errors import CatalogError, SchemaError
from ..index.indexed_table import IndexedTable
from ..index.manager import IndexDef, IndexManager, IndexSelectionPolicy, WorkloadProfile
from ..objects.store import ObjectStore
from ..security.hooks import EncryptionHook
from ..storage.disk_manager import DiskManager
from ..storage.layouts import StorageLayout, get_layout
from ..storage.page import INVALID_PAGE_ID
from .object_table import ObjectTable


class Database:
    def __init__(self, path: str, config: Optional[Config] = None,
                 encryption: Optional[EncryptionHook] = None,
                 index_policy: Optional[IndexSelectionPolicy] = None):
        """`encryption` is the hook that protects the contents of stored objects (the key is never
        written to the database); it is only needed to read or write object contents.
        `index_policy` replaces the default thresholds used by `create_index(kind="auto")`, for example
        `IndexSelectionPolicy.from_calibration_file("analysis/results/index_structures.json")`."""
        self.config = (config or Config()).validate()
        c = self.config
        self.disk = DiskManager(path, c.page_size, fsync=c.fsync)
        self.pool = BufferPool(self.disk, c.buffer_frames, c.replacement_policy, **c.policy_options)
        if self.disk.root_page_id == INVALID_PAGE_ID:
            self.disk.set_root_page(CatalogStore.init_root(self.pool))
        self._catalog = CatalogStore(self.pool, self.disk.root_page_id)
        self._meta: dict = self._catalog.load()
        self._meta.setdefault("indexes", {})
        self._open: Dict[str, StorageLayout] = {}
        self._closed = False
        self._unclean_marked = False
        self._hook = encryption
        self._objects: Optional[ObjectStore] = None
        # index files live next to the database file; the LSM directory is created only when needed
        self.indexes = IndexManager(self.pool, path + ".idx", fsync=c.fsync, policy=index_policy)
        self.indexes.on_change = self._index_changed
        self._recover()

    open = classmethod(lambda cls, path, config=None, encryption=None, index_policy=None:
                      cls(path, config, encryption, index_policy))

    # ---- recovery after an unclean shutdown -----------------------------------------------------
    # While a database that has indexes or an object store is open, the catalog says clean=False (flushed
    # to disk right away); a clean close sets it to True.  If the flag is False when a file is opened the
    # previous session did not close properly: every index is rebuilt from its table, and the object
    # reference counts are recomputed from the tables (objects nobody references are freed, which also
    # reclaims the pages an interrupted `put` left behind).  Pages leaked by an interrupted index
    # operation are not reclaimed: M1 has no page garbage collection.
    def _recover(self) -> None:
        was_clean = self._meta.get("clean", True)
        has_objects = "objects" in self._meta
        if not self._meta["indexes"] and not has_objects:
            return
        self._recovering = not was_clean
        self._mark_unclean()
        names = {d["table"] for d in self._meta["indexes"].values()}
        names |= {n for n, t in self._meta["tables"].items() if t.get("object_columns")}
        for tname in sorted(names):
            self.table(tname)                      # attaches (or rebuilds) the table's indexes
        if self._recovering and has_objects:
            self.recount_objects()
        self._recovering = False

    def _mark_unclean(self) -> None:
        if self._unclean_marked:
            return
        self._meta["clean"] = False
        self._catalog.save(self._meta)
        self.pool.checkpoint()                     # the flag must be on disk before any index page is
        self._unclean_marked = True

    def _index_changed(self, what: str, name: str) -> None:
        if what == "drop":
            self._meta["indexes"].pop(name, None)
        else:
            self._meta["indexes"][name] = self.indexes.get(name).defn.to_dict()
        self._catalog.save(self._meta)

    def _attach_indexes(self, name: str, raw: StorageLayout) -> None:
        for iname, d in sorted(self._meta["indexes"].items()):
            if d["table"] == name and iname not in self.indexes._by_name:
                self.indexes.open(IndexDef.from_dict(d), raw, rebuild=getattr(self, "_recovering", False))

    # ---- DDL ---------------------------------------------------------------------
    def create_table(self, name: str, schema: Union[Schema, Sequence[Column]],
                     layout: Optional[str] = None,
                     object_columns: Optional[Sequence[str]] = None) -> StorageLayout:
        """Create a table.  `object_columns` names VARCHAR / TEXT columns that hold object references
        (see `Database.objects`); the engine keeps the reference counts of those objects correct."""
        if name in self._meta["tables"]:
            raise CatalogError(f"table {name!r} already exists")
        schema = schema if isinstance(schema, Schema) else Schema(schema)
        obj_cols = list(object_columns or [])
        for c in obj_cols:
            if schema.column(c).type.value not in ("VARCHAR", "TEXT"):
                raise SchemaError(f"object column {c!r} must be VARCHAR or TEXT")
        if len(set(obj_cols)) != len(obj_cols):
            raise SchemaError("duplicate object column")
        layout = (layout or self.config.default_layout).lower()
        raw = get_layout(layout).create(self.pool, schema)
        entry = {"layout": layout, "header_page": raw.header_page_id, "schema": schema.to_dict()}
        if obj_cols:
            entry["object_columns"] = obj_cols
        self._meta["tables"][name] = entry
        self._catalog.save(self._meta)
        table = self._wrap(name, raw)
        self._open[name] = table
        return table

    def _wrap(self, name: str, raw: StorageLayout) -> StorageLayout:
        table: StorageLayout = IndexedTable(raw, name, self.indexes)
        cols = self._meta["tables"][name].get("object_columns")
        if cols:
            table = ObjectTable(table, name, cols, lambda: self.objects)
        return table

    def table(self, name: str) -> StorageLayout:
        if name in self._open:
            return self._open[name]
        try:
            info = self._meta["tables"][name]
        except KeyError:
            raise CatalogError(f"no such table {name!r}") from None
        schema = Schema.from_dict(info["schema"])
        raw = get_layout(info["layout"]).open(self.pool, schema, info["header_page"])
        self._attach_indexes(name, raw)
        table = self._wrap(name, raw)
        self._open[name] = table
        return table

    def drop_table(self, name: str) -> None:
        t = self.table(name)
        t.drop()                                   # drops the table's indexes first, then its pages
        del self._meta["tables"][name]
        self._open.pop(name, None)
        self._catalog.save(self._meta)

    def tables(self) -> List[str]:
        return sorted(self._meta["tables"])

    def layout_of(self, name: str) -> str:
        return self._meta["tables"][name]["layout"]

    # ---- indexes -------------------------------------------------------------------
    def create_index(self, table: str, columns: Union[str, Sequence[str]], name: Optional[str] = None,
                     kind: str = "auto", unique: bool = False,
                     workload: Optional[WorkloadProfile] = None, **options) -> str:
        """Create an index (kind "btree", "lsm" or "auto" = chosen from `workload`) and return its name.

        `unique` indexes are always B+ Trees.  `options` are LSM options (memtable_bytes,
        compaction_threshold, size_ratio, auto_compact, sparse_interval).
        """
        cols = [columns] if isinstance(columns, str) else list(columns)
        t = self.table(table)
        self._mark_unclean()
        m = self.indexes.create(table, t.inner, cols, name, kind, unique, workload, **options)
        return m.name

    def drop_index(self, name: str) -> None:
        self.indexes.drop(name)

    def index_info(self, table: Optional[str] = None) -> List[dict]:
        return [m.describe() for n, m in sorted(self.indexes._by_name.items())
                if table is None or m.defn.table == table]

    # ---- objects ---------------------------------------------------------------------
    @property
    def objects(self) -> ObjectStore:
        """The object store (created on first use).  Opening an encrypted store with a wrong key raises
        `DecryptionError`; without a key the store is locked: contents cannot be read or written, but
        references, deletion and garbage collection still work."""
        if self._objects is None:
            state = self._meta.get("objects")
            store = ObjectStore(self.pool, self._hook, state)
            self._mark_unclean()
            if state is None:
                self._meta["objects"] = store.state()
                self._catalog.save(self._meta)
            self._objects = store
        return self._objects

    def object_columns(self, table: str) -> List[str]:
        return list(self._meta["tables"][table].get("object_columns", []))

    def recount_objects(self) -> dict:
        """Recompute every object's reference count from the tables and free the objects nobody references."""
        counts: Dict[str, int] = {}
        for name in sorted(self._meta["tables"]):
            if self.object_columns(name):
                for ref in self.table(name).references():
                    counts[ref] = counts.get(ref, 0) + 1
        return self.objects.recount(counts)

    # ---- buffer pool control -------------------------------------------------------
    def set_replacement_policy(self, name: str, **options) -> None:
        self.pool.set_policy(name, **options)

    @staticmethod
    def replacement_policies() -> List[str]:
        return available_policies()

    def stats(self) -> dict:
        return {"pool": self.pool.stats.snapshot(), "disk": self.disk.stats.snapshot(),
                "policy": self.pool.policy_name, "frames": self.pool.num_frames,
                "pages": self.disk.page_count, "indexes": self.indexes.stats(),
                "objects": dict(self._objects.counters) if self._objects else None}

    def reset_stats(self) -> None:
        self.pool.stats.reset()
        self.disk.stats.reset()
        for m in self.indexes._by_name.values():
            m.index.stats.reset()

    # ---- lifecycle -------------------------------------------------------------------
    def checkpoint(self) -> None:
        for t in self._open.values():
            t.flush_meta()
        self.indexes.flush_all()
        self.pool.checkpoint()

    def close(self) -> None:
        if self._closed:
            return
        for t in self._open.values():
            t.flush_meta()
        self.indexes.close_all()
        if self._unclean_marked:
            self._meta["clean"] = True
            self._catalog.save(self._meta)
        self.pool.checkpoint()
        self.disk.close()
        self._closed = True

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
