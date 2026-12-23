"""Run verification and/or all benchmark entry points from the checkout."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "quality/analysis/results"
BENCHMARKS = [
    ("replacement_policies", []),
    ("storage_layouts", []),
    ("index_structures", ["--balanced"]),
    ("index_structures", ["--stress"]),
    ("query_processing", ["--repeats", "5"]),
    ("query_processing", ["--orders", "6000", "--repeats", "5"]),
    ("contention", []),
    ("recovery", []),
    ("distributed", []),
    ("vector_search", []),
    ("retail_applications", []),
]


def run(*args, output=None):
    print("Running", *args, flush=True)
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT / "engine/src"),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    command = [sys.executable, *args]
    if output:
        proc = subprocess.run(
            command, cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True, check=False
        )
        if proc.returncode:
            print(proc.stdout)
            proc.check_returncode()
        (RESULTS / output).write_text(proc.stdout, encoding="utf-8")
        print(proc.stdout.splitlines()[-1])
    else:
        subprocess.run(command, cwd=ROOT, env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "stage", choices=["verify", "benchmarks", "all"], default="all", nargs="?"
    )
    stage = parser.parse_args().stage
    RESULTS.mkdir(exist_ok=True, parents=True)
    if stage != "benchmarks":
        run(
            "-m",
            "pytest",
            "quality/tests",
            "--capture=sys",
            "-v",
            "--color=no",
            output="tests.txt",
        )
        run("-m", "applications.demo", output="demo.txt")
    if stage != "verify":
        for name, options in BENCHMARKS:
            run(f"quality/benchmarks/{name}/run.py", *options)
        run("quality/benchmarks/vector_search/tune.py")
