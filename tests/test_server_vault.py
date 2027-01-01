"""Other people's keys: what the API can lock and only the worker can open, with a key file and with AWS's key service, and how the worker's key is exchanged."""
import base64
import hashlib
import json
import os

import pytest

pytest.importorskip("cryptography", reason="needs dexraflow[server]")
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

from dexraflow.errors import DexraflowError, mask, own_secrets  # noqa: E402
from dexraflow.server import vault  # noqa: E402
from dexraflow.server.kms import KmsOpener, KmsSealer  # noqa: E402
from dexraflow.server.restore import fingerprint  # noqa: E402
from dexraflow.server.vault import Opener, Sealer, make_key  # noqa: E402

FOR = (1, "n8n", "https://n8n.example.com/api/v1")
SECRETS = {"key": "made-up-reading-key-1", "write_key": "made-up-writing-key-1"}
KEY = "arn:aws:kms:eu-central-1:111122223333:key/made-up"


@pytest.fixture(autouse=True)
def apart():
    """What one test hides is not hidden for the next one."""
    with own_secrets():
        yield


def pair(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    make_key(folder)
    return (folder / "worker.key").read_bytes(), (folder / "worker.pub").read_bytes()


def as_before(public, tenant, service, address, secrets):
    """Sealed by the version that gave its locks no name."""
    return Sealer(public).seal(tenant, service, address, secrets).rsplit(":", 1)[1]


def refused(call):
    with pytest.raises(DexraflowError) as e:
        call()
    return e.value


# ------------------------------------------------------------ the key file
def test_both_keys_of_a_connection_come_out_again_and_are_hidden_at_once(tmp_path):
    private, public = pair(tmp_path, "a")
    sealed = Sealer(public).seal(*FOR, SECRETS)
    with own_secrets():
        assert Opener(private).open(*FOR, sealed) == SECRETS
        assert mask("made-up-reading-key-1 and made-up-writing-key-1") == "*** and ***"
    assert not any(x in sealed for x in SECRETS.values())


def test_the_lock_has_a_name_and_what_was_sealed_before_still_opens(tmp_path):
    private, public = pair(tmp_path, "a")
    assert Sealer(public).seal(*FOR, SECRETS).startswith(f"2:{hashlib.sha256(public).hexdigest()[:8]}:")
    old = as_before(public, *FOR, SECRETS)
    assert ":" not in old and Opener(private).open(*FOR, old) == SECRETS
    assert refused(lambda: Opener(private).open(2, *FOR[1:], old)).reason == "key_does_not_open"


def test_while_the_key_is_exchanged_the_old_one_opens_and_the_new_one_seals(tmp_path):
    (old, old_pub), (new, new_pub) = pair(tmp_path, "old"), pair(tmp_path, "new")
    both, sealed = Opener(new, old), Sealer(old_pub).seal(*FOR, SECRETS)
    assert both.open(*FOR, sealed) == both.open(*FOR, as_before(old_pub, *FOR, SECRETS)) == SECRETS
    again = both.seal(*FOR, SECRETS)
    assert again.startswith(Sealer(new_pub).mark) and Opener(new).open(*FOR, again) == SECRETS
    assert refused(lambda: Opener(new).open(*FOR, sealed)).reason == refused(lambda: Opener(old).open(*FOR, again)).reason == "key_does_not_open"
    renamed = Sealer(new_pub).mark + sealed.rsplit(":", 1)[1]                    # the name of the lock is no key
    assert refused(lambda: both.open(*FOR, renamed)).reason == "key_does_not_open"


# ------------------------------------------------------------ AWS's key service
class Refused(Exception):
    def __init__(self, code):
        super().__init__(f"An error occurred ({code}): User: arn:aws:iam::111122223333:role/made-up")
        self.response = {"Error": {"Code": code, "Message": "the text names arn:aws:iam::111122223333:role/made-up"}}


class KeyService:
    """As strict as AWS's documentation: exactly these parameters, the same context to open as to make, and the key by its name."""

    def __init__(self, keys=(KEY,), may_open=True):
        self.keys, self.may_open, self.down, self.contexts = {k: AESGCM.generate_key(256) for k in keys}, may_open, "", []
        self.trouble = ""                       # only when it is asked to open

    def _bound(self, key, context):
        assert isinstance(context, dict) and context and all(isinstance(x, str) for kv in context.items() for x in kv), context
        self.contexts.append(context)
        if self.down:
            raise Refused(self.down)
        if key not in self.keys:
            raise Refused("NotFoundException")
        return json.dumps(sorted(context.items())).encode()

    def generate_data_key(self, *, KeyId, KeySpec, EncryptionContext):
        assert KeySpec == "AES_256"
        bound, plain, once = self._bound(KeyId, EncryptionContext), os.urandom(32), os.urandom(12)
        blob = json.dumps({"key": KeyId, "text": base64.b64encode(once + AESGCM(self.keys[KeyId]).encrypt(once, plain, bound)).decode()}).encode()
        return {"Plaintext": plain, "CiphertextBlob": blob, "KeyId": KeyId}

    def decrypt(self, *, CiphertextBlob, KeyId, EncryptionContext):
        bound = self._bound(KeyId, EncryptionContext)
        if not self.may_open or self.trouble:
            raise Refused(self.trouble or "AccessDeniedException")
        try:
            blob = json.loads(CiphertextBlob)
            text = base64.b64decode(blob["text"])
        except ValueError:
            raise Refused("InvalidCiphertextException") from None
        if blob["key"] != KeyId:
            raise Refused("IncorrectKeyException")
        try:
            return {"Plaintext": AESGCM(self.keys[KeyId]).decrypt(text[:12], text[12:], bound), "KeyId": KeyId}
        except Exception:
            raise Refused("InvalidCiphertextException") from None


def test_the_key_service_locks_and_opens_and_its_log_names_nobody():
    service = KeyService()
    sealed = KmsSealer(service, KEY).seal(*FOR, SECRETS)
    assert sealed.startswith("k:") and b"made-up-" not in base64.b64decode(sealed[2:]).replace(b"key/made-up", b"")
    with own_secrets():
        assert KmsOpener(service, KEY).open(*FOR, sealed) == SECRETS and mask("made-up-reading-key-1") == "***"
    opener = KmsOpener(service, KEY)
    assert opener.open(*FOR, opener.seal(*FOR, SECRETS)) == SECRETS
    want = {"dexraflow": "1", "for": hashlib.sha256(vault._what_for(*FOR)).hexdigest()}
    assert all(c == want for c in service.contexts) and not hasattr(KmsSealer(service, KEY), "open")


@pytest.mark.parametrize("where", [(2, *FOR[1:]), (1, "hubspot", FOR[2]), (1, "n8n", "https://evil.example.com/api/v1")])
def test_a_text_from_the_key_service_does_not_open_for_anybody_else(where):
    service = KeyService()
    sealed = KmsSealer(service, KEY).seal(*FOR, SECRETS)
    assert refused(lambda: KmsOpener(service, KEY).open(*where, sealed)).reason == "key_does_not_open"


def test_the_text_itself_is_bound_too_not_only_its_data_key(monkeypatch):
    """An AWS that forgot about the context: the second lock still holds."""
    service = KeyService()
    sealed = KmsSealer(service, KEY).seal(*FOR, SECRETS)
    monkeypatch.setattr(KmsSealer, "_context", staticmethod(lambda what_for: service.contexts[0]))
    assert KmsOpener(service, KEY).open(*FOR, sealed) == SECRETS
    assert refused(lambda: KmsOpener(service, KEY).open(2, *FOR[1:], sealed)).reason == "key_does_not_open"


def test_a_changed_or_cut_text_and_the_wrong_key_open_nothing():
    service = KeyService((KEY, KEY + "-2"))
    sealed = KmsSealer(service, KEY).seal(*FOR, SECRETS)
    raw = base64.b64decode(sealed[2:])
    changed = ["k:" + base64.b64encode(x).decode() for x in (raw[:-1] + bytes([raw[-1] ^ 1]), raw[:40], raw[:1], b"", b"\0\0" + raw, b"\xff\xff" + raw[2:])]
    for text in (*changed, "k:not base64", "2:00000000:AAAA", "AAAA", ""):
        assert refused(lambda: KmsOpener(service, KEY).open(*FOR, text)).reason == "key_does_not_open", text[:20]
    assert refused(lambda: KmsOpener(service, KEY + "-2").open(*FOR, sealed)).reason == "key_does_not_open"


@pytest.mark.parametrize("code", ["KMSInternalException", "ThrottlingException", "AccessDeniedException", "DisabledException"])
def test_a_key_service_that_is_down_does_not_look_like_a_wrong_key(code):
    """Otherwise a customer would be asked to connect again, and nothing would be wrong with the connection."""
    service = KeyService()
    sealed = KmsSealer(service, KEY).seal(*FOR, SECRETS)
    service.down = code
    for call in (lambda: KmsOpener(service, KEY).open(*FOR, sealed), lambda: KmsSealer(service, KEY).seal(*FOR, SECRETS)):
        e = refused(call)
        assert e.code == "DX502" and e.reason == "key_service" and code in str(e) and "arn:" not in str(e)


def test_aws_own_errors_are_understood():
    exceptions = pytest.importorskip("botocore.exceptions", reason="needs dexraflow[aws]")

    class Broken:
        def __init__(self, e):
            self.e = e

        def decrypt(self, **kw):
            raise self.e
    sealed = KmsSealer(KeyService(), KEY).seal(*FOR, SECRETS)
    for e, code in ((exceptions.ClientError({"Error": {"Code": "InvalidCiphertextException", "Message": ""}}, "Decrypt"), "DX102"), (exceptions.ClientError({"Error": {"Code": "KMSInternalException", "Message": ""}}, "Decrypt"), "DX502"),
                    (exceptions.EndpointConnectionError(endpoint_url="https://kms.example.com"), "DX502"), (exceptions.NoCredentialsError(), "DX502")):
        assert refused(lambda: KmsOpener(Broken(e), KEY).open(*FOR, sealed)).code == code


def test_from_the_key_file_to_the_key_service(tmp_path):
    private, public = pair(tmp_path, "a")
    old, opener = Sealer(public).seal(*FOR, SECRETS), KmsOpener(KeyService(), KEY, Opener(private))
    assert opener.open(*FOR, old) == SECRETS and opener.seal(*FOR, SECRETS).startswith("k:")


# ------------------------------------------------------------ how the programs start
@pytest.fixture
def start(tmp_path, monkeypatch):
    """The settings of a server, and what its programs were started with."""
    from dexraflow.server import kms, run, worker
    uvicorn = pytest.importorskip("uvicorn", reason="needs dexraflow[server]")
    make_key(tmp_path)
    for name in ("DEXRAFLOW_WORKER_KEY", "DEXRAFLOW_KMS_KEY", "DEXRAFLOW_LOGIN_ISSUER", "DEXRAFLOW_ENVIRONMENT", "DEXRAFLOW_TEST_ACCOUNTS", "DEXRAFLOW_HUBSPOT_CLIENT_ID", "DEXRAFLOW_HUBSPOT_CLIENT_SECRET", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"DEXRAFLOW_API_DSN": "dbname=none", "DEXRAFLOW_WORKER_DSN": "dbname=none", "DEXRAFLOW_WORKER_PUB": str(tmp_path / "worker.pub"), "DEXRAFLOW_JOURNAL": str(tmp_path / "journal"), "DEXRAFLOW_APPROVERS": str(tmp_path / "approvers.json")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(run.Guard, "start", lambda self: ("made-up", "local"))
    started, service = [], KeyService()
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app.app))
    monkeypatch.setattr("dexraflow.server.api.create", lambda settings: settings)
    monkeypatch.setattr(worker, "serve", started.append)
    monkeypatch.setattr(run.signal, "signal", lambda *a: None)
    monkeypatch.setattr(kms, "client", lambda: service)
    return run, started, service, tmp_path


