"""LSM Tree: PUT, DELETE, lookup, flush, compaction, tombstones, WAL recovery."""
import os
import random

import pytest

from coredb.errors import CorruptDatabaseError, IndexOperationError
from coredb.index.lsm import LSMTree


def rid(n):
    return n.to_bytes(8, "big")


def make(path, **kw):
    kw.setdefault("memtable_bytes", 1 << 30)       # flush only when a test asks for it
    kw.setdefault("auto_compact", False)
    return LSMTree(str(path), **kw)


def crash(t):
    """Simulate a crash: release the files without flushing the memtable."""
    t._wal.close()
    for s in t._ssts:
        s.close()


@pytest.fixture
def d(tmp_path):
    return tmp_path / "lsm"


def test_put_lookup_delete_in_the_memtable(d):
    t = make(d)
    t.insert(b"k", rid(1))
    t.insert(b"k", rid(2))
    t.insert(b"j", rid(3))
    assert t.search(b"k") == [rid(1), rid(2)]
    assert t.search(b"none") == []
    t.delete(b"k", rid(1))
    assert t.search(b"k") == [rid(2)]
    t.insert(b"k", rid(1))                          # an entry can come back after its tombstone
    assert t.search(b"k") == [rid(1), rid(2)]
    assert t.entry_count == 3
    t.close()


def test_flush_creates_an_sstable_and_resets_the_wal(d):
    t = make(d)
    for i in range(100):
        t.insert(b"k%03d" % i, rid(i))
    assert os.path.getsize(d / "wal.log") > 0
    t.flush_memtable()
    assert os.path.getsize(d / "wal.log") == 0
    assert len(t._ssts) == 1 and not len(t._mem)
    assert sorted(f for f in os.listdir(d) if f.startswith("sst_")) == [os.path.basename(t._ssts[0].path)]
    assert t.search(b"k050") == [rid(50)]
    assert [k for k, _ in t.range()] == [b"k%03d" % i for i in range(100)]
    t.flush_memtable()                              # an empty memtable flushes nothing
    assert len(t._ssts) == 1
    t.close()


def test_newer_sources_win_across_memtable_and_sstables(d):
    t = make(d)
    t.insert(b"a", rid(1))
    t.insert(b"b", rid(2))
    t.flush_memtable()                              # SSTable 1: a, b
    t.delete(b"a", rid(1))
    t.insert(b"c", rid(3))
    t.flush_memtable()                              # SSTable 2: tombstone a, c
    t.insert(b"a", rid(1))                          # memtable: a is back
    t.delete(b"b", rid(2))                          # memtable: tombstone b
    assert t.search(b"a") == [rid(1)]
    assert t.search(b"b") == []
    assert [k for k, _ in t.range()] == [b"a", b"c"]
    t.close()


def test_tombstone_survives_a_compaction_that_leaves_older_data_behind(d):
    t = make(d)
    t.insert(b"x", rid(1))
    t.flush_memtable()                              # oldest table holds the entry
    t.delete(b"x", rid(1))
    t.flush_memtable()                              # tombstone
    t.insert(b"y", rid(2))
    t.flush_memtable()
    t.insert(b"z", rid(3))
    t.flush_memtable()
    assert len(t._ssts) == 4
    t._compact_run(1, 4)                            # merges the tombstone but not the oldest table
    assert len(t._ssts) == 2
    assert t.search(b"x") == []                     # the tombstone must still hide the old entry
    assert [k for k, _ in t.range()] == [b"y", b"z"]
    assert t._has_tombstones()
    t.compact_all()                                 # now the oldest table is included: tombstones go
    assert len(t._ssts) == 1 and not t._has_tombstones()
    assert t.search(b"x") == [] and [k for k, _ in t.range()] == [b"y", b"z"]
    t.close()


def test_compaction_merges_versions_and_removes_obsolete_files(d):
    t = make(d, compaction_threshold=3)
    for rnd in range(3):
        for i in range(50):
            t.insert(b"k%03d" % i, rid(i + 100 * rnd))
        for i in range(0, 50, 2):
            t.delete(b"k%03d" % i, rid(i + 100 * rnd))
        t.flush_memtable()
    assert len(t._ssts) == 3
    assert t.compact() == 1 and len(t._ssts) == 1
    assert len([f for f in os.listdir(d) if f.startswith("sst_")]) == 1
    got = {}
    for k, r in t.range():
        got.setdefault(k, []).append(r)
    assert sorted(got) == [b"k%03d" % i for i in range(1, 50, 2)]
    assert all(len(v) == 3 for v in got.values())
    assert t.stats.compactions == 1 and t.stats.compaction_bytes_read > 0
    t.close()


