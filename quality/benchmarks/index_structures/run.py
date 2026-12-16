"""Benchmark: B+ Tree vs LSM Tree (and both vs a full table scan).

Every comparison uses the same keys, the same seeds, the same page size, and the same memory budget:
the B+ Tree gets a buffer pool of FRAMES pages and the LSM Tree a MemTable of the same number of bytes.
Statistics are reset (and dirty pages flushed) right before each measurement; every figure is the median
of REPEATS runs.  Physical bytes written means: B+ Tree = page and directory writes of the disk manager,
LSM Tree = WAL + SSTable + manifest bytes (compaction rewrites included).  Write amplification is that
number divided by the logical bytes inserted (key + rid, 16 bytes per entry).

Read the mixed-workload numbers with one asymmetry in mind: the LSM Tree writes every operation to its log
(crash-safe up to the last operation), while the B+ Tree writes pages lazily and is only safe at a
checkpoint.  Neither calls fsync in experiments 1-8 (as with `Config.fsync = False`); experiment 9 shows what
safety costs.

Experiments (README.md in this directory explains how to read them):
  1 insert         sequential and random key order: time, physical bytes, write amplification, size
  2 build          bulk load (sorted) vs inserting one by one: time and size
  3 read           point lookups (hits and misses) and short range scans, LSM with and without compaction
  4 workloads      mixed read/write workloads over a grid of write ratios and range-scan shares
  5 small          the same mix on small indexes (when is an LSM Tree not worth it)
  6 updates        delete + insert pairs
  7 vs_scan        indexed query vs full table scan by selectivity (through Database), index build cost
  8 compaction     LSM compaction off / threshold 2, 4, 8: write amplification, reads, size, cost of a full compaction
  9 durability     what per-operation safety costs: LSM log with fsync vs B+ Tree checkpoints with fsync
The grid of experiment 4 and the small-index sweep of experiment 5 are turned into the thresholds of
`IndexSelectionPolicy` (`calibration` in the JSON); load them with `IndexSelectionPolicy.from_calibration_file`.

Writes a profile-specific JSON file and four figures under quality/analysis/results/.
Temporary files live in quality/.tmp/ and are deleted when the script ends. The default `python run.py`
executes the complete suite at balanced scale; `--quick` is a smoke test and `--stress` selects larger
workloads. Run the profile on the machine whose numbers you want to report.
"""
from __future__ import annotations

import argparse
import contextlib
import gc
import itertools
import os
import random
import shutil
import statistics
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import save, save_figure, timed, workspace  # noqa: E402

from coredb import Column, Config, Database  # noqa: E402
from coredb.buffer import BufferPool  # noqa: E402
from coredb.index import BPlusTree, LSMTree  # noqa: E402
from coredb.storage import DiskManager  # noqa: E402

SEED = 42
PAGE_SIZE = 4096
FRAMES = 64                                   # buffer pool frames == MemTable pages
MEMTABLE_BYTES = FRAMES * PAGE_SIZE
ENTRY_BYTES = 16                              # key (8) + rid (8)
RANGE_WIDTH = 100                             # entries returned by one short range scan
GRID_WRITE = [0.0, 0.1, 0.3, 0.5, 0.7, 0.9]
GRID_RANGE = [0.0, 0.3, 0.6]

FULL = dict(n_insert=40_000, n_lookup=4_000, n_range=300, preload=10_000, ops=6_000, small_sizes=[100, 500, 2_000, 10_000],
            small_ops=3_000, update_n=10_000, update_ops=4_000, durability_n=3_000, scan_rows=30_000, scan_queries=5, compaction_n=40_000,
            repeats=3, grid_repeats=2)
QUICK = dict(n_insert=3_000, n_lookup=500, n_range=40, preload=1_500, ops=800, small_sizes=[100, 500],
             small_ops=400, update_n=1_500, update_ops=500, durability_n=300, scan_rows=4_000, scan_queries=2, compaction_n=3_000,
             repeats=1, grid_repeats=1)
# Complete nine-experiment profile intended for routine runs on a developer machine.
# The larger FULL profile remains available as the stress configuration.
BALANCED = dict(n_insert=20_000, n_lookup=2_000, n_range=120, preload=5_000, ops=2_000,
                small_sizes=[100, 500, 2_000, 10_000], small_ops=1_500, update_n=5_000, update_ops=2_000,
                durability_n=1_000, scan_rows=10_000, scan_queries=3, compaction_n=20_000,
                repeats=2, grid_repeats=2)

