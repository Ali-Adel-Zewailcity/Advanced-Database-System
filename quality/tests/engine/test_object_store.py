"""Object store: overflow-page chains, references, reference counts, corruption, garbage collection,
and the encrypted / locked modes."""
import struct
import zlib

import pytest

from coredb.buffer import BufferPool
from coredb.errors import (DecryptionError, ObjectCorruptError, ObjectNotFoundError, ObjectStoreError)
from coredb.objects.store import (DATA_SIZE, FLAG_ENCRYPTED, HEAD_SIZE, ObjectStore, format_ref, parse_ref)
from coredb.security import AuthenticatedStreamHook, CallbackEncryptionHook, NoEncryption
from coredb.storage import DiskManager

KEY = bytes(range(32))


def blob(n, seed=1):
    return bytes((i * 31 + seed) % 251 for i in range(n))


@pytest.fixture(params=[256, 4096], ids=["page256", "page4096"])
def env(request, tmp_path):
    disk = DiskManager(str(tmp_path / "o.db"), request.param)
    pool = BufferPool(disk, 8, "lru")
    yield disk, pool
    disk.close()


@pytest.fixture
def store(env):
    return ObjectStore(env[1])


def sizes(ps):
    head, cont = ps - HEAD_SIZE, ps - DATA_SIZE
    return [0, 1, head - 1, head, head + 1, head + cont, head + cont + 1, 5 * cont + 7, 100_000]


def test_round_trip_around_every_page_boundary(env):
    disk, pool = env
    st = ObjectStore(pool)
    for n in sizes(pool.page_size):
        data = blob(n, n)
        ref = st.put(data)
        assert st.get(ref) == data and st.size(ref) == n
        st.delete(ref)
    assert st.refs() == []


def test_the_object_lives_in_pages_of_the_database_file(env):
    disk, pool = env
    st = ObjectStore(pool)
    base = disk.page_count
    n = 10 * (pool.page_size - DATA_SIZE)
    ref = st.put(blob(n))
    u = st.usage()
    assert u["objects"] == 1 and u["plain_bytes"] == n and u["pages"] == disk.page_count - base
    assert u["pages"] >= 11 and u["page_bytes"] == u["pages"] * pool.page_size
    assert disk.directory.is_allocated(parse_ref(ref)[0])


def test_freed_pages_are_reused(env):
    disk, pool = env
    st = ObjectStore(pool)
    base = disk.page_count
    refs = [st.put(blob(3000, i)) for i in range(5)]
    full = disk.page_count
    assert full > base
    for r in refs:
        st.delete(r)
    assert disk.page_count == base
    for i in range(5):
        st.put(blob(3000, i))
    assert disk.page_count == full                                  # no growth: the freed pages came back
    assert disk.file_size() > 0


def test_reference_strings():
    assert format_ref(12, 0xA1B2) == "obj://12-0000a1b2"
    assert parse_ref("obj://12-0000a1b2") == (12, 0xA1B2)
    for bad in ["", "obj://", "obj://1-xyz", "obj://1-ABCDEF01", "obj://-00000000", "../../etc/passwd",
                "obj://1-0000000", "obj://1-000000000", "OBJ://1-00000000", "obj://99999999999-00000000",
                "obj://4294967295-00000000", " obj://1-00000000", "obj://1-00000000\n"]:
        with pytest.raises(ObjectStoreError):
            parse_ref(bad)
    for bad in (None, 5, b"obj://1-00000000"):
        with pytest.raises(ObjectStoreError):
            parse_ref(bad)                                          # type: ignore[arg-type]


def test_unknown_references_are_not_found(env):
    disk, pool = env
    st = ObjectStore(pool)
    ref = st.put(b"x" * 10)
    page, tag = parse_ref(ref)
    for bad in (format_ref(page, tag ^ 1), format_ref(page + 1000, tag), format_ref(0, 0)):
        with pytest.raises(ObjectNotFoundError):
            st.get(bad)
        assert st.exists(bad) is False
    assert st.exists(ref) and st.exists("garbage") is False
    st.check(ref)
    with pytest.raises(ObjectStoreError):
        st.check("garbage")


def test_a_stale_reference_does_not_reach_the_object_that_reused_its_pages(env):
    disk, pool = env
    st = ObjectStore(pool)
    old = st.put(b"first object")
    st.delete(old)
    new = st.put(b"second object")
    assert parse_ref(old)[0] == parse_ref(new)[0]                   # the head page was reused ...
    with pytest.raises(ObjectNotFoundError):                        # ... but the old reference is dead
        st.get(old)
    assert st.get(new) == b"second object"


