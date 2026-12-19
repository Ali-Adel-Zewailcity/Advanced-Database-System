"""B+ Tree index: every node is one page, reached through the buffer pool.

Entries are the unique pairs (key, rid) ordered by key and then by rid.  The pair, not the
key alone, is what the tree sorts and routes by:

* internal node : separators are full (key, rid) pairs; child i holds the pairs p with
                  sep[i-1] <= p < sep[i].  Because separators carry the rid, equal keys that
                  span several leaves are always found: a lookup descends to the first
                  possible pair (key, 00..00) and walks the linked leaves from there.
* leaf node     : sorted (key, rid) pairs plus prev / next leaf links (ascending and
                  descending scans).
* split         : a leaf copies the first pair of its new right sibling up; an internal
                  node moves its middle separator up; the root splits into a new root.
* delete        : removes the pair; an underfull node (< 1/4 page) is merged with a sibling
                  or, when the two do not fit in one page, redistributed; an internal root
                  with a single child is removed.

Node page:  <B type><B flags><H n><H free_end><H 0><I a><I b>   (16 bytes)
            then n slots <H record offset> ... free ... records growing from the page end
  leaf     a = prev leaf, b = next leaf;   record = <H klen> key rid(8)
  internal a = leftmost child;             record = <H klen> key rid(8) <I child>
Meta page:  <B type><B flags (bit0 unique)><H 0><I root><I height><Q entries><Q pages><Q distinct>

Pages are written with the whole node re-encoded; at most two pages are pinned at a time.
The tree must not be modified while a range iterator is being consumed.
"""
from __future__ import annotations

import struct
from bisect import bisect_left, bisect_right
from typing import Iterable, Iterator, List, Optional, Tuple

from ..errors import CorruptDatabaseError, DuplicateKeyError, IndexOperationError, KeyTooLargeError
from ..storage.page import INVALID_PAGE_ID, PageType
from .base import MAX_RID, MIN_RID, RID_BYTES, Entry, Index, IndexStats
from .keys import max_key_bytes

_HDR = struct.Struct("<BBHHHII")
HDR_SIZE = _HDR.size                     # 16
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_META = struct.Struct("<BBHIIQQQ")
_UNKNOWN = (1 << 64) - 1
_LEAF_REC = 12                           # slot(2) + klen(2) + rid(8)
_NODE_REC = 16                           # slot(2) + klen(2) + rid(8) + child(4)
BULK_FILL = 0.9


class _Leaf:
    __slots__ = ("pid", "prev", "next", "items")

    def __init__(self, pid, prev, nxt, items):
        self.pid, self.prev, self.next, self.items = pid, prev, nxt, items


class _Node:
    __slots__ = ("pid", "left", "seps", "kids")

    def __init__(self, pid, left, seps, kids):
        self.pid, self.left, self.seps, self.kids = pid, left, seps, kids


def _leaf_size(items: List[Entry]) -> int:
    return HDR_SIZE + sum(_LEAF_REC + len(k) for k, _ in items)


def _node_size(seps: List[Entry]) -> int:
    return HDR_SIZE + sum(_NODE_REC + len(k) for k, _ in seps)


def _encode_leaf(leaf: _Leaf, page_size: int) -> Optional[bytearray]:
    recs = [_U16.pack(len(k)) + k + r for k, r in leaf.items]
    if HDR_SIZE + 2 * len(recs) + sum(map(len, recs)) > page_size:
        return None
    buf = bytearray(page_size)
    pos = page_size
    for i, rec in enumerate(recs):
        pos -= len(rec)
        buf[pos:pos + len(rec)] = rec
        _U16.pack_into(buf, HDR_SIZE + 2 * i, pos)
    _HDR.pack_into(buf, 0, PageType.BTREE_LEAF, 0, len(recs), pos, 0, leaf.prev, leaf.next)
    return buf


