"""MVCC visibility helpers."""
from __future__ import annotations

from typing import Any, Mapping, Tuple

from .transaction import Transaction, TransactionState
from .transaction_manager import TransactionManager


def _state_and_commit(
    txn_id: int,
    txn: Any,
) -> Tuple[str, int]:
    if isinstance(txn, TransactionManager):
        return txn.status(txn_id)
    if isinstance(txn, Transaction):
        if txn.manager is not None:
            return txn.manager.status(txn_id)
        if txn.id == txn_id:
            state = txn.state
            return state.value, txn.commit_ts
        return "COMMITTED", 0
    if isinstance(txn, Mapping):
        item = txn.get(txn_id, {})
        if isinstance(item, Transaction):
            return item.state.value, item.commit_ts
        state = item.get("state", "COMMITTED")
        if hasattr(state, "value"):
            state = state.value
        return str(state).upper(), int(item.get("commit_ts", 0))
    return "COMMITTED", 0


def visible(
    xmin: int,
    xmax: int,
    snapshot: int,
    txn: Any,
) -> bool:
    """Return whether a version is visible in a transaction snapshot."""
    current_id = 0
    if isinstance(txn, Transaction):
        current_id = txn.id
    elif isinstance(txn, TransactionManager):
        current = txn.current
        current_id = 0 if current is None else current.id

    if xmin == current_id and current_id != 0:
        return xmax != current_id
    if xmax == current_id and current_id != 0:
        return False

    xmin_state, xmin_commit = _state_and_commit(xmin, txn)
    if xmin_state == TransactionState.ACTIVE.value:
        return False
    if xmin_state == TransactionState.ABORTED.value:
        return False
    if xmin_commit > snapshot:
        return False

    if xmax:
        xmax_state, xmax_commit = _state_and_commit(xmax, txn)
        if xmax_state == TransactionState.ACTIVE.value:
            return True
        if xmax_state == TransactionState.ABORTED.value:
            return True
        if xmax_commit <= snapshot:
            return False
    return True