def test_reference_counting_frees_the_object_with_its_last_reference(env):
    disk, pool = env
    st = ObjectStore(pool)
    base = disk.page_count
    ref = st.put(blob(2000))
    assert st.refcount(ref) == 0
    assert st.add_reference(ref) == 1 and st.add_reference(ref) == 2
    assert st.release_reference(ref) == 1 and st.exists(ref)
    assert st.release_reference(ref) == 0 and not st.exists(ref)
    assert disk.page_count == base
    keep = st.put(b"keep")
    st.add_reference(keep)
    assert st.release_reference(keep, free_when_unreferenced=False) == 0
    assert st.get(keep) == b"keep"                                   # taken back without freeing
    with pytest.raises(ObjectNotFoundError):
        st.add_reference(format_ref(5000, 1))


def test_unreferenced_objects_are_found_and_collected(env):
    disk, pool = env
    st = ObjectStore(pool)
    a, b, c = st.put(b"a" * 500), st.put(b"b" * 500), st.put(b"c" * 5000)
    st.add_reference(b)
    assert sorted(st.unreferenced()) == sorted([a, c]) and sorted(st.refs()) == sorted([a, b, c])
    assert st.collect_unreferenced() == 2
    assert st.refs() == [b] and st.get(b) == b"b" * 500


def test_recount_sets_counts_and_frees_unreferenced(env):
    disk, pool = env
    st = ObjectStore(pool)
    a, b, c = st.put(b"a"), st.put(b"b"), st.put(b"c")
    st.add_reference(a)                                              # a: 1 but 2 rows hold it
    for _ in range(4):
        st.add_reference(b)                                          # b: 4 but one row holds it
    res = st.recount({a: 2, b: 1})
    assert res == {"freed": 1, "corrected": 2}
    assert st.refcount(a) == 2 and st.refcount(b) == 1 and not st.exists(c)


def test_a_damaged_object_is_reported(env):
    disk, pool = env
    st = ObjectStore(pool)
    n = 4 * pool.page_size
    ref = st.put(blob(n))
    head = parse_ref(ref)[0]
    with pool.pin(head, write=True) as f:                            # head: flip a byte of the first chunk
        f.data[HEAD_SIZE] ^= 0xFF
    with pytest.raises(ObjectCorruptError):
        st.get(ref)
    ref2 = st.put(blob(n, 2))
    with pool.pin(parse_ref(ref2)[0]) as f:
        second = struct.unpack_from("<I", f.data, 8)[0]              # next-page field of the head
    with pool.pin(second, write=True) as f:                          # a data page: flip a byte
        f.data[DATA_SIZE + 3] ^= 0x01
    with pytest.raises(ObjectCorruptError):
        st.get(ref2)


def test_a_broken_page_chain_is_reported(env):
    disk, pool = env
    st = ObjectStore(pool)
    n = 4 * pool.page_size
    ref = st.put(blob(n))
    head = parse_ref(ref)[0]
    with pool.pin(head, write=True) as f:                            # chain cut short
        struct.pack_into("<I", f.data, 8, 0xFFFFFFFF)
    with pytest.raises(ObjectCorruptError):
        st.get(ref)
    ref2 = st.put(blob(n, 2))
    pages = st._pages_of(st._read_head(ref2))
    with pool.pin(pages[-1], write=True) as f:                       # chain loops back to the head
        struct.pack_into("<I", f.data, 4, pages[0])
    with pytest.raises(ObjectCorruptError):
        st.get(ref2)
    with pytest.raises(ObjectCorruptError):
        st.delete(ref2)                                              # and never loops forever


def test_a_failed_put_leaves_no_pages_behind(env):
    disk, pool = env
    def boom(data, ctx):
        raise RuntimeError("cipher failure")
    st = ObjectStore(pool, CallbackEncryptionHook(boom, lambda b, c: b, key_check=b"k"))
    base = disk.page_count
    with pytest.raises(RuntimeError):
        st.put(b"x" * 10_000)
    assert disk.page_count == base and st.refs() == []


def test_the_store_survives_close_and_reopen(tmp_path):
    path = str(tmp_path / "r.db")
    disk = DiskManager(path, 4096)
    pool = BufferPool(disk, 8, "lru")
    st = ObjectStore(pool)
    data = {st.put(blob(n, n)): blob(n, n) for n in (0, 100, 5000, 70_000)}
    for r in list(data)[:2]:
        st.add_reference(r)
    pool.close()
    disk.close()
    disk = DiskManager(path, 4096)
    pool = BufferPool(disk, 8, "lru")
    st2 = ObjectStore(pool, state=st.state())
    assert sorted(st2.refs()) == sorted(data)
    assert all(st2.get(r) == d for r, d in data.items())
    assert [st2.refcount(r) for r in data] == [1, 1, 0, 0]
    disk.close()


def test_counters(env):
    st = ObjectStore(env[1])
    r = st.put(b"12345")
    st.get(r)
    st.get(r)
    st.delete(r)
    assert st.counters == {"puts": 1, "gets": 2, "deletes": 1, "bytes_put": 5, "bytes_got": 10}


# ---- encryption ------------------------------------------------------------------------------------
def encrypted(pool):
    return ObjectStore(pool, AuthenticatedStreamHook(KEY))


