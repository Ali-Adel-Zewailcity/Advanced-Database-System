"""Encryption hooks: the interface the object store calls to protect object contents.

A hook turns plaintext into an opaque blob and back.  Every call carries a *context*: bytes that
identify the object (its page id and tag).  A hook must bind the context to the blob, so a blob
copied from one object into another fails to decrypt.

Scope: hooks protect object contents against someone who only has the files.  Table and index
pages are not encrypted.  The key belongs to the application and is never stored in the database;
only a short key-check value (see `key_check`) is, so a wrong key is noticed before any object
is read.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Optional

from ..errors import DecryptionError


class EncryptionHook(ABC):
    name = "base"
    encrypting = True          # False: the hook leaves data unchanged (no protection)

    @abstractmethod
    def encrypt(self, plaintext: bytes, context: bytes) -> bytes:
        """Return the blob that is stored for `plaintext`."""

    @abstractmethod
    def decrypt(self, blob: bytes, context: bytes) -> bytes:
        """Return the plaintext; `DecryptionError` for a wrong key, wrong context or changed data."""

    def key_check(self) -> Optional[bytes]:
        """A short value derived from the key that proves it is the right one without revealing it."""
        return None


class NoEncryption(EncryptionHook):
    name = "none"
    encrypting = False

    def encrypt(self, plaintext: bytes, context: bytes) -> bytes:
        return bytes(plaintext)

    def decrypt(self, blob: bytes, context: bytes) -> bytes:
        return bytes(blob)


class CallbackEncryptionHook(EncryptionHook):
    """Plug in a vetted cipher (for example AES-GCM from a third-party library).

    `encrypt_fn(plaintext, context) -> blob` and `decrypt_fn(blob, context) -> plaintext`; the context
    should be used as the cipher's associated data.  Any exception from `decrypt_fn` becomes a
    `DecryptionError`.
    """

    def __init__(self, encrypt_fn: Callable[[bytes, bytes], bytes],
                 decrypt_fn: Callable[[bytes, bytes], bytes], name: str = "callback",
                 key_check: Optional[bytes] = None):
        self._enc, self._dec, self.name, self._kc = encrypt_fn, decrypt_fn, name, key_check

    def encrypt(self, plaintext: bytes, context: bytes) -> bytes:
        return bytes(self._enc(bytes(plaintext), bytes(context)))

    def decrypt(self, blob: bytes, context: bytes) -> bytes:
        try:
            return bytes(self._dec(bytes(blob), bytes(context)))
        except DecryptionError:
            raise
        except Exception as e:  # noqa: BLE001
            raise DecryptionError(f"cannot decrypt the object: {e}") from None

    def key_check(self) -> Optional[bytes]:
        return self._kc
