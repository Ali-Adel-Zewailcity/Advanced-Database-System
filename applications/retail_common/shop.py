"""Shared domain rules. All identifiers originate in the fixed catalog."""

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from ..embeddings import sample
from .catalog import product, CATEGORIES
from .operations import Operations

SCHEMA = json.loads(Path(__file__).with_name("schema.json").read_text())
TABLES = (
    "customers",
    "suppliers",
    "product_categories",
    "products",
    "inventory_stock",
    "supplier_products",
    "purchase_orders",
    "purchase_order_items",
    "sales_orders",
    "sales_order_items",
    "returns",
    "return_items",
)
STATES = {
    "sales_orders": {
        "draft",
        "confirmed",
        "processing",
        "shipped",
        "delivered",
        "cancelled",
    },
    "purchase_orders": {
        "draft",
        "ordered",
        "partially_received",
        "received",
        "cancelled",
    },
    "returns": {"pending", "approved", "rejected", "completed"},
}
POSITIVE = {"quantity", "quantity_ordered", "unit_cost"}
NONNEGATIVE = {
    "credit_limit",
    "total_amount",
    "refund_amount",
    "unit_price",
    "cost_price",
    "quantity_available",
    "quantity_reserved",
    "reorder_threshold",
    "quantity_received",
}
EPOCH = datetime(2025, 1, 1, tzinfo=timezone.utc)
LOOKUP = "SELECT id, name, unit_price FROM products WHERE id = :id"
RANGE = "SELECT id, name, unit_price FROM products WHERE unit_price BETWEEN :lo AND :hi ORDER BY unit_price, id"
REPORT = """SELECT c.name, SUM(i.quantity * i.unit_price) AS revenue
FROM sales_orders AS o JOIN sales_order_items AS i ON o.id = i.order_id
JOIN products AS p ON i.product_id = p.id
JOIN product_categories AS c ON p.category_id = c.id
WHERE o.created_at >= :lo AND o.created_at < :hi AND o.status IN ('confirmed','processing','shipped','delivered')
GROUP BY c.name ORDER BY c.name"""
IMAGE = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" fill="#e4e9e1"/><rect x="37" y="9" width="22" height="24" rx="7" stroke="#152d46" stroke-width="5" fill="none"/><rect x="19" y="18" width="58" height="68" rx="18" fill="#173757"/><rect x="26" y="46" width="44" height="32" rx="8" fill="#365779"/><path d="M28 56h40" stroke="#ffb965" stroke-width="3"/></svg>'


def money(value):
    return Decimal(str(value)).quantize(Decimal(".01"))


def indexes():
    for table, fields in SCHEMA.items():
        for field, spec in fields.items():
            if set(spec["keys"]) & {"UQ", "IDX"}:
                yield table, field, "UQ" in spec["keys"]
    yield "products", "unit_price", False


