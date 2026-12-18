"""Verify a user's one-time account-link challenge against a GitHub-owned gist."""

import http.client
import json
import logging
import re
import secrets
import sqlite3
if __package__:
    from .web import http_pool
    from .web.three_db_guard import connect_service
else:
    from web import http_pool
    from web.three_db_guard import connect_service
import time
import urllib.error
import urllib.request
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Lock, RLock
from urllib.parse import urlencode, urlsplit

_DEVICE_LOCKS_GUARD = Lock()
_DEVICE_LOCKS = {}


def _device_lock(path):
    key = str(Path(path).resolve())
    with _DEVICE_LOCKS_GUARD:
        lock = _DEVICE_LOCKS.get(key)
        if lock is None:
            lock = RLock()
            _DEVICE_LOCKS[key] = lock
        return lock


def _open_device_db(path):
    db = connect_service(path, timeout=30)
    db.execute("PRAGMA busy_timeout=30000")
    if Path(path).name != "goldbach.sqlite3":
        db.execute("PRAGMA synchronous=NORMAL")
    return db

PROOF_FILENAME = "goldbach-identity.txt"
HANDLE = r"[a-z0-9]+(?:-[a-z0-9]+)*"
GIST = re.compile(rf"(?:https://gist\.github\.com/(?:{HANDLE}/)?)?([a-f0-9]{{32}})/?", re.I | re.ASCII)
MAX_BYTES = 64 * 1024


class GithubProofError(ValueError):
    def __init__(self, code, status, gist_missing=False):
        super().__init__(code)
        self.code = code
        self.status = status
        # True only when GitHub answered 404 for the gist id: nothing guessable
        # existed there, so callers must not spend anti-guessing quota on it.
        self.gist_missing = gist_missing


def new_challenge():
    return secrets.token_urlsafe(32)


PROOF_TEMPLATES = {
    "zhihu_link": "Goldbach Research: link GitHub @{handle} to my Zhihu profile. Challenge: {challenge}",
    "lease_recover": "Goldbach Research: release unsubmitted desk lease for GitHub @{handle}. Challenge: {challenge}",
    "contributor_auth": "Goldbach Research: authorize private submissions for GitHub @{handle}. Challenge: {challenge}",
}


def proof_text(challenge, handle, *, purpose="zhihu_link"):
    template = PROOF_TEMPLATES.get(purpose)
    if template is None:
        raise ValueError(f"Unknown GitHub proof purpose: {purpose}")
    if not (isinstance(handle, str) and len(handle) <= 39
            and re.fullmatch(HANDLE, handle, re.I | re.ASCII)):
        raise GithubProofError("invalid_github_handle", 400)
    if not isinstance(challenge, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
        raise GithubProofError("invalid_challenge", 400)
    return template.format(handle=handle.lower(), challenge=challenge)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


GITHUB_DEVICE_URL = "https://github.com/login/device"
_RETRYABLE_GITHUB_STATUSES = frozenset({429, 500, 502, 503, 504})


def github_json(url, *, form=None, token=None, attempts=3, timeout=10):
    headers = {"Accept": "application/json", "User-Agent": "Goldbach-Research-Identity"}
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = urlencode(form).encode() if form is not None else None
    parsed = urlsplit(url)
    endpoint = f"{parsed.netloc}{parsed.path}"
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            opener = urllib.request.build_opener(_NoRedirect(), http_pool.PooledHTTPSHandler())
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_BYTES + 1)
            result = json.loads(raw) if len(raw) <= MAX_BYTES else None
            if isinstance(result, dict):
                return result
            logging.warning("GitHub %s returned unexpected JSON payload (attempt %d/%d)", endpoint, attempt + 1, attempts)
            break
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            logging.warning("GitHub %s returned HTTP %s (attempt %d/%d)", endpoint, exc.code, attempt + 1, attempts)
            if exc.code not in _RETRYABLE_GITHUB_STATUSES or attempt + 1 >= attempts:
                break
        except (OSError, http.client.HTTPException) as exc:
            logging.warning("GitHub %s failed with %s (attempt %d/%d)", endpoint, type(exc).__name__, attempt + 1, attempts)
            if attempt + 1 >= attempts:
                break
        except (ValueError, RecursionError) as exc:
            logging.warning("GitHub %s response parse failed with %s (attempt %d/%d)", endpoint, type(exc).__name__, attempt + 1, attempts)
            break
        time.sleep(0.5 * (attempt + 1))
    raise GithubProofError("github_unavailable", 503)


