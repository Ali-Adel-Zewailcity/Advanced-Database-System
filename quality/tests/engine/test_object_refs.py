"""Database + object store: object columns keep reference counts right through insert / update /
delete / drop, survive a restart, are repaired after an unclean shutdown, and work with encryption."""
import pytest

from coredb import Column, Config, Database
from coredb.errors import (DecryptionError, DuplicateKeyError, ObjectNotFoundError, ObjectStoreError,
                           SchemaError)
from coredb.objects.store import format_ref, parse_ref
from coredb.security import AuthenticatedStreamHook

KEY = bytes(range(32))
PRODUCTS = [Column("id", "INTEGER", nullable=False), Column("name", "VARCHAR", max_length=50),
            Column("image_url", "VARCHAR", max_length=500)]


def img(n, seed=0):
    return bytes((i * 13 + seed) % 256 for i in range(n))


@pytest.fixture
def cfg():
    return Config(buffer_frames=32)


@pytest.fixture
def db(dbfile, cfg):
    d = Database(dbfile, cfg)
    yield d
    d.close()


def crash(db):
    db.disk._f.close()


def products(db, layout="nsm", **kw):
    return db.create_table("products", PRODUCTS, layout=layout, object_columns=["image_url"], **kw)


def test_a_product_image_is_stored_and_released_with_its_row(db):
    t = products(db)
    base = db.disk.page_count
    ref = db.objects.put(img(20_000))
    rid = t.insert((1, "lamp", ref))
    assert db.objects.refcount(ref) == 1
    assert db.objects.get(t.get(rid)[2]) == img(20_000)
    t.delete(rid)
    assert not db.objects.exists(ref) and db.objects.refs() == []
    assert db.disk.page_count <= base + 1                 # the pages came back (the store itself needs none)


def test_an_image_can_be_shared_by_several_rows(db):
    t = products(db)
    ref = db.objects.put(b"shared image")
    r1, r2, r3 = (t.insert((i, "p", ref)) for i in (1, 2, 3))
    assert db.objects.refcount(ref) == 3
    t.delete(r1)
    t.delete(r2)
    assert db.objects.get(ref) == b"shared image"
    t.delete(r3)
    assert not db.objects.exists(ref)


def test_replacing_or_clearing_the_reference_releases_the_old_object(db):
    t = products(db)
    a, b = db.objects.put(b"A" * 3000), db.objects.put(b"B" * 3000)
    rid = t.insert((1, "p", a))
    rid = t.update(rid, (1, "p", b))
    assert not db.objects.exists(a) and db.objects.refcount(b) == 1
    rid = t.update(rid, (1, "renamed", b))                  # same reference again: nothing changes
    assert db.objects.refcount(b) == 1 and db.objects.get(b) == b"B" * 3000
    rid = t.update(rid, (1, "renamed", None))
    assert not db.objects.exists(b) and t.get(rid) == (1, "renamed", None)
    assert db.objects.refs() == []


def test_bad_references_are_rejected_before_anything_is_written(db):
    t = products(db)
    ok = db.objects.put(b"fine")
    t.insert((1, "p", ok))
    n = t.count()
    for bad, exc in [("not a reference", ObjectStoreError), ("obj://1-00000000\n", ObjectStoreError),
                     (format_ref(4000, 7), ObjectNotFoundError), (format_ref(parse_ref(ok)[0], 1), ObjectNotFoundError)]:
        with pytest.raises(exc):
            t.insert((2, "p", bad))
        with pytest.raises(exc):
            t.update(next(r for r, _ in t.scan()), (1, "p", bad))
    with pytest.raises(SchemaError):
        t.insert((3, "p", 12345))
    assert t.count() == n and db.objects.refcount(ok) == 1
    t.insert((4, "no image", None))                         # NULL is fine


