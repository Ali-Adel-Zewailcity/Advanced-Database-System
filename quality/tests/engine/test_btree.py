"""B+ Tree: insertion, equality and range search, node splitting and merging, equal keys that span
leaves, persistence, bulk loading, and that a lookup costs O(height) page accesses."""
import bisect
import random

import pytest

from coredb.buffer import BufferPool
from coredb.errors import DuplicateKeyError, IndexOperationError, KeyTooLargeError
from coredb.index.btree import BPlusTree
from coredb.index.keys import max_key_bytes
from coredb.storage import DiskManager


def rid(n):
    return n.to_bytes(8, "big")


def key(n, width=4):
    return n.to_bytes(width, "big")


@pytest.fixture(params=[256, 4096], ids=["page256", "page4096"])
def env(request, tmp_path):
    disk = DiskManager(str(tmp_path / "bt.db"), request.param)
    pool = BufferPool(disk, 8, "lru")
    yield disk, pool
    disk.close()


@pytest.fixture
def tree(env):
    return BPlusTree.create(env[1], name="t")


def test_empty_tree(tree):
    assert tree.search(b"a") == []
    assert list(tree.range()) == []
    assert tree.entry_count == 0 and tree.height == 1
    assert tree.estimate_range() == 0
    assert tree.verify()["entries"] == 0


def test_insert_search_range_across_splits(tree):
    n = 3000
    order = list(range(n))
    random.Random(1).shuffle(order)
    for i in order:
        assert tree.insert(key(i), rid(i)) is True
    info = tree.verify()
    assert info["entries"] == n and tree.height >= 2
    for i in random.Random(2).sample(range(n), 100):
        assert tree.search(key(i)) == [rid(i)]
    assert tree.search(key(n + 5)) == []
    assert [k for k, _ in tree.range()] == [key(i) for i in range(n)]
    assert [k for k, _ in tree.range(key(100), key(110))] == [key(i) for i in range(100, 111)]
    assert [k for k, _ in tree.range(key(100), key(110), False, False)] == [key(i) for i in range(101, 110)]
    assert [k for k, _ in tree.range(None, key(4))] == [key(i) for i in range(5)]
    assert [k for k, _ in tree.range(key(n - 3), None)] == [key(i) for i in range(n - 3, n)]
    assert [k for k, _ in tree.range(key(100), key(110), reverse=True)] == [key(i) for i in range(110, 99, -1)]
    assert [k for k, _ in tree.range(key(100), key(110), False, False, reverse=True)] == \
        [key(i) for i in range(109, 100, -1)]
    assert list(tree.range(key(500), key(400))) == []


def test_tree_grows_to_height_three_with_small_pages(tmp_path):
    disk = DiskManager(str(tmp_path / "h.db"), 256)
    pool = BufferPool(disk, 8, "lru")
    t = BPlusTree.create(pool)
    for i in range(2500):
        t.insert(key(i), rid(i))
    assert t.height >= 3                         # internal nodes split and the root grew twice
    assert t.verify()["entries"] == 2500
    disk.close()


def test_exact_duplicate_entry_is_ignored(tree):
    assert tree.insert(b"k", rid(1)) is True
    assert tree.insert(b"k", rid(1)) is False
    assert tree.entry_count == 1 and tree.search(b"k") == [rid(1)]


def test_equal_keys_spanning_many_leaves_are_all_found(tree):
    # 400 entries under one key (several leaves even on 4KB pages), neighbours on both sides
    for i in range(400):
        tree.insert(b"mmm", rid(i))
    for i in range(60):
        tree.insert(b"aaa", rid(1000 + i))
        tree.insert(b"zzz", rid(2000 + i))
    tree.verify()
    assert tree.search(b"mmm") == [rid(i) for i in range(400)]
    assert [r for _, r in tree.range(b"mmm", b"mmm")] == [rid(i) for i in range(400)]
    assert len(list(tree.range(b"mmm", b"zzz", False, True))) == 60
    assert len(list(tree.range(b"aaa", b"mmm", True, False))) == 60
    assert [r for _, r in tree.range(b"mmm", b"mmm", reverse=True)] == [rid(i) for i in range(399, -1, -1)]
    # deleting from the middle of the run, then from its edges
    for i in (200, 0, 399, 1):
        assert tree.delete(b"mmm", rid(i)) is True
    tree.verify()
    expect = [rid(i) for i in range(400) if i not in (200, 0, 399, 1)]
    assert tree.search(b"mmm") == expect
    assert [r for _, r in tree.range(b"mmm", b"mmm")] == expect


def test_unique_tree_rejects_a_second_entry_for_a_key(env):
    t = BPlusTree.create(env[1], unique=True, name="u")
    t.insert(b"k1", rid(1))
    with pytest.raises(DuplicateKeyError):
        t.insert(b"k1", rid(2))
    assert t.insert(b"k1", rid(1)) is False        # the same entry again is not a violation
    t.insert(b"k2", rid(2))
    assert t.contains(b"k1") and not t.contains(b"k3")
    t.delete(b"k1", rid(1))
    t.insert(b"k1", rid(9))                        # free again after the delete
    assert t.search(b"k1") == [rid(9)]
    assert t.statistics()["distinct_keys"] == t.entry_count == 2


