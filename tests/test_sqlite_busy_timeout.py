"""Regression tests for the read-only SQLite connection opened by research_status()."""

from contextlib import closing
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web import board as board_mod
from web.board import BoardCache, research_status

# The read-only connection now waits at most 5s for a writer (sqlite3's default, made
# explicit), so a short hold is enough to prove it waits instead of failing immediately,
# and a longer hold proves the wait is bounded.
LOCK_HOLD_SECONDS = 2.0
BLOCKED_CHECK_SECONDS = 1.5
# Windows gives up only after roughly 1.5-2x the busy timeout (~7.6s measured for 5s), so
# this bound stays generous while still failing a 30s (or unbounded) busy timeout.
GIVE_UP_TIMEOUT_SECONDS = 20.0
JOIN_TIMEOUT_SECONDS = 45.0


def create_db(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE public_reward_pools (
            target TEXT, version TEXT, points INTEGER, opener_handle TEXT,
            opened_at INTEGER, closes_at INTEGER, finalized_at INTEGER
        )""")
        conn.commit()


class FakeDesk:
    """Minimal hashable stand-in for the desk object research_status() reads from."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.refutation_targets = {}
        self.statement_hashes = {}

    def annotate_verdicts(self, records, conn):
        return None

    def research_gaps(self, conn, gap_id=None):
        return iter(())

    def resolution_group(self, settled):
        return frozenset()

    def points(self, gap, now, conn=None):
        return 1

    def public_status(self):
        return {
            "rankings": {"all_time": [], "hour": []},
            "agent_rankings": {},
        }


def make_app_desk(db_path):
    desk = FakeDesk(db_path)
    app = SimpleNamespace(
        DESK=desk,
        DESKS={"goldbach": desk},
        BOARD_CACHE=BoardCache(),
        RELEASE_SHA="0" * 40,
        GOLDBACH_CATALOGUE={"tracks": []},
        TASK_ROUTE={},
        ZHIHU=SimpleNamespace(public_profiles=lambda handles: {}),
    )
    return app, desk


class RecordingConnection:
    def __init__(self, conn, statements):
        self._conn = conn
        self._statements = statements

    def execute(self, sql, *args, **kwargs):
        self._statements.append(sql)
        return self._conn.execute(sql, *args, **kwargs)

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class RecordingSqlite3:
    def __init__(self, real, calls):
        self._real = real
        self._calls = calls

    def __getattr__(self, name):
        return getattr(self._real, name)

    def connect(self, *args, **kwargs):
        conn = self._real.connect(*args, **kwargs)
        call = {"args": args, "kwargs": kwargs, "statements": []}
        self._calls.append(call)
        return RecordingConnection(conn, call["statements"])


class ResearchStatusConnectionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "verdicts.sqlite3"
        create_db(self.db)

    def test_readonly_connection_passes_timeout_and_sets_busy_pragma_before_begin(self):
        app, desk = make_app_desk(self.db)
        calls = []
        with patch.object(board_mod, "sqlite3", RecordingSqlite3(sqlite3, calls)):
            data = research_status(app, desk)
        self.assertEqual(data["counts"]["published"], 0)
        self.assertEqual(len(calls), 1, f"expected exactly one connection, got {len(calls)}")
        call = calls[0]
        self.assertTrue(call["args"][0].endswith("?mode=ro"), call["args"])
        self.assertTrue(call["kwargs"].get("uri"), call["kwargs"])
        self.assertEqual(call["kwargs"].get("timeout"), 5, call["kwargs"])
        statements = call["statements"]
        self.assertIn("PRAGMA busy_timeout=5000", statements)
        self.assertIn("BEGIN", statements)
        self.assertLess(
            statements.index("PRAGMA busy_timeout=5000"),
            statements.index("BEGIN"),
            f"PRAGMA must run outside the transaction, got {statements[:3]}",
        )

    def test_readonly_read_waits_for_an_exclusive_writer_instead_of_failing(self):
        app, desk = make_app_desk(self.db)
        writer = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN EXCLUSIVE")

        outcome = {}
        started = threading.Event()

        def worker():
            started.set()
            try:
                outcome["data"] = research_status(app, desk)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.addCleanup(thread.join, JOIN_TIMEOUT_SECONDS)
        self.assertTrue(started.wait(10), "worker thread never started")
        try:
            time.sleep(BLOCKED_CHECK_SECONDS)
            self.assertTrue(thread.is_alive(), f"read must wait for the writer, got {outcome}")
            self.assertNotIn("error", outcome, f"read gave up too early: {outcome.get('error')}")
            time.sleep(LOCK_HOLD_SECONDS - BLOCKED_CHECK_SECONDS)
            self.assertTrue(thread.is_alive(), f"read must still wait for the writer, got {outcome}")
            self.assertNotIn("error", outcome, f"read gave up too early: {outcome.get('error')}")
        finally:
            writer.execute("ROLLBACK")
            writer.close()
        thread.join(JOIN_TIMEOUT_SECONDS)
        self.assertFalse(thread.is_alive(), f"read did not finish after the lock was released: {outcome}")
        self.assertNotIn("error", outcome, f"read failed after the lock was released: {outcome.get('error')}")
        self.assertIn("gaps", outcome["data"])

    def test_readonly_read_gives_up_while_the_writer_keeps_the_lock(self):
        app, desk = make_app_desk(self.db)
        writer = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN EXCLUSIVE")

        outcome = {}
        started = threading.Event()

        def worker():
            started.set()
            try:
                outcome["data"] = research_status(app, desk)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.addCleanup(thread.join, JOIN_TIMEOUT_SECONDS)
        self.assertTrue(started.wait(10), "worker thread never started")
        try:
            thread.join(GIVE_UP_TIMEOUT_SECONDS)
            self.assertFalse(
                thread.is_alive(),
                f"read must give up on a permanently locked database, got {outcome}",
            )
        finally:
            writer.execute("ROLLBACK")
            writer.close()
        error = outcome.get("error")
        self.assertIsNotNone(error, "read succeeded while the writer still held the lock")
        self.assertIsInstance(error, sqlite3.OperationalError, f"unexpected error: {error!r}")
        self.assertIn("database is locked", str(error).lower())


if __name__ == "__main__":
    unittest.main()
