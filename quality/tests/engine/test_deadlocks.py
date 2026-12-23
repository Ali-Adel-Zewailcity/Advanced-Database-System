from threading import Event, Thread

from coredb.errors import DeadlockError
from coredb.recovery.wal import WAL
from coredb.transaction import LockManager, Transaction, TransactionManager, TransactionState


def txn(txn_id):
    return Transaction(txn_id, "read committed", txn_id)


def test_cycle_victim_survivor_and_clean_graph():
    manager = LockManager()
    t1, t2 = txn(1), txn(2)
    a = ("row", "t", (1, 0))
    b = ("row", "t", (2, 0))
    t1_a = Event()
    t2_b = Event()
    t1_waiting = Event()
    t2_deadlocked = Event()
    t1_proceeded = Event()

    def thread1():
        manager.acquire(t1, a, "X")
        t1_a.set()
        assert t2_b.wait(1)
        manager.acquire(t1, b, "X")
        t1_proceeded.set()

    def thread2():
        assert t1_a.wait(1)
        manager.acquire(t2, b, "X")
        t2_b.set()
        assert t1_waiting.wait(1)
        try:
            manager.acquire(t2, a, "X")
        except DeadlockError:
            t2_deadlocked.set()
            manager.release_all(t2)

    first = Thread(target=thread1)
    second = Thread(target=thread2)
    first.start()
    second.start()

    assert t1_a.wait(1)
    assert t2_b.wait(1)
    with manager._condition:
        manager._condition.wait_for(
            lambda: 1 in manager.waiting_transactions(b)
        )
    t1_waiting.set()
    assert t2_deadlocked.wait(1)
    assert t1_proceeded.wait(1)
    first.join(1)
    second.join(1)

    assert manager.last_victim == 2
    assert manager.last_cycle
    assert manager.wait_for_graph.edges == {}
    assert manager.held_locks(t2) == {}
    assert manager.held_locks(t1)[b] == "X"


def test_transaction_manager_aborts_deadlock_victim(tmp_path):
    wal = WAL(tmp_path / "test.db.wal")
    manager = TransactionManager(wal)
    lock_manager = manager.lock_manager
    t1 = manager.begin()
    t2 = manager.begin()
    a = ("row", "t", (1, 0))
    b = ("row", "t", (2, 0))
    t1_a = Event()
    t2_b = Event()
    t1_waiting = Event()
    t2_deadlocked = Event()
    t1_proceeded = Event()

    def thread1():
        lock_manager.acquire(t1, a, "X")
        t1_a.set()
        assert t2_b.wait(1)
        lock_manager.acquire(t1, b, "X")
        t1_proceeded.set()

    def thread2():
        assert t1_a.wait(1)
        lock_manager.acquire(t2, b, "X")
        t2_b.set()
        assert t1_waiting.wait(1)
        try:
            lock_manager.acquire(t2, a, "X")
        except DeadlockError:
            t2_deadlocked.set()

    first = Thread(target=thread1)
    second = Thread(target=thread2)
    first.start()
    second.start()

    assert t1_a.wait(1)
    assert t2_b.wait(1)
    with lock_manager._condition:
        assert lock_manager._condition.wait_for(
            lambda: 1 in lock_manager.waiting_transactions(b),
            timeout=1,
        ), lock_manager._queues
    t1_waiting.set()

    assert t2_deadlocked.wait(1)
    assert t1_proceeded.wait(1)
    first.join(1)
    second.join(1)

    assert t2.state == TransactionState.ABORTED
    assert t1.state == TransactionState.ACTIVE
    assert lock_manager.wait_for_graph.edges == {}
    manager.commit(t1)
    wal.close()