_counter = itertools.count()
_T0 = time.perf_counter()


@contextlib.contextmanager
def no_gc():
    """Python's cyclic garbage collector pauses would show up as noise in microsecond timings."""
    gc.collect()
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


def timed_nogc(fn, repeats=3):
    """`harness.timed` with the garbage collector off."""
    with no_gc():
        return timed(fn, repeats)


def step(name, fn):
    """Run one experiment and say how long it took (a full run takes several minutes)."""
    start = time.perf_counter()
    print(f"[{start - _T0:7.1f}s] {name} ...", flush=True)
    out = fn()
    print(f"[{time.perf_counter() - _T0:7.1f}s] {name} done in {time.perf_counter() - start:.1f}s", flush=True)
    return out


def key(i: int) -> bytes:
    return i.to_bytes(8, "big")


# ---- the two structures behind one small interface ---------------------------------------------
class BTreeRig:
    kind = "btree"

    def __init__(self, tmp, fsync=False):
        self.path = os.path.join(tmp, f"bt{next(_counter)}.db")
        self.disk = DiskManager(self.path, PAGE_SIZE, fsync=fsync)
        self.pool = BufferPool(self.disk, FRAMES, "lru")
        self.index = BPlusTree.create(self.pool)

    def settle(self):
        self.pool.checkpoint()

    def reset(self):
        self.pool.stats.reset()
        self.disk.stats.reset()
        self.index.stats.reset()

    def physical_bytes(self) -> int:
        s = self.disk.stats
        return (s.writes + s.meta_writes) * PAGE_SIZE

    def page_misses(self) -> int:
        return self.pool.stats.misses

    def close(self):
        self.index.close()
        self.pool.close()
        self.disk.close()
        os.remove(self.path)


class LSMRig:
    kind = "lsm"

    def __init__(self, tmp, compaction=True, threshold=4, fsync=False):
        self.dir = os.path.join(tmp, f"lsm{next(_counter)}")
        self.index = LSMTree(self.dir, memtable_bytes=MEMTABLE_BYTES, compaction_threshold=threshold,
                             auto_compact=compaction, fsync=fsync)

    def settle(self):
        self.index.flush_memtable()

    def reset(self):
        self.index.stats.reset()

    def physical_bytes(self) -> int:
        return self.index.stats.bytes_written

    def page_misses(self):
        return None

    def close(self):
        self.index.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def make_rig(tmp, kind, **kw):
    return BTreeRig(tmp, **kw) if kind == "btree" else LSMRig(tmp, **kw)


def median_run(fn, repeats):
    """Run `fn` (fresh state each time, returns a dict with 'seconds') `repeats` times; median seconds."""
    runs = []
    for _ in range(repeats):
        with no_gc():
            runs.append(fn())
    out = dict(runs[-1])
    out["seconds"] = statistics.median(r["seconds"] for r in runs)
    return out


def order_of(n, order, seed):
    ids = list(range(n))
    if order == "random":
        random.Random(seed).shuffle(ids)
    return ids


# ---- 1 insert ---------------------------------------------------------------------------------------
def exp_insert(tmp, cfg):
    n, out = cfg["n_insert"], {}
    for kind in ("btree", "lsm"):
        for order in ("sequential", "random"):
            ids = order_of(n, order, SEED)

            def run():
                rig = make_rig(tmp, kind)
                idx = rig.index
                rig.reset()
                t0 = time.perf_counter()
                for i in ids:
                    idx.insert(key(i), key(i))
                rig.settle()
                secs = time.perf_counter() - t0
                phys = rig.physical_bytes()
                res = {"seconds": secs, "physical_bytes": phys, "size_bytes": idx.size_bytes(),
                       "write_amplification": phys / (n * ENTRY_BYTES)}
                if kind == "btree":
                    res.update(height=idx.height, splits=idx.stats.splits)
                else:
                    res.update(sstables=len(idx._ssts), compactions=idx.stats.compactions)
                rig.close()
                return res

            r = median_run(run, cfg["repeats"])
            r["inserts_per_second"] = round(n / r["seconds"])
            r["seconds"] = round(r["seconds"], 4)
            r["write_amplification"] = round(r["write_amplification"], 2)
            out[f"{kind}_{order}"] = r
    return out


