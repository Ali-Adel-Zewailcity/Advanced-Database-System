from datetime import timedelta
from decimal import Decimal
import os
import subprocess
import sys
from pathlib import Path
import pytest

from applications.retail_on_coredb import Retail as Native
from applications.retail_on_sqlalchemy import Retail as Baseline
from applications.retail_common.shop import EPOCH, IMAGE, SCHEMA
from applications.embeddings import sample
from coredb import QueryOptions


def exercise(shop):
    shop.seed()
    assert shop.image(1) == IMAGE
    with pytest.raises(ValueError):
        shop.place(1, [(1, 2), (2, 101)], EPOCH)
    assert shop.stock(1) == (100, 0)
    assert not shop.run("SELECT * FROM sales_orders")
    assert not shop.run("SELECT * FROM sales_order_items")
    assert shop.place(1, [(1, 2), (2, 1)], EPOCH) == (1, Decimal("20.48"))
    assert shop.stock(1) == (98, 2)
    assert shop.revenue(EPOCH, EPOCH + timedelta(days=1)) == [
        ("Travel", Decimal("20.48"))
    ]
    assert not shop.revenue(EPOCH - timedelta(days=1), EPOCH)
    query = next(iter(sample()["queries"].values()))
    hits = shop.search(query, ceiling=60)
    shop.describe(3, "new text", query)
    assert shop.search(query, 1) == [3]
    shop.remove("products", 3)
    assert 3 not in shop.search(query, 64)
    assert not shop.run("SELECT * FROM inventory_stock WHERE product_id = 3")
    shop.remove("product_categories", 2)
    assert shop.run("SELECT category_id FROM products WHERE id = 5") == [(None,)]
    return (
        hits,
        shop.prices(5, 60),
        shop.lookup(2),
        [shop.run(f"SELECT COUNT(*) FROM {table}") for table in SCHEMA],
    )


def test_equivalent_retail(tmp_path):
    with Native(tmp_path / "store.db") as a, Baseline(tmp_path / "sqlite.db") as b:
        assert exercise(a) == exercise(b)


@pytest.mark.parametrize("phase", ["after_wal", "before_commit", "after_commit"])
def test_real_process_exit(dbfile, phase):
    with Native(dbfile) as shop:
        shop.seed()
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(
            [
                str(Path(__file__).resolve().parents[3] / "engine/src"),
                str(Path(__file__).resolve().parents[3]),
            ]
        ),
    )
    p = subprocess.run(
        [sys.executable, "-m", "applications.crash", dbfile, phase], env=env, timeout=30
    )
    assert p.returncode == 72
    with Native(dbfile) as shop:
        committed = int(phase == "after_commit")
        assert shop.stock(1) == (100 - 2 * committed, 2 * committed)
        assert shop.image(1) == IMAGE
        for table in ("sales_orders", "sales_order_items"):
            sql = f"SELECT id FROM {table} WHERE id = 1"
            assert (
                shop.db.execute(sql).rows
                == shop.db.execute(sql, options=QueryOptions(use_indexes=False)).rows
                == ([(1,)] if committed else [])
            )
        assert shop.db.last_recovery["records"] >= 2