def _encode_node(node: _Node, page_size: int) -> Optional[bytearray]:
    recs = [_U16.pack(len(k)) + k + r + _U32.pack(c) for (k, r), c in zip(node.seps, node.kids)]
    if HDR_SIZE + 2 * len(recs) + sum(map(len, recs)) > page_size:
        return None
    buf = bytearray(page_size)
    pos = page_size
    for i, rec in enumerate(recs):
        pos -= len(rec)
        buf[pos:pos + len(rec)] = rec
        _U16.pack_into(buf, HDR_SIZE + 2 * i, pos)
    _HDR.pack_into(buf, 0, PageType.BTREE_INTERNAL, 0, len(recs), pos, 0, node.left, 0)
    return buf


# ---- direct page access (no full decode; used for binary search) ----------------------
def _pair_at(d, i: int) -> Entry:
    off = _U16.unpack_from(d, HDR_SIZE + 2 * i)[0]
    kl = _U16.unpack_from(d, off)[0]
    return bytes(d[off + 2:off + 2 + kl]), bytes(d[off + 2 + kl:off + 10 + kl])


def _child_at(d, i: int) -> int:
    off = _U16.unpack_from(d, HDR_SIZE + 2 * i)[0]
    kl = _U16.unpack_from(d, off)[0]
    return _U32.unpack_from(d, off + 10 + kl)[0]


def _search_page(d, n: int, target: Entry, right: bool) -> int:
    """bisect_left (right=False) / bisect_right (right=True) over the n pairs of a page."""
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) >> 1
        e = _pair_at(d, mid)
        if e < target or (right and e == target):
            lo = mid + 1
        else:
            hi = mid
    return lo


def _leaf_split_point(sizes: List[int]) -> int:
    total, acc = sum(sizes), 0
    for i, s in enumerate(sizes):
        acc += s
        if acc * 2 >= total:
            return min(max(i + 1, 1), len(sizes) - 1)
    return len(sizes) - 1


def _node_split_index(sizes: List[int]) -> int:
    total, acc, m = sum(sizes), 0, 0
    for i, s in enumerate(sizes):
        acc += s
        if acc * 2 >= total:
            m = i
            break
    return min(max(m, 1), len(sizes) - 2)


