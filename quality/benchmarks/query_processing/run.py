"""Benchmark CoreDB SQL execution, TPC-H Q1/Q3/Q6 and optimizer decisions.

Run from any directory. Synthetic TPC-H-style data is generated deterministically;
every timed query is checked against an independent reference result.

Usage from the repository root:

    python quality/benchmarks/query_processing/run.py
    python quality/benchmarks/query_processing/run.py --orders 2400 --repeats 3 --batch-size 256

The suite generates deterministic TPC-H-style customer, orders and lineitem data
and verifies Q1, Q3 and Q6 against independent Python reference results. It compares
both execution models over NSM and DSM, performs an OLTP point-query trace, measures
narrow and wide variable-length values, tests join algorithm selection, and measures
index access and optimization ablations. The scan_optimized and no_pushdown variants
disable indexes in both cases to isolate predicate pushdown.

The JSON payload records median trace runtime, CPU time, Windows thread cycles when
available, separately measured peak traced Python allocation, disk/buffer counters,
intermediate row counts, expression and operator batch counts, and estimated and
actual plan cardinalities with full plan visualizations. The generated plots cover
runtime, model memory and batch/I/O indicators, optimizer metrics and a Q3 plan tree.
Batch execution is implemented in Python, with no native SIMD kernels or SIMD
utilization counter.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
import sys
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import save, save_figure, timed, workspace

from coredb import Config, Database, QueryOptions
from tpch import QUERIES, data, date, expected, load


SEED = 42


def thread_cycles():
    """Windows thread-cycle counter when the platform provides it."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.QueryThreadCycleTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_ulonglong)]
    kernel.QueryThreadCycleTime.restype = wintypes.BOOL
    counter = ctypes.c_ulonglong()
    return counter.value if kernel.QueryThreadCycleTime(kernel.GetCurrentThread(), ctypes.byref(counter)) else None


def benchmark(db, queries, reference, options, repeats):
    """Measure a fixed trace, then measure peak Python allocation in a separate run."""
    def run():
        results = [db.execute(sql, params, options=options) for sql, params in queries]
        assert [result.rows for result in results] == reference
        return results

    db.checkpoint()
    run()  # identical warm-up trace for each candidate
    db.reset_stats()
    start_cycles = thread_cycles()
    from harness import summarize
    runs = [timed(run, repeats=1) for _ in range(repeats)]
    timing = summarize([s for s, _ in runs])
    seconds, results = timing["p50_ms"] / 1000, runs[-1][1]
    end_cycles = thread_cycles()
    stats = db.stats()
    plans = [r.plan for r in results]
    metrics = {name: sum(plan.metrics[name] for plan in plans)
               for name in ("cpu_seconds", "vector_calls", "cse_hits", "intermediate_rows", "operator_batches")}
    # Keep timing free of allocation tracing overhead.
    tracemalloc.start()
    try:
        run()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    result = {
        "options": asdict(options),
        "seconds": seconds, "timing": timing,
        "cpu_seconds_last_trace": metrics.pop("cpu_seconds"),
        "thread_cycles_per_trace": None if start_cycles is None or end_cycles is None else
        (end_cycles - start_cycles) // repeats,
        "peak_python_bytes": peak,
        "page_misses_per_trace": stats["pool"]["misses"] / repeats,
        "page_hits_per_trace": stats["pool"]["hits"] / repeats,
        "disk_reads_per_trace": stats["disk"]["reads"] / repeats,
        "disk_writes_per_trace": stats["disk"]["writes"] / repeats,
        "result_rows": sum(len(r.rows) for r in results),
        "correct": True,
        **metrics,
        "plans": [{"tree": plan.to_dict(), "visualization": plan.visualize()} for plan in plans],
    }
    return result


def record(results, section, name, db, queries, reference, options, repeats):
    result = benchmark(db, queries, reference, options, repeats)
    results.setdefault(section, {})[name] = result
    print(f"{section:>17}  {name:<32} {result['seconds'] * 1000:9.2f} ms  "
          f"rows={result['result_rows']:5}  misses={result['page_misses_per_trace']:.0f}", flush=True)


