"""M1-M4 in one engine: SQL, ORM, constraints, indexes and layouts inside transactions and across crashes."""
import random
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path

import pytest

from coredb import Column, Config, Database, ForeignKey, QueryOptions, func
from coredb.errors import (ConstraintError, DuplicateKeyError, QuerySyntaxError, SerializationError, TransactionError)
from coredb.transaction import LockManager

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from applications.retail_common.schema import create_retail_schema  # noqa: E402
from applications.retail_on_coredb import place_order  # noqa: E402

CFG = dict(transactions=True, buffer_frames=16)


def open_db(path, **changes):
    return Database(path, Config(**{**CFG, **changes}))


@pytest.fixture
def db(dbfile):
    with open_db(dbfile) as database:
        yield database


def crash(path, body, *args):
    """Run `body` against the database in another process that dies without closing it."""
    code = (f"import os,sys;sys.path[:0]=[{str(ROOT / 'engine' / 'src')!r},{str(ROOT)!r}]\n"
            f"from coredb import *\ndb=Database({str(path)!r},Config(transactions=True,buffer_frames=16))\n"
            f"{body}\nos._exit(99)\n")
    run = subprocess.run([sys.executable, "-c", code, *map(str, args)], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True)
    assert run.returncode == 99, run.stderr


def values(db, sql, **kw):
    return sorted(db.execute(sql, **kw).rows)


def in_threads(*functions):
    errors = []

    def guarded(fn):
        try:
            fn()
        except BaseException as exc:                    # noqa: BLE001 - reported to the test
            errors.append(exc)

    threads = [threading.Thread(target=guarded, args=(fn,), daemon=True) for fn in functions]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads), "threads are stuck"
    return errors


def accounts(db):
    db.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, dept VARCHAR(10), balance INTEGER)")
    db.execute("INSERT INTO accounts VALUES (1, 'a', 10), (2, 'a', 20), (3, 'b', 30)")


# ---- M3 queries inside M4 transactions --------------------------------------------------------------
def test_sql_ddl_dml_joins_and_aggregates_in_a_transaction(db):
    accounts(db)
    db.execute("CREATE TABLE depts (name VARCHAR(10) PRIMARY KEY, title TEXT)")
    db.execute("INSERT INTO depts VALUES (?, ?), ('b', 'Beta')", ("a", "Alpha"))
    db.execute("CREATE INDEX by_balance ON accounts (balance) USING btree")
    query = ("SELECT d.title, SUM(a.balance) AS total FROM accounts a JOIN depts d ON a.dept = d.name "
             "GROUP BY d.title ORDER BY total DESC")
    db.execute("BEGIN")
    db.execute("UPDATE accounts SET balance = balance + 100 WHERE balance >= 20 AND dept = 'a'")
    assert db.execute(query).rows == [("Alpha", 130), ("Beta", 30)]
    seen = []
    in_threads(lambda: seen.append(db.execute(query).rows))
    assert seen == [[("Alpha", 30), ("Beta", 30)]]                      # uncommitted data stays invisible
    db.execute("ROLLBACK")
    for algorithm in ("hash", "sort_merge", "nested_loop"):
        for mode in ("vectorized", "materialized"):
            assert db.execute(query, options=QueryOptions(mode=mode, join_algorithm=algorithm)).rows == \
                [("Alpha", 30), ("Beta", 30)]


def test_index_scan_equals_sequential_scan_under_every_snapshot(db):
    accounts(db)
    db.execute("CREATE INDEX by_balance ON accounts (balance) USING btree")
    db.execute("CREATE INDEX by_dept ON accounts (dept) USING lsm")
    old = db.begin("repeatable read")
    with db.transaction():
        db.execute("UPDATE accounts SET balance = 99, dept = 'c' WHERE id = 1")
        db.execute("DELETE FROM accounts WHERE id = 2")
    for where in ("balance = 10", "balance >= 15", "dept = 'a'", "dept = 'c'", "id = 2"):
        sql = f"SELECT id, dept, balance FROM accounts WHERE {where}"
        for txn in (old, None):
            assert values(db, sql, txn=txn) == values(db, sql, txn=txn, force_full_scan=True)
    assert values(db, "SELECT balance FROM accounts", txn=old) == [(10,), (20,), (30,)]
    assert values(db, "SELECT balance FROM accounts") == [(30,), (99,)]
    db.commit(old)


