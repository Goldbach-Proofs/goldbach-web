"""Durable CI receipts in the active core workspace. Only the writer runs consumers."""
from contextlib import contextmanager
import json
import logging
import re
import threading
import time

from .errors import StoreError

LOG = logging.getLogger(__name__)
EVENTS = {"completed": "ci4.result", "cancelled": "ci4.result", "phase": "ci4.progress",
          "running": "ci4.progress", "leck_observation": "ci4.obs"}
ARCHIVES = {"archived": "ci4.win", "alternative": "ci4.archive", "duplicate": "ci4.archive",
            "conflict": "ci4.archive"}


def _row(body, now):
    if not isinstance(body, dict) or any(
        not isinstance(body.get(k), str) or not body[k].strip() or len(body[k]) > 256
        for k in ("event_id", "job_id")
    ) or ":" in body["job_id"]:
        raise StoreError("invalid_webhook", "invalid CI receipt identity", status=422)
    if "archive_status" in body:
        kind = ARCHIVES.get(str(body["archive_status"]))
        if ("event_type" in body or not isinstance(body.get("module"), str) or not body["module"].strip()
                or (kind == "ci4.win" and not re.fullmatch("[0-9a-fA-F]{40}", str(body.get("commit_sha"))))):
            kind = None
    else:
        kind = EVENTS.get(str(body.get("event_type")))
    if not kind:
        raise StoreError("invalid_webhook", "invalid CI event or archive", status=422)
    key = "ci4:" + body["job_id"] + ":" + body["event_id"]
    return key, kind, json.dumps(body, ensure_ascii=False, separators=(",", ":")), now


