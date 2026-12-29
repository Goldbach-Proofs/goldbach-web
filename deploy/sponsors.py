"""Moderated organization logos. All identities come from the Zhihu OAuth session."""
import os
import hashlib
import hmac
import io
import json
import re
import sqlite3
if __package__:
    from .web.three_db_guard import connect_service
else:
    from web.three_db_guard import connect_service
import time
from collections import OrderedDict
from contextlib import closing
from email import policy
from email.parser import BytesParser
from html import escape
from threading import Lock
from urllib.parse import urlsplit

from PIL import Image, UnidentifiedImageError

if __package__:
    from . import donations, participant_billing as billing
    from .web import image_cdn, logo_publication
else:
    import donations
    import participant_billing as billing
    from web import image_cdn, logo_publication

DESK = "/auth/zhihu/sponsors"
STYLE = "/sponsor-settings.css"
SCRIPT = "/sponsor-upload.js"
PUBLIC = "/sponsors/logo/"
DISPLAY_ORDER = "display_position IS NULL, display_position, id"
ORIGIN = os.getenv("PUBLIC_ORIGIN", "http://localhost").rstrip("/")
from urllib.parse import urlsplit as split_origin
_site = split_origin(ORIGIN)
CANONICAL_HOSTS = {_site.netloc.lower()}
if _site.port is None:
    CANONICAL_HOSTS.add(_site.hostname.lower()+(":443" if _site.scheme=="https" else ":80"))


def same_origin_request(headers, expected_origin=ORIGIN):
    """Verify same-origin POSTs, with safe fallback for mobile browsers omitting Origin."""
    expected = expected_origin.rstrip("/")
    origin = (headers.get("Origin") or "").strip()
    if origin and origin.lower() != "null":
        return origin.rstrip("/") == expected
    sec_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site:
        return sec_site == "same-origin"
    referer = (headers.get("Referer") or "").strip()
    if not referer:
        return False
    try:
        ref = split_origin(referer)
        exp = split_origin(expected)
    except ValueError:
        return False
    return (
        bool(ref.scheme and ref.netloc)
        and ref.scheme.lower() == exp.scheme.lower()
        and ref.netloc.lower() == exp.netloc.lower()
    )
FILE_LIMIT = 4 * 1024 * 1024
LIMIT = FILE_LIMIT + 16 * 1024
# Both sections use the same logo pipeline, with separate admission rules.
KINDS = {
    "participant": {
        "step": "sponsors",
        "state": "s",
        "wall": "supporting-orgs",
        "heading": ("参与单位", "Supporting organizations"),
        "link": ("登记挂上参与单位 Logo", "Submit an organization logo"),
        "title": ("参与单位 Logo", "Organization logos"),
        "page": ("设置", "Settings"),
    },
    "sponsor": {
        "step": "sponsor-units",
        "state": "u",
        "wall": "sponsor-orgs",
        "heading": ("赞助单位", "Sponsoring organizations"),
        "link": ("管理员入口", "Administrator access"),
        "title": ("赞助单位管理", "Manage sponsors"),
        "page": ("赞助单位管理", "Manage sponsors"),
    },
}
# Sign-in round trips that come back to this desk: step name -> (state prefix, desk URL).
SIGNIN_STEPS = {meta["step"]: (meta["state"], DESK + ("?kind=sponsor&lang={lang}" if kind == "sponsor" else "?lang={lang}"))
                for kind, meta in KINDS.items()}
AFDIAN_URL = "https://ifdian.net/a/lifesize/plan"
# Afdian brand mark (Simple Icons, CC0) shown on the sponsorship tip card.
AFDIAN_LOGO = (
    '<svg class="tip-logo" viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
    '<path d="M9 14.234a.567.567 0 1 0 0 1.134.567.567 0 0 0 0-1.134m5.351 1.705a.567.567 0 1 0 0 1.135.567.567 0 0 0 0-1.135m8.401 1.436c-.189.095-.461.1-.713.013-.169-.06-.352-.116-.534-.172-.339-.104-.904-.276-1.011-.407a.533.533 0 1 0-.853.643c.059.08.139.146.22.209-.816 1.131-4.398 3.382-9.464 2.273-2.283-.5-3.819-1.413-4.444-2.639-.451-.885-.348-1.797-.133-2.293.62-1.29 5.097-4.261 7.955-5.943a.537.537 0 0 0 .188-.733c-.149-.254-.49-.356-.73-.189-.231.135-1.015.601-2.015 1.236-.338-.227-.923-.508-1.86-.6-1.486-.148-4.92-.805-6.029-1.275C2.535 7.162.731 6.27 1.131 5.267c.092-.234.527-.613 1.47-.974a8.5 8.5 0 0 1 1.995-.492l-.212.103c-.642.312-1.343.662-1.813 1.075-.034-.022-.07-.044-.094-.069a.527.527 0 0 0-.754-.017.533.533 0 0 0-.017.756c.19.2.471.35.829.465l.039.014c1.245.383 3.458.336 6.578.211 1.345-.052 2.615-.102 3.674-.082 3.512.07 6.152 1.469 8.07 4.279 1.178 1.725.753 3.426.079 4.903a1.4 1.4 0 0 1-.231-.222.54.54 0 0 0-.75-.085.535.535 0 0 0-.086.751c.109.137.665.778 1.355.724l.037-.002c.021-.003.042.001.064-.003.472-.086.768-.063 1.045.111.367.232.547.37.511.485-.021.073-.076.125-.168.177M8.19 11.418l-.315.231a1.6 1.6 0 0 1-.243-.32c.123-.038.33.007.558.089m14.733 4.356a1.9 1.9 0 0 0-.81-.27c.632-1.544 1.034-3.565-.336-5.572-2.096-3.072-5.101-4.668-8.93-4.744-1.091-.022-2.377.029-3.737.083-1.58.063-3.683.145-5.112.027.285-.155.588-.304.851-.431 1.006-.49 1.797-.872 1.535-1.548-.137-.396-.547-.603-1.219-.618C3.748 2.669.688 3.489.138 4.872c-.31.779-.361 2.282 2.775 3.61 1.29.548 4.934 1.216 6.341 1.355.397.039.701.119.931.205a75 75 0 0 0-.986.664c-.577-.329-1.521-.718-2.226-.237a.94.94 0 0 0-.435.768c-.01.385.224.763.486 1.066-1.038.83-1.877 1.634-2.175 2.253-.332.762-.467 2.008.153 3.224.786 1.544 2.524 2.62 5.166 3.199 3.454.755 6.437.075 8.411-.966 1.099-.579 1.878-1.27 2.257-1.887l.356.113c.169.051.338.103.496.159.522.181 1.1.157 1.545-.068l.025-.013c.336-.177.577-.46.683-.803.285-.922-.528-1.432-1.018-1.74"/></svg>'
)
ZHIHU_PROFILE_URL = re.compile(r"https://www\.zhihu\.com/people/[\w-]{1,120}")
ZHIHU_AVATAR_URL = re.compile(r"https://(?:[a-zA-Z0-9-]+\.)*zhimg\.com/[^\s\\]{1,1900}")


