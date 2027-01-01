"""Control-plane bindings for a verified pair of working databases."""
from contextlib import closing, contextmanager
import hashlib
import json
import sqlite3
import threading
import time

from ..desk.three_db_lifecycle import Lifecycle, LifecycleError, _connect
from . import policy
from .errors import StoreError
from .store import PlatformStore


class CallbackReader:
    """The trusted bridge reads here, then rechecks identities inside its own writer."""
    pending_v3_only_counts = PlatformStore.pending_v3_only_counts
    rankings = PlatformStore.rankings
    list_submissions = PlatformStore.list_submissions

    def __init__(self, db):
        self._conn = db
        self._lock = threading.RLock()
        self._pending_counts_cache = None


@contextmanager
def callback_reader(directory):
    """Do not run PlatformStore's legacy migrations, job dispatcher or HTTP server."""
    lifecycle = Lifecycle(directory)
    with closing(_connect(lifecycle.core_path)) as db:
        if lifecycle._identity(db) != lifecycle._workspace or db.execute('PRAGMA query_only').fetchone()[0] != 1:
            raise LifecycleError('未能安全打开同批次的只读控制面连接')
        yield CallbackReader(db)


def check_desks(directory, desks):
    service = Lifecycle(directory)
    if not desks:
        raise LifecycleError('缺少三库研究桌')
    for slug, desk in desks.items():
        other = getattr(desk, 'three_db_lifecycle', None)
        if (other is None or slug != desk.slug or service.core_path != other.core_path
                or service._workspace != other._workspace):
            raise LifecycleError('控制面与研究桌必须使用同一批次')


