"""Small ORM facade for transaction-aware SQL execution."""
from __future__ import annotations

from typing import Optional


class ORM:
    def __init__(self, database) -> None:
        self.database = database

    def execute(
        self,
        sql: str,
        force_full_scan: bool = False,
        txn=None,
    ):
        return self.database.execute(
            sql,
            force_full_scan=force_full_scan,
            txn=txn,
        )

    def begin(self, isolation: str = "read committed"):
        return self.database.begin(isolation)

    def commit(self, txn) -> None:
        self.database.commit(txn)

    def abort(self, txn) -> None:
        self.database.abort(txn)

    def transaction(self, isolation: str = "read committed"):
        return self.database.transaction(isolation)
