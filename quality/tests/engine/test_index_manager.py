"""Index manager, IndexedTable and Database: an index scan always equals a full scan, indexes stay
consistent through insert / update / delete (NSM and DSM), survive a restart, and are rebuilt after
an unclean shutdown."""
import datetime as dt
import math
import os
import random
from decimal import Decimal

import pytest

from coredb import Column, Config, Database, WorkloadProfile
from coredb.errors import (CatalogError, DuplicateKeyError, IndexOperationError, KeyTooLargeError,
                           RecordNotFoundError, SchemaError)
from coredb.index import IndexSelectionPolicy, RidCodec
from coredb.index.keys import ALL_ROWS, NO_ROWS, compare_storage, normalize_bound

SCHEMA = [Column("id", "INTEGER", nullable=False), Column("a", "INTEGER"),
          Column("p", "DECIMAL", precision=12, scale=2), Column("f", "FLOAT"),
          Column("s", "VARCHAR", max_length=30), Column("t", "TIMESTAMP")]
EPOCH = dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc)
WORDS = ["a", "b", "item5", "m", "zz", "", "item50", "item6"]


def make_row(rnd, i):
    return (i,
            None if rnd.random() < 0.1 else rnd.randint(-10, 10),
            None if rnd.random() < 0.1 else Decimal(rnd.randint(-500, 500)) / 4,
            None if rnd.random() < 0.1 else (math.nan if rnd.random() < 0.05 else rnd.uniform(-5, 5)),
            None if rnd.random() < 0.1 else rnd.choice(WORDS),
            None if rnd.random() < 0.1 else EPOCH + dt.timedelta(days=rnd.randint(0, 60)))


LITERALS = {
    "a": [-5, 0, 3, 2.5, Decimal("3.0"), 10 ** 20, -10 ** 20, 7.0, None, -0.5],
    "p": [0, 19.99, 20, Decimal("19.999"), 5, 100, 0.5, Decimal("-1"), Decimal("12.25"), 1e30],
    "f": [0, 1.5, -2, 3, Decimal("0.25"), 1e10, math.nan, math.inf, -math.inf],
    "s": ["a", "m", "zz", "", "item5", "item", "zzz", "\x00"],
    "t": [EPOCH + dt.timedelta(days=d) for d in (0, 5, 30, 59, 61, -3)],
}


def full_scan(table, column, conditions):
    """Reference answer: compare the stored values of every row with the normalised bounds."""
    pos = table.schema.index(column)
    col = table.schema.columns[pos]
    bounds = [normalize_bound(col, op, lit) for op, lit in conditions]
    out = set()
    for rid, row in table.scan():
        v = row[pos]
        if v is None:
            continue
        s = col.to_storage(v)
        ok = True
        for nb in bounds:
            if nb == NO_ROWS or (nb != ALL_ROWS and not compare_storage(s, nb[0], nb[1])):
                ok = False
        if ok:
            out.add(rid)
    return out


@pytest.fixture
def cfg():
    return Config(buffer_frames=32)


@pytest.fixture
def db(dbfile, cfg):
    d = Database(dbfile, cfg)
    yield d
    d.close()


def same(pairs):
    """{rid: row} that compares equal even when a row holds NaN (nan != nan)."""
    return {rid: repr(row) for rid, row in pairs}


def fill(table, n, seed=1, start=0):
    rnd = random.Random(seed)
    return [table.insert(make_row(rnd, i)) for i in range(start, start + n)]


# ---- an index scan equals a full scan --------------------------------------------------------
@pytest.mark.parametrize("layout", ["nsm", "dsm"])
@pytest.mark.parametrize("kind", ["btree", "lsm"])
def test_index_scan_equals_full_scan(db, layout, kind):
    t = db.create_table("t", SCHEMA, layout=layout)
    fill(t, 250, seed=1)
    names = {c: db.create_index("t", c, name=f"i_{c}", kind=kind) for c in LITERALS}
    fill(t, 250, seed=2, start=250)                       # these rows are indexed by the maintenance path
    rnd = random.Random(5)
    ops = ["=", "<", "<=", ">", ">="]
    checked = 0
    for c, lits in LITERALS.items():
        for _ in range(120):
            conds = [(rnd.choice(ops), rnd.choice(lits)) for _ in range(rnd.choice([1, 1, 2]))]
            try:
                want = full_scan(t, c, conds)
            except SchemaError:
                with pytest.raises(SchemaError):
                    t.index_scan(names[c], conditions=conds)
                continue
            got = t.index_scan(names[c], conditions=conds)
            assert sorted(got) == sorted(want), (c, conds)
            assert len(got) == len(set(got))
            checked += 1
    assert checked > 300


