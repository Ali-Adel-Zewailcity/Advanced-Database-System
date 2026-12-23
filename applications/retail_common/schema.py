"""Retail schema used by the CoreDB application."""
from __future__ import annotations

from typing import Dict, List

from coredb import Column, ForeignKey


RETAIL_SCHEMAS: Dict[str, List[Column]] = {
    "customers": [
        Column("id", "INTEGER", nullable=False),
        Column("name", "VARCHAR", max_length=150, nullable=False),
    ],
    "products": [
        Column("id", "INTEGER", nullable=False),
        Column("name", "VARCHAR", max_length=200, nullable=False),
        Column("unit_price", "DECIMAL", precision=12, scale=2, nullable=False),
    ],
    "sales_orders": [
        Column("id", "INTEGER", nullable=False),
        Column("customer_id", "INTEGER", nullable=False),
        Column("status", "VARCHAR", max_length=20, nullable=False),
        Column("total_amount", "DECIMAL", precision=14, scale=2, nullable=False),
    ],
    "sales_order_items": [
        Column("id", "INTEGER", nullable=False),
        Column("order_id", "INTEGER", nullable=False),
        Column("product_id", "INTEGER", nullable=False),
        Column("quantity", "INTEGER", nullable=False),
        Column("unit_price", "DECIMAL", precision=12, scale=2, nullable=False),
    ],
    "inventory_stock": [
        Column("id", "INTEGER", nullable=False),
        Column("product_id", "INTEGER", nullable=False),
        Column("quantity_available", "INTEGER", nullable=False),
    ],
}


FOREIGN_KEYS: Dict[str, List[ForeignKey]] = {
    "sales_orders": [ForeignKey("customer_id", "customers", "id")],
    "sales_order_items": [ForeignKey("order_id", "sales_orders", "id"), ForeignKey("product_id", "products", "id")],
    "inventory_stock": [ForeignKey("product_id", "products", "id")],
}


def create_retail_schema(db) -> Dict[str, object]:
    """Create the tables, keys and indexes required by the retail order flow."""
    tables = {}
    for name, columns in RETAIL_SCHEMAS.items():
        tables[name] = db.create_table(name, columns, primary_key="id", foreign_keys=FOREIGN_KEYS.get(name))
    db.create_index("inventory_stock", "product_id", unique=True)
    return tables