class CiInbox:
    def __init__(self, plane):
        self.plane = plane
        self.store = plane.store
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.wake = [threading.Event(), threading.Event()]
        self.threads = []
        self.winners = {}
        self.store.three_db_lifecycle.ci_closing = self.store.ci_closing
        for desk in (getattr(plane.app_view, "DESKS", None) or {}).values():
            lifecycle = getattr(desk, "three_db_lifecycle", None)
            if lifecycle is not None:
                lifecycle.ci_closing = self.store.ci_closing
        with self.store._read_core() as db:
            pending = db.execute("""SELECT event_id,payload_json FROM core_outbox
                WHERE processed_at IS NULL AND kind='ci4.win'""").fetchall()
            for i in range(0, len(pending), 32):
                self._register(db, {r["event_id"]: json.loads(r["payload_json"]) for r in pending[i:i+32]})

    @contextmanager
    def _writer(self):
        if hasattr(self.store._conn, "pg"):
            with self.store._pg_pooled_write_conn() as db:
                yield db
        else:
            with self.store._tx(changed=lambda: False):
                yield self.store._conn

    def _register(self, db, pending):
        if not pending:
            return
        by_job = {v["job_id"]: (k, v) for k, v in pending.items()}
        marks = ",".join("?" for _ in by_job)
        rows = db.execute(f"""SELECT j.id,j.payload_json,t.id AS task_id,t.statement_sha256,s.module
            FROM jobs j JOIN submissions s ON s.id=j.target_id JOIN tasks t ON t.id=s.task_id
            WHERE j.id IN ({marks}) AND j.kind='verify' AND j.state NOT IN ('cancelled','failed')
              AND (j.state!='completed' OR json_extract(j.result_json,'$.verdict')='accepted')
              AND j.desk=t.desk AND t.status='open' """, tuple(by_job)).fetchall()
        for row in rows:
            key, body = by_job[row["id"]]
            if (body.get("task_id") == row["task_id"] and body["module"] == row["module"]
                    and json.loads(row["payload_json"]).get("statement_sha256") == row["statement_sha256"]):
                self.winners[key] = (row["task_id"], row["statement_sha256"])
        self.store.set_ci_closing(dict(self.winners.values()))

    def accept(self, events):
        if not isinstance(events, list) or not 1 <= len(events) <= 32:
            raise StoreError("invalid_batch", "expected 1 to 32 CI events", status=422)
        now = int(time.time())
        rows = [_row(e, now) for e in events]
        values = ",".join("(?,?,?,?)" for _ in rows)
        # A retry after a lost response must also restore fences if the previous
        # process died after INSERT. Never re-arm an already processed receipt.
        with self.lock, self._writer() as db:
            db.execute(f"""INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
                VALUES {values} ON CONFLICT(event_id) DO NOTHING""", tuple(x for row in rows for x in row))
            wins = [key for key, kind, *_ in rows if kind == "ci4.win"]
            if wins:
                marks = ",".join("?" for _ in wins)
                pending = db.execute(f"""SELECT event_id,payload_json FROM core_outbox
                    WHERE event_id IN ({marks}) AND processed_at IS NULL AND kind='ci4.win'""", tuple(wins))
                self._register(db, {r["event_id"]: json.loads(r["payload_json"]) for r in pending.fetchall()})
        for _, kind, *_ in rows:
            self.wake[kind == "ci4.obs"].set()
        return [event["event_id"] for event in events]

    def _pick(self, telemetry):
        # Scan only pending metadata, never the receipt history or all the proof bodies.
        # An archive may arrive before its prerequisite has left this queue.
        with self.store._read_core(short=True) as db:
            if telemetry:
                return db.execute("""SELECT seq,event_id,kind,payload_json,attempts FROM core_outbox
                    WHERE processed_at IS NULL AND kind='ci4.obs' AND next_retry_at<=?
                    ORDER BY next_retry_at,seq LIMIT 16""", (int(time.time()),)).fetchall()
            rows = db.execute("""SELECT seq,event_id,kind,next_retry_at FROM core_outbox
                WHERE processed_at IS NULL AND kind IN ('ci4.result','ci4.win','ci4.archive','ci4.progress')
                ORDER BY +seq""").fetchall()
            results = {r["event_id"].split(":", 2)[1] for r in rows if r["kind"] == "ci4.result"}
            wins = {r["event_id"].split(":", 2)[1] for r in rows if r["kind"] == "ci4.win"}
            now = int(time.time())
            priority, normal = [], []
            for r in rows:
                job = r["event_id"].split(":", 2)[1]
                if r["next_retry_at"] > now or (r["kind"] in ("ci4.win", "ci4.archive") and job in results):
                    continue
                target = priority if job in wins and r["kind"] in ("ci4.win", "ci4.result") else normal
                target.append(r["seq"])
            # Mix recent winners with the oldest, reserving regular verdict capacity.
            if len(priority) > 12:
                priority = priority[-4:] + priority[:-4]
            ids = (priority[:12] + normal + priority[12:])[:16]
            if not ids:
                return []
            marks = ",".join("?" for _ in ids)
            return db.execute(f"""SELECT seq,event_id,kind,payload_json,attempts FROM core_outbox
                WHERE seq IN ({marks}) AND processed_at IS NULL ORDER BY seq""", tuple(ids)).fetchall()

    def _apply(self, kind, body):
        if kind == "ci4.obs":
            self.store.record_leck_observation(body)
        elif kind in ("ci4.win", "ci4.archive"):
            result = self.store.apply_ci_v4_archived(body)
            if kind == "ci4.win" and result.get("duplicate"):
                # The archive transaction may have committed just before a crash.
                # Re-run only the idempotent dependent-assembly wake, never settlement.
                with self.store._read_core(short=True) as db:
                    proof = db.execute("""SELECT module FROM verified_proofs
                        WHERE module=? AND archived_commit_sha=?""",
                        (body["module"], body["commit_sha"].lower())).fetchone()
                if proof:
                    result = dict(entries=[body], modules=[body["module"]])
            self.plane._handle_ci_v4_archived_outcome(result)
        else:
            result = self.store.apply_ci_v4_event(body)
            self.plane._handle_ci_v4_event_outcome(body, result, raise_on_recovery_busy=True)

    def _audit_batch(self, rows):
        """Alternative and duplicate archives only produce a receipt and an audit entry."""
        bodies = [json.loads(row["payload_json"]) for row in rows]
        now = int(time.time())
        args = [(b["event_id"], b["job_id"], "archive:" + b["archive_status"], now) for b in bodies]
        values = ",".join("(?,?,?,?)" for _ in args)
        with self.store._tx(changed=lambda: False):
            db = self.store._conn
            inserted = db.execute(f"""INSERT INTO ci_v4_events(event_id,job_id,event_type,received_at)
                VALUES {values} ON CONFLICT(event_id) DO NOTHING RETURNING event_id""",
                tuple(x for a in args for x in a)).fetchall()
            fresh = {r["event_id"] for r in inserted}
            audit = []
            for b in bodies:
                if b["event_id"] in fresh:
                    fresh.remove(b["event_id"])
                    audit.append(("proof.archive_" + b["archive_status"], "ci-v4", b["module"],
                                  json.dumps({"job_id": b["job_id"]}), now))
            if audit:
                values = ",".join("(?,?,?,?,?)" for _ in audit)
                db.execute(f"""INSERT INTO audit_log(action,actor_handle,target,detail_json,created_at)
                    VALUES {values}""", tuple(x for a in audit for x in a))

    def drain(self, telemetry=False):
        rows = self._pick(telemetry)
        done = {}
        audit = [r for r in rows if r["kind"] == "ci4.archive"
                 and json.loads(r["payload_json"])["archive_status"] in ("alternative", "duplicate")]
        if len(audit) > 1 and not self.stop.is_set():
            try:
                self._audit_batch(audit)
                done.update((r["event_id"], r["seq"]) for r in audit)
            except Exception:
                LOG.exception("CI audit batch failed, isolating receipts")
        for row in rows:
            if row["event_id"] in done:
                continue
            if self.stop.is_set():
                break
            try:
                self._apply(row["kind"], json.loads(row["payload_json"]))
            except Exception as exc:
                error = exc.code if isinstance(exc, StoreError) else type(exc).__name__
                delay = min(600, 2 ** min(10, row["attempts"] + 1))
                LOG.warning("CI inbox seq=%s attempt=%s error=%s", row["seq"], row["attempts"] + 1, error)
                with self._writer() as db:
                    db.execute("""UPDATE core_outbox SET attempts=attempts+1,next_retry_at=?,last_error=?
                        WHERE seq=? AND processed_at IS NULL""", (int(time.time()) + delay, error, row["seq"]))
            else:
                done[row["event_id"]] = row["seq"]
        if done:
            # A crash between application and this checkpoint replays through
            # the existing transactional ci_v4_events / observation receipts.
            marks = ",".join("?" for _ in done)
            with self.lock:
                with self._writer() as db:
                    db.execute(f"""UPDATE core_outbox SET processed_at=?,payload_json='{{}}',last_error=NULL
                        WHERE seq IN ({marks}) AND processed_at IS NULL""", (int(time.time()), *done.values()))
                for key in done:
                    self.winners.pop(key, None)
                self.store.set_ci_closing(dict(self.winners.values()))
        return len(rows)

    def _run(self, telemetry):
        wake = self.wake[telemetry]
        while not self.stop.is_set():
            wake.clear()
            try:
                if self.drain(telemetry):
                    continue
            except Exception:
                LOG.exception("CI inbox drain failed")
                self.stop.wait(2)
            if not self.stop.is_set():
                wake.wait(5)

    def start(self):
        for lane in (False, True):
            thread = threading.Thread(target=self._run, args=(lane,), daemon=True, name=f"ci-inbox-{int(lane)}")
            thread.start()
            self.threads.append(thread)

    def close(self):
        self.stop.set()
        for wake in self.wake:
            wake.set()
        for thread in self.threads:
            thread.join()
