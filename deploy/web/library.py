"""Paper catalogue and delegated site administration. All writes use the core writer lock."""
from contextlib import closing
import json
import re
import secrets
import sqlite3
import time
from urllib.error import HTTPError
from http.client import HTTPException

from . import paper_sources
from .three_db_guard import connect_service

PATH = "/auth/zhihu/sponsors/library"
GRADES = ("", "C", "N", "R", "SR", "SSR", "UR", "EX")


def response(code, **data):
    return code, {"Content-Type": "application/json; charset=utf-8"}, json.dumps(data).encode()


def catalogue(db, admin=False):
    result = []
    query = "SELECT * FROM site_papers" + ("" if admin else " WHERE status='published'")
    for row in db.execute(query):
        overrides = json.loads(row["overrides_json"])
        rating = overrides.pop("rating", {})
        paper = {**json.loads(row["metadata_json"]), **overrides,
                 "grade": rating.get("grade", ""), "position": rating.get("position", 0),
                 "id": row["id"], "pinned": bool(row["pinned"])}
        # An edited English abstract supersedes the imported translation.
        # Hide stale abstract_zh so clients do not render it beside the override.
        if overrides.get("abstract"):
            paper.pop("abstract_zh", None)
        if admin:
            paper.update(status=row["status"], revision=row["revision"],
                         overrides=overrides, grade_reason=rating.get("reason", ""))
        result.append(paper)
    return sorted(result, key=lambda p: (p["pinned"], GRADES.index(p["grade"]),
                  -(p["position"] or 10**9), p.get("published_at") or "", p["id"]), reverse=True)


def public(path):
    with closing(connect_service(path, read_only=True, pooled_read=True)) as db:
        db.row_factory = sqlite3.Row
        return {"papers": catalogue(db)}


def role(db, uid):
    row = db.execute("SELECT slot FROM site_admins WHERE subject=?", (uid,)).fetchone()
    return ("root" if row[0] == "initial" else "admin") if row else None


def audit(db, uid, action, target, before=None, after=None):
    db.execute("INSERT INTO site_admin_logs VALUES (?,?,?,?,?,?,?)",
               (secrets.token_hex(16), uid, action, target, json.dumps(before), json.dumps(after), int(time.time())))


def grant(db, actor, subject, name, url):
    now = int(time.time())
    db.execute("INSERT INTO site_admins(subject) VALUES (?)", (subject,))
    db.execute("INSERT INTO site_admin_profiles VALUES (?,?,?,?,?)",
               (subject, name, url, actor, now))
    if url:
        db.execute("DELETE FROM site_admin_invites WHERE profile_url=?", (url,))
    audit(db, actor, "grant", subject, after=url)


def activate(db, profile):
    uid, url = profile["subject"], profile.get("profile_url") or ""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_admin_profiles'").fetchone():
        return
    if role(db, uid):
        db.execute("""INSERT INTO site_admin_profiles VALUES (?,?,?,?,?)
                      ON CONFLICT(subject) DO UPDATE SET name=excluded.name,
                      profile_url=COALESCE(NULLIF(excluded.profile_url,''),site_admin_profiles.profile_url)""",
                   (uid, profile["name"], url, uid, int(time.time())))
        return
    if not url:
        return
    invite = db.execute("""SELECT i.added_by FROM site_admin_invites i JOIN site_admins a ON a.subject=i.added_by
                          WHERE i.profile_url=? AND i.expires>?""", (url, int(time.time()))).fetchone()
    if invite:
        grant(db, invite[0], uid, profile["name"], url)


def signed_in(db, subject, url, now):
    # Only the server-side OAuth session can establish a UID/profile match.
    sql = "SELECT subject,profile FROM sessions WHERE expires>? AND subject IS NOT NULL"
    args = (now,)
    if subject:
        sql += " AND subject=?"
        args += (subject,)
    matches = {}
    for uid, raw in db.execute(sql + " ORDER BY expires DESC", args):
        if not raw:
            continue
        profile = json.loads(raw)
        if profile.get("subject") != uid or not profile.get("name"):
            continue
        if subject or (url and profile.get("profile_url") == url):
            matches.setdefault(uid, profile)
    if len(matches) > 1:
        return None
    return next(iter(matches.values()), {})


