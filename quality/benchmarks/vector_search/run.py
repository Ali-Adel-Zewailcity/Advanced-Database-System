"""Pretrained inference, exact ranking against independent scan and IVF tradeoffs."""

from pathlib import Path
import math
import pickle
import statistics
import sys
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import measure, save, save_figure, workspace, timed, summarize, QUALITY_DIR

sys.path.insert(0, str(QUALITY_DIR.parent))
from applications.embeddings import Encoder, MODEL
from applications.retail_common.catalog import product, PROMPTS
from coredb import Database
from coredb.vector import VectorStore


def peak(fn):
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def trace(fn, queries):
    fn(queries[0])
    durations = []
    for _ in range(5):
        for q in queries:
            durations.append(timed(lambda: fn(q), 1)[0])
    return summarize(durations)


def scenario(tmp, rows, queries, n, d):
    with Database(tmp / f"vectors-{n}-{d}.db") as db:
        store = VectorStore(db, "products", d, MODEL)
        with db.transaction():
            for i, (row, text) in enumerate(rows[:n], 1):
                store.upsert(i, row[:d], text)
        db.checkpoint()
        data = list(store.records())
        result = dict(
            n=n,
            d=d,
            file_bytes=db.disk.file_size(),
            build=measure(store.build),
            build_peak_bytes=peak(store.build),
            index_bytes=len(pickle.dumps(store.index, protocol=5)),
            runs=[],
        )
        queries = [q[:d] for q in queries]
        for k in (3, 10):
            for share in (1, 0.25):
                cutoff = int(n * share)
                filters = (
                    {}
                    if share == 1
                    else dict(
                        sql="SELECT source_id FROM vec_products WHERE source_id <= ?",
                        params=[cutoff],
                    )
                )

                def scan(q):
                    def score(row):
                        v = row[1]
                        return -sum(a * b for a, b in zip(v, q)) / (
                            math.hypot(*q) * math.hypot(*v)
                        ), row[0]

                    return [
                        i
                        for i, _ in sorted(
                            (r for r in data if r[0] <= cutoff), key=score
                        )[:k]
                    ]

                exact = [scan(q) for q in queries]
                trial = dict(
                    k=k, share=share, reference=trace(scan, queries), expected_ids=exact
                )
                for name, probes in (("exact", None), ("ivf1", 1), ("ivf4", 4)):

                    def search(q):
                        return [
                            i for i, _ in store.search(q, k, probes=probes, **filters)
                        ]

                    actual = [search(q) for q in queries]
                    assert all(all(key <= cutoff for key in ids) for ids in actual)
                    if probes is None:
                        assert actual == exact
                    recall = statistics.mean(
                        len(set(b) & set(a)) / k for a, b in zip(actual, exact)
                    )
                    trial[name] = dict(
                        timing=trace(search, queries),
                        recall=recall,
                        ids=actual,
                        peak_bytes=peak(lambda: search(queries[0])),
                    )
                result["runs"].append(trial)
        return result


def plot(results):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(10, 3.6))
    subset = [r for r in results if r["d"] == 384]
    for key, color in zip(["exact", "ivf1", "ivf4"], ["#145c71", "#de8638", "#468958"]):
        x = [r["n"] for r in subset]
        values = [r["runs"][2][key] for r in subset]
        axes[0].plot(
            x, [v["timing"]["mean_ms"] for v in values], "o-", label=key, color=color
        )
        axes[1].plot(x, [v["recall"] for v in values], "o-", label=key, color=color)
    axes[0].set_yscale("log")
    axes[0].set_ylabel("Mean query time (ms, log scale)")
    axes[1].set_ylim(0, 1.05)
    axes[1].set_ylabel("Recall@10")
    for ax in axes:
        ax.set_xlabel("384-dimensional vectors")
        ax.legend()
    fig.tight_layout()
    save_figure(fig, "vector_search")


def main():
    with workspace("vector") as tmp:
        encoder = Encoder()
        texts = [product(i)[2] for i in range(1, 513)]
        inference = measure(lambda: encoder.encode(texts))
        queries = encoder.encode(list(PROMPTS))
        query_time = measure(lambda: encoder.encode([PROMPTS[0]]))
        rows = list(zip(encoder.encode(texts), texts))
        results = [
            scenario(tmp, rows, queries, n, d)
            for n in (64, 256, 512)
            for d in (96, 384)
        ]
        print(
            save(
                "vector_search",
                dict(
                    config=dict(
                        model=MODEL,
                        metric="cosine",
                        lists=12,
                        queries=PROMPTS,
                        repeats=5,
                        seed=42,
                    ),
                    inference_512=inference,
                    query_inference=query_time,
                    results=results,
                ),
            )
        )
        plot(results)


if __name__ == "__main__":
    main()
