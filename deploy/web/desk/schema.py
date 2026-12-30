"""研究台 SQLite 表结构初始化、增量列迁移与索引管理。

【设计意图】
直接回应「表结构与业务逻辑深度耦合」痛点：把所有 `CREATE TABLE`、`ALTER TABLE` 增量迁移、索引构建和历史数据回填集中到独立模块，业务模块只管读写、不再掺杂建表逻辑。

【核心实现】
- `init_moderation_db()`：初始化跨研究台共享的 `actor-moderation.sqlite3`（身份映射表、审记事件表、手动封禁名单表）。
- `init_display_db()`：初始化独立心跳报备库 `task-display.sqlite3`（`task_display_leases`，隔离高频 60 秒在线人数续租写锁）。
- `init_desk_db()`：初始化单个猜想研究台库（租约、提交、裁决、共享奖池 `reward_pools` / 份额表 `reward_shares` 及视图 `public_reward_pools` / `posted_reward_shares`、积分调整、额外证明、拆题树、工作台心跳等全部表与索引）。
"""

from contextlib import closing, contextmanager
try:
    import fcntl
except ImportError:
    fcntl = None
import os
from pathlib import Path
import sqlite3
from threading import Lock, Timer
import time

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from .protocol import NO_RESEARCH_DEADLINE
from .sqlite_util import (
    _AUX_SCHEMA_READY,
    _DESK_SCHEMA_READY,
    configure_connection,
    db_write_lock,
    ensure_verdicts_table as ensure_verdicts_table,
    is_schema_ready as _is_schema_ready,
    mark_schema_ready as _mark_schema_ready,
    sync_desk_openings_fast,
)

_MIGRATION_LOCKS_GUARD = Lock()
_MIGRATION_LOCKS = {}


@contextmanager
def _migration_lock(db_path):
    """Serialize schema migrations across both threads and OS processes for the same SQLite DB."""
    key = str(Path(db_path).resolve())
    with _MIGRATION_LOCKS_GUARD:
        tlock = _MIGRATION_LOCKS.get(key)
        if tlock is None:
            tlock = Lock()
            _MIGRATION_LOCKS[key] = tlock
    lock_file = Path(f"{db_path}.migrate.lock")
    with tlock:
        if fcntl is None:
            yield
            return
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def init_display_db(display_db):
    """Initialize the cross-desk task-display heartbeat lease database (`task-display.sqlite3`)."""
    if _is_schema_ready(_AUX_SCHEMA_READY, "display", display_db):
        return
    with _migration_lock(display_db), db_write_lock(display_db):
        if _is_schema_ready(_AUX_SCHEMA_READY, "display", display_db):
            return
        with closing(sqlite3.connect(display_db, timeout=30)) as display, display:
            configure_connection(display, timeout_ms=30000, write=True)
            display.execute("PRAGMA journal_mode=WAL")
            display.executescript("""
                CREATE TABLE IF NOT EXISTS task_display_leases (
                    lease_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    github_uid INTEGER NOT NULL UNIQUE,
                    desk TEXT NOT NULL,
                    gap TEXT NOT NULL,
                    statement_sha256 TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    renewed_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    handle TEXT NOT NULL DEFAULT '',
                    credited_hours INTEGER NOT NULL DEFAULT 0,
                    CHECK(created_at <= renewed_at AND renewed_at < expires_at)
                );
                CREATE INDEX IF NOT EXISTS display_by_task
                    ON task_display_leases(desk, gap, statement_sha256, expires_at);
                CREATE INDEX IF NOT EXISTS display_by_expires
                    ON task_display_leases(expires_at);
                CREATE TABLE IF NOT EXISTS display_heartbeat_credits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    desk TEXT NOT NULL,
                    lease_id INTEGER NOT NULL,
                    hour_index INTEGER NOT NULL CHECK(hour_index >= 1),
                    github_uid INTEGER NOT NULL,
                    handle TEXT NOT NULL,
                    gap TEXT NOT NULL,
                    points INTEGER NOT NULL DEFAULT 1 CHECK(points > 0),
                    credited_at INTEGER NOT NULL,
                    UNIQUE(lease_id, hour_index)
                );
                CREATE INDEX IF NOT EXISTS heartbeat_credits_desk_time
                    ON display_heartbeat_credits(desk, credited_at);
                CREATE INDEX IF NOT EXISTS heartbeat_credits_uid
                    ON display_heartbeat_credits(github_uid, credited_at);
            """)
            display_cols = {row[1] for row in display.execute("PRAGMA table_info(task_display_leases)")}
            if "handle" not in display_cols:
                display.execute("ALTER TABLE task_display_leases ADD COLUMN handle TEXT NOT NULL DEFAULT ''")
            if "credited_hours" not in display_cols:
                display.execute("ALTER TABLE task_display_leases ADD COLUMN credited_hours INTEGER NOT NULL DEFAULT 0")
            display.commit()
            _mark_schema_ready(_AUX_SCHEMA_READY, "display", display_db, display)


