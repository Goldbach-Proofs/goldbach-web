"""The HTTP and local token managers must agree on the last active super administrator."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web import core_postgres
from deploy.web.control_plane.local_tokens import TokenOps
from deploy.web.control_plane.store import PlatformStore, StoreError

from tests.storage.test_postgres_core import PostgresFixture, TEST_DSN
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy


class SuperAdminTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))

    def test_sql_excludes_unrelated_tokens_before_fetching_scopes(self):
        store = PlatformStore(self.parent / "vault")
        self.addCleanup(store.close)
        store.issue_token("ordinary", ["admin"])
        root = store.issue_token("root", ["super_admin"])
        db = store._conn
        statements = []
        db.set_trace_callback(statements.append)
        try:
            self.assertTrue(store.has_active_super_admin())
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(statements), 1)
        self.assertEqual([row["id"] for row in db.execute(statements[0])], [root["token_id"]])

    def check_managers(self, store):
        self.addCleanup(store.close)
        db = store._conn
        local = TokenOps(db)
        now = 1_800_000_000
        self.enterContext(patch("time.time", return_value=now))
        candidate = store.issue_token("candidate", ["admin"])["token_id"]

        def change(scopes, *, expires=None, revoked=None):
            with store._tx():
                db.execute("UPDATE api_tokens SET scopes=?, expires_at=?, revoked_at=? WHERE id=?",
                           (scopes, expires, revoked, candidate))

        def protected(action, *args):
            with self.assertRaises(StoreError) as caught:
                action(*args)
            self.assertEqual((caught.exception.code, caught.exception.status), ("last_super_admin", 409))
            self.assertFalse(db.in_transaction)

        change("submit, \tsuper_admin\u2003,", expires=now)
        self.assertTrue(store.has_active_super_admin())
        change("super_admin", expires=now - 1)
        self.assertFalse(store.has_active_super_admin())
        change("super_admin", revoked=0)
        self.assertFalse(store.has_active_super_admin())
        change("not_super_admin,super_admin_backup,superXadmin,SUPER_ADMIN")
        self.assertFalse(store.has_active_super_admin())

        first = store.issue_token("root", ["super_admin"])["token_id"]
        for manager in (store, local):
            protected(manager.revoke_token, first)
            protected(manager.update_token_scopes, first, ["submit"])
        second = store.issue_token("root", ["super_admin"])["token_id"]
        protected(local.revoke_handle, "ROOT")
        self.assertEqual(db.execute("SELECT count(*) FROM audit_log WHERE action IN "
                                    "('token.revoke','token.update_scopes')").fetchone()[0], 0)
        change("submit, super_admin ", expires=now)
        self.assertEqual(set(local.revoke_handle("root")["token_ids"]), {first, second})
        protected(local.revoke_token, candidate)
        self.assertTrue(local.revoke_token(candidate, force=True)["revoked"])
        self.assertFalse(store.has_active_super_admin())
        self.assertEqual(db.execute("SELECT count(*) FROM audit_log WHERE action='token.revoke'").fetchone()[0], 3)

    def test_sqlite_managers(self):
        self.check_managers(PlatformStore(self.parent / "vault"))

    @unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres_managers(self):
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        creds = self.parent / "credentials"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
        PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)
        self.check_managers(PlatformStore(self.parent / "vault", three_db_dir=self.work))
