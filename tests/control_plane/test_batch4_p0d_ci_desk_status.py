"""Batch 4 P0-D regression tests:
- Async coalesced legacy assembly scan on /api/v1/ci-v4/archived when dispatcher is enabled
- Single-flight _fetch_log_tail_cached collapsing concurrent desk/status CI log polls
- Out-of-lock sync_task_fences skipping catalogue=False writes and releasing PlatformStore._lock first
- Single-transaction Desk.lease_status (including moderation & reward pool lookups)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from deploy import reductions
from deploy.desk import Desk
from deploy.web.control_plane import bridge, ci_v4, three_db
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from tests.support.sqlite import bootstrap, database, raw_copy


class Batch4P0DTests(unittest.TestCase):
    def test_archived_outcome_scans_legacy_assemblies_asynchronously_when_dispatcher_enabled(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            started = threading.Event()
            release = threading.Event()
            finished = threading.Event()
            seen_desks: list[set[str]] = []

            def slow_scan(_app_view, _store, *, desk_slugs=None):
                started.set()
                seen_desks.append(set(desk_slugs or ()))
                release.wait(5.0)
                finished.set()
                return ["job_asm_1"]

            client = ci_v4.CiV4Client(base_url="http://127.0.0.1:1", token="")
            cp = ControlPlane(
                store,
                public_origin="https://staging.goldbach.tech",
                app_view=object(),
                ci_v4_client=client,
                start_ci_v4_dispatcher=True,
            )
            try:
                with (
                    patch.object(bridge, "sync_archived_to_desk"),
                    patch.object(store, "archived_proof_desks", return_value={"goldbach", "erdos"}),
                    patch.object(store, "nudge_waiting_ci_v4_assemblies", return_value=0),
                    patch.object(bridge, "enqueue_ready_legacy_assemblies", side_effect=slow_scan),
                    patch.object(cp.ci_v4_dispatcher, "wake") as wake_mock,
                ):
                    t0 = time.monotonic()
                    cp._handle_ci_v4_archived_outcome({"entries": [{"task_id": "L-1"}], "modules": ["M.A"]})
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 0.5)
                    self.assertTrue(started.wait(3.0))
                    release.set()
                    self.assertTrue(finished.wait(3.0))
                    # Allow worker loop to call wake() right after scan returns.
                    deadline = time.monotonic() + 2.0
                    while wake_mock.call_count == 0 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(seen_desks, [{"goldbach", "erdos"}])
                    self.assertGreaterEqual(wake_mock.call_count, 1)
            finally:
                release.set()
                cp.close()

    def test_fetch_log_tail_cached_uses_single_flight_for_concurrent_polls(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            client = ci_v4.CiV4Client(base_url="http://127.0.0.1:1", token="tok")
            cp = ControlPlane(
                store,
                public_origin="https://staging.goldbach.tech",
                ci_v4_client=client,
                start_ci_v4_dispatcher=False,
            )
            try:
                self.assertGreaterEqual(cp._CI_LOG_SUCCESS_CACHE_S, 6.0)
                calls = 0
                entered = threading.Event()
                release = threading.Event()

                def slow_fetch(job_id, *, max_bytes=0):
                    nonlocal calls
                    calls += 1
                    entered.set()
                    release.wait(5.0)
                    return "ok", {"ci_log": f"tail-{job_id}", "ci_log_bytes": 10}

                with patch.object(client, "fetch_job_log_tail_with_status", side_effect=slow_fetch):
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        futs = [pool.submit(cp._fetch_log_tail_cached, "job_123", 4096) for _ in range(6)]
                        self.assertTrue(entered.wait(3.0))
                        time.sleep(0.05)
                        release.set()
                        results = [f.result(timeout=5.0) for f in futs]
                self.assertEqual(calls, 1)
                for res in results:
                    self.assertEqual(res, {"ci_log": "tail-job_123", "ci_log_bytes": 10})
            finally:
                cp.close()

    def test_sync_task_fences_runs_outside_store_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            work = parent / "work"
            work.mkdir()
            raw_copy(work)
            (work / "workspace.json").write_text(json.dumps(bootstrap(work)), encoding="utf-8")
            store = PlatformStore(parent / "cp", three_db_dir=work)
            try:
                lock_acquirable_from_other_thread: list[bool] = []
                orig_sync = three_db.sync_task_fences

                def probe_sync(db, service, *, entries=None):
                    result_box: list[bool] = []

                    def try_lock():
                        got = store._lock.acquire(blocking=False)
                        if got:
                            store._lock.release()
                        result_box.append(got)

                    t = threading.Thread(target=try_lock)
                    t.start()
                    t.join(timeout=2.0)
                    lock_acquirable_from_other_thread.extend(result_box)
                    return orig_sync(db, service, entries=entries)

                with patch.object(three_db, "sync_task_fences", side_effect=probe_sync):
                    with store._tx(catalogue=True):
                        pass
                self.assertEqual(lock_acquirable_from_other_thread, [True])
            finally:
                store.close()

    def test_lease_status_uses_single_transaction_including_reward_pool(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            work = parent / "work"
            work.mkdir()
            raw_copy(work)
            now = int(time.time())
            stmt = "theorem s : True := by trivial"
            sha = reductions.digest(stmt)
            raw_token = "a" * 43
            with database(work / "goldbach.sqlite3") as core:
                core.execute("UPDATE tasks SET statement=?, statement_sha256=? WHERE id='g'", (stmt, sha))
                core.execute("DELETE FROM goldbach_leases")
                core.execute(
                    "INSERT INTO reward_pools(desk, id, target, version, opener, points, opened_at, closes_at, finalized_at) "
                    "VALUES('goldbach', 7, 'g', ?, 'rcpt-1', 30, ?, ?, NULL)",
                    (sha, now - 10, now + 3590),
                )
                core.execute(
                    "INSERT INTO reward_shares(desk, pool_id, github_uid, submission, numerator, denominator) "
                    "VALUES('goldbach', 7, 101, 'rcpt-1', 30, 1)",
                )
            (work / "workspace.json").write_text(json.dumps(bootstrap(work)), encoding="utf-8")
            desk = Desk.from_three_db(work, [{"id": "g", "statement": stmt, "module": "M.S"}], b"secret", slug="goldbach")
            digest = desk.token_hash(raw_token)
            with database(work / "goldbach.sqlite3") as core:
                core.execute(
                    """
                    INSERT INTO goldbach_leases(
                        desk, lease_seq, token_hash, gap, task_rev, handle, github_uid, ip_key,
                        claimed_at, expires_at, absolute_expires_at, pr, head, kind,
                        statement_sha256, target_module, reward_pool_id, received_at, submitted_at
                    ) VALUES('goldbach', 1, ?, 'g', 1, 'alice', 101, 'ip', ?, ?, ?, 0, ?, 'prove', ?, 'M.S', 7, ?, ?)
                    """,
                    (digest, now - 20, now + 60, now + 600, "b" * 40, sha, now - 15, now - 15),
                )
            tx_calls = 0
            orig_tx = desk.transaction

            def counting_tx(*args, **kwargs):
                nonlocal tx_calls
                tx_calls += 1
                return orig_tx(*args, **kwargs)

            with patch.object(desk, "transaction", side_effect=counting_tx):
                status, body = desk.lease_status(f"Bearer {raw_token}", now)
            self.assertEqual(status, 200)
            self.assertEqual(tx_calls, 1)
            self.assertEqual(body["state"], "submitted")
            self.assertEqual(body["reward_pool"]["points"], 30)
            self.assertEqual(body["account_share"], {"numerator": 30, "denominator": 1})


if __name__ == "__main__":
    unittest.main()