def eligible(db):
    now = "EXTRACT(EPOCH FROM CURRENT_TIMESTAMP)" if hasattr(db, "pg") else "unixepoch()"
    return f"""((kind='sponsor' AND access_type='internal') OR
        (kind='participant' AND (access_type='legacy' OR (access_type='subscription' AND EXISTS (
            SELECT 1 FROM participant_subscriptions sub WHERE sub.owner=sponsor_logos.owner
            AND sub.expires_at > {now})))))"""


def install_access(db):
    """Run once under the writer lock. Never promote later approvals to legacy."""
    billing.setup(db)
    if any(row[1] == 'access_type' for row in db.execute('PRAGMA table_info(sponsor_logos)')):
        return
    db.execute("ALTER TABLE sponsor_logos ADD COLUMN access_type TEXT NOT NULL DEFAULT 'subscription'")
    db.execute("""UPDATE sponsor_logos SET access_type=CASE kind WHEN 'participant' THEN 'legacy' ELSE 'internal' END
                  WHERE state='approved' AND participant_duplicate=0""")
    db.execute("UPDATE sponsor_logos SET state='archived' WHERE state='pending'")


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS site_admins(subject TEXT PRIMARY KEY, slot TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS sponsor_logos(
            id INTEGER PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, png BLOB,
            state TEXT NOT NULL DEFAULT 'pending', submitted INTEGER NOT NULL,
            reviewer TEXT, reviewed INTEGER, website TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'participant');
        CREATE INDEX IF NOT EXISTS sponsor_state ON sponsor_logos(state,id);
        CREATE INDEX IF NOT EXISTS sponsor_owner ON sponsor_logos(owner,submitted);
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(sponsor_logos)")}
        if "website" not in columns:
            db.execute("ALTER TABLE sponsor_logos ADD COLUMN website TEXT NOT NULL DEFAULT ''")
        if "display_position" not in columns:
            db.execute("ALTER TABLE sponsor_logos ADD COLUMN display_position INTEGER")
        for column in ("owner_name", "owner_url", "owner_avatar"):
            if column not in columns:
                db.execute(f"ALTER TABLE sponsor_logos ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if "kind" not in columns:
            # Logos registered before the sponsor wall existed stay on the participating wall.
            db.execute("ALTER TABLE sponsor_logos ADD COLUMN kind TEXT NOT NULL DEFAULT 'participant'")
        if "revision" not in columns:
            db.execute("ALTER TABLE sponsor_logos ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "participant_duplicate" not in columns:
            db.execute("ALTER TABLE sponsor_logos ADD COLUMN participant_duplicate INTEGER NOT NULL DEFAULT 0")
        # Older databases may already have a unique index and a different record marked current.
        # Hide the old selection before activating the highest ID, in the same transaction.
        latest_ids = "SELECT MAX(id) FROM sponsor_logos WHERE kind='participant' GROUP BY owner"
        db.execute(f"""UPDATE sponsor_logos SET participant_duplicate=1
                       WHERE kind='participant' AND participant_duplicate=0 AND id NOT IN ({latest_ids})""")
        db.execute(f"""UPDATE sponsor_logos SET participant_duplicate=0
                       WHERE kind='participant' AND participant_duplicate=1 AND id IN ({latest_ids})""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_participant_per_owner ON sponsor_logos(owner)
                      WHERE kind='participant' AND participant_duplicate=0""")
        # An older table only gains the column above, so the kind index waits for the migration.
        db.execute("CREATE INDEX IF NOT EXISTS sponsor_kind ON sponsor_logos(kind,state,id)")
        install_access(db)
        logo_publication.setup(db)


def kind_param(value):
    """Section named by a form field or query string; unknown values stay on the participating wall."""
    return value if value in KINDS else "participant"


def desk_link(kind, lang):
    """Desk URL that opens with the given section preselected."""
    return f"{DESK}?{'kind=sponsor&' if kind_param(kind) == 'sponsor' else ''}lang={lang}"


def bootstrap(db, profile, registered_profile, uid=None):
    match = profile["subject"] == uid if uid else registered_profile and profile["profile_url"] == registered_profile
    if match:
        db.execute("INSERT OR IGNORE INTO site_admins VALUES (?, 'initial')", (profile["subject"],))


def upload_fields(content_type, raw):
    msg = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + raw)
    fields = {}
    if msg.defects or not msg.is_multipart():
        raise ValueError("invalid multipart form")
    for part in msg.iter_parts():
        key = part.get_param("name", header="content-disposition")
        if (key not in ("name", "csrf", "logo", "website", "kind", "id", "revision") or key in fields or part.is_multipart()
                or part.defects or part.get_content_disposition() != "form-data"):
            raise ValueError("invalid form")
        value = part.get_payload(decode=True)
        fields[key] = value if key == "logo" else value.decode("utf-8")
    if not {"name", "csrf"} <= fields.keys():
        raise ValueError("incomplete form")
    if fields.get("kind", "participant") not in KINDS:
        raise ValueError("invalid form")
    return fields


def website_url(value):
    value = value.strip()
    if not value:
        return ""
    if len(value) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value):
        raise ValueError("invalid website")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.port == 0):
        raise ValueError("invalid website")
    host = parts.hostname.rstrip(".").encode("idna").decode("ascii")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    tld = host.rsplit(".", 1)[-1]
    if (not re.fullmatch(rf"(?:{label}\.)+{label}", host, re.IGNORECASE)
            or not tld[0].isalpha() or re.fullmatch(r"0x[0-9a-f]*", tld, re.IGNORECASE)):
        raise ValueError("invalid website host")
    return value


def website_link(url, label):
    return f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer ugc nofollow">{label}</a>'


class InvalidLogo(ValueError):
    pass


def logo_png(raw):
    if not isinstance(raw, bytes) or len(raw) > FILE_LIMIT:
        raise ValueError("image size")
    with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as im:
        if max(im.size) > 4096 or im.width * im.height > 8_000_000:
            raise InvalidLogo("dimensions")
        if getattr(im, "n_frames", 1) != 1:
            raise InvalidLogo("animated")
        im.thumbnail((480, 240))
        clean = im.convert("RGBA")
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, format="PNG", optimize=True)
        return out.getvalue()


_PUBLIC_LOGO_CACHE = OrderedDict()
_PUBLIC_LOGO_LOCK = Lock()
_PUBLIC_LOGO_LIMIT = 256
_PREVIEW_CACHE = OrderedDict()
_PREVIEW_LOCK = Lock()
_PREVIEW_LIMIT = 512
PREVIEW_SIZE = (160, 106)


def render_preview(raw):
    """Small cached thumbnail for the review list, about twice the 5rem x 3.3rem preview box."""
    key = hashlib.sha256(raw).digest()
    with _PREVIEW_LOCK:
        cached = _PREVIEW_CACHE.get(key)
        if cached is not None:
            _PREVIEW_CACHE.move_to_end(key)
            return cached
    with Image.open(io.BytesIO(raw)) as im:
        im = im.convert("RGBA")
        im.thumbnail(PREVIEW_SIZE, Image.Resampling.LANCZOS)
        im.info.clear()
        out = io.BytesIO()
        im.save(out, format="PNG", optimize=True)
        data = out.getvalue()
    with _PREVIEW_LOCK:
        _PREVIEW_CACHE[key] = data
        while len(_PREVIEW_CACHE) > _PREVIEW_LIMIT:
            _PREVIEW_CACHE.popitem(last=False)
    return data


