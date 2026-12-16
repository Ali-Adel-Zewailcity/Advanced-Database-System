"""Order-preserving index keys.

An index key is a byte string whose lexicographic order equals the order of the
column values, so both index structures only ever compare ``bytes``.

Encoding of one component (always built from the column's *storage* value, i.e.
what ``Column.to_storage`` returns, so DECIMAL is an exact scaled integer and
TIMESTAMP is an integer number of microseconds - never a float):

    INTEGER / DECIMAL / TIMESTAMP   8 bytes big-endian of (value + 2**63)
    BOOLEAN                         1 byte
    FLOAT                           8 bytes, IEEE-754 bits transformed to sort as unsigned
    VARCHAR / TEXT / BYTES          bytes with 00 -> 00 FF, terminated by 00 01

Every component encoding is prefix-free, so a composite key is the plain
concatenation of its components and "all keys that start with these leading
columns" is a contiguous key range.

Rows with a NULL (or NaN) in any key column are not indexed; none of the index
predicates (=, <, <=, >, >=, BETWEEN) can be true for such a row, so a full scan
and an index scan still return the same rows.
"""
from __future__ import annotations

import datetime as _dt
import math
import struct
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Optional, Sequence, Tuple, Union

from ..catalog.schema import Schema
from ..catalog.types import Column, DataType
from ..errors import KeyTooLargeError, SchemaError

_U64 = struct.Struct(">Q")
_INT_MIN, _INT_MAX = -(1 << 63), (1 << 63) - 1
_MASK = (1 << 64) - 1

NO_ROWS = "NO_ROWS"        # the predicate can never be true
ALL_ROWS = "ALL_ROWS"      # the predicate is true for every non-NULL value

_INT_LIKE = (DataType.INTEGER, DataType.DECIMAL, DataType.TIMESTAMP)
_TEXT_LIKE = (DataType.VARCHAR, DataType.TEXT)


def max_key_bytes(page_size: int) -> int:
    """Largest encoded key accepted by the B+ Tree: at least four entries always fit in a page."""
    return (page_size - 16) // 4 - 16


# ---- component encoders ------------------------------------------------------------
def _enc_int(v: int) -> bytes:
    return _U64.pack(v - _INT_MIN)


def _enc_bool(v: bool) -> bytes:
    return b"\x01" if v else b"\x00"


def _enc_float(v: float) -> bytes:
    if v == 0.0:
        v = 0.0                                  # -0.0 and 0.0 are the same key
    bits = _U64.unpack(struct.pack(">d", v))[0]
    bits = (~bits & _MASK) if bits >> 63 else (bits | (1 << 63))
    return _U64.pack(bits)


def _enc_var(v: Union[str, bytes]) -> bytes:
    raw = v.encode("utf-8") if isinstance(v, str) else bytes(v)
    return raw.replace(b"\x00", b"\x00\xff") + b"\x00\x01"


def _encoder_for(column: Column):
    t = column.type
    if t in _INT_LIKE:
        return _enc_int
    if t is DataType.BOOLEAN:
        return _enc_bool
    if t is DataType.FLOAT:
        return _enc_float
    return _enc_var


def prefix_successor(prefix: bytes) -> Optional[bytes]:
    """Smallest byte string greater than every string that starts with `prefix` (None: no such bound)."""
    p = bytearray(prefix)
    while p and p[-1] == 0xFF:
        p.pop()
    if not p:
        return None
    p[-1] += 1
    return bytes(p)


class KeyCodec:
    """Builds index keys for a list of columns of one table."""

    def __init__(self, schema: Schema, column_names: Sequence[str], page_size: int = 4096):
        if not column_names:
            raise SchemaError("an index needs at least one column")
        if len(set(column_names)) != len(column_names):
            raise SchemaError("duplicate column in index")
        self.column_names = tuple(column_names)
        self.positions = tuple(schema.index(n) for n in column_names)
        self.columns = tuple(schema.columns[i] for i in self.positions)
        self._encoders = tuple(_encoder_for(c) for c in self.columns)
        self.max_bytes = max_key_bytes(page_size)

    def __len__(self) -> int:
        return len(self.columns)

    def encode_component(self, i: int, storage_value: Any) -> bytes:
        return self._encoders[i](storage_value)

    def encode_storage(self, values: Sequence[Any]) -> Optional[bytes]:
        """Key of storage values; None when a value is NULL / NaN (such rows are not indexed)."""
        parts = []
        for enc, v in zip(self._encoders, values):
            if v is None or (isinstance(v, float) and v != v):
                return None
            parts.append(enc(v))
        key = b"".join(parts)
        if len(key) > self.max_bytes:
            raise KeyTooLargeError(
                f"index key of {len(key)} bytes exceeds the {self.max_bytes}-byte limit "
                f"(columns {', '.join(self.column_names)})")
        return key

    def key_for_row(self, row: Sequence[Any]) -> Optional[bytes]:
        """Key of a row given with python values (the same form `insert` / `get` use)."""
        vals = []
        for pos, col in zip(self.positions, self.columns):
            v = row[pos]
            vals.append(None if v is None else col.to_storage(v))
        return self.encode_storage(vals)


