"""Deterministic scheduling and protocol checks, no CI or wall-clock sleeps."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from deploy.web.control_plane import ci_v4 as ci
from deploy.web.control_plane.store import PlatformStore


def check_job(number, *, count=1):
    return {
        "id": f"job{number}", "kind": "check_statement", "created_at": 1,
        "payload": {"statements": [
            {"id": f"c{i}", "statement": f"{i} = {i}", "imports": ["Mathlib", ""]}
            for i in range(count)
        ]},
    }


class StatementReplayTests(unittest.TestCase):
    """Use the actual database state machine while substituting only the CI client."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = PlatformStore(root)
        self.addCleanup(self.store.close)
        self.clock = self.enterContext(patch("time.time", return_value=1_800_000_000))
        self.enterContext(patch.object(ci, "get_ci_v4_callback_base", return_value=""))
        self.client = Mock(token="test")
        self.dispatch = ci.CiV4Dispatcher(self.store, client=self.client)
        self.payload = json.dumps(check_job(1, count=3)["payload"])
        self.store._conn.execute("""
            INSERT INTO jobs(id,kind,desk,target_id,ci_backend,payload_json,created_at)
            VALUES('batch','check_statement','goldbach','draft','v4',?,1)
        """, (self.payload,))

    def event(self, name, index, kind, **fields):
        return self.store.apply_ci_v4_event({
            "event_id": name, "job_id": f"batch__s{index}", "event_type": kind, **fields,
        })

    def parent(self):
        return dict(self.store._conn.execute("SELECT * FROM jobs WHERE id='batch'").fetchone())

    def test_progress_skips_batch_inputs_and_duplicate_receipts_skip_the_job(self):
        statements = []
        self.store._conn.set_trace_callback(statements.append)
        try:
            self.event("start", 0, "running")
            self.event("progress", 1, "phase", phase="compiled")
            self.assertTrue(self.event("progress", 1, "phase")["duplicate"])
        finally:
            self.store._conn.set_trace_callback(None)
        lookups = [s.lower() for s in statements if "from jobs" in s.lower()]
        self.assertEqual(len(lookups), 2)
        for query in lookups:
            self.assertNotIn("payload_json", query)
            self.assertNotIn("*", query)
        self.assertEqual(self.parent()["stage"], "compiled")

    def test_retry_retains_newest_worker_milestone_and_terminal_result(self):
        self.store._conn.execute("UPDATE jobs SET payload_json=? WHERE id='batch'",
                                 (json.dumps(check_job(1)["payload"]),))

        def send(key, kind, attempt, **fields):
            return self.store.apply_ci_v4_event(dict(
                event_id=key, event_type=kind, job_id="batch", attempt=attempt,
                worker_id=f"worker-{attempt}", **fields,
            ))

        send("compiled", "phase", 2, phase="compiled")
        for name, kind, attempt in (("old-start", "running", 1), ("late-start", "running", 2),
                                    ("old-error", "completed", 1), ("old-cancel", "cancelled", 1)):
            self.assertTrue(send(name, kind, attempt, phase="fetching_bundle")["ignored"])
            self.assertTrue(send(name, kind, attempt, phase="fetching_bundle")["duplicate"])
        job = self.parent()
        self.assertEqual((job["state"], job["stage"], job["worker_id"]), ("running", "compiled", "worker-2"))
        self.assertEqual((job["attempts"], job["ci_v4_attempts"]), (2, 0))
        send("retry", "running", 3, phase="fetching_bundle")
        self.assertEqual(self.parent()["stage"], "fetching_bundle")
        self.assertTrue(send("older-phase", "phase", 2, phase="compiled")["ignored"])
        self.assertEqual(send("done", "completed", 3, verdict="accepted")["verdict"], "accepted")
        self.assertTrue(send("too-late", "phase", 4, phase="compiled")["ignored"])
        self.assertEqual(self.parent()["attempts"], 3)
        self.assertEqual(self.parent()["state"], "completed")

    def test_terminal_can_arrive_before_progress(self):
        self.store._conn.execute("UPDATE jobs SET payload_json=? WHERE id='batch'",
                                 (json.dumps(check_job(1)["payload"]),))
        result = self.store.apply_ci_v4_event(dict(
            event_id="done", event_type="completed", job_id="batch", attempt=2, verdict="rejected"
        ))
        self.assertEqual(result["verdict"], "rejected")
        self.assertEqual(self.parent()["attempts"], 2)

    def test_sibling_attempts_are_independent(self):
        self.event("retry", 0, "running", attempt=3, phase="checking_statement")
        self.assertTrue(self.event("other", 1, "completed", attempt=1, verdict="accepted")["partial"])
        self.assertEqual(self.event("done", 0, "completed", attempt=3, verdict="accepted")["checked"], 2)
        self.assertEqual(self.event("end", 2, "completed", attempt=1, verdict="accepted")["verdict"], "accepted")

    def test_only_distinct_children_in_this_batch_can_advance_the_parent(self):
        self.assertEqual(self.event("first", 1, "completed", verdict="accepted")["checked"], 1)
        expected = self.parent()
        for name, index, kind in (
            ("unknown", 3, "completed"), ("unknown-cancel", 3, "cancelled"),
            ("late-start", 1, "running"), ("late-cancel", 1, "cancelled"),
            ("late-failure", 1, "completed"),
        ):
            with self.subTest(event=name):
                self.assertTrue(self.event(name, index, kind, verdict="error")["ignored"])
                self.assertEqual(self.parent(), expected)
                self.assertTrue(self.event(name, index, kind)["duplicate"])
        self.assertEqual(self.event("second", 0, "completed", verdict="accepted")["checked"], 2)
        self.assertEqual(self.event("third", 2, "completed", verdict="accepted")["verdict"], "accepted")

    def test_partial_success_writes_the_result_and_progress_in_one_update(self):
        statements = []
        self.store._conn.set_trace_callback(statements.append)
        try:
            self.event("one", 2, "completed", worker_id="test", verdict="accepted")
        finally:
            self.store._conn.set_trace_callback(None)
        self.assertEqual(len([sql for sql in statements if sql.lstrip().upper().startswith("UPDATE JOBS")]), 1)
        job = self.parent()
        self.assertEqual((job["state"], job["stage"], job["worker_id"]), ("running", "checking 1/3", "test"))
        self.assertEqual(json.loads(job["ci_v4_subresults_json"])["2"]["verdict"], "accepted")

    def test_child_callback_handles_non_statement_and_malformed_payloads_safely(self):
        self.store._conn.executemany(
            "INSERT INTO jobs(id,kind,desk,target_id,ci_backend,payload_json,created_at) VALUES(?,?, 'goldbach', 't', 'v4', ?, 1)",
            [
                ("verify-job", "verify", '{"statements": null}'),
                ("null-stmts", "check_statement", '{"statements": null}'),
                ("obj-stmts", "check_statement", '{"statements": {}}'),
                ("scalar-payload", "check_statement", '"text"'),
            ],
        )
        for job_id in ("verify-job", "null-stmts", "obj-stmts", "scalar-payload"):
            for kind in ("completed", "cancelled"):
                res = self.store.apply_ci_v4_event({
                    "event_id": f"bad-{job_id}-{kind}",
                    "job_id": f"{job_id}__s0",
                    "event_type": kind,
                    "verdict": "accepted",
                })
                self.assertEqual(res.get("reason"), "unknown_child")

    def test_legacy_callback_without_attempt_cannot_regress_stage(self):
        self.store._conn.execute("UPDATE jobs SET payload_json=? WHERE id='batch'",
                                 (json.dumps(check_job(1)["payload"]),))
        self.store.apply_ci_v4_event({
            "event_id": "compiled", "job_id": "batch", "event_type": "phase", "phase": "compiled",
        })
        regressed = self.store.apply_ci_v4_event({
            "event_id": "late-fetch", "job_id": "batch", "event_type": "phase", "phase": "fetching_bundle",
        })
        self.assertTrue(regressed["ignored"])
        self.assertEqual(regressed["reason"], "stale_phase")
        self.assertEqual(self.parent()["stage"], "compiled")

    def test_read_only_callbacks_preserve_counts_without_extending_expiry(self):
        self.enterContext(patch.object(ci, "get_ci_v4_token", return_value=""))
        clock = self.enterContext(patch("time.monotonic", return_value=100.0))
        archive = dict(job_id="batch", event_id="archive", module="Demo", archive_status="conflict")
        self.store.apply_ci_v4_archived(archive)
        self.event("start", 0, "running")
        self.store.pending_v3_only_counts("goldbach")
        pending = self.store._pending_counts_cache
        epoch = self.store._write_epoch
        with patch.object(self.store, "_overview_snapshot", wraps=self.store._overview_snapshot) as snapshots:
            self.store.overview()
            self.store.overview(public_only=True)
            clock.return_value += 1
            self.assertTrue(self.event("start", 0, "running")["duplicate"])
            self.assertTrue(self.store.apply_ci_v4_archived(archive)["duplicate"])
            missing = dict(job_id="missing", event_id="late", event_type="running")
            self.assertEqual(self.store.apply_ci_v4_event(missing)["reason"], "unknown_job")
            self.assertEqual(self.store._write_epoch, epoch)
            self.store.overview()
            self.store.overview(public_only=True)
            self.assertEqual(snapshots.call_count, 2)
            clock.return_value += 1
            self.store.overview()
            self.assertEqual(snapshots.call_count, 3)
        self.assertIs(self.store._pending_counts_cache, pending)
        clock.return_value += 3
        self.store.pending_v3_only_counts("goldbach")
        self.assertIsNot(self.store._pending_counts_cache, pending)
        audits = self.store._conn.execute("SELECT COUNT(*) FROM audit_log WHERE action='proof.archive_conflict'")
        self.assertEqual(audits.fetchone()[0], 1)

    def test_rollback_allows_retry_and_fresh_terminal_receipts_still_invalidate(self):
        epoch = self.store._write_epoch
        with self.assertRaises(ValueError):
            self.event("retry", 0, "completed", metrics={"total_ms": "invalid"})
        self.assertEqual(self.store._write_epoch, epoch)
        self.assertTrue(self.event("retry", 0, "completed", verdict="accepted")["partial"])
        self.assertEqual(self.store._write_epoch, epoch + 1)
        self.event("cancel", 1, "cancelled")
        self.store.pending_v3_only_counts("goldbach")
        self.assertTrue(self.event("stale", 2, "running")["ignored"])
        self.assertIsNone(self.store._pending_counts_cache)
        self.assertEqual(self.store._write_epoch, epoch + 3)
        self.assertTrue(self.event("stale", 2, "running")["duplicate"])
        self.assertEqual(self.store._write_epoch, epoch + 3)

    def test_progress_before_stop_can_resume_but_a_fully_submitted_batch_cannot(self):
        def interrupt(*_):
            self.event("running", 0, "running")
            self.dispatch.stop()

        self.client.submit_job.side_effect = interrupt
        self.assertEqual(self.dispatch.dispatch_pending_once(), 0)
        self.assertEqual(self.parent()["state"], "running")
        self.assertIsNone(self.parent()["ci_v4_dispatched_at"])
        self.client.submit_job.side_effect = None
        restarted = ci.CiV4Dispatcher(self.store, client=self.client)
        self.assertEqual(restarted.dispatch_pending_once(), 1)
        self.assertEqual([c.args[0]["job_id"] for c in self.client.submit_job.call_args_list],
                         ["batch__s0", "batch__s0", "batch__s1", "batch__s2"])
        self.event("phase", 2, "phase", phase="compiling")
        self.store.record_ci_v4_dispatch_error("batch", "late timeout")
        self.clock.return_value += 300
        self.assertEqual(restarted.dispatch_pending_once(), 0)
        self.assertEqual(self.parent()["ci_v4_attempts"], 1)

    def test_partial_success_and_conflict_retry_preserve_out_of_order_results(self):
        def first_pass(meta, _):
            if meta["job_id"] == "batch__s0":
                self.assertTrue(self.event("first", 0, "completed", verdict="accepted")["partial"])
                return 202, {}
            raise ci.CiV4HttpError(409, "conflict")

        self.client.submit_job.side_effect = first_pass
        with self.assertLogs(ci.LOG, level="WARNING"):
            self.assertEqual(self.dispatch.dispatch_pending_once(), 0)
        self.assertEqual(self.parent()["ci_v4_next_retry_at"], self.clock.return_value + 5)
        self.assertIn("409", self.parent()["ci_v4_last_error"])
        self.event("late", 0, "phase")
        self.clock.return_value += 4
        self.assertFalse(self.store.list_pending_ci_v4_jobs())
        self.clock.return_value += 1
        self.client.submit_job.side_effect = [(200, {}), (202, {}), (202, {})]
        self.assertEqual(self.dispatch.dispatch_pending_once(), 1)
        self.assertTrue(self.event("first", 0, "completed", verdict="accepted")["duplicate"])
        self.assertEqual(self.event("third", 2, "completed", verdict="accepted")["checked"], 2)
        self.assertEqual(self.event("second", 1, "completed", verdict="accepted")["verdict"], "accepted")
        self.assertEqual(self.parent()["state"], "completed")
        self.assertTrue(self.event("stale", 1, "running")["ignored"])
        self.assertFalse(self.store.list_pending_ci_v4_jobs())

    def test_late_child_and_cancellation_respect_backoff_and_terminal_state(self):
        for delay in (5, 10, 20, 40, 60, 60):
            self.store.record_ci_v4_dispatch_error("batch", "timeout")
            self.event(f"progress-{self.clock.return_value}", 0, "phase")
            self.assertEqual(self.parent()["ci_v4_next_retry_at"], self.clock.return_value + delay)
            self.assertFalse(self.store.list_pending_ci_v4_jobs())
            self.clock.return_value += delay
            self.assertEqual([item["id"] for item in self.store.list_pending_ci_v4_jobs()], ["batch"])
        self.event("cancelled", 0, "cancelled")
        self.store.record_ci_v4_dispatch_error("batch", "late timeout")
        self.assertTrue(self.event("late", 1, "completed", verdict="accepted")["ignored"])
        self.clock.return_value += 300
        self.assertEqual(self.parent()["state"], "cancelled")
        self.assertEqual(self.parent()["ci_v4_attempts"], 6)
        self.assertFalse(self.store.list_pending_ci_v4_jobs())

    def test_only_unacknowledged_running_batches_with_child_progress_are_replayed(self):
        self.store._conn.executemany("""
            INSERT INTO jobs(id,kind,desk,target_id,ci_backend,state,ci_v4_dispatched_at,
                             ci_v4_subresults_json,payload_json,created_at)
            VALUES(?,?,'goldbach','draft',?,?,?,?,?,1)
        """, [(f"excluded{i}", kind, backend, state, sent, children, self.payload)
              for i, (kind, backend, state, sent, children) in enumerate((
                  ("check_statement", "v4", "queued", 1, "{}"),
                  ("check_statement", "v4", "running", 1, "{}"),
                  ("check_statement", "v4", "running", None, None),
                  ("check_statement", "v4", "completed", None, "{}"),
                  ("check_statement", "v4", "failed", None, "{}"),
                  ("check_statement", "v3", "running", None, "{}"),
                  ("verify", "v4", "running", None, "{}"),
                  ("assembly", "v4", "running", None, "{}"),
              ))])
        self.event("early", 0, "running")
        self.assertEqual([item["id"] for item in self.store.list_pending_ci_v4_jobs()], ["batch"])


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(token="test")
        self.store = Mock()
        self.store.mark_ci_v4_dispatched_many.return_value = {}
        self.dispatch = ci.CiV4Dispatcher(self.store, client=self.client, poll_interval_s=5.0)
        callback = patch.object(ci, "get_ci_v4_callback_base", return_value="https://example.org/ci")
        callback.start()
        self.addCleanup(callback.stop)

    def run_until_idle(self, batches):
        """Record which waits would block before the first empty poll interval."""
        self.store.list_pending_ci_v4_jobs.side_effect = batches
        checks = []

        def wait(timeout):
            checks.append(self.dispatch._wake.is_set())
            self.assertLessEqual(len(checks), len(batches))
            self.assertEqual(timeout, 5.0)
            if not checks[-1]:
                self.dispatch.stop()
        self.dispatch._wake.wait = wait
        self.dispatch._run_loop()
        return checks

    def test_full_batches_and_partial_success_have_no_idle_intervals(self):
        items = [check_job(n) for n in range(34)]
        self.client.submit_job.side_effect = [ci.CiV4HttpError(503, "busy")] + [None] * 33
        with self.assertLogs(ci.LOG, level="WARNING"):
            waits = self.run_until_idle([items[:16], items[16:32], items[32:]])
        self.assertEqual(waits, [True, True, False])
        self.store.record_ci_v4_dispatch_error.assert_called_once()
        batches = [call.args[0] for call in self.store.mark_ci_v4_dispatched_many.call_args_list]
        self.assertEqual([job_id for batch in batches for job_id in batch],
                         [f"job{i}" for i in range(1, 34)])
        self.assertEqual([len(batch) for batch in batches], [15, 16, 2])
        self.store.mark_ci_v4_dispatched.assert_not_called()

    def test_failed_batch_keeps_poll_delay_and_retry_accounting(self):
        self.client.submit_job.side_effect = ci.CiV4HttpError(503, "busy")
        with self.assertLogs(ci.LOG, level="WARNING"):
            waits = self.run_until_idle([[check_job(n) for n in range(16)]])
        self.assertEqual(waits, [False])
        self.assertEqual(self.store.record_ci_v4_dispatch_error.call_count, 16)
        self.store.mark_ci_v4_dispatched.assert_not_called()
        self.store.mark_ci_v4_dispatched_many.assert_not_called()

    def test_batch_mark_still_cancels_jobs_cancelled_while_submitting(self):
        self.store.list_pending_ci_v4_jobs.return_value = [check_job(7)]
        self.store.mark_ci_v4_dispatched_many.return_value = {"job7": "cancelled"}
        with patch.object(self.dispatch, "cancel_remote_async") as cancel:
            self.assertEqual(self.dispatch.dispatch_pending_once(), 1)
        cancel.assert_called_once_with("job7", reason="cancelled_by_user")

    def test_wake_during_scan_is_not_lost(self):
        self.client.submit_job.side_effect = lambda *_: self.dispatch.wake()
        self.assertEqual(self.run_until_idle([[check_job(0)], []]), [True, False])

    def test_no_token_does_not_query_or_spin(self):
        self.client.token = ""
        self.assertEqual(self.run_until_idle([[]]), [False])
        self.store.list_pending_ci_v4_jobs.assert_not_called()

    def test_interrupted_multi_statement_parent_can_be_replayed(self):
        item = check_job(42, count=3)
        item["payload"]["priority"] = 0
        item["draft_modules"] = {"c1": "My.Draft"}
        self.store.list_pending_ci_v4_jobs.return_value = [item]
        self.client.submit_job.side_effect = lambda *_: self.dispatch.stop()
        self.assertEqual(self.dispatch.dispatch_pending_once(), 0)
        self.assertEqual(self.client.submit_job.call_count, 1)
        self.store.mark_ci_v4_dispatched.assert_not_called()
        self.store.mark_ci_v4_dispatched_many.assert_not_called()
        self.store.record_ci_v4_dispatch_error.assert_not_called()
        self.client.submit_job.side_effect = None
        restarted = ci.CiV4Dispatcher(self.store, client=self.client)
        self.assertEqual(restarted.dispatch_pending_once(), 1)
        self.store.mark_ci_v4_dispatched_many.assert_called_once_with(["job42"])
        self.store.mark_ci_v4_dispatched.assert_not_called()
        metas = [call.args[0] for call in self.client.submit_job.call_args_list]
        self.assertEqual([m["job_id"] for m in metas], ["job42__s0", "job42__s0", "job42__s1", "job42__s2"])
        self.assertEqual(metas[0], metas[1])
        self.assertEqual(metas[2]["module"], "My.Draft")
        for m in metas:
            self.assertNotIn("priority", m)
            self.assertEqual(m["statement_imports"], ["Mathlib"])
            self.assertEqual(m["tier"], "grh")

    def test_proof_and_assembly_metadata_keep_their_respective_defaults(self):
        payload = {"module": "M", "entry_file": "M.lean", "statement": "True", "statement_sha256": "abc",
                   "kind": "refute", "priority": 22, "imports": [" Mathlib ", ""], "task_id": "X",
                   "compile_profile": "extended", "bundle_profile": "extended"}
        job = {"id": "j", "target_id": "s", "created_at": 1, "kind": "verify", "payload": payload}
        self.store.read_submission_files.return_value = {"M.lean": b"example : True := trivial\n"}
        self.assertTrue(self.dispatch._dispatch_one(job))
        proof, blob = self.client.submit_job.call_args.args
        self.assertEqual(proof["bundle_sha256"], hashlib.sha256(blob).hexdigest())
        self.assertEqual(proof["kind"], "refute")
        self.assertEqual(proof["priority"], 10)
        self.assertEqual(proof["submitter"], "contributor")
        self.assertEqual(proof["statement_imports"], ["Mathlib"])
        self.assertEqual(proof["bundle_profile"], "extended")
        self.assertEqual(proof["compile_profile"], "extended")
        del payload["task_id"]
        payload.update(parent_id="Y", sources={"M.lean": "ok"}, statement_imports=[" Main.X "])
        self.assertTrue(self.dispatch._dispatch_one({**job, "kind": "assembly"}))
        assembly, blob = self.client.submit_job.call_args.args
        self.assertEqual(assembly["bundle_sha256"], hashlib.sha256(blob).hexdigest())
        self.assertEqual(assembly["kind"], "verify_proof")
        self.assertEqual(assembly["priority"], 5)
        self.assertEqual(assembly["submitter"], "goldbach-assembly")
        self.assertEqual(assembly["task_id"], "Y")
        self.assertEqual(assembly["statement_imports"], ["Main.X"])
        self.assertNotIn("bundle_profile", assembly)
        self.assertNotIn("compile_profile", assembly)
        for meta in [proof, assembly]:
            self.assertEqual(meta["tier"], "grh")
            self.assertEqual(meta["callback_url"], "https://example.org/ci")

    def test_proof_submission_forwards_the_preloaded_file_manifest(self):
        manifest = '[{"path": "M.lean"}]'
        job = {
            "id": "j", "target_id": "s", "created_at": 1, "kind": "verify",
            "files_json": manifest,
            "payload": {"module": "M", "entry_file": "M.lean", "statement": "True",
                        "statement_sha256": "abc", "kind": "prove"},
        }
        self.store.read_submission_files.return_value = {"M.lean": b"example : True := trivial\n"}
        self.assertTrue(self.dispatch._dispatch_one(job))
        self.store.read_submission_files.assert_called_once_with(
            "s", as_paths=True, files_json=manifest,
        )

    def test_archive_content_size_and_hash_are_reproducible(self):
        inputs = {"Z.lean": b"z", "Example/证明.lean": b"b" * 65537, "A.lean": b""}
        blob, digest = ci.build_tar_gz(inputs)
        self.assertEqual(ci.build_tar_gz(dict(reversed(inputs.items()))), (blob, digest))
        self.assertEqual(hashlib.sha256(blob).hexdigest(), digest)
        self.assertEqual(len(gzip.decompress(blob)), ci.submission_tar_size(inputs))
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            self.assertEqual(tf.getnames(), sorted(inputs))
            for member in tf:
                self.assertEqual((member.mtime, member.mode), (0, 0o644))
                self.assertEqual(tf.extractfile(member).read(), inputs[member.name])