def test_results_come_back_in_key_order_and_reverse(db):
    t = db.create_table("t", SCHEMA)
    fill(t, 300)
    n = db.create_index("t", "p")
    asc = t.index_scan(n, conditions=[(">=", -1000)])
    keys = [t.get(r)[2] for r in asc]
    assert keys == sorted(keys) and len(asc) == sum(1 for _, row in t.scan() if row[2] is not None)
    assert t.index_scan(n, conditions=[(">=", -1000)], reverse=True) == asc[::-1]


def test_equality_range_and_prefix_on_a_composite_index(db):
    t = db.create_table("t", SCHEMA)
    fill(t, 400)
    n = db.create_index("t", ["s", "a"])
    rows = {rid: row for rid, row in t.scan()}
    want = lambda pred: sorted(r for r, row in rows.items() if row[4] is not None and row[1] is not None and pred(row))
    assert sorted(t.index_scan(n, equals=["m", 3])) == want(lambda r: r[4] == "m" and r[1] == 3)
    assert sorted(t.index_scan(n, equals=["m"])) == want(lambda r: r[4] == "m")
    assert sorted(t.index_scan(n, equals=["m"], conditions=[(">", 2), ("<=", 6)])) == \
        want(lambda r: r[4] == "m" and 2 < r[1] <= 6)
    # a prefix must not match longer strings that merely start the same way
    assert sorted(t.index_scan(n, equals=["item5"])) == want(lambda r: r[4] == "item5")
    assert t.index_scan(n, equals=["m", 2.5]) == []              # 2.5 is not an integer
    assert t.index_scan(n, equals=["no such"]) == []
    assert t.index_estimate(n, equals=["m"]) >= 0
    with pytest.raises(IndexOperationError):
        t.index_scan(n, equals=["m", 1, 2])


def test_literal_of_another_numeric_type_matches_a_full_scan(db):
    t = db.create_table("t", [Column("id", "INTEGER", nullable=False), Column("price", "DECIMAL", precision=12, scale=2)])
    for i, p in enumerate(["19.99", "20.00", "20.01", "5.50"]):
        t.insert((i, Decimal(p)))
    n = db.create_index("t", "price")
    prices = lambda rids: sorted(t.get(r)[1] for r in rids)
    assert prices(t.index_scan(n, conditions=[("=", 20)])) == [Decimal("20.00")]          # int literal
    assert prices(t.index_scan(n, conditions=[("=", 20.0)])) == [Decimal("20.00")]        # float literal
    assert prices(t.index_scan(n, conditions=[(">", 20)])) == [Decimal("20.01")]
    assert prices(t.index_scan(n, conditions=[("<", 19.995)])) == [Decimal("5.50"), Decimal("19.99")]
    assert t.index_scan(n, conditions=[("=", Decimal("19.999"))]) == []                   # not representable


# ---- maintenance ----------------------------------------------------------------------------------
def test_no_write_path_can_bypass_the_indexes(db):
    t = db.create_table("t", SCHEMA)
    n = db.create_index("t", "a", kind="btree")
    n2 = db.create_index("t", "a", name="a_lsm", kind="lsm")
    rid = db.table("t").insert((1, 7, None, None, None, None))        # via a table fetched again
    assert t.index_scan(n, equals=[7]) == t.index_scan(n2, equals=[7]) == [rid]
    t.insert_many([(2, 7, None, None, None, None), (3, 8, None, None, None, None)])
    assert len(t.index_scan(n, equals=[7])) == 2 and len(t.index_scan(n2, equals=[8])) == 1


