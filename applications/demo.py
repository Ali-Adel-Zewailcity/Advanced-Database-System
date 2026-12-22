"""Run the integrated scenario on a disposable copy of the retail catalog."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from math import hypot
from pathlib import Path
import tempfile
from threading import Barrier

from coredb import DeadlockError, QueryOptions
from coredb.distributed import Cluster

from .embeddings import sample
from .retail_common.shop import EPOCH, IMAGE, LOOKUP, RANGE, REPORT
from .retail_on_coredb import Retail


def conflict(shop):
    barrier = Barrier(2)

    def reserve(_):
        try:
            with shop.transaction():
                assert shop.stock(1) == (98, 2)
                barrier.wait(timeout=5)
                shop.run(
                    "UPDATE inventory_stock SET quantity_available = quantity_available - 1, quantity_reserved = quantity_reserved + 1 WHERE product_id = 1"
                )
            return "committed"
        except DeadlockError:
            return "aborted"

    with ThreadPoolExecutor(2) as pool:
        result = sorted(pool.map(reserve, range(2)))
    assert result == ["aborted", "committed"] and shop.stock(1) == (97, 3)
    print(
        "Concurrent reservations",
        result,
        "cycle",
        shop.db.transaction_manager.locks.last_cycle,
    )
    print("Available and reserved", shop.stock(1))


def main():
    root = Path(__file__).resolve().parents[1] / "quality"
    with tempfile.TemporaryDirectory(dir=root) as work:
        path = Path(work) / "shop.db"
        with Cluster(Path(work) / "cluster") as cluster, Retail(path) as shop:
            print("Workers", [cluster.status(n) for n in cluster.workers])
            shop.seed()
            print("Tables", shop.db.tables())
            assert shop.image(1) == IMAGE
            for sql, params in [(LOOKUP, dict(id=1)), (RANGE, dict(lo=5, hi=9))]:
                result = shop.db.execute(sql, params)
                assert (
                    result.rows
                    == shop.db.execute(
                        sql, params, options=QueryOptions(use_indexes=False)
                    ).rows
                )
                print(result.rows, result.plan.visualize(), sep="\n")
            receipts = {}
            for customer, basket in [(1, [(1, 2), (2, 1)]), (2, [(5, 1)])]:
                order, total = shop.place(customer, basket, EPOCH)
                receipts[customer] = dict(order=order, total=str(total))
                print(
                    "COMMIT",
                    customer,
                    receipts[customer],
                    "shard",
                    cluster.shard(customer),
                )
            assert shop.stock(1) == (98, 2)
            assert shop.run("SELECT COUNT(*) FROM sales_order_items") == [(3,)]
            report = shop.db.execute(
                REPORT, dict(lo=EPOCH, hi=EPOCH + timedelta(days=1))
            )
            assert report.rows == [
                ("Kitchen", Decimal("11.85")),
                ("Travel", Decimal("20.48")),
            ]
            print("Revenue", report.rows, report.plan.visualize(), sep="\n")
            conflict(shop)
            query = next(iter(sample()["queries"].values()))
            rows = dict(shop.store.records())

            def score(i):
                v = rows[i]
                return -sum(a * b for a, b in zip(v, query)) / (
                    hypot(*v) * hypot(*query)
                ), i

            exact = shop.search(query)
            assert exact == sorted(rows, key=score)[:5]
            approx = shop.search(query, ceiling=60, probes=4)
            assert all(shop.lookup(key)[0][2] <= 60 for key in approx)
            print(
                "Exact top five matched independent scan", exact, "filtered IVF", approx
            )
            position = cluster.commit(receipts, "daily-receipts")
            print("Replicated receipts at index", position, cluster.read())
            old = cluster.leader
            cluster.stop(old)
            new = cluster.elect()
            assert old != new and cluster.read() == receipts
            receipts[1]["verified"] = True
            cluster.commit(receipts, "verification")
            cluster.start(old)
            assert all(cluster.replica(n) == receipts for n in cluster.workers)
            print(
                "Leader changed", old, "to", new, "replicas agree", cluster.status(old)
            )
        with Retail(path) as shop:
            assert shop.stock(1) == (97, 3) and shop.image(1) == IMAGE
            assert shop.search(query) == exact
            print("Reopen checks passed")


if __name__ == "__main__":
    main()
