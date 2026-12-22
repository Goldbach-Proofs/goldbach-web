"""社区捐赠公开：爱发电订单、支持者与公开榜单。

【设计意图】
把「社区捐赠金额公开」做成服务端渲染的只读区块。数据来自爱发电订单：API 对账是唯一可信来源，
Webhook 只做实时提示（`confirmed=0`），后台「发送测试」的假订单永远不会被确认，因此不会上榜。
合计金额公开；个人金额和留言默认不公开，只有订单备注显式声明时才展示，避免把捐赠做成排行。

【核心实现】
- `setup()`：在 `contributor-links.sqlite3` 中建立 `afdian_orders` / `afdian_sponsors` / `afdian_sync` 三张表。
- `verify_webhook()` + `rsa_verify()`：用爱发电公钥做 RSA PKCS#1 v1.5 / SHA-256 验签，零第三方依赖。
- `store_orders()` / `store_sponsors()`：按订单号与用户 ID 幂等写入。
- `sync()`：分页调用 `query-order` / `query-sponsor`，确认新订单并补昵称；`start()` 在配置凭据后启动后台对账线程。
- `board()`：渲染榜单区块（合计、今日、本月、全部支持者），昵称与留言一律转义。
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen

if __package__:
    from . import participant_billing
    from .web import supporter_index
    from .web.three_db_guard import connect_service
else:
    import participant_billing
    from web import supporter_index
    from web.three_db_guard import connect_service

# The board ships its own stylesheet inline: site.css is pinned by the CDN publication receipt
# (deploy/web/published-images.json), so changing it would require a new upload before release.
try:
    STYLE = (Path(__file__).resolve().parent / "donations.css").read_text(encoding="utf-8")
except OSError:
    STYLE = ""

AFDIAN_URL = "https://ifdian.net/a/lifesize"
API_ROOT = "https://ifdian.net/api/open"
# Afdian's webhook signing key (public; published in the developer documentation).
PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwwdaCg1Bt+UKZKs0R54y
lYnuANma49IpgoOwNmk3a0rhg/PQuhUJ0EOZSowIC44l0K3+fqGns3Ygi4AfmEfS
4EKbdk1ahSxu7Zkp2rHMt+R9GarQFQkwSS/5x1dYiHNVMiR8oIXDgjmvxuNes2Cr
8fw9dEF0xNBKdkKgG2qAawcN1nZrdyaKWtPVT9m2Hl0ddOO9thZmVLFOb9NVzgYf
jEgI+KWX6aY19Ka/ghv/L4t1IXmz9pctablN5S0CRWpJW3Cn0k6zSXgjVdKm4uN7
jRlgSRaf/Ind46vMCm3N2sgwxu/g3bnooW+db0iLo13zzuvyn727Q3UDQ0MmZcEW
MQIDAQAB
-----END PUBLIC KEY-----
"""
CN_TZ = timezone(timedelta(hours=8))
FEED_LIMIT = 50
PAGE_SIZE = 10
PER_PAGE = 100
MAX_PAGES = 500
SYNC_SECONDS = 60
# Cloudflare in front of ifdian.net answers Python's default agent with error 1010 before the API runs.
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "GoldbachWeb/1.0 (+https://www.goldbach.tech)",
}
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
_USER_ID = re.compile(r"[0-9a-f]{16,64}")
_ORDER_NO = re.compile(r"[0-9A-Za-z]{8,64}")

