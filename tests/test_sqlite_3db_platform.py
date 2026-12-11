"""Exercise the writable platform with synthetic snapshots and separate attachment roots."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web.control_plane import bridge
from deploy.web.control_plane.store import PlatformStore, StoreError
from deploy.web.control_plane.three_db import TASK_EVENT, check_desks
from deploy.web.desk.three_db_lifecycle import CORE, ACTIVITY, LifecycleError

if __package__:
    from . import test_sqlite_3db_bridge as synthetic
    from .test_sqlite_3db_lifecycle import bootstrap, database, raw_copy, CUT
else:
    import test_sqlite_3db_bridge as synthetic
    from test_sqlite_3db_lifecycle import bootstrap, database, raw_copy, CUT


class PlatformTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "working"
        self.vault = Path(tmp.name) / "control-plane"
        self.work.mkdir()
        raw_copy(self.work)
        self.erdos_cut = "L-erdos-cut-" + hashlib.sha256(b"erdos\nchild").hexdigest()[:24]
        with database(self.work / CORE) as db:
            db.execute("INSERT INTO goldbach_task_openings VALUES('erdos',?,0)", (self.erdos_cut,))
            db.execute("INSERT INTO desk_reductions VALUES('erdos',11,'h','m','live',NULL)")
            db.execute("INSERT INTO cut_premises VALUES('erdos',11,1,?)", (self.erdos_cut,))
            db.execute("INSERT INTO cut_tasks VALUES('erdos',?,?)",
                       (self.erdos_cut, json.dumps(dict(id=self.erdos_cut, statement="child"))))
        bootstrap(self.work)
        self.open_store()

    def open_store(self):
        self.store = PlatformStore(self.vault, three_db_dir=self.work)
        self.addCleanup(self.store.close)
        self.life = self.store.three_db_lifecycle

    def query(self, name, sql, *params):
        with database(self.work / name) as db:
            return db.execute(sql, params).fetchall()

    def test_no_legacy_database_or_seed_mutations(self):
        self.assertFalse((self.vault / "platform.sqlite3").exists())
        self.assertEqual(self.query(CORE, "SELECT id,statement,task_rev FROM tasks ORDER BY id"),
                         [("g", "g", 1), ("h", "h", 1)])
        token = self.store.issue_token("localuser", ["submit"])
        self.assertEqual(self.store.authenticate_token(token["token"], "submit")["handle"], "localuser")
        self.assertTrue(self.store.revoke_token(token["token_id"]))
        with self.assertRaises(StoreError):
            self.store.authenticate_token(token["token"])
        with self.assertRaises(LifecycleError):
            check_desks(self.work, {"goldbach": object()})
        with self.assertRaises(ValueError):
            PlatformStore(self.work, three_db_dir=self.work)

    def test_close_reopen_move_and_visibility(self):
        for closed in (True, False):
            self.store.set_task_closed("g", closed=closed, reason="test", actor_handle="admin", is_admin=True)
        self.store.move_task("g", target_desk="erdos")
        for vis in ("reserve", "public"):
            self.store.set_task_visibility(["g"], vis, actor_handle="admin")
            self.assertEqual(self.life.ticket("erdos", "g")["status"], "closed" if vis == "reserve" else "open")
        self.assertEqual(self.query(ACTIVITY, "SELECT desk,task_rev,status FROM task_fences WHERE gap='g'"),
                         [("erdos", 6, "open")])
        self.assertEqual(self.query(ACTIVITY, "SELECT lease_id FROM task_display_leases"), [(12,)])
        self.assertEqual(self.query(ACTIVITY, "SELECT SUM(points) FROM display_heartbeat_credits"), [(1,)])
        self.assertEqual(self.query(CORE, "SELECT desk,release_reason FROM goldbach_leases ORDER BY desk"),
                         [("erdos", None), ("goldbach", "superseded")])
        self.assertEqual(self.query(CORE, "SELECT desk FROM goldbach_task_openings WHERE gap='g' ORDER BY desk"),
                         [("erdos",), ("goldbach",)])
        for name in (CORE, ACTIVITY):
            self.assertEqual(self.query(name, "PRAGMA integrity_check"), [("ok",)])
            self.assertEqual(self.query(name, "PRAGMA foreign_key_check"), [])

    def test_desk_visibility_also_fences_cut_tasks(self):
        with self.assertRaisesRegex(StoreError, "must remain public"):
            self.store.set_desk_visibility("goldbach", "reserve", actor_handle="admin")
        for vis in ("reserve", "public"):
            self.store.set_desk_visibility("erdos", vis, actor_handle="admin")
            expected = "closed" if vis == "reserve" else "open"
            self.assertEqual(self.life.ticket("erdos", self.erdos_cut)["status"], expected)
            self.assertEqual(self.query(ACTIVITY, "SELECT DISTINCT status FROM task_fences WHERE desk='erdos'"),
                             [(expected,)])
        self.assertEqual(self.query(ACTIVITY, "SELECT DISTINCT task_rev FROM task_fences WHERE desk='erdos'"),
                         [(3,)])
        self.assertEqual(self.life.ticket("goldbach", CUT)["task_rev"], 1)

    def test_task_delivery_survives_lost_ack(self):
        def fail(point):
            if point == "platform.tasks.after_commit":
                raise RuntimeError("simulated crash")
        with patch.object(self.life, "_checkpoint", fail), self.assertRaisesRegex(RuntimeError, "simulated"):
            self.store.set_task_visibility(["g"], "reserve", actor_handle="admin")
        self.store.close()
        self.open_store()
        self.assertEqual(self.query(CORE, "SELECT count(*) FROM core_outbox WHERE processed_at IS NULL"), [(0,)])
        self.assertEqual(self.query(ACTIVITY, "SELECT count(*) FROM op_receipts WHERE kind=?", TASK_EVENT), [(1,)])
        self.assertEqual(self.query(ACTIVITY, "SELECT status,task_rev FROM task_fences WHERE gap='g'"),
                         [("closed", 2)])


class CallbackRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = synthetic.BridgeTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.app, self.db, self.lease = fixture.app, fixture.db, fixture.lease
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PlatformStore(tmp.name, three_db_dir=fixture.root)
        self.addCleanup(self.store.close)

    def test_completed_receipt_crash_replays_once(self):
        with self.store._tx():
            db = self.store._conn
            job = db.execute("SELECT * FROM jobs WHERE id='j'").fetchone()
            bridge.queue_bound_job(db, job, "accepted", synthetic.FINISHED)
        with patch.object(self.store, "_tx", side_effect=RuntimeError("lost ACK")), self.assertRaises(RuntimeError):
            bridge.recover_bound_jobs(self.app, self.store)
        bridge.recover_bound_jobs(self.app, self.store)
        bridge.recover_bound_jobs(self.app, self.store)
        self.assertEqual(self.lease()["verdict"], "ACCEPTED")
        self.assertEqual(self.db.execute("SELECT count(*) FROM verdicts").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone()[0], 0)

    def test_restore_native_file_and_verdict_after_commit(self):
        content = b"synthetic source"
        digest = hashlib.sha256(content).hexdigest()
        src = self.store.submissions_dir / "s" / synthetic.ENTRY
        dest = self.store.proofs_dir / synthetic.ENTRY
        src.parent.mkdir(parents=True)
        src.write_bytes(content)
        with self.store._tx():
            db = self.store._conn
            db.execute("UPDATE jobs SET payload_json=json_remove(payload_json,'$.desk_submission_id')")
            db.execute("UPDATE verified_proofs SET entry_sha256=?", (digest,))
            db.execute("UPDATE tasks SET resolved_sha256=? WHERE id='g'", (digest,))
            job = db.execute("SELECT * FROM jobs WHERE id='j'").fetchone()
            bridge.queue_bound_job(db, job, "accepted", synthetic.FINISHED, files=[(synthetic.ENTRY, digest)])
        src.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            bridge.recover_bound_jobs(self.app, self.store)
        self.assertFalse(dest.exists())
        src.write_bytes(content)
        bridge.recover_bound_jobs(self.app, self.store)
        bridge.recover_bound_jobs(self.app, self.store)
        self.assertEqual(dest.read_bytes(), content)
        self.assertEqual(self.db.execute("SELECT count(*) FROM verdicts").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone()[0], 0)

    def test_inflight_receipt_prevents_rebinding(self):
        with self.assertRaises(StoreError):
            self.store.set_desk_visibility("goldbach", "reserve", actor_handle="admin")
        with self.assertRaises(StoreError):
            self.store.move_task("g", target_desk="erdos")
        self.assertEqual(self.db.execute("SELECT desk FROM tasks WHERE id='g'").fetchone()[0], "goldbach")

    def test_invalid_archive_rolls_back_event_and_retry_succeeds(self):
        self.db.execute("UPDATE verified_proofs SET archived_commit_sha=NULL, archived_at=NULL")
        payload = dict(event_id="event", job_id="j", archive_status="archived", **synthetic.ARCHIVE)
        with self.assertRaises(ValueError):
            self.store.apply_ci_v4_archived(payload)
        self.assertIsNone(self.db.execute("SELECT archived_commit_sha FROM verified_proofs").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM ci_v4_events").fetchone()[0], 0)
        bridge.sync_verified_to_desk(self.app, self.store, "j", {"verdict": "accepted"})
        self.assertEqual(self.store.apply_ci_v4_archived(payload)["archived"], 1)
        self.assertTrue(self.store.apply_ci_v4_archived(payload)["duplicate"])
        self.assertEqual(self.lease()["published_sha"], synthetic.COMMIT)
        with self.assertRaises(StoreError):
            self.store.apply_ci_v4_archived(dict(payload, event_id="other", commit_sha="d" * 40))
        self.assertEqual(self.lease()["published_sha"], synthetic.COMMIT)

    def test_archive_reconciles_cross_system_race_winner(self):
        # Rival job 'j' won verified_proofs on web, while racing accepted job 'j_race' won CI Merge Train.
        self.db.execute("UPDATE verified_proofs SET archived_commit_sha=NULL, archived_pr_url=NULL, archived_at=NULL")
        bridge.sync_verified_to_desk(self.app, self.store, "j", {"verdict": "accepted"})
        orig = dict(self.db.execute("SELECT * FROM jobs WHERE id='j'").fetchone())
        race_payload = dict(json.loads(orig["payload_json"]), submission_id="s_race", desk_submission_id="head_race")
        race_result = json.dumps({"verdict": "accepted", "diagnostic": "task already proved before verification finished"})
        race_row = dict(orig, id="j_race", target_id="s_race", state="completed",
                        payload_json=json.dumps(race_payload), result_json=race_result)
        cols = list(race_row.keys())
        with self.store._tx():
            self.store._conn.execute(
                f"INSERT INTO jobs({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                [race_row[c] for c in cols],
            )
        payload = dict(event_id="race-ev-1", job_id="j_race", archive_status="archived",
                       pr_url="https://github.com/example/pull/9861", **synthetic.ARCHIVE)
        res = self.store.apply_ci_v4_archived(payload)
        self.assertEqual(res["archived"], 1)
        vp = self.db.execute("SELECT archived_commit_sha, archived_pr_url FROM verified_proofs").fetchone()
        self.assertEqual(vp["archived_commit_sha"], synthetic.COMMIT)
        self.assertEqual(vp["archived_pr_url"], "https://github.com/example/pull/9861")
        self.assertEqual(self.lease()["published_sha"], synthetic.COMMIT)
        # Conflicting SHA from another event is still rejected with 409
        with self.assertRaises(StoreError):
            self.store.apply_ci_v4_archived(dict(payload, event_id="race-ev-2", commit_sha="e" * 40))