def render_public_logo(raw, *, webp=False, hd=False):
    high_res = bool(hd or len(raw) <= 20_480)
    key = (hashlib.sha256(raw).digest(), bool(webp), high_res)
    with _PUBLIC_LOGO_LOCK:
        cached = _PUBLIC_LOGO_CACHE.get(key)
        if cached is not None:
            _PUBLIC_LOGO_CACHE.move_to_end(key)
            return cached
    with Image.open(io.BytesIO(raw)) as im:
        im = im.convert("RGBA")
        if not high_res:
            im.thumbnail((280, 140), Image.Resampling.LANCZOS)
        im.info.clear()
        out = io.BytesIO()
        if webp:
            if high_res:
                im.save(out, format="WEBP", lossless=True, quality=100, method=6)
            else:
                im.save(out, format="WEBP", quality=82, method=6)
            result = (out.getvalue(), "image/webp")
        else:
            im.save(out, format="PNG", optimize=True)
            result = (out.getvalue(), "image/png")
    with _PUBLIC_LOGO_LOCK:
        _PUBLIC_LOGO_CACHE[key] = result
        _PUBLIC_LOGO_CACHE.move_to_end(key)
        while len(_PUBLIC_LOGO_CACHE) > _PUBLIC_LOGO_LIMIT:
            _PUBLIC_LOGO_CACHE.popitem(last=False)
    return result


TEAM_URL = "https://github.com/OurGoldbachProofs"
# Single-line pixel lettering from goldbach-icon.svg, shared by hero and footer.
TEAM_WORDMARK = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 107 13" width="214" height="26" role="img" aria-label="OurGoldbachProofs">
  <title>OurGoldbachProofs</title>
  <rect width="107" height="13" rx="3" fill="#0b3431"/>
  <rect x=".45" y=".45" width="106.1" height="12.1" rx="2.6" fill="none" stroke="#dbb669" stroke-width=".45"/>
  <path fill="#fff2d6" d="M5 3h3v1h-3zM5 9h3v1h-3zM4 4h2v5h-2zM7 4h2v5h-2zM10 5h2v4h-2zM13 5h2v4h-2zM11 9h4v1h-4zM16 5h2v1h-2zM16 7h2v3h-2zM19 5h1v1h-1zM16 6h3v1h-3z"/>
  <path fill="#ffcf75" d="M23 3h4v1h-4zM23 9h4v1h-4zM22 4h2v5h-2zM25 6h2v1h-2zM26 7h1v2h-1zM29 5h3v1h-3zM29 9h3v1h-3zM28 6h2v3h-2zM31 6h2v3h-2zM34 3h2v6h-2zM35 9h2v1h-2zM41 3h2v2h-2zM41 6h2v3h-2zM39 5h4v1h-4zM39 9h4v1h-4zM38 6h2v3h-2zM44 3h2v2h-2zM44 6h2v3h-2zM44 5h4v1h-4zM44 9h4v1h-4zM47 6h2v3h-2zM51 5h3v1h-3zM53 6h2v1h-2zM53 8h2v1h-2zM51 7h4v1h-4zM51 9h4v1h-4zM50 8h2v1h-2zM57 5h4v1h-4zM57 9h4v1h-4zM56 6h2v3h-2zM62 3h2v2h-2zM62 6h2v4h-2zM62 5h4v1h-4zM65 6h2v4h-2z"/>
  <path fill="#fff2d6" d="M69 3h4v1h-4zM69 6h4v1h-4zM69 4h2v2h-2zM69 7h2v3h-2zM72 4h2v2h-2zM75 5h2v1h-2zM75 7h2v3h-2zM78 5h1v1h-1zM75 6h3v1h-3zM81 5h3v1h-3zM81 9h3v1h-3zM80 6h2v3h-2zM83 6h2v3h-2zM87 5h3v1h-3zM87 9h3v1h-3zM86 6h2v3h-2zM89 6h2v3h-2zM94 3h3v1h-3zM93 4h2v1h-2zM93 6h2v4h-2zM92 5h4v1h-4zM99 5h4v1h-4zM98 6h2v1h-2zM99 7h3v1h-3zM101 8h2v1h-2zM98 9h4v1h-4z"/>
