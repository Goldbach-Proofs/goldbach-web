"""SQLite WAL state store, proof vault, task catalogue, and unified job queue for Goldbach v3.

All mutating operations run inside explicit BEGIN IMMEDIATE transactions with guaranteed
ROLLBACK on any exception. Filesystem proof publications and verified-imports.json updates
only occur after the database transaction commits.
"""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager, nullcontext
import graphlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

LOG = logging.getLogger(__name__)
PRECOMPILED_ARTIFACT_SUFFIXES: tuple[str, ...] = (".olean.server", ".olean.private", ".olean", ".ilean")
DEFAULT_FAILED_SUBMISSION_GC_RETENTION_SECONDS = 86400
TERMINAL_FAILED_SUBMISSION_STATES = frozenset({"rejected", "superseded", "cancelled", "error"})

from ..core_pool import NoSpareSession
from ..desk.models import submission_telemetry
from ..desk.schema import ensure_submission_telemetry_columns
from .. import impact as impact_score
from . import _queue_reads, _task_batch, _task_reads, ci_v4, policy, verification
from ._queue_reads import _PUBLIC_SUBMISSION, _PUBLIC_SUBMISSIONS_SCAN

DEFAULT_DESKS = (
    ("goldbach", "哥德巴赫猜想", "Goldbach Conjecture"),
    ("twin-primes", "孪生素数猜想", "Twin Prime Conjecture"),
    ("legendre", "勒让德猜想", "Legendre's Conjecture"),
    ("quadratic-primes", "近平方素数", "Quadratic Primes"),
    ("odd-perfect", "奇完全数", "Odd Perfect Numbers"),
    ("joshi-abc", "Joshi abc 猜想", "Joshi abc Conjecture"),
    ("erdos", "Erdős 问题集", "Erdős Problems"),
    ("log-rank", "对数秩猜想", "Log-Rank Conjecture"),
    ("no-three-in-line", "无三点共线", "No-Three-In-Line"),
    ("square-packing", "正方形密铺", "Square Packing"),
    ("hash-collision-lab", "哈希碰撞实验室", "Hash Collision Lab"),
)

