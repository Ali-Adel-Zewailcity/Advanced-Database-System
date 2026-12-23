"""Hold 4,096 MiniLM descriptions fixed and vary partition and probe counts."""

import math
import pickle
import statistics

from run import Encoder, MODEL, PROMPTS, Database, VectorStore, product, trace, peak
from harness import workspace, save, save_figure, timed, measure

N = 4096
K = 10
VARIANTS = (
    "Base model with a one year warranty.",
    "Premium edition with a storage case.",
    "Lightweight version for commuters.",
    "Heavy duty model for daily use.",
    "Compact design for small spaces.",
    "Gift set with a spare accessory.",
    "Family size edition in recycled packaging.",
    "Limited edition in a matte finish.",
)


def experiment(tmp):
    texts = [product(i + 1)[2] + " " + VARIANTS[i // 512] for i in range(N)]
    assert len(set(texts)) == N
    encoder = Encoder()
    queries = encoder.encode(list(PROMPTS))
    seconds, vectors = timed(lambda: encoder.encode(texts), 1)
    with Database(tmp / "catalog.db") as db:
        store = VectorStore(db, "catalog", 384, MODEL)
        with db.transaction():
            for key, (text, vector) in enumerate(zip(texts, vectors), 1):
                store.upsert(key, vector, text)
        records = list(store.records())
        assert len(records) == N

        def reference(q):
            def score(row):
                key, v = row
                return -sum(a * b for a, b in zip(v, q)) / (
                    math.hypot(*v) * math.hypot(*q)
                ), key

            return [key for key, v in sorted(records, key=score)[:K]]

        def exact(q):
            return [i for i, _ in store.search(q, K)]

        targets = list(map(reference, queries))
        observed = list(map(exact, queries))
        assert observed == targets
        result = dict(
            config=dict(
                n=N,
                k=K,
                dimension=384,
                seed=42,
                model=MODEL,
                queries=PROMPTS,
                variants=VARIANTS,
                timed_passes=5,
                acceptable_recall=0.95,
            ),
            inference_seconds=seconds,
            db_bytes=db.disk.file_size(),
            expected_ids=targets,
            exact_ids=observed,
            exact=trace(exact, queries),
            scan=trace(reference, queries),
            configurations=[],
        )
        for lists in [16, 64]:
            build = measure(lambda: store.build(lists))
            cfg = dict(
                lists=lists,
                build=build,
                index_bytes=len(pickle.dumps(store.index, protocol=5)),
                sizes=[len(b) for b in store.index.buckets],
                probes=[],
            )
            for probes in [1, 2, 4, 8, 16, 32, 64]:
                if probes > lists:
                    break

                def run(q):
                    return [i for i, _ in store.search(q, K, probes=probes)]

                hits = list(map(run, queries))
                if probes == lists:
                    assert hits == targets
                recall = [len(set(a) & set(b)) / K for a, b in zip(targets, hits)]
                cfg["probes"].append(
                    dict(
                        count=probes,
                        ids=hits,
                        recall=recall,
                        mean_recall=statistics.mean(recall),
                        worst=min(recall),
                        timing=trace(run, queries),
                        peak_bytes=peak(lambda: run(queries[0])),
                    )
                )
            result["configurations"].append(cfg)
        return result


def main():
    with workspace("ivf") as tmp:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        result = experiment(tmp)
        print(save("ivf_tuning", result))
        fig, ax = plt.subplots(figsize=(8, 3.8))
        for cfg, color in zip(result["configurations"], ["#145c71", "#ba561d"]):
            x = [p["timing"]["mean_ms"] for p in cfg["probes"]]
            y = [p["mean_recall"] for p in cfg["probes"]]
            ax.plot(x, y, "o-", color=color, label=f"{cfg['lists']} lists")
            for a, b, p in zip(x, y, cfg["probes"]):
                ax.annotate(
                    str(p["count"]),
                    (a, b),
                    xytext=(0, 7 if cfg["lists"] == 16 else -13),
                    textcoords="offset points",
                    ha="center",
                    fontsize=8,
                    color=color,
                )
        ax.axhline(0.95, ls="--", color="#869599", lw=1, label="95% recall target")
        ax.set(
            xscale="log",
            xlabel="Mean latency in ms (log scale), labels show probes",
            ylabel="Mean Recall@10",
            ylim=(
                min(
                    min(p["mean_recall"] for p in c["probes"])
                    for c in result["configurations"]
                )
                - 0.08,
                1.06,
            ),
        )
        ax.legend(loc="lower right")
        fig.tight_layout()
        save_figure(fig, "ivf_tuning")


if __name__ == "__main__":
    main()
