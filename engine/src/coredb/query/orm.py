"""Object-relational models and immutable query builders using the shared AST."""
from __future__ import annotations

from dataclasses import dataclass, replace
from ..errors import QueryError
from .ast import Delete, Expr, Insert, Item, Join, Order, Query, Select, Source, Update, column
from .parser import bound_literal


def _expr(value):
    if isinstance(value, Expression):
        return value.node
    return bound_literal(value)


class Expression:
    """A composable SQL expression; Python arguments become literal values."""

    def __init__(self, node: Expr):
        self.node = node

    def _binary(self, op, other):
        return Expression(Expr(op, (self.node, _expr(other))))

    def __eq__(self, other): return self.is_null() if other is None else self._binary("=", other)
    def __ne__(self, other): return self.is_not_null() if other is None else self._binary("!=", other)
    def __lt__(self, other): return self._binary("<", other)
    def __le__(self, other): return self._binary("<=", other)
    def __gt__(self, other): return self._binary(">", other)
    def __ge__(self, other): return self._binary(">=", other)
    def __add__(self, other): return self._binary("+", other)
    def __sub__(self, other): return self._binary("-", other)
    def __mul__(self, other): return self._binary("*", other)
    def __truediv__(self, other): return self._binary("/", other)
    def __mod__(self, other): return self._binary("%", other)
    def __and__(self, other): return self._binary("AND", other)
    def __or__(self, other): return self._binary("OR", other)
    def __invert__(self): return Expression(Expr("NOT", (self.node,)))
    def __neg__(self): return Expression(Expr("NEG", (self.node,)))

    def __bool__(self):
        raise QueryError("use &, | and ~ to combine ORM predicates")

    def like(self, pattern): return self._binary("LIKE", pattern)
    def between(self, low, high): return Expression(Expr("BETWEEN", (self.node, _expr(low), _expr(high))))
    def in_(self, values):
        if isinstance(values, ORMQuery):
            return Expression(Expr("IN_QUERY", (self.node,), values.statement))
        return Expression(Expr("IN", (self.node, *map(_expr, values))))
    def is_null(self): return Expression(Expr("IS NULL", (self.node,)))
    def is_not_null(self): return Expression(Expr("IS NOT NULL", (self.node,)))
    def as_(self, alias: str): return Item(self.node, alias)
    def asc(self): return Order(self.node)
    def desc(self): return Order(self.node, True)


def func(name: str, *args, distinct=False) -> Expression:
    """Build a scalar or aggregate call, with COUNT() representing COUNT(*)."""
    name = name.upper()
    nodes = tuple(_expr(arg) for arg in args)
    if name == "COUNT" and not nodes:
        nodes = (Expr("star"),)
    return Expression(Expr("distinct_call" if distinct else "call", nodes, name))


class ColumnNamespace:
    def __init__(self, model):
        self._model = model

    def __getitem__(self, name):
        self._model.schema.index(name)
        return Expression(column(name, self._model.source.name))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]