# Per-(actor, task) soft cooldown against unattended remote-compiler spam loops.
# Calibrated against 633 historical users: every productive user (accepted >= 10) had max same-task 1h streak <= 7.
COMPILE_ERROR_COOLDOWN_WINDOW_SECONDS = 3600
COMPILE_ERROR_COOLDOWN_TIERS: tuple[tuple[int, int], ...] = (
    (12, 1200),  # 12+ consecutive compile_errors in 1h -> 20 min cooldown on that task
    (10, 600),   # 10-11 consecutive compile_errors in 1h -> 10 min cooldown on that task
)
COMPILE_ERROR_COOLDOWN_EXEMPT_SCOPES = frozenset({"admin", "super_admin", "publish"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS actors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    handle        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT NOT NULL DEFAULT '',
    banned        INTEGER NOT NULL DEFAULT 0,
    ban_reason    TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id            TEXT PRIMARY KEY,
    actor_id      INTEGER NOT NULL REFERENCES actors(id),
    token_hash    TEXT NOT NULL UNIQUE,
    scopes        TEXT NOT NULL,
    label         TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    expires_at    INTEGER,
    revoked_at    INTEGER,
    last_used_at  INTEGER
);

CREATE TABLE IF NOT EXISTS desks (
    slug            TEXT PRIMARY KEY,
    title_zh        TEXT NOT NULL,
    title_en        TEXT NOT NULL,
    description_zh  TEXT NOT NULL DEFAULT '',
    description_en  TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS desk_profiles (
    slug            TEXT PRIMARY KEY REFERENCES desks(slug) ON DELETE CASCADE,
    question_zh     TEXT NOT NULL DEFAULT '',
    question_en     TEXT NOT NULL DEFAULT '',
    formula         TEXT NOT NULL DEFAULT '',
    summary_zh      TEXT NOT NULL DEFAULT '',
    summary_en      TEXT NOT NULL DEFAULT '',
    background_zh   TEXT NOT NULL DEFAULT '',
    background_en   TEXT NOT NULL DEFAULT '',
    materials_json  TEXT NOT NULL DEFAULT '[]',
    origin          TEXT NOT NULL DEFAULT 'dynamic',
    created_by      TEXT NOT NULL DEFAULT '',
    updated_at      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS routes (
    desk            TEXT NOT NULL REFERENCES desks(slug),
    id              TEXT NOT NULL,
    title_zh        TEXT NOT NULL,
    title_en        TEXT NOT NULL,
    description_zh  TEXT NOT NULL DEFAULT '',
    description_en  TEXT NOT NULL DEFAULT '',
    feeds_json      TEXT NOT NULL DEFAULT '[]',
    created_at      INTEGER NOT NULL,
    PRIMARY KEY (desk, id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id                      TEXT PRIMARY KEY,
    desk                    TEXT NOT NULL REFERENCES desks(slug),
    route_id                TEXT NOT NULL DEFAULT 'default',
    module                  TEXT NOT NULL UNIQUE COLLATE NOCASE,
    file                    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    statement               TEXT NOT NULL,
    statement_sha256        TEXT NOT NULL,
    origin                  TEXT NOT NULL DEFAULT 'dynamic', -- seed | dynamic | cut
    parent_id               TEXT,
    depth                   INTEGER NOT NULL DEFAULT 0,
    status                  TEXT NOT NULL DEFAULT 'open',    -- open | proved | refuted | closed
    closed_reason           TEXT NOT NULL DEFAULT '',
    points_base             INTEGER NOT NULL DEFAULT 1,
    opened_at               INTEGER NOT NULL,
    depends_on_json         TEXT NOT NULL DEFAULT '[]',
    imports_json            TEXT NOT NULL DEFAULT '[]',
    metadata_json           TEXT NOT NULL DEFAULT '{}',
    author_handle           TEXT NOT NULL DEFAULT 'system',
    lean_checked_at         INTEGER,
    resolved_module         TEXT,
    resolved_sha256         TEXT,
    resolved_decl           TEXT,
    canonical_submission_id TEXT,
    created_at              INTEGER NOT NULL,
    updated_at              INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_desk_status ON tasks(desk, status);
CREATE INDEX IF NOT EXISTS idx_tasks_stmt_sha ON tasks(statement_sha256);

CREATE TABLE IF NOT EXISTS reductions (
    id                      TEXT PRIMARY KEY,
    desk                    TEXT NOT NULL,
    parent_id               TEXT NOT NULL REFERENCES tasks(id),
    submission_id           TEXT NOT NULL,
    module                  TEXT NOT NULL UNIQUE,
    file                    TEXT NOT NULL UNIQUE,
    decl_name               TEXT NOT NULL DEFAULT '',
    state                   TEXT NOT NULL DEFAULT 'live', -- live | completed | superseded | refuted
    assembled_submission_id TEXT,
    created_at              INTEGER NOT NULL,
    completed_at            INTEGER
);

CREATE INDEX IF NOT EXISTS idx_reductions_parent ON reductions(parent_id, state);

CREATE TABLE IF NOT EXISTS reduction_premises (
    reduction_id   TEXT NOT NULL REFERENCES reductions(id),
    position       INTEGER NOT NULL,
    child_task_id  TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (reduction_id, position)
);

CREATE TABLE IF NOT EXISTS submissions (
    id               TEXT PRIMARY KEY,
    desk             TEXT NOT NULL,
    task_id          TEXT NOT NULL REFERENCES tasks(id),
    kind             TEXT NOT NULL, -- prove | refute | cut
    module           TEXT NOT NULL,
    entry_file       TEXT NOT NULL,
    actor_id         INTEGER NOT NULL REFERENCES actors(id),
    handle           TEXT NOT NULL,
    model            TEXT NOT NULL DEFAULT '',
    harness          TEXT NOT NULL DEFAULT '',
    harness_version  TEXT NOT NULL DEFAULT '',
    bundle_sha256    TEXT NOT NULL,
    file_count       INTEGER NOT NULL,
    total_bytes      INTEGER NOT NULL,
    files_json       TEXT NOT NULL,
    uses_grh         INTEGER NOT NULL DEFAULT 0,
    priority         INTEGER NOT NULL DEFAULT 0,
    state            TEXT NOT NULL DEFAULT 'queued', -- queued | running | accepted | rejected | error | cancelled | superseded
    manifest_json    TEXT,
    diagnostic       TEXT NOT NULL DEFAULT '',
    points_awarded   INTEGER NOT NULL DEFAULT 0,
    elapsed_ms       INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL,
    started_at       INTEGER,
    finished_at      INTEGER
);

CREATE INDEX IF NOT EXISTS idx_submissions_task ON submissions(task_id, state);
CREATE INDEX IF NOT EXISTS idx_submissions_actor ON submissions(actor_id, created_at DESC);

CREATE TABLE IF NOT EXISTS jobs (
    id                    TEXT PRIMARY KEY,
    kind                  TEXT NOT NULL, -- verify | check_statement | assembly
    desk                  TEXT NOT NULL,
    target_id             TEXT NOT NULL, -- submission_id | draft_id | reduction_id
    owner_actor_id        INTEGER,
    capability            TEXT NOT NULL DEFAULT 'standard', -- standard | grh | statement
    ci_backend            TEXT NOT NULL DEFAULT 'v3', -- v3 | v4
    ci_v4_dispatched_at   INTEGER,
    ci_v4_attempts        INTEGER NOT NULL DEFAULT 0,
    ci_v4_next_retry_at   INTEGER NOT NULL DEFAULT 0,
    ci_v4_last_error      TEXT NOT NULL DEFAULT '',
    ci_v4_subresults_json TEXT,
    payload_json          TEXT NOT NULL,
    state                 TEXT NOT NULL DEFAULT 'queued', -- queued | running | completed | failed | cancelled
    worker_id             TEXT,
    worker_actor_id       INTEGER,
    lease_token           TEXT,
    lease_expires_at      INTEGER,
    attempts              INTEGER NOT NULL DEFAULT 0,
    max_attempts          INTEGER NOT NULL DEFAULT 3,
    stage                 TEXT NOT NULL DEFAULT 'queued',
    result_json           TEXT,
    created_at            INTEGER NOT NULL,
    started_at            INTEGER,
    finished_at           INTEGER
);

CREATE INDEX IF NOT EXISTS idx_jobs_queue ON jobs(state, capability, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_target ON jobs(target_id, kind);
CREATE INDEX IF NOT EXISTS idx_jobs_desk_sub ON jobs(json_extract(payload_json, '$.desk_submission_id'));

CREATE TABLE IF NOT EXISTS ci_v4_events (
    event_id    TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    received_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_task_drafts (
    job_id       TEXT PRIMARY KEY REFERENCES jobs(id),
    desk         TEXT NOT NULL,
    actor_id     INTEGER NOT NULL,
    handle       TEXT NOT NULL,
    tasks_json   TEXT NOT NULL,
    routes_json  TEXT NOT NULL DEFAULT '[]',
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS verified_proofs (
    module              TEXT PRIMARY KEY,
    desk                TEXT NOT NULL,
    task_id             TEXT NOT NULL,
    submission_id       TEXT NOT NULL,
    entry_file          TEXT NOT NULL,
    entry_sha256        TEXT NOT NULL,
    decl_name           TEXT NOT NULL DEFAULT '',
    files_json          TEXT NOT NULL,
    manifest_json       TEXT NOT NULL DEFAULT '{}',
    verified_at         INTEGER NOT NULL,
    ci_backend          TEXT NOT NULL DEFAULT 'v3',
    archived_commit_sha TEXT,
    archived_pr_url     TEXT,
    archived_at         INTEGER
);

CREATE TABLE IF NOT EXISTS workers (
    worker_id          TEXT PRIMARY KEY,
    actor_id           INTEGER NOT NULL,
    capabilities_json  TEXT NOT NULL DEFAULT '[]',
    slots_total        INTEGER NOT NULL DEFAULT 1,
    slots_busy         INTEGER NOT NULL DEFAULT 0,
    cpu_count          INTEGER NOT NULL DEFAULT 0,
    mem_free_mb        INTEGER NOT NULL DEFAULT 0,
    base_revision      TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'online',
    last_seen_at       INTEGER NOT NULL,
    meta_json          TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS audit_log (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    action        TEXT NOT NULL,
    actor_handle  TEXT NOT NULL,
    target        TEXT NOT NULL,
    detail_json   TEXT NOT NULL DEFAULT '{}',
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS task_hard_flags (
    id                  INTEGER PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk                TEXT NOT NULL REFERENCES desks(slug),
    status              TEXT NOT NULL CHECK (status IN ('pending_review', 'approved', 'rejected', 'superseded_solved', 'revoked')),
    reason_short        TEXT NOT NULL,
    evidence            TEXT NOT NULL DEFAULT '',
    flagger_identity    TEXT NOT NULL,
    flagger_actor_id    INTEGER,
    flagger_handle      TEXT NOT NULL,
    flagger_github_uid  INTEGER,
    model               TEXT NOT NULL,
    harness             TEXT NOT NULL DEFAULT '',
    source_channel      TEXT NOT NULL DEFAULT 'api',
    created_at          INTEGER NOT NULL,
    reviewed_by_actor   INTEGER,
    reviewed_by_handle  TEXT NOT NULL DEFAULT '',
    review_note         TEXT NOT NULL DEFAULT '',
    reviewed_at         INTEGER,
    points_awarded      INTEGER NOT NULL DEFAULT 0,
    point_adjustment_id INTEGER,
    points_awarded_at   INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_task_hard_flags_active
    ON task_hard_flags(task_id)
    WHERE status IN ('pending_review', 'approved');
CREATE INDEX IF NOT EXISTS idx_task_hard_flags_desk_status
    ON task_hard_flags(desk, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_hard_flags_flagger_status
    ON task_hard_flags(flagger_identity, status);

CREATE TABLE IF NOT EXISTS actor_hard_flag_permissions (
    identity_key        TEXT PRIMARY KEY,
    handle              TEXT NOT NULL,
    actor_id            INTEGER,
    github_uid          INTEGER,
    can_flag            INTEGER NOT NULL DEFAULT 1 CHECK (can_flag IN (0, 1)),
    revoke_count        INTEGER NOT NULL DEFAULT 0,
    revoked_flag_id     INTEGER REFERENCES task_hard_flags(id) ON DELETE SET NULL,
    revoked_by_handle   TEXT NOT NULL DEFAULT '',
    revoked_reason      TEXT NOT NULL DEFAULT '',
    revoked_at          INTEGER,
    restored_by_handle  TEXT NOT NULL DEFAULT '',
    restored_note       TEXT NOT NULL DEFAULT '',
    restored_at         INTEGER,
    updated_at          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actor_hard_flag_perm_handle
    ON actor_hard_flag_permissions(handle COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS control_plane_settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    updated_by  TEXT NOT NULL DEFAULT '',
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_exchange_entries (
    id                  TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk                TEXT NOT NULL REFERENCES desks(slug),
    summary             TEXT NOT NULL,
    pr_url              TEXT NOT NULL,
    pr_owner            TEXT NOT NULL,
    pr_repo             TEXT NOT NULL,
    pr_number           INTEGER NOT NULL CHECK (pr_number > 0),
    author_identity     TEXT NOT NULL,
    author_actor_id     INTEGER,
    author_handle       TEXT NOT NULL,
    author_github_uid   INTEGER,
    model               TEXT NOT NULL DEFAULT '',
    harness             TEXT NOT NULL DEFAULT '',
    source_channel      TEXT NOT NULL DEFAULT 'mcp',
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL,
    edited_by           TEXT NOT NULL DEFAULT '',
    edit_reason         TEXT NOT NULL DEFAULT '',
    deleted_at          INTEGER,
    deleted_by          TEXT NOT NULL DEFAULT '',
    delete_reason       TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_agent_exchange_task_active
    ON agent_exchange_entries(task_id, created_at DESC, id DESC)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_agent_exchange_desk_created
    ON agent_exchange_entries(desk, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_agent_exchange_author
    ON agent_exchange_entries(author_identity, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_exchange_pr
    ON agent_exchange_entries(pr_owner, pr_repo, pr_number);

CREATE TABLE IF NOT EXISTS agent_exchange_mutes (
    identity_key     TEXT PRIMARY KEY,
    handle           TEXT NOT NULL,
    actor_id         INTEGER,
    github_uid       INTEGER,
    muted            INTEGER NOT NULL DEFAULT 1 CHECK (muted IN (0, 1)),
    reason           TEXT NOT NULL DEFAULT '',
    expires_at       INTEGER,
    muted_by         TEXT NOT NULL DEFAULT '',
    muted_at         INTEGER,
    unmuted_by       TEXT NOT NULL DEFAULT '',
    unmute_note      TEXT NOT NULL DEFAULT '',
    unmuted_at       INTEGER,
    updated_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_exchange_mutes_handle
    ON agent_exchange_mutes(handle COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS task_ratings (
    id                  TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    desk                TEXT NOT NULL REFERENCES desks(slug),
    rater_type          TEXT NOT NULL CHECK (rater_type IN ('human', 'ai')),
    identity_key        TEXT NOT NULL,
    model_key           TEXT NOT NULL DEFAULT '',
    stars               INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
    feedback            TEXT NOT NULL DEFAULT '',
    actor_id            INTEGER,
    zhihu_uid           TEXT NOT NULL DEFAULT '',
    github_uid          INTEGER,
    author_handle       TEXT NOT NULL DEFAULT '',
    display_name        TEXT NOT NULL DEFAULT '',
    auth_method         TEXT NOT NULL DEFAULT '',
    source_channel      TEXT NOT NULL DEFAULT 'web',
    model               TEXT NOT NULL DEFAULT '',
    harness             TEXT NOT NULL DEFAULT '',
    client_name         TEXT NOT NULL DEFAULT '',
    client_version      TEXT NOT NULL DEFAULT '',
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL,
    deleted_at          INTEGER,
    deleted_by          TEXT NOT NULL DEFAULT '',
    delete_reason       TEXT NOT NULL DEFAULT '',
    UNIQUE(task_id, rater_type, identity_key, model_key)
);

CREATE INDEX IF NOT EXISTS idx_task_ratings_task_active
    ON task_ratings(task_id, updated_at DESC, id DESC)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_task_ratings_desk_updated
    ON task_ratings(desk, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_task_ratings_identity
    ON task_ratings(identity_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_ratings_rater_channel
    ON task_ratings(rater_type, source_channel, updated_at DESC);
"""


_FileVersion = tuple[int, int, int, int]


def _file_version(st: os.stat_result) -> _FileVersion:
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def atomic_write_bytes(path: Path, data: bytes) -> _FileVersion:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            version = _file_version(os.fstat(f.fileno()))
        os.replace(tmp_name, path)
        return version
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def atomic_copy_path(path: Path, source: Path) -> _FileVersion:
    """Atomically copy a large input file without loading it into memory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
            while chunk := inp.read(1024 * 1024):
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
            version = _file_version(os.fstat(out.fileno()))
        os.replace(tmp_name, path)
        return version
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _conn_has_desk_profiles(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desk_profiles'").fetchone())


def _conn_has_hard_flag_tables(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('task_hard_flags', 'actor_hard_flag_permissions')"
    ).fetchall()
    return len(rows) == 2


def _conn_has_agent_exchange_tables(conn: sqlite3.Connection) -> bool:
    from . import agent_exchange
    return agent_exchange.conn_has_tables(conn)


VALID_TOKEN_SCOPES = frozenset({"submit", "publish", "priority_queue", "worker", "admin", "super_admin"})
DEFAULT_PRIORITY_QUEUE_LEVEL = 10
MAX_SUBMISSION_PRIORITY = 10


def has_admin_scope(scopes: Any) -> bool:
    return bool(set(scopes or ()) & {"admin", "super_admin"})


def has_super_admin_scope(scopes: Any) -> bool:
    return "super_admin" in set(scopes or ())


def has_active_super_admin_token(db, now: int, *, exclude_ids: set[str] | None = None) -> bool:
    # Filter candidates in SQL, then check exact scope names including legacy whitespace.
    rows = db.execute("""
        SELECT id, scopes FROM api_tokens
        WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at >= ?)
          AND instr(scopes, 'super_admin') > 0
    """, (now,))
    for row in rows:
        if exclude_ids and row["id"] in exclude_ids:
            continue
        if any(scope.strip() == "super_admin" for scope in str(row["scopes"]).split(",")):
            return True
    return False


def has_priority_queue_scope(scopes: Any) -> bool:
    return bool(set(scopes or ()) & {"priority_queue", "super_admin"})


class StoreError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details


class PlatformStore:
    """Thread-safe & multi-process-safe SQLite WAL store + immutable proof vault."""

    def __init__(self, state_dir: Path | str, *, baseline_verified_imports: dict[str, str] | None = None,
                 three_db_dir: Path | str | None = None):
        self.desk_task_status: Callable[[sqlite3.Row], str] | None = None
        self.contributor_points_fn: Callable[[str, int | None], int] | None = None
        self.desk_scoring_tier_evaluator: Callable[..., dict[str, Any]] | None = None
        self.state_dir = Path(state_dir).resolve()
        from ..three_db_guard import reject_three_db_target
        from ..desk.three_db_lifecycle import Lifecycle
        self.three_db_lifecycle = Lifecycle(three_db_dir) if three_db_dir is not None else None
        if self.three_db_lifecycle is None:
            reject_three_db_target(self.state_dir / "platform.sqlite3")
        elif self.state_dir.is_relative_to(self.three_db_lifecycle.core_path.parent):
            raise ValueError("控制面附件目录必须与三库工作目录分开")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._baseline_verified_imports: dict[str, str] = {
            k: v.lower()
            for k, v in (baseline_verified_imports or {}).items()
            if isinstance(k, str) and isinstance(v, str) and len(v) == 64
        }
        self.db_path = (self.three_db_lifecycle.core_path if self.three_db_lifecycle is not None
                        else self.state_dir / "platform.sqlite3")
        self.submissions_dir = self.state_dir / "submissions"
        self.proofs_dir = self.state_dir / "proofs"
        self.verified_index_path = self.state_dir / "verified-imports.json"
        self.submissions_dir.mkdir(parents=True, exist_ok=True)
        self.proofs_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._tx_thread: int | None = None
        self._overview_locks = {scope: threading.Lock() for scope in ("public", "operator", "proofs")}
        self.stage_desk_visibility = None
        self.stage_desk_upsert = None
        self._vault_lock = threading.Lock()
        self._verified_index_cache: tuple[_FileVersion, bytes, str] | None = None
        self._pending_counts_lock = threading.Lock()
        self._pending_counts_cache: tuple[float, int, dict[str, dict[str, int]]] | None = None
        self._overview_cache: dict[str, tuple[float, tuple, dict[str, Any]]] = {}
        self._write_epoch: int = 0
        # isolation_level=None => autocommit mode so every transaction is explicitly BEGIN IMMEDIATE / COMMIT / ROLLBACK
        if self.three_db_lifecycle is not None:
            from .three_db import connect_store
            self._conn = connect_store(self.three_db_lifecycle)
            try:
                with self._lock:
                    self._ensure_submission_priority_column_locked()
                    if isinstance(self._conn, sqlite3.Connection):
                        with self._tx():
                            ensure_submission_telemetry_columns(self._conn, "submissions")
                            ensure_submission_telemetry_columns(self._conn, "goldbach_leases")
                    else:
                        ensure_submission_telemetry_columns(self._conn, "submissions")
                        ensure_submission_telemetry_columns(self._conn, "goldbach_leases")
                        if hasattr(self._conn, "pg"):
                            scope = "scope_" + self._conn.schema.removeprefix("core_")
                            scope_cols = {
                                row[0]
                                for row in self._conn.pg.execute(
                                    "SELECT column_name FROM information_schema.columns "
                                    "WHERE table_schema=%s AND table_name='goldbach_leases'",
                                    (scope,),
                                )
                            }
                            if not {"reasoning_effort", "token_usage", "task_time_ms"} <= scope_cols:
                                raise RuntimeError("PostgreSQL core requires the submission telemetry migration")
                    self._migrate_token_scopes_locked()
                self._rebuild_verified_index()
            except BaseException:
                self._conn.close()
                raise
            return
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA_SQL)
            self._ensure_archive_columns_locked()
            self._ensure_governance_columns_locked()
            self._ensure_ci_v4_columns_locked()
            self._migrate_token_scopes_locked()
            now = int(time.time())
            with self._tx():
                for slug, zh, en in DEFAULT_DESKS:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                        (slug, zh, en, now),
                    )
        # Reconcile verified-imports.json from committed DB truth on startup (outside self._lock)
        self._rebuild_verified_index()

    def _ensure_archive_columns_locked(self) -> None:
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(verified_proofs)").fetchall()}
        migrations = (
            ("archived_commit_sha", "ALTER TABLE verified_proofs ADD COLUMN archived_commit_sha TEXT"),
            ("archived_pr_url", "ALTER TABLE verified_proofs ADD COLUMN archived_pr_url TEXT"),
            ("archived_at", "ALTER TABLE verified_proofs ADD COLUMN archived_at INTEGER"),
        )
        for col, ddl in migrations:
            if col not in cols:
                self._conn.execute(ddl)

    def _ensure_governance_columns_locked(self) -> None:
        desk_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(desks)").fetchall()}
        for col, ddl in (
            ("visibility", "ALTER TABLE desks ADD COLUMN visibility TEXT NOT NULL DEFAULT 'public'"),
            ("updated_at", "ALTER TABLE desks ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in desk_cols:
                self._conn.execute(ddl)

        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS desk_profiles (
                slug            TEXT PRIMARY KEY REFERENCES desks(slug) ON DELETE CASCADE,
                question_zh     TEXT NOT NULL DEFAULT '',
                question_en     TEXT NOT NULL DEFAULT '',
                formula         TEXT NOT NULL DEFAULT '',
                summary_zh      TEXT NOT NULL DEFAULT '',
                summary_en      TEXT NOT NULL DEFAULT '',
                background_zh   TEXT NOT NULL DEFAULT '',
                background_en   TEXT NOT NULL DEFAULT '',
                materials_json  TEXT NOT NULL DEFAULT '[]',
                origin          TEXT NOT NULL DEFAULT 'dynamic',
                created_by      TEXT NOT NULL DEFAULT '',
                updated_at      INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        route_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(routes)").fetchall()}
        for col, ddl in (
            ("status", "ALTER TABLE routes ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'"),
            ("requested_by", "ALTER TABLE routes ADD COLUMN requested_by TEXT NOT NULL DEFAULT 'system'"),
            ("reviewed_by", "ALTER TABLE routes ADD COLUMN reviewed_by TEXT NOT NULL DEFAULT ''"),
            ("reviewed_at", "ALTER TABLE routes ADD COLUMN reviewed_at INTEGER"),
            ("review_note", "ALTER TABLE routes ADD COLUMN review_note TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in route_cols:
                self._conn.execute(ddl)

        task_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "visibility" not in task_cols:
            self._conn.execute("ALTER TABLE tasks ADD COLUMN visibility TEXT NOT NULL DEFAULT 'public'")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_visibility ON tasks(visibility, desk, status)")
        self._ensure_hard_flag_tables_locked()
        self._ensure_agent_exchange_tables_locked()

    def _ensure_ci_v4_columns_locked(self) -> None:
        job_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for col, ddl in (
            ("ci_backend", "ALTER TABLE jobs ADD COLUMN ci_backend TEXT NOT NULL DEFAULT 'v3'"),
            ("ci_v4_dispatched_at", "ALTER TABLE jobs ADD COLUMN ci_v4_dispatched_at INTEGER"),
            ("ci_v4_attempts", "ALTER TABLE jobs ADD COLUMN ci_v4_attempts INTEGER NOT NULL DEFAULT 0"),
            ("ci_v4_next_retry_at", "ALTER TABLE jobs ADD COLUMN ci_v4_next_retry_at INTEGER NOT NULL DEFAULT 0"),
            ("ci_v4_last_error", "ALTER TABLE jobs ADD COLUMN ci_v4_last_error TEXT NOT NULL DEFAULT ''"),
            ("ci_v4_subresults_json", "ALTER TABLE jobs ADD COLUMN ci_v4_subresults_json TEXT"),
        ):
            if col not in job_cols:
                self._conn.execute(ddl)
        skipped_idxs: list[str] = []
        existing_idxs = {
            str(r["name"])
            for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        for idx_name, idx_sql in (
            ("idx_jobs_backend", "CREATE INDEX IF NOT EXISTS idx_jobs_backend ON jobs(ci_backend, state, created_at)"),
            ("idx_jobs_target", "CREATE INDEX IF NOT EXISTS idx_jobs_target ON jobs(target_id, kind)"),
            (
                "idx_jobs_desk_sub",
                "CREATE INDEX IF NOT EXISTS idx_jobs_desk_sub ON jobs(json_extract(payload_json, '$.desk_submission_id'))",
            ),
        ):
            if idx_name in existing_idxs:
                continue
            self._conn.execute("PRAGMA busy_timeout = 1000")
            try:
                self._conn.execute(idx_sql)
            except sqlite3.OperationalError:
                skipped_idxs.append(idx_sql)
            finally:
                self._conn.execute("PRAGMA busy_timeout = 30000")
        if skipped_idxs:
            def _deferred_cp_indexes(sqls: list[str] = list(skipped_idxs)) -> None:
                try:
                    with self._lock:
                        for sql in sqls:
                            self._conn.execute(sql)
                        self._conn.commit()
                except Exception:
                    pass

            t = threading.Timer(15.0, _deferred_cp_indexes)
            t.daemon = True
            t.start()

        vp_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(verified_proofs)").fetchall()}
        if "ci_backend" not in vp_cols:
            self._conn.execute("ALTER TABLE verified_proofs ADD COLUMN ci_backend TEXT NOT NULL DEFAULT 'v3'")

        self._ensure_submission_priority_column_locked()
        with self._tx():
            ensure_submission_telemetry_columns(self._conn, "submissions")

        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ci_v4_events (
                event_id    TEXT PRIMARY KEY,
                job_id      TEXT NOT NULL,
                event_type  TEXT NOT NULL,
                received_at INTEGER NOT NULL
            )
            """
        )

    def _ensure_submission_priority_column_locked(self) -> None:
        sub_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(submissions)").fetchall()}
        if "priority" not in sub_cols:
            self._conn.execute("ALTER TABLE submissions ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")

    def _migrate_token_scopes_locked(self) -> None:
        """One-shot atomic migration: grant `priority_queue` (+ `submit`) to existing active
        publish/admin tokens and `super_admin` to designated root governance tokens without
        rotating secrets. Guarded by a durable `token.auto_migrate.v1` audit sentinel so
        subsequent admin `set-scopes` changes are never overwritten on restart."""
        already = self._conn.execute(
            "SELECT 1 FROM audit_log WHERE action = 'token.auto_migrate.v1' LIMIT 1"
        ).fetchone()
        if already:
            return
        super_handles = {"catalogue-admin", "owner-admin", "staging-admin"}
        super_label_markers = ("super-admin", "prod-owner", "bootstrap-admin")
        with self._tx():
            if self._conn.execute(
                "SELECT 1 FROM audit_log WHERE action = 'token.auto_migrate.v1' LIMIT 1"
            ).fetchone():
                return
            rows = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.label, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.revoked_at IS NULL
                """
            ).fetchall()
            migrated = 0
            for r in rows:
                cur = {s.strip().lower() for s in str(r["scopes"] or "").split(",") if s.strip()}
                nxt = set(cur)
                if cur & {"publish", "admin", "super_admin"}:
                    nxt.add("priority_queue")
                    nxt.add("submit")
                handle_l = str(r["handle"] or "").strip().lower()
                label_l = str(r["label"] or "").strip().lower()
                if "admin" in cur and (
                    handle_l in super_handles or any(mk in label_l for mk in super_label_markers)
                ):
                    nxt.add("super_admin")
                if nxt != cur:
                    norm = sorted(nxt)
                    self._conn.execute(
                        "UPDATE api_tokens SET scopes = ? WHERE id = ?",
                        (",".join(norm), r["id"]),
                    )
                    self._audit_locked(
                        "token.auto_migrate",
                        "system",
                        r["id"],
                        {"handle": r["handle"], "old_scopes": sorted(cur), "new_scopes": norm},
                    )
                    migrated += 1
            self._audit_locked(
                "token.auto_migrate.v1",
                "system",
                "api_tokens",
                {"checked": len(rows), "migrated": migrated},
            )

    def current_dispatch_mode(self) -> str:
        return ci_v4.effective_ci_dispatch_mode()

    def _conn_change_token(self) -> tuple[int, int]:
        try:
            changes = int(getattr(self._conn, "total_changes", 0) or 0)
        except sqlite3.Error:
            changes = -1
        return (self._write_epoch, changes)

    def _invalidate_read_caches(self) -> None:
        self._write_epoch += 1
        self._pending_counts_cache = None
        self._overview_cache = {}

    @contextmanager
    def _read_core(self, *, short: bool = False):
        """Keep point reads cheap and run bulk reads off the platform writer.

        Nested reads in a write transaction must see that transaction's changes.
        A separate reader is always bound and checked by the active lifecycle.
        """
        core = getattr(self, "three_db_lifecycle", None)
        nested = getattr(self, "_tx_thread", None) == threading.get_ident()
        if core is None or nested or (short and getattr(self._conn, "pg", None) is None):
            with self._lock:
                yield self._conn
        elif not short:
            with core._db(core.core_path) as db:
                yield db
        elif self._lock.acquire(blocking=False):
            try:
                yield self._conn
            finally:
                self._lock.release()
        else:
            # Only a contended PostgreSQL point read may use spare pool capacity.
            # Catch capacity failures before yielding so a caller can never run twice.
            target = self._conn.schema, self._conn.workspace
            with ExitStack() as stack:
                try:
                    db = stack.enter_context(core._db(core.core_path, spare_for=target))
                except NoSpareSession:
                    stack.enter_context(self._lock)
                    db = self._conn
                yield db

    @contextmanager
    def _tx(self, *, after_commit=None, changed: Callable[[], bool] | None = None) -> Iterator[None]:
        """Explicit BEGIN IMMEDIATE write transaction with guaranteed ROLLBACK on error."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._tx_thread = threading.get_ident()
            try:
                yield
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            finally:
                self._tx_thread = None
            if changed is None or changed():
                self._invalidate_read_caches()
            if after_commit is not None:
                after_commit()
            if self.three_db_lifecycle is not None:
                from .three_db import sync_task_fences
                sync_task_fences(self._conn, self.three_db_lifecycle)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _audit_locked(self, action: str, actor_handle: str, target: str, detail: Any = None) -> None:
        self._conn.execute(
            "INSERT INTO audit_log(action, actor_handle, target, detail_json, created_at) VALUES(?,?,?,?,?)",
            (action, actor_handle, target, json.dumps(detail or {}, ensure_ascii=False), int(time.time())),
        )

    # ------------------------------------------------------------------
    # Actors & API Tokens
    # ------------------------------------------------------------------

    def ensure_actor(self, handle: str, display_name: str = "") -> dict[str, Any]:
        clean = handle.strip()
        if not clean or len(clean) > 64:
            raise StoreError("invalid_handle", "handle must be 1..64 characters")
        with self._tx():
            row = self._conn.execute("SELECT * FROM actors WHERE lower(handle) = lower(?)", (clean,)).fetchone()
            if row:
                return dict(row)
            now = int(time.time())
            cur = self._conn.execute(
                "INSERT INTO actors(handle, display_name, created_at) VALUES(?,?,?)",
                (clean, display_name or clean, now),
            )
            return dict(self._conn.execute("SELECT * FROM actors WHERE id = ?", (cur.lastrowid,)).fetchone())

    def issue_token(
        self,
        handle: str,
        scopes: list[str] | tuple[str, ...],
        *,
        label: str = "",
        ttl_seconds: int | None = None,
        issued_by: str = "admin",
        auto_grant_priority: bool = True,
    ) -> dict[str, Any]:
        scope_set = {s.strip().lower() for s in scopes if s.strip()}
        if not scope_set or not scope_set <= VALID_TOKEN_SCOPES:
            raise StoreError("invalid_scopes", f"scopes must be subset of {sorted(VALID_TOKEN_SCOPES)}")
        if "super_admin" in scope_set:
            scope_set.update({"admin", "publish", "submit", "priority_queue"})
        elif auto_grant_priority and (scope_set & {"publish", "admin"}):
            scope_set.update({"priority_queue", "submit"})
        norm_scopes = sorted(scope_set)
        actor = self.ensure_actor(handle)
        raw_token = "gb_" + secrets.token_urlsafe(32)
        token_hash = policy.sha256_text(raw_token)
        token_id = "tok_" + secrets.token_hex(8)
        now = int(time.time())
        expires_at = (now + int(ttl_seconds)) if ttl_seconds else None
        with self._tx():
            self._conn.execute(
                "INSERT INTO api_tokens(id, actor_id, token_hash, scopes, label, created_at, expires_at) VALUES(?,?,?,?,?,?,?)",
                (token_id, actor["id"], token_hash, ",".join(norm_scopes), label, now, expires_at),
            )
            self._audit_locked("token.issue", issued_by, token_id, {"handle": actor["handle"], "scopes": norm_scopes})
        return {
            "token_id": token_id,
            "token": raw_token,
            "handle": actor["handle"],
            "actor_id": actor["id"],
            "scopes": norm_scopes,
            "label": label,
            "expires_at": expires_at,
        }

    def update_token_scopes(
        self,
        token_id: str,
        scopes: list[str] | tuple[str, ...],
        *,
        updated_by: str = "admin",
    ) -> dict[str, Any]:
        scope_set = {s.strip().lower() for s in scopes if s.strip()}
        if not scope_set or not scope_set <= VALID_TOKEN_SCOPES:
            raise StoreError("invalid_scopes", f"scopes must be subset of {sorted(VALID_TOKEN_SCOPES)}")
        if "super_admin" in scope_set:
            scope_set.add("admin")
        norm_scopes = sorted(scope_set)
        now = int(time.time())
        with self._tx():
            row = self._conn.execute(
                """
                SELECT t.id, t.scopes, t.revoked_at, t.expires_at, a.handle
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.id = ?
                """,
                (token_id,),
            ).fetchone()
            if not row:
                raise StoreError("token_not_found", f"token {token_id!r} not found", status=404)
            if row["revoked_at"] is not None:
                raise StoreError("token_revoked", f"token {token_id!r} is revoked", status=409)
            old_scopes = [s for s in str(row["scopes"] or "").split(",") if s]
            is_active = row["expires_at"] is None or int(row["expires_at"]) >= now
            if (
                is_active
                and "super_admin" in old_scopes
                and "super_admin" not in norm_scopes
                and not has_active_super_admin_token(self._conn, now, exclude_ids={token_id})
            ):
                raise StoreError(
                    "last_super_admin",
                    "cannot remove super_admin from the last active super_admin token",
                    status=409,
                )
            self._conn.execute("UPDATE api_tokens SET scopes = ? WHERE id = ?", (",".join(norm_scopes), token_id))
            self._audit_locked(
                "token.update_scopes",
                updated_by,
                token_id,
                {"handle": row["handle"], "old_scopes": old_scopes, "new_scopes": norm_scopes},
            )
        return {"token_id": token_id, "handle": row["handle"], "scopes": norm_scopes}

    def has_active_super_admin(self) -> bool:
        now = int(time.time())
        with self._lock:
            return has_active_super_admin_token(self._conn, now)

    def revoke_token(self, token_id: str, *, revoked_by: str = "admin") -> bool:
        now = int(time.time())
        with self._tx():
            row = self._conn.execute(
                "SELECT scopes, revoked_at, expires_at FROM api_tokens WHERE id = ?",
                (token_id,),
            ).fetchone()
            if not row or row["revoked_at"] is not None:
                return False
            cur_scopes = {s.strip() for s in str(row["scopes"] or "").split(",") if s.strip()}
            is_active = row["expires_at"] is None or int(row["expires_at"]) >= now
            if (
                is_active
                and "super_admin" in cur_scopes
                and not has_active_super_admin_token(self._conn, now, exclude_ids={token_id})
            ):
                raise StoreError(
                    "last_super_admin",
                    "cannot revoke the last active super_admin token",
                    status=409,
                )
            cur = self._conn.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now, token_id),
            )
            if cur.rowcount:
                self._audit_locked("token.revoke", revoked_by, token_id, {})
            return cur.rowcount > 0

    def list_tokens(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.id, a.handle, t.scopes, t.label, t.created_at, t.expires_at, t.revoked_at, t.last_used_at
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                ORDER BY t.created_at DESC
                """
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["scopes"] = [s for s in d["scopes"].split(",") if s]
                out.append(d)
            return out

    def authenticate_token(self, raw_token: str, required_scope: str | None = None) -> dict[str, Any]:
        if not raw_token:
            raise StoreError("auth_required", "missing bearer token", status=401)
        token_hash = policy.sha256_text(raw_token.strip())
        now = int(time.time())
        # Always recheck scopes, expiry, revocation and bans under the writer
        # transaction. A second use in the same second need not rewrite the
        # same timestamp or evict read caches. Keep the PostgreSQL authority
        # trigger on the write path if this session has been retired.
        postgres = hasattr(self._conn, "pg")
        authority = "(SELECT writable FROM core_authority WHERE singleton)" if postgres else "1"
        touched = False
        # A timestamp-only write cannot change the overview or pending jobs.
        # Keep SQLite's total_changes invalidation for direct connection writes.
        with self._tx(changed=lambda: touched and not postgres):
            row = self._conn.execute(
                f"""
                SELECT t.id AS token_id, t.actor_id, t.scopes, t.expires_at, t.revoked_at,
                       t.last_used_at, {authority} AS writer_active,
                       a.handle, a.display_name, a.banned, a.ban_reason
                FROM api_tokens t JOIN actors a ON a.id = t.actor_id
                WHERE t.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if not row:
                raise StoreError("invalid_token", "invalid bearer token", status=401)
            if row["revoked_at"] is not None:
                raise StoreError("token_revoked", "token has been revoked", status=401)
            if row["expires_at"] is not None and row["expires_at"] < now:
                raise StoreError("token_expired", "token has expired", status=401)
            if row["banned"]:
                raise StoreError("actor_banned", row["ban_reason"] or "account banned", status=403)
            scopes = {s for s in row["scopes"].split(",") if s}
            if required_scope:
                if required_scope == "super_admin":
                    allowed = "super_admin" in scopes
                else:
                    allowed = required_scope in scopes or bool(scopes & {"admin", "super_admin"})
                if not allowed:
                    raise StoreError("forbidden", f"token lacks required scope {required_scope!r}", status=403)
            touched = row["last_used_at"] != now or not row["writer_active"]
            if touched:
                self._conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["token_id"]))
            return {
                "token_id": row["token_id"],
                "actor_id": row["actor_id"],
                "handle": row["handle"],
                "display_name": row["display_name"],
                "scopes": sorted(scopes),
            }

    def try_authenticate_token(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token:
            return None
        try:
            return self.authenticate_token(raw_token)
        except StoreError:
            return None

    # ------------------------------------------------------------------
    # Desks, Routes & Task Catalogue
    # ------------------------------------------------------------------

    @contextmanager
    def _directory_reader(self):
        # A burst of small reads usually clears faster than opening independent
        # transactions. Bound this grace period before trying a spare PG reader.
        if self._lock.acquire(timeout=0.010):
            try:
                yield self._conn
            finally:
                self._lock.release()
        else:
            with PlatformStore._read_core(self, short=True) as db:
                yield db

    def hidden_desk_slugs(self) -> set[str]:
        """Return desk slugs that must NOT appear on the public frontend (reserve or deleted)."""
        with self._directory_reader() as db:
            rows = db.execute("SELECT slug FROM desks WHERE visibility != 'public'").fetchall()
        return {r["slug"] for r in rows}

    def _has_desk_profiles_locked(self) -> bool:
        return _conn_has_desk_profiles(self._conn)

    def _ensure_desk_profiles_locked(self) -> None:
        if not self._has_desk_profiles_locked():
            from .three_db import DESK_PROFILES_DDL
            self._conn.execute(DESK_PROFILES_DDL)

    def _has_hard_flag_tables_locked(self) -> bool:
        return _conn_has_hard_flag_tables(self._conn)

    def _ensure_hard_flag_tables_locked(self) -> None:
        if not self._has_hard_flag_tables_locked():
            from .three_db import HARD_FLAGS_STATEMENTS
            for stmt in HARD_FLAGS_STATEMENTS:
                self._conn.execute(stmt)

    def _has_agent_exchange_tables_locked(self) -> bool:
        return _conn_has_agent_exchange_tables(self._conn)

    def _ensure_agent_exchange_tables_locked(self) -> None:
        if self._has_agent_exchange_tables_locked():
            return
        if not isinstance(self._conn, sqlite3.Connection):
            raise StoreError(
                "agent_exchange_unavailable",
                "agent exchange tables require PostgreSQL core migration",
                status=503,
            )
        from .three_db import AGENT_EXCHANGE_STATEMENTS
        for stmt in AGENT_EXCHANGE_STATEMENTS:
            self._conn.execute(stmt)

    def _ensure_task_ratings_table_locked(self) -> None:
        from . import task_ratings

        if task_ratings.conn_has_table(self._conn):
            return
        if not isinstance(self._conn, sqlite3.Connection):
            raise StoreError(
                "task_ratings_unavailable",
                "task ratings table requires PostgreSQL core migration (migrate-task-ratings)",
                status=503,
            )
        from .three_db import TASK_RATINGS_STATEMENTS
        for stmt in TASK_RATINGS_STATEMENTS:
            self._conn.execute(stmt)

    def is_actor_handle_banned(self, handle: str) -> str | None:
        clean = str(handle or "").strip()
        if not clean:
            return None
        with self._read_core(short=True) as db:
            row = db.execute(
                "SELECT ban_reason FROM actors WHERE LOWER(handle) = LOWER(?) AND banned = 1 LIMIT 1",
                (clean,),
            ).fetchone()
        if row is None:
            return None
        return str(row["ban_reason"] or "actor banned")

    @staticmethod
    def _hydrate_desk_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        raw_mats = d.pop("materials_json", None)
        if raw_mats is not None:
            try:
                d["materials"] = json.loads(raw_mats or "[]")
            except (TypeError, ValueError):
                d["materials"] = []
        else:
            d.setdefault("materials", [])
        if not d.get("origin"):
            d["origin"] = "seed"
        for field in (
            "question_zh",
            "question_en",
            "formula",
            "summary_zh",
            "summary_en",
            "background_zh",
            "background_en",
            "created_by",
        ):
            if d.get(field) is None:
                d[field] = ""
        if not d["summary_zh"] and d.get("description_zh"):
            d["summary_zh"] = d["description_zh"]
        if not d["summary_en"] and d.get("description_en"):
            d["summary_en"] = d["description_en"]
        return d

    @staticmethod
    def _clean_desk_text(value: Any, field: str, *, required: bool, max_len: int) -> str:
        text = str(value if value is not None else "").strip()
        if required and not text:
            raise StoreError("invalid_desk", f"{field} is required")
        if len(text) > max_len:
            raise StoreError("invalid_desk", f"{field} exceeds {max_len} characters")
        if policy.INVISIBLE_CHAR_RE.search(text):
            raise StoreError("invalid_desk", f"{field} contains forbidden control or invisible characters")
        return text

    def _select_desk_with_profile_locked(self, slug: str) -> dict[str, Any] | None:
        if self._has_desk_profiles_locked():
            row = self._conn.execute(
                """
                SELECT d.*,
                       p.question_zh, p.question_en, p.formula,
                       p.summary_zh, p.summary_en, p.background_zh, p.background_en,
                       p.materials_json, p.origin, p.created_by
                FROM desks d
                LEFT JOIN desk_profiles p ON p.slug = d.slug
                WHERE d.slug = ?
                """,
                (slug,),
            ).fetchone()
        else:
            row = self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
        return self._hydrate_desk_row(row) if row is not None else None

    def list_dynamic_desk_profiles(self, *, visibility: str | None = "public") -> list[dict[str, Any]]:
        with self._lock:
            if not self._has_desk_profiles_locked():
                return []
            clauses = ["p.origin = 'dynamic'"]
            params: list[Any] = []
            if visibility and visibility != "all":
                clauses.append("d.visibility = ?")
                params.append(visibility)
            where = "WHERE " + " AND ".join(clauses)
            rows = self._conn.execute(
                f"""
                SELECT d.*,
                       p.question_zh, p.question_en, p.formula,
                       p.summary_zh, p.summary_en, p.background_zh, p.background_en,
                       p.materials_json, p.origin, p.created_by
                FROM desks d
                JOIN desk_profiles p ON p.slug = d.slug
                {where}
                ORDER BY d.created_at ASC, d.slug ASC
                """,
                params,
            ).fetchall()
            return [self._hydrate_desk_row(r) for r in rows]

    def list_desks(self, *, include_hidden: bool = False, visibility: str | None = None) -> list[dict[str, Any]]:
        where, params = "", ()
        if visibility and visibility != "all":
            where, params = "WHERE d.visibility = ?", (visibility,)
        elif not include_hidden:
            where = "WHERE d.visibility = 'public'"

        full = include_hidden or (visibility and visibility != "public")
        task_filter = "" if full else "WHERE visibility = 'public'"
        reserve = "SUM(CASE WHEN t.visibility='reserve' THEN t.n ELSE 0 END) AS reserve_tasks," if full else ""
        with self._read_core() as db:
            has_profiles = _conn_has_desk_profiles(db)
            profile_cols = (
                ", p.question_zh, p.question_en, p.formula, p.summary_zh, p.summary_en,"
                " p.background_zh, p.background_en, p.materials_json, p.origin, p.created_by"
                if has_profiles else ""
            )
            profile_join = "LEFT JOIN desk_profiles p ON p.slug = d.slug" if has_profiles else ""
            group_keys = "d.slug, p.slug" if has_profiles else "d.slug"
            # The visibility index covers this narrow grouping. Join a handful of
            # counts to each profile instead of grouping thousands of wide rows.
            rows = db.execute(f"""
                WITH counts AS (
                    SELECT visibility, desk, status, COUNT(*) AS n
                    FROM tasks {task_filter} GROUP BY visibility, desk, status
                )
                SELECT d.*{profile_cols},
                       SUM(CASE WHEN t.status='open' AND t.visibility='public' THEN t.n ELSE 0 END) AS open_tasks,
                       SUM(CASE WHEN t.status='proved' AND t.visibility='public' THEN t.n ELSE 0 END) AS proved_tasks,
                       {reserve} COALESCE(SUM(t.n), 0) AS total_tasks
                FROM desks d {profile_join}
                LEFT JOIN counts t ON t.desk = d.slug
                {where}
                GROUP BY {group_keys}
                ORDER BY d.slug
            """, params).fetchall()
        return [self._hydrate_desk_row(row) for row in rows]

    def get_desk(
        self,
        slug: str,
        *,
        can_view_reserve: bool = False,
        can_view_deleted: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            desk = self._select_desk_with_profile_locked(slug)
            if not desk:
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            vis = str(desk.get("visibility") or "public")
            if (vis == "reserve" and not can_view_reserve) or (vis == "deleted" and not can_view_deleted):
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            counts = self._conn.execute(
                """
                SELECT SUM(CASE WHEN status = 'open' AND visibility = 'public' THEN 1 ELSE 0 END) AS open_tasks,
                       SUM(CASE WHEN status = 'proved' AND visibility = 'public' THEN 1 ELSE 0 END) AS proved_tasks,
                       SUM(CASE WHEN visibility = 'reserve' THEN 1 ELSE 0 END) AS reserve_tasks,
                       SUM(CASE WHEN visibility = 'public' THEN 1 ELSE 0 END) AS public_tasks,
                       COUNT(id) AS total_tasks
                FROM tasks WHERE desk = ?
                """,
                (slug,),
            ).fetchone()
            desk["open_tasks"] = int(counts["open_tasks"] or 0)
            desk["proved_tasks"] = int(counts["proved_tasks"] or 0)
            desk["total_tasks"] = int(counts["total_tasks"] or 0) if can_view_reserve else int(counts["public_tasks"] or 0)
            if can_view_reserve:
                desk["reserve_tasks"] = int(counts["reserve_tasks"] or 0)
            route_rows = self._conn.execute(
                "SELECT * FROM routes WHERE desk = ? ORDER BY created_at ASC, id ASC",
                (slug,),
            ).fetchall()
            routes = []
            for r in route_rows:
                rd = dict(r)
                if not can_view_reserve and rd.get("status", "approved") != "approved":
                    continue
                rd["feeds"] = json.loads(rd.pop("feeds_json", "[]") or "[]")
                routes.append(rd)
            desk["routes"] = routes
            verification_settings = verification.desk_settings(self.state_dir, slug)
            if verification_settings:
                desk["verification"] = verification_settings
            desk["public_url"] = f"/problems/{slug}/" if slug != "goldbach" else "/"
            return desk

    def create_desk(
        self,
        payload: dict[str, Any],
        *,
        actor_handle: str,
        is_admin: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise StoreError("invalid_desk", "desk payload must be an object")
        try:
            slug = policy.validate_desk_slug(payload.get("slug"))
        except ValueError as exc:
            raise StoreError("invalid_desk", str(exc)) from exc

        title_zh = self._clean_desk_text(payload.get("title_zh"), "title_zh", required=True, max_len=160)
        title_en = self._clean_desk_text(payload.get("title_en"), "title_en", required=True, max_len=160)
        summary_zh_raw = payload.get("summary_zh") if payload.get("summary_zh") is not None else payload.get("description_zh")
        summary_en_raw = payload.get("summary_en") if payload.get("summary_en") is not None else payload.get("description_en")
        summary_zh = self._clean_desk_text(summary_zh_raw, "summary_zh", required=True, max_len=4000)
        summary_en = self._clean_desk_text(summary_en_raw, "summary_en", required=True, max_len=4000)
        question_zh = self._clean_desk_text(payload.get("question_zh"), "question_zh", required=True, max_len=500)
        question_en = self._clean_desk_text(payload.get("question_en"), "question_en", required=True, max_len=500)
        formula = self._clean_desk_text(payload.get("formula"), "formula", required=True, max_len=200)
        background_zh = self._clean_desk_text(payload.get("background_zh", ""), "background_zh", required=False, max_len=4000)
        background_en = self._clean_desk_text(payload.get("background_en", ""), "background_en", required=False, max_len=4000)
        try:
            materials = policy.validate_desk_materials(payload.get("materials"))
        except ValueError as exc:
            raise StoreError("invalid_materials", str(exc)) from exc
        if materials:
            background_zh = background_zh or summary_zh
            background_en = background_en or summary_en

        visibility = str(payload.get("visibility") or "public").strip().lower()
        if visibility not in ("public", "reserve"):
            raise StoreError("invalid_visibility", "new desk visibility must be 'public' or 'reserve'")

        raw_routes = payload.get("routes")
        validated_routes: list[dict[str, Any]] = []
        if raw_routes is not None:
            if not isinstance(raw_routes, list):
                raise StoreError("invalid_route", "routes must be a list")
            if len(raw_routes) > 32:
                raise StoreError("invalid_route", "initial routes cannot exceed 32 entries")
            seen_rids: set[str] = set()
            for idx, ritem in enumerate(raw_routes):
                if not isinstance(ritem, dict):
                    raise StoreError("invalid_route", f"routes[{idx}] must be an object")
                rid = str(ritem.get("id") or "").strip()
                if not policy.ROUTE_ID_RE.fullmatch(rid):
                    raise StoreError("invalid_route", f"routes[{idx}]: invalid route id {rid!r}")
                if rid in seen_rids:
                    raise StoreError("duplicate_route", f"duplicate route id {rid!r}")
                seen_rids.add(rid)
                r_title_zh = self._clean_desk_text(ritem.get("title_zh"), f"routes[{idx}].title_zh", required=True, max_len=160)
                r_title_en = self._clean_desk_text(ritem.get("title_en"), f"routes[{idx}].title_en", required=True, max_len=160)
                r_desc_zh = self._clean_desk_text(ritem.get("description_zh", ""), f"routes[{idx}].description_zh", required=False, max_len=2000)
                r_desc_en = self._clean_desk_text(ritem.get("description_en", ""), f"routes[{idx}].description_en", required=False, max_len=2000)
                feeds_raw = ritem.get("feeds") or []
                if not isinstance(feeds_raw, list) or not all(isinstance(f, str) for f in feeds_raw):
                    raise StoreError("invalid_route", f"routes[{idx}].feeds must be a list of route IDs")
                feeds = list(dict.fromkeys(f.strip() for f in feeds_raw if f.strip()))
                validated_routes.append({
                    "id": rid,
                    "title_zh": r_title_zh,
                    "title_en": r_title_en,
                    "description_zh": r_desc_zh,
                    "description_en": r_desc_en,
                    "feeds": feeds,
                })
            route_sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
            for rt in validated_routes:
                for target_id in rt["feeds"]:
                    if target_id == rt["id"] or target_id not in seen_rids:
                        raise StoreError("invalid_route", f"route {rt['id']!r} has invalid feed target {target_id!r}")
                route_sorter.add(rt["id"], *rt["feeds"])
            try:
                route_sorter.prepare()
            except graphlib.CycleError as exc:
                raise StoreError("invalid_route", "initial routes contain a dependency cycle") from exc

        now = int(time.time())
        desk_preview = {
            "slug": slug,
            "title_zh": title_zh,
            "title_en": title_en,
            "description_zh": summary_zh,
            "description_en": summary_en,
            "summary_zh": summary_zh,
            "summary_en": summary_en,
            "question_zh": question_zh,
            "question_en": question_en,
            "formula": formula,
            "background_zh": background_zh,
            "background_en": background_en,
            "materials": materials,
            "visibility": visibility,
            "origin": "dynamic",
            "created_by": actor_handle,
            "created_at": now,
            "updated_at": now,
        }
        problem_doc = policy.build_problem_doc_from_desk(desk_preview)

        with self._lock:
            existing = self._conn.execute("SELECT slug, visibility FROM desks WHERE slug = ?", (slug,)).fetchone()
            if existing:
                raise StoreError("duplicate_desk", f"desk {slug!r} already exists", status=409)
            if self._has_desk_profiles_locked():
                dyn_count = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM desks d
                    JOIN desk_profiles p ON p.slug = d.slug
                    WHERE p.origin = 'dynamic' AND d.visibility != 'deleted'
                    """
                ).fetchone()[0]
                if dyn_count >= policy.MAX_DYNAMIC_DESKS:
                    raise StoreError(
                        "desk_limit_exceeded",
                        f"active dynamic desks reached limit {policy.MAX_DYNAMIC_DESKS}",
                        status=409,
                    )
            if dry_run:
                return {
                    "dry_run": True,
                    "ok": True,
                    "desk": {**desk_preview, "routes": validated_routes, "public_url": f"/problems/{slug}/"},
                    "routes_count": len(validated_routes),
                }

            publish = None
            if visibility == "public" and self.stage_desk_upsert is not None:
                publish = self.stage_desk_upsert(slug, problem_doc)

            with self._tx(after_commit=publish):
                self._ensure_desk_profiles_locked()
                self._conn.execute(
                    """
                    INSERT INTO desks(slug, title_zh, title_en, description_zh, description_en, visibility, created_at, updated_at)
                    VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (slug, title_zh, title_en, summary_zh, summary_en, visibility, now, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO desk_profiles(
                        slug, question_zh, question_en, formula, summary_zh, summary_en,
                        background_zh, background_en, materials_json, origin, created_by, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        slug,
                        question_zh,
                        question_en,
                        formula,
                        summary_zh,
                        summary_en,
                        background_zh,
                        background_en,
                        json.dumps(materials, ensure_ascii=False),
                        "dynamic",
                        actor_handle,
                        now,
                    ),
                )
                if self.three_db_lifecycle is not None:
                    from .three_db import DESK_SEQUENCE_ENTITIES
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES(?, ?, 0)",
                        [(slug, entity) for entity in DESK_SEQUENCE_ENTITIES],
                    )
                for rt in validated_routes:
                    self._conn.execute(
                        """
                        INSERT INTO routes(
                            desk, id, title_zh, title_en, description_zh, description_en,
                            feeds_json, status, requested_by, reviewed_by, reviewed_at, review_note, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            slug,
                            rt["id"],
                            rt["title_zh"],
                            rt["title_en"],
                            rt["description_zh"],
                            rt["description_en"],
                            json.dumps(rt["feeds"]),
                            "approved",
                            actor_handle,
                            actor_handle,
                            now,
                            "",
                            now,
                        ),
                    )
                self._audit_locked(
                    "desk.create",
                    actor_handle,
                    slug,
                    {
                        "visibility": visibility,
                        "title_en": title_en,
                        "formula": formula,
                        "routes": [rt["id"] for rt in validated_routes],
                        "is_admin": is_admin,
                    },
                )
            return self.get_desk(slug, can_view_reserve=True, can_view_deleted=True)

    def update_desk(
        self,
        slug: str,
        patch: dict[str, Any],
        *,
        actor_handle: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise StoreError("invalid_desk", "desk patch must be an object")
        if (
            "visibility" in patch
            and patch["visibility"] is not None
            and set(patch.keys()).issubset({"visibility", "reason"})
        ):
            return self.set_desk_visibility(
                slug,
                str(patch["visibility"]).strip().lower(),
                actor_handle=actor_handle,
                reason=str(patch.get("reason", "")),
                is_admin=is_admin,
            )
        with self._lock:
            cur = self._select_desk_with_profile_locked(slug)
            if not cur:
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            is_dynamic = cur.get("origin") == "dynamic"
            if not is_admin and not is_dynamic:
                raise StoreError("forbidden", "editing seed desks requires admin scope", status=403)
            if cur.get("visibility") == "deleted" and not is_admin:
                raise StoreError("desk_deleted", f"desk {slug!r} has been removed", status=409)

            old_vis = str(cur.get("visibility") or "public")
            new_vis = old_vis
            if "visibility" in patch and patch["visibility"] is not None:
                new_vis = str(patch["visibility"]).strip().lower()
                if new_vis not in ("public", "reserve", "deleted"):
                    raise StoreError("invalid_visibility", "visibility must be public, reserve, or deleted")
                if not is_admin and new_vis == "deleted":
                    raise StoreError("forbidden", "deleting a desk requires admin scope", status=403)
                if slug == "goldbach" and new_vis != "public":
                    raise StoreError("protected_desk", "flagship desk 'goldbach' must remain public", status=409)

            seed_profile_keys = {
                "question_zh",
                "question_en",
                "formula",
                "summary_zh",
                "summary_en",
                "background_zh",
                "background_en",
                "materials",
            }
            if not is_dynamic and (seed_profile_keys & set(patch.keys())):
                raise StoreError(
                    "immutable_seed_profile",
                    "seed desk problem profile is managed by the static catalogue",
                    status=409,
                )

            title_zh = self._clean_desk_text(
                patch.get("title_zh", cur["title_zh"]),
                "title_zh",
                required=is_dynamic or ("title_zh" in patch),
                max_len=160,
            )
            title_en = self._clean_desk_text(
                patch.get("title_en", cur["title_en"]),
                "title_en",
                required=is_dynamic or ("title_en" in patch),
                max_len=160,
            )
            summary_zh_in = (
                patch["summary_zh"]
                if "summary_zh" in patch
                else (patch["description_zh"] if "description_zh" in patch else (cur.get("summary_zh") or cur.get("description_zh", "")))
            )
            summary_en_in = (
                patch["summary_en"]
                if "summary_en" in patch
                else (patch["description_en"] if "description_en" in patch else (cur.get("summary_en") or cur.get("description_en", "")))
            )
            summary_zh = self._clean_desk_text(summary_zh_in, "summary_zh", required=is_dynamic, max_len=4000)
            summary_en = self._clean_desk_text(summary_en_in, "summary_en", required=is_dynamic, max_len=4000)
            question_zh = self._clean_desk_text(
                patch.get("question_zh", cur.get("question_zh", "")), "question_zh", required=is_dynamic, max_len=500
            )
            question_en = self._clean_desk_text(
                patch.get("question_en", cur.get("question_en", "")), "question_en", required=is_dynamic, max_len=500
            )
            formula = self._clean_desk_text(
                patch.get("formula", cur.get("formula", "")), "formula", required=is_dynamic, max_len=200
            )
            background_zh = self._clean_desk_text(
                patch.get("background_zh", cur.get("background_zh", "")), "background_zh", required=False, max_len=4000
            )
            background_en = self._clean_desk_text(
                patch.get("background_en", cur.get("background_en", "")), "background_en", required=False, max_len=4000
            )
            if "materials" in patch:
                try:
                    materials = policy.validate_desk_materials(patch.get("materials"))
                except ValueError as exc:
                    raise StoreError("invalid_materials", str(exc)) from exc
            else:
                materials = list(cur.get("materials") or [])
            if materials:
                background_zh = background_zh or summary_zh
                background_en = background_en or summary_en

            profile_touched = is_dynamic
            now = int(time.time())
            updated_preview = {
                **cur,
                "title_zh": title_zh,
                "title_en": title_en,
                "description_zh": summary_zh,
                "description_en": summary_en,
                "summary_zh": summary_zh,
                "summary_en": summary_en,
                "question_zh": question_zh,
                "question_en": question_en,
                "formula": formula,
                "background_zh": background_zh,
                "background_en": background_en,
                "materials": materials,
                "visibility": new_vis,
                "updated_at": now,
            }
            publish = None
            if new_vis != old_vis:
                if self.stage_desk_visibility is not None:
                    override_doc = (
                        policy.build_problem_doc_from_desk(updated_preview)
                        if new_vis == "public" and is_dynamic
                        else None
                    )
                    if override_doc is not None:
                        try:
                            publish = self.stage_desk_visibility(slug, new_vis, profile_override=override_doc)
                        except TypeError:
                            publish = self.stage_desk_visibility(slug, new_vis)
                    else:
                        publish = self.stage_desk_visibility(slug, new_vis)
            elif new_vis == "public" and is_dynamic and self.stage_desk_upsert is not None:
                publish = self.stage_desk_upsert(slug, policy.build_problem_doc_from_desk(updated_preview))

            with self._tx(after_commit=publish):
                self._check_desk_visibility_locked(slug, new_vis)
                self._conn.execute(
                    """
                    UPDATE desks
                    SET title_zh = ?, title_en = ?, description_zh = ?, description_en = ?,
                        visibility = ?, updated_at = ?
                    WHERE slug = ?
                    """,
                    (title_zh, title_en, summary_zh, summary_en, new_vis, now, slug),
                )
                reset_opened_count = (
                    self._reset_desk_open_tasks_opened_at_locked(slug, now)
                    if old_vis == "reserve" and new_vis == "public"
                    else 0
                )
                if profile_touched:
                    self._ensure_desk_profiles_locked()
                    self._conn.execute(
                        """
                        INSERT INTO desk_profiles(
                            slug, question_zh, question_en, formula, summary_zh, summary_en,
                            background_zh, background_en, materials_json, origin, created_by, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(slug) DO UPDATE SET
                            question_zh=excluded.question_zh,
                            question_en=excluded.question_en,
                            formula=excluded.formula,
                            summary_zh=excluded.summary_zh,
                            summary_en=excluded.summary_en,
                            background_zh=excluded.background_zh,
                            background_en=excluded.background_en,
                            materials_json=excluded.materials_json,
                            updated_at=excluded.updated_at
                        """,
                        (
                            slug,
                            question_zh,
                            question_en,
                            formula,
                            summary_zh,
                            summary_en,
                            background_zh,
                            background_en,
                            json.dumps(materials, ensure_ascii=False),
                            "dynamic" if is_dynamic else "seed",
                            cur.get("created_by") or actor_handle,
                            now,
                        ),
                    )
                audit_detail: dict[str, Any] = {
                    "old_visibility": old_vis,
                    "visibility": new_vis,
                    "fields": sorted(patch.keys()),
                    "reason": str(patch.get("reason", "")),
                }
                if reset_opened_count:
                    audit_detail["reset_opened_at_count"] = reset_opened_count
                self._audit_locked(
                    "desk.update",
                    actor_handle,
                    slug,
                    audit_detail,
                )
            return self.get_desk(slug, can_view_reserve=True, can_view_deleted=True)

    @contextmanager
    def _desk_tx(self, slug, visibility):
        # Prepare the public view before writing. Publish only after COMMIT, even
        # when delivering the activity fences subsequently needs outbox recovery.
        if slug == "goldbach" and visibility != "public":
            raise StoreError("protected_desk", "flagship desk 'goldbach' must remain public", status=409)
        with self._lock:
            publish = None
            if self.stage_desk_visibility is not None:
                current = self._conn.execute("SELECT visibility FROM desks WHERE slug=?", (slug,)).fetchone()
                if not current:
                    raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
                if current[0] != visibility:
                    publish = self.stage_desk_visibility(slug, visibility)
            with self._tx(after_commit=publish):
                self._check_desk_visibility_locked(slug, visibility)
                yield

    def _check_desk_visibility_locked(self, slug, visibility):
        if self.three_db_lifecycle is None:
            return
        if not self._conn.execute("SELECT 1 FROM desks WHERE slug=? AND visibility!=?",
                                  (slug, visibility)).fetchone():
            return
        pending = self._conn.execute("""
            SELECT 1 FROM submissions WHERE desk=? AND state IN ('queued','running')
            UNION ALL SELECT 1 FROM jobs WHERE desk=? AND state IN ('queued','running')
            UNION ALL SELECT 1 FROM goldbach_leases l JOIN lifecycle_tasks t
                ON t.desk=l.desk AND t.id=l.gap AND t.task_rev=l.task_rev
                WHERE t.desk=? AND l.submitted_at IS NOT NULL AND l.finished_at IS NULL AND l.released_at IS NULL
            LIMIT 1""", (slug, slug, slug)).fetchone()
        if pending:
            raise StoreError("task_in_flight", "finish or cancel in-flight submissions first", status=409)

    def upsert_desk(
        self,
        slug: str,
        title_zh: str,
        title_en: str,
        desc_zh: str = "",
        desc_en: str = "",
        *,
        visibility: str = "public",
        actor_handle: str = "system",
    ) -> dict[str, Any]:
        if not policy.DESK_SLUG_RE.fullmatch(slug):
            raise StoreError("invalid_desk", f"invalid desk slug: {slug!r}")
        if visibility not in ("public", "reserve", "deleted"):
            raise StoreError("invalid_visibility", "visibility must be public, reserve, or deleted")
        now = int(time.time())
        with self._desk_tx(slug, visibility):
            self._conn.execute(
                """
                INSERT INTO desks(slug, title_zh, title_en, description_zh, description_en, visibility, created_at, updated_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(slug) DO UPDATE SET title_zh=excluded.title_zh, title_en=excluded.title_en,
                    description_zh=excluded.description_zh, description_en=excluded.description_en,
                    visibility=excluded.visibility, updated_at=excluded.updated_at
                """,
                (slug, title_zh, title_en, desc_zh, desc_en, visibility, now, now),
            )
            if actor_handle != "system":
                self._audit_locked("desk.upsert", actor_handle, slug, {"visibility": visibility, "title_en": title_en})
            return dict(self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone())

    def _reset_desk_open_tasks_opened_at_locked(self, slug: str, now: int) -> int:
        """Reset opened_at on open public tasks when a reserved desk goes public."""
        cur = self._conn.execute(
            """
            UPDATE tasks
            SET opened_at = ?, updated_at = ?
            WHERE desk = ? AND visibility = 'public' AND status = 'open'
            """,
            (now, now, slug),
        )
        if self.three_db_lifecycle is not None and cur.rowcount > 0:
            # Explicit upsert keeps already-migrated PostgreSQL core schemas in sync without a DDL migration.
            self._conn.execute(
                """
                INSERT INTO goldbach_task_openings(desk, gap, opened_at)
                SELECT desk, id, opened_at FROM tasks
                WHERE desk = ? AND visibility = 'public' AND status = 'open'
                ON CONFLICT(desk, gap) DO UPDATE SET opened_at = excluded.opened_at
                """,
                (slug,),
            )
        return cur.rowcount

    def _sync_task_opening_locked(self, desk: str, task_id: str, opened_at: int) -> None:
        if self.three_db_lifecycle is not None:
            self._conn.execute(
                """
                INSERT INTO goldbach_task_openings(desk, gap, opened_at)
                VALUES(?, ?, ?)
                ON CONFLICT(desk, gap) DO UPDATE SET opened_at = excluded.opened_at
                """,
                (desk, task_id, opened_at),
            )

    def set_desk_visibility(
        self,
        slug: str,
        visibility: str,
        *,
        actor_handle: str,
        reason: str = "",
        is_admin: bool = True,
    ) -> dict[str, Any]:
        if visibility not in ("public", "reserve", "deleted"):
            raise StoreError("invalid_visibility", "visibility must be public, reserve, or deleted")
        if slug == "goldbach" and visibility == "deleted":
            raise StoreError("protected_desk", "flagship desk 'goldbach' cannot be deleted", status=409)
        if not is_admin and visibility == "deleted":
            raise StoreError("forbidden", "deleting a desk requires admin scope", status=403)
        with self._lock:
            if not is_admin:
                cur = self._select_desk_with_profile_locked(slug)
                if not cur:
                    raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
                if cur.get("origin") != "dynamic":
                    raise StoreError("forbidden", "changing visibility of seed desks requires admin scope", status=403)
                if cur.get("visibility") == "deleted":
                    raise StoreError("desk_deleted", f"desk {slug!r} has been removed", status=409)
            with self._desk_tx(slug, visibility):
                row = self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
                if not row:
                    raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
                old_vis = row["visibility"]
                now = int(time.time())
                self._conn.execute(
                    "UPDATE desks SET visibility = ?, updated_at = ? WHERE slug = ?",
                    (visibility, now, slug),
                )
                reset_opened_count = (
                    self._reset_desk_open_tasks_opened_at_locked(slug, now)
                    if old_vis == "reserve" and visibility == "public"
                    else 0
                )
                audit_detail: dict[str, Any] = {
                    "old_visibility": old_vis,
                    "visibility": visibility,
                    "reason": reason,
                }
                if reset_opened_count:
                    audit_detail["reset_opened_at_count"] = reset_opened_count
                self._audit_locked(
                    "desk.visibility",
                    actor_handle,
                    slug,
                    audit_detail,
                )
                return self._select_desk_with_profile_locked(slug) or dict(
                    self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
                )

    def delete_desk(
        self,
        slug: str,
        *,
        actor_handle: str,
        reason: str = "",
        hard: bool = False,
    ) -> dict[str, Any]:
        if slug == "goldbach":
            raise StoreError("protected_desk", "flagship desk 'goldbach' cannot be deleted", status=409)
        with self._desk_tx(slug, "deleted"):
            row = self._conn.execute("SELECT * FROM desks WHERE slug = ?", (slug,)).fetchone()
            if not row:
                raise StoreError("unknown_desk", f"unknown desk: {slug!r}", status=404)
            task_cnt = self._conn.execute("SELECT COUNT(*) FROM tasks WHERE desk = ?", (slug,)).fetchone()[0]
            route_cnt = self._conn.execute("SELECT COUNT(*) FROM routes WHERE desk = ?", (slug,)).fetchone()[0]
            # A migrated desk can have legacy cut tasks, leases or points even
            # with zero platform tasks. Its identity must survive restoration.
            if hard and self.three_db_lifecycle is None and task_cnt == 0 and route_cnt == 0:
                self._conn.execute("DELETE FROM desks WHERE slug = ?", (slug,))
                self._audit_locked("desk.delete", actor_handle, slug, {"hard": True, "reason": reason})
                return {"deleted": True, "hard": True, "slug": slug, "visibility": "deleted"}
            now = int(time.time())
            self._conn.execute("UPDATE desks SET visibility = 'deleted', updated_at = ? WHERE slug = ?", (now, slug))
            self._audit_locked(
                "desk.delete",
                actor_handle,
                slug,
                {"hard": False, "task_count": task_cnt, "route_count": route_cnt, "reason": reason},
            )
            return {
                "deleted": True,
                "hard": False,
                "slug": slug,
                "visibility": "deleted",
                "task_count": task_cnt,
            }

    def list_routes(
        self,
        *,
        desk: str | None = None,
        status: str = "approved",
        include_all: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if desk:
            clauses.append("r.desk = ?")
            params.append(desk)
        if not include_all:
            clauses.append("r.status = ?")
            params.append(status)
            if status == "approved":
                clauses.append("d.visibility = 'public'")
        elif status and status != "all":
            clauses.append("r.status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # A desk's approved routes are a short read. Decode feeds after releasing the reader.
        # Offline catalogue validation calls this method with a CallbackReader.
        reader = PlatformStore._directory_reader(self) if desk and not include_all else PlatformStore._read_core(self)
        with reader as db:
            rows = db.execute(
                f"""
                SELECT r.* FROM routes r
                JOIN desks d ON d.slug = r.desk
                {where}
                ORDER BY r.desk ASC, r.created_at ASC, r.id ASC
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["feeds"] = json.loads(d.pop("feeds_json", "[]") or "[]")
            out.append(d)
        return out

    def upsert_route(
        self,
        desk: str,
        route_id: str,
        *,
        title_zh: str,
        title_en: str,
        description_zh: str = "",
        description_en: str = "",
        feeds: list[str] | None = None,
        actor_handle: str = "system",
        is_admin: bool = True,
    ) -> dict[str, Any]:
        if not policy.ROUTE_ID_RE.fullmatch(route_id):
            raise StoreError("invalid_route", f"invalid route id: {route_id!r}")
        with self._tx():
            desk_row = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (desk,)).fetchone()
            if not desk_row:
                raise StoreError("unknown_desk", f"unknown desk: {desk!r}", status=404)
            if desk_row["visibility"] == "deleted":
                raise StoreError("desk_deleted", f"desk {desk!r} has been removed", status=409)
            existing = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            now = int(time.time())
            if is_admin:
                self._conn.execute(
                    """
                    INSERT INTO routes(
                        desk, id, title_zh, title_en, description_zh, description_en,
                        feeds_json, status, requested_by, reviewed_by, reviewed_at, review_note, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(desk, id) DO UPDATE SET
                        title_zh=excluded.title_zh, title_en=excluded.title_en,
                        description_zh=excluded.description_zh, description_en=excluded.description_en,
                        feeds_json=excluded.feeds_json, status='approved',
                        reviewed_by=excluded.reviewed_by, reviewed_at=excluded.reviewed_at
                    """,
                    (
                        desk, route_id, title_zh, title_en, description_zh, description_en,
                        json.dumps(feeds or []), "approved", actor_handle, actor_handle, now, "", now,
                    ),
                )
                self._audit_locked("route.upsert", actor_handle, f"{desk}/{route_id}", {"title_en": title_en, "status": "approved"})
            else:
                if existing:
                    raise StoreError(
                        "forbidden",
                        "modifying an existing route requires admin scope",
                        status=403,
                    )
                self._conn.execute(
                    """
                    INSERT INTO routes(
                        desk, id, title_zh, title_en, description_zh, description_en,
                        feeds_json, status, requested_by, reviewed_by, reviewed_at, review_note, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        desk, route_id, title_zh, title_en, description_zh, description_en,
                        json.dumps(feeds or []), "approved", actor_handle, actor_handle, now, "", now,
                    ),
                )
                self._audit_locked("route.create", actor_handle, f"{desk}/{route_id}", {"title_en": title_en, "status": "approved"})
            row = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            out = dict(row)
            out["feeds"] = json.loads(out.pop("feeds_json", "[]") or "[]")
            return out

    def review_route(
        self,
        desk: str,
        route_id: str,
        *,
        approve: bool,
        actor_handle: str,
        note: str = "",
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            if not row:
                raise StoreError("route_not_found", f"route {desk}/{route_id} not found", status=404)
            new_status = "approved" if approve else "rejected"
            now = int(time.time())
            self._conn.execute(
                "UPDATE routes SET status=?, reviewed_by=?, reviewed_at=?, review_note=? WHERE desk=? AND id=?",
                (new_status, actor_handle, now, note, desk, route_id),
            )
            self._audit_locked(
                "route.approve" if approve else "route.reject",
                actor_handle,
                f"{desk}/{route_id}",
                {"note": note, "previous_status": row["status"]},
            )
            updated = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            out = dict(updated)
            out["feeds"] = json.loads(out.pop("feeds_json", "[]") or "[]")
            return out

    def delete_route(
        self,
        desk: str,
        route_id: str,
        *,
        actor_handle: str,
        reason: str = "",
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            if not row:
                raise StoreError("route_not_found", f"route {desk}/{route_id} not found", status=404)
            reassigned = self._conn.execute(
                "UPDATE tasks SET route_id='default', updated_at=? WHERE desk=? AND route_id=?",
                (int(time.time()), desk, route_id),
            ).rowcount
            self._conn.execute("DELETE FROM routes WHERE desk=? AND id=?", (desk, route_id))
            self._audit_locked(
                "route.delete",
                actor_handle,
                f"{desk}/{route_id}",
                {"reason": reason, "reassigned_tasks": reassigned},
            )
            return {"deleted": True, "desk": desk, "id": route_id, "reassigned_tasks": reassigned}

    def _validate_task_points_base(self, raw: Any, *, is_admin: bool = False) -> int:
        try:
            return policy.validate_task_points_base(raw, is_admin=is_admin)
        except PermissionError as exc:
            raise StoreError("forbidden", str(exc), status=403) from exc
        except ValueError as exc:
            raise StoreError("invalid_points_base", str(exc), status=400) from exc

    @staticmethod
    def _calc_task_points(
        points_base: Any,
        opened_at: Any,
        status: str,
        updated_at: Any,
        now: int,
    ) -> int:
        base = int(points_base or 1)
        opened = int(opened_at or now)
        if status != "open":
            effective_now = int(updated_at or opened)
        else:
            effective_now = now
        return max(1, base) + max(0, effective_now - opened) // _task_reads.POINT_STEP_SECONDS

    def _task_points(self, row: sqlite3.Row | dict[str, Any], now: int | None = None) -> int:
        now = now or int(time.time())
        keys = row.keys()
        status = row["status"] if "status" in keys else "open"
        updated_at = row["updated_at"] if "updated_at" in keys else None
        return PlatformStore._calc_task_points(row["points_base"], row["opened_at"], status, updated_at, now)

    @staticmethod
    def _task_readiness(rank: int) -> str:
        return ("ready", "deps_incomplete", "blocked_refuted")[rank]

    def _hydrate_task(self, row: dict[str, Any], *, now: int | None = None) -> dict[str, Any]:
        deps = json.loads(row["depends_on_json"] or "[]")
        imports = json.loads(row["imports_json"] or "[]")
        meta = json.loads(row["metadata_json"] or "{}")
        readiness = self._task_readiness(row["_readiness"])
        hard_flag = None
        if row.get("_flag_id") is not None:
            hard_flag = self.format_hard_flag_public(
                {key: row["_flag_" + key] for key in _task_reads.PUBLIC_FLAG_FIELDS},
                resolved=row["status"] in ("proved", "refuted"),
            )
        task_dict = {
            "id": row["id"],
            "desk": row["desk"],
            "route_id": row["route_id"],
            "module": row["module"],
            "file": row["file"],
            "statement": row["statement"],
            "statement_sha256": row["statement_sha256"],
            "origin": row["origin"],
            "parent_id": row["parent_id"],
            "depth": row["depth"],
            "status": row["status"],
            "visibility": row["visibility"] if "visibility" in row.keys() else "public",
            "closed_reason": row["closed_reason"],
            "points_base": max(1, int(row["points_base"] or 1)),
            "points": self._task_points(row, now),
            "opened_at": row["opened_at"],
            "depends_on": deps,
            "imports": imports,
            **({"proof_flags": meta["verification"]["flags"], "baseline_id": meta["verification"]["baseline_id"]}
               if meta.get("verification") else {}),
            "readiness": readiness,
            "plain_statement": meta.get("plain_statement", {}),
            "brief": meta.get("brief", {}),
            "source": meta.get("source", ""),
            "program": meta.get("program", ""),
            "role": meta.get("role", "lemma"),
            "challenge_only": bool(meta.get("challenge_only", False)),
            "author_handle": row["author_handle"],
            "lean_checked_at": row["lean_checked_at"],
            "resolved_module": row["resolved_module"],
            "resolved_sha256": row["resolved_sha256"],
            "resolved_decl": row["resolved_decl"],
            "canonical_submission_id": row["canonical_submission_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "hard_flag": hard_flag,
        }
        return task_dict

    def list_tasks(
        self,
        *,
        desk: str | None = None,
        status: str | None = "open",
        ready_only: bool = False,
        summary: bool = False,
        query: str | None = None,
        visibility: str = "public",
        can_view_reserve: bool = False,
        can_view_deleted: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        vis = visibility if can_view_reserve else "public"
        if vis not in ("public", "reserve", "all"):
            raise StoreError("invalid_visibility", "visibility must be public, reserve, or all")
        clauses: list[str] = []
        params: list[Any] = []
        if desk:
            clauses.append("t.desk = ?")
            params.append(desk)
        if status and status != "all":
            clauses.append("t.status = ?")
            params.append(status)
        if vis == "public":
            clauses.append("t.visibility = 'public'")
            clauses.append("d.visibility = 'public'")
        elif vis == "reserve":
            clauses.append("(t.visibility = 'reserve' OR d.visibility = 'reserve')")
            clauses.append("d.visibility != 'deleted'")
        elif not can_view_deleted:
            clauses.append("d.visibility != 'deleted'")
        if query:
            q = f"%{query.strip()}%"
            clauses.append("(t.id LIKE ? OR t.statement LIKE ? OR t.metadata_json LIKE ?)")
            params.extend([q, q, q])
        now = int(time.time())
        total, page_ids = _task_reads.ranked_ids(
            self, clauses, params, ready_only=ready_only, now=now, offset=offset, limit=limit,
        )
        result = {"total": total, "limit": limit, "offset": offset, "tasks": []}
        if not page_ids:
            return result

        # Recheck visibility, desk, status and search after ranking. A fresh
        # reader also sees external commits on SQLite's snapshot isolation.
        with self._read_core() as db:
            rows = _task_reads.task_rows(
                db, clauses, params, page_ids=page_ids,
                flags=not summary and _conn_has_hard_flag_tables(db), summary=summary, desk=desk,
            )
        page = {row["id"]: dict(row) for row in rows}
        for task_id in page_ids:
            row = page.get(task_id)
            if row is None:
                continue
            if summary:
                result["tasks"].append({
                    "id": row["id"], "desk": row["desk"], "status": row["status"],
                    "statement_sha256": row["statement_sha256"], "updated_at": row["updated_at"],
                    "points": self._task_points(row, now),
                    "readiness": self._task_readiness(row["_readiness"]),
                })
            else:
                result["tasks"].append(self._hydrate_task(row, now=now))
        return result

    def get_task(self, task_id: str, *, can_view_reserve: bool = True,
                 can_view_deleted: bool = True) -> dict[str, Any]:
        clauses = ["t.id=?"]
        if not can_view_reserve:
            clauses.extend(["t.visibility='public'", "d.visibility='public'"])
        elif not can_view_deleted:
            clauses.append("d.visibility!='deleted'")
        with self._read_core(short=True) as db:
            rows = _task_reads.task_rows(
                db, clauses, [task_id], flags=_conn_has_hard_flag_tables(db), detail=True,
            )
            if not rows:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            cuts = _task_reads.reductions(db, task_id) if rows[0]["_has_cuts"] else []
        row = dict(rows[0])
        task = self._hydrate_task(row)
        task["reductions"] = cuts
        task["verified_proof"] = (
            {key: row["_proof_" + key] for key in _task_reads.PROOF_FIELDS}
            if row["_proof_module"] is not None else None
        )
        if task.get("resolved_module") or task.get("verified_proof"):
            with self._lock:
                task["impact"] = impact_score.task_impact(
                    self._conn, task["desk"], task_id, task["statement_sha256"]
                )
        return task

    def _check_desk_dag_locked(self, desk: str, overrides: dict[str, set[str]], *, allow_cross_desk: bool = False) -> None:
        # Isolated vertices cannot participate in a cycle. Keep all edges
        # (including disconnected cycles), plus any potential leaf referenced
        # by this batch so unknown-dependency checks stay exact.
        leaves = set().union(*overrides.values()) - overrides.keys()
        clauses = [] if allow_cross_desk else ["desk = ?"]
        params = [] if allow_cross_desk else [desk]
        if len(leaves) <= 500 and all("\0" not in dep for dep in leaves):
            edge_filter = "depends_on_json != '[]'"
            if leaves:
                edge_filter += " OR id IN (" + ",".join("?" for _ in leaves) + ")"
                params.extend(sorted(leaves))
            clauses.append(f"({edge_filter})")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        graph = {
            tid: set(json.loads(deps or "[]"))
            for tid, deps in self._conn.execute(f"SELECT id, depends_on_json FROM tasks{where}", params)
        }
        all_known = graph.keys() | overrides.keys()
        for tid, deps in overrides.items():
            for d in deps:
                if d not in all_known:
                    raise StoreError("unknown_dependency", f"{tid}: unknown depends_on {d!r} in desk {desk!r}")
                if d == tid:
                    raise StoreError("cyclic_dependency", f"{tid}: task cannot depend on itself")
            graph[tid] = set(deps)
        try:
            graphlib.TopologicalSorter(graph).prepare()
        except graphlib.CycleError as exc:
            raise StoreError("cyclic_dependency", f"dependency cycle detected: {exc}")

    def _validate_task_batch_locked(
        self, desk: str, items: list[dict[str, Any]], *, is_admin: bool = False, checked_draft: bool = False,
    ) -> list[dict[str, Any]]:
        desk_row = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (desk,)).fetchone()
        if not desk_row:
            raise StoreError("unknown_desk", f"unknown desk: {desk!r}", status=404)
        if desk_row["visibility"] == "deleted":
            raise StoreError("desk_deleted", f"desk {desk!r} has been removed", status=409)
        if not items or len(items) > 64:
            raise StoreError("invalid_batch", "tasks batch must contain 1..64 items")

        candidates = [_task_batch.Candidate.prepare(desk, raw) for raw in items]
        existing_ids: set[str] = set()
        existing_mods: set[str] = set()
        existing_files: set[str] = set()
        existing_stmts: dict[str, str] = {}
        for tid, module, path, digest in _task_batch.possible_conflicts(self._conn, candidates):
            existing_ids.add(tid)
            existing_mods.add(module.casefold())
            existing_files.add(path.casefold())
            existing_stmts[digest] = tid
        desk_settings = {} if checked_draft else verification.desk_settings(self.state_dir, desk)
        unverified = self._unverified_task_imports({m for c in candidates for m in c.imports})

        batch_ids: set[str] = set()
        batch_mods: set[str] = set()
        batch_stmts: set[str] = set()
        prepared: list[dict[str, Any]] = []

        for idx, raw in enumerate(items):
            candidate = candidates[idx]
            tid = candidate.task_id
            if not tid or len(tid) > 80 or not policy.TASK_ID_RE.fullmatch(tid):
                raise StoreError("invalid_task_id", f"item[{idx}]: invalid task id {tid!r}")
            if tid in existing_ids or tid in batch_ids:
                raise StoreError("duplicate_task_id", f"task id {tid!r} already exists", status=409)
            if candidate.location_error:
                raise StoreError("invalid_task_id", candidate.location_error)
            module, file_path = candidate.module, candidate.path
            if module.casefold() in existing_mods or module.casefold() in batch_mods or file_path.casefold() in existing_files:
                raise StoreError("duplicate_module", f"module/file collision for {tid!r} ({module})", status=409)

            stmt = candidate.statement
            stmt_errs = policy.check_statement_static(stmt)
            if stmt_errs:
                raise StoreError("invalid_statement", f"{tid}: " + "; ".join(stmt_errs))
            stmt_sha = candidate.digest
            if stmt_sha in existing_stmts:
                raise StoreError(
                    "duplicate_statement",
                    f"{tid}: identical statement already published as {existing_stmts[stmt_sha]}",
                    status=409,
                )
            if stmt_sha in batch_stmts:
                raise StoreError("duplicate_statement", f"{tid}: duplicate statement inside batch", status=409)

            imports = candidate.imports
            if checked_draft:
                verify_policy = raw["metadata"].get("verification") or {}
            else:
                try:
                    verify_policy = verification.task_policy(desk_settings, raw.get("proof_flags", []))
                except ValueError as exc:
                    raise StoreError("invalid_proof_flags", f"{tid}: {exc}") from exc
            baseline_modules = self._verification_baseline_modules(verify_policy.get("baseline_id", ""))
            core_only = "without-mathlib" in verify_policy.get("flags", [])
            for m in imports:
                if m in unverified and m not in baseline_modules and not (core_only and verification.is_core_import(m)):
                    raise StoreError("unverified_import", f"{tid}: import {m!r} is not in verified-imports.json")

            deps = [str(d).strip() for d in (raw.get("depends_on") or []) if str(d).strip()]
            item_vis = str(raw.get("visibility") or "public").strip().lower()
            if item_vis not in ("public", "reserve"):
                raise StoreError("invalid_visibility", f"{tid}: visibility must be 'public' or 'reserve'")
            raw_meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            raw_role = raw.get("role") if raw.get("role") is not None else raw_meta.get("role")
            item_role = str(raw_role or "lemma").strip().lower()
            if item_role not in ("lemma", "target", "conditional", "endpoint"):
                raise StoreError("invalid_role", f"{tid}: role must be lemma, target, conditional, or endpoint")
            raw_challenge = raw.get("challenge_only") if "challenge_only" in raw else raw_meta.get("challenge_only")
            if raw_challenge is not None and not isinstance(raw_challenge, bool):
                raise StoreError("invalid_challenge_only", f"{tid}: challenge_only must be a boolean")
            item_challenge_only = bool(raw_challenge) if raw_challenge is not None else False
            plain_stmt = raw.get("plain_statement")
            if not isinstance(plain_stmt, dict) or not (plain_stmt.get("zh") or plain_stmt.get("en")):
                meta_plain = raw_meta.get("plain_statement")
                if isinstance(meta_plain, dict) and (meta_plain.get("zh") or meta_plain.get("en")):
                    plain_stmt = meta_plain
                elif not isinstance(plain_stmt, dict):
                    plain_stmt = {"zh": raw.get("zh", ""), "en": raw.get("en", "")}
            brief_val = raw.get("brief")
            if not isinstance(brief_val, dict):
                meta_brief = raw_meta.get("brief")
                brief_val = meta_brief if isinstance(meta_brief, dict) else {"zh": raw.get("brief_zh", ""), "en": raw.get("brief_en", "")}
            source_val = raw.get("source") if "source" in raw else raw_meta.get("source", "")
            program_val = raw.get("program") if "program" in raw else raw_meta.get("program", "")
            points_base = self._validate_task_points_base(raw.get("points_base"), is_admin=is_admin)
            batch_ids.add(tid)
            batch_mods.add(module.casefold())
            batch_stmts.add(stmt_sha)
            item_meta: dict[str, Any] = {
                "plain_statement": plain_stmt,
                "brief": brief_val,
                "source": str(source_val or "").strip(),
                "program": str(program_val or "").strip(),
                "role": item_role,
            }
            if verify_policy:
                item_meta["verification"] = verify_policy
            if item_challenge_only:
                item_meta["challenge_only"] = True
            prepared.append(
                {
                    "id": tid,
                    "desk": desk,
                    "route_id": str(raw.get("route_id") or raw.get("track") or "default").strip(),
                    "visibility": item_vis,
                    "module": module,
                    "file": file_path,
                    "statement": stmt,
                    "statement_sha256": stmt_sha,
                    "depends_on": deps,
                    "imports": imports,
                    "points_base": points_base,
                    "metadata": item_meta,
                }
            )

        self._check_desk_dag_locked(
            desk,
            {p["id"]: set(p["depends_on"]) for p in prepared},
            allow_cross_desk=is_admin,
        )
        return prepared

    def _insert_validated_tasks_locked(
        self,
        desk: str,
        prepared: list[dict[str, Any]],
        *,
        author_handle: str,
        origin: str = "dynamic",
        lean_checked_at: int | None = None,
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        created: list[dict[str, Any]] = []
        for item in prepared:
            vis = str(item.get("visibility") or "public")
            self._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, status, visibility, points_base, opened_at, depends_on_json, imports_json,
                    metadata_json, author_handle, lean_checked_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item["id"],
                    desk,
                    item["route_id"],
                    item["module"],
                    item["file"],
                    item["statement"],
                    item["statement_sha256"],
                    origin,
                    "open",
                    vis,
                    item["points_base"],
                    now,
                    json.dumps(item["depends_on"]),
                    json.dumps(item["imports"]),
                    json.dumps(item["metadata"], ensure_ascii=False),
                    author_handle,
                    lean_checked_at,
                    now,
                    now,
                ),
            )
            self._audit_locked(
                "task.create",
                author_handle,
                item["id"],
                {
                    "module": item["module"],
                    "origin": origin,
                    "visibility": vis,
                    "points_base": item["points_base"],
                },
            )
            created.append(
                {
                    "id": item["id"],
                    "module": item["module"],
                    "file": item["file"],
                    "visibility": vis,
                    "points_base": item["points_base"],
                }
            )
        return created

    def create_tasks(
        self,
        *,
        desk: str,
        items: list[dict[str, Any]],
        actor: dict[str, Any],
        skip_lean_check: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Validate new tasks; either publish immediately (skip_lean_check) or enqueue check_statement job."""
        is_admin = "admin" in (actor.get("scopes") or ())
        with self._tx():
            prepared = self._validate_task_batch_locked(desk, items, is_admin=is_admin)
            if dry_run:
                return {"ok": True, "dry_run": True, "validated": len(prepared), "tasks": prepared}
            if any(item["metadata"].get("verification") for item in prepared):
                if skip_lean_check or self.current_dispatch_mode() != "v4":
                    raise StoreError("verification_policy_requires_ci", "proof flags require CI v4 statement verification")
            if skip_lean_check:
                created = self._insert_validated_tasks_locked(
                    desk, prepared, author_handle=actor["handle"], origin="dynamic", lean_checked_at=None
                )
                return {"status": "published", "tasks": created}

            job_id = "job_" + secrets.token_hex(12)
            now = int(time.time())
            ci_backend = self.current_dispatch_mode()
            payload = {
                "desk": desk,
                "allow_cross_desk": is_admin,
                "priority": DEFAULT_PRIORITY_QUEUE_LEVEL,
                "statements": [
                    {"id": p["id"], "statement": p["statement"], "imports": p["imports"],
                     **({"verification": p["metadata"]["verification"]} if p["metadata"].get("verification") else {})}
                    for p in prepared
                ],
            }
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, owner_actor_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id, "check_statement", desk, job_id, actor["actor_id"],
                    "statement", ci_backend, json.dumps(payload, ensure_ascii=False), "queued", "queued", now,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO pending_task_drafts(job_id, desk, actor_id, handle, tasks_json, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (job_id, desk, actor["actor_id"], actor["handle"], json.dumps(prepared, ensure_ascii=False), now),
            )
            return {"status": "checking", "job_id": job_id, "count": len(prepared), "ci_backend": ci_backend}

    def update_task_metadata(
        self,
        task_id: str,
        patch: dict[str, Any],
        *,
        actor_handle: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        forbidden = {"id", "module", "file", "statement", "statement_sha256"} & set(patch.keys())
        if forbidden:
            raise StoreError("immutable_fields", f"frozen fields cannot be edited: {sorted(forbidden)}")
        admin_only_fields = {"desk", "route_id", "program", "visibility", "points_base"} & set(patch.keys())
        if admin_only_fields and not is_admin:
            raise StoreError(
                "forbidden",
                f"moving tasks or changing framework/visibility ({sorted(admin_only_fields)}) requires admin scope",
                status=403,
            )
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            if row["origin"] == "seed" and not is_admin:
                raise StoreError("forbidden", "editing seed tasks requires admin scope", status=403)

            old_desk = row["desk"]
            old_desk_row = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (old_desk,)).fetchone()
            old_desk_vis = str(old_desk_row["visibility"]) if old_desk_row else "public"
            new_desk = old_desk
            new_desk_vis = old_desk_vis
            if "desk" in patch:
                cand_desk = str(patch["desk"]).strip()
                if cand_desk and cand_desk != old_desk:
                    drow = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (cand_desk,)).fetchone()
                    if not drow:
                        raise StoreError("unknown_desk", f"unknown target desk: {cand_desk!r}", status=404)
                    if drow["visibility"] == "deleted":
                        raise StoreError("desk_deleted", f"target desk {cand_desk!r} has been removed", status=409)
                    new_desk = cand_desk
                    new_desk_vis = str(drow["visibility"])

            meta = json.loads(row["metadata_json"] or "{}")
            if "proof_flags" in patch or "baseline_id" in patch:
                raise StoreError("immutable_verification_policy", "proof flags and baseline are frozen at publication")
            if new_desk != old_desk and (meta.get("verification") or verification.desk_settings(self.state_dir, new_desk)):
                raise StoreError("immutable_verification_policy", "a task with a frozen verification policy cannot change desks")
            route_id = row["route_id"]
            visibility = row["visibility"]
            points_base = int(row["points_base"] or 1)
            imports = json.loads(row["imports_json"] or "[]")
            deps = json.loads(row["depends_on_json"] or "[]")
            if new_desk != old_desk:
                if self.three_db_lifecycle is not None:
                    self._check_task_idle_locked(task_id)
                meta.setdefault("moved_from_desk", old_desk)
                meta["desk_overridden"] = True
            if "route_id" in patch:
                route_id = str(patch["route_id"]).strip() or "default"
                if row["origin"] == "seed":
                    meta["route_overridden"] = True
            if "visibility" in patch:
                vis = str(patch["visibility"]).strip().lower()
                if vis not in ("public", "reserve"):
                    raise StoreError("invalid_visibility", "visibility must be 'public' or 'reserve'")
                if self.three_db_lifecycle is not None and visibility != vis:
                    self._check_task_idle_locked(task_id)
                visibility = vis
            if "points_base" in patch:
                if row["status"] in ("proved", "refuted"):
                    raise StoreError(
                        "task_already_settled",
                        f"cannot change points_base on settled task {task_id!r} (status={row['status']})",
                        status=409,
                    )
                points_base = self._validate_task_points_base(patch["points_base"], is_admin=is_admin)
            if "plain_statement" in patch:
                meta["plain_statement"] = patch["plain_statement"]
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "brief" in patch:
                meta["brief"] = patch["brief"]
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "source" in patch:
                meta["source"] = str(patch["source"]).strip()
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "program" in patch:
                meta["program"] = str(patch["program"]).strip()
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "role" in patch:
                new_role = str(patch["role"]).strip().lower()
                if new_role not in ("lemma", "target", "conditional", "endpoint"):
                    raise StoreError("invalid_role", "role must be lemma, target, conditional, or endpoint")
                meta["role"] = new_role
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "challenge_only" in patch:
                new_challenge = patch["challenge_only"]
                if not isinstance(new_challenge, bool):
                    raise StoreError("invalid_challenge_only", "challenge_only must be a boolean")
                meta["challenge_only"] = new_challenge
                if row["origin"] == "seed":
                    meta["meta_overridden"] = True
            if "imports" in patch:
                new_imports = [str(m).strip() for m in patch["imports"] if str(m).strip()]
                if meta.get("verification") and new_imports != imports:
                    raise StoreError("immutable_verification_policy", "verification imports are frozen at publication")
                unverified = self._unverified_task_imports(
                    set(new_imports) - self._verification_baseline_modules(
                        (meta.get("verification") or {}).get("baseline_id", "")
                    )
                )
                for m in new_imports:
                    if m in unverified:
                        raise StoreError("unverified_import", f"import {m!r} is not verified")
                imports = new_imports
                if row["origin"] == "seed":
                    meta["imports_overridden"] = True
            if "depends_on" in patch or new_desk != old_desk:
                new_deps = [str(d).strip() for d in (patch["depends_on"] if "depends_on" in patch else deps) if str(d).strip()]
                self._check_desk_dag_locked(new_desk, {task_id: set(new_deps)}, allow_cross_desk=(new_desk != old_desk or is_admin))
                deps = new_deps
                if "depends_on" in patch and row["origin"] == "seed":
                    meta["deps_overridden"] = True
            now = int(time.time())
            reset_opened = (
                row["status"] == "open"
                and visibility == "public"
                and (
                    row["visibility"] == "reserve"
                    or (old_desk_vis == "reserve" and new_desk_vis == "public")
                )
            )
            new_opened_at = now if reset_opened else row["opened_at"]
            self._conn.execute(
                """
                UPDATE tasks
                SET desk=?, route_id=?, visibility=?, points_base=?, opened_at=?, imports_json=?, depends_on_json=?, metadata_json=?, updated_at=?
                WHERE id=?
                """,
                (new_desk, route_id, visibility, points_base, new_opened_at, json.dumps(imports), json.dumps(deps), json.dumps(meta, ensure_ascii=False), now, task_id),
            )
            if reset_opened:
                self._sync_task_opening_locked(new_desk, task_id, new_opened_at)
            action = "task.move" if new_desk != old_desk else "task.update"
            detail = dict(patch)
            if reset_opened:
                detail["opened_at_reset"] = True
            if new_desk != old_desk:
                if self._has_hard_flag_tables_locked():
                    self._conn.execute("UPDATE task_hard_flags SET desk = ? WHERE task_id = ?", (new_desk, task_id))
                if self._has_agent_exchange_tables_locked():
                    self._conn.execute(
                        "UPDATE agent_exchange_entries SET desk = ? WHERE task_id = ?", (new_desk, task_id)
                    )
                detail["old_desk"] = old_desk
                detail["new_desk"] = new_desk
            self._audit_locked(action, actor_handle, task_id, detail)
        out = self.get_task(task_id, can_view_reserve=True)
        out["_old_desk"] = old_desk
        return out

    def _check_task_idle_locked(self, task_id: str) -> None:
        """Never rebind a receipt or move the destination of an in-flight callback."""
        queued = self._conn.execute("""
            SELECT 1 FROM submissions WHERE task_id=? AND state IN ('queued','running')
            UNION ALL SELECT 1 FROM jobs WHERE kind='assembly' AND state IN ('queued','running')
                AND json_extract(payload_json,'$.parent_id')=?
            UNION ALL SELECT 1 FROM goldbach_leases l JOIN tasks t ON t.desk=l.desk AND t.id=l.gap
                WHERE t.id=? AND l.submitted_at IS NOT NULL AND l.finished_at IS NULL
                    AND l.released_at IS NULL AND l.task_rev=t.task_rev
            LIMIT 1""", (task_id,task_id,task_id)).fetchone()
        if queued:
            raise StoreError("task_in_flight", "finish or cancel in-flight submissions first", status=409)

    def _check_no_desk_dependents_locked(self, desk: str, task_id: str) -> None:
        for r in self._conn.execute("SELECT id, desk, depends_on_json FROM tasks WHERE id != ?", (task_id,)).fetchall():
            if task_id in json.loads(r["depends_on_json"] or "[]"):
                raise StoreError(
                    "task_has_dependents",
                    f"task {r['id']!r} in desk {r['desk']!r} depends on {task_id!r}; update its depends_on first",
                    status=409,
                )

    def move_task(
        self,
        task_id: str,
        *,
        target_desk: str | None = None,
        route_id: str | None = None,
        program: str | None = None,
        visibility: str | None = None,
        depends_on: list[str] | None = None,
        points_base: int | None = None,
        actor_handle: str = "admin",
        reason: str = "",
    ) -> dict[str, Any]:
        """Admin-only: move a task across desks, routes/programs, or between public and reserve pool."""
        patch: dict[str, Any] = {}
        if target_desk is not None and str(target_desk).strip():
            patch["desk"] = str(target_desk).strip()
        if route_id is not None:
            patch["route_id"] = str(route_id).strip() or "default"
        if program is not None:
            patch["program"] = str(program).strip()
        if visibility is not None and str(visibility).strip():
            patch["visibility"] = str(visibility).strip().lower()
        if depends_on is not None:
            patch["depends_on"] = depends_on
        if points_base is not None:
            patch["points_base"] = points_base
        if not patch:
            raise StoreError("empty_move", "move requires at least one of desk, route_id, program, visibility, depends_on, points_base")
        out = self.update_task_metadata(task_id, patch, actor_handle=actor_handle, is_admin=True)
        if reason:
            with self._tx():
                self._audit_locked("task.move.note", actor_handle, task_id, {"reason": reason})
        return out

    def set_task_visibility(
        self,
        task_ids: list[str],
        visibility: str,
        *,
        actor_handle: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Admin-only: toggle one or more tasks between public frontend and reserve pool."""
        vis = str(visibility or "").strip().lower()
        if vis not in ("public", "reserve"):
            raise StoreError("invalid_visibility", "visibility must be 'public' or 'reserve'")
        clean_ids = [str(t).strip() for t in task_ids if str(t).strip()]
        if not clean_ids or len(clean_ids) > 200:
            raise StoreError("invalid_batch", "task_ids must contain 1..200 task ids")
        now = int(time.time())
        updated: list[dict[str, str]] = []
        with self._tx():
            for tid in clean_ids:
                row = self._conn.execute(
                    "SELECT id, desk, visibility, status FROM tasks WHERE id = ?", (tid,)
                ).fetchone()
                if not row:
                    raise StoreError("task_not_found", f"task {tid!r} not found", status=404)
                if self.three_db_lifecycle is not None and row["visibility"] != vis:
                    self._check_task_idle_locked(tid)
                reset_opened = (
                    row["visibility"] == "reserve"
                    and vis == "public"
                    and row["status"] == "open"
                )
                if reset_opened:
                    self._conn.execute(
                        "UPDATE tasks SET visibility = ?, opened_at = ?, updated_at = ? WHERE id = ?",
                        (vis, now, now, tid),
                    )
                    self._sync_task_opening_locked(row["desk"], tid, now)
                else:
                    self._conn.execute(
                        "UPDATE tasks SET visibility = ?, updated_at = ? WHERE id = ?",
                        (vis, now, tid),
                    )
                audit_detail: dict[str, Any] = {
                    "old_visibility": row["visibility"],
                    "visibility": vis,
                    "desk": row["desk"],
                    "reason": reason,
                }
                if reset_opened:
                    audit_detail["opened_at_reset"] = True
                self._audit_locked(
                    "task.visibility",
                    actor_handle,
                    tid,
                    audit_detail,
                )
                updated.append({"id": tid, "desk": row["desk"], "visibility": vis})
        return {"visibility": vis, "count": len(updated), "tasks": updated}

    def set_task_closed(
        self,
        task_id: str,
        *,
        closed: bool,
        reason: str,
        actor_handle: str,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT status, origin FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            if row["origin"] == "seed" and not is_admin:
                raise StoreError("forbidden", "closing or reopening seed tasks requires admin scope", status=403)
            if row["status"] in ("proved", "refuted"):
                raise StoreError("task_resolved", f"cannot change status of resolved task ({row['status']})", status=409)
            new_status = "closed" if closed else "open"
            if self.three_db_lifecycle is not None and row["status"] != new_status:
                self._check_task_idle_locked(task_id)
            self._conn.execute(
                "UPDATE tasks SET status=?, closed_reason=?, updated_at=? WHERE id=?",
                (new_status, reason if closed else "", int(time.time()), task_id),
            )
            self._audit_locked("task.close" if closed else "task.reopen", actor_handle, task_id, {"reason": reason})
        return self.get_task(task_id, can_view_reserve=True)

    def delete_task(
        self,
        task_id: str,
        *,
        actor_handle: str,
        is_admin: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Delete an unresolved dynamic task (member or admin), archiving a full snapshot to audit_log."""
        with self._tx():
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
            if row["origin"] == "seed":
                raise StoreError(
                    "seed_cannot_delete",
                    "seed tasks belong to the static catalogue; admins may close or move them to reserve instead",
                    status=409,
                )
            if row["status"] in ("proved", "refuted"):
                raise StoreError("task_resolved", f"cannot delete resolved task ({row['status']})", status=409)
            if self.three_db_lifecycle is not None:
                self._check_task_idle_locked(task_id)
            self._check_no_desk_dependents_locked(row["desk"], task_id)
            child = self._conn.execute("SELECT id FROM tasks WHERE parent_id = ? LIMIT 1", (task_id,)).fetchone()
            if child:
                raise StoreError("task_has_children", f"task has child task {child['id']!r}", status=409)
            red = self._conn.execute("SELECT id FROM reductions WHERE parent_id = ? LIMIT 1", (task_id,)).fetchone()
            if red:
                raise StoreError("task_has_reductions", f"task has reduction {red['id']!r}", status=409)
            prem = self._conn.execute("SELECT reduction_id FROM reduction_premises WHERE child_task_id = ? LIMIT 1", (task_id,)).fetchone()
            if prem:
                raise StoreError("task_is_premise", f"task is a premise of reduction {prem['reduction_id']!r}", status=409)

            active_sub = self._conn.execute(
                "SELECT id, state FROM submissions WHERE task_id = ? AND state IN ('queued', 'running', 'accepted') LIMIT 1",
                (task_id,),
            ).fetchone()
            if active_sub:
                raise StoreError(
                    "task_has_active_submissions",
                    f"task has {active_sub['state']} submission {active_sub['id']!r}",
                    status=409,
                )

            # Remove only terminal non-accepted historical submissions so FK constraint stays clean
            old_subs = [r["id"] for r in self._conn.execute("SELECT id FROM submissions WHERE task_id = ?", (task_id,)).fetchall()]
            if old_subs:
                ph = ",".join("?" for _ in old_subs)
                self._conn.execute(f"DELETE FROM jobs WHERE target_id IN ({ph})", tuple(old_subs))
                self._conn.execute("DELETE FROM submissions WHERE task_id = ?", (task_id,))

            snapshot = {
                "desk": row["desk"],
                "route_id": row["route_id"],
                "module": row["module"],
                "statement": row["statement"],
                "author_handle": row["author_handle"],
                "visibility": row["visibility"],
                "reason": reason,
                "deleted_by_admin": is_admin,
            }
            self._audit_locked("task.delete", actor_handle, task_id, snapshot)
            self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            return {"deleted": True, "id": task_id, "desk": row["desk"]}

    # ------------------------------------------------------------------
    # One-Step Submissions (Zero Two-Phase Ticket / Zero Ping-Pong)
    # ------------------------------------------------------------------

    def prepare_task_target(self, task_id: str, kind: str = "prove", *, can_view_reserve: bool = False,
                            can_view_deleted: bool = False) -> dict[str, Any]:
        if kind not in ("prove", "refute", "cut"):
            raise StoreError("invalid_kind", "kind must be prove, refute, or cut")
        task = self.get_task(task_id, can_view_reserve=can_view_reserve, can_view_deleted=can_view_deleted)
        if task["status"] != "open":
            raise StoreError("task_not_open", f"task {task_id!r} is {task['status']}", status=409)
        imports = task["imports"] if "without-mathlib" in task.get("proof_flags", ()) else ["Mathlib"]
        header = "".join(f"import {module}\n" for module in imports)
        if header:
            header += "\n"
        if kind == "prove":
            target_module = task["module"]
            target_file = task["file"]
            template = (
                f"{header}"
                f"theorem {target_module} : ({task['statement']}) := by\n"
                f"  sorry\n"
            )
        elif kind == "refute":
            target_module, target_file = policy.refute_module_for(task["desk"], task["id"])
            template = (
                f"{header}"
                f"theorem {target_module} : ¬ ({task['statement']}) := by\n"
                f"  sorry\n"
            )
        else:
            if task["depth"] >= policy.MAX_CUT_DEPTH:
                raise StoreError("cut_depth_limit", f"task depth {task['depth']} reached max {policy.MAX_CUT_DEPTH}", status=409)
            live_cuts = sum(1 for r in task["reductions"] if r["state"] == "live")
            if live_cuts >= policy.MAX_LIVE_CUTS_PER_PARENT:
                raise StoreError("cut_limit_reached", f"task already has {live_cuts} live cuts", status=409)
            nonce = secrets.token_hex(12)
            target_module, target_file = policy.cut_module_for(task["desk"], task["id"], nonce)
            template = (
                f"{header}"
                f"-- child 1 zh: 第一个子引理中文说明\n"
                f"-- child 1 en: First sub-lemma description\n"
                f"-- child 2 zh: 第二个子引理中文说明\n"
                f"-- child 2 en: Second sub-lemma description\n"
                f"theorem cut_reduction (h1 : True) (h2 : True) : ({task['statement']}) := by\n"
                f"  sorry\n"
            )
        return {
            "task": task,
            "hard_flag": task.get("hard_flag"),
            "kind": kind,
            "target_module": target_module,
            "target_file": target_file,
            "statement": task["statement"],
            "statement_sha256": task["statement_sha256"],
            "template": template,
        }

    @staticmethod
    def _is_compile_error_rejection(diagnostic: str, result_json: str | None) -> bool:
        """Return True only for user-attributable Lean compile_error rejections (never infra/timeout/OOM)."""
        if str(diagnostic or "").lstrip().startswith("[compile_error]"):
            return True
        if result_json:
            try:
                parsed = json.loads(result_json)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict) and str(parsed.get("error_code") or "").strip() == "compile_error":
                return True
        return False

    def _check_task_compile_error_cooldown_locked(
        self,
        *,
        actor: dict[str, Any],
        task_id: str,
        now: int,
    ) -> None:
        """Reject runaway same-task compile_error retry loops with a scoped HTTP 429 soft cooldown."""
        scopes = set(actor.get("scopes") or ())
        if scopes & COMPILE_ERROR_COOLDOWN_EXEMPT_SCOPES:
            return
        actor_id = actor.get("actor_id")
        if not actor_id:
            return
        cutoff = now - COMPILE_ERROR_COOLDOWN_WINDOW_SECONDS
        rows = self._conn.execute(
            """
            SELECT s.state, s.diagnostic, COALESCE(s.finished_at, s.created_at) AS ts, j.result_json
            FROM submissions s
            LEFT JOIN jobs j ON j.target_id = s.id AND j.kind = 'verify'
            WHERE s.actor_id = ? AND s.task_id = ?
              AND COALESCE(s.finished_at, s.created_at) >= ?
              AND s.state IN ('accepted', 'rejected')
            ORDER BY COALESCE(s.finished_at, s.created_at) DESC, s.id DESC
            LIMIT 32
            """,
            (actor_id, task_id, cutoff),
        ).fetchall()

        streak = 0
        latest_ce_ts = 0
        for r in rows:
            if r["state"] == "accepted":
                break
            if self._is_compile_error_rejection(r["diagnostic"], r["result_json"]):
                streak += 1
                ts = int(r["ts"] or 0)
                if ts > latest_ce_ts:
                    latest_ce_ts = ts

        cooldown_s = 0
        for min_streak, tier_cooldown in COMPILE_ERROR_COOLDOWN_TIERS:
            if streak >= min_streak:
                cooldown_s = tier_cooldown
                break
        if cooldown_s <= 0 or latest_ce_ts <= 0:
            return

        retry_at = latest_ce_ts + cooldown_s
        retry_after = retry_at - now
        if retry_after > 0:
            raise StoreError(
                "task_compile_error_cooldown",
                f"Too many consecutive compile_error submissions ({streak} in 1h) on task {task_id!r}. "
                f"Please compile and verify locally with `lake env lean` (0 errors) before resubmitting; "
                f"retry in {retry_after}s. / 该题1小时内连续 compile_error 已达 {streak} 次，"
                f"请先在本地运行 `lake env lean` 编译通过无报错后再提交（{retry_after} 秒后可重试）。",
                status=429,
                details={
                    "task_id": task_id,
                    "consecutive_compile_errors": streak,
                    "cooldown_seconds": cooldown_s,
                    "retry_after_seconds": retry_after,
                    "retry_at": retry_at,
                },
            )

    def create_submission(
        self,
        *,
        task_id: str,
        kind: str,
        files: dict[str, bytes | Path],
        actor: dict[str, Any],
        model: str = "",
        harness: str = "",
        harness_version: str = "",
        reasoning_effort: str | None = None,
        token_usage: int | None = None,
        task_time_ms: int | None = None,
        target_module: str | None = None,
        target_file: str | None = None,
        desk_submission_id: str = "",
        compile_profile: str = "",
        priority: int = 0,
        verification_owner: tuple[Any, int] | None = None,
        verification_purchases: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        if kind not in ("prove", "refute", "cut"):
            raise StoreError("invalid_kind", "kind must be prove, refute, or cut")
        try:
            norm_compile_profile = policy.normalize_compile_profile(compile_profile)
        except ValueError as exc:
            raise StoreError("invalid_compile_profile", str(exc), status=422)
        try:
            telemetry = submission_telemetry(reasoning_effort=reasoning_effort, token_usage=token_usage,
                                             task_time_ms=task_time_ms)
        except ValueError as exc:
            raise StoreError(str(exc), str(exc)) from exc
        eff_priority = max(0, min(MAX_SUBMISSION_PRIORITY, int(priority or 0)))
        limits = policy.bundle_limits_for_scopes(actor.get("scopes"))

        sub_id = "sub_" + secrets.token_hex(16)
        job_id = "job_" + secrets.token_hex(12)
        now = int(time.time())
        ci_backend = self.current_dispatch_mode()
        paid_fields = {}
        costs = {}
        if verification_purchases:
            from ..desk.wallet import VERIFICATION_EXTENSION_COST, VERIFICATION_EXTENSION_SECONDS, VERIFICATION_PRIORITY_COST

            paid_priority = "verification_priority" in verification_purchases
            feature = "verification_priority" if paid_priority else "verification_extension"
            wallet_desk, owner_uid = verification_owner or (None, None)
            if (self.three_db_lifecycle is None or ci_backend != "v4" or not desk_submission_id
                    or kind not in ("prove", "refute") or wallet_desk is None
                    or type(owner_uid) is not int or owner_uid <= 0):
                raise StoreError(f"{feature}_unavailable", "paid verification requires a shared core and a Desk receipt", status=503)
            if "verification_extension" in verification_purchases:
                paid_fields["verification_extension_seconds"] = VERIFICATION_EXTENSION_SECONDS
                costs["verification_extension"] = VERIFICATION_EXTENSION_COST
            if paid_priority:
                paid_fields["verification_priority"] = True
                costs["verification_priority"] = VERIFICATION_PRIORITY_COST
        if kind == "cut":
            raise StoreError(
                "cut_disabled",
                "user cut submissions are disabled on CI v4; reductions are authored directly in the problem bank",
                status=403,
            )
        bundle_root = self.submissions_dir / sub_id
        written_files: list[Path] = []

        try:
            # Phase 1: short read under self._lock to validate task metadata.
            with self._lock:
                row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if not row:
                    raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
                if row["status"] != "open":
                    raise StoreError("task_not_open", f"task {task_id!r} is already {row['status']}", status=409)

                self._check_task_compile_error_cooldown_locked(actor=actor, task_id=task_id, now=now)

                desk = row["desk"]
                active_asm_parents = {
                    pid for _jid, _dk, pid in self._active_assembly_jobs_locked(desk) if pid
                }
                if active_asm_parents:
                    native_locked = self._native_assembly_locked_tasks_locked(desk, active_asm_parents)
                    if task_id in native_locked:
                        asm_parent = native_locked[task_id]
                        msg = (
                            f"task {task_id!r} is currently being auto-assembled; new submissions are locked until assembly finishes"
                            if asm_parent == task_id
                            else f"task {task_id!r} is locked while ancestor {asm_parent!r} is being auto-assembled"
                        )
                        raise StoreError(
                            "task_assembling",
                            msg,
                            status=409,
                            details={"assembling_parent": asm_parent},
                        )
                task_imports = json.loads(row["imports_json"] or "[]")
                verify_policy = (json.loads(row["metadata_json"] or "{}").get("verification") or {})
                if verify_policy and (ci_backend != "v4" or kind == "cut"):
                    raise StoreError("verification_policy_requires_ci", "proof policy requires a CI v4 proof or refutation")
                baseline_modules = self._verification_baseline_modules(verify_policy.get("baseline_id", ""))
                task_statement = row["statement"]
                task_statement_sha256 = row["statement_sha256"]
                task_rev = row["task_rev"] if self.three_db_lifecycle is not None else None
                if kind == "prove":
                    module = row["module"]
                    entry_file = row["file"]
                elif kind == "refute":
                    if target_module and target_file and policy.PROOF_MODULE_RE.fullmatch(target_module):
                        module, entry_file = target_module, target_file
                    else:
                        module, entry_file = policy.refute_module_for(desk, task_id)
                else:
                    if row["depth"] >= policy.MAX_CUT_DEPTH:
                        raise StoreError("cut_depth_limit", "cut depth limit reached", status=409)
                    live_cnt = self._conn.execute(
                        "SELECT COUNT(*) FROM reductions WHERE parent_id = ? AND state = 'live'", (task_id,)
                    ).fetchone()[0]
                    if live_cnt >= policy.MAX_LIVE_CUTS_PER_PARENT:
                        raise StoreError("cut_limit_reached", "max live cuts reached for this task", status=409)
                    if target_module and target_file and re.fullmatch(r"Conjectures\.Cuts\.Cut[0-9a-f]{24}", target_module):
                        module, entry_file = target_module, target_file
                    else:
                        # Always server-minted Cut module bound exclusively to this submission_id
                        module, entry_file = policy.cut_module_for(desk, task_id, sub_id)

            # Phase 2: audit source files and precompiled artifacts separately, outside the DB lock.
            source_files: dict[str, bytes | Path] = {}
            attachment_files: dict[str, bytes | Path] = {}
            file_sizes: dict[str, int] = {}
            for raw_path, value in files.items():
                try:
                    relpath = policy.normalize_bundle_path(raw_path)
                except ValueError as exc:
                    raise StoreError("invalid_path", str(exc), status=422) from exc
                if relpath in file_sizes:
                    raise StoreError("duplicate_path", f"duplicate submission path {relpath!r}")
                is_source = relpath.endswith(".lean")
                is_attachment = policy.is_precompiled_path(relpath)
                if not is_source and not is_attachment:
                    raise StoreError("invalid_attachment", f"unsupported bundle file type for {relpath!r}")
                if is_attachment and not limits.allow_precompiled:
                    raise StoreError("precompiled_forbidden", "precompiled attachments require admin permission", status=403)
                if isinstance(value, Path):
                    if not value.is_file():
                        raise StoreError("invalid_files", f"submission file {relpath!r} is unavailable")
                    size = value.stat().st_size
                    if is_source:
                        source_files[relpath] = value
                elif isinstance(value, (bytes, bytearray)):
                    raw = bytes(value)
                    size = len(raw)
                    if is_source:
                        source_files[relpath] = raw
                    else:
                        attachment_files[relpath] = raw
                else:
                    raise StoreError("invalid_files", f"submission file {relpath!r} must be bytes or a Path")
                if is_attachment and isinstance(value, Path):
                    attachment_files[relpath] = value
                if limits.max_file_bytes is not None and size > limits.max_file_bytes:
                    raise StoreError("file_too_large", f"{relpath} exceeds {limits.max_file_bytes} bytes", status=413)
                file_sizes[relpath] = size

            if not source_files:
                raise StoreError("invalid_files", "submission must contain at least one Lean source file")
            if attachment_files:
                source_paths = set(source_files)
                required_oleans = {source[:-len(".lean")] + ".olean" for source in source_paths}
                if not required_oleans.issubset(attachment_files):
                    raise StoreError("invalid_precompiled", "precompiled submissions require one matching .olean per Lean source")
                segmented: dict[str, set[str]] = {}
                for relpath in attachment_files:
                    if relpath.endswith(".olean.server"):
                        base, part = relpath[:-len(".server")], "server"
                    elif relpath.endswith(".olean.private"):
                        base, part = relpath[:-len(".private")], "private"
                    else:
                        base, part = relpath, "olean"
                    source = base[:-len(".olean")] + ".lean"
                    if source not in source_paths:
                        raise StoreError("invalid_precompiled", f"precompiled artifact {relpath!r} has no matching Lean source")
                    segmented.setdefault(base, set()).add(part)
                expected_artifacts = set(required_oleans)
                for base, parts in segmented.items():
                    if parts & {"server", "private"}:
                        if not {"server", "private"}.issubset(parts):
                            raise StoreError("invalid_precompiled", f"segmented artifact {base!r} requires both .server and .private files")
                        expected_artifacts.update({base + ".server", base + ".private"})
                if set(attachment_files) != expected_artifacts:
                    raise StoreError("invalid_precompiled", "precompiled artifacts do not exactly match the submitted Lean sources")

            if len(source_files) == 1 and entry_file not in source_files and not attachment_files:
                source_files = {entry_file: next(iter(source_files.values()))}
            norm_files: dict[str, bytes | Path] = {**source_files, **attachment_files}
            if limits.max_files is not None and len(norm_files) > limits.max_files:
                raise StoreError("too_many_files", f"file count exceeds {limits.max_files}", status=413)
            bundle_total_bytes = sum(file_sizes.values())
            if bundle_total_bytes > limits.max_source_bytes:
                raise StoreError("bundle_too_large", f"bundle exceeds {limits.max_source_bytes} bytes", status=413)

            guard = policy.static_guard_files(
                source_files,
                entry_file=entry_file,
                kind=kind,
                task_imports=task_imports,
                verified_modules=(self._baseline_verified_imports.keys() | baseline_modules
                                  if baseline_modules else self._baseline_verified_imports),
                resolve_verified=self._verified_modules,
                limits=limits,
            )
            if not guard["ok"]:
                raise StoreError("static_guard_failed", "; ".join(guard["errors"]), status=422, details=guard["errors"])
            if ci_v4.submission_tar_size(norm_files) > limits.max_decompressed_bytes:
                raise StoreError(
                    "decompressed_payload_too_large",
                    f"CI tar exceeds {limits.max_decompressed_bytes} bytes before compression",
                    status=413,
                )
            try:
                ci_v4.submission_tar_gz_size(
                    norm_files, max_bytes=limits.max_bundle_archive_bytes,
                )
            except ci_v4.SubmissionArchiveTooLarge as exc:
                raise StoreError(
                    "compressed_payload_too_large",
                    f"compressed CI bundle exceeds {limits.max_bundle_archive_bytes} bytes",
                    status=413,
                ) from exc

            # Validate every destination path strictly under bundle_root before writing
            file_records: list[dict[str, Any]] = []
            hasher = policy.hashlib.sha256()
            staged_writes: list[tuple[Path, bytes | Path]] = []
            for relpath in sorted(norm_files.keys()):
                raw = norm_files[relpath]
                try:
                    dest = policy.safe_join(bundle_root, relpath)
                except ValueError as exc:
                    raise StoreError("invalid_path", str(exc), status=422)
                staged_writes.append((dest, raw))
                if isinstance(raw, Path):
                    fhasher = policy.hashlib.sha256()
                    with raw.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            fhasher.update(chunk)
                    fsha = fhasher.hexdigest()
                    size = raw.stat().st_size
                else:
                    fsha = policy.sha256_bytes(raw)
                    size = len(raw)
                hasher.update(f"{relpath}\0{fsha}\n".encode("utf-8"))
                file_records.append({"path": relpath, "bytes": size, "sha256": fsha})
            bundle_sha = hasher.hexdigest()

            # Write submission bundle blobs cleanly (removed in except if DB commit fails)
            for dest, raw in staged_writes:
                if isinstance(raw, Path):
                    atomic_copy_path(dest, raw)
                else:
                    atomic_write_bytes(dest, raw)
                written_files.append(dest)

            # Phase 3: short atomic write transaction re-verifying invariants before commit.
            with self._tx():
                row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if not row:
                    raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
                if row["status"] != "open":
                    raise StoreError("task_not_open", f"task {task_id!r} is already {row['status']}", status=409)
                if row["desk"] != desk or row["statement_sha256"] != task_statement_sha256:
                    raise StoreError("task_changed", f"task {task_id!r} changed during submission", status=409)
                if (json.loads(row["metadata_json"] or "{}").get("verification") or {}) != verify_policy:
                    raise StoreError("task_changed", f"task {task_id!r} verification policy changed during submission", status=409)
                active_asm_parents = {
                    pid for _jid, _dk, pid in self._active_assembly_jobs_locked(desk) if pid
                }
                if active_asm_parents:
                    native_locked = self._native_assembly_locked_tasks_locked(desk, active_asm_parents)
                    if task_id in native_locked:
                        asm_parent = native_locked[task_id]
                        msg = (
                            f"task {task_id!r} is currently being auto-assembled; new submissions are locked until assembly finishes"
                            if asm_parent == task_id
                            else f"task {task_id!r} is locked while ancestor {asm_parent!r} is being auto-assembled"
                        )
                        raise StoreError(
                            "task_assembling",
                            msg,
                            status=409,
                            details={"assembling_parent": asm_parent},
                        )
                if kind == "cut":
                    if row["depth"] >= policy.MAX_CUT_DEPTH:
                        raise StoreError("cut_depth_limit", "cut depth limit reached", status=409)
                    live_cnt = self._conn.execute(
                        "SELECT COUNT(*) FROM reductions WHERE parent_id = ? AND state = 'live'", (task_id,)
                    ).fetchone()[0]
                    if live_cnt >= policy.MAX_LIVE_CUTS_PER_PARENT:
                        raise StoreError("cut_limit_reached", "max live cuts reached for this task", status=409)

                if self.three_db_lifecycle is not None:
                    from .three_db import bind_submission
                    if costs and wallet_desk.slug != desk:
                        raise StoreError("invalid_receipt", "upload does not match the wallet desk", status=409)
                    bind_submission(self._conn, row, task_rev, desk_submission_id, actor["handle"],
                                    kind, module, file_records, now,
                                    github_uid=owner_uid if costs else None)
                if costs:
                    from ..desk.wallet import points_ready, points_wallet, record_redemption

                    if not points_ready(self._conn):
                        raise StoreError(f"{feature}_unavailable", "points wallet schema is not ready", status=503)
                    total = sum(costs.values())
                    if points_wallet(self._conn, wallet_desk, owner_uid, now)["available_points"] < total:
                        raise StoreError("insufficient_points", f"requested verification options cost {total} points", status=409)
                    for redemption, cost in costs.items():
                        record_redemption(self._conn, wallet_desk, owner_uid, redemption, job_id, cost, now)
                old_active = self._conn.execute(
                    "SELECT id FROM submissions WHERE actor_id=? AND task_id=? AND kind=? AND state IN ('queued', 'running')",
                    (actor["actor_id"], task_id, kind),
                ).fetchall()
                superseded_ids: list[str] = []
                superseded_job_ids: list[str] = []
                cancelled_v4_job_ids: list[str] = []
                for old in old_active:
                    old_jobs = self._conn.execute(
                        """
                        SELECT id, ci_backend, state, ci_v4_dispatched_at FROM jobs
                        WHERE target_id=? AND state IN ('queued', 'running')
                        """,
                        (old["id"],),
                    ).fetchall()
                    for oj in old_jobs:
                        superseded_job_ids.append(oj["id"])
                        if oj["ci_backend"] == "v4" and (
                            oj["ci_v4_dispatched_at"] is not None or oj["state"] == "running"
                        ):
                            cancelled_v4_job_ids.append(oj["id"])
                    self._conn.execute(
                        "UPDATE submissions SET state='superseded', finished_at=?, diagnostic='superseded by newer submission' WHERE id=?",
                        (now, old["id"]),
                    )
                    self._conn.execute(
                        """
                        UPDATE jobs
                        SET state='cancelled', stage='superseded', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                        WHERE target_id=? AND state IN ('queued', 'running')
                        """,
                        (now, old["id"]),
                    )
                    superseded_ids.append(old["id"])

                self._conn.execute(
                    """
                    INSERT INTO submissions(
                        id, desk, task_id, kind, module, entry_file, actor_id, handle,
                        model, harness, harness_version, bundle_sha256, file_count, total_bytes,
                        files_json, uses_grh, priority, state, created_at,
                        reasoning_effort, token_usage, task_time_ms
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        sub_id, desk, task_id, kind, module, entry_file, actor["actor_id"], actor["handle"],
                        model.strip(), harness.strip(), harness_version.strip(), bundle_sha,
                        len(file_records), bundle_total_bytes, json.dumps(file_records),
                        1 if guard["uses_grh"] else 0, eff_priority, "queued", now,
                        telemetry["reasoning_effort"], telemetry["token_usage"], telemetry["task_time_ms"],
                    ),
                )
                capability = "grh" if guard["uses_grh"] else "standard"
                job_payload = {
                    "submission_id": sub_id,
                    "desk": desk,
                    "task_id": task_id,
                    "kind": kind,
                    "module": module,
                    "entry_file": entry_file,
                    "statement": task_statement,
                    "statement_sha256": task_statement_sha256,
                    "imports": task_imports,
                    "files": file_records,
                    "uses_grh": guard["uses_grh"],
                    "priority": eff_priority,
                    "bundle_profile": limits.profile,
                    "precompiled": bool(attachment_files),
                    **({"verification": verify_policy} if verify_policy else {}),
                    **({"desk_submission_id": desk_submission_id} if desk_submission_id else {}),
                    **({"task_rev": task_rev} if task_rev is not None else {}),
                    **({"compile_profile": norm_compile_profile} if norm_compile_profile else {}),
                    **paid_fields,
                    **({"_paid_post_attempts": 0} if costs else {}),
                }
                self._conn.execute(
                    """
                    INSERT INTO jobs(
                        id, kind, desk, target_id, owner_actor_id, capability, ci_backend,
                        payload_json, state, stage, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        job_id, "verify", desk, sub_id, actor["actor_id"],
                        capability, ci_backend, json.dumps(job_payload, ensure_ascii=False), "queued", "queued", now,
                    ),
                )
                return {
                    "submission_id": sub_id,
                    "job_id": job_id,
                    "task_id": task_id,
                    "desk": desk,
                    "kind": kind,
                    "module": module,
                    "entry_file": entry_file,
                    "file_count": len(file_records),
                    "total_bytes": bundle_total_bytes,
                    "bundle_sha256": bundle_sha,
                    "capability": capability,
                    "ci_backend": ci_backend,
                    "priority": eff_priority,
                    "queue": "priority" if eff_priority > 0 or paid_fields.get("verification_priority") else "normal",
                    "state": "queued",
                    "superseded": superseded_ids,
                    **paid_fields,
                    **({"_superseded_job_ids": superseded_job_ids} if superseded_job_ids else {}),
                    **({"_cancelled_v4_job_ids": cancelled_v4_job_ids} if cancelled_v4_job_ids else {}),
                }
        except BaseException:
            # A post-commit activity sync may fail. A committed job still owns its bundle.
            with self._lock:
                if self._conn.execute("SELECT 1 FROM submissions WHERE id=?", (sub_id,)).fetchone():
                    raise
            for p in written_files:
                p.unlink(missing_ok=True)
            try:
                if bundle_root.is_dir():
                    bundle_root.rmdir()
            except OSError:
                pass
            raise

    def task_exists(self, task_id: str) -> bool:
        if not task_id:
            return False
        with self._lock:
            return self._conn.execute("SELECT 1 FROM tasks WHERE id = ? LIMIT 1", (task_id,)).fetchone() is not None

    def has_desk_submission(self, desk_submission_id: str) -> bool:
        """Return True if a control-plane job already exists for this Desk submission head."""
        if not desk_submission_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM jobs WHERE json_extract(payload_json, '$.desk_submission_id') = ? LIMIT 1",
                (desk_submission_id,),
            ).fetchone()
            return row is not None

    def has_verification_redemption(self, desk: str, job_id: str, kind: str) -> bool:
        from ..desk.wallet import VERIFICATION_EXTENSION_COST, VERIFICATION_PRIORITY_COST

        # Existing extension purchases remain valid at their original price.
        costs = {"verification_extension": (10, VERIFICATION_EXTENSION_COST),
                 "verification_priority": (VERIFICATION_PRIORITY_COST, VERIFICATION_PRIORITY_COST)}
        with self._lock:
            return self._conn.execute("""
                SELECT 1 FROM main.point_redemptions
                WHERE desk=? AND kind=? AND target=? AND cost IN (?, ?)
            """, (desk, kind, job_id, *costs[kind])).fetchone() is not None

    def paid_verification_job(self, desk: str, receipt: str, github_uid: int,
                              purchases: frozenset[str]) -> dict[str, Any] | None:
        from ..desk.wallet import VERIFICATION_EXTENSION_COST, VERIFICATION_EXTENSION_SECONDS, VERIFICATION_PRIORITY_COST, points_ready

        with self._lock:
            if not points_ready(self._conn):
                feature = "verification_priority" if "verification_priority" in purchases else "verification_extension"
                raise StoreError(f"{feature}_unavailable", "points wallet schema is not ready", status=503)
            rows = self._conn.execute("""
                SELECT j.id, j.payload_json, r.kind
                FROM jobs j JOIN main.point_redemptions r ON r.desk=j.desk AND r.target=j.id
                WHERE j.kind='verify' AND j.ci_backend='v4' AND j.desk=?
                  AND json_extract(j.payload_json, '$.desk_submission_id')=? AND r.github_uid=?
                  AND ((r.kind='verification_extension' AND r.cost IN (10, ?))
                       OR (r.kind='verification_priority' AND r.cost=?))
            """, (desk, receipt, github_uid, VERIFICATION_EXTENSION_COST, VERIFICATION_PRIORITY_COST)).fetchall()
        if not rows or not purchases.issubset({r["kind"] for r in rows if r["id"] == rows[0]["id"]}):
            return None
        kinds = {r["kind"] for r in rows if r["id"] == rows[0]["id"]}
        priority = int(json.loads(rows[0]["payload_json"]).get("priority") or 0)
        paid_priority = "verification_priority" in kinds
        return {
            "received": True, "already_received": True, "submission_id": receipt,
            "job_id": rows[0]["id"], "fast_track": False, "priority": priority,
            "queue": "priority" if paid_priority or priority else "normal",
            **({"verification_priority": True} if paid_priority else {}),
            **({"verification_extension_seconds": VERIFICATION_EXTENSION_SECONDS} if "verification_extension" in kinds else {}),
        }

    def get_ci_v4_job_for_submission(self, submission_id: str) -> dict[str, Any] | None:
        """Return the latest CI v4 job metadata for a control-plane submission, or None."""
        if not submission_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, state, stage, worker_id, ci_backend, ci_v4_dispatched_at
                FROM jobs
                WHERE target_id = ? AND ci_backend = 'v4'
                ORDER BY created_at DESC LIMIT 1
                """,
                (submission_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_ci_v4_job_for_desk_submission(self, desk_submission_id: str) -> dict[str, Any] | None:
        """Return the latest CI v4 job metadata for a Desk receipt/submission id, or None."""
        if not desk_submission_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, state, stage, worker_id, ci_backend, ci_v4_dispatched_at
                FROM jobs
                WHERE json_extract(payload_json, '$.desk_submission_id') = ? AND ci_backend = 'v4'
                ORDER BY created_at DESC LIMIT 1
                """,
                (desk_submission_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def pending_v3_only_counts(self, desk: str) -> dict[str, int]:
        """Count direct submissions once across desks, excluding Desk-linked receipts."""
        in_tx = getattr(self, "_tx_thread", None) == threading.get_ident()

        def lookup():
            cached = self._pending_counts_cache
            if (not in_tx and cached is not None and cached[0] > time.monotonic()
                    and cached[1] == getattr(self, "_write_epoch", 0)):
                return dict(cached[2].get(desk, {}))
            return None

        if (result := lookup()) is not None:
            return result
        # PostgreSQL cold reads share one checkout, independent of the platform
        # writer. Transactions, SQLite and CallbackReader keep their own connection.
        separate = not in_tx and getattr(self, "three_db_lifecycle", None) is not None and hasattr(self._conn, "pg")
        with self._pending_counts_lock if separate else self._lock:
            if (result := lookup()) is not None:
                return result
            epoch = getattr(self, "_write_epoch", 0)
            counts: dict[str, dict[str, int]] = {}
            with self._read_core() if separate else nullcontext(self._conn) as db:
                # OFFSET 0 keeps PostgreSQL on a per-submission lookup through
                # idx_jobs_target. A hash anti-join can decode every historical payload.
                for slug, task_id, count in db.execute("""
                    SELECT s.desk, s.task_id, COUNT(*)
                    FROM submissions s
                    WHERE s.state IN ('queued','running') AND NOT EXISTS (
                        SELECT 1 FROM jobs j WHERE j.target_id=s.id AND j.kind='verify'
                          AND COALESCE(json_extract(j.payload_json, '$.desk_submission_id'), '') != ''
                        LIMIT 1 OFFSET 0
                    )
                    GROUP BY s.desk, s.task_id
                """):
                    counts.setdefault(slug, {})[task_id] = count
            # Check again on lookup in case a commit races this assignment.
            if not in_tx and epoch == getattr(self, "_write_epoch", 0):
                self._pending_counts_cache = (time.monotonic() + 5.0, epoch, counts)
            return dict(counts.get(desk, {}))

    def get_submission(self, submission_id: str, *, viewer: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            row = _queue_reads.submission_row(self._conn, submission_id, authenticated=bool(viewer))
        privileged = bool(row and viewer and (
            viewer["actor_id"] == row["actor_id"] or "admin" in viewer.get("scopes", ())
        ))
        if not row or not (privileged or row["is_public"]):
            raise StoreError("submission_not_found", f"submission {submission_id!r} not found", status=404)
        return _queue_reads.submission_view(row, privileged=privileged)

    def list_submissions(self, *, handle: str | None = None, task_id: str | None = None, limit: int = 30,
                         public_only: bool = False) -> list[dict[str, Any]]:
        limit = max(1, min(200, int(limit)))
        clauses: list[str] = []
        if public_only:
            clauses.append(_PUBLIC_SUBMISSION if task_id or handle else _PUBLIC_SUBMISSIONS_SCAN)
        params: list[Any] = []
        if handle:
            clauses.append("handle = ?")
            params.append(handle)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # The bridge also invokes this method with just a connection and lock.
        with PlatformStore._read_core(self, short=bool(task_id)) as db:
            rows = db.execute(
                f"""
                SELECT id, desk, task_id, kind, module, handle, model, harness,
                       file_count, total_bytes, state, points_awarded, elapsed_ms,
                       created_at, started_at, finished_at
                FROM submissions {where}
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def cancel_submission(self, submission_id: str, *, actor: dict[str, Any]) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT actor_id, state FROM submissions WHERE id = ?", (submission_id,)).fetchone()
            if not row:
                raise StoreError("submission_not_found", "submission not found", status=404)
            if row["actor_id"] != actor["actor_id"] and "admin" not in actor["scopes"]:
                raise StoreError("forbidden", "cannot cancel another actor's submission", status=403)
            if row["state"] not in ("queued", "running"):
                raise StoreError("not_cancellable", f"cannot cancel submission in state {row['state']!r}", status=409)
            now = int(time.time())
            active_jobs = self._conn.execute(
                """
                SELECT id, ci_backend, state, ci_v4_dispatched_at FROM jobs
                WHERE target_id=? AND state IN ('queued', 'running')
                """,
                (submission_id,),
            ).fetchall()
            cancelled_job_ids = [r["id"] for r in active_jobs]
            v4_jobs = [
                r["id"]
                for r in active_jobs
                if r["ci_backend"] == "v4" and (r["ci_v4_dispatched_at"] is not None or r["state"] == "running")
            ]
            self._conn.execute("UPDATE submissions SET state='cancelled', finished_at=? WHERE id=?", (now, submission_id))
            self._conn.execute(
                """
                UPDATE jobs
                SET state='cancelled', stage='cancelled', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                WHERE target_id=? AND state IN ('queued', 'running')
                """,
                (now, submission_id),
            )
            result = {
                "submission_id": submission_id,
                "state": "cancelled",
                **({"_cancelled_job_ids": cancelled_job_ids} if cancelled_job_ids else {}),
                **({"_cancelled_v4_job_ids": v4_jobs} if v4_jobs else {}),
            }
        self.prune_submission_precompiled(submission_id)
        return result

    def cancel_by_desk_submission_id(
        self,
        desk_submission_id: str,
        *,
        reason: str = "cancelled_by_user",
    ) -> dict[str, Any]:
        """Cancel active control-plane jobs & submissions associated with a Desk receipt/head ID."""
        sub_key = (desk_submission_id or "").strip()
        if not sub_key:
            return {"cancelled_job_ids": [], "_cancelled_v4_job_ids": []}
        now = int(time.time())
        clean_reason = (reason or "cancelled_by_user").strip()[:256]
        is_superseded = "superseded" in clean_reason.lower()
        target_stage = "superseded" if is_superseded else "cancelled"
        target_sub_state = "superseded" if is_superseded else "cancelled"
        with self._tx():
            rows = self._conn.execute(
                """
                SELECT id, target_id, ci_backend, state, ci_v4_dispatched_at
                FROM jobs
                WHERE json_extract(payload_json, '$.desk_submission_id') = ?
                  AND state IN ('queued', 'running')
                """,
                (sub_key,),
            ).fetchall()
            if not rows:
                return {"cancelled_job_ids": [], "_cancelled_v4_job_ids": []}
            cancelled_job_ids: list[str] = []
            cancelled_v4_job_ids: list[str] = []
            sub_ids: set[str] = set()
            for r in rows:
                cancelled_job_ids.append(r["id"])
                if r["target_id"]:
                    sub_ids.add(r["target_id"])
                if r["ci_backend"] == "v4" and (r["ci_v4_dispatched_at"] is not None or r["state"] == "running"):
                    cancelled_v4_job_ids.append(r["id"])
            ph_jobs = ",".join("?" for _ in cancelled_job_ids)
            self._conn.execute(
                f"""
                UPDATE jobs
                SET state='cancelled', stage=?, finished_at=?, lease_token=NULL, lease_expires_at=NULL
                WHERE id IN ({ph_jobs}) AND state IN ('queued', 'running')
                """,
                (target_stage, now, *cancelled_job_ids),
            )
            if sub_ids:
                ph_subs = ",".join("?" for _ in sub_ids)
                self._conn.execute(
                    f"""
                    UPDATE submissions
                    SET state=?, finished_at=?, diagnostic=?
                    WHERE id IN ({ph_subs}) AND state IN ('queued', 'running')
                    """,
                    (target_sub_state, now, clean_reason, *sorted(sub_ids)),
                )
            result = {
                "cancelled_job_ids": cancelled_job_ids,
                "_cancelled_v4_job_ids": cancelled_v4_job_ids,
            }
        for sub_id in sorted(sub_ids):
            self.prune_submission_precompiled(sub_id)
        return result

    def get_job(self, job_id: str, *, viewer: dict[str, Any] | None = None) -> dict[str, Any]:
        """Never expose lease tokens. Restrict payload/results to owner/admin or a draft publisher."""
        with self._lock:
            row = _queue_reads.job_row(self._conn, job_id, authenticated=bool(viewer))
        scopes = set(viewer.get("scopes", ())) if viewer else set()
        privileged = bool(row and viewer and (
            (row["owner_actor_id"] is not None and viewer["actor_id"] == row["owner_actor_id"])
            or "admin" in scopes or (row["kind"] == "check_statement" and "publish" in scopes)
        ))
        if not row or not (privileged or row["is_public"]):
            raise StoreError("job_not_found", f"job {job_id!r} not found", status=404)
        return _queue_reads.job_view(row, privileged=privileged)

    # ------------------------------------------------------------------
    # Job Completion (invoked by CI v4 Webhook Ingestion)
    # ------------------------------------------------------------------

    def _complete_job_locked(
        self,
        job: sqlite3.Row,
        *,
        body: dict[str, Any],
        now: int,
    ) -> tuple[dict[str, Any], list[tuple[Path, bytes | Path]], bool]:
        verdict = str(body.get("verdict", "")).lower().strip()
        if verdict not in ("accepted", "rejected", "error"):
            raise StoreError("invalid_verdict", "verdict must be accepted, rejected, or error")
        diagnostic = str(body.get("diagnostic", ""))[:16000]
        manifest = body.get("manifest") or {}
        elapsed_ms = int(body.get("elapsed_ms", 0))
        job_id = str(job["id"])
        job_ci_backend = str(job["ci_backend"] if "ci_backend" in job.keys() and job["ci_backend"] else "v3")

        post_commit_writes: list[tuple[Path, bytes | Path]] = []
        rebuild_index = False

        payload = json.loads(job["payload_json"])
        outcome: dict[str, Any] = {"job_id": job_id, "kind": job["kind"], "verdict": verdict}

        # -------------------- 1. check_statement --------------------
        if job["kind"] == "check_statement":
            draft = self._conn.execute("SELECT * FROM pending_task_drafts WHERE job_id = ?", (job_id,)).fetchone()
            final_verdict = verdict
            final_diag = diagnostic
            published: list[dict[str, Any]] = []
            if draft and verdict == "accepted":
                raw_items = json.loads(draft["tasks_json"])
                # Re-validate conflicts atomically inside BEGIN IMMEDIATE before inserting any task
                try:
                    revalidated = self._validate_task_batch_locked(
                        draft["desk"],
                        raw_items,
                        is_admin=bool(payload.get("allow_cross_desk")),
                        checked_draft=True,
                    )
                    published = self._insert_validated_tasks_locked(
                        draft["desk"],
                        revalidated,
                        author_handle=draft["handle"],
                        origin="dynamic",
                        lean_checked_at=now,
                    )
                except StoreError as exc:
                    final_verdict = "rejected"
                    final_diag = f"conflict at publish time ({exc.code}): {exc.message}"

            final_body = {**body, "verdict": final_verdict, "diagnostic": final_diag}
            job_state = "completed" if final_verdict in ("accepted", "rejected") else "failed"
            self._conn.execute(
                "UPDATE jobs SET state=?, stage=?, result_json=?, finished_at=? WHERE id=?",
                (job_state, final_verdict, json.dumps(final_body, ensure_ascii=False), now, job_id),
            )
            outcome["verdict"] = final_verdict
            if published:
                outcome["published_tasks"] = published
            if final_diag:
                outcome["diagnostic"] = final_diag

        # -------------------- 2. verify --------------------
        elif job["kind"] == "verify":
            sub_id = job["target_id"]
            sub = self._conn.execute("SELECT * FROM submissions WHERE id = ?", (sub_id,)).fetchone()
            task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (sub["task_id"],)).fetchone()
            points_awarded = 0
            final_verdict = verdict
            final_diag = diagnostic
            sub_state = verdict

            if final_verdict == "accepted":
                # Enforce business rules BEFORE any proof publication
                status = task["status"]
                if status == "open" and sub["kind"] == "prove" and task["origin"] == "seed" and self.desk_task_status:
                    # The original Desk may have solved this task since import; the hook also closes the row.
                    status = self.desk_task_status(task)
                if status != "open":
                    # Late concurrent proof: DO NOT overwrite canonical proof or verified-imports!
                    sub_state = "superseded"
                    final_diag = f"task already {status} before verification finished"
                elif sub["kind"] == "cut":
                    children = body.get("children") or manifest.get("children") or []
                    child_descs = body.get("child_descriptions") or manifest.get("child_descriptions") or []
                    norm_children = [policy.normalize_statement(str(c)) for c in children if str(c).strip()]
                    if not (policy.MIN_CUT_PREMISES <= len(norm_children) <= policy.MAX_CUT_PREMISES):
                        final_verdict = "rejected"
                        sub_state = "rejected"
                        final_diag = f"cut must produce {policy.MIN_CUT_PREMISES}..{policy.MAX_CUT_PREMISES} non-empty premises"
                    elif len(set(norm_children)) != len(norm_children):
                        final_verdict = "rejected"
                        sub_state = "rejected"
                        final_diag = "cut contains duplicate premises"
                    else:
                        # Stage & record verified cut proof ONLY after premise checks pass
                        entry_sha, decl_name, writes = self._prepare_and_record_proof_locked(
                            sub, manifest, now, ci_backend=job_ci_backend
                        )
                        created_children = self._register_cut_locked(sub, task, norm_children, child_descs, decl_name, now)
                        post_commit_writes.extend(writes)
                        rebuild_index = True
                        points_awarded = 1
                        outcome["children"] = created_children
                        outcome["parent_id"] = task["id"]
                elif sub["kind"] == "prove":
                    from . import scoring_tiers

                    entry_sha, decl_name, writes = self._prepare_and_record_proof_locked(
                        sub, manifest, now, ci_backend=job_ci_backend
                    )
                    raw_points = self._task_points(task, now)
                    tier_cfg, _ = scoring_tiers.get_config_on_conn(self._conn)
                    user_pts = self._get_contributor_total_points_locked(handle=str(sub["handle"] or ""))
                    tier_eval = scoring_tiers.evaluate(
                        tier_cfg,
                        user_points=user_pts,
                        task_raw_points=raw_points,
                        kind="prove",
                    )
                    points_awarded = int(tier_eval["expected_points"])
                    outcome["scoring_preview"] = tier_eval
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status='proved', resolved_module=?, resolved_sha256=?,
                            resolved_decl=?, canonical_submission_id=?, updated_at=?
                        WHERE id=? AND status='open'
                        """,
                        (sub["module"], entry_sha, decl_name, sub_id, now, task["id"]),
                    )
                    self._supersede_pending_hard_flags_locked(task["id"], now)
                    sup_cur = self._conn.execute(
                        "UPDATE reductions SET state='superseded' WHERE parent_id=? AND state='live'",
                        (task["id"],),
                    )
                    if sup_cur.rowcount > 0:
                        outcome["affected_parents"] = [task["id"]]
                    # NOTE: Do NOT cancel competing submitters' queued/running submissions on prove/refute!
                    # Goldbach Desk runs a 1-hour shared reward pool window; concurrent submitters
                    # must be allowed to finish verification and share points if uploaded in window.
                    post_commit_writes.extend(writes)
                    rebuild_index = True
                    outcome["impact"] = self._record_impact_locked(
                        task, sub_id, sub["module"], sub["entry_file"], entry_sha, raw_points, now
                    )
                    self._check_ready_assemblies_locked(task["id"], now)
                elif sub["kind"] == "refute":
                    from . import scoring_tiers

                    entry_sha, decl_name, writes = self._prepare_and_record_proof_locked(
                        sub, manifest, now, ci_backend=job_ci_backend
                    )
                    raw_points = self._task_points(task, now)
                    tier_cfg, _ = scoring_tiers.get_config_on_conn(self._conn)
                    user_pts = self._get_contributor_total_points_locked(handle=str(sub["handle"] or ""))
                    tier_eval = scoring_tiers.evaluate(
                        tier_cfg,
                        user_points=user_pts,
                        task_raw_points=raw_points,
                        kind="refute",
                    )
                    points_awarded = int(tier_eval["expected_points"])
                    outcome["scoring_preview"] = tier_eval
                    if self.three_db_lifecycle is not None and not payload.get("desk_submission_id"):
                        from .three_db import record_native_refutation
                        record_native_refutation(self._conn, task, sub, job_id, entry_sha, now)
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status='refuted', resolved_module=?, resolved_sha256=?,
                            resolved_decl=?, canonical_submission_id=?, updated_at=?
                        WHERE id=? AND status='open'
                        """,
                        (sub["module"], entry_sha, decl_name, sub_id, now, task["id"]),
                    )
                    self._supersede_pending_hard_flags_locked(task["id"], now)
                    affected_parents = [
                        r["parent_id"]
                        for r in self._conn.execute(
                            """
                            SELECT DISTINCT parent_id FROM reductions
                            WHERE state='live' AND (
                                parent_id = ?
                                OR id IN (SELECT reduction_id FROM reduction_premises WHERE child_task_id = ?)
                            )
                            """,
                            (task["id"], task["id"]),
                        ).fetchall()
                    ]
                    self._conn.execute(
                        """
                        UPDATE reductions SET state='refuted'
                        WHERE state='live' AND (
                            parent_id = ?
                            OR id IN (SELECT reduction_id FROM reduction_premises WHERE child_task_id = ?)
                        )
                        """,
                        (task["id"], task["id"]),
                    )
                    if affected_parents:
                        outcome["affected_parents"] = affected_parents
                    post_commit_writes.extend(writes)
                    rebuild_index = True
                    outcome["impact"] = self._record_impact_locked(
                        task, sub_id, sub["module"], sub["entry_file"], entry_sha, raw_points, now
                    )

            final_body = {**body, "verdict": final_verdict, "diagnostic": final_diag}
            job_state = "completed" if final_verdict in ("accepted", "rejected") else "failed"
            self._conn.execute(
                "UPDATE jobs SET state=?, stage=?, result_json=?, finished_at=? WHERE id=?",
                (job_state, sub_state, json.dumps(final_body, ensure_ascii=False), now, job_id),
            )
            self._conn.execute(
                """
                UPDATE submissions
                SET state=?, manifest_json=?, diagnostic=?, points_awarded=?, elapsed_ms=?, finished_at=?
                WHERE id=?
                """,
                (sub_state, json.dumps(manifest, ensure_ascii=False), final_diag, points_awarded, elapsed_ms, now, sub_id),
            )
            outcome["verdict"] = final_verdict
            outcome["diagnostic"] = final_diag
            outcome["submission_state"] = sub_state
            outcome["submission_id"] = sub_id
            outcome["points_awarded"] = points_awarded

        # -------------------- 3. assembly --------------------
        elif job["kind"] == "assembly":
            red_id = job["target_id"]
            is_legacy_asm = bool(payload.get("legacy_assembly"))
            red = None if is_legacy_asm else self._conn.execute("SELECT * FROM reductions WHERE id = ?", (red_id,)).fetchone()
            parent_id = str(payload.get("parent_id") or payload.get("task_id") or (red["parent_id"] if red else ""))
            parent = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (parent_id,)).fetchone() if parent_id else None
            final_verdict = verdict
            final_diag = diagnostic

            can_accept = (
                final_verdict == "accepted"
                and parent is not None
                and parent["status"] == "open"
                and (is_legacy_asm or (red is not None and red["state"] == "live"))
            )
            if can_accept:
                asm_mod = payload["module"]
                asm_file = payload["entry_file"]
                asm_src_text = (payload.get("sources") or {}).get(asm_file, "")
                asm_src = asm_src_text.encode("utf-8")
                if not asm_src:
                    final_verdict = "error"
                    final_diag = "missing assembly source in payload"
                else:
                    asm_dest = policy.safe_join(self.proofs_dir, asm_file)
                    sha = policy.sha256_bytes(asm_src)
                    decl = policy.extract_theorem_name(asm_src_text, asm_mod)
                    asm_desk = str(payload.get("desk") or (red["desk"] if red else parent["desk"]))
                    sub_ref = f"legacy_asm:{payload.get('legacy_run', red_id)}" if is_legacy_asm else f"asm:{red_id}"
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO verified_proofs(
                            module, desk, task_id, submission_id, entry_file, entry_sha256,
                            decl_name, files_json, manifest_json, verified_at, ci_backend
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            asm_mod, asm_desk, parent_id, sub_ref, asm_file, sha,
                            decl,
                            json.dumps([{"path": asm_file, "sha256": sha, "bytes": len(asm_src)}]),
                            json.dumps(manifest, ensure_ascii=False), now, job_ci_backend,
                        ),
                    )
                    if red is not None:
                        self._conn.execute("UPDATE reductions SET state='completed', completed_at=? WHERE id=?", (now, red_id))
                        self._conn.execute(
                            "UPDATE reductions SET state='superseded' WHERE parent_id=? AND id!=? AND state='live'",
                            (parent_id, red_id),
                        )
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status='proved', resolved_module=?, resolved_sha256=?,
                            resolved_decl=?, canonical_submission_id=?, updated_at=?
                        WHERE id=? AND status='open'
                        """,
                        (asm_mod, sha, decl, sub_ref, now, parent_id),
                    )
                    self._supersede_pending_hard_flags_locked(parent_id, now)
                    outcome["parent_id"] = parent_id
                    outcome["affected_parents"] = [parent_id]
                    if is_legacy_asm:
                        outcome["legacy_assembly"] = True
                    post_commit_writes.append((asm_dest, asm_src))
                    rebuild_index = True
                    self._check_ready_assemblies_locked(parent_id, now)

            final_body = {**body, "verdict": final_verdict, "diagnostic": final_diag}
            job_state = "completed" if final_verdict in ("accepted", "rejected") else "failed"
            self._conn.execute(
                "UPDATE jobs SET state=?, stage=?, result_json=?, finished_at=? WHERE id=?",
                (job_state, final_verdict, json.dumps(final_body, ensure_ascii=False), now, job_id),
            )
            outcome["verdict"] = final_verdict
            outcome["diagnostic"] = final_diag

        if self.three_db_lifecycle is not None and job["kind"] in ("verify", "assembly"):
            from .bridge import queue_bound_job
            files = [(dest.relative_to(self.proofs_dir).as_posix(),
                      policy.sha256_file(data) if isinstance(data, Path) else policy.sha256_bytes(data))
                     for dest, data in post_commit_writes]
            queue_bound_job(self._conn, job, outcome["verdict"], now, files=files)
        return outcome, post_commit_writes, rebuild_index

    def _cancel_competing_submissions_locked(
        self, task_id: str, winner_sub_id: str, resolved_status: str, now: int
    ) -> list[str]:
        """Supersede and cancel all remaining queued/running submissions on a newly resolved task."""
        competing = self._conn.execute(
            "SELECT id FROM submissions WHERE task_id=? AND id!=? AND state IN ('queued', 'running')",
            (task_id, winner_sub_id),
        ).fetchall()
        if not competing:
            return []
        diag = f"superseded: task already {resolved_status} by another submission"
        cancelled_v4_job_ids: list[str] = []
        for row in competing:
            sid = row["id"]
            v4_rows = self._conn.execute(
                """
                SELECT id FROM jobs
                WHERE target_id=? AND state IN ('queued', 'running')
                  AND ci_backend='v4'
                  AND (ci_v4_dispatched_at IS NOT NULL OR state='running')
                """,
                (sid,),
            ).fetchall()
            cancelled_v4_job_ids.extend(r["id"] for r in v4_rows)
            self._conn.execute(
                "UPDATE submissions SET state='superseded', finished_at=?, diagnostic=? WHERE id=? AND state IN ('queued', 'running')",
                (now, diag, sid),
            )
            self._conn.execute(
                """
                UPDATE jobs
                SET state='cancelled', stage='superseded', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                WHERE target_id=? AND state IN ('queued', 'running')
                """,
                (now, sid),
            )
        return cancelled_v4_job_ids

    def _check_proof_modules_locked(self, files: list[dict[str, Any]]) -> int:
        """Check immutability before reading blobs and return a safe insert batch size."""
        existing = None
        if len(files) > 1:
            try:
                names = {policy.relpath_to_module(f["path"]) for f in files}
            except (KeyError, TypeError, ValueError):
                names = set()
            if names and not any("\0" in name for name in names):
                existing = self._verified_modules(names, archived_only=False)
                if not existing:
                    # Duplicate modules must fail at their original INSERT, before later blobs.
                    return 64 if len(names) == len(files) else 1

        # Report conflicts and malformed metadata in the original file order.
        for f in files:
            mod = policy.relpath_to_module(f["path"])
            conflict = (mod in existing if existing is not None else
                        self._conn.execute("SELECT 1 FROM verified_proofs WHERE module = ?", (mod,)).fetchone())
            if conflict:
                raise StoreError("module_already_verified", f"verified proof for {mod!r} already exists", status=409)
        return 1

    def _record_impact_locked(self, task, submission_id, module, entry_file, entry_sha, base_points, now):
        """Add impact credit without making proof acceptance depend on this calculation."""
        if not impact_score.tables_ready(self._conn):
            return {"status": "unavailable"}
        savepoint = "impact_settlement"
        self._conn.execute(f"SAVEPOINT {savepoint}")
        try:
            # Only the adopted proof entry is direct-import evidence. Helper files
            # inside a bundle are intermediate nodes, not additional scan roots.
            sources = {entry_file: policy.safe_join(self.submissions_dir / submission_id, entry_file)}
            result = impact_score.settle(
                self._conn,
                desk=task["desk"],
                task_id=task["id"],
                statement_sha256=task["statement_sha256"],
                proof_submission_id=submission_id,
                proof_module=module,
                proof_sha256=entry_sha,
                base_points=int(base_points),
                sources=sources,
                now=now,
            )
            self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            return result
        except Exception as exc:
            self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            LOG.exception("Impact credit failed for task %s submission %s", task["id"], submission_id)
            return {"status": "error", "reason": str(exc)}

    def _prepare_and_record_proof_locked(
        self, sub: sqlite3.Row, manifest: dict[str, Any], now: int, *, ci_backend: str = "v3"
    ) -> tuple[str, str, list[tuple[Path, bytes | Path]]]:
        """Validate submission files, insert immutable verified_proofs rows, return deferred disk writes."""
        sub_dir = self.submissions_dir / sub["id"]
        files = [record for record in json.loads(sub["files_json"] or "[]")
                 if record["path"].endswith(".lean")]
        writes: list[tuple[Path, bytes | Path]] = []
        entry_sha = ""
        entry_decl = sub["module"]

        batch_size = self._check_proof_modules_locked(files)
        rows = []

        def flush() -> None:
            if not rows:
                return
            # Bind the shared manifest only once per statement. Even an extended
            # bundle uses at most 64 * 5 + 6 parameters, within SQLite's limit.
            marks = ",".join(["(?,?,?,?,?)"] * len(rows))
            params = [value for row in rows for value in row]
            params.extend((sub["desk"], sub["task_id"], sub["id"], json.dumps(manifest, ensure_ascii=False),
                           now, ci_backend))
            self._conn.execute(f"""
                WITH proof_files(module, entry_file, entry_sha256, decl_name, files_json) AS (VALUES {marks})
                INSERT INTO verified_proofs(
                    module, desk, task_id, submission_id, entry_file, entry_sha256,
                    decl_name, files_json, manifest_json, verified_at, ci_backend
                )
                SELECT module, ?, ?, ?, entry_file, entry_sha256, decl_name, files_json, ?, ?, ?
                FROM proof_files
            """, params)
            rows.clear()

        for f in files:
            try:
                src_path = policy.safe_join(sub_dir, f["path"])
                sha = policy.sha256_file(src_path)
                if sha != f["sha256"]:
                    raise StoreError("submission_blob_corrupt", f"stored blob digest mismatch for {f['path']}", status=500)
                dest = policy.safe_join(self.proofs_dir, f["path"])
                mod = policy.relpath_to_module(f["path"])
                entry = f["path"] == sub["entry_file"]
                decl = policy.extract_theorem_name(src_path, mod) if entry else ""
                if entry:
                    entry_sha, entry_decl = sha, decl
                rows.append((mod, f["path"], sha, decl, json.dumps(files if entry else [f])))
            except Exception:
                # A database rejection of an earlier file still takes precedence.
                # The enclosing transaction rolls back the entire bundle either way.
                flush()
                raise
            if len(rows) == batch_size:
                flush()
            writes.append((dest, src_path))
        flush()
        return entry_sha, entry_decl, writes

    def _register_cut_locked(
        self,
        sub: sqlite3.Row,
        parent: sqlite3.Row,
        children: list[str],
        child_descs: list[dict[str, Any]],
        cut_decl: str,
        now: int,
    ) -> list[dict[str, Any]]:
        red_id = "red_" + secrets.token_hex(12)
        desk = parent["desk"]
        self._conn.execute(
            """
            INSERT INTO reductions(id, desk, parent_id, submission_id, module, file, decl_name, state, created_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (red_id, desk, parent["id"], sub["id"], sub["module"], sub["entry_file"], cut_decl, "live", now),
        )
        created: list[dict[str, Any]] = []
        for idx, stmt in enumerate(children):
            cid, cmod, cfile = policy.cut_task_id(desk, stmt)
            stmt_sha = policy.sha256_text(stmt)
            desc = child_descs[idx] if idx < len(child_descs) and isinstance(child_descs[idx], dict) else {}
            self._conn.execute(
                """
                INSERT OR IGNORE INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, parent_id, depth, status, points_base, opened_at,
                    depends_on_json, imports_json, metadata_json, author_handle,
                    lean_checked_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid, desk, parent["route_id"], cmod, cfile, stmt, stmt_sha,
                    "cut", parent["id"], int(parent["depth"]) + 1, "open", 1, now,
                    "[]", parent["imports_json"],
                    json.dumps({"plain_statement": desc, "cut_parent": parent["id"], "cut_module": sub["module"]}, ensure_ascii=False),
                    sub["handle"], now, now, now,
                ),
            )
            self._conn.execute(
                "INSERT INTO reduction_premises(reduction_id, position, child_task_id) VALUES(?,?,?)",
                (red_id, idx, cid),
            )
            created.append({"id": cid, "module": cmod, "file": cfile, "statement": stmt})
        # Check if all premises were already proved previously
        if created:
            self._check_ready_assemblies_locked(created[0]["id"], now)
        return created

    def _assembly_target_blocked_locked(self, target_id: str, *, max_unmerged_retries: int = 5) -> bool:
        """Return True if an assembly target is already active, accepted, or genuinely rejected.

        Historical/transient rejections caused solely by CI v4 Merge Train lag
        (`is not merged in main branch`) remain eligible for re-enqueueing once premises merge.
        """
        rows = self._conn.execute(
            "SELECT state, stage, result_json FROM jobs WHERE kind='assembly' AND target_id=?",
            (target_id,),
        ).fetchall()
        unmerged_rejections = 0
        for row in rows:
            st = str(row["state"] or "")
            if st in ("queued", "running"):
                return True
            if st == "completed":
                stage = str(row["stage"] or "")
                res_raw = str(row["result_json"] or "")
                if stage == "rejected" and "is not merged in main branch" in res_raw.lower():
                    unmerged_rejections += 1
                    continue
                return True
        return unmerged_rejections >= max_unmerged_retries

    def unarchived_verified_modules(self, modules: list[str], *, max_age_s: int = 1800) -> set[str]:
        """Return subset of `modules` recently verified in `verified_proofs` without an archived commit SHA.

        Only considers proofs verified within `max_age_s` seconds so historical rows missing
        `archived_commit_sha` (e.g. from archive conflicts or older migrations) never permanently
        block assembly; CI v4's `main` branch remains the authoritative check on dispatch.
        """
        clean = sorted({str(m).strip() for m in modules if str(m).strip()})
        if not clean:
            return set()
        placeholders = ",".join("?" for _ in clean)
        cutoff = int(time.time()) - max(0, int(max_age_s))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT module FROM verified_proofs
                WHERE module IN ({placeholders})
                  AND (archived_commit_sha IS NULL OR archived_commit_sha = '')
                  AND verified_at >= ?
                """,
                (*clean, cutoff),
            ).fetchall()
        return {str(r["module"]) for r in rows}

    def _check_ready_assemblies_locked(self, solved_task_id: str, now: int) -> None:
        reds = self._conn.execute(
            """
            SELECT DISTINCT r.*
            FROM reductions r
            JOIN reduction_premises p ON p.reduction_id = r.id
            WHERE r.state = 'live' AND p.child_task_id = ?
            """,
            (solved_task_id,),
        ).fetchall()
        for red in reds:
            premises = self._conn.execute(
                """
                SELECT p.position, t.id, t.module, t.status,
                       t.resolved_module, t.resolved_sha256, t.resolved_decl
                FROM reduction_premises p JOIN tasks t ON t.id = p.child_task_id
                WHERE p.reduction_id = ? ORDER BY p.position
                """,
                (red["id"],),
            ).fetchall()
            if not premises or not all(p["status"] == "proved" for p in premises):
                continue
            if self._assembly_target_blocked_locked(red["id"]):
                continue

            parent = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (red["parent_id"],)).fetchone()
            if not parent or parent["status"] != "open":
                continue

            cut_proof = self._conn.execute(
                "SELECT entry_sha256, decl_name FROM verified_proofs WHERE module = ?", (red["module"],)
            ).fetchone()
            cut_decl = (red["decl_name"] or (cut_proof["decl_name"] if cut_proof else "") or red["module"]).strip()
            cut_sha = cut_proof["entry_sha256"] if cut_proof else ""

            asm_mod, asm_file = policy.assembly_module_for(red["id"])
            # Import the ACTUAL resolved certified modules (e.g. Assembly... for nested cuts, not unproduced Task...!)
            ordered_imports: list[str] = [red["module"]]
            premise_entries: list[dict[str, Any]] = []
            premise_terms: list[str] = []
            for p in premises:
                actual_mod = p["resolved_module"] or p["module"]
                actual_sha = p["resolved_sha256"] or ""
                actual_decl = (p["resolved_decl"] or actual_mod).strip()
                if actual_mod not in ordered_imports:
                    ordered_imports.append(actual_mod)
                premise_entries.append({
                    "id": p["id"],
                    "module": actual_mod,
                    "sha256": actual_sha,
                    "decl": actual_decl,
                })
                premise_terms.append(actual_decl)

            parent_stmt_imports = [
                str(m).strip() for m in json.loads(parent["imports_json"] or "[]") if str(m).strip()
            ]
            for m in parent_stmt_imports:
                if m not in ordered_imports:
                    ordered_imports.append(m)

            verify_policy = json.loads(parent["metadata_json"] or "{}").get("verification") or {}
            assembly_imports = ordered_imports
            if "without-mathlib" not in verify_policy.get("flags", []):
                assembly_imports = ["Mathlib", *ordered_imports]
            imports_block = "\n".join(f"import {m}" for m in assembly_imports)
            asm_source = (
                f"{imports_block}\n\n"
                f"-- Auto-assembled from {red['module']} and {len(premise_entries)} verified premises\n"
                f"theorem {asm_mod} : ({parent['statement']}) :=\n"
                f"  {cut_decl} {' '.join(premise_terms)}\n"
            )
            job_id = "job_" + secrets.token_hex(12)
            payload = {
                "reduction_id": red["id"],
                "task_id": parent["id"],
                "parent_id": parent["id"],
                "kind": "prove",
                "module": asm_mod,
                "entry_file": asm_file,
                "cut_module": red["module"],
                "cut_sha256": cut_sha,
                "cut_decl": cut_decl,
                "imports": ordered_imports,
                "statement_imports": parent_stmt_imports,
                "premises": premise_entries,
                "statement": parent["statement"],
                "statement_sha256": parent["statement_sha256"],
                "sources": {asm_file: asm_source},
                **({"verification": verify_policy} if verify_policy else {}),
            }
            asm_backend = self.current_dispatch_mode()
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id, "assembly", red["desk"], red["id"], "standard", asm_backend,
                    json.dumps(payload, ensure_ascii=False), "queued", "queued", now,
                ),
            )

    def enqueue_legacy_assembly_job(
        self,
        *,
        desk: str,
        parent_id: str,
        legacy_run: int,
        plan_hash: str,
        module: str,
        entry_file: str,
        statement: str,
        statement_sha256: str,
        cut_module: str,
        premises: list[dict[str, Any]],
        imports: list[str],
        source: str,
    ) -> str | None:
        """Idempotently queue a CI assembly job for a completed legacy Desk reduction."""
        target_key = f"legacy_asm:{desk}:{legacy_run}:{plan_hash[:16]}"
        now = int(time.time())
        with self._tx():
            parent = self._conn.execute(
                "SELECT status, imports_json, metadata_json FROM tasks WHERE id = ?", (parent_id,),
            ).fetchone()
            if not parent or parent["status"] != "open":
                return None
            if self._assembly_target_blocked_locked(target_key):
                return None
            parent_stmt_imports = [
                str(m).strip() for m in json.loads(parent["imports_json"] or "[]") if str(m).strip()
            ]
            verify_policy = json.loads(parent["metadata_json"] or "{}").get("verification") or {}
            if "without-mathlib" in verify_policy.get("flags", []):
                source = source.removeprefix("import Mathlib\n")
            job_id = "job_" + secrets.token_hex(12)
            payload = {
                "legacy_assembly": True,
                "legacy_run": int(legacy_run),
                "plan_hash": plan_hash,
                "desk": desk,
                "task_id": parent_id,
                "parent_id": parent_id,
                "kind": "prove",
                "module": module,
                "entry_file": entry_file,
                "cut_module": cut_module,
                "imports": imports,
                "statement_imports": parent_stmt_imports,
                "premises": premises,
                "statement": statement,
                "statement_sha256": statement_sha256,
                "sources": {entry_file: source},
                **({"verification": verify_policy} if verify_policy else {}),
            }
            asm_backend = self.current_dispatch_mode()
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id,
                    "assembly",
                    desk,
                    target_key,
                    "grh",
                    asm_backend,
                    json.dumps(payload, ensure_ascii=False),
                    "queued",
                    "queued",
                    now,
                ),
            )
            return job_id

    def get_task_desk(self, task_id: str, *, allow_reserved: bool = False) -> str | None:
        """Return a live task's desk, optionally including reserve tasks and desks.

        Public callers keep the existing visibility fence. The submission route may
        opt into reserve visibility after authenticating the submit scope so that a
        known task ID remains answerable while its task or desk is hidden.
        """
        with self._lock:
            visibility_clause = (
                "t.visibility IN ('public', 'reserve') AND d.visibility IN ('public', 'reserve')"
                if allow_reserved
                else "t.visibility='public' AND d.visibility='public'"
            )
            row = self._conn.execute(
                f"""SELECT t.desk FROM tasks t JOIN desks d ON d.slug=t.desk
                    WHERE t.id=? AND {visibility_clause}""", (task_id,)
            ).fetchone()
            return str(row["desk"]) if row else None

    def _active_assembly_rows_locked(self, desk: str | None, *, ids_only: bool = False):
        columns = "id" if ids_only else "id, desk, payload_json"
        scope = " AND desk = ?" if desk else ""
        return self._conn.execute(
            f"SELECT {columns} FROM jobs WHERE kind = 'assembly'{scope} "
            "AND state IN ('queued', 'running') ORDER BY id ASC",
            (desk,) if desk else (),
        ).fetchall()

    def active_assembly_job_ids(self, desk: str) -> tuple[str, ...]:
        with self._lock:
            return tuple(str(row["id"]) for row in self._active_assembly_rows_locked(desk, ids_only=True))

    def _active_assembly_jobs_locked(self, desk: str | None = None) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        for r in self._active_assembly_rows_locked(desk):
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload = {}
            parent_id = str(payload.get("parent_id") or payload.get("task_id") or "").strip()
            out.append((str(r["id"]), str(r["desk"] or ""), parent_id))
        return out

    def active_assembly_jobs(self, desk: str | None = None) -> list[tuple[str, str, str]]:
        with self._lock:
            return self._active_assembly_jobs_locked(desk)

    def _native_assembly_locked_tasks_locked(self, desk: str, parent_ids: set[str]) -> dict[str, str]:
        """Return {locked_task_id: assembling_parent_id} for native control-plane reductions."""
        locked: dict[str, str] = {pid: pid for pid in parent_ids if pid}
        if not locked:
            return {}
        dyn_ids = {
            str(r["id"])
            for r in self._conn.execute(
                "SELECT id FROM tasks WHERE desk = ? AND depth > 0", (desk,)
            ).fetchall()
        }
        if not dyn_ids:
            return locked
        live_edges: dict[str, list[str]] = {}
        for r in self._conn.execute(
            """
            SELECT r.parent_id, rp.child_task_id
            FROM reductions r
            JOIN reduction_premises rp ON rp.reduction_id = r.id
            WHERE r.desk = ? AND r.state = 'live'
            """,
            (desk,),
        ).fetchall():
            live_edges.setdefault(str(r["parent_id"]), []).append(str(r["child_task_id"]))
        if not live_edges:
            return locked

        reachable_now: set[str] = set()
        stack = [p for p in live_edges if p not in dyn_ids]
        while stack:
            node = stack.pop()
            if node in reachable_now:
                continue
            reachable_now.add(node)
            stack.extend(live_edges.get(node, ()))

        reachable_after: set[str] = set()
        stack = [p for p in live_edges if p not in dyn_ids and p not in parent_ids]
        while stack:
            node = stack.pop()
            if node in reachable_after:
                continue
            reachable_after.add(node)
            if node in parent_ids:
                continue
            stack.extend(live_edges.get(node, ()))

        newly_inactive = (dyn_ids & reachable_now) - reachable_after
        if not newly_inactive:
            return locked

        for pid in sorted(parent_ids):
            seen: set[str] = set()
            q = list(live_edges.get(pid, ()))
            while q:
                node = q.pop()
                if node in seen:
                    continue
                seen.add(node)
                if node in newly_inactive and node not in locked:
                    locked[node] = pid
                q.extend(live_edges.get(node, ()))
        return locked

    def native_assembly_locked_tasks(self, desk: str, parent_ids: set[str]) -> dict[str, str]:
        with self._lock:
            return self._native_assembly_locked_tasks_locked(desk, parent_ids)

    # ------------------------------------------------------------------
    # Proof Vault & Authoritative verified-imports.json
    # ------------------------------------------------------------------

    def verified_proof_count(self) -> int:
        """Read graph metadata without aggregating workers, tasks or queues."""
        def count():
            with self._read_core() as db:
                return {"verified_imports_count": _queue_reads.verified_proof_count(db)}

        return self._cached_counts("proofs", count)["verified_imports_count"]

    def _verified_imports_map_from_db_locked(self) -> dict[str, str]:
        # Let the driver decode rows in batches without retaining a second
        # copy of the catalogue. The canonical encoder sorts the module keys.
        mapping = {}
        with closing(self._conn.execute("SELECT module, entry_sha256 FROM verified_proofs")) as cursor:
            while batch := cursor.fetchmany(256):
                mapping.update(batch)
        return mapping

    def _verified_modules(self, names: set[str], *, archived_only: bool = True) -> set[str]:
        """Resolve only referenced modules. CI v4 permits archived overlays only."""
        if not names:
            return set()
        # Bind one collection per bundle, including very large bundles. Both
        # branches can use the primary-key index and only return matching names.
        if hasattr(self._conn, "pg"):
            predicate = "module = ANY(?::text[])"
            values = [name for name in names if "\0" not in name]
        else:
            predicate = "module IN (SELECT value FROM json_each(?))"
            values = json.dumps(list(names))
        if archived_only:
            predicate += " AND COALESCE(archived_commit_sha, '') != ''"
        with self._lock:
            rows = self._conn.execute(f"SELECT module FROM verified_proofs WHERE {predicate}", (values,))
            return {row[0] for row in rows}

    def _verification_baseline_modules(self, baseline_id: str) -> frozenset[str]:
        try:
            return verification.baseline_modules(self.state_dir, baseline_id)
        except (FileNotFoundError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise StoreError(
                "verification_baseline_unavailable",
                "required verification baseline manifest is missing or invalid",
                status=503,
            ) from exc

    def _unverified_task_imports(self, names: set[str]) -> set[str]:
        # Task authors may reference verified proofs before archival, unlike
        # submitters sending a bundle for compilation on the main branch.
        missing = {m for m in names if m not in self._baseline_verified_imports
                   and not m.startswith(("ResearchSupport.", "Lib."))}
        return missing - self._verified_modules(missing, archived_only=False)

    def _verified_index_stat(self) -> _FileVersion | None:
        try:
            return _file_version(self.verified_index_path.stat())
        except FileNotFoundError:
            return None

    @staticmethod
    def _encode_verified_index(mapping: dict[str, str]) -> tuple[bytes, str]:
        data = (json.dumps(mapping, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return data, policy.sha256_bytes(data)

    def _rebuild_verified_index_under_vault_lock(self) -> tuple[bytes, str]:
        with self._lock:
            mapping = self._verified_imports_map_from_db_locked()
        data, sha = self._encode_verified_index(mapping)
        version = atomic_write_bytes(self.verified_index_path, data)
        self._verified_index_cache = (version, data, sha)
        return data, sha

    def _rebuild_verified_index(self) -> None:
        with self._vault_lock:
            self._rebuild_verified_index_under_vault_lock()

    def _verified_index_bytes_and_sha(self) -> tuple[bytes, str]:
        if self._tx_thread == threading.get_ident():
            # The vault publisher takes the vault lock before the writer lock.
            # Do not invert this order or publish uncommitted proofs on a miss.
            return self._encode_verified_index(self._verified_imports_map_from_db_locked())
        cached = self._verified_index_cache
        cur_stat = self._verified_index_stat()
        if cached is not None and cur_stat is not None and cached[0] == cur_stat:
            return cached[1], cached[2]
        with self._vault_lock:
            cached = self._verified_index_cache
            cur_stat = self._verified_index_stat()
            if cached is not None and cur_stat is not None and cached[0] == cur_stat:
                return cached[1], cached[2]
            try:
                with self.verified_index_path.open("rb") as stream:
                    # Bind bytes to their open file even if another process
                    # atomically replaces the path before the read finishes.
                    version = _file_version(os.fstat(stream.fileno()))
                    data = stream.read()
            except FileNotFoundError:
                return self._rebuild_verified_index_under_vault_lock()
            sha = policy.sha256_bytes(data)
            self._verified_index_cache = (version, data, sha)
            return data, sha

    def get_verified_imports_bytes(self) -> bytes:
        return self._verified_index_bytes_and_sha()[0]

    def get_verified_imports_map(self) -> dict[str, str]:
        return json.loads(self.get_verified_imports_bytes().decode("utf-8"))

    def verified_imports_sha256(self) -> str:
        return self._verified_index_bytes_and_sha()[1]

    def read_verified_proof_file(self, module: str) -> tuple[str, bytes]:
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_file, entry_sha256 FROM verified_proofs WHERE module = ?", (module,)
            ).fetchone()
        if not row:
            raise StoreError("proof_not_found", f"verified proof {module!r} not found", status=404)
        entry_file = str(row["entry_file"])
        expected_sha = str(row["entry_sha256"])
        p = policy.safe_join(self.proofs_dir, entry_file)
        if not p.is_file():
            raise StoreError("proof_blob_missing", f"proof file missing on disk for {module!r}", status=404)
        raw = p.read_bytes()
        if policy.sha256_bytes(raw) != expected_sha:
            raise StoreError("proof_digest_mismatch", f"on-disk proof digest mismatch for {module!r}", status=500)
        return entry_file, raw

    def mark_proofs_archived(
        self,
        entries: list[dict[str, Any]],
        *,
        actor_handle: str = "merge-train",
    ) -> dict[str, Any]:
        """Idempotently record Git warehouse commit SHA & PR URL for archived proofs."""
        if not isinstance(entries, list) or not entries:
            raise StoreError("invalid_entries", "archived entries list is required")
        now = int(time.time())
        updated_modules: list[str] = []
        with self._tx():
            for item in entries:
                if not isinstance(item, dict):
                    raise StoreError("invalid_entry", "each archive entry must be an object")
                mod = str(item.get("module") or "").strip()
                sha = str(item.get("commit_sha") or "").strip().lower()
                pr_url = str(item.get("pr_url") or "").strip()
                if not mod or not re.fullmatch(r"[0-9a-f]{40}", sha):
                    raise StoreError("invalid_entry", f"invalid module or 40-hex commit_sha for {mod!r}")
                cur = self._conn.execute(
                    """
                    UPDATE verified_proofs
                    SET archived_commit_sha = ?, archived_pr_url = ?, archived_at = ?
                    WHERE module = ?
                    """,
                    (sha, pr_url, now, mod),
                )
                if cur.rowcount:
                    updated_modules.append(mod)
                    self._audit_locked(
                        "proof.archived",
                        actor_handle,
                        mod,
                        {"commit_sha": sha, "pr_url": pr_url},
                    )
        return {"archived": len(updated_modules), "modules": updated_modules}

    # ------------------------------------------------------------------
    # CI v4 Push Dispatch & Webhook State Machine
    # ------------------------------------------------------------------

    def read_submission_files(self, submission_id: str, *, as_paths: bool = False) -> dict[str, bytes | Path]:
        with self._lock:
            row = self._conn.execute("SELECT files_json FROM submissions WHERE id = ?", (submission_id,)).fetchone()
            if not row:
                raise StoreError("submission_not_found", f"submission {submission_id!r} not found", status=404)
            file_records = json.loads(row["files_json"] or "[]")
        sub_dir = self.submissions_dir / submission_id
        out: dict[str, bytes | Path] = {}
        for rec in file_records:
            rel = str(rec.get("path") or "").strip()
            if not rel:
                continue
            p = policy.safe_join(sub_dir, rel)
            out[rel] = p if as_paths else p.read_bytes()
        return out

    def list_pending_ci_v4_jobs(self, *, limit: int = 16) -> list[dict[str, Any]]:
        with self._lock:
            rows = _queue_reads.pending_jobs(self._conn, now=int(time.time()), limit=max(1, min(64, int(limit))))
        return [_queue_reads.dispatch_item(row) for row in rows]

    def list_stale_ci_v4_jobs(self, *, stale_before: int, limit: int = 64) -> list[dict[str, Any]]:
        with self._lock:
            rows = _queue_reads.stale_dispatched_v4_jobs(
                self._conn,
                stale_before=int(stale_before),
                limit=max(1, min(256, int(limit))),
            )
        return [_queue_reads.stale_job_item(row) for row in rows]

    def mark_ci_v4_dispatched(self, job_id: str) -> str:
        now = int(time.time())
        with self._tx():
            self._conn.execute(
                """
                UPDATE jobs
                SET ci_v4_dispatched_at = ?,
                    ci_v4_attempts = ci_v4_attempts + 1,
                    ci_v4_last_error = '',
                    stage = CASE WHEN state = 'queued' THEN 'submitted_v4' ELSE stage END
                WHERE id = ? AND ci_backend = 'v4'
                """,
                (now, job_id),
            )
            row = self._conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return str(row["state"]) if row else ""

    def record_ci_v4_dispatch_error(self, job_id: str, error: str) -> None:
        now = int(time.time())
        with self._tx():
            # Compute the 5, 10, 20, 40, 60 second backoff against the same
            # row that is still eligible, even if a callback arrived first.
            self._conn.execute(
                f"""
                UPDATE jobs
                SET ci_v4_attempts = ci_v4_attempts + 1,
                    ci_v4_next_retry_at = ? + CASE ci_v4_attempts
                        WHEN 0 THEN 5 WHEN 1 THEN 10 WHEN 2 THEN 20 WHEN 3 THEN 40 ELSE 60 END,
                    ci_v4_last_error = CASE WHEN ci_v4_last_error LIKE '[paid dispatch uncertain] %'
                        THEN ci_v4_last_error ELSE ? END
                WHERE id = ? AND {_queue_reads.DISPATCHABLE_V4}
                """,
                (now, str(error)[:1000], job_id),
            )

    def nudge_waiting_ci_v4_assemblies(self) -> int:
        """Reset retry backoff on queued CI v4 assembly jobs waiting for premise merges."""
        with self._tx():
            cur = self._conn.execute(
                """
                UPDATE jobs
                SET ci_v4_next_retry_at = 0
                WHERE ci_backend = 'v4'
                  AND kind = 'assembly'
                  AND state = 'queued'
                  AND ci_v4_dispatched_at IS NULL
                  AND ci_v4_next_retry_at > 0
                """
            )
            return int(cur.rowcount or 0)

    def reject_ci_v4_dispatch(self, job_id: str, diagnostic: str, *, refund_verification: bool = False,
                              paid_conflict: bool = False) -> dict[str, Any] | None:
        now = int(time.time())
        post_commit_writes: list[tuple[Path, bytes | Path]] = []
        rebuild_index = False
        with self._tx():
            job = self._conn.execute("SELECT * FROM jobs WHERE id = ? AND ci_backend = 'v4'", (job_id,)).fetchone()
            if not job or job["state"] not in ("queued", "running"):
                return None
            if refund_verification:
                if (job["kind"] != "verify" or job["state"] != "queued" or job["ci_v4_dispatched_at"] is not None
                        or (not paid_conflict and (job["ci_v4_last_error"] or "").startswith("[paid dispatch uncertain] "))):
                    return None
                self._conn.execute("""
                    DELETE FROM main.point_redemptions
                    WHERE desk=? AND kind IN ('verification_extension', 'verification_priority') AND target=?
                """, (job["desk"], job_id))
            body = {"verdict": "rejected", "diagnostic": diagnostic, "manifest": {}, "elapsed_ms": 0}
            outcome, post_commit_writes, rebuild_index = self._complete_job_locked(job, body=body, now=now)
        if post_commit_writes or rebuild_index:
            for dest, data in post_commit_writes:
                if isinstance(data, Path):
                    atomic_copy_path(dest, data)
                else:
                    atomic_write_bytes(dest, data)
            if rebuild_index:
                self._rebuild_verified_index()
        if job["kind"] == "verify" and job["target_id"]:
            self.prune_submission_precompiled(str(job["target_id"]))
        return outcome

    def apply_ci_v4_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Idempotently ingest a CI v4 /events webhook callback."""
        event_id = str(payload.get("event_id") or "").strip()
        event_type = str(payload.get("event_type") or "").strip().lower()
        raw_job_id = str(payload.get("job_id") or "").strip()
        if not event_id or not raw_job_id or event_type not in ("running", "phase", "completed", "cancelled"):
            raise StoreError("invalid_webhook", "missing or invalid event_id, job_id, or event_type")

        sub_idx: int | None = None
        parent_job_id = raw_job_id
        m_sub = re.fullmatch(r"(.+)__s(\d+)", raw_job_id)
        if m_sub:
            parent_job_id = m_sub.group(1)
            sub_idx = int(m_sub.group(2))

        now = int(time.time())
        post_commit_writes: list[tuple[Path, bytes | Path]] = []
        rebuild_index = False
        cancelled_result: dict[str, Any] | None = None
        prune_sub_id = ""

        # Duplicates and unknown jobs are read-only. A fresh receipt still
        # counts as a write, even when the job is already terminal.
        recorded = False
        with self._tx(changed=lambda: recorded):
            dup = self._conn.execute("SELECT 1 FROM ci_v4_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup:
                return {"ok": True, "duplicate": True, "job_id": parent_job_id, "event_type": event_type}

            progress = event_type in ("running", "phase")
            child = sub_idx is not None
            job = _queue_reads.event_job(self._conn, parent_job_id, progress=progress, child=child)
            if not job:
                return {"ok": True, "ignored": True, "reason": "unknown_job", "job_id": parent_job_id}

            self._conn.execute(
                "INSERT INTO ci_v4_events(event_id, job_id, event_type, received_at) VALUES(?,?,?,?)",
                (event_id, raw_job_id, event_type, now),
            )
            recorded = True

            phase = str(payload.get("phase") or event_type).strip()[:64]
            if child:
                # Children have their own terminal states even while the parent is running.
                if job["kind"] != "check_statement" or (not progress and sub_idx >= (job["batch_size"] or 0)):
                    return {"ok": True, "ignored": True, "reason": "unknown_child", "job_id": parent_job_id}
                subresults = json.loads(job["ci_v4_subresults_json"] or "{}")
                if str(sub_idx) in subresults:
                    return {"ok": True, "ignored": True, "reason": "already_terminal", "job_id": parent_job_id}
            # CI leases count executions, not Web dispatch retries (ci_v4_attempts).
            # Siblings have independent counters. Legacy events may omit attempt.
            previous = job["attempts"]
            attempt = payload.get("attempt")
            if child or type(attempt) is not int or not 0 <= attempt <= 2**31 - 1:
                attempt = previous
            elif attempt < previous:
                return {"ok": True, "ignored": True, "reason": "stale_attempt", "job_id": parent_job_id}
            if not child and attempt == previous and progress and ci_v4.progress_regresses(job["stage"], phase):
                return {"ok": True, "ignored": True, "reason": "stale_phase", "job_id": parent_job_id}

            # Terminal state monotonicity: never regress completed/failed/cancelled jobs,
            # EXCEPT when an operator re-queues a job previously cancelled by the legacy
            # `task_already_resolved` rule (so concurrent proofs in the 1h reward pool can finish).
            if job["state"] in ("completed", "failed", "cancelled"):
                allow_requeued_recovery = False
                if job["state"] == "cancelled" and job["stage"] == "superseded" and event_type in ("running", "phase", "completed"):
                    sub_row = (
                        self._conn.execute("SELECT state, diagnostic FROM submissions WHERE id = ?", (job["target_id"],)).fetchone()
                        if job["kind"] == "verify"
                        else None
                    )
                    sub_diag = str((sub_row["diagnostic"] if sub_row else "") or "")
                    if sub_row and sub_row["state"] == "superseded" and (
                        "task_already_resolved" in sub_diag or "task already " in sub_diag
                    ):
                        allow_requeued_recovery = True
                        self._conn.execute(
                            "UPDATE jobs SET state='running', finished_at=NULL WHERE id=? AND state='cancelled'",
                            (parent_job_id,),
                        )
                        self._conn.execute(
                            "UPDATE submissions SET state='running', finished_at=NULL WHERE id=? AND state='superseded'",
                            (job["target_id"],),
                        )
                        job = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (parent_job_id,)).fetchone()
                if not allow_requeued_recovery:
                    out: dict[str, Any] = {
                        "ok": True,
                        "ignored": True,
                        "reason": "already_terminal",
                        "job_id": parent_job_id,
                    }
                    if job["state"] == "cancelled" and event_type in ("running", "phase"):
                        out["needs_remote_cancel"] = True
                        out["remote_job_id"] = raw_job_id
                    return out

            worker_id = str(payload.get("worker_id") or "").strip() or None

            if progress:
                # A single child is not an acknowledgement of the whole
                # batch. Its stable ID can be replayed if a later send fails.
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET state = 'running',
                        stage = ?, attempts = ?,
                        worker_id = COALESCE(?, worker_id),
                        started_at = COALESCE(started_at, ?),
                        ci_v4_dispatched_at = COALESCE(ci_v4_dispatched_at, ?),
                        ci_v4_subresults_json = COALESCE(ci_v4_subresults_json, ?)
                    WHERE id = ? AND state IN ('queued', 'running')
                    """,
                    (phase, attempt, worker_id, now, None if child else now, "{}" if child else None, parent_job_id),
                )
                if job["kind"] == "verify":
                    self._conn.execute(
                        "UPDATE submissions SET state='running', started_at=COALESCE(started_at, ?) WHERE id=? AND state='queued'",
                        (now, job["target_id"]),
                    )
                return {"ok": True, "job_id": parent_job_id, "event_type": event_type, "stage": phase}

            if event_type == "cancelled":
                diag = str(payload.get("diagnostic") or payload.get("phase_detail") or "").strip()[:4000]
                is_superseded = ("superseded" in diag) or ("task_already_resolved" in diag)
                target_stage = "superseded" if is_superseded else "cancelled"
                target_sub_state = "superseded" if is_superseded else "cancelled"
                self._conn.execute(
                    "UPDATE jobs SET state='cancelled', stage=?, attempts=?, finished_at=? "
                    "WHERE id=? AND state IN ('queued', 'running')",
                    (target_stage, attempt, now, parent_job_id),
                )
                if job["kind"] == "verify":
                    self._conn.execute(
                        """
                        UPDATE submissions
                        SET state=?, finished_at=?,
                            diagnostic=CASE WHEN ? != '' THEN ? ELSE diagnostic END
                        WHERE id=? AND state IN ('queued', 'running')
                        """,
                        (target_sub_state, now, diag, diag, job["target_id"]),
                    )
                    if self.three_db_lifecycle is not None:
                        from .bridge import queue_bound_job
                        queue_bound_job(self._conn, job, "cancelled", now)
                prune_sub_id = str(job["target_id"]) if job["kind"] == "verify" and job["target_id"] else ""
                cancelled_result = {"ok": True, "job_id": parent_job_id, "event_type": "cancelled"}
            else:
                # event_type == "completed"
                verdict = str(payload.get("verdict") or "").strip().lower()
                if verdict not in ("accepted", "rejected", "error"):
                    status_str = str(payload.get("status") or "").strip().lower()
                    verdict = status_str if status_str in ("accepted", "rejected", "error") else "error"
                diagnostic = str(payload.get("diagnostic") or "")
                error_code = str(payload.get("error_code") or "").strip()
                if error_code and error_code not in diagnostic:
                    diagnostic = f"[{error_code}] {diagnostic}".strip()
                manifest = payload.get("manifest") if isinstance(payload.get("manifest"), dict) else {}
                metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
                elapsed_ms = int(metrics.get("total_ms") or 0)

                # Multi-statement check_statement batch aggregation
                if child:
                    total_stmts = job["batch_size"]
                    subresults[str(sub_idx)] = {"verdict": verdict, "diagnostic": diagnostic, "error_code": error_code}
                    partial = verdict == "accepted" and len(subresults) < total_stmts
                    stage = f"checking {len(subresults)}/{total_stmts}" if partial else job["stage"]
                    self._conn.execute(
                        "UPDATE jobs SET ci_v4_subresults_json=?, worker_id=COALESCE(?, worker_id), "
                        "state=?, stage=? WHERE id=?",
                        (json.dumps(subresults, ensure_ascii=False), worker_id, "running" if partial else job["state"],
                         stage, parent_job_id),
                    )
                    if partial:
                        return {
                            "ok": True,
                            "job_id": parent_job_id,
                            "event_type": "completed",
                            "partial": True,
                            "checked": len(subresults),
                            "total": total_stmts,
                        }
                    # Only the child closing the batch needs the complete publish inputs.
                    job = self._conn.execute("SELECT * FROM jobs WHERE id=?", (parent_job_id,)).fetchone()
                    if verdict != "accepted":
                        agg_verdict = verdict
                        agg_diag = f"statement[{sub_idx}]: {diagnostic}".strip()
                    else:
                        verdicts = [str(v.get("verdict") or "error") for v in subresults.values()]
                        if all(v == "accepted" for v in verdicts):
                            agg_verdict = "accepted"
                            agg_diag = ""
                        elif any(v == "rejected" for v in verdicts):
                            agg_verdict = "rejected"
                            agg_diag = "; ".join(
                                f"statement[{k}]: {v.get('diagnostic', '')}"
                                for k, v in sorted(subresults.items())
                                if v.get("verdict") != "accepted"
                            )
                        else:
                            agg_verdict = "error"
                            agg_diag = diagnostic or "statement check error"
                    body = {
                        "verdict": agg_verdict,
                        "diagnostic": agg_diag,
                        "manifest": manifest,
                        "elapsed_ms": elapsed_ms,
                        "ci_v4_metrics": metrics,
                    }
                else:
                    if worker_id or attempt != previous:
                        self._conn.execute("UPDATE jobs SET worker_id=COALESCE(?, worker_id), attempts=? WHERE id=?",
                                           (worker_id, attempt, parent_job_id))
                    body = {
                        "verdict": verdict,
                        "diagnostic": diagnostic,
                        "manifest": manifest,
                        "elapsed_ms": elapsed_ms,
                        "ci_v4_metrics": metrics,
                        "error_code": error_code or None,
                    }

                outcome, post_commit_writes, rebuild_index = self._complete_job_locked(job, body=body, now=now)
                if job["kind"] == "verify" and job["target_id"] and outcome.get("verdict") != "accepted":
                    prune_sub_id = str(job["target_id"])

        if cancelled_result is not None:
            if prune_sub_id:
                self.prune_submission_precompiled(prune_sub_id)
            return cancelled_result

        if post_commit_writes or rebuild_index:
            for dest, data in post_commit_writes:
                if isinstance(data, Path):
                    atomic_copy_path(dest, data)
                else:
                    atomic_write_bytes(dest, data)
            if rebuild_index:
                self._rebuild_verified_index()
        if prune_sub_id:
            self.prune_submission_precompiled(prune_sub_id)

        return {"ok": True, **outcome}

    def prune_submission_precompiled(self, submission_id: str) -> int:
        """Delete ephemeral precompiled Lean artifacts (.olean*, .ilean) for a terminal submission."""
        sub_id = str(submission_id or "").strip()
        if not sub_id:
            return 0
        try:
            sub_dir = policy.safe_join(self.submissions_dir, sub_id)
        except ValueError:
            return 0
        if not sub_dir.is_dir():
            return 0
        reclaimed = 0
        for root, dirs, files in os.walk(sub_dir, topdown=False):
            root_p = Path(root)
            for fname in files:
                if fname.endswith(PRECOMPILED_ARTIFACT_SUFFIXES):
                    fp = root_p / fname
                    try:
                        size = fp.stat().st_size
                        fp.unlink()
                        reclaimed += size
                    except OSError:
                        pass
            if root_p != sub_dir:
                try:
                    root_p.rmdir()
                except OSError:
                    pass
        return reclaimed

    def prune_terminal_submission_dirs(
        self,
        *,
        failed_retention_seconds: int | None = None,
        olean_retention_seconds: int = 3600,
        limit: int = 500,
    ) -> dict[str, int]:
        """Reclaim disk under submissions/ for confirmed terminal submissions without touching active jobs."""
        if failed_retention_seconds is None:
            raw = os.getenv("GOLDBACH_SUBMISSION_GC_RETENTION_SECONDS", str(DEFAULT_FAILED_SUBMISSION_GC_RETENTION_SECONDS))
            try:
                failed_retention_seconds = int(raw)
            except ValueError:
                failed_retention_seconds = DEFAULT_FAILED_SUBMISSION_GC_RETENTION_SECONDS
        else:
            failed_retention_seconds = int(failed_retention_seconds)

        stats = {"scanned": 0, "dirs_removed": 0, "olean_bytes_reclaimed": 0, "dir_bytes_reclaimed": 0}
        if not self.submissions_dir.is_dir():
            return stats

        candidates: list[str] = []
        try:
            with os.scandir(self.submissions_dir) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        candidates.append(entry.name)
        except OSError:
            return stats
        if not candidates:
            return stats

        now = int(time.time())
        failed_cutoff = now - failed_retention_seconds
        olean_cutoff = now - max(0, int(olean_retention_seconds))
        max_removals = max(1, int(limit))

        for start in range(0, len(candidates), 200):
            if stats["dirs_removed"] >= max_removals:
                break
            batch = candidates[start:start + 200]
            marks = ",".join("?" for _ in batch)
            with self._read_core(short=False) as db:
                sub_rows = db.execute(
                    f"""
                    SELECT id, state, files_json, COALESCE(finished_at, created_at) AS done_at
                    FROM submissions
                    WHERE id IN ({marks})
                    """,
                    batch,
                ).fetchall()
                active_ids = {
                    str(r[0])
                    for r in db.execute(
                        f"SELECT DISTINCT target_id FROM jobs WHERE target_id IN ({marks}) AND state IN ('queued', 'running')",
                        batch,
                    ).fetchall()
                    if r[0]
                }

            for row in sub_rows:
                sub_id = str(row["id"])
                if sub_id in active_ids:
                    continue
                stats["scanned"] += 1
                state = str(row["state"] or "")
                done_at = int(row["done_at"] or 0)
                if state in TERMINAL_FAILED_SUBMISSION_STATES:
                    if failed_retention_seconds >= 0 and done_at <= failed_cutoff:
                        try:
                            sub_dir = policy.safe_join(self.submissions_dir, sub_id)
                        except ValueError:
                            continue
                        if sub_dir.is_dir():
                            dir_bytes = 0
                            for rpath, _, fnames in os.walk(sub_dir):
                                for fn in fnames:
                                    try:
                                        dir_bytes += (Path(rpath) / fn).stat().st_size
                                    except OSError:
                                        pass
                            try:
                                shutil.rmtree(sub_dir)
                                stats["dirs_removed"] += 1
                                stats["dir_bytes_reclaimed"] += dir_bytes
                            except OSError:
                                pass
                        if stats["dirs_removed"] >= max_removals:
                            break
                    elif done_at <= olean_cutoff:
                        files_raw = str(row["files_json"] or "")
                        if ".olean" in files_raw or ".ilean" in files_raw:
                            stats["olean_bytes_reclaimed"] += self.prune_submission_precompiled(sub_id)
                elif state == "accepted" and done_at <= olean_cutoff:
                    files_raw = str(row["files_json"] or "")
                    if ".olean" in files_raw or ".ilean" in files_raw:
                        stats["olean_bytes_reclaimed"] += self.prune_submission_precompiled(sub_id)
        return stats

    def archived_proof_desks(self, modules: list[str]) -> set[str]:
        """Resolve entry and helper ownership from persisted proofs, never webhook desk hints."""
        desks = set()
        with self._lock:
            for start in range(0, len(modules), 500):
                batch = modules[start:start + 500]
                marks = ",".join("?" for _ in batch)
                desks.update(row[0] for row in self._conn.execute(
                    f"SELECT DISTINCT desk FROM verified_proofs WHERE module IN ({marks})", batch
                ))
        return desks

    def apply_ci_v4_archived(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Idempotently ingest a CI v4 /archived webhook callback."""
        event_id = str(payload.get("event_id") or "").strip()
        job_id = str(payload.get("job_id") or "").strip()
        module = str(payload.get("module") or "").strip()
        archive_status = str(payload.get("archive_status") or "").strip().lower()
        if not event_id or not job_id or not module or archive_status not in ("archived", "conflict"):
            raise StoreError("invalid_webhook", "missing or invalid archive webhook fields")

        now = int(time.time())
        recorded = False
        with self._tx(changed=lambda: recorded):
            dup = self._conn.execute("SELECT 1 FROM ci_v4_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup:
                return {"ok": True, "duplicate": True, "module": module, "entries": []}
            self._conn.execute(
                "INSERT INTO ci_v4_events(event_id, job_id, event_type, received_at) VALUES(?,?,?,?)",
                (event_id, job_id, f"archive:{archive_status}", now),
            )
            recorded = True

            if self.three_db_lifecycle is not None:
                if archive_status == "conflict":
                    self._audit_locked("proof.archive_conflict", "ci-v4", module,
                                       {"job_id": job_id, "error": str(payload.get("error") or "")[:500]})
                    return {"ok": True, "archive_status": "conflict", "module": module, "entries": []}
                from .three_db import archive_job
                return archive_job(self, job_id, module, payload, now)

        if archive_status != "archived":
            with self._tx():
                self._audit_locked(
                    "proof.archive_conflict",
                    "ci-v4",
                    module,
                    {"job_id": job_id, "error": str(payload.get("error") or "")[:500]},
                )
            return {"ok": True, "archive_status": "conflict", "module": module, "entries": []}

        commit_sha = str(payload.get("commit_sha") or "").strip().lower()
        pr_url = str(payload.get("pr_url") or "").strip()
        with self._lock:
            helper_rows = self._conn.execute(
                "SELECT module FROM verified_proofs WHERE (module = ? OR module LIKE ?) ORDER BY module ASC",
                (module, module + ".%"),
            ).fetchall()
        modules_to_mark = [r["module"] for r in helper_rows] or [module]
        if module not in modules_to_mark:
            modules_to_mark.insert(0, module)
        entries = [{"module": m, "commit_sha": commit_sha, "pr_url": pr_url} for m in modules_to_mark]
        out = self.mark_proofs_archived(entries, actor_handle="ci-v4")
        return {"ok": True, "archive_status": "archived", "module": module, "entries": entries, **out}

    # ------------------------------------------------------------------
    # Rankings, Workers & Overview
    # ------------------------------------------------------------------

    def list_workers(self) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            rows = [dict(r) for r in self._conn.execute("SELECT * FROM workers ORDER BY worker_id ASC").fetchall()]
        out = []
        for d in rows:
            d["capabilities"] = json.loads(d.pop("capabilities_json") or "[]")
            d["meta"] = json.loads(d.pop("meta_json") or "{}")
            d["online"] = (now - int(d["last_seen_at"])) <= 180
            d["status"] = "online" if d["online"] else "stale"
            out.append(d)
        return out

    def rankings(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            lim = max(1, min(200, int(limit)))
            if _conn_has_hard_flag_tables(self._conn):
                rows = self._conn.execute(
                    """
                    WITH entries AS (
                        SELECT handle, points_awarded AS points, 1 AS accepted_count
                        FROM submissions
                        WHERE state = 'accepted'
                        UNION ALL
                        SELECT flagger_handle AS handle, points_awarded AS points, 0 AS accepted_count
                        FROM task_hard_flags
                        WHERE status = 'approved' AND points_awarded > 0
                    )
                    SELECT handle,
                           SUM(points) AS points,
                           SUM(accepted_count) AS accepted_count
                    FROM entries
                    GROUP BY handle
                    HAVING SUM(points) > 0 OR SUM(accepted_count) > 0
                    ORDER BY points DESC, accepted_count DESC, handle ASC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT handle,
                           SUM(points_awarded) AS points,
                           COUNT(*) AS accepted_count
                    FROM submissions
                    WHERE state = 'accepted'
                    GROUP BY handle
                    ORDER BY points DESC, accepted_count DESC, handle ASC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            return [dict(r) for r in rows]

    def _cp_contributor_points_on_conn(self, db: Any, handle: str) -> int:
        norm = str(handle or "").strip().lower()
        if not norm:
            return 0
        row = db.execute(
            """
            SELECT COALESCE(SUM(points_awarded), 0) AS pts
            FROM submissions
            WHERE state = 'accepted' AND lower(handle) = ?
            """,
            (norm,),
        ).fetchone()
        pts = int(row["pts"] or 0) if row else 0
        if _conn_has_hard_flag_tables(db):
            hf_row = db.execute(
                """
                SELECT COALESCE(SUM(points_awarded), 0) AS pts
                FROM task_hard_flags
                WHERE status = 'approved' AND points_awarded > 0 AND lower(flagger_handle) = ?
                """,
                (norm,),
            ).fetchone()
            pts += int(hf_row["pts"] or 0) if hf_row else 0
        return max(0, pts)

    def _get_contributor_total_points_locked(self, *, handle: str = "", github_uid: int | None = None) -> int:
        cp_pts = self._cp_contributor_points_on_conn(self._conn, handle)
        desk_pts = 0
        if self.contributor_points_fn is not None:
            try:
                desk_pts = max(0, int(self.contributor_points_fn(handle, github_uid) or 0))
            except Exception:
                LOG.warning("contributor_points_fn failed inside _get_contributor_total_points_locked", exc_info=True)
                desk_pts = 0
        return max(cp_pts, desk_pts)

    def get_contributor_total_points(self, *, handle: str = "", github_uid: int | None = None) -> int:
        with self._read_core(short=True) as db:
            cp_pts = self._cp_contributor_points_on_conn(db, handle)
        desk_pts = 0
        if self.contributor_points_fn is not None:
            try:
                desk_pts = max(0, int(self.contributor_points_fn(handle, github_uid) or 0))
            except Exception:
                LOG.warning("contributor_points_fn failed inside get_contributor_total_points", exc_info=True)
                desk_pts = 0
        return max(cp_pts, desk_pts)

    # ------------------------------------------------------------------
    # Ultra-Hard Problem Flags & Review Workflow
    # ------------------------------------------------------------------

    @staticmethod
    def hard_flag_identity_key(
        *,
        github_uid: int | None = None,
        actor_id: int | None = None,
        handle: str = "",
    ) -> str:
        if isinstance(github_uid, int) and github_uid > 0:
            return f"github:{github_uid}"
        if isinstance(actor_id, int) and actor_id > 0:
            return f"actor:{actor_id}"
        norm = str(handle or "").strip().lower()
        if not norm:
            raise StoreError("auth_required", "authenticated contributor identity required", status=401)
        return f"handle:{norm}"

    @staticmethod
    def format_hard_flag_public(row: sqlite3.Row | dict[str, Any], *, resolved: bool = False) -> dict[str, Any]:
        status = str(row["status"])
        pending = status == "pending_review"
        if pending:
            label = "超难题（待审核）"
            label_en = "Ultra-Hard (Pending Review)"
        elif status == "approved" and resolved:
            label = "曾标为超难题（已攻克）"
            label_en = "Previously Flagged Ultra-Hard (Solved)"
        else:
            label = "超难题"
            label_en = "Ultra-Hard"
        return {
            "flag_id": int(row["id"]),
            "task_id": str(row["task_id"]),
            "desk": str(row["desk"]),
            "status": status,
            "pending_review": pending,
            "label": label,
            "label_en": label_en,
            "reason_short": str(row["reason_short"]),
            "flagged_by": str(row["flagger_handle"]),
            "model": str(row["model"]),
            "harness": str(row["harness"] or ""),
            "created_at": int(row["created_at"]),
            "reviewed_at": row["reviewed_at"],
        }

    @classmethod
    def format_hard_flag_review(cls, row: sqlite3.Row | dict[str, Any], *, resolved: bool = False) -> dict[str, Any]:
        base = cls.format_hard_flag_public(row, resolved=resolved)
        base.update(
            {
                "evidence": str(row["evidence"] or ""),
                "flagger_identity": str(row["flagger_identity"]),
                "flagger_actor_id": row["flagger_actor_id"],
                "flagger_github_uid": row["flagger_github_uid"],
                "source_channel": str(row["source_channel"] or "api"),
                "reviewed_by_actor": row["reviewed_by_actor"],
                "reviewed_by_handle": str(row["reviewed_by_handle"] or ""),
                "review_note": str(row["review_note"] or ""),
                "points_awarded": int(row["points_awarded"] or 0),
                "point_adjustment_id": row["point_adjustment_id"],
                "points_awarded_at": row["points_awarded_at"],
            }
        )
        return base

    def _active_hard_flags_map(
        self,
        *,
        desk: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        clauses = ["f.status IN ('pending_review', 'approved')"]
        params: list[Any] = []
        if desk:
            clauses.append("f.desk = ?")
            params.append(desk)
        if task_id:
            clauses.append("f.task_id = ?")
            params.append(task_id)
        with self._read_core(short=bool(task_id)) as db:
            if not _conn_has_hard_flag_tables(db):
                return {}
            rows = db.execute(
                f"""
                SELECT {', '.join('f.' + key for key in _task_reads.PUBLIC_FLAG_FIELDS)}, t.status AS task_status
                FROM task_hard_flags f
                LEFT JOIN tasks t ON t.id = f.task_id
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            resolved = row["task_status"] in ("proved", "refuted")
            out[str(row["task_id"])] = self.format_hard_flag_public(row, resolved=resolved)
        return out

    def active_hard_flags_for_desk(self, desk: str) -> dict[str, dict[str, Any]]:
        return self._active_hard_flags_map(desk=desk)

    def active_hard_flag_for_task(self, task_id: str) -> dict[str, Any] | None:
        if not task_id:
            return None
        return self._active_hard_flags_map(task_id=task_id).get(task_id)

    def _supersede_pending_hard_flags_locked(self, task_id: str, now: int) -> int:
        if not self._has_hard_flag_tables_locked():
            return 0
        cur = self._conn.execute(
            """
            UPDATE task_hard_flags
            SET status = 'superseded_solved',
                review_note = CASE WHEN review_note = '' THEN 'auto: task resolved before review' ELSE review_note END,
                reviewed_at = COALESCE(reviewed_at, ?)
            WHERE task_id = ? AND status = 'pending_review'
            """,
            (now, task_id),
        )
        return int(cur.rowcount or 0)

    def supersede_pending_hard_flags(self, task_id: str) -> int:
        """Mark any pending hard-flag on a newly solved/refuted task as superseded_solved."""
        if not task_id:
            return 0
        now = int(time.time())
        with self._tx():
            return self._supersede_pending_hard_flags_locked(task_id, now)

    def _find_revoked_permission_locked(
        self,
        *,
        identity_key: str,
        handle: str,
        actor_id: int | None = None,
        github_uid: int | None = None,
    ) -> sqlite3.Row | None:
        if not self._has_hard_flag_tables_locked():
            return None
        clauses = ["identity_key = ?"]
        params: list[Any] = [identity_key]
        if isinstance(github_uid, int) and github_uid > 0:
            clauses.append("(github_uid IS NOT NULL AND github_uid = ?)")
            params.append(github_uid)
        if isinstance(actor_id, int) and actor_id > 0:
            clauses.append("(actor_id IS NOT NULL AND actor_id = ?)")
            params.append(actor_id)
        if handle:
            clauses.append("LOWER(handle) = LOWER(?)")
            params.append(handle)
        return self._conn.execute(
            f"""
            SELECT * FROM actor_hard_flag_permissions
            WHERE can_flag = 0 AND ({' OR '.join(clauses)})
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            params,
        ).fetchone()

    def _count_pending_flags_locked(
        self,
        *,
        identity_key: str,
        handle: str,
        github_uid: int | None = None,
    ) -> int:
        if not self._has_hard_flag_tables_locked():
            return 0
        clauses = ["flagger_identity = ?"]
        params: list[Any] = [identity_key]
        if isinstance(github_uid, int) and github_uid > 0:
            clauses.append("(flagger_github_uid IS NOT NULL AND flagger_github_uid = ?)")
            params.append(github_uid)
        if handle:
            clauses.append("LOWER(flagger_handle) = LOWER(?)")
            params.append(handle)
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) FROM task_hard_flags
            WHERE status = 'pending_review' AND ({' OR '.join(clauses)})
            """,
            params,
        ).fetchone()
        return int(row[0] if row else 0)

    def get_hard_flag_permission(self, identity: dict[str, Any]) -> dict[str, Any]:
        handle = str(identity.get("handle") or "").strip()
        actor_id = identity.get("actor_id")
        github_uid = identity.get("github_uid")
        identity_key = str(identity.get("identity_key") or "").strip() or self.hard_flag_identity_key(
            github_uid=github_uid,
            actor_id=actor_id,
            handle=handle,
        )
        with self._lock:
            pending_count = self._count_pending_flags_locked(
                identity_key=identity_key, handle=handle, github_uid=github_uid
            )
            revoked = self._find_revoked_permission_locked(
                identity_key=identity_key, handle=handle, actor_id=actor_id, github_uid=github_uid
            )
            perm_row = revoked
            if perm_row is None and self._has_hard_flag_tables_locked():
                perm_row = self._conn.execute(
                    "SELECT * FROM actor_hard_flag_permissions WHERE identity_key = ? OR LOWER(handle) = LOWER(?) ORDER BY updated_at DESC LIMIT 1",
                    (identity_key, handle),
                ).fetchone()
            can_flag = revoked is None
            return {
                "authenticated": True,
                "identity_key": identity_key,
                "handle": handle,
                "can_flag": can_flag,
                "pending_count": pending_count,
                "max_pending": policy.HARD_FLAG_MAX_PENDING_PER_USER,
                "revoke_count": int(perm_row["revoke_count"]) if perm_row else 0,
                "revoked_flag_id": perm_row["revoked_flag_id"] if revoked else None,
                "revoked_by_handle": str(perm_row["revoked_by_handle"] or "") if revoked else "",
                "revoked_reason": str(perm_row["revoked_reason"] or "") if revoked else "",
                "revoked_at": perm_row["revoked_at"] if revoked else None,
                "restored_by_handle": str(perm_row["restored_by_handle"] or "") if perm_row else "",
                "restored_note": str(perm_row["restored_note"] or "") if perm_row else "",
                "restored_at": perm_row["restored_at"] if perm_row else None,
            }

    def create_hard_flag(
        self,
        *,
        task_id: str,
        reason_short: Any,
        model: Any,
        evidence: Any = "",
        harness: str = "",
        source_channel: str = "api",
        flagger: dict[str, Any],
    ) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        if not tid:
            raise StoreError("missing_task_id", "task_id is required", status=400)
        try:
            clean_reason = policy.validate_hard_flag_reason(reason_short)
        except ValueError as exc:
            raise StoreError("invalid_hard_flag_reason", str(exc), status=400) from exc
        try:
            clean_evidence = policy.validate_hard_flag_evidence(evidence)
        except ValueError as exc:
            raise StoreError("invalid_hard_flag_evidence", str(exc), status=400) from exc
        try:
            clean_model = policy.normalize_hard_flag_model(model)
        except ValueError as exc:
            raise StoreError("invalid_model", str(exc), status=400) from exc

        clean_harness = " ".join(str(harness or "").strip().lower().split())[:64]
        channel = str(source_channel or "api").strip().lower()
        if channel not in policy.HARD_FLAG_SOURCE_CHANNELS:
            channel = "api"

        handle = str(flagger.get("handle") or "").strip()
        actor_id = flagger.get("actor_id")
        github_uid = flagger.get("github_uid")
        if not handle:
            raise StoreError("auth_required", "authenticated contributor handle is required", status=401)
        identity_key = str(flagger.get("identity_key") or "").strip() or self.hard_flag_identity_key(
            github_uid=github_uid,
            actor_id=actor_id,
            handle=handle,
        )

        now = int(time.time())
        with self._tx():
            self._ensure_hard_flag_tables_locked()
            revoked = self._find_revoked_permission_locked(
                identity_key=identity_key,
                handle=handle,
                actor_id=actor_id,
                github_uid=github_uid,
            )
            if revoked is not None:
                raise StoreError(
                    "hard_flag_permission_revoked",
                    "您的超难题标记权因审核未通过已被收回，请联系管理员人工申请补回标记权。",
                    status=403,
                    details={
                        "revoked_flag_id": revoked["revoked_flag_id"],
                        "revoked_reason": revoked["revoked_reason"],
                        "revoked_at": revoked["revoked_at"],
                        "contact_admin": True,
                    },
                )

            task = self._conn.execute(
                """
                SELECT t.*, d.visibility AS desk_visibility
                FROM tasks t JOIN desks d ON d.slug = t.desk
                WHERE t.id = ?
                """,
                (tid,),
            ).fetchone()
            if not task or task["visibility"] != "public" or task["desk_visibility"] != "public":
                raise StoreError("task_not_found", f"task {tid!r} not found", status=404)

            live_status = task["status"]
            if live_status == "open" and self.desk_task_status is not None:
                live_status = self.desk_task_status(task)
            if live_status != "open":
                raise StoreError(
                    "task_not_open",
                    f"task {tid!r} is {live_status} and cannot be flagged as ultra-hard",
                    status=409,
                )

            existing = self._conn.execute(
                "SELECT * FROM task_hard_flags WHERE task_id = ? AND status IN ('pending_review', 'approved') LIMIT 1",
                (tid,),
            ).fetchone()
            if existing is not None:
                raise StoreError(
                    "task_already_flagged",
                    f"task {tid!r} is already flagged as ultra-hard ({existing['status']})",
                    status=409,
                    details={"hard_flag": self.format_hard_flag_public(existing)},
                )

            pending_count = self._count_pending_flags_locked(
                identity_key=identity_key, handle=handle, github_uid=github_uid
            )
            if pending_count >= policy.HARD_FLAG_MAX_PENDING_PER_USER:
                raise StoreError(
                    "pending_quota_exceeded",
                    f"每人最多同时保有 {policy.HARD_FLAG_MAX_PENDING_PER_USER} 个待审核超难题标记，请等待当前标记审核完成后再标。",
                    status=409,
                    details={
                        "pending_count": pending_count,
                        "max_pending": policy.HARD_FLAG_MAX_PENDING_PER_USER,
                    },
                )

            prev_rejected = self._conn.execute(
                """
                SELECT id FROM task_hard_flags
                WHERE task_id = ? AND status = 'rejected'
                  AND (flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?))
                LIMIT 1
                """,
                (tid, identity_key, handle),
            ).fetchone()
            if prev_rejected is not None:
                raise StoreError(
                    "previously_rejected_for_task",
                    f"you previously had a hard-flag rejected on task {tid!r} and cannot re-flag the same task",
                    status=409,
                )

            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO task_hard_flags(
                        task_id, desk, status, reason_short, evidence,
                        flagger_identity, flagger_actor_id, flagger_handle, flagger_github_uid,
                        model, harness, source_channel, created_at
                    ) VALUES (?, ?, 'pending_review', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        task["desk"],
                        clean_reason,
                        clean_evidence,
                        identity_key,
                        actor_id,
                        handle,
                        github_uid,
                        clean_model,
                        clean_harness,
                        channel,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise StoreError(
                    "task_already_flagged",
                    f"task {tid!r} is already flagged as ultra-hard",
                    status=409,
                ) from exc

            flag_id = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (flag_id,)).fetchone()
            self._audit_locked(
                "hard_flag.created",
                handle,
                tid,
                {
                    "flag_id": flag_id,
                    "desk": task["desk"],
                    "reason_short": clean_reason,
                    "model": clean_model,
                    "harness": clean_harness,
                    "source_channel": channel,
                },
            )
            return {
                "flag_id": flag_id,
                "task_id": tid,
                "desk": str(task["desk"]),
                "hard_flag": self.format_hard_flag_public(row),
            }

    def list_hard_flags(
        self,
        *,
        status: str = "pending_review",
        desk: str | None = None,
        task_id: str | None = None,
        flagger_handle: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_review_details: bool = False,
    ) -> dict[str, Any]:
        req_status = str(status or "pending_review").strip().lower()
        valid_statuses = {"pending_review", "approved", "rejected", "superseded_solved", "revoked", "active", "all"}
        if req_status not in valid_statuses:
            raise StoreError("invalid_status", f"invalid status {req_status!r}")
        if not include_review_details and req_status not in ("pending_review", "approved", "active"):
            raise StoreError("forbidden", "viewing non-active hard flags requires publish or admin scope", status=403)
        lim = max(1, min(200, int(limit)))
        off = max(0, int(offset))
        with self._lock:
            if not self._has_hard_flag_tables_locked():
                return {"total": 0, "limit": lim, "offset": off, "flags": []}
            clauses: list[str] = []
            params: list[Any] = []
            if req_status == "active":
                clauses.append("f.status IN ('pending_review', 'approved')")
            elif req_status != "all":
                clauses.append("f.status = ?")
                params.append(req_status)
            if desk:
                clauses.append("f.desk = ?")
                params.append(desk.strip())
            if task_id:
                clauses.append("f.task_id = ?")
                params.append(task_id.strip())
            if flagger_handle:
                clauses.append("LOWER(f.flagger_handle) = LOWER(?)")
                params.append(flagger_handle.strip())
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            total = int(
                self._conn.execute(f"SELECT COUNT(*) FROM task_hard_flags f {where}", params).fetchone()[0]
            )
            order = "f.created_at ASC, f.id ASC" if req_status == "pending_review" else "f.created_at DESC, f.id DESC"
            rows = self._conn.execute(
                f"""
                SELECT f.*, t.status AS task_status, t.metadata_json AS task_meta_json,
                       t.statement AS task_statement, t.points_base AS task_points_base
                FROM task_hard_flags f
                LEFT JOIN tasks t ON t.id = f.task_id
                {where}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                [*params, lim, off],
            ).fetchall()

            flags: list[dict[str, Any]] = []
            for row in rows:
                resolved = row["task_status"] in ("proved", "refuted")
                if include_review_details:
                    item = self.format_hard_flag_review(row, resolved=resolved)
                    meta = json.loads(row["task_meta_json"] or "{}") if row["task_meta_json"] else {}
                    stmt = str(row["task_statement"] or "")
                    sub_counts = self._conn.execute(
                        """
                        SELECT COUNT(*) AS total,
                               SUM(CASE WHEN state = 'rejected' THEN 1 ELSE 0 END) AS rejected
                        FROM submissions WHERE task_id = ?
                        """,
                        (row["task_id"],),
                    ).fetchone()
                    fstats = self._conn.execute(
                        """
                        SELECT COUNT(*) AS total,
                               SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                               SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected,
                               SUM(CASE WHEN status = 'pending_review' THEN 1 ELSE 0 END) AS pending
                        FROM task_hard_flags
                        WHERE flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?)
                        """,
                        (row["flagger_identity"], row["flagger_handle"]),
                    ).fetchone()
                    item["task_summary"] = {
                        "id": str(row["task_id"]),
                        "desk": str(row["desk"]),
                        "status": str(row["task_status"] or "unknown"),
                        "plain_statement": meta.get("plain_statement", {}),
                        "statement_preview": stmt if len(stmt) <= 240 else stmt[:239].rstrip() + "…",
                        "submissions_total": int(sub_counts["total"] or 0),
                        "submissions_rejected": int(sub_counts["rejected"] or 0),
                    }
                    item["flagger_stats"] = {
                        "total": int(fstats["total"] or 0),
                        "approved": int(fstats["approved"] or 0),
                        "rejected": int(fstats["rejected"] or 0),
                        "pending": int(fstats["pending"] or 0),
                    }
                else:
                    item = self.format_hard_flag_public(row, resolved=resolved)
                flags.append(item)
            return {"total": total, "limit": lim, "offset": off, "flags": flags}

    def get_hard_flag(self, flag_id: int) -> dict[str, Any]:
        fid = int(flag_id)
        with self._lock:
            if not self._has_hard_flag_tables_locked():
                raise StoreError("hard_flag_not_found", f"hard flag {fid} not found", status=404)
            row = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
            if not row:
                raise StoreError("hard_flag_not_found", f"hard flag {fid} not found", status=404)
            task_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
            resolved = bool(task_row and task_row["status"] in ("proved", "refuted"))
            item = self.format_hard_flag_review(row, resolved=resolved)
            if task_row is not None:
                meta = json.loads(task_row["metadata_json"] or "{}")
                item["task"] = {
                    "id": task_row["id"],
                    "desk": task_row["desk"],
                    "route_id": task_row["route_id"],
                    "status": task_row["status"],
                    "visibility": task_row["visibility"] if "visibility" in task_row.keys() else "public",
                    "statement": task_row["statement"],
                    "plain_statement": meta.get("plain_statement", {}),
                    "brief": meta.get("brief", {}),
                    "depends_on": json.loads(task_row["depends_on_json"] or "[]"),
                    "imports": json.loads(task_row["imports_json"] or "[]"),
                    "points": self._task_points(task_row),
                    "role": meta.get("role", "lemma"),
                }
            else:
                item["task"] = None
            recent_subs = [
                {
                    "id": s["id"],
                    "handle": s["handle"],
                    "kind": s["kind"],
                    "state": s["state"],
                    "model": s["model"],
                    "diagnostic": str(s["diagnostic"] or "")[:400],
                    "created_at": s["created_at"],
                }
                for s in self._conn.execute(
                    """
                    SELECT id, handle, kind, state, model, diagnostic, created_at
                    FROM submissions
                    WHERE task_id = ?
                    ORDER BY created_at DESC
                    LIMIT 10
                    """,
                    (row["task_id"],),
                ).fetchall()
            ]
            item["recent_submissions"] = recent_subs
            fstats = self._conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                       SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected,
                       SUM(CASE WHEN status = 'pending_review' THEN 1 ELSE 0 END) AS pending
                FROM task_hard_flags
                WHERE flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?)
                """,
                (row["flagger_identity"], row["flagger_handle"]),
            ).fetchone()
            revoked = self._find_revoked_permission_locked(
                identity_key=row["flagger_identity"],
                handle=row["flagger_handle"],
                actor_id=row["flagger_actor_id"],
                github_uid=row["flagger_github_uid"],
            )
            item["flagger_stats"] = {
                "total": int(fstats["total"] or 0),
                "approved": int(fstats["approved"] or 0),
                "rejected": int(fstats["rejected"] or 0),
                "pending": int(fstats["pending"] or 0),
                "can_flag": revoked is None,
            }
            return item

    def review_hard_flag(
        self,
        flag_id: int,
        *,
        decision: str,
        review_note: Any = "",
        reviewer: dict[str, Any],
    ) -> dict[str, Any]:
        fid = int(flag_id)
        dec = str(decision or "").strip().lower()
        if dec not in ("approve", "reject"):
            raise StoreError("invalid_decision", "decision must be 'approve' or 'reject'", status=400)
        try:
            clean_note = policy.validate_hard_flag_review_note(review_note, required=(dec == "reject"))
        except ValueError as exc:
            raise StoreError("invalid_review_note", str(exc), status=400) from exc

        reviewer_handle = str(reviewer.get("handle") or "").strip()
        reviewer_actor_id = reviewer.get("actor_id")
        is_admin = "admin" in set(reviewer.get("scopes") or ())
        now = int(time.time())
        superseded_conflict = False

        with self._tx():
            self._ensure_hard_flag_tables_locked()
            row = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
            if not row:
                raise StoreError("hard_flag_not_found", f"hard flag {fid} not found", status=404)

            target_status = "approved" if dec == "approve" else "rejected"
            if row["status"] == target_status and str(row["reviewed_by_handle"] or "").casefold() == reviewer_handle.casefold():
                return {
                    "idempotent": True,
                    "decision": dec,
                    "flag": self.format_hard_flag_review(row),
                    "points_awarded": int(row["points_awarded"] or 0),
                    "permission_revoked": dec == "reject",
                    "desk": str(row["desk"]),
                    "task_id": str(row["task_id"]),
                    "_credit_legacy_desk": False,
                }
            if row["status"] != "pending_review":
                raise StoreError(
                    "flag_already_reviewed",
                    f"hard flag {fid} is already in status {row['status']!r}",
                    status=409,
                    details={"status": row["status"]},
                )

            if not is_admin:
                same_handle = reviewer_handle.casefold() == str(row["flagger_handle"]).casefold()
                same_actor = (
                    reviewer_actor_id is not None
                    and row["flagger_actor_id"] is not None
                    and int(reviewer_actor_id) == int(row["flagger_actor_id"])
                )
                if same_handle or same_actor:
                    raise StoreError(
                        "self_review_forbidden",
                        "reviewers cannot review their own ultra-hard problem flag",
                        status=403,
                    )

            task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
            live_status = task["status"] if task else "closed"
            if task is not None and live_status == "open" and self.desk_task_status is not None:
                live_status = self.desk_task_status(task)
            if live_status != "open":
                self._conn.execute(
                    """
                    UPDATE task_hard_flags
                    SET status = 'superseded_solved',
                        reviewed_by_actor = ?,
                        reviewed_by_handle = ?,
                        review_note = ?,
                        reviewed_at = ?
                    WHERE id = ?
                    """,
                    (
                        reviewer_actor_id,
                        reviewer_handle,
                        clean_note or f"task already {live_status} before review",
                        now,
                        fid,
                    ),
                )
                self._audit_locked(
                    "hard_flag.superseded",
                    reviewer_handle,
                    str(row["task_id"]),
                    {"flag_id": fid, "task_status": live_status},
                )
                superseded_conflict = True
            elif dec == "approve":
                points = policy.HARD_FLAG_REWARD_POINTS
                run_id = -(policy.HARD_FLAG_RUN_ID_BASE + fid)
                adj_reason = f"hard_flag:{fid}:approved"
                adj_id: int | None = None
                if self.three_db_lifecycle is not None:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES (?, 'point_adjustments', 0)",
                        (row["desk"],),
                    )
                    seq = self._conn.execute(
                        """
                        UPDATE desk_sequences SET last_id = last_id + 1
                        WHERE desk = ? AND entity = 'point_adjustments'
                        RETURNING last_id
                        """,
                        (row["desk"],),
                    ).fetchone()
                    if not seq:
                        raise StoreError("sequence_error", "unable to allocate point_adjustments sequence", status=500)
                    adj_id = int(seq[0])
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO point_adjustments(
                            desk, id, handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row["desk"],
                            adj_id,
                            row["flagger_handle"],
                            row["flagger_github_uid"],
                            points,
                            adj_reason,
                            row["task_id"],
                            run_id,
                            now,
                            now,
                        ),
                    )
                self._conn.execute(
                    """
                    UPDATE task_hard_flags
                    SET status = 'approved',
                        reviewed_by_actor = ?,
                        reviewed_by_handle = ?,
                        review_note = ?,
                        reviewed_at = ?,
                        points_awarded = ?,
                        point_adjustment_id = ?,
                        points_awarded_at = ?
                    WHERE id = ?
                    """,
                    (reviewer_actor_id, reviewer_handle, clean_note, now, points, adj_id, now, fid),
                )
                updated = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
                self._audit_locked(
                    "hard_flag.approved",
                    reviewer_handle,
                    str(row["task_id"]),
                    {
                        "flag_id": fid,
                        "desk": row["desk"],
                        "flagger_handle": row["flagger_handle"],
                        "points_awarded": points,
                        "point_adjustment_id": adj_id,
                        "review_note": clean_note,
                    },
                )
                return {
                    "idempotent": False,
                    "decision": "approve",
                    "flag": self.format_hard_flag_review(updated),
                    "points_awarded": points,
                    "permission_revoked": False,
                    "desk": str(row["desk"]),
                    "task_id": str(row["task_id"]),
                    "_credit_legacy_desk": self.three_db_lifecycle is None,
                    "_point_adjustment": {
                        "desk": str(row["desk"]),
                        "handle": str(row["flagger_handle"]),
                        "github_uid": row["flagger_github_uid"],
                        "points": points,
                        "reason": adj_reason,
                        "gap": str(row["task_id"]),
                        "run_id": run_id,
                        "effective_at": now,
                        "created_at": now,
                    },
                }
            else:
                self._conn.execute(
                    """
                    UPDATE task_hard_flags
                    SET status = 'rejected',
                        reviewed_by_actor = ?,
                        reviewed_by_handle = ?,
                        review_note = ?,
                        reviewed_at = ?
                    WHERE id = ?
                    """,
                    (reviewer_actor_id, reviewer_handle, clean_note, now, fid),
                )
                self._conn.execute(
                    """
                    INSERT INTO actor_hard_flag_permissions(
                        identity_key, handle, actor_id, github_uid,
                        can_flag, revoke_count, revoked_flag_id, revoked_by_handle,
                        revoked_reason, revoked_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?)
                    ON CONFLICT(identity_key) DO UPDATE SET
                        handle = excluded.handle,
                        actor_id = COALESCE(excluded.actor_id, actor_hard_flag_permissions.actor_id),
                        github_uid = COALESCE(excluded.github_uid, actor_hard_flag_permissions.github_uid),
                        can_flag = 0,
                        revoke_count = actor_hard_flag_permissions.revoke_count + 1,
                        revoked_flag_id = excluded.revoked_flag_id,
                        revoked_by_handle = excluded.revoked_by_handle,
                        revoked_reason = excluded.revoked_reason,
                        revoked_at = excluded.revoked_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        row["flagger_identity"],
                        row["flagger_handle"],
                        row["flagger_actor_id"],
                        row["flagger_github_uid"],
                        fid,
                        reviewer_handle,
                        clean_note,
                        now,
                        now,
                    ),
                )
                other_pending = [
                    self.format_hard_flag_public(r)
                    for r in self._conn.execute(
                        """
                        SELECT * FROM task_hard_flags
                        WHERE status = 'pending_review' AND id != ?
                          AND (flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?))
                        ORDER BY created_at ASC
                        """,
                        (fid, row["flagger_identity"], row["flagger_handle"]),
                    ).fetchall()
                ]
                updated = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
                self._audit_locked(
                    "hard_flag.rejected",
                    reviewer_handle,
                    str(row["task_id"]),
                    {
                        "flag_id": fid,
                        "desk": row["desk"],
                        "flagger_handle": row["flagger_handle"],
                        "flagger_identity": row["flagger_identity"],
                        "review_note": clean_note,
                        "permission_revoked": True,
                    },
                )
                return {
                    "idempotent": False,
                    "decision": "reject",
                    "flag": self.format_hard_flag_review(updated),
                    "points_awarded": 0,
                    "permission_revoked": True,
                    "other_pending_flags": other_pending,
                    "desk": str(row["desk"]),
                    "task_id": str(row["task_id"]),
                    "_credit_legacy_desk": False,
                }

        if superseded_conflict:
            raise StoreError(
                "task_already_resolved",
                f"task for hard flag {fid} is no longer open; flag transitioned to superseded_solved without points",
                status=409,
                details={"flag_id": fid, "status": "superseded_solved"},
            )
        raise StoreError("internal_error", "unexpected review state", status=500)

    def list_hard_flag_permissions(
        self,
        *,
        include_restored: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._lock:
            if not self._has_hard_flag_tables_locked():
                return []
            where = "" if include_restored else "WHERE can_flag = 0"
            rows = self._conn.execute(
                f"SELECT * FROM actor_hard_flag_permissions {where} ORDER BY updated_at DESC LIMIT ?",
                (lim,),
            ).fetchall()
            return [
                {
                    **dict(r),
                    "can_flag": bool(r["can_flag"]),
                }
                for r in rows
            ]

    def restore_hard_flag_permission(
        self,
        identity_or_handle: str,
        *,
        note: str = "",
        admin_handle: str,
    ) -> dict[str, Any]:
        target = str(identity_or_handle or "").strip()
        if not target:
            raise StoreError("invalid_target", "identity_key or handle is required", status=400)
        clean_note = " ".join(str(note or "").split())[:policy.HARD_FLAG_REVIEW_NOTE_MAX_CHARS]
        now = int(time.time())
        with self._tx():
            self._ensure_hard_flag_tables_locked()
            rows = self._conn.execute(
                """
                SELECT * FROM actor_hard_flag_permissions
                WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
                """,
                (target, target),
            ).fetchall()
            if not rows:
                raise StoreError(
                    "permission_record_not_found",
                    f"no hard-flag permission record found for {target!r}",
                    status=404,
                )
            self._conn.execute(
                """
                UPDATE actor_hard_flag_permissions
                SET can_flag = 1,
                    restored_by_handle = ?,
                    restored_note = ?,
                    restored_at = ?,
                    updated_at = ?
                WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
                """,
                (admin_handle, clean_note, now, now, target, target),
            )
            restored_rows = [
                {**dict(r), "can_flag": bool(r["can_flag"])}
                for r in self._conn.execute(
                    """
                    SELECT * FROM actor_hard_flag_permissions
                    WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
                    """,
                    (target, target),
                ).fetchall()
            ]
            self._audit_locked(
                "hard_flag.permission_restored",
                admin_handle,
                target,
                {"restored_count": len(restored_rows), "note": clean_note},
            )
            return {
                "restored": True,
                "target": target,
                "records": restored_rows,
            }

    @staticmethod
    def _copy_overview(data: dict[str, Any]) -> dict[str, Any]:
        return {key: dict(value) if isinstance(value, dict) else value for key, value in data.items()}

    def _overview_snapshot(self, public_only: bool, dispatch_mode: str, v4_configured: bool) -> dict[str, Any]:
        with self._read_core() as db:
            counts = _queue_reads.overview_counts(db, public_only=public_only, now=int(time.time()))
        return {
            "policy_version": policy.POLICY_VERSION,
            "lean_toolchain": policy.LEAN_TOOLCHAIN,
            "ci_dispatch_mode": dispatch_mode,
            "ci_v4_configured": v4_configured,
            "verified_imports_sha256": self.verified_imports_sha256(),
            **counts,
        }

    def _cached_counts(self, scope: str, load: Callable[[], dict[str, Any]], variant: tuple = ()) -> dict[str, Any]:
        """Share committed counts for two seconds. Callers copy mutable values before returning."""
        if self._tx_thread == threading.get_ident():
            return load()  # Neither read nor publish cached data from inside a transaction.

        def lookup(version):
            entry = self._overview_cache.get(scope)
            if entry and entry[0] > time.monotonic() and entry[1] == version:
                return entry[2]
            return None

        cached = lookup((self._conn_change_token(), variant))
        if cached is not None:
            return cached
        with self._overview_locks[scope]:
            version = (self._conn_change_token(), variant)
            cached = lookup(version)
            if cached is not None:
                return cached
            result = load()
            if self._conn_change_token() == version[0]:
                self._overview_cache[scope] = (time.monotonic() + 2.0, version, result)
            return result

    def overview(self, *, public_only: bool = False) -> dict[str, Any]:
        variant = (self.current_dispatch_mode(), bool(ci_v4.get_ci_v4_token()))
        result = self._cached_counts(
            "public" if public_only else "operator",
            lambda: self._overview_snapshot(bool(public_only), *variant),
            variant,
        )
        return self._copy_overview(result)

    # ------------------------------------------------------------------
    # Task ratings (5-star + optional private 100-char feedback)
    # ------------------------------------------------------------------

    def task_rating_summaries_for_desk(self, desk: str) -> dict[str, dict[str, Any]]:
        from . import task_ratings
        return task_ratings.summaries_for_desk(self, desk)

    def task_rating_summaries_for_tasks(self, task_ids: list[str] | set[str]) -> dict[str, dict[str, Any]]:
        from . import task_ratings
        return task_ratings.summaries_for_tasks(self, task_ids)

    def get_task_rating_label_settings(self, *, include_admin_meta: bool = True) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.get_label_settings(self, include_admin_meta=include_admin_meta)

    def save_task_rating_label_settings(
        self,
        *,
        payload: dict[str, Any],
        actor_handle: str,
        note: Any = "",
    ) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.save_label_settings(
            self, payload=payload, actor_handle=actor_handle, note=note
        )

    def upsert_task_rating(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.upsert_rating(self, **kwargs)

    def get_task_rating_detail(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.get_task_rating_detail(self, **kwargs)

    def list_task_rating_board(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.list_rating_board(self, **kwargs)

    def list_admin_task_ratings(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.list_admin_ratings(self, **kwargs)

    def delete_admin_task_rating(
        self,
        *,
        rating_id: str,
        actor_handle: str,
        reason: Any = "",
    ) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.delete_admin_rating(
            self, rating_id=rating_id, actor_handle=actor_handle, reason=reason
        )