def init_moderation_db(moderation_db):
    if _is_schema_ready(_AUX_SCHEMA_READY, "moderation", moderation_db):
        return
    with _migration_lock(moderation_db), db_write_lock(moderation_db):
        if _is_schema_ready(_AUX_SCHEMA_READY, "moderation", moderation_db):
            return
        with closing(sqlite3.connect(moderation_db, timeout=30)) as mconn, mconn:
            configure_connection(mconn, timeout_ms=30000, write=True)
            mconn.execute("PRAGMA journal_mode=WAL")
            mconn.executescript("""
                CREATE TABLE IF NOT EXISTS actor_identities (
                    github_uid INTEGER PRIMARY KEY,
                    handle TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS actor_identities_handle ON actor_identities(handle);
                CREATE TABLE IF NOT EXISTS actor_bans (
                    actor_key TEXT PRIMARY KEY,
                    github_uid INTEGER,
                    handle TEXT,
                    reason TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS actor_strikes (
                    actor_key TEXT PRIMARY KEY,
                    github_uid INTEGER,
                    handle TEXT NOT NULL,
                    strikes INTEGER NOT NULL DEFAULT 0,
                    last_strike_at INTEGER NOT NULL,
                    decayed_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS moderation_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at INTEGER NOT NULL,
                    desk TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    github_uid INTEGER,
                    handle TEXT NOT NULL,
                    run_id BIGINT,
                    gap TEXT,
                    head TEXT,
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS moderation_events_created
                    ON moderation_events(created_at DESC);
                CREATE INDEX IF NOT EXISTS moderation_events_actor
                    ON moderation_events(github_uid, handle, created_at DESC);
            """)
            mconn.commit()
            _mark_schema_ready(_AUX_SCHEMA_READY, "moderation", moderation_db, mconn)


def ensure_submission_telemetry_columns(conn, table):
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, data_type in (("reasoning_effort", "TEXT"), ("token_usage", "BIGINT"), ("task_time_ms", "BIGINT")):
        if column not in columns:
            if not isinstance(conn, sqlite3.Connection):
                raise RuntimeError("PostgreSQL core requires the submission telemetry migration")
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {data_type}")


