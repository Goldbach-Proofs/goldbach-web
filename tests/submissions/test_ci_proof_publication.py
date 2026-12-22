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
