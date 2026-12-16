"""Object storage: large values kept as chains of overflow pages inside the database file.

An object is stored in pages that are allocated through the buffer pool and found through the page
directory, (4KB pages, only the needed pages are loaded, changes are
recorded on disk, freed pages are reused).  The whole object is read or written in one call; objects
are meant for things like product images, not for streaming.

    head page    <B type=OBJECT_HEAD><B flags><H 0><4s "OBJH"><I next><I tag><I refcount>
                 <Q stored_len><Q plain_len><I chunk_len><I crc32(stored bytes)> <4x>   (48 bytes) + data
    data page    <B type=OBJECT_DATA><B 0><H 0><I next><I chunk_len>                      (12 bytes) + data

`stored` is what is on disk: the plaintext, or the output of the encryption hook (flag bit 0).

Identity.  `put` returns a reference string `obj://<head page>-<tag>`.  The tag is random and kept in
the head page, so a stale reference to a deleted object whose pages were reused is detected (the tag
no longer matches) instead of returning somebody else's data.  The tag and page id are also the
encryption context, so a stored blob cannot be moved from one object to another.

Reference counting.  A new object has zero references.  Tables that hold references (`ObjectTable`)
add a reference when a row starts pointing at the object and release it when the row is deleted or
changed; the object is freed when the last reference goes.  An object nobody ever referenced (for
example because the program stopped between `put` and `insert`) is found by `unreferenced()` and
removed by `collect_unreferenced()`.  After an unclean shutdown the database recomputes every count
from the tables (`recount`).

Encryption.  The store is either encrypted or not, decided when it is created and recorded in
`state()`.  A store opened without its key is *locked*: `put` and `get` refuse, while counting,
checking, deleting and garbage collection still work (they never need the plaintext).  A wrong key
raises `DecryptionError` when the store is opened.  An object whose encryption flag does not match
the store's mode is rejected, so an attacker cannot downgrade an object to plaintext.

The objects are found by scanning the allocated pages for head pages (type byte + magic), so there is
no separate registry that could disagree with the pages after a crash.  Listing, usage and garbage
collection therefore cost one pass over the file.
"""
from __future__ import annotations

import os
import re
import struct
import zlib
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

from ..errors import (DecryptionError, ObjectCorruptError, ObjectNotFoundError, ObjectStoreError,
                      PageNotFoundError)
from ..security.hooks import EncryptionHook
from ..storage.page import INVALID_PAGE_ID, PageType

_HEAD = struct.Struct("<BBH4sIIIQQII4x")
_DATA = struct.Struct("<BBHII")
HEAD_SIZE = _HEAD.size                 # 48
DATA_SIZE = _DATA.size                 # 12
_MAGIC = b"OBJH"
FLAG_ENCRYPTED = 1
REF_PREFIX = "obj://"
_REF_RE = re.compile(r"^obj://([0-9]{1,10})-([0-9a-f]{8})$")


def format_ref(page_id: int, tag: int) -> str:
    return f"{REF_PREFIX}{page_id}-{tag:08x}"


def parse_ref(ref: str) -> Tuple[int, int]:
    """(head page id, tag) of a reference string; `ObjectStoreError` if it is not one."""
    if not isinstance(ref, str):
        raise ObjectStoreError(f"an object reference is a string like 'obj://12-0a1b2c3d', not {type(ref).__name__}")
    m = _REF_RE.fullmatch(ref)
    if not m or int(m.group(1)) >= INVALID_PAGE_ID:
        raise ObjectStoreError(f"not an object reference: {ref!r}")
    return int(m.group(1)), int(m.group(2), 16)


class _Head:
    __slots__ = ("page", "flags", "next", "tag", "refcount", "stored_len", "plain_len", "chunk_len", "crc")

    def __init__(self, page, t):
        self.page = page
        (_, self.flags, _, _, self.next, self.tag, self.refcount, self.stored_len, self.plain_len,
         self.chunk_len, self.crc) = t

    @property
    def ref(self) -> str:
        return format_ref(self.page, self.tag)


