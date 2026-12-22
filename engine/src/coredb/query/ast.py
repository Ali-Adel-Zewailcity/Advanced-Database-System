"""Immutable syntax trees shared by the SQL parser and object-relational API."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from ..catalog.types import Column
from ..catalog.constraints import ForeignKey


@dataclass(frozen=True, eq=False)
class Expr:
    op: str
    args: tuple[Expr, ...] = ()
    value: Any = None

    def _identity(self):
        value = self.value
        if self.op == "literal":
            if isinstance(value, Decimal):
                value = (Decimal, value.as_tuple())
            elif isinstance(value, float):
                value = (float, value.hex())
            elif isinstance(value, datetime):
                value = (datetime, value.isoformat(), value.fold)
            else:
                value = (type(value), value)
        return self.op, self.args, value

    def __eq__(self, other):
        return isinstance(other, Expr) and self._identity() == other._identity()

    def __hash__(self):
        return hash(self._identity())


def literal(value: Any) -> Expr:
    return Expr("literal", value=value)


def column(name: str, qualifier: str | None = None) -> Expr:
    return Expr("column", value=(qualifier, name))


@dataclass(frozen=True)
class Item:
    expr: Expr
    alias: str | None = None


@dataclass(frozen=True)
class Source:
    table: str
    alias: str | None = None

    @property
    def name(self) -> str:
        return self.alias or self.table


@dataclass(frozen=True)
class Join:
    source: Source
    on: Expr
    kind: str = "INNER"


@dataclass(frozen=True)
class Order:
    expr: Expr
    descending: bool = False


@dataclass(frozen=True)
class Select:
    items: tuple[Item, ...]
    source: Source | None = None
    joins: tuple[Join, ...] = ()
    where: Expr | None = None
    group_by: tuple[Expr, ...] = ()
    having: Expr | None = None
    distinct: bool = False


@dataclass(frozen=True)
class Query:
    select: Select
    unions: tuple[tuple[bool, Select], ...] = ()
    order_by: tuple[Order, ...] = ()
    limit: int | None = None
    offset: int = 0


@dataclass(frozen=True)
class Insert:
    table: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Expr, ...], ...]


@dataclass(frozen=True)
class Update:
    table: str
    assignments: tuple[tuple[str, Expr], ...]
    where: Expr | None = None


@dataclass(frozen=True)
class Delete:
    table: str
    where: Expr | None = None


@dataclass(frozen=True)
class CreateTable:
    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    layout: str | None = None


@dataclass(frozen=True)
class CreateIndex:
    name: str
    table: str
    columns: tuple[str, ...]
    unique: bool = False
    kind: str = "auto"


@dataclass(frozen=True)
class Drop:
    kind: str
    name: str


@dataclass(frozen=True)
class Truncate:
    table: str


@dataclass(frozen=True)
class AlterTable:
    table: str
    action: str
    value: Column | str | tuple[str, ...] | ForeignKey


@dataclass(frozen=True)
class TransactionControl:
    action: str                      # BEGIN | COMMIT | ROLLBACK


Statement = TransactionControl | Query | Insert | Update | Delete | CreateTable | CreateIndex | Drop | Truncate | AlterTable
