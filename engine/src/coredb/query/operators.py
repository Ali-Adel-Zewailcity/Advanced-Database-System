"""Batch-oriented physical operators and join algorithms."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import groupby, islice
import math
import time
from typing import Callable, Iterable, Iterator

from .expressions import Field
from .plan import PlanNode


def batches(rows: Iterable[tuple], size: int | None) -> Iterator[list[tuple]]:
    iterator = iter(rows)
    try:
        if size is None:
            batch = list(iterator)
            if batch:
                yield batch
            return
        while batch := list(islice(iterator, size)):
            yield batch
    finally:
        close = getattr(iterator, "close", None)
        if close:
            close()


@dataclass
class Operator:
    plan: PlanNode
    fields: tuple[Field, ...]
    produce: Callable[[], Iterator[list[tuple]]]
    distinct: dict[Field, float] = field(default_factory=dict)

    def run(self) -> Iterator[list[tuple]]:
        iterator = self.produce()
        try:
            while True:
                cpu, start = time.process_time(), time.perf_counter()
                try:
                    batch = next(iterator)
                except StopIteration:
                    break
                finally:
                    self.plan.elapsed_seconds += time.perf_counter() - start
                    self.plan.cpu_seconds += time.process_time() - cpu
                if batch:
                    self.plan.actual_rows += len(batch)
                    self.plan.batches += 1
                    yield batch
        finally:
            close = getattr(iterator, "close", None)
            if close:
                close()

    def rows(self) -> Iterator[tuple]:
        for batch in self.run():
            yield from batch


def _key(row, positions):
    values = tuple(row[i] for i in positions)
    if any(v is None or (isinstance(v, float) and math.isnan(v))
           or (isinstance(v, Decimal) and v.is_nan()) for v in values):
        return None
    # Use the same numeric comparison domain as expression evaluation.
    return tuple(Decimal(str(v)) if isinstance(v, float) else v for v in values)


def hash_lookup(rows, positions):
    lookup = {}
    for i, row in enumerate(rows):
        key = _key(row, positions)
        if key is not None:
            lookup.setdefault(key, []).append(i)
    return lookup


def probe_hash(lookup, row, positions):
    return lookup.get(_key(row, positions), ())


def _sortable_key(key):
    # Make different storage types consistently nonmatching instead of asking
    # Python to order a string against a numeric value.
    categories = {bool: 0, int: 0, Decimal: 0, datetime: 1, str: 2, bytes: 3}
    return tuple((categories[type(v)], v) for v in key)


def candidate_pairs(left: list[tuple], right: list[tuple], method: str,
                    left_keys: list[int], right_keys: list[int]):
    """Yield candidate index pairs; the caller verifies the entire ON expression."""
    if method == "nested_loop":
        for i in range(len(left)):
            for j in range(len(right)):
                yield i, j
        return
    if method == "hash":
        # Build the smaller input, preserving the left/right output orientation.
        swapped = len(left) < len(right)
        build, probe = (left, right) if swapped else (right, left)
        build_keys, probe_keys = (left_keys, right_keys) if swapped else (right_keys, left_keys)
        lookup = hash_lookup(build, build_keys)
        for j, row in enumerate(probe):
            for i in probe_hash(lookup, row, probe_keys):
                yield (i, j) if swapped else (j, i)
        return
    if method == "sort_merge":
        def sorted_groups(rows, positions):
            entries = [(_sortable_key(key), i) for i, row in enumerate(rows)
                       if (key := _key(row, positions)) is not None]
            entries.sort(key=lambda entry: entry[0])
            for k, group in groupby(entries, key=lambda entry: entry[0]):
                yield k, [entry[1] for entry in group]

        lg, rg = iter(sorted_groups(left, left_keys)), iter(sorted_groups(right, right_keys))
        l, r = next(lg, None), next(rg, None)
        while l is not None and r is not None:
            if l[0] == r[0]:
                for i in l[1]:
                    for j in r[1]:
                        yield i, j
                l, r = next(lg, None), next(rg, None)
            elif l[0] < r[0]:
                l = next(lg, None)
            else:
                r = next(rg, None)
