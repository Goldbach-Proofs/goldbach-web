"""Check outbox work and replay order using the local two-file lifecycle fixture."""
from contextlib import nullcontext
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web.control_plane import bridge
from deploy.web.control_plane.three_db import TASK_EVENT, sync_task_fences
from deploy.web.desk.three_db_lifecycle import Lifecycle

from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


class OutboxReadTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        raw_copy(folder)
        bootstrap(folder)
        self.service = Lifecycle(folder)
        self.db = sqlite3.connect(self.service.core_path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.store = SimpleNamespace(_conn=self.db, _lock=RLock(), three_db_lifecycle=self.service)
        self.app = SimpleNamespace(DESKS={"goldbach": SimpleNamespace(three_db_lifecycle=self.service)})

    def test_polling_an_empty_queue_does_not_walk_acknowledged_history(self):
        self.db.execute("""WITH RECURSIVE numbers(n) AS (
            VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<4096
        ) INSERT INTO core_outbox(event_id,kind,payload_json,created_at,processed_at)
          SELECT 'done-'||n, ?, '{}', n, n FROM numbers""", (TASK_EVENT,))

        def work(fn):
            ticks = 0

            def count():
                nonlocal ticks
                ticks += 1
                return 0

            self.db.set_progress_handler(count, 100)
            try:
                fn()
            finally:
                self.db.set_progress_handler(None, 0)
            return ticks

        # Compare SQLite VM work, independent of host or disk speed. Freshly
        # migrated workspaces need not have any ANALYZE statistics yet.
        scan = work(lambda: self.db.execute(
            "SELECT seq FROM core_outbox NOT INDEXED WHERE processed_at IS NULL"
        ).fetchall())
        self.assertGreater(scan, 0)
        with patch.object(self.service, "_db", return_value=nullcontext(self.db)):
            for name, poll in (
                ("task fences", lambda: sync_task_fences(self.db, self.service)),
                ("lifecycle", self.service.recover),
                ("job receipts", lambda: bridge.recover_bound_jobs(self.app, self.store)),
            ):
                with self.subTest(poll=name):
                    self.assertLess(work(poll), scan // 2)

    def enqueue(self, event_id, kind, payload, retry):
        self.db.execute("""INSERT INTO core_outbox(event_id,kind,payload_json,created_at,next_retry_at)
                        VALUES(?,?,?,1,?)""", (event_id, kind, json.dumps(payload), retry))

    def test_fence_replay_keeps_sequence_even_when_acknowledgement_fails(self):
        for event_id, rev, retry in (("z-first", 2, 99), ("a-second", 3, 0)):
            self.enqueue(event_id, TASK_EVENT, {
                "gap": "g", "old_desk": "goldbach", "old_rev": rev - 1, "old_sha": "sha-g",
                "desk": "goldbach", "rev": rev, "sha": "sha-g", "status": "closed" if rev == 2 else "open",
            }, retry)

        def interrupted(point):
            if point == "platform.ack.before_commit":
                raise sqlite3.OperationalError("simulated lost acknowledgement")

        with patch.object(self.service, "_checkpoint", side_effect=interrupted):
            with self.assertRaisesRegex(sqlite3.OperationalError, "lost acknowledgement"):
                sync_task_fences(self.db, self.service)
        pending = "SELECT count(*) FROM core_outbox WHERE processed_at IS NULL"
        self.assertEqual(self.db.execute(pending).fetchone()[0], 2)
        sync_task_fences(self.db, self.service)
        self.assertEqual(self.db.execute(pending).fetchone()[0], 0)
        with database(self.service.activity_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM op_receipts").fetchone()[0], 2)
            self.assertEqual(db.execute(
                "SELECT task_rev,status FROM task_fences WHERE desk='goldbach' AND gap='g'"
            ).fetchone(), (3, "open"))

    def test_receipts_are_recovered_in_sequence_and_ignore_other_kinds(self):
        for job, retry in (("z", 99), ("a", 0), ("m", 1)):
            self.enqueue(job, bridge.RECEIPT_EVENT, {
                "job_id": job, "outcome": "accepted", "files": [], "bound": True,
            }, retry)
        self.enqueue("unrelated", TASK_EVENT, {}, 0)
        self.db.execute("UPDATE core_outbox SET processed_at=1 WHERE event_id='m'")
        with patch.object(bridge, "_sync_bound_job") as sync:
            bridge.recover_bound_jobs(self.app, self.store)
        self.assertEqual([call.args[2] for call in sync.call_args_list], ["z", "a"])

    def test_old_workspace_without_pending_index_still_recovers(self):
        self.db.execute("DROP INDEX core_outbox_pending")
        for desk, gap, event in (("goldbach", "g", "z"), ("erdos", "h", "a")):
            self.service.begin_close(desk, gap, event_id=event, expected_rev=1, now=1)
        self.db.execute("UPDATE core_outbox SET next_retry_at=99 WHERE event_id='z'")
        events = self.service.recover(now=3)
        self.assertEqual([event["event_id"] for event in events], ["z", "a"])
        self.assertEqual(self.service.recover(now=4), [])
        sync_task_fences(self.db, self.service)
        bridge.recover_bound_jobs(self.app, self.store)
