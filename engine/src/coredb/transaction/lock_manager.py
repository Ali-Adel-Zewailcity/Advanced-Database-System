"""S/X/IX lock manager with FIFO waiting and deadlock detection."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from threading import Condition, RLock
from typing import Callable, Deque, Dict, Optional, Set, Tuple

from ..errors import DeadlockError, LockTimeoutError, TransactionError
from .transaction import Transaction
from .wait_for_graph import WaitForGraph

Resource = Tuple


@dataclass
class _Request:
    txn_id: int
    mode: str
    txn: Transaction | int
    granted: bool = False


class LockManager:
    _MODES = {"S", "X", "IX"}

    def __init__(
        self,
        timeout: Optional[float] = None,
        deadlock_callback: Optional[Callable[[int], None]] = None,
    ) -> None:
        self.timeout = timeout
        self._deadlock_callback = deadlock_callback
        self._condition = Condition(RLock())
        self._granted: Dict[Resource, Dict[int, str]] = {}
        self._queues: Dict[Resource, Deque[_Request]] = {}
        self._held: Dict[int, Dict[Resource, str]] = {}
        self._deadlocked: Set[int] = set()
        self._deadlock_errors: Set[int] = set()
        self._callback_victims: Set[int] = set()
        self.wait_for_graph = WaitForGraph()

    def set_deadlock_callback(self, callback: Optional[Callable[[int], None]]) -> None:
        with self._condition:
            self._deadlock_callback = callback

    @staticmethod
    def _compatible(left: str, right: str) -> bool:
        if left == right and left in ("S", "IX"):
            return True
        return False

    @classmethod
    def _can_grant_mode(cls, current: str, requested: str) -> bool:
        if current == "X":
            return True
        if current == "S" and requested == "S":
            return True
        if current == "IX" and requested == "IX":
            return True
        return False

    def _txn_id(self, txn: Transaction | int) -> int:
        if isinstance(txn, Transaction):
            return txn.id
        if isinstance(txn, int):
            return txn
        raise TypeError("txn must be a Transaction or integer id")

    def _grant(
        self,
        txn: Transaction | int,
        resource: Resource,
        mode: str,
    ) -> None:
        txn_id = self._txn_id(txn)
        self._granted.setdefault(resource, {})[txn_id] = mode
        self._held.setdefault(txn_id, {})[resource] = mode
        if isinstance(txn, Transaction):
            txn.held_locks[resource] = mode

    def _can_grant(self, txn_id: int, resource: Resource, mode: str) -> bool:
        queue = self._queues.get(resource)
        upgrade = txn_id in self._granted.get(resource, {})    # a holder may not wait behind newcomers
        if queue and queue[0].txn_id != txn_id and not upgrade:
            return False
        for holder, held_mode in self._granted.get(resource, {}).items():
            if holder != txn_id and not self._compatible(held_mode, mode):
                return False
        return True

    def _remove_request(self, txn_id: int, resource: Resource, request: _Request) -> None:
        queue = self._queues.get(resource)
        if queue is None:
            return
        try:
            queue.remove(request)
        except ValueError:
            return
        if not queue:
            self._queues.pop(resource, None)

    def _refresh_edges(self) -> None:
        """Point every waiter at the transactions it really waits for: incompatible holders and the
        requests ahead of it (which change whenever a lock is granted or released)."""
        for resource, queue in self._queues.items():
            holders = self._granted.get(resource, {})
            ahead: list[int] = []
            for request in queue:
                self.wait_for_graph.set_waits(request.txn_id, {
                    holder for holder, mode in holders.items()
                    if holder != request.txn_id and not self._compatible(mode, request.mode)
                } | set(ahead))
                ahead.append(request.txn_id)

    def _wake_granted_waiters(self) -> None:
        for resource, queue in list(self._queues.items()):
            while queue:
                request = queue[0]
                if not self._can_grant(request.txn_id, resource, request.mode):
                    break
                queue.popleft()
                request.granted = True
                self._grant(request.txn, resource, request.mode)
                self.wait_for_graph.remove_waiter(request.txn_id)
            if not queue:
                self._queues.pop(resource, None)
        self._refresh_edges()
        self._condition.notify_all()

    def acquire(
        self,
        txn: Transaction | int,
        resource: Resource,
        mode: str,
        timeout: Optional[float] = None,
    ) -> bool:
        txn_id = self._txn_id(txn)
        mode = mode.upper()
        if mode not in self._MODES:
            raise TransactionError(f"unknown lock mode {mode!r}")
        effective_timeout = self.timeout if timeout is None else timeout
        deadline = None if effective_timeout is None else time.monotonic() + effective_timeout
        callback_victim: Optional[int] = None
        with self._condition:
            held_mode = self._held.get(txn_id, {}).get(resource)
            if held_mode and self._can_grant_mode(held_mode, mode):
                return True
            if held_mode and not (
                held_mode in ("S", "IX") and mode == "X"
            ):
                raise TransactionError(
                    f"unsupported lock upgrade from {held_mode} to {mode}"
                )

            if self._can_grant(txn_id, resource, mode):
                self._grant(txn, resource, mode)
                return True

            request = _Request(txn_id, mode, txn)
            queue = self._queues.setdefault(resource, deque())
            if held_mode:
                queue.appendleft(request)                      # upgrades go first
            else:
                queue.append(request)
            self._refresh_edges()
            self._condition.notify_all()

            cycle = self.wait_for_graph.detect_cycle()
            if cycle:
                victim = max(cycle[:-1])
                self._deadlocked.add(victim)
                self._deadlock_errors.add(victim)
                self.wait_for_graph.record_cycle(cycle)
                self._condition.notify_all()
                if victim not in self._callback_victims:
                    self._callback_victims.add(victim)
                    callback_victim = victim

        if callback_victim is not None and self._deadlock_callback is not None:
            self._deadlock_callback(callback_victim)

        with self._condition:
            while not request.granted:
                if txn_id in self._deadlock_errors:
                    self._remove_request(txn_id, resource, request)
                    self.wait_for_graph.remove_waiter(txn_id)
                    self._wake_granted_waiters()
                    self._deadlock_errors.discard(txn_id)
                    raise DeadlockError(
                        f"transaction {txn_id} was selected as a deadlock victim"
                    )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._remove_request(txn_id, resource, request)
                        self.wait_for_graph.remove_waiter(txn_id)
                        self._wake_granted_waiters()
                        raise LockTimeoutError(
                            f"lock request timed out for transaction {txn_id}"
                        )
                    self._condition.wait(remaining)
                else:
                    self._condition.wait()

        return True

    def release(self, txn: Transaction | int, resource: Resource) -> None:
        txn_id = self._txn_id(txn)
        with self._condition:
            holders = self._granted.get(resource)
            if holders is not None:
                holders.pop(txn_id, None)
                if not holders:
                    self._granted.pop(resource, None)
            held = self._held.get(txn_id)
            if held is not None:
                held.pop(resource, None)
                if not held:
                    self._held.pop(txn_id, None)
                    self._deadlocked.discard(txn_id)
            if isinstance(txn, Transaction):
                txn.held_locks.pop(resource, None)
            self._wake_granted_waiters()

    def release_all(self, txn: Transaction | int) -> None:
        txn_id = self._txn_id(txn)
        with self._condition:
            for resource, queue in list(self._queues.items()):
                for request in list(queue):
                    if request.txn_id == txn_id:
                        queue.remove(request)
                if not queue:
                    self._queues.pop(resource, None)
            for resource, holders in list(self._granted.items()):
                holders.pop(txn_id, None)
                if not holders:
                    self._granted.pop(resource, None)
            self._held.pop(txn_id, None)
            self._callback_victims.discard(txn_id)
            self.wait_for_graph.remove_txn(txn_id)
            if isinstance(txn, Transaction):
                txn.held_locks.clear()
            self._wake_granted_waiters()

    def held_locks(self, txn: Transaction | int) -> Dict[Resource, str]:
        txn_id = self._txn_id(txn)
        with self._condition:
            return dict(self._held.get(txn_id, {}))

    def waiting_transactions(self, resource: Resource) -> list[int]:
        with self._condition:
            return [
                request.txn_id
                for request in self._queues.get(resource, ())
            ]

    @property
    def granted_locks(self) -> Dict[Resource, Dict[int, str]]:
        with self._condition:
            return {
                resource: dict(holders)
                for resource, holders in self._granted.items()
            }

    @property
    def last_cycle(self) -> list[int]:
        return self.wait_for_graph.last_cycle

    @property
    def last_victim(self) -> Optional[int]:
        return self.wait_for_graph.last_victim

    @property
    def deadlocked(self) -> Set[int]:
        with self._condition:
            return set(self._deadlock_errors)