def test_a_failed_row_write_keeps_the_stored_object_for_a_retry(db):
    t = products(db)
    db.create_index("products", "id", unique=True)
    t.insert((1, "first", None))
    ref = db.objects.put(b"image")
    with pytest.raises(DuplicateKeyError):
        t.insert((1, "duplicate id", ref))
    assert db.objects.exists(ref) and db.objects.refcount(ref) == 0 and t.count() == 1
    rid = t.insert((2, "retry", ref))                       # the object is still there
    assert db.objects.refcount(ref) == 1
    other = db.objects.put(b"other")
    with pytest.raises(DuplicateKeyError):
        t.update(rid, (1, "collides", other))
    assert db.objects.refcount(ref) == 1 and db.objects.refcount(other) == 0 and t.get(rid)[2] == ref


def test_insert_many_and_update_column(db):
    t = products(db, layout="dsm")
    refs = [db.objects.put(img(100, i)) for i in range(3)]
    rids = t.insert_many([(i, "p", refs[i]) for i in range(3)])
    assert [db.objects.refcount(r) for r in refs] == [1, 1, 1]
    t.insert_many([(10, "plain", None), (11, "plain", None)])                       # no refs: bulk path
    extra = db.objects.put(b"extra")
    t.update_column(rids[0], "image_url", extra)
    assert not db.objects.exists(refs[0]) and db.objects.refcount(extra) == 1
    t.update_column(rids[1], "name", "other column")                                 # untouched reference
    assert db.objects.refcount(refs[1]) == 1
    with pytest.raises(ObjectNotFoundError):
        t.update_column(rids[1], "image_url", format_ref(999, 1))
    assert db.objects.refcount(refs[1]) == 1 and t.get(rids[1])[2] == refs[1]
    t.update_column(rids[2], "image_url", None)
    assert not db.objects.exists(refs[2])


def test_dropping_a_table_releases_its_objects(db):
    base = db.disk.page_count
    t = products(db)
    keep = db.objects.put(b"unrelated")
    db.objects.add_reference(keep)
    for i in range(5):
        t.insert((i, "p", db.objects.put(img(5000, i))))
    shared = db.objects.put(b"s")
    t.insert((9, "p", shared))
    db.drop_table("products")
    assert db.objects.refs() == [keep]
    db.objects.release_reference(keep)
    assert db.disk.page_count <= base + 1


def test_object_columns_work_with_indexes_on_the_same_table(db):
    t = products(db)
    n = db.create_index("products", "image_url")
    m = db.create_index("products", "name", kind="lsm")
    refs = [db.objects.put(img(300, i)) for i in range(4)]
    rids = [t.insert((i, f"item{i % 2}", refs[i])) for i in range(4)]
    assert t.index_scan(n, equals=[refs[2]]) == [rids[2]]
    assert sorted(t.index_scan(m, equals=["item1"])) == sorted([rids[1], rids[3]])
    t.delete(rids[2])
    assert t.index_scan(n, equals=[refs[2]]) == [] and not db.objects.exists(refs[2])
    new_rid = t.update(rids[0], (0, "item0", refs[1]))
    assert t.index_scan(n, equals=[refs[1]]) == sorted([rids[1], new_rid]) and db.objects.refcount(refs[1]) == 2


def test_table_definition_errors(db):
    with pytest.raises(SchemaError):
        db.create_table("a", PRODUCTS, object_columns=["id"])             # INTEGER cannot hold a reference
    with pytest.raises(SchemaError):
        db.create_table("b", PRODUCTS, object_columns=["nope"])
    with pytest.raises(SchemaError):
        db.create_table("c", PRODUCTS, object_columns=["image_url", "image_url"])
    assert db.tables() == []
    db.create_table("plain", PRODUCTS)
    assert db.object_columns("plain") == []
    db.create_table("text", [Column("id", "INTEGER"), Column("doc", "TEXT")], object_columns=["doc"])
    assert db.object_columns("text") == ["doc"]