@pytest.mark.parametrize("kind", ["btree", "lsm"])
def test_random_dml_keeps_every_index_equal_to_the_table(dbfile, kind):
    cfg = Config(buffer_frames=24, page_size=1024)
    schema = [Column("id", "INTEGER", nullable=False), Column("k", "INTEGER"), Column("note", "TEXT")]
    with Database(dbfile, cfg) as db:
        t = db.create_table("t", schema)
        names = [db.create_index("t", "k", kind=kind), db.create_index("t", ["k", "id"], name="kid", kind=kind)]
        rnd = random.Random(9)
        model = {}                                                 # rid -> row
        next_id = 0

        def check():
            assert same(t.scan()) == same(model.items())
            for n in names:
                everything = t.index_scan(n, conditions=[(">=", -10 ** 9)]) if n == names[0] else None
                if everything is not None:
                    assert sorted(everything) == sorted(r for r, row in model.items() if row[1] is not None)
            for kv in range(-3, 6):
                want = sorted(r for r, row in model.items() if row[1] == kv)
                assert sorted(t.index_scan(names[0], equals=[kv])) == want
                assert sorted(t.index_scan(names[1], equals=[kv])) == want

        for step in range(900):
            r = rnd.random()
            if r < 0.45 or len(model) < 5:
                row = (next_id, None if rnd.random() < 0.1 else rnd.randint(-3, 5), "x" * rnd.randint(10, 300))
                next_id += 1
                model[t.insert(row)] = row
            elif r < 0.75:
                rid = rnd.choice(sorted(model))
                old = model[rid]
                row = (old[0], None if rnd.random() < 0.1 else rnd.randint(-3, 5), "y" * rnd.randint(10, 700))
                new_rid = t.update(rid, row)                       # a longer note can move the row
                del model[rid]
                model[new_rid] = row
            else:
                rid = rnd.choice(sorted(model))
                t.delete(rid)
                del model[rid]
            if step % 60 == 0:
                check()
        check()
        assert db.table("t").inner.count() == len(model)


def test_a_reused_slot_never_returns_the_old_key(db):
    t = db.create_table("t", SCHEMA)
    n = db.create_index("t", "a")
    rids = [t.insert((i, i, None, None, None, None)) for i in range(5)]
    t.delete(rids[2])
    assert t.index_scan(n, equals=[2]) == []
    new = t.insert((99, 42, None, None, None, None))                 # NSM reuses the freed slot
    assert t.index_scan(n, equals=[2]) == []
    assert t.index_scan(n, equals=[42]) == [new]
    assert t.get(new)[0] == 99
    if new == rids[2]:
        assert t.index_scan(n, equals=[42]) == [rids[2]]


def test_unique_violations_leave_no_row_and_no_entry(db):
    t = db.create_table("t", SCHEMA)
    n = db.create_index("t", "id", unique=True)
    other = db.create_index("t", "a", kind="lsm")
    r1 = t.insert((1, 10, None, None, None, None))
    r2 = t.insert((2, 20, None, None, None, None))
    before = (t.count(), db.index_info()[0]["statistics"]["entries"])
    with pytest.raises(DuplicateKeyError):
        t.insert((1, 30, None, None, None, None))
    assert t.count() == before[0] and t.index_scan(other, equals=[30]) == []     # no row, no entry anywhere
    with pytest.raises(DuplicateKeyError):
        t.update(r2, (1, 20, None, None, None, None))                            # would collide with id 1
    assert t.get(r2)[0] == 2 and t.index_scan(n, equals=[2]) == [r2] and t.index_scan(n, equals=[1]) == [r1]
    assert t.update(r2, (2, 25, None, None, None, None)) == r2                   # same unique key is fine
    assert t.index_scan(other, equals=[20]) == [] and t.index_scan(other, equals=[25]) == [r2]
    t.delete(r1)
    t.insert((1, 11, None, None, None, None))                                    # the key is free again
    assert t.count() == 2
    t.insert((7, None, None, None, None, None))                                  # NULLs in the other columns


def test_nulls_are_not_indexed(db):
    t = db.create_table("t", SCHEMA)
    n = db.create_index("t", "a")
    t.insert((1, None, None, None, None, None))
    r = t.insert((2, 5, None, None, None, None))
    assert db.index_info()[0]["statistics"]["entries"] == 1
    assert t.index_scan(n, equals=[None]) == []
    assert t.index_scan(n, conditions=[(">=", -100)]) == [r]
    t.update(r, (2, None, None, None, None, None))
    assert db.index_info()[0]["statistics"]["entries"] == 0


