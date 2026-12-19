import sys
from pathlib import Path

import pytest

from coredb import Config, Database, QueryOptions

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmarks" / "query_processing"))
from tpch import QUERIES, data, expected, load


@pytest.mark.parametrize("layout", ["nsm", "dsm"])
@pytest.mark.parametrize("mode", ["vectorized", "materialized"])
def test_declared_tpch_queries_against_reference(dbfile, layout, mode):
    dataset = data(order_count=220, seed=7)
    reference = expected(dataset)
    with Database(dbfile, Config(buffer_frames=12)) as db:
        load(db, dataset, layout)
        for name, sql in QUERIES.items():
            result = db.execute(sql, options=QueryOptions(mode=mode, batch_size=31))
            assert result.rows == reference[name], name
            assert result.plan.executed
            assert result.plan.metrics["wall_seconds"] > 0
            assert result.plan.root.actual_rows == len(reference[name])
