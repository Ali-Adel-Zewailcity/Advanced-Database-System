"""Recursive-descent statements and Pratt expressions for the supported SQL grammar."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal

from ..catalog.types import Column
from ..errors import ParameterError, QuerySyntaxError
from .ast import (AlterTable, CreateIndex, CreateTable, Delete, Drop, Expr, ForeignKey,
                  Insert, Item, Join, Order, Query, Select, Source, Statement, TransactionControl,
                  Truncate, Update, column, literal)
from .lexer import tokenize


FUNCTIONS = frozenset("SUM COUNT AVG MIN MAX LENGTH CONCAT ROUND CEIL ABS MOD NOW UPPER LOWER".split())
AGGREGATES = frozenset("SUM COUNT AVG MIN MAX".split())
_TYPES = frozenset("INTEGER INT BIGINT FLOAT DOUBLE REAL BOOLEAN BOOL DECIMAL NUMERIC TIMESTAMP TIMESTAMPTZ VARCHAR TEXT BYTES BLOB STRING DATE".split())
_PRECEDENCE = {"OR": 10, "AND": 20, "=": 30, "!=": 30, "<>": 30, "<": 30,
               "<=": 30, ">": 30, ">=": 30, "LIKE": 30, "IN": 30,
               "BETWEEN": 30, "IS": 30, "+": 40, "-": 40, "*": 50, "/": 50, "%": 50}
_SCALARS = (type(None), bool, int, float, Decimal, str, bytes, datetime)


def bound_literal(value) -> Expr:
    if type(value) is date:
        value = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if type(value) in (bytearray, memoryview):
        value = bytes(value)
    if type(value) not in _SCALARS:
        raise ParameterError(f"unsupported parameter type {type(value).__name__}")
    return literal(value)


class Parser:
    def __init__(self, sql: str, params: Sequence | Mapping | None = None):
        self.tokens = tokenize(sql)
        self.pos = 0
        if params is not None and (isinstance(params, (str, bytes)) or
                                   not isinstance(params, (Sequence, Mapping))):
            raise ParameterError("parameters must be a sequence or mapping")
        self.params = () if params is None else params
        self.used = set()
        self.param_pos = 0

    @property
    def token(self):
        return self.tokens[self.pos]

    def accept(self, kind: str) -> bool:
        if self.token.kind != kind:
            return False
        self.pos += 1
        return True

    def error(self, message: str, token=None):
        token = self.token if token is None else token
        raise QuerySyntaxError(message, token.line, token.column)

    def expect(self, kind: str):
        token = self.token
        if not self.accept(kind):
            self.error(f"expected {kind!r}, found {token.value!r}")
        return token.value

    def name(self) -> str:
        return self.expect("IDENT")

    def comma_list(self, fn) -> tuple:
        values = [fn()]
        while self.accept(","):
            values.append(fn())
        return tuple(values)

    def names(self) -> tuple[str, ...]:
        self.expect("(")
        names = self.comma_list(self.name)
        self.expect(")")
        return names

    def parameter(self, name) -> Expr:
        if name is None:
            if isinstance(self.params, Mapping) or self.param_pos >= len(self.params):
                raise ParameterError(f"missing positional parameter {self.param_pos + 1}")
            value = self.params[self.param_pos]
            self.param_pos += 1
        else:
            if not isinstance(self.params, Mapping) or name not in self.params:
                raise ParameterError(f"missing named parameter {name!r}")
            value = self.params[name]
            self.used.add(name)
        return bound_literal(value)

    def parse(self) -> Statement:
        kind = self.token.kind
        if kind == "SELECT":
            statement = self.query()
        elif self.accept("INSERT"):
            self.expect("INTO")
            table = self.name()
            columns = self.names() if self.token.kind == "(" else ()
            self.expect("VALUES")

            def row():
                self.expect("(")
                items = self.comma_list(self.expression)
                self.expect(")")
                return items

            statement = Insert(table, columns, self.comma_list(row))
        elif self.accept("UPDATE"):
            table = self.name()
            self.expect("SET")

            def assignment():
                name = self.name()
                self.expect("=")
                return name, self.expression()

            statement = Update(table, self.comma_list(assignment), self.optional_where())
        elif self.accept("DELETE"):
            self.expect("FROM")
            statement = Delete(self.name(), self.optional_where())
        elif self.accept("CREATE"):
            statement = self.create()
        elif self.accept("DROP"):
            kind = self.token.kind
            if kind not in ("TABLE", "INDEX"):
                self.error("expected TABLE or INDEX")
            self.pos += 1
            statement = Drop(kind, self.name())
        elif self.accept("TRUNCATE"):
            self.accept("TABLE")
            statement = Truncate(self.name())
        elif self.accept("ALTER"):
            self.expect("TABLE")
            table = self.name()
            if self.accept("ADD"):
                if self.accept("PRIMARY"):
                    self.expect("KEY")
                    statement = AlterTable(table, "primary_key", self.names())
                elif self.accept("FOREIGN"):
                    self.expect("KEY")
                    statement = AlterTable(table, "foreign_key", self.foreign_key(self.names()))
                else:
                    self.accept("COLUMN")
                    col, pk, fk = self.column_definition()
                    if pk or fk:
                        self.error("add column and key constraints in separate ALTER statements")
                    statement = AlterTable(table, "add_column", col)
            elif self.accept("DROP"):
                if self.accept("PRIMARY"):
                    self.expect("KEY")
                    statement = AlterTable(table, "drop_primary_key", ())
                elif self.accept("FOREIGN"):
                    self.expect("KEY")
                    statement = AlterTable(table, "drop_foreign_key", self.names())
                else:
                    self.accept("COLUMN")
                    statement = AlterTable(table, "drop_column", self.name())
            else:
                self.error("expected ADD or DROP")
        elif kind == "IDENT" and self.token.value in ("BEGIN", "COMMIT", "ROLLBACK"):
            # Only special at the start of a statement, so tables and columns may still use these names.
            statement = TransactionControl(self.name())
            if self.token.kind == "IDENT" and self.token.value in ("TRANSACTION", "WORK"):
                self.pos += 1
        else:
            self.error("expected a SQL statement")
        self.accept(";")
        self.expect("EOF")
        if isinstance(self.params, Mapping):
            if set(self.params) != self.used:
                raise ParameterError("unused named parameters")
        elif self.param_pos != len(self.params):
            raise ParameterError("unused positional parameters")
        return statement

    def optional_where(self):
        return self.expression() if self.accept("WHERE") else None

    def query(self) -> Query:
        select = self.select()
        unions = []
        while self.accept("UNION"):
            all_rows = self.accept("ALL")
            unions.append((all_rows, self.select()))
        order = ()
        if self.accept("ORDER"):
            self.expect("BY")

            def ordering():
                expr = self.expression()
                desc = self.accept("DESC")
                if not desc:
                    self.accept("ASC")
                return Order(expr, desc)

            order = self.comma_list(ordering)
        limit = self.nonnegative_integer() if self.accept("LIMIT") else None
        offset = self.nonnegative_integer() if self.accept("OFFSET") else 0
        return Query(select, tuple(unions), order, limit, offset)

    def nonnegative_integer(self) -> int:
        token = self.token
        if self.token.kind == "PARAM":
            value = self.parameter(self.expect("PARAM")).value
        else:
            value = self.expect("LITERAL")
        if type(value) is not int or value < 0:
            self.error("expected nonnegative integer", token)
        return value

    def select(self) -> Select:
        self.expect("SELECT")
        distinct = self.accept("DISTINCT")

        def item():
            expr = self.expression()
            alias = self.name() if self.accept("AS") or self.token.kind == "IDENT" else None
            return Item(expr, alias)

        items = self.comma_list(item)
        source = self.source() if self.accept("FROM") else None
        joins = []
        while source and self.token.kind in (",", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS"):
            kind = "INNER"
            if self.accept(","):
                kind = "CROSS"
            else:
                if self.token.kind != "JOIN":
                    kind = self.token.kind
                    self.pos += 1
                    if kind in ("LEFT", "RIGHT", "FULL"):
                        self.accept("OUTER")
                self.expect("JOIN")
            right = self.source()
            if kind == "CROSS":
                condition = literal(True)
            else:
                self.expect("ON")
                condition = self.expression()
            joins.append(Join(right, condition, kind))
        where = self.optional_where()
        group = ()
        if self.accept("GROUP"):
            self.expect("BY")
            group = self.comma_list(self.expression)
        having = self.expression() if self.accept("HAVING") else None
        return Select(items, source, tuple(joins), where, group, having, distinct)

    def source(self) -> Source:
        name = self.name()
        alias = self.name() if self.accept("AS") or self.token.kind == "IDENT" else None
        return Source(name, alias)

    def expression(self, minimum: int = 0) -> Expr:
        left = self.atom()
        while True:
            op = self.token.kind
            negated = op == "NOT" and self.tokens[self.pos + 1].kind in ("LIKE", "BETWEEN", "IN")
            if negated:
                op = self.tokens[self.pos + 1].kind
            precedence = _PRECEDENCE.get(op, -1)
            if precedence < minimum:
                return left
            self.pos += 2 if negated else 1
            if op == "IS":
                negate = self.accept("NOT")
                self.expect("NULL")
                left = Expr("IS NOT NULL" if negate else "IS NULL", (left,))
            elif op == "BETWEEN":
                low = self.expression(precedence + 1)
                self.expect("AND")
                high = self.expression(precedence + 1)
                left = Expr(op, (left, low, high))
            elif op == "IN":
                self.expect("(")
                if self.token.kind == "SELECT":
                    left = Expr("IN_QUERY", (left,), self.query())
                else:
                    left = Expr(op, (left, *self.comma_list(self.expression)))
                self.expect(")")
            else:
                left = Expr("!=" if op == "<>" else op, (left, self.expression(precedence + 1)))
            if negated:
                left = Expr("NOT", (left,))

    def atom(self) -> Expr:
        token = self.token
        if self.accept("LITERAL"):
            return literal(token.value)
        if self.accept("PARAM"):
            return self.parameter(token.value)
        if self.accept("NULL"):
            return literal(None)
        if self.accept("TRUE"):
            return literal(True)
        if self.accept("FALSE"):
            return literal(False)
        if self.accept("-") or self.accept("+"):
            return Expr("NEG" if token.kind == "-" else "POS", (self.expression(60),))
        if self.accept("NOT"):
            return Expr("NOT", (self.expression(60),))
        if self.accept("("):
            expr = self.expression()
            self.expect(")")
            return expr
        if self.accept("EXISTS"):
            self.expect("(")
            query = self.query()
            self.expect(")")
            return Expr("EXISTS", value=query)
        if self.accept("DATE") or self.accept("TIMESTAMP"):
            value_token = self.token
            raw = self.expect("LITERAL")
            try:
                value = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                self.error("invalid ISO date/timestamp literal", value_token)
            return literal(value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value)
        if self.accept("INTERVAL"):
            value_token = self.token
            raw = self.expect("LITERAL")
            unit = self.token.kind
            if unit not in ("DAY", "MONTH", "YEAR"):
                self.error("expected DAY, MONTH or YEAR")
            self.pos += 1
            try:
                value = int(raw)
            except (ValueError, TypeError):
                self.error("invalid integral interval", value_token)
            if not isinstance(raw, (int, str)) or (isinstance(raw, str) and not raw.lstrip("+-").isdigit()):
                self.error("invalid integral interval", value_token)
            return Expr("interval", value=(value, unit))
        if self.accept("*"):
            return Expr("star")
        if token.kind in FUNCTIONS:
            self.pos += 1
            self.expect("(")
            distinct = self.accept("DISTINCT")
            args = () if self.token.kind == ")" else self.comma_list(self.expression)
            self.expect(")")
            return Expr("distinct_call" if distinct else "call", args, token.kind)
        if self.accept("IDENT"):
            if self.accept("."):
                if self.accept("*"):
                    return Expr("star", value=token.value)
                return column(self.name(), token.value)
            return column(token.value)
        self.error(f"expected expression, found {token.value!r}")

    def column_definition(self):
        name = self.name()
        kind = self.token.kind
        if kind not in _TYPES:
            self.error("expected a column data type")
        self.pos += 1
        opts = {}
        if self.accept("("):
            size = self.nonnegative_integer()
            if kind == "VARCHAR":
                opts["max_length"] = size
            elif kind in ("DECIMAL", "NUMERIC"):
                opts["precision"] = size
                opts["scale"] = self.nonnegative_integer() if self.accept(",") else 0
            else:
                self.error(f"{kind} does not accept a size")
            self.expect(")")
        nullable, pk, fk = True, False, None
        while True:
            if self.accept("NOT"):
                self.expect("NULL")
                nullable = False
            elif self.accept("NULL"):
                nullable = True
            elif self.accept("PRIMARY"):
                self.expect("KEY")
                pk, nullable = True, False
            elif self.token.kind == "REFERENCES":
                fk = self.foreign_key((name,))
            else:
                break
        return Column(name, "TIMESTAMP" if kind == "DATE" else kind, nullable=nullable, **opts), pk, fk

    def foreign_key(self, columns: tuple[str, ...]) -> ForeignKey:
        self.expect("REFERENCES")
        return ForeignKey(columns, self.name(), self.names())

    def create(self):
        if self.accept("TABLE"):
            name = self.name()
            self.expect("(")
            columns, pk, fks = [], (), []
            while True:
                if self.accept("PRIMARY"):
                    self.expect("KEY")
                    if pk:
                        self.error("multiple primary keys")
                    pk = self.names()
                elif self.accept("FOREIGN"):
                    self.expect("KEY")
                    fks.append(self.foreign_key(self.names()))
                else:
                    col, primary, fk = self.column_definition()
                    columns.append(col)
                    if primary:
                        if pk:
                            self.error("multiple primary keys; use a table-level composite key")
                        pk = (col.name,)
                    if fk:
                        fks.append(fk)
                if not self.accept(","):
                    break
            self.expect(")")
            layout = self.name().lower() if self.accept("LAYOUT") else None
            return CreateTable(name, tuple(columns), pk, tuple(fks), layout)
        unique = self.accept("UNIQUE")
        self.expect("INDEX")
        name = self.name()
        self.expect("ON")
        table, columns = self.name(), self.names()
        kind = self.name().lower() if self.accept("USING") else "auto"
        return CreateIndex(name, table, columns, unique, kind)


def parse(sql: str, params: Sequence | Mapping | None = None) -> Statement:
    """Parse one complete SQL statement, binding literal values at placeholder tokens."""
    return Parser(sql, params).parse()