# TEMP triggers belong only to the platform writer. Lifecycle.close/reopen uses
# its own protocol on a separate connection. Both write durable work to main.
TASK_EVENT = 'platform.task.v1'
TASK_TRIGGERS = """
CREATE TEMP TRIGGER platform_task_added AFTER INSERT ON main.tasks
BEGIN
    INSERT OR IGNORE INTO goldbach_task_openings(desk,gap,opened_at)
        VALUES(NEW.desk,NEW.id,NEW.opened_at);
    INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
    VALUES(lower(hex(randomblob(16))), 'platform.task.v1',
        json_object('gap',NEW.id,'desk',NEW.desk,'rev',
                    coalesce((SELECT task_rev FROM lifecycle_cut_tasks WHERE desk=NEW.desk AND id=NEW.id),NEW.task_rev),
                    'sha',NEW.statement_sha256,'status',
                    (SELECT status FROM lifecycle_tasks WHERE desk=NEW.desk AND id=NEW.id)),unixepoch());
END;
CREATE TEMP TRIGGER platform_task_changed AFTER UPDATE OF desk,visibility,status ON main.tasks
WHEN OLD.desk != NEW.desk OR OLD.visibility != NEW.visibility OR OLD.status != NEW.status
BEGIN
    SELECT CASE WHEN OLD.closing_event IS NOT NULL THEN RAISE(ABORT, 'task transition pending') END;
    UPDATE tasks SET task_rev=task_rev+1 WHERE id=NEW.id AND (
        OLD.desk != NEW.desk OR OLD.visibility != NEW.visibility
        OR OLD.status='closed' OR NEW.status='closed');
    INSERT OR IGNORE INTO goldbach_task_openings(desk,gap,opened_at)
        VALUES(NEW.desk,NEW.id,NEW.opened_at);
    UPDATE goldbach_leases SET released_at=unixepoch(), release_reason='superseded'
        WHERE desk=OLD.desk AND gap=OLD.id AND task_rev=OLD.task_rev
        AND (OLD.desk != NEW.desk OR NEW.visibility!='public' OR NEW.status='closed')
        AND statement_sha256=OLD.statement_sha256 AND verdict IS NULL AND released_at IS NULL
        AND finished_at IS NULL AND submitted_at IS NULL AND run_id IS NULL AND pr IS NULL
        AND head IS NULL AND receipt_id IS NULL AND received_at IS NULL AND checking_at IS NULL
        AND kernel_verified_at IS NULL AND points IS NULL;
    INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
        SELECT lower(hex(randomblob(16))), 'platform.task.v1',
            json_object('gap',id,'old_desk',OLD.desk,'old_rev',OLD.task_rev,'old_sha',OLD.statement_sha256,
                        'desk',desk,'rev',task_rev,'sha',statement_sha256,'status',status),unixepoch()
        FROM lifecycle_tasks WHERE desk=NEW.desk AND id=NEW.id;
END;
CREATE TEMP TRIGGER platform_task_opened_at AFTER UPDATE OF opened_at ON main.tasks
WHEN OLD.opened_at != NEW.opened_at
BEGIN
    INSERT INTO goldbach_task_openings(desk,gap,opened_at)
        VALUES(NEW.desk,NEW.id,NEW.opened_at)
    ON CONFLICT(desk,gap) DO UPDATE SET opened_at=excluded.opened_at;
END;
CREATE TEMP TRIGGER platform_desk_visibility AFTER UPDATE OF visibility ON main.desks
WHEN OLD.visibility != NEW.visibility
BEGIN
    SELECT CASE WHEN EXISTS (SELECT 1 FROM lifecycle_tasks WHERE desk=NEW.slug AND closing_event IS NOT NULL)
        THEN RAISE(ABORT, 'desk transition pending') END;
    INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
        SELECT lower(hex(randomblob(16))), 'platform.task.v1',
            json_object('gap',id,'old_desk',desk,'old_rev',task_rev,'old_sha',statement_sha256,
                        'desk',desk,'rev',task_rev+1,'sha',statement_sha256,'status',status,'source',source),unixepoch()
        FROM lifecycle_tasks WHERE desk=NEW.slug;
    UPDATE goldbach_leases SET released_at=unixepoch(), release_reason='superseded'
        WHERE desk=NEW.slug AND verdict IS NULL AND released_at IS NULL AND finished_at IS NULL
        AND submitted_at IS NULL AND run_id IS NULL AND pr IS NULL AND head IS NULL
        AND receipt_id IS NULL AND received_at IS NULL AND checking_at IS NULL
        AND kernel_verified_at IS NULL AND points IS NULL
        AND EXISTS (SELECT 1 FROM lifecycle_tasks t WHERE t.desk=NEW.slug AND t.id=goldbach_leases.gap
                    AND t.task_rev=goldbach_leases.task_rev AND t.statement_sha256=goldbach_leases.statement_sha256);
    UPDATE lifecycle_cut_tasks SET task_rev=task_rev+1 WHERE desk=NEW.slug;
    UPDATE tasks SET task_rev=task_rev+1 WHERE desk=NEW.slug;
END;
CREATE TEMP TRIGGER platform_task_deleted AFTER DELETE ON main.tasks
BEGIN
    UPDATE goldbach_leases SET released_at=unixepoch(),release_reason='superseded'
        WHERE desk=OLD.desk AND gap=OLD.id AND task_rev=OLD.task_rev
        AND statement_sha256=OLD.statement_sha256 AND verdict IS NULL AND released_at IS NULL
        AND finished_at IS NULL AND submitted_at IS NULL AND run_id IS NULL AND pr IS NULL
        AND head IS NULL AND receipt_id IS NULL AND received_at IS NULL AND checking_at IS NULL
        AND kernel_verified_at IS NULL AND points IS NULL;
    INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
        VALUES(lower(hex(randomblob(16))), 'platform.task.v1',
            json_object('gap',OLD.id,'old_desk',OLD.desk,'old_rev',OLD.task_rev,
                        'old_sha',OLD.statement_sha256),unixepoch());
END;
"""


DESK_SEQUENCE_ENTITIES = (
    'goldbach_leases',
    'point_adjustments',
    'additional_proofs',
    'dynamic_task_audit',
    'reward_pools',
)

