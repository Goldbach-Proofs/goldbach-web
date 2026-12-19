"""Pending counts share a committed snapshot across desks without holding the platform writer."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from deploy.web import board, core_postgres as core
from deploy.web.control_plane.store import PlatformStore
from deploy.web.control_plane.three_db import callback_reader

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy

requires_pg = unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")


class PendingReadTests(unittest.TestCase):
    def start(self, *, postgres=True):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        if postgres:
            creds = self.parent / "creds"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds),
                                         GOLDBACH_PG_POOL_SIZE="1", GOLDBACH_PG_POOL_WAIT="0"))
            pg.PostgresFixture.configure_core(self, creds)
            core.close_pools()
            self.addCleanup(core.close_pools)
        store = self.enterContext(closing(PlatformStore(self.parent / "vault", three_db_dir=self.work)))
        with store._tx():
            store._conn.execute("INSERT INTO actors(id,handle,created_at) VALUES(1,'worker',1)")
            store._conn.executemany("""
                INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
                                        bundle_sha256,file_count,total_bytes,files_json,state,created_at)
                VALUES(?,?,?,'prove','m','m.lean',1,'worker','sha',1,1,'[]','queued',1)
            """, [("s1", "goldbach", "g"), ("s2", "erdos", "h"), ("s3", "goldbach", "g")])
            store._conn.execute("""
                INSERT INTO jobs(id,kind,desk,target_id,payload_json,created_at)
                VALUES('j1','assembly','goldbach','s1','{"desk_submission_id":"ignored"}',1),
                      ('j2','verify','goldbach','s1','{"desk_submission_id":""}',1),
                      ('j3','verify','goldbach','s3','{}',1),
                      ('j4','verify','goldbach','s3','{"desk_submission_id":"linked"}',2)
            """)
        return store

    def test_sqlite_and_callback_keep_their_original_connection(self):
        store = self.start(postgres=False)
        with patch.object(store, "_read_core", side_effect=AssertionError("unexpected checkout")):
            self.assertEqual(store.pending_v3_only_counts("goldbach"), {"g": 1})
            with store._tx():
                store._conn.execute("UPDATE submissions SET state='cancelled' WHERE id='s1'")
                self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
            self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
        with callback_reader(self.work) as reader:
            self.assertEqual(reader.pending_v3_only_counts("erdos"), {"h": 1})
            self.assertEqual(reader.pending_v3_only_counts("goldbach"), {})

    @requires_pg
    def test_one_checkout_for_cold_desks_and_nested_reads_follow_rollback(self):
        store = self.start()
        start = Barrier(8, timeout=10)

        def read(slug):
            start.wait()
            return store.pending_v3_only_counts(slug)

        with ThreadPoolExecutor(8) as pool, patch.object(store, "_read_core", wraps=store._read_core) as reader:
            with self.assertRaisesRegex(RuntimeError, "undo"):
                with store._tx():
                    store._conn.execute("UPDATE submissions SET state='cancelled' WHERE id='s1'")
                    self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
                    self.assertIsNone(store._pending_counts_cache)
                    requests = [pool.submit(read, desk) for desk in ("goldbach", "erdos") * 4]
                    results = [f.result(timeout=10) for f in requests]
                    self.assertEqual(results, [{"g": 1}, {"h": 1}] * 4)
                    self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
                    raise RuntimeError("undo")
            results[0].clear()
            self.assertEqual(store.pending_v3_only_counts("goldbach"), {"g": 1})
            reader.assert_called_once()
        self.assertEqual(core.pool_stats()["timeouts"], 0)
        with callback_reader(self.work) as callback:
            self.assertEqual(callback.pending_v3_only_counts("goldbach"), {"g": 1})

    @requires_pg
    def test_writer_can_reenter_during_read_and_old_counts_do_not_survive_commit(self):
        store = self.start()
        original = store._read_core
        ready, resume = Event(), Event()

        @contextmanager
        def pause():
            with original() as db:
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
                yield db
                ready.set()
                self.assertTrue(resume.wait(10))

        with ThreadPoolExecutor(1) as pool, patch.object(store, "_read_core", pause):
            request = pool.submit(store.pending_v3_only_counts, "goldbach")
            try:
                self.assertTrue(ready.wait(5))
                self.assertEqual(core.pool_stats()["busy"], 1)
                with store._tx():
                    store._conn.execute("UPDATE submissions SET state='cancelled' WHERE id='s1'")
                    self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
            finally:
                resume.set()
            self.assertEqual(request.result(timeout=5), {"g": 1})
        self.assertIsNone(store._pending_counts_cache)
        self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
        self.assertEqual(core.pool_stats()["timeouts"], 0)

    @requires_pg
    def test_commit_between_epoch_check_and_publication_cannot_restore_stale_counts(self):
        store = self.start()
        ready, resume = Event(), Event()
        assign = PlatformStore.__setattr__

        def pause(obj, key, value):
            if obj is store and key == "_pending_counts_cache" and value is not None:
                ready.set()
                self.assertTrue(resume.wait(10))
            assign(obj, key, value)

        with ThreadPoolExecutor(1) as pool, patch.object(PlatformStore, "__setattr__", pause):
            request = pool.submit(store.pending_v3_only_counts, "goldbach")
            try:
                self.assertTrue(ready.wait(5))
                with store._tx():
                    store._conn.execute("UPDATE submissions SET state='cancelled' WHERE id='s1'")
            finally:
                resume.set()
            self.assertEqual(request.result(timeout=5), {"g": 1})
        self.assertEqual(store.pending_v3_only_counts("goldbach"), {})

    @requires_pg
    def test_failed_query_releases_slot_and_allows_board_refresh(self):
        store = self.start()
        execute = core.Cursor.execute
        sessions = []

        def fail_once(cursor, sql, args=()):
            if "FROM submissions s" in sql:
                sessions.append(cursor.db.pg)
                if len(sessions) == 1:
                    return execute(cursor, "SELECT 1/0")
            return execute(cursor, sql, args)

        class Desk:
            def transaction(self):
                return store._read_core()

            def claim_counts(self, db, now):
                return {"g": (1, 2)}

            def external_pending_fn(self):
                return store.pending_v3_only_counts("goldbach")

        with patch.object(core.Cursor, "execute", fail_once):
            with self.assertRaisesRegex(sqlite3.OperationalError, "22012"):
                store.pending_v3_only_counts("goldbach")
            self.assertIsNone(store._pending_counts_cache)
            self.assertEqual(core.pool_stats()["busy"], 0)
            self.assertEqual(board.desk_claim_counts(board.BoardCache(), Desk()), {"g": (1, 3)})
        self.assertEqual(len(sessions), 2)
        self.assertIs(sessions[0], sessions[1])
        self.assertEqual(core.pool_stats()["timeouts"], 0)
