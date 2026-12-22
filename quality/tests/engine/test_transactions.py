import threading

import pytest

from coredb import Column, Config, Database
from coredb.errors import (
    SchemaError,
    TransactionError,
    TransactionStateError,
)


@pytest.fixture
def db(dbfile):
    database = Database(dbfile, Config(transactions=True, buffer_frames=8))
    yield database
    database.close()


def test_sql_begin_commit_and_rollback(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    assert db.execute("BEGIN;").plan == "begin"
    db.execute("INSERT INTO t VALUES (1, 10)")
    assert db.execute("COMMIT").plan == "commit"
    assert [row for _, row in table.scan()] == [(1, 10)]

    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (2, 20)")
    db.execute("ROLLBACK")
    assert [row for _, row in table.scan()] == [(1, 10)]


def test_invalid_lifecycle_transitions(db):
    with pytest.raises(TransactionError):
        db.execute("COMMIT")
    with pytest.raises(TransactionError):
        db.execute("ROLLBACK")

    db.execute("BEGIN")
    with pytest.raises(TransactionStateError):
        db.execute("BEGIN")
    db.execute("COMMIT")


def test_explicit_transaction_and_orm(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    txn = db.begin()
    db.orm.execute("INSERT INTO t VALUES (1, 10)", txn=txn)
    assert table.get((2, 0), txn=txn) == (1, 10)
    db.orm.execute("COMMIT", txn=txn)
    assert table.get((2, 0)) == (1, 10)


def test_autocommit_and_ddl_rejection(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    table.insert((1, 10))
    assert table.get((2, 0)) == (1, 10)

    txn = db.begin()
    with pytest.raises(TransactionError):
        db.create_table("other", [Column("id", "INTEGER")])
    db.abort(txn)


def test_failing_statement_aborts_whole_transaction(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (1, 10)")
    with pytest.raises(SchemaError):
        db.execute("INSERT INTO t VALUES (2, 'bad')")
    assert db.transaction_manager.current is None
    assert list(table.scan()) == []


def test_begin_is_not_reserved_for_table_or_column(db):
    table = db.create_table(
        "begin",
        [Column("begin", "INTEGER", nullable=False)],
    )
    table.insert((1,))
    assert db.execute("SELECT begin FROM begin").rows == [(1,)]


def test_index_and_sequential_scan_match_visible_rows(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    db.create_index("t", "id", unique=True)
    rid1 = table.insert((1, 10))
    rid2 = table.insert((2, 20))
    txn = db.begin()
    table.delete(rid2, txn=txn)
    db.commit(txn)

    indexed = db.execute("SELECT id, v FROM t WHERE id = 1")
    sequential = db.execute(
        "SELECT id, v FROM t WHERE id = 1",
        force_full_scan=True,
    )
    assert indexed.rows == sequential.rows == [(1, 10)]


def test_session_transaction_is_per_thread(db):
    db.execute("BEGIN")
    main_txn = db.transaction_manager.current
    seen = []

    def worker():
        db.execute("BEGIN")
        seen.append(db.transaction_manager.current.id)
        db.execute("COMMIT")

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(1)

    assert seen == [main_txn.id + 1]
    assert db.transaction_manager.current is main_txn
    db.execute("ROLLBACK")
