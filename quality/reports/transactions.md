# Transaction, Recovery, and Retail Evidence

This report contains only results from the code and commands run for this work.

## Run summary

| Command | Result |
|---|---|
| `cd quality && python -m pytest --capture=sys` | 118 passed in 3.03 s |
| 20 repeated transaction/recovery/concurrency runs | 35 tests per run, all 20 runs passed |
| Recovery benchmark | 4 scenarios completed; raw output printed below |

The 20-run command covered `test_retail_orders.py`, `test_crash_recovery.py`,
`test_transactions.py`, `test_mvcc_isolation.py`, `test_deadlocks.py`, and
`test_lock_manager.py`.

## Test evidence

The setup/expected/actual columns below are tied to the test functions in the
repository.

| Test | Setup | Expected | Actual | Pass |
|---|---|---|---|---|
| `test_sql_begin_commit_and_rollback` | Transaction-enabled database and table | SQL BEGIN/COMMIT persists; SQL BEGIN/ROLLBACK removes the row | Commit persisted; rollback row absent | PASS |
| `test_invalid_lifecycle_transitions` | No active transaction, then active transaction | COMMIT/ROLLBACK without a transaction and second BEGIN fail | Expected exceptions raised | PASS |
| `test_explicit_transaction_and_orm` | Explicit transaction through ORM | ORM write is visible in the transaction and after commit | Own write and committed read succeeded | PASS |
| `test_autocommit_and_ddl_rejection` | Direct table insert; active transaction | Direct write autocommits; DDL inside transaction fails | Expected behavior observed | PASS |
| `test_failing_statement_aborts_whole_transaction` | SQL BEGIN, insert, then invalid insert | Failed statement aborts the whole transaction | Transaction became aborted; no rows remained | PASS |
| `test_begin_is_not_reserved_for_table_or_column` | Table and column named `begin` | Existing identifiers continue to work | `SELECT begin FROM begin` returned `(1,)` | PASS |
| `test_index_and_sequential_scan_match_visible_rows` | Indexed table with a deleted row | Index and full scan return the same visible rows | Both returned `(1, 10)` | PASS |
| `test_session_transaction_is_per_thread` | Main thread and worker thread start transactions | Session transaction is thread-local | Worker id was main id + 1; main transaction remained active | PASS |
| `test_own_writes_uncommitted_invisible_and_abort` | Writer and reader transactions | Own write visible; reader cannot see it; abort hides it | Expected visibility and abort behavior | PASS |
| `test_commit_visibility_read_committed_and_repeatable_read` | Writer, RC reader, RR reader | RC sees committed data; RR snapshot excludes later commit | Expected visibility behavior | PASS |
| `test_repeatable_read_conflict_is_serialization_error` | RR reader, concurrent writer | Changed row raises serialization error | `SerializationError` raised | PASS |
| `test_serializable_reads_take_s_and_write_upgrades_to_x` | Serializable transaction reads then writes | Table S lock upgrades to X | Held lock changed from S to X | PASS |
| `test_database_execute_autocommit_and_failure_abort` | SQL autocommit and failing explicit SQL | Autocommit succeeds; failure aborts transaction | Expected behavior observed | PASS |
| `test_concurrent_decrements_reevaluate_latest` | Two concurrent quantity decrements | Final quantity is 80, not 90/90 | Final row was `(1, 80)` | PASS |
| `test_duplicate_primary_key_concurrent_insert` | Two concurrent duplicate inserts | One commits; the other gets duplicate-key error | One committed, one duplicate | PASS |
| `test_index_lookup_filters_uncommitted_and_aborted_versions` | Explicit insert with unique index, then abort | Index lookup sees own version but no aborted version | Own lookup returned row; aborted lookup returned empty | PASS |
| `test_read_committed_and_repeatable_read_anomaly_expectations` | RC and RR readers with concurrent commits | RC sees later commits; RR keeps its snapshot | Expected anomaly behavior observed | PASS |
| `test_serializable_read_blocks_a_concurrent_writer` | Serializable reader holds table S | Concurrent writer waits until reader commits | Writer waited, then completed | PASS |
| `test_write_skew_expectations` | RC, RR, and serializable write-skew scenarios | RC/RR permit write skew; serializable serializes reads/writes | Expected results observed | PASS |
| `test_object_column_table_is_not_versioned_and_rejects_explicit_write` | Object-column table and explicit transaction | Table stays autocommit-only and explicit write fails | `TransactionError` raised; row count stayed 1 | PASS |
| `test_dsm_table_rejects_explicit_write` | DSM table and explicit transaction | Explicit write fails | `TransactionError` raised | PASS |
| `test_transactions_false_creates_no_wal` | Database with `transactions=False` | No `.wal` file is created | `.wal` did not exist | PASS |
| `test_pre_m4_database_opens_with_transactions_enabled` | Legacy database created with transactions disabled | Existing database opens and reads with transactions enabled | Legacy row read; table remained non-versioned | PASS |
| `test_cycle_victim_survivor_and_clean_graph` | Two transactions acquire rows in opposite order | Cycle detected; youngest id is victim; survivor proceeds; graph clears | Victim 2; survivor proceeded; graph empty | PASS |
| `test_transaction_manager_aborts_deadlock_victim` | Transaction manager callback and two-transaction cycle | Victim is aborted, survivor remains active | Victim state ABORTED; survivor ACTIVE | PASS |
| `test_crash_before_commit_and_after_commit` | Subprocess exits before commit and after durable commit | Before commit row absent; after commit row present | Expected states observed after restart | PASS |
| `test_uncommitted_dirty_page_flushed_then_crash` | Explicit transaction writes, flushes dirty pages, exits | Uncommitted row is undone | Row absent after restart | PASS |
| `test_recover_twice_and_page_split` | Committed page-split workload, restart twice | Recovered rows are identical on both opens | Row sets matched | PASS |
| `test_crash_during_undo_then_recover_again` | Crash at undo failpoint, then recover | Second recovery completes safely | Row absent after second recovery | PASS |
| `test_crash_during_checkpoint_and_index_rebuild` | Crash after checkpoint WAL, then reopen | Table and index rebuild return the committed row | Table scan and indexed query returned `(1,)` | PASS |
| `test_place_order_is_atomic` | Seeded customer, product, inventory; order 3 units | Order, line, total, and inventory decrement are all committed | Order 1, total 37.50, inventory 7 | PASS |
| `test_insufficient_inventory_aborts_everything` | Seeded inventory 10; request 11 | Whole transaction aborts | No order/line; inventory stayed 10 | PASS |
| `test_invalid_quantity_and_retry` | Invalid quantity plus a serialization failure on first update | Invalid quantity fails; serialization conflict retries once | First attempt failed, second succeeded | PASS |
| `test_s_s_compatibility_ix_ix_compatibility_and_x_conflict` | S/S, IX/IX, and conflicting X requests | Compatible modes grant; X conflicts/timeouts | Expected grants and timeout | PASS |
| `test_fifo_queue_and_upgrade` | FIFO waiters and S-to-X upgrade | FIFO order and upgrade behavior | Expected queue/grant behavior | PASS |
| `test_begin_commit_and_restart_ids` | WAL reopen and transaction manager | IDs remain unique after restart | Second id was greater than first | PASS |
| `test_abort_writes_clrs_and_rejects_invalid_transition` | Transaction with a write, then abort | CLR, ABORT, END written; invalid commit rejected | Log types matched; invalid transition raised | PASS |
| `test_wal_round_trip_and_lsn_order` | Append BEGIN/INSERT, reopen, append COMMIT | LSN order and payload round-trip | LSNs 1,2,3; payload matched | PASS |
| `test_wal_truncates_torn_tail` | Valid records plus torn tail | Torn tail is removed; next LSN continues | Valid records remained; next LSN 3 | PASS |
| `test_wal_truncates_bad_checksum_tail` | Valid record with corrupted checksum | Bad record is truncated | WAL reopened empty | PASS |
| `test_logged_slotted_page_keeps_lsn_when_slots_change` | Logged page with page-LSN 42 | Slot insert/update preserve page-LSN | Page-LSN remained 42 | PASS |
| `test_transactions_are_opt_in` | Default and invalid Config values | Default false; invalid non-bool rejected | Default false; ConfigError raised | PASS |
| `test_log_flushed_before_dirty_versioned_page_eviction` | WAL LSN and 1-frame pool | Dirty versioned page cannot evict before WAL flush | Checked write observed WAL flushed; recLSN cleared | PASS |

