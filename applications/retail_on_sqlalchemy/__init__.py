"""Same retail workload using SQLAlchemy Core and a file-backed SQLite database."""

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from math import hypot, sumprod
import struct

from sqlalchemy import create_engine, text
from ..retail_common.shop import Shop, SCHEMA, TABLES, indexes


class Retail(Shop):
    def __init__(self, path):
        self.engine = create_engine(
            "sqlite:///" + str(path), isolation_level="AUTOCOMMIT"
        )
        self.conn = self.engine.connect()
        self.run("PRAGMA foreign_keys = ON")
        self.run("PRAGMA synchronous = FULL")
        with self.transaction():
            for name in TABLES:
                fields = SCHEMA[name]
                columns = []
                for key, spec in fields.items():
                    ddl = key + " " + spec["type"]
                    if not spec["nullable"]:
                        ddl += " NOT NULL"
                    if "parent" in spec:
                        ddl += f" REFERENCES {spec['parent']}(id) ON DELETE {spec['on_delete']}"
                    columns.append(ddl)
                pk = ", ".join(k for k, v in fields.items() if "PK" in v["keys"])
                columns.append(f"PRIMARY KEY ({pk})")
                self.run(f"CREATE TABLE IF NOT EXISTS {name} ({', '.join(columns)})")
            for name, key, unique in indexes():
                self.run(
                    f"CREATE {'UNIQUE' if unique else ''} INDEX IF NOT EXISTS idx_{name}_{key} ON {name} ({key})"
                )
            self.run(
                "CREATE TABLE IF NOT EXISTS images (id INTEGER PRIMARY KEY, data BLOB)"
            )
            self.run(
                "CREATE TABLE IF NOT EXISTS vectors (id INTEGER PRIMARY KEY, data BLOB, metadata TEXT)"
            )

    def run(self, sql, **params):
        args = {
            key: str(v) if isinstance(v, (Decimal, datetime)) else v
            for key, v in params.items()
        }
        result = self.conn.execute(text(sql), args)
        return [tuple(row) for row in result] if result.returns_rows else []

    @contextmanager
    def transaction(self):
        self.run("BEGIN IMMEDIATE")
        try:
            yield
            self.run("COMMIT")
        except BaseException:
            self.run("ROLLBACK")
            raise

    def vector(self, key, values, description):
        length = hypot(*values)
        if not length or len(values) != 384:
            raise ValueError("expected a nonzero 384-dimensional vector")
        data = struct.pack("<384f", *(v / length for v in values))
        self.run(
            "INSERT OR REPLACE INTO vectors VALUES (:id,:data,:description)",
            id=key,
            data=data,
            description=description,
        )

    def drop_vector(self, key):
        self.run("DELETE FROM vectors WHERE id = :id", id=key)

    def search(self, query, k=5, ceiling=200):
        rows = self.run(
            "SELECT v.id, v.data FROM vectors AS v JOIN products AS p ON v.id = p.id WHERE p.unit_price <= :limit AND p.is_active = TRUE",
            limit=ceiling,
        )

        def score(row):
            v = struct.unpack("<384f", row[1])
            return -sumprod(v, query) / (hypot(*v) * hypot(*query)), row[0]

        return [i for i, _ in sorted(rows, key=score)[:k]]

    def put_image(self, data):
        self.run("INSERT INTO images (data) VALUES (:data)", data=data)
        return str(self.run("SELECT last_insert_rowid()")[0][0])

    def image(self, key):
        rows = self.run(
            "SELECT i.data FROM images AS i JOIN products AS p ON p.image_url = i.id WHERE p.id = :id",
            id=key,
        )
        return rows[0][0] if rows else None

    def drop_image(self, key):
        self.run(
            "DELETE FROM images WHERE id IN (SELECT image_url FROM products WHERE id = :id)",
            id=key,
        )

    def close(self):
        self.conn.close()
        self.engine.dispose()
