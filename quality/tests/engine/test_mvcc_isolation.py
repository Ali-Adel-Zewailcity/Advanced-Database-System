from threading import Event, Lock, Thread

import pytest

from coredb import Column, Config, Database
from coredb.errors import (
    DuplicateKeyError,
    RecordNotFoundError,
    SerializationError,
    TransactionError,
)


@pytest.fixture
def db(dbfile):
    database = Database(dbfile, Config(transactions=True, buffer_frames=8))
    yield database
    database.close()


def test_own_writes_uncommitted_invisible_and_abort(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    writer = db.begin()
    rid = table.insert((1, 10), txn=writer)
    assert table.get(rid, txn=writer) == (1, 10)

    reader = db.begin()
    with pytest.raises(RecordNotFoundError):
        table.get(rid, txn=reader)
    db.abort(writer)
    with pytest.raises(RecordNotFoundError):
        table.get(rid, txn=reader)
    db.commit(reader)


def test_commit_visibility_read_committed_and_repeatable_read(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    writer = db.begin()
    rid = table.insert((1, 10), txn=writer)

    rc = db.begin("read committed")
    with pytest.raises(RecordNotFoundError):
        table.get(rid, txn=rc)
    db.commit(writer)
    assert table.get(rid, txn=rc) == (1, 10)
    db.commit(rc)

    rr_writer = db.begin()
    rr_rid = table.insert((2, 20), txn=rr_writer)
    rr = db.begin("repeatable read")
    db.commit(rr_writer)
    with pytest.raises(RecordNotFoundError):
        table.get(rr_rid, txn=rr)
    db.commit(rr)


def test_repeatable_read_conflict_is_serialization_error(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    rid = table.insert((1, 10))
    reader = db.begin("repeatable read")
    writer = db.begin()
    table.update(rid, (1, 20), txn=writer)
    db.commit(writer)
    with pytest.raises(SerializationError):
        table.update(rid, (1, 30), txn=reader)


def test_serializable_reads_take_s_and_write_upgrades_to_x(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    rid = table.insert((1, 10))
    txn = db.begin("serializable")
    assert table.get(rid, txn=txn) == (1, 10)
    assert txn.held_locks[("table", "t")] == "S"
    table.update(rid, (1, 20), txn=txn)
    assert txn.held_locks[("table", "t")] == "X"
    db.abort(txn)


def test_database_execute_autocommit_and_failure_abort(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    db.execute("INSERT INTO t VALUES (1, 10)")
    assert [row for _, row in table.scan()] == [(1, 10)]

    txn = db.begin()
    with pytest.raises(Exception):
        db.execute("INSERT INTO t VALUES (2, 'bad')", txn=txn)
    assert txn.state.value == "ABORTED"


def test_concurrent_decrements_reevaluate_latest(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("quantity", "INTEGER")],
    )
    table.insert((1, 100))
    ready = Event()
    go = Event()
    errors = []
    ready_count = 0
    ready_lock = Lock()

    def decrement():
        txn = db.begin()
        nonlocal ready_count
        with ready_lock:
            ready_count += 1
            if ready_count == 2:
                ready.set()
        go.wait(1)
        try:
            db.execute(
                "UPDATE t SET quantity = quantity - 10 WHERE id = 1",
                txn=txn,
            )
            db.commit(txn)
        except Exception as exc:
            errors.append(exc)

    first = Thread(target=decrement)
    second = Thread(target=decrement)
    first.start()
    second.start()
    assert ready.wait(1)
    go.set()
    first.join(1)
    second.join(1)

    assert errors == []
    assert [row for _, row in table.scan()] == [(1, 80)]


def test_duplicate_primary_key_concurrent_insert(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    db.create_index("t", "id", unique=True)
    ready = Event()
    go = Event()
    results = []
    ready_count = 0
    ready_lock = Lock()

    def insert():
        txn = db.begin()
        nonlocal ready_count
        with ready_lock:
            ready_count += 1
            if ready_count == 2:
                ready.set()
        go.wait(1)
        try:
            table.insert((1, 10), txn=txn)
            db.commit(txn)
            results.append("committed")
        except DuplicateKeyError:
            results.append("duplicate")

    first = Thread(target=insert)
    second = Thread(target=insert)
    first.start()
    second.start()
    assert ready.wait(1)
    go.set()
    first.join(1)
    second.join(1)

    assert sorted(results) == ["committed", "duplicate"]
    assert [row for _, row in table.scan()] == [(1, 10)]


def test_index_lookup_filters_uncommitted_and_aborted_versions(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    db.create_index("t", "id", unique=True)
    txn = db.begin()
    rid = table.insert((1, 10), txn=txn)
    assert table.lookup("id", 1, txn=txn) == [(rid, (1, 10))]
    db.abort(txn)
    assert table.lookup("id", 1) == []


def test_read_committed_and_repeatable_read_anomaly_expectations(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    rid = table.insert((1, 10))

    rc = db.begin("read committed")
    assert table.get(rid, txn=rc) == (1, 10)
    writer = db.begin()
    new_rid = table.update(rid, (1, 20), txn=writer)
    db.commit(writer)
    assert table.get(new_rid, txn=rc) == (1, 20)
    db.commit(rc)

    rr = db.begin("repeatable read")
    assert table.get(new_rid, txn=rr) == (1, 20)
    writer = db.begin()
    newer_rid = table.update(new_rid, (1, 30), txn=writer)
    db.commit(writer)
    assert table.get(new_rid, txn=rr) == (1, 20)
    with pytest.raises(RecordNotFoundError):
        table.get(newer_rid, txn=rr)
    db.commit(rr)

    rc = db.begin("read committed")
    assert len(list(table.scan(txn=rc))) == 1
    writer = db.begin()
    table.insert((2, 40), txn=writer)
    db.commit(writer)
    assert len(list(table.scan(txn=rc))) == 2
    db.commit(rc)

    rr = db.begin("repeatable read")
    assert len(list(table.scan(txn=rr))) == 2
    writer = db.begin()
    table.insert((3, 50), txn=writer)
    db.commit(writer)
    assert len(list(table.scan(txn=rr))) == 2
    db.commit(rr)


def test_serializable_read_blocks_a_concurrent_writer(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    rid = table.insert((1, 10))
    reader = db.begin("serializable")
    assert table.get(rid, txn=reader) == (1, 10)
    writer_done = Event()

    def writer():
        txn = db.begin()
        table.update(rid, (1, 20), txn=txn)
        db.commit(txn)
        writer_done.set()

    thread = Thread(target=writer)
    thread.start()
    with db.lock_manager._condition:
        assert db.lock_manager._condition.wait_for(
            lambda: any(
                txn_id > reader.id
                for txn_id in db.lock_manager.waiting_transactions(
                    ("table", "t")
                )
            ),
            timeout=1,
        )
    assert not writer_done.wait(0.01)
    db.commit(reader)
    assert writer_done.wait(1)
    thread.join(1)
    assert [row for _, row in table.scan()] == [(1, 20)]


def test_write_skew_expectations(db):
    table = db.create_table(
        "t",
        [Column("id", "INTEGER", nullable=False), Column("v", "INTEGER")],
    )
    rid1 = table.insert((1, 0))
    rid2 = table.insert((2, 0))

    rc1 = db.begin("read committed")
    rc2 = db.begin("read committed")
    assert list(table.scan(txn=rc1)) == [(rid1, (1, 0)), (rid2, (2, 0))]
    assert list(table.scan(txn=rc2)) == [(rid1, (1, 0)), (rid2, (2, 0))]
    table.update(rid1, (1, 1), txn=rc1)
    table.update(rid2, (2, 1), txn=rc2)
    db.commit(rc1)
    db.commit(rc2)
    assert [row for _, row in table.scan()] == [(1, 1), (2, 1)]

    rr1 = db.begin("repeatable read")
    rr2 = db.begin("repeatable read")
    assert len(list(table.scan(txn=rr1))) == 2
    assert len(list(table.scan(txn=rr2))) == 2
    table.update(rid1, (1, 2), txn=rr1)
    table.update(rid2, (2, 2), txn=rr2)
    db.commit(rr1)
    db.commit(rr2)
    assert [row for _, row in table.scan()] == [(1, 2), (2, 2)]

    serial = db.begin("serializable")
    assert len(list(table.scan(txn=serial))) == 2
    table.update(rid1, (1, 3), txn=serial)
    db.commit(serial)
    serial = db.begin("serializable")
    assert len(list(table.scan(txn=serial))) == 2
    table.update(rid2, (2, 3), txn=serial)
    db.commit(serial)
    assert [row for _, row in table.scan()] == [(1, 3), (2, 3)]


def test_object_column_table_is_not_versioned_and_rejects_explicit_write(db):
    table = db.create_table(
        "objects",
        [Column("id", "INTEGER"), Column("image", "VARCHAR", object_column=True)],
    )
    assert table.versioned is False
    first, second = db.objects.put(b"one"), db.objects.put(b"two")
    table.insert((1, first))
    txn = db.begin()
    with pytest.raises(TransactionError):
        table.insert((2, second))
    db.abort(txn)
    assert table.count() == 1


def test_dsm_table_rejects_explicit_write(db):
    table = db.create_table(
        "dsm",
        [Column("id", "INTEGER")],
        layout="dsm",
    )
    assert table.versioned is False
    txn = db.begin()
    with pytest.raises(TransactionError):
        table.insert((1,))
    db.abort(txn)


def test_transactions_false_creates_no_wal(tmp_path):
    path = tmp_path / "legacy.db"
    database = Database(path, Config(transactions=False))
    table = database.create_table("t", [Column("id", "INTEGER")])
    table.insert((1,))
    database.close()
    assert not (tmp_path / "legacy.db.wal").exists()


def test_pre_m4_database_opens_with_transactions_enabled(tmp_path):
    path = tmp_path / "legacy.db"
    database = Database(path, Config(transactions=False))
    table = database.create_table("t", [Column("id", "INTEGER")])
    table.insert((1,))
    database.close()

    database = Database(path, Config(transactions=True))
    table = database.table("t")
    assert table.get((2, 0)) == (1,)
    assert table.versioned is False
    database.close()