TEXT = {
    "zh": {
        "title": "社区捐赠公开",
        "sub": "用于网站服务器和判题 CI 服务运维",
        "source": "爱发电",
        "cta": "捐赠支持",
        "usage_title": "资金用途",
        "usage": "全部捐赠将用于网站服务器、CDN、判题 CI 服务器、域名与存储等服务器运营费用",
        "tabs_label": "捐赠记录切换",
        "tabs": {"today": "今日捐赠", "month": "本月", "all": "全部支持者"},
        "sync": "每 5 分钟从爱发电同步",
        "anon": "匿名支持者",
        "anon_initial": "匿",
        "anon_group": "匿名支持者",
        "anon_group_sub": "共 {n} 位",
        "unknown_name": "爱发电用户",
        "supporter_sub": "支持 {n} 次 · 最近 {last}",
        "hidden_amount": "金额未公开",
        "search_placeholder": "搜索昵称",
        "search_label": "搜索支持者昵称",
        "total_count": "共 {n} 位支持者",
        "found": "找到 {n} 位",
        "payments_count": "共 {n} 笔",
        "load_more": "加载更多（还有 {n} 条）",
        "all_empty": ("还没有支持者", "第一笔捐赠会显示在这里。"),
        "no_result_title": "没有找到「{q}」",
        "no_result_text": "昵称来自爱发电，支持模糊匹配；匿名支持者无法检索。",
        "empty_today": ("今天还没有捐赠", "第一笔会显示在这里。"),
        "empty_month": ("本月还没有捐赠", "第一笔会显示在这里。"),
        "note": "<b>金额为爱发电订单实付金额（CNY），默认公开。</b>订单备注写 <code>隐藏金额</code> 可隐藏本人金额，"
                "写 <code>匿名</code> 不显示昵称，写 <code>公开留言</code> 可公开留言。数据可在爱发电主页核对。",
    },
    "en": {
        "title": "Community donations",
        "sub": "Keeps the website servers and the judging CI running",
        "source": "Afdian",
        "cta": "Donate",
        "usage_title": "Where donations go",
        "usage": "All donations go to server operating costs: website servers, CDN, judging CI servers, domain and storage.",
        "tabs_label": "Donation records",
        "tabs": {"today": "Today", "month": "This month", "all": "All supporters"},
        "sync": "Synced from Afdian every 5 minutes",
        "anon": "Anonymous supporter",
        "anon_initial": "A",
        "anon_group": "Anonymous supporters",
        "anon_group_sub": "{n} in total",
        "unknown_name": "Afdian user",
        "supporter_sub": "{n} payments · last {last}",
        "hidden_amount": "amount private",
        "search_placeholder": "Search nickname",
        "search_label": "Search supporter nickname",
        "total_count": "{n} supporters",
        "found": "{n} found",
        "payments_count": "{n} payments",
        "load_more": "Load more ({n} left)",
        "all_empty": ("No supporters yet", "The first donation will show up here."),
        "no_result_title": "No match for “{q}”",
        "no_result_text": "Nicknames come from Afdian and match partially. Anonymous supporters cannot be searched.",
        "empty_today": ("No donations today yet", "The first one will show up here."),
        "empty_month": ("No donations this month yet", "The first one will show up here."),
        "note": "<b>Amounts are paid amounts in CNY from Afdian orders and are public by default.</b> Add "
                "<code>隐藏金额</code> to the order note to hide your amount, <code>匿名</code> to hide your nickname, "
                "and <code>公开留言</code> to share your message. Figures can be checked on the Afdian page.",
    },
}


def enabled():
    return os.getenv("GOLDBACH_DONATIONS", "1") != "0"