def test_objects_and_counts_survive_a_restart(dbfile, cfg):
    data = {i: img(1000 * (i + 1), i) for i in range(4)}
    with Database(dbfile, cfg) as db:
        t = products(db)
        for i, d in data.items():
            t.insert((i, f"p{i}", db.objects.put(d)))
    with Database(dbfile, cfg) as db:
        t = db.table("products")
        assert db.objects.state()["encrypted"] is False
        for _, row in t.scan():
            assert db.objects.get(row[2]) == data[row[0]] and db.objects.refcount(row[2]) == 1
        rid = next(r for r, row in t.scan() if row[0] == 2)
        t.delete(rid)
        assert len(db.objects.refs()) == 3


def test_creating_a_store_does_not_happen_unless_it_is_used(dbfile, cfg):
    with Database(dbfile, cfg) as db:
        t = products(db)
        t.insert((1, "no image", None))
        assert db.stats()["objects"] is None and "objects" not in db._meta
    with Database(dbfile, cfg) as db:
        assert db.table("products").count() == 1


def test_unclean_shutdown_repairs_reference_counts_and_reclaims_leaked_objects(dbfile, cfg):
    db = Database(dbfile, cfg)
    t = products(db)
    ref_ok = db.objects.put(b"ok" * 1000)
    ref_high = db.objects.put(b"high" * 1000)
    ref_low = db.objects.put(b"low" * 1000)
    ref_a = db.objects.put(b"shared")
    t.insert((1, "ok", ref_ok))
    t.insert((2, "high", ref_high))
    t.insert((3, "low", ref_low))
    t.insert((4, "s1", ref_a))
    t.insert((5, "s2", ref_a))
    leaked = db.objects.put(b"nobody refers to me" * 500)             # put, then the program stopped
    st = db.objects
    st._set_refcount(st._read_head(ref_high), 7)                      # too high: a row was removed, release lost
    st._set_refcount(st._read_head(ref_low), 0)                       # too low: dangerous if it were trusted
    st._set_refcount(st._read_head(ref_a), 1)
    db.checkpoint()                                                   # table headers (row counts) reach the disk
    crash(db)

    db2 = Database(dbfile, cfg)
    s2 = db2.objects
    assert [s2.refcount(r) for r in (ref_ok, ref_high, ref_low, ref_a)] == [1, 1, 1, 2]
    assert not s2.exists(leaked)
    assert db2.table("products").count() == 5
    assert s2.get(ref_low) == b"low" * 1000                           # the object a row still uses was kept
    db2.close()
    db3 = Database(dbfile, cfg)                                        # a clean close: nothing is recounted
    st3 = db3.objects
    st3._set_refcount(st3._read_head(ref_ok), 5)
    db3.close()
    db4 = Database(dbfile, cfg)
    assert db4.objects.refcount(ref_ok) == 5
    db4.close()


def test_recount_objects_can_be_called_at_any_time(db):
    t = products(db)
    ref = db.objects.put(b"x")
    t.insert((1, "p", ref))
    db.objects._set_refcount(db.objects._read_head(ref), 9)
    orphan = db.objects.put(b"orphan")
    assert db.recount_objects() == {"freed": 1, "corrected": 1}
    assert db.objects.refcount(ref) == 1 and not db.objects.exists(orphan)


# ---- encryption --------------------------------------------------------------------------------------
def test_encrypted_database_round_trip_and_nothing_readable_in_the_file(dbfile, cfg):
    secret = b"CONFIDENTIAL-PRODUCT-PHOTO" * 600
    with Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY)) as db:
        t = products(db)
        ref = db.objects.put(secret)
        t.insert((1, "lamp", ref))
        assert db.objects.get(ref) == secret and db.objects.encrypted
    with open(dbfile, "rb") as f:
        assert b"CONFIDENTIAL" not in f.read()
    with Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY)) as db:
        assert db.objects.get(db.table("products").get(next(r for r, _ in db.table("products").scan()))[2]) == secret


