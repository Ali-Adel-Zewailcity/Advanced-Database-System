"""Compatibility imports for workload-based index management."""
from .index_manager import (
    IndexManager,
    IndexSelectionPolicy,
    SelectionDecision,
    WorkloadProfile,
)
from .indexed_table import IndexedTable

__all__ = [
    "IndexManager",
    "IndexSelectionPolicy",
    "SelectionDecision",
    "WorkloadProfile",
    "IndexedTable",
]
