"""Benchmark database recovery with and without checkpoints."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import environment, timed, workspace  # noqa: E402

from coredb import Column, Config, Database  # noqa: E402


SIZES = (100, 1000)
ENGINE_SRC = Path(__file__).resolve().parents[3] / "engine" / "src"


def _prepare(path: Path, size: int, checkpoint: bool) -> None:
    code = (
        "import os,sys;"
        f"sys.path.insert(0,{str(ENGINE_SRC)!r});"
        "from coredb import Column,Config,Database;"
        f"db=Database({str(path)!r},Config(transactions=True,buffer_frames=16));"
        "t=db.create_table('t',[Column('id','INTEGER',nullable=False)]);"
        "tx=db.begin();"
        f"[t.insert((i,),txn=tx) for i in range({size})];"
        "db.commit(tx);"
        f"{'db.checkpoint();' if checkpoint else ''}"
        "os._exit(99)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if result.returncode != 99:
        raise RuntimeError(result.stderr or "preparation process did not crash")


def _measure(path: Path) -> dict:
    db_size = path.stat().st_size
    wal_size = Path(str(path) + ".wal").stat().st_size
    seconds, db = timed(
        lambda: Database(path, Config(transactions=True, buffer_frames=16)),
        repeats=1,
    )
    stats = dict(db.last_recovery)
    db.close()
    return {
        "seconds": seconds,
        "database_bytes": db_size,
        "wal_bytes": wal_size,
        "records_scanned": stats["records_scanned"],
        "redone": stats["redone"],
        "undone": stats["undone"],
        "recovery_duration": stats["duration"],
    }


def main() -> None:
    results = {
        "environment": environment(),
        "config": {"sizes": list(SIZES), "checkpoints": [False, True]},
        "results": {},
    }
    with workspace("recovery") as tmp:
        for size in SIZES:
            for checkpoint in (False, True):
                label = f"{size}-{'checkpoint' if checkpoint else 'no-checkpoint'}"
                path = tmp / f"{label}.db"
                _prepare(path, size, checkpoint)
                results["results"][label] = _measure(path)
                print(label, json.dumps(results["results"][label], sort_keys=True))

        raw = tmp / "recovery.json"
        raw.write_text(json.dumps(results, indent=2, default=str))
        print("raw_output", raw)
        print(json.dumps(results, indent=2, default=str))


if __name__ == "__main__":
    main()