def test_a_key_that_is_too_large_is_rejected_before_the_row_is_written(db):
    t = db.create_table("t", [Column("id", "INTEGER", nullable=False), Column("body", "TEXT")])
    n = db.create_index("t", "body")
    t.insert((1, "fine"))
    with pytest.raises(KeyTooLargeError):
        t.insert((2, "x" * 2000))
    assert t.count() == 1
    r = t.insert((3, "ok"))
    with pytest.raises(KeyTooLargeError):
        t.update(r, (3, "x" * 2000))
    assert t.get(r) == (3, "ok") and t.index_scan(n, equals=["ok"]) == [r]
    with pytest.raises(SchemaError):
        t.insert((4, 123))                                           # bad value: nothing written
    assert t.count() == 2


def test_missing_row_errors_are_unchanged(db):
    t = db.create_table("t", SCHEMA)
    db.create_index("t", "a")
    r = t.insert((1, 1, None, None, None, None))
    t.delete(r)
    with pytest.raises(RecordNotFoundError):
        t.delete(r)
    with pytest.raises(RecordNotFoundError):
        t.update(r, (1, 2, None, None, None, None))


# ---- persistence and recovery ---------------------------------------------------------------------------
def test_indexes_survive_close_and_reopen_without_being_rebuilt(dbfile, cfg):
    rnd = random.Random(4)
    with Database(dbfile, cfg) as db:
        t = db.create_table("t", SCHEMA)
        fill(t, 400)
        db.create_index("t", "a", name="ia", kind="btree")
        db.create_index("t", "p", name="ip", kind="lsm", memtable_bytes=2000)
        db.create_index("t", ["s", "id"], name="isid", unique=True)
        fill(t, 300, seed=2, start=400)
        for r in rnd.sample(sorted(rid for rid, _ in t.scan()), 100):
            t.delete(r)
        expected = {n: sorted(t.index_scan(n, conditions=[(">=", -10 ** 6)])) for n in ("ia", "ip")}
        rows = same(t.scan())
    with Database(dbfile, cfg) as db:
        assert [i["name"] for i in db.index_info()] == ["ia", "ip", "isid"]
        assert all(m["counters"]["inserts"] == 0 for m in db.indexes.stats().values())     # opened, not rebuilt
        t = db.table("t")
        assert same(t.scan()) == rows
        for n in ("ia", "ip"):
            assert sorted(t.index_scan(n, conditions=[(">=", -10 ** 6)])) == expected[n]
        assert db.index_info()[2]["unique"] is True
        r = t.insert((10_000, 1, None, None, "unique-s", None))
        assert t.index_scan("isid", equals=["unique-s", 10_000]) == [r]
        with pytest.raises(DuplicateKeyError):
            t.insert((10_000, 1, None, None, "unique-s", None))
        assert not os.path.exists(dbfile + ".idx") or os.listdir(dbfile + ".idx") == ["ip"]


def crash(db):
    """Stop without closing: nothing but what was already written reaches the files."""
    for m in db.indexes._by_name.values():
        if m.kind == "lsm":
            m.index._wal.close()
    db.disk._f.close()


def test_unclean_shutdown_rebuilds_every_index(dbfile, cfg):
    db = Database(dbfile, cfg)
    t = db.create_table("t", SCHEMA)
    fill(t, 200)
    db.create_index("t", "a", name="ia", kind="btree")
    db.create_index("t", "p", name="ip", kind="lsm")
    db.checkpoint()
    extra = t.inner.insert((9999, 77, Decimal("77.77"), None, None, None))     # bypasses the indexes on purpose
    t.inner.flush_meta()
    db.pool.checkpoint()
    crash(db)

    db2 = Database(dbfile, cfg)
    t2 = db2.table("t")
    assert t2.index_scan("ia", equals=[77]) == [extra]                        # the index was rebuilt from the table
    assert t2.index_scan("ip", equals=[Decimal("77.77")]) == [extra]
    assert all(m["counters"]["inserts"] > 0 for m in db2.indexes.stats().values())
    assert sorted(t2.index_scan("ia", conditions=[(">=", -100)])) == \
        sorted(r for r, row in t2.scan() if row[1] is not None)
    db2.close()
    db3 = Database(dbfile, cfg)                                               # a clean close: no rebuild this time
    assert all(m["counters"]["inserts"] == 0 for m in db3.indexes.stats().values())
    assert db3.table("t").index_scan("ia", equals=[77]) == [extra]
    db3.close()