## WAL and durability

The WAL file is `<database path>.wal`. It is created only when
`Config.transactions=True`.

Each record is length-framed and checksummed:

`length | crc32 | lsn | prev_lsn | txn_id | type | page_id | slot |
undo_next_lsn | before_len | after_len | before | after`

The record types are `BEGIN`, `COMMIT`, `ABORT`, `END`, `INSERT`,
`SET_XMAX`, `PAGE_INIT`, `PAGE_LINK`, `CLR`, `CHECKPOINT_BEGIN`, and
`CHECKPOINT_END`.

The durability boundary is:

- A commit record is flushed and fsynced before the transaction is marked
  committed.
- `Config.fsync=False` does not disable commit fsync.
- Heap page writes call WAL flush through the frame's recLSN before the
  corresponding dirty page is written.
- Page allocation and directory writes force fsync before a commit can depend
  on them.
- A normal close/checkpoint flushes the database and WAL.

## ARIES recovery

Recovery runs before catalog/table/index opening when transactions are enabled.

1. **Analysis** reads from the latest valid checkpoint, or from LSN 1 when no
   checkpoint exists. It rebuilds transaction state and dirty-page recLSNs,
   identifies winners and losers, and determines the redo start.
2. **Redo** repeats history from the smallest recLSN for all transactions,
   including losers and CLRs. A record applies only when the page-LSN is older
   than the record LSN. Zero-filled pages are initialized when needed.
