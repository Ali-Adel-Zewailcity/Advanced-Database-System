from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from coredb import (
    Database,
    DeadlockError,
    QueryOptions,
    SerializationError,
    TransactionError,
    ConstraintError,
    LockTimeoutError,
)


@pytest.fixture
def stock(dbfile):
    with Database(dbfile) as db:
        with db.transaction():
            db.execute("CREATE TABLE stock (id INTEGER PRIMARY KEY, qty INTEGER)")
            db.execute("CREATE INDEX by_qty ON stock (qty) USING lsm")
            db.execute("INSERT INTO stock VALUES (1, 10)")
        yield db


def qty(db):
    return db.execute("SELECT qty FROM stock WHERE id = 1").rows[0][0]


@pytest.mark.parametrize(
    "level,expected", [("repeatable read", 10), ("read committed", 8)]
)
def test_snapshot_and_conflict(stock, level, expected):
    db = stock
    with ThreadPoolExecutor(1) as worker:
        tx = db.begin(level)
        worker.submit(db.execute, "UPDATE stock SET qty = 8").result()
        assert qty(db) == expected
        if expected == 10:
            with pytest.raises(SerializationError):
                db.execute("UPDATE stock SET qty = 7")
            assert tx.state == "ABORTED"
        else:
            db.commit()
        assert qty(db) == 8
        with pytest.raises(TransactionError):
            db.commit(tx)


def test_abort_multi_row_and_index(stock):
    db = stock
    db.execute("BEGIN")
    model = db.model("stock")
    model.update(model.c.id == 1, qty=2)
    assert qty(db) == 2
    with ThreadPoolExecutor(1) as worker:
        assert worker.submit(qty, db).result() == 10
    db.execute("ROLLBACK")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO stock VALUES (2, 2), (1, 1)")
    for indexed in [True, False]:
        assert db.execute(
            "SELECT * FROM stock WHERE qty BETWEEN 1 AND 12",
            options=QueryOptions(use_indexes=indexed),
        ).rows == [(1, 10)]


def test_concurrent_updates(stock):
    start = Barrier(4)

    def decrement(_):
        start.wait(timeout=5)
        stock.execute("UPDATE stock SET qty = qty - 1 WHERE id = 1")

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(decrement, range(4)))
    assert qty(stock) == 6


def test_serializable_upgrade_cycle(stock):
    db = stock
    barrier = Barrier(2)

    def upgrade(_):
        try:
            with db.transaction("serializable") as txn:
                assert qty(db) == 10
                barrier.wait(timeout=5)
                db.execute("UPDATE stock SET qty = 9")
        except DeadlockError:
            assert txn.state == "ABORTED"
        return txn.state

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(upgrade, range(2))) == ["ABORTED", "COMMITTED"]
    locks = db.transaction_manager.locks
    assert len(locks.last_cycle) == 3 and locks.last_cycle[0] == locks.last_cycle[-1]
    assert not locks.graph and not locks.holders and qty(db) == 9


def test_timeout_and_rollback(stock):
    tm = stock.transaction_manager

    def contender():
        with pytest.raises(LockTimeoutError):
            with stock.transaction():
                stock.execute("DELETE FROM stock")
                tm.lock("row", timeout=0.01)

    with stock.transaction(), ThreadPoolExecutor(1) as workers:
        tm.lock("row", "S")
        workers.submit(contender).result()
    assert qty(stock) == 10 and not tm.locks.graph


def test_old_rows_and_index_survive_delete_until_snapshot_ends(stock):
    db = stock
    with db.transaction("repeatable read") as txn, ThreadPoolExecutor(1) as worker:
        worker.submit(db.execute, "DELETE FROM stock").result()
        assert txn.base.ended is not None
        assert db.execute("SELECT id FROM stock WHERE qty = 10").rows == [(1,)]
    assert db.execute("SELECT id FROM stock WHERE qty = 10").rows == []


@pytest.mark.parametrize("point,expected", [("before_commit", 10), ("after_commit", 3)])
def test_journal_error_restores_btree_lsm_and_transaction_state(stock, point, expected):
    def interrupt(phase):
        if phase == point:
            raise InterruptedError

    db = stock
    db.transaction_manager.journal.failpoint = interrupt
    with pytest.raises(InterruptedError):
        with db.transaction() as txn:
            db.execute("UPDATE stock SET qty = 3 WHERE id = 1")
    assert txn.state == ("COMMITTED" if expected == 3 else "ABORTED")
    assert qty(db) == expected
    index = db.indexes.get("by_qty")
    assert len(index.rids_for((expected,))) == 1
    assert not index.rids_for((13 - expected,))


def test_unwrapped_table_write_cannot_clobber_active_writer(stock):
    table = stock.table("stock")
    with stock.transaction(), ThreadPoolExecutor(1) as worker:
        stock.execute("UPDATE stock SET qty = 6")
        with pytest.raises(TransactionError):
            worker.submit(lambda: table.insert((2, 7))).result()
    assert qty(stock) == 6


