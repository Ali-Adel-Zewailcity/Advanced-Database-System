"""Regression tests for the index benchmark workload generator."""
from __future__ import annotations

import sys
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parents[2] / "benchmarks" / "index_structures"
sys.path.insert(0, str(BENCH_DIR))

import run as index_benchmark  # noqa: E402


def test_small_index_write_heavy_plan_has_enough_unique_keys_to_terminate():
    # This is the exact formerly-hanging configuration for the 100-entry case.
    preload_ids, operations = index_benchmark.build_mix_plan(
        preload=100, n_ops=3000, w=0.9, rr=0.0, seed=53,
    )

    writes = [key for operation, key in operations if operation == "w"]
    assert len(operations) == 3000
    assert len(writes) > 2500
    assert len(set(preload_ids).intersection(writes)) == 0
    assert len(set(writes)) == len(writes)


def test_mix_plan_terminates_when_every_operation_is_a_write():
    preload_ids, operations = index_benchmark.build_mix_plan(
        preload=100, n_ops=3000, w=1.0, rr=0.0, seed=59,
    )
    writes = [key for operation, key in operations if operation == "w"]
    assert len(writes) == 3000
    assert len(set(preload_ids + writes)) == 3100