DESK_PROFILES_DDL = """
CREATE TABLE IF NOT EXISTS desk_profiles (
    slug TEXT PRIMARY KEY REFERENCES desks(slug) ON DELETE CASCADE,
    question_zh TEXT NOT NULL DEFAULT '',
    question_en TEXT NOT NULL DEFAULT '',
    formula TEXT NOT NULL DEFAULT '',
    summary_zh TEXT NOT NULL DEFAULT '',
    summary_en TEXT NOT NULL DEFAULT '',
    background_zh TEXT NOT NULL DEFAULT '',
    background_en TEXT NOT NULL DEFAULT '',
    materials_json TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT 'dynamic',
    created_by TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0
);
"""

HARD_FLAGS_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS task_hard_flags (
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
)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_task_hard_flags_active
    ON task_hard_flags(task_id)
    WHERE status IN ('pending_review', 'approved')""",
    """CREATE INDEX IF NOT EXISTS idx_task_hard_flags_desk_status
    ON task_hard_flags(desk, status, created_at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_task_hard_flags_flagger_status
    ON task_hard_flags(flagger_identity, status)""",
    """CREATE TABLE IF NOT EXISTS actor_hard_flag_permissions (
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
)""",
    """CREATE INDEX IF NOT EXISTS idx_actor_hard_flag_perm_handle
    ON actor_hard_flag_permissions(handle COLLATE NOCASE)""",
)
HARD_FLAGS_DDL = ";\n".join(HARD_FLAGS_STATEMENTS) + ";\n"

AGENT_EXCHANGE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS control_plane_settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    updated_by  TEXT NOT NULL DEFAULT '',
    updated_at  INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS agent_exchange_entries (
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
)""",
    """CREATE INDEX IF NOT EXISTS idx_agent_exchange_task_active
    ON agent_exchange_entries(task_id, created_at DESC, id DESC)
    WHERE deleted_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS idx_agent_exchange_desk_created
    ON agent_exchange_entries(desk, created_at DESC, id DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_agent_exchange_author
    ON agent_exchange_entries(author_identity, created_at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_agent_exchange_pr
    ON agent_exchange_entries(pr_owner, pr_repo, pr_number)""",
    """CREATE TABLE IF NOT EXISTS agent_exchange_mutes (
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
)""",
    """CREATE INDEX IF NOT EXISTS idx_agent_exchange_mutes_handle
    ON agent_exchange_mutes(handle COLLATE NOCASE)""",
)
AGENT_EXCHANGE_DDL = ";\n".join(AGENT_EXCHANGE_STATEMENTS) + ";\n"

