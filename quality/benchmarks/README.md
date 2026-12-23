# Benchmarks (`quality/benchmarks/`)

This directory contains reproducible performance benchmarks for **CoreDB** (`engine/src/coredb`) and its real-world applications (`applications/`).

Each benchmark runs a controlled workload and records data for the [final report](../reports/README.md). The [tests](../tests/) check functional correctness separately.

---

## Architecture & Directory Layout

Every benchmark topic lives in its own subdirectory under `quality/benchmarks/` and outputs standardized data and figures to `quality/analysis/results/`:

```text
quality/
├── benchmarks/
│   ├── README.md                  This guide
│   ├── harness.py                 Shared utilities: timing, workspaces, JSON & figure output
│   └── <topic>/
│       └── run.py                 Self-contained benchmark entry point for a feature or comparison
├── analysis/
│   └── results/                   AUTO-GENERATED: Raw JSON metrics (*.json) & plots (figures/*.png)
└── reports/                       Technical report, analysis and architecture notes
```

* **`quality/benchmarks/<topic>/run.py`:** Each subsystem, data structure, algorithm, or application comparison gets its own `<topic>/` folder with a `run.py` entry point.
* **`quality/analysis/results/`:** Build artifacts generated automatically by `run.py`. Never edit these files by hand.
* **`quality/reports/`:** Technical reports that interpret the generated JSON metrics and embed the generated figures (`../analysis/results/figures/<name>.png`).

---

## Running Benchmarks

