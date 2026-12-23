"""Estimate base access paths and physical join costs using catalog and index metadata."""
from __future__ import annotations

from dataclasses import dataclass
import math
from datetime import datetime
from decimal import Decimal

from ..catalog.types import DataType
from ..errors import SchemaError
from ..index.manager import ManagedIndex
from .ast import Expr
from .expressions import conjunction


@dataclass
class IndexAccess:
    index: ManagedIndex
    equals: tuple
    conditions: tuple
    estimated_rows: float

    def rids(self):
        return self.index.rids_for(self.equals, self.conditions)


def _safe_bound(col, value) -> bool:
    if value is None:
        return True
    if col.type == DataType.FLOAT:
        # Decimal bounds are rounded to binary floats by the key codec.
        return isinstance(value, float) or (type(value) is int and abs(value) <= 2 ** 53)
    if col.type in (DataType.INTEGER, DataType.DECIMAL):
        return isinstance(value, (int, float, Decimal))
    if col.type == DataType.TIMESTAMP:
        return isinstance(value, datetime)
    if col.type == DataType.BOOLEAN:
        return isinstance(value, (bool, int)) and value in (0, 1)
    if col.type in (DataType.VARCHAR, DataType.TEXT):
        return isinstance(value, str)
    return isinstance(value, bytes)


