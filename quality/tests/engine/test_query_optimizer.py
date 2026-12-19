from decimal import Decimal
import random

import pytest

from coredb import Column, Config, Database, QueryOptions


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
def test_scan_index_intersection_and_projection(dbfile, layout):
    rnd = random.Random(72)
    schema = [Column("id", "INTEGER"), Column("a", "INTEGER"),
              Column("b", "INTEGER"), Column("padding", "VARCHAR", max_length=300)]
    with Database(dbfile, Config(buffer_frames=12)) as db:
        table = db.create_table("records", schema, layout=layout)
        table.insert_many([(i, i % 20, rnd.randrange(20), "x" * 250) for i in range(4000)])
        db.create_index("records", "id", name="rec_id", unique=True)
        db.create_index("records", "a", name="rec_a", kind="btree")
        db.create_index("records", "b", name="rec_b", kind="lsm")
        baseline = QueryOptions(use_indexes=False, predicate_pushdown=False, projection_pruning=False)
        sql = "SELECT id FROM records WHERE a = ? AND b = ? ORDER BY id"
        optimized = db.execute(sql, [2, 3])
        assert optimized.rows == db.execute(sql, [2, 3], options=baseline).rows
        node = next(n for n in optimized.plan.root.walk() if n.operator == "MultiIndexScan")
        assert set(node.details["indexes"]) == {"rec_a", "rec_b"}
        assert set(node.details["columns"]) == {"id", "a", "b"}
        assert node.actual_rows == len(optimized.rows)
        eq = db.execute("SELECT id FROM records WHERE id = 123")
        assert eq.rows == [(123,)]
        assert any(n.operator == "IndexScan" for n in eq.plan.root.walk())
        broad = db.execute("SELECT id FROM records WHERE id >= 0")
        assert len(broad.rows) == 4000
        assert any(n.operator == "SequentialScan" for n in broad.plan.root.walk())
        assert db.execute("SELECT COUNT(*) FROM records").rows == [(4000,)]
        plan = db.explain(sql, [2, 3])
        assert not plan.executed and plan.root.actual_rows == 0
        assert "MultiIndexScan" in plan.visualize()
        assert db.explain(sql, [2, 3], analyze=True).executed


@pytest.mark.parametrize("kind", ["btree", "lsm"])
def test_decimal_range_and_nullable_composite_prefix(dbfile, kind):
    with Database(dbfile) as db:
        t = db.create_table("things", [Column("id", "INTEGER"), Column("price", "DECIMAL", scale=2),
                                       Column("tag", "INTEGER"), Column("padding", "TEXT")])
        values = [(i, Decimal(i).scaleb(-2), None if i % 2 else 1, "x" * 200) for i in range(1000)]
        t.insert_many(values)
        db.create_index("things", ("price", "tag"), name="composite", kind=kind)
        db.create_index("things", "price", name="price_idx", kind=kind)
        sql = "SELECT id FROM things WHERE price BETWEEN ? AND ? ORDER BY id"
        for low, high in [(Decimal("1.001"), Decimal("1.034")), (1.001, 1.034), (None, 2)]:
            actual = db.execute(sql, [low, high])
            expected = db.execute(sql, [low, high], options=QueryOptions(use_indexes=False))
            assert actual.rows == expected.rows
            assert not any("composite" in n.details.get("indexes", ()) for n in actual.plan.root.walk())
        both = db.execute("SELECT id FROM things WHERE price = 1.00 AND tag = 1")
        assert both.rows == [(100,)]
        assert db.execute("SELECT id FROM things WHERE price = 1.01").rows == [(101,)]


def test_join_reordering_folding_cse_limit_and_batches(dbfile):
    with Database(dbfile) as db:
        db.execute("CREATE TABLE big (id INTEGER, group_id INTEGER, payload TEXT) LAYOUT dsm")
        db.execute("CREATE TABLE middle (id INTEGER, group_id INTEGER)")
        db.execute("CREATE TABLE small (id INTEGER)")
        db.table("big").insert_many([(i, i % 50, "payload") for i in range(500)])
        db.table("middle").insert_many([(i, i % 50) for i in range(200)])
        db.table("small").insert_many([(i,) for i in range(5)])
        sql = ("SELECT big.id + 1 AS x, big.id + 1 AS y FROM big "
               "JOIN middle ON big.group_id = middle.group_id "
               "JOIN small ON middle.group_id = small.id "
               "WHERE small.id = 1 + 1 ORDER BY x")
        optimized = db.execute(sql, options=QueryOptions(batch_size=16))
        naive = db.execute(sql, options=QueryOptions(join_reordering=False, predicate_pushdown=False,
                                                     projection_pruning=False, constant_folding=False,
                                                     common_subexpressions=False, batch_size=16))
        assert optimized.rows == naive.rows
        assert optimized.plan.metrics["intermediate_rows"] < naive.plan.metrics["intermediate_rows"]
        assert optimized.plan.metrics["cse_hits"] > 0
        assert any("folded" in s for s in optimized.plan.decisions)
        assert any("join order starts with small" in s for s in optimized.plan.decisions)
        for mode in ("vectorized", "materialized"):
            result = db.execute("SELECT id FROM big LIMIT 3 OFFSET 2", options=QueryOptions(mode=mode, batch_size=2))
            assert result.rows == [(2,), (3,), (4,)]
            scan = next(n for n in result.plan.root.walk() if n.operator == "SequentialScan")
            assert scan.actual_rows == 5
            assert scan.batches == (3 if mode == "vectorized" else 1)
        scan = db.execute("SELECT id FROM big", options=QueryOptions(batch_size=64))
        assert max(n.batches for n in scan.plan.root.walk()) > 1