def test_delete_missing_entry_returns_false(tree):
    tree.insert(b"a", rid(1))
    assert tree.delete(b"a", rid(2)) is False
    assert tree.delete(b"b", rid(1)) is False
    assert tree.entry_count == 1


def test_deleting_everything_shrinks_the_tree_and_frees_pages(env):
    disk, pool = env
    base = disk.page_count
    t = BPlusTree.create(pool)
    items = [(key(i), rid(i)) for i in range(2000)]
    random.Random(5).shuffle(items)
    for k, r in items:
        t.insert(k, r)
    assert t.height >= 2
    random.Random(6).shuffle(items)
    for n, (k, r) in enumerate(items):
        assert t.delete(k, r)
        if n % 250 == 0:
            t.verify()
    info = t.verify()
    assert info["entries"] == 0 and t.height == 1 and info["pages"] == 2
    assert disk.page_count == base + 2             # only the meta page and the root leaf remain


def test_randomized_against_a_sorted_list_model(env):
    disk, pool = env
    t = BPlusTree.create(pool)
    model = []
    rnd = random.Random(11)
    for step in range(4000):
        if rnd.random() < 0.6 or not model:
            e = (bytes([rnd.randrange(0, 30)]) + b"x" * rnd.randrange(0, 15), rid(rnd.randrange(1 << 16)))
            i = bisect.bisect_left(model, e)
            fresh = not (i < len(model) and model[i] == e)
            assert t.insert(*e) is fresh
            if fresh:
                model.insert(i, e)
        else:
            e = rnd.choice(model) if rnd.random() < 0.9 else (b"\xff\xff", rid(7))
            i = bisect.bisect_left(model, e)
            present = i < len(model) and model[i] == e
            assert t.delete(*e) is present
            if present:
                del model[i]
        if step % 400 == 0:
            t.verify()
            assert list(t.range()) == model
    t.verify()
    assert list(t.range()) == model
    assert list(t.range(reverse=True)) == model[::-1]
    for k in {m[0] for m in model[:50]}:
        assert t.search(k) == [r for kk, r in model if kk == k]
    lo, hi = b"\x05", b"\x0f" + b"x" * 3
    assert list(t.range(lo, hi, False, True)) == [e for e in model if lo < e[0] <= hi]
    assert list(t.range(lo, hi, True, False, reverse=True)) == [e for e in model if lo <= e[0] < hi][::-1]


def test_keys_of_different_sizes_force_redistribution(tmp_path):
    disk = DiskManager(str(tmp_path / "v.db"), 512)
    pool = BufferPool(disk, 8, "lru")
    t = BPlusTree.create(pool)
    rnd = random.Random(21)
    model = []
    big = max_key_bytes(512)
    for i in range(1500):
        k = bytes([rnd.randrange(256)]) + b"y" * rnd.choice([0, 1, 5, 40, big - 1])
        e = (k, rid(i))
        t.insert(*e)
        bisect.insort(model, e)
    t.verify()
    rnd.shuffle(model)
    for n, e in enumerate(list(model)):
        assert t.delete(*e)
        if n % 300 == 0:
            t.verify()
    assert t.verify()["entries"] == 0
    disk.close()


def test_key_size_limit(env):
    disk, pool = env
    t = BPlusTree.create(pool)
    limit = max_key_bytes(pool.page_size)
    t.insert(b"k" * limit, rid(1))
    with pytest.raises(KeyTooLargeError):
        t.insert(b"k" * (limit + 1), rid(2))
    with pytest.raises(IndexOperationError):
        t.insert(b"k", b"short")                   # rids are exactly 8 bytes
    assert t.search(b"k" * limit) == [rid(1)]


def test_a_lookup_touches_only_height_pages(tmp_path):
    """Regression: a lookup must descend from the root, not scan the leaves."""
    disk = DiskManager(str(tmp_path / "c.db"), 4096)
    pool = BufferPool(disk, 64, "lru")
    t = BPlusTree.create(pool)
    t.bulk_load([(key(i), rid(i)) for i in range(40_000)])
    assert t.height >= 2
    for probe in (0, 123, 20_000, 39_999):
        before = pool.stats.requests
        assert t.search(key(probe)) == [rid(probe)]
        assert pool.stats.requests - before <= t.height + 2
    before = pool.stats.requests
    assert len(list(t.range(key(5000), key(5009)))) == 10
    assert pool.stats.requests - before <= t.height + 3
    disk.close()


