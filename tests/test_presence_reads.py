"""Site-wide counters for mounted desks sharing one verified workspace."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from deploy.desk import Desk
from deploy.presence import SitePresence
from deploy.web.desk.three_db_lifecycle import Lifecycle, LifecycleError

if __package__:
    from .test_sqlite_3db_lifecycle import bootstrap, claim, database, raw_copy
    from . import test_postgres_core as pg
else:
    from test_sqlite_3db_lifecycle import bootstrap, claim, database, raw_copy
    import test_postgres_core as pg


class PresenceReadTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        receipt = bootstrap(self.work)
        with database(self.work / "goldbach.sqlite3") as db:
            for seq in range(21, 25):
                claim(db, seq=seq)
            db.execute("UPDATE goldbach_leases SET expires_at=3600 WHERE lease_seq=21")
            db.execute("UPDATE goldbach_leases SET submitted_at=3600 WHERE lease_seq=22")
            db.execute("UPDATE goldbach_leases SET finished_at=3600 WHERE lease_seq=23")
            db.execute("UPDATE goldbach_leases SET released_at=3600 WHERE lease_seq=24")
        (self.work / "workspace.json").write_text(json.dumps(receipt), encoding="utf-8")

    def check_counts(self):
        core = Lifecycle(self.work)
        desks = [Desk.from_three_db(core, [], b"test", slug=s) for s in ("goldbach", "erdos")]
        self.assertTrue(all(d.three_db_lifecycle is core for d in desks))
        shared = SitePresence(desks)
        separate = SitePresence(Desk.from_three_db(self.work, [], b"test", slug=d.slug) for d in desks)
        with patch("deploy.presence.time.time", return_value=3600):
            with patch.object(core, "_db", wraps=core._db) as opened:
                result = shared.snapshot()
                self.assertEqual(result, shared.snapshot())
                self.assertEqual(opened.call_args_list, [call(core.core_path), call(core.activity_path)])
            self.assertEqual(result, separate.snapshot())
            self.assertEqual(result["agents"], 3)
            self.assertEqual(result["reported_agents"], 3)
            self.assertEqual(result["legacy_agents"], 2)
            # Only mounted desks contribute legacy leases, exposed separately from
            # live heartbeats (`agents` == `reported_agents`, counted once site-wide).
            self.assertEqual(SitePresence(desks[:1]).snapshot()["agents"], 3)
            self.assertEqual(SitePresence(desks[:1]).snapshot()["legacy_agents"], 1)
            self.assertEqual(SitePresence(desks * 2).snapshot()["agents"], 3)
            self.assertEqual(SitePresence(desks * 2).snapshot()["legacy_agents"], 4)
        with patch("deploy.presence.time.time", return_value=3720):
            snap = SitePresence(desks).snapshot()
            self.assertEqual(snap["agents"], 0)
            self.assertEqual(snap["reported_agents"], 0)
            self.assertEqual(snap["legacy_agents"], 2)
        with patch("deploy.presence.time.time", return_value=8000):
            snap = SitePresence(desks).snapshot()
            self.assertEqual(snap["agents"], 0)
            self.assertEqual(snap["legacy_agents"], 0)

    def test_shared_binding_keeps_visibility_expiry_and_ten_second_cache(self):
        self.check_counts()

    def test_both_databases_must_keep_their_original_identity(self):
        core = Lifecycle(self.work)
        desks = [Desk.from_three_db(core, [], b"test", slug=s) for s in ("goldbach", "erdos")]
        for path in (core.activity_path, core.core_path):
            with self.subTest(path=path.name):
                with database(path) as db:
                    db.execute("UPDATE lifecycle_workspace SET workspace_id='other'")
                with self.assertRaises(LifecycleError):
                    SitePresence(desks).snapshot()
                with database(path) as db:
                    db.execute("UPDATE lifecycle_workspace SET workspace_id=?", (core._workspace,))
        desks[0].slug = "not-mounted"
        with self.assertRaisesRegex(ValueError, "Unknown desk"):
            SitePresence(desks).snapshot()

    @unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
    def test_verified_postgres_core_and_sqlite_activity(self):
        import os
        from deploy.web import core_postgres
        creds = self.parent / "creds"
        creds.mkdir()
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
        pg.PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)
        self.check_counts()
