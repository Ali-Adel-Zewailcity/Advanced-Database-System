"""Raft shard coordinator with pipe or loopback TCP transport."""

from functools import wraps
import threading
import json
import multiprocessing
from pathlib import Path
from uuid import uuid4

from ..errors import DBError
from .node import serve


class Unavailable(DBError):
    """No confirmed quorum. A timed out proposal may still commit."""


def serialized(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return call


class Cluster:
    def __init__(
        self, root, members=3, shards=2, timeout=10, *, transport="pipe", interval=None
    ):
        if (
            transport not in ("pipe", "tcp")
            or timeout <= 0
            or (interval is not None and interval <= 0)
        ):
            raise ValueError("expected pipe or tcp and positive timeouts")
        self.transport, self.interval = transport, interval
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._thread = None
        self.isolated = set()
        self.addresses = {}
        if members < 1 or shards < 1:
            raise ValueError("positive membership and shard count required")
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        config = self.root / "cluster.json"
        spec = dict(members=members, shards=shards)
        if config.exists() and json.loads(config.read_text()) != spec:
            raise ValueError("static membership and placement cannot change")
        if not config.exists():
            config.write_text(json.dumps(spec))
        self.members, self.shards, self.timeout = members, shards, timeout
        self.workers = {}
        self.leader = None
        self.next_index = {}
        try:
            for node in range(members):
                self.start(node)
            self.elect()
            if interval is not None:
                self._thread = threading.Thread(target=self._monitor, daemon=True)
                self._thread.start()
        except BaseException:
            self.close()
            raise

    @property
    def reachable(self):
        return sorted(self.workers.keys() - self.isolated)

    def _monitor(self):
        while not self._shutdown.wait(self.interval):
            with self._lock:
                if self._shutdown.is_set():
                    break
                try:
                    if self.leader is not None:
                        self.heartbeat()
                    elif len(self.reachable) > self.members // 2:
                        self._round()
                except Unavailable:
                    # Missing responses never count as acknowledgements.
                    continue

    @serialized
    def isolate(self, node):
        """Drop all coordinator traffic to a running worker until heal()."""
        if node not in self.workers:
            raise ValueError("unknown worker")
        self.isolated.add(node)
        if self.leader == node:
            self.leader = None

    @serialized
    def heal(self, node):
        self.isolated.remove(node)
        if self.leader is not None:
            self._sync(node)

    @serialized
    def start(self, node):
        if node not in range(self.members) or node in self.workers:
            raise ValueError("invalid or already running node")
        ctx = multiprocessing.get_context("spawn")
        if self.transport == "tcp":
            from .transport import pair

            client, child = pair(self.timeout)
            self.addresses[node] = client.socket.getpeername()
        else:
            client, child = ctx.Pipe()
        process = ctx.Process(
            target=serve, args=(child, self.root, node, self.members, self.shards)
        )
        try:
            process.start()
        except BaseException:
            client.close()
            self.addresses.pop(node, None)
            raise
        finally:
            child.close()
        self.workers[node] = (client, process)
        self.next_index[node] = 1
        self.status(node)
        if self.leader is not None:
            self._sync(node)

    @serialized
    def stop(self, node):
        pipe, proc = self.workers.pop(node)
        self.addresses.pop(node, None)
        self.isolated.discard(node)
        proc.terminate()
        proc.join()
        pipe.close()
        if node == self.leader:
            self.leader = None

    def _call(self, node, method, *args):
        if node in self.isolated:
            raise Unavailable(f"node {node} isolated")
        if node not in self.workers:
            raise Unavailable(f"node {node} stopped")
        pipe, _ = self.workers[node]
        try:
            pipe.send((method, args))
            if not pipe.poll(self.timeout):
                raise TimeoutError
            ok, value = pipe.recv()
        except (OSError, EOFError) as exc:
            self.stop(node)
            raise Unavailable(f"node {node} failed during {method}") from exc
        if not ok:
            raise ValueError(value)
        if self.transport == "tcp":
            if method == "rows":
                return {int(key): row for key, row in value.items()}
            if method == "status":
                value["last"] = tuple(value["last"])
            if method == "nearest":
                return list(map(tuple, value))
        return value

    @serialized
    def status(self, node):
        return self._call(node, "status")

    def _round(self):
        for candidate in self.reachable:
            ballot = self._call(candidate, "tick")
            if not ballot:
                continue
            term, _, _ = ballot
            votes = [candidate]
            for peer in self.reachable:
                if peer == candidate:
                    continue
                try:
                    observed, yes = self._call(peer, "vote", *ballot)
                except Unavailable:
                    continue
                if observed > term:
                    self._call(candidate, "_observe", observed)
                    break
                if yes:
                    votes.append(peer)
            if self._call(candidate, "elect", term, votes):
                self.leader = candidate
                self.next_index = {n: ballot[2][1] + 1 for n in self.workers}
                # A current-term no-op commits the inherited prefix.
                self._propose("election-" + uuid4().hex, [])
                return candidate
        return None

    @serialized
    def elect(self):
        self.leader = None
        if len(self.reachable) <= self.members // 2:
            raise Unavailable("no voting majority")
        for _ in range(2 * (self.members + 3)):
            elected = self._round()
            if elected is not None:
                return elected
        raise Unavailable("election did not reach a majority")

    def _sync(self, peer):
        while True:
            packet = self._call(self.leader, "packet", self.next_index[peer])
            term, ok, last = self._call(peer, "append", *packet)
            if term > packet[0]:
                self._call(self.leader, "_observe", term)
                self.leader = None
                raise Unavailable("leader observed a newer term")
            if ok:
                self.next_index[peer] = last + 1
                return last
            self.next_index[peer] = max(1, min(last + 1, self.next_index[peer] - 1))

    @serialized
    def heartbeat(self):
        if self.leader is None:
            self.elect()
        matches = {self.leader: self.status(self.leader)["last"][1]}
        for peer in self.reachable:
            if peer != self.leader:
                try:
                    matches[peer] = self._sync(peer)
                except Unavailable:
                    if self.leader is None:
                        raise
        if len(matches) <= self.members // 2:
            raise Unavailable("no replication majority")
        return matches

    def _propose(self, request, batch):
        if self.leader is None:
            self.elect()
        index = self._call(self.leader, "propose", request, batch)
        matches = self.heartbeat()
        if self._call(self.leader, "advance", matches) < index:
            raise Unavailable("entry still pending")
        self.heartbeat()
        return index

    def shard(self, key):
        if type(key) is not int or not 0 <= key < 2**63:
            raise ValueError("nonnegative INTEGER customer id required")
        return key % self.shards

    @serialized
    def commit(self, changes, request_id=None):
        """Atomically upsert JSON values. None deletes the corresponding key."""
        if request_id is not None and (
            not isinstance(request_id, str) or not request_id
        ):
            raise ValueError("request id must be a nonempty string")
        batch = []
        for key, value in sorted(changes.items()):
            self.shard(key)
            data = (
                None
                if value is None
                else json.dumps(value, sort_keys=True, allow_nan=False)
            )
            if data is not None and len(data.encode()) > 3000:
                raise ValueError("payload exceeds 3000 bytes")
            batch.append([key, data])
        return self._propose(request_id or uuid4().hex, batch)

    @serialized
    def replica(self, node, shard=None):
        if shard is not None and shard not in range(self.shards):
            raise ValueError("unknown shard")
        return self._call(node, "rows", shard)

    @serialized
    def read(self, key=None):
        self.heartbeat()
        if key is None:
            return self.replica(self.leader)
        return self._call(self.leader, "rows", self.shard(key), key).get(key)

    @serialized
    def nearest(self, query, k):
        from ..vector import unit

        self.heartbeat()
        query = unit(query, len(query))
        results = []
        for shard in range(self.shards):
            results.extend(self._call(self.leader, "nearest", shard, query, k))
        return sorted(results, key=lambda item: (-item[1], item[0]))[:k]

    def close(self):
        self._shutdown.set()
        if self._thread is not None:
            self._thread.join()
        with self._lock:
            self._stop_all()

    def _stop_all(self):
        for pipe, proc in self.workers.values():
            try:
                pipe.send(("close", ()))
            except OSError:
                pass
            pipe.close()
            proc.join(self.timeout)
            if proc.is_alive():
                proc.terminate()
                proc.join()
        self.workers.clear()
        self.isolated.clear()
        self.addresses.clear()
        self.leader = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
