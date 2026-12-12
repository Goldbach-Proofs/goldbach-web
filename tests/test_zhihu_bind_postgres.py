"""#249 regression: the zhihu link write must work on the PostgreSQL core.

The retired code probed `SELECT changes()` (SQLite-only) after the INSERT; the
PG adapter passes it through verbatim, PostgreSQL rejects it (SQLSTATE 42883)
and the handler turned that into a bare 400 `{}`. The fix keys off
cursor.rowcount instead, so this suite pins the rowcount semantics of the
exact statement on a real PostgreSQL, plus the mechanism that broke.
"""
import os
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy"))

TEST_DSN = os.environ.get("GOLDBACH_TEST_POSTGRES")

INSERT_LINK = """INSERT INTO links VALUES(?,?,?,?,?,?)
              ON CONFLICT(subject) DO UPDATE SET name=excluded.name,
              handle=excluded.handle,avatar_url=excluded.avatar_url,profile_url=excluded.profile_url
              WHERE links.github_id=excluded.github_id"""


@unittest.skipUnless(TEST_DSN, "GOLDBACH_TEST_POSTGRES not set")
class ZhihuBindPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from web.core_postgres import translate

        self.schema = "zhihu_bind_" + uuid.uuid4().hex
        self.admin = psycopg.connect(TEST_DSN, autocommit=True)
        self.addCleanup(self.admin.close)
        self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addCleanup(self.admin.execute, f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        self.admin.execute(
            f'CREATE TABLE "{self.schema}".links ('
            "subject TEXT PRIMARY KEY, github_id INTEGER UNIQUE NOT NULL, handle TEXT UNIQUE NOT NULL, "
            "name TEXT NOT NULL, avatar_url TEXT NOT NULL, profile_url TEXT NOT NULL)")
        self.db = psycopg.connect(TEST_DSN, autocommit=True)
        self.addCleanup(self.db.close)
        self.db.execute(f"SET search_path TO {self.schema}")
        self.translate = translate

    def bind(self, subject, gid, handle, name="N"):
        cursor = self.db.execute(
            self.translate(INSERT_LINK, self.schema),
            (subject, gid, handle, name, "A", "P"))
        return cursor.rowcount

    def test_fresh_bind_reports_one_row(self):
        self.assertEqual(self.bind("zhihu:1", 77, "alice"), 1)

    def test_rebind_same_account_updates_and_reports_one_row(self):
        self.assertEqual(self.bind("zhihu:1", 77, "alice", name="old"), 1)
        self.assertEqual(self.bind("zhihu:1", 77, "alice", name="new"), 1)
        row = self.db.execute(
            f'SELECT name FROM "{self.schema}".links WHERE subject=%s', ("zhihu:1",)).fetchone()
        self.assertEqual(row[0], "new")

    def test_other_account_is_blocked_by_the_ownership_guard(self):
        self.assertEqual(self.bind("zhihu:1", 77, "alice"), 1)
        self.assertEqual(self.bind("zhihu:1", 999, "bob"), 0)

    def test_retired_changes_probe_is_what_broke_on_postgres(self):
        # Pins the mechanism: PostgreSQL has no changes() (SQLSTATE 42883),
        # which the retired probe executed verbatim through the adapter.
        import psycopg
        with self.assertRaises(psycopg.errors.UndefinedFunction) as caught:
            self.db.execute(self.translate("SELECT changes()", self.schema))
        self.assertEqual(caught.exception.sqlstate, "42883")


if __name__ == "__main__":
    unittest.main()