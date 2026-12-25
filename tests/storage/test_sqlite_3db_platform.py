"""Exercise the writable platform with synthetic snapshots and separate attachment roots."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from deploy.web.control_plane import bridge
from deploy.web.control_plane.store import PlatformStore, StoreError
from deploy.web.control_plane.three_db import TASK_EVENT, check_desks
from deploy.web.desk.three_db_lifecycle import CORE, ACTIVITY, LifecycleError

from tests.support import archive as synthetic
from tests.support.sqlite import bootstrap, database, raw_copy, CUT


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


class CallbackRecoveryTests(synthetic.BridgeFixture):
    def setUp(self):
        super().setUp()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PlatformStore(tmp.name, three_db_dir=self.root)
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

    def test_expired_unreceived_submitted_lease_does_not_block_task_or_desk_transitions(self):
        now = int(time.time())
        self.db.execute("UPDATE tasks SET status='open', canonical_submission_id=NULL WHERE id='g'")
        self.db.execute(
            """UPDATE goldbach_leases
               SET received_at=NULL, checking_at=NULL, run_id=NULL, verdict=NULL,
                   finished_at=NULL, released_at=NULL, submitted_at=?, expires_at=?, absolute_expires_at=?
               WHERE desk='goldbach' AND token_hash='old'""",
            (now - 60, now + 3600, now + 3600),
        )
        # While still unexpired, a direct/private submission lease waiting for upload blocks close/visibility.
        with self.assertRaises(StoreError) as cm:
            self.store.set_task_closed("g", closed=True, reason="live", actor_handle="admin", is_admin=True)
        self.assertEqual(cm.exception.code, "task_in_flight")
        with self.assertRaises(StoreError) as cm:
            self.store.set_task_visibility(["g"], "reserve", actor_handle="admin")
        self.assertEqual(cm.exception.code, "task_in_flight")

        # Once expired with no received upload (and no checking_at / run_id), it must not wedge admin transitions.
        self.db.execute(
            "UPDATE goldbach_leases SET expires_at=?, absolute_expires_at=? WHERE desk='goldbach' AND token_hash='old'",
            (now - 10, now - 10),
        )
        self.store.set_task_visibility(["g"], "reserve", actor_handle="admin")
        self.store.set_task_closed("g", closed=True, reason="orphan expired", actor_handle="admin", is_admin=True)
        self.assertEqual(self.db.execute("SELECT status, visibility FROM tasks WHERE id='g'").fetchone()[:], ("closed", "reserve"))

        # Same for desk visibility checks on another desk with an expired unreceived submitted lease.
        self.db.execute(
            """INSERT INTO goldbach_leases(desk, lease_seq, token_hash, gap, statement_sha256,
                   handle, ip_key, claimed_at, expires_at, absolute_expires_at,
                   pr, head, submitted_at, target_module, task_rev)
               VALUES('erdos', 21, 'erdos-unrecv', 'h', 'sha-h', 'a', 'ip', ?, ?, ?,
                   0, ?, ?, 'h', 1)""",
            (now - 60, now + 3600, now + 3600, "e" * 40, now - 60),
        )
        with self.assertRaises(StoreError) as cm:
            self.store.set_desk_visibility("erdos", "reserve", actor_handle="admin")
        self.assertEqual(cm.exception.code, "task_in_flight")
        self.db.execute(
            "UPDATE goldbach_leases SET expires_at=?, absolute_expires_at=? WHERE desk='erdos' AND token_hash='erdos-unrecv'",
            (now - 10, now - 10),
        )
        self.store.set_desk_visibility("erdos", "reserve", actor_handle="admin")
        self.assertEqual(self.db.execute("SELECT visibility FROM desks WHERE slug='erdos'").fetchone()[0], "reserve")

    def test_error_verdict_releases_bound_lease_so_task_becomes_idle(self):
        self.db.execute("UPDATE tasks SET status='open', canonical_submission_id=NULL WHERE id='g'")
        self.db.execute("UPDATE submissions SET state='error', diagnostic='[worker_exception]' WHERE id='s'")
        self.db.execute(
            "UPDATE jobs SET state='failed', stage='error', result_json=? WHERE id='j'",
            (json.dumps({"verdict": "error", "diagnostic": "[worker_exception]"}),),
        )
        # Before bridge sync runs, the received lease still blocks close.
        with self.assertRaises(StoreError) as cm:
            self.store.set_task_closed("g", closed=True, reason="before sync", actor_handle="admin", is_admin=True)
        self.assertEqual(cm.exception.code, "task_in_flight")

        self.assertTrue(bridge.sync_rejected_to_desk(self.app, self.store, "j", {"verdict": "error"}))
        lease = self.lease()
        self.assertEqual(lease["released_at"], synthetic.FINISHED)
        self.assertEqual(lease["release_reason"], "abandoned")
        self.assertEqual(lease["private_diagnostic"], "[worker_exception]")
        self.assertIsNone(lease["verdict"])
        self.assertIsNone(lease["finished_at"])

        # After error sync releases the lease, the task can be closed and moved to reserve.
        self.store.set_task_visibility(["g"], "reserve", actor_handle="admin")
        self.store.set_task_closed("g", closed=True, reason="after error", actor_handle="admin", is_admin=True)
        self.assertEqual(self.db.execute("SELECT status, visibility FROM tasks WHERE id='g'").fetchone()[:], ("closed", "reserve"))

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

    def test_non_legacy_desk_accepted_and_rejected_outbox_rows_ack_without_rebuilding_clean_index(self):
        desk_slug = "ember-edison-number-theory"
        entry_rel = "lean/Conjectures/EmberEdisonNumberTheory/Sample.lean"
        module = "Conjectures.EmberEdisonNumberTheory.Sample"
        content = b"theorem sample : True := trivial\n"
        digest = hashlib.sha256(content).hexdigest()
        src = self.store.submissions_dir / "s_non_desk_acc" / entry_rel
        dest = self.store.proofs_dir / entry_rel
        src.parent.mkdir(parents=True)
        src.write_bytes(content)

        with self.store._tx():
            db = self.store._conn
            db.execute(
                """INSERT INTO desks(slug,title_zh,title_en,visibility,created_at)
                   VALUES(?,'Ember','Ember','public',1)""",
                (desk_slug,),
            )
            db.execute(
                """INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,status,origin,
                   opened_at,created_at,updated_at,resolved_module,resolved_sha256,canonical_submission_id)
                   VALUES('t_nd_acc',?,?,?, 'True', ?, 'proved', 'dynamic', 1, 1, 1, ?, ?, 's_non_desk_acc')""",
                (desk_slug, module, entry_rel, "1" * 64, module, digest),
            )
            db.execute(
                """INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,status,origin,
                   opened_at,created_at,updated_at)
                   VALUES('t_nd_rej',?,'Conjectures.EmberEdisonNumberTheory.Rej',
                   'lean/Conjectures/EmberEdisonNumberTheory/Rej.lean','True',?,'open','dynamic',1,1,1)""",
                (desk_slug, "2" * 64),
            )
            db.execute(
                """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                   handle,bundle_sha256,file_count,total_bytes,files_json,state,diagnostic,created_at,finished_at)
                   VALUES('s_non_desk_acc',?,'t_nd_acc','prove',?,?,1,'a','d1',1,?,?,'accepted','',1,?)""",
                (desk_slug, module, entry_rel, len(content),
                 json.dumps([{"path": entry_rel, "sha256": digest, "bytes": len(content)}]), synthetic.FINISHED),
            )
            db.execute(
                """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,
                   handle,bundle_sha256,file_count,total_bytes,files_json,state,diagnostic,created_at,finished_at)
                   VALUES('s_non_desk_rej',?,'t_nd_rej','prove','Conjectures.EmberEdisonNumberTheory.Rej',
                   'lean/Conjectures/EmberEdisonNumberTheory/Rej.lean',1,'a','d2',1,1,'[]','rejected','nope',1,?)""",
                (desk_slug, synthetic.FINISHED),
            )
            db.execute(
                """INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,
                   files_json,verified_at) VALUES(?,?,?,?,?,?,?,1)""",
                (module, desk_slug, "t_nd_acc", "s_non_desk_acc", entry_rel, digest,
                 json.dumps([{"path": entry_rel, "sha256": digest, "bytes": len(content)}])),
            )
            acc_payload = json.dumps({"desk": desk_slug, "task_id": "t_nd_acc", "kind": "prove",
                                      "module": module, "entry_file": entry_rel})
            rej_payload = json.dumps({"desk": desk_slug, "task_id": "t_nd_rej", "kind": "prove",
                                      "module": "Conjectures.EmberEdisonNumberTheory.Rej"})
            db.execute(
                """INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,stage,
                   result_json,created_at,finished_at)
                   VALUES('j_nd_acc','verify',?,'s_non_desk_acc',1,?,'completed','accepted',?,1,?)""",
                (desk_slug, acc_payload, json.dumps({"verdict": "accepted"}), synthetic.FINISHED),
            )
            db.execute(
                """INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,stage,
                   result_json,created_at,finished_at)
                   VALUES('j_nd_rej','verify',?,'s_non_desk_rej',1,?,'completed','rejected',?,1,?)""",
                (desk_slug, rej_payload, json.dumps({"verdict": "rejected", "diagnostic": "nope"}), synthetic.FINISHED),
            )
            acc_job = db.execute("SELECT * FROM jobs WHERE id='j_nd_acc'").fetchone()
            rej_job = db.execute("SELECT * FROM jobs WHERE id='j_nd_rej'").fetchone()
            bridge.queue_bound_job(db, acc_job, "accepted", synthetic.FINISHED, files=[(entry_rel, digest)])
            bridge.queue_bound_job(db, rej_job, "rejected", synthetic.FINISHED)

        # Targeted recovery for j_nd_rej only drains j_nd_rej and leaves j_nd_acc untouched.
        self.assertEqual(bridge.recover_bound_jobs(self.app, self.store, job_id="j_nd_rej"), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone()[0], 1)

        # Full recovery restores missing proof file, rebuilds index once, and ACKs j_nd_acc.
        with patch.object(self.store, "_rebuild_verified_index", wraps=self.store._rebuild_verified_index) as rebuild:
            self.assertEqual(bridge.recover_bound_jobs(self.app, self.store), 1)
            self.assertEqual(rebuild.call_count, 1)
        self.assertEqual(dest.read_bytes(), content)
        self.assertEqual(self.db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone()[0], 0)

        # Re-queuing when file & verified-imports.json are already up to date performs ZERO index rebuilds.
        with self.store._tx():
            acc_job = self.store._conn.execute("SELECT * FROM jobs WHERE id='j_nd_acc'").fetchone()
            bridge.queue_bound_job(self.store._conn, acc_job, "accepted", synthetic.FINISHED, files=[(entry_rel, digest)])
        with patch.object(self.store, "_rebuild_verified_index", wraps=self.store._rebuild_verified_index) as rebuild:
            self.assertEqual(bridge.recover_bound_jobs(self.app, self.store, job_id="j_nd_acc"), 1)
            self.assertEqual(rebuild.call_count, 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM core_outbox WHERE processed_at IS NULL").fetchone()[0], 0)
