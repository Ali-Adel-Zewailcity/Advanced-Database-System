from threading import Event, Thread

import pytest

from coredb.errors import LockTimeoutError
from coredb.transaction import LockManager, Transaction


def txn(txn_id, start_ts):
    return Transaction(txn_id, "read committed", start_ts)


def test_s_s_compatibility_ix_ix_compatibility_and_x_conflict():
    manager = LockManager()
    t1, t2 = txn(1, 1), txn(2, 2)
    resource = ("row", "t", (1, 0))

    manager.acquire(t1, resource, "S")
    manager.acquire(t2, resource, "S")
    assert manager.held_locks(t1)[resource] == "S"
    assert manager.held_locks(t2)[resource] == "S"

    table = ("table", "t")
    manager.acquire(t1, table, "IX")
    manager.acquire(t2, table, "IX")
    assert manager.held_locks(t1)[table] == "IX"
    assert manager.held_locks(t2)[table] == "IX"

    timeout = Event()

    def request_x():
        try:
            manager.acquire(t1, resource, "X", timeout=0.05)
        except LockTimeoutError:
            timeout.set()

    thread = Thread(target=request_x)
    thread.start()
    thread.join(1)
    assert timeout.is_set()
    manager.release_all(t1)
    manager.release_all(t2)


def test_fifo_queue_and_upgrade():
    manager = LockManager()
    t1, t2, t3 = txn(1, 1), txn(2, 2), txn(3, 3)
    resource = ("row", "t", (1, 0))
    manager.acquire(t1, resource, "X")

    t2_waiting = Event()
    t2_granted = Event()
    t3_waiting = Event()
    t3_granted = Event()

    def request_s(transaction, waiting, granted):
        waiting.set()
        manager.acquire(transaction, resource, "S")
        granted.set()

    thread2 = Thread(target=request_s, args=(t2, t2_waiting, t2_granted))
    thread3 = Thread(target=request_s, args=(t3, t3_waiting, t3_granted))
    thread2.start()
    assert t2_waiting.wait(1)
    with manager._condition:
        manager._condition.wait_for(lambda: 2 in manager.waiting_transactions(resource))
    thread3.start()
    assert t3_waiting.wait(1)
    with manager._condition:
        manager._condition.wait_for(lambda: 3 in manager.waiting_transactions(resource))

    manager.release(t1, resource)
    assert t2_granted.wait(1)
    assert t3_granted.wait(1)
    thread2.join(1)
    thread3.join(1)
    assert manager.waiting_transactions(resource) == []

    manager.release_all(t2)
    manager.release_all(t3)

    upgrade = Event()
    manager.acquire(t1, resource, "S")
    manager.acquire(t2, resource, "S")

    def upgrade_x():
        manager.acquire(t1, resource, "X")
        upgrade.set()

    thread = Thread(target=upgrade_x)
    thread.start()
    with manager._condition:
        manager._condition.wait_for(lambda: 1 in manager.waiting_transactions(resource))
    manager.release(t2, resource)
    assert upgrade.wait(1)
    thread.join(1)
    assert manager.held_locks(t1)[resource] == "X"
