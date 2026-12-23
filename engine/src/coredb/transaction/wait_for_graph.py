"""Wait-for graph for deadlock detection."""
from __future__ import annotations

from threading import RLock
from typing import Dict, List, Optional, Set


class WaitForGraph:
    def __init__(self) -> None:
        self._edges: Dict[int, Set[int]] = {}
        self._lock = RLock()
        self._last_cycle: List[int] = []
        self._last_victim: Optional[int] = None

    def add_edge(self, waiter: int, holder: int) -> Optional[List[int]]:
        if waiter == holder:
            return None
        with self._lock:
            self._edges.setdefault(waiter, set()).add(holder)
            cycle = self.detect_cycle()
            if cycle:
                self.record_cycle(cycle)
            return cycle

    def set_waits(self, waiter: int, holders: Set[int]) -> None:
        """Replace everything `waiter` waits for."""
        with self._lock:
            targets = holders - {waiter}
            if targets:
                self._edges[waiter] = targets
            else:
                self._edges.pop(waiter, None)

    def remove_edge(self, waiter: int, holder: int) -> None:
        with self._lock:
            targets = self._edges.get(waiter)
            if targets is None:
                return
            targets.discard(holder)
            if not targets:
                self._edges.pop(waiter, None)

    def remove_waiter(self, waiter: int) -> None:
        with self._lock:
            self._edges.pop(waiter, None)

    def remove_txn(self, txn_id: int) -> None:
        with self._lock:
            self._edges.pop(txn_id, None)
            for targets in self._edges.values():
                targets.discard(txn_id)
            self._edges = {key: value for key, value in self._edges.items() if value}

    def detect_cycle(self) -> Optional[List[int]]:
        with self._lock:
            color: Dict[int, int] = {}
            stack: List[int] = []
            position: Dict[int, int] = {}

            def visit(node: int) -> Optional[List[int]]:
                color[node] = 1
                position[node] = len(stack)
                stack.append(node)
                for target in sorted(self._edges.get(node, ())):
                    if color.get(target, 0) == 0:
                        cycle = visit(target)
                        if cycle:
                            return cycle
                    elif color[target] == 1:
                        start = position[target]
                        return stack[start:] + [target]
                stack.pop()
                position.pop(node, None)
                color[node] = 2
                return None

            for node in sorted(self._edges):
                if color.get(node, 0) == 0:
                    cycle = visit(node)
                    if cycle:
                        return cycle
            return None

    def record_cycle(self, cycle: List[int]) -> None:
        with self._lock:
            self._last_cycle = list(cycle)
            self._last_victim = max(cycle[:-1]) if len(cycle) > 1 else cycle[0]

    def select_victim(self, cycle: List[int]) -> int:
        return max(cycle[:-1])

    def clear(self) -> None:
        with self._lock:
            self._edges.clear()
            self._last_cycle = []
            self._last_victim = None

    @property
    def edges(self) -> Dict[int, Set[int]]:
        with self._lock:
            return {key: set(value) for key, value in self._edges.items()}

    @property
    def last_cycle(self) -> List[int]:
        with self._lock:
            return list(self._last_cycle)

    @property
    def last_victim(self) -> Optional[int]:
        with self._lock:
            return self._last_victim

    @property
    def has_cycle(self) -> bool:
        return self.detect_cycle() is not None
