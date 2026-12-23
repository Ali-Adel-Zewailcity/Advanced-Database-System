"""Committed versions and pending edits for integer primary-key SQL writes."""

from dataclasses import dataclass

from ..errors import SerializationError
from ..query.ast import Delete, Insert, Update


def point_key(store, statement):
    """Only choose row locking when the key is known before taking a snapshot."""
    if not isinstance(statement, (Insert, Delete, Update)):
        return None
    name = statement.table
    primary, _ = store.constraints(name)
    if len(primary) != 1 or store.object_columns(name):
        return None
    column = primary[0]
    schema = store.table(name).schema
    if schema.columns[schema.index(column)].type != "INTEGER":
        return None
    if isinstance(statement, Insert):
        cols = statement.columns or schema.names
        if (
            len(statement.rows) != 1
            or column not in cols
            or len(statement.rows[0]) != len(cols)
        ):
            return None
        expr = statement.rows[0][cols.index(column)]
    else:
        if isinstance(statement, Update) and any(
            c == column for c, _ in statement.assignments
        ):
            return None
        cond = statement.where
        if cond is None or cond.op != "=":
            return None
        pk, expr = cond.args
        if pk.op != "column" or pk.value[1] != column:
            return None
    if expr.op == "literal" and type(expr.value) is int:
        return name, expr.value
    return None


def lookup(store, key):
    table, value = key
    ids = store._primary_index(table).rids_for((value,))
    return (ids[0], tuple(store.table(table).get(ids[0]))) if ids else (None, None)


@dataclass
class RowVersion:
    creator: int
    born: int
    data: tuple | None  # None is a delete tombstone.
    ended: int | None = None

    def visible(self, snapshot):
        return self.born <= snapshot and (self.ended is None or self.ended > snapshot)


@dataclass
class Edit:
    key: tuple
    before: tuple | None
    after: tuple | None

    def apply(self, store):
        """Re-resolve moving RIDs, then run index and constraint maintenance."""
        rid, actual = lookup(store, self.key)
        if actual != self.before:
            raise SerializationError("row changed since the snapshot")
        table = store.table(self.key[0])
        if rid is None:
            table.insert(self.after)
        elif self.after is None:
            table.delete(rid)
        else:
            table.update(rid, self.after)


class History:
    def __init__(self):
        self.chains = {}
        self.barrier = 0

    def validate(self, key, snapshot):
        chain = self.chains.get(key)
        if snapshot < self.barrier or (chain and not chain[-1].visible(snapshot)):
            raise SerializationError("row changed since the snapshot")

    def publish(self, txn, timestamp):
        if not txn.point_writes:
            # DDL and unbounded writes invalidate all older write snapshots.
            self.barrier = timestamp
            self.chains.clear()
            return
        for edit in txn.edits:
            chain = self.chains.setdefault(edit.key, [])
            if not chain:
                chain.append(RowVersion(0, self.barrier, edit.before))
            if chain[-1].born == timestamp:
                chain[-1].data = edit.after
            else:
                chain[-1].ended = timestamp
                chain.append(RowVersion(txn.transaction_id, timestamp, edit.after))

    def collect(self, oldest):
        # Current values live in the heap. Retain chains only for older readers.
        for key, chain in list(self.chains.items()):
            if chain[-1].born <= oldest:
                del self.chains[key]
            else:
                while chain[0].ended is not None and chain[0].ended <= oldest:
                    chain.pop(0)
