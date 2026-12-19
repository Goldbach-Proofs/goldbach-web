"""The proof index must publish one complete, canonical database snapshot."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from deploy.web import core_postgres
from deploy.web.control_plane.store import PlatformStore

from tests.storage.test_postgres_core import PostgresFixture, TEST_DSN
from tests.storage.test_sqlite_3db_lifecycle import bootstrap, raw_copy


class VerifiedIndexBatchTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))

    def test_sqlite(self):
        with closing(PlatformStore(self.parent / "vault")) as store:
            self.check_index(store)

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
            self.check_index(store)

    def check_index(self, store):
        expected = {}
        for count in (0, 255, 256, 257, 512, 513):
            with self.subTest(count=count):
                added = {f"Conjectures.Ω.X{900-i}": f"{i:064x}" for i in range(len(expected), count)}
                if added:
                    with store._tx():
                        store._conn.executemany("""INSERT INTO verified_proofs(
                            module,desk,task_id,submission_id,entry_file,entry_sha256,files_json,verified_at)
                            VALUES(?,'goldbach','g','s','G.lean',?,'[]',1)""", added.items())
                    expected.update(added)
                if count == 513:
                    self.check_failed_read(store)
                store._rebuild_verified_index()
                data = (json.dumps(expected, indent=2, sort_keys=True) + "\n").encode()
                self.assertEqual(store.verified_index_path.read_bytes(), data)
                self.assertEqual(store.get_verified_imports_bytes(), data)
                self.assertEqual(store.verified_imports_sha256(), hashlib.sha256(data).hexdigest())
                self.assertFalse(store._conn.in_transaction)

    def check_failed_read(self, store):
        previous = store.verified_index_path.read_bytes()
        execute = store._conn.execute
        cursor = Mock()

        def interrupt(sql):
            actual = execute(sql)

            def read(size):
                if cursor.fetchmany.call_count > 1:
                    raise sqlite3.OperationalError("interrupted")
                self.assertGreater(size, 0)
                self.assertLess(size, 513)
                return actual.fetchmany(size)

            cursor.close.side_effect = actual.close
            cursor.fetchmany.side_effect = read
            return cursor

        proxy = Mock()
        proxy.execute.side_effect = interrupt
        with patch.object(store, "_conn", proxy), self.assertRaisesRegex(sqlite3.OperationalError, "interrupted"):
            store._rebuild_verified_index()
        proxy.execute.assert_called_once()
        cursor.close.assert_called_once()
        self.assertEqual(store.verified_index_path.read_bytes(), previous)
        self.assertEqual(store.get_verified_imports_bytes(), previous)
