"""Other people's keys, locked by AWS's key service in place of the worker's key file (`vault.py`). No program ever holds the key that opens them.

The API's role may ask for a new data key, and the worker's role may also have one opened: `kms:GenerateDataKey` for both, `kms:Decrypt`
for the worker alone. Each question names the key, and what the secret is for: AWS binds that to the data key, writes it into its own log
and refuses any other. A log is read by many, so it holds only a hash.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..errors import DexraflowError
from .vault import Opener, _what_for, does_not_open, given

NOT_OURS = ("InvalidCiphertextException", "IncorrectKeyException")      # everything else is no word about the sealed text


def client() -> Any:
    """AWS's own library, with the login that the computer has there. It does not go through the worker's way out: the key service is inside of the network."""
    try:
        import boto3
        from botocore.config import Config
    except ImportError as e:
        raise DexraflowError("DX102", "The key service of AWS needs the package boto3", fix='Install it: pip install "dexraflow[server,aws]"') from e
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not region:
        raise DexraflowError("DX102", "AWS_REGION is not set", fix="Name the region of DEXRAFLOW_KMS_KEY.")
    return boto3.client("kms", region_name=region, config=Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 3, "mode": "standard"}, proxies={}))


def _word(e: Exception) -> str:
    """AWS's name for what is wrong. Its text can name the account and the role, so it is not passed on."""
    said = getattr(e, "response", None)
    return str(((said or {}).get("Error") or {}).get("Code") or type(e).__name__)


def _unavailable(e: Exception) -> DexraflowError:
    return DexraflowError("DX502", f"The key service did not answer as expected ({_word(e)})", "It cannot be reached, is limiting requests, or does not allow this.", "Try again. If it stays, whoever runs this server has to look at it.", reason="key_service")


class KmsSealer:
    """What the API has."""
    mark = "k:"                                 # the same for every key: whether it is this one shows only when it is opened (`tokens.reseal`)

    def __init__(self, client: Any, key: str):
        self._client, self._key = client, key
        self.name = hashlib.sha256(key.encode()).hexdigest()[:8]    # as the journal names it (`admin.worker_key`)

    @staticmethod
    def _context(what_for: bytes) -> dict[str, str]:
        return {"dexraflow": "1", "for": hashlib.sha256(what_for).hexdigest()}

    def _new(self, what_for: bytes) -> tuple[bytes, bytes]:
        """(a data key, the same one locked)."""
        try:
            made = self._client.generate_data_key(KeyId=self._key, KeySpec="AES_256", EncryptionContext=self._context(what_for))
        except Exception as e:                  # noqa: BLE001  boto3 makes its classes as it goes, and its texts are not for others
            raise _unavailable(e) from e
        return made["Plaintext"], made["CiphertextBlob"]

    def seal(self, tenant: int, service: str, address: str, secrets: dict[str, str]) -> str:
        what_for, once = _what_for(tenant, service, address), os.urandom(12)
        data_key, locked = self._new(what_for)
        return self.mark + base64.b64encode(len(locked).to_bytes(2, "big") + locked + once + AESGCM(data_key).encrypt(once, json.dumps(secrets).encode(), what_for)).decode()

    def only_seals(self) -> None:
        """For the start of the API: it asks AWS to open a data key, and has to be refused. What a setting or a policy says is not looked at: only what happens counts."""
        what_for = _what_for(0, "nobody", "a trial at the start of the API")
        _, locked = self._new(what_for)
        try:
            self._client.decrypt(CiphertextBlob=locked, KeyId=self._key, EncryptionContext=self._context(what_for))
        except Exception as e:                  # noqa: BLE001
            if _word(e) == "AccessDeniedException":
                return
            raise _unavailable(e) from e        # nobody knows, so it does not start
        raise DexraflowError("DX102", "The API can open the customers' keys", "Its role at AWS is allowed kms:Decrypt for DEXRAFLOW_KMS_KEY. Only the worker's may be.", "Take kms:Decrypt from the role of the API.")


class KmsOpener(KmsSealer):
    """What only the worker has. `before` opens what was sealed with a key file, until `dexraflow-server reseal` was run for every customer."""

    def __init__(self, client: Any, key: str, before: Opener | None = None):
        super().__init__(client, key)
        self._before = before

    def open(self, tenant: int, service: str, address: str, sealed: str) -> dict[str, str]:
        if not sealed.startswith(self.mark):
            if self._before is None:
                raise does_not_open(service)
            return self._before.open(tenant, service, address, sealed)
        what_for = _what_for(tenant, service, address)
        try:
            raw = base64.b64decode(sealed[len(self.mark):], validate=True)
            end = 2 + int.from_bytes(raw[:2], "big")
            locked, once, rest = raw[2:end], raw[end:end + 12], raw[end + 12:]
            if not locked or len(once) < 12:
                raise ValueError("cut off")
        except ValueError as e:
            raise does_not_open(service) from e
        try:
            data_key = self._client.decrypt(CiphertextBlob=locked, KeyId=self._key, EncryptionContext=self._context(what_for))["Plaintext"]
        except Exception as e:                  # noqa: BLE001
            raise (does_not_open(service) if _word(e) in NOT_OURS else _unavailable(e)) from e
        try:
            return given(json.loads(AESGCM(data_key).decrypt(once, rest, what_for)))
        except (InvalidTag, ValueError) as e:
            raise does_not_open(service) from e
