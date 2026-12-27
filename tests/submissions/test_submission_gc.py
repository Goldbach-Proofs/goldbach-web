"""Tests for precompiled submission artifact pruning and terminal submission directory GC."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from deploy.web.control_plane import store as store_module
from deploy.web.control_plane.ci_v4 import CiV4Client, CiV4Dispatcher
from deploy.web.control_plane.store import PlatformStore


class SubmissionGcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = PlatformStore(Path(self.tmp.name) / "cp")
        self.addCleanup(self.store.close)
        admin_tok = self.store.issue_token("admin", ["admin", "publish", "submit"])["token"]
        solver_tok = self.store.issue_token("solver", ["submit"])["token"]
        self.admin = self.store.authenticate_token(admin_tok)
        self.solver = self.store.authenticate_token(solver_tok)
        self.store.create_tasks(
            desk="goldbach",
            items=[
                {"id": "L-goldbach-gc-1", "statement": "True", "points_base": 10},
                {"id": "L-goldbach-gc-2", "statement": "1 = 1", "points_base": 10},
                {"id": "L-goldbach-gc-3", "statement": "2 = 2", "points_base": 10},
            ],
            actor=self.admin,
            skip_lean_check=True,
        )

    def _seed_submission(
        self,
        *,
        task_id: str = "L-goldbach-gc-1",
        handle: str = "solver",
        with_precompiled: bool = True,
    ) -> tuple[str, str, Path]:
        task = self.store.get_task(task_id)
        entry_file = task["file"]
        decl = task["module"].rsplit(".", 1)[-1]
        src = f"import Mathlib\n\ntheorem {decl} : ({task['statement']}) := by\n  decide\n"
        sub_info = self.store.create_submission(
            task_id=task_id,
            kind="prove",
            files={entry_file: src.encode("utf-8")},
            actor=self.solver,
            harness="test-harness",
            model="test-model",
        )
        sub_id = sub_info["submission_id"]
        job_id = sub_info["job_id"]
        sub_dir = self.store.submissions_dir / sub_id
        if with_precompiled:
            stem = entry_file[:-5] if entry_file.endswith(".lean") else entry_file
            extra_relpaths = [
                f"{stem}.olean",
                f"{stem}.olean.server",
                f"{stem}.olean.private",
                f"{stem}.ilean",
            ]
            for rel in extra_relpaths:
                p = sub_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"X" * 4096)
            with self.store._tx():
                row = self.store._conn.execute(
                    "SELECT files_json FROM submissions WHERE id = ?", (sub_id,)
                ).fetchone()
                files = json.loads(row["files_json"])
                for rel in extra_relpaths:
                    files.append({"path": rel, "size": 4096, "sha256": "0" * 64})
                self.store._conn.execute(
                    "UPDATE submissions SET files_json = ? WHERE id = ?",
                    (json.dumps(files), sub_id),
                )
        return sub_id, job_id, sub_dir

    def test_apply_ci_v4_event_rejected_prunes_immediately_and_accepted_waits_for_gc(self):
        # Rejected completions prune precompiled artifacts immediately.
        sub_rej, job_rej, dir_rej = self._seed_submission(task_id="L-goldbach-gc-1")
        task1 = self.store.get_task("L-goldbach-gc-1")
        res_rej = self.store.apply_ci_v4_event({
            "event_id": "ev-rej-1",
            "event_type": "completed",
            "job_id": job_rej,
            "verdict": "rejected",
            "diagnostic": "failed",
            "manifest": {},
            "metrics": {"elapsed_ms": 12},
        })
        self.assertTrue(res_rej["ok"])
        self.assertTrue((dir_rej / task1["file"]).is_file())
        for suffix in (".olean", ".olean.server", ".olean.private", ".ilean"):
            self.assertEqual(list(dir_rej.rglob(f"*{suffix}")), [], msg=f"expected {suffix} pruned on reject")

        # Accepted completions keep precompiled artifacts during the short retention window, then GC prunes them.
        sub_acc, job_acc, dir_acc = self._seed_submission(task_id="L-goldbach-gc-2")
        task2 = self.store.get_task("L-goldbach-gc-2")
        res_acc = self.store.apply_ci_v4_event({
            "event_id": "ev-acc-1",
            "event_type": "completed",
            "job_id": job_acc,
            "verdict": "accepted",
            "diagnostic": "ok",
            "manifest": {"entry_module": task2["module"], "entry_file": task2["file"]},
            "metrics": {"elapsed_ms": 42},
        })
        self.assertTrue(res_acc["ok"])
        self.assertTrue((dir_acc / task2["file"]).is_file())
        self.assertTrue(list(dir_acc.rglob("*.olean")), msg="accepted .olean stays intact during immediate retention")

        # Compare both sides of the cutoff at the recorded completion time.
        # Only the store clock is replaced. Other test threads keep real time.
        self.assertEqual(res_acc["submission_state"], "accepted")
        with self.store._read_core(short=False) as db:
            finished_at = db.execute("SELECT finished_at FROM submissions WHERE id = ?", (sub_acc,)).fetchone()[0]
        self.assertIsInstance(finished_at, int)
        with patch.object(store_module, "time", wraps=time) as clock:
            clock.time.return_value = finished_at
            retained = self.store.prune_terminal_submission_dirs(olean_retention_seconds=1)
            self.assertEqual(retained["olean_bytes_reclaimed"], 0)
            stats = self.store.prune_terminal_submission_dirs(olean_retention_seconds=0)
        self.assertEqual(stats["olean_bytes_reclaimed"], 4 * 4096)
        self.assertTrue((dir_acc / task2["file"]).is_file())
        for suffix in (".olean", ".olean.server", ".olean.private", ".ilean"):
            self.assertEqual(list(dir_acc.rglob(f"*{suffix}")), [], msg=f"expected {suffix} pruned by GC")

    def test_apply_ci_v4_event_cancelled_and_reject_dispatch_prune_precompiled(self):
        sub_id1, job_id1, sub_dir1 = self._seed_submission(task_id="L-goldbach-gc-1")
        self.store.apply_ci_v4_event({
            "event_id": "ev-can-1",
            "event_type": "cancelled",
            "job_id": job_id1,
            "diagnostic": "cancelled by user",
        })
        self.assertEqual(list(sub_dir1.rglob("*.olean*")), [])
        self.assertEqual(list(sub_dir1.rglob("*.ilean")), [])

        sub_id2, job_id2, sub_dir2 = self._seed_submission(task_id="L-goldbach-gc-2")
        outcome = self.store.reject_ci_v4_dispatch(job_id2, "preflight failed")
        self.assertIsNotNone(outcome)
        self.assertEqual(list(sub_dir2.rglob("*.olean*")), [])
        self.assertEqual(list(sub_dir2.rglob("*.ilean")), [])

        sub_id3, _, sub_dir3 = self._seed_submission(task_id="L-goldbach-gc-3")
        self.store.cancel_submission(
            sub_id3,
            actor=self.solver,
        )
        self.assertEqual(list(sub_dir3.rglob("*.olean*")), [])
        self.assertEqual(list(sub_dir3.rglob("*.ilean")), [])

    def test_periodic_gc_removes_expired_failed_dirs_and_preserves_active_and_accepted(self):
        now = int(time.time())
        old_ts = now - 2 * 86400
        recent_ts = now - 7200  # 2h ago: inside 24h failed dir retention, past 1h olean retention

        # 1. Old failed submissions across all terminal failed states
        old_failed_dirs: list[Path] = []
        for idx, state in enumerate(("rejected", "superseded", "cancelled", "error")):
            sub_id, job_id, sub_dir = self._seed_submission(task_id="L-goldbach-gc-1")
            with self.store._tx():
                self.store._conn.execute(
                    "UPDATE submissions SET state = ?, finished_at = ?, created_at = ? WHERE id = ?",
                    (state, old_ts - idx, old_ts - idx, sub_id),
                )
                self.store._conn.execute(
                    "UPDATE jobs SET state = 'done', finished_at = ? WHERE id = ?",
                    (old_ts - idx, job_id),
                )
            old_failed_dirs.append(sub_dir)

        # 2. Recent rejected submission (within 24h retention, >1h old): dir stays, .olean pruned
        recent_sub, recent_job, recent_dir = self._seed_submission(task_id="L-goldbach-gc-2")
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE submissions SET state = 'rejected', finished_at = ?, created_at = ? WHERE id = ?",
                (recent_ts, recent_ts, recent_sub),
            )
            self.store._conn.execute(
                "UPDATE jobs SET state = 'done', finished_at = ? WHERE id = ?",
                (recent_ts, recent_job),
            )

        # 3. Old accepted submission with leftover .olean: dir & .lean stay, .olean pruned
        acc_sub, acc_job, acc_dir = self._seed_submission(task_id="L-goldbach-gc-3")
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE submissions SET state = 'accepted', finished_at = ?, created_at = ? WHERE id = ?",
                (old_ts, old_ts, acc_sub),
            )
            self.store._conn.execute(
                "UPDATE jobs SET state = 'done', finished_at = ? WHERE id = ?",
                (old_ts, acc_job),
            )

        # 4. Active queued submission (even if created_at is old): untouched!
        act_sub, _, act_dir = self._seed_submission(task_id="L-goldbach-gc-1")
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE submissions SET created_at = ? WHERE id = ?",
                (old_ts, act_sub),
            )

        disp = CiV4Dispatcher(
            self.store,
            client=CiV4Client(base_url="http://127.0.0.1:1", token="tok"),
            submission_gc_interval_s=0.0,
        )
        stats = disp.run_submission_gc_once()
        self.assertEqual(stats["dirs_removed"], 4, msg=stats)
        self.assertGreater(stats["dir_bytes_reclaimed"], 0)
        self.assertGreater(stats["olean_bytes_reclaimed"], 0)

        for d in old_failed_dirs:
            self.assertFalse(d.exists(), msg=f"expected old failed dir removed: {d}")

        self.assertTrue(recent_dir.is_dir())
        self.assertEqual(list(recent_dir.rglob("*.olean*")), [])
        self.assertTrue(list(recent_dir.rglob("*.lean")))

        self.assertTrue(acc_dir.is_dir())
        self.assertEqual(list(acc_dir.rglob("*.olean*")), [])
        self.assertTrue(list(acc_dir.rglob("*.lean")))

        self.assertTrue(act_dir.is_dir())
        self.assertTrue(list(act_dir.rglob("*.olean")), msg="active queued submission .olean must stay intact")

    def test_async_gc_does_not_block_dispatcher_loop(self):
        import threading

        gc_entered = threading.Event()
        gc_release = threading.Event()
        gc_threads: list[str] = []

        disp = CiV4Dispatcher(
            self.store,
            client=CiV4Client(base_url="http://127.0.0.1:1", token="tok"),
            submission_gc_interval_s=60.0,
        )

        def fake_gc_once():
            gc_threads.append(threading.current_thread().name)
            gc_entered.set()
            gc_release.wait(timeout=5.0)
            return {"scanned": 1, "dirs_removed": 0, "olean_bytes_reclaimed": 0, "dir_bytes_reclaimed": 0}

        disp.run_submission_gc_once = fake_gc_once
        t0 = time.monotonic()
        disp._start_submission_gc_async()
        # Starting async GC returns immediately without waiting for slow filesystem cleanup.
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(gc_entered.wait(timeout=2.0))
        self.assertEqual(gc_threads, ["control-plane-submission-gc"])
        # Re-entry while GC is already running is a no-op.
        disp._start_submission_gc_async()
        gc_release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and disp._gc_running:
            time.sleep(0.01)
        self.assertFalse(disp._gc_running)
        self.assertEqual(len(gc_threads), 1)

    def test_stop_joins_inflight_async_gc_and_skips_leck_prune_on_stop(self):
        import threading

        gc_entered = threading.Event()
        gc_release = threading.Event()
        leck_pruned = {"called": False}

        disp = CiV4Dispatcher(
            self.store,
            client=CiV4Client(base_url="http://127.0.0.1:1", token="tok"),
            submission_gc_interval_s=60.0,
        )

        def fake_prune_dirs(*, limit=500, should_stop=None):
            gc_entered.set()
            gc_release.wait(timeout=5.0)
            self.assertTrue(callable(should_stop) and should_stop())
            return {"scanned": 1, "dirs_removed": 0, "olean_bytes_reclaimed": 0, "dir_bytes_reclaimed": 0}

        def fake_prune_leck():
            leck_pruned["called"] = True

        self.store.prune_terminal_submission_dirs = fake_prune_dirs
        self.store.prune_leck_observations = fake_prune_leck

        disp._start_submission_gc_async()
        self.assertTrue(gc_entered.wait(timeout=2.0))

        stop_done = threading.Event()

        def run_stop():
            disp.stop(timeout=2.0)
            stop_done.set()

        stopper = threading.Thread(target=run_stop, daemon=True)
        stopper.start()
        time.sleep(0.05)
        # stop() must wait for the active GC thread to finish instead of racing store.close().
        self.assertFalse(stop_done.is_set())
        gc_release.set()
        self.assertTrue(stop_done.wait(timeout=2.0))
        stopper.join(timeout=2.0)
        self.assertFalse(disp._gc_running)
        self.assertIsNone(disp._gc_thread)
        self.assertFalse(leck_pruned["called"])

        # After stop(), _start_submission_gc_async must not spawn new GC work.
        disp._start_submission_gc_async()
        self.assertFalse(disp._gc_running)

    def test_gc_thread_start_failure_restores_gc_state(self):
        import threading
        from unittest.mock import patch

        disp = CiV4Dispatcher(
            self.store,
            client=CiV4Client(base_url="http://127.0.0.1:1", token="tok"),
            submission_gc_interval_s=60.0,
        )
        before_next = disp._next_submission_gc_at
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
            with self.assertRaises(RuntimeError):
                disp._start_submission_gc_async()
        self.assertFalse(disp._gc_running)
        self.assertIsNone(disp._gc_thread)
        self.assertEqual(disp._next_submission_gc_at, before_next)


if __name__ == "__main__":
    unittest.main()
