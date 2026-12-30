"""Standalone SQLite schema, upgrade steps and optional table probes."""
from __future__ import annotations

import sqlite3
import threading

from ...desk.schema import ensure_submission_telemetry_columns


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
CREATE INDEX IF NOT EXISTS idx_submissions_active_state
    ON submissions(state, desk, task_id)
    WHERE state IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS idx_submissions_accepted_lower_handle
    ON submissions(lower(handle))
    WHERE state = 'accepted';
CREATE INDEX IF NOT EXISTS idx_submissions_created_id
    ON submissions(created_at DESC, id DESC);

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

CREATE TABLE IF NOT EXISTS leck_observation_events (
    event_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    event_kind TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    call_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leck_observation_received ON leck_observation_events(received_at);
CREATE INDEX IF NOT EXISTS idx_leck_observation_job ON leck_observation_events(job_id, attempt);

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
CREATE INDEX IF NOT EXISTS idx_task_hard_flags_approved_lower_flagger
    ON task_hard_flags(lower(flagger_handle))
    WHERE status = 'approved' AND points_awarded > 0;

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
    tags_json           TEXT NOT NULL DEFAULT '[]',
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


def _conn_has_desk_profiles(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desk_profiles'").fetchone())


def _conn_has_hard_flag_tables(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('task_hard_flags', 'actor_hard_flag_permissions')"
    ).fetchall()
    return len(rows) == 2


def _conn_has_agent_exchange_tables(conn: sqlite3.Connection) -> bool:
    from .. import agent_exchange
    return agent_exchange.conn_has_tables(conn)


def ensure_task_rating_tags_column(conn) -> bool:
    """Idempotently add task_ratings.tags_json on SQLite; raise on unmigrated PostgreSQL."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_ratings'"
    ).fetchone()
    if not has_table:
        return False
    cols = {row[1] for row in conn.execute("PRAGMA table_info(task_ratings)").fetchall()}
    if "tags_json" in cols:
        return False
    if not isinstance(conn, sqlite3.Connection):
        raise RuntimeError("PostgreSQL core requires the task_ratings.tags_json column migration")
    conn.execute("ALTER TABLE task_ratings ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'")
    return True


class SchemaMixin:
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
        ensure_task_rating_tags_column(self._conn)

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
            (
                "idx_submissions_active_state",
                "CREATE INDEX IF NOT EXISTS idx_submissions_active_state ON submissions(state, desk, task_id) WHERE state IN ('queued', 'running')",
            ),
            (
                "idx_submissions_accepted_lower_handle",
                "CREATE INDEX IF NOT EXISTS idx_submissions_accepted_lower_handle ON submissions(lower(handle)) WHERE state = 'accepted'",
            ),
            (
                "idx_submissions_created_id",
                "CREATE INDEX IF NOT EXISTS idx_submissions_created_id ON submissions(created_at DESC, id DESC)",
            ),
            *(
                (
                    (
                        "idx_task_hard_flags_approved_lower_flagger",
                        "CREATE INDEX IF NOT EXISTS idx_task_hard_flags_approved_lower_flagger ON task_hard_flags(lower(flagger_handle)) WHERE status = 'approved' AND points_awarded > 0",
                    ),
                )
                if self._has_hard_flag_tables_locked()
                else ()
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