@pytest.mark.parametrize("level", ["read committed", "repeatable read"])
def test_independent_rows_can_overlap_and_rebase_both_indexes(stock, level):
    db = stock
    db.execute("INSERT INTO stock VALUES (2, 20)")
    with ThreadPoolExecutor(1) as worker, db.transaction(level) as tx:
        db.execute("UPDATE stock SET qty = 11 WHERE id = 1")
        assert tx.point_writes
        worker.submit(db.execute, "UPDATE stock SET qty = 22 WHERE id = 2").result(3)
        assert db.execute("SELECT * FROM stock ORDER BY id").rows == [
            (1, 11),
            (2, 20 if level == "repeatable read" else 22),
        ]
    assert db.execute("SELECT * FROM stock ORDER BY id").rows == [(1, 11), (2, 22)]
    for n in [11, 22]:
        assert len(db.indexes.get("by_qty").rids_for((n,))) == 1
    assert not db.transaction_manager.history.chains


def test_reinsert_same_value_rejects_old_writer_and_keeps_tombstone(stock):
    db = stock
    history = db.transaction_manager.history
    with ThreadPoolExecutor(1) as worker:
        tx = db.begin("repeatable read")
        worker.submit(db.execute, "DELETE FROM stock WHERE id = 1").result(3)
        worker.submit(db.execute, "INSERT INTO stock VALUES (1,10)").result(3)
        old, tombstone, latest = history.chains["stock", 1]
        assert old.visible(tx.snapshot_ts) and old.data == latest.data == (1, 10)
        assert tombstone.data is None and tombstone.ended == latest.born
        assert latest.creator != tombstone.creator
        assert qty(db) == 10
        with pytest.raises(SerializationError):
            db.execute("UPDATE stock SET qty = 15 WHERE id = 1")
    assert tx.state == "ABORTED" and not history.chains


def test_disjoint_inserts_do_not_bypass_unique_index(stock):
    db = stock
    db.create_index("stock", "qty", name="unique_qty", unique=True)
    with ThreadPoolExecutor(1) as worker:
        tx = db.begin()
        db.execute("INSERT INTO stock VALUES (2, 20)")
        worker.submit(db.execute, "INSERT INTO stock VALUES (3, 20)").result(3)
        from coredb.errors import DBError

        with pytest.raises(DBError):
            db.commit()
    assert tx.state == "ABORTED"
    assert db.execute("SELECT * FROM stock ORDER BY id").rows == [(1, 10), (3, 20)]


def test_row_lock_deadlock_rolls_back_victim_and_frees_graph(stock):
    db = stock
    db.execute("INSERT INTO stock VALUES (2,20)")
    barrier = Barrier(2)

    def change(first):
        try:
            with db.transaction() as txn:
                for key in (first, 3 - first):
                    db.execute("UPDATE stock SET qty = qty - 1 WHERE id = ?", [key])
                    if key == first:
                        barrier.wait(timeout=3)
        except DeadlockError:
            assert txn.state == "ABORTED"
        return txn.state

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(change, [1, 2])) == ["ABORTED", "COMMITTED"]
    assert db.execute("SELECT * FROM stock ORDER BY id").rows == [(1, 9), (2, 19)]
    locks = db.transaction_manager.locks
    assert len(locks.last_cycle) == 3 and not locks.holders and not locks.graph


def test_promotion_to_range_replays_prior_edits(stock):
    db = stock
    with ThreadPoolExecutor(1) as worker, db.transaction() as tx:
        db.execute("UPDATE stock SET qty = 3 WHERE id = 1")
        worker.submit(db.execute, "INSERT INTO stock VALUES (2, 20)").result(3)
        db.execute("UPDATE stock SET qty = qty + 1")
        assert not tx.point_writes
    assert db.execute("SELECT * FROM stock ORDER BY id").rows == [(1, 4), (2, 21)]


def test_interrupted_undo_blocks_reads_and_another_writer_checkpoint(stock):
    from threading import Event

    db = stock
    db.execute("INSERT INTO stock VALUES (2,20)")
    path = db.transaction_manager.path
    ready, resume = Event(), Event()

    def unrelated():
        with pytest.raises(TransactionError, match="recovery interrupted"):
            with db.transaction():
                db.execute("UPDATE stock SET qty=22 WHERE id=2")
                ready.set()
                assert resume.wait(5)

    def interrupt(phase):
        if phase in ("before_commit", "during_undo"):
            raise InterruptedError(phase)

    with ThreadPoolExecutor(1) as pool:
        queued = pool.submit(unrelated)
        try:
            assert ready.wait(5)
            db.transaction_manager.journal.failpoint = interrupt
            with pytest.raises(InterruptedError, match="during_undo"):
                db.execute("UPDATE stock SET qty=11 WHERE id=1")
            with pytest.raises(TransactionError, match="recovery interrupted"):
                qty(db)
            with pytest.raises(TransactionError, match="recovery interrupted"):
                db.begin()
        finally:
            resume.set()
        queued.result(5)
    db.close()
    with Database(path) as reopened:
        assert reopened.execute("SELECT * FROM stock ORDER BY id").rows == [
            (1, 10),
            (2, 20),
        ]
        assert len(reopened.indexes.get("by_qty").rids_for((10,))) == 1
        assert reopened.last_recovery["records"] > 0