</svg>"""
ZHIHU_SCIENCE_URL = "https://www.zhihu.com/org/zhi-hu-ke-xue"
AI_WORKS_URL = "https://www.zhihu.com/project/detail/210995"
ZHIHU_DISCUSS_URL = "https://www.zhihu.com/question/2108591052059665116"


def public_credits(path, prefix):
    if path:
        try:
            with closing(connect_service(path, pooled_read=True)) as db:
                return _credits(db, prefix)
        except sqlite3.Error:
            pass
    return _credits(None, prefix)


def _credits(db, prefix):
    logo_path = None
    co_url = ZHIHU_SCIENCE_URL
    if db is not None:
        row = db.execute(
            f"SELECT id, revision, website, owner, {logo_publication.published_column()} FROM sponsor_logos "
            f"WHERE state='approved' AND participant_duplicate=0 AND {eligible(db)} AND name='知乎科学' "
            f"ORDER BY {DISPLAY_ORDER} LIMIT 1"
        ).fetchone()
        if row:
            ident, revision, website, owner, published = row
            logo_path = logo_publication.display_url(ident, revision, prefix, published, owner)
            if website:
                co_url = website
    return {"avatar_url": "", "profile_url": TEAM_URL,
            "organization_url": co_url, "logo_url": logo_path, "project_url": AI_WORKS_URL}


def _coinitiator_lockup_html(credits, lang, *, placement="hero_colophon"):
    zh = lang == "zh"
    logo_path, co_url = credits["logo_url"], credits["organization_url"]
    co_name = "知乎科学" if zh else "Zhihu Science"
    initiator_role = "发起团队:" if zh else "Founding team:"
    co_role = "联合发起：" if zh else "Co-initiator:"
    co_content = (
        f'<img class="coinitiator-logo" src="{logo_path}" alt="{co_name}" loading="eager">'
        if logo_path else f'<strong>{co_name}</strong>'
    )
    return (
        f'<div class="colophon-credits">'
        f'<span class="colophon-party"><span class="colophon-role">{initiator_role}</span>'
        f'<a class="colophon-person" href="{TEAM_URL}" target="_blank" rel="noopener">'
        f'{TEAM_WORDMARK}</a></span>'
        f'<span class="colophon-sep" aria-hidden="true"></span>'
        f'<span class="colophon-party colophon-party-co"><span class="colophon-role">{co_role}</span>'
        f'<a class="colophon-org" href="{escape(co_url)}" target="_blank" rel="noopener ugc nofollow" data-partner-id="zhihu" data-placement-id="{placement}" data-destination-id="science">'
        f'{co_content}</a></span>'
        f'</div>'
    )


def coinitiator_lockup(path, lang, prefix, *, placement="hero_colophon"):
    return _coinitiator_lockup_html(public_credits(path, prefix), lang, placement=placement)


def author_colophon(path, lang, prefix, *, goldbach=True):
    return f'<div class="hero-colophon">{coinitiator_lockup(path, lang, prefix)}</div>'


def hero_origin_note(lang, *, goldbach=True):
    if not goldbach:
        return ""
    if lang == "zh":
        return (
            '<div class="hero-origin">'
            '<p>由 @lifesize 发起 · 知乎科学联合推动，知乎答主 lifesize 在知乎 AI4S 讨论社群「知乎 研 Club」中发起本次活动。</p>'
            f'<p>知乎科学持续支持研究者连接、公开讨论与阶段成果传播。'
            f'<a href="{AI_WORKS_URL}" target="_blank" rel="noopener" data-partner-id="zhihu" data-placement-id="hero_origin" data-destination-id="ai_works">知乎 AI Works 入口 <span aria-hidden="true">↗</span></a></p>'
            '</div>'
        )
    return (
        '<div class="hero-origin">'
        '<p>Initiated by @lifesize and co-promoted with Zhihu Science; Zhihu creator lifesize launched this effort in the Zhihu AI4S community “Zhihu Yan Club”.</p>'
        f'<p>Zhihu Science supports connecting researchers, open discussion, and sharing milestones. '
        f'<a href="{AI_WORKS_URL}" target="_blank" rel="noopener" data-partner-id="zhihu" data-placement-id="hero_origin" data-destination-id="ai_works">Zhihu AI Works <span aria-hidden="true">↗</span></a></p>'
        '</div>'
    )


def footer_credit(path, lang, prefix):
    return f'<div class="footer-credit-line">{coinitiator_lockup(path, lang, prefix, placement="footer_colophon")}</div>'


def public_logos(path, prefix):
    with closing(connect_service(path, pooled_read=True)) as db:
        return _logos(db, prefix)


def _logos(db, prefix):
    rows = db.execute(f"SELECT id,name,website,kind,revision,owner,{logo_publication.published_column()} FROM sponsor_logos "
                          f"WHERE state='approved' AND participant_duplicate=0 AND {eligible(db)} ORDER BY {DISPLAY_ORDER}").fetchall()
    return [
        {"id": ident, "name": name, "website": website, "kind": kind or "participant",
         "logo_url": logo_publication.display_url(ident, revision, prefix, published, owner)}
        for ident, name, website, kind, revision, owner, published in rows
        if (kind or "participant") in KINDS
    ]


# Keep a single public snapshot per running site. Never cache account data,
# translated labels, domain-specific filing information or expiring invitations.
_ASSETS_LOCK = Lock()
_ASSETS_TTL = 5.0


def site_assets(site):
    with _ASSETS_LOCK:
        cached = getattr(site, "_sponsor_assets", None)
        if cached and cached[0] == site.db and time.monotonic() < cached[1]:
            return cached[2]
        with closing(connect_service(site.db, pooled_read=True)) as db:
            assets = _logos(db, "/"), _credits(db, "/")
        site._sponsor_assets = (site.db, time.monotonic() + _ASSETS_TTL, assets)
        return assets


def invalidate_site_assets(site):
    with _ASSETS_LOCK:
        site._sponsor_assets = None


def _credits_from_logos(rows):
    logo_path = None
    co_url = ZHIHU_SCIENCE_URL
    for row in rows:
        if row["name"] == "知乎科学":
            logo_path = row["logo_url"]
            if row["website"]:
                co_url = row["website"]
            break
    return {"avatar_url": "", "profile_url": TEAM_URL,
            "organization_url": co_url, "logo_url": logo_path, "project_url": AI_WORKS_URL}


def _wall_html(rows, lang):
    zh = lang == "zh"
    sections = []
    for kind, meta in KINDS.items():
        cards = []
        for row in rows:
            if row["kind"] != kind:
                continue
            ident, name, website, src = row["id"], row["name"], row["website"], row["logo_url"]
            alt = escape(name) if website else ""
            image = (f'<img loading="lazy" decoding="async" '
                     f'src="{src}" alt="{alt}">')
            if website:
                partner = 'zhihu' if name == '知乎科学' else f'sponsor_{ident}'
                destination = 'science' if partner == 'zhihu' else 'website'
                image = (f'<a href="{escape(website)}" target="_blank" rel="noopener ugc nofollow" '
                         f'data-partner-id="{partner}" data-placement-id="wall_{kind}" '
                         f'data-destination-id="{destination}">{image}</a>')
            cards.append(f'<figure>{image}<figcaption>{escape(name)}</figcaption></figure>')
        grid = f'<div class="sponsor-grid">{"".join(cards)}</div>' if cards else ""
        sections.append(f'<section class="shell sponsor-wall sponsor-wall-{kind}" id="{meta["wall"]}">'
                        f'<div class="sponsor-heading"><h2>{meta["heading"][0 if zh else 1]}</h2>'
                        f'<a class="text-link" href="{escape(ORIGIN + desk_link(kind, lang))}">'
                        f'{meta["link"][0 if zh else 1]} ↗</a></div>{grid}</section>')
    return "".join(sections)


def public_page_sections(path, lang, prefix, *, goldbach=True):
    """Render hero colophon, footer credit and sponsor wall in one pooled DB checkout."""
    wall_html = ""
    credits = _credits(None, prefix)
    if path:
        try:
            with closing(connect_service(path, pooled_read=True)) as db:
                rows = _logos(db, prefix)
            credits = _credits_from_logos(rows)
            wall_html = _wall_html(rows, lang)
        except sqlite3.Error:
            pass
    colophon = f'<div class="hero-colophon">{_coinitiator_lockup_html(credits, lang)}</div>'
    footer = f'<div class="footer-credit-line">{_coinitiator_lockup_html(credits, lang, placement="footer_colophon")}</div>'
    return colophon, footer, wall_html


def wall(path, lang, prefix):
    return _wall_html(public_logos(path, prefix), lang)


def public_logo(path, ident):
    record = public_logo_record(path, ident)
    return record[0] if record else None


def public_logo_record(path, ident, revision=None):
    with closing(connect_service(path)) as db:
        row = db.execute(f"SELECT png, name FROM sponsor_logos WHERE id=? AND state='approved' AND {eligible(db)} "
                         "AND participant_duplicate=0 AND (? IS NULL OR revision=?)", (ident, revision, revision)).fetchone()
    return (row[0], row[1]) if row else None


def settings_page(status, lang, title, content):
    back = "返回研究台" if lang == "zh" else "Research desk"
    toggle_label = "跟随系统" if lang == "zh" else "System"
    toggle_description = "当前主题为跟随系统" if lang == "zh" else "Color theme is System"
    toggle_btn = (
        f'<button type="button" class="theme-toggle" data-theme-toggle aria-label="{toggle_description}">'
        '<svg class="icon-sun" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6'
        'M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/></svg>'
        '<svg class="icon-moon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M20.4 14.5A8.2 8.2 0 1 1 9.5 3.6a6.4 6.4 0 0 0 10.9 10.9Z"/></svg>'
        f'<span data-theme-label>{toggle_label}</span></button>'
    )
    icon = image_cdn.asset_url("goldbach-icon.svg") or "/goldbach-icon.svg"
    html = f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#f5f2e9"><script src="/theme.js"></script>
<title>{title} · {back}</title><link rel="stylesheet" href="{STYLE}"><script src="{DESK}/form-script" defer></script>
<link rel="icon" href="{icon}"></head><body>
<header><div class="shell masthead"><a href="/?lang={lang}">
<img src="{icon}" width="40" height="40" alt=""><span>{back}</span></a>{toggle_btn}</div></header>
<main class="shell"><h1>{title}</h1>{content}</main></body></html>"""
    return status, {"Content-Type": "text/html; charset=utf-8"}, html.encode()


