"""Database-granularity multiversion control over native paged stores."""

import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ..errors import SerializationError, TransactionError
from .locks import LockManager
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
        self.closed = False

    @property
    def current(self):
        return getattr(self.session, "txn", None)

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
            self.live = self.factory(self.path)
        txn.version = self.factory(target)
        txn.base = self.committed
        txn.snapshot_ts = self.generation

    def begin(self, isolation="read committed"):
        level = isolation.lower().replace("_", " ")
        if level not in ("read committed", "repeatable read", "serializable"):
            raise TransactionError("unsupported isolation level")
        with self.gate:
            if self.closed or self.current:
                raise TransactionError("closed database or nested transaction")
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

    def view(self, write=False):
        txn = self.current
        if self.closed:
            raise TransactionError("closed database")
        if txn is None:
            if write and self.active:
                raise TransactionError("use a transaction for concurrent table writes")
            return self.live
        if write and not txn.writing:
            self.lock(("database",), "X")
            with self.gate:
                if txn.version is None:
                    self._snapshot(txn)
                elif not txn.base.visible(self.generation):
                    self.abort(txn)
                    raise SerializationError(
                        "snapshot was superseded by another writer"
                    )
                txn.writing = True
        elif txn.isolation == "serializable":
            self.lock(("database",), "S")
        if txn.version is None:
            txn.snapshot_ts = self.generation
        if txn.version is not None and (
            txn.writing or txn.base.visible(txn.snapshot_ts)
        ):
            return txn.version
        return self.live

    def _release(self, txn):
        try:
            if txn.version:
                txn.version.close()
            if txn.workspace:
                txn.workspace.cleanup()
        finally:
            self.active.pop(txn.transaction_id)
            self.session.txn = None
            self.locks.release_all(txn.transaction_id)

    def commit(self, txn):
        self._check(txn)
        with self.gate:
            try:
                if txn.writing:
                    txn.version.close()
                    self.live.close()
                    try:
                        self.journal.publish(
                            txn, Path(txn.version.disk.path), self.live.config.page_size
                        )
                    except BaseException:
                        self.last_recovery = self.journal.recover()
                        raise
                    finally:
                        if txn.state == "COMMITTED":
                            self.generation += 1
                            self.committed.ended = self.generation
                            self.committed = Generation(
                                txn.transaction_id, self.generation
                            )
                            txn.commit_ts = time.time_ns()
                        self.live = self.factory(self.path)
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
                if txn.writing:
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