def test_a_missing_lsm_directory_is_rebuilt_on_open(dbfile, cfg):
    import shutil
    with Database(dbfile, cfg) as db:
        t = db.create_table("t", SCHEMA)
        fill(t, 100)
        db.create_index("t", "a", name="ia", kind="lsm")
        want = sorted(db.table("t").index_scan("ia", equals=[3]))
    shutil.rmtree(dbfile + ".idx")
    with Database(dbfile, cfg) as db:
        assert sorted(db.table("t").index_scan("ia", equals=[3])) == want


def test_drop_index_and_drop_table_release_their_storage(dbfile, cfg):
    with Database(dbfile, cfg) as db:
        base = db.disk.page_count
        t = db.create_table("t", SCHEMA)
        fill(t, 500)
        db.create_index("t", "a", name="ia")
        db.create_index("t", "p", name="ip", kind="lsm")
        db.create_index("t", "s", name="isx", kind="btree")
        assert os.path.isdir(dbfile + ".idx/ip")
        pages_with = db.disk.page_count
        db.drop_index("isx")
        assert db.disk.page_count < pages_with and [i["name"] for i in db.index_info()] == ["ia", "ip"]
        with pytest.raises(CatalogError):
            db.drop_index("isx")
        db.drop_table("t")
        assert db.index_info() == [] and not os.path.exists(dbfile + ".idx/ip")
        assert db.disk.page_count == base
    with Database(dbfile, cfg) as db:                                            # and the catalog agrees
        assert db.tables() == [] and db.index_info() == []


def test_creating_a_unique_index_on_duplicate_data_fails_cleanly(db):
    t = db.create_table("t", SCHEMA)
    t.insert((1, 5, None, None, None, None))
    t.insert((2, 5, None, None, None, None))
    pages = db.disk.page_count
    with pytest.raises(DuplicateKeyError):
        db.create_index("t", "a", unique=True)
    assert db.index_info() == [] and db.disk.page_count == pages
    t.insert((3, 5, None, None, None, None))                                    # still writable, nothing half-made


# ---- DSM ---------------------------------------------------------------------------------------------------------
def test_dsm_index_follows_updates_deletes_and_sorting(db):
    t = db.create_table("t", SCHEMA, layout="dsm")
    fill(t, 300)
    n = db.create_index("t", "a")
    n2 = db.create_index("t", "p", kind="lsm")
    check = lambda: [(sorted(t.index_scan(n, equals=[v])), sorted(r for r, row in t.scan() if row[1] == v))
                     for v in range(-10, 11)]
    assert all(a == b for a, b in check())
    victims = [r for r, row in t.scan() if row[1] in (3, 4)][:6]
    for r in victims:
        t.delete(r)                                            # logical delete: row positions are unchanged
    assert all(a == b for a, b in check())
    rid = next(r for r, row in t.scan() if row[1] == 5)
    t.update_column(rid, "a", -7)                              # touches one column, must update the index
    assert rid in t.index_scan(n, equals=[-7]) and rid not in t.index_scan(n, equals=[5])
    t.update(rid, (t.get(rid)[0], 8, None, None, None, None))
    assert rid in t.index_scan(n, equals=[8])
    t.sort_by("p")                                             # renumbers every row: indexes are rebuilt
    assert all(a == b for a, b in check())
    prices = [t.get(r)[2] for r in t.index_scan(n2, conditions=[(">=", -1000)])]
    assert prices == sorted(prices)
    assert db.index_info()[0]["statistics"]["entries"] == sum(1 for _, row in t.scan() if row[1] is not None)
    rid = next(r for r, row in t.scan() if row[1] == 8)        # positions changed by the sort: look it up again
    with pytest.raises(SchemaError):
        t.update_column(rid, "a", "text")
    assert rid in t.index_scan(n, equals=[8]) and t.get(rid)[1] == 8      # a rejected update changed nothing


