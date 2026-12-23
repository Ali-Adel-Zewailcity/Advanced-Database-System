"""Row and snapshot multiversion control over native paged stores."""

import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from ..errors import SerializationError, TransactionError
from .locks import LockManager
from .rows import Edit, History, lookup, point_key
from .recovery import Journal, files


@dataclass
class Generation:
    """All rows in one snapshot share the same creator and visibility interval."""

    creator: int
    born: int
    ended: int | None = None

    def visible(self, timestamp):
        return self.born <= timestamp and (self.ended is None or timestamp < self.ended)


@dataclass
class Transaction:
    transaction_id: int
    isolation: str
    start_ts: int
    snapshot_ts: int
    state: str = "ACTIVE"
    commit_ts: int | None = None
    last_lsn: int = 0
    writing: bool = False
    point_writes: bool = False
    edits: list[Edit] = field(default_factory=list)
    base: Generation | None = None
    version: object = None
    workspace: object = None


class TransactionManager:
    def __init__(self, path, factory):
        self.path = Path(path).absolute()
        self.factory = factory
        self.journal = Journal(self.path)
        self.last_recovery = self.journal.recover()
        self.locks = LockManager()
        self.gate = threading.RLock()
        self.session = threading.local()
        self.live = factory(self.path)
        self.generation = 0
        self.committed = Generation(0, 0)
        self.active = {}
        self.history = History()
        self.closed = False
        self.needs_recovery = False

    @property
    def current(self):
        return getattr(self.session, "txn", None)

    def _ready(self):
        if self.needs_recovery:
            raise TransactionError(
                "recovery interrupted, close all sessions and reopen"
            )
        if self.closed:
            raise TransactionError("closed database")

    def _reopen(self):
        try:
            self.live = self.factory(self.path)
        except BaseException:
            self.needs_recovery = True
            raise

    def _snapshot(self, txn):
        # Copy clean files, including the index manifests, so opening a
        # snapshot never triggers an unclean-shutdown index rebuild.
        txn.workspace = tempfile.TemporaryDirectory(
            dir=self.path.parent, prefix=".coredb-"
        )
        target = Path(txn.workspace.name) / "version"
        self.live.close()
        try:
            for name, source in files(self.path).items():
                dest = Path(str(target) + ".idx") / name if name else target
                dest.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(source, dest)
        finally:
            self._reopen()
        txn.version = self.factory(target)
        txn.base = self.committed
        txn.snapshot_ts = self.generation

    def begin(self, isolation="read committed"):
        level = isolation.lower().replace("_", " ")
        if level not in ("read committed", "repeatable read", "serializable"):
            raise TransactionError("unsupported isolation level")
        with self.gate:
            self._ready()
            if self.current:
                raise TransactionError("nested transaction")
            txn = Transaction(uuid4().int, level, time.time_ns(), self.generation)
            self.active[txn.transaction_id] = self.session.txn = txn
            try:
                if level == "repeatable read":
                    self._snapshot(txn)
                return txn
            except BaseException:
                self.abort(txn)
                raise

    def _check(self, txn):
        if txn is None or txn is not self.current or txn.state != "ACTIVE":
            raise TransactionError("expected this thread's active transaction")

    def lock(self, key, mode="X", timeout=10):
        txn = self.current
        self._check(txn)
        try:
            self.locks.acquire(txn.transaction_id, key, mode, timeout)
        except TransactionError:
            self.abort(txn)
            raise

    def _refresh(self, txn):
        """Merge private row changes into the latest native store under the gate."""
        self._ready()
        if txn.base is self.committed:
            return
        if txn.version is not None:
            txn.version.close()
            txn.workspace.cleanup()
            txn.workspace = txn.version = None
        self._snapshot(txn)
        for edit in txn.edits:
            edit.apply(txn.version)

    def mutate(self, statement, options):
        from ..query.statements import execute_statement

        txn = self.current
        self._check(txn)
        if txn.isolation != "serializable" and (not txn.writing or txn.point_writes):
            # Broad writes go directly to X, avoiding needless IX upgrade cycles.
            # Recheck after waiting in case DDL changed the primary key.
            with self.gate:
                self._ready()
                key = point_key(self.live, statement)
            if key is not None:
                self.lock(("database",), "IX")
                with self.gate:
                    self._ready()
                    key = point_key(self.live, statement)
            if key is not None:
                self.lock(("row", *key))
                with self.gate:
                    self._ready()
                    if txn.isolation == "repeatable read":
                        self.history.validate(key, txn.snapshot_ts)
                    else:
                        self._refresh(txn)
                    txn.writing = txn.point_writes = True
                _, before = lookup(txn.version, key)
                result = execute_statement(txn.version, statement, options)
                if result.rowcount:
                    _, after = lookup(txn.version, key)
                    txn.edits.append(Edit(key, before, after))
                return result
        return execute_statement(self.view(True), statement, options)

    def view(self, write=False):
        txn = self.current
        self._ready()
        if txn is None:
            if write and self.active:
                raise TransactionError("use a transaction for concurrent table writes")
            return self.live
        if write and (not txn.writing or txn.point_writes):
            self.lock(("database",), "X")
            with self.gate:
                if (
                    txn.isolation == "repeatable read"
                    and txn.base is not self.committed
                ):
                    self.abort(txn)
                    raise SerializationError(
                        "snapshot was superseded by another writer"
                    )
                self._refresh(txn)
                txn.writing = True
                txn.point_writes = False
        elif txn.isolation == "serializable":
            self.lock(("database",), "S")
        elif txn.point_writes and txn.isolation == "read committed":
            with self.gate:
                self._refresh(txn)
        if txn.version is None:
            txn.snapshot_ts = self.generation
        return txn.version if txn.version is not None else self.live

    def _release(self, txn):
        try:
            if txn.version:
                txn.version.close()
            if txn.workspace:
                txn.workspace.cleanup()
        finally:
            self.active.pop(txn.transaction_id)
            self.history.collect(
                min(
                    (
                        other.snapshot_ts
                        for other in self.active.values()
                        if other.isolation == "repeatable read"
                    ),
                    default=self.generation,
                )
            )
            self.session.txn = None
            self.locks.release_all(txn.transaction_id)

    def commit(self, txn):
        self._check(txn)
        with self.gate:
            try:
                self._ready()
                if txn.writing:
                    if txn.point_writes:
                        self._refresh(txn)
                    txn.version.close()
                    self.live.close()
                    try:
                        self.journal.publish(
                            txn, Path(txn.version.disk.path), self.live.config.page_size
                        )
                    except BaseException:
                        try:
                            self.last_recovery = self.journal.recover()
                        except BaseException:
                            # Never let another session checkpoint past an incomplete
                            # undo or open tables while physical recovery is pending.
                            self.needs_recovery = True
                            raise
                        raise
                    finally:
                        if txn.state == "COMMITTED":
                            self.generation += 1
                            self.history.publish(txn, self.generation)
                            self.committed.ended = self.generation
                            self.committed = Generation(
                                txn.transaction_id, self.generation
                            )
                            txn.commit_ts = time.time_ns()
                        if not self.needs_recovery:
                            self._reopen()
                txn.state = "COMMITTED"
                txn.commit_ts = time.time_ns()
            except BaseException:
                if txn.state != "COMMITTED":
                    txn.state = "ABORTED"
                raise
            finally:
                self._release(txn)

    def abort(self, txn):
        self._check(txn)
        with self.gate:
            txn.state = "ABORTED"
            try:
                if txn.writing and not self.needs_recovery:
                    # No private blocks have reached the shared database.
                    txn.last_lsn = self.journal.append("ABORT", txn.transaction_id)
                    self.journal._checkpoint(txn.transaction_id)
            finally:
                self._release(txn)

    @contextmanager
    def transaction(self, isolation="read committed"):
        txn = self.begin(isolation)
        try:
            yield txn
            self.commit(txn)
        except BaseException:
            if self.current is txn:
                self.abort(txn)
            raise

    def close(self):
        with self.gate:
            if self.current:
                self.abort(self.current)
            if self.active:
                raise TransactionError("another session is active")
            self.live.close()
            self.closed = True