class Shop(Operations):
    def _next(self, table):
        return (self.run(f"SELECT MAX(id) FROM {table}")[0][0] or 0) + 1

    def _insert(self, table, now, **row):
        fields = SCHEMA[table]
        if row.keys() - fields.keys():
            raise ValueError("unknown column")
        for key, spec in fields.items():
            if key not in row:
                default = spec["default"]
                if default == "AUTO_INC":
                    row[key] = self._next(table)
                elif default == "—":
                    raise ValueError(f"missing {key}")
                else:
                    row[key] = {
                        "NULL": None,
                        "TRUE": True,
                        "FALSE": False,
                        "0": 0,
                        "0.00": Decimal("0.00"),
                        "CURRENT_TS": now,
                    }.get(default, default.strip("'"))
            if key in POSITIVE and row[key] <= 0 or key in NONNEGATIVE and row[key] < 0:
                raise ValueError(f"invalid {key}")
        if table in STATES and row["status"] not in STATES[table]:
            raise ValueError("invalid status")
        if table == "sales_order_items" and row["unit_price"] <= 0:
            raise ValueError("invalid sale price")
        names = ", ".join(fields)
        params = ", ".join(":" + key for key in fields)
        self.run(f"INSERT INTO {table} ({names}) VALUES ({params})", **row)
        return row.get("id")

    def seed(self):
        samples = sample()["products"]
        with self.transaction():
            for i, name in enumerate(CATEGORIES, 1):
                self._insert("product_categories", EPOCH, id=i, name=name)
            for i in range(1, 17):
                self._insert(
                    "customers",
                    EPOCH,
                    id=i,
                    name=f"Customer {i:02d}",
                    email=f"shop{i}@example.org",
                )
            self._insert("suppliers", EPOCH, id=1, name="Nile Trading")
            for item in samples:
                i = item["source_id"]
                category, title, text, price = product(i)
                assert item["text"] == text
                image = self.put_image(IMAGE) if i == 1 else None
                self._insert(
                    "products",
                    EPOCH,
                    id=i,
                    category_id=category,
                    sku=f"P{i:04d}",
                    name=title,
                    description=text,
                    unit_price=price,
                    cost_price=money(price * Decimal("0.65")),
                    image_url=image,
                )
                self._insert(
                    "inventory_stock",
                    EPOCH,
                    id=i,
                    product_id=i,
                    quantity_available=100,
                    reorder_threshold=5,
                )
                self._insert(
                    "supplier_products",
                    EPOCH,
                    supplier_id=1,
                    product_id=i,
                    is_preferred=True,
                )
                self.vector(i, item["vector"], text)
            self._insert(
                "purchase_orders",
                EPOCH,
                id=1,
                supplier_id=1,
                total_amount=400,
                status="received",
                received_at=EPOCH,
            )
            self._insert(
                "purchase_order_items",
                EPOCH,
                id=1,
                order_id=1,
                product_id=1,
                quantity_ordered=100,
                quantity_received=100,
                unit_cost=4,
            )

    def place(self, customer, items, now=None):
        now = now or datetime.now(timezone.utc)
        items = list(items)
        if not items:
            raise ValueError("empty order")
        with self.transaction():
            if not self.run(
                "SELECT id FROM customers WHERE id = :id AND is_active = TRUE",
                id=customer,
            ):
                raise ValueError("inactive or missing customer")
            order = self._insert(
                "sales_orders",
                now,
                customer_id=customer,
                status="confirmed",
                confirmed_at=now,
            )
            total = Decimal(0)
            for key, qty in items:
                if type(qty) is not int or qty <= 0:
                    raise ValueError("invalid quantity")
                data = self.run(
                    "SELECT p.unit_price, s.quantity_available FROM products AS p JOIN inventory_stock AS s ON p.id = s.product_id WHERE p.id = :id AND p.is_active = TRUE",
                    id=key,
                )
                if not data or data[0][1] < qty:
                    raise ValueError("product unavailable or insufficient stock")
                price = money(data[0][0])
                total += qty * price
                self._insert(
                    "sales_order_items",
                    now,
                    order_id=order,
                    product_id=key,
                    quantity=qty,
                    unit_price=price,
                )
                self.run(
                    "UPDATE inventory_stock SET quantity_available = quantity_available - :qty, quantity_reserved = quantity_reserved + :qty, updated_at = :ts WHERE product_id = :id",
                    qty=qty,
                    id=key,
                    ts=now,
                )
            self.run(
                "UPDATE sales_orders SET total_amount = :amount WHERE id = :id",
                amount=total,
                id=order,
            )
            return order, total

    def lookup(self, key):
        return [(i, name, money(price)) for i, name, price in self.run(LOOKUP, id=key)]

    def prices(self, low, high):
        return [
            (i, name, money(price))
            for i, name, price in self.run(RANGE, lo=low, hi=high)
        ]

    def revenue(self, low, high):
        return [
            (name, money(total)) for name, total in self.run(REPORT, lo=low, hi=high)
        ]

    def stock(self, key):
        return self.run(
            "SELECT quantity_available, quantity_reserved FROM inventory_stock WHERE product_id = :id",
            id=key,
        )[0]

    def describe(self, key, text, vector):
        with self.transaction():
            if not self.lookup(key):
                raise ValueError("missing product")
            self.run(
                "UPDATE products SET description = :body, updated_at = :ts WHERE id = :id",
                body=text,
                ts=datetime.now(timezone.utc),
                id=key,
            )
            self.vector(key, vector, text)

    def remove(self, table, key):
        if table not in TABLES or "id" not in SCHEMA[table]:
            raise ValueError("expected a table with a single id")
        with self.transaction():
            for child, fields in SCHEMA.items():
                for col, spec in fields.items():
                    if spec.get("parent") != table:
                        continue
                    if spec["on_delete"] == "CASCADE":
                        self.run(f"DELETE FROM {child} WHERE {col} = :id", id=key)
                    if spec["on_delete"] == "SET NULL":
                        self.run(
                            f"UPDATE {child} SET {col} = NULL WHERE {col} = :id", id=key
                        )
            if table == "products":
                self.drop_vector(key)
                self.drop_image(key)
            self.run(f"DELETE FROM {table} WHERE id = :id", id=key)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
