"""Deterministic TPC-H-style data and exact Python reference calculations for Q1, Q3 and Q6."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random

from coredb import Column


def date(year, month, day):
    return datetime(year, month, day, tzinfo=timezone.utc)


QUERIES = {
    "Q1": """SELECT l_returnflag, l_linestatus,
        SUM(l_quantity) AS sum_qty,
        SUM(l_extendedprice) AS sum_base_price,
        SUM(l_extendedprice * (1 - l_discount)) AS sum_disc_price,
        SUM(l_extendedprice * (1 - l_discount) * (1 + l_tax)) AS sum_charge,
        AVG(l_quantity) AS avg_qty,
        AVG(l_extendedprice) AS avg_price,
        AVG(l_discount) AS avg_disc,
        COUNT(*) AS count_order
        FROM lineitem
        WHERE l_shipdate <= DATE '1998-12-01' - INTERVAL '90' DAY
        GROUP BY l_returnflag, l_linestatus
        ORDER BY l_returnflag, l_linestatus""",
    "Q3": """SELECT l_orderkey,
        SUM(l_extendedprice * (1 - l_discount)) AS revenue,
        o_orderdate, o_shippriority
        FROM customer, orders, lineitem
        WHERE c_mktsegment = 'BUILDING'
          AND c_custkey = o_custkey AND l_orderkey = o_orderkey
          AND o_orderdate < DATE '1995-03-15' AND l_shipdate > DATE '1995-03-15'
        GROUP BY l_orderkey, o_orderdate, o_shippriority
        ORDER BY revenue DESC, o_orderdate
        LIMIT 10""",
    "Q6": """SELECT SUM(l_extendedprice * l_discount) AS revenue
        FROM lineitem
        WHERE l_shipdate >= DATE '1994-01-01'
          AND l_shipdate < DATE '1994-01-01' + INTERVAL '1' YEAR
          AND l_discount BETWEEN 0.06 - 0.01 AND 0.06 + 0.01
          AND l_quantity < 24""",
}


SCHEMAS = {
    "customer": [Column("c_custkey", "INTEGER", nullable=False),
                 Column("c_mktsegment", "VARCHAR", max_length=20),
                 Column("c_name", "TEXT")],
    "orders": [Column("o_orderkey", "INTEGER", nullable=False),
               Column("o_custkey", "INTEGER"), Column("o_orderdate", "TIMESTAMP"),
               Column("o_shippriority", "INTEGER"), Column("o_comment", "TEXT")],
    "lineitem": [Column("l_orderkey", "INTEGER"), Column("l_linenumber", "INTEGER"),
                 Column("l_quantity", "INTEGER"), Column("l_extendedprice", "DECIMAL", precision=12, scale=2),
                 Column("l_discount", "DECIMAL", precision=4, scale=2),
                 Column("l_tax", "DECIMAL", precision=4, scale=2),
                 Column("l_returnflag", "VARCHAR", max_length=1),
                 Column("l_linestatus", "VARCHAR", max_length=1),
                 Column("l_shipdate", "TIMESTAMP"), Column("l_comment", "TEXT")],
}


def data(order_count=1200, seed=42, wide=True):
    rnd = random.Random(seed)
    text_rng = random.Random(seed + 1)
    customers, orders, lineitems = [], [], []

    def comment():
        return "x" * (text_rng.randint(20, 500) if wide else 20)

    for i in range(1, max(2, order_count // 4) + 1):
        customers.append((i, rnd.choice(("BUILDING", "AUTOMOBILE", "MACHINERY", "HOUSEHOLD", "FURNITURE")), f"Customer {i}"))
    for i in range(1, order_count + 1):
        day = date(1993, 1, 1) + timedelta(days=rnd.randrange(6 * 365))
        orders.append((i, rnd.randint(1, len(customers)), day, rnd.randrange(3), comment()))
        for line in range(1, rnd.randint(2, 6)):
            lineitems.append((i, line, rnd.randint(1, 50), Decimal(rnd.randint(1000, 1000000)).scaleb(-2),
                              Decimal(rnd.randint(0, 10)).scaleb(-2), Decimal(rnd.randint(0, 8)).scaleb(-2),
                              rnd.choice(("A", "N", "R")), rnd.choice(("F", "O")),
                              day + timedelta(days=rnd.randint(1, 120)), comment()))
    return {"customer": customers, "orders": orders, "lineitem": lineitems}


def load(db, dataset, layout):
    for name, schema in SCHEMAS.items():
        db.create_table(name, schema, layout=layout).insert_many(dataset[name])
    db.create_index("customer", "c_custkey", name="customer_key", kind="btree", unique=True)
    db.create_index("orders", "o_orderkey", name="orders_key", kind="btree", unique=True)
    db.create_index("orders", "o_custkey", name="orders_customer", kind="btree")
    db.create_index("lineitem", "l_orderkey", name="line_order", kind="lsm")
    db.create_index("lineitem", "l_shipdate", name="line_shipdate", kind="btree")
    db.create_index("lineitem", "l_discount", name="line_discount", kind="lsm")
    db.checkpoint()


def expected(dataset):
    """Calculate each query from the generated rows independently of CoreDB."""
    groups = defaultdict(list)
    for row in dataset["lineitem"]:
        if row[8] <= date(1998, 12, 1) - timedelta(days=90):
            groups[row[6:8]].append(row)
    q1 = []
    for (flag, status), rows in sorted(groups.items()):
        n = len(rows)
        qty = sum(row[2] for row in rows)
        base = sum(row[3] for row in rows)
        disc = sum(row[3] * (1 - row[4]) for row in rows)
        charge = sum(row[3] * (1 - row[4]) * (1 + row[5]) for row in rows)
        q1.append((flag, status, qty, base, disc, charge, qty / n, base / n,
                   sum(row[4] for row in rows) / n, n))
    building = {row[0] for row in dataset["customer"] if row[1] == "BUILDING"}
    cutoff = date(1995, 3, 15)
    orders = {row[0]: row for row in dataset["orders"] if row[1] in building and row[2] < cutoff}
    revenue = defaultdict(lambda: Decimal(0))
    for row in dataset["lineitem"]:
        if row[0] in orders and row[8] > cutoff:
            revenue[row[0]] += row[3] * (1 - row[4])
    q3 = [(key, value, orders[key][2], orders[key][3]) for key, value in revenue.items()]
    q3.sort(key=lambda row: (-row[1], row[2]))
    q6 = [row[3] * row[4] for row in dataset["lineitem"]
          if date(1994, 1, 1) <= row[8] < date(1995, 1, 1)
          and Decimal("0.05") <= row[4] <= Decimal("0.07") and row[2] < 24]
    return {"Q1": q1, "Q3": q3[:10], "Q6": [(sum(q6) if q6 else None,)]}