def invite_admin(db, actor, root, target, pending):
    now = int(time.time())
    subject = target if re.fullmatch(r"[1-9][0-9]{0,19}", target) else ""
    url = ""
    if pending:
        if not subject:
            return response(400, error="uid")
        row = db.execute("SELECT added_by FROM site_admin_invites WHERE profile_url=? AND expires>?",
                         (pending, now)).fetchone()
        if not row or (not root and row[0] != actor):
            return response(409, error="stale")
        url = pending
    elif not subject:
        match = re.fullmatch(r"(?:https://(?:www\.)?zhihu\.com/people/)?([\w-]{1,120})/?(?:[?#].*)?", target)
        if not match or target.isdecimal() or (target[0] in "+-" and target[1:].isdecimal()):
            return response(400, error="profile")
        url = "https://www.zhihu.com/people/" + match[1]
    profile = signed_in(db, subject, url, now)
    if profile is None:
        return response(409, error="identity")
    verified = profile.get("profile_url")
    if verified and url and verified != url:
        return response(409, error="identity")
    subject = subject or profile.get("subject")
    url = verified or url
    if ((subject and role(db, subject)) or
            (url and db.execute("SELECT 1 FROM site_admin_profiles WHERE profile_url=?", (url,)).fetchone())):
        return response(409, error="duplicate")
    if subject:
        grant(db, actor, subject, profile.get("name", ""), url)
        return response(200, ok=True, granted=True)
    db.execute("DELETE FROM site_admin_invites WHERE expires<=?", (now,))
    if db.execute("SELECT 1 FROM site_admin_invites WHERE profile_url=?", (url,)).fetchone():
        return response(409, error="duplicate")
    db.execute("INSERT INTO site_admin_invites VALUES (?,?,?,?)", (url, actor, now, now + 7*86400))
    audit(db, actor, "invite", url)
    return response(200, ok=True, granted=False)


def member_action(db, uid, root, action, p):
    target = p.get("target", "").strip().rstrip("/")
    if action == "invite":
        return invite_admin(db, uid, root, target, p.get("pending", ""))
    elif not root:
        return response(403, error="root")
    elif action == "revoke":
        if role(db, target) != "admin":
            return response(403, error="protected")
        db.execute("DELETE FROM site_admins WHERE subject=? AND slot IS NULL", (target,))
        db.execute("DELETE FROM site_admin_profiles WHERE subject=?", (target,))
        db.execute("DELETE FROM site_admin_invites WHERE added_by=?", (target,))
        audit(db, uid, action, target)
    elif action == "cancel":
        db.execute("DELETE FROM site_admin_invites WHERE profile_url=?", (target,))
        audit(db, uid, action, target)
    return response(200, ok=True)


