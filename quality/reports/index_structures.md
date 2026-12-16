# Index Structures Benchmark Report

## 1. Scope

This report compares CoreDB's B+ Tree and LSM Tree implementations using the complete nine-experiment suite in `quality/benchmarks/index_structures/run.py`.

The reported run used the **balanced** profile. It executes every experiment, including the small-index sweep, but uses a smaller workload than the optional stress profile so that the full suite can be repeated routinely.

| Setting | Value |
|---|---:|
| Python | 3.13.5 |
| Platform | Linux x86_64 |
| CPU count visible to the process | 3 |
| Page size | 4,096 bytes |
| B+ Tree buffer pool | 64 frames (256 KiB) |
| LSM MemTable budget | 262,144 bytes |
| Main insert dataset | 20,000 entries |
| Mixed workload preload / operations | 5,000 / 2,000 |
| Repeats | 2 (grid repeats: 2) |
| Random seed | 42 |

All results are specific to this runtime and configuration. They should not be treated as universal index rankings.

## 2. Insert and build performance

| Operation | B+ Tree | LSM Tree |
|---|---:|---:|
| Sequential insert throughput | 32,292 entries/s | 257,948 entries/s |
| Random insert throughput | 33,321 entries/s | 219,928 entries/s |
| Sequential insert write amplification | 7.56x | 3.69x |
| Random insert write amplification | 53.31x | 3.69x |
| Bulk load time (B+ Tree) | 0.0321 s | Not applicable |
| Index size after sequential build | 811,008 B | 396,460 B |

The B+ Tree bulk-load path is substantially faster than inserting the same entries individually. LSM Tree insertion is faster in this run and reports lower physical write amplification. The high random-insert B+ Tree write amplification deserves attention when interpreting this implementation's current page layout and buffer-pool write behavior.

![Basic index comparison](../analysis/results/figures/index_structures_basic.png)

## 3. Read performance

| Operation | B+ Tree | LSM Tree | LSM without automatic compaction |
|---|---:|---:|---:|
| Point lookup hit | 25.8 µs | 20.5 µs | 53.7 µs |
| Point lookup miss | 30.8 µs | 17.5 µs | 49.4 µs |
| Short range scan | 133.6 µs | 94.2 µs | 161.6 µs |

The compacted LSM configuration was faster for the measured read cases. Disabling compaction increased lookup and range-scan latency in this run, illustrating why SSTable count and compaction policy need to be considered together.

## 4. Mixed and small-index workloads

The mixed-workload grid varies the write share (0%, 10%, 30%, 50%, 70%, 90%) and the range-scan share among reads (0%, 30%, 60%). The reported ratio is LSM throughput divided by B+ Tree throughput; values above 1 mean LSM was faster.

| Range share among reads | 0% writes | 10% writes | 30% writes | 50% writes | 70% writes | 90% writes |
|---|---:|---:|---:|---:|---:|---:|
| 0% | 2.430x | 2.124x | 2.479x | 3.753x | 4.343x | 5.942x |
| 30% | 1.976x | 2.149x | 2.055x | 2.768x | 2.823x | 5.151x |
| 60% | 1.937x | 1.935x | 2.179x | 2.379x | 2.513x | 3.869x |

The small-index experiment uses a 90%-write workload and confirms that the corrected workload generator terminates for all tested index sizes.

| Initial index entries | B+ Tree throughput | LSM throughput | LSM / B+ Tree |
|---:|---:|---:|---:|
| 100 | 36,660 ops/s | 247,660 ops/s | 6.756x |
| 500 | 36,311 ops/s | 191,373 ops/s | 5.270x |
| 2,000 | 31,744 ops/s | 214,807 ops/s | 6.767x |
| 10,000 | 19,760 ops/s | 167,256 ops/s | 8.464x |

![Mixed workloads and small indexes](../analysis/results/figures/index_structures_workloads.png)

## 5. Indexed lookup versus full scan

The comparison uses `Database`, its table/index APIs, and the shared buffer pool. It does **not** use a SQL parser or SQL executor; the SQL implementation has been deferred to M3.

| Selectivity | Full scan | B+ Tree | LSM Tree |
|---:|---:|---:|---:|
| 0.01% | 29.149 ms | 0.154 ms | 0.079 ms |
| 0.1% | 29.240 ms | 0.301 ms | 0.177 ms |
| 1% | 29.952 ms | 1.055 ms | 1.052 ms |
| 10% | 31.241 ms | 14.136 ms | 8.513 ms |
| 50% | 28.573 ms | 42.465 ms | 41.227 ms |

Indexed retrieval is substantially faster for selective predicates. At 50% selectivity, the cost of fetching many rows through the index exceeds the sequential full-table scan in this experiment. This is useful evidence for the future M3 optimizer: an index should not automatically be selected for every predicate merely because one exists.

![Indexed query versus full scan](../analysis/results/figures/index_structures_vs_scan.png)

## 6. LSM compaction

| Configuration | SSTables after build | Compactions | Write amplification | Point lookup |
|---|---:|---:|---:|---:|
| Compaction off | 5 | 0 | 2.679x | 48.0 µs |
| Threshold 8 | 5 | 0 | 2.679x | 40.6 µs |
| Threshold 4 | 2 | 1 | 3.693x | 25.8 µs |
| Threshold 2 | 2 | 3 | 4.962x | 20.4 µs |

More frequent compaction improved lookup latency in this run, at the cost of higher write amplification and compaction I/O. A full compaction of the no-compaction case reduced the measured lookup time from approximately 48.0 µs to 13.7 µs and reduced the SSTable count from five to one.

![LSM compaction comparison](../analysis/results/figures/index_structures_compaction.png)

## 7. Durability cost

| Configuration | Insert throughput |
|---|---:|
| LSM WAL, no fsync | 386,413 inserts/s |
| LSM WAL, fsync each operation | 2,383 inserts/s |
| B+ Tree lazy writes | 47,777 inserts/s |
| B+ Tree checkpoint every 1,000 inserts | 47,500 inserts/s |
| B+ Tree checkpoint every 100 inserts | 37,259 inserts/s |
| B+ Tree checkpoint every 10 inserts | 16,915 inserts/s |

These are different durability strategies: the LSM WAL records each operation, while B+ Tree page changes are persisted at checkpoints. The table is therefore a measurement of the configured policies, not a claim that both structures have identical crash guarantees.

## 8. Calibration and limitations

The balanced run generated the following calibration candidate:

```json
{
  "write_threshold": 0.0,
  "max_range_ratio": 0.6,
  "min_rows": 100,
  "calibrated": true
}
```

LSM won every tested grid point in this environment, including the point-read-only cases. The calibration is therefore an empirical result of this implementation, runtime, memory budget, and selected workloads—not a general rule that LSM should always replace B+ Tree. Keep it as a measured candidate and rerun on the machine used for the final project evaluation before adopting it as the default policy.

The optional `--stress` profile is larger and did not complete within the available execution window during this review. The balanced profile completed all nine experiments and produced the checked-in result JSON and figures. The old two-hour small-index stall was traced to an exhausted keyspace in the workload generator, not to a database index deadlock; the generator now guarantees enough unique keys and has a regression test.
