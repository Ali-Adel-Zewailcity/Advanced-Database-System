"""Strict two-phase locking with FIFO requests, upgrades and cycle detection."""

from collections import defaultdict
from threading import Condition
from time import monotonic

from ..errors import DeadlockError, LockTimeoutError, TransactionError


class LockManager:
    def __init__(self):
        self.condition = Condition()
        self.holders = defaultdict(dict)
        self.queues = defaultdict(list)
        self.last_cycle = []

    @property
    def graph(self):
        # Rebuild from live queues, including FIFO edges, so a departed waiter
        # or a promoted holder can never leave a stale dependency behind.
        with self.condition:
            edges = {}
            for key, queue in self.queues.items():
                for i, (tid, mode) in enumerate(queue):
                    edges[tid] = {
                        other
                        for other, held in self.holders[key].items()
                        if other != tid and (mode != held or mode == "X")
                    }
                    if i:
                        edges[tid].add(queue[i - 1][0])
            return edges

    def _cycle(self, start):
        graph = self.graph
        stack, seen = [[start]], set()
        while stack:
            path = stack.pop()
            node = path[-1]
            if node in seen:
                continue
            seen.add(node)
            for target in graph.get(node, ()):
                if target == start:
                    return path + [start]
                stack.append(path + [target])
        return []

    def acquire(self, tid, key, mode="X", timeout=10):
        if mode not in ("S", "X", "IX"):
            raise TransactionError("lock mode must be S, IX or X")
        with self.condition:
            if self.holders[key].get(tid) in ("X", mode):
                return
            if tid in self.holders[key]:
                # S + IX must cover both the original read and the new write.
                mode = "X"
            deadline = monotonic() + timeout
            request = (tid, mode)
            queue = self.queues[key]
            queue.append(request)
            try:
                while self.graph[tid]:
                    cycle = self._cycle(tid)
                    if cycle:
                        self.last_cycle = cycle
                        raise DeadlockError(f"cycle {cycle}, aborting requester {tid}")
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise LockTimeoutError(f"timeout on {key!r}")
                    self.condition.wait(remaining)
                self.holders[key][tid] = mode
            finally:
                queue.remove(request)
                if not queue:
                    del self.queues[key]
                self.condition.notify_all()

    def release_all(self, tid):
        with self.condition:
            for key in list(self.holders):
                self.holders[key].pop(tid, None)
                if not self.holders[key] and key not in self.queues:
                    del self.holders[key]
            self.condition.notify_all()
