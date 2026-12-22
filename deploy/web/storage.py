"""目录开放时间恢复、按日分桶的 PV/UV/埋点 SQLite 存储与静态资源哈希版本化（storage.py）。

【设计意图】
统一承载全站轻量持久化埋点（`page-views.sqlite3` 与 `link-clicks.sqlite3`）和静态资源缓存破坏，
在严格保持既有累计表（`page_views` / `visitor_ips` / `link_clicks`）向后兼容的前提下，
增量引入按 UTC 日期分桶的趋势表（`*_daily`）与克制的 7 项前端漏斗白名单，零第三方 SDK、隐私脱敏。

【核心实现】
- `TRACK_KEYS`：服务端强白名单，仅包含服务端天然不可见的纯前端盲区动作与限频 JS 错误计数。
- `init_telemetry_stores()`、`record_page_view()`、`record_link_click()`、`read_link_clicks()`、`read_daily_telemetry()`、`read_presence_counts()`。
- `catalogue_openings()`、`build_asset_versions()`、`version_assets()`、`compressed_asset()`。
"""

from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
import gzip
import hashlib
import hmac
import json
import os
import re
import sqlite3
from .three_db_guard import connect_service

if __package__ and __package__.startswith("deploy."):
    from .. import sponsors
else:
    import sponsors

from .community import QR_CODES, qr_asset
from . import image_cdn

TRACK_KEYS = (
    "zhihu-question",
    "zhihu-outbound",
    "github-outbound",
    "community-qr-open",
    "copy-home-prompt",
    "copy-lemma-prompt",
    "share-card-export",
    "js-error",
)
TRACK_BODY_LIMIT = 1024
# Optional per-destination dimension: host/path segments only, no query string or fragment.
TRACK_TARGET = re.compile(r"[A-Za-z0-9_.-]{1,120}(?:/[A-Za-z0-9_.-]{1,120}){0,7}")

ASSETS = {
    "/stage-results.html": "text/html",
    "/stage-results.png": "image/png",
    "/participation-github-star.jpg": "image/jpeg",
    "/agent-icons.svg": "image/svg+xml",
    sponsors.STYLE: "text/css",
    sponsors.SCRIPT: "text/javascript",
    "/wechat.svg": "image/svg+xml",
    "/discussion-qr.svg": "image/svg+xml",
    "/discussion-wechat-qr.svg": "image/svg+xml",
    "/core-team-signup.svg": "image/svg+xml",
    "/discussion.js": "text/javascript",
    "/presence.js": "text/javascript",
    "/goldbach-icon.svg": "image/svg+xml",
    "/katex.css": "text/css",
    "/katex.js": "text/javascript",
    "/latex-boot.js": "text/javascript",
    "/site.css": "text/css",
    "/site.js": "text/javascript",
    "/theme.js": "text/javascript",
    "/share-card.css": "text/css",
    "/share-card.js": "text/javascript",
    "/join.txt": "text/plain",
    "/join-zh.txt": "text/plain",
}

# These files use the site's versioned asset handler, but stay on the API
# origin. ASSETS alone is the allowlist for the public CDN release.
ADMIN_ASSETS = {
    "/admin/console.css": "text/css",
    "/admin/console.js": "text/javascript",
}

COMMUNITY_TEMPLATES = {"zh": "community-zh.html", "en": "community-en.html"}

VERSIONED_ASSETS = (
    "site.css", "site.js", "theme.js", "agent-icons.svg", "presence.js",
    "discussion.js", "goldbach-icon.svg", "wechat.svg", "stage-results.png", "share-card.css", "share-card.js",
    "participation-github-star.jpg", "katex.css", "katex.js", "latex-boot.js",
    *(path[1:] for path in ADMIN_ASSETS),
)


