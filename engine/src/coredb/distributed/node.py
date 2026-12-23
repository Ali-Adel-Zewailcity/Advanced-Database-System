"""One persistent Raft replica and its local CoreDB state machine."""

import json
import os
from pathlib import Path

from ..api.database import Database
from ..transaction.recovery import sync_directory


class Node:
    def __init__(self, root, identity, members, shards):
        self.identity = identity
        self.members, self.shards = members, shards
        self.root = Path(root) / f"node-{identity}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "raft.json"
        self.state = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else dict(term=0, vote=None, log=[], commit=0)
        )
        self.role, self.elapsed = "follower", 0
        self.timeout = 3 + identity
        self.db = Database(self.root / "node.db")
        if not self.db.tables():
            with self.db.transaction():
                self.db.execute("CREATE TABLE progress (position INTEGER)")
                self.db.execute("INSERT INTO progress VALUES (0)")
                for i in range(shards):
                    self.db.execute(
                        f"CREATE TABLE shard_{i} (id INTEGER PRIMARY KEY, payload TEXT)"
                    )
        self.applied = self.db.execute("SELECT position FROM progress").rows[0][0]
        self._apply()

    def _save(self):
        tmp = self.path.with_suffix(".new")
        with tmp.open("w") as f:
            json.dump(self.state, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        sync_directory(self.root)

    def _apply(self):
        while self.applied < self.state["commit"]:
            entry = self.state["log"][self.applied]
            with self.db.transaction():
                for key, payload in entry["batch"]:
                    table = f"shard_{key % self.shards}"
                    self.db.execute(f"DELETE FROM {table} WHERE id = ?", [key])
                    if payload is not None:
                        self.db.execute(
                            f"INSERT INTO {table} VALUES (?, ?)", [key, payload]
                        )
                self.db.execute("UPDATE progress SET position = ?", [self.applied + 1])
            self.applied += 1

    def _last(self):
        log = self.state["log"]
        return (log[-1]["term"] if log else 0, len(log))

    def _observe(self, term):
        if term > self.state["term"]:
            self.state.update(term=term, vote=None)
            self.role = "follower"
            self._save()
        return self.state["term"]

    def status(self):
        return dict(
            id=self.identity,
            role=self.role,
            term=self.state["term"],
            vote=self.state["vote"],
            last=self._last(),
            commit=self.state["commit"],
            applied=self.applied,
            timeout=self.timeout,
        )

    def tick(self, ticks=1):
        self.elapsed += ticks
        if self.role == "leader" or self.elapsed < self.timeout:
            return None
        self.elapsed = 0
        self.role = "candidate"
        self.state.update(term=self.state["term"] + 1, vote=self.identity)
        self._save()
        return self.state["term"], self.identity, self._last()

    def vote(self, term, candidate, last):
        current = self._observe(term)
        granted = (
            current == term
            and self.state["vote"] in (None, candidate)
            and tuple(last) >= self._last()
        )
        if granted:
            self.elapsed = 0
            self.state["vote"] = candidate
            self._save()
        return current, granted

    def elect(self, term, voters):
        if (
            self.role == "candidate"
            and term == self.state["term"]
            and len(set(voters)) > self.members // 2
        ):
            self.role = "leader"
            return True
        return False

    def propose(self, request, batch):
        if self.role != "leader":
            raise ValueError("leader required")
        log = self.state["log"]
        for i, entry in enumerate(log):
            if entry["request"] == request:
                if entry["batch"] != batch:
                    raise ValueError("request id reused with different data")
                return i + 1
        log.append(dict(term=self.state["term"], request=request, batch=batch))
        self._save()
        return len(log)

    def packet(self, next_index):
        if self.role != "leader":
            raise ValueError("leader required")
        log = self.state["log"]
        prev = min(len(log), next_index - 1)
        return (
            self.state["term"],
            prev,
            log[prev - 1]["term"] if prev else 0,
            log[prev:],
            self.state["commit"],
        )

    def append(self, term, prev, prev_term, entries, commit):
        current = self._observe(term)
        log = self.state["log"]
        if term < current:
            return current, False, len(log)
        self.role, self.elapsed = "follower", 0
        if prev > len(log) or (prev and log[prev - 1]["term"] != prev_term):
            return current, False, len(log)
        changed = False
        for i, entry in enumerate(entries, prev):
            if i == len(log) or log[i]["term"] != entry["term"]:
                if i < self.state["commit"]:
                    raise ValueError("cannot replace committed entry")
                log[i:] = entries[i - prev :]
                changed = True
                break
        matched = prev + len(entries)
        if min(commit, matched) > self.state["commit"]:
            self.state["commit"] = min(commit, matched)
            changed = True
        if changed:
            self._save()
        self._apply()
        return current, True, matched

    def advance(self, matches):
        if self.role != "leader" or len(matches) <= self.members // 2:
            return False
        quorum_index = sorted(matches.values(), reverse=True)[self.members // 2]
        if (
            quorum_index > self.state["commit"]
            and self.state["log"][quorum_index - 1]["term"] == self.state["term"]
        ):
            self.state["commit"] = quorum_index
            self._save()
        self._apply()
        return self.applied

    def nearest(self, shard, query, k):
        from ..vector import unit, topk

        rows = self.rows(shard)
        records = (
            (key, unit(row["vector"], len(query)))
            for key, row in rows.items()
            if isinstance(row, dict) and "vector" in row
        )
        return topk(records, query, k)

    def rows(self, shard=None, key=None):
        result = {}
        for i in range(self.shards) if shard is None else [shard]:
            sql = f"SELECT id, payload FROM shard_{i}"
            rows = (
                self.db.execute(sql)
                if key is None
                else self.db.execute(sql + " WHERE id = ?", [key])
            )
            result.update({k: json.loads(v) for k, v in rows})
        return result


def serve(pipe, root, identity, members, shards):
    node = Node(root, identity, members, shards)
    try:
        while True:
            method, args = pipe.recv()
            if method == "close":
                break
            try:
                if method not in {
                    "status",
                    "tick",
                    "vote",
                    "elect",
                    "propose",
                    "packet",
                    "append",
                    "advance",
                    "rows",
                    "nearest",
                    "_observe",
                }:
                    raise ValueError("unknown RPC")
                result = getattr(node, method)(*args)
                pipe.send((True, result))
            except ValueError as exc:
                pipe.send((False, str(exc)))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        node.db.close()
        pipe.close()