def test_orm_joins_the_current_transaction(db):
    accounts(db)
    model = db.orm.model("accounts")
    with pytest.raises(RuntimeError):
        with db.orm.transaction():
            model.insert(id=4, dept="b", balance=40)
            assert model.update(model.c.id == 4, balance=41) == 1
            assert model.get(id=4).balance == 41
            assert model.delete(model.c.dept == "a") == 2
            raise RuntimeError
    assert model.select(func("SUM", model.c.balance).as_("s")).first().s == 60


def test_syntax_error_aborts_and_keywords_keep_their_rules(db):
    accounts(db)
    db.execute("BEGIN TRANSACTION")
    db.execute("DELETE FROM accounts")
    with pytest.raises(QuerySyntaxError):
        db.execute("SELEC 1")
    assert db.transaction_manager.current is None and db.table("accounts").count() == 3
    with pytest.raises(QuerySyntaxError):
        db.execute("begin")
    with pytest.raises(TransactionError):
        db.execute("COMMIT")


def test_update_changes_only_its_own_row_when_the_first_column_repeats(db):
    t = db.create_table("t", [Column("grp", "INTEGER"), Column("v", "INTEGER")])
    first, _ = t.insert((1, 10)), t.insert((1, 20))
    t.update(first, (1, 99))
    assert sorted(r for _, r in t.scan()) == [(1, 20), (1, 99)]
    assert db.execute("UPDATE t SET v = v + 1").rowcount == 2
    assert values(db, "SELECT v FROM t") == [(21,), (100,)]


def test_a_scan_does_not_meet_the_versions_it_creates(db):
    t = db.create_table("t", [Column("v", "INTEGER")])
    t.insert_many([(i,) for i in range(300)])
    with db.transaction():
        for rid, (v,) in t.scan():
            t.update(rid, (v + 1000,))
    assert values(db, "SELECT v FROM t") == [(i + 1000,) for i in range(300)]


# ---- constraints ------------------------------------------------------------------------------------
def test_unique_keys_are_checked_against_the_latest_state(db):
    accounts(db)
    old = db.begin("repeatable read")
    with db.transaction():
        db.execute("INSERT INTO accounts VALUES (4, 'x', 0)")
    with pytest.raises(ConstraintError) as error:
        db.execute("INSERT INTO accounts VALUES (4, 'y', 0)", txn=old)
    assert isinstance(error.value, DuplicateKeyError) and old.state.value == "ABORTED"
    with db.transaction():                                              # a key can be freed and reused
        db.execute("DELETE FROM accounts WHERE id = 4")
        db.execute("INSERT INTO accounts VALUES (4, 'z', 1)")
        db.execute("UPDATE accounts SET id = 5 WHERE id = 4")
        db.execute("INSERT INTO accounts VALUES (4, 'w', 2)")
    assert values(db, "SELECT id, dept FROM accounts WHERE id > 3") == [(4, "w"), (5, "z")]


@pytest.mark.parametrize("child_layout", ["nsm", "dsm"])
def test_parent_delete_and_child_insert_cannot_both_succeed(db, child_layout):
    db.create_table("p", [Column("id", "INTEGER")], primary_key="id")
    child = db.create_table("c", [Column("pid", "INTEGER")], layout=child_layout,
                            foreign_keys=[ForeignKey("pid", "p", "id")])
    for i in range(15):
        db.table("p").insert((i,))
        in_threads(lambda: db.execute(f"DELETE FROM p WHERE id = {i}"), lambda: child.insert((i,)))
    parents = {r[0] for _, r in db.table("p").scan()}
    assert {r[0] for _, r in child.scan()} == parents


def test_ddl_keeps_rows_and_refuses_open_transactions(db):
    accounts(db)
    db.execute("UPDATE accounts SET balance = 11 WHERE id = 1")
    txn = db.begin()
    for sql in ("CREATE TABLE x (a INTEGER)", "DROP TABLE accounts", "CREATE INDEX i ON accounts (dept)",
                "ALTER TABLE accounts ADD COLUMN note TEXT"):
        errors = in_threads(lambda: db.execute(sql))                    # from another session
        assert [type(e) for e in errors] == [TransactionError]
    db.abort(txn)
    db.execute("ALTER TABLE accounts ADD COLUMN note TEXT")
    db.execute("ALTER TABLE accounts DROP COLUMN dept")
    assert values(db, "SELECT * FROM accounts WHERE id = 1") == [(1, 11, None)]
    with pytest.raises(ZeroDivisionError):
        with db.transaction():
            assert db.execute("TRUNCATE TABLE accounts").rowcount == 3
            1 / 0
    assert db.table("accounts").count() == 3