From the repository root, install the plotting, retail baseline and embedding dependencies in a Python 3.12 virtual environment. The harness adds the local engine source to the import path. The first full vector benchmark downloads the [pretrained model](../../applications/README.md#rebuild-the-embeddings).

```bash
python -m pip install -r requirements.txt
python quality/run_all.py benchmarks
```

To run one topic, substitute its directory name in the command below. The index benchmark takes `--balanced` or `--stress` and the query benchmark takes `--repeats 5` for the reported configuration.

```bash
python quality/benchmarks/<topic>/run.py
```

### Execution Lifecycle

When any `run.py` script executes:
1. `workspace("<topic>")` creates an isolated temporary directory inside `quality/.tmp/`.
2. Real database files and workloads are created and executed using deterministic random seeds.
3. Summary results are printed to `stdout`.
4. Structured metrics (alongside Python, OS, CPU, and CoreDB version metadata) are saved to `quality/analysis/results/<topic>.json`.
5. High-DPI plots (`130 dpi`) are saved to `quality/analysis/results/figures/<topic>*.png`.
6. The temporary workspace in `quality/.tmp/` is automatically removed upon exit.

---

## The Benchmark Harness (`harness.py`)

All benchmarks **must** build on `harness.py` rather than implementing custom timers, output paths, or temporary directory logic:

| Utility | Signature | Purpose |
| :--- | :--- | :--- |
| **`workspace`** | `workspace(prefix="bench")` | Context manager that creates `quality/.tmp/<prefix>-*`, redirects `tempfile.tempdir` and `MPLCONFIGDIR` into it, and cleans up all files on exit (even if an exception occurs). |
| **`timed`** | `timed(fn, repeats=3)` | Runs `fn()` `repeats` times with `time.perf_counter()` and returns `(median_seconds, last_result)`. |
| **`save`** | `save(name, payload)` | Prepends environment metadata (`python`, `platform`, `machine`, `cpu_count`, `coredb` version) and writes JSON to `quality/analysis/results/<name>.json`. |
| **`save_figure`** | `save_figure(fig, name)` | Saves a `matplotlib` figure to `quality/analysis/results/figures/<name>.png` at `130 dpi` and closes the figure to free memory. |

---

## Contributor Rules & Best Practices

### 1. Fairness & Reproducibility
* **Deterministic Seeding:** Always instantiate local RNGs with explicit seeds (`rnd = random.Random(SEED)`). Never rely on global unseeded randomness.
* **Controlled Comparisons:** When comparing two or more implementations, algorithms, configurations, or engines, ensure every candidate runs against the **exact same dataset, schema, workload trace, page size, and buffer pool capacity**.
* **Isolate Setup from Measurement:** Flush dirty pages and reset statistics immediately before measuring an operation:
  ```python
  db.checkpoint()
  db.reset_stats()
  ```
* **Account for Repeats in Counters:** `timed(fn, repeats=R)` runs `fn` `R` times while `db.stats()` accumulates totals across all runs. Divide cumulative counters (e.g., `misses // R`) when reporting per-run averages.

### 2. Workspace & Temporary File Hygiene
* **Keep Everything Inside the Repo:** Never write database files or caches to `/tmp`, the OS temp directory, or the current working directory. All temporary files belong inside the `tmp` path yielded by `workspace("<topic>")`.
* **Render Plots Inside `workspace()`:** Matplotlib writes font and build caches to `MPLCONFIGDIR`. Because `workspace()` points `MPLCONFIGDIR` inside `quality/.tmp/`, always call `plot()` *inside* the `with workspace(...)` block so Matplotlib's cache is deleted when the script finishes.
* **Close File Handles Explicitly:** On Windows, open file handles lock directories and prevent cleanup. Always use `with Database(...) as db:` or close low-level managers (`disk.close()`) in a `finally:` block before exiting `workspace()`.

### 3. Dependency & Module Boundaries
* **Engine Isolation:** Benchmarks in `quality/` may import from `coredb` and `applications/`, but `engine/src/coredb` must never import anything from `quality/`.
* **Lazy-Load Plotting Libraries:** Import `matplotlib` and set `matplotlib.use("Agg")` inside your `plot()` function rather than at module top-level so headless environments work cleanly and non-plotting imports stay fast.
* **Never Hand-Edit Results:** Treat `quality/analysis/results/` strictly as generated output. If results are outdated or flawed, update the code and re-run the benchmark.

---

## Adding a New Benchmark

When adding a new engine capability (e.g., index structures, query execution, object storage, concurrency, security) or an application-level comparison:

### 1. Create the Benchmark Folder
Create `quality/benchmarks/<topic>/run.py`, choosing a clear, descriptive `<topic>` name that matches the output JSON filename (`analysis/results/<topic>.json`).

### 2. Start from the Standard Template

```python
"""Benchmark: <concise summary of what is measured or compared>.

Writes analysis/results/<topic>.json and analysis/results/figures/<topic>.png.
Temporary files live in quality/.tmp/ and are deleted when the script ends.
"""
from __future__ import annotations

import os
import random
import sys
from pathlib import Path

# Allow running from any working directory without installing packages
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import save, save_figure, timed, workspace  # noqa: E402

from coredb import Config, Database  # noqa: E402

SEED = 42
REPEATS = 3


def plot(results: dict) -> list[Path]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(8, 4.5))
    # ... render comparison charts from `results` ...
    fig.tight_layout()
    return [save_figure(fig, "<topic>")]


def main() -> None:
    results = {
        "config": {"seed": SEED, "repeats": REPEATS},
        "results": {},
    }

    with workspace("<topic>") as tmp:
        db_path = os.path.join(tmp, "bench.db")
        with Database(db_path, Config(buffer_frames=128)) as db:
            # 1. Generate deterministic workload/data using SEED
            # 2. Reset state prior to timed execution
            db.checkpoint()
            db.reset_stats()

            secs, _ = timed(lambda: ..., repeats=REPEATS)
            st = db.stats()

            results["results"]["workload_a"] = {
                "seconds": round(secs, 4),
                "page_misses": st["pool"]["misses"] // REPEATS,
                "hit_ratio": round(st["pool"]["hit_ratio"], 4),
            }

        print("saved", save("<topic>", results))
        for fig_path in plot(results):
            print("saved", fig_path)


if __name__ == "__main__":
    main()
```

### 3. Verify & Document
1. Execute `python quality/benchmarks/<topic>/run.py` and verify that:
   * `quality/analysis/results/<topic>.json` is generated with valid config and metrics.
   * `quality/analysis/results/figures/<topic>*.png` renders clearly with legible axes and legends.
   * `quality/.tmp/` is completely removed after completion.
2. Some benchmark files needs arguments before run; Use `python quality/benchmarks/index_structures/run.py --<option>` to specify argument options. Refer to each benchmark module **docstring** to have an idea about supported run options.
3. Document the findings and trade-offs in `quality/reports/`, linking any generated figures via `../analysis/results/figures/<name>.png`.
## Integrated experiments

From the repository root install `requirements.txt` and use
`python quality/run_all.py` to refresh the tests, demo, raw data and charts.
Run `python quality/run_all.py verify` for just the tests and demonstration.
The extended runner executes the following additional benchmarks individually.

| Command | What the raw data includes |
|---|---|
| `python quality/benchmarks/recovery/run.py` | Disposable retail stores, child exit code, WAL bytes, redo/undo actions, service restart and integrity checks |
| `python quality/benchmarks/distributed/run.py` | One and three processes, two shards, read and write timing, failover, replay and loss of quorum |
| `python quality/benchmarks/vector_search/run.py` | MiniLM inference, exact vs independent scan, IVF build, memory, recall, filters, sizes and per-query latency |
| `python quality/benchmarks/retail_applications/run.py` | Matched CoreDB and SQLAlchemy traces, aggregate results, image checks and timings |

`harness.summarize(seconds)` retains observations, population standard
deviation, p50, nearest-rank p95 for these sample sizes, and serial operations
per second. `measure(fn, repeats=5)` warms once then times five calls.
A write warm-up is part of the final state of both retail stores. The raw
measurements and plots are tracked so benchmarks can be reviewed offline.

## Contention, failover and larger queries

* `python quality/benchmarks/contention/run.py` exercises 1, 4 and 8 writers on shared and independent integer keys. Each of six configurations runs one warm-up and five measured rounds of 64 updates against the same database. Report aggregate throughput from round elapsed time. The per-request latency samples include queueing. The script validates indexes, reopen, open file counts, history and lock cleanup. It also measures background TCP elections with one blocked route and a 20 ms tick.
* `python quality/benchmarks/query_processing/run.py --orders 6000 --repeats 5` repeats the query suite at five times the standard order count. Custom order counts add a suffix to the saved files so both sizes remain available.

## IVF tuning at 4,096 vectors

Run `python quality/benchmarks/vector_search/tune.py` to embed eight variations
of 512 catalog descriptions, build 16 and 64 inverted lists and vary the number
of probes. The test checks exact top ten and full-probe search against an
independent ranking. Compare per-prompt recall, worst recall and mean recall
in [the raw data](../analysis/results/ivf_tuning.json). Averages can hide a
miss on one query. The build and query measurements use five passes after
warm-up. The initial 4,096-record encoding is a single setup workload
with its wall-clock duration recorded separately.

The retail runner uses a second seeded fixture for returns and restocking.
Each return timing covers a fresh sale, shipment, delivery, return request,
approval and completion. Each restock timing covers one supplier order and
two receipts. Gross sales on the original 30 orders remain comparable.

Run `python quality/check_evidence.py` to validate the committed files
offline. This recomputes the recorded latency summaries and per-prompt
recall, checks saved row counts and recovery outcomes, and checks the
test and demo transcripts. It does not re-execute the benchmarks.
