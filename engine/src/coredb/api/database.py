"""High-level facade: open a database file, create tables with a chosen storage
model, create indexes, and control the buffer pool / replacement policy."""
from __future__ import annotations

from dataclasses import replace
import hashlib
from typing import Dict, List, Optional, Sequence, Union

from ..buffer.buffer_pool import BufferPool
from ..buffer.policies import available_policies
from ..catalog.schema import Schema
from ..catalog.constraints import ForeignKey
from ..catalog.store import CatalogStore
from ..catalog.types import Column
from ..config import Config
from ..errors import CatalogError, ConstraintError, MutationRecoveryError, SchemaError
from ..index.indexed_table import IndexedTable
from ..index.manager import IndexDef, IndexManager, IndexSelectionPolicy, WorkloadProfile
from ..index.keys import KeyCodec
from ..objects.store import ObjectStore
from ..security.hooks import EncryptionHook
from ..storage.disk_manager import DiskManager
from ..storage.layouts import StorageLayout, get_layout
from ..storage.page import INVALID_PAGE_ID
from .object_table import ObjectTable
from .constraint_table import ConstraintTable


class _Store:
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
    # operation are not reclaimed because page garbage collection is unavailable.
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
                     object_columns: Optional[Sequence[str]] = None,
                     primary_key: Optional[Sequence[str]] = None,
                     foreign_keys: Optional[Sequence[ForeignKey]] = None) -> StorageLayout:
        """Create a table.  `object_columns` names VARCHAR / TEXT columns that hold object references
        (see `Database.objects`); the engine keeps the reference counts of those objects correct."""
        if name in self._meta["tables"]:
            raise CatalogError(f"table {name!r} already exists")
        schema = schema if isinstance(schema, Schema) else Schema(schema)
        primary = (primary_key,) if isinstance(primary_key, str) else tuple(primary_key or ())
        foreign = tuple(foreign_keys or ())
        self._validate_keys(name, schema, primary, foreign)
        if primary:
            schema = Schema(replace(c, nullable=False) if c.name in primary else c for c in schema)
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
        try:
            if primary:
                self.add_primary_key(name, primary)
            if foreign:
                entry["foreign_keys"] = [fk.to_dict() for fk in foreign]
                self._catalog.save(self._meta)
        except BaseException:
            self.drop_table(name)
            raise
        return table

    def _wrap(self, name: str, raw: StorageLayout) -> StorageLayout:
        table: StorageLayout = IndexedTable(raw, name, self.indexes)
        cols = self._meta["tables"][name].get("object_columns")
        if cols:
            table = ObjectTable(table, name, cols, lambda: self.objects)
        return ConstraintTable(table, name, self)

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
        if any(child != name for child, _ in self._referencing(name)):
            raise ConstraintError(f"table {name!r} is referenced by a foreign key")
        t.drop()                                   # drops the table's indexes first, then its pages
        del self._meta["tables"][name]
        self._open.pop(name, None)
        self._catalog.save(self._meta)

    def tables(self) -> List[str]:
        return sorted(self._meta["tables"])

    def layout_of(self, name: str) -> str:
        return self._meta["tables"][name]["layout"]

    def constraints(self, table: str) -> tuple[tuple[str, ...], tuple[ForeignKey, ...]]:
        """Return the persisted primary key and foreign-key definitions."""
        entry = self._meta["tables"].get(table)
        if entry is None:
            raise CatalogError(f"no such table {table!r}")
        return tuple(entry.get("primary_key", ())), tuple(
            ForeignKey.from_dict(fk) for fk in entry.get("foreign_keys", ()))

    def _primary_index(self, table: str):
        return self.indexes.get(self._meta["tables"][table]["primary_index"])

    def _referencing(self, table: str):
        for name in self.tables():
            for fk in self.constraints(name)[1]:
                if fk.table == table:
                    yield name, fk

    def _validate_keys(self, name, schema, primary, foreign):
        if len(set(primary)) != len(primary):
            raise ConstraintError("duplicate primary-key column")
        for col in primary:
            schema.index(col)
        for fk in foreign:
            if not fk.columns or len(set(fk.columns)) != len(fk.columns) or len(fk.columns) != len(fk.references):
                raise ConstraintError("foreign key must have matching, distinct columns")
            if fk.table == name:
                parent_schema, parent_key = schema, primary
            else:
                parent_schema, parent_key = self.table(fk.table).schema, self.constraints(fk.table)[0]
            if tuple(fk.references) != tuple(parent_key) or not parent_key:
                raise ConstraintError("foreign key must reference the complete primary key")
            for child, parent in zip(fk.columns, fk.references):
                if schema.column(child).type != parent_schema.column(parent).type:
                    raise ConstraintError("foreign-key column types must match")

    def add_primary_key(self, table: str, columns: Sequence[str]) -> None:
        t = self.table(table)
        primary, foreign = self.constraints(table)
        columns = (columns,) if isinstance(columns, str) else tuple(columns)
        if primary or not columns:
            raise ConstraintError("table already has a primary key or no columns were given")
        self._validate_keys(table, t.schema, columns, foreign)
        for _, values in t.scan(columns):
            if any(v is None or v != v for v in values):
                raise ConstraintError("primary key cannot contain NULL or NaN")
        index_name = "_pk_" + hashlib.sha256(table.encode("utf-8")).hexdigest()[:32]
        self.create_index(table, columns, name=index_name, kind="btree", unique=True)
        entry = self._meta["tables"][table]
        entry["primary_key"], entry["primary_index"] = list(columns), index_name
        self._catalog.save(self._meta)

    def drop_primary_key(self, table: str) -> None:
        primary, _ = self.constraints(table)
        if not primary:
            raise ConstraintError("table has no primary key")
        if list(self._referencing(table)):
            raise ConstraintError("primary key is referenced by a foreign key")
        entry = self._meta["tables"][table]
        self.indexes.drop(entry["primary_index"])
        entry.pop("primary_key")
        entry.pop("primary_index")
        self._catalog.save(self._meta)

    def add_foreign_key(self, table: str, foreign_key: ForeignKey) -> None:
        t = self.table(table)
        primary, foreign = self.constraints(table)
        if foreign_key in foreign:
            raise ConstraintError("foreign key already exists")
        self._validate_keys(table, t.schema, primary, (foreign_key,))
        index = self._primary_index(foreign_key.table)
        for _, values in t.scan(foreign_key.columns):
            if all(v is not None for v in values) and not index.rids_for(values):
                raise ConstraintError("existing row violates foreign key")
        self._meta["tables"][table]["foreign_keys"] = [fk.to_dict() for fk in (*foreign, foreign_key)]
        self._catalog.save(self._meta)

    def drop_foreign_key(self, table: str, columns: Sequence[str]) -> None:
        _, foreign = self.constraints(table)
        columns = (columns,) if isinstance(columns, str) else tuple(columns)
        matches = [fk for fk in foreign if fk.columns == columns]
        if len(matches) != 1:
            raise ConstraintError("foreign-key column list must identify exactly one constraint")
        self._meta["tables"][table]["foreign_keys"] = [fk.to_dict() for fk in foreign if fk != matches[0]]
        self._catalog.save(self._meta)

    def truncate_table(self, name: str) -> int:
        """Delete all rows, preserving the schema, indexes and object semantics."""
        return self.table(name).truncate()

    def alter_table(self, name: str, *, add: Optional[Column] = None, drop: Optional[str] = None) -> None:
        """Add a nullable column or drop an unreferenced column, keeping indexes and references."""
        if (add is None) == (drop is None):
            raise SchemaError("specify exactly one column to add or drop")
        t = self.table(name)
        entry = self._meta["tables"][name]
        primary, foreign = self.constraints(name)
        old = t.inner
        if add is not None:
            if not add.nullable and t.count():
                raise SchemaError("cannot add a NOT NULL column to a nonempty table")
            schema = Schema((*t.schema.columns, add))
            transform = lambda row: (*row, None)
        else:
            pos = t.schema.index(drop)
            if (drop in primary or any(drop in fk.columns for fk in foreign)
                    or drop in self.object_columns(name)
                    or any(drop in m.columns for m in self.indexes.for_table(name))):
                raise ConstraintError("cannot drop a column used by an index, key or object declaration")
            schema = Schema(c for c in t.schema if c.name != drop)
            transform = lambda row: row[:pos] + row[pos + 1:]
        new = get_layout(t.layout_name).create(self.pool, schema)
        try:
            for _, row in old.scan():
                new.insert(transform(row))
            new.flush_meta()
        except BaseException:
            new.drop()
            raise
        indexes = list(self.indexes.for_table(name))
        try:
            for index in indexes:
                index.codec = KeyCodec(schema, index.columns, self.pool.page_size)
                self.indexes.rebuild(index, new)
        except BaseException as original:
            try:
                for index in indexes:
                    index.codec = KeyCodec(old.schema, index.columns, self.pool.page_size)
                    if index.name in self.indexes.names():
                        self.indexes.rebuild(index, old)
                    else:
                        # A failed rebuild may already have freed its B+ metadata
                        # page. Never reopen that stale page id during recovery.
                        if index.kind == "btree":
                            index.defn.meta_page = None
                        self.indexes.open(index.defn, old, rebuild=True)
            except BaseException as recovery:
                raise MutationRecoveryError("ALTER index rebuild and recovery failed", committed=None) from recovery
            new.drop()
            raise original
        adapter = t.wrapped
        indexed = adapter.wrapped if isinstance(adapter, ObjectTable) else adapter
        indexed.inner, indexed.schema, indexed.header_page_id = new, schema, new.header_page_id
        if isinstance(adapter, ObjectTable):
            adapter.schema, adapter.header_page_id = schema, new.header_page_id
            adapter._pos = [schema.index(c) for c in adapter.columns]
        entry["schema"], entry["header_page"] = schema.to_dict(), new.header_page_id
        self._catalog.save(self._meta)
        old.drop()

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
        if any(t.get("primary_index") == name for t in self._meta["tables"].values()):
            raise ConstraintError("drop the primary-key constraint before dropping its index")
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

    # ---- queries --------------------------------------------------------------------
    def execute(self, statement, params=None, *, options=None):
        """Execute one SQL statement or a query AST with safely bound parameters."""
        from ..errors import ParameterError
        from ..query.parser import parse
        from ..query.statements import execute_statement

        if isinstance(statement, str):
            statement = parse(statement, params)
        elif params is not None:
            raise ParameterError("parameters can only be supplied to SQL text")
        return execute_statement(self, statement, options)

    def explain(self, statement, params=None, *, options=None, analyze=False):
        """Return the physical plan for a SELECT, optionally with measured execution."""
        from ..errors import ParameterError, QueryError
        from ..query.ast import Query
        from ..query.executor import QueryExecutor
        from ..query.parser import parse

        if isinstance(statement, str):
            statement = parse(statement, params)
        elif params is not None:
            raise ParameterError("parameters can only be supplied to SQL text")
        if not isinstance(statement, Query):
            raise QueryError("EXPLAIN requires a SELECT query")
        executor = QueryExecutor(self, options)
        return executor.execute(statement).plan if analyze else executor.explain(statement)

    def model(self, table: str, alias: Optional[str] = None):
        """Return a database-bound ORM model for an existing table."""
        from ..query.orm import Model
        return Model(self, table, alias)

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


