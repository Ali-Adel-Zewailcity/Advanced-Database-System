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


def wait_for_election(c, old):
    import time

    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if c.leader not in (None, old) and c.status(c.leader)["role"] == "leader":
            return
        time.sleep(0.01)
    pytest.fail("coordinator did not elect a new leader while idle")


def test_tcp_automatic_election_partition_heal_and_false_majority(tmp_path):
    with Cluster(tmp_path, transport="tcp", interval=0.02) as c:
        assert len(set(c.addresses.values())) == 3
        old = c.leader
        c.commit({1: "start", 2: "start"})
        c.isolate(old)
        assert c.workers[old][1].is_alive()
        with pytest.raises(Unavailable):
            c.replica(old)
        wait_for_election(c, old)
        c.commit({1: "new", 2: "new"}, "after_partition")
        follower = next(n for n in c.reachable if n != c.leader)
        c.isolate(follower)
        with pytest.raises(Unavailable):
            c.read()
        with pytest.raises(Unavailable):
            c.commit({1: "uncertain", 2: "uncertain"})
        assert c.replica(c.leader) == {1: "new", 2: "new"}
        c.heal(old)
        c.heal(follower)
        c.commit({1: "resolved", 2: "resolved"})
        for node in c.reachable:
            assert c.replica(node) == {1: "resolved", 2: "resolved"}
        assert c.status(old)["role"] == "follower"
        assert c.read(1) == "resolved"
    assert not c._thread.is_alive() and not c.workers


def test_tcp_unexpected_leader_exit_during_idle_and_concurrent_clients(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    with Cluster(tmp_path, transport="tcp", interval=0.015) as c:
        old = c.leader
        c.workers[old][1].terminate()
        wait_for_election(c, old)
        with ThreadPoolExecutor(4) as pool:
            positions = list(
                pool.map(lambda i: c.commit({i: {"vector": [i, 1]}}), range(8))
            )
        assert len(set(positions)) == 8
        c.start(old)
        assert c.replica(old) == c.read()
        assert c.nearest([0, 1], 1) == [(0, 1.0)]
        follower = next(n for n in c.workers if n != c.leader)
        c.workers[follower][1].terminate()
        c.workers[follower][1].join()
        c.commit({1: None})
        assert 1 not in c.read()
        with pytest.raises(ValueError):
            c.commit({}, request_id="")