3. **Undo** follows the loser transaction chain in reverse LSN order, writes
   CLRs, and appends ABORT/END. Recovery can repeat safely.

After undo, NSM table headers are recomputed from the physical page chain.
Indexes are rebuilt from visible heap versions after recovery.

## Checkpoints

A fuzzy checkpoint writes `CHECKPOINT_BEGIN` and `CHECKPOINT_END` records,
containing transaction-table and dirty-page-table state. The checkpoint LSN
is then written to a temporary master file, fsynced, and atomically replaced
at `<database path>.checkpoint`.

## Isolation behavior

| Level | Snapshot timing | Prevented anomalies | Conflict behavior |
|---|---|---|---|
| READ COMMITTED | New snapshot per statement/read | Dirty reads | Row X locks and latest committed recheck prevent lost updates; non-repeatable reads and phantoms remain possible. |
| REPEATABLE READ | At BEGIN | Dirty reads, non-repeatable reads, phantoms | First updater wins for a changed row; write skew remains possible. |
| SERIALIZABLE | Latest committed data after table S lock | Dirty reads, non-repeatable reads, phantoms, write skew | Reads hold table S; writes upgrade to table X and acquire row X. |

The test suite directly exercised the RC, RR, and serializable behaviors listed
above.

## Deadlock evidence

The deadlock test creates a two-transaction cycle:

- Transaction 1 holds row A and waits for row B.
- Transaction 2 holds row B and waits for row A.
- The wait-for graph cycle is `[1, 2, 1]`.
- The victim rule is the highest transaction id, so transaction 2 is selected.
- Transaction 2 is aborted and releases its locks.
- Transaction 1 proceeds.
- The graph is empty at the end.

## Recovery timing benchmark

The benchmark used `quality/benchmarks/harness.py`, `workspace()`, and
`timed()`. Each scenario was prepared in a subprocess that exits with
`os._exit(99)` without `close()`.

Environment:

- Python 3.14.7
- Windows 11, AMD64
- 24 CPUs
- CoreDB 0.1.0

| Workload | Checkpoint | Database bytes | WAL bytes | Records scanned | Redone | Undone | Recovery duration (s) | Open time (s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 100 rows | No | 20,480 | 8,920 | 107 | 100 | 0 | 0.0015573999844491482 | 0.024272599985124543 |
| 100 rows | Yes | 20,480 | 9,091 | 104 | 0 | 0 | 0.0008470999891869724 | 0.01802089999546297 |
| 1,000 rows | No | 20,480 | 86,316 | 1,021 | 1,014 | 0 | 0.008686999994097278 | 0.032268800016026944 |
| 1,000 rows | Yes | 49,152 | 86,543 | 1,018 | 0 | 0 | 0.002667299995664507 | 0.031099300016649067 |

The raw JSON was printed by the benchmark. The benchmark run's raw output path
was `quality/.tmp/recovery-l7n03trn/recovery.json`, but that workspace is
deleted after the run.

## Retail order flow

`place_order(db, customer_id, items)` validates quantities and customer/product
existence, opens one transaction, inserts the order and lines, and decrements
inventory. It raises if inventory is insufficient and aborts the whole
transaction. Deadlock and serialization conflicts retry up to three times.

The test setup seeded customer 1, product 1 at 12.50, and inventory 10.
The atomic test placed 3 units and observed order 1, total 37.50, line
quantity 3, and inventory 7. The insufficient test requested 11 units and
observed no order/line and inventory 10.

The engine supports `RESTRICT` foreign-key behavior only. The project schema
document describes `CASCADE` and `SET NULL` rules in some relationships; those
rules are not enforced by this flow.

## Limitations

- Old-version cleanup is not implemented.
- DSM tables and tables with object columns remain autocommit-only.
- Explicit transaction writes to those tables raise `TransactionError`.
- DDL inside an explicit transaction is rejected.
- The SQL parser supports simple single-table SELECT, INSERT, UPDATE, DELETE,
  BEGIN, COMMIT, and ROLLBACK. It does not implement joins or subqueries.
- Foreign-key enforcement is RESTRICT only; CASCADE and SET NULL are not
  implemented.
- Leaked pages from interrupted allocation/recovery are acceptable.
- Distributed commit, Raft, vector search, and hybrid query support are not
  implemented.
