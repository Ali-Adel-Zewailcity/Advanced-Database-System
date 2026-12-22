"""Atomic retail order placement."""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Sequence, Tuple

from coredb.errors import DeadlockError, SerializationError, TransactionError


def _find(table, column: str, value, txn):
    index = table.schema.index(column)
    for _, row in table.scan(txn=txn):
        if row[index] == value:
            return row
    return None


def _find_rid(table, column: str, value, txn):
    index = table.schema.index(column)
    for rid, row in table.scan(txn=txn):
        if row[index] == value:
            return rid, row
    return None


def _next_id(table, txn) -> int:
    ids = [row[0] for _, row in table.scan(txn=txn)]
    return max(ids, default=0) + 1


def _abort_if_active(db, txn) -> None:
    if txn.state.value == "ACTIVE":
        db.abort(txn)


def _place_order(db, customer_id: int, items: Sequence[Tuple[int, int]]) -> int:
    txn = db.begin()
    try:
        customers = db.table("customers")
        products = db.table("products")
        orders = db.table("sales_orders")
        order_items = db.table("sales_order_items")
        inventory = db.table("inventory_stock")

        if _find(customers, "id", customer_id, txn) is None:
            raise TransactionError(f"unknown customer {customer_id}")

        order_id = _next_id(orders, txn)
        line_id = _next_id(order_items, txn)
        total = Decimal("0")
        prepared = []

        for product_id, quantity in items:
            product = _find(products, "id", product_id, txn)
            if product is None:
                raise TransactionError(f"unknown product {product_id}")
            unit_price = product[2]
            total += unit_price * quantity

            found = _find_rid(inventory, "product_id", product_id, txn)
            if found is None:
                raise TransactionError(
                    f"no inventory row for product {product_id}"
                )
            rid, row = found

            def predicate(latest, product_id=product_id, quantity=quantity):
                return (
                    latest[1] == product_id
                    and latest[2] >= quantity
                )

            def re_evaluate(latest, quantity=quantity):
                updated = list(latest)
                updated[2] -= quantity
                return tuple(updated)

            new_rid = inventory.update(
                rid,
                row,
                txn=txn,
                re_evaluate=re_evaluate,
                predicate=predicate,
            )
            if new_rid is None:
                raise TransactionError(
                    f"insufficient inventory for product {product_id}"
                )
            prepared.append(
                (
                    line_id,
                    order_id,
                    product_id,
                    quantity,
                    unit_price,
                )
            )
            line_id += 1

        orders.insert(
            (order_id, customer_id, "confirmed", total),
            txn=txn,
        )
        for line in prepared:
            order_items.insert(line, txn=txn)
        db.commit(txn)
        return order_id
    except BaseException:
        _abort_if_active(db, txn)
        raise


def place_order(
    db,
    customer_id: int,
    items: Iterable[Tuple[int, int]],
    max_retries: int = 3,
) -> int:
    """Place an atomic order, retrying deadlocks and serialization conflicts."""
    normalized = list(items)
    if not normalized:
        raise ValueError("items must not be empty")
    for product_id, quantity in normalized:
        if quantity <= 0:
            raise ValueError("quantity must be greater than zero")

    if max_retries < 1:
        raise ValueError("max_retries must be at least one")

    for attempt in range(max_retries):
        try:
            return _place_order(db, customer_id, normalized)
        except (DeadlockError, SerializationError):
            if attempt == max_retries - 1:
                raise
    raise AssertionError("unreachable")
