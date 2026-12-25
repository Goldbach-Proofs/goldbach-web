"""Opt-in Zhihu attribution. Provider tokens never enter persistent storage."""

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from html import escape
from http.cookies import CookieError, SimpleCookie
from threading import Event, Lock
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

if __package__:
    from . import donations, sponsors
    from .github_identity import GITHUB_DEVICE_URL, GithubProofError, PROOF_FILENAME, new_challenge, proof_text, verify_gist
    from .web import library, paper_schema
    from .web import community_submissions as community
    from .web.logging_util import emit_event
    from .web.three_db_guard import connect_service
else:
    import donations
    import sponsors
    from github_identity import GITHUB_DEVICE_URL, GithubProofError, PROOF_FILENAME, new_challenge, proof_text, verify_gist
    from web import library, paper_schema
    from web import community_submissions as community
    from web.logging_util import emit_event
    from web.three_db_guard import connect_service


ORIGIN = os.getenv("PUBLIC_ORIGIN", "http://localhost").rstrip("/")
from urllib.parse import urlsplit as split_origin
_site = split_origin(ORIGIN)
CANONICAL_HOSTS = {_site.netloc.lower()}
if _site.port is None:
    CANONICAL_HOSTS.add(_site.hostname.lower()+(":443" if _site.scheme=="https" else ":80"))
BASE = "/auth/zhihu"
CALLBACK = ORIGIN + BASE + "/callback"
SECURE_COOKIE = _site.scheme == "https"
COOKIE = "__Host-goldbach-zhihu" if SECURE_COOKIE else "goldbach-zhihu"
OAUTH_LIFETIME = 20 * 60
LOGIN_LIFETIME = 14 * 24 * 60 * 60
RENEW_INTERVAL = 24 * 60 * 60
CALLBACK_WAIT_TIMEOUT = 10.0
RECENT_DEST_TTL = 300.0
RECENT_DEST_MAX = 1024
same_origin_request = sponsors.same_origin_request

# Sign-in round trips may end on a page other than the management page.
NEXT_STEPS = {"card": "/?lang={lang}#share-card", community.NEXT_STEP: community.DESTINATION,
              "my-proofs": "/?view=my-proofs&lang={lang}"}
# Device authorization failures that only a fresh device code can recover from.
DEVICE_RESTART = {"github_device_expired", "github_device_denied", "invalid_github_device_ticket",
                  "github_account_mismatch"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def provider_json(request):
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("oversize provider reply")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid provider reply")
    return data


def exchange_profile(config, code):
    form = urlencode({**config, "grant_type": "authorization_code", "redirect_uri": CALLBACK, "code": code})
    token = provider_json(Request("https://openapi.zhihu.com/access_token", data=form.encode(),
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})).get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
        raise ValueError("token exchange failed")
    profile = provider_json(Request("https://openapi.zhihu.com/user", headers={"Authorization": "Bearer " + token}))
    uid, name = profile.get("uid"), profile.get("fullname")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(uid)) or not isinstance(name, str) or not 0 < len(name.strip()) <= 160:
        raise ValueError("basic identity unavailable")
    avatar = profile.get("avatar_path")
    if not isinstance(avatar, str) or not re.fullmatch(r"https://(?:[a-zA-Z0-9-]+\.)*zhimg\.com/[^\s\\]{1,1900}", avatar):
        avatar = ""
    slug = profile.get("url_token")
    link = "https://www.zhihu.com/people/" + slug if isinstance(slug, str) and re.fullmatch(r"[\w-]{1,120}", slug) else ""
    return {"subject": str(uid), "name": name.strip(), "avatar_url": avatar, "profile_url": link}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def page(status, title, content, lang="zh"):
    html = (f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><meta name="theme-color" content="#faf8f2">'
            f'<script src="/theme.js"></script><title>{title}</title>'
            '<style>:root{color-scheme:light;--bg:#faf8f2;--ink:#203a30;--pre:#fff;--link:#235642;--line:#d5d2c5}'
            ':root[data-theme="dark"]{color-scheme:dark;--bg:#121b16;--ink:#f4efdf;--pre:#1e2a22;--link:#e3c580;--line:#3c4d41}'
            '@media(prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;--bg:#121b16;--ink:#f4efdf;--pre:#1e2a22;--link:#e3c580;--line:#3c4d41}}'
            'body{max-width:38rem;margin:10vh auto;padding:0 1rem;font:18px/1.65 system-ui;color:var(--ink);'
            'background:var(--bg)}h1{line-height:1.2}input:not([type=checkbox]),textarea,button{font:inherit;padding:.4rem;'
            'margin:.4rem 0;max-width:95%;color:var(--ink);background:var(--pre);border:1px solid var(--line);border-radius:6px}'
            'textarea{display:block;width:100%;box-sizing:border-box}'
            'button{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere;'
            'padding:.8em;background:var(--pre);border:1px solid var(--line);border-radius:6px}a{color:var(--link)}label{display:block}</style></head>'
            f'<body><main><h1>{title}</h1>{content}</main></body></html>')
    return status, {"Content-Type": "text/html; charset=utf-8"}, html.encode()


def session_cookie(token, max_age):
    secure = "; Secure" if SECURE_COOKIE else ""
    return f"{COOKIE}={token}; Path=/{secure}; HttpOnly; SameSite=Lax; Max-Age={max_age}"


