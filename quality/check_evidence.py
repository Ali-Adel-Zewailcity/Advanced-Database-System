"""Check saved measurements offline without changing any evidence."""

import json
import math
import re
import statistics
from pathlib import Path

DATA = Path(__file__).resolve().parent / "analysis/results"


def load(name):
    return json.loads((DATA / (name + ".json")).read_text())


def check(condition, label):
    if not condition:
        raise ValueError(f"Evidence check failed for {label}")


def timings(value, name):
    if isinstance(value, list):
        for child in value:
            timings(child, name)
    elif isinstance(value, dict):
        if "samples_ms" in value:
            samples = value["samples_ms"]
            check(len(samples) >= 5 and min(samples) > 0, name)
            for field, expected in [
                ("mean_ms", statistics.mean(samples)),
                ("stdev_ms", statistics.pstdev(samples)),
                ("p50_ms", statistics.median(samples)),
                ("p95_ms", sorted(samples)[math.ceil(0.95 * len(samples)) - 1]),
                ("ops_s", 1000 / statistics.mean(samples)),
            ]:
                check(
                    math.isclose(value[field], expected, abs_tol=1e-8),
                    f"{name} {field}",
                )
        for label, child in value.items():
            timings(child, f"{name}.{label}")


def main():
    for path in sorted(DATA.glob("*.json")):
        timings(load(path.stem), path.stem)
    policy = load("policies")
    for trace in policy["by_workload"].values():
        for counters in trace.values():
            check(
                0 <= counters["misses"] <= policy["config"]["accesses"], "pool misses"
            )
    layouts = load("layouts")
    for layout in layouts["layouts"].values():
        size = layout["storage"]
        check(
            size["pages"] * layouts["config"]["page_size"] == size["bytes"],
            "layout size",
        )
    for suffix in ("", "_balanced"):
        for rates in load("index_structures" + suffix)["vs_scan"][
            "selectivity"
        ].values():
            check(
                len({v["rows_per_query"] for v in rates.values()}) == 1, "index vs scan"
            )
    for suffix in ("", "_6000"):
        for group in load("query_processing" + suffix)["results"].values():
            check(
                all(v["correct"] and v["plans"] for v in group.values()), "SQL results"
            )
    for phase, trace in load("recovery")["results"].items():
        n = int(phase == "after_commit")
        check(len(trace["samples"]) == 5, phase)
        for v in trace["samples"]:
            check(
                v["correct"]
                and v["orders"] == v["items"] == n
                and v["stock"] == [100 - 2 * n, 2 * n],
                phase,
            )
    for result in load("distributed")["results"].values():
        check(
            result["correct"] and len({v["applied"] for v in result["positions"]}) == 1,
            "replication",
        )
    contention = load("contention")
    for w in contention["writers"]:
        check(
            w["correct"] and w["descriptors_before"] == w["descriptors_after"],
            "resource cleanup",
        )
        for i, r in enumerate(w["rounds"], 2):
            check(
                sum(r["counts"]) == i * contention["config"]["writes_per_round"],
                "writer counts",
            )
    for v in contention["tcp"]["outcomes"]:
        check(
            v["new"] != v["old"] and len(set(v["applied"])) == 1, "automatic election"
        )
    exact = 0
    for run in load("vector_search")["results"]:
        for v in run["runs"]:
            check(v["exact"]["ids"] == v["expected_ids"], "exact ranking")
            exact += len(v["expected_ids"])
    tuning = load("ivf_tuning")
    check(tuning["exact_ids"] == tuning["expected_ids"], "scaled exact ranking")
    for cfg in tuning["configurations"]:
        check(sum(cfg["sizes"]) == tuning["config"]["n"], "IVF lists")
        for trial in cfg["probes"]:
            scores = [
                len(set(a) & set(b)) / tuning["config"]["k"]
                for a, b in zip(trial["ids"], tuning["expected_ids"], strict=True)
            ]
            check(
                scores == trial["recall"] and min(scores) == trial["worst"],
                "per-prompt recall",
            )
            check(statistics.mean(scores) == trial["mean_recall"], "mean recall")
        check(cfg["probes"][-1]["ids"] == tuning["expected_ids"], "all-list ranking")
    app = load("retail_applications")
    check(app["correct"] and app["outputs"]["refunds"] == ["6.37"] * 6, "retail")
    check(app["outputs"]["stock_after_supply"] == [118, 0], "receipts")
    run = (DATA / "tests.txt").read_text()
    match = re.search(r"(\d+) passed in ", run)
    check(match and run.count(" PASSED ") == int(match[1]), "pytest transcript")
    check(
        (DATA / "demo.txt").read_text().strip().endswith("Reopen checks passed"), "demo"
    )
    print(
        f"Evidence consistent. {match[1]} tests, {exact + len(tuning['expected_ids'])} exact comparisons."
    )


if __name__ == "__main__":
    main()