def test_dsm_indexes_survive_reopen_after_sort(dbfile, cfg):
    with Database(dbfile, cfg) as db:
        t = db.create_table("t", SCHEMA, layout="dsm")
        fill(t, 200)
        db.create_index("t", "a")
        t.sort_by("a", descending=True)
    with Database(dbfile, cfg) as db:
        t = db.table("t")
        for v in range(-10, 11):
            assert sorted(t.index_scan("idx_t_a", equals=[v])) == sorted(r for r, row in t.scan() if row[1] == v)


# ---- manager rules ----------------------------------------------------------------------------------------------------
def test_workload_decides_the_structure_and_the_reason_is_recorded(db):
    db.create_table("t", SCHEMA)
    heavy_writes = WorkloadProfile(read_ratio=0.1, range_ratio=0.05, expected_rows=500_000)
    reads = WorkloadProfile(read_ratio=0.95, range_ratio=0.5, expected_rows=500_000)
    a = db.create_index("t", "a", name="i1", workload=heavy_writes)
    b = db.create_index("t", "p", name="i2", workload=reads)
    c = db.create_index("t", "f", name="i3")                                     # default workload
    d = db.create_index("t", "id", name="i4", workload=heavy_writes, unique=True)
    e = db.create_index("t", "s", name="i5", kind="btree", workload=heavy_writes)
    info = {i["name"]: i for i in db.index_info()}
    assert [info[n]["kind"] for n in (a, b, c, d, e)] == ["lsm", "btree", "btree", "btree", "btree"]
    assert "write-heavy" in info["i1"]["decision"]["reason"]
    assert "unique" in info["i4"]["decision"]["reason"]
    assert info["i5"]["decision"]["reason"] == "chosen by the user"


def test_policy_thresholds_can_be_replaced_by_calibrated_values():
    p = IndexSelectionPolicy.from_dict({"write_threshold": 0.3, "max_range_ratio": 0.9, "min_rows": 10,
                                        "calibrated": True, "ignored": 1})
    d = p.choose(WorkloadProfile(read_ratio=0.6, range_ratio=0.5, expected_rows=100), False)
    assert d.kind == "lsm" and d.inputs["calibrated"] is True
    assert IndexSelectionPolicy().choose(WorkloadProfile(0.1, 0.0, 5), False).kind == "btree"      # tiny table
    with pytest.raises(IndexOperationError):
        WorkloadProfile(read_ratio=1.5).validate()


def test_a_calibration_file_from_the_benchmark_sets_the_policy(tmp_path, dbfile, cfg):
    import json
    good = tmp_path / "index_structures.json"
    good.write_text(json.dumps({"environment": {}, "calibration": {"policy": {
        "write_threshold": 0.2, "max_range_ratio": 0.5, "min_rows": 50, "calibrated": True}, "basis": {}}}))
    policy = IndexSelectionPolicy.from_calibration_file(str(good))
    assert (policy.write_threshold, policy.max_range_ratio, policy.min_rows, policy.calibrated) == (0.2, 0.5, 50, True)
    with Database(dbfile, cfg, index_policy=policy) as db:
        db.create_table("t", SCHEMA)
        mixed = WorkloadProfile(read_ratio=0.7, range_ratio=0.1, expected_rows=1000)    # 30% writes
        assert db.indexes.policy is policy
        n = db.create_index("t", "a", workload=mixed)
        assert db.index_info()[0]["kind"] == "lsm" and db.index_info()[0]["decision"]["inputs"]["calibrated"] is True
        assert n == "idx_t_a"
    with Database(dbfile, cfg) as db:                                       # the default policy keeps B+ for the same mix
        db.create_table("t2", SCHEMA)
        db.create_index("t2", "a", workload=mixed)
        assert db.index_info("t2")[0]["kind"] == "btree"
    bad = tmp_path / "other.json"
    bad.write_text(json.dumps({"insert": {}}))
    with pytest.raises(IndexOperationError):
        IndexSelectionPolicy.from_calibration_file(str(bad))


