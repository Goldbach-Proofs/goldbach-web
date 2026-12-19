"""Force overlapping heartbeat reads with real WAL databases, without timing assertions."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, Semaphore
import unittest
from unittest.mock import patch

from deploy.web.desk import display_reads
from deploy.web.desk.three_db_lifecycle import Lifecycle, LifecycleError

from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


KEY = ("goldbach", 3600)
INITIAL = {("g", "sha-g"): 2}


class ActivityReadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "work"
        self.root.mkdir()
        raw_copy(self.root)
        bootstrap(self.root)
        self.svc = Lifecycle(self.root)
        self.reads = self.svc._display_reads

    def tearDown(self):
        self.assertFalse(self.reads._waiting)
        self.assertFalse(self.reads._active)
        with database(self.svc.activity_path) as db:
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))

    @contextmanager
    def saturated(self):
        # Pause only after the initial connections close. Each release allows
        # one owner to return, making FIFO order testable without sleeps.
        gate, release = Barrier(5, timeout=10), Semaphore(0)
        original = self.svc._display_counts
        calls, lock = [], Lock()

        def query(desk, now, gaps):
            with lock:
                calls.append((desk, now, gaps))
                initial = len(calls) <= 4
            result = original(desk, now, gaps)
            if initial:
                gate.wait()
                self.assertTrue(release.acquire(timeout=10))
            return result

        with ThreadPoolExecutor(24) as pool, patch.object(self.svc, "_display_counts", query):
            initial = [pool.submit(self.svc.display_counts, *KEY) for _ in range(4)]
            try:
                gate.wait()
                yield pool, release, calls
            finally:
                release.release(4)
            for request in initial:
                self.assertEqual(request.result(timeout=10), INITIAL)

    def enqueue(self, pool, gaps):
        joined = Event()
        reserve = self.reads._reserve

        def observe(key, gap):
            owner, members, result = reserve(key, gap)
            if not owner and len(members) == len(gaps):
                joined.set()
            return owner, members, result

        with patch.object(self.reads, "_reserve", observe):
            jobs = [pool.submit(self.svc.display_counts, *KEY, gap) for gap in gaps]
            self.assertTrue(joined.wait(10))
        return jobs

    def test_low_concurrency_uses_independent_reads_and_no_futures(self):
        with patch.object(display_reads, "Future", side_effect=AssertionError("unexpected wait")):
            with self.saturated() as (pool, _, calls):
                for key in (("erdos", 3600), ("goldbach", 3720)):
                    self.assertEqual(pool.submit(self.svc.display_counts, *key).result(10), {})
                self.assertEqual(len(calls), 6)

    def test_queued_list_and_details_read_after_commit_and_receive_private_dicts(self):
        with self.saturated() as (pool, release, calls):
            jobs = self.enqueue(pool, [None, "g", "absent", "g", None])
            with database(self.svc.activity_path) as db:
                db.execute("UPDATE task_display_leases SET expires_at=3600 WHERE lease_id=10")
                self.assertEqual(self.svc.display_counts("goldbach", 3601), INITIAL)
            release.release()
            current = {("g", "sha-g"): 1}
            for job, expected in zip(jobs, [current, current, {}, current, current]):
                result = job.result(10)
                self.assertEqual(result, expected)
                result.clear()
            self.assertEqual(calls[4:], [("goldbach", 3601, {None}), (*KEY, {None, "g", "absent"})])
            with database(self.svc.activity_path) as db:
                db.execute("UPDATE task_fences SET task_rev=2, status='closed' WHERE gap='g'")
            self.assertEqual(self.svc.display_counts(*KEY), {})

    def test_full_detail_batch_runs_before_later_arrivals(self):
        with self.saturated() as (pool, release, calls):
            gaps = ["g"] + [f"missing{i}" for i in range(15)]
            first = self.enqueue(pool, gaps)
            second = self.enqueue(pool, ["g", "g"])
            release.release()
            self.assertEqual([f.result(10) for f in first], [INITIAL] + [{}] * 15)
            self.assertEqual([f.result(10) for f in second], [INITIAL, INITIAL])
            self.assertEqual(calls[4:], [(*KEY, set(gaps)), (*KEY, {"g"})])

    def test_later_arrivals_never_join_an_open_read_transaction(self):
        with self.saturated() as (pool, release, _):
            first = self.enqueue(pool, ["g", None])
            reader = self.svc.activity_reader
            pinned, finish = Event(), Event()

            @contextmanager
            def hold_snapshot():
                with reader() as db:
                    yield db
                    pinned.set()
                    self.assertTrue(finish.wait(10))

            try:
                with patch.object(self.svc, "activity_reader", hold_snapshot):
                    release.release()
                    self.assertTrue(pinned.wait(10))
                    with database(self.svc.activity_path) as db:
                        db.execute("UPDATE task_display_leases SET expires_at=3600 WHERE lease_id=10")
                    later = self.enqueue(pool, ["g", None])
            finally:
                finish.set()
            self.assertEqual([f.result(10) for f in first], [INITIAL, INITIAL])
            self.assertEqual([f.result(10) for f in later], [{("g", "sha-g"): 1}] * 2)

    def test_queued_reads_reject_replaced_workspace_and_release_handles(self):
        other, parked = self.root.parent / "other", self.root.parent / "parked"
        other.mkdir()
        raw_copy(other)
        bootstrap(other)
        with self.saturated() as (pool, release, _):
            jobs = self.enqueue(pool, ["g", None])
            self.root.rename(parked)
            other.rename(self.root)
            release.release()
            for job in jobs:
                self.assertIsInstance(job.exception(10), LifecycleError)
            self.root.rename(other)
            parked.rename(self.root)
            self.assertEqual(self.svc.display_counts(*KEY), INITIAL)

    def test_failed_query_releases_slot_and_wakes_every_reader(self):
        with self.saturated() as (pool, release, _):
            jobs = self.enqueue(pool, ["g", None, "absent"])
            with database(self.svc.activity_path) as db:
                db.execute("ALTER TABLE task_display_leases RENAME TO disabled")
            release.release()
            for job in jobs:
                self.assertIsInstance(job.exception(10), sqlite3.OperationalError)
            with database(self.svc.activity_path) as db:
                db.execute("ALTER TABLE disabled RENAME TO task_display_leases")
            self.assertEqual(self.svc.display_counts(*KEY), INITIAL)

    def test_exiting_owner_cancels_followers_without_killing_their_threads(self):
        for phase in ("waiting", "reading"):
            with self.subTest(phase=phase), self.saturated() as (pool, release, _):
                wait_for = self.reads._ready.wait_for

                def exit_after_wake(predicate):
                    wait_for(predicate)
                    raise SystemExit()

                hook = (patch.object(self.reads._ready, "wait_for", exit_after_wake) if phase == "waiting"
                        else patch.object(self.svc, "_identity", side_effect=SystemExit()))
                with hook:
                    jobs = self.enqueue(pool, ["g", None, "absent"])
                    release.release()
                    self.assertCountEqual([type(job.exception(10)) for job in jobs],
                                          [SystemExit, CancelledError, CancelledError])
                self.assertEqual(self.svc.display_counts(*KEY), INITIAL)
