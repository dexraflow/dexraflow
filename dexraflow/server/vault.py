"""Other people's keys. The API can put one in, and only the worker can take it out.

Each key is encrypted with a key of its own, which is then locked with the public half of the worker's key. What it is for goes
into the lock: the customer, the service and the address. A sealed key that is copied to another customer, or that suddenly
belongs to another address, does not open.

Here the worker's key is a file. In a cloud its place is taken by the key service, with the same two halves (`kms.py`).

A sealed key begins with the name of its lock, `2:<8 letters>:`, so that the worker's key can be exchanged: for a while the worker has
the new and the old one, and `dexraflow-server reseal` locks everything anew. What was sealed before had no name, and still opens.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..errors import DexraflowError, hide

_RAW = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _what_for(tenant: int, service: str, address: str) -> bytes:
    return json.dumps(["dexraflow", 1, tenant, service, address]).encode()


def _locks(shared: bytes, one: bytes, other: bytes) -> AESGCM:
    return AESGCM(HKDF(hashes.SHA256(), 32, None, b"dexraflow sealed key 1" + one + other).derive(shared))


def does_not_open(service: str) -> DexraflowError:
    return DexraflowError("DX102", f"The stored key for {service} does not open", "It was made for another customer, service or address, for another server, or it was changed.",
                          "Connect the service again.", reason="key_does_not_open")


def given(secrets: dict[str, str]) -> dict[str, str]:
    for secret in secrets.values():
        hide(secret)                                    # from here on it is removed from every message and log
    return secrets


class Sealer:
    """What the API has."""

    def __init__(self, public: bytes):
        self._public = X25519PublicKey.from_public_bytes(public)
        self.name = hashlib.sha256(public).hexdigest()[:8]          # as the journal names it too (`restore.fingerprint`)
        self.mark = f"2:{self.name}:"

    def seal(self, tenant: int, service: str, address: str, secrets: dict[str, str]) -> str:
        once, what_for = X25519PrivateKey.generate(), _what_for(tenant, service, address)
        mine, data_key, n1, n2 = once.public_key().public_bytes(*_RAW), AESGCM.generate_key(256), os.urandom(12), os.urandom(12)
        locked = _locks(once.exchange(self._public), mine, self._public.public_bytes(*_RAW)).encrypt(n1, data_key, what_for)
        return self.mark + base64.b64encode(mine + n1 + locked + n2 + AESGCM(data_key).encrypt(n2, json.dumps(secrets).encode(), what_for)).decode()


class Opener(Sealer):
    """What only the worker has. It seals too: a login that was renewed has to be stored again. `older` keys only open, until everything is locked anew."""

    def __init__(self, private: bytes, *older: bytes):
        keys = [X25519PrivateKey.from_private_bytes(k) for k in (private, *older)]
        super().__init__(keys[0].public_key().public_bytes(*_RAW))
        self._keys = {Sealer(k.public_key().public_bytes(*_RAW)).mark: k for k in keys}

    def open(self, tenant: int, service: str, address: str, sealed: str) -> dict[str, str]:
        mark, _, text = sealed.rpartition(":")
        fitting = [self._keys[mark + ":"]] if mark and mark + ":" in self._keys else [] if mark else list(self._keys.values())      # before there were names, there was one key
        for private in fitting:
            try:
                raw, what_for = base64.b64decode(text, validate=True), _what_for(tenant, service, address)
                theirs, n1, locked, n2, rest = raw[:32], raw[32:44], raw[44:92], raw[92:104], raw[104:]
                shared = private.exchange(X25519PublicKey.from_public_bytes(theirs))
                data_key = _locks(shared, theirs, private.public_key().public_bytes(*_RAW)).decrypt(n1, locked, what_for)
                return given(json.loads(AESGCM(data_key).decrypt(n2, rest, what_for)))
            except (InvalidTag, ValueError):
                continue
        raise does_not_open(service)


def public_half(private: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(private).public_key().public_bytes(*_RAW)


def make_key(folder: Path) -> None:
    """`worker.key` for the worker alone, and `worker.pub` for the API."""
    folder.mkdir(mode=0o700, exist_ok=True)
    private = X25519PrivateKey.generate()
    fd = os.open(folder / "worker.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
    (folder / "worker.pub").write_bytes(private.public_key().public_bytes(*_RAW))
