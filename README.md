# Advanced Database System **Coredb**

A relational database system built from scratch in pure Python, together with real-life applications that
exercise it and the tests, benchmarks and analysis that measure it. The engine is a standalone package with no
third-party dependencies.

## Project components

| # | Component | Purpose | Status |
|---|---|---|---|
| 1 | `engine/` (**coredb**) | Paged storage, buffering, NSM/DSM, objects, encryption, indexes, SQL query processing, ORM, MVCC transactions and ARIES recovery | Milestones 1–4 implemented (v0.3.0) |
| 2 | `applications/retail_on_coredb/` | Real-life Retail Orders application built on our own database | Order flow implemented |
| 3 | `applications/retail_on_sqlalchemy/` | The same application built with conventional Python libraries (SQLAlchemy on the SQLite engine) | Planned |
| 4 | `quality/` | Tests, benchmarks, analysis and reports covering all of the above | In progress |

Dependency rules: the engine depends on nothing in this repository; application 2 depends only on the engine; application 3
depends only on SQLAlchemy; `quality/` may depend on everything. The two applications never import each other, and both
are written against the same schema and workloads so the comparison between them is fair.

## Repository structure

```
Advanced-Database-System/
├── README.md                                this file
├── docs/
│   └── Project Details.pdf                  architecture, on-disk formats, requirement checklist, limitations
├── engine/                                  component 1: the database system
│   ├── README.md                            code reference: every package, module, class and function
│   ├── gui/                                 reserved for a future graphical front end
│   └── src/coredb/
│       ├── __init__.py                      public API: Database, Config, Column, Schema, ...
│       ├── config.py                        Config, auto_buffer_frames()
│       ├── errors.py                        exception hierarchy
│       ├── api/
│       │   ├── database.py                  Database facade, SQL/ORM entry points and schema mutations
│       │   ├── object_table.py              object-reference maintenance
│       │   ├── constraint_table.py          primary and foreign key enforcement
│       │   ├── versioned_table.py           MVCC rows on logged NSM pages
│       │   ├── transactional_table.py       transaction scope of every versioned table operation
│       │   └── transaction_guard_table.py   keeps explicit transactions away from unversioned tables
│       ├── storage/
│       │   ├── disk_manager.py              page-level file I/O
│       │   ├── page_directory.py            persistent page id -> location map
│       │   ├── page.py                      page constants
│       │   └── layouts/
│       │       ├── base.py                  common interface of every storage model
│       │       ├── slotted_page.py          NSM page format
│       │       ├── nsm.py                   row-oriented table
│       │       ├── column_store.py          one column's pages + column header page
│       │       └── dsm.py                   column-oriented table
│       ├── buffer/
│       │   ├── buffer_pool.py               frames, pinning, dirty tracking, write-on-evict
│       │   ├── hash_table.py                fixed-size page id -> frame table
│       │   └── policies/                    base, lru, clock, lru_k, two_q, registry
│       ├── catalog/
│       │   ├── types.py, schema.py          column types and table schemas
│       │   ├── codec.py, constraints.py     row encoding and persistent foreign-key definitions
│       │   └── store.py                     persistent table catalog
│       ├── objects/                         object storage with reference counting
│       ├── security/                        encryption hooks for object contents
│       ├── index/                           B+ Tree, LSM Tree, indexed table and workload-based selection
│       ├── query/
│       │   ├── ast.py, lexer.py, parser.py  statement trees, tokens and parameter binding
│       │   ├── expressions.py               binding, scalar and aggregate evaluation, expression caching
│       │   ├── optimizer.py                 cost estimates, index access and join selection
│       │   ├── operators.py, executor.py    vectorized and materialized physical operators
│       │   ├── plan.py                      options, execution plans, metrics and results
│       │   ├── statements.py                DML and DDL through Database and table adapters
│       │   └── orm.py                       models, composable expressions and named records
│       ├── transaction/
│       │   ├── transaction_manager.py       begin, commit, abort, snapshots (state in transaction.py)
│       │   ├── mvcc.py                      version visibility rules
│       │   └── lock_manager.py, wait_for_graph.py   S/X/IX locks and deadlock detection
│       └── recovery/
│           ├── wal.py, checkpoint.py        write-ahead log and checkpoints
│           ├── aries.py, undo.py            analysis, redo and undo after a crash
│           └── failpoints.py                crash injection for tests
├── applications/                           components 2 and 3
│   ├── retail_common/schema.py             shared retail schema and keys
│   ├── retail_on_coredb/                    Retail Orders app built on our database
│   └── retail_on_sqlalchemy/                the same app built on SQLAlchemy + SQLite (planned)
└── quality/                                 component 4
    ├── tests/
    │   ├── conftest.py                      shared fixtures (project-local temp files)
    │   ├── engine/                          unit and randomized tests, one file per engine module
    │   │   ├── test_disk_manager.py
    │   │   ├── test_buffer_pool.py
    │   │   ├── test_policies.py
    │   │   ├── test_types_codec.py
    │   │   ├── test_nsm.py
    │   │   ├── test_dsm.py
    │   │   ├── test_database.py
    │   │   ├── test_index_keys.py, test_btree.py, test_lsm.py
    │   │   ├── test_index_manager.py, test_object_store.py, test_object_refs.py
    │   │   ├── test_security.py, test_index_benchmark.py
    │   │   ├── test_query_parser.py, test_query_execution.py, test_query_optimizer.py
    │   │   ├── test_constraints.py, test_orm.py, test_tpch.py
    │   │   ├── test_transactions.py, test_transaction_manager.py, test_mvcc_isolation.py
    │   │   ├── test_lock_manager.py, test_deadlocks.py
    │   │   ├── test_wal.py, test_crash_recovery.py
    │   │   └── test_milestones_together.py   M1-M4 combined
    │   └── applications/test_retail_orders.py   atomic orders on CoreDB
    ├── benchmarks/
    │   ├── harness.py                       timing, project-local temp workspace, result/figure output
    │   ├── replacement_policies/run.py      LRU / CLOCK / LRU-K / 2Q comparison
    │   ├── storage_layouts/run.py           row (NSM) vs column (DSM) comparison
    │   ├── index_structures/run.py          B+ Tree vs LSM Tree and workload calibration
    │   ├── query_processing/                TPC-H Q1/Q3/Q6, models, joins and optimizer comparisons
    │   │   ├── run.py
    │   │   └── tpch.py
    │   ├── recovery/run.py                  crash recovery time with and without a checkpoint
    │   └── retail_applications/run.py       our database vs SQLAlchemy + SQLite (planned)
    ├── analysis/results/                    generated: raw data (*.json) and figures/*.png
    └── reports/                             written by hand from the results
```