def redirect(url, cookie=None, *, max_age=OAUTH_LIFETIME):
    headers = {"Location": url}
    if cookie is not None:
        headers["Set-Cookie"] = session_cookie(cookie, max_age)
    return 303, headers, b""


class ZhihuOAuth:
    def _connect(self, *, timeout=15, write=False):
        db = connect_service(self.db, timeout=timeout)
        db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        if write and not self.prepared:
            db.execute("PRAGMA synchronous=NORMAL")
        return db

    def __init__(self, db_path, config, *, github_device=None, prepared=False):
        self.db = db_path
        self.prepared = prepared
        self.github_device = github_device
        self.config = {k: config[k] for k in ("app_id", "app_key")} if config else None
        self._callback_lock = Lock()
        self._inflight_callbacks = {}
        self._recent_destinations = {}
        if prepared:
            if os.getenv("WEB_ENV") == "staging":
                with closing(self._connect(write=True)) as db, db:
                    if hasattr(db, "pg"):
                        db.execute("SELECT logo_id,revision FROM mirrored_cdn_logos LIMIT 0")
                    else:
                        sponsors.logo_publication.setup_mirrored_cdn(db)
            return
        with closing(self._connect(timeout=30, write=True)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    sid TEXT PRIMARY KEY, csrf TEXT NOT NULL, lang TEXT NOT NULL, expires INTEGER NOT NULL,
                    state TEXT, subject TEXT, profile TEXT, handle TEXT, challenge TEXT,
                    device_ticket TEXT, device_code TEXT);
                CREATE INDEX IF NOT EXISTS expiry ON sessions(expires);
                CREATE TABLE IF NOT EXISTS links (
                    subject TEXT PRIMARY KEY, github_id INTEGER UNIQUE NOT NULL, handle TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL, avatar_url TEXT NOT NULL, profile_url TEXT NOT NULL);
            """)
            # Additive migration keeps sessions created before the pending device code was stored usable.
            columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            missing = [column for column in ("device_ticket", "device_code") if column not in columns]
            if missing:
                with db:
                    for column in missing:
                        db.execute(f"ALTER TABLE sessions ADD COLUMN {column} TEXT")
            sponsors.setup(db)
            donations.setup(db)
            community.setup(db)
            paper_schema.install_sqlite(db)

    def start_paper_writer(self):
        # Prepared instances also render standby snapshots. Only the promoted
        # staging writer may install the optional extension on SQLite.
        if self.prepared and os.getenv("WEB_ENV") == "staging":
            with closing(self._connect(write=True)) as db:
                if not hasattr(db, "pg"):
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sponsor_logos'").fetchone():
                        with db:
                            db.execute('BEGIN IMMEDIATE')
                            sponsors.install_access(db)
                    paper_schema.install_sqlite(db)

    def public_profiles(self, handles=None):
        if handles is not None and not handles:
            return {}
        with closing(self._connect()) as db:
            db.row_factory = sqlite3.Row
            result = {}
            # Stay below SQLite's variable limit even for large all-time rankings.
            batches = [None] if handles is None else [handles[i:i+400] for i in range(0, len(handles), 400)]
            for batch in batches:
                where = "" if batch is None else " WHERE handle IN (" + ",".join("?" for _ in batch) + ")"
                for row in db.execute("SELECT handle,name,avatar_url,profile_url FROM links" + where, batch or ()):
                    result[row["handle"]] = {k: row[k] for k in ("name", "avatar_url", "profile_url")}
            return result

    def session(self, db, lang, profile=None):
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM sessions WHERE expires <= ?", (int(time.time()),))
        db.execute("INSERT INTO sessions(sid,csrf,lang,expires,subject,profile) VALUES(?,?,?,?,?,?)",
                   (digest(token), secrets.token_urlsafe(32), lang, int(time.time()) + (LOGIN_LIFETIME if profile else OAUTH_LIFETIME),
                    profile["subject"] if profile else None, json.dumps(profile) if profile else None))
        return token

    @staticmethod
    def session_token(headers):
        cookies = SimpleCookie()
        try:
            cookies.load(headers.get("Cookie", ""))
        except CookieError:
            return ""
        cookie = cookies.get(COOKIE)
        return cookie.value if cookie and re.fullmatch(r"[\w-]{1,128}", cookie.value, re.ASCII) else ""

    @classmethod
    def session_id(cls, headers):
        token = cls.session_token(headers)
        return digest(token) if token else ""

    def renew_cookie(self, headers):
        return self.page_session(headers)[0]

    def page_session(self, headers):
        """Reuse the renewal lookup. None means unobserved, an empty subject means guest."""
        if not self.config or headers.get("Host", "").lower() not in CANONICAL_HOSTS:
            return None, None
        token = self.session_token(headers)
        if not token:
            return None, ""
        now = int(time.time())
        sid = digest(token)
        with closing(self._connect(timeout=5, write=True)) as db:
            cutoff = now + LOGIN_LIFETIME - RENEW_INTERVAL
            query = "WHERE sid=? AND subject IS NOT NULL AND expires>? AND expires<=?"
            row = db.execute("SELECT subject, expires FROM sessions WHERE sid=? AND subject IS NOT NULL AND expires>?",
                             (sid, now)).fetchone()
            if not row:
                return None, ""
            if row[1] <= cutoff:
                with db:
                    renewed = db.execute("UPDATE sessions SET expires=? " + query,
                                         (now + LOGIN_LIFETIME, sid, now, cutoff)).rowcount
                if renewed:
                    return session_cookie(token, LOGIN_LIFETIME), row[0]
        return None, row[0]

    def linked_subject(self, handle):
        """Resolve only a current, exact link for a scoped account report."""
        if not self.config or not handle:
            return None
        with closing(connect_service(self.db, read_only=True, pooled_read=True)) as db:
            row = db.execute("SELECT subject FROM links WHERE lower(handle)=lower(?)", (handle,)).fetchone()
        return row[0] if row else None

    def account_data(self, headers, lang):
        zh = lang == "zh"
        url = f"{ORIGIN}{sponsors.DESK}?lang={lang}"
        sid = self.session_id(headers) if headers.get("Host","").lower() in CANONICAL_HOSTS else ""
        if sid:
            with closing(self._connect()) as db:
                record = db.execute("SELECT profile,subject FROM sessions WHERE sid=? AND expires>? AND subject IS NOT NULL",
                                    (sid,int(time.time()))).fetchone()
                access = library.role(db, record[1]) if record else None
            if record:
                profile = json.loads(record[0])
                return {**({"admin": access} if access else {}), "url": url, "label": "设置" if zh else "Settings",
                        "name": profile["name"], "avatar_url": profile["avatar_url"]}
        return {"url": url + "&entry=home", "label": "知乎登录" if zh else "Zhihu login"}

    def account_link(self, headers, lang):
        account = self.account_data(headers, lang)
        url = escape(account["url"])
        if "name" not in account:
            return f'<a class="account-link" href="{url}">{account["label"]}</a>'
        name = escape(account["name"])
        avatar = (f'<img referrerpolicy="no-referrer" src="{escape(account["avatar_url"])}" width="30" height="30" alt="">'
                  if account["avatar_url"] else f'<b aria-hidden="true">{escape(account["name"][:1])}</b>')
        return f'<a class="account-link" href="{url}" title="{name}">{avatar}{account["label"]}</a>'

    def can_upload_sponsor(self, headers):
        if not self.config or headers.get("Host", "").lower() not in CANONICAL_HOSTS:
            return False
        sid = self.session_id(headers)
        if not sid:
            return False
        with closing(self._connect(timeout=15)) as db:
            return db.execute("SELECT 1 FROM sessions WHERE sid=? AND expires>? AND subject IS NOT NULL",
                              (sid, int(time.time()))).fetchone() is not None

    def is_site_admin(self, headers):
        if not self.config or headers.get("Host", "").lower() not in CANONICAL_HOSTS:
            return False
        sid = self.session_id(headers)
        if not sid:
            return False
        with closing(connect_service(self.db, timeout=15, pooled_read=True)) as db:
            return db.execute("""
                SELECT 1 FROM sessions s JOIN site_admins a ON s.subject=a.subject
                WHERE s.sid=? AND s.expires>?
            """, (sid, int(time.time()))).fetchone() is not None

    def share_identity(self, headers):
        """Return (state, identity) for the share card.

        States: 'unavailable' (no OAuth config), 'canonical' (not the registered callback
        domain), 'login' (no Zhihu session), 'link' (signed in, GitHub not linked yet) and
        'ready' (identity is the linked GitHub handle and its public Zhihu attribution).
        """
        if not self.config:
            return "unavailable", None
        if headers.get("Host", "").lower() not in CANONICAL_HOSTS:
            return "canonical", None
        sid = self.session_id(headers)
        if not sid:
            return "login", None
        with closing(self._connect(timeout=15)) as db:
            db.row_factory = sqlite3.Row
            session = db.execute("SELECT subject FROM sessions WHERE sid=? AND expires>? AND subject IS NOT NULL",
                                 (sid, int(time.time()))).fetchone()
            if not session:
                return "login", None
            link = db.execute("SELECT handle,name,avatar_url,profile_url,github_id FROM links WHERE subject=?",
                              (session["subject"],)).fetchone()
        return ("ready", dict(link)) if link else ("link", None)

    def rating_identity(self, headers):
        """Return (state, identity) for web task ratings.

        Only requires a valid Zhihu session ('ready'); if the user also linked
        a GitHub account, include github_id and handle for provenance.
        """
        if not self.config:
            return "unavailable", None
        if headers.get("Host", "").lower() not in CANONICAL_HOSTS:
            return "canonical", None
        sid = self.session_id(headers)
        if not sid:
            return "login", None
        with closing(self._connect(timeout=15)) as db:
            db.row_factory = sqlite3.Row
            session = db.execute(
                "SELECT subject, profile FROM sessions WHERE sid=? AND expires>? AND subject IS NOT NULL",
                (sid, int(time.time())),
            ).fetchone()
            if not session:
                return "login", None
            link = db.execute(
                "SELECT handle, name, avatar_url, profile_url, github_id FROM links WHERE subject=?",
                (session["subject"],),
            ).fetchone()
        profile = {}
        try:
            parsed = json.loads(session["profile"] or "{}")
            if isinstance(parsed, dict):
                profile = parsed
        except (TypeError, ValueError):
            profile = {}
        subject = str(session["subject"])
        display_name = str(
            (link["name"] if link and link["name"] else "")
            or profile.get("name")
            or (link["handle"] if link and link["handle"] else "")
            or subject
        )
        return "ready", {
            "zhihu_uid": subject,
            "display_name": display_name,
            "name": display_name,
            "avatar_url": str((link["avatar_url"] if link and link["avatar_url"] else "") or profile.get("avatar_url") or ""),
            "profile_url": str((link["profile_url"] if link and link["profile_url"] else "") or profile.get("profile_url") or ""),
            "github_id": int(link["github_id"]) if link and link["github_id"] else None,
            "handle": str(link["handle"] or "") if link else "",
        }

    def certificate_identity(self, headers, github_uid):
        if not self.config or headers.get("Host", "").lower() not in CANONICAL_HOSTS:
            return None
        sid = self.session_id(headers)
        if not sid:
            return None
        with closing(self._connect(timeout=15)) as db:
            row = db.execute("""
                SELECT l.handle,s.profile,s.csrf FROM sessions s JOIN links l ON l.subject=s.subject
                WHERE s.sid=? AND s.expires>? AND l.github_id=?
            """, (sid, int(time.time()), int(github_uid))).fetchone()
        if row:
            handle, profile, csrf = row
            return {"handle": handle, "name": json.loads(profile).get("name", ""), "csrf": csrf}
        return None

    @staticmethod
    def destination(next_step, lang):
        if next_step in NEXT_STEPS:
            return NEXT_STEPS[next_step].format(lang=lang)
        return BASE + "?lang=" + lang

    def callback_destination(self, step_code, lang):
        return {
            **{code: url.format(lang=lang) for code, url in sponsors.SIGNIN_STEPS.values()},
            "h": "/?lang=" + lang,
            "c": self.destination("card", lang),
            "w": self.destination(community.NEXT_STEP, lang),
            "m": self.destination("my-proofs", lang),
        }.get(step_code, BASE)

    @staticmethod
    def _log_auth_reject(path, status, reason):
        emit_event("zhihu_auth_rejected", level="WARN", path=path, status=status, reason=reason)

    @staticmethod
    def _retry_login_href(params, lang):
        step = params.get("next")
        if step == "home":
            return f"{sponsors.DESK}?lang={lang}&entry=home"
        if step in sponsors.SIGNIN_STEPS:
            return sponsors.SIGNIN_STEPS[step][1].format(lang=lang)
        return f"{BASE}?lang={lang}"

    @staticmethod
    def _callback_mismatch_page(lang):
        retry = f"{sponsors.DESK}?lang={lang}&entry=home"
        if lang == "en":
            body = (
                "<p>This browser did not send the session created when sign-in started. "
                "On mobile, this often happens after the Zhihu app intercepts the login link "
                "or when switching between an in-app browser (WeChat/QQ) and the system browser.</p>"
                f'<p><a href="{retry}">Sign in with Zhihu again here</a> · '
                f'<a href="{BASE}?lang=en">Account linking page</a></p>'
            )
            return page(400, "Authorization did not match this browser session", body, lang)
        body = (
            "<p>当前浏览器未携带发起登录时的会话（手机端常见于被系统自动拉起知乎 App、"
            "微信/QQ 内置浏览器与系统浏览器之间切换，或重复打开旧回调页面）。"
            "请直接在当前页面重新登录，或复制网址到系统浏览器 / 知乎 App 内完成登录。</p>"
            f'<p><a href="{retry}">重新使用知乎登录</a> · '
            f'<a href="{BASE}?lang=zh">返回贡献榜署名页</a></p>'
        )
        return page(400, "授权未能关联到本次浏览器会话", body, lang)

    def _remember_destination(self, sid, step_code):
        now = time.monotonic()
        with self._callback_lock:
            expired = [k for k, (exp, _) in self._recent_destinations.items() if exp <= now]
            for k in expired:
                self._recent_destinations.pop(k, None)
            if len(self._recent_destinations) >= RECENT_DEST_MAX:
                oldest = min(self._recent_destinations, key=lambda k: self._recent_destinations[k][0])
                self._recent_destinations.pop(oldest, None)
            self._recent_destinations[sid] = (now + RECENT_DEST_TTL, step_code)

    def _signed_in_destination(self, sid, lang):
        now = time.monotonic()
        with self._callback_lock:
            item = self._recent_destinations.get(sid)
            if item is not None and item[0] <= now:
                self._recent_destinations.pop(sid, None)
                item = None
        if item is not None:
            return self.callback_destination(item[1], lang)
        return "/?lang=" + lang

    def _get_inflight_callback(self, key):
        if key is None:
            return None
        with self._callback_lock:
            return self._inflight_callbacks.get(key)

    def _claim_or_join_callback(self, key):
        with self._callback_lock:
            existing = self._inflight_callbacks.get(key)
            if existing is not None:
                return existing, False
            entry = {"event": Event(), "result": None}
            self._inflight_callbacks[key] = entry
            return entry, True

    def _finish_inflight_callback(self, key, entry, result):
        if key is None or entry is None:
            return
        with self._callback_lock:
            entry["result"] = result
            if self._inflight_callbacks.get(key) is entry:
                self._inflight_callbacks.pop(key, None)
            entry["event"].set()

    @staticmethod
    def _await_inflight_callback(entry, lang):
        entry["event"].wait(CALLBACK_WAIT_TIMEOUT)
        result = entry["result"]
        if not result:
            return None
        if result[0] == "ok":
            return redirect(result[1], result[2], max_age=LOGIN_LIFETIME)
        if result[0] == "provider_error":
            title = "Zhihu did not return a usable basic identity" if lang == "en" else "知乎未返回可用于绑定的基础身份"
            return page(502, title, f'<a href="{BASE}?lang={lang}">返回 / Return</a>', lang)
        return None

    def _handle_callback(self, path, params, sid, lang):
        state, code = params.get("state", ""), params.get("authorization_code", "")
        valid_code = bool(code and len(code) <= 4096 and "error" not in params)
        inflight_key = (sid, digest(state), digest(code)) if (sid and state and valid_code) else None
        existing = self._get_inflight_callback(inflight_key)
        if existing is not None:
            waited = self._await_inflight_callback(existing, lang)
            if waited is not None:
                return waited
        wait_entry = None
        with closing(self._connect(timeout=15, write=True)) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM sessions WHERE sid=? AND expires>?", (sid, int(time.time()))).fetchone()
            if row:
                if params.get("lang") in ("zh", "en"):
                    if row["lang"] != lang:
                        db.execute("UPDATE sessions SET lang=? WHERE sid=?", (lang, sid))
                        db.commit()
                        row = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
                else:
                    lang = row["lang"]
            def err(status, zh, en):
                return page(status, en if lang == "en" else zh, f'<a href="{BASE}?lang={lang}">返回 / Return</a>', lang)
            if row and row["subject"] and not row["state"]:
                return redirect(self._signed_in_destination(sid, lang))
            if not (row and row["state"] and hmac.compare_digest(digest(state), row["state"].split(":")[-1])):
                existing = self._get_inflight_callback(inflight_key)
                if existing is not None:
                    wait_entry = existing
                else:
                    self._log_auth_reject(path, 400, "no_session" if not row else "state_mismatch")
                    return self._callback_mismatch_page(lang)
            else:
                entry, is_owner = (None, False)
                if inflight_key is not None:
                    entry, is_owner = self._claim_or_join_callback(inflight_key)
                    if not is_owner:
                        wait_entry = entry
                if wait_entry is None:
                    try:
                        if not db.execute("UPDATE sessions SET state=NULL WHERE sid=? AND state=?", (sid, row["state"])).rowcount:
                            if is_owner:
                                self._finish_inflight_callback(inflight_key, entry, None)
                                is_owner = False
                            existing = self._get_inflight_callback(inflight_key)
                            if existing is not None:
                                wait_entry = existing
                            else:
                                self._log_auth_reject(path, 400, "state_used")
                                return err(400, "授权请求已使用", "Authorization already used")
                        if wait_entry is None:
                            db.commit()
                            if not valid_code:
                                self._log_auth_reject(path, 400, "code_missing")
                                return err(400, "知乎授权未完成", "Zhihu authorization was not completed")
                            try:
                                profile = exchange_profile(self.config, code)
                            except (OSError, ValueError, http.client.HTTPException, RecursionError):
                                self._finish_inflight_callback(inflight_key, entry, ("provider_error",))
                                is_owner = False
                                self._log_auth_reject(path, 502, "provider_error")
                                return err(502, "知乎未返回可用于绑定的基础身份", "Zhihu did not return a usable basic identity")
                            step_code = row["state"].split(":")[0]
                            dest = self.callback_destination(step_code, lang)
                            db.execute("DELETE FROM sessions WHERE sid=?", (sid,))
                            sponsors.bootstrap(db, profile, os.environ.get("GOLDBACH_INITIAL_ADMIN_PROFILE"),
                                               os.environ.get("GOLDBACH_INITIAL_ADMIN_UID"))
                            library.activate(db, profile)
                            new_token = self.session(db, lang, profile)
                            db.commit()
                            self._remember_destination(digest(new_token), step_code)
                            self._finish_inflight_callback(inflight_key, entry, ("ok", dest, new_token))
                            is_owner = False
                            return redirect(dest, new_token, max_age=LOGIN_LIFETIME)
                    finally:
                        if is_owner:
                            self._finish_inflight_callback(inflight_key, entry, None)
        waited = self._await_inflight_callback(wait_entry, lang)
        if waited is not None:
            return waited
        return self._callback_mismatch_page(lang)

    def handle(self, method, path, params, headers, *, network=None):
        lang = "en" if params.get("lang") == "en" else "zh"
        canonical = headers.get("Host", "").lower() in CANONICAL_HOSTS
        if not canonical:
            if method == "GET" and path == BASE:
                text = ("Continue on the registered callback domain" if lang == "en" else "前往已登记的回调域名")
                info = ("Binding requires access to www.goldbach.tech." if lang == "en" else "绑定需要能访问 www.goldbach.tech。")
                return page(200, "Zhihu · GitHub", f'<p>{info}</p><a href="{ORIGIN}{BASE}?lang={lang}">{text}</a>', lang)
            self._log_auth_reject(path, 400, "invalid_host")
            return page(400, "Invalid callback host", "")
        if not self.config:
            return page(503, "OAuth unavailable", "")
        sid = self.session_id(headers)
        if method == "GET" and path == BASE + "/callback":
            return self._handle_callback(path, params, sid, lang)
        with closing(self._connect(timeout=15, write=True)) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM sessions WHERE sid=? AND expires>?", (sid, int(time.time()))).fetchone()
            if row:
                if params.get("lang") in ("zh", "en"):
                    # An explicit language in the URL wins, and is remembered for the sign-in round trip.
                    if method == "GET" and row["lang"] != lang:
                        db.execute("UPDATE sessions SET lang=? WHERE sid=?", (lang, sid))
                        db.commit()
                        row = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
                else:
                    lang = row["lang"]
            def err(status, zh, en, href=None):
                target = href or f"{BASE}?lang={lang}"
                return page(status, en if lang == "en" else zh, f'<a href="{target}">返回 / Return</a>', lang)
            def valid_csrf(session):
                return (session and same_origin_request(headers, ORIGIN) and
                        hmac.compare_digest(digest(params.get("csrf", "")), digest(session["csrf"])))
            def csrf_reject_reason(session):
                if not session:
                    return "no_session"
                if not same_origin_request(headers, ORIGIN):
                    return "origin_mismatch"
                return "csrf_mismatch"

            if path == library.PATH:
                return library.handle(db, row, method, params, valid_csrf)
            if community.is_route(path):
                if method == "GET" and path == community.DESK:
                    if row and row["subject"]:
                        return community.workbench(db, row, lang, page)
                    return redirect(f"{BASE}?lang={lang}&next={community.NEXT_STEP}")
                if method != "POST":
                    return err(404, "此页面不存在", "Page not found")
                if not valid_csrf(row) or not row["subject"]:
                    self._log_auth_reject(path, 403, csrf_reject_reason(row) if not valid_csrf(row) else "not_signed_in")
                    return err(403, "请重新登录并打开工作台", "Sign in and reopen the desk")
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT * FROM sessions WHERE sid=? AND expires>?", (sid, int(time.time()))).fetchone()
                if not valid_csrf(current) or current["subject"] != row["subject"]:
                    self._log_auth_reject(path, 403, csrf_reject_reason(current) if not valid_csrf(current) else "session_changed")
                    return err(403, "请重新登录并打开工作台", "Sign in and reopen the desk")
                return community.write(db, path, params, current, lang, page, redirect)
            if path == sponsors.DESK or path.startswith(sponsors.DESK + "/"):
                fresh = None
                if not row:
                    if method == "POST" and path == sponsors.DESK + "/upload":
                        self._log_auth_reject(path, 403, "no_session")
                        message = "Your session expired. Sign in with Zhihu and retry." if lang == "en" else "登录已过期，请重新登录知乎后提交。"
                        return sponsors.upload_notice(403, lang, message, sponsors.kind_param(params.get("kind", "")))
                    if method != "GET" or path != sponsors.DESK:
                        self._log_auth_reject(path, 403, "no_session")
                        return err(403, "请先登录知乎", "Sign in with Zhihu")
                    fresh = self.session(db, lang)
                    row = db.execute("SELECT * FROM sessions WHERE sid=?", (digest(fresh),)).fetchone()
                result = sponsors.handle(method,path,params,headers,db,row,lang,redirect)
                if method == "POST" and 300 <= result[0] < 400:
                    # Publish invalidation only after a successful commit.
                    if db.in_transaction:
                        db.commit()
                    sponsors.invalidate_site_assets(self)
                if fresh:
                    result[1]["Set-Cookie"] = redirect(BASE, fresh)[1]["Set-Cookie"]
                return result
            if method == "GET" and path == BASE:
                fresh = None
                if not row:
                    fresh = self.session(db, lang)
                    row = db.execute("SELECT * FROM sessions WHERE sid=?", (digest(fresh),)).fetchone()
                response = self.management(db, row, params.get("next"))
                if fresh:
                    response[1].update({"Set-Cookie": redirect(BASE, fresh)[1]["Set-Cookie"]})
                return response
            if method != "POST" or path not in (BASE+"/start", BASE+"/challenge", BASE+"/bind", BASE+"/unlink", BASE+"/logout",
                                               BASE+"/github-start", BASE+"/github-bind"):
                return err(404, "此页面不存在", "Page not found")
            if not valid_csrf(row):
                self._log_auth_reject(path, 403, csrf_reject_reason(row))
                if path == BASE + "/start":
                    return err(403, "请重新打开登录页面", "Reopen the sign-in page", href=self._retry_login_href(params, lang))
                return err(403, "请重新打开绑定页面", "Reopen the account linking page")
            if path == BASE + "/start":
                prefix = {**{step: code + ":" for step, (code, _) in sponsors.SIGNIN_STEPS.items()},
                          "home": "h:", "card": "c:", community.NEXT_STEP: "w:",
                          "my-proofs": "m:"}.get(params.get("next"), "")
                if row["subject"]:
                    return redirect(self.callback_destination(prefix.rstrip(":"), lang))
                token = secrets.token_urlsafe(32)
                db.execute("UPDATE sessions SET state=?,expires=? WHERE sid=?",
                           (prefix + digest(token), int(time.time()) + OAUTH_LIFETIME, sid))
                query = urlencode({"app_id": self.config["app_id"], "redirect_uri": CALLBACK,
                                   "response_type": "code", "state": token})
                return redirect("https://openapi.zhihu.com/authorize?" + query, self.session_token(headers))
            if not row["subject"]:
                self._log_auth_reject(path, 403, "not_signed_in")
                return err(403, "请先授权知乎", "Authorize Zhihu first")
            next_step = params.get("next") if params.get("next") in NEXT_STEPS else None
            if path == BASE + "/logout":
                db.execute("DELETE FROM sessions WHERE sid=?", (sid,))
                return redirect(self.destination(next_step, lang), "", max_age=0)
            if path.endswith("/unlink"):
                db.execute("DELETE FROM links WHERE subject=?", (row["subject"],))
                db.execute("DELETE FROM sessions WHERE subject=?", (row["subject"],))
                return redirect(self.destination(next_step, lang), "", max_age=0)
            if path in (BASE+"/github-start", BASE+"/github-bind"):
                if self.github_device is None:
                    return err(503, "GitHub 授权暂不可用", "GitHub authorization unavailable")
                if db.execute("SELECT 1 FROM links WHERE subject=?", (row["subject"],)).fetchone():
                    return err(409, "请先解除原绑定", "Unlink the existing account first")
                purpose = f"zhihu:{sid}"
                starting = path.endswith("/github-start")
                try:
                    if starting:
                        if not network:
                            return err(400, "无法发起 GitHub 授权", "Unable to start GitHub authorization")
                        grant = self.github_device.start(purpose, network)
                        # Keep the pending code on the session so reloading or going back never loses it.
                        db.execute("UPDATE sessions SET device_ticket=?,device_code=? WHERE sid=?",
                                   (grant["ticket"], grant["user_code"], sid))
                        return self.device_page(row, grant, grant["ticket"], next_step)
                    if params.get("public") != "yes":
                        return err(400, "请确认公开署名", "Confirm public attribution")
                    ticket = params.get("ticket", "") or row["device_ticket"] or ""
                    result = self.github_device.poll(purpose, ticket)
                    if result["state"] != "authorized":
                        db.execute("UPDATE sessions SET device_code=? WHERE sid=?", (result["user_code"], sid))
                        return self.device_page(row, result, ticket, next_step)
                except GithubProofError as exc:
                    if starting or exc.code in DEVICE_RESTART or not row["device_ticket"]:
                        db.execute("UPDATE sessions SET device_ticket=NULL,device_code=NULL WHERE sid=?", (sid,))
                        row = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone()
                        if starting:
                            notice = ("GitHub 授权暂时无法发起，请稍后再试。",
                                      "GitHub authorization could not be started. Try again shortly.")
                        elif exc.code == "github_device_denied":
                            notice = ("GitHub 授权被拒绝，请重新发起授权。",
                                      "GitHub authorization was denied. Start a new authorization.")
                        else:
                            notice = ("设备码已失效，请重新发起 GitHub 授权。",
                                      "The device code is no longer valid. Start a new GitHub authorization.")
                        return self.management(db, row, next_step, notice[1] if lang == "en" else notice[0])
                    # A transient GitHub failure keeps the same code so the user can simply try again.
                    return self.device_page(row, {"user_code": row["device_code"] or ""}, row["device_ticket"], next_step,
                                            "GitHub is temporarily unavailable. Press the button below again shortly."
                                            if lang == "en" else "GitHub 暂时不可用，请稍后再点一次下面的按钮。")
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT subject FROM sessions WHERE sid=? AND expires>?",
                                     (sid, int(time.time()))).fetchone()
                if not current or current["subject"] != row["subject"]:
                    return err(403, "请重新打开绑定页面", "Reopen the account linking page")
                db.execute("UPDATE sessions SET device_ticket=NULL,device_code=NULL WHERE sid=?", (sid,))
                return self.publish_link(db, row, result["github_uid"], result["handle"], err,
                                         self.destination(next_step, lang))
            try:
                if path.endswith("/challenge"):
                    if self.github_device is not None:
                        return redirect(BASE)
                    challenge, handle = new_challenge(), params.get("handle", "").strip().lower()
                    proof_text(challenge, handle)
                    db.execute("UPDATE sessions SET challenge=?,handle=? WHERE sid=?", (challenge, handle, sid))
                    return redirect(BASE)
                if params.get("public") != "yes" or not row["challenge"]:
                    return err(400, "请验证 GitHub 并明确同意公开署名", "Verify GitHub and opt in to public attribution")
                gid, login = verify_gist(params.get("gist", ""), row["challenge"], row["handle"])
            except GithubProofError as exc:
                return err(exc.status, "GitHub 验证未完成，请核对账号及 Gist 后重试", "GitHub verification failed; check the account and gist")
            if not db.execute("UPDATE sessions SET challenge=NULL WHERE sid=? AND challenge=? AND expires>?",
                              (sid, row["challenge"], int(time.time()))).rowcount:
                return err(409, "验证请求已失效", "Verification expired")
            return self.publish_link(db, row, gid, login, err, self.destination(next_step, lang))

    @staticmethod
    def publish_link(db, row, gid, login, err, dest=None):
        p = json.loads(row["profile"])
        try:
            cur = db.execute("""INSERT INTO links VALUES(?,?,?,?,?,?)
                          ON CONFLICT(subject) DO UPDATE SET name=excluded.name,
                          handle=excluded.handle,avatar_url=excluded.avatar_url,profile_url=excluded.profile_url
                          WHERE links.github_id=excluded.github_id""",
                       (row["subject"], gid, login, p["name"], p["avatar_url"], p["profile_url"]))
            # Key off cursor.rowcount, not the SQLite-only changes(): the PG
            # adapter passes SELECT changes() through and PostgreSQL rejects it.
            # A zero rowcount means the ownership WHERE blocked the write.
            if not cur.rowcount:
                raise sqlite3.IntegrityError("different linked account")
        except sqlite3.IntegrityError:
            return err(409, "账号已有绑定，请先解除原绑定", "Unlink the existing account first")
        return redirect(dest or BASE)

    @staticmethod
    def device_body(row, user_code, ticket, next_step=None):
        en = row["lang"] == "en"
        instruction = ("Enter this code on GitHub. Return here after approving."
                       if en else "在 GitHub 输入下面的代码，确认授权后返回此页。")
        label = ("Show my Zhihu name, avatar and available profile link on the public leaderboard."
                 if en else "同意在公开贡献榜展示我的知乎昵称、头像及可用的主页链接。")
        submit = "I authorized GitHub · publish attribution" if en else "已授权 GitHub，公开署名"
        carried = f'<input type="hidden" name="next" value="{next_step}">' if next_step in NEXT_STEPS else ""
        return (f'<p>{instruction} <code>{escape(user_code)}</code></p>'
                f'<p><a href="{GITHUB_DEVICE_URL}" target="_blank" rel="noreferrer">GitHub</a></p>'
                f'<form method="post" action="{BASE}/github-bind">'
                f'<input type="hidden" name="csrf" value="{row["csrf"]}">{carried}'
                f'<input type="hidden" name="ticket" value="{escape(ticket)}">'
                f'<label><input type="checkbox" name="public" value="yes" required> {label}</label>'
                f'<button>{submit}</button></form>')

    @classmethod
    def device_page(cls, row, result, ticket, next_step=None, notice=None):
        en = row["lang"] == "en"
        title = "Authorize your GitHub account" if en else "授权你的 GitHub 账号"
        body = (f'<p>{escape(notice)}</p>' if notice else "") + cls.device_body(row, result["user_code"], ticket, next_step)
        return page(200, title, body, row["lang"])

    def management(self, db, row, next_step=None, notice=None):
        en = row["lang"] == "en"
        def tr(zh, english):
            return english if en else zh
        carried = f'<input type="hidden" name="next" value="{next_step}">' if next_step in NEXT_STEPS else ""
        def form(action, fields, submit):
            return (f'<form method="post" action="{BASE}/{action}"><input type="hidden" name="csrf" '
                    f'value="{row["csrf"]}">{carried}{fields}<button>{submit}</button></form>')
        title = tr("知乎贡献者署名", "Zhihu contributor attribution")
        info = tr("你可以把知乎署名加到自己的 GitHub 贡献记录上。", "Add your Zhihu identity to your GitHub contribution record.")
        body = f'<p>{info}</p>'
        if notice:
            body += f'<p>{escape(notice)}</p>'
        if not row["subject"]:
            body += form("start", "", tr("使用知乎授权", "Authorize with Zhihu"))
        else:
            name = escape(json.loads(row["profile"])["name"])
            body += '<p>' + tr("当前知乎账号", "Zhihu account") + f' · <strong>{name}</strong></p>'
            body += form("logout", "", tr("退出登录", "Sign out"))
            linked = db.execute("SELECT handle FROM links WHERE subject=?", (row["subject"],)).fetchone()
            if linked:
                body += f'<p>GitHub · @{escape(linked["handle"])}</p>'
                body += form("unlink", "", tr("解除绑定并撤下知乎署名", "Unlink and remove public attribution"))
            elif self.github_device is not None and row["device_ticket"]:
                # A pending device code stays visible until it is used or expires.
                body += self.device_body(row, row["device_code"] or "", row["device_ticket"], next_step)
                body += form("github-start", "", tr("重新获取设备码", "Get a new device code"))
            elif self.github_device is not None:
                body += form("github-start", "", tr("使用 GitHub 授权", "Authorize with GitHub"))
            else:
                body += form("challenge", '<label>GitHub <input name="handle" maxlength="39" required></label>',
                             tr("生成账号验证文本", "Generate account verification text"))
                if row["challenge"]:
                    instructions = tr("用自己的 GitHub 账号创建一个 Gist，按下方文件名和内容保存，再粘贴该 Gist 的地址。",
                                      "Create a gist with your GitHub account using the filename and contents below, then paste its URL.")
                    body += (f'<p>{instructions}</p><a href="https://gist.github.com/" target="_blank" rel="noreferrer">GitHub Gist</a>'
                             f'<p><code>{PROOF_FILENAME}</code></p><pre>{escape(proof_text(row["challenge"],row["handle"]))}</pre>')
                    label = tr("同意在公开贡献榜上展示我的知乎昵称、头像及可用的主页链接。",
                               "Show my Zhihu name, avatar and available profile link on the public leaderboard.")
                    body += form("bind", '<label>Gist URL <input name="gist" required></label>'
                                 f'<label><input type="checkbox" name="public" value="yes" required> {label}</label>',
                                 tr("验证并公开署名", "Verify and publish attribution"))
        if next_step in NEXT_STEPS:
            if next_step == community.NEXT_STEP:
                label = tr("返回社区作品工作台", "Back to the community works desk")
            elif next_step == "my-proofs":
                label = tr("返回我的成果", "Back to my proofs")
            else:
                label = tr("生成我的分享图", "Generate my share card")
            body += f'<p><a href="{self.destination(next_step, row["lang"])}">{label}</a></p>'
        body += f'<p><a href="/?lang={row["lang"]}#rankings">' + tr("返回贡献榜", "Back to leaderboard") + '</a></p>'
        return page(200, title, body, row["lang"])