def measure_layout(db, results, dataset, layout, options, repeats):
    reference = expected(dataset)
    points = [row for row in dataset["orders"][::max(1, len(dataset["orders"]) // 20)]][:20]
    point_sql = [("SELECT * FROM orders WHERE o_orderkey = ?", (row[0],)) for row in points]
    for mode in ("vectorized", "materialized"):
        option = replace(options, mode=mode)
        key = f"{layout}_{mode}"
        record(results, "models_oltp", key, db, point_sql, [[row] for row in points], option, repeats)
        for query, sql in QUERIES.items():
            record(results, "tpch", f"{key}_{query}", db, [(sql, None)], [reference[query]], option, repeats)
        sql = "SELECT LENGTH(l_comment), UPPER(l_comment) FROM lineitem ORDER BY l_orderkey, l_linenumber"
        values = [(len(row[9]), row[9].upper()) for row in dataset["lineitem"]]
        record(results, "variable_length", f"{key}_wide", db, [(sql, None)], [values], option, repeats)


def measure_optimizations(db, results, dataset, options, repeats):
    # The written order deliberately starts with the largest relation.
    join_sql = ("SELECT c.c_custkey, COUNT(*) AS n FROM lineitem AS l "
                "JOIN orders AS o ON l.l_orderkey = o.o_orderkey "
                "JOIN customer AS c ON o.o_custkey = c.c_custkey "
                "WHERE c.c_custkey <= 4 GROUP BY c.c_custkey ORDER BY c.c_custkey")
    customers = {row[0] for row in dataset["customer"] if row[0] <= 4}
    orders = {row[0]: row[1] for row in dataset["orders"] if row[1] in customers}
    counts = {}
    for row in dataset["lineitem"]:
        if row[0] in orders:
            c = orders[row[0]]
            counts[c] = counts.get(c, 0) + 1
    join_reference = sorted(counts.items())

    expr_sql = ("SELECT SUM(l_extendedprice * (1 - l_discount)), "
                "AVG(l_extendedprice * (1 - l_discount)) FROM lineitem "
                "WHERE UPPER(l_returnflag) = UPPER('n') AND l_quantity > 1 + 2")
    amounts = [row[3] * (1 - row[4]) for row in dataset["lineitem"] if row[6] == "N" and row[2] > 3]
    expr_reference = [(sum(amounts), sum(amounts) / len(amounts))] if amounts else [(None, None)]
    for name, changes in {
        "optimized": {},
        "scan_optimized": {"use_indexes": False},
        "no_pushdown": {"use_indexes": False, "predicate_pushdown": False},
        "no_pruning": {"projection_pruning": False},
        "written_join_order": {"join_reordering": False},
        "unoptimized": {"use_indexes": False, "predicate_pushdown": False, "projection_pruning": False,
                        "join_reordering": False, "constant_folding": False, "common_subexpressions": False},
    }.items():
        record(results, "joins_optimizer", name, db, [(join_sql, None)], [join_reference],
               replace(options, **changes), repeats)
    for name, changes in {
        "optimized": {}, "no_constant_folding": {"constant_folding": False},
        "no_cse": {"common_subexpressions": False},
        "neither": {"constant_folding": False, "common_subexpressions": False},
    }.items():
        record(results, "expressions", name, db, [(expr_sql, None)], [expr_reference],
               replace(options, **changes), repeats)

    algorithm_sql = ("SELECT o.o_orderkey, l.l_linenumber FROM orders AS o "
                     "JOIN lineitem AS l ON o.o_orderkey = l.l_orderkey "
                     "WHERE o.o_orderkey <= 30 AND l.l_orderkey <= 30 ORDER BY o.o_orderkey, l.l_linenumber")
    algorithm_ref = [(row[0], row[1]) for row in dataset["lineitem"] if row[0] <= 30]
    for algorithm in ("auto", "hash", "sort_merge", "nested_loop"):
        record(results, "join_algorithms", algorithm, db, [(algorithm_sql, None)], [algorithm_ref],
               replace(options, join_algorithm=algorithm), repeats)

    # B+ equality, LSM equality/range, broad range, and independent B+/LSM predicates.
    key = dataset["orders"][len(dataset["orders"]) // 2][0]
    low, high = date(1994, 1, 1), date(1994, 2, 1)
    access_queries = {
        "btree_equality": ("SELECT o_orderkey FROM orders WHERE o_orderkey = ?", (key,), [(key,)]),
        "lsm_range": ("SELECT l_orderkey, l_linenumber FROM lineitem WHERE l_orderkey BETWEEN ? AND ? "
                      "ORDER BY l_orderkey, l_linenumber", (key, key + 2),
                      [(r[0], r[1]) for r in dataset["lineitem"] if key <= r[0] <= key + 2]),
        "broad_range": ("SELECT l_orderkey, l_linenumber FROM lineitem WHERE l_orderkey >= 1 "
                        "ORDER BY l_orderkey, l_linenumber", None, [(r[0], r[1]) for r in dataset["lineitem"]]),
        "multi_predicate": ("SELECT l_orderkey, l_linenumber FROM lineitem WHERE l_shipdate >= ? AND "
                            "l_shipdate < ? AND l_discount = ? ORDER BY l_orderkey, l_linenumber",
                            (low, high, Decimal("0.06")),
                            [(r[0], r[1]) for r in dataset["lineitem"] if low <= r[8] < high and r[4] == Decimal("0.06")]),
    }
    for name, (sql, params, ref) in access_queries.items():
        for use_indexes in (True, False):
            record(results, "access_paths", f"{name}_{'optimized' if use_indexes else 'scan'}",
                   db, [(sql, params)], [ref], replace(options, use_indexes=use_indexes), repeats)


def plot(results, suffix=""):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    paths = []
    sections = (("models_oltp", "Point-query trace"), ("tpch", "TPC-H-style analytical queries"),
                ("variable_length", "Variable-length text scan"),
                ("joins_optimizer", "Join optimizer"), ("expressions", "Expression optimizer"),
                ("join_algorithms", "Join algorithms"), ("access_paths", "Index versus scan"))
    fig, axes = plt.subplots(4, 2, figsize=(15, 19))
    for ax, (section, title) in zip(axes.flat, sections):
        values = results[section]
        labels = [name.replace("_", " ") for name in values]
        ax.barh(labels, [v["seconds"] * 1000 for v in values.values()], color="#35728c")
        ax.invert_yaxis()
        ax.set_title(title)
        ax.set_xlabel("Median trace time (ms)")
        ax.grid(axis="x", alpha=.2)
    axes.flat[-1].axis("off")
    fig.tight_layout()
    paths.append(save_figure(fig, "query_processing_runtime" + suffix))

    values = results["joins_optimizer"]
    fig, axes = plt.subplots(1, 3, figsize=(15, 5))
    labels = [name.replace("_", "\n") for name in values]
    for ax, metric, title in zip(axes, ("intermediate_rows", "peak_python_bytes", "page_misses_per_trace"),
                                ("Intermediate rows", "Peak Python allocation (bytes)", "Buffer misses per trace")):
        ax.bar(range(len(labels)), [v[metric] for v in values.values()], color="#4b8364")
        ax.set_xticks(range(len(labels)), labels, fontsize=9)
        ax.set_title(title)
        ax.grid(axis="y", alpha=.2)
    fig.tight_layout()
    paths.append(save_figure(fig, "query_processing_optimizer" + suffix))

    values = {**results["models_oltp"], **results["tpch"]}
    fig, axes = plt.subplots(1, 3, figsize=(15, 7))
    labels = [name.replace("_", " ") for name in values]
    for ax, metric, title in zip(axes, ("peak_python_bytes", "operator_batches", "page_misses_per_trace"),
                                ("Peak Python allocation (bytes)", "Operator batch calls", "Buffer misses per trace")):
        ax.barh(labels, [v[metric] for v in values.values()],
                color=["#35728c" if "vectorized" in name else "#db8e51" for name in values])
        ax.invert_yaxis()
        ax.set_title(title)
        ax.grid(axis="x", alpha=.2)
    fig.tight_layout()
    paths.append(save_figure(fig, "query_processing_models" + suffix))

    root = results["tpch"]["dsm_vectorized_Q3"]["plans"][0]["tree"]["root"]
    nodes, edges, positions = [], [], {}
    leaf_count = 0

    def visit(node, depth, parent=None):
        nonlocal leaf_count
        idx = len(nodes)
        nodes.append((depth, node))
        if parent is not None:
            edges.append((parent, idx))
        if node["children"]:
            children = [visit(child, depth + 1, idx) for child in node["children"]]
            x = sum(children) / len(children)
        else:
            x = leaf_count
            leaf_count += 1
        positions[idx] = (x, -depth)
        return x

    visit(root, 0)
    max_depth = max(d for d, _ in nodes)
    fig, ax = plt.subplots(figsize=(max(7, leaf_count * 3), max(5, (max_depth + 1) * .95)))
    for parent, child in edges:
        x, y = positions[parent]
        xx, yy = positions[child]
        ax.annotate("", xy=(xx, yy + .22), xytext=(x, y - .22),
                    arrowprops={"arrowstyle": "->", "color": "#89949c"})
    for idx, (depth, node) in enumerate(nodes):
        x, y = positions[idx]
        label = node["operator"]
        if node["details"].get("table"):
            label += f"\n{node['details']['table']}"
        label += f"\nest. {node['estimated_rows']:.1f} | actual {node['actual_rows']}\ncost {node['estimated_cost']:.1f}"
        ax.text(x, y, label, ha="center", va="center", fontsize=9,
                bbox={"boxstyle": "round,pad=.4", "facecolor": "#e1eff5", "edgecolor": "#35728c"})
    ax.set_xlim(-.5, leaf_count - .5)
    ax.set_ylim(-max_depth - .6, .6)
    ax.axis("off")
    ax.set_title("TPC-H Q3 physical query plan — DSM, vectorized")
    fig.tight_layout()
    paths.append(save_figure(fig, "query_processing_plan" + suffix))
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--orders", type=int, default=1200)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--batch-size", type=int, default=128)
    args = parser.parse_args()
    if args.orders < 20 or args.repeats < 1 or args.batch_size < 1:
        parser.error("orders must be at least 20; repeats and batch size must be positive")
    options = QueryOptions(batch_size=args.batch_size)
    config = Config(buffer_frames=48, replacement_policy="lru")
    dataset = data(args.orders, SEED, wide=True)
    results = {}
    payload = {"config": {"seed": SEED, "repeats": args.repeats, "batch_size": args.batch_size,
                          "page_size": config.page_size, "buffer_frames": config.buffer_frames,
                          "replacement_policy": config.replacement_policy,
                          "rows": {name: len(rows) for name, rows in dataset.items()},
                          "data": "synthetic TPC-H-style dataset, no official scale-factor claim",
                          "native_simd_kernels": False, "simd_utilization_measured": False,
                          "memory_metric": "peak traced Python allocation, separate execution"},
               "queries": QUERIES, "results": results}
    with workspace("query_processing") as tmp:
        for layout in ("nsm", "dsm"):
            with Database(str(tmp / f"{layout}.db"), config) as db:
                load(db, dataset, layout)
                measure_layout(db, results, dataset, layout, options, args.repeats)
                if layout == "dsm":
                    measure_optimizations(db, results, dataset, options, args.repeats)
        narrow = data(args.orders, SEED, wide=False)
        with Database(str(tmp / "narrow.db"), config) as db:
            load(db, narrow, "dsm")
            sql = "SELECT LENGTH(l_comment), UPPER(l_comment) FROM lineitem ORDER BY l_orderkey, l_linenumber"
            ref = [(len(row[9]), row[9].upper()) for row in narrow["lineitem"]]
            for mode in ("vectorized", "materialized"):
                record(results, "variable_length", f"dsm_{mode}_narrow", db, [(sql, None)], [ref],
                       replace(options, mode=mode), args.repeats)
        suffix = "" if args.orders == 1200 else f"_{args.orders}"
        print("saved", save("query_processing" + suffix, payload))
        for path in plot(results, suffix):
            print("saved", path)


if __name__ == "__main__":
    main()
