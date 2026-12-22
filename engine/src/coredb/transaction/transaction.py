"""Transaction state and metadata."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Tuple


class TransactionState(str, Enum):
    ACTIVE = "ACTIVE"
    COMMITTED = "COMMITTED"
    ABORTED = "ABORTED"


@dataclass
class Transaction:
    id: int
    isolation: str
    start_ts: int
    state: TransactionState = TransactionState.ACTIVE
    commit_ts: int = 0
    snapshot_ts: int = 0
    last_lsn: int = 0
    write_set: List[int] = field(default_factory=list)
    held_locks: Dict[Tuple, str] = field(default_factory=dict)
    manager: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if isinstance(self.state, str):
            self.state = TransactionState(self.state.upper())