class _TableHandle:
    """Resolve retained table handles against the calling session's version."""

    def __init__(self, manager, name):
        self.manager, self.name = manager, name

    def __getattr__(self, attr):
        write = attr in {"insert", "insert_many", "update", "update_column", "delete",
                         "truncate", "sort_by", "drop"}
        return getattr(self.manager.view(write).table(self.name), attr)


class Database:
    """Share one handle among threads. A session is local to its thread."""

    def __init__(self, path, config=None, encryption=None, index_policy=None):
        from ..transaction.manager import TransactionManager

        def open_store(filename):
            return _Store(str(filename), config, encryption, index_policy)

        self.transaction_manager = TransactionManager(path, open_store)
        self._handles = {}

    open = classmethod(lambda cls, path, config=None, encryption=None, index_policy=None:
                       cls(path, config, encryption, index_policy))
    replacement_policies = staticmethod(available_policies)

    def __getattr__(self, name):
        write = name in {"create_index", "drop_index", "drop_table", "alter_table", "truncate_table",
                         "add_primary_key", "drop_primary_key", "add_foreign_key", "drop_foreign_key",
                         "objects", "recount_objects"}
        return getattr(self.transaction_manager.view(write), name)

    def table(self, name):
        self.transaction_manager.view().table(name)
        return self._handles.setdefault(name, _TableHandle(self.transaction_manager, name))

    def create_table(self, name, schema, layout=None, object_columns=None, primary_key=None, foreign_keys=None):
        self.transaction_manager.view(True).create_table(
            name, schema, layout, object_columns, primary_key, foreign_keys)
        return self.table(name)

    model = _Store.model

    def begin(self, isolation="read committed"):
        return self.transaction_manager.begin(isolation)

    def commit(self, txn=None):
        self.transaction_manager.commit(txn or self.transaction_manager.current)

    def abort(self, txn=None):
        self.transaction_manager.abort(txn or self.transaction_manager.current)

    def transaction(self, isolation="read committed"):
        return self.transaction_manager.transaction(isolation)

    @property
    def last_recovery(self):
        return self.transaction_manager.last_recovery

    def execute(self, statement, params=None, *, options=None):
        from ..errors import ParameterError
        from ..query.ast import Query
        from ..query.parser import parse
        from ..query.plan import QueryResult
        from ..query.statements import execute_statement

        manager = self.transaction_manager
        try:
            if isinstance(statement, str):
                command = statement.strip().removesuffix(";").strip()
                control = {"BEGIN": self.begin, "COMMIT": self.commit, "ROLLBACK": self.abort}
                if command in control and params is None:
                    control[command]()
                    return QueryResult()
                statement = parse(statement, params)
            elif params is not None:
                raise ParameterError("parameters can only be supplied to SQL text")
            write = not isinstance(statement, Query)
            if write:
                if manager.current:
                    return manager.mutate(statement, options)
                with self.transaction():
                    return manager.mutate(statement, options)
            # Never sleep on a database lock while holding the publication latch.
            manager.view(write)
            with manager.gate:
                return execute_statement(manager.view(), statement, options)
        except BaseException:
            if manager.current:
                self.abort()
            raise

    def close(self):
        self.transaction_manager.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