def utc_day(now=None):
    dt = datetime.fromtimestamp(now, tz=timezone.utc) if now is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def catalogue_openings(catalogue_root, release_sha):
    """Recover first public appearance from activated catalogue snapshots."""
    if not release_sha:
        return {}
    saved = catalogue_root / "openings.json"
    if saved.is_file():
        return json.loads(saved.read_bytes())
    history = json.loads((catalogue_root / "history.json").read_bytes())
    snapshots = [(entry["sha"], int(datetime.fromisoformat(entry["at"]).timestamp())) for entry in history]
    # The initial snapshot predates the history log. Its history file was written at bootstrap.
    for snapshot in catalogue_root.parent.iterdir():
        log = snapshot / "history.json"
        if re.fullmatch(r"[a-f0-9]{40}", snapshot.name) and log.is_file() and json.loads(log.read_bytes()) == []:
            snapshots.append((snapshot.name, int(log.stat().st_mtime)))
    openings = {}
    for sha, opened_at in sorted(snapshots, key=lambda item: item[1]):
        snapshot = catalogue_root.parent / sha
        if not snapshot.is_dir():
            continue
        goldbach = json.loads((snapshot / "gaps.json").read_bytes())
        problem_file = snapshot / "problems.json"
        problems = json.loads(problem_file.read_bytes()) if problem_file.is_file() else {}
        for problem in (goldbach, *problems.values()):
            for gap in problem["gaps"]:
                openings.setdefault(gap["id"], opened_at)
    return openings