# ---- 2 build ----------------------------------------------------------------------------------------------
def exp_build(tmp, cfg, insert_results):
    n = cfg["n_insert"]
    entries = [(key(i), key(i)) for i in range(n)]

    def run():
        rig = BTreeRig(tmp)
        rig.reset()
        t0 = time.perf_counter()
        rig.index.bulk_load(entries)
        rig.settle()
        secs = time.perf_counter() - t0
        res = {"seconds": secs, "size_bytes": rig.index.size_bytes(), "physical_bytes": rig.physical_bytes()}
        rig.close()
        return res

    bulk = median_run(run, cfg["repeats"])
    out = {"btree_bulk_load": {"seconds": round(bulk["seconds"], 4), "size_bytes": bulk["size_bytes"],
                               "physical_bytes": bulk["physical_bytes"]}}
    for name in ("btree_random", "btree_sequential", "lsm_random", "lsm_sequential"):
        r = insert_results[name]
        out[name.replace("_random", "_insert_random").replace("_sequential", "_insert_sequential")] = {
            "seconds": r["seconds"], "size_bytes": r["size_bytes"], "physical_bytes": r["physical_bytes"]}
    for r in out.values():
        r["bytes_per_entry"] = round(r["size_bytes"] / n, 1)
    return out


# ---- 3 read ---------------------------------------------------------------------------------------------
def exp_read(tmp, cfg):
    """Present keys are the even numbers, so a miss (an odd number) always falls INSIDE the key range and
    cannot be rejected by the minimum / maximum key of a file."""
    n, repeats = cfg["n_insert"], cfg["repeats"]
    ids = order_of(n, "random", SEED)
    rnd = random.Random(SEED + 1)
    hits = [2 * rnd.randrange(n) for _ in range(cfg["n_lookup"])]
    misses = [2 * rnd.randrange(n) + 1 for _ in range(cfg["n_lookup"])]
    starts = [2 * rnd.randrange(n - RANGE_WIDTH) for _ in range(cfg["n_range"])]
    out = {}
    variants = [("btree", dict()), ("lsm", dict()), ("lsm_nocompact", dict(compaction=False))]
    for name, kw in variants:
        rig = make_rig(tmp, "btree" if name == "btree" else "lsm", **kw)
        for i in ids:
            rig.index.insert(key(2 * i), key(2 * i))
        rig.settle()
        idx = rig.index
        res = {}
        for label, probes in (("hit", hits), ("miss", misses)):
            if name == "btree":
                rig.pool.checkpoint()
            rig.reset()
            secs, found = timed_nogc(lambda: sum(len(idx.search(key(i))) for i in probes), repeats)
            assert found == (len(probes) if label == "hit" else 0)
            res[f"lookup_{label}_us"] = round(secs / len(probes) * 1e6, 1)
            if rig.page_misses() is not None:
                res[f"lookup_{label}_page_misses"] = round(rig.page_misses() / repeats / len(probes), 3)
        rig.reset()
        secs, got = timed_nogc(lambda: sum(1 for s in starts for _ in idx.range(key(s), key(s + 2 * RANGE_WIDTH - 1))),
                          repeats)
        assert got == len(starts) * RANGE_WIDTH
        res["range_scan_us"] = round(secs / len(starts) * 1e6, 1)
        res["range_entries_per_scan"] = RANGE_WIDTH
        if rig.page_misses() is not None:
            res["range_page_misses"] = round(rig.page_misses() / repeats / len(starts), 2)
        res["sstables"] = len(idx._ssts) if name != "btree" else None
        res["size_bytes"] = idx.size_bytes()
        out[name] = res
        rig.close()
    return out


# ---- 4/5/6 mixed workloads ------------------------------------------------------------------------------------
def run_mix(tmp, kind, preload_ids, ops, repeats):
    width = 4 * RANGE_WIDTH // 2                           # about RANGE_WIDTH/2 entries at 1/4 density

    def run():
        rig = make_rig(tmp, kind)
        idx = rig.index
        # Initial state is setup, not part of the measured workload. Use the
        # common bulk-load interface for both structures so B+ Tree setup does
        # not pay for an irrelevant random-insert phase.
        idx.bulk_load(sorted((key(i), key(i)) for i in preload_ids))
        rig.settle()
        rig.reset()
        t0 = time.perf_counter()
        for op, k in ops:
            if op == "r":
                idx.search(key(k))
            elif op == "g":
                for _ in idx.range(key(k), key(k + width)):
                    pass
            else:
                idx.insert(key(k), key(k))
        secs = time.perf_counter() - t0
        rig.close()
        return {"seconds": secs}

    return median_run(run, repeats)["seconds"]