## How to use and understand the project

### Docs
* [`docs/Project Details.pdf`](docs/Project%20Details.pdf) : read this first. Architecture, on-disk formats, the requirement checklist and the known limitations.
* [`engine/README.md`](engine/README.md): the code reference. Keep it open as a dictionary while reading the source: it lists every
  package, module, class, method, parameter and type.
* `quality/reports/`: what the benchmarks measured and what they show.

### The Engine
Put `engine/src` on the Python path (`PYTHONPATH=engine/src python demo.py`; in PowerShell `$env:PYTHONPATH="engine/src"`):

```python
from coredb import Database, Config, Column

cfg = Config(buffer_frames=256, replacement_policy="lru-k", policy_options={"k": 2})
with Database("shop.db", cfg) as db:
    orders = db.create_table("orders", [Column("id", "INTEGER", nullable=False),
                                        Column("total", "DECIMAL", precision=12, scale=2),
                                        Column("note", "VARCHAR", max_length=100)],
                             layout="nsm")                       # "nsm" = rows, "dsm" = columns
    rid = orders.insert((1, "19.99", "first"))                   # rid == (page, slot)
    print(orders.get(rid))
    db.set_replacement_policy("2q")                              # switch policy at runtime
    print(db.stats())                                            # hits, misses, page I/O
```

#### SQL and ORM

The same `Database` exposes a parameterized SQL interface and a model-based API. Both use its existing catalog,
NSM/DSM table adapters, buffer pool, B+ Tree and LSM indexes, and object-reference lifecycle.

```python
from decimal import Decimal
from coredb import Database, QueryOptions, func

with Database("query-demo.db") as db:
    db.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, "
               "price DECIMAL(12,2)) LAYOUT nsm")
    db.execute("CREATE INDEX product_price ON products (price) USING lsm")
    db.execute("INSERT INTO products VALUES (?, ?, ?)", (1, "Keyboard", Decimal("29.99")))

    result = db.execute("SELECT id, name FROM products WHERE price BETWEEN :low AND :high",
                        {"low": Decimal("10"), "high": Decimal("50")})
    print(result.rows)
    print(result.plan.visualize())

    products = db.model("products")
    print(products.select(products.c.name, func("SUM", products.c.price).as_("total"))
          .where(products.c.price >= Decimal("10")).group_by(products.c.name).all())
    print(db.explain("SELECT * FROM products WHERE id = ?", (1,),
                     options=QueryOptions(mode="vectorized", batch_size=128), analyze=True))
```