TASK_RATINGS_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS task_ratings (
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
)""",
    """CREATE INDEX IF NOT EXISTS idx_task_ratings_task_active
    ON task_ratings(task_id, updated_at DESC, id DESC)
    WHERE deleted_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS idx_task_ratings_desk_updated
    ON task_ratings(desk, updated_at DESC, id DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_task_ratings_identity
    ON task_ratings(identity_key, updated_at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_task_ratings_rater_channel
    ON task_ratings(rater_type, source_channel, updated_at DESC)""",
)
TASK_RATINGS_DDL = ";\n".join(TASK_RATINGS_STATEMENTS) + ";\n"


def connect_store(service):
    from ..core_postgres import connect
    pg = connect(service.core_path, platform=True, timeout=30)
    db = pg or sqlite3.connect(service.core_path.as_uri() + '?mode=rw', uri=True, timeout=30,
                         isolation_level=None, check_same_thread=False)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=FULL')
        if (service._identity(db) != service._workspace
                or (pg is None and db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal')):
            raise LifecycleError('三库批次或 WAL 配置不符')
        service.recover()
        if pg is None:
            db.executescript(TASK_TRIGGERS)
        sync_task_fences(db, service)
        return db
    except BaseException:
        db.close()
        raise


def pending_task_fence_entries(db):
    """Fetch pending platform.task.v1 outbox rows using the partial pending index."""
    # seq is an integer primary key. ORDER BY +seq keeps its order but lets
    # SQLite sort the pending index instead of scanning all historical rows.
    return db.execute("""SELECT event_id,payload_json FROM core_outbox
        WHERE kind=? AND processed_at IS NULL ORDER BY +seq""", (TASK_EVENT,)).fetchall()


def sync_task_fences(db, service, *, entries=None):
    """Deliver ordered task changes after releasing the core writer. Replay on startup."""
    if entries is None:
        entries = pending_task_fence_entries(db)
    if not entries:
        return
    now = int(time.time())
    with service._db(service.activity_path, 'platform.tasks') as activity:
        for event_id, payload in entries:
            request = hashlib.sha256(payload.encode()).hexdigest()
            old = activity.execute('SELECT kind,request_hash FROM op_receipts WHERE op_id=?',
                                   (event_id,)).fetchone()
            if old:
                if tuple(old) != (TASK_EVENT, request):
                    raise LifecycleError('控制面活动回执不匹配')
                continue
            task = json.loads(payload)
            if 'old_desk' in task:
                old_key = task['old_desk'], task['gap'], task['old_rev'], task['old_sha']
                deleted = activity.execute("""DELETE FROM task_fences
                    WHERE desk=? AND gap=? AND task_rev=? AND statement_sha256=?""", old_key)
                # A newly registered cut need not have been displayed yet.
                if deleted.rowcount != 1 and not (task.get('source') == 'cut' and task['old_rev'] == 1):
                    raise LifecycleError('控制面活动版本不匹配')
                if task.get('rev') != task['old_rev']:
                    activity.execute("""DELETE FROM task_display_leases
                        WHERE desk=? AND gap=? AND task_rev=? AND statement_sha256=?""", old_key)
            if 'desk' in task:
                activity.execute("""INSERT INTO task_fences(desk,gap,task_rev,statement_sha256,status)
                    VALUES(:desk,:gap,:rev,:sha,:status) ON CONFLICT(desk,gap) DO NOTHING""", task)
                if not activity.execute("""SELECT 1 FROM task_fences WHERE desk=:desk AND gap=:gap
                        AND task_rev=:rev AND statement_sha256=:sha AND status=:status""", task).fetchone():
                    raise LifecycleError('控制面活动记录与现有版本冲突')
            activity.execute("""INSERT INTO op_receipts(op_id,kind,request_hash,result_json,created_at)
                VALUES(?,?,?,'{}',?)""", (event_id, TASK_EVENT, request, now))
    with service._db(service.core_path, 'platform.ack') as core:
        core.executemany("""UPDATE core_outbox SET processed_at=? WHERE event_id=? AND kind=?
            AND processed_at IS NULL""", [(now, row[0], TASK_EVENT) for row in entries])


def bind_submission(db, task, revision, head, handle, kind, module, files, now, *, github_uid=None):
    """Bind the signed upload and its job under the same BEGIN IMMEDIATE."""
    from ..desk.protocol import submission_files_digest

    allowed_desk_visibility = ('public',) if head else ('public', 'reserve')
    placeholders = ','.join('?' for _ in allowed_desk_visibility)
    visible = db.execute(
        f"SELECT 1 FROM desks WHERE slug=? AND visibility IN ({placeholders})",
        (task['desk'], *allowed_desk_visibility),
    ).fetchone()
    task_visible = task['visibility'] == 'public' if head else task['visibility'] in ('public', 'reserve')
    if not visible or not task_visible or task['task_rev'] != revision or task['closing_event']:
        raise StoreError('task_changed', 'task is hidden or its version changed', status=409)
    if not head:
        return  # Native bearer submissions have no Desk receipt.
    already = db.execute("""SELECT 1 FROM jobs WHERE desk=? AND kind='verify'
        AND json_extract(payload_json,'$.desk_submission_id')=?""", (task['desk'], head)).fetchone()
    if already:
        raise StoreError('duplicate_submission', 'receipt already has a verification job', status=409)
    digest = files[0]['sha256'] if len(files) == 1 else submission_files_digest(files)
    bound = db.execute("""UPDATE goldbach_leases SET received_at=coalesce(received_at,?),
        checking_at=coalesce(checking_at,?) WHERE desk=? AND gap=? AND task_rev=? AND statement_sha256=?
        AND handle=? COLLATE NOCASE AND kind=? AND target_module=? AND source_sha256=?
        AND pr=0 AND head=? AND submitted_at IS NOT NULL AND finished_at IS NULL AND released_at IS NULL
        AND verdict IS NULL AND run_id IS NULL AND (receipt_id=head OR
            (receipt_id IS NULL AND reward_pool_id IS NULL))
        AND (CAST(? AS BIGINT) IS NULL OR github_uid=?)""",
        (now,now,task['desk'],task['id'],revision,task['statement_sha256'],handle,kind,module,digest,head,
         github_uid,github_uid))
    if bound.rowcount != 1:
        raise StoreError('invalid_receipt', 'upload does not match a unique current desk lease', status=409)


def record_native_refutation(db, task, sub, job_id, entry_sha, now):
    """Keep the Desk's refutation index for bearer submissions with no ticket."""
    from .bridge import _deterministic_run_id
    run = _deterministic_run_id(
        f"v3:{job_id}:{task['id']}:{sub['module']}:{entry_sha}", timestamp=now
    )
    sequence = db.execute("""UPDATE desk_sequences SET last_id=last_id+1
        WHERE desk=? AND entity='goldbach_leases' RETURNING last_id""", (task['desk'],)).fetchone()
    if not sequence:
        raise LifecycleError('缺少正式租约序列')
    db.execute("""INSERT INTO goldbach_leases(
        desk,lease_seq,task_rev,token_hash,gap,statement_sha256,handle,ip_key,
        claimed_at,expires_at,absolute_expires_at,run_id,kind,target_module,finished_at,verdict)
        VALUES(?,?,?,?,?,?,?,'v3-worker',?,?,?,?,'refute',?,?,'ACCEPTED')""",
        (task['desk'], sequence[0], task['task_rev'], f'v3ref:{run}', task['id'], task['statement_sha256'],
         sub['handle'], now, now, now, run, sub['module'], now))


def _archive_module_candidates(db, job_kind, data, ref, module):
    """Return exact primary-key candidates for verified_proofs when files metadata is available."""
    if job_kind == 'assembly':
        return [module]
    raw_files = data.get('files') if isinstance(data, dict) else None
    if not isinstance(raw_files, list) or not raw_files:
        sub = db.execute("SELECT files_json FROM submissions WHERE id=?", (ref,)).fetchone()
        if sub and sub[0]:
            try:
                raw_files = json.loads(sub[0])
            except (TypeError, ValueError):
                raw_files = None
    if not isinstance(raw_files, list) or not raw_files:
        return None
    prefix = module + '.'
    seen = set()
    out = []
    for item in raw_files:
        if not isinstance(item, dict):
            continue
        path = str(item.get('path') or '').strip()
        if not path.endswith('.lean'):
            continue
        try:
            mod = policy.relpath_to_module(path)
        except ValueError:
            continue
        if (mod == module or mod.startswith(prefix)) and mod not in seen:
            seen.add(mod)
            out.append(mod)
    if module not in seen:
        out.append(module)
    return out


def _select_archive_proof_rows(db, desk, ref, module, candidates):
    """Fetch verified_proofs rows for a submission via PK index whenever candidates are known."""
    if candidates:
        if hasattr(db, 'pg'):
            safe = [m for m in candidates if '\0' not in m]
            return db.execute(
                """SELECT module,archived_commit_sha FROM verified_proofs
                   WHERE desk=? AND submission_id=? AND module = ANY(?::text[])
                   ORDER BY module""",
                (desk, ref, safe),
            ).fetchall()
        return db.execute(
            """SELECT module,archived_commit_sha FROM verified_proofs
               WHERE desk=? AND submission_id=? AND module IN (SELECT value FROM json_each(?))
               ORDER BY module""",
            (desk, ref, json.dumps(candidates)),
        ).fetchall()
    return db.execute(
        """SELECT module,archived_commit_sha FROM verified_proofs
           WHERE desk=? AND submission_id=? AND (module=? OR instr(module,? || '.')=1)
           ORDER BY module""",
        (desk, ref, module, module),
    ).fetchall()


def archive_job(store, job_id, module, payload, now):
    """Archive only this job's modules and receipt, atomically with the event ID."""
    import re
    from .bridge import apply_bound_archives_locked

    db = store._conn
    sha = str(payload.get('commit_sha') or '').strip().lower()
    url = str(payload.get('pr_url') or '').strip()
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise StoreError('invalid_entry', 'expected a 40-hex commit_sha')
    job = db.execute("""SELECT * FROM jobs WHERE id=? AND kind IN ('verify','assembly')
        AND state='completed' AND json_extract(result_json,'$.verdict')='accepted'""", (job_id,)).fetchone()
    if not job:
        raise StoreError('invalid_archive', 'no matching accepted job', status=409)
    ref = job['target_id']
    data = json.loads(job['payload_json'])
    if job['kind'] == 'assembly':
        ref = 'legacy_asm:' + str(data.get('legacy_run', ref)) if data.get('legacy_assembly') else 'asm:' + ref
    candidates = _archive_module_candidates(db, job['kind'], data, ref, module)
    rows = _select_archive_proof_rows(db, job['desk'], ref, module, candidates)
    reconciled_race = False
    apply_desk_binding = bool(data.get('desk_submission_id'))
    if not rows and job['kind'] == 'verify' and data.get('module') == module and data.get('task_id'):
        # Cross-system race reconciliation: this accepted verify job won CI Merge Train,
        # while a rival accepted submission for the same (desk, task_id, module) arrived
        # first and owns `verified_proofs` with no conflicting archive SHA.
        rival_refs = db.execute("""SELECT DISTINCT submission_id FROM verified_proofs
            WHERE desk=? AND task_id=? AND module=?""", (job['desk'], data['task_id'], module)).fetchall()
        if len(rival_refs) == 1:
            rival_ref = rival_refs[0][0]
            rival_job = db.execute("""SELECT payload_json FROM jobs
                WHERE desk=? AND target_id=? AND kind='verify' LIMIT 1""", (job['desk'], rival_ref)).fetchone()
            rival_data = json.loads(rival_job['payload_json']) if rival_job else None
            rival_candidates = _archive_module_candidates(db, 'verify', rival_data, rival_ref, module)
            rival_rows = _select_archive_proof_rows(db, job['desk'], rival_ref, module, rival_candidates)
            if rival_rows and all(row[1] in (None, sha) for row in rival_rows):
                ref = rival_ref
                rows = rival_rows
                reconciled_race = True
                apply_desk_binding = bool(rival_data and rival_data.get('desk_submission_id'))
    modules = [row[0] for row in rows]
    if module not in modules or any(row[1] not in (None, sha) for row in rows):
        raise StoreError('invalid_archive', 'module or previous archive does not match job', status=409)
    entries = []
    for name in modules:
        # A new receipt ID may replay the same commit. Audit it without moving the archive time.
        db.execute("""UPDATE verified_proofs SET archived_commit_sha=?,archived_pr_url=?,
            archived_at=COALESCE(CASE WHEN archived_commit_sha=? THEN archived_at END, ?)
            WHERE module=? AND desk=? AND submission_id=?""", (sha, url, sha, now, name, job['desk'], ref))
        audit_detail = {'commit_sha': sha, 'pr_url': url}
        if reconciled_race:
            audit_detail['source_job_id'] = job_id
            audit_detail['reconciled_from_race'] = True
        store._audit_locked('proof.archived', 'ci-v4', name, audit_detail)
        entries.append(dict(module=name, commit_sha=sha, pr_url=url))
    if apply_desk_binding:
        apply_bound_archives_locked(db, entries, {job['desk']})
    return dict(ok=True, archive_status='archived', module=module, entries=entries,
                archived=len(entries), modules=modules)