def test_without_the_key_tables_work_and_objects_can_be_managed_but_not_read(dbfile, cfg):
    with Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY)) as db:
        t = products(db)
        a, b = db.objects.put(b"a" * 900), db.objects.put(b"b" * 900)
        t.insert((1, "a", a))
        rb = t.insert((2, "b", b))
    with Database(dbfile, cfg) as db:                                # no key supplied
        t = db.table("products")
        assert db.objects.locked and t.count() == 2
        with pytest.raises(ObjectStoreError):
            db.objects.get(a)
        with pytest.raises(ObjectStoreError):
            db.objects.put(b"new")
        t.delete(rb)                                                 # releases b without reading it
        assert not db.objects.exists(b) and db.objects.exists(a)
        t.insert((3, "again", a))                                    # another reference to a stored object
        assert db.objects.refcount(a) == 2
    with Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY)) as db:
        assert db.objects.get(a) == b"a" * 900


def test_wrong_key_is_reported_when_the_object_store_is_used(dbfile, cfg):
    with Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY)) as db:
        t = products(db)
        t.insert((1, "a", db.objects.put(b"data")))
        db.create_table("other", [Column("id", "INTEGER")]).insert((1,))
    db = Database(dbfile, cfg, encryption=AuthenticatedStreamHook(bytes(reversed(KEY))))
    assert db.table("other").count() == 1                            # relational data does not need the key
    with pytest.raises(DecryptionError):
        db.objects
    with pytest.raises(DecryptionError):
        db.table("products").insert((2, "b", "obj://1-00000000"))
    db.close()


def test_a_key_cannot_be_added_to_a_store_that_was_created_without_one(dbfile, cfg):
    with Database(dbfile, cfg) as db:
        products(db)
        db.objects.put(b"plain")
    db = Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY))
    with pytest.raises(ObjectStoreError):
        db.objects
    db.close()


# ---- the retail use case ---------------------------------------------------------------------------------------
def test_retail_product_images_end_to_end(dbfile, cfg):
    with Database(dbfile, cfg, encryption=AuthenticatedStreamHook(KEY)) as db:
        products_t = products(db)
        db.create_index("products", "id", unique=True)
        base_pages = db.disk.page_count
        photos = {i: img(3000 + 700 * i, i) for i in range(1, 21)}
        for i, photo in photos.items():
            products_t.insert((i, f"product {i}", db.objects.put(photo)))
        grown = db.disk.page_count
        assert grown > base_pages + 20
        rid = products_t.index_scan("idx_products_id", equals=[7])[0]
        assert db.objects.get(products_t.get(rid)[2]) == photos[7]          # lookup by id, then fetch the image
        new_photo = img(9000, 99)
        rid = products_t.update(rid, (7, "product 7", db.objects.put(new_photo)))
        assert db.objects.get(products_t.get(rid)[2]) == new_photo and len(db.objects.refs()) == 20
        for i in range(1, 21):
            products_t.delete(products_t.index_scan("idx_products_id", equals=[i])[0])
        assert db.objects.refs() == [] and db.disk.page_count < grown - 20
        assert db.stats()["objects"]["puts"] == 21


def test_objects_store_survives_checkpoint_and_buffer_pressure(dbfile):
    cfg = Config(buffer_frames=4)                                      # far fewer frames than the pages in use
    with Database(dbfile, cfg) as db:
        t = products(db)
        data = [img(12_000, i) for i in range(6)]
        for i, d in enumerate(data):
            t.insert((i, "p", db.objects.put(d)))
        db.checkpoint()
        assert [db.objects.get(row[2]) for _, row in t.scan()] == data
        assert db.objects.usage()["objects"] == 6


def test_index_insert_failure_rolls_back_row_and_object_reference(db, monkeypatch):
    t = products(db)
    db.create_index("products", "image_url", kind="btree")
    ref = db.objects.put(b"insert failure image")
    managed = db.indexes.for_table("products")[0]
    original_insert = managed.index.insert
    calls = 0

    def fail_once(key, rid):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("injected index write failure")
        return original_insert(key, rid)

    monkeypatch.setattr(managed.index, "insert", fail_once)
    with pytest.raises(OSError, match="injected index write failure"):
        t.insert((1, "insert failure", ref))

    assert t.count() == 0
    assert db.objects.refcount(ref) == 0
    assert db.objects.get(ref) == b"insert failure image"
    assert t.index_scan("idx_products_image_url", equals=[ref]) == []


