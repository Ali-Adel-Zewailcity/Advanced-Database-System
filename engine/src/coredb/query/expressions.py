"""Binding, SQL three-valued expressions, constant folding and batch evaluation."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
import operator
import re
from typing import Callable

from ..errors import QueryError
from .ast import Expr, literal
from .parser import AGGREGATES, FUNCTIONS


Field = tuple[str | None, str]
_COMPARE = {"=": operator.eq, "!=": operator.ne, "<": operator.lt, ">": operator.gt,
            "<=": operator.le, ">=": operator.ge}
_ARITHMETIC = {"+": operator.add, "-": operator.sub, "*": operator.mul,
               "/": operator.truediv, "%": operator.mod}
_ARITY = {"SUM": (1, 1), "COUNT": (1, 1), "AVG": (1, 1), "MIN": (1, 1), "MAX": (1, 1),
          "LENGTH": (1, 1), "CONCAT": (2, None), "ROUND": (1, 2), "CEIL": (1, 1),
          "ABS": (1, 1), "MOD": (2, 2), "NOW": (0, 0), "UPPER": (1, 1), "LOWER": (1, 1)}


@dataclass(frozen=True)
class Interval:
    amount: int
    unit: str

    def shift(self, dt: datetime, sign: int) -> datetime:
        if self.unit == "DAY":
            return dt + timedelta(days=sign * self.amount)
        months = sign * self.amount * (12 if self.unit == "YEAR" else 1)
        year, month = divmod(dt.year * 12 + dt.month - 1 + months, 12)
        return dt.replace(year=year, month=month + 1,
                          day=min(dt.day, calendar.monthrange(year, month + 1)[1]))


def walk(expr: Expr | None):
    if expr is not None:
        yield expr
        for arg in expr.args:
            yield from walk(arg)


def references(expr: Expr | None) -> set[Field]:
    return {node.value for node in walk(expr) if node.op == "column"}


def has_aggregate(expr: Expr | None) -> bool:
    return any(node.op in ("call", "distinct_call") and node.value in AGGREGATES
               for node in walk(expr))


def has_subquery(expr: Expr | None) -> bool:
    return any(node.op in ("EXISTS", "IN_QUERY") for node in walk(expr))


def conjunction(expr: Expr | None) -> list[Expr]:
    if expr is None:
        return []
    if expr.op == "AND":
        return conjunction(expr.args[0]) + conjunction(expr.args[1])
    return [expr]


def combine(exprs: list[Expr]) -> Expr | None:
    if not exprs:
        return None
    result = exprs[0]
    for expr in exprs[1:]:
        result = Expr("AND", (result, expr))
    return result


def bind(expr: Expr, fields: tuple[Field, ...], outer: tuple[Field, ...] = (),
         allow_aggregate: bool = False) -> Expr:
    """Resolve every column to a qualified field and validate function signatures."""
    if expr.op == "column":
        qualifier, name = expr.value
        for scope in (fields, outer):
            matches = [f for f in scope if f[1] == name and (qualifier is None or f[0] == qualifier)]
            if len(matches) == 1:
                return replace(expr, value=matches[0])
            if matches:
                raise QueryError(f"ambiguous column {name!r}")
        raise QueryError(f"unknown column {qualifier + '.' if qualifier else ''}{name}")
    if expr.op == "star":
        raise QueryError("'*' is only valid in SELECT lists or COUNT(*)")
    aggregate = expr.op in ("call", "distinct_call") and expr.value in AGGREGATES
    if expr.op in ("call", "distinct_call"):
        if expr.value not in FUNCTIONS:
            raise QueryError(f"unknown function {expr.value!r}")
        low, high = _ARITY[expr.value]
        if len(expr.args) < low or (high is not None and len(expr.args) > high):
            raise QueryError(f"invalid number of arguments to {expr.value}")
        if aggregate and not allow_aggregate:
            raise QueryError(f"aggregate {expr.value} is not allowed here")
        if expr.op == "distinct_call" and not aggregate:
            raise QueryError("DISTINCT is only supported for aggregate functions")
        if expr.value == "COUNT" and expr.op == "call" and expr.args == (Expr("star"),):
            return expr
    return replace(expr, args=tuple(bind(a, fields, outer, allow_aggregate and not aggregate)
                                    for a in expr.args))


def grouped(expr: Expr, keys: tuple[Expr, ...]) -> bool:
    if expr in keys or (expr.op in ("call", "distinct_call") and expr.value in AGGREGATES):
        return True
    return expr.op != "column" and all(grouped(arg, keys) for arg in expr.args)


def truth(value):
    return None if value is None else bool(value)


def _and(a, b):
    a, b = truth(a), truth(b)
    return False if a is False or b is False else None if a is None or b is None else True


def _or(a, b):
    a, b = truth(a), truth(b)
    return True if a is True or b is True else None if a is None or b is None else False


def _numeric_pair(a, b):
    # Exact decimals retain their precision even when a floating parameter is used.
    if isinstance(a, Decimal) and isinstance(b, float):
        b = Decimal(str(b))
    elif isinstance(b, Decimal) and isinstance(a, float):
        a = Decimal(str(a))
    if isinstance(a, datetime) and isinstance(b, datetime):
        a = a.replace(tzinfo=timezone.utc) if a.tzinfo is None else a
        b = b.replace(tzinfo=timezone.utc) if b.tzinfo is None else b
    return a, b


def _compare(op, a, b):
    if a is None or b is None:
        return None
    a, b = _numeric_pair(a, b)
    if isinstance(a, (int, float, Decimal)) and isinstance(b, (int, float, Decimal)):
        if isinstance(a, float):
            a = Decimal(str(a))
        if isinstance(b, float):
            b = Decimal(str(b))
    if ((isinstance(a, float) and math.isnan(a)) or (isinstance(b, float) and math.isnan(b))
            or (isinstance(a, Decimal) and a.is_nan()) or (isinstance(b, Decimal) and b.is_nan())):
        return op == "!="
    return _COMPARE[op](a, b)


def _in(value, choices):
    unknown = False
    for choice in choices:
        result = _compare("=", value, choice)
        if result is True:
            return True
        unknown |= result is None
    return None if unknown else False


def _like(value, pattern):
    if not isinstance(value, str) or not isinstance(pattern, str):
        raise QueryError("LIKE requires text operands")
    # Translate only the two SQL wildcards. All other characters are literal.
    regex = "".join(".*" if ch == "%" else "." if ch == "_" else re.escape(ch) for ch in pattern)
    return re.fullmatch(regex, value, re.DOTALL) is not None


def _call(name, args, now):
    if name == "NOW":
        return now
    if any(v is None for v in args):
        return None
    if name == "CONCAT":
        return "".join(str(v) for v in args)
    if name == "MOD":
        return operator.mod(*_numeric_pair(*args))
    fn = {"LENGTH": len, "ROUND": round, "CEIL": math.ceil, "ABS": abs,
          "UPPER": str.upper, "LOWER": str.lower}[name]
    return fn(*args)


def apply(expr: Expr, values: tuple, now: datetime):
    """Evaluate a non-aggregate operator over already evaluated operands."""
    op = expr.op
    try:
        if op == "literal":
            return expr.value
        if op == "interval":
            return Interval(*expr.value)
        if op == "AND":
            return _and(*values)
        if op == "OR":
            return _or(*values)
        if op == "NOT":
            value = truth(values[0])
            return None if value is None else not value
        if op == "IS NULL":
            return values[0] is None
        if op == "IS NOT NULL":
            return values[0] is not None
        if op == "IN":
            return _in(values[0], values[1:])
        if op == "BETWEEN":
            return _and(_compare(">=", values[0], values[1]), _compare("<=", values[0], values[2]))
        if op in _COMPARE:
            return _compare(op, *values)
        if op == "call":
            return _call(expr.value, values, now)
        if any(v is None for v in values):
            return None
        if op == "LIKE":
            return _like(*values)
        if op == "NEG":
            return -values[0]
        if op == "POS":
            return +values[0]
        if op in _ARITHMETIC:
            a, b = _numeric_pair(*values)
            if isinstance(a, datetime) and isinstance(b, Interval) and op in ("+", "-"):
                return b.shift(a, 1 if op == "+" else -1)
            return _ARITHMETIC[op](a, b)
    except (ArithmeticError, TypeError, ValueError, OverflowError) as exc:
        raise QueryError(f"cannot evaluate {op}: {exc}") from exc
    raise QueryError(f"unsupported expression operator {op!r}")


def format_expr(expr: Expr) -> str:
    if expr.op == "literal":
        return repr(expr.value)
    if expr.op == "column":
        q, n = expr.value
        return f"{q}.{n}" if q else n
    if expr.op == "star":
        return "*"
    if expr.op in ("call", "distinct_call"):
        distinct = "DISTINCT " if expr.op == "distinct_call" else ""
        return f"{expr.value}({distinct}{', '.join(map(format_expr, expr.args))})"
    if expr.op == "interval":
        return f"INTERVAL {expr.value[0]} {expr.value[1]}"
    if expr.op in ("EXISTS", "IN_QUERY"):
        return f"{expr.op}(subquery)"
    return f"{expr.op}({', '.join(map(format_expr, expr.args))})"


def fold(expr: Expr, decisions: list[str], now: datetime) -> Expr:
    args = tuple(fold(a, decisions, now) for a in expr.args)
    node = replace(expr, args=args)
    if node.op in ("literal", "column", "star", "EXISTS", "IN_QUERY", "distinct_call"):
        return node
    if node.op == "call" and (node.value in AGGREGATES or node.value == "NOW"):
        return node
    if all(a.op == "literal" for a in args):
        result = literal(apply(node, tuple(a.value for a in args), now))
        decisions.append(f"folded {format_expr(node)} to {format_expr(result)}")
        return result
    return node


@dataclass
class EvaluationStats:
    vector_calls: int = 0
    cache_hits: int = 0


class AggregateState:
    """Incremental aggregate state; DISTINCT retains only seen non-NULL values."""

    def __init__(self, expression: Expr):
        self.name = expression.value
        self.seen = set() if expression.op == "distinct_call" else None
        self.count = 0
        self.total = 0
        self.extreme = None

    def add(self, value):
        if value is None:
            return
        if self.seen is not None:
            if value in self.seen:
                return
            self.seen.add(value)
        self.count += 1
        try:
            if self.name in ("SUM", "AVG"):
                a, b = _numeric_pair(self.total, value)
                self.total = a + b
            elif self.name == "MIN" and (self.extreme is None or _compare("<", value, self.extreme)):
                self.extreme = value
            elif self.name == "MAX" and (self.extreme is None or _compare(">", value, self.extreme)):
                self.extreme = value
        except (TypeError, ArithmeticError, ValueError) as exc:
            raise QueryError(f"cannot aggregate {self.name}: {exc}") from exc

    def result(self):
        if self.name == "COUNT":
            return self.count
        if not self.count:
            return None
        if self.name == "SUM":
            return self.total
        if self.name == "AVG":
            return self.total / self.count
        return self.extreme


class Evaluator:
    """Evaluate expression trees over batches, caching repeated expression vectors."""

    def __init__(self, fields: tuple[Field, ...], rows: list[tuple], now: datetime,
                 outer: dict[Field, object], subquery: Callable, cse: bool,
                 stats: EvaluationStats):
        self.positions = {field: i for i, field in enumerate(fields)}
        self.rows, self.now, self.outer, self.subquery = rows, now, outer, subquery
        self.cse, self.stats = cse, stats
        self.cache: dict[Expr, list] = {}
        self.aggregate_cache: dict[Expr, object] = {}
        self.completed_aggregates: dict[Expr, object] = {}

    def vector(self, expr: Expr) -> list:
        if self.cse and expr in self.cache:
            self.stats.cache_hits += 1
            return self.cache[expr]
        self.stats.vector_calls += 1
        if expr.op == "literal":
            result = [expr.value] * len(self.rows)
        elif expr.op == "column":
            if expr.value in self.positions:
                i = self.positions[expr.value]
                result = [row[i] for row in self.rows]
            else:
                result = [self.outer[expr.value]] * len(self.rows)
        elif expr.op in ("EXISTS", "IN_QUERY"):
            values = self.vector(expr.args[0]) if expr.args else [None] * len(self.rows)
            result = []
            for row, v in zip(self.rows, values):
                context = {**self.outer, **{f: row[i] for f, i in self.positions.items()}}
                query = expr.value
                if expr.op == "EXISTS":
                    query = replace(query, limit=1 if query.limit is None else min(1, query.limit))
                queried = self.subquery(query, context)
                if expr.op == "EXISTS":
                    result.append(bool(queried.rows))
                else:
                    if len(queried.columns) != 1:
                        raise QueryError("IN subquery must return one column")
                    result.append(_in(v, [r[0] for r in queried.rows]))
        elif not expr.args:
            result = [apply(expr, (), self.now)] * len(self.rows)
        else:
            vectors = [self.vector(arg) for arg in expr.args]
            result = [apply(expr, operands, self.now) for operands in zip(*vectors)]
        if self.cse:
            self.cache[expr] = result
        return result

    def group(self, expr: Expr):
        if expr in self.completed_aggregates:
            return self.completed_aggregates[expr]
        if self.cse and expr in self.aggregate_cache:
            self.stats.cache_hits += 1
            return self.aggregate_cache[expr]
        if expr.op in ("call", "distinct_call") and expr.value in AGGREGATES:
            result = self._aggregate(expr)
        elif not has_aggregate(expr):
            if self.rows:
                result = self.vector(expr)[0]
            elif expr.op == "column":
                result = self.outer.get(expr.value)
            else:
                result = apply(expr, tuple(self.group(a) for a in expr.args), self.now)
        else:
            result = apply(expr, tuple(self.group(a) for a in expr.args), self.now)
        if self.cse:
            self.aggregate_cache[expr] = result
        return result

    def _aggregate(self, expr: Expr):
        if expr.args == (Expr("star"),):
            return len(self.rows)
        state = AggregateState(expr)
        for value in self.vector(expr.args[0]):
            state.add(value)
        return state.result()
