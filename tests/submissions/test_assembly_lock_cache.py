"""Check the active assembly set before reusing a desk's task locks."""
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web import core_postgres
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore

from tests.storage.test_postgres_core import PostgresFixture, TEST_DSN
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy


class AssemblyLockCacheTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))

    def test_sqlite(self):
        with closing(PlatformStore(self.parent / "vault")) as store:
            self.check_locks(store)

    @unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL database")
    def test_postgres(self):
        self.work, creds = self.parent / "work", self.parent / "creds"
        self.work.mkdir()
        creds.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds)))
        PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)
        with closing(PlatformStore(self.parent / "vault", three_db_dir=self.work)) as store:
            self.check_locks(store)

    def check_locks(self, store):
        plane = ControlPlane(store, public_origin="", start_ci_v4_dispatcher=False)
        desk = "goldbach"
        with store._tx():
            store._conn.executemany("""INSERT INTO jobs(
                id,kind,desk,target_id,payload_json,state,created_at)
                VALUES(?,?,?,'reduction',?,?,1)""", [
                ("c", "assembly", desk, '{"task_id":"C"}', "running"),
                ("b", "assembly", desk, '{"parent_id":"B"}', "completed"),
                ("a", "assembly", desk, '{"parent_id":"A","task_id":"other"}', "queued"),
                ("d", "assembly", "twin-primes", '{"parent_id":"D"}', "queued"),
                ("v", "verify", desk, '{"task_id":"V"}', "queued"),
            ])
        self.assertEqual(store.active_assembly_job_ids(desk), ("a", "c"))
        self.assertEqual(store.active_assembly_jobs(), [
            ("a", desk, "A"), ("c", desk, "C"), ("d", "twin-primes", "D")])
        self.assertEqual(plane.assembly_lock_info(desk, "A")["assembling_parent"], "A")
        self.assertIsNone(plane.assembly_lock_info(desk, "D"))

        # A new stage and updated sources keep the active job identity.
        with store._tx():
            store._conn.execute("UPDATE jobs SET state='running', payload_json=? WHERE id='a'",
                                (json.dumps({"parent_id": "A", "sources": {"A.lean": "x" * 4096}}),))
        with patch.object(store, "_conn", wraps=store._conn) as db:
            self.assertEqual(plane.assembly_lock_info(desk, "C")["assembling_parent"], "C")
            db.execute.assert_called_once()
            self.assertEqual(db.execute.call_args.args[0].partition("FROM")[0].split(), ["SELECT", "id"])

        # One active job replaces another. Equal counts cannot establish a hit.
        with store._tx():
            store._conn.execute("UPDATE jobs SET state='completed' WHERE id='a'")
            store._conn.execute("UPDATE jobs SET state='queued' WHERE id='b'")
        self.assertIsNone(plane.assembly_lock_info(desk, "A"))
        self.assertEqual(plane.assembly_lock_info(desk, "B")["assembling_parent"], "B")

        # Another request can clear the cache while the ID query waits for a writer.
        read_ids = store.active_assembly_job_ids

        def after_eviction(slug):
            plane._asm_lock_cache.pop(slug)
            return read_ids(slug)

        with patch.object(store, "active_assembly_job_ids", after_eviction), \
                patch.object(store, "active_assembly_jobs", wraps=store.active_assembly_jobs) as reload_jobs:
            self.assertEqual(plane.assembly_lock_info(desk, "B")["assembling_parent"], "B")
            reload_jobs.assert_called_once_with(desk)

        with store._tx():
            store._conn.execute("UPDATE jobs SET state='cancelled' WHERE desk=?", (desk,))
        self.assertIsNone(plane.assembly_lock_info(desk, "B"))
        self.assertNotIn(desk, plane._asm_lock_cache)
        self.assertEqual(plane.assembly_lock_info("twin-primes", "D")["assembling_parent"], "D")

        with store._tx():
            store._conn.execute("UPDATE jobs SET state='queued', payload_json=? WHERE id='b'",
                                (json.dumps({"task_id": "new-parent"}),))
        self.assertIsNone(plane.assembly_lock_info(desk, "B"))
        self.assertEqual(plane.assembly_lock_info(desk, "new-parent")["assembling_parent"], "new-parent")
