"""Reconcile moderated SQLite logo revisions with their project-owned public objects."""
from contextlib import closing, contextmanager
import json
import logging
import os
import sqlite3
from .three_db_guard import connect_service
from threading import Thread
from urllib.error import HTTPError
import time

from . import image_cdn, oss_cdn

LOG = logging.getLogger(__name__)
BATCH = 12
TRANSIENT_BACKOFF_BASE = 60
PERMISSION_BACKOFF_BASE = 900
MAX_RETRY_BACKOFF = 3600
_FAILURE_STREAKS = {}
ACTIVE = """s.id=p.logo_id AND s.revision=p.revision AND s.state='approved'
            AND s.participant_duplicate=0 AND s.png IS NOT NULL"""
PUBLISHED = """EXISTS (SELECT 1 FROM logo_publications p WHERE p.logo_id=sponsor_logos.id
                       AND p.revision=sponsor_logos.revision AND p.phase='published')"""


def enabled():
    return os.getenv("WEB_ENV") == "production" and os.getenv("GOLDBACH_UPLOADS_CDN") == "1"


def draining():
    return (os.getenv("WEB_ENV") == "production" and os.getenv("GOLDBACH_UPLOADS_CDN") == "0"
            and os.getenv("GOLDBACH_DRAIN_UPLOADS") == "1")


def next_logo_id(db):
    if os.getenv("WEB_ENV") != "production":
        return None  # Let SQLite allocate IDs for independent local and staging databases.
    # A partial restore must reserve the IDs of migrated objects before accepting new uploads.
    receipt_max = max((int(name.split("-", 1)[0]) for name in image_cdn.publication()[2]), default=0)
    return db.execute("""SELECT 1 + max(?, coalesce((SELECT max(id) FROM sponsor_logos),0),
                           coalesce((SELECT max(logo_id) FROM logo_publications),0))""", (receipt_max,)).fetchone()[0]


def published_column():
    if os.getenv("WEB_ENV") == "staging":
        return """EXISTS (SELECT 1 FROM mirrored_cdn_logos m
                          WHERE m.logo_id=sponsor_logos.id AND m.revision=sponsor_logos.revision)"""
    return PUBLISHED if enabled() else "0"


def display_url(ident, revision, prefix, published, owner=None):
    if os.getenv("WEB_ENV") == "staging":
        name = f"{ident}-{revision}.png"
        if (image_cdn.enabled() and owner == f"mirror:{ident}"
                and (published or name in image_cdn.publication()[2])):
            return f"{image_cdn.ORIGIN}/uploads/sponsors/{name}"
        return f"{prefix}sponsors/logo/{name}"
    if not enabled() and not draining():
        return image_cdn.logo_url(ident, revision, prefix)
    if published and enabled() and image_cdn.enabled():
        return f"{image_cdn.ORIGIN}/uploads/sponsors/{ident}-{revision}.png"
    return f"{prefix}sponsors/logo/{ident}-{revision}.png"


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS logo_publications (
        logo_id INTEGER NOT NULL, revision INTEGER NOT NULL, phase TEXT NOT NULL,
        retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (logo_id, revision))""")
    db.execute("CREATE TABLE IF NOT EXISTS logo_publication_imports (name TEXT PRIMARY KEY)")
    import_proofs_ledger(db)
    if os.getenv("WEB_ENV") == "staging":
        setup_mirrored_cdn(db)


def setup_mirrored_cdn(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mirrored_cdn_logos (logo_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)""")


def import_proofs_ledger(db):
    # sponsors.setup holds BEGIN IMMEDIATE. Keep the original tables intact for rollback.
    if db.execute("SELECT 1 FROM logo_publication_imports WHERE name='proofs-ledger'").fetchone():
        return
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sponsor_cdn_%'")}
    if not {"sponsor_cdn_target", "sponsor_cdn_objects"} <= tables:
        return
    target = db.execute("SELECT target FROM sponsor_cdn_target WHERE id=1").fetchone()
    try:
        destination = json.loads(target[0]) if target else None
    except (TypeError, ValueError):
        return
    if destination != [oss_cdn.BUCKET, oss_cdn.REGION, image_cdn.ORIGIN]:
        return
    columns = {row[1] for row in db.execute("PRAGMA table_info(sponsor_cdn_objects)")}
    uploaded = "uploaded OR url IS NOT NULL" if "uploaded" in columns else "url IS NOT NULL"
    db.execute(f"""INSERT OR IGNORE INTO logo_publications(logo_id,revision,phase,retry_at)
        SELECT logo_id,revision,CASE WHEN retiring=2 THEN 'purge' WHEN retiring=1 THEN 'delete'
        WHEN {uploaded} THEN 'uploaded' ELSE 'pending' END,retry_after FROM sponsor_cdn_objects""")
    if "sponsor_cdn_imports" in tables:
        db.execute("""INSERT OR IGNORE INTO logo_publication_imports(name)
                      SELECT printf('%d-%d.png',logo_id,revision) FROM sponsor_cdn_imports""")
    db.execute("INSERT INTO logo_publication_imports VALUES ('proofs-ledger')")