# ---- concurrency --------------------------------------------------------------------------------------
def test_concurrent_updates_inserts_and_reads(db):
    accounts(db)
    db.execute("CREATE INDEX by_balance ON accounts (balance)")

    def work(k):
        def run():
            for i in range(15):
                db.execute("UPDATE accounts SET balance = balance + 1 WHERE dept = 'a'")
                db.execute("INSERT INTO accounts VALUES (?, 'n', ?)", (100 * k + i, 1000))
                assert db.execute("SELECT COUNT(*) FROM accounts WHERE dept = 'a'").rows == [(2,)]
        return run

    assert in_threads(*(work(k) for k in range(1, 5))) == []
    assert values(db, "SELECT balance FROM accounts WHERE dept = 'a'") == [(70,), (80,)]
    assert db.execute("SELECT COUNT(*) FROM accounts WHERE balance = 1000").rows == [(60,)]


def test_one_statement_reads_one_snapshot(db):
    accounts(db)
    stop = threading.Event()

    def move():
        while not stop.is_set():
            with db.transaction():
                db.execute("UPDATE accounts SET balance = balance - 5 WHERE id = 1")
                db.execute("UPDATE accounts SET balance = balance + 5 WHERE id = 2")

    def read():
        try:
            for _ in range(40):
                rows = db.execute("SELECT x.balance + y.balance FROM accounts x JOIN accounts y ON y.id = 2 "
                                  "WHERE x.id = 1").rows
                assert rows == [(30,)]
        finally:
            stop.set()

    assert in_threads(move, read) == []


def test_lock_upgrade_behind_a_queued_writer_does_not_hang():
    locks, resource, granted = LockManager(timeout=5), ("table", "t"), []
    locks.acquire(1, resource, "S")
    waiter = threading.Thread(target=lambda: granted.append(locks.acquire(2, resource, "IX")))
    waiter.start()
    while not locks.waiting_transactions(resource):
        time.sleep(0.001)
    assert locks.acquire(1, resource, "X")
    locks.release_all(1)
    waiter.join(5)
    assert granted == [True]


def test_deadlock_is_found_after_the_lock_changed_hands():
    """3 waits for 1, then for 2 once 2 got the lock; the cycle 2 -> 3 -> 2 needs that new edge."""
    locks, a, b, victims = LockManager(timeout=5), ("a",), ("b",), []
    locks.acquire(1, a, "X")
    locks.acquire(3, b, "X")

    def two():
        locks.acquire(2, a, "X")
        locks.acquire(2, b, "X")

    def three():
        while locks.waiting_transactions(a) != [2]:
            time.sleep(0.001)
        try:
            locks.acquire(3, a, "X")
        except TransactionError as exc:
            victims.append(type(exc).__name__)
            locks.release_all(3)

    def one():
        while locks.waiting_transactions(a) != [2, 3]:
            time.sleep(0.001)
        locks.release_all(1)

    assert in_threads(one, two, three) == []
    assert victims == ["DeadlockError"] and locks.last_victim == 3


def test_deadlock_victim_thread_can_continue(db):
    accounts(db)
    barrier, results = threading.Barrier(2), []

    def swap(a, b):
        def run():
            db.execute("BEGIN")
            db.execute(f"UPDATE accounts SET balance = 0 WHERE id = {a}")
            barrier.wait(10)
            try:
                db.execute(f"UPDATE accounts SET balance = 0 WHERE id = {b}")
                db.execute("COMMIT")
                results.append("committed")
            except TransactionError:
                results.append("victim")
            db.execute("UPDATE accounts SET balance = balance + 1 WHERE id = 3")
        return run

    assert in_threads(swap(1, 2), swap(2, 1)) == []
    assert sorted(results) == ["committed", "victim"]
    assert values(db, "SELECT id, balance FROM accounts") == [(1, 0), (2, 0), (3, 32)]


def test_serializable_prevents_write_skew(db):
    accounts(db)
    barrier = threading.Barrier(2)

    def withdraw(k):
        def run():
            txn = db.begin("serializable")
            total = db.execute("SELECT SUM(balance) FROM accounts WHERE dept = 'a'").rows[0][0]
            barrier.wait(10)
            if total >= 30:
                db.execute(f"UPDATE accounts SET balance = balance - 30 WHERE id = {k}")
            db.commit(txn)
        return run

    errors = in_threads(withdraw(1), withdraw(2))
    assert [type(e).__name__ for e in errors] == ["DeadlockError"]
    assert db.execute("SELECT SUM(balance) FROM accounts WHERE dept = 'a'").rows == [(0,)]