The SQL grammar supports SELECT, INSERT, UPDATE, DELETE, CREATE TABLE/INDEX, ALTER TABLE, DROP and TRUNCATE.
SELECT supports expressions, scalar and aggregate functions, equality/range and pattern predicates, correlated
EXISTS and IN subqueries, inner and outer joins, GROUP BY, HAVING, DISTINCT, UNION/UNION ALL, ORDER BY,
LIMIT and OFFSET. Reserved keywords and built-in functions are uppercase; identifiers are case-sensitive
and can be double-quoted. Pass application values through `?` or `:name` parameters.

The optimizer chooses sequential, single-index or intersecting-index access, prunes projections, pushes
predicates into base retrieval where safe, folds constants, reuses expression vectors and orders inner joins
using row-count and selectivity estimates. Hash, sort-merge and nested-loop joins are available.
`QueryOptions` selects vectorized or full materialization execution and controls each optimization.
Query plans include estimated costs and row counts, selected operators, column masks, predicates,
optimizer decisions and, after execution, actual row counts and timing.

The declared TPC-H query subset is **Q1 (pricing summary), Q3 (shipping priority) and Q6 (forecasting revenue change)**.
The benchmark uses reproducible synthetic TPC-H-style relations and independent exact Python reference calculations.
It also measures point lookup, variable-length data, index selection, join algorithms, and optimizer ablations.
The data generator and query definitions are in `quality/benchmarks/query_processing/tpch.py`.

Current query-layer boundaries include immediate primary/foreign-key enforcement with RESTRICT semantics,
one SQL statement per call, and in-memory blocking operations for sorting and set combination.
Vectorized execution uses bounded batches and Python expression vectors. Hardware SIMD utilization is unmeasured.
Without transactions, multi-row statements have per-row guarantees only; with them (see below) each statement is atomic
and recoverable. See the [engine reference](engine/README.md) for the supported grammar and API details.

#### To understand the code, read it bottom-up so each file only depends on files you have already read:
1. `config.py` and `errors.py`: basic configuration and errors.
2. `storage/disk_manager.py` and `page_directory.py`: how pages live in the file and are found again.
3. `buffer/buffer_pool.py`, then `buffer/policies/`: caching, pinning and eviction.
4. `catalog/`: column types, schemas and row encoding.
5. `storage/layouts/slotted_page.py` and `nsm.py`: row storage; then `column_store.py` and `dsm.py`: column storage.
6. `index/`, `objects/` and `security/`: typed index access and object storage.
7. `api/`: how `Database` and its table adapters tie storage, indexes, objects and constraints together.
8. `query/lexer.py`, `parser.py`, `ast.py`, then `expressions.py`, `optimizer.py`, `operators.py` and `executor.py`.
   Read `statements.py` and `orm.py` for the two user-facing query paths.
9. `transaction/` (`mvcc.py`, `lock_manager.py`, `transaction_manager.py`) and `recovery/` (`wal.py`, `aries.py`): transactions and crash recovery.
10. `api/versioned_table.py` and `api/transactional_table.py`: how versioned tables join the layers above.

#### Transactions

Transactions are opt-in: `Config(transactions=True)` makes NSM tables versioned and logged. SQL, the ORM and table
handles all work in the current transaction of the calling thread, and keys and indexes follow it:

```python
with Database("shop.db", Config(transactions=True)) as db:
    db.execute("CREATE TABLE stock (id INTEGER PRIMARY KEY, qty INTEGER)")
    db.execute("INSERT INTO stock VALUES (?, ?)", (1, 10))       # its own transaction
    with db.transaction("repeatable read"):                      # commits, or aborts on an exception
        db.execute("UPDATE stock SET qty = qty - 3 WHERE id = 1")
    db.execute("BEGIN")
    db.execute("DELETE FROM stock")
    db.execute("ROLLBACK")
```

Isolation levels, recovery, measurements and limitations: [`quality/reports/transactions.md`](quality/reports/transactions.md).

### Quality
Nothing needs installing except the two tools used by `quality/`:

```bash
pip install pytest matplotlib

cd quality
python -m pytest --capture=sys                          # correctness tests
python benchmarks/replacement_policies/run.py           # LRU / CLOCK / LRU-K / 2Q comparison
python benchmarks/storage_layouts/run.py                # row (NSM) vs column (DSM) comparison
python benchmarks/index_structures/run.py --stress      # B+ Tree / LSM Indexes
python benchmarks/query_processing/run.py               # SQL, TPC-H Q1/Q3/Q6, plans and optimization
python benchmarks/recovery/run.py                       # crash recovery time with and without a checkpoint
```

* Tests mirror the engine: one file per module in `quality/tests/engine/`, including randomized tests that compare the engine with a plain Python model.
* Each benchmark prints its numbers, saves raw data to `quality/analysis/results/*.json` and draws its charts into `quality/analysis/results/figures/`.
  The written analysis in `quality/reports/` is not generated: it is written by hand from those results.
* Temporary database files are created in `quality/.tmp/` and deleted when the run ends; nothing is written outside the repository.
  (`--capture=sys` stops pytest itself from using an anonymous capture file in the system temp folder.)
* The query processing benchmark accepts `--orders`, `--repeats` and `--batch-size`. It records correctness,
  runtime, CPU time, available thread-cycle counts, peak traced Python memory, buffer/disk I/O, intermediate
  row counts, expression vector calls and complete execution plan trees in `query_processing.json`.

### Real-Life Applications
**Retail Orders and Product Search** is the application that exercises the engine on realistic data. It is designed to be built twice on the same
12-table schema (customers, sales_orders, sales_order_items, returns, return_items, product_categories, products, inventory_stock,
suppliers, supplier_products, purchase_orders, purchase_order_items), the same seeded data and the same workloads, so the two
versions can be compared directly:
* `applications/retail_common/`: the schema, the data generator and the workloads both apps use.
* `applications/retail_on_coredb/`: the app on our database.
* `applications/retail_on_sqlalchemy/`: the app on SQLAlchemy over SQLite.

**Implemented now:** the transactional purchase flow in `applications/retail_on_coredb/`. It creates an order with its lines and
decrements inventory in one transaction, on the five tables it needs (customers, products, sales_orders, sales_order_items,
inventory_stock) with their primary and foreign keys. Its [README](applications/retail_on_coredb/README.md) shows how to run it.

**Planned:** the other seven tables, the data generator and workloads, the SQLAlchemy version, sales reports, product search,
product images, vector search over embeddings, and partitioning by customer or region.

## How to contribute

### Where each kind of addition goes

| If you add... | Put it in | Also update |
|---|---|---|
| A new engine capability (object storage, encryption hooks, indexes, SQL-like queries) | its own sub-package in `engine/src/coredb/` (`objects/`, `security/`, `index/`, `query/`) | tests in `quality/tests/engine/`, a benchmark in `quality/benchmarks/`, `engine/README.md` |
| A graphical front end | `engine/gui/`, using only the engine's public API | its own README |
| The retail app on our database | `applications/retail_on_coredb/` (may import only `coredb`) | `quality/tests/applications/` |
| The retail app on SQLAlchemy | `applications/retail_on_sqlalchemy/` (may import only SQLAlchemy) | `quality/tests/applications/` |
| The retail schema, data generator or workloads | `applications/retail_common/` (shared by both apps) | both apps |
| A new test | `quality/tests/engine/test_<module>.py` (engine) or `quality/tests/applications/` (apps) | |
| A new benchmark | `quality/benchmarks/<topic>/run.py`, built on `harness.py` (`workspace()`, `save()`, `save_figure()`) | `quality/reports/` |
| Explanations and findings | design and formats in `docs/Project Details.pdf`; code reference in `engine/README.md`; benchmark analysis in `quality/reports/` | |

### Rules
* The engine uses only the Python standard library and never imports from `applications/` or `quality/`. Query execution uses the lower-level catalog, storage, index and table interfaces; these subsystems are usable independently of SQL and ORM.
* The two applications never import each other.
* Temporary files stay inside the project: benchmarks use `workspace()`, tests use the `tmp_path` fixture (both write to `quality/.tmp/` and clean up).
* Do not edit `quality/analysis/results/` by hand; rerun the benchmark instead. Benchmarks must be fair: seeded data, and the same data, pool size and policy for every option compared.
* Every new public class, function or parameter is added to `engine/README.md`.

### Before you submit
1. Put the change in the part of the project listed above.
2. Add or update its tests, and run `cd quality && python -m pytest --capture=sys`.
3. If the change affects performance, rerun the relevant benchmark and update the report.
4. Update the docs the table names for your change.