def test_index_definition_errors(db):
    db.create_table("t", SCHEMA)
    db.create_index("t", "a", name="ia")
    with pytest.raises(IndexOperationError):
        db.create_index("t", "id", kind="lsm", unique=True)
    with pytest.raises(IndexOperationError):
        db.create_index("t", "id", kind="hash")
    with pytest.raises(IndexOperationError):
        db.create_index("t", "id", name="bad name!")
    with pytest.raises(IndexOperationError):
        db.create_index("t", "id", name="../escape", kind="lsm")
    with pytest.raises(CatalogError):
        db.create_index("t", "id", name="ia")
    with pytest.raises(SchemaError):
        db.create_index("t", "nope")
    with pytest.raises(SchemaError):
        db.create_index("t", ["a", "a"])
    with pytest.raises(CatalogError):
        db.create_index("missing", "a")
    assert [i["name"] for i in db.index_info()] == ["ia"]
    assert not os.path.exists(os.path.join(os.path.dirname(db.disk.path), "escape"))


def test_no_lsm_directory_is_created_unless_an_lsm_index_exists(dbfile, cfg):
    with Database(dbfile, cfg) as db:
        t = db.create_table("t", SCHEMA)
        db.create_index("t", "a", kind="btree")
        t.insert((1, 1, None, None, None, None))
    assert not os.path.exists(dbfile + ".idx")


def test_rid_codec_preserves_order():
    nsm, dsm = RidCodec("tuple"), RidCodec("int")
    rids = sorted({(random.Random(i).randrange(300), random.Random(-i).randrange(60)) for i in range(400)})
    enc = [nsm.to_bytes(r) for r in rids]
    assert enc == sorted(enc) and [nsm.from_bytes(b) for b in enc] == rids
    ints = list(range(0, 1 << 40, (1 << 40) // 50))
    assert [dsm.from_bytes(dsm.to_bytes(i)) for i in ints] == ints
    assert [dsm.to_bytes(i) for i in ints] == sorted(dsm.to_bytes(i) for i in ints)
    assert len(nsm.to_bytes((1, 2))) == len(dsm.to_bytes(1)) == 8
    with pytest.raises(IndexOperationError):
        RidCodec("other")


def test_the_wrapper_keeps_the_storage_layout_interface(db):
    t = db.create_table("t", SCHEMA)
    rids = fill(t, 50)
    assert t.layout_name == "nsm" and db.layout_of("t") == "nsm"
    assert t.count() == 50 and t.page_count() >= 2
    assert [row for _, row in t.scan(["id", "s"])][:3] == [(0, t.get(rids[0])[4]), (1, t.get(rids[1])[4]),
                                                            (2, t.get(rids[2])[4])]
    t.rebuild_free_space_map()                                # layout-specific method is forwarded
    with pytest.raises(AttributeError):
        t.update_column(rids[0], "a", 1)                      # NSM has no update_column
    with pytest.raises(AttributeError):
        t.sort_by("a")
    assert db.table("t") is t
    s = db.stats()
    assert "indexes" in s and s["pages"] == db.disk.page_count
    db.reset_stats()


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
def test_insert_many_uses_the_layouts_bulk_path_until_an_index_exists(db, layout, monkeypatch):
    t = db.create_table("t", SCHEMA, layout=layout)
    rows = [make_row(random.Random(i), i) for i in range(40)]
    calls = []
    real = t.inner.insert_many
    monkeypatch.setattr(t.inner, "insert_many", lambda r: calls.append(len(r)) or real(r))
    rids = t.insert_many(rows[:20])
    assert calls == [20] and len(rids) == 20
    n = db.create_index("t", "id", unique=True)
    rids2 = t.insert_many(rows[20:])                            # with an index every row goes through maintenance
    assert calls == [20] and sorted(t.index_scan(n, conditions=[(">=", 0)])) == sorted(rids + rids2)
    with pytest.raises(DuplicateKeyError):
        t.insert_many([rows[0]])


def test_index_stats_are_part_of_the_database_stats(db):
    t = db.create_table("t", SCHEMA)
    n = db.create_index("t", "a")
    fill(t, 100)
    st = db.stats()["indexes"][n]
    assert st["kind"] == "btree" and st["entries"] > 0 and st["size_bytes"] > 0
    assert st["counters"]["inserts"] == st["entries"]
    db.reset_stats()
    assert db.stats()["indexes"][n]["counters"]["inserts"] == 0