def test_bulk_load_equals_inserting(env):
    disk, pool = env
    items = sorted((key(random.Random(i).randrange(5000), 4), rid(i)) for i in range(6000))
    items = sorted(set(items))
    a = BPlusTree.create(pool)
    a.bulk_load(items)
    b = BPlusTree.create(pool)
    for e in random.Random(3).sample(items, len(items)):
        b.insert(*e)
    info = a.verify()
    b.verify()
    assert list(a.range()) == list(b.range()) == items
    assert info["entries"] == len(items)
    assert a.size_bytes() <= b.size_bytes()        # bulk loading packs the pages
    a.insert(b"new", rid(99))                      # a bulk-loaded tree stays a normal tree
    a.verify()
    assert a.search(b"new") == [rid(99)]
    for e in items[:500]:
        a.delete(*e)
    a.verify()


def test_bulk_load_rules(env):
    disk, pool = env
    t = BPlusTree.create(pool)
    t.bulk_load([])
    assert t.entry_count == 0
    with pytest.raises(IndexOperationError):
        t.bulk_load([(b"b", rid(1)), (b"a", rid(2))])      # not ascending
    t.verify()
    t.insert(b"x", rid(1))
    with pytest.raises(IndexOperationError):
        t.bulk_load([(b"y", rid(1))])                        # not empty
    u = BPlusTree.create(pool, unique=True)
    with pytest.raises(DuplicateKeyError):
        u.bulk_load([(b"a", rid(1)), (b"a", rid(2))])


def test_survives_close_and_reopen(tmp_path):
    path = str(tmp_path / "p.db")
    disk = DiskManager(path, 4096)
    pool = BufferPool(disk, 8, "lru")
    t = BPlusTree.create(pool, unique=True, name="p")
    for i in range(5000):
        t.insert(key(i), rid(i))
    for i in range(0, 5000, 3):
        t.delete(key(i), rid(i))
    meta = t.meta_page_id
    expected = list(t.range())
    t.close()
    pool.close()
    disk.close()

    disk = DiskManager(path, 4096)
    pool = BufferPool(disk, 8, "lru")
    t2 = BPlusTree.open(pool, meta, "p")
    assert t2.unique and t2.entry_count == len(expected)
    assert list(t2.range()) == expected
    t2.verify()
    with pytest.raises(DuplicateKeyError):
        t2.insert(key(1), rid(99999))
    t2.insert(key(0), rid(0))                         # deleted earlier, free again
    disk.close()


def test_drop_frees_every_page(env):
    disk, pool = env
    base = disk.page_count
    t = BPlusTree.create(pool)
    for i in range(1500):
        t.insert(key(i), rid(i))
    assert disk.page_count > base + 2
    t.drop()
    assert disk.page_count == base


def test_estimates_are_in_the_right_ballpark(tmp_path):
    disk = DiskManager(str(tmp_path / "e.db"), 4096)
    pool = BufferPool(disk, 64, "lru")
    t = BPlusTree.create(pool)
    n = 30_000
    t.bulk_load([(key(i), rid(i)) for i in range(n)])
    assert t.estimate_range() == n
    for lo, hi in ((0, 29_999), (1000, 4000), (10_000, 10_100), (25_000, 29_000)):
        true = hi - lo + 1
        est = t.estimate_range(key(lo), key(hi))
        assert true / 3 <= est <= true * 3, (lo, hi, true, est)
    assert t.estimate_range(key(n + 10), key(n + 20)) <= 50
    disk.close()


def test_analyze_counts_distinct_keys(tree):
    for k in range(50):
        for r in range(4):
            tree.insert(key(k), rid(k * 10 + r))
    assert tree.statistics()["distinct_keys"] is None
    assert tree.analyze()["distinct_keys"] == 50
    tree.insert(key(999), rid(1))
    assert tree.statistics()["distinct_keys"] is None          # a change invalidates the figure


def test_space_freed_by_deletes_is_reused_before_the_leaf_splits(tmp_path):
    """Deletes happen in place and leave holes; a later insert must compact the page, not split it."""
    disk = DiskManager(str(tmp_path / "holes.db"), 4096)
    pool = BufferPool(disk, 8, "lru")
    t = BPlusTree.create(pool)
    big = b"k" * 100
    items = [(big + key(i), rid(i)) for i in range(30)]          # about 3.4KB: one leaf
    for e in items:
        t.insert(*e)
    assert t.height == 1 and t.stats.splits == 0
    for e in items[::2]:                                         # holes everywhere, newest record included
        assert t.delete(*e)
    t.verify()
    fresh = [(big + key(100 + i), rid(100 + i)) for i in range(15)]
    for e in fresh:                                              # fits only if the dead space is reclaimed
        t.insert(*e)
    t.verify()
    assert t.height == 1 and t.stats.splits == 0
    assert list(t.range()) == sorted(items[1::2] + fresh)
    for e in sorted(items[1::2] + fresh)[:5]:
        assert t.delete(*e)
    t.verify()
    assert t.delete(*items[0]) is False and t.entry_count == 25
    disk.close()
