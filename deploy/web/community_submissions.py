import json
import os
import re
import sqlite3
from contextlib import closing
from html import escape
from pathlib import Path
from urllib.parse import urlsplit


DESK = "/auth/zhihu/community"
NEXT_STEP = "community"
DESTINATION = DESK + "?lang={lang}"
FORM_LIMIT = 32768
FIELDS = {
    "title": ("作品标题", "Title", 120),
    "description": ("作品说明", "Description", 1000),
    "purpose": ("用途", "Purpose", 400),
    "url": ("作品链接", "Work URL", 1000),
}
STATES = {
    "pending": ("待审核", "Pending review"),
    "approved": ("已通过", "Approved"),
    "rejected": ("已拒绝", "Rejected"),
    "withdrawn": ("已撤下", "Withdrawn"),
}
REVIEW = {
    "approve": ("pending", "approved", "通过", "Approve"),
    "reject": ("pending", "rejected", "拒绝", "Reject"),
    "withdraw": ("approved", "withdrawn", "撤下", "Withdraw"),
}


def setup(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS community_works (
            id INTEGER PRIMARY KEY, owner_uid TEXT NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL, purpose TEXT NOT NULL,
            url TEXT NOT NULL, author TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','withdrawn')),
            version INTEGER NOT NULL CHECK (version > 0)
        );
        CREATE INDEX IF NOT EXISTS community_works_owner ON community_works(owner_uid, id);
        CREATE INDEX IF NOT EXISTS community_works_status ON community_works(status, id);
        CREATE TABLE IF NOT EXISTS community_work_audit (
            work_id INTEGER NOT NULL, version INTEGER NOT NULL,
            actor_uid TEXT NOT NULL, action TEXT NOT NULL,
            before_status TEXT, after_status TEXT NOT NULL,
            occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (work_id, version)
        );
    """)


PUBLIC_PAGE_SIZE = 24


def _approved_works(db_path, *, before=None, limit=None):
    path = Path(db_path).resolve()
    if not path.is_file():
        return []
    from .core_postgres import connect
    pg = connect(path, read_only=True, pooled=True)
    with closing(pg or sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='community_works'").fetchone():
            return []
        query = """SELECT id, title, description, purpose, url, author FROM community_works
                   WHERE status='approved'"""
        params = []
        if before is not None:
            query += " AND id < ?"
            params.append(before)
        query += " ORDER BY id DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        return [dict(row) for row in db.execute(query, params)]


def public_works(db_path) -> list[dict]:
    """The server-rendered workshop still displays the full list."""
    rows = _approved_works(db_path)
    for row in rows:
        del row["id"]
    return rows


def public_page(db_path, before=None):
    # Advance past rejected URLs as well, even when the entire page is filtered.
    rows = _approved_works(db_path, before=before, limit=PUBLIC_PAGE_SIZE + 1)
    cursor = str(rows[PUBLIC_PAGE_SIZE - 1]["id"]) if len(rows) > PUBLIC_PAGE_SIZE else None
    return rows[:PUBLIC_PAGE_SIZE], cursor


def is_route(path):
    return path == DESK or path.startswith(DESK + "/")


def reviewer(uid):
    return bool(re.fullmatch(r"[1-9][0-9]{0,19}", uid) and
                uid in {p.strip() for p in os.getenv("GOLDBACH_COMMUNITY_REVIEWER_UIDS", "").split(",")})


def valid_url(value):
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in '\\<>"' for c in value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if url.scheme not in ("https", "http") or not host or "@" in url.netloc or "%" in url.netloc:
            return False
        if url.netloc.startswith("["):
            if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", url.netloc):
                return False
        else:
            if not re.fullmatch(r"[^:]+(?::[0-9]+)?", url.netloc):
                return False
            hostname = host.encode("idna").decode("ascii").removesuffix(".")
            if len(hostname) > 253 or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                              for label in hostname.split(".")):
                return False
        return url.port is None or 0 < url.port <= 65535
    except (ValueError, UnicodeError):
        return False


def submitted_fields(params):
    values = []
    for key, (_, _, limit) in FIELDS.items():
        raw = params.get(key, "")
        value = raw.strip()
        if not 0 < len(value) <= limit or any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            return None
        if key == "url" and not valid_url(value):
            return None
        values.append(value)
    return values


def workbench(db, session, lang, page):
    en = lang == "en"
    uid, csrf = session["subject"], session["csrf"]

    def tr(zh, english):
        return english if en else zh

    def form(action, button, fields="", work=None):
        hidden = f'<input type="hidden" name="csrf" value="{escape(csrf)}"><input type="hidden" name="lang" value="{lang}">'
        if work is not None:
            hidden += (f'<input type="hidden" name="id" value="{work["id"]}">'
                       f'<input type="hidden" name="version" value="{work["version"]}">')
        return f'<form method="post" action="{DESK}/{action}">{hidden}{fields}<button>{button}</button></form>'

    def editors(work=None):
        labels = []
        for key, (zh, english, limit) in FIELDS.items():
            value = escape(work[key]) if work is not None else ""
            attrs = f'name="{key}" maxlength="{limit}" required'
            if key in ("description", "purpose"):
                field = f'<textarea {attrs} rows="3">{value}</textarea>'
            else:
                input_type = "url" if key == "url" else "text"
                field = f'<input type="{input_type}" {attrs} value="{value}">'
            labels.append(f'<label>{tr(zh, english)} {field}</label>')
        return "".join(labels)

    body = [f'<p>{tr("通过审核后，作品及你的知乎昵称会公开展示；修改后需重新审核。", "Approved works and your Zhihu display name are public. Edits require a new review.")}</p>',
            form("create", tr("提交作品", "Submit work"), editors()),
            f'<h2>{tr("我的作品", "My submissions")}</h2>']
    for work in db.execute("SELECT * FROM community_works WHERE owner_uid=? ORDER BY id DESC", (uid,)):
        body.append(f'<section><h3>{escape(work["title"])}</h3><p>{tr(*STATES[work["status"]])}</p>'
                    + form("edit", tr("保存并重新送审", "Save and resubmit"), editors(work), work) + '</section>')
    if reviewer(uid):
        body.append(f'<h2>{tr("作品审核", "Review submissions")}</h2>')
        for work in db.execute("""
            SELECT * FROM community_works WHERE status IN ('pending','approved') AND owner_uid<>?
            ORDER BY status DESC, id DESC
        """, (uid,)):
            body.append(f'<section><h3>{escape(work["title"])}</h3><p>{escape(work["author"])} · {tr(*STATES[work["status"]])}</p>'
                        f'<p>{escape(work["description"])}</p><p>{escape(work["purpose"])}</p>'
                        f'<p><a href="{escape(work["url"])}" target="_blank" rel="noopener noreferrer">{escape(work["url"])}</a></p>')
            for action, (source, _, zh, english) in REVIEW.items():
                if source == work["status"]:
                    body.append(form(action, tr(zh, english), work=work))
            body.append("</section>")
    other_lang, other_label = ("zh", "中文") if en else ("en", "English")
    body.append(
        f'<p><a href="/community/?lang={lang}">{tr("返回创意工坊", "Back to Creative Workshop")}</a>'
        f' · <a href="{DESK}?lang={other_lang}">{other_label}</a></p>'
    )
    return page(200, tr("社区作品工作台", "Community works desk"), "".join(body), lang)


def write(db, path, params, session, lang, page, redirect):
    destination = DESTINATION.format(lang=lang)

    def error(status, zh, en):
        return page(status, en if lang == "en" else zh,
                    f'<p><a href="{destination}">返回工作台 / Back to the desk</a></p>', lang)

    action = path[len(DESK) + 1:]
    if action not in ("create", "edit", *REVIEW):
        return error(404, "此页面不存在", "Page not found")
    uid = session["subject"]
    if action in REVIEW and not reviewer(uid):
        return error(403, "没有审核权限", "Reviewer access required")
    if action in ("create", "edit"):
        fields = submitted_fields(params)
        if fields is None:
            return error(400, "请填写所有字段并提供有效的 HTTP(S) 链接", "Complete all fields and provide a valid HTTP(S) URL")
    if action == "create":
        author = json.loads(session["profile"])["name"]
        work_id = db.execute("""
            INSERT INTO community_works (owner_uid, title, description, purpose, url, author, status, version)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', 1)
        """, (uid, *fields, author)).lastrowid
        previous, status, version = None, "pending", 1
    else:
        numbers = [params.get(key, "") for key in ("id", "version")]
        if not all(re.fullmatch(r"[1-9][0-9]{0,17}", value) for value in numbers):
            return error(400, "作品编号或版本不正确", "Invalid work ID or version")
        work_id, expected = map(int, numbers)
        work = db.execute("SELECT owner_uid, status, version FROM community_works WHERE id=?", (work_id,)).fetchone()
        if not work or (action == "edit" and work["owner_uid"] != uid):
            return error(404, "作品不存在", "Work not found")
        if action in REVIEW and work["owner_uid"] == uid:
            return error(403, "不能审核自己的作品", "You cannot review your own work")
        previous = work["status"]
        source, status = REVIEW[action][:2] if action in REVIEW else (previous, "pending")
        if expected != work["version"] or previous != source:
            return error(409, "作品已更新或状态已改变，请重新打开工作台", "Work changed; reopen the desk and try again")
        version = expected + 1
        if action == "edit":
            db.execute("""
                UPDATE community_works SET title=?, description=?, purpose=?, url=?, status=?, version=? WHERE id=?
            """, (*fields, status, version, work_id))
        else:
            db.execute("UPDATE community_works SET status=?, version=? WHERE id=?", (status, version, work_id))
    db.execute("""
        INSERT INTO community_work_audit (work_id, version, actor_uid, action, before_status, after_status)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (work_id, version, uid, action, previous, status))
    return redirect(destination)
