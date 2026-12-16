"""Reference hook built from the Python standard library only: HMAC-SHA256 in counter mode
(encryption) plus HMAC-SHA256 over everything (authentication), encrypt-then-MAC.

    blob = <B version><B algorithm><16 nonce> ciphertext <32 tag>
    keystream block i = HMAC-SHA256(enc_key, nonce || i)        (i is an 8-byte counter)
    tag = HMAC-SHA256(mac_key, version || algorithm || nonce || len(context) || context || ciphertext)

The encryption key and the MAC key are derived from the application's key with HMAC (separate labels),
the context is length-prefixed (no ambiguity between context and data), tags are compared in constant
time, and a fresh random nonce is used for every object.

This is meant for demonstration and for projects that cannot add a dependency.  It is not a replacement
for a vetted cipher: for production use plug in AES-GCM or ChaCha20-Poly1305 through
`CallbackEncryptionHook`.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import struct
from typing import Callable

from ..errors import DecryptionError, SecurityError
from .hooks import EncryptionHook

_VERSION, _ALG = 1, 1
_NONCE, _TAG = 16, 32
_HEADER = 2 + _NONCE
MIN_KEY_BYTES = 16


class AuthenticatedStreamHook(EncryptionHook):
    name = "hmac-sha256-ctr"
    encrypting = True

    def __init__(self, key: bytes, nonce_source: Callable[[int], bytes] = os.urandom):
        if not isinstance(key, (bytes, bytearray)) or len(key) < MIN_KEY_BYTES:
            raise SecurityError(f"the key must be at least {MIN_KEY_BYTES} bytes")
        master = bytes(key)
        self._enc = hmac.digest(master, b"coredb/enc/v1", "sha256")
        self._mac = hmac.digest(master, b"coredb/mac/v1", "sha256")
        self._kcv = hmac.digest(master, b"coredb/kcv/v1", "sha256")[:16]
        self._nonce_source = nonce_source

    @classmethod
    def from_passphrase(cls, passphrase: str, salt: bytes, iterations: int = 200_000,
                        **kw) -> "AuthenticatedStreamHook":
        """Derive the key from a passphrase (PBKDF2-HMAC-SHA256).  The application keeps the salt."""
        if len(salt) < 8:
            raise SecurityError("the salt must be at least 8 bytes")
        return cls(hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, iterations, 32), **kw)

    def key_check(self) -> bytes:
        return self._kcv

    def _keystream(self, nonce: bytes, n: int) -> bytes:
        enc = self._enc
        blocks = (n + 31) // 32
        return b"".join(hmac.digest(enc, nonce + struct.pack(">Q", i), "sha256") for i in range(blocks))[:n]

    @staticmethod
    def _xor(a: bytes, b: bytes) -> bytes:
        if not a:
            return b""
        return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(len(a), "big")

    def _tag_of(self, nonce: bytes, context: bytes, ciphertext: bytes) -> bytes:
        m = hmac.new(self._mac, digestmod="sha256")
        m.update(bytes((_VERSION, _ALG)) + nonce + struct.pack(">Q", len(context)) + context)
        m.update(ciphertext)
        return m.digest()

    def encrypt(self, plaintext: bytes, context: bytes) -> bytes:
        plaintext, context = bytes(plaintext), bytes(context)
        nonce = bytes(self._nonce_source(_NONCE))
        if len(nonce) != _NONCE:
            raise SecurityError("bad nonce length")
        ct = self._xor(plaintext, self._keystream(nonce, len(plaintext)))
        return bytes((_VERSION, _ALG)) + nonce + ct + self._tag_of(nonce, context, ct)

    def decrypt(self, blob: bytes, context: bytes) -> bytes:
        blob, context = bytes(blob), bytes(context)
        if len(blob) < _HEADER + _TAG:
            raise DecryptionError("the stored object is too short to be encrypted data")
        if blob[0] != _VERSION or blob[1] != _ALG:
            raise DecryptionError("unknown encryption format")
        nonce, ct, tag = blob[2:_HEADER], blob[_HEADER:-_TAG], blob[-_TAG:]
        if not hmac.compare_digest(tag, self._tag_of(nonce, context, ct)):
            raise DecryptionError("wrong key, wrong object, or the stored data was changed")
        return self._xor(ct, self._keystream(nonce, len(ct)))