class ObjectStore:
    def __init__(self, pool, hook: Optional[EncryptionHook] = None, state: Optional[dict] = None):
        """`state` is what `state()` returned when the store was created (None: create a new store)."""
        self.pool = pool
        self.ps = pool.page_size
        self.head_cap = self.ps - HEAD_SIZE
        self.data_cap = self.ps - DATA_SIZE
        if hook is not None and not hook.encrypting:
            hook = None                                    # NoEncryption: same as no hook
        self.hook = hook
        if state is None:
            self.encrypted = hook is not None
            self._key_check = hook.key_check() if hook is not None else None
        else:
            self.encrypted = bool(state.get("encrypted", False))
            kc = state.get("key_check")
            self._key_check = bytes.fromhex(kc) if kc else None
            if hook is not None and not self.encrypted:
                raise ObjectStoreError("the object store was created without encryption; "
                                       "open the database without an encryption hook")
            if hook is not None and self._key_check is not None and hook.key_check() != self._key_check:
                raise DecryptionError("wrong key for the object store")
        self.locked = self.encrypted and self.hook is None
        self.counters = {"puts": 0, "gets": 0, "deletes": 0, "bytes_put": 0, "bytes_got": 0}

    def state(self) -> dict:
        """Small dictionary to keep in the catalog (it holds no secret)."""
        return {"encrypted": self.encrypted, "key_check": self._key_check.hex() if self._key_check else None}

    # ---- helpers ------------------------------------------------------------------------------
    @staticmethod
    def _context(page: int, tag: int) -> bytes:
        return b"coredb/object/v1\x00" + struct.pack(">II", page, tag)

    def _need_key(self) -> None:
        if self.locked:
            raise ObjectStoreError("the object store is encrypted: open the database with its encryption hook "
                                   "to read or write object contents")

    def _read_head(self, ref: str) -> _Head:
        page, tag = parse_ref(ref)
        try:
            with self.pool.pin(page) as f:
                t = _HEAD.unpack_from(f.data, 0)
        except PageNotFoundError:
            raise ObjectNotFoundError(f"no object {ref}") from None
        if t[0] != PageType.OBJECT_HEAD or t[3] != _MAGIC or t[5] != tag:
            raise ObjectNotFoundError(f"no object {ref}")
        return _Head(page, t)

    def _pages_of(self, head: _Head) -> List[int]:
        rest = max(0, head.stored_len - head.chunk_len)
        n_more = -(-rest // self.data_cap) if rest else 0
        pages, pid = [head.page], head.next
        while pid != INVALID_PAGE_ID:
            if len(pages) > n_more + 1:
                raise ObjectCorruptError(f"object page chain of {head.ref} is longer than its length allows")
            pages.append(pid)
            try:
                with self.pool.pin(pid) as f:
                    pid = _DATA.unpack_from(f.data, 0)[3]
            except PageNotFoundError:
                raise ObjectCorruptError(f"object {head.ref} points to a missing page") from None
        return pages

    def _write_head(self, head: _Head, data: bytes = b"") -> None:
        with self.pool.pin(head.page, write=True) as f:
            _HEAD.pack_into(f.data, 0, PageType.OBJECT_HEAD, head.flags, 0, _MAGIC, head.next, head.tag,
                            head.refcount, head.stored_len, head.plain_len, head.chunk_len, head.crc)
            if data:
                f.data[HEAD_SIZE:HEAD_SIZE + len(data)] = data

    # ---- put / get / delete ------------------------------------------------------------------------
    def put(self, data: bytes) -> str:
        """Store `data` and return its reference (zero references until a row points at it)."""
        self._need_key()
        data = bytes(data)
        with self.pool.new() as f:
            head_page = f.page_id
        allocated = [head_page]
        try:
            tag = int.from_bytes(os.urandom(4), "big")
            stored = self.hook.encrypt(data, self._context(head_page, tag)) if self.encrypted else data
            first, rest = stored[:self.head_cap], stored[self.head_cap:]
            chunks = [rest[i:i + self.data_cap] for i in range(0, len(rest), self.data_cap)]
            for _ in chunks:
                with self.pool.new() as f:
                    allocated.append(f.page_id)
            for i, chunk in enumerate(chunks):
                nxt = allocated[i + 2] if i + 2 < len(allocated) else INVALID_PAGE_ID
                with self.pool.pin(allocated[i + 1], write=True) as f:
                    _DATA.pack_into(f.data, 0, PageType.OBJECT_DATA, 0, 0, nxt, len(chunk))
                    f.data[DATA_SIZE:DATA_SIZE + len(chunk)] = chunk
            head = _Head(head_page, (0, FLAG_ENCRYPTED if self.encrypted else 0, 0, _MAGIC,
                                     allocated[1] if len(allocated) > 1 else INVALID_PAGE_ID, tag, 0,
                                     len(stored), len(data), len(first), zlib.crc32(stored)))
            self._write_head(head, first)
        except BaseException:
            for pid in allocated:
                self.pool.delete_page(pid)
            raise
        self.counters["puts"] += 1
        self.counters["bytes_put"] += len(data)
        return head.ref

    def get(self, ref: str) -> bytes:
        self._need_key()
        head = self._read_head(ref)
        if bool(head.flags & FLAG_ENCRYPTED) != self.encrypted:
            raise ObjectStoreError(f"object {ref} was stored {'with' if head.flags & FLAG_ENCRYPTED else 'without'} "
                                   "encryption, which does not match the object store's mode")
        parts = []
        with self.pool.pin(head.page) as f:
            parts.append(bytes(f.data[HEAD_SIZE:HEAD_SIZE + head.chunk_len]))
        for pid in self._pages_of(head)[1:]:
            with self.pool.pin(pid) as f:
                n = _DATA.unpack_from(f.data, 0)[4]
                if n > self.data_cap:
                    raise ObjectCorruptError(f"object {ref}: bad chunk length")
                parts.append(bytes(f.data[DATA_SIZE:DATA_SIZE + n]))
        stored = b"".join(parts)
        if len(stored) != head.stored_len or zlib.crc32(stored) != head.crc:
            raise ObjectCorruptError(f"object {ref} is damaged (checksum mismatch)")
        data = self.hook.decrypt(stored, self._context(head.page, head.tag)) if self.encrypted else stored
        if len(data) != head.plain_len:
            raise ObjectCorruptError(f"object {ref}: length mismatch after decryption")
        self.counters["gets"] += 1
        self.counters["bytes_got"] += len(data)
        return data

    def _free(self, head: _Head) -> None:
        for pid in self._pages_of(head):
            self.pool.delete_page(pid)
        self.counters["deletes"] += 1

    def delete(self, ref: str) -> None:
        """Remove the object now, whatever its reference count."""
        self._free(self._read_head(ref))

    def exists(self, ref: str) -> bool:
        try:
            self._read_head(ref)
            return True
        except ObjectStoreError:
            return False

    def check(self, ref: str) -> None:
        """Raise `ObjectStoreError` / `ObjectNotFoundError` unless `ref` names a stored object."""
        self._read_head(ref)

    def size(self, ref: str) -> int:
        return self._read_head(ref).plain_len

    # ---- reference counting -------------------------------------------------------------------------------
    def refcount(self, ref: str) -> int:
        return self._read_head(ref).refcount

    def add_reference(self, ref: str) -> int:
        head = self._read_head(ref)
        self._set_refcount(head, head.refcount + 1)
        return head.refcount + 1

    def release_reference(self, ref: str, free_when_unreferenced: bool = True) -> int:
        """Drop one reference; the object is freed when none is left (unless told otherwise)."""
        head = self._read_head(ref)
        n = max(0, head.refcount - 1)
        if n == 0 and free_when_unreferenced:
            self._free(head)
        else:
            self._set_refcount(head, n)
        return n

    def _set_refcount(self, head: _Head, n: int) -> None:
        with self.pool.pin(head.page, write=True) as f:
            _HEAD.pack_into(f.data, 0, PageType.OBJECT_HEAD, head.flags, 0, _MAGIC, head.next, head.tag, n,
                            head.stored_len, head.plain_len, head.chunk_len, head.crc)

    # ---- whole-store operations (one pass over the file) --------------------------------------------------------
    def _heads(self) -> Iterator[_Head]:
        self.pool.flush_all()                              # the pass reads the file, so make it current
        disk = self.pool.disk
        buf = bytearray(self.ps)
        for pid in sorted(disk.directory.allocated_ids()):
            disk.read_page(pid, buf)
            if buf[0] == PageType.OBJECT_HEAD and bytes(buf[4:8]) == _MAGIC:
                yield _Head(pid, _HEAD.unpack_from(buf, 0))

    def refs(self) -> List[str]:
        return [h.ref for h in self._heads()]

    def unreferenced(self) -> List[str]:
        return [h.ref for h in self._heads() if h.refcount == 0]

    def collect_unreferenced(self) -> int:
        """Free every object that no row references; returns how many."""
        doomed = [h for h in self._heads() if h.refcount == 0]
        for h in doomed:
            self._free(h)
        return len(doomed)

    def recount(self, references: Mapping[str, int]) -> Dict[str, int]:
        """Set every count to the number of references found in the tables; free objects with none."""
        freed = corrected = 0
        for h in list(self._heads()):
            want = references.get(h.ref, 0)
            if want == 0:
                self._free(h)
                freed += 1
            elif want != h.refcount:
                self._set_refcount(h, want)
                corrected += 1
        return {"freed": freed, "corrected": corrected}

    def usage(self) -> dict:
        n = plain = stored = pages = 0
        for h in self._heads():
            n += 1
            plain += h.plain_len
            stored += h.stored_len
            rest = max(0, h.stored_len - h.chunk_len)
            pages += 1 + (-(-rest // self.data_cap) if rest else 0)
        return {"objects": n, "plain_bytes": plain, "stored_bytes": stored, "pages": pages,
                "page_bytes": pages * self.ps}