def setup(db):
    """Create the donation tables. Safe to call on every start."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS afdian_orders (
            out_trade_no TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            plan_id TEXT NOT NULL DEFAULT '',
            month INTEGER NOT NULL DEFAULT 0,
            total_cents INTEGER NOT NULL,
            show_cents INTEGER NOT NULL DEFAULT 0,
            status INTEGER NOT NULL,
            remark TEXT NOT NULL DEFAULT '',
            custom_order_id TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 0,
            first_seen_at INTEGER NOT NULL,
            source TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS afdian_orders_user ON afdian_orders(user_id, status);
        CREATE INDEX IF NOT EXISTS afdian_orders_created ON afdian_orders(created_at);
        CREATE TABLE IF NOT EXISTS afdian_sponsors (
            user_id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            first_pay_at INTEGER,
            last_pay_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS afdian_sync (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    participant_billing.setup(db)


# --- signature ---------------------------------------------------------------

def _der_read(data, offset):
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    return tag, data[offset:offset + length], offset + length


def public_key(pem=PUBLIC_KEY_PEM):
    """Return (n, e) of a PEM-encoded RSA SubjectPublicKeyInfo."""
    der = base64.b64decode("".join(line.strip() for line in pem.splitlines() if "-----" not in line))
    tag, outer, _ = _der_read(der, 0)
    if tag != 0x30:
        raise ValueError("invalid public key")
    _, _, offset = _der_read(outer, 0)
    tag, bits, _ = _der_read(outer, offset)
    if tag != 0x03 or not bits or bits[0] != 0:
        raise ValueError("invalid public key")
    tag, inner, _ = _der_read(bits[1:], 0)
    if tag != 0x30:
        raise ValueError("invalid public key")
    tag, modulus, offset = _der_read(inner, 0)
    tag2, exponent, _ = _der_read(inner, offset)
    if tag != 0x02 or tag2 != 0x02:
        raise ValueError("invalid public key")
    return int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")


def rsa_verify(modulus, exponent, message, signature):
    """Strict RSASSA-PKCS1-v1_5 verification with SHA-256 (the only hash Afdian signs with)."""
    size = (modulus.bit_length() + 7) // 8
    if size < 64 or len(signature) != size:
        return False
    value = int.from_bytes(signature, "big")
    if value >= modulus:
        return False
    suffix = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if size < len(suffix) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (size - len(suffix) - 3) + b"\x00" + suffix
    return hmac.compare_digest(pow(value, exponent, modulus).to_bytes(size, "big"), expected)


def verify_webhook(payload):
    """Return the order object of a signed Afdian webhook payload, or raise ValueError.

    A payload without a signature is an unsigned dashboard test ping: it is acknowledged but never stored.
    """
    if not isinstance(payload, dict):
        raise ValueError("invalid_payload")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("type") != "order":
        raise ValueError("unsupported_type")
    order, sign = data.get("order"), data.get("sign")
    if not isinstance(order, dict):
        raise ValueError("invalid_payload")
    if not isinstance(sign, str):
        raise ValueError("unsigned")
    message = "".join(str(order.get(key, "")) for key in ("out_trade_no", "user_id", "plan_id", "total_amount")).encode()
    try:
        signature = base64.b64decode(sign, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("bad_signature") from None
    if not rsa_verify(*public_key(), message, signature):
        raise ValueError("bad_signature")
    return order


# --- storage -----------------------------------------------------------------

def cents(amount):
    """Convert an Afdian amount string such as "5.00" into integer cents."""
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        return 0
    if not value.is_finite() or value < 0 or value > 100_000_000:
        return 0
    return int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))


def order_time(out_trade_no, fallback):
    """Afdian order numbers start with the creation time (YYYYMMDDHHMMSS, UTC+8)."""
    try:
        moment = datetime.strptime(out_trade_no[:14], "%Y%m%d%H%M%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return fallback
    stamp = int(moment.timestamp())
    return stamp if 1577836800 <= stamp <= fallback + 86400 else fallback


def normalize_order(item, *, now=None):
    """Validate one Afdian order object and return a row dict, or None."""
    if not isinstance(item, dict):
        return None
    out_trade_no, user_id, status = item.get("out_trade_no"), item.get("user_id"), item.get("status")
    if not isinstance(out_trade_no, str) or not _ORDER_NO.fullmatch(out_trade_no):
        return None
    if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
        return None
    if type(status) is not int:
        return None
    now = int(time.time()) if now is None else int(now)
    month = item.get("month")
    return {
        "out_trade_no": out_trade_no,
        "user_id": user_id,
        "plan_id": str(item.get("plan_id") or "")[:64],
        "month": month if type(month) is int and 0 <= month <= 1200 else 0,
        "total_cents": cents(item.get("total_amount")),
        "show_cents": cents(item.get("show_amount")),
        "status": status,
        "remark": str(item.get("remark") or "")[:2000],
        "custom_order_id": str(item.get("custom_order_id") or "")[:200],
        "created_at": order_time(out_trade_no, now),
    }


def store_orders(db, items, *, source, confirmed, now=None):
    """Idempotently write Afdian order objects. Returns (inserted, updated)."""
    now = int(time.time()) if now is None else int(now)
    inserted = updated = 0
    for item in items if isinstance(items, list) else []:
        order = normalize_order(item, now=now)
        if order is None:
            continue
        row = (order["user_id"], order["plan_id"], order["month"], order["total_cents"], order["show_cents"],
               order["status"], order["remark"], order["custom_order_id"], order["created_at"])
        inserted += db.execute(
            """INSERT OR IGNORE INTO afdian_orders
               (out_trade_no,user_id,plan_id,month,total_cents,show_cents,status,remark,custom_order_id,created_at,
                confirmed,first_seen_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order["out_trade_no"], *row, 1 if confirmed else 0, now, source),
        ).rowcount
        if confirmed:
            participant_billing.confirmed_order(db, order, item)
            updated += db.execute(
                """UPDATE afdian_orders SET user_id=?,plan_id=?,month=?,total_cents=?,show_cents=?,status=?,remark=?,
                   custom_order_id=?,confirmed=1
                   WHERE out_trade_no=? AND (confirmed=0 OR total_cents!=? OR status!=? OR remark!=?)""",
                (*row[:8], order["out_trade_no"], order["total_cents"], order["status"], order["remark"]),
            ).rowcount
    if confirmed and (inserted or updated):
        set_sync(db, "supporters_revision", os.urandom(16).hex())
    return inserted, updated


