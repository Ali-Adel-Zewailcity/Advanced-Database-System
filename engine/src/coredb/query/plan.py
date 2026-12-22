"""Physical plan descriptions and execution measurements."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..errors import QueryError


@dataclass(frozen=True)
class QueryOptions:
    mode: str = "vectorized"
    batch_size: int = 1024
    use_indexes: bool = True
    predicate_pushdown: bool = True
    projection_pruning: bool = True
    constant_folding: bool = True
    common_subexpressions: bool = True
    join_reordering: bool = True
    join_algorithm: str = "auto"

    def __post_init__(self):
        if self.mode not in ("vectorized", "materialized"):
            raise QueryError("mode must be 'vectorized' or 'materialized'")
        if type(self.batch_size) is not int or self.batch_size < 1:
            raise QueryError("batch_size must be a positive integer")
        if self.join_algorithm not in ("auto", "hash", "sort_merge", "nested_loop"):
            raise QueryError("unknown join algorithm")


@dataclass
class PlanNode:
    operator: str
    estimated_rows: float
    estimated_cost: float
    details: dict = field(default_factory=dict)
    children: list[PlanNode] = field(default_factory=list)
    actual_rows: int = 0
    batches: int = 0
    elapsed_seconds: float = 0.0
    cpu_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {"operator": self.operator, "estimated_rows": self.estimated_rows,
                "estimated_cost": self.estimated_cost, "details": self.details,
                "actual_rows": self.actual_rows, "batches": self.batches,
                "elapsed_seconds": self.elapsed_seconds, "cpu_seconds": self.cpu_seconds,
                "children": [child.to_dict() for child in self.children]}

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


@dataclass
class QueryPlan:
    root: PlanNode
    options: QueryOptions
    decisions: list[str] = field(default_factory=list)
    executed: bool = False
    metrics: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        from dataclasses import asdict
        return {"options": asdict(self.options), "decisions": list(self.decisions),
                "executed": self.executed, "metrics": dict(self.metrics), "root": self.root.to_dict()}

    def visualize(self) -> str:
        """Render a portable text tree including the optimizer's decisions."""
        lines = []

        def render(node, prefix="", branch=""):
            actual = f", actual={node.actual_rows}, batches={node.batches}" if self.executed else ""
            details = ", ".join(f"{k}={v}" for k, v in node.details.items())
            lines.append(f"{prefix}{branch}{node.operator} [rows={node.estimated_rows:.1f}, "
                         f"cost={node.estimated_cost:.1f}{actual}]" + (f" {details}" if details else ""))
            indent = prefix + ("   " if branch == "└─ " else "│  " if branch else "")
            for i, child in enumerate(node.children):
                render(child, indent, "└─ " if i == len(node.children) - 1 else "├─ ")

        render(self.root)
        if self.decisions:
            lines.append("Optimizer decisions")
            lines.extend(f"  - {decision}" for decision in self.decisions)
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.visualize()


@dataclass
class QueryResult:
    columns: tuple[str, ...] = ()
    rows: list[tuple] = field(default_factory=list)
    rowcount: int = 0
    plan: QueryPlan | str | None = None          # the name of the action for BEGIN / COMMIT / ROLLBACK

    def __iter__(self):
        return iter(self.rows)

    def __len__(self):
        return len(self.rows)

    def dicts(self) -> list[dict]:
        if len(set(self.columns)) != len(self.columns):
            raise QueryError("result contains duplicate column labels; use aliases before mapping to dictionaries")
        return [dict(zip(self.columns, row)) for row in self.rows]
