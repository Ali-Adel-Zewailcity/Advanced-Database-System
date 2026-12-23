"""Retail state transitions shared by the native and SQLAlchemy stores."""

from datetime import datetime, timezone
from decimal import Decimal


def quantities(items):
    totals = {}
    for product, qty in items:
        if type(product) is not int or product <= 0 or type(qty) is not int or qty <= 0:
            raise ValueError("use a positive integer product ID and quantity")
        totals[product] = totals.get(product, 0) + qty
    if not totals:
        raise ValueError("at least one line is required")
    return totals


class Operations:
    def _one(self, sql, **values):
        rows = self.run(sql, **values)
        if len(rows) != 1:
            raise ValueError("missing or ambiguous record")
        return rows[0]

    def _adjust(self, product, available, reserved, now):
        a, r = self._one(
            "SELECT quantity_available,quantity_reserved FROM inventory_stock WHERE product_id=:id",
            id=product,
        )
        if a + available < 0 or r + reserved < 0:
            raise ValueError("stock invariant violated")
        self.run(
            "UPDATE inventory_stock SET quantity_available=:a, quantity_reserved=:r, updated_at=:ts WHERE product_id=:id",
            id=product,
            a=a + available,
            r=r + reserved,
            ts=now,
        )

    def fulfill(self, order, action, now=None):
        """Move a confirmed sale through shipping and delivery, or cancel it."""
        now = now or datetime.now(timezone.utc)
        transitions = {
            "ship": (("confirmed", "processing"), "shipped", "shipped_at"),
            "deliver": (("shipped",), "delivered", "delivered_at"),
            "cancel": (("confirmed", "processing"), "cancelled", "cancelled_at"),
        }
        if action not in transitions:
            raise ValueError("unknown fulfillment action")
        allowed, target, stamp = transitions[action]
        with self.transaction():
            (status,) = self._one(
                "SELECT status FROM sales_orders WHERE id=:id", id=order
            )
            if status not in allowed:
                raise ValueError(f"cannot {action} a {status} order")
            if action != "deliver":
                for product, qty in self.run(
                    "SELECT product_id,quantity FROM sales_order_items WHERE order_id=:id",
                    id=order,
                ):
                    self._adjust(product, qty if action == "cancel" else 0, -qty, now)
            self.run(
                f"UPDATE sales_orders SET status=:status, {stamp}=:ts, updated_at=:ts WHERE id=:id",
                id=order,
                status=target,
                ts=now,
            )
            return target

    def request_return(self, order, items, reason=None, now=None):
        """Hold the returnable quantities, priced at the historical sale price."""
        lines = quantities(items)
        now = now or datetime.now(timezone.utc)
        with self.transaction():
            (status,) = self._one(
                "SELECT status FROM sales_orders WHERE id=:id", id=order
            )
            if status != "delivered":
                raise ValueError("delivery required before a return")
            refund = Decimal("0.00")
            for product, qty in lines.items():
                sales = self.run(
                    "SELECT quantity,unit_price FROM sales_order_items WHERE order_id=:o AND product_id=:p ORDER BY id",
                    o=order,
                    p=product,
                )
                (used,) = self._one(
                    """SELECT SUM(i.quantity) FROM return_items AS i JOIN returns AS r ON i.return_id=r.id
                       WHERE r.order_id=:o AND i.product_id=:p AND r.status <> 'rejected'""",
                    o=order,
                    p=product,
                )
                skip, remaining = used or 0, qty
                for sold, price in sales:
                    skipped = min(sold, skip)
                    skip -= skipped
                    take = min(remaining, sold - skipped)
                    refund += Decimal(str(price)) * take
                    remaining -= take
                if remaining:
                    raise ValueError("quantity exceeds unreturned sale")
            refund = refund.quantize(Decimal(".01"))
            identifier = self._insert(
                "returns",
                now,
                order_id=order,
                reason=reason,
                status="pending",
                refund_amount=refund,
            )
            for product, qty in lines.items():
                self._insert(
                    "return_items",
                    now,
                    return_id=identifier,
                    product_id=product,
                    quantity=qty,
                )
            return identifier, refund

    def resolve(self, identifier, action, now=None):
        now = now or datetime.now(timezone.utc)
        transitions = {
            "approve": ("pending", "approved"),
            "reject": ("pending", "rejected"),
            "complete": ("approved", "completed"),
        }
        if action not in transitions:
            raise ValueError("unknown return action")
        expected, target = transitions[action]
        with self.transaction():
            (status,) = self._one(
                "SELECT status FROM returns WHERE id=:id", id=identifier
            )
            if status != expected:
                raise ValueError(f"cannot {action} a {status} return")
            if target == "completed":
                for product, qty in self.run(
                    "SELECT product_id,quantity FROM return_items WHERE return_id=:id",
                    id=identifier,
                ):
                    self._adjust(product, qty, 0, now)
            self.run(
                "UPDATE returns SET status=:status,resolved_at=:ts WHERE id=:id",
                id=identifier,
                status=target,
                ts=None if target == "approved" else now,
            )
            return target

    def procure(self, supplier, items, now=None):
        """Order listed items at the supplier price or the current catalog cost."""
        lines = quantities(items)
        now = now or datetime.now(timezone.utc)
        with self.transaction():
            self._one(
                "SELECT id FROM suppliers WHERE id=:id AND is_active=TRUE", id=supplier
            )
            order = self._insert(
                "purchase_orders",
                now,
                supplier_id=supplier,
                status="ordered",
                ordered_at=now,
            )
            total = Decimal("0.00")
            for product, qty in lines.items():
                quoted, fallback = self._one(
                    """SELECT s.supplier_price,p.cost_price FROM supplier_products AS s
                       JOIN products AS p ON s.product_id=p.id
                       WHERE s.supplier_id=:s AND s.product_id=:p AND p.is_active=TRUE""",
                    s=supplier,
                    p=product,
                )
                price = Decimal(str(fallback if quoted is None else quoted)).quantize(
                    Decimal(".01")
                )
                self._insert(
                    "purchase_order_items",
                    now,
                    order_id=order,
                    product_id=product,
                    quantity_ordered=qty,
                    unit_cost=price,
                )
                total += price * qty
            self.run(
                "UPDATE purchase_orders SET total_amount=:total WHERE id=:id",
                total=total,
                id=order,
            )
            return order, total

    def receive(self, order, items, now=None):
        """Receive a partial or final shipment. Reject the whole batch on overdelivery."""
        lines = quantities(items)
        now = now or datetime.now(timezone.utc)
        with self.transaction():
            (status,) = self._one(
                "SELECT status FROM purchase_orders WHERE id=:id", id=order
            )
            if status not in ("ordered", "partially_received"):
                raise ValueError("order is not open")
            for product, qty in lines.items():
                line, ordered, received = self._one(
                    "SELECT id,quantity_ordered,quantity_received FROM purchase_order_items WHERE order_id=:o AND product_id=:p",
                    o=order,
                    p=product,
                )
                if received + qty > ordered:
                    raise ValueError("overdelivery")
                self.run(
                    "UPDATE purchase_order_items SET quantity_received=:qty WHERE id=:id",
                    id=line,
                    qty=received + qty,
                )
                self._adjust(product, qty, 0, now)
            pending = self.run(
                "SELECT id FROM purchase_order_items WHERE order_id=:id AND quantity_received < quantity_ordered",
                id=order,
            )
            target = "partially_received" if pending else "received"
            self.run(
                "UPDATE purchase_orders SET status=:status,received_at=:received,updated_at=:ts WHERE id=:id",
                id=order,
                status=target,
                received=None if pending else now,
                ts=now,
            )
            return target
