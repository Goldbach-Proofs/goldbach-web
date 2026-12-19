"""Desk writers must queue without occupying a PostgreSQL checkout."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web import core_postgres as core
from deploy.web.desk import three_db as adapter
from deploy.web.desk.three_db_lifecycle import ACTIVITY, CORE, LifecycleError

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy


class DeskWriterTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        self.path = self.work / CORE
        self.receipt = self.work / "workspace.json"

    def test_missing_files_are_never_created(self):
        with self.assertRaises(LifecycleError):
            with adapter.transaction(SimpleNamespace(core_path=self.path), "goldbach", write=True):
                self.fail("missing workspace accepted")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_sqlite_views_still_precede_writer_lock(self):
        raw_copy(self.work)
        bootstrap(self.work)
        desk = Desk.from_three_db(self.work, [], b"test")
        events = []
        original = adapter.scoped_connection
        lock = adapter.db_write_lock(self.path)

        def scoped(*args, **kwargs):
            scope = original(*args, **kwargs)
            events.append("views")
            return scope

        def acquire(path):
            events.append("lock")
            return lock

        with patch.object(adapter, "scoped_connection", scoped), patch.object(adapter, "db_write_lock", acquire):
            with desk.transaction():
                events.append("read")
            with desk.transaction(write=True):
                events.append("write")
        self.assertEqual(events, ["views", "read", "views", "lock", "write"])

    def test_queued_writer_rechecks_workspace_before_opening_either_backend(self):
        self.path.touch()
        (self.work / ACTIVITY).touch()
        doc = dict(postgres_schema="core_" + "a" * 32, workspace_id="test")
        for change in ("unbound", "preview", "backup"):
            with self.subTest(change=change):
                self.receipt.write_text(json.dumps(doc))

                @contextmanager
                def lock(path):
                    if change == "backup":
                        (self.work / "report.json").touch()
                    else:
                        replacement = dict(doc, postgres_preview=True) if change == "preview" else {}
                        self.receipt.write_text(json.dumps(replacement))
                    yield

                with patch.object(adapter, "db_write_lock", lock), patch.object(core, "_dsn") as dsn, \
                        patch.object(adapter.sqlite3, "connect") as sqlite, self.assertRaises(ValueError):
                    with adapter.transaction(SimpleNamespace(core_path=self.path), "goldbach", write=True):
                        self.fail("changed workspace accepted")
                dsn.assert_not_called()
                sqlite.assert_not_called()

    def postgres_desk(self):
        raw_copy(self.work)
        self.receipt.write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        creds = self.parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="1"))
        pg.PostgresFixture.configure_core(self, creds)
        core.close_pools()
        self.addCleanup(core.close_pools)
        desk = Desk.from_three_db(self.work, [], b"test")
        core.close_pools()
        return desk

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_waiting_desk_leaves_one_slot_available_to_moderation(self):
        desk = self.postgres_desk()
        lock = adapter.db_write_lock(desk.moderation_db)
        queued = Event()

        def acquire(path):
            self.assertEqual(path, self.path.resolve())
            queued.set()
            return lock

        def write():
            with desk.transaction(write=True) as conn:
                self.assertEqual(conn.desk_slug, desk.slug)

        with patch.object(adapter, "db_write_lock", acquire), ThreadPoolExecutor(1) as pool:
            with lock:
                pending = pool.submit(write)
                self.assertTrue(queued.wait(5))
                self.assertEqual((core.pool_stats() or {}).get("busy", 0), 0)
                desk.record_identity(23, "test", 100)
            pending.result(timeout=5)
        stats = core.pool_stats()
        self.assertEqual((stats["opened"], stats["reused"], stats["busy"], stats["timeouts"]), (1, 1, 0, 0))

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_checkout_scope_and_body_errors_release_lock_and_connection(self):
        desk = self.postgres_desk()
        lock = adapter.db_write_lock(self.path)

        def available():
            if not lock.acquire(timeout=1):
                return False
            lock.release()
            return True

        with ThreadPoolExecutor(1) as pool:
            with patch.object(core, "_open", side_effect=OSError), self.assertRaises(OSError):
                with desk.transaction(write=True):
                    self.fail("checkout unexpectedly succeeded")
            self.assertTrue(pool.submit(available).result())
            with self.assertRaisesRegex(ValueError, "Unknown desk"):
                with adapter.transaction(desk.three_db_lifecycle, "unknown", write=True):
                    self.fail("unknown desk accepted")
            self.assertTrue(pool.submit(available).result())
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with desk.transaction(write=True) as conn:
                    conn.execute("INSERT INTO verdicts VALUES(?,?,?)", (42, 1, b"{}"))
                    raise RuntimeError("abort")
            self.assertTrue(pool.submit(available).result())
        self.assertEqual(core.pool_stats()["busy"], 0)
        with lock, desk.transaction(write=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM verdicts WHERE run_id=42").fetchone()[0], 0)
