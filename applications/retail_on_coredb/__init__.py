"""Retail orders using the native paged engine."""

import re

from coredb import Column, Database, ForeignKey
from coredb.vector import VectorStore
from ..retail_common.shop import SCHEMA, TABLES, Shop, indexes
from ..embeddings import MODEL


def column(name, spec):
    typ, *dims = re.findall(r"[A-Z]+|[0-9]+", spec["type"])
    options = {}
    if typ == "VARCHAR":
        options["max_length"] = int(dims[0])
    elif typ == "DECIMAL":
        options.update(precision=int(dims[0]), scale=int(dims[1]))
    return Column(name, typ, nullable=spec["nullable"], **options)


class Retail(Shop):
    def __init__(self, path):
        self.db = Database(path)
        if not self.db.tables():
            with self.transaction():
                for table in TABLES:
                    fields = SCHEMA[table]
                    self.db.create_table(
                        table,
                        [column(k, v) for k, v in fields.items()],
                        primary_key=[k for k, v in fields.items() if "PK" in v["keys"]],
                        foreign_keys=[
                            ForeignKey(k, v["parent"], "id")
                            for k, v in fields.items()
                            if "parent" in v
                        ],
                        object_columns=["image_url"] if table == "products" else [],
                    )
                for table, key, unique in indexes():
                    self.db.create_index(
                        table,
                        key,
                        name=f"idx_{table}_{key}",
                        kind="btree",
                        unique=unique,
                    )
        self.store = VectorStore(self.db, "products", 384, MODEL)

    def run(self, sql, **params):
        return self.db.execute(sql, params).rows

    def transaction(self):
        return self.db.transaction("serializable")

    def vector(self, key, values, text):
        self.store.upsert(key, values, text)

    def drop_vector(self, key):
        self.store.delete(key)

    def search(self, query, k=5, ceiling=200, probes=None):
        return [
            i
            for i, _ in self.store.search(
                query,
                k,
                sql="SELECT id FROM products WHERE unit_price <= :limit AND is_active = TRUE",
                params={"limit": ceiling},
                probes=probes,
            )
        ]

    def put_image(self, data):
        return self.db.objects.put(data)

    def image(self, key):
        ref = self.run("SELECT image_url FROM products WHERE id = :id", id=key)
        return self.db.objects.get(ref[0][0]) if ref and ref[0][0] else None

    def drop_image(self, key):
        # The native object-column adapter owns reference counts.
        pass

    def close(self):
        self.db.close()
