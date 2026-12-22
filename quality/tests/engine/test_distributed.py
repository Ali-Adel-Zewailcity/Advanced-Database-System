import pytest
from coredb.distributed import Cluster, Unavailable


def test_atomic_shards_and_restart(tmp_path):
    with Cluster(tmp_path) as cluster:
        batch = {10: {"qty": 1}, 11: {"qty": 3}}
        position = cluster.commit(batch, "order")
        assert cluster.commit(batch, "order") == position
        assert cluster.read() == batch
        for i in range(3):
            assert cluster.status(i)["applied"] == position
            assert cluster.replica(i, 0) == {10: batch[10]}
            assert cluster.replica(i, 1) == {11: batch[11]}
        with pytest.raises(ValueError):
            cluster.commit({10: None, 11: "x" * 4000})
        with pytest.raises(ValueError):
            cluster.commit({11: "different"}, "order")
        assert cluster.read() == batch
        leader = cluster.leader
        cluster.stop(leader)
        assert cluster.elect() != leader
        cluster.commit({10: None, 11: {"qty": 4}})
        cluster.start(leader)
        assert cluster.replica(leader) == cluster.read() == {11: {"qty": 4}}
        assert cluster.read(11) == {"qty": 4}
    with Cluster(tmp_path) as cluster:
        assert cluster.read() == {11: {"qty": 4}}
        with pytest.raises(ValueError):
            cluster.shard(None)


def test_uncommitted_minority_suffix_is_reconciled(tmp_path):
    with Cluster(tmp_path) as c:
        c.commit({1: 1, 2: 2})
        leader = c.leader
        followers = [n for n in c.workers if n != leader]
        for n in followers:
            c.stop(n)
        with pytest.raises(Unavailable):
            c.commit({1: 3, 2: 4}, "uncertain")
        with pytest.raises(Unavailable):
            c.read()
        assert c.replica(leader) == {1: 1, 2: 2}
        c.stop(leader)
        for n in followers:
            c.start(n)
        c.elect()
        c.commit({1: 5, 2: 6})
        c.start(leader)
        assert all(c.replica(n) == {1: 5, 2: 6} for n in c.workers)


def test_leader_dies_after_replication_before_decision(tmp_path):
    with Cluster(tmp_path) as cluster:
        old = cluster.leader
        cluster._call(old, "propose", "in-flight", [[1, "17"], [2, "23"]])
        cluster.heartbeat()
        assert all(not cluster.replica(n) for n in cluster.workers)
        cluster.stop(old)
        cluster.elect()
        assert cluster.read() == {1: 17, 2: 23}
        pos = cluster.commit({1: 17, 2: 23}, "in-flight")
        assert pos == 2
        cluster.start(old)
        assert cluster.replica(old) == cluster.read()


def test_minority_election_and_static_topology(tmp_path):
    with Cluster(tmp_path) as cluster:
        cluster.stop(0)
        cluster.stop(1)
        with pytest.raises(Unavailable):
            cluster.elect()
        cluster.start(1)
        cluster.commit({1: False, 2: "ok"})
        assert cluster.read() == {1: False, 2: "ok"}
    with pytest.raises(ValueError):
        Cluster(tmp_path, shards=3)
