"""Lease checks must preserve actor identity and work with one pooled session."""
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy import reductions
from deploy.desk import Desk
from deploy.web import core_postgres as core
from deploy.web.desk import moderation
from deploy.web.desk.postgres_scope import PostgresDesk
from deploy.web.desk.protocol import fleet_pass
from deploy.web.desk.three_db_lifecycle import CORE

from tests.storage import test_postgres_core as pg
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, database, raw_copy


SECRET = b"synthetic-lease-secret"
NOW = 3600
SHA = reductions.digest("g")


class LeaseModerationTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        with database(self.work / CORE) as db:
            db.execute("UPDATE tasks SET statement_sha256=? WHERE id='g'", (SHA,))
            db.execute("UPDATE goldbach_leases SET statement_sha256=? WHERE desk='goldbach'", (SHA,))
            db.execute("INSERT INTO desk_sequences SELECT slug, 'goldbach_leases', 20 FROM desks")
            db.executemany("INSERT INTO actor_identities VALUES(?,?,?)",
                           [(101, "alice", 1), (111, "alice", 2), (112, "bob", 1)])
            db.executemany("INSERT INTO actor_bans VALUES(?,?,?,?,?,?)", [
                ("uid:101", 101, None, "previous owner", 1, None),
                ("uid:112", None, None, "uid key", 2, None),
                ("handle:bob", None, "bob", "temporary", 3, NOW + 1),
                ("legacy", 111, None, "expired", 1, NOW),
            ])
        self.receipt = self.work / "workspace.json"
        self.receipt.write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        self.addCleanup(moderation._invalidate_ban_cache, self.work / CORE)

    def open(self, *, postgres=False):
        if postgres:
            creds = self.parent / "creds"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds),
                                         GOLDBACH_PG_POOL_SIZE="1", GOLDBACH_PG_POOL_WAIT="0.25"))
            pg.PostgresFixture.configure_core(self, creds)
            core.close_pools()
            self.addCleanup(core.close_pools)
        self.desk = Desk.from_three_db(self.work, [dict(id="g", statement="g")], SECRET)

    def submit(self, number, handle, *, fleet=False):
        token = f"{number:043d}"
        digest = self.desk.token_hash(token)
        with self.desk.transaction(write=True) as conn:
            conn.execute("""INSERT INTO goldbach_leases
                (token_hash,gap,statement_sha256,handle,ip_key,claimed_at,expires_at,absolute_expires_at)
                VALUES (?,?,?,?,?,?,?,?)""", (digest, "g", SHA, handle, "ip", 1, NOW + 10, NOW + 100))
        body = dict(pr=number, head=f"{number:040x}", agent=dict(model="demo", harness="codex"))
        result = self.desk.update_lease("submit", body, "Bearer " + token, NOW,
                                        fleet=fleet_pass(SECRET, handle, NOW + 20) if fleet else None)
        with self.desk.transaction() as conn:
            row = conn.execute("SELECT github_uid,pr FROM goldbach_leases WHERE token_hash=?", (digest,)).fetchone()
        return result, tuple(row)

    def authorize(self, number, *, dry=False):
        body = dict(pr=number, head=f"{number:040x}", gap="g", handle="alice", statement_sha256=SHA,
                    run_id=number + 100, dry_run=dry)
        raw = json.dumps(body).encode()
        signature = "sha256=" + hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
        return self.desk.authorize(body, signature, raw, NOW)

    def check_leases(self):
        (status, _), lease = self.submit(1, "alice", fleet=True)
        self.assertEqual((status, lease), (200, (111, 1)))
        (status, _), lease = self.submit(2, "alice")
        self.assertEqual((status, lease), (200, (None, 2)))
        (status, ban), lease = self.submit(3, "bob", fleet=True)
        self.assertEqual((status, ban["reason"], ban["permanent"], lease), (403, "uid key", True, (None, None)))
        self.assertEqual(self.authorize(2, dry=True), (200, {"authorized": True}))
        self.assertEqual(self.authorize(2), (200, {"authorized": True}))
        with self.desk.transaction() as conn:
            row = conn.execute("SELECT github_uid,run_id FROM goldbach_leases WHERE pr=2").fetchone()
            self.assertEqual(tuple(row), (None, 102))

    def test_sqlite_preserves_existing_moderation_path(self):
        self.open()
        self.check_leases()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_cold_and_cached_one_slot_authorization(self):
        self.open(postgres=True)
        self.check_leases()
        self.assertIsNone(self.desk._cached_ban_rows(load=False))
        self.assertEqual(len(self.desk._cached_ban_rows()), 4)
        with patch.object(PostgresDesk, "lease_actor", side_effect=AssertionError("unexpected cache miss")):
            self.assertEqual(self.authorize(1, dry=True)[0], 200)
        self.assertEqual(self.authorize(2, dry=True)[0], 200)
        with self.desk.moderation_tx(write=True) as conn:
            conn.execute("INSERT INTO actor_bans VALUES('uid:111',111,NULL,'new',?,NULL)", (NOW,))
        moderation._invalidate_ban_cache(self.desk.moderation_db)
        self.assertEqual(self.authorize(2)[1]["error"], "account_banned")
        stats = core.pool_stats()
        self.assertEqual((stats["limit"], stats["busy"], stats["timeouts"]), (1, 0, 0))

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_changed_scope_and_closed_transaction_fail_before_reuse(self):
        import psycopg

        self.open(postgres=True)
        other = Desk.from_three_db(self.desk.three_db_lifecycle, [], SECRET, slug="erdos")
        with self.desk.transaction(write=True) as conn:
            with self.assertRaises(ValueError):
                conn.lease_actor(other, None, "alice")
            with patch.object(core, "_dsn", return_value="rotated"), self.assertRaises(ValueError):
                conn.lease_actor(self.desk, None, "alice")
            with patch.object(conn._db, "read_schema", "other"), self.assertRaises(ValueError):
                conn.lease_actor(self.desk, None, "alice")
            with closing(psycopg.connect(pg.TEST_DSN, autocommit=True)) as admin:
                admin.execute("SET lock_timeout='1s'")
                admin.execute(f"UPDATE {self.schema}.core_authority SET writable=false")
                try:
                    with self.assertRaisesRegex(ValueError, "scope changed"):
                        conn.lease_actor(self.desk, None, "alice")
                finally:
                    admin.execute(f"UPDATE {self.schema}.core_authority SET writable=true")
            conn.rollback()
            with self.assertRaises(ValueError):
                conn.lease_actor(self.desk, None, "alice")
        with self.assertRaises(ValueError):
            conn.lease_actor(self.desk, None, "alice")
        self.assertEqual(core.pool_stats()["busy"], 0)

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_unpooled_and_preview_keep_independent_read_only_checks(self):
        self.open(postgres=True)
        self.assertEqual(self.submit(1, "alice", fleet=True)[0][0], 200)
        core.close_pools()
        with patch.object(PostgresDesk, "lease_actor", side_effect=AssertionError("unexpected pooled read")):
            with patch.dict(os.environ, GOLDBACH_PG_POOL_SIZE="0"):
                self.assertEqual(self.authorize(1, dry=True)[0], 200)
            moderation._invalidate_ban_cache(self.desk.moderation_db)
            receipt = dict(json.loads(self.receipt.read_bytes()), postgres_preview=True)
            self.receipt.write_text(json.dumps(receipt))
            self.assertEqual(self.authorize(1, dry=True)[0], 200)
            with self.assertRaisesRegex(sqlite3.OperationalError, "25006"):
                self.authorize(1)