class GithubDeviceAuth:
    """Exchange site-issued device codes and retain only the verified GitHub identity."""

    def __init__(self, path, client_id, *, prepared=False):
        if not re.fullmatch(r"[A-Za-z0-9]{10,64}", client_id):
            raise ValueError("invalid_github_client_id")
        self.path = path
        self.client_id = client_id
        if prepared:
            return
        with _device_lock(path), closing(_open_device_db(path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS device_requests (
                    ticket TEXT PRIMARY KEY, purpose TEXT NOT NULL, handle TEXT,
                    device_code TEXT NOT NULL, user_code TEXT NOT NULL, expires INTEGER NOT NULL,
                    interval INTEGER NOT NULL, next_poll INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS device_starts (network TEXT NOT NULL, started INTEGER NOT NULL);
            """)

    def start(self, purpose, network, handle=None):
        now = int(time.time())
        with _device_lock(self.path), closing(_open_device_db(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM device_starts WHERE started<=?", (now - 300,))
            db.execute("DELETE FROM device_requests WHERE expires<=?", (now,))
            starts, per_network = db.execute(
                "SELECT count(*), coalesce(sum(network=?),0) FROM device_starts", (network,)
            ).fetchone()
            if starts >= 120 or per_network >= 8:
                raise GithubProofError("github_device_rate_limit", 429)
            start_rowid = db.execute("INSERT INTO device_starts VALUES (?,?)", (network, now)).lastrowid
        try:
            data = github_json(GITHUB_DEVICE_URL + "/code", form={"client_id": self.client_id})
        except GithubProofError:
            with _device_lock(self.path), closing(_open_device_db(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM device_starts WHERE rowid=?", (start_rowid,))
            raise
        device_code, user_code = data.get("device_code"), data.get("user_code")
        lifetime, interval = data.get("expires_in"), data.get("interval")
        if (not isinstance(device_code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", device_code)
                or not isinstance(user_code, str) or not re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", user_code)
                or type(lifetime) is not int or not 0 < lifetime <= 1800
                or type(interval) is not int or not 1 <= interval <= 60):
            raise GithubProofError("github_device_unavailable", 503)
        interval = max(interval, 8)
        ticket = secrets.token_urlsafe(32)
        with _device_lock(self.path), closing(_open_device_db(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO device_requests VALUES (?,?,?,?,?,?,?,?)",
                       (sha256(ticket.encode()).hexdigest(), purpose, handle, device_code,
                        user_code, now + lifetime, interval, now + interval))
        return {"state": "authorization_pending", "ticket": ticket, "user_code": user_code,
                "verification_uri": GITHUB_DEVICE_URL, "retry_after": interval, "expires_at": now + lifetime}

    def poll(self, purpose, ticket):
        if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
            raise GithubProofError("invalid_github_device_ticket", 400)
        key = sha256(ticket.encode()).hexdigest()
        now = int(time.time())
        with _device_lock(self.path), closing(_open_device_db(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM device_requests WHERE ticket=? AND purpose=?", (key, purpose)).fetchone()
            if not row or row["expires"] <= now:
                raise GithubProofError("github_device_expired", 410)
            pending = {"state": "authorization_pending", "user_code": row["user_code"],
                       "verification_uri": GITHUB_DEVICE_URL, "expires_at": row["expires"]}
            if row["next_poll"] > now:
                return {**pending, "retry_after": row["next_poll"] - now}
            db.execute("UPDATE device_requests SET next_poll=? WHERE ticket=?", (now + row["interval"], key))
        data = github_json("https://github.com/login/oauth/access_token", form={
            "client_id": self.client_id, "device_code": row["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        })
        error = data.get("error")
        token = data.get("access_token")
        if error in ("authorization_pending", "slow_down"):
            interval = row["interval"]
            if error == "slow_down":
                interval += 5
                with _device_lock(self.path), closing(_open_device_db(self.path)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE device_requests SET interval=?,next_poll=max(next_poll,?) WHERE ticket=?",
                               (interval, int(time.time()) + interval, key))
            return {**pending, "retry_after": interval}
        if error not in ("access_denied", "expired_token") and (error is not None or
                not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", token)):
            raise GithubProofError("github_device_unavailable", 503)
        with _device_lock(self.path), closing(_open_device_db(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            consumed = db.execute("DELETE FROM device_requests WHERE ticket=?", (key,)).rowcount
        if consumed != 1 or error == "expired_token":
            raise GithubProofError("github_device_expired", 410)
        if error == "access_denied":
            raise GithubProofError("github_device_denied", 403)
        actor = github_json("https://api.github.com/user", token=token)
        uid, login = actor.get("id"), actor.get("login")
        if (type(uid) is not int or not 0 < uid < (1 << 63) or actor.get("type") != "User"
                or not isinstance(login, str) or len(login) > 39 or not re.fullmatch(HANDLE, login, re.I | re.ASCII)):
            raise GithubProofError("github_identity_unavailable", 422)
        if row["handle"] is not None and login.lower() != row["handle"]:
            raise GithubProofError("github_account_mismatch", 403)
        return {"state": "authorized", "github_uid": uid, "handle": login.lower()}


def verify_gist(gist, challenge, handle, *, purpose="zhihu_link"):
    """Return the stable numeric ID and lowercase login. The caller owns expiry and consumption."""
    expected = proof_text(challenge, handle, purpose=purpose)
    match = GIST.fullmatch(gist.strip()) if isinstance(gist, str) and len(gist) <= 200 else None
    if not match:
        raise GithubProofError("invalid_gist", 400)
    gist_id = match[1].lower()
    request = urllib.request.Request(f"https://api.github.com/gists/{gist_id}", headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "Goldbach-Research-Identity",
    })
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=6) as response:
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise GithubProofError("github_proof_mismatch", 422)
        data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise GithubProofError("github_proof_mismatch", 422, gist_missing=True) from exc
        raise GithubProofError("github_unavailable", 503) from exc
    except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise GithubProofError("github_unavailable", 503) from exc
    if not isinstance(data, dict) or data.get("id") != gist_id:
        raise GithubProofError("github_proof_mismatch", 422)
    owner, files = data.get("owner"), data.get("files")
    if not isinstance(owner, dict) or not isinstance(files, dict):
        raise GithubProofError("github_proof_mismatch", 422)
    uid, login = owner.get("id"), owner.get("login")
    entry = files.get(PROOF_FILENAME)
    if (type(uid) is not int or not 0 < uid < (1 << 63) or owner.get("type") != "User"
            or not isinstance(login, str) or not login.isascii() or login.lower() != handle.lower()
            or not isinstance(entry, dict) or entry.get("truncated") is not False
            or entry.get("content") not in (expected, expected + "\n", expected + "\r\n")):
        raise GithubProofError("github_proof_mismatch", 422)
    return uid, login.lower()
