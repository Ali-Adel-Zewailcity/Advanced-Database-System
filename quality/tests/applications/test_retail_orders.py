from decimal import Decimal
from pathlib import Path
import sys

import pytest

from coredb import Config, Database
from coredb.errors import SerializationError, TransactionError


REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from applications.retail_common.schema import create_retail_schema
from applications.retail_on_coredb import place_order


@pytest.fixture
def db(dbfile):
    database = Database(dbfile, Config(transactions=True, buffer_frames=8))
    create_retail_schema(database)
    yield database
    database.close()


def seed(db):
    db.table("customers").insert((1, "Ada"))
    db.table("products").insert((1, "Widget", Decimal("12.50")))
    db.table("inventory_stock").insert((1, 1, 10))


def test_place_order_is_atomic(db):
    seed(db)
    order_id = place_order(db, 1, [(1, 3)])

    assert order_id == 1
    assert db.table("sales_orders").count() == 1
    assert db.table("sales_order_items").count() == 1
    assert db.table("inventory_stock").scan() is not None
    assert [
        row
        for _, row in db.table("inventory_stock").scan()
    ] == [(1, 1, 7)]
    assert [
        row
        for _, row in db.table("sales_orders").scan()
    ] == [(1, 1, "confirmed", Decimal("37.50"))]
    assert [
        row
        for _, row in db.table("sales_order_items").scan()
    ] == [(1, 1, 1, 3, Decimal("12.50"))]


def test_insufficient_inventory_aborts_everything(db):
    seed(db)
    with pytest.raises(TransactionError):
        place_order(db, 1, [(1, 11)])

    assert db.table("sales_orders").count() == 0
    assert db.table("sales_order_items").count() == 0
    assert [
        row
        for _, row in db.table("inventory_stock").scan()
    ] == [(1, 1, 10)]


def test_invalid_quantity_and_retry(db, monkeypatch):
    seed(db)
    with pytest.raises(ValueError):
        place_order(db, 1, [(1, 0)])

    inventory = db.table("inventory_stock")
    original_update = inventory.update
    attempts = {"count": 0}

    def fail_once(*args, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise SerializationError("test conflict")
        return original_update(*args, **kwargs)

    monkeypatch.setattr(inventory, "update", fail_once)
    order_id = place_order(db, 1, [(1, 2)])
    assert order_id == 1
    assert attempts["count"] == 2
