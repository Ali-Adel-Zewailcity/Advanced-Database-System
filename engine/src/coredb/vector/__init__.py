"""Fixed-width cosine vectors persisted in native tables."""

from contextlib import nullcontext
from heapq import nsmallest
from math import hypot, isfinite, sumprod
import re
import struct

from ..query import parse
from ..query.ast import Query


def unit(values, dimension):
    values = tuple(float(x) for x in values)
    if len(values) != dimension:
        raise ValueError("wrong vector dimension")
    length = hypot(*values)
    if not isfinite(length) or not length:
        raise ValueError("finite nonzero vector required")
    return tuple(x / length for x in values)


def topk(records, query, k):
    if type(k) is not int or k < 1:
        raise ValueError("positive integer k required")
    scores = ((key, sumprod(values, query)) for key, values in records)
    return nsmallest(k, scores, key=lambda item: (-item[1], item[0]))


class VectorStore:
    def __init__(self, db, name, dimension, model="supplied"):
        if not re.fullmatch("[a-z][a-z0-9_]*", name):
            raise ValueError("use a lowercase collection identifier")
        if type(dimension) is not int or not 1 <= dimension <= 768:
            raise ValueError("dimension must be 1..768")
        self.db, self.name, self.dimension, self.model = db, name, dimension, model
        self.table = "vec_" + name
        self.index = None
        self._generation = None
        self._lists = 12
        self.codec = struct.Struct(f"<{dimension}f")
        if self.table not in db.tables():
            with self._transaction():
                if "vector_catalog" not in db.tables():
                    db.execute(
                        "CREATE TABLE vector_catalog (collection TEXT PRIMARY KEY, dimensions INTEGER, model TEXT)"
                    )
                db.execute(
                    "INSERT INTO vector_catalog VALUES (?, ?, ?)",
                    (name, dimension, model),
                )
                db.execute(
                    f"CREATE TABLE {self.table} (source_id INTEGER PRIMARY KEY, embedding BYTES, metadata TEXT)"
                )
        if db.execute(
            "SELECT dimensions, model FROM vector_catalog WHERE collection = ?", [name]
        ).rows != [(dimension, model)]:
            raise ValueError("collection dimension or model mismatch")

    def _transaction(self):
        return (
            nullcontext()
            if self.db.transaction_manager.current
            else self.db.transaction()
        )

    def upsert(self, key, values, metadata=None):
        packed = self.codec.pack(*unit(values, self.dimension))
        with self._transaction():
            self.delete(key)
            self.db.execute(
                f"INSERT INTO {self.table} VALUES (?, ?, ?)", (key, packed, metadata)
            )

    def delete(self, key):
        return self.db.execute(
            f"DELETE FROM {self.table} WHERE source_id = ?", [key]
        ).rowcount

    def records(self):
        for _, (key, packed) in self.db.table(self.table).scan(
            ["source_id", "embedding"]
        ):
            yield key, unit(self.codec.unpack(packed), self.dimension)

    def _eligible(self, sql, params):
        if sql is None:
            return None
        statement = parse(sql, params)
        if not isinstance(statement, Query):
            raise ValueError("filter must select source ids")
        result = self.db.execute(statement)
        if len(result.columns) != 1:
            raise ValueError("select a single id column")
        return {r[0] for r in result}

    def build(self, lists=12):
        from .ivf import IVF

        manager = self.db.transaction_manager
        if manager.current:
            raise ValueError("build the shared index outside a transaction")
        with manager.gate:
            self.index = IVF(self.records(), lists)
            self._lists = lists
            self._generation = manager.generation
            return self.index

    def search(self, query, k, *, sql=None, params=None, probes=None):
        query = unit(query, self.dimension)
        manager = self.db.transaction_manager
        manager.view()
        with manager.gate:
            eligible = self._eligible(sql, params)
            if probes is not None and not manager.current:
                if self.index is None or self._generation != manager.generation:
                    self.build(self._lists)
                return self.index.search(query, k, probes, eligible)
            return topk(
                (
                    (key, v)
                    for key, v in self.records()
                    if eligible is None or key in eligible
                ),
                query,
                k,
            )