def test_the_api_does_not_start_with_the_workers_key(start, monkeypatch):
    run, started, _, folder = start
    assert run.api(8710, True) == 0 and started[0].local is True and started[0].only is None        # as it is
    monkeypatch.setenv("DEXRAFLOW_WORKER_KEY", str(folder / "worker.key"))
    assert "must not have the worker's key" in str(refused(lambda: run.api(8710, True))) and len(started) == 1


def test_the_api_does_not_start_when_aws_lets_it_open_keys(start, monkeypatch):
    run, started, service, _ = start
    monkeypatch.setenv("DEXRAFLOW_KMS_KEY", KEY)
    assert "can open the customers' keys" in str(refused(lambda: run.api(8710, True)))
    service.trouble = "KMSInternalException"                                    # nobody knows, so it does not start either
    assert refused(lambda: run.api(8710, True)).code == "DX502" and not started
    service.trouble, service.may_open = "", False
    assert run.api(8710, True) == 0 and isinstance(started[0].sealer, KmsSealer)


def test_the_worker_names_the_key_that_it_locks_with(start, monkeypatch):
    """Not another one that is set too: it locks each login that it renews, and nobody could open that later."""
    run, started, _, folder = start
    pair(folder, "new")
    monkeypatch.setenv("DEXRAFLOW_WORKER_PUB", str(folder / "new" / "worker.pub"))
    monkeypatch.setenv("DEXRAFLOW_WORKER_KEY", str(folder / "worker.key"))
    assert run.worker(True) == 0 and started[0].guard._key == started[0].opener.name == fingerprint((folder / "worker.pub").read_bytes())
    monkeypatch.setenv("DEXRAFLOW_KMS_KEY", KEY)
    assert run.worker(True) == 0 and started[1].guard._key == fingerprint(KEY.encode())


