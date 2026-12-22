"""SQL-like indexed query interface for coredb."""
from .engine import QueryEngine, QueryResult
from .orm import ORM

__all__ = ["QueryEngine", "QueryResult", "ORM"]