def test_concurrent_orders_never_oversell(dbfile):
    with open_db(dbfile) as db:
        create_retail_schema(db)
        db.execute("INSERT INTO customers VALUES (1, 'Ada')")
        db.execute("INSERT INTO products VALUES (1, 'Widget', 12.50)")
        db.execute("INSERT INTO inventory_stock VALUES (1, 1, 10)")
        placed = []
        errors = in_threads(*([lambda: placed.append(place_order(db, 1, [(1, 3)], max_retries=20))] * 5))
        assert len(set(placed)) == 3 and len(errors) == 2
        assert all("insufficient inventory" in str(e) for e in errors)
        assert db.execute("SELECT quantity_available FROM inventory_stock").rows == [(1,)]
        assert db.execute("SELECT o.id, i.quantity * i.unit_price - o.total_amount FROM sales_orders o "
                          "JOIN sales_order_items i ON i.order_id = o.id ORDER BY o.id").rows == \
            [(i, Decimal("0.00")) for i in (1, 2, 3)]


# ---- recovery --------------------------------------------------------------------------------------------
def test_an_aborted_row_stays_gone_after_a_clean_restart(dbfile):
    with open_db(dbfile) as db:
        accounts(db)
        txn = db.begin()
        db.execute("INSERT INTO accounts VALUES (9, 'x', 0)")
        db.execute("UPDATE accounts SET balance = 0")
        db.abort(txn)
    with open_db(dbfile) as db:
        assert db.last_recovery["records_scanned"] == 0
        assert values(db, "SELECT id, balance FROM accounts") == [(1, 10), (2, 20), (3, 30)]


@pytest.mark.parametrize("event", ["db.pool.flush_all()", "db.checkpoint()", "pass"])
def test_every_open_transaction_is_undone(dbfile, event):
    with open_db(dbfile) as db:
        accounts(db)
    crash(dbfile, "a=db.begin();b=db.begin()\n"
                  "db.execute(\"UPDATE accounts SET balance = 0 WHERE id = 1\",txn=a)\n"
                  "db.execute(\"INSERT INTO accounts VALUES (7,'q',7)\",txn=b)\n"
                  f"db.execute(\"DELETE FROM accounts WHERE id = 2\",txn=a)\n{event}")
    with open_db(dbfile) as db:
        assert db.last_recovery["undone"] == 4
        for full in (False, True):
            assert values(db, "SELECT id, balance FROM accounts WHERE id > 0", force_full_scan=full) == \
                [(1, 10), (2, 20), (3, 30)]


def test_recovery_can_be_interrupted_in_the_middle_of_undo(dbfile):
    with open_db(dbfile) as db:
        accounts(db)
    crash(dbfile, "db.begin();db.execute('UPDATE accounts SET balance = 0');db.pool.flush_all()")
    for _ in range(3):
        code = (f"import sys;sys.path.insert(0,{str(ROOT / 'engine' / 'src')!r})\n"
                "from coredb import *\nfrom coredb.recovery.failpoints import exit_hook,register\n"
                "register('aries-during-undo',exit_hook('x'))\n"
                f"Database({dbfile!r},Config(transactions=True))")
        run = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True)
        assert run.returncode == 99
    with open_db(dbfile) as db:
        assert db.last_recovery["undone"] == 3                          # 6 changes, 3 undone before
        assert values(db, "SELECT balance FROM accounts") == [(10,), (20,), (30,)]


def test_pages_freed_by_ddl_are_not_touched_by_redo(dbfile):
    crash(dbfile, "db.execute('CREATE TABLE gone (a INTEGER, b TEXT)')\n"
                  "db.table('gone').insert_many([(i,'x'*200) for i in range(200)])\n"
                  "db.execute('DROP TABLE gone')\n"
                  "db.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, b TEXT)')\n"
                  "db.table('t').insert_many([(i,'y'*200) for i in range(200)])\n"
                  "db.execute('ALTER TABLE t ADD COLUMN c INTEGER')\n"
                  "db.execute('UPDATE t SET c = id WHERE id < 50')\n"
                  "ref=db.objects.put(b'z'*20000)\n"
                  "db.create_table('img',[Column('ref','TEXT')],object_columns=['ref']).insert((ref,))\n"
                  "db.checkpoint();db.execute('DELETE FROM t WHERE id >= 100')")
    with open_db(dbfile) as db:
        assert db.tables() == ["img", "t"]
        assert db.execute("SELECT COUNT(*), COUNT(c), SUM(c) FROM t").rows == [(100, 50, sum(range(50)))]
        assert db.execute("SELECT b FROM t WHERE id = 99").rows == [("y" * 200,)]
        assert db.objects.get(db.execute("SELECT ref FROM img").rows[0][0]) == b"z" * 20000


