"""Order-preserving keys, composite keys, and literal -> storage-value normalisation."""
import datetime as dt
import math
import operator
import random
from decimal import Decimal

import pytest

from coredb import Column, Schema
from coredb.errors import KeyTooLargeError, SchemaError
from coredb.index.keys import (ALL_ROWS, NO_ROWS, KeyCodec, compare_storage, max_key_bytes,
                               normalize_bound, prefix_successor)

OPS = {"=": operator.eq, "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def codec(*cols, page_size=4096):
    s = Schema(list(cols))
    return KeyCodec(s, [c.name for c in cols], page_size)


def ordered(c, values):
    """encode each storage-value tuple; sorting by key must sort by value."""
    keyed = [(c.encode_storage(v), v) for v in values]
    by_key = [v for _, v in sorted(keyed, key=lambda kv: kv[0])]
    return by_key, sorted(values)


def test_integer_keys_sort_like_integers():
    rnd = random.Random(1)
    vals = [(v,) for v in [-(1 << 63), (1 << 63) - 1, 0, -1, 1] + [rnd.randint(-10**12, 10**12) for _ in range(500)]]
    a, b = ordered(codec(Column("a", "INTEGER")), vals)
    assert a == b


def test_float_keys_sort_like_floats():
    rnd = random.Random(2)
    vals = [(v,) for v in [-math.inf, math.inf, 0.0, 1e-300, -1e-300, 1.5, -1.5, 1e300, -1e300]
            + [rnd.uniform(-1e6, 1e6) for _ in range(500)]]
    a, b = ordered(codec(Column("f", "FLOAT")), vals)
    assert a == b


def test_negative_zero_and_zero_are_one_key():
    c = codec(Column("f", "FLOAT"))
    assert c.encode_storage((-0.0,)) == c.encode_storage((0.0,))


def test_text_keys_sort_like_strings_including_nul_and_prefixes():
    rnd = random.Random(3)
    alphabet = "ab\x00\x01\xff é"
    vals = [("".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 6))),) for _ in range(800)]
    c = codec(Column("s", "TEXT"))
    keyed = sorted(vals, key=lambda v: c.encode_storage(v))
    # encoded order must equal UTF-8 byte order of the values
    assert keyed == sorted(vals, key=lambda v: v[0].encode("utf-8"))


def test_bytes_and_bool_keys():
    c = codec(Column("b", "BYTES"))
    vals = [(bytes(rnd),) for rnd in ([0], [0, 0], [0, 1], [1], [], [255], [0, 255, 0])]
    a, b = ordered(c, vals)
    assert a == b
    cb = codec(Column("x", "BOOLEAN"))
    assert cb.encode_storage((False,)) < cb.encode_storage((True,))


def test_composite_keys_sort_like_tuples():
    rnd = random.Random(4)
    c = codec(Column("s", "VARCHAR", max_length=20), Column("n", "INTEGER"), Column("f", "FLOAT"))
    vals = [("".join(rnd.choice("ab\x00") for _ in range(rnd.randint(0, 3))), rnd.randint(-3, 3),
             rnd.choice([-1.0, 0.0, 2.5])) for _ in range(600)]
    keyed = sorted(vals, key=lambda v: c.encode_storage(v))
    assert [(s.encode(), n, f) for s, n, f in keyed] == sorted((s.encode(), n, f) for s, n, f in vals)


def test_components_are_prefix_free_so_prefix_ranges_work():
    c = codec(Column("s", "TEXT"), Column("n", "INTEGER"))
    prefix = c.encode_component(0, "ab")
    hi = prefix_successor(prefix)
    inside = [("ab", n) for n in (-5, 0, 5)]
    outside = [("a", 1), ("ab\x00", 1), ("abc", 1), ("b", 1)]
    for v in inside:
        assert prefix <= c.encode_storage(v) < hi
    for v in outside:
        assert not prefix <= c.encode_storage(v) < hi


def test_prefix_successor():
    assert prefix_successor(b"ab") == b"ac"
    assert prefix_successor(b"a\xff\xff") == b"b"
    assert prefix_successor(b"\xff\xff") is None
    assert prefix_successor(b"") is None


def test_null_and_nan_are_not_indexed():
    c = codec(Column("a", "INTEGER"), Column("f", "FLOAT"))
    assert c.encode_storage((1, None)) is None
    assert c.encode_storage((None, 1.0)) is None
    assert c.encode_storage((1, math.nan)) is None
    assert c.key_for_row((None, 1.0)) is None


def test_key_for_row_uses_the_storage_form():
    c = codec(Column("p", "DECIMAL", precision=12, scale=2), Column("t", "TIMESTAMP"))
    k1 = c.key_for_row((Decimal("19.99"), dt.datetime(2024, 1, 2, tzinfo=dt.timezone.utc)))
    k2 = c.key_for_row(("19.99", dt.datetime(2024, 1, 2)))            # same values, other python forms
    assert k1 == k2
    assert c.key_for_row((Decimal("19.98"), dt.datetime(2024, 1, 2))) < k1


def test_key_too_large_is_rejected():
    c = codec(Column("t", "TEXT"))
    limit = max_key_bytes(4096)
    c.encode_storage(("x" * (limit - 2),))                            # fits (2 terminator bytes)
    with pytest.raises(KeyTooLargeError):
        c.encode_storage(("x" * limit,))
    small = codec(Column("t", "TEXT"), page_size=256)
    with pytest.raises(KeyTooLargeError):
        small.encode_storage(("x" * 100,))


