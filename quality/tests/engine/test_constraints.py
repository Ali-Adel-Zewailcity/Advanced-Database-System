import pytest

from coredb import Column, ConstraintError, Database, ForeignKey


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
def test_persistent_keys_and_ddl(dbfile, layout):
    with Database(dbfile) as db:
        db.execute(f"CREATE TABLE parent (id INTEGER, code INTEGER, PRIMARY KEY (id, code)) LAYOUT {layout}")
        db.execute(f"CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER, parent_code INTEGER, "
                   f"FOREIGN KEY (parent_id, parent_code) REFERENCES parent (id, code)) LAYOUT {layout}")
        parent, child = db.table("parent"), db.table("child")
        rid = parent.insert((1, 2))
        child.insert((3, 1, 2))
        child.insert((4, None, 2))
        with pytest.raises(ConstraintError):
            db.execute("INSERT INTO child VALUES (5, 9, 9)")
        with pytest.raises(ConstraintError):
            db.execute("INSERT INTO parent VALUES (1, 2)")
        with pytest.raises(ConstraintError):
            parent.update(rid, (9, 9))
        with pytest.raises(ConstraintError):
            parent.delete(rid)
        with pytest.raises(ConstraintError):
            db.execute("DROP TABLE parent")
        with pytest.raises(ConstraintError):
            db.execute("TRUNCATE TABLE parent")
        with pytest.raises(ConstraintError):
            db.drop_index(db._primary_index("parent").name)
        db.execute("CREATE INDEX child_parent ON child (parent_id) USING lsm")
        db.execute("ALTER TABLE child ADD COLUMN message TEXT")
        assert child.schema.names == ["id", "parent_id", "parent_code", "message"]
        db.execute("UPDATE child SET message = 'updated' WHERE id = 3")
        db.execute("ALTER TABLE child DROP COLUMN message")
        assert child.schema.names == ["id", "parent_id", "parent_code"]
        assert db.execute("SELECT id FROM child WHERE parent_id = 1").rows == [(3,)]
        with pytest.raises(ConstraintError):
            db.execute("ALTER TABLE child DROP COLUMN parent_id")
    with Database(dbfile) as db:
        assert db.constraints("child") == (("id",), (ForeignKey(("parent_id", "parent_code"), "parent", ("id", "code")),))
        with pytest.raises(ConstraintError):
            db.execute("DELETE FROM parent WHERE id = 1")
        assert db.execute("TRUNCATE child").rowcount == 2
        assert db.execute("DELETE FROM parent WHERE id = 1").rowcount == 1
        db.execute("DROP TABLE child")
        db.execute("ALTER TABLE parent DROP PRIMARY KEY")
        db.execute("DROP TABLE parent")
        assert db.tables() == []


def test_add_constraints_and_self_reference(dbfile):
    with Database(dbfile) as db:
        db.create_table("nodes", [Column("id", "INTEGER"), Column("parent_id", "INTEGER")])
        table = db.table("nodes")
        table.insert((1, None))
        table.insert((2, 1))
        db.execute("ALTER TABLE nodes ADD PRIMARY KEY (id)")
        db.execute("ALTER TABLE nodes ADD FOREIGN KEY (parent_id) REFERENCES nodes (id)")
        with pytest.raises(ConstraintError):
            table.insert((3, 9))
        table.insert((3, 3))
        db.execute("DELETE FROM nodes WHERE id = 3")
        assert db.execute("TRUNCATE nodes").rowcount == 2
        assert db.execute("SELECT COUNT(*) FROM nodes").rows == [(0,)]
        db.execute("ALTER TABLE nodes DROP FOREIGN KEY (parent_id)")
        table.insert((5, 99))


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
def test_schema_migration_preserves_shifted_index_and_object_positions(dbfile, layout):
    with Database(dbfile) as db:
        table = db.create_table("images", [Column("unused", "TEXT"), Column("id", "INTEGER"),
                                           Column("image", "TEXT")], layout=layout,
                                object_columns=["image"], primary_key=["id"])
        image = db.objects.put(b"image data")
        table.insert(("drop me", 5, image))
        db.create_index("images", "image", name="images_refs", kind="lsm")
        db.execute("ALTER TABLE images DROP COLUMN unused")
        assert table.schema.names == ["id", "image"]
        assert db.execute("SELECT image FROM images WHERE id = 5").rows == [(image,)]
        assert db.objects.refcount(image) == 1
        assert db.indexes.get("images_refs").rids_for((image,))
    with Database(dbfile) as db:
        assert db.execute("SELECT id FROM images WHERE image = ?", [image]).rows == [(5,)]
        db.execute("DELETE FROM images WHERE id = 5")
        assert not db.objects.exists(image)
