# CoreDB final results

The [15-page technical report](Final-Report.pdf) covers the design, measurement
protocol, results, limitations and reproduction steps for M1–M7 and the
[Retail Orders application](../../applications/README.md). Pages 2–3 explain
the architecture and how to interpret the measurements.

| Report pages | Experiment | Recorded evidence |
|---|---|---|
| 4 | M1 buffer replacement and row vs column storage | [Policy traces](../analysis/results/policies.json) and [layout timings](../analysis/results/layouts.json) |
| 5–6 | M2 B+ tree, LSM, compaction and scans | [Balanced profile](../analysis/results/index_structures_balanced.json) and [stress profile](../analysis/results/index_structures.json) |
| 7–8 | M3 TPC-H-style queries, join choices and optimizer changes | [Timings and plans](../analysis/results/query_processing.json) and [Q3 plan](../analysis/results/figures/query_processing_plan.png) |
| 9 | M4 transaction isolation, lock conflicts and process crashes | [Test outcomes](../analysis/results/tests.txt) and [15 recorded recoveries](../analysis/results/recovery.json) |
| 10 | M5 consensus, two-shard commits and failover | [Worker configuration](topology.md) and [timings and log positions](../analysis/results/distributed.json) |
| 11–12 | M5 exact search and M7 embeddings, IVF and filters | [Ranked IDs, recall, latency and memory](../analysis/results/vector_search.json) |
| 13 | Retail workflow on CoreDB and SQLAlchemy with SQLite | [Service timings and checked outputs](../analysis/results/retail_applications.json) |
| 14–15 | M6 integration, verification and reproduction | [Demo transcript](../analysis/results/demo.txt) and [runner](../run_all.py) |

## Findings

All 349 tests passed. Each crash before commit restored the original stock
and removed the pending order. Every crash after durable commit preserved
both the order and the stock change. Exact ranking matched the independent
scan for all 144 comparisons across six prompts and 24 configurations.

Both stores agreed on the checked retail outputs. A two-line checkout averaged
20.62 ms on CoreDB and 2.59 ms on SQLite. CoreDB serializes writers and
copies a database snapshot for the transaction. The three-process replication
test used one machine. The demo publishes receipts in a separate replicated
transaction after checkout.

## Reproduce the measurements

Follow the [setup instructions](../../README.md#run-the-final-project).
Use `python quality/run_all.py verify` to refresh the test and demo logs.
Use `python quality/run_all.py benchmarks` to regenerate the nine JSON
files and [charts](../analysis/results/figures/). The PDF describes the
saved run. Rerunning the benchmarks updates the data files independently.

The older [storage report](Benchmark%20Report.md) and [index report](index_structures.md)
describe earlier runs. Use the PDF and linked evidence above for this branch.
