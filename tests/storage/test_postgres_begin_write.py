"""PostgreSQL writer acquisition, transaction recovery and authorization order."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, PropertyMock, call, patch
import uuid

from deploy.web import core_postgres
from deploy.web.core_pool import SessionPool
from deploy.web.core_postgres import Connection


@patch.object(core_postgres, "_begin_write_statement")
class BeginWriteTests(unittest.TestCase):
    def test_cleanup_error_does_not_mask_the_lock_failure(self, statement):
        pg = Mock()
        error = RuntimeError("lock failed")
        pg.execute.side_effect = [error, OSError("connection lost")]
        conn = Connection(pg, "unused", ("test", "test"), False)
        with patch.object(Connection, "in_transaction", new_callable=PropertyMock, side_effect=[False, True]):
            with self.assertRaises(RuntimeError) as caught:
                conn.begin_write()
        self.assertIs(caught.exception, error)
        statement.assert_called_once_with("test")
        self.assertEqual(pg.execute.call_args_list, [call(statement.return_value, prepare=False), call("ROLLBACK")])

    def test_failed_begin_on_idle_session_does_not_issue_rollback(self, statement):
        pg = Mock()
        pg.execute.side_effect = OSError("BEGIN failed")
        conn = Connection(pg, "unused", ("test", "test"), False)
        with patch.object(Connection, "in_transaction", False):
            with self.assertRaises(OSError):
                conn.begin_write()
        statement.assert_called_once_with("test")
        pg.execute.assert_called_once_with(statement.return_value, prepare=False)


TEST_DSN = os.environ.get("GOLDBACH_TEST_POSTGRES")


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresWriterTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.target = ("core_" + uuid.uuid4().hex, "test")
        self.blocker = self.enterContext(closing(Connection(self.open_pg(), "unused", self.target, False)))
        self.blocker.execute("BEGIN IMMEDIATE")

    @staticmethod
    def open_pg():
        import psycopg
        return psycopg.connect(TEST_DSN, autocommit=True)

    def test_repeated_writes_only_lock_their_own_schema(self):
        other = ("core_" + uuid.uuid4().hex, "test")
        probe = "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))"
        with closing(Connection(self.open_pg(), "unused", other, False)) as conn:
            conn.pg.execute("SET lock_timeout='100ms'")
            for _ in range(8):  # Pass psycopg's default prepare threshold.
                conn.execute("BEGIN IMMEDIATE")
                self.assertFalse(self.blocker.pg.execute(probe, (other[0],)).fetchone()[0])
                conn.commit()
            self.assertTrue(self.blocker.pg.execute(probe, (other[0],)).fetchone()[0])

    def test_same_connection_can_read_write_and_return_to_pool(self):
        pool = SessionPool(1, 1, 60, 600)
        self.addCleanup(pool.close)

        def checkout():
            session = pool.checkout(self.target, self.open_pg, lambda pg: not pg.closed)
            return Connection(session.pg, "unused", self.target, False, pool, session)

        with closing(checkout()) as conn:
            pg = conn.pg
            pg.execute("SET lock_timeout='100ms'")
            conn.execute("CREATE TEMP TABLE writer_test (n int)")
            with self.assertRaisesRegex(sqlite3.OperationalError, "55P03"):
                conn.execute("BEGIN IMMEDIATE")
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT count(*) FROM writer_test").fetchone()[0], 0)
            self.blocker.rollback()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO writer_test VALUES (1)")
            conn.commit()
            self.assertEqual(conn.execute("SELECT n FROM writer_test").fetchone()[0], 1)
        with closing(checkout()) as reused:
            self.assertIs(reused.pg, pg)
            self.assertFalse(reused.in_transaction)
            reused.execute("BEGIN IMMEDIATE")
            reused.rollback()
        self.assertEqual(pool.stats()["busy"], 0)

    def test_implicit_write_timeout_does_not_replay_the_insert(self):
        with closing(Connection(self.open_pg(), "unused", self.target, True)) as conn:
            conn.pg.execute("SET lock_timeout='100ms'")
            conn.execute("CREATE TEMP TABLE writer_test (n int)")
            with self.assertRaisesRegex(sqlite3.OperationalError, "55P03"):
                conn.execute("INSERT INTO writer_test VALUES (1)")
            self.assertFalse(conn.in_transaction)
            self.blocker.rollback()
            conn.execute("INSERT INTO writer_test VALUES (2)")
            conn.commit()
            self.assertEqual([r[0] for r in conn.execute("SELECT n FROM writer_test")], [2])

    def test_existing_transaction_remains_recoverable_by_caller(self):
        with closing(Connection(self.open_pg(), "unused", self.target, False)) as conn:
            conn.pg.execute("SET lock_timeout='100ms'")
            conn.execute("BEGIN")
            conn.execute("CREATE TEMP TABLE writer_test AS SELECT 1 AS n")
            conn.execute("SAVEPOINT caller")
            with self.assertRaisesRegex(sqlite3.OperationalError, "55P03"):
                conn.execute("BEGIN IMMEDIATE")
            self.assertTrue(conn.in_transaction)
            conn.execute("ROLLBACK TO SAVEPOINT caller")
            self.assertEqual(conn.execute("SELECT n FROM writer_test").fetchone()[0], 1)
            conn.rollback()


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresAuthorizationTests(unittest.TestCase):
    def test_waiting_authentication_sees_the_revocation_that_releases_the_lock(self):
        from deploy.web.control_plane.store import PlatformStore, StoreError
        from tests.storage.test_postgres_core import PostgresFixture
        from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy

        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work, creds = self.parent / "work", self.parent / "creds"
        self.work.mkdir()
        creds.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
        PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)
        store = self.enterContext(closing(PlatformStore(self.parent / "vault", three_db_dir=self.work)))
        token = store.issue_token("reader", ["submit"])
        pid = store._conn.pg.info.backend_pid
        waiting = "SELECT 1 FROM pg_locks WHERE pid=%s AND locktype='advisory' AND NOT granted"
        with ThreadPoolExecutor(1) as worker:
            with store.three_db_lifecycle._db(store.three_db_lifecycle.core_path, "revoke") as writer:
                writer.execute("UPDATE api_tokens SET revoked_at=1 WHERE id=?", (token["token_id"],))
                pending = worker.submit(store.authenticate_token, token["token"])
                deadline = time.monotonic() + 5
                while not writer.pg.execute(waiting, (pid,)).fetchone():
                    self.assertFalse(pending.done())
                    self.assertLess(time.monotonic(), deadline, "authentication never queued on the writer lock")
                    time.sleep(0.01)
            with self.assertRaises(StoreError) as caught:
                pending.result(timeout=5)
        self.assertEqual(caught.exception.code, "token_revoked")
        self.assertFalse(store._conn.in_transaction)
        row = store._conn.execute("SELECT last_used_at FROM api_tokens WHERE id=?", (token["token_id"],)).fetchone()
        self.assertIsNone(row[0])