def save(db, uid, p, metadata):
    ident = p.get("id")
    status = p.get("status", "published")
    if status not in ("published", "hidden", "deleted"):
        return response(400, error="status")
    current = db.execute("SELECT * FROM site_papers WHERE id=?", (ident,)).fetchone()
    if ident and (not current or str(current["revision"]) != p.get("revision")):
        return response(409, error="stale")
    old = dict(current) if current else None
    if metadata:
        key = metadata["source"], metadata["external_id"]
        for item in catalogue(db, True):
            if item["id"] != ident and any(paper_sources.identify(link)[:2] == key
                                          for link in [item["url"], *item.get("related", [])]):
                return response(409, error="duplicate")
        if current:
            previous = json.loads(current["metadata_json"])
            if key == (current["source"], current["external_id"]):
                if previous.get("kind") == "research":
                    metadata = previous
                for field in ("related", "resources"):
                    if field in previous:
                        metadata[field] = previous[field]
    elif current:
        metadata = json.loads(current["metadata_json"])
    else:
        return response(400, error="link")
    overrides = json.loads(current["overrides_json"]) if current else {}
    for field in ("title", "authors", "abstract"):
        if field in p:
            value = p[field].strip()
            if value:
                overrides[field] = [s.strip() for s in value.splitlines() if s.strip()] if field == "authors" else value
            else:
                overrides.pop(field, None)
    now = int(time.time())
    rating = overrides.get("rating", {})
    grade = p.get("grade", rating.get("grade", ""))
    reason = p.get("grade_reason", rating.get("reason", "")).strip()
    if grade not in GRADES or len(reason) > 500:
        return response(400, error="grade")
    if (grade, reason) != (rating.get("grade", ""), rating.get("reason", "")):
        position = rating.get("position", 0) if grade == rating.get("grade") else 0
        overrides["rating"] = dict(grade=grade, reason=reason, position=position, by=uid, at=now)
    ident = ident or secrets.token_hex(16)
    data = (metadata["source"], metadata["external_id"], json.dumps(metadata), json.dumps(overrides),
            status, int(p.get("pinned") == "1"), uid, now, ident)
    if current:
        db.execute("""UPDATE site_papers SET source=?,external_id=?,metadata_json=?,overrides_json=?,
                      status=?,pinned=?,updated_by=?,updated_at=?,revision=revision+1 WHERE id=?""", data)
    else:
        db.execute("""INSERT INTO site_papers(source,external_id,metadata_json,overrides_json,status,pinned,
                      updated_by,updated_at,id,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (*data, uid, now))
    audit(db, uid, "save" if current else "create", ident, old, dict(db.execute(
        "SELECT * FROM site_papers WHERE id=?", (ident,)).fetchone()))
    return response(200, ok=True)


def reorder(db, uid, p):
    """Move relative to a peer, including peers beyond a filtered page."""
    items = catalogue(db, True)
    indexed = {x["id"]: x for x in items}
    source, target = (indexed.get(p.get(k)) for k in ("id", "target"))
    if (not source or not target or source == target
            or str(source["revision"]) != p.get("revision")
            or str(target["revision"]) != p.get("target_revision")):
        return response(409, error="stale")
    group = [x for x in items if (x["grade"], x["pinned"]) == (source["grade"], source["pinned"])]
    if target not in group:
        return response(400, error="grade")
    before = [x["id"] for x in group]
    group.insert(group.index(target), group.pop(group.index(source)))
    now = int(time.time())
    for position, item in enumerate(group, 1):
        values = json.loads(db.execute("SELECT overrides_json FROM site_papers WHERE id=?",
                                      (item["id"],)).fetchone()[0])
        values.setdefault("rating", {})["position"] = position
        db.execute("""UPDATE site_papers SET overrides_json=?,revision=revision+1,updated_by=?,updated_at=?
                      WHERE id=?""", (json.dumps(values), uid, now, item["id"]))
    audit(db, uid, "reorder", source["id"], before, [x["id"] for x in group])
    return response(200, ok=True)


def handle(db, row, method, p, valid_csrf):
    if not row or not row["subject"] or not role(db, row["subject"]):
        return response(403, error="admin")
    uid = row["subject"]
    root = role(db, uid) == "root"
    if method == "GET":
        members = [dict(zip(("subject", "slot", "name", "url", "added_by"), r)) for r in db.execute(
            """SELECT a.subject,a.slot,p.name,p.profile_url,p.added_by FROM site_admins a
               LEFT JOIN site_admin_profiles p ON p.subject=a.subject ORDER BY a.slot IS NULL,p.created_at""")]
        pending = list(db.execute("SELECT profile_url,added_by FROM site_admin_invites WHERE expires>?",
                                  (int(time.time()),)))
        invites = [url for url, _ in pending]
        bindable = [url for url, actor in pending if root or actor == uid]
        logs = [list(r) for r in db.execute("SELECT actor,action,target,created_at FROM site_admin_logs "
                                           "ORDER BY created_at DESC LIMIT 100")] if root else []
        return response(200, role=role(db, uid), csrf=row["csrf"], members=members, invites=invites,
                        bindable=bindable, logs=logs, papers=catalogue(db, True))
    if method != "POST" or not valid_csrf(row):
        return response(403, error="csrf")
    action = p.get("action")
    metadata = None
    if action in ("preview", "save") and p.get("url"):
        try:
            metadata = paper_sources.parse(p["url"])
        except (OSError, HTTPError, HTTPException, ValueError, KeyError, TypeError, IndexError, RecursionError):
            return response(422, error="link")
        if action == "preview":
            return response(200, paper=metadata)
    db.execute("BEGIN IMMEDIATE")
    current = db.execute("SELECT * FROM sessions WHERE sid=? AND expires>?", (row["sid"], int(time.time()))).fetchone()
    access = role(db, uid)
    if not access or not valid_csrf(current) or current["subject"] != uid:
        return response(403, error="admin")
    if action in ("invite", "revoke", "cancel"):
        return member_action(db, uid, access == "root", action, p)
    if action == "reorder":
        return reorder(db, uid, p)
    if action == "save":
        return save(db, uid, p, metadata)
    return response(400, error="action")
