"""Bounded checkout and PostgreSQL session isolation, using only a disposable test DB."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest
from unittest.mock import patch
import uuid

from deploy.web import core_postgres as core
from deploy.web.core_pool import SessionPool
from deploy.web.desk.postgres_scope import PostgresDesk
from deploy.web.desk.three_db import _TABLES, _VIEWS


class CapacityTests(unittest.TestCase):
    def test_atomic_credential_and_receipt_rotation(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(root)))
        self.addCleanup(core.close_pools)
        for name in ("old", "new"):
            temp = root / "replacement"
            temp.write_text(name)
            temp.replace(root / "core-postgres")
            temp.write_text(json.dumps(dict(postgres_schema="core_" + "a" * 32, workspace_id=name)))
            temp.replace(root / "workspace.json")
            self.assertEqual(core.binding(root / "goldbach.sqlite3")[1], name)
            self.assertEqual(core._dsn(), name)

    def test_failed_open_timeout_and_shutdown(self):
        pool = SessionPool(1, .01, 60, 600)
        self.addCleanup(pool.close)
        with self.assertRaises(OSError):
            pool.checkout((), self.fail_connect, None)
        self.assertEqual(pool.stats()["busy"], 0)
        pool.checkout((), object, None)
        with self.assertRaisesRegex(sqlite3.OperationalError, "timed out"):
            pool.checkout((), object, None)
        self.assertEqual(pool.stats()["timeouts"], 1)
        pool.close()
        with self.assertRaisesRegex(sqlite3.OperationalError, "closed"):
            pool.checkout((), object, None)

    @staticmethod
    def fail_connect():
        raise OSError("offline")


TEST_DSN = os.environ.get("GOLDBACH_TEST_POSTGRES")


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresPoolTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.admin = self.enterContext(closing(psycopg.connect(TEST_DSN, autocommit=True)))
        self.schema = schema = "core_" + uuid.uuid4().hex
        scope = "scope_" + schema[5:]
        for name in (schema, scope):
            self.admin.execute(f"CREATE SCHEMA {name}")
            self.addCleanup(self.admin.execute, f"DROP SCHEMA {name} CASCADE")
        self.admin.execute(f"CREATE TABLE {schema}.lifecycle_workspace AS "
                           "SELECT 'desk.lifecycle.v1' AS protocol, 'test' AS workspace_id")
        self.admin.execute(f"CREATE TABLE {schema}.core_authority AS SELECT true AS singleton, true AS writable")
        self.admin.execute(f"CREATE TABLE {schema}.desks AS SELECT unnest(ARRAY['alpha','beta']) AS slug")
        for name in _TABLES | _VIEWS:
            self.admin.execute(f"CREATE VIEW {scope}.{name} AS SELECT slug FROM {schema}.desks "
                               "WHERE slug=current_setting('goldbach.desk')")
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "goldbach.sqlite3"
        self.receipt = root / "workspace.json"
        self.doc = dict(postgres_schema=schema, workspace_id="test")
        self.receipt.write_text(json.dumps(self.doc))
        (root / "core-postgres").write_text(TEST_DSN)
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(root),
                                     GOLDBACH_PG_POOL_SIZE="4", GOLDBACH_PG_POOL_WAIT="5"))
        core.close_pools()
        self.addCleanup(core.close_pools)

    def connect(self, **options):
        return core.connect(self.path, pooled=True, **options)

    def test_scope_binding_validates_desk_and_resets_search_path(self):
        import psycopg
        scope = "scope_" + self.schema.removeprefix("core_")
        base_path = [self.schema, "pg_catalog"]
        settings = "SELECT current_schemas(false), current_setting('goldbach.desk', true)"
        with closing(self.connect(read_only=True)) as first:
            pg = first.pg
            alpha = PostgresDesk(first, "alpha", False)
            self.assertEqual(pg.execute(settings).fetchone(), ([scope, *base_path], "alpha"))
            self.assertEqual(alpha.execute("SELECT slug FROM verdicts").fetchone()[0], "alpha")
        with closing(self.connect(read_only=True)) as second:
            self.assertIs(pg, second.pg)
            before = pg.execute(settings).fetchone()
            self.assertEqual(before[0], base_path)
            self.assertNotEqual(before[1], "alpha")
            with self.assertRaisesRegex(ValueError, "Unknown desk"):
                PostgresDesk(second, "missing", False)
            with self.assertRaisesRegex(ValueError, "Invalid desk slug"):
                PostgresDesk(second, "invalid!", False)
            self.assertEqual(second.read_schema, self.schema)
            self.assertEqual(pg.execute(settings).fetchone(), before)

            # The projection is already cached, so binding a new desk takes one statement.
            execute = psycopg.Cursor.execute
            with patch.object(psycopg.Cursor, "execute", autospec=True, side_effect=execute) as calls:
                beta = PostgresDesk(second, "beta", False)
            calls.assert_called_once()
            self.assertIs(alpha.model_fields, beta.model_fields)
            self.assertEqual(pg.execute(settings).fetchone(), ([scope, *base_path], "beta"))
            self.assertEqual(beta.execute("SELECT slug FROM verdicts").fetchone()[0], "beta")

    def test_desk_reuse_metadata_and_transaction_cleanup(self):
        import psycopg
        with closing(self.connect()) as first:
            pg = first.pg
            old_cursor = first.cursor()
            alpha = PostgresDesk(first, "alpha", True)
            self.assertEqual(alpha.execute("SELECT slug FROM verdicts").fetchone()[0], "alpha")
            pg.execute("SET goldbach.platform_writer TO 'on'")
            pg.execute("SET lock_timeout TO '1ms'")
            pg.execute("BEGIN")
            pg.execute(f"DELETE FROM {self.schema}.desks")
            with self.assertRaises(psycopg.Error):
                pg.execute("SELECT 1/0")
        with closing(self.connect()) as second:
            self.assertIs(pg, second.pg)
            first.close()
            with self.assertRaises(sqlite3.ProgrammingError):
                old_cursor.execute("SELECT 1")
            self.assertEqual(pg.execute("SHOW lock_timeout").fetchone()[0], "10s")
            self.assertNotEqual(pg.execute("SHOW goldbach.platform_writer").fetchone()[0], "on")
            self.assertNotEqual(pg.execute("SHOW goldbach.desk").fetchone()[0], "alpha")
            beta = PostgresDesk(second, "beta", True)
            self.assertIs(alpha.model_fields, beta.model_fields)
            self.assertEqual(beta.execute("SELECT slug FROM verdicts").fetchone()[0], "beta")

    def test_retirement_preview_and_platform(self):
        with closing(self.connect()) as db:
            writer = db.pg
        with closing(self.connect(platform=True)) as db:
            self.assertIsNot(db.pg, writer)
            self.assertEqual(db.pg.execute("SHOW goldbach.platform_writer").fetchone()[0], "on")
        with closing(self.connect(read_only=True)) as db:
            self.assertIsNot(db.pg, writer)
            reader = db.pg
            self.assertEqual(db.pg.execute("SHOW transaction_read_only").fetchone()[0], "on")
        self.admin.execute(f"UPDATE {self.schema}.core_authority SET writable=false")
        with self.assertRaisesRegex(ValueError, "retired"):
            self.connect()
        self.assertTrue(writer.closed)
        self.assertTrue(reader.closed)
        self.assertIsNone(core.pool_stats())
        self.receipt.write_text(json.dumps(dict(self.doc, postgres_preview=True)))
        with closing(self.connect()) as db:
            self.assertEqual(db.pg.execute("SHOW transaction_read_only").fetchone()[0], "on")
            preview = db.pg
        self.assertTrue(preview.closed)

    def test_disconnected_idle_session_and_drain(self):
        with closing(self.connect()) as db:
            old = db.pg
        self.admin.execute("SELECT pg_terminate_backend(%s, 2000)", (old.info.backend_pid,))
        with closing(self.connect()) as db:
            active = db.pg
            self.assertIsNot(active, old)
            self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
            core.close_pools()
            self.assertFalse(active.closed)
        self.assertTrue(active.closed)

    def test_workspace_change_during_checkout(self):
        with closing(self.connect()) as db:
            old = db.pg
        validate = core._validate

        def switch(*args):
            validate(*args)
            self.receipt.write_text(json.dumps(dict(self.doc, postgres_preview=True)))

        with patch.object(core, "_validate", side_effect=switch):
            with self.assertRaisesRegex(ValueError, "changed during"):
                self.connect()
        self.assertTrue(old.closed)
        self.assertIsNone(core.pool_stats())

    def test_concurrent_checkout_and_drain(self):
        barrier = Barrier(32, timeout=10)

        def read(i):
            barrier.wait()
            desk = ("alpha", "beta")[i % 2]
            with closing(self.connect(read_only=True)) as db:
                scope = PostgresDesk(db, desk, False)
                self.assertEqual(scope.execute("SELECT slug FROM verdicts").fetchone()[0], desk)
                return db.pg

        with ThreadPoolExecutor(32) as workers:
            sessions = list(workers.map(read, range(32)))
        self.assertLessEqual(len(set(map(id, sessions))), 4)
        stats = core.pool_stats()
        self.assertGreaterEqual(stats["reused"], 28)
        self.assertEqual(stats["opened"] + stats["reused"], 32)
        self.assertEqual((stats["busy"], stats["timeouts"]), (0, 0))
        self.assertNotIn(self.schema, json.dumps(stats))
        core.close_pools()
        self.assertTrue(all(pg.closed for pg in sessions))

    def test_idle_expiry_and_disable(self):
        with patch.dict(os.environ, GOLDBACH_PG_POOL_IDLE="0.05"):
            with closing(self.connect()) as db:
                pg = db.pg
            deadline = time.monotonic() + 2
            while not pg.closed and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(pg.closed)
        core.close_pools()
        with patch.dict(os.environ, GOLDBACH_PG_POOL_SIZE="0"):
            with closing(self.connect()) as db:
                pg = db.pg
            self.assertTrue(pg.closed)
