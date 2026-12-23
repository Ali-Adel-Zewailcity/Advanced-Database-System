# CoreDB Retail Orders

This example uses the CoreDB transaction-enabled engine to place an order atomically.

From the repository root, save this as `demo.py` and run it with `$env:PYTHONPATH="engine/src;."; python demo.py`
(PowerShell) or `PYTHONPATH=engine/src:. python demo.py`:

```python
from coredb import Config, Database
from applications.retail_common.schema import create_retail_schema
from applications.retail_on_coredb import place_order

with Database("retail-demo.db", Config(transactions=True)) as db:
    create_retail_schema(db)
    db.execute("INSERT INTO customers VALUES (1, 'Ada')")
    db.execute("INSERT INTO products VALUES (1, 'Widget', 12.50)")
    db.execute("INSERT INTO inventory_stock VALUES (1, 1, 10)")
    print("order", place_order(db, 1, [(1, 3)]))                      # customer 1 buys 3 of product 1
    print(db.execute("SELECT quantity_available FROM inventory_stock").rows)   # [(7,)]
```

The flow creates the order, all order lines, and inventory decrements in one transaction.
It validates quantities, customer/product existence, and available inventory. Deadlocks,
serialization conflicts and order ids taken by a concurrent order are retried up to three times.
Tables declare primary and foreign keys, and rows are found through their indexes.

The engine supports `RESTRICT` foreign-key behavior only. The project schema document also
describes `CASCADE` and `SET NULL` rules; those rules are not enforced by this flow.
