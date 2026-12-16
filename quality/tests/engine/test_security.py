"""Encryption hooks: round trips, wrong key, tampering, context binding, key checks."""
import time

import pytest

from coredb.errors import DecryptionError, SecurityError
from coredb.security import AuthenticatedStreamHook, CallbackEncryptionHook, NoEncryption

KEY = bytes(range(32))
CTX = b"object-1"


def hook(key=KEY, **kw):
    return AuthenticatedStreamHook(key, **kw)


@pytest.mark.parametrize("n", [0, 1, 15, 16, 31, 32, 33, 255, 4096, 100_000])
def test_round_trip(n):
    data = bytes((i * 7 + 3) % 256 for i in range(n))
    h = hook()
    blob = h.encrypt(data, CTX)
    assert h.decrypt(blob, CTX) == data
    assert len(blob) == n + 2 + 16 + 32


def test_ciphertext_hides_the_plaintext_and_differs_every_time():
    h = hook()
    data = b"SECRET-IMAGE-BYTES" * 50
    a, b = h.encrypt(data, CTX), h.encrypt(data, CTX)
    assert a != b                                   # fresh nonce
    assert b"SECRET" not in a
    assert len(set(a[18:-32])) > 100                # looks random, not repeated blocks of the plaintext


def test_deterministic_with_an_injected_nonce_source():
    h = hook(nonce_source=lambda n: bytes(n))
    assert h.encrypt(b"abc", CTX) == h.encrypt(b"abc", CTX)
    with pytest.raises(SecurityError):
        hook(nonce_source=lambda n: b"short").encrypt(b"x", CTX)


def test_wrong_key_or_context_is_rejected():
    blob = hook().encrypt(b"payload", CTX)
    with pytest.raises(DecryptionError):
        hook(bytes(reversed(KEY))).decrypt(blob, CTX)
    with pytest.raises(DecryptionError):
        hook().decrypt(blob, b"object-2")            # a blob moved to another object
    with pytest.raises(DecryptionError):
        hook().decrypt(blob, CTX + b"\x00")
    with pytest.raises(DecryptionError):
        hook().decrypt(blob, b"")


def test_every_changed_byte_is_detected():
    h = hook()
    blob = bytearray(h.encrypt(b"x" * 70, CTX))
    for i in range(len(blob)):                      # header, nonce, ciphertext and tag alike
        bad = bytearray(blob)
        bad[i] ^= 0x01
        with pytest.raises(DecryptionError):
            h.decrypt(bytes(bad), CTX)


def test_truncated_or_extended_blobs_are_rejected():
    h = hook()
    blob = h.encrypt(b"y" * 40, CTX)
    for bad in (b"", blob[:10], blob[:-1], blob[1:], blob + b"\x00"):
        with pytest.raises(DecryptionError):
            h.decrypt(bad, CTX)


def test_context_is_length_prefixed():
    """Moving a byte between the context and the data must not produce a valid blob."""
    h = hook(nonce_source=lambda n: bytes(n))
    a = h.encrypt(b"BC", b"A")
    with pytest.raises(DecryptionError):
        h.decrypt(a, b"AB")


def test_key_rules_and_key_check():
    with pytest.raises(SecurityError):
        AuthenticatedStreamHook(b"short")
    with pytest.raises(SecurityError):
        AuthenticatedStreamHook("not bytes")          # type: ignore[arg-type]
    assert hook().key_check() == hook().key_check() and len(hook().key_check()) == 16
    assert hook().key_check() != hook(bytes(reversed(KEY))).key_check()
    assert hook().key_check() not in hook().encrypt(b"", CTX)


def test_passphrase_derivation():
    a = AuthenticatedStreamHook.from_passphrase("correct horse", b"salt-1234", iterations=1000)
    b = AuthenticatedStreamHook.from_passphrase("correct horse", b"salt-1234", iterations=1000)
    c = AuthenticatedStreamHook.from_passphrase("correct horse", b"salt-5678", iterations=1000)
    d = AuthenticatedStreamHook.from_passphrase("battery staple", b"salt-1234", iterations=1000)
    assert b.decrypt(a.encrypt(b"hi", CTX), CTX) == b"hi"
    assert a.key_check() == b.key_check() != c.key_check() != d.key_check()
    with pytest.raises(DecryptionError):
        c.decrypt(a.encrypt(b"hi", CTX), CTX)
    with pytest.raises(SecurityError):
        AuthenticatedStreamHook.from_passphrase("pw", b"short")


def test_no_encryption_is_a_pass_through():
    h = NoEncryption()
    assert h.encrypting is False and h.encrypt(b"abc", CTX) == b"abc" and h.decrypt(b"abc", CTX) == b"abc"
    assert h.key_check() is None


def test_callback_hook_plugs_in_another_cipher_and_maps_failures():
    def enc(data, ctx):
        return ctx + bytes(b ^ 0x5A for b in data)

    def dec(blob, ctx):
        if not blob.startswith(ctx):
            raise ValueError("wrong context")
        return bytes(b ^ 0x5A for b in blob[len(ctx):])

    h = CallbackEncryptionHook(enc, dec, name="xor-demo", key_check=b"kc")
    assert h.name == "xor-demo" and h.key_check() == b"kc" and h.encrypting
    assert h.decrypt(h.encrypt(b"data", b"c1"), b"c1") == b"data"
    with pytest.raises(DecryptionError):
        h.decrypt(h.encrypt(b"data", b"c1"), b"c2")


def test_one_megabyte_is_encrypted_quickly():
    h = hook()
    data = bytes(1 << 20)
    t = time.perf_counter()
    assert h.decrypt(h.encrypt(data, CTX), CTX) == data
    assert time.perf_counter() - t < 5