def forge(st, ref, new_stored):
    """Replace an object's stored bytes (same length) and fix the checksum, as an attacker with write
    access to the file could."""
    head = st._read_head(ref)
    assert len(new_stored) == head.stored_len
    pages = st._pages_of(head)
    first = new_stored[:head.chunk_len]
    rest = new_stored[head.chunk_len:]
    with st.pool.pin(head.page, write=True) as f:
        f.data[HEAD_SIZE:HEAD_SIZE + len(first)] = first
        struct.pack_into("<I", f.data, 40, zlib.crc32(new_stored))
    for i, pid in enumerate(pages[1:]):
        chunk = rest[i * st.data_cap:(i + 1) * st.data_cap]
        with st.pool.pin(pid, write=True) as f:
            f.data[DATA_SIZE:DATA_SIZE + len(chunk)] = chunk


def stored_bytes(st, ref):
    head = st._read_head(ref)
    with st.pool.pin(head.page) as f:
        parts = [bytes(f.data[HEAD_SIZE:HEAD_SIZE + head.chunk_len])]
    for pid in st._pages_of(head)[1:]:
        with st.pool.pin(pid) as f:
            n = struct.unpack_from("<I", f.data, 8)[0]
            parts.append(bytes(f.data[DATA_SIZE:DATA_SIZE + n]))
    return b"".join(parts)


def test_encrypted_round_trip_and_nothing_readable_on_disk(env):
    disk, pool = env
    st = encrypted(pool)
    assert st.encrypted and not st.locked
    secret = b"TOP-SECRET-PRODUCT-IMAGE" * 400
    ref = st.put(secret)
    assert st.get(ref) == secret and st.size(ref) == len(secret)
    pool.checkpoint()
    with open(disk.path, "rb") as f:
        assert b"TOP-SECRET" not in f.read()
    assert st._read_head(ref).flags & FLAG_ENCRYPTED


def test_a_changed_encrypted_object_is_detected_even_with_a_valid_checksum(env):
    disk, pool = env
    st = encrypted(pool)
    ref = st.put(blob(3000))
    raw = bytearray(stored_bytes(st, ref))
    raw[100] ^= 0x01
    forge(st, ref, bytes(raw))
    with pytest.raises(DecryptionError):
        st.get(ref)


def test_an_encrypted_blob_cannot_be_moved_to_another_object(env):
    disk, pool = env
    st = encrypted(pool)
    a, b = st.put(blob(3000, 1)), st.put(blob(3000, 2))
    assert st.get(b) == blob(3000, 2)
    forge(st, b, stored_bytes(st, a))                                # same size, valid checksum, other object
    with pytest.raises(DecryptionError):
        st.get(b)
    assert st.get(a) == blob(3000, 1)


def test_wrong_key_is_noticed_when_the_store_is_opened(env):
    disk, pool = env
    st = encrypted(pool)
    ref = st.put(b"data")
    with pytest.raises(DecryptionError):
        ObjectStore(pool, AuthenticatedStreamHook(bytes(reversed(KEY))), st.state())
    assert ObjectStore(pool, AuthenticatedStreamHook(KEY), st.state()).get(ref) == b"data"


def test_a_store_opened_without_its_key_is_locked_but_manageable(env):
    disk, pool = env
    st = encrypted(pool)
    keep, drop = st.put(b"keep" * 500), st.put(b"drop" * 500)
    locked = ObjectStore(pool, None, st.state())
    assert locked.locked
    with pytest.raises(ObjectStoreError):
        locked.get(keep)
    with pytest.raises(ObjectStoreError):
        locked.put(b"x")
    assert sorted(locked.refs()) == sorted([keep, drop]) and locked.size(keep) == 2000
    locked.add_reference(keep)
    assert locked.refcount(keep) == 1
    locked.delete(drop)                                              # metadata operations need no key
    assert locked.collect_unreferenced() == 0 and locked.refs() == [keep]
    assert ObjectStore(pool, AuthenticatedStreamHook(KEY), st.state()).get(keep) == b"keep" * 500


def test_mode_mismatches_are_rejected(env):
    disk, pool = env
    plain = ObjectStore(pool)
    enc = encrypted(pool)
    p, e = plain.put(b"plain"), enc.put(b"secret")
    with pytest.raises(ObjectStoreError):
        enc.get(p)                       # a plaintext object in an encrypted store: could be a forgery
    with pytest.raises(ObjectStoreError):
        plain.get(e)
    with pytest.raises(ObjectStoreError):
        ObjectStore(pool, AuthenticatedStreamHook(KEY), plain.state())      # cannot add a key to a plain store
    assert ObjectStore(pool, NoEncryption()).encrypted is False
    assert plain.state() == {"encrypted": False, "key_check": None}
    assert enc.state()["encrypted"] is True and len(enc.state()["key_check"]) == 32