def test_auto_compaction_keeps_the_table_count_bounded(d):
    t = LSMTree(str(d), memtable_bytes=1500, compaction_threshold=4)
    for i in range(6000):
        t.insert(b"key%06d" % i, rid(i))
    assert t.stats.flushes > 10 and t.stats.compactions >= 1
    assert len(t._ssts) < t.stats.flushes
    assert [k for k, _ in t.range(b"key000100", b"key000104")] == [b"key%06d" % i for i in range(100, 105)]
    assert t.entry_count == 6000
    assert t.stats.write_amplification > 1.0
    t.close()


def test_equal_keys_spanning_sparse_index_samples_are_all_found(d):
    """Regression: a lookup must not skip equal keys that sit before a sparse-index sample."""
    t = make(d, sparse_interval=3)
    for i in range(40):
        t.insert(b"dup", rid(i))
    for i in range(10):
        t.insert(b"aaa", rid(100 + i))
        t.insert(b"zzz", rid(200 + i))
    t.flush_memtable()
    assert t.search(b"dup") == [rid(i) for i in range(40)]
    assert [r for _, r in t.range(b"dup", b"dup")] == [rid(i) for i in range(40)]
    assert len(list(t.range(b"dup", None, False, True))) == 10
    assert len(list(t.range(None, b"dup", True, False))) == 10
    t.close()


def test_range_scans_forward_and_reverse_with_open_and_closed_bounds(d):
    t = make(d)
    for i in range(0, 100, 2):
        t.insert(b"%03d" % i, rid(i))
    t.flush_memtable()
    for i in range(1, 100, 2):
        t.insert(b"%03d" % i, rid(i))
    keys = lambda it: [k for k, _ in it]
    assert keys(t.range(b"010", b"020")) == [b"%03d" % i for i in range(10, 21)]
    assert keys(t.range(b"010", b"020", False, False)) == [b"%03d" % i for i in range(11, 20)]
    assert keys(t.range(b"010", b"020", reverse=True)) == [b"%03d" % i for i in range(20, 9, -1)]
    assert keys(t.range(b"095", None)) == [b"%03d" % i for i in range(95, 100)]
    assert keys(t.range(b"050", b"040")) == []
    t.close()


def test_the_wal_replays_after_a_crash(d):
    t = make(d)
    for i in range(30):
        t.insert(b"k%02d" % i, rid(i))
    t.delete(b"k05", rid(5))
    crash(t)
    t2 = make(d)
    assert t2.search(b"k05") == [] and t2.search(b"k06") == [rid(6)]
    assert [k for k, _ in t2.range()] == [b"k%02d" % i for i in range(30) if i != 5]
    assert t2.entry_count == 29
    t2.close()


def test_a_torn_wal_tail_is_cut_off_and_later_writes_survive(d):
    t = make(d)
    for i in range(10):
        t.insert(b"k%02d" % i, rid(i))
    crash(t)
    wal = d / "wal.log"
    full = wal.stat().st_size
    with open(wal, "r+b") as f:                     # tear the last record in half
        f.truncate(full - 5)
    t2 = make(d)
    assert [k for k, _ in t2.range()] == [b"k%02d" % i for i in range(9)]
    assert wal.stat().st_size < full - 5 + 1       # garbage is gone, not kept in front of new records
    t2.insert(b"new", rid(77))
    crash(t2)
    t3 = make(d)                                    # the record written after recovery must survive
    assert t3.search(b"new") == [rid(77)]
    assert len(list(t3.range())) == 10
    t3.close()


def test_a_corrupted_wal_record_stops_the_replay(d):
    t = make(d)
    for i in range(6):
        t.insert(b"k%d" % i, rid(i))
    crash(t)
    data = bytearray((d / "wal.log").read_bytes())
    rec = len(data) // 6
    data[2 * rec + 8] ^= 0xFF                       # flip a bit inside the third record
    (d / "wal.log").write_bytes(bytes(data))
    t2 = make(d)
    assert [k for k, _ in t2.range()] == [b"k0", b"k1"]
    t2.close()


def test_orphan_and_temp_files_are_removed_on_open(d):
    t = make(d)
    t.insert(b"a", rid(1))
    t.flush_memtable()
    t.close()
    (d / "sst_00000099.sst").write_bytes(b"left over from a crashed compaction")
    (d / "sst_00000100.sst.tmp").write_bytes(b"half written")
    (d / "MANIFEST.tmp").write_bytes(b"{")
    t2 = make(d)
    assert sorted(os.listdir(d)) == ["MANIFEST", "sst_00000001.sst", "wal.log"]
    assert t2.search(b"a") == [rid(1)]
    t2.close()


def test_a_damaged_sstable_is_reported(d):
    t = make(d)
    t.insert(b"a", rid(1))
    t.flush_memtable()
    path = t._ssts[0].path
    t.close()
    with open(path, "r+b") as f:
        f.seek(-36, os.SEEK_END)                    # the 36-byte footer starts with the magic number
        f.write(b"XXXX")
    with pytest.raises(CorruptDatabaseError):
        make(d)