@pytest.mark.parametrize("commit", [False, True])
def test_retail_order_is_atomic_across_a_crash(dbfile, commit):
    with open_db(dbfile) as db:
        create_retail_schema(db)
        db.execute("INSERT INTO customers VALUES (1, 'Ada')")
        db.execute("INSERT INTO products VALUES (1, 'Widget', 12.50)")
        db.execute("INSERT INTO inventory_stock VALUES (1, 1, 10)")
    crash(dbfile, "from applications.retail_on_coredb import place_order\n"
                  + ("" if commit else "db.commit=lambda t:(db.pool.flush_all(),os._exit(99))\n")
                  + "place_order(db,1,[(1,3)])")
    with open_db(dbfile) as db:
        counts = [db.execute(f"SELECT COUNT(*) FROM {t}").rows[0][0] for t in ("sales_orders", "sales_order_items")]
        assert counts == ([1, 1] if commit else [0, 0])
        assert db.execute("SELECT quantity_available FROM inventory_stock WHERE product_id = 1").rows == \
            [(7 if commit else 10,)]


WORKLOAD = """
import random
r=random.Random(int(sys.argv[1])); log=open(sys.argv[2],'a')
for step in range(r.randrange(5,40)):
    open_txns=[db.begin() for _ in range(r.randrange(1,3))]
    changes=[]
    for n,txn in enumerate(open_txns):
        for _ in range(r.randrange(1,6)):
            k=2*r.randrange(40)+n
            if db.execute('SELECT id FROM t WHERE id = ?',(k,),txn=txn).rows:
                if r.random()<.4: db.execute('DELETE FROM t WHERE id = ?',(k,),txn=txn); changes.append((txn,k,None))
                else:
                    v=r.randrange(10**6); db.execute('UPDATE t SET v = ? WHERE id = ?',(v,k),txn=txn); changes.append((txn,k,v))
            else:
                v=r.randrange(10**6); db.execute('INSERT INTO t VALUES (?, ?, ?)',(k,v,'p'*r.randrange(300)),txn=txn); changes.append((txn,k,v))
    if r.random()<.2: db.checkpoint()
    if r.random()<.2: db.pool.flush_all()
    if r.random()<.1: os._exit(99)
    for txn in open_txns:
        if r.random()<.75:
            db.commit(txn)
            log.write(repr([(k,v) for t,k,v in changes if t is txn])+chr(10)); log.flush()
        else: db.abort(txn)
"""


@pytest.mark.parametrize("seed", range(4))
def test_random_crashes_keep_exactly_the_committed_changes(dbfile, tmp_path, seed):
    with open_db(dbfile) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT)")
        db.execute("CREATE INDEX by_v ON t (v) USING " + random.Random(seed).choice(["btree", "lsm"]))
    log = tmp_path / "committed.txt"
    for round_ in range(3):
        crash(dbfile, WORKLOAD, seed * 100 + round_, log)
        model = {}
        for line in log.read_text().splitlines():
            for k, v in eval(line):
                model.pop(k, None) if v is None else model.__setitem__(k, v)
        with open_db(dbfile) as db:
            assert values(db, "SELECT id, v FROM t", force_full_scan=True) == sorted(model.items())
            assert values(db, "SELECT id, v FROM t WHERE v >= 0") == sorted(model.items())
            for k, v in model.items():
                assert db.execute("SELECT v FROM t WHERE id = ?", (k,)).rows == [(v,)]


def test_a_versioned_database_needs_transactions_enabled(dbfile):
    with open_db(dbfile) as db:
        accounts(db)
    with pytest.raises(TransactionError):
        Database(dbfile, Config())
    with open_db(dbfile) as db:
        assert db.table("accounts").count() == 3


def test_unique_index_creation_ignores_old_versions_but_not_duplicates(db):
    accounts(db)
    with pytest.raises(DuplicateKeyError):
        db.create_index("accounts", "dept", unique=True)
    db.execute("UPDATE accounts SET dept = 'c' WHERE id = 1")
    db.create_index("accounts", "dept", unique=True)
    with pytest.raises(DuplicateKeyError):
        db.execute("UPDATE accounts SET dept = 'b' WHERE id = 1")


def test_repeatable_read_sql_update_conflict(db):
    accounts(db)
    old = db.begin("repeatable read")
    with db.transaction():
        db.execute("UPDATE accounts SET balance = 1 WHERE id = 1")
    with pytest.raises(SerializationError):
        db.execute("UPDATE accounts SET balance = balance + 1 WHERE id = 1", txn=old)
    assert values(db, "SELECT balance FROM accounts WHERE id = 1") == [(1,)]