def store_sponsors(db, items):
    """Upsert sponsor nicknames from `query-sponsor` entries. Returns the number written."""
    written = 0
    for item in items if isinstance(items, list) else []:
        user = item.get("user") if isinstance(item, dict) else None
        if not isinstance(user, dict):
            continue
        user_id = user.get("user_id")
        if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
            continue
        participant_billing.sync_plan(db, user_id, item)
        db.execute(
            """INSERT INTO afdian_sponsors(user_id,name,first_pay_at,last_pay_at) VALUES(?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,
                   first_pay_at=COALESCE(afdian_sponsors.first_pay_at, excluded.first_pay_at),
                   last_pay_at=COALESCE(excluded.last_pay_at, afdian_sponsors.last_pay_at)""",
            (user_id, str(user.get("name") or "").strip()[:80],
             _stamp(item.get("first_pay_time") or item.get("create_time")), _stamp(item.get("last_pay_time"))),
        )
        written += 1
    if written:
        set_sync(db, "supporters_revision", os.urandom(16).hex())
    return written


def _stamp(value):
    return value if type(value) is int and 0 < value < 4_102_444_800 else None


def pending_orders(db, limit=100):
    return [row[0] for row in db.execute(
        "SELECT out_trade_no FROM afdian_orders WHERE confirmed=0 ORDER BY first_seen_at LIMIT ?", (limit,))]


def purge_unconfirmed(db, before):
    """Drop webhook rows the API never confirmed (for example dashboard test orders)."""
    return db.execute("DELETE FROM afdian_orders WHERE confirmed=0 AND first_seen_at<?", (int(before),)).rowcount