def adopt_migrated(db):
    seen = {row[0] for row in db.execute("SELECT name FROM logo_publication_imports")}
    remaining = sorted(image_cdn.publication()[2] - seen)
    # Mark each known revision individually, so a later partial restore can bring in more IDs.
    for start in range(0, len(remaining), 250):
        rows = [(*map(int, name.removesuffix(".png").split("-")), name) for name in remaining[start:start+250]]
        values = ",".join("(?,?,?)" for _ in rows)
        known = db.execute(f"""WITH receipt(id,rev,name) AS (VALUES {values})
            SELECT r.id,r.rev,r.name FROM receipt r JOIN sponsor_logos s ON s.id=r.id
            WHERE s.revision>r.rev OR (s.revision=r.rev AND s.state IN ('approved','withdrawn','rejected'))""",
            [value for row in rows for value in row]).fetchall()
        if known:
            with db:
                db.executemany("INSERT OR IGNORE INTO logo_publications(logo_id,revision,phase) VALUES(?,?,'adopted')",
                               [(ident, rev) for ident, rev, _ in known])
                db.executemany("INSERT INTO logo_publication_imports(name) VALUES(?)", [(name,) for _, _, name in known])


def retire(db, ident, revision, phase, key, *, drain=False):
    # A partial restore can contain the cloud ledger before the matching moderation row.
    if not drain and phase not in ("delete", "purge"):
        known = db.execute("SELECT 1 FROM sponsor_logos WHERE id=? AND revision>=?", (ident, revision)).fetchone()
        if not known:
            return
    # Persist the next operation before relinquishing ownership. A crash can retry either API.
    if phase != "purge":
        if phase != "delete":
            with db:
                db.execute("UPDATE logo_publications SET phase='delete' WHERE logo_id=? AND revision=?", (ident, revision))
        oss_cdn.delete_logo(key)
        with db:
            db.execute("UPDATE logo_publications SET phase='purge' WHERE logo_id=? AND revision=?", (ident, revision))
    oss_cdn.refresh_logo(key)
    with db:
        db.execute("DELETE FROM logo_publications WHERE logo_id=? AND revision=?", (ident, revision))


def sync_one(db, ident, revision, render, publish, drain):
    phase, png, name = db.execute(f"""SELECT p.phase, s.png, s.name FROM logo_publications p
        LEFT JOIN sponsor_logos s ON {ACTIVE} WHERE p.logo_id=? AND p.revision=?""", (ident, revision)).fetchone()
    key = f"uploads/sponsors/{ident}-{revision}.png"
    if png is None or phase in ("delete", "purge") or drain:
        retire(db, ident, revision, phase, key, drain=drain)
        return
    if not publish:
        return
    body, mime = render(png, hd=name == "知乎科学")
    if phase == "pending":
        oss_cdn.put(key, body, mime, immutable=False)
        with db:
            db.execute("UPDATE logo_publications SET phase='uploaded' WHERE logo_id=? AND revision=?", (ident, revision))
    try:
        oss_cdn.verify(key, body, mime)
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) or isinstance(exc, HTTPError) and exc.code in (403, 404, 410):
            with db:
                db.execute("UPDATE logo_publications SET phase='pending' WHERE logo_id=? AND revision=?", (ident, revision))
        raise
    with db:
        saved = db.execute(f"""UPDATE logo_publications AS p SET phase='published', retry_at=0
            WHERE logo_id=? AND revision=? AND EXISTS (SELECT 1 FROM sponsor_logos s WHERE {ACTIVE})""",
                           (ident, revision)).rowcount
    if not saved:
        retire(db, ident, revision, "uploaded", key)