def _comparisons(predicates, alias):
    comparisons = {}
    reverse = {"=": "=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}
    for predicate in predicates:
        if predicate.op == "BETWEEN":
            col, low, high = predicate.args
            parts = (Expr(">=", (col, low)), Expr("<=", (col, high)))
        else:
            parts = (predicate,)
        for part in parts:
            if part.op not in reverse:
                continue
            a, b = part.args
            op = part.op
            if a.op == "literal" and b.op == "column":
                a, b, op = b, a, reverse[op]
            if a.op == "column" and b.op == "literal" and a.value[0] == alias:
                comparisons.setdefault(a.value[1], []).append((op, b.value))
    return comparisons


def residual_filters(predicates, alias, accesses):
    """Predicates not fully guaranteed by the selected index bounds."""
    enforced = {}
    for access in accesses:
        for name, value in zip(access.index.columns, access.equals):
            enforced.setdefault(name, []).append(("=", value))
        if access.conditions:
            name = access.index.columns[len(access.equals)]
            enforced.setdefault(name, []).extend(access.conditions)
    remaining = []
    for predicate in predicates:
        comparisons = _comparisons([predicate], alias)
        if not comparisons or any(bound not in enforced.get(name, ())
                                  for name, bounds in comparisons.items() for bound in bounds):
            remaining.append(predicate)
    return remaining


def column_distinct(db, source, columns):
    """Use available index metadata, with a conservative fallback for unknown NDV."""
    table = db.table(source.table)
    n = table.estimated_count()
    estimates = {name: max(1, math.sqrt(n)) for name in columns}
    if table.layout_name == "dsm":
        for name in columns:
            if table.schema.column(name).type in (DataType.INTEGER, DataType.BOOLEAN):
                stats = table.column_stats(name)
                if stats["min"] is not None and stats["max"] is not None:
                    estimates[name] = max(1, min(n, stats["max"] - stats["min"] + 1))
    for index in db.indexes.for_table(source.table):
        if len(index.columns) != 1 or index.columns[0] not in estimates:
            continue
        with index.latch:
            distinct = index.index.entry_count if index.unique else (
                index.index.statistics().get("distinct_keys") if index.kind == "btree" else None)
        if distinct is not None:
            estimates[index.columns[0]] = max(1, distinct)
    return {(source.name, name): count for name, count in estimates.items()}


def choose_access(db, source, predicates, columns, options, decisions):
    table = db.table(source.table)
    n = table.estimated_count()
    width = max(1, len(columns))
    scan_pages = (1 + sum(table.column_stats(c)["pages"] for c in columns)
                  if table.layout_name == "dsm" else max(1, table.page_count()))
    scan_cost = scan_pages
    scan_cost += n * 0.05
    if not options.use_indexes:
        decisions.append(f"{source.name}: sequential scan (indexes disabled)")
        return [], float(n), scan_cost
    comparisons = _comparisons(predicates, source.name)
    candidates = []
    for index in db.indexes.for_table(source.table):
        equals, conditions = [], []
        for name in index.columns:
            col = table.schema.column(name)
            bounds = [(op, v) for op, v in comparisons.get(name, ()) if _safe_bound(col, v)]
            equal = next(((op, v) for op, v in bounds if op == "="), None)
            if equal:
                equals.append(equal[1])
                continue
            conditions = bounds
            break
        used = len(equals) + bool(conditions)
        if not used:
            continue
        # Composite keys omit a row when ANY component is NULL or NaN.
        # A prefix scan is complete only if unbounded suffix columns cannot be omitted.
        if any(table.schema.column(c).nullable or table.schema.column(c).type == DataType.FLOAT
               for c in index.columns[used:]):
            continue
        try:
            estimate = min(n, index.estimate(equals, conditions))
        except (SchemaError, ArithmeticError):
            continue
        if index.unique and len(equals) == len(index.columns):
            estimate = min(estimate, 1)
        candidates.append(IndexAccess(index, tuple(equals), tuple(conditions), estimate))
    candidates.sort(key=lambda c: (c.estimated_rows, c.index.name))
    best, best_rows, best_cost = [], float(n), scan_cost
    # Fetching scattered rows costs more than scanning a sequential page.
    fetch_cost = 1.1 if table.layout_name == "nsm" else 1.0 + width * 0.35
    chosen, covered, rows, index_cost = [], set(), float(n), 0.0
    for candidate in candidates:
        used = set(candidate.index.columns[:len(candidate.equals) + bool(candidate.conditions)])
        if covered & used:
            continue
        covered |= used
        chosen.append(candidate)
        rows *= candidate.estimated_rows / max(n, 1)
        index_cost += 2 + candidate.estimated_rows * 0.12
        cost = index_cost + rows * fetch_cost
        if cost < best_cost:
            best, best_rows, best_cost = list(chosen), rows, cost
    estimates = ", ".join(f"{c.index.name}~{c.estimated_rows:.0f} RID(s)" for c in candidates) or "none"
    selected = ", ".join(c.index.name for c in best) or "sequential scan"
    decisions.append(f"{source.name}: {selected}; candidates {estimates}; scan cost {scan_cost:.1f}, chosen {best_cost:.1f}")
    return best, best_rows, best_cost


def selectivity(predicates: list[Expr], total: float) -> float:
    estimate = total
    for predicate in predicates:
        if predicate.op == "literal":
            estimate *= int(bool(predicate.value))
        elif predicate.op in ("=", "IS NULL"):
            estimate *= 0.1
        elif predicate.op in ("<", ">", "<=", ">=", "BETWEEN", "LIKE", "IN"):
            estimate *= 0.3
        else:
            estimate *= 0.5
    return estimate


def equijoin_keys(condition: Expr, left, right):
    left, right = set(left), set(right)
    keys = []
    for predicate in conjunction(condition):
        if predicate.op != "=":
            continue
        a, b = predicate.args
        if a.op != "column" or b.op != "column":
            continue
        if a.value in left and b.value in right:
            keys.append((a.value, b.value))
        elif b.value in left and a.value in right:
            keys.append((b.value, a.value))
    return keys


def join_cost(left, right, keys, requested):
    l, r = left.plan.estimated_rows, right.plan.estimated_rows
    rows = l * r
    for a, b in keys:
        rows /= max(left.distinct.get(a, max(1, l)), right.distinct.get(b, max(1, r)), 1)
    costs = {"nested_loop": max(1, 2.5 * l * r)}
    if keys:
        costs["hash"] = 6 + l + r + rows
        costs["sort_merge"] = l * math.log2(max(2, l)) + r * math.log2(max(2, r)) + rows
    if requested == "auto":
        method = min(costs, key=costs.get)
    elif requested in costs:
        method = requested
    else:
        # Non-equijoins require a general predicate algorithm.
        method = "nested_loop"
    return method, rows, costs[method], costs
