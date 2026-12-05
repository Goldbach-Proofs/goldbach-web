"""SQLite connection configuration, per-DB write locking, and schema readiness helpers."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from threading import Lock, RLock
import time

_WRITE_LOCKS_GUARD = Lock()
_WRITE_LOCKS = {}
_SCHEMA_READY_GUARD = Lock()
_AUX_SCHEMA_READY = {}
_DESK_SCHEMA_READY = {}
_VERDICTS_TABLE_READY = {}


def db_write_lock(db_path):
    """Return a per-DB reentrant lock to serialize in-process SQLite writers cleanly."""
    key = str(Path(db_path).resolve())
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = RLock()
            _WRITE_LOCKS[key] = lock
        return lock


def configure_connection(conn, *, timeout_ms=30000, write=True):
    """Apply WAL-friendly SQLite PRAGMAs to reduce fsync stalls and busy timeouts."""
    conn.execute(f"PRAGMA busy_timeout={int(timeout_ms)}")
    if write:
        conn.execute("PRAGMA synchronous=NORMAL")


def file_schema_signature(db_path, conn):
    st = os.stat(db_path)
    schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    return (st.st_dev, st.st_ino, schema_version, journal_mode)


def is_schema_ready(cache, kind, db_path):
    key = (kind, str(Path(db_path).resolve()))
    with _SCHEMA_READY_GUARD:
        expected = cache.get(key)
    if expected is None:
        return False
    try:
        st = os.stat(db_path)
    except OSError:
        return False
    if (st.st_dev, st.st_ino) != expected[:2]:
        return False
    try:
        with closing(sqlite3.connect(db_path, timeout=30)) as conn:
            configure_connection(conn, timeout_ms=30000, write=False)
            sig = file_schema_signature(db_path, conn)
            return sig == expected and sig[3] == "wal"
    except (OSError, sqlite3.Error):
        return False


def mark_schema_ready(cache, kind, db_path, conn):
    key = (kind, str(Path(db_path).resolve()))
    try:
        sig = file_schema_signature(db_path, conn)
    except (OSError, sqlite3.Error):
        return
    with _SCHEMA_READY_GUARD:
        cache[key] = sig


def ensure_verdicts_table(conn, db_path):
    """Create the verdicts table and partial indexes once per DB schema signature."""
    key = ("verdicts", str(Path(db_path).resolve()))
    try:
        sig = file_schema_signature(db_path, conn)
    except (OSError, sqlite3.Error):
        sig = None
    if sig is not None:
        with _SCHEMA_READY_GUARD:
            if _VERDICTS_TABLE_READY.get(key) == sig:
                return
    conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt))")
    conn.execute("""CREATE INDEX IF NOT EXISTS accepted_lemma ON verdicts
                 (json_extract(CAST(body AS TEXT),'$.lemma_id'), run_id, attempt)
                 WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'""")
    conn.execute("""CREATE INDEX IF NOT EXISTS accepted_proved_lemma ON verdicts
                 (json_extract(CAST(body AS TEXT),'$.lemma_id'))
                 WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                   AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'""")
    mark_schema_ready(_VERDICTS_TABLE_READY, "verdicts", db_path, conn)


def sync_desk_openings_fast(desk, openings):
    """Read openings on hot-reload without taking a write lock unless new gaps/targets exist."""
    now = int(time.time())
    with closing(sqlite3.connect(desk.db_path, timeout=30)) as conn:
        configure_connection(conn, timeout_ms=30000, write=False)
        existing_openings = dict(conn.execute("SELECT gap, opened_at FROM goldbach_task_openings"))
        existing_targets = dict(conn.execute("SELECT gap, target FROM goldbach_resolution_targets"))
    missing_openings = [
        (gap, min(now, (openings or {}).get(gap, now)))
        for gap in desk.gaps
        if gap not in existing_openings
    ]
    missing_targets = [
        (gap, target)
        for gap, target in desk.refutation_targets.items()
        if gap not in existing_targets
    ]
    if missing_openings or missing_targets:
        with db_write_lock(desk.db_path), closing(sqlite3.connect(desk.db_path, timeout=30)) as conn, conn:
            configure_connection(conn, timeout_ms=30000, write=True)
            conn.execute("BEGIN IMMEDIATE")
            if missing_openings:
                conn.executemany("INSERT OR IGNORE INTO goldbach_task_openings VALUES (?, ?)", missing_openings)
            if missing_targets:
                conn.executemany("INSERT OR IGNORE INTO goldbach_resolution_targets VALUES (?, ?)", missing_targets)
            existing_openings = dict(conn.execute("SELECT gap, opened_at FROM goldbach_task_openings"))
    desk.openings = existing_openings
