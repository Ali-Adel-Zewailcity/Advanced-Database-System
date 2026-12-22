"""Measure journal replay and full service restart after real retail process exits."""

import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import QUALITY_DIR, workspace, timed, save, save_figure, summarize

ROOT = QUALITY_DIR.parent
sys.path.insert(0, str(ROOT))
from applications.retail_on_coredb import Retail


def run(path, phase):
    with Retail(path) as shop:
        shop.seed()
    env = dict(
        os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "engine/src")])
    )
    proc = subprocess.run(
        [sys.executable, "-m", "applications.crash", str(path), phase],
        cwd=ROOT,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 72
    db_bytes = path.stat().st_size
    wal_bytes = Path(str(path) + ".wal").stat().st_size
    elapsed, shop = timed(lambda: Retail(path), repeats=1)
    with shop:
        stock = shop.stock(1)
        orders = shop.run("SELECT COUNT(*) FROM sales_orders")[0][0]
        items = shop.run("SELECT COUNT(*) FROM sales_order_items")[0][0]
        expected = int(phase == "after_commit")
        assert orders == items == expected and stock == (
            100 - 2 * expected,
            2 * expected,
        )
        return dict(
            db_bytes=db_bytes,
            wal_bytes=wal_bytes,
            orders=orders,
            items=items,
            stock=stock,
            exit_code=proc.returncode,
            correct=True,
            open_seconds=elapsed,
            **shop.db.last_recovery,
        )


def main():
    with workspace("recovery") as tmp:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        results = {}
        for phase in ("after_wal", "before_commit", "after_commit"):
            samples = [run(tmp / f"{phase}-{i}.db", phase) for i in range(6)][1:]
            results[phase] = dict(
                samples=samples,
                replay=summarize([s["duration"] for s in samples]),
                restart=summarize([s["open_seconds"] for s in samples]),
            )
        print(
            save(
                "recovery",
                dict(
                    config=dict(products=64, units=2, repeats=5, warmup=1),
                    results=results,
                ),
            )
        )
        fig, ax = plt.subplots(figsize=(7, 3.6))
        for i, (name, color) in enumerate(
            [("replay", "#de8638"), ("restart", "#145c71")]
        ):
            ax.bar(
                [x + i * 0.35 for x in range(3)],
                [r[name]["mean_ms"] for r in results.values()],
                0.35,
                label=name,
                color=color,
            )
        ax.set_xticks(
            [0.175, 1.175, 2.175], ["WAL forced", "Before commit", "Commit forced"]
        )
        ax.set_ylabel("Mean time (ms)")
        ax.legend()
        fig.tight_layout()
        save_figure(fig, "recovery")


if __name__ == "__main__":
    main()
