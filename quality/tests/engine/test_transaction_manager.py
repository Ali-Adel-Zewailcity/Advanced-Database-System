import pytest

from coredb.errors import TransactionStateError
from coredb.recovery.wal import WAL
from coredb.transaction import TransactionManager, TransactionState


def test_begin_commit_and_restart_ids(tmp_path):
    wal_path = tmp_path / "test.db.wal"
    wal = WAL(wal_path)
    manager = TransactionManager(wal)
    first = manager.begin()
    manager.commit(first)
    assert first.state == TransactionState.COMMITTED
    assert first.commit_ts > first.start_ts
    wal.close()

    wal = WAL(wal_path)
    manager = TransactionManager(wal)
    second = manager.begin()
    assert second.id > first.id
    manager.abort(second)
    wal.close()


def test_abort_writes_clrs_and_rejects_invalid_transition(tmp_path):
    wal = WAL(tmp_path / "test.db.wal")
    manager = TransactionManager(wal)
    txn = manager.begin()
    manager.record_write(txn, {
        "type": "INSERT",
        "page_id": 4,
        "slot": 2,
        "before": b"",
        "after": b"row",
    })
    manager.abort(txn)

    assert txn.state == TransactionState.ABORTED
    assert [r.type for r in wal.iterate()] == [
        "BEGIN", "INSERT", "CLR", "ABORT", "END"
    ]
    with pytest.raises(TransactionStateError):
        manager.commit(txn)
    wal.close()