def upload_error(lang, busy=False, kind="participant"):
    zh = lang == "zh"
    title = ("上传繁忙" if zh else "Upload busy") if busy else ("Logo 文件过大" if zh else "Logo file is too large")
    hint = ("请稍后重试。" if zh else "Try again shortly.") if busy else (
        "请选择不超过 4 MiB 的 PNG、JPEG 或 WebP 图片。" if zh else "Choose a PNG, JPEG or WebP file up to 4 MiB.")
    return upload_notice(503 if busy else 413, lang, f"{title}。{hint}" if zh else f"{title}. {hint}", kind)


def upload_notice(status, lang, text, kind="participant"):
    title = "提交未完成" if lang == "zh" else "Submission incomplete"
    back = "返回投稿或登录" if lang == "zh" else "Return to submission or sign in"
    return settings_page(status, lang, title, f'<section class="card"><p role="alert">{text}</p>'
                         f'<a href="{escape(desk_link(kind, lang))}">{back}</a></section>')


def tip_notice(lang):
    """Afdian tip shown just above the logo submission button (hidden when GOLDBACH_DONATIONS=0)."""
    if os.getenv("GOLDBACH_DONATIONS", "1") == "0":
        return ""
    heading = ("Support on Afdian (for server operating costs)" if lang == "en"
               else "爱发电赞助（用于服务器运营成本）")
    pitch = ("Could you buy the night-shift server maintainers a Luckin coffee? Thanks, meow! (Please add your organization name when sponsoring — review speed +10)" if lang == "en"
             else "可以请小站熬夜维护服务器的同学喝一杯瑞幸咖啡吗 谢谢喵！（赞助时请备注好单位名称，审核通过速度+10）")
    action = "Go to Afdian" if lang == "en" else "前往赞助"
    return (f'<div class="tip"><div><strong>{AFDIAN_LOGO}{heading}</strong><p>{pitch}</p>'
            f'<p><a class="tip-button" href="{AFDIAN_URL}" target="_blank" rel="noopener" data-partner-id="afdian" data-placement-id="sponsor_tip" data-destination-id="donate">{action}</a></p></div></div>')


def session_profile(row):
    """Zhihu identity carried by the current session row."""
    try:
        profile = json.loads(row["profile"] or "{}")
    except (IndexError, KeyError, TypeError, ValueError):
        return {"name": "", "profile_url": "", "avatar_url": ""}
    if not isinstance(profile, dict):
        return {"name": "", "profile_url": "", "avatar_url": ""}
    return {key: profile[key] if isinstance(profile.get(key), str) else ""
            for key in ("name", "profile_url", "avatar_url")}


def submitter_profiles(db, owners):
    """Batch lookup of stored Zhihu identities for submitters that predate the stored columns."""
    found = {}
    owners = [owner for owner in owners if owner]
    for start in range(0, len(owners), 400):
        batch = owners[start:start + 400]
        marks = ",".join("?" * len(batch))
        try:
            for subject, name, url, avatar in db.execute(
                    f"SELECT subject,name,profile_url,avatar_url FROM links WHERE subject IN ({marks})", batch):
                found[subject] = (name, url, avatar)
            rest = [owner for owner in batch if owner not in found]
            if rest:
                marks = ",".join("?" * len(rest))
                latest = {}
                for subject, expires, profile in db.execute(
                        f"SELECT subject,expires,profile FROM sessions WHERE subject IN ({marks})"
                        " AND profile IS NOT NULL", rest):
                    if subject not in latest or expires > latest[subject][0]:
                        latest[subject] = (expires, profile)
                for subject, (_, profile) in latest.items():
                    stored = session_profile({"profile": profile})
                    found[subject] = (stored["name"], stored["profile_url"], stored["avatar_url"])
        except sqlite3.Error:
            pass
    return found


def submitter_line(owner, name, url, avatar, tr, fallback=("", "", "")):
    """Zhihu identity of the submitter, shown to reviewers; older rows use the batched fallback."""
    if not name and not url:
        name, url, avatar = fallback
    label = escape(name) if name else tr("知乎用户", "Zhihu user")
    if url and ZHIHU_PROFILE_URL.fullmatch(url):
        portrait = (f'<img class="submitter-avatar" src="{escape(avatar)}" width="20" height="20" alt="" referrerpolicy="no-referrer">'
                    if avatar and ZHIHU_AVATAR_URL.fullmatch(avatar) else "")
        label = f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{portrait}{label}</a>'
    return f'<p class="hint submitter">{tr("提交人", "Submitted by")}：{label}（UID {escape(owner)}）</p>'


