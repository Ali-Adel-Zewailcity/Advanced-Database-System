"""Persistent key-constraint definitions."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ForeignKey:
    columns: tuple[str, ...]
    table: str
    references: tuple[str, ...]

    def __post_init__(self):
        object.__setattr__(self, "columns", (self.columns,) if isinstance(self.columns, str) else tuple(self.columns))
        object.__setattr__(self, "references", (self.references,) if isinstance(self.references, str) else tuple(self.references))

    def to_dict(self) -> dict:
        return {"columns": list(self.columns), "table": self.table,
                "references": list(self.references)}

    @classmethod
    def from_dict(cls, data: dict) -> ForeignKey:
        return cls(tuple(data["columns"]), data["table"], tuple(data["references"]))