class Record(dict):
    """A projected or complete relational record with name and attribute access."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


class Model:
    """A database-bound mapping of a table to named records and expressions."""

    def __init__(self, db, table: str, alias: str | None = None):
        self.db, self.source = db, Source(table, alias)
        self.c = ColumnNamespace(self)
        db.table(table)

    @property
    def schema(self):
        return self.db.table(self.source.table).schema

    def alias(self, name: str):
        return Model(self.db, self.source.table, name)

    def select(self, *expressions):
        items = tuple(e if isinstance(e, Item) else Item(_expr(e)) for e in expressions)
        if not items:
            items = (Item(Expr("star", value=self.source.name)),)
        return ORMQuery(self, Query(Select(items, self.source)))

    def all(self, options=None):
        return self.select().all(options)

    def filter(self, **values):
        query = self.select()
        for name, value in values.items():
            col = self.c[name]
            query = query.where(col.is_null() if value is None else col == value)
        return query

    def get(self, **values):
        records = self.filter(**values).limit(2).all()
        if len(records) > 1:
            raise QueryError("model lookup matched multiple rows")
        return records[0] if records else None

    def insert(self, **values):
        statement = Insert(self.source.table, tuple(values), (tuple(_expr(v) for v in values.values()),))
        return self.db.execute(statement).rowcount

    def update(self, where: Expression | None = None, **values):
        if self.source.alias:
            raise QueryError("ORM mutations require an unaliased model")
        if not values:
            raise QueryError("UPDATE requires at least one assignment")
        statement = Update(self.source.table, tuple((k, _expr(v)) for k, v in values.items()),
                           None if where is None else _expr(where))
        return self.db.execute(statement).rowcount

    def delete(self, where: Expression | None = None):
        if self.source.alias:
            raise QueryError("ORM mutations require an unaliased model")
        return self.db.execute(Delete(self.source.table, None if where is None else _expr(where))).rowcount


@dataclass(frozen=True)
class ORMQuery:
    model: Model
    statement: Query

    def _select(self, **changes):
        return replace(self, statement=replace(self.statement, select=replace(self.statement.select, **changes)))

    def where(self, predicate: Expression):
        previous = self.statement.select.where
        expr = _expr(predicate)
        return self._select(where=expr if previous is None else Expr("AND", (previous, expr)))

    def join(self, model: Model, on: Expression, kind="INNER"):
        if model.db is not self.model.db:
            raise QueryError("joined models must belong to the same database")
        kind = kind.upper()
        if kind not in ("INNER", "LEFT", "RIGHT", "FULL", "CROSS"):
            raise QueryError("unknown join kind")
        return self._select(joins=(*self.statement.select.joins, Join(model.source, _expr(on), kind)))

    def group_by(self, *expressions):
        return self._select(group_by=tuple(map(_expr, expressions)))

    def having(self, expression):
        return self._select(having=_expr(expression))

    def distinct(self):
        return self._select(distinct=True)

    def union(self, other: ORMQuery, all_rows: bool = False):
        if other.model.db is not self.model.db:
            raise QueryError("UNION models must belong to the same database")
        branch = other.statement
        if branch.unions or branch.order_by or branch.limit is not None or branch.offset:
            raise QueryError("UNION branch must be a SELECT without final ordering or limit")
        return replace(self, statement=replace(self.statement,
                       unions=(*self.statement.unions, (all_rows, branch.select))))

    def exists(self):
        return Expression(Expr("EXISTS", value=self.statement))

    def order_by(self, *expressions):
        order = tuple(e if isinstance(e, Order) else Order(_expr(e)) for e in expressions)
        return replace(self, statement=replace(self.statement, order_by=order))

    def limit(self, count: int, offset: int = 0):
        if type(count) is not int or type(offset) is not int or min(count, offset) < 0:
            raise QueryError("limit and offset must be nonnegative integers")
        return replace(self, statement=replace(self.statement, limit=count, offset=offset))

    def execute(self, options=None):
        return self.model.db.execute(self.statement, options=options)

    def all(self, options=None):
        return [Record(row) for row in self.execute(options).dicts()]

    def first(self, options=None):
        rows = self.limit(1).all(options)
        return rows[0] if rows else None

    def explain(self, options=None, analyze=False):
        return self.model.db.explain(self.statement, options=options, analyze=analyze)


class ORM:
    """`Database.orm`: models and transactions behind one object.

    Everything done through models or SQL inside `with db.orm.transaction():` belongs to that transaction.
    """

    def __init__(self, database):
        self.database = database

    def model(self, table: str, alias: str | None = None) -> Model:
        return Model(self.database, table, alias)

    def execute(self, statement, params=None, **options):
        return self.database.execute(statement, params, **options)

    def begin(self, isolation: str = "read committed"):
        return self.database.begin(isolation)

    def commit(self, txn) -> None:
        self.database.commit(txn)

    def abort(self, txn) -> None:
        self.database.abort(txn)

    def transaction(self, isolation: str = "read committed"):
        return self.database.transaction(isolation)