def handle(method, path, params, headers, db, row, lang, redirect):
    def tr(zh, en):
        return en if lang == "en" else zh
    # The section is fixed when the logo is submitted.
    entry = kind_param(params.get("kind", ""))
    if path == DESK + "/upload" and params.get("kind", "participant") not in KINDS:
        return upload_notice(400, lang, tr("无效操作。", "Invalid action."))
    title = tr(*KINDS[entry]["title"])
    def msg(code, text):
        if path == DESK + "/upload":
            return upload_notice(code, lang, text, entry)
        return settings_page(code, lang, title,
                             f'<section class="card"><p>{text}</p><a href="{desk_link(entry, lang)}">{tr("返回设置","Back to settings")}</a></section>')
    uid = row["subject"]
    csrf = f'<input type="hidden" name="csrf" value="{row["csrf"]}">'
    if not uid:
        if method == "GET" and path == DESK:
            home_entry = params.get("entry") == "home"
            dest = "home" if home_entry else KINDS[entry]["step"]
            heading = tr("知乎登录", "Zhihu sign in") if home_entry else title
            intro = (tr("使用知乎账号登录主站，用于题目评分、提交单位 Logo 或绑定贡献榜署名。",
                        "Sign in with your Zhihu account to rate tasks, submit logos, or link leaderboard attribution.")
                      if home_entry else tr("仅限管理员使用知乎账号登录。", "Sign in with an administrator's Zhihu account.")
                      if entry == "sponsor" else tr("使用知乎账号登录后填写单位资料，前往爱发电捐助指定方案，确认到账后提交审核。", "Sign in with Zhihu, fill in the organization details and donate on Afdian. Submit for review after payment is confirmed."))
            return settings_page(200, lang, heading, f'<section class="card signin"><p>{intro}</p>'
                        f'<form action="/auth/zhihu/start" method="post">{csrf}<input type="hidden" name="next" value="{dest}">'
                        f'<button class="primary">{tr("使用知乎登录","Sign in with Zhihu")}</button></form></section>')
        return msg(403, tr("请先登录知乎。","Please sign in with Zhihu."))
    admin = db.execute("SELECT 1 FROM site_admins WHERE subject=?", (uid,)).fetchone()
    if entry == "sponsor" and not admin:
        return msg(403, tr("此入口仅限管理员访问。", "Administrator access required."))
    if method == "POST":
        if not same_origin_request(headers, ORIGIN) or not hmac.compare_digest(str(params.get("csrf","")).encode(),row["csrf"].encode()):
            return msg(403, tr("请刷新后重试。","Refresh and try again."))
        if path == DESK+"/logout":
            db.execute("DELETE FROM sessions WHERE sid=?", (row["sid"],))
            return redirect("/?lang="+lang)
        if path == DESK + '/subscription-status':
            active = bool(billing.expires_at(db, uid))
            return 200, {'Content-Type': 'application/json'}, json.dumps({'active': active}).encode()
        if path == DESK + "/checkout":
            if entry != "participant" or billing.expires_at(db, uid) or db.execute(
                    "SELECT 1 FROM sponsor_logos WHERE owner=? AND kind='participant' AND access_type='legacy' AND participant_duplicate=0",
                    (uid,)).fetchone():
                return redirect(desk_link(entry, lang))
            name = params.get('name', '').strip()
            if not 1 <= len(name) <= 80 or not name.isprintable():
                return msg(400, tr('请填写 1–80 字的单位全称。', 'Enter the full organization name (1–80 characters).'))
            return redirect(billing.checkout_url(db, uid, name))
        if path == DESK+"/upload":
            editing = "id" in params
            if editing and (entry != "participant" or not re.fullmatch(r"[1-9][0-9]{0,15}", params["id"])):
                return msg(400, tr("无效的参与单位。", "Invalid participating organization."))
            name = params.get("name","").strip()
            if not 1 <= len(name) <= 80:
                return msg(400, tr("单位名须为 1–80 字。","Use a name of 1–80 characters."))
            try:
                website = website_url(params.get("website", ""))
            except ValueError:
                return msg(400, tr("请输入以 https:// 或 http:// 开头、带域名的完整官网地址，或留空。",
                                   "Enter a full website URL starting with https:// or http://, or leave it blank."))
            raw = params.get("logo", b"")
            if len(raw) > FILE_LIMIT:
                return upload_error(lang, kind=entry)
            if not raw and not editing:
                return msg(400, tr("请选择单位 Logo。", "Select an organization logo."))
            try:
                png = logo_png(raw) if raw else None
            except Image.DecompressionBombError:
                return upload_notice(400, lang, tr("图片尺寸过大，请缩小后重试。", "The image dimensions are too large. Resize it and retry."), entry)
            except InvalidLogo as error:
                message = (tr("请上传静态图片，动态图片不受支持。", "Choose a static image; animated images are unsupported.")
                           if str(error) == "animated" else
                           tr("图片最多 800 万像素，单边最多 4096 像素，请缩小后重试。", "Resize the image to at most 8 MP and 4096 pixels per side."))
                return upload_notice(400, lang, message, entry)
            except (UnidentifiedImageError, OSError, ValueError, TypeError, SyntaxError):
                return upload_notice(400, lang, tr("图片无法读取，请重新导出为 PNG、JPEG 或 WebP 后重试。", "Export the image again as PNG, JPEG or WebP and retry."), entry)
            now = int(time.time())
            profile = session_profile(row)
            db.execute("BEGIN IMMEDIATE")
            if entry == "participant":
                current = db.execute("""SELECT id,revision,name,website,png,access_type,state FROM sponsor_logos
                                        WHERE owner=? AND kind='participant' AND participant_duplicate=0""", (uid,)).fetchone()
                legacy_edit = editing and current and current["access_type"] == "legacy" and params["id"] == str(current["id"])
                if not legacy_edit and billing.expires_at(db, uid) <= time.time():
                    return msg(403, tr("请先订阅爱发电「登记挂上参与单位 Logo」方案，确认到账后再提交。",
                                       "An active Afdian participating organization subscription is required to submit."))
                if editing:
                    if not current or params["id"] != str(current["id"]):
                        return msg(404, tr("找不到你要编辑的参与单位。", "Your participating organization could not be found."))
                    if str(current["revision"]) != params.get("revision", "0"):
                        return msg(409, tr("单位资料已更新，请刷新后重试。", "The organization details changed. Refresh and retry."))
                    if not png and not current["png"]:
                        return msg(400, tr("请重新上传单位 Logo。", "Upload an organization logo to resubmit."))
                    if (current["state"] == "archived" or name != current["name"] or website != current["website"]
                            or (png is not None and png != current["png"])):
                        db.execute("""UPDATE sponsor_logos SET name=?, website=?, png=COALESCE(?,png),
                                      state='pending', reviewer=NULL, reviewed=NULL, submitted=?, revision=revision+1
                                      WHERE id=? AND owner=? AND kind='participant' AND participant_duplicate=0""",
                                   (name, website, png, now, current["id"], uid))
                    return redirect(desk_link(entry, lang))
                if current:
                    return msg(409, tr("你已申请过一个参与单位，请返回设置编辑。", "You already have a participating organization. Return to settings to edit it."))
            ident = logo_publication.next_logo_id(db)
            db.execute("INSERT INTO sponsor_logos(id,owner,name,png,submitted,website,owner_name,owner_url,owner_avatar,kind,access_type)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (ident, uid, name, png, now, website, profile["name"], profile["profile_url"], profile["avatar_url"], entry,
                        "internal" if entry == "sponsor" else "subscription"))
        elif path == DESK+"/review":
            if not admin:
                return msg(403, tr("需要管理员权限。","Administrator access required."))
            decision = params.get("decision")
            if decision not in ("approved","rejected","withdrawn"):
                return msg(400, tr("无效操作。","Invalid action."))
            target = params.get("kind", "")
            now = int(time.time())
            db.execute("BEGIN IMMEDIATE")
            item = db.execute(f"SELECT kind,revision FROM sponsor_logos WHERE id=? AND participant_duplicate=0 AND ({eligible(db)})",
                              (params.get("id"),)).fetchone()
            if not item or params.get("revision", "0") != str(item["revision"]):
                return msg(409, tr("单位资料已变更，请刷新后审核。", "The submission changed. Refresh before reviewing."))
            if target and target != item["kind"]:
                return msg(400, tr("审核时不能更改分区。", "Review cannot change the section."))
            expected = "approved" if decision == "withdrawn" else "pending"
            changed = db.execute(f"""UPDATE sponsor_logos SET state=?,reviewer=?,reviewed=?,revision=revision+1,
                png=CASE WHEN ?='approved' THEN png ELSE NULL END WHERE id=? AND state=? AND revision=? AND ({eligible(db)})""",
                (decision,uid,now,decision,params.get("id"),expected,item["revision"])).rowcount
            if not changed:
                return msg(409, tr("状态已变更，请刷新。","State changed. Refresh the page."))
        elif path == DESK + "/order":
            if not admin:
                return msg(403, tr("需要管理员权限。", "Administrator access required."))
            kind = params.get("kind", "")
            if kind not in KINDS:
                return msg(400, tr("请先选择要排序的分区。", "Choose a section to reorder first."))
            original = params.get("original", "").split(",")
            order = params.get("order", "").split(",")
            db.execute("BEGIN IMMEDIATE")
            current = [str(item[0]) for item in db.execute(
                f"SELECT id FROM sponsor_logos WHERE state='approved' AND kind=? AND participant_duplicate=0 AND ({eligible(db)}) ORDER BY {DISPLAY_ORDER}", (kind,))]
            if original != current:
                return msg(409, tr("展示列表已变更，请返回「已展示」重新排序。", "The display list changed. Reorder it from the Approved tab."))
            if len(order) != len(current) or set(order) != set(current):
                return msg(400, tr("排序数据不完整，请返回列表重试。", "The order is incomplete. Return to the list and retry."))
            db.executemany("UPDATE sponsor_logos SET display_position=? WHERE id=?", enumerate(order))
            return redirect(f"{DESK}?view=approved&kind={kind}")
        else:
            return msg(404, "404")
        return redirect(desk_link(entry, lang))
    preview = re.fullmatch(re.escape(DESK)+r"/preview/([1-9][0-9]{0,15})",path)
    if preview:
        image = db.execute(f"""SELECT png FROM sponsor_logos WHERE id=? AND participant_duplicate=0 AND png IS NOT NULL
                              AND ((owner=? AND kind='participant') OR (? AND state!='archived' AND ({eligible(db)})))""",
                           (preview[1],uid,bool(admin))).fetchone()
        if not image:
            return msg(404,"404")
        body = render_preview(image[0])
        etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
        cached = {"Content-Type": "image/png", "ETag": etag, "Cache-Control": "private, no-cache"}
        if headers.get("If-None-Match", "").strip() == etag:
            return (304, cached, b"")
        return (200, cached, body)
    if path != DESK:
        return msg(404, "404")
    current = None
    if entry == "participant":
        current = db.execute("SELECT id,name,website,png IS NOT NULL,state,revision,access_type FROM sponsor_logos "
                             "WHERE owner=? AND kind='participant' AND participant_duplicate=0", (uid,)).fetchone()
    can_submit = (entry == "sponsor" or (current and current["access_type"] == "legacy")
                  or billing.expires_at(db, uid) > time.time())
    upload_heading = tr("编辑参与单位", "Edit participating organization") if current else tr("提交单位 Logo", "Submit a logo")
    section_links = "".join(f'<a href="{escape(desk_link(key, lang))}"{(" aria-current=page" if key == entry else "")}>'
                            f'{tr(*meta["heading"])}</a>' for key, meta in KINDS.items() if admin or key == "participant")
    name = website = edit_fields = preview = ""
    logo_label = "Logo"
    logo_required = " required"
    submit_label = tr("提交审核", "Submit for review")
    if entry == "participant":
        hint = tr("每个知乎账号可申请一个参与单位。", "Each Zhihu account can register one participating organization.")
    else:
        upload_heading = tr("录入赞助单位", "Add a sponsoring organization")
        hint = tr("仅管理员可录入赞助单位，内部审核通过后展示。",
                  "Only administrators can add sponsors. Publication requires internal approval.")
    if current and can_submit:
        ident, name, website, has_logo, state, revision, _ = current
        edit_fields = (f'<input type="hidden" name="id" value="{ident}">'
                       f'<input type="hidden" name="revision" value="{revision}">')
        submit_label = tr("保存并提交审核", "Save and submit for review")
        if has_logo:
            logo_required = ""
            logo_label = tr("更换 Logo（选填）", "Replace logo (optional)")
            preview = (f'<span class="preview"><img src="{DESK}/preview/{ident}?v={revision}" width="80" height="53" '
                       f'alt="{tr("当前 Logo", "Current logo")}"></span>')
        if state == "approved":
            hint = tr("修改后，单位将暂时从首页撤下，重新审核通过后展示。",
                      "After an edit, your organization will be hidden from the homepage until approved again.")
        elif state == "archived":
            hint = tr("已保留原有资料，请确认后重新提交审核。", "Review your saved details and resubmit for approval.")
    upload = (f'<section class="card upload"><h2>{upload_heading}</h2>'
              f'<nav class="filters" aria-label="{tr("投稿分区","Submission section")}">{section_links}</nav>')
    form_id = 'logo-upload' if can_submit else 'participant-draft'
    controls = f'<button class="primary">{submit_label}</button>'
    if not can_submit:
        if current:
            edit_fields = (f'<input type="hidden" name="id" value="{current[0]}">'
                           f'<input type="hidden" name="revision" value="{current[5]}">')
        hint = tr('请保留本页。单位全称将自动填入爱发电留言。捐助「登记挂上参与单位 Logo」方案后，回到本页提交审核。审核通过后在订阅有效期内展示。',
                  'Keep this tab open. Your organization name will be prefilled on Afdian. Return here after donating to submit for review. Approved logos appear during your subscription.')
        upload += (f'<form id="participant-checkout" method="post" action="{DESK}/checkout" target="_blank" rel="noopener" hidden>{csrf}'
                   '<input type="hidden" name="name"></form>')
        seconds = donations.sync_interval()
        duration = (tr(f'{seconds} 秒', f'{seconds} seconds') if seconds % 60 else
                    tr(f'{seconds // 60} 分钟', 'minute' if seconds == 60 else f'{seconds // 60} minutes'))
        delay = tr(f'爱发电订单同步有延迟，官网约每 {duration} 同步一次。', f'Afdian orders sync about every {duration}.')
        controls = (f'<p data-sync-hint><strong>{delay}</strong> '
                    f'{tr("捐助后请保留本页，稍后点击「刷新捐助状态」。请勿刷新整个页面或重复捐助。", "Keep this tab open after donating and click “Check donation status” later. Do not reload the page or pay again.")}</p>'
                    f'<button class="primary" disabled>{tr("前往爱发电捐助", "Donate on Afdian")} ↗</button>'
                    f'<button type="button" data-refresh>{tr("刷新捐助状态", "Check donation status")}</button>'
                    f'<p role="status" class="hint"></p><noscript>{tr("请启用 JavaScript 后继续。", "Enable JavaScript to continue.")}</noscript>')
    upload += (
            f'<form id="{form_id}" data-max-bytes="{FILE_LIMIT}" data-desk="{escape(desk_link(entry, lang))}" method="post" '
            f'action="{DESK}/upload?lang={lang}&amp;kind={entry}" enctype="multipart/form-data">{csrf}{edit_fields}'
            f'<input type="hidden" name="kind" value="{entry}">'
            f'<label>{tr("单位全称","Full organization name") if not can_submit else tr("单位名称","Organization")} <input name="name" maxlength="80" value="{escape(name)}" required></label>'
            f'<label>{tr("官网地址（选填）","Official website (optional)")} '
            f'<input name="website" type="url" maxlength="2048" value="{escape(website)}" placeholder="https://example.org"></label>'
            f'<label>{logo_label}{preview}<input type="file" name="logo" accept="image/png,image/jpeg,image/webp"{logo_required}></label>'
            f'<p class="hint">{tr("PNG、JPEG 或 WebP，最大 4 MiB、800 万像素，单边最多 4096 像素。仅上传获授权的标识，审核通过后公开。","PNG, JPEG or WebP, up to 4 MiB, 8 MP and 4096 px per side. Submit authorized artwork for public display after review.")}</p>'
            f'<p class="hint">{hint}</p>'
            f'<p class="upload-feedback" role="alert" hidden></p>'
            f'{controls}</form></section>')
    labels = {"pending":tr("待审核","Pending"),"approved":tr("已展示","Approved"),"rejected":tr("已拒绝","Rejected"),"withdrawn":tr("已撤下","Withdrawn")}
    items = db.execute(f"""SELECT id,name,state,website,owner,owner_name,owner_url,owner_avatar,kind,revision FROM sponsor_logos
        WHERE ((owner=? AND kind='participant') OR ?) AND participant_duplicate=0 AND state!='archived' AND ({eligible(db)})
        ORDER BY (state='pending') DESC, CASE WHEN state='approved' THEN 0 ELSE 1 END, kind, {DISPLAY_ORDER}""",
                       (uid,bool(admin))).fetchall()
    profiles = (submitter_profiles(db, {item[4] for item in items if not item[5] and not item[6]})
                if admin else {})
    selected = params.get("view")
    filters = {"all": tr("全部","All"), **labels}
    if selected not in filters:
        selected = "all"
    counts = {key: 0 for key in labels}
    for item in items:
        counts[item[2]] += 1
    counts["all"] = len(items)
    partition = params.get("kind") if params.get("kind") in KINDS else ""
    kept = f"&amp;kind={partition}" if partition else ""
    tabs = "".join(f'<a href="{DESK}?view={key}{kept}"{(" aria-current=page" if selected == key else "")}>'
                   f'{label} <span>{counts[key]}</span></a>' for key, label in filters.items())
    sections = "".join(f'<a href="{DESK}?view={selected}{"&amp;kind=" + key if key else ""}"'
                       f'{(" aria-current=page" if key == partition else "")}>'
                       f'{tr(*KINDS[key]["heading"]) if key else tr("全部分区","All sections")}</a>'
                       for key in ("", *KINDS) if admin or key == "participant")
    heading = tr("管理员审核","Administrator review") if admin else tr("我的投稿","My submissions")
    section_label = tr("分区","Section")
    queue = [f'<section class="card queue"><h2>{heading}</h2><nav class="filters" aria-label="{heading}">{tabs}</nav>'
             f'<nav class="filters partitions" aria-label="{section_label}">{sections}</nav>']
    shown = [item for item in items
             if selected in ("all", item[2]) and (not partition or kind_param(item[8]) == partition)]
    approved = [item for item in items if item[2] == "approved" and kind_param(item[8]) == partition]
    sorting = admin and selected == "approved" and bool(partition) and len(approved) > 1
    if sorting:
        original = ",".join(str(item[0]) for item in approved)
        queue.append(f'<form id="sponsor-order" method="post" action="{DESK}/order" hidden>{csrf}'
                     f'<input type="hidden" name="original" value="{original}">'
                     f'<input type="hidden" name="order" value="{original}">'
                     f'<input type="hidden" name="kind" value="{partition}">'
                     f'<p class="hint">{tr("拖动排序手柄，或用上移、下移按钮。","Drag the handle or use the move buttons.")}</p>'
                     f'<button class="primary" disabled>{tr("保存顺序","Save order")}</button></form>'
                     '<div id="sponsor-sort-list">')
    if not shown:
        queue.append(f'<p class="empty">{tr("暂无符合条件的投稿。","No submissions in this view.")}</p>')
    actions = {"approved":tr("通过","Approve"),"rejected":tr("拒绝","Reject"),"withdrawn":tr("撤下","Withdraw")}
    for i, name, state, website, owner, owner_name, owner_url, owner_avatar, row_kind, revision in shown:
        item_kind = kind_param(row_kind)
        queue.append(f'<article class="submission" data-sponsor-id="{i}">' if sorting else '<article class="submission">')
        if sorting:
            queue.append(f'<div class="sort-controls" hidden><span class="drag-handle" draggable="true" aria-hidden="true">⠿</span>'
                         f'<button type="button" data-move="-1" aria-label="{tr("上移","Move up")} {escape(name)}">↑</button>'
                         f'<button type="button" data-move="1" aria-label="{tr("下移","Move down")} {escape(name)}">↓</button></div>')
        if state in ("pending","approved"):
            queue.append(f'<div class="preview"><img loading="lazy" decoding="async" width="80" height="53" src="{DESK}/preview/{i}?v={revision}" alt=""></div>')
        link = f'<p class="hint">{website_link(website, escape(website))}</p>' if website else ""
        submitter = (submitter_line(owner, owner_name, owner_url, owner_avatar, tr, profiles.get(owner, ("", "", "")))
                     if admin else "")
        queue.append(f'<div class="submission-info"><strong>{escape(name)}</strong>'
                     f'<span class="status {state}">{labels[state]}</span>'
                     f'<span class="partition">{tr(*KINDS[item_kind]["heading"])}</span>{link}{submitter}</div>')
        if admin and state in ("pending","approved"):
            buttons = ("approved","rejected") if state == "pending" else ("withdrawn",)
            queue.append(f'<form class="review" method="post" action="{DESK}/review">{csrf}'
                         f'<input type="hidden" name="id" value="{i}">'
                         f'<input type="hidden" name="revision" value="{revision}">'
                         f'<input type="hidden" name="kind" value="{item_kind}">')
            for value in buttons:
                style = "primary" if value == "approved" else "danger"
                queue.append(f'<button class="{style}" name="decision" value="{value}">{actions[value]}</button>')
            queue.append('</form>')
        queue.append('</article>')
    if sorting:
        queue.append('</div>')
    queue.append('</section>')
    account = (f'<section class="card account"><h2>{tr("知乎账号","Zhihu account")}</h2>'
               f'<p class="hint">UID {escape(row["subject"])}</p>'
               f'<a href="/auth/zhihu?lang={lang}">{tr("贡献榜署名","Leaderboard attribution")}</a>'
               f'<form method="post" action="{DESK}/logout">{csrf}<button>{tr("退出登录","Sign out")}</button></form></section>')
    return settings_page(200, lang, tr(*KINDS[entry]["page"]),
                         '<div class="layout">'+''.join(queue)+'<aside>'+upload+account+'</aside></div>')
