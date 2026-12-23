# CoreDB final results

The [21-page technical report](Final-Report.pdf) covers the design, measurement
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
| 14 | M6 integrated scenario and review | [Demo transcript](../analysis/results/demo.txt) |
| 15–16 | M4 and M5 contention, TCP partitions and automatic elections | [Writer samples and vote outcomes](../analysis/results/contention.json) and [latency chart](../analysis/results/figures/contention.png) |
| 17 | M3 scaling to 6,000 orders | [44 query configurations](../analysis/results/query_processing_6000.json) and [Q3 plan](../analysis/results/figures/query_processing_plan_6000.png) |
| 18 | M7 list count and probe tuning on 4,096 embeddings | [Per-prompt recall](../analysis/results/ivf_tuning.json) and [chart](../analysis/results/figures/ivf_tuning.png) |
| 19 | Retail operations and browser UI | [Dashboard guide](../../applications/README.md#retail-dashboard) and [HTTP tests](../tests/applications/test_dashboard.py) |
| 20–21 | Requirement coverage, credits and reproduction | [Offline checker](../check_evidence.py) and [runner](../run_all.py) |

## Findings

All 365 tests passed. Each crash before commit restored the original stock
and removed the pending order. Every crash after durable commit preserved
both the order and the stock change. Exact ranking matched the independent
scan for all 150 comparisons. These include six prompts across 24 smaller
configurations and six more comparisons against the 4,096-record catalog.
The TCP monitor recovered from five measured leader partitions in 79.93 ms
on average. Each recovered replica agreed on the applied log position.

Both stores agreed on the checked retail outputs. A two-line checkout averaged
25.04 ms on CoreDB and 2.04 ms on SQLite. CoreDB overlaps point updates to
different keys but serializes publication. Merging changes can require a
second database copy. The three-process replication
test used one machine. The demo publishes receipts in a separate replicated
transaction after checkout.

## Reproduce the measurements

Follow the [setup instructions](../../README.md#run-the-final-project).
Use `python quality/check_evidence.py` to check the saved data offline.
Use `python quality/run_all.py verify` to refresh the test and demo logs.
Use `python quality/run_all.py benchmarks` to regenerate the twelve JSON
files and [charts](../analysis/results/figures/). The PDF describes the
saved run. Rerunning the benchmarks updates the data files independently.

The older [storage report](Benchmark%20Report.md) and [index report](index_structures.md)
describe earlier runs. Use the PDF and linked evidence above for this branch.
