import pytest

from coredb.buffer import BufferPool
from coredb.config import Config
from coredb.errors import ConfigError
from coredb.recovery.wal import WAL
from coredb.storage import DiskManager
from coredb.storage.page import PageType
from coredb.storage.layouts.slotted_page import LoggedSlottedPage


def test_wal_round_trip_and_lsn_order(dbfile):
    wal_path = dbfile + ".wal"
    wal = WAL(wal_path)
    begin = wal.append({"type": "BEGIN", "txn_id": 7})
    insert = wal.append({
        "type": "INSERT",
        "txn_id": 7,
        "prev_lsn": begin,
        "page_id": 3,
        "slot": 2,
        "before": b"",
        "after": b"row",
    })
    wal.flush()
    assert (begin, insert) == (1, 2)
    assert wal.read(insert).after == b"row"
    assert [r.lsn for r in wal.iterate()] == [1, 2]
    wal.close()

    wal = WAL(wal_path)
    assert wal.append({"type": "COMMIT", "txn_id": 7, "prev_lsn": insert}) == 3
    wal.close()


def test_wal_truncates_torn_tail(dbfile):
    wal_path = dbfile + ".wal"
    wal = WAL(wal_path)
    wal.append({"type": "BEGIN", "txn_id": 1})
    wal.append({"type": "COMMIT", "txn_id": 1})
    wal.flush()
    wal.close()

    with open(wal_path, "ab") as f:
        f.write(b"\x10\x00")
    wal = WAL(wal_path)
    assert [r.type for r in wal.iterate()] == ["BEGIN", "COMMIT"]
    assert wal.append({"type": "END", "txn_id": 1}) == 3
    wal.close()


def test_wal_truncates_bad_checksum_tail(dbfile):
    wal_path = dbfile + ".wal"
    wal = WAL(wal_path)
    wal.append({"type": "BEGIN", "txn_id": 1})
    wal.flush()
    wal.close()

    raw = bytearray(open(wal_path, "rb").read())
    raw[8] ^= 1
    open(wal_path, "wb").write(raw)
    wal = WAL(wal_path)
    assert list(wal.iterate()) == []
    wal.close()


def test_logged_slotted_page_keeps_lsn_when_slots_change():
    page = LoggedSlottedPage.init(bytearray(4096))
    page.page_lsn = 42
    slot = page.insert(b"row")
    assert page.page_lsn == 42
    assert page.get(slot) == b"row"
    assert page.update(slot, b"new")
    assert page.page_lsn == 42
    assert page.get(slot) == b"new"
    assert page.data[0] == PageType.NSM_VERSIONED


def test_transactions_are_opt_in():
    assert Config().transactions is False
    with pytest.raises(ConfigError):
        Config(transactions="yes").validate()


def test_log_flushed_before_dirty_versioned_page_eviction(dbfile):
    wal_path = dbfile + ".wal"
    wal = WAL(wal_path)
    lsn = wal.append({"type": "INSERT", "txn_id": 1, "page_id": 1, "slot": 0})
    disk = DiskManager(dbfile)
    pool = BufferPool(disk, 1, wal=wal)

    first = pool.new_page()
    LoggedSlottedPage.init(first.data).page_lsn = lsn
    pid = first.page_id
    pool.unpin_page(pid, True, lsn=lsn)

    original_write = disk.write_page

    def checked_write(page_id, data):
        assert wal.flushed_lsn >= lsn
        original_write(page_id, data)

    disk.write_page = checked_write
    pool.new_page()
    assert pool._frames[0].rec_lsn == 0
    pool.close()
    disk.close()
    wal.close()