class ReconcileThreadTests(unittest.TestCase):
    def dispatcher(self):
        store = Mock()
        store.list_pending_ci_v4_jobs.return_value = []
        return ci.CiV4Dispatcher(
            store, client=Mock(token="test"), poll_interval_s=0.01,
            reconcile_interval_s=60.0, submission_gc_interval_s=0.0,
        )

    def test_async_reconcile_does_not_block_or_reenter(self):
        entered = threading.Event()
        release = threading.Event()
        threads: list[str] = []
        disp = self.dispatcher()

        def fake_reconcile():
            threads.append(threading.current_thread().name)
            entered.set()
            release.wait(timeout=5.0)
            return {"checked": 0}

        disp.reconcile_stale_once = fake_reconcile
        t0 = time.monotonic()
        disp._start_reconcile_async()
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(entered.wait(timeout=2.0))
        self.assertEqual(threads, ["ci-v4-reconciler"])
        # A scheduled pass that overlaps an active reconciler must not spawn a second one.
        disp._start_reconcile_async()
        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and disp._reconcile_running:
            time.sleep(0.01)
        self.assertFalse(disp._reconcile_running)
        self.assertIsNone(disp._reconcile_thread)
        self.assertEqual(len(threads), 1)

    def test_stop_joins_inflight_reconcile(self):
        entered = threading.Event()
        release = threading.Event()
        disp = self.dispatcher()

        def fake_reconcile():
            entered.set()
            release.wait(timeout=5.0)
            return {"checked": 0}

        disp.reconcile_stale_once = fake_reconcile
        disp._start_reconcile_async()
        self.assertTrue(entered.wait(timeout=2.0))
        stop_done = threading.Event()

        def run_stop():
            disp.stop(timeout=2.0)
            stop_done.set()

        stopper = threading.Thread(target=run_stop, daemon=True)
        stopper.start()
        time.sleep(0.05)
        self.assertFalse(stop_done.is_set())
        release.set()
        self.assertTrue(stop_done.wait(timeout=2.0))
        stopper.join(timeout=2.0)
        self.assertFalse(disp._reconcile_running)
        self.assertIsNone(disp._reconcile_thread)
        # The stopped dispatcher must not schedule new reconciliation work.
        disp._start_reconcile_async()
        self.assertFalse(disp._reconcile_running)

    def test_reconcile_thread_start_failure_restores_state(self):
        disp = self.dispatcher()
        before_next = disp._next_reconcile_at
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
            with self.assertRaises(RuntimeError):
                disp._start_reconcile_async()
        self.assertFalse(disp._reconcile_running)
        self.assertIsNone(disp._reconcile_thread)
        self.assertEqual(disp._next_reconcile_at, before_next)

    def test_dispatch_loop_schedules_reconciliation_off_the_loop(self):
        disp = self.dispatcher()
        started: list[bool] = []
        waits: list[float] = []
        disp._next_reconcile_at = 0
        disp.reconcile_stale_once = Mock(side_effect=AssertionError("inline reconcile"))
        disp._start_reconcile_async = lambda: started.append(True)

        def wait(timeout):
            waits.append(timeout)
            disp.stop()

        disp._wake.wait = wait
        disp._run_loop()
        self.assertEqual(started, [True])
        self.assertEqual(waits, [0.01])
        disp.store.list_pending_ci_v4_jobs.assert_called()
