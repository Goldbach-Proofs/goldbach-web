"""Verified three-DB workspaces only. No implicit creation or service startup."""
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
from threading import BoundedSemaphore, Lock
from weakref import WeakValueDictionary
from uuid import uuid4

from .display_reads import DisplayReads
from .protocol import (HEARTBEAT_BONUS_POINTS, HEARTBEAT_BONUS_SECONDS, WORKBENCH_WINDOW,
                       canonical_handle, error, positive_id)
from .sqlite_util import db_write_lock

CORE = "goldbach.sqlite3"
ACTIVITY = "activity.sqlite3"
KIND = "desk.lifecycle.v1"
TRANSITIONS = {"close": ("open", "closing", "closed"), "reopen": ("closed", "opening", "open")}


# A bounded number of concurrent preflight queries keeps a single SQLite core
# writer from competing with an entire burst of readers. PostgreSQL core uses
# a pooled connection backend, so it can run more concurrent preflight reads
# while activity.sqlite3 still serializes its brief lease update.
DISPLAY_SLOTS_SQLITE = 4
DISPLAY_SLOTS_PG = 16
_DISPLAY_SLOTS = WeakValueDictionary()
_DISPLAY_LOCK = Lock()


def _display_slots(workspace, *, limit=DISPLAY_SLOTS_SQLITE):
    key = (workspace, limit) if limit != DISPLAY_SLOTS_SQLITE else workspace
    with _DISPLAY_LOCK:
        semaphore = _DISPLAY_SLOTS.get(key)
        if semaphore is None:
            semaphore = _DISPLAY_SLOTS[key] = BoundedSemaphore(limit)
        return semaphore


class LifecycleError(ValueError):
    """Untrusted directory, unknown binding, stale request or conflicting replay."""


def _require(condition, message):
    if not condition:
        raise LifecycleError(message)


def _json(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now(value):
    return int(time.time()) if value is None else value


def _paths(directory):
    directory = Path(directory).absolute()
    _require(directory.is_dir() and not directory.is_symlink(), "需要独立的本地工作副本目录")
    directory = directory.resolve(strict=True)
    for marker in ("report.json", "state", "control-plane"):
        _require(not os.path.lexists(directory / marker), "禁止对迁移成品或备份原地操作")
    paths = directory / CORE, directory / ACTIVITY
    for path in paths:
        _require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
                 f"禁止缺失、符号链接或硬链接库 {path.name}")
        for ext in ("-journal", "-wal", "-shm"):
            sidecar = path.with_name(path.name + ext)
            try:
                metadata = sidecar.lstat()
                if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 0:
                    # macOS can return a regular WAL/SHM inode that SQLite
                    # has just unlinked. Check any replacement at the same path.
                    metadata = sidecar.lstat()
            except FileNotFoundError:
                continue
            _require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink in (0, 1),
                     "禁止通过旁文件链接写入")
    return paths


def _connect(path, write=False, *, spare_for=None):
    # The macOS system SQLite cannot always open a clean WAL database with
    # mode=ro before the first -shm exists. rw never creates a missing database.
    # Only working copies pass _paths. Readers still forbid every SQL write.
    from ..core_postgres import connect
    pg = connect(path, read_only=not write, pooled=True, spare_for=spare_for)
    if pg is not None:
        return pg
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    if write:
        db.execute("PRAGMA synchronous=FULL")
    else:
        db.execute("PRAGMA query_only=ON")
    return db


def _install_cut_bindings(db):
    # Standalone legacy cuts need positive evidence. Never recreate a moved or
    # retired platform task on the strength of a historical desk row alone.
    db.execute("""CREATE TABLE lifecycle_cut_tasks(
        desk TEXT NOT NULL, id TEXT NOT NULL, statement_sha256 TEXT NOT NULL, status TEXT NOT NULL,
        closed_reason TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0,
        task_rev INTEGER NOT NULL DEFAULT 1, closing_event TEXT, PRIMARY KEY(desk,id))""")
    db.execute("""CREATE VIEW lifecycle_tasks AS
        SELECT t.desk,t.id,t.statement_sha256,
               CASE WHEN (d.visibility!='public' OR t.visibility!='public') AND t.closing_event IS NULL
                    THEN 'closed' ELSE t.status END AS status,
               t.task_rev,t.closing_event,'platform' AS source
        FROM tasks t JOIN desks d ON d.slug=t.desk
        UNION ALL
        SELECT c.desk,c.id,c.statement_sha256,
               CASE WHEN d.visibility!='public' AND c.closing_event IS NULL
                    THEN 'closed' ELSE c.status END,
               c.task_rev,c.closing_event,'cut'
        FROM lifecycle_cut_tasks c JOIN desks d ON d.slug=c.desk
        WHERE NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=c.id)""")
    candidates = db.execute("""SELECT c.desk,c.id,c.descriptor FROM cut_tasks c
        JOIN goldbach_task_openings o ON o.desk=c.desk AND o.gap=c.id
        WHERE NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=c.id)
          AND EXISTS (SELECT 1 FROM cut_premises p JOIN desk_reductions r USING(desk,run)
                      WHERE p.desk=c.desk AND p.child=c.id AND r.state='live')""").fetchall()
    # The dev catalogue module uses Python 3.10+ type annotations. Older offline
    # runtimes keep these candidates unbound instead of bypassing its closed lists.
    if not candidates or sys.version_info < (3, 10):
        return 0
    if __package__.startswith("deploy."):
        from ... import reductions
    else:
        import reductions
    bound = []
    for desk, gap, descriptor in candidates:
        try:
            item = reductions.cut_descriptor(descriptor)
            statement = item["statement"]
            if not isinstance(statement, str) or not statement.strip():
                continue
            key = _hash(desk + "\n" + statement)[:24]
            if (item["id"] != gap or gap != f"L-{desk}-cut-{key}"
                    or item.get("claims_closed") or item.get("refutation")):
                continue
            bound.append((desk, gap, _hash(statement)))
        except (ValueError, KeyError, TypeError):
            continue
    db.executemany("""INSERT INTO lifecycle_cut_tasks(desk,id,statement_sha256,status)
                      VALUES(?,?,?,'open')""", bound)
    return len(bound)