def test_duplicate_or_missing_index_columns_are_rejected():
    s = Schema([Column("a", "INTEGER")])
    with pytest.raises(SchemaError):
        KeyCodec(s, ["a", "a"])
    with pytest.raises(SchemaError):
        KeyCodec(s, [])
    with pytest.raises(SchemaError):
        KeyCodec(s, ["nope"])


# ---- literal normalisation -------------------------------------------------------------
@pytest.mark.parametrize("op,lit,expected", [
    ("=", 3, ("=", 3)), ("=", 3.5, NO_ROWS), ("=", Decimal("3.0"), ("=", 3)),
    ("<", 3.5, ("<=", 3)), ("<=", 3.5, ("<=", 3)), (">", 3.5, (">=", 4)), (">=", 3.5, (">=", 4)),
    ("<", 3, ("<", 3)), (">", -3.5, (">=", -3)), ("<", -3.5, ("<=", -4)),
    ("<", 10**30, ALL_ROWS), (">", 10**30, NO_ROWS), ("=", 10**30, NO_ROWS),
    ("<", -10**30, NO_ROWS), (">", -10**30, ALL_ROWS), ("=", None, NO_ROWS),
    ("<", math.inf, ALL_ROWS), (">", math.inf, NO_ROWS), (">", -math.inf, ALL_ROWS), ("=", math.nan, NO_ROWS),
])
def test_integer_column_bounds(op, lit, expected):
    assert normalize_bound(Column("a", "INTEGER"), op, lit) == expected


@pytest.mark.parametrize("op,lit,expected", [
    ("=", 20, ("=", 2000)), ("=", 19.99, ("=", 1999)), ("=", Decimal("19.990"), ("=", 1999)),
    ("=", Decimal("19.999"), NO_ROWS), ("<", Decimal("19.999"), ("<=", 1999)),
    (">", Decimal("19.999"), (">=", 2000)), (">=", 1, (">=", 100)),
])
def test_decimal_column_bounds_use_the_scale(op, lit, expected):
    assert normalize_bound(Column("p", "DECIMAL", precision=12, scale=2), op, lit) == expected


def test_other_column_bounds():
    assert normalize_bound(Column("f", "FLOAT"), ">", 3) == (">", 3.0)
    assert normalize_bound(Column("f", "FLOAT"), "<", Decimal("2.5")) == ("<", 2.5)
    assert normalize_bound(Column("f", "FLOAT"), "<", math.nan) == NO_ROWS
    assert normalize_bound(Column("s", "VARCHAR", max_length=5), "=", "much longer than five") == ("=", "much longer than five")
    assert normalize_bound(Column("b", "BOOLEAN"), "=", 1) == ("=", True)
    ts = dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc)
    micro = (ts - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)) // dt.timedelta(microseconds=1)
    assert normalize_bound(Column("t", "TIMESTAMP"), ">=", ts) == (">=", micro)
    assert normalize_bound(Column("t", "TIMESTAMP"), ">=", micro) == (">=", micro)
    assert normalize_bound(Column("y", "BYTES"), "=", b"ab") == ("=", b"ab")


@pytest.mark.parametrize("col,lit", [
    (Column("a", "INTEGER"), "text"), (Column("s", "TEXT"), 5), (Column("t", "TIMESTAMP"), 1.5),
    (Column("b", "BOOLEAN"), 2), (Column("y", "BYTES"), "str"), (Column("f", "FLOAT"), b"x"),
])
def test_type_mismatch_is_an_error(col, lit):
    with pytest.raises(SchemaError):
        normalize_bound(col, "=", lit)


def test_unsupported_operator_is_an_error():
    with pytest.raises(SchemaError):
        normalize_bound(Column("a", "INTEGER"), "!=", 1)


def exact(stored_dec, op, lit_dec):
    return OPS[op](stored_dec, lit_dec)


@pytest.mark.parametrize("col", [Column("a", "INTEGER"), Column("p", "DECIMAL", precision=12, scale=2)])
def test_normalised_comparison_equals_exact_numeric_comparison(col):
    """A scan of storage values and an index range both use the normalised bound; it must agree with
    comparing the real numbers (this is what keeps an indexed query equal to a full scan)."""
    rnd = random.Random(7)
    scale = col.scale or 0
    stored = [rnd.randint(-300, 300) for _ in range(120)]
    lits = [0, 3, -4, 2.5, -2.5, 19.99, 20, Decimal("0.005"), Decimal("1.999"), Decimal("-1.001"),
            10**25, -10**25, 3.0, 0.1]
    for lit in lits:
        lit_dec = Decimal(repr(lit)) if isinstance(lit, float) else Decimal(lit)
        for op in OPS:
            nb = normalize_bound(col, op, lit)
            for s in stored:
                want = exact(Decimal(s).scaleb(-scale), op, lit_dec)
                if nb == NO_ROWS:
                    got = False
                elif nb == ALL_ROWS:
                    got = True
                else:
                    got = compare_storage(s, nb[0], nb[1])
                assert got == want, (col.type, op, lit, s)


def test_compare_storage_null_is_false():
    assert compare_storage(None, "=", 1) is False
    assert compare_storage(5, ">", 3) and not compare_storage(5, "<", 3)
