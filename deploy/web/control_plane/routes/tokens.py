"""Console token administration and staging initialization."""

from __future__ import annotations

import hashlib
import hmac
import os

from ..errors import StoreError
from .request import Request

# SHA-256 of the one-time staging bootstrap secret (only active when WEB_ENV == "staging" and 0 tokens exist).
STAGING_BOOTSTRAP_SHA256 = "f81f0809c9502b67d6b67fdd98a53be8a67f7031c8e4d0d27a49e207509d7dbb"


def list_tokens(req: Request) -> None:
    req.require_token_manager()
    req.send_json(200, {"tokens": req.store.list_tokens()})


def bootstrap(req: Request) -> None:
    if os.environ.get("WEB_ENV") != "staging":
        raise StoreError("not_found", f"unknown POST {req.path}", status=404)
    req.plane._read_body(req.handler)
    supplied = (req.handler.headers.get("X-Goldbach-Bootstrap") or "").strip()
    supplied_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    if not supplied or not hmac.compare_digest(supplied_hash, STAGING_BOOTSTRAP_SHA256):
        raise StoreError("invalid_bootstrap_secret", "invalid bootstrap secret", status=403)
    with req.store._lock:
        cnt = req.store._conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0]
    if cnt > 0:
        raise StoreError("already_bootstrapped", "tokens already exist", status=403)
    admin_tok = req.store.issue_token(
        "staging-admin",
        ["admin", "priority_queue", "publish", "submit", "super_admin"],
        label="staging-bootstrap-admin",
        issued_by="bootstrap",
    )
    worker_tok = req.store.issue_token(
        "staging-worker", ["worker"], label="staging-bootstrap-worker", issued_by="bootstrap"
    )
    req.send_json(201, {"admin": admin_tok, "worker": worker_tok})


def issue_token(req: Request) -> None:
    actor = req.require_token_manager()
    body = req.read_json()
    res = req.store.issue_token(
        handle=str(body.get("handle", "")),
        scopes=body.get("scopes") or ["submit"],
        label=str(body.get("label", "")),
        ttl_seconds=body.get("ttl_seconds"),
        issued_by=actor["handle"],
    )
    req.send_json(201, res)


def revoke_token(req: Request, token_id: str) -> None:
    actor = req.require_token_manager()
    req.plane._read_body(req.handler)
    ok = req.store.revoke_token(token_id, revoked_by=actor["handle"])
    req.send_json(200, {"revoked": ok, "token_id": token_id})


def update_scopes(req: Request, token_id: str) -> None:
    actor = req.require_token_manager()
    body = req.read_json()
    raw_scopes = body.get("scopes")
    if not isinstance(raw_scopes, list) or not raw_scopes:
        raise StoreError("invalid_scopes", "scopes must be a non-empty list")
    res = req.store.update_token_scopes(
        token_id,
        [str(s) for s in raw_scopes],
        updated_by=actor["handle"],
    )
    req.send_json(200, res)