class BPlusTree(Index):
    index_type = "btree"

    def __init__(self, pool, meta_page_id: int, name: str = ""):
        self.pool = pool
        self.ps = pool.page_size
        self.meta_page_id = meta_page_id
        self.name = name
        self.stats = IndexStats()
        self.max_key = max_key_bytes(self.ps)
        with pool.pin(meta_page_id) as f:
            t, flags, _, root, height, entries, pages, distinct = _META.unpack_from(f.data, 0)
        if t != PageType.BTREE_META:
            raise CorruptDatabaseError("bad B+ Tree meta page")
        self.unique = bool(flags & 1)
        self.root, self.height, self._entries, self._pages = root, height, entries, pages
        self._distinct = None if distinct == _UNKNOWN else distinct

    # ---- construction -------------------------------------------------------------
    @classmethod
    def create(cls, pool, unique: bool = False, name: str = "") -> "BPlusTree":
        with pool.new() as m:
            meta = m.page_id
        with pool.new() as r:
            root = r.page_id
        buf = _encode_leaf(_Leaf(root, INVALID_PAGE_ID, INVALID_PAGE_ID, []), pool.page_size)
        with pool.pin(root, write=True) as f:
            f.data[:] = buf
        with pool.pin(meta, write=True) as f:
            _META.pack_into(f.data, 0, PageType.BTREE_META, 1 if unique else 0, 0, root, 1, 0, 2, 0)
        return cls(pool, meta, name)

    @classmethod
    def open(cls, pool, meta_page_id: int, name: str = "") -> "BPlusTree":
        return cls(pool, meta_page_id, name)

    def _flush_meta(self) -> None:
        with self.pool.pin(self.meta_page_id, write=True) as f:
            _META.pack_into(f.data, 0, PageType.BTREE_META, 1 if self.unique else 0, 0, self.root,
                            self.height, self._entries, self._pages,
                            _UNKNOWN if self._distinct is None else self._distinct)

    # ---- page <-> node ------------------------------------------------------------
    def _read(self, pid: int):
        with self.pool.pin(pid) as f:
            d = f.data
            t, _, n, _, _, a, b = _HDR.unpack_from(d, 0)
            if t == PageType.BTREE_LEAF:
                items = [_pair_at(d, i) for i in range(n)]
                return _Leaf(pid, a, b, items)
            if t == PageType.BTREE_INTERNAL:
                seps = [_pair_at(d, i) for i in range(n)]
                kids = [_child_at(d, i) for i in range(n)]
                return _Node(pid, a, seps, kids)
        raise CorruptDatabaseError(f"page {pid} is not a B+ Tree node")

    def _write(self, node) -> bool:
        buf = (_encode_leaf(node, self.ps) if isinstance(node, _Leaf) else _encode_node(node, self.ps))
        if buf is None:
            return False
        with self.pool.pin(node.pid, write=True) as f:
            f.data[:] = buf
        self.stats.page_modifications += 1
        return True

    def _patch_prev(self, pid: int, prev: int) -> None:
        with self.pool.pin(pid, write=True) as f:
            t, fl, n, fe, r, _, b = _HDR.unpack_from(f.data, 0)
            _HDR.pack_into(f.data, 0, t, fl, n, fe, r, prev, b)
        self.stats.page_modifications += 1

    def _alloc(self) -> int:
        with self.pool.new() as f:
            pid = f.page_id
        self._pages += 1
        return pid

    def _free(self, pid: int) -> None:
        self.pool.delete_page(pid)
        self._pages -= 1

    # ---- descent ----------------------------------------------------------------------
    def _descend(self, target: Entry) -> List[int]:
        path, pid = [], self.root
        while True:
            path.append(pid)
            with self.pool.pin(pid) as f:
                d = f.data
                t, _, n, _, _, a, _ = _HDR.unpack_from(d, 0)
                if t == PageType.BTREE_LEAF:
                    return path
                idx = _search_page(d, n, target, True)       # separators <= target
                pid = a if idx == 0 else _child_at(d, idx - 1)

    def _seek(self, target: Entry, right: bool = False) -> Tuple[int, int]:
        """(leaf page, position) of the first pair >= target (> target when right)."""
        pid = self._descend(target)[-1]
        with self.pool.pin(pid) as f:
            n = _HDR.unpack_from(f.data, 0)[2]
            return pid, _search_page(f.data, n, target, right)

    def _edge_leaf(self, last: bool) -> int:
        pid = self.root
        while True:
            with self.pool.pin(pid) as f:
                d = f.data
                t, _, n, _, _, a, _ = _HDR.unpack_from(d, 0)
                if t == PageType.BTREE_LEAF:
                    return pid
                pid = _child_at(d, n - 1) if (last and n) else a

    def _check(self, key: bytes, rid: bytes) -> None:
        if not isinstance(key, (bytes, bytearray)) or not isinstance(rid, (bytes, bytearray)):
            raise IndexOperationError("index keys and rids must be bytes")
        if len(rid) != RID_BYTES:
            raise IndexOperationError(f"rid must be {RID_BYTES} bytes")
        if len(key) > self.max_key:
            raise KeyTooLargeError(f"key of {len(key)} bytes exceeds the {self.max_key}-byte limit")

    # ---- queries ------------------------------------------------------------------------
    def search(self, key: bytes) -> List[bytes]:
        self.stats.lookups += 1
        pid, pos = self._seek((key, MIN_RID))
        out: List[bytes] = []
        while pid != INVALID_PAGE_ID:
            with self.pool.pin(pid) as f:
                d = f.data
                n, nxt = _HDR.unpack_from(d, 0)[2], _HDR.unpack_from(d, 0)[6]
                while pos < n:
                    k, r = _pair_at(d, pos)
                    if k != key:
                        return out
                    out.append(r)
                    pos += 1
            pid, pos = nxt, 0
        return out

    def _exists_key(self, key: bytes) -> bool:
        pid, pos = self._seek((key, MIN_RID))
        with self.pool.pin(pid) as f:
            d = f.data
            n, nxt = _HDR.unpack_from(d, 0)[2], _HDR.unpack_from(d, 0)[6]
            if pos < n:
                return _pair_at(d, pos)[0] == key
        if nxt != INVALID_PAGE_ID:
            with self.pool.pin(nxt) as f:
                d = f.data
                return _HDR.unpack_from(d, 0)[2] > 0 and _pair_at(d, 0)[0] == key
        return False

    def contains(self, key: bytes) -> bool:
        return self._exists_key(key)

    def range(self, low: Optional[bytes] = None, high: Optional[bytes] = None,
              include_low: bool = True, include_high: bool = True,
              reverse: bool = False) -> Iterator[Entry]:
        self.stats.range_scans += 1
        if reverse:
            yield from self._range_reverse(low, high, include_low, include_high)
            return
        if low is None:
            pid, pos = self._edge_leaf(False), 0
        else:
            pid, pos = self._seek((low, MIN_RID))
        skip_low = low is not None and not include_low
        while pid != INVALID_PAGE_ID:
            with self.pool.pin(pid) as f:
                d = f.data
                _, _, n, _, _, _, nxt = _HDR.unpack_from(d, 0)
                chunk = [_pair_at(d, i) for i in range(pos, n)]
            for k, r in chunk:
                if skip_low:
                    if k == low:
                        continue
                    skip_low = False
                if high is not None and (k > high or (k == high and not include_high)):
                    return
                yield k, r
            pid, pos = nxt, 0

    def _range_reverse(self, low, high, include_low, include_high) -> Iterator[Entry]:
        if high is None:
            pid, pos = self._edge_leaf(True), None
        elif include_high:
            pid, pos = self._seek((high, MAX_RID), right=True)
        else:
            pid, pos = self._seek((high, MIN_RID), right=False)
        while pid != INVALID_PAGE_ID:
            with self.pool.pin(pid) as f:
                d = f.data
                _, _, n, _, _, prv, _ = _HDR.unpack_from(d, 0)
                end = n if pos is None else pos
                chunk = [_pair_at(d, i) for i in range(end)]
            for k, r in reversed(chunk):
                if low is not None and (k < low or (k == low and not include_low)):
                    return
                yield k, r
            pid, pos = prv, None

    # ---- insert -----------------------------------------------------------------------------
    def insert(self, key: bytes, rid: bytes) -> bool:
        key, rid = bytes(key), bytes(rid)
        self._check(key, rid)
        target = (key, rid)
        path = self._descend(target)
        leaf_pid = path[-1]
        # fast path: look the position up on the page itself; when the entry fits in the contiguous free
        # space it is inserted in place (no decode, no re-encode of the whole node)
        need = _LEAF_REC + len(key)
        with self.pool.pin(leaf_pid) as f:
            d = f.data
            n, free_end = _HDR.unpack_from(d, 0)[2], _HDR.unpack_from(d, 0)[3]
            pos = _search_page(d, n, target, False)
            if pos < n and _pair_at(d, pos) == target:
                return False
            roomy = free_end - (HDR_SIZE + 2 * n) >= need
        if self.unique and self._exists_key(key):
            raise DuplicateKeyError(f"duplicate key in unique index {self.name!r}")
        self._entries += 1
        self._distinct = None
        self.stats.inserts += 1
        if roomy:
            with self.pool.pin(leaf_pid, write=True) as f:
                d = f.data
                t, fl, n, free_end, r, a, b = _HDR.unpack_from(d, 0)
                rec = _U16.pack(len(key)) + key + rid
                off = free_end - len(rec)
                d[off:free_end] = rec
                slots = HDR_SIZE
                d[slots + 2 * (pos + 1):slots + 2 * (n + 1)] = d[slots + 2 * pos:slots + 2 * n]
                _U16.pack_into(d, slots + 2 * pos, off)
                _HDR.pack_into(d, 0, t, fl, n + 1, off, r, a, b)
            self.stats.page_modifications += 1
            return True
        leaf = self._read(leaf_pid)                      # slow path: the node is re-encoded (and split if needed)
        leaf.items.insert(pos, target)
        if self._write(leaf):
            return True
        # split the leaf: the right half gets a new page
        b = _leaf_split_point([_LEAF_REC + len(k) for k, _ in leaf.items])
        right = _Leaf(self._alloc(), leaf.pid, leaf.next, leaf.items[b:])
        old_next = leaf.next
        leaf.items, leaf.next = leaf.items[:b], right.pid
        self._write(leaf)
        self._write(right)
        if old_next != INVALID_PAGE_ID:
            self._patch_prev(old_next, right.pid)
        self.stats.splits += 1
        self._insert_in_parent(path[:-1], leaf.pid, right.items[0], right.pid)
        return True

    def _insert_in_parent(self, above: List[int], left_pid: int, sep: Entry, right_pid: int) -> None:
        if not above:                                       # the root split: grow a level
            root = _Node(self._alloc(), left_pid, [sep], [right_pid])
            self._write(root)
            self.root = root.pid
            self.height += 1
            self._flush_meta()
            return
        parent = self._read(above[-1])
        pos = bisect_right(parent.seps, sep)
        parent.seps.insert(pos, sep)
        parent.kids.insert(pos, right_pid)
        self._store_node(parent, above[:-1])

    def _store_node(self, node: _Node, above: List[int]) -> None:
        """Write an internal node; split it (and propagate upwards) when it overflows."""
        if self._write(node):
            return
        m = _node_split_index([_NODE_REC + len(k) for k, _ in node.seps])
        promoted = node.seps[m]
        right = _Node(self._alloc(), node.kids[m], node.seps[m + 1:], node.kids[m + 1:])
        node.seps, node.kids = node.seps[:m], node.kids[:m]
        self._write(node)
        self._write(right)
        self.stats.splits += 1
        self._insert_in_parent(above, node.pid, promoted, right.pid)

    # ---- delete -----------------------------------------------------------------------------------
    def delete(self, key: bytes, rid: bytes) -> bool:
        key, rid = bytes(key), bytes(rid)
        target = (key, rid)
        path = self._descend(target)
        pid = path[-1]
        with self.pool.pin(pid) as f:
            d = f.data
            n = _HDR.unpack_from(d, 0)[2]
            pos = _search_page(d, n, target, False)
            if pos >= n or _pair_at(d, pos) != target:
                return False
        # remove the entry in place: shift the slot array, count the record's bytes as dead space (the
        # header's spare field); the next time the node is re-encoded the space is compacted
        with self.pool.pin(pid, write=True) as f:
            d = f.data
            t, fl, n, free_end, dead, a, b = _HDR.unpack_from(d, 0)
            off = _U16.unpack_from(d, HDR_SIZE + 2 * pos)[0]
            reclen = 2 + _U16.unpack_from(d, off)[0] + RID_BYTES
            slots = HDR_SIZE
            d[slots + 2 * pos:slots + 2 * (n - 1)] = d[slots + 2 * (pos + 1):slots + 2 * n]
            if off == free_end:                          # the newest record: its space is contiguous free space again
                free_end += reclen
            else:
                dead += reclen
            n -= 1
            _HDR.pack_into(d, 0, t, fl, n, free_end, dead, a, b)
            used = HDR_SIZE + 2 * n + (self.ps - free_end) - dead
        self.stats.page_modifications += 1
        self._entries -= 1
        self._distinct = None
        self.stats.deletes += 1
        if len(path) > 1 and used < self.ps // 4:
            self._rebalance(path)
        return True

    def _rebalance(self, path: List[int]) -> None:
        pid = path[-1]
        if len(path) == 1:                                   # root
            node = self._read(pid)
            if isinstance(node, _Node) and not node.seps:
                self.root = node.left
                self.height -= 1
                self._free(pid)
                self._flush_meta()
            return
        parent = self._read(path[-2])
        children = [parent.left] + parent.kids
        if len(children) == 1:                               # degenerate parent: fix the parent first
            self._rebalance(path[:-1])
            return
        ci = children.index(pid)
        li = ci - 1 if ci > 0 else 0
        ri = li + 1
        si = li                                              # parent.seps[si] separates the two
        L, R = self._read(children[li]), self._read(children[ri])
        if isinstance(L, _Leaf):
            combined = L.items + R.items
            if _leaf_size(combined) <= self.ps:              # merge R into L
                L.items, L.next = combined, R.next
                self._write(L)
                if R.next != INVALID_PAGE_ID:
                    self._patch_prev(R.next, L.pid)
                self._free(R.pid)
                self._drop_separator(parent, si, path)
            else:                                            # redistribute
                b = _leaf_split_point([_LEAF_REC + len(k) for k, _ in combined])
                L.items, R.items = combined[:b], combined[b:]
                self._write(L)
                self._write(R)
                parent.seps[si] = R.items[0]
                self._store_node(parent, path[:-2])
        else:
            seps = L.seps + [parent.seps[si]] + R.seps
            kids = L.kids + [R.left] + R.kids
            if _node_size(seps) <= self.ps:                  # merge R into L (pulling the separator down)
                L.seps, L.kids = seps, kids
                self._write(L)
                self._free(R.pid)
                self._drop_separator(parent, si, path)
            else:                                            # redistribute through the parent
                m = _node_split_index([_NODE_REC + len(k) for k, _ in seps])
                L.seps, L.kids = seps[:m], kids[:m]
                R.left, R.seps, R.kids = kids[m], seps[m + 1:], kids[m + 1:]
                self._write(L)
                self._write(R)
                parent.seps[si] = seps[m]
                self._store_node(parent, path[:-2])

    def _drop_separator(self, parent: _Node, si: int, path: List[int]) -> None:
        del parent.seps[si]
        del parent.kids[si]
        self._write(parent)
        self.stats.merges += 1
        if len(path) == 2:                                   # parent is the root
            if not parent.seps:
                self._rebalance(path[:-1])
        elif _node_size(parent.seps) < self.ps // 4:
            self._rebalance(path[:-1])

    # ---- bulk load -------------------------------------------------------------------------------
    def bulk_load(self, entries: Iterable[Entry]) -> None:
        if self._entries != 0 or self.height != 1:
            raise IndexOperationError("bulk_load needs an empty index")
        limit = int(self.ps * BULK_FILL)
        leaves: List[List[Entry]] = []
        cur: List[Entry] = []
        size = HDR_SIZE
        prev: Optional[Entry] = None
        total = 0
        distinct = 0
        for k, r in entries:
            k, r = bytes(k), bytes(r)
            self._check(k, r)
            if prev is not None:
                if (k, r) <= prev:
                    raise IndexOperationError("bulk_load entries must be strictly ascending")
                if self.unique and k == prev[0]:
                    raise DuplicateKeyError(f"duplicate key in unique index {self.name!r}")
            if prev is None or k != prev[0]:
                distinct += 1
            prev = (k, r)
            rec = _LEAF_REC + len(k)
            if cur and size + rec > limit:
                leaves.append(cur)
                cur, size = [], HDR_SIZE
            cur.append((k, r))
            size += rec
            total += 1
        if not total:
            return
        leaves.append(cur)
        pids = [self.root] + [self._alloc() for _ in leaves[1:]]
        for i, items in enumerate(leaves):
            self._write(_Leaf(pids[i], pids[i - 1] if i else INVALID_PAGE_ID,
                              pids[i + 1] if i + 1 < len(pids) else INVALID_PAGE_ID, items))
        level = [(pids[i], leaves[i][0]) for i in range(len(leaves))]
        height = 1
        while len(level) > 1:
            groups: List[list] = []
            grp, gsize = [level[0]], HDR_SIZE
            for ch in level[1:]:
                rec = _NODE_REC + len(ch[1][0])
                if len(grp) >= 2 and gsize + rec > limit:
                    groups.append(grp)
                    grp, gsize = [ch], HDR_SIZE
                else:
                    grp.append(ch)
                    gsize += rec
            groups.append(grp)
            if len(groups) > 1 and len(groups[-1]) == 1:
                merged = groups[-2] + groups[-1]
                if _node_size([c[1] for c in merged[1:]]) <= self.ps:
                    groups[-2:] = [merged]
                else:
                    h = len(merged) // 2
                    groups[-2:] = [merged[:h], merged[h:]]
            nxt = []
            for g in groups:
                node = _Node(self._alloc(), g[0][0], [c[1] for c in g[1:]], [c[0] for c in g[1:]])
                self._write(node)
                nxt.append((node.pid, g[0][1]))
            level = nxt
            height += 1
        self.root = level[0][0]
        self.height = height
        self._entries = total
        self._distinct = distinct
        self.stats.inserts += total
        self._flush_meta()

    # ---- statistics ------------------------------------------------------------------------------------
    @property
    def entry_count(self) -> int:
        return self._entries

    def size_bytes(self) -> int:
        return self._pages * self.ps

    def analyze(self) -> dict:
        """Scan the leaves once and remember the number of distinct keys."""
        distinct, last = 0, None
        for k, _ in self.range():
            if k != last:
                distinct, last = distinct + 1, k
        self._distinct = distinct
        self._flush_meta()
        return self.statistics()

    def statistics(self) -> dict:
        distinct = self._entries if self.unique else self._distinct
        return {"type": "btree", "entries": self._entries, "distinct_keys": distinct,
                "height": self.height, "pages": self._pages, "size_bytes": self.size_bytes()}

    def _fraction(self, target: Entry) -> float:
        """Fraction of the entries that sort before `target`, estimated along one root-to-leaf path."""
        pid, base, scale = self.root, 0.0, 1.0
        while True:
            node = self._read(pid)
            if isinstance(node, _Leaf):
                n = len(node.items)
                return base + (scale * bisect_left(node.items, target) / n if n else 0.0)
            c = bisect_right(node.seps, target)
            width = len(node.seps) + 1
            base += scale * c / width
            scale /= width
            pid = node.left if c == 0 else node.kids[c - 1]

    def estimate_range(self, low=None, high=None, include_low=True, include_high=True) -> int:
        if not self._entries:
            return 0
        f_lo = 0.0 if low is None else self._fraction((low, MIN_RID if include_low else MAX_RID))
        f_hi = 1.0 if high is None else self._fraction((high, MAX_RID if include_high else MIN_RID))
        return max(0, round((f_hi - f_lo) * self._entries))

    # ---- lifecycle --------------------------------------------------------------------------------------
    def flush(self) -> None:
        self._flush_meta()

    def close(self) -> None:
        self._flush_meta()

    def drop(self) -> None:
        stack, order = [self.root], []
        while stack:
            pid = stack.pop()
            node = self._read(pid)
            order.append(pid)
            if isinstance(node, _Node):
                stack.append(node.left)
                stack.extend(node.kids)
        for pid in order:
            self.pool.delete_page(pid)
        self.pool.delete_page(self.meta_page_id)
        self._pages = 0

    # ---- test / debugging aid --------------------------------------------------------------------------
    def verify(self) -> dict:
        """Check every structural invariant; raises IndexOperationError on the first violation."""
        def fail(msg):
            raise IndexOperationError(f"B+ Tree invariant violated: {msg}")

        leaves: List[_Leaf] = []
        visited = [self.meta_page_id]

        def walk(pid, lo, hi, depth):
            visited.append(pid)
            node = self._read(pid)
            if isinstance(node, _Leaf):
                if depth != self.height:
                    fail(f"leaf at depth {depth}, height {self.height}")
                for a, b in zip(node.items, node.items[1:]):
                    if not a < b:
                        fail("leaf pairs not strictly ascending")
                for p in node.items:
                    if (lo is not None and p < lo) or (hi is not None and p >= hi):
                        fail("leaf pair outside the bounds given by its separators")
                leaves.append(node)
                return
            for a, b in zip(node.seps, node.seps[1:]):
                if not a < b:
                    fail("separators not strictly ascending")
            bounds = [lo] + node.seps + [hi]
            children = [node.left] + node.kids
            if pid != self.root and not node.seps:
                fail("non-root internal node without separators")
            for i, c in enumerate(children):
                walk(c, bounds[i], bounds[i + 1], depth + 1)

        walk(self.root, None, None, 1)
        total = 0
        for i, lf in enumerate(leaves):
            if lf.prev != (leaves[i - 1].pid if i else INVALID_PAGE_ID):
                fail("bad prev link")
            if lf.next != (leaves[i + 1].pid if i + 1 < len(leaves) else INVALID_PAGE_ID):
                fail("bad next link")
            total += len(lf.items)
        if total != self._entries:
            fail(f"entry count {self._entries} != {total} pairs in the leaves")
        if len(visited) != self._pages:
            fail(f"page count {self._pages} != {len(visited)} pages reachable")
        return {"entries": total, "leaves": len(leaves), "height": self.height, "pages": len(visited)}