def build_mix_plan(preload, n_ops, w, rr, seed):
    """Build a finite mixed-workload plan with enough distinct keys for every write.

    The old keyspace was sized only from the preload. In the small-index sweep,
    90% of 3,000 operations could exhaust that space; the next write then spun
    forever in the unused-key search. Reserve at least one fresh key per possible
    operation so the generator has a hard termination guarantee.
    """
    rnd = random.Random(seed)
    space = max(4 * preload + 4 * RANGE_WIDTH, preload + n_ops + 1)
    preload_ids = rnd.sample(range(space), preload)
    present, present_set = list(preload_ids), set(preload_ids)
    ops = []
    for _ in range(n_ops):
        if rnd.random() < w:
            # The capacity invariant above guarantees a candidate exists, even
            # in the all-writes case. Keep the explicit guard for future edits.
            if len(present_set) >= space:
                raise RuntimeError("mixed workload exhausted its unique-key space")
            while True:
                k = rnd.randrange(space)
                if k not in present_set:
                    break
            present_set.add(k)
            present.append(k)
            ops.append(("w", k))
        elif rnd.random() < rr:
            ops.append(("g", rnd.choice(present)))
        else:
            ops.append(("r", rnd.choice(present)))
    return preload_ids, ops


def mix_case(tmp, preload, n_ops, w, rr, repeats, seed):
    preload_ids, ops = build_mix_plan(preload, n_ops, w, rr, seed)
    res = {}
    for kind in ("btree", "lsm"):
        secs = run_mix(tmp, kind, preload_ids, ops, repeats)
        res[kind] = {"seconds": round(secs, 4), "ops_per_second": round(n_ops / secs)}
    res["lsm_over_btree"] = round(res["lsm"]["ops_per_second"] / res["btree"]["ops_per_second"], 3)
    return res


def exp_workloads(tmp, cfg):
    grid = {}
    for rr in GRID_RANGE:
        for w in GRID_WRITE:
            label = f"w{w}_r{rr}"
            started = time.perf_counter()
            print(f"    workload {label} ...", flush=True)
            grid[label] = {"write_ratio": w, "range_ratio": rr,
                           **mix_case(tmp, cfg["preload"], cfg["ops"], w, rr, cfg["grid_repeats"], SEED + 7)}
            print(f"    workload {label} done in {time.perf_counter() - started:.1f}s", flush=True)
    return grid


def exp_small(tmp, cfg):
    out = {}
    for size in cfg["small_sizes"]:
        started = time.perf_counter()
        print(f"    small index {size} ...", flush=True)
        out[str(size)] = {"preload": size, **mix_case(tmp, size, cfg["small_ops"], 0.9, 0.0, cfg["grid_repeats"], SEED + 11)}
        print(f"    small index {size} done in {time.perf_counter() - started:.1f}s", flush=True)
    return out


def exp_updates(tmp, cfg):
    """An update changes the key of a row: delete the old entry, insert the new one."""
    n, m = cfg["update_n"], cfg["update_ops"]
    rnd = random.Random(SEED + 13)
    space = 4 * n
    start = rnd.sample(range(space), n)
    cur, used = list(start), set(start)
    plan = []
    for _ in range(m):
        j = rnd.randrange(len(cur))
        while True:
            new = rnd.randrange(space)
            if new not in used:
                break
        used.add(new)
        plan.append((cur[j], new))
        cur[j] = new
    out = {}
    for kind in ("btree", "lsm"):
        def run():
            rig = make_rig(tmp, kind)
            for i in start:
                rig.index.insert(key(i), key(i))
            rig.settle()
            rig.reset()
            t0 = time.perf_counter()
            for old, new in plan:
                rig.index.delete(key(old), key(old))
                rig.index.insert(key(new), key(new))
            secs = time.perf_counter() - t0
            rig.close()
            return {"seconds": secs}
        r = median_run(run, cfg["grid_repeats"])
        out[kind] = {"seconds": round(r["seconds"], 4), "updates_per_second": round(m / r["seconds"])}
    out["lsm_over_btree"] = round(out["lsm"]["updates_per_second"] / out["btree"]["updates_per_second"], 3)
    return out


