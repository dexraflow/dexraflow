"""Inbound webhook: accept a lead as JSON from any form tool or automation.

    POST /hooks/lead
    X-Dexraflow-Secret: <LEAD_WEBHOOK_SECRET>
    {"email": "...", "name": "...", "source": "...", "submitted_at": "...", "fields": {...}}

The lead is stored and then goes through the same four checks as a HubSpot form lead,
starting with "no contact after 15 minutes". `accept()` is the whole endpoint as a plain
function; `make_wsgi_app()` wraps it for any WSGI server. Run it with: python -m dexraflow.webhook
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

log = logging.getLogger("dexraflow.webhook")

MAX_BODY_BYTES = 16 * 1024
SECRET_ENV = "LEAD_WEBHOOK_SECRET"
SECRET_HEADER = "X-Dexraflow-Secret"
ALLOWED_KEYS = {"email", "name", "source", "submitted_at", "fields"}
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,185}\.[A-Za-z]{2,24}$")
FIELD_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,40}$")
MAX_FIELDS, MAX_VALUE_LEN = 20, 500


class Rejected(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message
        super().__init__(message)


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Rejected(400, f"'{name}' must be a non-empty string")
    if len(value) > limit:
        raise Rejected(400, f"'{name}' is longer than {limit} characters")
    return value.strip()


def parse_lead(body: bytes, now: datetime) -> dict:
    """Validate the JSON body. Returns {email, name, source, submitted_at, fields}."""
    if len(body) > MAX_BODY_BYTES:
        raise Rejected(413, f"body is larger than {MAX_BODY_BYTES} bytes")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Rejected(400, "body is not valid JSON")
    if not isinstance(data, dict):
        raise Rejected(400, "body must be a JSON object")
    unknown = sorted(set(data) - ALLOWED_KEYS)
    if unknown:
        raise Rejected(400, f"unknown field(s): {', '.join(unknown)}. Put extra values under 'fields'")
    email = _text(data.get("email"), "email", 254).lower()
    if not EMAIL_RE.match(email):
        raise Rejected(400, "'email' is not a valid email address")
    name = _text(data["name"], "name", 200) if data.get("name") is not None else ""
    source = _text(data["source"], "source", 100) if data.get("source") is not None else "Webhook"
    submitted = now
    if data.get("submitted_at") is not None:
        raw = _text(data["submitted_at"], "submitted_at", 40)
        try:
            submitted = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise Rejected(400, "'submitted_at' must be an ISO 8601 time, for example 2026-11-27T09:30:00Z")
        if submitted.tzinfo is None:
            submitted = submitted.replace(tzinfo=timezone.utc)
        if submitted > now + timedelta(minutes=5):
            raise Rejected(400, "'submitted_at' is in the future")
        if submitted < now - timedelta(days=30):
            raise Rejected(400, "'submitted_at' is more than 30 days old")
    fields = data.get("fields") or {}
    if not isinstance(fields, dict) or len(fields) > MAX_FIELDS:
        raise Rejected(400, f"'fields' must be an object with at most {MAX_FIELDS} entries")
    clean: dict[str, str] = {}
    for k, v in fields.items():
        if not isinstance(k, str) or not FIELD_KEY_RE.match(k):
            raise Rejected(400, "keys in 'fields' may only use letters, digits and underscores (max 40)")
        if isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise Rejected(400, f"fields.{k} must be a string or a number")
        if len(str(v)) > MAX_VALUE_LEN:
            raise Rejected(400, f"fields.{k} is longer than {MAX_VALUE_LEN} characters")
        clean[k] = str(v)
    return {"email": email, "name": name, "source": source, "submitted_at": submitted, "fields": clean}


def accept(secret_header: str | None, body: bytes, store: Any, account_id: int | str,
           now: datetime | None = None) -> tuple[int, dict]:
    """The endpoint. Returns (HTTP status, JSON body). Never echoes lead data back."""
    expected = os.environ.get(SECRET_ENV, "")
    if not expected:
        return 503, {"error": f"the lead webhook is off: set {SECRET_ENV}"}
    if not secret_header or not hmac.compare_digest(secret_header.encode(), expected.encode()):
        return 401, {"error": f"missing or wrong {SECRET_HEADER} header"}
    now = now or datetime.now(timezone.utc)
    try:
        lead = parse_lead(body, now)
    except Rejected as e:
        return e.status, {"error": e.message}
    key = f"{account_id}:{lead['email']}"
    try:
        if store.get_lead(key):
            return 200, {"status": "duplicate", "detail": "this email is already being followed"}
        first, _, last = lead["name"].partition(" ")
        fields = {**lead["fields"], **({"firstname": first} if first else {}), **({"lastname": last} if last else {})}
        store.upsert_lead({"lead_key": key, "account_id": str(account_id), "email": lead["email"],
                           "source": lead["source"], "submitted_at": lead["submitted_at"].isoformat(),
                           "started_at": lead["submitted_at"].isoformat(), "origin": "webhook", "fields": fields})
    except Exception as e:   # storage is not reachable or not ready
        log.error("webhook lead could not be stored: %s", type(e).__name__)
        return 503, {"error": "storage is not ready, so the lead was not accepted. Try again shortly"}
    log.info("webhook lead accepted from source %r", lead["source"])
    return 202, {"status": "accepted"}


def make_wsgi_app(store_factory: Callable[[], Any], account_id: int | str) -> Callable:
    """A minimal WSGI app serving POST /hooks/lead (and nothing else)."""
    def app(environ: dict, start_response: Callable) -> list[bytes]:
        def reply(status: int, payload: dict) -> list[bytes]:
            out = json.dumps(payload).encode()
            phrase = {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
                      405: "Method Not Allowed", 413: "Payload Too Large", 503: "Service Unavailable"}.get(status, "")
            start_response(f"{status} {phrase}", [("Content-Type", "application/json"), ("Content-Length", str(len(out)))])
            return [out]
        if environ.get("PATH_INFO") != "/hooks/lead":
            return reply(404, {"error": "not found"})
        if environ.get("REQUEST_METHOD") != "POST":
            return reply(405, {"error": "use POST"})
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            return reply(413, {"error": f"body is larger than {MAX_BODY_BYTES} bytes"})
        body = environ["wsgi.input"].read(min(length, MAX_BODY_BYTES + 1)) if length else b""
        status, payload = accept(environ.get("HTTP_X_DEXRAFLOW_SECRET"), body, store_factory(), account_id)
        return reply(status, payload)
    return app


def main() -> None:
    """python -m dexraflow.webhook: serve POST /hooks/lead on WEBHOOK_HOST (default 127.0.0.1, this
    computer only) and WEBHOOK_PORT (default 8010)."""
    from wsgiref.simple_server import make_server

    from .storage import open_storage
    from .util import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = os.environ.get("WEBHOOK_HOST") or "127.0.0.1"
    port = int(os.environ.get("WEBHOOK_PORT") or 8010)
    storage = open_storage()
    account = os.environ.get("HUBSPOT_PORTAL_ID") or os.environ.get("DEXRAFLOW_ACCOUNT_ID") or "default"
    print(f"Lead webhook: POST http://{host}:{port}/hooks/lead"
          + (" (reachable only from this computer; WEBHOOK_HOST changes that)" if host == "127.0.0.1" else ""))
    make_server(host, port, make_wsgi_app(lambda: storage, account)).serve_forever()


if __name__ == "__main__":
    main()
