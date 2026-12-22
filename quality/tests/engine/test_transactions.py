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