# ---- 9 durability ----------------------------------------------------------------------------------------------------
def exp_durability(tmp, cfg):
    """What 'safe' costs.  The LSM Tree logs every operation; the B+ Tree writes pages lazily and is only
    durable at a checkpoint.  fsync is on for every case except the two '_lazy' ones."""
    n = cfg["durability_n"]
    ids = order_of(n, "random", SEED)
    out = {}
    cases = [("lsm_wal_lazy", "lsm", dict(fsync=False), 0), ("lsm_wal_fsync_every_op", "lsm", dict(fsync=True), 0),
             ("btree_lazy", "btree", dict(fsync=False), 0), ("btree_checkpoint_every_1000", "btree", dict(fsync=True), 1000),
             ("btree_checkpoint_every_100", "btree", dict(fsync=True), 100), ("btree_checkpoint_every_10", "btree", dict(fsync=True), 10)]
    for name, kind, kw, every in cases:
        def run():
            rig = make_rig(tmp, kind, **kw)
            t0 = time.perf_counter()
            for j, i in enumerate(ids, 1):
                rig.index.insert(key(i), key(i))
                if every and j % every == 0:
                    rig.pool.checkpoint()
            secs = time.perf_counter() - t0
            rig.close()
            return {"seconds": secs}
        r = median_run(run, cfg["grid_repeats"])
        out[name] = {"inserts_per_second": round(n / r["seconds"]), "seconds": round(r["seconds"], 4)}
    return out


# ---- 7 indexed query vs full scan ---------------------------------------------------------------------------------
def exp_vs_scan(tmp, cfg):
    n, repeats, nq = cfg["scan_rows"], cfg["repeats"], cfg["scan_queries"]
    rnd = random.Random(SEED + 17)
    schema = [Column("id", "INTEGER", nullable=False), Column("price", "DECIMAL", precision=12, scale=2),
              Column("grp", "INTEGER"), Column("pad", "VARCHAR", max_length=40)]
    rows = [(i, Decimal(rnd.randrange(0, 1_000_000)) / 100, rnd.randrange(1000), "x" * rnd.randrange(5, 40))
            for i in range(n)]
    path = os.path.join(tmp, f"scan{next(_counter)}.db")
    out = {"rows": n, "queries_per_measurement": nq, "build": {}, "selectivity": {}}
    with Database(path, Config(buffer_frames=FRAMES)) as db:
        t = db.create_table("items", schema)
        t.insert_many(rows)
        db.checkpoint()
        names = {}
        for kind in ("btree", "lsm"):
            t0 = time.perf_counter()
            names[kind] = db.create_index("items", "price", name=f"i_{kind}", kind=kind, memtable_bytes=MEMTABLE_BYTES)
            db.checkpoint()
            info = next(i for i in db.index_info() if i["name"] == names[kind])
            out["build"][kind] = {"seconds": round(time.perf_counter() - t0, 4),
                                  "size_bytes": info["statistics"]["size_bytes"]}
        out["table_pages"] = t.page_count()
        for s in (0.0001, 0.001, 0.01, 0.1, 0.5):
            width = Decimal(s * 10_000).quantize(Decimal("0.01"))
            queries = []
            for _ in range(nq):
                lo = Decimal(rnd.randrange(0, int((10_000 - float(width)) * 100))) / 100
                queries.append((lo, lo + width))
            cell = {}

            def scan_query():
                return [sum(1 for _, row in t.scan() if lo <= row[1] < hi) for lo, hi in queries]

            def index_query(name):
                return lambda: [len([t.get(r) for r in t.index_scan(name, conditions=[(">=", lo), ("<", hi)])])
                                for lo, hi in queries]

            for label, fn in (("full_scan", scan_query), ("btree", index_query(names["btree"])),
                              ("lsm", index_query(names["lsm"]))):
                db.checkpoint()
                db.reset_stats()
                secs, counts = timed_nogc(fn, repeats)
                st = db.stats()
                cell[label] = {"ms_per_query": round(secs / nq * 1000, 3),
                               "page_misses_per_query": round(st["pool"]["misses"] / repeats / nq, 1),
                               "rows_per_query": round(sum(counts) / nq, 1)}
            assert cell["full_scan"]["rows_per_query"] == cell["btree"]["rows_per_query"] == cell["lsm"]["rows_per_query"]
            out["selectivity"][str(s)] = cell
    return out


