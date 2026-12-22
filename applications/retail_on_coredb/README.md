# CoreDB Retail Orders

This example uses the CoreDB transaction-enabled engine to place an order atomically.

```powershell
$env:PYTHONPATH="engine/src"
py -3 -c "from applications.retail_on_coredb import place_order"
```

The flow creates the order, all order lines, and inventory decrements in one transaction.
It validates quantities, customer/product existence, and available inventory. Deadlocks,
serialization conflicts and order ids taken by a concurrent order are retried up to three times.
Tables declare primary and foreign keys, and rows are found through their indexes.

The engine supports `RESTRICT` foreign-key behavior only. The project schema document also
describes `CASCADE` and `SET NULL` rules; those rules are not enforced by this flow.
