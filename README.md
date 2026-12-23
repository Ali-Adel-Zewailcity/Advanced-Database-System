# Advanced Database System **Coredb**

A relational database system built from scratch in pure Python, together with real-life applications that
exercise it and the tests, benchmarks and analysis that measure it. The engine is a standalone package with no
third-party dependencies.

## Run the final project

Use CPython 3.12 or newer. The database and the offline native demonstration
use only the standard library. From the repository root on Linux or macOS run

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export PYTHONPATH=engine/src
python -m applications.demo
python quality/run_all.py verify
```

For PowerShell use `.\.venv\Scripts\Activate.ps1` and `$env:PYTHONPATH="engine/src"`.
The demo starts three temporary CoreDB processes, loads 64 products, compares
index and scan results, prints the revenue plan, commits orders for 20.48 and
11.85, forces a lock upgrade cycle, checks exact search, replicates receipts
and replaces the leader. The last line should be `Reopen checks passed`.

* [Final technical report](quality/reports/Final-Report.pdf) covers design, timings, limitations, ownership evidence and reproduction.
* [Results by milestone](quality/reports/README.md) links the report pages to all 12 data files. Run `python quality/check_evidence.py` to check the saved results offline.
* [Test output](quality/analysis/results/tests.txt), [demo transcript](quality/analysis/results/demo.txt), [raw results](quality/analysis/results/) and [figures](quality/analysis/results/figures/) record the measured runs.
* [Retail dashboard](applications/README.md#retail-dashboard) starts with `python -m applications.dashboard` at `http://127.0.0.1:8765/`. The default store is temporary.
* [Retail commands](applications/README.md) cover both stores, sample data and semantic search.
* [Cluster design](quality/reports/topology.md) and [engine reference](engine/README.md#transactional-database-interface) describe persistence, isolation, Raft and vector search.

### Transactions and deployment

```python
from coredb import Database

with Database("ledger.db") as db:
    with db.transaction("serializable"):
        db.execute("CREATE TABLE stock (id INTEGER PRIMARY KEY, qty INTEGER)")
        db.execute("INSERT INTO stock VALUES (?, ?)", (1, 10))
        db.execute("UPDATE stock SET qty = qty - 1 WHERE id = 1")
```

Share a single Database handle per file among threads. SQL BEGIN, COMMIT and
ROLLBACK or the Python context manager delimit transactions. Each mutation
otherwise autocommits. Read committed uses the latest completed statement
snapshot. Point writes on integer primary keys use row locks and version checks.
Repeatable read pins a snapshot at begin and rejects stale changes to the same
key. Broader changes take a database write lock. Serializable uses strict shared and exclusive locks.
Applications should retry an aborted deadlock victim from the beginning.
Direct storage methods outside transactions are for offline bulk maintenance.
Keep the database, .idx, .wal and .checkpoint files together. Recovery is
automatic when opening a database. Stop all users before copying or moving it.

```python
from coredb.distributed import Cluster

if __name__ == "__main__":
    with Cluster("retail-nodes", members=3, shards=2) as cluster:
        cluster.commit({1: {"order": 7}, 2: {"order": 8}}, request_id="batch-7")
        old = cluster.leader
        cluster.stop(old)
        cluster.elect()
        cluster.start(old)
        print(cluster.read(), cluster.status(old))
```

Run this as a script under a main guard. Workers 0, 1 and 2 use local pipes,
separate node directories and no public ports. Reopening the same directory
restarts the static membership and replays committed progress. One coordinator
advances election time on demand. Pass `transport="tcp", interval=0.02` to
use local TCP sockets with automatic elections and idle heartbeats.
Call `cluster.isolate(node)` and `cluster.heal(node)` to test partitions. A majority must confirm a leader read or
commit. A timeout can have an uncertain outcome. Use the same idempotency key
on retry. The replicated customer receipt batch is a separate transaction from
the local retail checkout. There is no distributed SQL planner.

### Reproduction and failure injection

`python quality/run_all.py benchmarks` runs every measured topic including
both index scales. The vector experiment downloads the checksum-verified
pretrained encoder on first use. For verification plus all benchmarks run
`python quality/run_all.py`. Each command replaces its own generated evidence.
The tests below use disposable stores. They exit child processes deliberately.

```bash
python -m pytest quality/tests/engine/test_transactions.py quality/tests/engine/test_journal.py -v
python -m pytest quality/tests/engine/test_distributed.py quality/tests/engine/test_vector.py -v
python -m pytest quality/tests/applications/test_retail.py -v
python quality/benchmarks/recovery/run.py
python quality/benchmarks/distributed/run.py
python quality/benchmarks/vector_search/run.py
python quality/benchmarks/retail_applications/run.py
```

## Project components

| # | Component | Purpose | Status |
|---|---|---|---|
| 1 | `engine/` (**coredb**) | Paged storage, buffering, NSM/DSM, objects, encryption, indexes, SQL, ORM, transactions, recovery, Raft and vector search | M1–M7 integrated (v0.3.0) |
| 2 | `applications/retail_on_coredb/` | Real-life Retail Orders application built on our own database | Implemented |
| 3 | `applications/retail_on_sqlalchemy/` | The same application built with conventional Python libraries (SQLAlchemy on the SQLite engine) | Implemented |
| 4 | `quality/` | Tests, benchmarks, analysis and reports covering all of the above | Measured |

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
│       │   └── constraint_table.py          primary and foreign key enforcement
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
│       ├── transaction/                     snapshots, locking and physical recovery
│       ├── distributed/                     process coordinator and Raft workers
│       ├── vector/                          exact cosine and IVF
│       └── query/
│           ├── ast.py, lexer.py, parser.py  statement trees, tokens and parameter binding
│           ├── expressions.py               binding, scalar and aggregate evaluation, expression caching
│           ├── optimizer.py                 cost estimates, index access and join selection
│           ├── operators.py, executor.py    vectorized and materialized physical operators
│           ├── plan.py                      options, execution plans, metrics and results
│           ├── statements.py                DML and DDL through Database and table adapters
│           └── orm.py                       models, composable expressions and named records
├── applications/                           components 2 and 3
│   ├── retail_common/                       shared schema spec, seeded data generator, workloads
│   ├── retail_on_coredb/                    Retail Orders app built on our database
│   └── retail_on_sqlalchemy/                the same app built on SQLAlchemy + SQLite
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
    │   │   └── test_constraints.py, test_orm.py, test_tpch.py
    │   └── applications/                    both retail apps return identical results
    ├── benchmarks/
    │   ├── harness.py                       timing, project-local temp workspace, result/figure output
    │   ├── replacement_policies/run.py      LRU / CLOCK / LRU-K / 2Q comparison
    │   ├── storage_layouts/run.py           row (NSM) vs column (DSM) comparison
    │   ├── index_structures/run.py          B+ Tree vs LSM Tree and workload calibration
    │   ├── query_processing/                TPC-H Q1/Q3/Q6, models, joins and optimizer comparisons
    │   │   ├── run.py
    │   │   └── tpch.py
    │   ├── recovery/, distributed/, vector_search/
    │   └── retail_applications/run.py       our database vs SQLAlchemy + SQLite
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
Multi-row SQL mutations commit and recover as one transaction. See the [engine reference](engine/README.md) for the supported grammar and API details.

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

### Quality
Install the development dependencies before running the quality suite.

```bash
python -m pip install -r requirements.txt

cd quality
python -m pytest --capture=sys                          # correctness tests
python benchmarks/replacement_policies/run.py           # LRU / CLOCK / LRU-K / 2Q comparison
python benchmarks/storage_layouts/run.py                # row (NSM) vs column (DSM) comparison
python benchmarks/index_structures/run.py --stress      # B+ Tree / LSM Indexes
python benchmarks/query_processing/run.py               # SQL, TPC-H Q1/Q3/Q6, plans and optimization
```

* Tests mirror the engine: one file per module in `quality/tests/engine/`, including randomized tests that compare the engine with a plain Python model.
* Each benchmark prints its numbers, saves raw data to `quality/analysis/results/*.json` and draws its charts into `quality/analysis/results/figures/`.
  The analysis in `quality/reports/` interprets the recorded results.
* Temporary database files are created in `quality/.tmp/` and deleted when the run ends; nothing is written outside the repository.
  (`--capture=sys` stops pytest itself from using an anonymous capture file in the system temp folder.)
* The query processing benchmark accepts `--orders`, `--repeats` and `--batch-size`. It records correctness,
  runtime, CPU time, available thread-cycle counts, peak traced Python memory, buffer/disk I/O, intermediate
  row counts, expression vector calls and complete execution plan trees in `query_processing.json`.

### Real-Life Applications
**Retail Orders and Product Search** is the application that exercises the engine on realistic data. It is built twice on the same
12-table schema (customers, sales_orders, sales_order_items, returns, return_items, product_categories, products, inventory_stock,
suppliers, supplier_products, purchase_orders, purchase_order_items), the same seeded data and the same workloads, so the two
versions can be compared directly:
* `applications/retail_common/`: the schema, the data generator and the workloads both apps use.
* `applications/retail_on_coredb/`: the app on our database.
* `applications/retail_on_sqlalchemy/`: the app on SQLAlchemy over SQLite.

It demonstrates transactional purchases (create an order and update inventory together), sales report joins (revenue by product
category and date range), product lookup and range queries, product-image object storage, vector search over embeddings, and
partitioning by customer or region. To understand it, start from the schema in `retail_common/`, read one app, then compare it with
the other; run either through the [shared CLI](applications/README.md).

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
