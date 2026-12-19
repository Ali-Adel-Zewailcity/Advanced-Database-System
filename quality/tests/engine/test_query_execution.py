from datetime import datetime, timezone
from decimal import Decimal

import pytest

from coredb import (Column, Config, Database, QueryError, QueryOptions, QuerySyntaxError,
                    RecordTooLargeError, SchemaError)


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
@pytest.mark.parametrize("mode", ["vectorized", "materialized"])
def test_sql_mutations_functions_and_nulls(dbfile, layout, mode):
    options = QueryOptions(mode=mode, batch_size=2)
    with Database(dbfile, Config(buffer_frames=8)) as db:
        db.execute(f"CREATE TABLE products (id INTEGER NOT NULL, title TEXT, price DECIMAL(8,2), qty INTEGER) LAYOUT {layout}")
        db.execute("INSERT INTO products VALUES (?, ?, ?, ?), (?, ?, ?, ?), (?, ?, ?, ?)",
                   [1, "alpha", Decimal("2.35"), 3, 2, "beta", Decimal("4.10"), 2, 3, None, None, 0])
        assert db.execute("SELECT id FROM products WHERE price BETWEEN 2 AND 4 OR title IS NULL ORDER BY id",
                          options=options).rows == [(1,), (3,)]
        assert db.execute("SELECT id FROM products WHERE id IN (1, NULL) ORDER BY id", options=options).rows == [(1,)]
        assert db.execute("SELECT id FROM products WHERE id NOT IN (1, NULL)", options=options).rows == []
        assert db.execute("SELECT id FROM products WHERE title LIKE 'a_ph%'").rows == [(1,)]
        assert db.execute("SELECT LENGTH(title), CONCAT(title, '!'), ROUND(price, 1), CEIL(price), ABS(-qty), MOD(qty, 2) "
                          "FROM products WHERE id = 1", options=options).rows == [(5, "alpha!", Decimal("2.4"), 3, 3, 1)]
        now = db.execute("SELECT NOW(), NOW()").rows[0]
        assert now[0] == now[1] and now[0].tzinfo == timezone.utc
        typed = db.execute("SELECT TRUE, 1, 1.00").rows[0]
        assert tuple(map(type, typed)) == (bool, int, Decimal)
        assert db.execute("SELECT DATE '2024-02-29' + INTERVAL '1' YEAR").rows == [
            (datetime(2025, 2, 28, tzinfo=timezone.utc),)]
        db.execute("UPDATE products SET qty = qty + 1, price = price * 2 WHERE id = ?", [1], options=options)
        assert db.execute("SELECT qty, price FROM products WHERE id = 1").rows == [(4, Decimal("4.70"))]
        assert db.execute("DELETE FROM products WHERE id = :id", {"id": 2}, options=options).rowcount == 1
        assert db.execute("SELECT COUNT(*), COUNT(title), SUM(qty), AVG(qty), MIN(price), MAX(price) FROM products",
                          options=options).rows == [(2, 1, 4, 2.0, Decimal("4.70"), Decimal("4.70"))]
        assert db.execute("SELECT COUNT(*) FROM products WHERE id = 0").rows == [(0,)]
        assert db.execute("SELECT SUM(price), AVG(price), MIN(price) FROM products WHERE id = 0").rows == [(None, None, None)]
        assert db.execute("SELECT DISTINCT qty FROM products ORDER BY qty DESC LIMIT 1 OFFSET 1").rows == [(0,)]
        assert db.execute("SELECT 1 UNION ALL SELECT 1 UNION SELECT 2 ORDER BY 1 DESC").rows == [(2,), (1,)]
        assert db.execute("SELECT id FROM products WHERE NOT (price IS NULL) ORDER BY id").rows == [(1,)]
        assert db.execute("SELECT id FROM products WHERE EXISTS (SELECT 1 FROM products AS other WHERE other.id = products.id AND other.qty > 0)").rows == [(1,)]
        assert db.execute("SELECT id FROM products WHERE id IN (SELECT id FROM products WHERE qty = 0)").rows == [(3,)]
        with pytest.raises(QueryError):
            db.execute("SELECT id, SUM(qty) FROM products")
        with pytest.raises(QueryError):
            db.execute("SELECT unknown FROM products WHERE FALSE")
        with pytest.raises(QueryError):
            db.execute("SELECT LENGTH() FROM products")
        with pytest.raises(QueryError):
            db.execute("SELECT id FROM products UNION SELECT id, qty FROM products")
        assert db.execute("SELECT COUNT(*) FROM products").rows == [(2,)]


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
def test_injection_and_object_index_integration(dbfile, layout):
    from coredb import AuthenticatedStreamHook

    hook = AuthenticatedStreamHook(b"k" * 32)
    with Database(dbfile, encryption=hook) as db:
        db.create_table("items", [Column("id", "INTEGER"), Column("name", "TEXT"), Column("image", "TEXT")],
                        layout=layout, object_columns=["image"])
        db.create_index("items", "id", name="items_id", kind="btree")
        db.create_index("items", "name", name="items_name", kind="lsm")
        ref = db.objects.put(b"binary image")
        attack = "x' OR 1=1; DROP TABLE items; --"
        db.execute("INSERT INTO items VALUES (?, ?, ?)", (1, attack, ref))
        db.execute("INSERT INTO items VALUES (2, 'other', NULL)")
        assert db.objects.refcount(ref) == 1
        assert db.execute("SELECT id FROM items WHERE name = ?", (attack,)).rows == [(1,)]
        assert db.execute("SELECT id FROM items WHERE name = ?", ("x' OR 1=1 --",)).rows == []
        with pytest.raises(QuerySyntaxError):
            db.execute("DELETE FROM items; DROP TABLE items")
        db.model("items").update(db.model("items").c.id == 1, name="changed")
        assert db.indexes.get("items_name").rids_for((attack,)) == []
        db.checkpoint()
    with Database(dbfile, encryption=hook) as db:
        assert db.execute("SELECT image FROM items WHERE name = 'changed'").rows == [(ref,)]
        assert db.objects.get(ref) == b"binary image"
        assert db.execute("DELETE FROM items WHERE id = 1").rowcount == 1
        assert not db.objects.exists(ref)
        assert db.indexes.get("items_id").rids_for((1,)) == []


