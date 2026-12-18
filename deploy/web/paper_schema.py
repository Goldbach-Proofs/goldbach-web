"""Additive core extension shared by the SQLite and PostgreSQL layouts."""
import json
from pathlib import Path
import time

DDL = """
CREATE TABLE IF NOT EXISTS site_papers (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
    metadata_json TEXT NOT NULL, overrides_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK(status IN ('published','hidden','deleted')),
    pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0,1)),
    revision INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, updated_by TEXT NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE(source,external_id)
);
CREATE TABLE IF NOT EXISTS site_admin_profiles (
    subject TEXT PRIMARY KEY, name TEXT NOT NULL, profile_url TEXT NOT NULL,
    added_by TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS site_admin_invites (
    profile_url TEXT PRIMARY KEY, added_by TEXT NOT NULL, created_at INTEGER NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS site_admin_logs (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
    before_json TEXT NOT NULL, after_json TEXT NOT NULL, created_at INTEGER NOT NULL
);
"""


def create(db):
    for ddl in DDL.split(";"):
        if ddl.strip():
            db.execute(ddl)


REPORT = "papers-community-20261214-v1"


def seed(db, *, postgres=False):
    """Apply the reviewed report once. Preserve all existing editorial changes."""
    def run(sql, params=()):
        return db.execute(sql.replace("?", "%s") if postgres else sql, params)

    if run("SELECT 1 FROM site_admin_logs WHERE id=?", (REPORT,)).fetchone():
        return
    now = int(time.time())
    for p in json.loads(Path(__file__).with_name("paper_seed.json").read_bytes()):
        rating = dict(grade=p.pop("initial_grade"), position=p.pop("initial_order"), by="seed", at=now)
        key = (p["source"], p["external_id"])
        row = run("SELECT id,metadata_json,overrides_json FROM site_papers WHERE source=? AND external_id=?", key).fetchone()
        if row:
            metadata, overrides = json.loads(row[1]), json.loads(row[2])
            if "resources" in p:
                metadata.setdefault("resources", p["resources"])
            overrides.setdefault("rating", rating)
            run("""UPDATE site_papers SET metadata_json=?,overrides_json=?,revision=revision+1,
                   updated_at=?,updated_by='seed' WHERE id=?""",
                (json.dumps(metadata), json.dumps(overrides), now, row[0]))
        else:
            run("""INSERT INTO site_papers
                (id,source,external_id,metadata_json,overrides_json,status,created_by,updated_by,created_at,updated_at)
                VALUES (?,?,?,?,?,'published','seed','seed',?,?)""",
                (":".join(key), *key, json.dumps(p, ensure_ascii=False), json.dumps({"rating": rating}), now, now))
    run("""INSERT INTO site_admin_logs VALUES (?,'seed','import','community-20261214','null','null',?)""",
        (REPORT, now))


def install_sqlite(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_papers'").fetchone():
        if db.execute("SELECT 1 FROM site_admin_logs WHERE id=?", (REPORT,)).fetchone():
            return
    with db:
        db.execute("BEGIN IMMEDIATE")
        create(db)
        seed(db)