def test_reopen_after_clean_close(d):
    t = make(d, memtable_bytes=2000, compaction_threshold=3)
    model = set()
    rnd = random.Random(8)
    for i in range(1500):
        e = (b"k%04d" % rnd.randrange(800), rid(i))
        t.insert(*e)
        model.add(e)
    for e in rnd.sample(sorted(model), 300):
        t.delete(*e)
        model.discard(e)
    t.close()
    t2 = make(d, memtable_bytes=2000, compaction_threshold=3)
    assert list(t2.range()) == sorted(model)
    assert t2.entry_count == len(model)
    t2.close()


def test_randomized_against_a_set_model(d):
    rnd = random.Random(3)
    opts = dict(memtable_bytes=2000, compaction_threshold=3, sparse_interval=3, auto_compact=True)
    t = make(d, **opts)
    model = set()
    for step in range(5000):
        r = rnd.random()
        if r < 0.6 or not model:
            e = (bytes([rnd.randrange(0, 12)]) + b"k" * rnd.randrange(0, 4), rid(rnd.randrange(400)))
            if e not in model:
                t.insert(*e)
                model.add(e)
        elif r < 0.93:
            e = rnd.choice(sorted(model))
            t.delete(*e)
            model.discard(e)
        elif r < 0.96:
            t.flush_memtable()
        elif r < 0.975:
            t.compact_all()
        else:
            t.close()
            t = make(d, **opts)
        if step % 250 == 0:
            assert list(t.range()) == sorted(model)
            for k in {m[0] for m in list(model)[:20]}:
                assert t.search(k) == sorted(x for kk, x in model if kk == k)
    assert list(t.range()) == sorted(model)
    assert list(t.range(reverse=True)) == sorted(model)[::-1]
    lo, hi = b"\x03", b"\x07k"
    assert list(t.range(lo, hi, False, True)) == [e for e in sorted(model) if lo < e[0] <= hi]
    assert t.entry_count == len(model)
    t.close()


def test_estimate_range_is_in_the_right_ballpark(d):
    t = make(d, memtable_bytes=20_000)
    for i in range(20_000):
        t.insert(b"%06d" % i, rid(i))
    t.flush_memtable()
    assert t.estimate_range() == 20_000
    for lo, hi in ((0, 19_999), (1000, 5000), (10_000, 10_400)):
        true = hi - lo + 1
        est = t.estimate_range(b"%06d" % lo, b"%06d" % hi)
        assert true / 3 <= est <= true * 3, (lo, hi, true, est)
    t.close()


def test_statistics_and_sizes(d):
    t = make(d)
    for i in range(50):
        t.insert(b"k%02d" % i, rid(i))
    s = t.statistics()
    assert s["type"] == "lsm" and s["entries"] == 50 and s["memtable_entries"] == 50
    before = t.size_bytes()
    t.flush_memtable()
    assert t.statistics()["sstables"] == 1 and t.size_bytes() > 0 and before > 0
    t.close()


def test_drop_removes_the_directory(d):
    t = make(d)
    t.insert(b"a", rid(1))
    t.flush_memtable()
    t.drop()
    assert not os.path.exists(d)


def test_bad_arguments(d):
    with pytest.raises(IndexOperationError):
        make(d, compaction_threshold=1)
    t = make(d)
    with pytest.raises(IndexOperationError):
        t.insert(b"k", b"short")
    t.close()


def test_manifest_publication_retries_transient_windows_sharing_error(d, monkeypatch):
    t = make(d)
    t.insert(b"a", rid(1))
    replace = os.replace
    attempts = 0

    def transient(source, target):
        nonlocal attempts
        if os.path.basename(target) == "MANIFEST":
            attempts += 1
            if attempts == 1:
                error = PermissionError("file temporarily busy")
                error.winerror = 32
                raise error
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", transient)
        t.flush_memtable()
    assert attempts == 2
    t.close()
    reopened = make(d)
    assert list(reopened.range()) == [(b"a", rid(1))]
    reopened.close()


def test_failed_manifest_publication_leaves_flush_and_compaction_retryable(d, monkeypatch):
    t = make(d)
    t.insert(b"a", rid(1))

    def fail():
        raise OSError("manifest publication failed")

    with monkeypatch.context() as patch:
        patch.setattr(t, "_write_manifest", fail)
        with pytest.raises(OSError):
            t.flush_memtable()
    assert len(t._ssts) == 0 and len(t._mem) == 1
    assert t.search(b"a") == [rid(1)]
    t.flush_memtable()
    t.insert(b"b", rid(2))
    t.flush_memtable()
    prior = list(t._ssts)
    with monkeypatch.context() as patch:
        patch.setattr(t, "_write_manifest", fail)
        with pytest.raises(OSError):
            t.compact_all()
    assert t._ssts == prior
    assert list(t.range()) == [(b"a", rid(1)), (b"b", rid(2))]
    t.compact_all()
    assert len(t._ssts) == 1
    t.close()
    reopened = make(d)
    assert list(reopened.range()) == [(b"a", rid(1)), (b"b", rid(2))]
    reopened.close()