def set_sync(db, key, value):
    db.execute("INSERT INTO afdian_sync(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))


def sync_state(path, *, pooled=False):
    with closing(connect_service(path, timeout=30, read_only=True, pooled_read=pooled)) as db:
        db.row_factory = sqlite3.Row
        orders = db.execute("SELECT COUNT(*) AS orders, "
                            "COALESCE(SUM(CASE WHEN confirmed=1 AND status=2 THEN total_cents ELSE 0 END),0) AS cents, "
                            "COALESCE(SUM(CASE WHEN confirmed=0 THEN 1 ELSE 0 END),0) AS pending FROM afdian_orders").fetchone()
        sponsors = db.execute("SELECT COUNT(*) FROM afdian_sponsors").fetchone()[0]
        last = db.execute("SELECT value FROM afdian_sync WHERE key='last_sync_at'").fetchone()
    return {"orders": orders["orders"], "total_cents": orders["cents"], "pending": orders["pending"] or 0,
            "sponsors": sponsors, "last_sync_at": int(last[0]) if last and last[0].isdigit() else None}


# --- reconciliation ----------------------------------------------------------

def sign_request(token, params_body, ts, user_id):
    """Afdian signs md5(token + key/value pairs sorted by key): params, ts and user_id here."""
    return hashlib.md5(f"{token}params{params_body}ts{ts}user_id{user_id}".encode()).hexdigest()


def api_call(endpoint, user_id, token, params, *, timeout=20):
    """Call one Afdian open API endpoint with the documented MD5 signature."""
    body = json.dumps(params, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    ts = int(time.time())
    sign = sign_request(token, body, ts, user_id)
    request = Request(f"{API_ROOT}/{endpoint}",
                       data=json.dumps({"user_id": user_id, "params": body, "ts": ts, "sign": sign}).encode(),
                       headers=HEADERS, method="POST")
    with urlopen(request, timeout=timeout) as response:
        result = json.loads(response.read())
    if not isinstance(result, dict) or result.get("ec") != 200:
        code = result.get("ec") if isinstance(result, dict) else "invalid"
        raise RuntimeError(f"afdian {endpoint} failed: {code}")
    data = result.get("data")
    return data if isinstance(data, dict) else {}


def _pages(data):
    total = data.get("total_page")
    return int(total) if isinstance(total, int) and 1 <= total <= MAX_PAGES else 1


def sync(path, user_id, token, *, call=api_call, now=None):
    """Reconcile orders and supporters from the Afdian API. Returns a summary dict."""
    now = int(time.time()) if now is None else int(now)
    summary = {"orders": 0, "inserted": 0, "updated": 0, "sponsors": 0, "purged": 0}
    with closing(connect_service(path, timeout=30)) as db, db:
        merged = Path(path).name == "goldbach.sqlite3"
        if not merged:
            setup(db)
        recovering = False
        page = 1
        while page <= MAX_PAGES:
            data = call("query-order", user_id, token, {"page": page, "per_page": PER_PAGE})
            items = data.get("list")
            if merged:
                total = data.get("total_page")
                if (not isinstance(items, list) or type(total) is not int or not 0 <= total <= MAX_PAGES
                        or (items and total < page)
                        or (not items and (page > 1 or total > 1))):
                    raise RuntimeError("afdian query-order returned incomplete pagination")
            elif not isinstance(items, list) or not items:
                break
            new, changed = store_orders(db, items, source="api", confirmed=True, now=now)
            # A prior partial commit makes an unchanged first page inconclusive.
            # Restart at page one because new orders can shift the page boundaries.
            if merged and page == 1:
                recovering = db.execute(
                    "SELECT 1 FROM afdian_sync WHERE key='orders_incomplete'"
                ).fetchone() is not None
            done = page >= _pages(data) or (not recovering and new == 0 and changed == 0)
            if merged:
                # Persist progress atomically with this page, including the final one.
                if done:
                    db.execute("DELETE FROM afdian_sync WHERE key='orders_incomplete'")
                else:
                    set_sync(db, "orders_incomplete", 1)
                db.commit()  # No core write lock while fetching the next page.
            summary["orders"] += len(items)
            summary["inserted"] += new
            summary["updated"] += changed
            if done:
                break
            page += 1
        # Resolve delayed webhooks before fetching plan deadlines in this same pass.
        pending = pending_orders(db)
        if pending:
            data = call("query-order", user_id, token, {"out_trade_no": ",".join(pending)})
            items = data.get("list")
            if isinstance(items, list):
                new, changed = store_orders(db, items, source="api", confirmed=True, now=now)
                summary["inserted"] += new
                summary["updated"] += changed
                if merged:
                    db.commit()
        page = 1
        while page <= MAX_PAGES:
            data = call("query-sponsor", user_id, token, {"page": page, "per_page": PER_PAGE})
            items = data.get("list")
            if not isinstance(items, list) or not items:
                break
            summary["sponsors"] += store_sponsors(db, items)
            if merged:
                db.commit()
            if page >= _pages(data):
                break
            page += 1
        summary["purged"] = purge_unconfirmed(db, now - 86400)
        set_sync(db, "last_sync_at", now)
    return summary


def sync_interval():
    try:
        return max(60, int(os.getenv('GOLDBACH_AFDIAN_SYNC_SECONDS', str(SYNC_SECONDS))))
    except ValueError:
        return SYNC_SECONDS


def start(path, stop):
    """Start the background reconciliation thread when Afdian credentials are configured."""
    user_id = os.getenv("AFDIAN_USER_ID", "").strip()
    token = os.getenv("AFDIAN_TOKEN", "").strip()
    if not enabled() or not user_id or not token:
        return None
    interval = sync_interval()
    try:
        from web.logging_util import emit_event
    except ImportError:
        from .web.logging_util import emit_event

    def run():
        while not stop.is_set():
            try:
                sync(path, user_id, token)
            except Exception as exc:  # credentials and payloads must never reach the log
                emit_event("afdian_sync_failed", level="WARN", detail=type(exc).__name__)
            stop.wait(interval)

    worker = Thread(target=run, name="afdian-sync", daemon=True)
    worker.start()
    return worker


# --- rendering ---------------------------------------------------------------

def _yuan(value):
    whole, fraction = divmod(int(value), 100)
    return f"{whole:,}" if fraction == 0 else f"{whole:,}.{fraction:02d}"


def _clock(stamp, fmt):
    return datetime.fromtimestamp(int(stamp), CN_TZ).strftime(fmt)


def _directives(remark):
    """Order notes carry the donor's display choices. Amounts are public unless the note opts out."""
    text = remark or ""
    hidden = ("隐藏金额" in text or "匿名" in text) and "公开金额" not in text
    message = ""
    if "公开留言" in text:
        message = re.sub(r"\s+", " ", re.sub(r"公开金额|公开留言|隐藏金额|匿名", " ", text)).strip()[:200]
    return "匿名" in text, hidden, message


def _entry(row, T, *, with_date):
    """Apply display directives before either HTML or JSON serialization."""
    anonymous, hidden, message = _directives(row["remark"])
    anonymous = anonymous or not row["name"]
    name = T["anon"] if anonymous else row["name"]
    return {
        "name": name, "anonymous": anonymous,
        "initial": T["anon_initial"] if anonymous else name[:1].upper(),
        "message": message, "amount": None if hidden else "¥" + _yuan(row["total_cents"]),
        "time": _clock(row["created_at"], "%m-%d %H:%M" if with_date else "%H:%M"),
    }


def _supporter(row, T):
    name = row["name"] or T["unknown_name"]
    return {
        "name": name, "initial": name[:1].upper(), "anonymous": False,
        "subtitle": T["supporter_sub"].format(n=row["payments"], last=_clock(row["last_at"], "%m-%d")),
        "amount": None if row["hide_amount"] else "¥" + _yuan(row["cents"]),
    }


def _anon_group(count, T):
    return {"name": T["anon_group"], "initial": T["anon_initial"], "anonymous": True,
            "subtitle": T["anon_group_sub"].format(n=count), "amount": None}


def _entry_html(item, T):
    attrs = 'class="entry"'
    stamp = ""
    if "time" in item:
        stamp = f'<time>{item["time"]}</time>'
    else:
        attrs = f'class="entry no-time" data-name="{escape(item["name"].lower())}"'
        if item["anonymous"]:
            attrs += ' data-anon="1"'
    who = f'<strong>{escape(item["name"])}</strong>'
    if item.get("message"):
        who += f'<span class="msg">{escape(item["message"])}</span>'
    if item.get("subtitle"):
        who += f'<span class="sub">{escape(item["subtitle"])}</span>'
    hidden = item["amount"] is None
    amount = T["hidden_amount"] if hidden else item["amount"]
    return (f'<li {attrs}>{stamp}'
            f'<span class="avatar{" anon" if item["anonymous"] else ""}" aria-hidden="true">{escape(item["initial"])}</span>'
            f'<div class="who">{who}</div>'
            f'<div class="amount{" hidden" if hidden else ""}"><strong>{amount}</strong></div></li>')


def _empty_state(title, text, T):
    return (f'<div class="donations-empty"><strong>{escape(title)}</strong><p>{escape(text)} '
            f'<a href="{AFDIAN_URL}" target="_blank" rel="noopener" data-partner-id="afdian" data-placement-id="donations_board" data-destination-id="donate">{escape(T["cta"])}</a></p></div>')


def _orders_total(db, since):
    return db.execute("SELECT COUNT(*), COALESCE(SUM(total_cents),0) FROM afdian_orders "
                      "WHERE confirmed=1 AND status=2 AND created_at>=?", (since,)).fetchone()


def _orders_page(db, since, page, size):
    """One page of paid orders, newest first; the page window is pushed into SQLite."""
    return db.execute(
        """SELECT o.total_cents, o.remark, o.created_at, s.name
           FROM afdian_orders o LEFT JOIN afdian_sponsors s ON s.user_id=o.user_id
           WHERE o.confirmed=1 AND o.status=2 AND o.created_at>=?
           ORDER BY o.created_at DESC, o.out_trade_no DESC LIMIT ? OFFSET ?""",
        (since, size, (page - 1) * size)).fetchall()


def _supporters(db):
    """Aggregate paid orders per donor, most recent first, split into named and anonymous."""
    rows = db.execute(
        """SELECT o.user_id, SUM(o.total_cents) AS cents, COUNT(*) AS payments, MAX(o.created_at) AS last_at,
                  MAX(CASE WHEN o.remark LIKE '%匿名%' THEN 1 ELSE 0 END) AS anonymous,
                  MAX(CASE WHEN (o.remark LIKE '%隐藏金额%' OR o.remark LIKE '%匿名%')
                            AND o.remark NOT LIKE '%公开金额%' THEN 1 ELSE 0 END) AS hide_amount, s.name
           FROM afdian_orders o LEFT JOIN afdian_sponsors s ON s.user_id=o.user_id
           WHERE o.confirmed=1 AND o.status=2
           GROUP BY o.user_id, s.name ORDER BY last_at DESC, o.user_id""").fetchall()
    return [row for row in rows if not row["anonymous"]], [row for row in rows if row["anonymous"]]


def _panel(db, T, tab, page, query, now, size, *, path, structured=False):
    """Keep the existing HTML contract and offer the same public rows as data."""
    today = datetime.fromtimestamp(now, CN_TZ)
    start_today = int(today.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    start_month = int(today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    data = {"tab": tab, "page": page, "pages": 1, "total": 0, "empty": True,
            "count_label": "", "more_label": "", "empty_title": "", "empty_text": ""}
    if tab == "all":
        rows, named, anonymous, page, pages = supporter_index.page(db, path, _supporters, query, page, size)
        total = named + int(bool(anonymous))
        count = named + anonymous
        items = [_supporter(row, T) for row in rows]
        if anonymous and page == pages:
            items.append(_anon_group(anonymous, T))
        data.update({
            "pages": pages, "total": total, "empty": total == 0,
            "count_label": (T["found"] if query else T["total_count"]).format(n=count),
            "empty_title": T["no_result_title"].format(q=query) if query else T["all_empty"][0],
            "empty_text": T["no_result_text"] if query else T["all_empty"][1],
        })
    else:
        since = start_today if tab == "today" else start_month
        count = db.execute("SELECT COUNT(*) FROM afdian_orders "
                           "WHERE confirmed=1 AND status=2 AND created_at>=?", (since,)).fetchone()[0]
        pages = max(1, -(-count // size))
        page = min(page, pages)
        rows = _orders_page(db, since, page, size)
        items = [_entry(row, T, with_date=(tab == "month")) for row in rows]
        empty = T["empty_today"] if tab == "today" else T["empty_month"]
        data.update({
            "pages": pages, "total": count, "empty": count == 0,
            "count_label": T["payments_count"].format(n=count),
            "empty_title": empty[0], "empty_text": empty[1],
        })
    if structured:
        data["items"] = items
    else:
        data["html"] = "".join(_entry_html(item, T) for item in items)
    data["page"] = page
    if data["pages"] > page:
        data["more_label"] = T["load_more"].format(n=data["total"] - page * size)
    return data


def panel(path, lang, tab="today", page=1, query="", *, now=None, size=PAGE_SIZE, structured=False):
    """Render one page of one tab for the browser's incremental requests."""
    if not enabled():
        return {"tab": tab, "page": 1, "pages": 1, "total": 0, "empty": True,
                "count_label": "", "more_label": "", "empty_title": "", "empty_text": "",
                **({"items": []} if structured else {"html": ""})}
    T = TEXT["zh" if lang == "zh" else "en"]
    now = int(time.time()) if now is None else int(now)
    page = max(1, int(page))
    size = max(1, min(int(size), 50))
    query = (query or "").strip()[:40]
    with closing(connect_service(path, timeout=30, pooled_read=True)) as db:
        db.row_factory = sqlite3.Row
        return _panel(db, T, tab, page, query, now, size, path=path, structured=structured)


def _panel_html(data, T, *, tab, search=""):
    more = (f'<button type="button" class="donations-more" data-donations-more data-tab="{tab}"'
            f' data-page="{data["page"]}"{" hidden" if not data["more_label"] else ""}>'
            f'{escape(data["more_label"] or T["load_more"].format(n=0))}</button>')
    return (
        f'<div class="donations-panel" data-donations-panel="{tab}">{search}'
        f'<div class="donations-scroll" data-donations-scroll>'
        f'<ul class="donations-feed" data-donations-list{" hidden" if data["empty"] else ""}>{data["html"]}</ul>'
        f'<div class="donations-empty" data-donations-empty{" hidden" if not data["empty"] else ""}>'
        f'<strong data-donations-empty-title>{escape(data["empty_title"])}</strong>'
        f'<p data-donations-empty-text>{escape(data["empty_text"])} '
        f'<a href="{AFDIAN_URL}" target="_blank" rel="noopener" data-partner-id="afdian" data-placement-id="donations_board" data-destination-id="donate">{escape(T["cta"])}</a></p></div></div>'
        f'<div class="donations-panel-foot"><span class="donations-total" data-donations-count>'
        f'{escape(data["count_label"])}</span>{more}</div></div>'
    )


def _logo():
    """Afdian's mark, shared with the sponsor tip card; absent in standalone ops runs."""
    try:
        if __package__:
            from . import sponsors
        else:
            import sponsors
        return sponsors.AFDIAN_LOGO.replace('class="tip-logo"', 'class="mark"')
    except Exception:
        return ""


def board(path, lang, *, now=None, size=PAGE_SIZE, prefix=""):
    """Render the public donation disclosure section for any home page (main site or a conjecture sub-site)."""
    if not enabled():
        return ""
    T = TEXT["zh" if lang == "zh" else "en"]
    now = int(time.time()) if now is None else int(now)
    search = (f'<div class="donations-search"><input type="search" id="donations-q" '
              f'placeholder="{escape(T["search_placeholder"])}" aria-label="{escape(T["search_label"])}" '
              f'autocomplete="off" maxlength="40"></div>')
    with closing(connect_service(path, timeout=30, pooled_read=True)) as db:
        db.row_factory = sqlite3.Row
        panels = "".join(
            _panel_html(_panel(db, T, tab, 1, "", now, size, path=path), T, tab=tab, search=search if tab == "all" else "")
            for tab in ("today", "month", "all"))
    tabs = "".join(
        f'<button type="button" data-donations-tab="{key}" aria-pressed="{"true" if key == "today" else "false"}">'
        f'{escape(T["tabs"][key])}</button>' for key in ("today", "month", "all"))
    return (
        f'<section class="donations" id="donations" aria-labelledby="donations-title" '
        f'data-donations-api="{prefix}api/donations">'
        f'<div class="donations-head"><div><h2 id="donations-title">{T["title"]}</h2>'
        f'<p class="donations-sub">{T["sub"]}<span class="sep">/</span>'
        f'<a href="{AFDIAN_URL}" target="_blank" rel="noopener" data-partner-id="afdian" data-placement-id="donations_board" data-destination-id="donate">{T["source"]}</a></p></div>'
        f'<a class="donations-cta" href="{AFDIAN_URL}" target="_blank" rel="noopener" data-partner-id="afdian" data-placement-id="donations_board" data-destination-id="donate">{_logo()}'
        f'<span>{T["cta"]}</span><span class="arrow" aria-hidden="true">↗</span></a></div>'
        f'<div class="donations-usage"><h3>{T["usage_title"]}</h3><p>{T["usage"]}</p></div>'
        f'<div class="donations-toolbar"><div class="donations-tabs" role="group" aria-label="{escape(T["tabs_label"])}">{tabs}</div>'
        f'<p class="donations-sync">{T["sync"]}</p></div>{panels}'
        f'<p class="donations-note">{T["note"]}</p></section>'
    )
