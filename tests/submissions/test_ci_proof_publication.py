"""Publish accepted CI bundles atomically on the SQLite and PostgreSQL cores."""
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web import core_postgres, impact
from deploy.web.control_plane import ci_v4, policy
from deploy.web.control_plane.store import PlatformStore, StoreError

from tests.support.postgres import PostgresFixture, TEST_DSN
from tests.support.sqlite import bootstrap, raw_copy


class ProofPublicationTests(unittest.TestCase):
    configure_core = None
    task_id = "L-goldbach-proof-test"
    module = "Conjectures.Goldbach.ProofTest"

    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        from ops.sqlite_3db.convert import migrate_leck_observation
        self.assertTrue(migrate_leck_observation(self.work / "goldbach.sqlite3"))
        self.assertFalse(migrate_leck_observation(self.work / "goldbach.sqlite3"))
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        if self.configure_core:
            creds = self.parent / "credentials"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
            self.configure_core(creds)
            self.addCleanup(core_postgres.close_pools)
        self.enterContext(patch.object(ci_v4, "get_ci_v4_token", return_value="test"))
        self.store = PlatformStore(self.parent / "vault", three_db_dir=self.work)
        self.addCleanup(self.store.close)
        self.db = self.store._conn
        token = self.store.issue_token("alice", ["admin"])["token"]
        self.actor = self.store.authenticate_token(token)
        self.store.create_tasks(desk="goldbach", actor=self.actor, skip_lean_check=True, items=[{
            "id": self.task_id, "module": self.module, "statement": "1 + 1 = 2",
            "plain_statement": {"zh": "测试", "en": "Test"},
        }])

    def test_owner_receipt(self):
        import hmac
        import time
        from ops import import_owner_proof as op
        source = f"import Mathlib\ntheorem {self.module} : 1 + 1 = 2 := by decide\n"
        proof = dict(task=self.task_id, module=self.module, source=source,
                     statement_sha256=op.digest(b"1 + 1 = 2"),
                     manifest=dict(module=self.module, theorem=self.module, axioms=[],
                                   entry_sha256=op.digest(source.encode())))
        receipt = dict(owner=103875245, repo=op.REPO, pr=1, review=2, handle="alice", uid=3,
                       head="a"*40, merge="b"*40, proofs=[proof])
        body = json.dumps(receipt).encode()
        raw = hmac.new(b"test", op.DOMAIN + body, "sha256").hexdigest().encode() + b"\n" + body
        with self.assertRaises(ValueError):
            op.validate(raw + b"x", b"test")
        now = int(time.time())
        with self.store._tx(points=True):
            self.db.execute("INSERT OR IGNORE INTO desk_sequences(desk,entity,last_id) VALUES('goldbach','goldbach_leases',0)")
            result = op.intake(self.store, op.validate(raw, b"test"), now)
        self.assertEqual(len(result), 1)
        self.assertEqual(self.store.get_task(self.task_id)["status"], "proved")
        self.assertEqual(self.store._verified_modules({self.module}), {self.module})
        with self.store._tx(points=True):
            self.assertEqual(op.intake(self.store, receipt, now), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM goldbach_leases WHERE gap=?",
                                         (self.task_id,)).fetchone()[0], 1)

    def submit(self, helpers):
        self.entry = policy.module_to_relpath(self.module)
        self.sources = {
            policy.module_to_relpath(f"{self.module}.Part{i}"): f"def part{i} : Nat := {i}\n".encode()
            for i in range(helpers)
        }
        imports = "".join(f"import {self.module}.Part{i}\n" for i in range(helpers))
        self.sources[self.entry] = (imports + f"theorem {self.module} : 1 + 1 = 2 := rfl\n").encode()
        sub = self.store.create_submission(task_id=self.task_id, kind="prove", files=self.sources, actor=self.actor)
        self.sub_id = sub["submission_id"]
        self.event = dict(event_id="accepted", event_type="completed", job_id=sub["job_id"],
                          verdict="accepted", manifest={"label": "证明", "rests_on": []})
        return json.loads(self.db.execute("SELECT files_json FROM submissions WHERE id=?", (self.sub_id,)).fetchone()[0])

    def set_files(self, files):
        with self.store._tx():
            self.db.execute("UPDATE submissions SET files_json=? WHERE id=?", (json.dumps(files), self.sub_id))

    def assert_rolled_back(self):
        self.assertFalse(self.db.in_transaction)
        self.assertIsNone(self.db.execute("SELECT 1 FROM ci_v4_events WHERE event_id='accepted'").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM verified_proofs WHERE submission_id=?", (self.sub_id,)).fetchone())
        self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE id=?", (self.event["job_id"],)).fetchone()[0],
                         "queued")
        self.assertFalse(any(self.store.proofs_dir.rglob("*.lean")))

    def test_malformed_leck_evidence_is_dropped_without_changing_the_verdict(self):
        self.submit(0)
        event = dict(self.event, event_id="invalid-audit-rejection", attempt=2, verdict="rejected",
                     error_code="goal_mismatch", leck_observation={"schema_version": 1, "calls": [], "source": "private body"})
        self.assertEqual(self.store.apply_ci_v4_event(event)["submission_state"], "rejected")
        data = json.loads(self.db.execute("SELECT result_json FROM jobs WHERE id=?", (event["job_id"],)).fetchone()[0])
        self.assertEqual(data["_leck_audit"]["checker"]["status"], "invalid")
        self.assertIsNone(data["_leck_audit"]["admission"]["adopted"])
        self.assertNotIn("private body", str(data))

    def test_leck_rejection_is_linked_only_to_the_applied_callback(self):
        self.submit(0)
        invocation_key = "1" * 32
        job_id = self.event["job_id"]
        job_payload = json.loads(self.db.execute("SELECT payload_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0])
        statement_sha256 = job_payload["statement_sha256"]
        call = dict(invocation_key=invocation_key, path="formal", started_at_utc="2026-01-01T00:00:00+00:00",
                    checker_version="0.5.3", worker_version="4.6.0", entry_key="2" * 64, goal_mode="goal-id",
                    goal_binding="3" * 64, input_manifest="4" * 64, submission_files="5" * 64,
                    checker_build="6" * 64, replay_worker_build="7" * 64, registered_goal_sha256=statement_sha256)
        observation = {"schema_version": 1, "adopted": invocation_key, "calls": [call]}
        event = dict(self.event, event_id="rejected", attempt=2, verdict="rejected",
                     error_code="goal_mismatch", leck_observation=observation)
        self.store.apply_ci_v4_event(dict(event, attempt=3, event_id="running", event_type="running"))
        self.assertEqual(self.store.apply_ci_v4_event(event)["reason"], "stale_attempt")
        accepted_event = dict(event, attempt=3, event_id="actual-rejection")
        self.assertEqual(self.store.apply_ci_v4_event(accepted_event)["submission_state"], "rejected")
        self.assertTrue(self.store.apply_ci_v4_event(accepted_event)["duplicate"])
        data = json.loads(self.db.execute("SELECT result_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0])
        self.assertEqual(data["_leck_audit"]["checker"]["calls"], [call])
        decision = data["_leck_audit"]["admission"]
        self.assertEqual((decision["attempt"], decision["revision_key"], decision["adopted"]),
                         (3, self.sub_id, invocation_key))
        self.assertEqual(decision["registered_goal_sha256"], statement_sha256)
        self.assertIs(decision["publication_eligible"], False)
        self.assertNotIn("_leck_audit", self.store.get_job(job_id, viewer=self.actor)["result"])
        self.assertIsNone(self.db.execute("SELECT 1 FROM verified_proofs WHERE submission_id=?", (self.sub_id,)).fetchone())
        self.db.execute("UPDATE jobs SET finished_at=1 WHERE id=?", (job_id,))
        self.store.prune_leck_observations()
        after_retention = json.loads(self.db.execute("SELECT result_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0])
        self.assertEqual(after_retention["_leck_audit"], {"schema_version": 1, "admission": decision})
        self.assertEqual(after_retention["verdict"], "rejected")

    def test_old_shadow_events_are_idempotent_and_do_not_change_the_verdict(self):
        self.submit(0)
        job_id = self.event["job_id"]
        self.store.apply_ci_v4_event(dict(self.event, attempt=3, event_id="running", event_type="running"))
        self.store.apply_ci_v4_event(dict(self.event, attempt=3, event_id="rejected", verdict="rejected",
                                          error_code="goal_mismatch"))
        key = "1" * 32
        call = dict(invocation_key=key, path="shadow", started_at_utc="2026-01-01T00:00:00+00:00",
                    checker_version="0.5.4", worker_version="4.6.0", entry_key="2" * 64,
                    input_manifest="4" * 64, kernel="independent")
        started = dict(job_id=job_id, attempt=2, schema_version=1, kind="started", event_id=f"{key}:started", call=call)
        finished = dict(started, kind="finished", event_id=f"{key}:finished", call=dict(
            call, finished_at_utc="2026-01-01T00:00:01+00:00", exit_code=1, termination="exit", report_status="missing"))
        epoch = self.store._write_epoch
        for event in (finished, started, finished):
            self.assertEqual(self.store.record_leck_observation(event), {"ok": True})
        self.assertEqual(self.store._write_epoch, epoch)
        records = self.db.execute("SELECT revision_id, attempt, event_kind FROM leck_observation_events ORDER BY event_kind").fetchall()
        self.assertEqual([tuple(row) for row in records], [(self.sub_id, 2, "finished"), (self.sub_id, 2, "started")])
        self.assertEqual(self.db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "rejected")
        self.db.execute("UPDATE leck_observation_events SET received_at=1")
        self.store.prune_leck_observations()
        self.assertEqual(self.db.execute("SELECT count(*) FROM leck_observation_events").fetchone()[0], 0)

    def test_leck_observation_caches_byte_budget_and_enforces_limit(self):
        from concurrent.futures import ThreadPoolExecutor
        from deploy.web.control_plane import store as store_mod

        self.submit(0)
        job_id = self.event["job_id"]
        base_call = dict(
            path="shadow", started_at_utc="2026-01-01T00:00:00+00:00",
            checker_version="0.5.4", worker_version="4.6.0", entry_key="2" * 64,
            input_manifest="4" * 64, kernel="independent",
        )

        def make_ev(idx):
            key = f"{idx:032x}"
            return dict(
                job_id=job_id, attempt=1, schema_version=1, kind="started",
                event_id=f"{key}:started", call=dict(base_call, invocation_key=key),
            )

        if self.configure_core:
            with patch.object(core_postgres.Cursor, "execute", autospec=True,
                              side_effect=core_postgres.Cursor.execute) as calls:
                for i in (1, 2, 3):
                    self.assertEqual(self.store.record_leck_observation(make_ev(i)), {"ok": True})
            sum_scans = [
                c.args[1] for c in calls.call_args_list
                if "SUM(" in c.args[1] and "leck_observation_events" in c.args[1]
            ]
            # Must also succeed while PlatformStore._lock + PG advisory write lock are held.
            with ThreadPoolExecutor(1) as pool, self.store._tx():
                self.assertEqual(
                    pool.submit(self.store.record_leck_observation, make_ev(4)).result(timeout=5),
                    {"ok": True},
                )
        else:
            statements = []
            self.db.set_trace_callback(statements.append)
            try:
                for i in (1, 2, 3):
                    self.assertEqual(self.store.record_leck_observation(make_ev(i)), {"ok": True})
            finally:
                self.db.set_trace_callback(None)
            sum_scans = [s for s in statements if "SUM(" in s and "leck_observation_events" in s]
        self.assertEqual(len(sum_scans), 1)

        # Budget enforcement still force-refreshes and rejects with 503 when exceeded.
        with patch.object(store_mod, "LECK_MAX_EVENT_BYTES", 100):
            with self.assertRaises(StoreError) as caught:
                self.store.record_leck_observation(make_ev(5))
            self.assertEqual((caught.exception.status, caught.exception.code), (503, "observation_budget"))

        # Pruning clears the cached byte count cleanly.
        self.db.execute("UPDATE leck_observation_events SET received_at=1")
        self.store.prune_leck_observations()
        self.assertIsNone(self.store._leck_bytes_cache)
        self.assertEqual(self.store.record_leck_observation(make_ev(6)), {"ok": True})

    def test_multifile_callback_batches_sql_and_preserves_each_record(self):
        files = self.submit(64)
        if self.configure_core:
            with patch.object(core_postgres.Cursor, "execute", autospec=True,
                              side_effect=core_postgres.Cursor.execute) as calls:
                result = self.store.apply_ci_v4_event(self.event)
            statements = [call.args[1] for call in calls.call_args_list if call.args[0].db is self.db]
        else:
            statements = []
            self.db.set_trace_callback(statements.append)
            try:
                result = self.store.apply_ci_v4_event(self.event)
            finally:
                self.db.set_trace_callback(None)
        self.assertEqual(result["submission_state"], "accepted")
        self.assertEqual(sum("FROM verified_proofs WHERE" in sql for sql in statements), 1)
        self.assertEqual(sum("INSERT INTO verified_proofs" in sql for sql in statements), 2)
        self.assertTrue(self.store.apply_ci_v4_event(self.event)["duplicate"])
        rows = {r["entry_file"]: r for r in self.db.execute(
            "SELECT * FROM verified_proofs WHERE submission_id=?", (self.sub_id,)
        )}
        self.assertEqual(set(rows), set(self.sources))
        for f in files:
            path = f["path"]
            row = rows[path]
            self.assertEqual(row["module"], policy.relpath_to_module(path))
            self.assertEqual(row["entry_sha256"], f["sha256"])
            self.assertEqual(row["decl_name"], self.module if path == self.entry else "")
            self.assertEqual(json.loads(row["files_json"]), files if path == self.entry else [f])
            self.assertEqual(json.loads(row["manifest_json"]), self.event["manifest"])
            self.assertEqual(row["ci_backend"], "v4")
            self.assertEqual((self.store.proofs_dir / path).read_bytes(), self.sources[path])

    def test_impact_failure_cannot_roll_back_an_accepted_proof(self):
        self.submit(1)
        observed = []
        query = "SELECT state, diagnostic FROM submissions WHERE id=?"

        def fail_credit(db, **_):
            # A separate connection must already see the acceptance. A nested
            # store read would reuse the writer and hide a missing commit.
            core = self.store.three_db_lifecycle
            with core._db(core.core_path) as reader:
                observed.append(tuple(reader.execute(query, (self.sub_id,)).fetchone()))
            db.execute("UPDATE submissions SET diagnostic='partial credit' WHERE id=?", (self.sub_id,))
            raise RuntimeError("simulated credit failure")

        with patch.object(impact, "settle", side_effect=fail_credit) as settle:
            with self.assertLogs("deploy.web.control_plane.store", level="ERROR"):
                result = self.store.apply_ci_v4_event(self.event)
            self.assertTrue(self.store.apply_ci_v4_event(self.event)["duplicate"])
            settle.assert_called_once()
            self.assertEqual(set(settle.call_args.kwargs["sources"]), set(self.sources))
        self.assertEqual(result["submission_state"], "accepted")
        self.assertEqual(result["impact"], {"status": "error", "reason": "simulated credit failure"})
        self.assertNotIn("_impact_pending", result)
        current = tuple(self.db.execute(query, (self.sub_id,)).fetchone())
        self.assertEqual(current[0], "accepted")
        self.assertNotEqual(current[1], "partial credit")
        self.assertEqual(observed, [current])
        self.assertEqual((self.store.proofs_dir / self.entry).read_bytes(), self.sources[self.entry])

    def test_corrupt_last_blob_rolls_back_previous_batch_and_allows_retry(self):
        files = self.submit(64)
        path = files[-1]["path"]
        blob = self.store.submissions_dir / self.sub_id / path
        blob.write_bytes(b"corrupt")
        with self.assertRaises(StoreError) as caught:
            self.store.apply_ci_v4_event(self.event)
        self.assertEqual(caught.exception.code, "submission_blob_corrupt")
        self.assert_rolled_back()
        blob.write_bytes(self.sources[path])
        self.assertEqual(self.store.apply_ci_v4_event(self.event)["submission_state"], "accepted")

    def test_duplicate_insert_still_precedes_a_later_bad_digest(self):
        files = self.submit(2)
        files.insert(1, files[0])
        files[-1]["sha256"] = "e" * 64
        self.set_files(files)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.apply_ci_v4_event(self.event)
        self.assert_rolled_back()

    def test_earlier_database_rejection_precedes_a_later_bad_digest(self):
        files = self.submit(2)
        files[-1]["sha256"] = "e" * 64
        self.set_files(files)
        if self.configure_core:
            import psycopg
            with psycopg.connect(TEST_DSN, autocommit=True) as admin:
                admin.execute(f"ALTER TABLE {self.schema}.verified_proofs ADD CONSTRAINT reject_file CHECK (false)")
        else:
            self.db.execute("""CREATE TEMP TRIGGER reject_file BEFORE INSERT ON verified_proofs
                               BEGIN SELECT RAISE(ABORT, 'reject_file'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "reject_file"):
            self.store.apply_ci_v4_event(self.event)
        self.assert_rolled_back()

    def test_first_unarchived_conflict_with_or_without_a_later_invalid_path(self):
        files = self.submit(2)
        module = policy.relpath_to_module(files[0]["path"])
        with self.store._tx():
            self.db.execute("""
                INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,entry_sha256,
                                            files_json,verified_at)
                VALUES(?,'goldbach',?,'prior',?,?,'[]',1)
            """, (module, self.task_id, files[0]["path"], files[0]["sha256"]))
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                if malformed:
                    files[-1]["path"] = "invalid"
                    self.set_files(files)
                with self.assertRaises(StoreError) as caught:
                    self.store.apply_ci_v4_event(self.event)
                self.assertEqual((caught.exception.status, caught.exception.code), (409, "module_already_verified"))
                self.assertIn(module, caught.exception.message)
                self.assert_rolled_back()


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresProofPublicationTests(ProofPublicationTests):
    configure_core = PostgresFixture.configure_core
