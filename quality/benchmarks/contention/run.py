"""Queued vs independent row writers, storage growth and automatic TCP elections."""

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import workspace, save, save_figure, summarize, timed, measure
from coredb import Database, QueryOptions
from coredb.distributed import Cluster, Unavailable

REPEATS = 5
COUNT = 64
TICK = 0.02


def descriptors():
    folder = Path("/proc/self/fd")
    return len(list(folder.iterdir())) if folder.is_dir() else None


def run_writers(path, workers, shared):
    expected = [0] * 8
    start_files = descriptors()
    rounds = []
    with Database(path) as db:
        with db.transaction():
            db.execute("CREATE TABLE counters (id INTEGER PRIMARY KEY, qty INTEGER)")
            db.execute("CREATE INDEX counts ON counters (qty) USING lsm")
            for key in range(8):
                db.execute("INSERT INTO counters VALUES (?,0)", [key])

        def update(worker):
            key = 0 if shared else worker
            barrier.wait(timeout=15)
            return [
                timed(
                    lambda: db.execute(
                        "UPDATE counters SET qty = qty + 1 WHERE id = ?", [key]
                    ),
                    1,
                )[0]
                for _ in range(COUNT // workers)
            ]

        with ThreadPoolExecutor(workers) as pool:
            for iteration in range(REPEATS + 1):
                barrier = Barrier(workers)
                elapsed, batches = timed(
                    lambda: list(pool.map(update, range(workers))), 1
                )
                if shared:
                    expected[0] += COUNT
                else:
                    for key in range(workers):
                        expected[key] += COUNT // workers
                for use in (True, False):
                    assert db.execute(
                        "SELECT id, qty FROM counters WHERE qty >= 0 ORDER BY id",
                        options=QueryOptions(use_indexes=use),
                    ).rows == list(enumerate(expected))
                tm = db.transaction_manager
                assert not (
                    tm.active or tm.locks.graph or tm.locks.holders or tm.history.chains
                )
                assert not list(path.parent.glob(".coredb-*"))
                if iteration:
                    durations = [v for batch in batches for v in batch]
                    rounds.append(
                        dict(
                            latency=summarize(durations),
                            elapsed=elapsed,
                            throughput=COUNT / elapsed,
                            wal_bytes=tm.journal.log.stat().st_size,
                            descriptors=descriptors(),
                            counts=expected.copy(),
                        )
                    )
    with Database(path) as db:
        assert db.execute("SELECT id, qty FROM counters ORDER BY id").rows == list(
            enumerate(expected)
        )
    return dict(
        workers=workers,
        shared=shared,
        rounds=rounds,
        correct=True,
        descriptors_before=start_files,
        descriptors_after=descriptors(),
    )


def automatic(root):
    with Cluster(root, transport="tcp", interval=TICK) as c:
        version = 0

        def write():
            nonlocal version
            version += 1
            c.commit({1: version, 2: version})

        writes = measure(write)
        reads = measure(lambda: c.read(1))
        elections, heals, outcomes = [], [], []
        for iteration in range(REPEATS + 1):
            old = c.leader
            start = time.perf_counter()
            c.isolate(old)
            # Observe completion without sending a client request that advances time.
            while c.leader is None:
                if time.perf_counter() - start > 10:
                    raise TimeoutError("idle election")
                time.sleep(0.001)
            status = c.status(c.leader)  # waits for the election barrier
            elapsed = time.perf_counter() - start
            assert status["id"] != old and c.read() == {1: version, 2: version}
            write()
            new = c.leader
            other = next(n for n in c.reachable if n != new)
            c.isolate(other)
            try:
                c.read()
            except Unavailable:
                assert c.replica(new) == {1: version, 2: version}
            else:
                raise AssertionError("minority returned a leader read")
            duration = timed(lambda: c.heal(old), 1)[0]
            c.heal(other)
            assert all(c.replica(n) == {1: version, 2: version} for n in c.workers)
            if iteration:
                elections.append(elapsed)
                heals.append(duration)
                outcomes.append(
                    dict(
                        old=old,
                        new=new,
                        term=status["term"],
                        version=version,
                        applied=[c.status(n)["applied"] for n in range(3)],
                    )
                )
        return dict(
            write=writes,
            read=reads,
            election=summarize(elections),
            heal=summarize(heals),
            outcomes=outcomes,
            correct=True,
        )


def main():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import statistics

    with workspace("contention") as tmp:
        writers = [
            run_writers(tmp / f"{w}-{same}.db", w, same)
            for w in (1, 4, 8)
            for same in (False, True)
        ]
        tcp = automatic(tmp / "cluster")
        print(
            save(
                "contention",
                dict(
                    config=dict(
                        warmup=1,
                        repeats=REPEATS,
                        writes_per_round=COUNT,
                        transport="tcp",
                        shards=2,
                        members=3,
                        tick=TICK,
                    ),
                    writers=writers,
                    tcp=tcp,
                ),
            )
        )
        fig, axes = plt.subplots(1, 2, figsize=(10, 3.2))
        for shared, label, color in [
            (False, "Independent keys", "#145c71"),
            (True, "One key", "#de8638"),
        ]:
            subset = [w for w in writers if w["shared"] == shared]
            for ax, key in zip(axes, ("throughput", "p95_ms")):
                samples = [
                    [
                        r["throughput"] if key == "throughput" else r["latency"][key]
                        for r in w["rounds"]
                    ]
                    for w in subset
                ]
                ax.errorbar(
                    [1, 4, 8],
                    list(map(statistics.mean, samples)),
                    yerr=list(map(statistics.pstdev, samples)),
                    capsize=4,
                    marker="o",
                    color=color,
                    label=label,
                )
                ax.set_xticks([1, 4, 8])
                ax.set_xlabel("Concurrent writers")
                ax.legend()
        axes[0].set_ylabel("Committed updates / second")
        axes[1].set_ylabel("Mean round p95 latency (ms)")
        fig.tight_layout()
        save_figure(fig, "contention")


if __name__ == "__main__":
    main()
