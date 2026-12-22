"""High-level facade: open a database file, create tables with a chosen storage
model, and control the buffer pool / replacement policy."""
from __future__ import annotations

from pathlib import Path
import os
from typing import Dict, List, Optional, Sequence, Union

from ..buffer.buffer_pool import BufferPool
from ..buffer.policies import available_policies
from ..catalog.schema import Schema
from ..catalog.store import CatalogStore
from ..catalog.types import Column
from ..config import Config
from ..errors import CatalogError
from ..errors import TransactionError
from ..recovery.wal import WAL
from ..recovery.aries import ARIES
from ..recovery.checkpoint import Checkpoint
from ..recovery.failpoints import fire
from ..index.index_manager import IndexManager
from ..query.engine import QueryEngine
from ..storage.disk_manager import DiskManager
from ..storage.layouts import StorageLayout, get_layout
from ..storage.page import INVALID_PAGE_ID
from ..transaction.transaction import Transaction
from ..transaction.transaction_manager import TransactionManager
from .constraint_table import ConstraintTable
from .transaction_guard_table import TransactionGuardTable
from .versioned_table import VersionedTable
from ..index.indexed_table import IndexedTable


class Database:
    def __init__(self, path: str, config: Optional[Config] = None):
        self.config = (config or Config()).validate()
        c = self.config
        wal_path = os.fspath(path) + ".wal"
        self.wal = WAL(wal_path) if c.transactions else None
        self.disk = DiskManager(
            path,
            c.page_size,
            fsync=c.fsync,
            wal=self.wal,
        )
        self.pool = BufferPool(
            self.disk,
            c.buffer_frames,
            c.replacement_policy,
            wal=self.wal,
            **c.policy_options,
        )
        self.last_recovery = {
            "records_scanned": 0,
            "redone": 0,
            "undone": 0,
            "duration": 0.0,
        }
        if c.transactions:
            checkpoint = Checkpoint(path, self.wal)
            recovery = ARIES(
                self.wal,
                self.disk,
                self.pool,
                checkpoint=checkpoint,
            )
            stats = recovery.recover()
            self.last_recovery = {
                "records_scanned": stats.records_scanned,
                "redone": stats.redone,
                "undone": stats.undone,
                "duration": stats.duration,
            }
        lsm_root = str(Path(self.disk.path).with_suffix(".lsm"))
        self.indexes = IndexManager(self.pool, lsm_root_dir=lsm_root)
        self.transaction_manager = (
            TransactionManager(self.wal) if c.transactions else None
        )
        self.lock_manager = (
            self.transaction_manager.lock_manager
            if self.transaction_manager is not None
            else None
        )
        self.query = QueryEngine(
            {},
            self.indexes,
            transaction_manager=self.transaction_manager,
        )
        from ..query.orm import ORM
        self.orm = ORM(self)
        if self.disk.root_page_id == INVALID_PAGE_ID:
            self.disk.set_root_page(CatalogStore.init_root(self.pool))
        self._catalog = CatalogStore(self.pool, self.disk.root_page_id)
        self._meta: dict = self._catalog.load()
        self._meta.setdefault("indexes", {})
        self._open: Dict[str, StorageLayout] = {}
        self._closed = False
        self._rebuild_indexes_after_recovery()
        self._rebuild_indexes_after_recovery()

    open = classmethod(lambda cls, path, config=None: cls(path, config))

    def _rebuild_indexes_after_recovery(self) -> None:
        if not self.config.transactions or not self.last_recovery["records_scanned"]:
            return
        for table_name, info in self._meta["tables"].items():
            if not info.get("versioned", False):
                continue
            table = self.table(table_name)
            table.recompute_header()
            specs = self._meta["indexes"].get(table_name, {})
            for column, spec in specs.items():
                self.indexes.create_index(
                    table,
                    column,
                    index_name=spec.get("name"),
                    index_type=spec.get("index_type", "btree"),
                    unique=spec.get("unique", False),
                    populate=True,
                )

    def _current_transaction(self) -> Optional[Transaction]:
        if self.transaction_manager is None:
            return None
        return self.transaction_manager.current

    def _require_no_active_transaction(self) -> None:
        if self._current_transaction() is not None:
            raise TransactionError("DDL is not allowed inside an explicit transaction")

    def begin(self, isolation: str = "read committed") -> Transaction:
        if self.transaction_manager is None:
            raise TransactionError("transactions are disabled")
        return self.transaction_manager.begin(isolation)

    def commit(self, txn: Transaction) -> None:
        if self.transaction_manager is None:
            raise TransactionError("transactions are disabled")
        self.transaction_manager.commit(txn)

    def abort(self, txn: Transaction) -> None:
        if self.transaction_manager is None:
            raise TransactionError("transactions are disabled")
        self.transaction_manager.abort(txn)

    def transaction(self, isolation: str = "read committed"):
        from contextlib import contextmanager

        @contextmanager
        def _transaction():
            txn = self.begin(isolation)
            try:
                yield txn
            except BaseException:
                if txn.state.value == "ACTIVE":
                    self.abort(txn)
                raise
            else:
                self.commit(txn)

        return _transaction()

    # ---- DDL ---------------------------------------------------------------------
    def create_table(self, name: str, schema: Union[Schema, Sequence[Column]],
                     layout: Optional[str] = None) -> StorageLayout:
        self._require_no_active_transaction()
        if name in self._meta["tables"]:
            raise CatalogError(f"table {name!r} already exists")
        schema = schema if isinstance(schema, Schema) else Schema(schema)
        schema.name = name
        layout = (layout or self.config.default_layout).lower()
        object_columns = any(
            getattr(column, "object_column", False)
            for column in schema
        )
        versioned = (
            self.config.transactions
            and layout == "nsm"
            and not object_columns
        )
        if versioned:
            table = VersionedTable.create(
                self.pool,
                schema,
                self.transaction_manager,
            )
            table = ConstraintTable(table, self.indexes, tables=self._open)
            table = IndexedTable(table, self.indexes)
        else:
            table = get_layout(layout).create(self.pool, schema)
            if self.config.transactions:
                table = TransactionGuardTable(table, self.transaction_manager)
        self._meta["tables"][name] = {"layout": layout, "header_page": table.header_page_id,
                                      "schema": schema.to_dict(),
                                      "versioned": versioned}
        self._catalog.save(self._meta)
        if self.config.transactions:
            self.pool.flush_all()
            self.disk.sync(force_fsync=True)
        self._open[name] = table
        self.indexes.register_table(table)
        self.query.register_table(table)
        return table

    def table(self, name: str) -> StorageLayout:
        if name in self._open:
            return self._open[name]
        try:
            info = self._meta["tables"][name]
        except KeyError:
            raise CatalogError(f"no such table {name!r}") from None
        schema = Schema.from_dict(info["schema"])
        schema.name = name
        if info.get("versioned", False):
            t = VersionedTable.open(
                self.pool,
                schema,
                info["header_page"],
                self.transaction_manager,
            )
            t = ConstraintTable(t, self.indexes, tables=self._open)
            t = IndexedTable(t, self.indexes)
        else:
            t = get_layout(info["layout"]).open(self.pool, schema, info["header_page"])
            if self.config.transactions:
                t = TransactionGuardTable(t, self.transaction_manager)
        self._open[name] = t
        self.indexes.register_table(t)
        self.query.register_table(t)
        return t

    def drop_table(self, name: str) -> None:
        self._require_no_active_transaction()
        t = self.table(name)
        t.drop()
        del self._meta["tables"][name]
        self._open.pop(name, None)
        self.query.tables.pop(name, None)
        self._catalog.save(self._meta)

    def create_index(self, table_name: str, column_name: str, **options):
        """Create an index on an open table through the shared M1/M2 manager."""
        self._require_no_active_transaction()
        table = self.table(table_name)
        index = self.indexes.create_index(table, column_name, **options)
        self._meta.setdefault("indexes", {}).setdefault(table_name, {})[
            column_name
        ] = {
            "name": index.name,
            "index_type": index.index_type,
            "unique": index.unique,
        }
        self._catalog.save(self._meta)
        return index

    def execute(
        self,
        sql: str,
        force_full_scan: bool = False,
        txn: Optional[Transaction] = None,
    ):
        """Execute SQL-like statements through the shared M1 storage tables."""
        cleaned = sql.strip().rstrip(";").strip()
        head = cleaned.split(None, 1)[0].upper() if cleaned else ""
        active = txn or self._current_transaction()
        modifying = sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        own = active is None and modifying
        if own:
            table_name = None
            import re
            match = re.match(
                r"^(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"
                r"([A-Za-z_][A-Za-z0-9_]*)",
                sql,
                flags=re.IGNORECASE,
            )
            if match:
                table_name = match.group(1)
            table = self._open.get(table_name) if table_name else None
            if table is not None and not getattr(table, "versioned", False):
                own = False
        if own:
            active = self.begin()
        statement_snapshot = False
        if active is not None and active.isolation == "read committed":
            active.snapshot_ts = self.transaction_manager.current_timestamp()
            statement_snapshot = True
        try:
            result = self.query.execute(
                sql,
                force_full_scan=force_full_scan,
                txn=active,
            )
            if own:
                self.commit(active)
            return result
        except BaseException:
            if (
                head != "BEGIN"
                and active is not None
                and active.state.value == "ACTIVE"
            ):
                self.abort(active)
            raise
        finally:
            if statement_snapshot:
                active.snapshot_ts = 0

    def tables(self) -> List[str]:
        return sorted(self._meta["tables"])

    def layout_of(self, name: str) -> str:
        return self._meta["tables"][name]["layout"]

    # ---- buffer pool control -------------------------------------------------------
    def set_replacement_policy(self, name: str, **options) -> None:
        self.pool.set_policy(name, **options)

    @staticmethod
    def replacement_policies() -> List[str]:
        return available_policies()

    def stats(self) -> dict:
        return {"pool": self.pool.stats.snapshot(), "disk": self.disk.stats.snapshot(),
                "policy": self.pool.policy_name, "frames": self.pool.num_frames,
                "pages": self.disk.page_count}

    def reset_stats(self) -> None:
        self.pool.stats.reset()
        self.disk.stats.reset()

    # ---- lifecycle ------------------------------------------------------------------
    def checkpoint(self) -> None:
        fire("checkpoint-before-wal")
        for t in self._open.values():
            t.flush_meta()
        if self.transaction_manager is not None:
            transaction_table = {
                txn.id: {
                    "state": txn.state.value,
                    "last_lsn": txn.last_lsn,
                }
                for txn in self.transaction_manager.active_transactions.values()
            }
            dirty_page_table = {
                page_id: frame.rec_lsn
                for page_id, frame in (
                    (pid, self.pool._frames[self.pool._page_table.get(pid)])
                    for pid in self.pool.resident_pages()
                    if self.pool._page_table.get(pid) is not None
                )
                if frame.dirty and frame.rec_lsn
            }
            Checkpoint(self.disk.path, self.wal).write(
                transaction_table,
                dirty_page_table,
            )
        fire("checkpoint-after-wal")
        self.indexes.flush_all()
        self.pool.checkpoint()

    def close(self) -> None:
        if self._closed:
            return
        active = self._current_transaction()
        if active is not None:
            self.abort(active)
        self.checkpoint()
        self.indexes.close_all()
        self.disk.close()
        if self.wal is not None:
            self.wal.close()
        self._closed = True

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
