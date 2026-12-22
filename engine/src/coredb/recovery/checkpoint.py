"""Fuzzy checkpoint support."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Iterable, Mapping

from ..recovery.wal import WAL


class Checkpoint:
    def __init__(self, database_path: str, wal: WAL) -> None:
        self.database_path = os.fspath(database_path)
        self.wal = wal
        self.master_path = self.database_path + ".checkpoint"

    def write(
        self,
        transaction_table: Mapping[int, Mapping],
        dirty_page_table: Mapping[int, int],
    ) -> int:
        begin = self.wal.append({
            "type": "CHECKPOINT_BEGIN",
            "txn_id": 0,
            "after": b"",
        })
        payload = json.dumps(
            {
                "transaction_table": {
                    str(key): value
                    for key, value in transaction_table.items()
                },
                "dirty_page_table": {
                    str(key): value
                    for key, value in dirty_page_table.items()
                },
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        end = self.wal.append({
            "type": "CHECKPOINT_END",
            "txn_id": 0,
            "prev_lsn": begin,
            "after": payload,
        })
        self.wal.flush(end)
        temp = self.master_path + ".tmp"
        with open(temp, "wb") as f:
            f.write(str(end).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.master_path)
        return end

    def latest_lsn(self) -> int:
        try:
            return int(Path(self.master_path).read_text())
        except (OSError, ValueError):
            return 0