def test_index_update_failure_rebuilds_indexes_and_commits_object_references(db, monkeypatch):
    t = products(db)
    db.create_index("products", "image_url", kind="btree")
    old_ref = db.objects.put(b"old image")
    new_ref = db.objects.put(b"new image")
    rid = t.insert((1, "before", old_ref))
    managed = db.indexes.for_table("products")[0]
    original_insert = managed.index.insert
    calls = 0

    def fail_once(key, record_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("injected index write failure")
        return original_insert(key, record_id)

    monkeypatch.setattr(managed.index, "insert", fail_once)
    new_rid = t.update(rid, (1, "after", new_ref))

    rows = list(t.scan())
    assert len(rows) == 1 and rows[0] == (new_rid, (1, "after", new_ref))
    assert not db.objects.exists(old_ref)
    assert db.objects.refcount(new_ref) == 1
    assert t.index_scan("idx_products_image_url", equals=[old_ref]) == []
    assert t.index_scan("idx_products_image_url", equals=[new_ref]) == [new_rid]


def test_index_delete_failure_keeps_row_and_object_reference(db, monkeypatch):
    t = products(db)
    db.create_index("products", "image_url", kind="btree")
    ref = db.objects.put(b"delete failure image")
    rid = t.insert((1, "keep me", ref))
    managed = db.indexes.for_table("products")[0]
    original_delete = managed.index.delete
    calls = 0

    def fail_once(key, record_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("injected index delete failure")
        return original_delete(key, record_id)

    monkeypatch.setattr(managed.index, "delete", fail_once)
    with pytest.raises(OSError, match="injected index delete failure"):
        t.delete(rid)

    rows = list(t.scan())
    assert len(rows) == 1 and rows[0][1] == (1, "keep me", ref)
    assert db.objects.refcount(ref) == 1
    assert t.index_scan("idx_products_image_url", equals=[ref]) == [rows[0][0]]


def test_index_update_column_failure_rebuilds_and_keeps_object_refs(db, monkeypatch):
    t = products(db, layout="dsm")
    db.create_index("products", "image_url", kind="btree")
    old_ref = db.objects.put(b"old column image")
    new_ref = db.objects.put(b"new column image")
    rid = t.insert((1, "column", old_ref))
    managed = db.indexes.for_table("products")[0]
    original_insert = managed.index.insert
    calls = 0

    def fail_once(key, record_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("injected index write failure")
        return original_insert(key, record_id)

    monkeypatch.setattr(managed.index, "insert", fail_once)
    t.update_column(rid, "image_url", new_ref)

    assert t.get(rid)[2] == new_ref
    assert not db.objects.exists(old_ref) and db.objects.refcount(new_ref) == 1
    assert t.index_scan("idx_products_image_url", equals=[old_ref]) == []
    assert t.index_scan("idx_products_image_url", equals=[new_ref]) == [rid]


def test_unrecoverable_index_update_keeps_references_until_recount(db, monkeypatch):
    from coredb.errors import MutationRecoveryError

    t = products(db)
    db.create_index("products", "image_url", kind="btree")
    old_ref = db.objects.put(b"old object")
    new_ref = db.objects.put(b"new object")
    rid = t.insert((1, "before", old_ref))
    managed = db.indexes.for_table("products")[0]

    def fail_index_write(key, record_id):
        raise OSError("injected index write failure")

    def fail_rebuild(*args, **kwargs):
        raise OSError("injected index rebuild failure")

    monkeypatch.setattr(managed.index, "insert", fail_index_write)
    monkeypatch.setattr(db.indexes, "rebuild", fail_rebuild)

    with pytest.raises(MutationRecoveryError):
        t.update(rid, (1, "after", new_ref))

    # The row mutation definitely committed before index maintenance failed. The
    # wrapper retains the new reference and releases the old one, even though the
    # index itself still needs recovery.
    assert t.get(rid)[2] == new_ref
    assert not db.objects.exists(old_ref)
    assert db.objects.refcount(new_ref) == 1
