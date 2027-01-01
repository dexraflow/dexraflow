"""Starts the API or a worker with the settings of the environment. Each gets only what it needs: the API never sees `worker.key`."""
from __future__ import annotations

import logging
import os
import signal
from pathlib import Path
from typing import Any

from ..errors import DexraflowError, hide
from ..logs import Masked
from .admin import _need
from .approvals import Journal
from .vault import Opener, Sealer


def _only(local: bool) -> frozenset[str] | None:
    """Which accounts this server may use. A test server needs a list, and one for customers may not have one, so that neither is taken for the other."""
    kind, listed = os.environ.get("DEXRAFLOW_ENVIRONMENT", ""), os.environ.get("DEXRAFLOW_TEST_ACCOUNTS", "")
    if local and not kind:
        if not listed:
            return None
        kind = "test"                           # a list is never ignored
    if kind not in ("test", "production"):
        raise DexraflowError("DX102", "DEXRAFLOW_ENVIRONMENT must be test or production")
    if (kind == "test") != bool(listed):
        raise DexraflowError("DX102", "A test server needs DEXRAFLOW_TEST_ACCOUNTS, and one for customers must not have it",
                             fix="For example DEXRAFLOW_TEST_ACCOUNTS=hubspot:12345678,n8n:n8n.example.com")
    return frozenset(x.strip() for x in listed.split(",") if x.strip()) if listed else None


def _logs() -> None:
    """Every line goes through the same filter as Dexraflow's log file: no key, no email address, and of a web address only its server."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(Masked())
    for name in ("urllib3", "requests"):        # what they warn about holds the whole address of a request
        logging.getLogger(name).setLevel(logging.ERROR)


def _console() -> Any:
    """The login of the console at the login service, or None: then this server has no login for browsers."""
    from .web import Console
    client, secret = (os.environ.get(f"DEXRAFLOW_CONSOLE_CLIENT_{x}", "").strip() for x in ("ID", "SECRET"))
    if bool(client) != bool(secret) or client and not os.environ.get("DEXRAFLOW_LOGIN_ISSUER"):
        raise DexraflowError("DX102", "The console needs DEXRAFLOW_CONSOLE_CLIENT_ID, DEXRAFLOW_CONSOLE_CLIENT_SECRET and DEXRAFLOW_LOGIN_ISSUER")
    if client and client == os.environ.get("DEXRAFLOW_LOGIN_AUDIENCE"):      # what the login service says to a browser would be a login for every program
        raise DexraflowError("DX102", "DEXRAFLOW_LOGIN_AUDIENCE must not be the client id of the console", fix="Give this server a name of its own at the login service.")
    return Console(client, secret) if client else None


def sealer() -> Any:
    """What the API locks other people's keys with: AWS's key service, or the public half of the worker's key. It does not start when it could open them too."""
    if not (key := os.environ.get("DEXRAFLOW_KMS_KEY")):
        return Sealer(Path(_need("DEXRAFLOW_WORKER_PUB")).read_bytes())
    from . import kms
    out = kms.KmsSealer(kms.client(), key)
    out.only_seals()
    return out


def opener() -> Any:
    """What the worker opens them with. DEXRAFLOW_WORKER_KEY can name several files, the newest first and with a colon between: all of them open, and the first one seals.
    With AWS's key service it is only needed for what was sealed before."""
    def files() -> Opener:
        return Opener(*(Path(x).read_bytes() for x in _need("DEXRAFLOW_WORKER_KEY").split(os.pathsep) if x))
    if not (key := os.environ.get("DEXRAFLOW_KMS_KEY")):
        return files()
    from . import kms
    return kms.KmsOpener(kms.client(), key, files() if os.environ.get("DEXRAFLOW_WORKER_KEY") else None)


def hubspot() -> Any:
    """Dexraflow's own app at HubSpot, for connecting with a login there. The API finishes the login with it, and the worker renews it. None without the two settings."""
    number, secret = os.environ.get("DEXRAFLOW_HUBSPOT_CLIENT_ID", ""), os.environ.get("DEXRAFLOW_HUBSPOT_CLIENT_SECRET", "")
    if bool(number) != bool(secret):
        raise DexraflowError("DX102", "DEXRAFLOW_HUBSPOT_CLIENT_ID and DEXRAFLOW_HUBSPOT_CLIENT_SECRET belong together", fix="Set both, or none.")
    from .tokens import App
    return App(number, hide(secret)) if number else None


def api(port: int, local: bool) -> int:
    import uvicorn

    from .api import Settings, create
    from .auth import Logins
    if os.environ.get("DEXRAFLOW_WORKER_KEY"):
        raise DexraflowError("DX102", "The API must not have the worker's key", fix="Remove DEXRAFLOW_WORKER_KEY from its environment.")
    issuer = os.environ.get("DEXRAFLOW_LOGIN_ISSUER", "")
    if issuer and not issuer.startswith("https://"):
        raise DexraflowError("DX102", "DEXRAFLOW_LOGIN_ISSUER must start with https://")
    _logs()
    settings = Settings(_need("DEXRAFLOW_API_DSN"), sealer(), Journal(_need("DEXRAFLOW_JOURNAL")),
                        Logins(issuer, _need("DEXRAFLOW_LOGIN_AUDIENCE"), clients=frozenset(os.environ.get("DEXRAFLOW_LOGIN_CLIENTS", "").replace(",", " ").split())) if issuer else None,
                        os.environ.get("DEXRAFLOW_LOGIN_CLIENT_ID", ""), os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"),
                        public_url=os.environ.get("DEXRAFLOW_PUBLIC_URL") or (f"http://localhost:{port}" if local else ""), console=_console(), hubspot=hubspot(), local=local, only=_only(local))
    # Only this computer can reach it. In a cloud, what ends TLS stands in front of it.
    uvicorn.run(create(settings), host="127.0.0.1", port=port, access_log=False, server_header=False, proxy_headers=False)      # whose word about the sender counts is decided in `web.sender`
    return 0


def egress(port: int) -> int:
    from .egress import Proxy, connected
    _logs()
    with Proxy(("127.0.0.1", port), connected(_need("DEXRAFLOW_EGRESS_DSN"), os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"))) as p:
        p.serve_forever()
    return 0


def worker(local: bool) -> int:
    from ..recovery.together import at_once
    from .worker import Setup, serve
    if not local:                               # a worker for others has one way out
        proxy = _need("DEXRAFLOW_EGRESS")
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            os.environ[name] = proxy
        for name in ("NO_PROXY", "no_proxy"):
            os.environ.pop(name, None)
    _logs()
    setup = Setup(_need("DEXRAFLOW_WORKER_DSN"), Path(_need("DEXRAFLOW_APPROVERS")), Journal(_need("DEXRAFLOW_JOURNAL")), opener(),
                  os.environ.get("DEXRAFLOW_SERVER_SCHEMA", "public"), local=local, only=_only(local), hubspot=hubspot(),
                  engine={"together": at_once} if os.environ.get("DEXRAFLOW_READ_TOGETHER", "").strip() == "1" else {})

    def end(*_: Any) -> None:                   # it ends after the lead it is at
        setup.ending.set()
    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    serve(setup)
    return 0