def test_a_worker_takes_the_new_key_and_the_old_one(start, monkeypatch):
    run, started, _, folder = start
    new, new_pub = pair(folder, "new")
    monkeypatch.setenv("DEXRAFLOW_WORKER_KEY", os.pathsep.join([str(folder / "new" / "worker.key"), str(folder / "worker.key")]))
    assert run.worker(True) == 0
    opener = started[0].opener
    assert opener.open(*FOR, Sealer((folder / "worker.pub").read_bytes()).seal(*FOR, SECRETS)) == SECRETS and opener.mark == Sealer(new_pub).mark
    monkeypatch.setenv("DEXRAFLOW_KMS_KEY", KEY)
    assert run.worker(True) == 0 and isinstance(started[1].opener, KmsOpener)
    assert started[1].opener.open(*FOR, Sealer(new_pub).seal(*FOR, SECRETS)) == SECRETS


def test_aws_library_is_asked_for_only_with_a_key_and_needs_a_region(monkeypatch):
    import sys

    from dexraflow.server import kms
    made = {}
    config = pytest.importorskip("botocore.config", reason="needs dexraflow[aws]")
    fake = type(sys)("boto3")
    fake.client = lambda name, **kw: made.update(name=name, **kw) or "the client"
    monkeypatch.setitem(sys.modules, "boto3", fake)
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    assert "AWS_REGION" in str(refused(kms.client))
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    assert kms.client() == "the client" and made["name"] == "kms" and made["region_name"] == "eu-central-1"
    assert isinstance(made["config"], config.Config) and made["config"].proxies == {}        # not through the worker's way out
    monkeypatch.setitem(sys.modules, "boto3", None)
    assert "dexraflow[server,aws]" in refused(kms.client).fix