def _guard_formal_leases(db):
    # Check the generation in the same SQLite write transaction as the claim,
    # including direct submissions. Do not reject verdict callbacks for old work.
    guard = """
        SELECT CASE WHEN NOT EXISTS (
          SELECT 1 FROM lifecycle_tasks t JOIN goldbach_task_openings o ON o.desk=t.desk AND o.gap=t.id
          WHERE t.desk=NEW.desk AND t.id=NEW.gap AND t.status='open' AND t.closing_event IS NULL
            AND t.task_rev=NEW.task_rev AND t.statement_sha256=NEW.statement_sha256
            AND t.statement_sha256<>''
            AND (NOT EXISTS (SELECT 1 FROM cut_tasks c WHERE c.desk=t.desk AND c.id=t.id)
              OR EXISTS (SELECT 1 FROM cut_premises p JOIN desk_reductions r USING(desk,run)
                         WHERE p.desk=t.desk AND p.child=t.id AND r.state='live'))
        ) THEN RAISE(ABORT,'stale or unbound formal lease') END;
    """
    db.execute(f"CREATE TRIGGER guard_formal_claim BEFORE INSERT ON goldbach_leases BEGIN {guard} END")
    db.execute(f"""CREATE TRIGGER guard_formal_submit BEFORE UPDATE OF submitted_at,pr,head,direct_submission
        ON goldbach_leases WHEN OLD.submitted_at IS NULL AND (NEW.submitted_at IS NOT NULL OR
        (OLD.pr IS NULL AND NEW.pr IS NOT NULL) OR (OLD.head IS NULL AND NEW.head IS NOT NULL)
        OR (OLD.direct_submission=0 AND NEW.direct_submission<>0)) BEGIN
        SELECT CASE WHEN OLD.released_at IS NOT NULL OR OLD.finished_at IS NOT NULL
                    THEN RAISE(ABORT,'inactive formal lease') END;
        {guard} END""")
    db.execute("""CREATE TRIGGER guard_formal_identity BEFORE UPDATE OF desk,gap,task_rev,statement_sha256
        ON goldbach_leases WHEN OLD.desk IS NOT NEW.desk OR OLD.gap IS NOT NEW.gap
         OR OLD.task_rev IS NOT NEW.task_rev OR OLD.statement_sha256 IS NOT NEW.statement_sha256
        BEGIN SELECT RAISE(ABORT,'formal lease binding is immutable'); END""")