def init_telemetry_stores(db_path, *, activity=None, key_path=None):
    """Initialize page-view, unique-visitor HMAC key, daily-bucketed telemetry, and link-click SQLite stores."""
    page_views_db = activity or db_path.with_name("page-views.sqlite3")
    ip_key_path = key_path or db_path.with_name("ip-count.key")
    if activity is None and not ip_key_path.exists():
        with os.fdopen(os.open(ip_key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as key_file:
            key_file.write(os.urandom(32))
    ip_key = ip_key_path.read_bytes()
    if len(ip_key) != 32:
        raise ValueError("Invalid IP statistics key")
    with closing(connect_service(page_views_db, timeout=10)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("CREATE TABLE IF NOT EXISTS visitor_ips (digest BLOB PRIMARY KEY) WITHOUT ROWID")
        conn.execute("CREATE TABLE IF NOT EXISTS page_views (source TEXT PRIMARY KEY, total INTEGER NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO page_views VALUES ('live', 0)")
        conn.execute("CREATE TABLE IF NOT EXISTS page_views_daily (day TEXT PRIMARY KEY, total INTEGER NOT NULL DEFAULT 0)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS visitor_ips_daily (day TEXT NOT NULL, digest BLOB NOT NULL, PRIMARY KEY (day, digest)) WITHOUT ROWID"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS account_views_daily (day TEXT NOT NULL, account BLOB NOT NULL, "
            "views INTEGER NOT NULL, PRIMARY KEY (day, account)) WITHOUT ROWID"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS client_views_daily (day TEXT NOT NULL, visitor BLOB NOT NULL, "
            "browser INTEGER NOT NULL, bot INTEGER NOT NULL, other INTEGER NOT NULL, "
            "PRIMARY KEY (day, visitor)) WITHOUT ROWID"
        )

    link_clicks_db = activity or db_path.with_name("link-clicks.sqlite3")
    with closing(connect_service(link_clicks_db, timeout=10)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("CREATE TABLE IF NOT EXISTS link_clicks (key TEXT PRIMARY KEY, total INTEGER NOT NULL DEFAULT 0)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS link_clicks_daily (day TEXT NOT NULL, key TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, key)) WITHOUT ROWID"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS link_click_targets (key TEXT NOT NULL, target TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (key, target)) WITHOUT ROWID"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS link_click_targets_daily (day TEXT NOT NULL, key TEXT NOT NULL, target TEXT NOT NULL, total INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, key, target)) WITHOUT ROWID"
        )
    return page_views_db, ip_key_path, ip_key, link_clicks_db


def account_day_key(ip_key, day, subject):
    # Separate the account namespace from IP statistics. Neither the OAuth
    # subject, cookie, link, address nor a cross-day account key is persisted.
    return hmac.digest(ip_key, f"account-pv/{day}/{subject}".encode(), "sha256")


def record_page_view(page_views_db, ip_key, ip_obj, now=None, *, subject=None, client_kind=None):
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    day = utc_day(now)
    telemetry_error = None
    mapped = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
    digest = None if (mapped is None or mapped.is_loopback) else hmac.digest(ip_key, mapped.packed, "sha256")
    with closing(connect_service(page_views_db, timeout=10)) as conn, conn:
        conn.execute("UPDATE page_views SET total = total + 1 WHERE source = 'live'")
        daily_total, = conn.execute(
            "INSERT INTO page_views_daily (day, total) VALUES (?, 1) "
            "ON CONFLICT(day) DO UPDATE SET total = total + 1 RETURNING total",
            (day,),
        ).fetchone()
        if digest is not None:
            conn.execute("INSERT OR IGNORE INTO visitor_ips VALUES (?)", (digest,))
            conn.execute("INSERT OR IGNORE INTO visitor_ips_daily VALUES (?, ?)", (day, digest))
        cutoff = utc_day(max(0, now - 29 * 86400)) if daily_total == 1 else None
        try:
            if subject is not None:
                # A shared guest bucket distinguishes zero logins from unobserved days.
                account = account_day_key(ip_key, day, subject) if subject else b""
                conn.execute(
                    "INSERT INTO account_views_daily(day,account,views) VALUES(?,?,1) "
                    "ON CONFLICT(day,account) DO UPDATE SET views=views+1", (day, account)
                )
            if cutoff:
                conn.execute("DELETE FROM account_views_daily WHERE day < ?", (cutoff,))
        except sqlite3.Error as exc:
            telemetry_error = exc
        try:
            if client_kind is not None:
                # Daily-only pseudonym. Do not store the UA, account, IP or a join
                # key to either existing visitor table. Empty keys count PV only.
                visitor = hmac.digest(ip_key, b"client-pv/" + day.encode() + digest, "sha256") if digest else b""
                conn.execute(
                    "INSERT INTO client_views_daily(day,visitor,browser,bot,other) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(day,visitor) DO UPDATE SET browser=browser+excluded.browser, "
                    "bot=bot+excluded.bot, other=other+excluded.other",
                    (day, visitor, client_kind == "browser", client_kind == "bot", client_kind not in ("browser", "bot")),
                )
            if cutoff:
                conn.execute("DELETE FROM client_views_daily WHERE day < ?", (cutoff,))
        except sqlite3.Error as exc:
            # Preserve existing PV/UV counters if the optional extension is unavailable.
            telemetry_error = telemetry_error or exc
    if telemetry_error:
        raise telemetry_error


def record_link_click(link_clicks_db, key, target=None, now=None):
    day = utc_day(now)
    with closing(connect_service(link_clicks_db, timeout=10)) as conn, conn:
        conn.execute(
            "INSERT INTO link_clicks (key, total) VALUES (?, 1) ON CONFLICT(key) DO UPDATE SET total = total + 1",
            (key,),
        )
        conn.execute(
            "INSERT INTO link_clicks_daily (day, key, total) VALUES (?, ?, 1) "
            "ON CONFLICT(day, key) DO UPDATE SET total = total + 1",
            (day, key),
        )
        if target:
            conn.execute(
                "INSERT INTO link_click_targets (key, target, total) VALUES (?, ?, 1) "
                "ON CONFLICT(key, target) DO UPDATE SET total = total + 1",
                (key, target),
            )
            conn.execute(
                "INSERT INTO link_click_targets_daily (day, key, target, total) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(day, key, target) DO UPDATE SET total = total + 1",
                (day, key, target),
            )


def read_link_click_targets(link_clicks_db, key, limit=100):
    """Per-destination totals for one tracked key, most clicked first."""
    with closing(connect_service(link_clicks_db, timeout=10)) as conn:
        return [
            {"target": target, "total": total}
            for target, total in conn.execute(
                "SELECT target, total FROM link_click_targets WHERE key = ? ORDER BY total DESC, target LIMIT ?",
                (key, limit),
            )
        ]


def read_daily_link_targets(link_clicks_db, key, days=7, now=None):
    limit = max(1, min(int(days), 90))
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    cutoff_day = utc_day(now_ts - (limit - 1) * 86400)
    daily = {}
    with closing(connect_service(link_clicks_db, timeout=10)) as conn:
        for day, target, total in conn.execute(
            "SELECT day, target, total FROM link_click_targets_daily WHERE key = ? AND day >= ? ORDER BY day DESC, total DESC",
            (key, cutoff_day),
        ):
            daily.setdefault(day, {})[target] = total
    return daily


def read_link_clicks(link_clicks_db, track_keys=TRACK_KEYS):
    clicks = dict.fromkeys(track_keys, 0)
    with closing(connect_service(link_clicks_db, timeout=10)) as conn:
        for key, total in conn.execute("SELECT key, total FROM link_clicks"):
            if key in clicks:
                clicks[key] = total
    return clicks


def read_daily_telemetry(page_views_db, link_clicks_db, days=7, track_keys=TRACK_KEYS, now=None):
    limit = max(1, min(int(days), 90))
    now_ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    cutoff_day = utc_day(now_ts - (limit - 1) * 86400)
    daily_pv = {}
    daily_uv = {}
    with closing(connect_service(page_views_db, timeout=10)) as conn:
        for day, total in conn.execute(
            "SELECT day, total FROM page_views_daily WHERE day >= ? ORDER BY day DESC LIMIT ?",
            (cutoff_day, limit),
        ):
            daily_pv[day] = total
        for day, total in conn.execute(
            "SELECT day, COUNT(*) FROM visitor_ips_daily WHERE day >= ? GROUP BY day ORDER BY day DESC LIMIT ?",
            (cutoff_day, limit),
        ):
            daily_uv[day] = total
    daily_clicks = {}
    allowed = set(track_keys)
    with closing(connect_service(link_clicks_db, timeout=10)) as conn:
        for day, key, total in conn.execute(
            "SELECT day, key, total FROM link_clicks_daily WHERE day >= ? ORDER BY day DESC, key",
            (cutoff_day,),
        ):
            if key in allowed:
                daily_clicks.setdefault(day, {})[key] = total
    all_days = sorted(set(daily_pv) | set(daily_uv) | set(daily_clicks), reverse=True)[:limit]
    return [
        {
            "day": day,
            "page_views": daily_pv.get(day, 0),
            "unique_ips": daily_uv.get(day, 0),
            "clicks": daily_clicks.get(day, {}),
        }
        for day in all_days
    ]


def read_presence_counts(presence, page_views_db, visitor=None):
    counts = presence.snapshot(visitor)
    try:
        with closing(connect_service(page_views_db, timeout=10)) as conn:
            counts["page_views"] = conn.execute("SELECT sum(total) FROM page_views").fetchone()[0]
            counts["unique_ips"] = conn.execute("SELECT count(*) FROM visitor_ips").fetchone()[0]
    except sqlite3.Error:
        counts["page_views"] = counts["unique_ips"] = None
    return counts


def asset_version(root, name):
    path = root / name
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8] if path.exists() else ""


def build_asset_versions(root):
    return {name: asset_version(root, name) for name in VERSIONED_ASSETS} | {
        path[1:]: hashlib.sha256(qr_asset(path)).hexdigest()[:8] for path in QR_CODES
    }


def version_assets(asset_versions, page, prefix="", host=""):
    for name, version in asset_versions.items():
        if version:
            url = image_cdn.asset_url(name)
            if name == "agent-icons.svg" and url:
                if host == "staging.goldbach.tech" and os.getenv("WEB_ENV") == "staging":
                    page = page.replace(f'data-brand-sprite="{prefix}{name}"',
                                        f'data-brand-sprite="{url}" data-brand-sprite-fallback="{prefix}{name}?v={version}"')
                    continue
                if host != "www.goldbach.tech":
                    url = None
            target = url or f"{prefix}{name}?v={version}"
            if url and name in ("site.js", "share-card.js", "latex-boot.js"):
                page = page.replace(f'<script src="{prefix}{name}"',
                                    f'<script src="{url}" data-site-script="{prefix}{name}"')
            else:
                page = page.replace(f'"{prefix}{name}"', f'"{target}"')
    icon = image_cdn.asset_url("goldbach-icon.svg")
    if icon and not image_cdn.asset_url("site.css"):
        # A newer local stylesheet can still use the published wordmark.
        page = page.replace("</head>", f'<style>:root{{--platform-icon:url("{icon}")}}</style></head>', 1)
    return page


@lru_cache(maxsize=32)
def compressed_asset(content):
    return gzip.compress(content, compresslevel=6, mtime=0)
