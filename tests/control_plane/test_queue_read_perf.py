"""Regression tests for the queue's bounded reads and cache isolation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from deploy.web.control_plane import _queue_reads, policy, three_db
from deploy.web.control_plane.store import PlatformStore, StoreError
from benchmarks.queue_reads import seed

from ops.postgres_core.schema import ident
from tests.support import postgres as pg
from tests.support.sqlite import bootstrap, raw_copy


@contextmanager
def trace(db):
    statements = []
    db.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        db.set_trace_callback(None)


class QueueReadTests(unittest.TestCase):
    def setUp(self):
        self.now = self.enterContext(patch("time.time", return_value=1800000000))
        self.enterContext(patch("deploy.web.control_plane.ci_v4.get_ci_v4_token", return_value=""))
        root = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(PlatformStore(root, baseline_verified_imports={"LS.Proof": "a" * 64})))
        seed(self.store, jobs=32, queued=16, proofs=20)
        self.db = self.store._conn
        self.actor = {"handle": "bench-data", "actor_id": self.store.ensure_actor("bench-data")["id"], "scopes": ["submit"]}

    @contextmanager
    def error(self, code):
        with self.assertRaises(StoreError) as error:
            yield
        self.assertEqual(error.exception.code, code)

    def test_graph_count_does_not_run_the_queue_overview_or_cache_uncommitted_rows(self):
        with patch.object(self.store, "overview", side_effect=AssertionError("unexpected overview")):
            with trace(self.db) as queries:
                self.assertEqual(self.store.verified_proof_count(), 20)
                self.assertEqual(self.store.verified_proof_count(), 20)
            self.assertEqual([q for q in queries if q.startswith("SELECT")],
                             ["SELECT COUNT(*) FROM verified_proofs"])
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with self.store._tx():
                    self.db.execute("DELETE FROM verified_proofs")
                    self.assertEqual(self.store.verified_proof_count(), 0)
                    raise RuntimeError("rollback")
            self.assertEqual(self.store.verified_proof_count(), 20)
            with self.store._tx():
                self.db.execute("DELETE FROM verified_proofs")
            self.assertEqual(self.store.verified_proof_count(), 0)

    def test_public_point_and_scan_agree_for_hidden_current_and_original_desks(self):
        with self.store._tx():
            self.db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            self.db.execute("UPDATE tasks SET desk='erdos' WHERE id='L-goldbach-bench-0'")
            self.db.execute("UPDATE submissions SET desk='erdos' WHERE id='s1'")
            self.db.execute("UPDATE jobs SET desk='erdos' WHERE id='j2'")
            self.db.execute("UPDATE tasks SET visibility='reserve' WHERE id='L-goldbach-bench-3'")
            self.db.execute("UPDATE jobs SET target_id='missing' WHERE id='j4'")
            self.db.execute("UPDATE jobs SET kind='assembly', target_id='other' WHERE id='j5'")
            self.db.execute("UPDATE jobs SET kind='check_statement', desk='unknown' WHERE id='j6'")

        for table, point, scan, hidden in (
            ("submissions", _queue_reads._PUBLIC_SUBMISSION, _queue_reads._PUBLIC_SUBMISSIONS_SCAN, {0, 1, 3}),
            ("jobs", _queue_reads._PUBLIC_JOB, _queue_reads._PUBLIC_JOBS_SCAN, {0, 1, 2, 3, 4, 6}),
        ):
            expected = {table[0] + str(i) for i in range(32) if i not in hidden}
            for predicate in (point, scan):
                ids = {row[0] for row in self.db.execute(f"SELECT id FROM {table} WHERE {predicate}")}
                self.assertEqual(ids, expected)
            counts = self.store.overview(public_only=True)[table]
            self.assertEqual(sum(counts.values()), len(expected))
        self.assertEqual([s["id"] for s in self.store.list_submissions(public_only=True, limit=3)], ["s2", "s4", "s5"])
        self.assertEqual(self.store.list_submissions(task_id="L-goldbach-bench-0", public_only=True), [])
        with self.error("submission_not_found"):
            self.store.get_submission("s0")
        with self.error("job_not_found"):
            self.store.get_job("j1", viewer={"actor_id": -1, "scopes": ["publish"]})
        self.assertIn("payload", self.store.get_job("j1", viewer=self.actor))
        self.assertIn("files", self.store.get_submission("s0", viewer={"actor_id": -1, "scopes": ["admin"]}))
        self.assertIn("payload", self.store.get_job("j6", viewer={"actor_id": -1, "scopes": ["publish"]}))

    def test_detail_single_statement_latest_job_and_private_fields(self):
        with self.store._tx():
            self.db.execute("""UPDATE submissions SET diagnostic='private', files_json='["a"]',
                               priority=2, manifest_json='{"ok": true}' WHERE id IN ('s1','s31')""")
            self.db.execute("""UPDATE jobs SET target_id='s1', worker_id='w', lease_token='secret',
                               result_json='{"result":42}', created_at=99 WHERE id='j2'""")
        with trace(self.db) as statements:
            public = self.store.get_submission("s1")
            job = self.store.get_job("j2")
        self.assertEqual(len(statements), 2)
        self.assertNotIn("files_json", statements[0])
        self.assertNotIn("payload_json", statements[1])
        self.assertEqual(public["queue"], "priority")
        self.assertEqual(public["job"]["id"], "j2")
        self.assertIsNone(self.store.get_submission("s2")["job"])
        self.assertFalse({"files", "manifest", "diagnostic", "actor_id"} & public.keys())
        self.assertFalse({"worker_id", "payload", "result", "lease_token"} & job.keys())
        self.assertEqual(self.store.get_submission("s31")["manifest"], {"ok": True})
        other = {"actor_id": -1, "scopes": ["publish"]}
        self.assertEqual(self.store.get_submission("s1", viewer=other), public)
        self.assertEqual(self.store.get_job("j2", viewer=other), job)
        private = self.store.get_submission("s1", viewer=self.actor)
        self.assertEqual((private["files"], private["diagnostic"]), (["a"], "private"))
        private_job = self.store.get_job("j2", viewer=self.actor)
        self.assertEqual(private_job["result"], {"result": 42})
        self.assertNotIn("lease_token", private_job)

    def test_pending_counts_cross_desk_one_statement_and_transaction_isolation(self):
        with self.store._tx():
            self.db.execute("UPDATE submissions SET desk='erdos' WHERE id='s0'")
            self.db.execute("UPDATE jobs SET target_id='s2' WHERE id='j1'")
            self.db.execute("UPDATE jobs SET kind='assembly' WHERE id='j3'")
        old_limit = self.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
        self.addCleanup(self.db.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old_limit)
        with trace(self.db) as statements:
            erdos = self.store.pending_v3_only_counts("erdos")
            goldbach = self.store.pending_v3_only_counts("goldbach")
            self.assertEqual(self.store.pending_v3_only_counts("missing"), {})
        self.assertEqual(len(statements), 1)
        self.assertEqual(erdos, {"L-goldbach-bench-0": 1})
        self.assertNotIn("L-goldbach-bench-2", goldbach)
        self.assertEqual(goldbach["L-goldbach-bench-3"], 1)
        erdos.clear()
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.store._tx():
                self.db.execute("UPDATE submissions SET state='cancelled' WHERE id='s0'")
                self.assertFalse(self.store.pending_v3_only_counts("erdos"))
                raise RuntimeError("rollback")
        self.assertEqual(self.store.pending_v3_only_counts("erdos"), {"L-goldbach-bench-0": 1})
        with self.store._tx():
            self.db.execute("UPDATE submissions SET state='cancelled' WHERE id='s0'")
        self.assertFalse(self.store.pending_v3_only_counts("erdos"))

    def test_dispatch_top_k_and_queue_partition_follow_events(self):
        with self.store._tx():
            self.db.execute("UPDATE jobs SET kind='check_statement' WHERE id='j3'")
            self.db.execute("UPDATE jobs SET kind='assembly' WHERE id='j4'")
            self.db.execute("""INSERT INTO pending_task_drafts(job_id,desk,actor_id,handle,tasks_json,created_at)
                               VALUES('j3','goldbach',1,'publisher','[{"id":"g","module":"G"}]',1)""")
        jobs = self.store.list_pending_ci_v4_jobs(limit=3)
        self.assertEqual([j["id"] for j in jobs], ["j3", "j4", "j15"])
        self.assertEqual((jobs[0]["submitter"], jobs[0]["draft_modules"]), ("publisher", {"g": "G"}))
        queue = self.store.overview()["ci_queue"]
        self.assertEqual(queue, dict(v3_queued=2, v3_running=1, v4_ready=8, v4_retry=3, v4_dispatched=3, v4_running=5))
        queue.clear()
        self.assertEqual(self.store.overview()["ci_queue"]["v4_ready"], 8)
        self.store.mark_ci_v4_dispatched("j15")
        self.store.record_ci_v4_dispatch_error("j4", "temporary")
        self.assertEqual(self.store.overview()["ci_queue"]["v4_retry"], 4)
        self.assertEqual(self.store.overview()["ci_queue"]["v4_dispatched"], 4)
        self.assertEqual(len(self.store.list_pending_ci_v4_jobs()), 6)
        self.now.return_value += 5
        self.assertEqual(len(self.store.list_pending_ci_v4_jobs()), 7)
        event = {"event_id": "running", "job_id": "j15", "event_type": "running"}
        self.assertTrue(self.store.apply_ci_v4_event(event)["ok"])
        self.assertTrue(self.store.apply_ci_v4_event(event)["duplicate"])
        overview = self.store.overview()
        queue = overview["ci_queue"]
        self.assertEqual((queue["v4_running"], queue["v4_dispatched"], queue["v4_ready"]), (6, 3, 7))
        self.assertEqual(sum(queue.values()), overview["jobs"]["queued"] + overview["jobs"]["running"])
        self.assertEqual(overview["ci_v4_inflight"] + overview["ci_v3_inflight"], sum(queue.values()))

    def test_pending_job_carries_file_manifest_without_reacquiring_writer_lock(self):
        manifest = '[{"path":"Proof.lean"}]'
        with self.store._tx():
            self.db.execute("UPDATE submissions SET files_json=? WHERE id='s3'", (manifest,))
        item = next(j for j in self.store.list_pending_ci_v4_jobs(limit=64) if j["id"] == "j3")
        self.assertEqual(item["files_json"], manifest)

        class UnexpectedLock:
            def __enter__(self):
                raise AssertionError("dispatch read unexpectedly took the writer lock")

            def __exit__(self, *exc):
                return False

        with patch.object(self.store, "_lock", UnexpectedLock()):
            files = self.store.read_submission_files(
                item["target_id"], as_paths=True, files_json=item["files_json"],
            )
        self.assertEqual(files, {"Proof.lean": self.store.submissions_dir / "s3" / "Proof.lean"})

    def test_batch_mark_updates_dispatched_jobs_in_one_transaction(self):
        with self.store._tx():
            self.db.execute("UPDATE jobs SET state='cancelled' WHERE id='j3'")
        with trace(self.db) as statements:
            states = self.store.mark_ci_v4_dispatched_many(["j3", "j4", "j4"])
        self.assertEqual(states, {"j3": "cancelled", "j4": "queued"})
        self.assertEqual(sum(q.strip() == "BEGIN IMMEDIATE" for q in statements), 1)
        rows = {row["id"]: row for row in self.db.execute(
            "SELECT id, state, stage, ci_v4_attempts, ci_v4_dispatched_at FROM jobs WHERE id IN ('j3','j4')"
        )}
        self.assertEqual(rows["j3"]["state"], "cancelled")
        self.assertEqual(rows["j3"]["ci_v4_attempts"], 1)
        self.assertIsNotNone(rows["j3"]["ci_v4_dispatched_at"])
        self.assertEqual(rows["j4"]["state"], "queued")
        self.assertEqual(rows["j4"]["stage"], "submitted_v4")

    def test_json_decoding_does_not_hold_writer_lock(self):
        def probe():
            if not self.store._lock.acquire(blocking=False):
                return False
            self.store._lock.release()
            return True

        loads = json.loads
        with ThreadPoolExecutor(1) as pool:
            def checked_loads(*args, **kwargs):
                self.assertTrue(pool.submit(probe).result(timeout=3))
                return loads(*args, **kwargs)

            with patch.object(json, "loads", checked_loads):
                self.store.get_job("j0", viewer=self.actor)
                self.store.get_submission("s0", viewer=self.actor)
                self.store.list_pending_ci_v4_jobs()

    def test_same_second_auth_rechecks_external_changes_without_noop_updates(self):
        token = self.store.issue_token("fresh", ["submit"])["token"]
        self.assertEqual(self.store.authenticate_token(token)["scopes"], ["submit"])
        self.store.overview()
        epoch = self.store._write_epoch
        with trace(self.db) as statements:
            self.store.authenticate_token(token, "submit")
            self.store.overview()
        self.assertFalse(any(q.startswith("UPDATE") for q in statements))
        self.assertEqual(sum("FROM api_tokens" in q for q in statements), 1)
        self.assertEqual(self.store._write_epoch, epoch)
        with closing(sqlite3.connect(self.store.db_path, isolation_level=None)) as other:
            other.execute("UPDATE api_tokens SET scopes='publish'")
            with self.error("forbidden"):
                self.store.authenticate_token(token, "submit")
            self.assertEqual(self.store.authenticate_token(token, "publish")["scopes"], ["publish"])
            other.execute("UPDATE actors SET banned=1 WHERE handle='fresh'")
            with self.error("actor_banned"):
                self.store.authenticate_token(token)
            other.execute("UPDATE actors SET banned=0 WHERE handle='fresh'")
            other.execute("UPDATE api_tokens SET revoked_at=1")
            with self.error("token_revoked"):
                self.store.authenticate_token(token)
            other.execute("UPDATE api_tokens SET revoked_at=NULL")
            self.now.return_value += 1
            with trace(self.db) as statements:
                self.store.authenticate_token(token)
            self.assertEqual(sum("UPDATE api_tokens" in q for q in statements), 1)
            self.assertEqual(self.store._write_epoch, epoch + 1)
            other.execute("UPDATE api_tokens SET expires_at=1")
            with self.error("token_expired"):
                self.store.authenticate_token(token)
            other.execute("UPDATE api_tokens SET revoked_at=1")
            self.now.return_value += 1
            with self.error("token_revoked"):
                self.store.authenticate_token(token)

    def test_archival_and_task_import_rules_stay_distinct(self):
        def submit(module):
            source = f"import {module}\ntheorem t : 0 = 0 := rfl\n"
            self.store.create_submission(task_id="L-goldbach-bench-0", kind="prove", actor=self.actor,
                                         files={"Proof.lean": source.encode()})

        mod = "Conjectures.Bench.Verified0"
        with self.store._tx():
            self.db.execute("UPDATE verified_proofs SET archived_commit_sha=NULL WHERE module=?", (mod,))
        with trace(self.db) as statements:
            submit("Mathlib")
            submit("LS.Proof")
            submit("Lib.Baseline")
        self.assertFalse(any("FROM verified_proofs" in sql for sql in statements))
        with self.error("static_guard_failed"):
            submit(mod)
        item = {"id": "L-goldbach-import-test", "statement": "1 + 1 = 2",
                "imports": [mod, mod, "LS.Proof", "ResearchSupport.GRH", "Lib.Baseline"]}
        self.store.create_tasks(desk="goldbach", actor=self.actor, items=[item], dry_run=True)
        with self.error("unverified_import"):
            self.store.create_tasks(desk="goldbach", actor=self.actor,
                                    items=[dict(item, imports=["LS.Missing"])], dry_run=True)
        self.store.mark_proofs_archived([{"module": mod, "commit_sha": "c" * 40}])
        with trace(self.db) as statements:
            submit(mod)
        lookups = [sql for sql in statements if "FROM verified_proofs" in sql]
        self.assertEqual(len(lookups), 1)
        self.assertIn("module IN", lookups[0])
        self.assertNotIn("entry_sha256", lookups[0])

    def test_archive_time_tracks_the_commit_not_the_latest_receipt(self):
        # The seed has an archive SHA but no timestamp, as in a partial import.
        mod = "Conjectures.Bench.Verified0"
        first = self.now.return_value
        for delay, sha, expected in ((0, "b", first), (60, "b", first), (120, "c", first + 120)):
            self.now.return_value = first + delay
            entry = dict(module=mod, commit_sha=sha * 40, pr_url=f"https://example.org/pr/{delay}")
            self.assertEqual(self.store.mark_proofs_archived([entry])["modules"], [mod])
            row = self.db.execute(
                "SELECT archived_commit_sha, archived_pr_url, archived_at FROM verified_proofs WHERE module=?",
                (mod,),
            ).fetchone()
            self.assertEqual(tuple(row), (entry["commit_sha"], entry["pr_url"], expected))

    def test_import_batches_are_bounded_and_diagnostics_preserve_order(self):
        archived = "Conjectures.Bench.Verified0"
        other = "Conjectures.Bench.Verified1"
        with self.store._tx():
            self.db.execute("UPDATE verified_proofs SET archived_commit_sha='' WHERE module=?", (other,))
        for count in (520, policy.MAX_OUTSIDE_CLOSURE + 1):
            probes = {archived, other} | {f"LS.Missing{i}" for i in range(count)}
            with trace(self.db) as statements:
                self.assertEqual(self.store._verified_modules(probes), {archived})
            self.assertEqual(len(statements), 1)
            self.assertEqual(self.store._verified_modules(probes, archived_only=False), {archived, other})
        files = {
            "lean/MainTest.lean": (
                f"import {archived}\nimport Helper\nimport {other}\nimport LS.Missing\ntheorem t : True := sorry"
            ).encode(),
            "lean/Helper.lean": f"import {archived}\nimport ResearchSupport.GRHSource.Foo\n".encode(),
            "lean/Broken.lean": b"\xff",
        }
        options = dict(entry_file="lean/MainTest.lean", kind="prove", task_imports=["ResearchSupport.GRH"])
        old = policy.static_guard_files(files, verified_modules={archived}, **options)
        with trace(self.db) as statements:
            new = policy.static_guard_files(files, verified_modules={}, resolve_verified=self.store._verified_modules, **options)
        self.assertEqual(new, old)
        self.assertEqual(len(statements), 1)

    def test_task_collision_checks_preserve_unicode_and_error_order(self):
        def validate(*items):
            self.store.create_tasks(desk="goldbach", actor=self.actor, items=list(items), dry_run=True)

        item = {"id": "L-goldbach-gross", "statement": "1 + 1 = 2"}
        invalid = {"id": "bad", "statement": ""}
        with self.error("duplicate_task_id"):
            validate(dict(item, id="L-goldbach-bench-2"), invalid)
        with self.error("duplicate_statement"):
            validate(dict(item, statement=" 2 = 2 "), invalid)
        with self.error("invalid_task_id"):
            validate(dict(item, id="L-erdos-elsewhere"))
        with self.store._tx():
            self.db.execute("UPDATE tasks SET module='Conjectures.Goldbach.Groß' WHERE id='L-goldbach-bench-0'")
        with self.error("duplicate_module"):
            validate(item, invalid)
        with self.store._tx():
            self.db.execute("""UPDATE tasks SET module='Other', file='lean/Conjectures/Goldbach/Groß.lean'
                               WHERE id='L-goldbach-bench-0'""")
        with self.error("duplicate_module"):
            validate(item)

    def test_batch_checks_keep_leaf_dependencies_and_disconnected_cycles(self):
        tid, leaf, other = "L-goldbach-new", "L-goldbach-bench-0", "L-goldbach-bench-1"
        self.store._check_desk_dag_locked("goldbach", {tid: {leaf}})
        with self.error("unknown_dependency"):
            self.store._check_desk_dag_locked("erdos", {tid: {leaf}})
        self.store._check_desk_dag_locked("erdos", {tid: {leaf}}, allow_cross_desk=True)
        with self.error("cyclic_dependency"):
            self.store._check_desk_dag_locked("goldbach", {tid: {leaf}, leaf: {tid}})
        with self.store._tx():
            self.db.executemany("UPDATE tasks SET depends_on_json=? WHERE id=?",
                                [(json.dumps([leaf]), other), (json.dumps([other]), leaf)])
        with self.error("cyclic_dependency"):
            self.store._check_desk_dag_locked("goldbach", {tid: set()})


class ThreeDatabaseQueueTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("deploy.web.control_plane.ci_v4.get_ci_v4_token", return_value=""))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.work = root / "work"
        self.work.mkdir()
        raw_copy(self.work)
        bootstrap(self.work)
        self.store = self.enterContext(closing(PlatformStore(root / "vault", three_db_dir=self.work)))

    def test_desk_lists_use_readers_outside_writes_and_follow_rollback_inside(self):
        store = self.store
        with ThreadPoolExecutor(1) as pool, store._lock:
            before = pool.submit(store.list_desks).result(timeout=10)
        self.assertTrue(any(d["slug"] == "goldbach" for d in before))
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with store._tx():
                store._conn.execute("UPDATE desks SET title_zh='temporary' WHERE slug='goldbach'")
                current = {d["slug"]: d for d in store.list_desks()}
                self.assertEqual(current["goldbach"]["title_zh"], "temporary")
                raise RuntimeError("rollback")
        self.assertEqual(store.list_desks(), before)

    def test_nested_reads_see_uncommitted_data_without_publishing_it(self):
        store = self.store
        original = store.overview()
        with store._read_core() as db:
            self.assertIsNot(db, store._conn)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with store._tx():
                store._conn.execute("""INSERT INTO jobs(id, kind, desk, target_id, payload_json, created_at)
                                       VALUES('j', 'assembly', 'goldbach', 'g', '{}', 1)""")
                with store._read_core() as db:
                    self.assertIs(db, store._conn)
                self.assertEqual(store.overview()["jobs"], {"queued": 1})
                raise RuntimeError("rollback")
        self.assertEqual(store.overview(), original)
        with three_db.callback_reader(self.work) as reader:
            self.assertEqual(reader.list_submissions(public_only=True), [])
            self.assertEqual(reader.pending_v3_only_counts("goldbach"), {})

    def test_bulk_reader_does_not_block_writer_or_cache_across_write(self):
        store = self.store
        reading, release = threading.Event(), threading.Event()
        counts = _queue_reads.overview_counts

        def paused(db, **kwargs):
            result = counts(db, **kwargs)
            reading.set()
            if not release.wait(10):
                raise TimeoutError("reader stalled")
            return result

        with ThreadPoolExecutor(2) as pool, patch.object(_queue_reads, "overview_counts", paused):
            reader = pool.submit(store.overview)
            try:
                self.assertTrue(reading.wait(5))
                pool.submit(store.ensure_actor, "during-read").result(timeout=5)
            finally:
                release.set()
            reader.result(timeout=5)
        self.assertFalse(store._overview_cache)
        with patch.object(three_db, "sync_task_fences", wraps=three_db.sync_task_fences) as sync:
            token = store.issue_token("during-read", ["submit"])["token"]
            with patch("time.time", return_value=1800000000):
                store.authenticate_token(token)
                sync.reset_mock()
                store.authenticate_token(token)
                sync.assert_called_once()

    def test_read_only_token_auth_rechecks_live_state_and_throttles_last_used_at(self):
        store = self.store
        issued = store.issue_token("ro-reader", ["submit"])
        token = issued["token"]
        tid = issued["token_id"]
        now_box = [1800000000]
        with patch("deploy.web.control_plane.persistence.tokens.time.time", side_effect=lambda: now_box[0]):
            actor = store.authenticate_token_read_only(token, "submit")
            self.assertEqual(actor["handle"], "ro-reader")
            first_used = store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?", (tid,)).fetchone()[0]
            self.assertEqual(first_used, 1800000000)

            # Within 300s window: no UPDATE api_tokens and no _tx write epoch bump.
            now_box[0] += 60
            epoch = store._write_epoch
            self.assertEqual(store.try_authenticate_token(token)["handle"], "ro-reader")
            second_used = store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?", (tid,)).fetchone()[0]
            self.assertEqual(second_used, 1800000000)
            self.assertEqual(store._write_epoch, epoch)

            # After 300s window: best-effort touch updates last_used_at.
            now_box[0] += 300
            self.assertEqual(store.authenticate_token_read_only(token)["handle"], "ro-reader")
            third_used = store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?", (tid,)).fetchone()[0]
            self.assertEqual(third_used, 1800000360)

            # Immediate revocation detection with zero stale auth cache.
            with store._tx():
                store._conn.execute("UPDATE api_tokens SET revoked_at=1 WHERE id=?", (tid,))
            with self.assertRaises(StoreError) as caught:
                store.authenticate_token_read_only(token)
            self.assertEqual(caught.exception.code, "token_revoked")
            self.assertIsNone(store.try_authenticate_token(token))


@unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
class PostgresQueueTests(unittest.TestCase):
    def setUp(self):
        from deploy.web import core_postgres
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work, creds = self.parent / "work", self.parent / "creds"
        self.work.mkdir()
        creds.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_DONATIONS="0"))
        pg.PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)
        self.store = self.enterContext(closing(PlatformStore(self.parent / "vault", three_db_dir=self.work)))

    def test_graph_readers_share_one_count_and_refresh_after_commit(self):
        store = self.store
        ready = threading.Barrier(8, timeout=10)
        read_count = _queue_reads.verified_proof_count

        def read():
            ready.wait()
            return store.verified_proof_count()

        with patch.object(_queue_reads, "verified_proof_count", wraps=read_count) as count, \
                ThreadPoolExecutor(8) as pool:
            futures = [pool.submit(read) for _ in range(8)]
            values = [f.result(timeout=10) for f in futures]
            self.assertEqual(values, [values[0]] * 8)
            count.assert_called_once()
            with store._tx():
                store._conn.execute("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,
                                    entry_sha256,files_json,verified_at)
                                    VALUES('LS.Count','goldbach','g','s','t.lean','a','[]',1)""")
                self.assertEqual(store.verified_proof_count(), values[0] + 1)
                self.assertEqual(pool.submit(store.verified_proof_count).result(timeout=10), values[0])
            self.assertEqual(store.verified_proof_count(), values[0] + 1)

    def test_operator_access_timestamps_leave_scoped_counts_intact_until_a_business_write(self):
        store = self.store
        tokens = [store.issue_token(scope + "-viewer", [scope])["token"] for scope in ("admin", "publish")]
        with store._tx():
            store._conn.execute("""INSERT INTO desks(slug,title_zh,title_en,created_at,visibility)
                                    VALUES('hidden','hidden','hidden',1,'reserve')""")
            store._conn.execute("""INSERT INTO jobs(id,kind,desk,target_id,payload_json,created_at)
                                    VALUES('j','assembly','hidden','g','{}',1)""")
        with patch("deploy.web.control_plane.store.time") as clock, \
                patch("deploy.web.control_plane.persistence.tokens.time", clock), \
                patch.object(store, "_overview_snapshot", wraps=store._overview_snapshot) as build:
            clock.monotonic.return_value = 10
            clock.time.return_value = 1800000000
            store.pending_v3_only_counts("goldbach")
            pending = store._pending_counts_cache
            for second in (1800000000, 1800000001):
                clock.time.return_value = second
                for token in tokens:
                    user = store.authenticate_token(token, "publish")
                    last_used = store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?",
                                                    (user["token_id"],)).fetchone()[0]
                    self.assertEqual(last_used, second)
                    self.assertEqual(store.overview()["jobs"], {"queued": 1})
                    self.assertEqual(store.overview(public_only=True)["jobs"], {})
            self.assertEqual(build.call_count, 2)
            self.assertIs(store._pending_counts_cache, pending)
            with store._tx():
                store._conn.execute("UPDATE desks SET visibility='public' WHERE slug='hidden'")
            self.assertIsNone(store._pending_counts_cache)
            self.assertEqual(store.overview(public_only=True)["jobs"], {"queued": 1})
            self.assertEqual(build.call_count, 3)

    def test_cross_session_revocation_and_retired_writer_same_second(self):
        import psycopg
        store = self.store
        with psycopg.connect(pg.TEST_DSN, autocommit=True) as other, patch("time.time", return_value=1800000000):
            other.execute(f"SET search_path TO {ident(self.schema)}")
            token = store.issue_token("fresh", ["submit"])["token"]
            actor = store.authenticate_token(token)
            generation = other.execute("SELECT generation FROM core_authority").fetchone()
            self.assertEqual(store.authenticate_token(token), actor)
            self.assertEqual(other.execute("SELECT generation FROM core_authority").fetchone(), generation)
            other.execute("UPDATE api_tokens SET revoked_at=1")
            with self.assertRaises(StoreError) as rejected:
                store.authenticate_token(token)
            self.assertEqual(rejected.exception.code, "token_revoked")
            other.execute("UPDATE api_tokens SET revoked_at=NULL")
            other.execute("UPDATE core_authority SET writable=false")
            with self.assertRaisesRegex(sqlite3.OperationalError, "25006"):
                store.authenticate_token(token)

    def test_public_scan_dispatch_and_detail_on_core_adapter(self):
        store = self.store
        with store._tx():
            store._conn.execute("""INSERT INTO jobs(id,kind,desk,target_id,ci_backend,payload_json,created_at)
                                   VALUES('j','assembly','goldbach','g','v4','{}',1)""")
        self.assertEqual(store.get_job("j")["state"], "queued")
        self.assertEqual(store.list_pending_ci_v4_jobs()[0]["id"], "j")
        self.assertEqual(store.overview(public_only=True)["ci_queue"]["v4_ready"], 1)
        store.mark_ci_v4_dispatched("j")
        self.assertEqual(store.overview(public_only=True)["ci_queue"]["v4_dispatched"], 1)
        self.assertEqual(store.list_pending_ci_v4_jobs(), [])
        self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
        self.assertEqual(store.list_submissions(public_only=True), [])

    def test_postgres_read_only_token_auth_runs_while_writer_lock_is_held(self):
        import psycopg
        store = self.store
        issued = store.issue_token("pg-ro-reader", ["submit"])
        token = issued["token"]
        tid = issued["token_id"]
        now_box = [1800000000]
        with patch("deploy.web.control_plane.persistence.tokens.time.time", side_effect=lambda: now_box[0]):
            # Hold PlatformStore._lock AND schema-wide PG advisory write lock via _tx().
            with ThreadPoolExecutor(1) as pool, store._tx():
                actor = pool.submit(store.authenticate_token_read_only, token, "submit").result(timeout=5)
                self.assertEqual(actor["handle"], "pg-ro-reader")
                opt = pool.submit(store.try_authenticate_token, token).result(timeout=5)
                self.assertEqual(opt["handle"], "pg-ro-reader")
            # Best-effort unlocked PG touch still recorded last_used_at without touching _tx().
            first_used = store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?", (tid,)).fetchone()[0]
            self.assertEqual(first_used, 1800000000)

            # Within 300s, does not rewrite last_used_at.
            now_box[0] += 120
            self.assertEqual(store.authenticate_token_read_only(token)["handle"], "pg-ro-reader")
            self.assertEqual(
                store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?", (tid,)).fetchone()[0],
                1800000000,
            )

            # Immediate external revocation is seen immediately on the lock-free read path.
            with psycopg.connect(pg.TEST_DSN, autocommit=True) as other:
                other.execute(f"SET search_path TO {ident(self.schema)}")
                other.execute("UPDATE api_tokens SET revoked_at=1 WHERE id=%s", (tid,))
            with self.assertRaises(StoreError) as caught:
                store.authenticate_token_read_only(token)
            self.assertEqual(caught.exception.code, "token_revoked")

    def test_task_collision_and_import_array_on_core_adapter(self):
        store = self.store
        with store._tx():
            store._conn.execute("UPDATE tasks SET module='Conjectures.Goldbach.Groß' WHERE id='g'")
            store._conn.execute("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,entry_file,
                                entry_sha256,files_json,verified_at,archived_commit_sha)
                                VALUES('LS.Example','goldbach','g','s','t.lean','a','[]',1,'b')""")
        names = {"LS.Example", "LS.Unknown", "LS.\0invalid"} | {f"LS.Missing{i}" for i in range(1100)}
        self.assertEqual(store._verified_modules(names), {"LS.Example"})
        with self.assertRaises(StoreError) as rejected:
            store.create_tasks(desk="goldbach", items=[dict(id="L-goldbach-gross", statement="1 + 1 = 2")],
                               actor={"scopes": ["publish"]}, dry_run=True)
        self.assertEqual(rejected.exception.code, "duplicate_module")


if __name__ == "__main__":
    unittest.main()
