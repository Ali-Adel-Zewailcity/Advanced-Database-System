import math
from random import Random
import pytest
from coredb import Database
from coredb.vector import VectorStore
from coredb.distributed import Cluster


def reference(rows, q, k):
    def score(key):
        v = rows[key]
        return sum(a * b for a, b in zip(q, v)) / (math.hypot(*q) * math.hypot(*v))

    return sorted(rows, key=lambda key: (-score(key), key))[:k]


def test_exact_and_dimension(dbfile):
    rng = Random(3)
    rows = {i: [rng.uniform(-1, 1) for _ in range(16)] for i in range(100)}
    with Database(dbfile) as db:
        store = VectorStore(db, "items", 16)
        with db.transaction():
            for i, v in rows.items():
                store.upsert(i, v)
        for invalid in ([1], [0] * 16, [math.nan] * 16):
            with pytest.raises(ValueError):
                store.upsert(1, invalid)
        with pytest.raises(ValueError):
            store.search(rows[1], 0)
    with Database(dbfile) as db:
        with pytest.raises(ValueError):
            VectorStore(db, "items", 14)
        store = VectorStore(db, "items", 16)
        for q in list(rows.values())[:5]:
            for k in (1, 10, 110):
                assert [i for i, _ in store.search(q, k)] == reference(rows, q, k)
        store.upsert(101, rows[0])
        assert [i for i, _ in store.search(rows[0], 2)] == [0, 101]


def test_distributed_exact(tmp_path):
    vectors = {i: [i, 1, 2] for i in range(20)}
    with Cluster(tmp_path) as c:
        c.commit({i: {"vector": v} for i, v in vectors.items()})
        for k in (1, 4, 30):
            assert [i for i, _ in c.nearest([1, 1, 1], k)] == reference(
                vectors, [1, 1, 1], k
            )


def test_hybrid_rebuild_after_commit_abort_and_reopen(dbfile):
    with Database(dbfile) as db:
        store = VectorStore(db, "catalog", 2)
        db.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, cost INTEGER)")
        with db.transaction():
            for i in range(1, 9):
                db.execute("INSERT INTO products VALUES (?, ?)", [i, i * 3])
                store.upsert(i, [i, 1])
        store.build(3)

        def search():
            return [
                i
                for i, _ in store.search(
                    [1, 0],
                    3,
                    probes=3,
                    sql="SELECT id FROM products WHERE cost <= ?",
                    params=[15],
                )
            ]

        assert search() == [5, 4, 3]
        db.begin()
        store.delete(5)
        assert search() == [4, 3, 2]
        db.abort()
        assert search() == [5, 4, 3]
        store.upsert(5, [-1, 0])
        assert search() == [4, 3, 2]
        store.delete(4)
        assert search() == [3, 2, 1]
        with pytest.raises(ValueError):
            store.search([1, 0], 1, sql="DELETE FROM products")
    with Database(dbfile) as db:
        store = VectorStore(db, "catalog", 2)
        assert search() == [3, 2, 1]
