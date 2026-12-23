"""Run the same dated order trace and read workloads through both retail services."""

import sys
import sqlite3
import sqlalchemy
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import QUALITY_DIR, workspace, save, save_figure, timed, measure, summarize

sys.path.insert(0, str(QUALITY_DIR.parent))
from applications.retail_common.shop import EPOCH, IMAGE
from applications.retail_on_coredb import Retail as Native
from applications.retail_on_sqlalchemy import Retail as Baseline
from applications.embeddings import sample


def bench(tmp, backend):
    timings = []
    for i in range(6):
        with backend(tmp / f"{backend.__module__}{i}.db") as shop:
            sec, _ = timed(shop.seed, 1)
            timings.append(sec)
    result = {"seed": summarize(timings[1:])}
    query = next(iter(sample()["queries"].values()))
    with backend(tmp / f"{backend.__module__}5.db") as shop:
        for i in range(24):
            shop.place(1 + i % 16, [(i + 1, 1), (i + 2, 2)], EPOCH + timedelta(days=i))
        metrics = measure(lambda: shop.place(1, [(1, 1), (2, 2)], EPOCH))
        result["purchase"] = metrics
        assert shop.stock(1) == (93, 7)
        ops = {
            "lookup": lambda: shop.lookup(17),
            "range": lambda: shop.prices(25, 55),
            "revenue": lambda: shop.revenue(EPOCH, EPOCH + timedelta(days=31)),
            "image": lambda: shop.image(1),
            "search": lambda: shop.search(query, 5, 60),
        }
        outputs = {}
        for name, fn in ops.items():
            result[name] = measure(fn)
            outputs[name] = fn()
        assert outputs["image"] == IMAGE
        outputs["image"] = len(IMAGE)
        outputs["stock"] = shop.stock(1)
        outputs["orders"] = shop.run("SELECT COUNT(*) FROM sales_orders")[0][0]
        assert outputs["orders"] == 30
        # Keep the 30-sale comparison intact. Use a separate seeded fixture
        # for end-to-end fulfillment and partial receipts, including warm-up.
    with backend(tmp / f"{backend.__module__}0.db") as shop:

        def reverse():
            order, _ = shop.place(1, [(1, 1)], EPOCH)
            shop.fulfill(order, "ship", EPOCH)
            shop.fulfill(order, "deliver", EPOCH)
            key, amount = shop.request_return(order, [(1, 1)], now=EPOCH)
            shop.resolve(key, "approve", EPOCH)
            shop.resolve(key, "complete", EPOCH)
            return amount

        def supply():
            order, _ = shop.procure(1, [(2, 3)], EPOCH)
            shop.receive(order, [(2, 1)], EPOCH)
            shop.receive(order, [(2, 2)], EPOCH)

        result["return"] = measure(reverse)
        result["restock"] = measure(supply)
        outputs["stock_after_returns"] = shop.stock(1)
        outputs["stock_after_supply"] = shop.stock(2)
        outputs["refunds"] = [
            str(round(float(row[0]), 2))
            for row in shop.run(
                "SELECT refund_amount FROM returns WHERE status='completed' ORDER BY id"
            )
        ]
        assert outputs["refunds"] == ["6.37"] * 6
        assert outputs["stock_after_returns"] == (100, 0)
        assert outputs["stock_after_supply"] == (118, 0)
    return result, outputs


def main():
    with workspace("retail") as tmp:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        a, out = bench(tmp, Native)
        b, ref = bench(tmp, Baseline)
        assert out == ref, (out, ref)
        print(
            save(
                "retail_applications",
                dict(
                    config=dict(
                        sqlalchemy=sqlalchemy.__version__,
                        sqlite=sqlite3.sqlite_version,
                        products=64,
                        customers=16,
                        orders=30,
                        repeats=5,
                        warmup=1,
                    ),
                    coredb=a,
                    sqlite=b,
                    outputs=out,
                    correct=True,
                ),
            )
        )
        fig, ax = plt.subplots(figsize=(9, 3.5))
        for i, (backend, label, color) in enumerate(
            [(a, "CoreDB", "#145c71"), (b, "SQLAlchemy / SQLite", "#de8638")]
        ):
            ax.bar(
                [x + i * 0.36 for x in range(len(a))],
                [r["mean_ms"] for r in backend.values()],
                0.36,
                label=label,
                color=color,
            )
        ax.set_xticks([x + 0.18 for x in range(len(a))], list(a))
        ax.set_yscale("log")
        ax.set_ylabel("Mean latency (ms, log scale)")
        ax.legend()
        fig.tight_layout()
        save_figure(fig, "retail_applications")


if __name__ == "__main__":
    main()