# ---- query literals -> storage values ---------------------------------------------
def _as_decimal(value: Any) -> Union[Decimal, str]:
    """Exact Decimal of a numeric literal, or NO_ROWS for NaN."""
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return NO_ROWS if value != value else Decimal(repr(value))
    if isinstance(value, Decimal):
        return NO_ROWS if value.is_nan() else value
    raise SchemaError(f"cannot compare a number column with {value!r}")


def _int_bound(op: str, d: Decimal) -> Union[Tuple[str, int], str]:
    """Turn `column <op> d` over integers into an equivalent bound on an integer."""
    if d.is_infinite():
        pos = d > 0
        if op in ("<", "<="):
            return ALL_ROWS if pos else NO_ROWS
        return NO_ROWS if pos else ALL_ROWS if op in (">", ">=") else NO_ROWS
    fl = int(d.to_integral_value(rounding=ROUND_FLOOR))
    cl = int(d.to_integral_value(rounding=ROUND_CEILING))
    integral = fl == cl
    if op == "=":
        if not integral:
            return NO_ROWS
        op2, v = "=", fl
    elif op == "<":
        op2, v = ("<", fl) if integral else ("<=", fl)
    elif op == "<=":
        op2, v = "<=", fl
    elif op == ">":
        op2, v = (">", cl) if integral else (">=", cl)
    elif op == ">=":
        op2, v = ">=", cl
    else:
        raise SchemaError(f"operator {op!r} cannot be answered by an index")
    if v > _INT_MAX:
        return ALL_ROWS if op2 in ("<", "<=") else NO_ROWS
    if v < _INT_MIN:
        return ALL_ROWS if op2 in (">", ">=") else NO_ROWS
    return op2, v


def normalize_bound(column: Column, op: str, value: Any) -> Union[Tuple[str, Any], str]:
    """Rewrite `column <op> value` as `storage_value <op'> v'` that is exactly equivalent.

    Returns (op', v'), NO_ROWS or ALL_ROWS.  The returned storage value is what the
    column really stores, so both an index scan and a scan of the table can compare
    it directly and always agree (an integer literal against a DECIMAL column, 3.5
    against an INTEGER column, 19.999 against DECIMAL(12,2) ... are all handled here).
    """
    if op not in ("=", "<", "<=", ">", ">="):
        raise SchemaError(f"operator {op!r} cannot be answered by an index")
    if value is None:
        return NO_ROWS                              # comparison with NULL is never true
    t = column.type
    if t is DataType.INTEGER or t is DataType.DECIMAL:
        d = _as_decimal(value)
        if d == NO_ROWS:
            return NO_ROWS
        if t is DataType.DECIMAL and not d.is_infinite():
            d = d.scaleb(column.scale)
        return _int_bound(op, d)
    if t is DataType.TIMESTAMP:
        if isinstance(value, _dt.datetime):
            return _int_bound(op, Decimal(column.to_storage(value)))
        if isinstance(value, int) and not isinstance(value, bool):
            return _int_bound(op, Decimal(value))
        raise SchemaError(f"cannot compare a TIMESTAMP column with {value!r}")
    if t is DataType.FLOAT:
        d = _as_decimal(value)
        if d == NO_ROWS:
            return NO_ROWS
        try:
            return op, float(d)
        except OverflowError:
            return op, math.inf if d > 0 else -math.inf
    if t is DataType.BOOLEAN:
        if isinstance(value, bool) or (isinstance(value, int) and value in (0, 1)):
            return op, bool(value)
        raise SchemaError(f"cannot compare a BOOLEAN column with {value!r}")
    if t in _TEXT_LIKE:
        if isinstance(value, str):
            return op, value
        raise SchemaError(f"cannot compare a text column with {value!r}")
    if isinstance(value, (bytes, bytearray)):
        return op, bytes(value)
    raise SchemaError(f"cannot compare a BYTES column with {value!r}")


def compare_storage(stored: Any, op: str, bound: Any) -> bool:
    """Evaluate `stored <op> bound` on storage values (used by full scans so they match index scans)."""
    if stored is None:
        return False
    if op == "=":
        return stored == bound
    if op == "<":
        return stored < bound
    if op == "<=":
        return stored <= bound
    if op == ">":
        return stored > bound
    if op == ">=":
        return stored >= bound
    raise SchemaError(f"unsupported operator {op!r}")