@pytest.mark.parametrize("algorithm", ["nested_loop", "hash", "sort_merge", "auto"])
@pytest.mark.parametrize("mode", ["vectorized", "materialized"])
def test_join_algorithms_grouping_outer_and_self_join(dbfile, algorithm, mode):
    options = QueryOptions(join_algorithm=algorithm, mode=mode, batch_size=2)
    with Database(dbfile) as db:
        db.execute("CREATE TABLE customers (id INTEGER, region TEXT)")
        db.execute("CREATE TABLE sales (id INTEGER, customer_id INTEGER, amount INTEGER) LAYOUT dsm")
        db.execute("INSERT INTO customers VALUES (1, 'a'), (2, 'b'), (3, 'b'), (NULL, 'c')")
        db.execute("INSERT INTO sales VALUES (10, 1, 5), (11, 1, 7), (12, 2, 20), (13, NULL, 100), (14, 9, 100)")
        result = db.execute("SELECT c.region, SUM(s.amount) AS revenue, COUNT(DISTINCT s.id) AS n "
                            "FROM customers AS c JOIN sales AS s ON c.id = s.customer_id "
                            "WHERE s.amount > 4 GROUP BY c.region HAVING SUM(s.amount) > 10 ORDER BY revenue DESC",
                            options=options)
        assert result.rows == [("b", 20, 1), ("a", 12, 2)]
        assert any("Join" in n.operator for n in result.plan.root.walk())
        result = db.execute("SELECT c.id, s.id FROM customers AS c LEFT JOIN sales AS s "
                            "ON c.id = s.customer_id AND s.amount > 5 ORDER BY c.id, s.id", options=options)
        assert result.rows == [(1, 11), (2, 12), (3, None), (None, None)]
        result = db.execute("SELECT c.id, s.id FROM customers AS c FULL JOIN sales AS s "
                            "ON c.id = s.customer_id ORDER BY c.id, s.id", options=options)
        assert result.rows == [(1, 10), (1, 11), (2, 12), (3, None), (None, 13), (None, 14), (None, None)]
        assert db.execute("SELECT a.id, b.id FROM customers AS a JOIN customers AS b ON a.region = b.region "
                          "WHERE a.id < b.id", options=options).rows == [(2, 3)]
        assert db.execute("SELECT s.id FROM sales AS s JOIN customers AS c ON s.customer_id < c.id "
                          "WHERE s.id = 10 ORDER BY c.id", options=options).rows == [(10,), (10,)]
        with pytest.raises(QueryError):
            db.execute("SELECT id FROM customers JOIN sales ON customers.id = sales.customer_id")


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
def test_failed_oversized_updates_preserve_rows(dbfile, layout):
    with Database(dbfile, Config(page_size=256, buffer_frames=8)) as db:
        db.create_table("items", [Column("id", "INTEGER"), Column("body", "TEXT")], layout=layout)
        db.execute("INSERT INTO items VALUES (1, 'short')")
        with pytest.raises(RecordTooLargeError):
            db.execute("UPDATE items SET id = 2, body = ?", ("x" * 1000,))
        assert db.execute("SELECT * FROM items").rows == [(1, "short")]
        with pytest.raises(RecordTooLargeError):
            db.execute("INSERT INTO items VALUES (3, ?)", ("x" * 1000,))
        assert db.execute("SELECT * FROM items").rows == [(1, "short")]