@contextmanager
def _publication_lock(path):
    # A file lock coordinates the two slots without creating a fourth database.
    import fcntl
    with open(f"{path}.logo-sync.lock", "a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _retry_delay_and_summary(path, ident, revision, exc):
    key = (str(path), ident, revision)
    if len(_FAILURE_STREAKS) >= 4096 and key not in _FAILURE_STREAKS:
        _FAILURE_STREAKS.clear()
    streak = _FAILURE_STREAKS.get(key, 0) + 1
    _FAILURE_STREAKS[key] = streak
    status_code = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    operation = getattr(exc, "operation", None)
    if status_code in (401, 403):
        delay = min(MAX_RETRY_BACKOFF, PERMISSION_BACKOFF_BASE * (2 ** min(streak - 1, 3)))
    else:
        delay = min(MAX_RETRY_BACKOFF, TRANSIENT_BACKOFF_BASE * (2 ** min(streak - 1, 6)))
    if operation:
        detail = " ".join(str(part) for part in (status_code, code) if part) or type(exc).__name__
        summary = f"{operation}: {detail}"
    else:
        summary = type(exc).__name__
    return delay, summary


def _sync_batch(path, render):
    if os.getenv("WEB_ENV") != "production":
        return 0, 0
    # Blue and green share state. Lock a separate file so uploads never block moderation writes.
    with _publication_lock(path) as acquired:
        if not acquired:
            return 0, 0
        with closing(connect_service(path)) as db:
            publish, drain = enabled(), draining()
            if publish or drain:
                oss_cdn.check_target()
                adopt_migrated(db)
            if publish:
                new = db.execute("""SELECT s.id,s.revision FROM sponsor_logos s WHERE s.state='approved'
                    AND s.participant_duplicate=0 AND s.png IS NOT NULL AND NOT EXISTS
                    (SELECT 1 FROM logo_publications p WHERE p.logo_id=s.id AND p.revision=s.revision) LIMIT ?""",
                                 (BATCH,)).fetchall()
                if new:
                    with db:
                        db.executemany("INSERT OR IGNORE INTO logo_publications(logo_id,revision,phase) VALUES(?,?,'pending')",
                                       new)
            due = db.execute(f"""SELECT p.logo_id,p.revision FROM logo_publications p
                LEFT JOIN sponsor_logos s ON {ACTIVE}
                WHERE (p.phase IN ('delete','purge') OR ? OR (? AND s.id IS NOT NULL AND p.phase<>'published')
                       OR (s.id IS NULL AND EXISTS (
                           SELECT 1 FROM sponsor_logos m WHERE m.id=p.logo_id AND m.revision>=p.revision)))
                AND (p.retry_at<=? OR (s.id IS NULL AND p.phase NOT IN ('delete','purge')))
                ORDER BY s.id IS NOT NULL, p.logo_id, p.revision LIMIT ?""",
                             (drain, publish, int(time.time()), BATCH)).fetchall()
            succeeded = 0
            for ident, revision in due:
                try:
                    sync_one(db, ident, revision, render, publish, drain)
                except Exception as exc:
                    # Signed SDK requests must not appear in logs; only sanitized status/code is logged.
                    delay, summary = _retry_delay_and_summary(path, ident, revision, exc)
                    LOG.warning("Logo %s-%s will retry in %ds (%s)", ident, revision, delay, summary)
                    with db:
                        db.execute("UPDATE logo_publications SET retry_at=? WHERE logo_id=? AND revision=?",
                                   (int(time.time()) + delay, ident, revision))
                else:
                    _FAILURE_STREAKS.pop((str(path), ident, revision), None)
                    succeeded += 1
            return len(due), succeeded


def sync_batch(path, render):
    processed, _ = _sync_batch(path, render)
    return processed


def start(path, render, stop):
    if os.getenv("WEB_ENV") != "production":
        return None
    if not (enabled() or draining()):
        with closing(connect_service(path)) as db:
            if not db.execute("SELECT 1 FROM logo_publications LIMIT 1").fetchone():
                return None

    def run():
        while not stop.is_set():
            try:
                _, succeeded = _sync_batch(path, render)
                if succeeded == BATCH:
                    continue
            except Exception as exc:
                LOG.warning("Logo publisher will retry (%s)", type(exc).__name__)
            stop.wait(5)

    worker = Thread(target=run, name="sponsor-cdn", daemon=True)
    worker.start()
    return worker