def initialize_working_copy(directory, *, confirm_working_copy=False):
    """Offline, exclusive bootstrap on copies of the two migrated writable files."""
    _require(confirm_working_copy is True, "必须显式确认操作对象是独立工作副本")
    core, activity = _paths(directory)
    for path in (core, activity):
        _require(not any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")),
                 "初始化需要已停写、无旁文件的副本")
    workspace = uuid4().hex
    # ATTACH is limited to offline bootstrap with two rollback journals. Runtime
    # transactions below never hold both writer locks and do not assume 2PC.
    with closing(_connect(core, True)) as db:
        db.execute("ATTACH DATABASE ? AS act", (activity.as_uri() + "?mode=rw",))
        for alias, required in (("main", {"desks", "desk_sequences", "desk_reductions", "tasks",
                                         "goldbach_leases", "core_outbox", "actor_bans"}),
                                ("act", {"op_receipts", "activity_outbox", "task_display_leases",
                                         "display_heartbeat_credits"})):
            tables = {r[0] for r in db.execute(f"SELECT name FROM {alias}.sqlite_schema WHERE type='table'")}
            _require(required <= tables and "lifecycle_workspace" not in tables, "副本结构不合或已初始化")
            _require(db.execute(f"PRAGMA {alias}.journal_mode").fetchone()[0] == "delete",
                     "仅在离线 DELETE 日志模式下初始化")
            db.execute(f"PRAGMA {alias}.synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            for alias in ("main", "act"):
                db.execute(f"CREATE TABLE {alias}.lifecycle_workspace("
                           "protocol TEXT PRIMARY KEY, workspace_id TEXT NOT NULL)")
                db.execute(f"INSERT INTO {alias}.lifecycle_workspace VALUES (?,?)", (KIND, workspace))
            db.execute("ALTER TABLE tasks ADD COLUMN task_rev INTEGER NOT NULL DEFAULT 1 CHECK(task_rev>=1)")
            db.execute("ALTER TABLE tasks ADD COLUMN closing_event TEXT")
            cuts = _install_cut_bindings(db)
            db.execute("ALTER TABLE goldbach_leases ADD COLUMN task_rev INTEGER CHECK(task_rev>=1)")
            formal = db.execute("""UPDATE main.goldbach_leases AS l SET task_rev=1
                WHERE EXISTS (SELECT 1 FROM lifecycle_tasks t WHERE t.desk=l.desk AND t.id=l.gap
                    AND t.statement_sha256=l.statement_sha256 AND t.statement_sha256<>'')""").rowcount
            _guard_formal_leases(db)
            db.execute("ALTER TABLE act.task_display_leases ADD COLUMN task_rev INTEGER CHECK(task_rev>=1)")
            db.execute("CREATE INDEX act.display_by_rev ON task_display_leases(desk,gap,task_rev)")
            db.execute("""CREATE TABLE act.task_fences(
                desk TEXT NOT NULL, gap TEXT NOT NULL, task_rev INTEGER NOT NULL CHECK(task_rev>=1),
                statement_sha256 TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(desk,gap))""")
            db.execute("""INSERT INTO act.task_fences SELECT desk,id,task_rev,statement_sha256,status
                          FROM main.lifecycle_tasks WHERE id IS NOT NULL AND statement_sha256<>''""")
            mapped = db.execute("""UPDATE act.task_display_leases AS l SET task_rev=1
                WHERE EXISTS (SELECT 1 FROM act.task_fences f WHERE f.desk=l.desk AND f.gap=l.gap
                              AND f.statement_sha256=l.statement_sha256)""").rowcount
            unmapped = db.execute("SELECT count(*) FROM act.task_display_leases WHERE task_rev IS NULL").fetchone()[0]
            # Preserve every old row. Never move historical tasks to the desk that currently owns the ID.
            missing = [dict(row) for row in db.execute("""
                WITH old AS (
                  SELECT desk,gap FROM goldbach_task_openings UNION SELECT desk,id FROM dynamic_tasks
                  UNION SELECT desk,id FROM cut_tasks UNION SELECT desk,gap FROM goldbach_leases
                )
                SELECT desk,gap,'no_platform_binding' AS reason FROM old o
                WHERE NOT EXISTS (SELECT 1 FROM act.task_fences f WHERE f.desk=o.desk AND f.gap=o.gap)
                UNION SELECT desk,gap,'unmapped_lease' FROM act.task_display_leases WHERE task_rev IS NULL
                UNION SELECT desk,gap,'unmapped_formal_lease' FROM goldbach_leases WHERE task_rev IS NULL
                UNION SELECT t.desk,t.id,'missing_opening' FROM lifecycle_tasks t
                    WHERE t.status='open' AND NOT EXISTS (SELECT 1 FROM goldbach_task_openings o
                                                          WHERE o.desk=t.desk AND o.gap=t.id)
                ORDER BY 1,2,3""")]
    return dict(workspace_id=workspace, mapped_leases=mapped, unmapped_leases=unmapped,
                mapped_formal_leases=formal, legacy_cut_bindings=cuts, unmapped_tasks=missing)


def _credit_heartbeat_locked(db, row, uid, handle, desk, now):
    """Apply heartbeat bonus credit writes inside the activity write transaction."""
    row_lease_id, row_gap, row_sha, created_at, renewed_at, expires_at, credited_hours = row
    elapsed = max(0, renewed_at - created_at)
    completed_hours = elapsed // HEARTBEAT_BONUS_SECONDS
    credited_now = 0
    if completed_hours > credited_hours:
        for hour_index in range(credited_hours + 1, completed_hours + 1):
            inserted = db.execute("""
                INSERT OR IGNORE INTO display_heartbeat_credits(
                    desk, lease_id, hour_index, github_uid, handle, gap, points, credited_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (desk, row_lease_id, hour_index, uid, handle, row_gap, HEARTBEAT_BONUS_POINTS, now))
            if inserted.rowcount:
                credited_now += HEARTBEAT_BONUS_POINTS
        db.execute(
            "UPDATE task_display_leases SET credited_hours=?, handle=? WHERE lease_id=?",
            (completed_hours, handle, row_lease_id),
        )
        credited_hours = completed_hours
    return (row_lease_id, row_gap, row_sha, created_at, expires_at, elapsed, credited_hours, credited_now)


def _build_heartbeat_payload(db, credited, uid, desk, now, gap_info):
    """Read post-commit aggregates and assemble the heartbeat response payload."""
    row_lease_id, row_gap, row_sha, created_at, expires_at, elapsed, credited_hours, credited_now = credited
    total_bonus = db.execute(
        "SELECT COALESCE(SUM(points), 0) FROM display_heartbeat_credits WHERE desk=? AND github_uid=?",
        (desk, uid),
    ).fetchone()[0]
    reported_users = db.execute(
        "SELECT COUNT(*) FROM task_display_leases WHERE desk=? AND gap=? AND statement_sha256=? AND expires_at>?",
        (desk, row_gap, row_sha, now),
    ).fetchone()[0]
    payload = {
        "lease_id": row_lease_id,
        "gap": row_gap,
        "task_closed": False,
        "gap_status": gap_info["gap_status"],
        "active_claims": gap_info["active_claims"],
        "pending_verifications": gap_info["pending_verifications"],
        "reported_users": reported_users,
        "expires_at": expires_at,
        "elapsed_seconds": elapsed,
        "credited_hours": credited_hours,
        "credited_now": credited_now,
        "heartbeat_bonus_points": total_bonus,
        "next_bonus_at": created_at + (credited_hours + 1) * HEARTBEAT_BONUS_SECONDS,
    }
    if gap_info["reward_closes_at"] is not None:
        payload["reward_closes_at"] = gap_info["reward_closes_at"]
    return 200, payload


def account_heartbeat(db, row, uid, handle, desk, now, gap_info):
    """Account and build the response inside the same write transaction as the lease."""
    credited = _credit_heartbeat_locked(db, row, uid, handle, desk, now)
    return _build_heartbeat_payload(db, credited, uid, desk, now, gap_info)


class Lifecycle:
    """One operation opens short-lived connections. Only bound, trusted callers may send commands."""

    def __init__(self, directory, *, checkpoint=None):
        self.core_path, self.activity_path = _paths(directory)
        self._checkpoint = checkpoint or (lambda point: None)
        self._workspace = None
        core_is_pg = False
        for path in (self.core_path, self.activity_path):
            with self._db(path) as db:
                if path is self.core_path and hasattr(db, "pg"):
                    core_is_pg = True
                self._workspace = self._identity(db)
        self._slots = _display_slots(
            self._workspace,
            limit=DISPLAY_SLOTS_PG if core_is_pg else DISPLAY_SLOTS_SQLITE,
        )
        self._display_reads = DisplayReads()

    @staticmethod
    def _identity(db):
        try:
            row = db.execute("SELECT workspace_id FROM lifecycle_workspace WHERE protocol=?", (KIND,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table: lifecycle_workspace" not in str(exc):
                raise
            raise LifecycleError("请先显式初始化工作副本") from exc
        _require(row and row[0], "工作副本协议不匹配")
        return row[0]

    @contextmanager
    def _db(self, path, phase=None, *, spare_for=None):
        _paths(path.parent)
        lock_ctx = db_write_lock(path) if (phase and path == self.activity_path) else nullcontext()
        with lock_ctx:
            with closing(_connect(path, bool(phase), spare_for=spare_for)) as db:
                if self._workspace is not None:
                    if hasattr(db, "pg"):
                        # core_postgres._validate() already verified (schema, workspace_id)
                        # against lifecycle_workspace on this checkout.
                        _require(db.workspace == self._workspace, "工作副本批次不匹配")
                    else:
                        _require(self._identity(db) == self._workspace, "工作副本批次不匹配")
                with db:
                    # A borrowed PostgreSQL reader must see the visibility check,
                    # reductions and their premises in the same committed snapshot.
                    begin = "BEGIN ISOLATION LEVEL REPEATABLE READ" if spare_for is not None else "BEGIN"
                    if phase:
                        for attempt in range(3):
                            try:
                                db.execute("BEGIN IMMEDIATE")
                                break
                            except sqlite3.OperationalError as exc:
                                msg = str(exc).lower()
                                if attempt >= 2 or ("locked" not in msg and "busy" not in msg):
                                    raise
                                time.sleep(0.05 * (attempt + 1))
                    else:
                        db.execute(begin)
                    yield db
                    if phase:
                        self._checkpoint(phase + ".before_commit")
        if phase:
            self._checkpoint(phase + ".after_commit")

    @staticmethod
    def _find_task(db, desk, gap):
        row = db.execute("""SELECT desk,id AS gap,statement_sha256,task_rev,status,closing_event,source,
                EXISTS(SELECT 1 FROM cut_tasks c WHERE c.desk=t.desk AND c.id=t.id) AS is_cut
            FROM lifecycle_tasks t WHERE desk=? AND id=? AND statement_sha256<>''""", (desk, gap)).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _task(db, desk, gap):
        row = Lifecycle._find_task(db, desk, gap)
        _require(row, "未知任务或无可靠的原桌绑定")
        return row

    def find_ticket(self, desk, gap):
        with self._db(self.core_path) as db:
            return self._find_task(db, desk, gap)

    def ticket(self, desk, gap):
        with self._db(self.core_path) as db:
            return self._task(db, desk, gap)

    @staticmethod
    def _ensure_cut_fence(db, desk, gap, sha):
        # New cut premises are committed with their parent in the core. The
        # first display or close materializes revision 1 in its own transaction.
        # A delayed first display can never replace a later close/reopen fence.
        db.execute("""INSERT INTO task_fences(desk,gap,task_rev,statement_sha256,status)
                      VALUES(?,?,1,?,'open') ON CONFLICT(desk,gap) DO NOTHING""",
                   (desk, gap, sha))

    def _begin(self, desk, gap, event_id, expected_rev, action, reason, now):
        _require(isinstance(event_id, str) and event_id.strip() and positive_id(expected_rev, 2**63-2)
                 and isinstance(reason, str), "事件号、原因或任务版本无效")
        request = dict(desk=desk, gap=gap, event_id=event_id, expected_rev=expected_rev,
                       action=action, reason=reason)
        initial, intermediate, final = TRANSITIONS[action]
        with self._db(self.core_path, "intent") as db:
            old = db.execute("SELECT * FROM core_outbox WHERE event_id=?", (event_id,)).fetchone()
            if old:
                saved = json.loads(old["payload_json"])
                _require(old["kind"] == KIND and saved.get("request") == request, "同号事件内容冲突")
                return dict(event_id=event_id, task_rev=expected_rev+1,
                            status=intermediate if old["processed_at"] is None else final)
            task = self._task(db, desk, gap)
            _require(task["task_rev"] == expected_rev and task["status"] == initial, "任务版本过期或状态不允许")
            ts = _now(now)
            table = "tasks" if task["source"] == "platform" else "lifecycle_cut_tasks"
            changed = db.execute(f"""UPDATE {table} SET task_rev=task_rev+1, status=?, closing_event=?, updated_at=?
                WHERE desk=? AND id=? AND task_rev=? AND status=? AND closing_event IS NULL""",
                (intermediate, event_id, ts, desk, gap, expected_rev, initial))
            _require(changed.rowcount == 1, "任务已有进行中的操作")
            payload = _json(dict(request=request, statement_sha256=task["statement_sha256"],
                                 source=task["source"], is_cut=task["is_cut"]))
            db.execute("INSERT INTO core_outbox(event_id,kind,payload_json,created_at) VALUES(?,?,?,?)",
                       (event_id, KIND, payload, ts))
        return dict(event_id=event_id, task_rev=expected_rev+1, status=intermediate)

    def begin_close(self, desk, gap, *, event_id, expected_rev, reason="closed", now=None):
        return self._begin(desk, gap, event_id, expected_rev, "close", reason, now)

    def close(self, desk, gap, *, event_id, expected_rev, reason="closed", now=None):
        self.begin_close(desk, gap, event_id=event_id, expected_rev=expected_rev, reason=reason, now=now)
        return self.process(event_id, now=now)

    def reopen(self, desk, gap, *, event_id, expected_rev, now=None):
        self._begin(desk, gap, event_id, expected_rev, "reopen", "", now)
        return self.process(event_id, now=now)

    def process(self, event_id, *, now=None):
        """Apply an exact local outbox record. A caller cannot supply an unchecked ack."""
        with self._db(self.core_path) as db:
            event = db.execute("SELECT * FROM core_outbox WHERE kind=? AND event_id=?", (KIND,event_id)).fetchone()
            _require(event, "未找到关题或重开事件")
            payload = json.loads(event["payload_json"])
            req = payload["request"]
            _require(req["event_id"] == event_id, "待办事件号不匹配")
            initial, pending, final = TRANSITIONS[req["action"]]
            desk, gap, version = req["desk"], req["gap"], req["expected_rev"]
            sha = payload["statement_sha256"]
            if event["processed_at"] is None:
                task = self._task(db,desk,gap)
                _require((task["task_rev"],task["status"],task["statement_sha256"]) ==
                         (version+1,pending,sha), "待办与核心任务不符")
        op_id, request_hash = KIND + ":" + event_id, _hash(event["payload_json"])
        with self._db(self.activity_path, "activity") as db:
            receipt = db.execute("SELECT * FROM op_receipts WHERE op_id=?", (op_id,)).fetchone()
            if receipt:
                _require(receipt["kind"] == KIND and receipt["request_hash"] == request_hash, "活动回执冲突")
                result = json.loads(receipt["result_json"])
                _require((result["event_id"],result["task_rev"],result["status"]) ==
                         (event_id,version+1,final), "回执版本不符")
            else:
                _require(event["processed_at"] is None, "已完成事件缺少回执")
                if payload.get("is_cut", payload["source"] == "cut") and version == 1 and initial == "open":
                    self._ensure_cut_fence(db, desk, gap, sha)
                changed = db.execute("""UPDATE task_fences SET task_rev=task_rev+1,status=?
                    WHERE desk=? AND gap=? AND task_rev=? AND status=? AND statement_sha256=?""",
                    (final,desk,gap,version,initial,sha))
                _require(changed.rowcount == 1, "活动任务版本或摘要不符，拒绝确认")
                removed = db.execute("""DELETE FROM task_display_leases WHERE desk=? AND gap=?
                    AND task_rev=? AND statement_sha256=?""", (desk,gap,version,sha)).rowcount
                result = dict(event_id=event_id, status=final, task_rev=version+1, removed=removed)
                db.execute("INSERT INTO op_receipts(op_id,kind,request_hash,result_json,created_at) VALUES(?,?,?,?,?)",
                           (op_id,KIND,request_hash,_json(result),_now(now)))
            if event["processed_at"] is None:
                fence = db.execute("SELECT task_rev,status,statement_sha256 FROM task_fences "
                                   "WHERE desk=? AND gap=?", (desk,gap)).fetchone()
                _require(fence and tuple(fence) == (version+1,final,sha), "活动版本未确认")
        if event["processed_at"] is not None:
            return result
        with self._db(self.core_path, "final") as db:
            ts = _now(now)
            current = db.execute("SELECT processed_at,payload_json FROM core_outbox WHERE kind=? AND event_id=?",
                                 (KIND,event_id)).fetchone()
            _require(current and current["payload_json"] == event["payload_json"], "确认与原始待办不匹配")
            if current["processed_at"] is not None:
                return result
            table = "tasks" if payload["source"] == "platform" else "lifecycle_cut_tasks"
            _require(self._task(db,desk,gap)["source"] == payload["source"], "任务归属已变化")
            changed = db.execute(f"""UPDATE {table} SET status=?, closed_reason=?, closing_event=NULL, updated_at=?
                WHERE desk=? AND id=? AND status=? AND task_rev=? AND statement_sha256=? AND closing_event=?""",
                (final,req["reason"],ts,desk,gap,pending,version+1,sha,event_id))
            _require(changed.rowcount == 1, "核心任务已变化，拒绝最终确认")
            if final == "closed":
                db.execute("""UPDATE goldbach_leases SET released_at=?, release_reason='superseded',
                    private_diagnostic=coalesce(private_diagnostic,?)
                    WHERE desk=? AND gap=? AND statement_sha256=? AND verdict IS NULL AND released_at IS NULL
                    AND task_rev=? AND finished_at IS NULL AND submitted_at IS NULL AND +run_id IS NULL
                    AND pr IS NULL AND head IS NULL AND receipt_id IS NULL AND received_at IS NULL
                    AND checking_at IS NULL AND kernel_verified_at IS NULL AND points IS NULL""",
                    (ts,("Task closed in control plane: "+req["reason"])[:4000],desk,gap,sha,version))
            db.execute("UPDATE core_outbox SET processed_at=? WHERE event_id=? AND kind=?", (ts,event_id,KIND))
        return result

    def recover(self, *, now=None):
        with self._db(self.core_path) as db:
            # Sort only pending events, avoiding an ordered rowid scan of all SQLite history.
            events = db.execute("SELECT event_id FROM core_outbox WHERE kind=? AND processed_at IS NULL ORDER BY +seq",
                                (KIND,)).fetchall()
        return [self.process(row[0], now=now) for row in events]

    def activity_reader(self):
        return self._db(self.activity_path)

    def display_counts(self, desk, now, gap=None):
        return self._display_reads.read(self._display_counts, desk, now, gap)

    def _display_counts(self, desk, now, gaps):
        # A lease observed in the snapshot can outlive a successful proof by
        # up to one heartbeat window. Preserve that historical count until
        # expiry, without granting permission to renew or earn new points.
        sql = """SELECT l.gap,l.statement_sha256,count(*) FROM task_display_leases l
                 JOIN task_fences f USING(desk,gap,statement_sha256,task_rev)
                 WHERE (f.status='open' OR (f.task_rev=1 AND f.status IN ('proved','refuted')))
                   AND l.desk=? AND l.expires_at>?"""
        args = [desk, now]
        if None not in gaps:
            sql += " AND l.gap IN (" + ",".join("?" for _ in gaps) + ")"
            args.extend(gaps)
        with self.activity_reader() as db:
            return {(g,s): n for g,s,n in db.execute(sql + " GROUP BY l.gap,l.statement_sha256",args)}

    @staticmethod
    def _display_info(db, task, now, catalogue, *, preloaded=None):
        """Check the served catalogue as well as the authoritative core snapshot."""
        desk, gap = task["desk"], task["gap"]
        has_opening = (
            bool(preloaded["has_opening"])
            if preloaded is not None
            else db.execute("SELECT 1 FROM goldbach_task_openings WHERE desk=? AND gap=?", (desk, gap)).fetchone() is not None
        )
        if not has_opening:
            return dict(closed=True, gap_status="removed")
        if task["status"] != "open":
            return dict(closed=True, gap_status=task["status"])
        if catalogue is not None:
            item = catalogue.get(gap)
            if item is None:
                row = db.execute("SELECT descriptor FROM cut_tasks WHERE desk=? AND id=?", (desk, gap)).fetchone()
                if not row:
                    return dict(closed=True, gap_status="removed")
                if __package__.startswith("deploy."):
                    from ... import reductions
                else:
                    import reductions
                item = reductions.cut_descriptor(row[0])
            if _hash(item["statement"]) != task["statement_sha256"]:
                return dict(closed=True, gap_status="statement_changed")
            if item.get("claims_closed") or item.get("refutation"):
                return dict(closed=True, gap_status="refuted" if item.get("refutation") else "claims_closed")
        if task["is_cut"]:
            # Match reductions.inactive_tasks on the raw, multi-desk connection.
            # UNION visits each ancestor once, even for shared or cyclic cuts.
            roots = db.execute("""
                WITH RECURSIVE ancestors(id) AS (
                    SELECT r.parent FROM cut_premises p JOIN desk_reductions r USING(desk,run)
                    WHERE p.desk=? AND p.child=? AND r.state='live'
                    UNION
                    SELECT r.parent FROM ancestors a
                    JOIN cut_premises p ON p.desk=? AND p.child=a.id
                    JOIN desk_reductions r ON r.desk=p.desk AND r.run=p.run
                    WHERE r.state='live'
                )
                SELECT id FROM ancestors a WHERE NOT EXISTS (
                    SELECT 1 FROM cut_tasks c WHERE c.desk=? AND c.id=a.id
                )
            """, (desk, gap, desk, desk))
            if not any(catalogue is None or row[0] in catalogue for row in roots):
                return dict(closed=True, gap_status="cut_inactive")
        if (
            preloaded is not None
            and preloaded["alias_target"] is None
            and not preloaded["has_reverse_alias"]
        ):
            cutoff = preloaded["direct_reward_closes_at"]
            if cutoff is None:
                if preloaded["direct_assembled"]:
                    return dict(closed=True, gap_status="proved")
                if preloaded["direct_refuted"]:
                    return dict(closed=True, gap_status="refuted")
                if preloaded["direct_proved"]:
                    return dict(closed=True, gap_status="proved")
            return dict(
                active_claims=preloaded["active_claims"],
                pending_verifications=preloaded["pending_verifications"],
                reward_closes_at=cutoff,
                gap_status="open" if cutoff is None else "reward_window_open",
            )
        alias_target = (
            preloaded["alias_target"]
            if preloaded is not None
            else (
                (row := db.execute(
                    "SELECT target FROM goldbach_resolution_targets WHERE desk=? AND gap=?", (desk, gap)
                ).fetchone())
                and row[0]
            )
        )
        target = alias_target if alias_target else gap
        target_sha = task["statement_sha256"]
        if alias_target:
            binding = db.execute("SELECT statement_sha256 FROM lifecycle_tasks WHERE desk=? AND id=?", (desk, target)).fetchone()
            if not binding:
                return dict(closed=True, gap_status="removed")
            target_sha = binding[0]
        pool = db.execute("SELECT closes_at FROM reward_pools WHERE desk=? AND target=? AND version=?",
                          (desk, target, target_sha)).fetchone()
        cutoff = pool[0] if pool else None
        if cutoff is None:
            keys = [target] + [r[0] for r in db.execute(
                "SELECT gap FROM goldbach_resolution_targets WHERE desk=? AND target=?", (desk, target))]
            params = ",".join("?" for _ in keys)
            checks = (
                ("proved", f"SELECT 1 FROM assembled_proofs WHERE desk=? AND gap IN ({params})"),
                ("refuted", f"""SELECT 1 FROM goldbach_leases WHERE desk=? AND gap IN ({params})
                                AND kind='refute' AND verdict='ACCEPTED'"""),
                ("proved", f"""SELECT 1 FROM verdicts WHERE desk=? AND json_extract(CAST(body AS TEXT),'$.lemma_id')
                               IN ({params}) AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                               AND coalesce(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'"""),
            )
            for status, sql in checks:
                if db.execute(sql + " LIMIT 1", (desk, *keys)).fetchone():
                    return dict(closed=True, gap_status=status)
        if preloaded is not None:
            active, pending = preloaded["active_claims"], preloaded["pending_verifications"]
        else:
            active, pending = db.execute("""SELECT count(*)-count(submitted_at),count(submitted_at)
                FROM goldbach_leases WHERE desk=? AND gap=? AND (expires_at>? OR
                (reward_pool_id IS NOT NULL AND received_at IS NOT NULL)) AND released_at IS NULL
                AND finished_at IS NULL""", (desk, gap, now)).fetchone()
        return dict(active_claims=active, pending_verifications=pending, reward_closes_at=cutoff,
                    gap_status="open" if cutoff is None else "reward_window_open")

    @staticmethod
    def _display_core_snapshot(db, uid, handle, desk, gap, ts):
        """Fetch ban, task, opening, resolution status and lease counts in one core query."""
        return db.execute(
            """
            WITH active_ban AS (
                SELECT reason, expires_at FROM actor_bans
                WHERE (actor_key IN (?,?) OR github_uid=? OR handle=?)
                  AND (expires_at IS NULL OR expires_at>?)
                ORDER BY CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END DESC, created_at DESC
                LIMIT 1
            ),
            target_task AS (
                SELECT desk, id AS gap, statement_sha256, task_rev, status, closing_event, source,
                       EXISTS(SELECT 1 FROM cut_tasks c WHERE c.desk=t.desk AND c.id=t.id) AS is_cut
                FROM lifecycle_tasks t
                WHERE desk=? AND id=? AND statement_sha256<>''
                LIMIT 1
            ),
            alias_row AS (
                SELECT target FROM goldbach_resolution_targets WHERE desk=? AND gap=? LIMIT 1
            ),
            direct_pool AS (
                SELECT r.closes_at FROM reward_pools r JOIN target_task t
                  ON r.desk=t.desk AND r.target=t.gap AND r.version=t.statement_sha256
                LIMIT 1
            ),
            lease_counts AS (
                SELECT count(*) - count(submitted_at) AS active_claims,
                       count(submitted_at) AS pending_verifications
                FROM goldbach_leases
                WHERE desk=? AND gap=?
                  AND (expires_at>? OR (reward_pool_id IS NOT NULL AND received_at IS NOT NULL))
                  AND released_at IS NULL AND finished_at IS NULL
            )
            SELECT
                EXISTS(SELECT 1 FROM active_ban) AS has_ban,
                (SELECT reason FROM active_ban) AS ban_reason,
                (SELECT expires_at FROM active_ban) AS ban_expires_at,
                t.desk, t.gap, t.statement_sha256, t.task_rev, t.status, t.closing_event, t.source, t.is_cut,
                EXISTS(SELECT 1 FROM goldbach_task_openings o WHERE o.desk=? AND o.gap=?) AS has_opening,
                (SELECT target FROM alias_row) AS alias_target,
                EXISTS(SELECT 1 FROM goldbach_resolution_targets r WHERE r.desk=? AND r.target=?) AS has_reverse_alias,
                (SELECT closes_at FROM direct_pool) AS direct_reward_closes_at,
                CASE WHEN t.status = 'open'
                      AND NOT EXISTS(SELECT 1 FROM alias_row)
                      AND NOT EXISTS(SELECT 1 FROM goldbach_resolution_targets r WHERE r.desk=? AND r.target=?)
                      AND (SELECT closes_at FROM direct_pool) IS NULL
                      AND EXISTS(SELECT 1 FROM assembled_proofs WHERE desk=? AND gap=?)
                     THEN 1 ELSE 0 END AS direct_assembled,
                CASE WHEN t.status = 'open'
                      AND NOT EXISTS(SELECT 1 FROM alias_row)
                      AND NOT EXISTS(SELECT 1 FROM goldbach_resolution_targets r WHERE r.desk=? AND r.target=?)
                      AND (SELECT closes_at FROM direct_pool) IS NULL
                      AND EXISTS(SELECT 1 FROM goldbach_leases WHERE desk=? AND gap=? AND kind='refute' AND verdict='ACCEPTED')
                     THEN 1 ELSE 0 END AS direct_refuted,
                CASE WHEN t.status = 'open'
                      AND NOT EXISTS(SELECT 1 FROM alias_row)
                      AND NOT EXISTS(SELECT 1 FROM goldbach_resolution_targets r WHERE r.desk=? AND r.target=?)
                      AND (SELECT closes_at FROM direct_pool) IS NULL
                      AND EXISTS(SELECT 1 FROM verdicts WHERE desk=?
                                 AND json_extract(CAST(body AS TEXT),'$.lemma_id')=?
                                 AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                                 AND coalesce(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove')
                     THEN 1 ELSE 0 END AS direct_proved,
                lc.active_claims,
                lc.pending_verifications
            FROM (SELECT 1 AS _one) AS _seed
            LEFT JOIN target_task t ON TRUE
            CROSS JOIN lease_counts lc
            """,
            (
                f"uid:{uid}", f"handle:{handle}", uid, handle, ts,
                desk, gap,
                desk, gap,
                desk, gap, ts,
                desk, gap,
                desk, gap,
                desk, gap, desk, gap,
                desk, gap, desk, gap,
                desk, gap, desk, gap,
            ),
        ).fetchone()

    def display(self, action, *, uid, handle, desk, gap=None, lease_id=None, now=None, ticket=None,
                catalogue=None):
        """Internal authenticated entry. An optional expected ticket is never trusted as current state."""
        with self._slots:
            return self._display(action, uid, handle, desk, gap, lease_id, now, ticket, catalogue)

    def _display(self, action, uid, handle, desk, gap, lease_id, now, ticket, catalogue):
        handle = canonical_handle(handle)
        if not positive_id(uid) or not handle:
            return error(400, "invalid_identity")
        if action not in ("register","switch","renew"):
            return error(400, "invalid_action")
        if action != "register" and not positive_id(lease_id):
            return error(400, "invalid_lease_id")
        if action == "renew":
            with self.activity_reader() as db:
                lease = db.execute("""SELECT gap,statement_sha256,task_rev,expires_at FROM task_display_leases
                    WHERE lease_id=? AND github_uid=? AND desk=?""", (lease_id,uid,desk)).fetchone()
            if not lease or lease["expires_at"] <= _now(now):
                return error(410, "display_lease_inactive")
            if lease["task_rev"] is None:
                return error(409, "unmapped_display_lease")
            gap = lease["gap"]
        if not isinstance(gap, str) or not gap:
            return error(400, "invalid_gap")

        def closed(status, activity=None):
            result = dict(error="task_closed", task_closed=True, gap=gap, gap_status=status)
            if action == "renew" and catalogue is not None:
                # The public Desk contract releases the reporting slot. Match the
                # exact lease observed before waiting, including its generation.
                writer = nullcontext(activity) if activity is not None else self._db(self.activity_path, "display")
                with writer as conn:
                    deleted = conn.execute("""DELETE FROM task_display_leases
                        WHERE lease_id=? AND github_uid=? AND desk=? AND gap=?
                          AND task_rev=? AND statement_sha256=?""",
                        (lease_id, uid, desk, gap, lease["task_rev"], lease["statement_sha256"]))
                    result["lease_released"] = deleted.rowcount == 1
            return 409, result

        with self._db(self.core_path) as db:
            ts = _now(now)
            snap = self._display_core_snapshot(db, uid, handle, desk, gap, ts)
            if snap["has_ban"]:
                return 403, {
                    "error": "account_banned",
                    "reason": snap["ban_reason"] or "",
                    "expires_at": snap["ban_expires_at"],
                    "permanent": snap["ban_expires_at"] is None,
                }
            if snap["desk"] is None:
                return error(404, "unknown_gap")
            task = {
                "desk": snap["desk"],
                "gap": snap["gap"],
                "statement_sha256": snap["statement_sha256"],
                "task_rev": snap["task_rev"],
                "status": snap["status"],
                "closing_event": snap["closing_event"],
                "source": snap["source"],
                "is_cut": snap["is_cut"],
            }
            closing = getattr(self, "ci_closing", None)
            if closing is not None and closing(gap, task["statement_sha256"]):
                return closed("merged_pending_settlement")
            if ticket is not None and task != ticket:
                return error(409, "stale_task_version")
            info = self._display_info(db, task, ts, catalogue, preloaded=snap)
        sha, rev = task["statement_sha256"], task["task_rev"]
        if info.get("closed"):
            return closed(info["gap_status"])
        self._checkpoint("display.after_read")
        with self._db(self.activity_path, "display") as db:
            # Read time again after acquiring the write lock. A delayed renewal must
            # respect BOTH the activity fence and the lease/reward deadlines.
            ts = _now(now)
            if task["is_cut"] and rev == 1 and action != "renew":
                self._ensure_cut_fence(db, desk, gap, sha)
            if not db.execute("""SELECT 1 FROM task_fences WHERE desk=? AND gap=? AND task_rev=?
                    AND statement_sha256=? AND status='open'""", (desk,gap,rev,sha)).fetchone():
                return error(409, "stale_task_version")
            if info["reward_closes_at"] is not None and ts >= info["reward_closes_at"]:
                return closed("reward_window_closed", db)
            returning = " RETURNING lease_id,gap,statement_sha256,created_at,renewed_at,expires_at,credited_hours"
            deadline = ts + WORKBENCH_WINDOW
            if action == "renew":
                row = db.execute("""UPDATE task_display_leases SET handle=?,renewed_at=max(renewed_at,?),
                    expires_at=max(expires_at,?) WHERE lease_id=? AND github_uid=? AND desk=? AND gap=?
                    AND task_rev=? AND statement_sha256=? AND expires_at>?""" + returning,
                    (handle,ts,deadline,lease_id,uid,desk,gap,rev,sha,ts)).fetchone()
                if not row:
                    return error(410, "display_lease_inactive")
            else:
                if action == "switch":
                    changed = db.execute("""DELETE FROM task_display_leases WHERE lease_id=? AND github_uid=?
                        AND task_rev IS NOT NULL AND expires_at>?""", (lease_id,uid,ts))
                    if not changed.rowcount:
                        return error(409, "stale_display_lease")
                db.execute("DELETE FROM task_display_leases WHERE expires_at<=? AND task_rev IS NOT NULL", (ts,))
                row = db.execute("""INSERT INTO task_display_leases(github_uid,desk,gap,statement_sha256,
                    created_at,renewed_at,expires_at,handle,task_rev) VALUES(?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(github_uid) DO UPDATE SET handle=excluded.handle,
                    renewed_at=max(renewed_at,excluded.renewed_at),expires_at=max(expires_at,excluded.expires_at)
                    WHERE desk=excluded.desk AND gap=excluded.gap AND task_rev=excluded.task_rev
                    AND statement_sha256=excluded.statement_sha256""" + returning,
                    (uid,desk,gap,sha,ts,ts,deadline,handle,rev)).fetchone()
                if not row:
                    active = db.execute("SELECT lease_id,desk,gap,task_rev FROM task_display_leases WHERE github_uid=?",
                                        (uid,)).fetchone()
                    if active["task_rev"] is None:
                        return error(409, "unmapped_display_lease")
                    return 409, dict(error="already_reporting", lease_id=active[0], desk=active[1], gap=active[2])
            credited = _credit_heartbeat_locked(db, row, uid, handle, desk, ts)
        # Run read-only aggregate queries after releasing the activity write lock so
        # concurrent display renewals do not queue behind 37k-row credit scans.
        with self.activity_reader() as rdb:
            return _build_heartbeat_payload(rdb, credited, uid, desk, ts, info)