# ---- 8 compaction ------------------------------------------------------------------------------------------------------
def exp_compaction(tmp, cfg):
    n, repeats = cfg["compaction_n"], cfg["repeats"]
    ids = order_of(n, "random", SEED)
    rnd = random.Random(SEED + 19)
    probes = [rnd.randrange(n) for _ in range(cfg["n_lookup"])]
    starts = [rnd.randrange(n - RANGE_WIDTH) for _ in range(cfg["n_range"] // 2 + 1)]
    out = {}
    for name, kw in (("off", dict(compaction=False)), ("threshold_8", dict(threshold=8)),
                     ("threshold_4", dict(threshold=4)), ("threshold_2", dict(threshold=2))):
        def run():
            rig = LSMRig(tmp, **kw)
            idx = rig.index
            t0 = time.perf_counter()
            for i in ids:
                idx.insert(key(i), key(i))
            rig.settle()
            secs = time.perf_counter() - t0
            res = {"seconds": secs, "write_amplification": idx.stats.bytes_written / (n * ENTRY_BYTES),
                   "sstables": len(idx._ssts), "compactions": idx.stats.compactions, "size_bytes": idx.size_bytes(),
                   "compaction_bytes_read": idx.stats.compaction_bytes_read}
            lk, _ = timed_nogc(lambda: [idx.search(key(i)) for i in probes], 1)
            rs, _ = timed_nogc(lambda: sum(1 for s in starts for _ in idx.range(key(s), key(s + RANGE_WIDTH - 1))), 1)
            res["lookup_us"] = lk / len(probes) * 1e6
            res["range_scan_us"] = rs / len(starts) * 1e6
            if name == "off":                                   # cost and benefit of one full compaction
                t1 = time.perf_counter()
                idx.compact_all()
                res["full_compaction_seconds"] = time.perf_counter() - t1
                res["lookup_us_after_full_compaction"] = timed_nogc(lambda: [idx.search(key(i)) for i in probes], 1)[0] / len(probes) * 1e6
                res["sstables_after_full_compaction"] = len(idx._ssts)
                res["size_bytes_after_full_compaction"] = idx.size_bytes()
            rig.close()
            return res

        r = median_run(run, repeats)
        out[name] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()}
        out[name]["inserts_per_second"] = round(n / r["seconds"])
    return out


# ---- calibration -------------------------------------------------------------------------------------------------------------
def crossover(xs, ratios):
    """x where the ratio (LSM/B+ throughput) crosses 1.0, interpolated; None if it never reaches 1."""
    pts = list(zip(xs, ratios))
    for (x0, r0), (x1, r1) in zip(pts, pts[1:]):
        if (r0 < 1.0) != (r1 < 1.0):
            return x0 + (1.0 - r0) * (x1 - x0) / (r1 - r0)
    return None


def calibrate(grid, small):
    """Thresholds of IndexSelectionPolicy from the measurements.

    write_threshold  smallest write ratio at which the LSM Tree is at least as fast with point reads only;
    max_range_ratio  largest share of range scans among the reads at which it still is, at the highest write ratio;
    min_rows         smallest index size at which it wins the write-heavy mix.
    """
    def ratios(rr):
        return [grid[f"w{w}_r{rr}"]["lsm_over_btree"] for w in GRID_WRITE]

    r0 = ratios(0.0)
    if all(r >= 1 for r in r0):
        wt = 0.0
        note_w = "LSM won at every tested write ratio, even with no writes at all"
    elif all(r < 1 for r in r0):
        wt, note_w = 1.01, "LSM never won with point reads; it is only chosen when forced"
    else:
        wt = crossover(GRID_WRITE, r0)
        note_w = "interpolated crossover of the throughput ratio"
    top = [grid[f"w{GRID_WRITE[-1]}_r{rr}"]["lsm_over_btree"] for rr in GRID_RANGE]
    if all(r >= 1 for r in top):
        mr, note_r = GRID_RANGE[-1], "LSM won at every tested range share; limited to the largest one tested"
    elif all(r < 1 for r in top):
        mr, note_r = 0.0, "LSM never won at the highest write ratio"
    else:
        mr, note_r = crossover(GRID_RANGE, top), "interpolated crossover of the throughput ratio"
    sizes = sorted(int(k) for k in small)
    wins = [small[str(s)]["lsm_over_btree"] >= 1 for s in sizes]
    min_rows = next((s for i, s in enumerate(sizes) if all(wins[i:])), None)
    note_m = "smallest tested size from which the LSM Tree wins the write-heavy mix"
    if min_rows is None:
        min_rows, note_m = sizes[-1] * 10, "LSM did not win the write-heavy mix at any tested size"
    return {"policy": {"write_threshold": round(wt, 3), "max_range_ratio": round(mr, 3), "min_rows": min_rows,
                       "calibrated": True},
            "basis": {"write_threshold": note_w, "max_range_ratio": note_r, "min_rows": note_m},
            "point_read_ratios": dict(zip(map(str, GRID_WRITE), r0)),
            "highest_write_ratio_by_range_share": dict(zip(map(str, GRID_RANGE), top))}


# ---- plots ----------------------------------------------------------------------------------------------------------------------------
def plot(res, suffix=""):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    paths = []
    ins, read, comp, grid = res["insert"], res["read"], res["compaction"], res["workloads"]
    colors = {"btree": "tab:blue", "lsm": "tab:orange", "lsm_nocompact": "tab:red"}

    fig, ax = plt.subplots(2, 2, figsize=(12, 8))
    labels = ["sequential", "random"]
    for j, kind in enumerate(("btree", "lsm")):
        ax[0][0].bar([i + j * 0.4 for i in range(2)], [ins[f"{kind}_{o}"]["inserts_per_second"] for o in labels], 0.4,
                     label=kind, color=colors[kind])
        ax[0][1].bar([i + j * 0.4 for i in range(2)], [ins[f"{kind}_{o}"]["write_amplification"] for o in labels], 0.4,
                     label=kind, color=colors[kind])
    for a, title in ((ax[0][0], "insert throughput (entries/s)"), (ax[0][1], "write amplification (physical / logical bytes)")):
        a.set_xticks([0.2, 1.2])
        a.set_xticklabels(labels)
        a.set_title(title)
        a.legend()
    names = list(read)
    for k, label in enumerate(("lookup_hit_us", "lookup_miss_us", "range_scan_us")):
        ax[1][0].bar([i + k * 0.27 for i in range(len(names))], [read[nm][label] for nm in names], 0.27, label=label)
    ax[1][0].set_xticks([0.27 + i for i in range(len(names))])
    ax[1][0].set_xticklabels(names)
    ax[1][0].set_title("read cost (microseconds, lower is better)")
    ax[1][0].set_yscale("log")
    ax[1][0].legend()
    b = res["build"]
    ax[1][1].bar(range(len(b)), [v["bytes_per_entry"] for v in b.values()], color="tab:green")
    ax[1][1].set_xticks(range(len(b)))
    ax[1][1].set_xticklabels([k.replace("_", "\n") for k in b], fontsize=7)
    ax[1][1].set_title("index size (bytes per entry)")
    fig.tight_layout()
    paths.append(save_figure(fig, "index_structures_basic" + suffix))

    fig, ax = plt.subplots(1, 2, figsize=(12, 4.5))
    for rr in GRID_RANGE:
        ax[0].plot(GRID_WRITE, [grid[f"w{w}_r{rr}"]["lsm_over_btree"] for w in GRID_WRITE], marker="o",
                   label=f"{int(rr * 100)}% of reads are range scans")
    ax[0].axhline(1.0, color="gray", linestyle="--")
    cal = res["calibration"]["policy"]
    ax[0].axvline(cal["write_threshold"], color="black", linestyle=":", label=f"write_threshold = {cal['write_threshold']}")
    ax[0].set_xlabel("share of operations that are writes")
    ax[0].set_ylabel("throughput LSM / B+ Tree (above 1: LSM faster)")
    ax[0].set_title("mixed workloads")
    ax[0].legend(fontsize=8)
    sm = res["small"]
    ax[1].plot([int(k) for k in sm], [v["lsm_over_btree"] for v in sm.values()], marker="o")
    ax[1].axhline(1.0, color="gray", linestyle="--")
    ax[1].set_xscale("log")
    ax[1].set_xlabel("entries in the index")
    ax[1].set_title("90% writes: LSM / B+ Tree by index size")
    fig.tight_layout()
    paths.append(save_figure(fig, "index_structures_workloads" + suffix))

    fig, ax = plt.subplots(1, 2, figsize=(12, 4.5))
    sel = res["vs_scan"]["selectivity"]
    xs = [float(s) for s in sel]
    for label, c in (("full_scan", "gray"), ("btree", colors["btree"]), ("lsm", colors["lsm"])):
        ax[0].plot(xs, [sel[s][label]["ms_per_query"] for s in sel], marker="o", label=label, color=c)
        ax[1].plot(xs, [max(sel[s][label]["page_misses_per_query"], 0.1) for s in sel], marker="o", label=label, color=c)
    for a, title in ((ax[0], "time per query (ms)"), (ax[1], "buffer pool page misses per query")):
        a.set_xscale("log")
        a.set_yscale("log")
        a.set_xlabel("fraction of the rows returned")
        a.set_title(title)
        a.legend()
    fig.tight_layout()
    paths.append(save_figure(fig, "index_structures_vs_scan" + suffix))

    fig, ax = plt.subplots(1, 3, figsize=(13, 4.2))
    names = list(comp)
    for a, key_, title in ((ax[0], "write_amplification", "write amplification"),
                           (ax[1], "lookup_us", "point lookup (microseconds)"),
                           (ax[2], "sstables", "SSTables left")):
        a.bar(range(len(names)), [comp[n][key_] for n in names], color="tab:orange")
        a.set_xticks(range(len(names)))
        a.set_xticklabels(names, fontsize=8)
        a.set_title(title)
    fig.suptitle("LSM compaction: off / merge when this many similar tables exist")
    fig.tight_layout()
    paths.append(save_figure(fig, "index_structures_compaction" + suffix))
    return paths


def summary(res):
    print("insert (entries/s, write amplification):")
    for k, v in res["insert"].items():
        print(f"  {k:18s} {v['inserts_per_second']:>9,}   WA {v['write_amplification']:>6}   size {v['size_bytes']:>10,}")
    print("read (microseconds):")
    for k, v in res["read"].items():
        print(f"  {k:14s} hit {v['lookup_hit_us']:>7} miss {v['lookup_miss_us']:>7} range {v['range_scan_us']:>8}")
    print("mixed workloads (LSM / B+ Tree throughput):")
    for rr in GRID_RANGE:
        print(f"  range share {rr}: " + "  ".join(f"w{w}={res['workloads'][f'w{w}_r{rr}']['lsm_over_btree']}" for w in GRID_WRITE))
    print("calibration:", res["calibration"]["policy"])
    print("updates (LSM / B+ Tree):", res["updates"]["lsm_over_btree"])
    print("durability (inserts/s):", {k: v["inserts_per_second"] for k, v in res["durability"].items()})


def main() -> None:
    ap = argparse.ArgumentParser()
    profile = ap.add_mutually_exclusive_group()
    profile.add_argument("--quick", action="store_true", help="small smoke-test version")
    profile.add_argument("--balanced", action="store_true", help="complete experiment suite at routine scale (default)")
    profile.add_argument("--stress", action="store_true", help="larger stress configuration")
    args = ap.parse_args()
    cfg = QUICK if args.quick else FULL if args.stress else BALANCED
    suffix = "_quick" if args.quick else "" if args.stress else "_balanced"
    result_name = "index_structures" + suffix
    profile_name = "quick" if args.quick else "stress" if args.stress else "balanced"
    res = {"config": {"seed": SEED, "page_size": PAGE_SIZE, "frames": FRAMES, "memtable_bytes": MEMTABLE_BYTES,
                      "profile": profile_name, **cfg}}
    with workspace("index_structures") as tmp:
        tmp = str(tmp)
        res["insert"] = step("1 insert", lambda: exp_insert(tmp, cfg))
        res["build"] = step("2 build", lambda: exp_build(tmp, cfg, res["insert"]))
        res["read"] = step("3 read", lambda: exp_read(tmp, cfg))
        res["workloads"] = step("4 workloads (grid)", lambda: exp_workloads(tmp, cfg))
        res["small"] = step("5 small indexes", lambda: exp_small(tmp, cfg))
        res["updates"] = step("6 updates", lambda: exp_updates(tmp, cfg))
        res["durability"] = step("9 durability", lambda: exp_durability(tmp, cfg))
        res["vs_scan"] = step("7 indexed query vs full scan", lambda: exp_vs_scan(tmp, cfg))
        res["compaction"] = step("8 compaction", lambda: exp_compaction(tmp, cfg))
        res["calibration"] = calibrate(res["workloads"], res["small"])
        summary(res)
        print("saved", save(result_name, res))
        for p in plot(res, suffix):                         # inside the workspace: matplotlib's cache stays in the project
            print("saved", p)


if __name__ == "__main__":
    main()
