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


def seed(db, *, postgres=False):
    now = int(time.time())
    for p in json.loads(Path(__file__).with_name("paper_seed.json").read_bytes()):
        sql = """INSERT INTO site_papers
            (id,source,external_id,metadata_json,status,created_by,updated_by,created_at,updated_at)
            VALUES (?,?,?,?,'published','seed','seed',?,?) ON CONFLICT DO NOTHING"""
        db.execute(sql.replace("?", "%s") if postgres else sql,
            (p["source"] + ":" + p["external_id"], p["source"], p["external_id"],
             json.dumps(p, ensure_ascii=False), now, now))


def install_sqlite(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_papers'").fetchone():
        with db:
            db.execute("BEGIN IMMEDIATE")
            create(db)
            seed(db)
