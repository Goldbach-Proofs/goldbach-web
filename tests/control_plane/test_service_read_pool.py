"""Read-only service requests share PostgreSQL sockets without caching access decisions."""
from tests import DEPLOY
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from deploy import donations
from deploy.web import core_postgres as core
from deploy.web.control_plane.console import services
from deploy.web.three_db_guard import connect_service

with patch.object(sys, "path", [str(DEPLOY), *sys.path]):
    from deploy import zhihu_oauth as oauth


TEST_DSN = os.environ.get("GOLDBACH_TEST_POSTGRES")


class ServiceReadTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "goldbach.sqlite3"
        self.path.touch()
        self.receipt = root / "workspace.json"
        self.receipt.write_text("{}")
        self.enterContext(patch.dict(os.environ, WEB_ENV="local", CREDENTIALS_DIRECTORY=str(root),
                                     GOLDBACH_PG_POOL_SIZE="1"))
        self.site = oauth.ZhihuOAuth(self.path, {"app_id": "test", "app_key": "test"}, prepared=True)
        self.headers = {"Host": next(iter(oauth.CANONICAL_HOSTS)), "Cookie": oauth.COOKIE + "=fixture"}
        self.app = SimpleNamespace(DESKS={}, donations=donations, ZHIHU=self.site, WORKBENCH_WINDOW=180)
        core.close_pools()

    def seed(self, db):
        db.execute("CREATE TABLE site_admins(subject TEXT)")
        db.execute("CREATE TABLE sessions(sid TEXT, subject TEXT, expires BIGINT)")
        db.execute("CREATE TABLE afdian_orders(confirmed INTEGER, status INTEGER, total_cents INTEGER)")
        db.execute("CREATE TABLE afdian_sponsors(id INTEGER)")
        db.execute("CREATE TABLE afdian_sync(key TEXT, value TEXT)")
        db.execute("INSERT INTO site_admins VALUES('admin')")
        db.execute(f"INSERT INTO sessions VALUES('{oauth.digest('fixture')}', 'admin', {int(time.time()) + 3600})")

    def check_access(self, db):
        self.assertTrue(self.site.is_site_admin(self.headers))
        self.assertEqual(services(self.app)["donations"]["orders"], 0)
        db.execute("DELETE FROM site_admins")
        self.assertFalse(self.site.is_site_admin(self.headers))
        db.execute("INSERT INTO site_admins VALUES('admin')")
        db.execute("UPDATE sessions SET expires=0")
        self.assertFalse(self.site.is_site_admin(self.headers))
        db.execute(f"UPDATE sessions SET expires={int(time.time()) + 3600}")
        db.execute("INSERT INTO afdian_orders VALUES(0, 0, 1)")
        self.assertTrue(self.site.is_site_admin(self.headers))
        self.assertEqual(services(self.app)["donations"]["pending"], 1)

    def test_sqlite_preserves_access_and_read_only_mode(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            self.seed(db)
            self.check_access(db)
        self.assertIsNone(core.pool_stats())
        with closing(connect_service(self.path, read_only=True, pooled_read=True)) as reader:
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("DELETE FROM sessions")

    @unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
    def test_one_reader_revalidates_authority_on_checkout_and_open(self):
        import psycopg
        admin = self.enterContext(closing(psycopg.connect(TEST_DSN, autocommit=True)))
        schema = "core_" + uuid.uuid4().hex
        admin.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        self.addCleanup(core.close_pools)
        admin.execute(f"SET search_path={schema},pg_catalog")
        admin.execute("CREATE TABLE lifecycle_workspace AS SELECT 'desk.lifecycle.v1' AS protocol, 'test' AS workspace_id")
        admin.execute("CREATE TABLE core_authority AS SELECT true AS singleton, true AS writable")
        self.seed(admin)
        doc = dict(postgres_schema=schema, workspace_id="test")
        self.receipt.write_text(json.dumps(doc))
        (self.path.parent / "core-postgres").write_text(TEST_DSN)
        with closing(core.connect(self.path, read_only=True, pooled=True)) as db:
            reader = db.pg
        self.check_access(admin)
        stats = core.pool_stats()
        self.assertEqual((stats["opened"], stats["reused"], stats["busy"]), (1, 6, 0))
        with closing(connect_service(self.path, pooled_read=True)) as db:
            self.assertIs(db.pg, reader)
            self.assertEqual(reader.execute("SHOW transaction_read_only").fetchone()[0], "on")
        with closing(connect_service(self.path, read_only=True)) as db:
            operator = db.pg
            self.assertIsNot(operator, reader)
        self.assertTrue(operator.closed)

        admin.execute("UPDATE core_authority SET writable=false")
        self.assertEqual(services(self.app)["donations"]["orders"], 1)
        for condition, size in (("reused", "1"), ("new", "1"), ("disabled", "0")):
            with self.subTest(pool=condition), patch.dict(os.environ, GOLDBACH_PG_POOL_SIZE=size):
                with self.assertRaisesRegex(ValueError, "retired"):
                    self.site.is_site_admin(self.headers)
                self.assertIsNone(core.pool_stats())
        self.assertTrue(reader.closed)
        self.receipt.write_text(json.dumps(dict(doc, postgres_preview=True)))
        self.assertTrue(self.site.is_site_admin(self.headers))
        self.assertIsNone(core.pool_stats())