def init_desk_db(desk, openings):
    """Initialize and migrate the desk SQLite database, returning the gap openings dict."""
    if _is_schema_ready(_DESK_SCHEMA_READY, "desk", desk.db_path):
        sync_desk_openings_fast(desk, openings)
        return

    with _migration_lock(desk.db_path), db_write_lock(desk.db_path), closing(sqlite3.connect(desk.db_path, timeout=30)) as conn:
        configure_connection(conn, timeout_ms=30000, write=True)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS goldbach_check_failures (
                run_id BIGINT PRIMARY KEY, at INTEGER NOT NULL, gap TEXT NOT NULL,
                handle TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS goldbach_leases (
                token_hash TEXT PRIMARY KEY,
                gap TEXT NOT NULL,
                statement_sha256 TEXT NOT NULL,
                handle TEXT NOT NULL,
                ip_key TEXT NOT NULL,
                claimed_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                absolute_expires_at INTEGER NOT NULL,
                pr INTEGER,
                head TEXT,
                submitted_at INTEGER,
                run_id INTEGER UNIQUE,
                checking_at INTEGER,
                released_at INTEGER,
                release_reason TEXT,
                finished_at INTEGER,
                verdict TEXT CHECK(verdict IN ('ACCEPTED', 'REJECTED'))
            );
            CREATE INDEX IF NOT EXISTS goldbach_leases_ip_time
                ON goldbach_leases(ip_key, claimed_at);
            CREATE UNIQUE INDEX IF NOT EXISTS goldbach_leases_authorized_head
                ON goldbach_leases(pr, head) WHERE run_id IS NOT NULL;
        """)
        conn.executescript(reductions.SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(goldbach_leases)")}
        if "kind" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN kind TEXT NOT NULL DEFAULT 'prove'")
        if "target_module" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN target_module TEXT")
        if "last_polled_at" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN last_polled_at INTEGER")
        # Additive migration keeps existing leases/verdicts and old clients usable.
        for column in ("model", "harness", "harness_version"):
            if column not in columns:
                conn.execute(f"ALTER TABLE goldbach_leases ADD COLUMN {column} TEXT NOT NULL DEFAULT 'unknown'")
        if "agent_reported" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN agent_reported INTEGER NOT NULL DEFAULT 0")
        ensure_submission_telemetry_columns(conn, "goldbach_leases")

        conn.execute("CREATE INDEX IF NOT EXISTS lease_target_module ON goldbach_leases(target_module)")
        conn.execute("CREATE INDEX IF NOT EXISTS lease_pr_head ON goldbach_leases(pr, head) WHERE pr>0")
        conn.execute("CREATE INDEX IF NOT EXISTS lease_gap_proof ON goldbach_leases(gap, statement_sha256, kind) WHERE pr>0")
        conn.execute("CREATE INDEX IF NOT EXISTS goldbach_leases_gap ON goldbach_leases(gap)")
        conn.execute("""CREATE TABLE IF NOT EXISTS workbench_sessions (
            token_hash TEXT PRIMARY KEY, instance TEXT NOT NULL, last_seen INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS workbench_seen ON workbench_sessions(last_seen)")
        conn.execute("""CREATE TABLE IF NOT EXISTS consumed_recover_challenges (
            challenge_hash TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL,
            consumed_at INTEGER NOT NULL
        )""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS consumed_recover_challenges_expires "
            "ON consumed_recover_challenges(expires_at)"
        )
        if "points" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN points INTEGER")
        if "github_uid" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN github_uid INTEGER")
        if "source_sha256" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN source_sha256 TEXT")
        if "reward_pool_id" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN reward_pool_id INTEGER")
        if "received_at" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN received_at INTEGER")
        if "receipt_id" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN receipt_id TEXT")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS reward_pools (
                id INTEGER PRIMARY KEY, target TEXT NOT NULL, version TEXT NOT NULL,
                opener TEXT, points INTEGER, opened_at INTEGER, closes_at INTEGER, finalized_at INTEGER,
                UNIQUE(target,version), CHECK(closes_at=opened_at+3600)
            );
            CREATE TABLE IF NOT EXISTS reward_shares (
                pool_id INTEGER NOT NULL REFERENCES reward_pools(id), github_uid INTEGER NOT NULL,
                submission TEXT NOT NULL UNIQUE, numerator INTEGER NOT NULL CHECK(numerator>0),
                denominator INTEGER NOT NULL CHECK(denominator>0), PRIMARY KEY(pool_id,github_uid)
            );
            CREATE INDEX IF NOT EXISTS pending_pool ON reward_pools(closes_at) WHERE finalized_at IS NULL;
            CREATE INDEX IF NOT EXISTS pool_submissions ON goldbach_leases(reward_pool_id,received_at);
            CREATE UNIQUE INDEX IF NOT EXISTS shared_receipt ON goldbach_leases(receipt_id) WHERE receipt_id IS NOT NULL;
            CREATE VIEW IF NOT EXISTS public_reward_pools AS
                SELECT p.*, l.handle AS opener_handle FROM reward_pools p
                LEFT JOIN goldbach_leases l ON l.receipt_id=p.opener;
            CREATE VIEW IF NOT EXISTS posted_reward_shares AS
                SELECT l.*, p.finalized_at AS credited_at, s.numerator, s.denominator,
                       (1.0*s.numerator/s.denominator) AS credit
                FROM reward_shares s JOIN goldbach_leases l ON l.receipt_id=s.submission
                JOIN reward_pools p ON p.id=s.pool_id WHERE p.finalized_at IS NOT NULL;
        """)
        pool_columns = {row[1] for row in conn.execute("PRAGMA table_info(reward_pools)")}
        if "intake_closes_at" not in pool_columns:
            conn.execute("ALTER TABLE reward_pools ADD COLUMN intake_closes_at INTEGER")
        if "settlement_retry_at" not in pool_columns:
            conn.execute("ALTER TABLE reward_pools ADD COLUMN settlement_retry_at INTEGER NOT NULL DEFAULT 0")
        if "direct_submission" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN direct_submission INTEGER NOT NULL DEFAULT 0")
        if "kproof_sha256" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN kproof_sha256 TEXT")
        if "kernel_verified_at" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN kernel_verified_at INTEGER")
        if "private_diagnostic" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN private_diagnostic TEXT")
        if "published_sha" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN published_sha TEXT")
        if "superseded_by" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN superseded_by TEXT")
        if "superseded_run_id" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN superseded_run_id BIGINT")
        _has_open_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='goldbach_leases_gap_open'"
        ).fetchone()
        if not _has_open_idx:
            conn.execute("PRAGMA busy_timeout = 1000")
            try:
                conn.execute(
                    """CREATE INDEX IF NOT EXISTS goldbach_leases_gap_open
                       ON goldbach_leases(gap, expires_at, submitted_at, reward_pool_id, received_at)
                       WHERE released_at IS NULL AND finished_at IS NULL"""
                )
            except sqlite3.OperationalError:
                # Standby blue/green slot may see a write-lock while the active slot is saturated;
                # skip during boot (preserving the 30s health gate) and retry once after cutover.
                def _deferred_open_gap_index(db_path=desk.db_path):
                    try:
                        with db_write_lock(db_path), closing(sqlite3.connect(db_path, timeout=5)) as dconn:
                            configure_connection(dconn, timeout_ms=5000, write=True)
                            dconn.execute(
                                """CREATE INDEX IF NOT EXISTS goldbach_leases_gap_open
                                   ON goldbach_leases(gap, expires_at, submitted_at, reward_pool_id, received_at)
                                   WHERE released_at IS NULL AND finished_at IS NULL"""
                            )
                            dconn.commit()
                    except Exception:
                        pass

                t = Timer(15.0, _deferred_open_gap_index)
                t.daemon = True
                t.start()
            finally:
                conn.execute("PRAGMA busy_timeout = 30000")
        if "superseded_head" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN superseded_head TEXT")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_active
            ON goldbach_leases(expires_at, gap, submitted_at, run_id)
            WHERE released_at IS NULL AND finished_at IS NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_refutations
            ON goldbach_leases(run_id DESC)
            WHERE kind = 'refute' AND verdict = 'ACCEPTED'""")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_accepted
            ON goldbach_leases(verdict, kind, finished_at)
            WHERE verdict = 'ACCEPTED' AND run_id IS NOT NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_direct_uid_time
            ON goldbach_leases(github_uid, claimed_at DESC)
            WHERE direct_submission = 1""")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
            conn.execute("""CREATE INDEX IF NOT EXISTS accepted_proved_lemma ON verdicts
                (json_extract(CAST(body AS TEXT), '$.lemma_id'))
                WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
                  AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove'""")
        conn.execute("""CREATE TABLE IF NOT EXISTS goldbach_task_openings (
            gap TEXT PRIMARY KEY, opened_at INTEGER NOT NULL
        )""")
        now = int(time.time())
        conn.execute("""
            UPDATE goldbach_leases SET expires_at = ?, absolute_expires_at = ?
            WHERE expires_at > ? AND expires_at < ? AND submitted_at IS NULL
                AND released_at IS NULL AND finished_at IS NULL
        """, (NO_RESEARCH_DEADLINE, NO_RESEARCH_DEADLINE, now, NO_RESEARCH_DEADLINE))
        conn.executemany(
            "INSERT OR IGNORE INTO goldbach_task_openings VALUES (?, ?)",
            [(gap, min(now, (openings or {}).get(gap, now))) for gap in desk.gaps],
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS goldbach_resolution_targets (
            gap TEXT PRIMARY KEY, target TEXT NOT NULL
        )""")
        conn.executemany(
            "INSERT OR IGNORE INTO goldbach_resolution_targets VALUES (?, ?)",
            desk.refutation_targets.items(),
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS point_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            handle TEXT NOT NULL,
            github_uid INTEGER,
            points INTEGER NOT NULL,
            reason TEXT NOT NULL,
            gap TEXT,
            run_id BIGINT UNIQUE,
            effective_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS point_adjustments_handle ON point_adjustments(handle)")
        # Legacy per-desk databases have no separate migration runner.
        from .wallet import POINTS_DDL
        for statement in POINTS_DDL:
            conn.execute(statement)
        conn.execute("""CREATE TABLE IF NOT EXISTS additional_proofs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gap TEXT NOT NULL,
            handle TEXT NOT NULL,
            github_uid INTEGER,
            original_run_id INTEGER UNIQUE,
            original_submitted_at INTEGER NOT NULL,
            reverified_at INTEGER NOT NULL,
            source_sha256 TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            file_path TEXT NOT NULL,
            reason TEXT NOT NULL,
            counts_as_proof INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS additional_proofs_gap ON additional_proofs(gap, original_submitted_at, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS additional_proofs_handle ON additional_proofs(handle)")
        conn.execute("""INSERT OR IGNORE INTO goldbach_task_openings
            SELECT p.child, MIN(l.finished_at) FROM cut_premises p
            JOIN cut_tasks t ON t.id=p.child JOIN goldbach_leases l ON l.run_id=p.run
            WHERE l.finished_at IS NOT NULL GROUP BY p.child""")
        conn.commit()
        desk.openings = dict(conn.execute("SELECT gap, opened_at FROM goldbach_task_openings"))
        # Submissions registered before points existed keep the value locked at registration.
        legacy = conn.execute("""
            SELECT token_hash, gap, submitted_at FROM goldbach_leases
            WHERE points IS NULL AND typeof(submitted_at) = 'integer'
        """).fetchall()
        conn.executemany("UPDATE goldbach_leases SET points = ? WHERE token_hash = ?", [
            (
                desk.points(gap, submitted_at) if desk.refutation_targets.get(gap, gap) in desk.openings else 1,
                token_hash,
            )
            for token_hash, gap, submitted_at in legacy
        ])
        conn.commit()
        _mark_schema_ready(_DESK_SCHEMA_READY, "desk", desk.db_path, conn)
