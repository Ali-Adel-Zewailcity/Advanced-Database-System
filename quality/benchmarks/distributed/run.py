"""Compare replicated two-key writes and majority reads with one worker."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import workspace, save, save_figure, measure, timed, summarize
from coredb.distributed import Cluster, Unavailable


def run(root, members):
    with Cluster(root, members=members) as c:
        count = 0

        def write():
            nonlocal count
            count += 1
            c.commit({10: {"order": count}, 11: {"order": count}})

        result = {"write": measure(write), "read": measure(lambda: c.read(10))}
        expected = {10: {"order": count}, 11: {"order": count}}
        assert all(c.replica(n) == expected for n in c.workers)
        result["positions"] = [c.status(n) for n in c.workers]
        if members == 3:
            failover, catchup, volumes = [], [], []
            for _ in range(6):
                old = c.leader
                volumes.append(
                    sum(
                        p.stat().st_size
                        for p in (root / f"node-{old}").rglob("*")
                        if p.is_file()
                    )
                )
                c.stop(old)
                elapsed, new = timed(c.elect, 1)
                assert new != old and c.read() == expected
                failover.append(elapsed)
                write()
                expected = {10: {"order": count}, 11: {"order": count}}
                catchup.append(timed(lambda: c.start(old), 1)[0])
                assert all(c.replica(n) == expected for n in c.workers)
            result.update(
                failover=summarize(failover[1:]),
                catchup=summarize(catchup[1:]),
                node_bytes=volumes[1:],
            )
            for n in list(c.workers):
                if n != c.leader:
                    c.stop(n)
            try:
                write()
                raise AssertionError("minority acknowledged a proposal")
            except Unavailable:
                assert c.replica(c.leader) == expected
                result["minority"] = "rejected, no partial state"
        result["correct"] = True
        return result


def main():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with workspace("distributed") as tmp:
        results = {str(n): run(tmp / str(n), n) for n in (1, 3)}
        print(
            save(
                "distributed",
                dict(config=dict(shards=2, repeats=5, warmup=1), results=results),
            )
        )
        fig, ax = plt.subplots(figsize=(7, 3.4))
        for i, n in enumerate(("1", "3")):
            ax.bar(
                [0 + i * 0.35, 1 + i * 0.35],
                [results[n][op]["mean_ms"] for op in ("write", "read")],
                0.35,
                label=f"{n} replica" + ("s" if i else ""),
                color=["#145c71", "#de8638"][i],
            )
        ax.set_xticks([0.175, 1.175], ["Two-shard commit", "Leader lookup"])
        ax.set_ylabel("Mean latency (ms)")
        ax.legend()
        fig.tight_layout()
        save_figure(fig, "distributed")


if __name__ == "__main__":
    main()
