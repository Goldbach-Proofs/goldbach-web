"""Check production operator identity and the independent database target pin."""
from tests import FIXTURES
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

from deploy.web import core_postgres
from ops import switch_core_database as switch
from ops.postgres_core import schema as pg_schema, workspace


class SwitchIdentityTests(unittest.TestCase):
    def test_production_requires_matching_runtime_hold_and_state(self):
        with TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            work = state / "work"
            work.mkdir()
            (work / "workspace.json").write_text("{}")
            hold = switch.phase1_writer.manual_hold_path(state, "production")
            sha = "a" * 40

            @contextmanager
            def held(_, environment):
                self.assertEqual(environment, "production")
                yield state, {"environment": environment}

            args = ["switch", "--environment", "production", "--state-dir", folder, "--to", "postgresql"]
            with patch.dict(os.environ, {"WEB_ENV": "production", "SITE_SHA": sha, "STATE_DIRECTORY": folder}), \
                    patch("sys.argv", args), patch.object(switch.phase1_writer, "maintenance", held), \
                    patch.object(switch.phase1_recovery, "candidate") as candidate:
                with self.assertRaisesRegex(ValueError, "maintenance hold"):
                    switch.main()
                for receipt in ({"environment": "production"},
                                {"environment": "staging", "site_revision": sha},
                                {"environment": "production", "site_revision": "b" * 40}):
                    hold.write_text(json.dumps(receipt))
                    with self.assertRaisesRegex(ValueError, "SITE_SHA"):
                        switch.main()
                with patch.dict(os.environ, WEB_ENV="staging"), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    switch.main()
                with patch.dict(os.environ, STATE_DIRECTORY=str(work)), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    switch.main()
                candidate.assert_not_called()
                hold.write_text(json.dumps({"environment": "production", "site_revision": sha}))
                with redirect_stdout(StringIO()):
                    switch.main()
                candidate.assert_called_once_with(state, state, {"environment": "production"}, backend="postgresql")


class OperatorConnectionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.owner = self.root / "owner"
        self.web = self.root / "core-postgres"
        self.target = self.root / "target"
        self.enterContext(patch.dict(os.environ, WEB_ENV="production", CREDENTIALS_DIRECTORY=folder.name))
        self.enterContext(patch.object(workspace, "TARGET_FILE", self.target))
        self.enterContext(patch.object(workspace, "OWNER_FILE", self.owner))
        self.dsn = "host=rds.test port=5432 dbname=core sslmode=verify-full"
        self.web.write_text(self.dsn + " user=app")
        self.owner.write_text(self.dsn + " user=migrator")
        self.profile = dict(environment="production", host="rds.test", port=5432, dbname="core")

    def test_missing_profile_wrong_environment_and_wrong_dsn_fail_before_connect(self):
        with patch("psycopg.connect") as connect:
            with self.assertRaises(FileNotFoundError), workspace.operator_connections("production"):
                self.fail("missing pin")
            self.target.write_text(json.dumps(dict(self.profile, environment="staging")))
            with self.assertRaisesRegex(ValueError, "environment"), workspace.operator_connections("production"):
                self.fail("wrong environment")
            self.target.write_text(json.dumps(self.profile))
            for field, value in (("host", "other.test"), ("port", "5433"), ("dbname", "analytics"),
                                 ("sslmode", "prefer")):
                self.owner.write_text(self.dsn + f" user=migrator {field}={value}")
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "approved TCP endpoint"):
                    with workspace.operator_connections("production"):
                        self.fail("wrong target")
            self.target.write_text(json.dumps(dict(self.profile, sslmode="disable")))
            self.owner.write_text(self.dsn + " user=migrator sslmode=verify-full")
            with self.assertRaisesRegex(ValueError, "sslmode=disable"), workspace.operator_connections("production"):
                self.fail("mismatched pinned sslmode")
            self.target.write_text(json.dumps(dict(self.profile, sslmode="bogus")))
            with self.assertRaisesRegex(ValueError, "Unsupported PostgreSQL target sslmode"), \
                    workspace.operator_connections("production"):
                self.fail("invalid sslmode")
            connect.assert_not_called()

    @unittest.skipUnless(os.environ.get("GOLDBACH_TEST_POSTGRES"), "requires disposable PostgreSQL")
    def test_sessions_share_database_and_release_probe_lock(self):
        import psycopg
        dsn = os.environ["GOLDBACH_TEST_POSTGRES"]
        self.web.write_text(dsn)
        self.owner.write_text(dsn)
        with patch.dict(os.environ, WEB_ENV="staging"):
            with workspace.operator_connections("staging") as (app, migration):
                database = app.info.dbname
                self.assertEqual(database, migration.info.dbname)
                self.assertEqual(app.pgconn.transaction_status, psycopg.pq.TransactionStatus.IDLE)
            from psycopg.conninfo import make_conninfo
            self.owner.write_text(make_conninfo(dsn, dbname="template1" if database != "template1" else "postgres"))
            with self.assertRaisesRegex(ValueError, "databases differ"), workspace.operator_connections("staging"):
                self.fail("accepted two different databases")

    def test_swap_writable_rejects_same_schema_and_checks_rowcount(self):
        schema_a = "core_" + "a" * 32
        schema_b = "core_" + "b" * 32
        with self.assertRaisesRegex(ValueError, "same PostgreSQL core schema"):
            workspace.swap_writable("staging", disable=(schema_a, 1), enable=(schema_a, 1))

        executed = []

        class FakeResult:
            def __init__(self, rowcount):
                self.rowcount = rowcount

        class FakePG:
            def __init__(self, rowcounts):
                self._rowcounts = list(rowcounts)
                self.in_tx = 0

            @contextmanager
            def transaction(self):
                self.in_tx += 1
                try:
                    yield
                finally:
                    self.in_tx -= 1

            def execute(self, sql, params):
                executed.append((self.in_tx, sql, params))
                return FakeResult(self._rowcounts.pop(0))

        @contextmanager
        def fake_ops(_env):
            yield None, fake_pg

        fake_pg = FakePG([1, 1])
        with patch.object(workspace, "operator_connections", fake_ops):
            workspace.swap_writable("staging", disable=(schema_a, 7), enable=(schema_b, 3))
        self.assertEqual(len(executed), 2)
        self.assertTrue(all(in_tx == 1 for in_tx, _, _ in executed))
        self.assertIn(f'"{schema_a}".core_authority SET writable=false', executed[0][1])
        self.assertEqual(executed[0][2], (7,))
        self.assertIn(f'"{schema_b}".core_authority SET writable=true', executed[1][1])
        self.assertEqual(executed[1][2], (3,))

        fake_pg = FakePG([1, 0])
        with patch.object(workspace, "operator_connections", fake_ops):
            with self.assertRaisesRegex(ValueError, "Previous PostgreSQL core"):
                workspace.swap_writable("staging", disable=(schema_a, 7), enable=(schema_b, 3))

    @unittest.skipUnless(os.environ.get("GOLDBACH_TEST_POSTGRES"), "requires disposable PostgreSQL")
    def test_swap_writable_postgres_atomic_and_rollback(self):
        import psycopg

        dsn = os.environ["GOLDBACH_TEST_POSTGRES"]
        self.web.write_text(dsn)
        self.owner.write_text(dsn)
        schema_a = "core_" + uuid.uuid4().hex
        schema_b = "core_" + uuid.uuid4().hex
        pg = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(pg.close)
        for name in (schema_a, schema_b):
            self.addCleanup(pg.execute, f"DROP SCHEMA IF EXISTS {pg_schema.ident(name)} CASCADE")
            pg.execute(f"CREATE SCHEMA {pg_schema.ident(name)}")
            pg.execute(
                f"CREATE TABLE {pg_schema.ident(name)}.core_authority ("
                "singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), "
                "writable boolean NOT NULL, "
                "generation bigint NOT NULL)"
            )
        pg.execute(f"INSERT INTO {pg_schema.ident(schema_a)}.core_authority VALUES (true, true, 7)")
        pg.execute(f"INSERT INTO {pg_schema.ident(schema_b)}.core_authority VALUES (true, false, 3)")

        def state_of(name):
            return pg.execute(
                f"SELECT writable, generation FROM {pg_schema.ident(name)}.core_authority WHERE singleton"
            ).fetchone()

        with patch.dict(os.environ, WEB_ENV="staging"):
            workspace.swap_writable("staging", disable=(schema_a, 7), enable=(schema_b, 3))
            self.assertEqual(state_of(schema_a), (False, 7))
            self.assertEqual(state_of(schema_b), (True, 3))

            # If the second schema check fails, the first schema update must roll back atomically.
            with self.assertRaisesRegex(ValueError, "Previous PostgreSQL core"):
                workspace.swap_writable("staging", disable=(schema_b, 3), enable=(schema_a, 999))
            self.assertEqual(state_of(schema_b), (True, 3))
            self.assertEqual(state_of(schema_a), (False, 7))

            workspace.swap_writable("staging", disable=(schema_b, 3))
            self.assertEqual(state_of(schema_b), (False, 3))
            workspace.swap_writable("staging", enable=(schema_a, 7))
            self.assertEqual(state_of(schema_a), (True, 7))


class ProductionCoreCompatibilityTests(unittest.TestCase):
    def test_read_schema_accepts_production_layouts_without_mirrored_cdn_logos(self):
        fixture = (FIXTURES / "core-staging-schema.sql").read_text(encoding="utf-8")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.executescript(fixture)
            db.execute("DROP TABLE mirrored_cdn_logos")
            objects, tables = pg_schema.read_schema(db)
            self.assertNotIn("mirrored_cdn_logos", objects["table"])
            self.assertEqual(len(tables), 57)
            db.execute("ALTER TABLE submissions ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
            _, tables_after = pg_schema.read_schema(db)
            self.assertEqual(len(tables_after), 57)
            db.execute("CREATE TABLE unexpected_extra (id INTEGER PRIMARY KEY)")
            with self.assertRaisesRegex(ValueError, "Unsupported Goldbach schema"):
                pg_schema.read_schema(db)

        current_create = fixture.replace(
            "    uses_grh         INTEGER NOT NULL DEFAULT 0,\n    state            TEXT NOT NULL DEFAULT 'queued',",
            "    uses_grh         INTEGER NOT NULL DEFAULT 0,\n    priority         INTEGER NOT NULL DEFAULT 0,\n    state            TEXT NOT NULL DEFAULT 'queued',",
            1,
        )
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.executescript(current_create)
            db.execute("DROP TABLE mirrored_cdn_logos")
            _, tables_cur = pg_schema.read_schema(db)
            self.assertEqual(len(tables_cur), 57)

    def test_translate_rewrites_parameterized_scalar_max_for_production_logo_id(self):
        sql = (
            "SELECT 1 + max(?, coalesce((SELECT max(id) FROM sponsor_logos),0), "
            "coalesce((SELECT max(logo_id) FROM logo_publications),0))"
        )
        translated = core_postgres.translate(sql, "core_00000000000000000000000000000000")
        self.assertIn("greatest(%s, coalesce(", translated)
        self.assertIn("SELECT max(id) FROM sponsor_logos", translated)
        self.assertIn("SELECT max(logo_id) FROM logo_publications", translated)

    def test_translate_rewrites_verdict_body_json_extract_to_indexed_core_json_bytea(self):
        schema = "core_00000000000000000000000000000000"
        assembly_sql = (
            "SELECT v.body,l.handle,l.pr,l.head FROM verdicts v "
            "LEFT JOIN goldbach_leases l ON l.run_id=v.run_id WHERE "
            "json_extract(CAST(v.body AS TEXT),'$.verdict')='ACCEPTED' "
            "AND json_extract(CAST(v.body AS TEXT),'$.lemma_id')=? "
            "AND coalesce(json_extract(CAST(v.body AS TEXT),'$.kind'),'prove')='prove' "
            "ORDER BY v.run_id, v.attempt LIMIT 1"
        )
        translated = core_postgres.translate(assembly_sql, schema)
        self.assertIn("core_json_bytea(v.body,'$.verdict')='ACCEPTED'", translated)
        self.assertIn("core_json_bytea(v.body,'$.lemma_id')=%s", translated)
        self.assertIn("coalesce(core_json_bytea(v.body,'$.kind'),'prove')='prove'", translated)
        self.assertNotIn("json_extract(convert_from(", translated)

        summary_sql = (
            "SELECT json_object('lemma_id', json_extract(CAST(v.body AS TEXT), '$.lemma_id'), "
            "'check_id', json_extract(CAST(v.body AS TEXT), '$.check_id')) "
            "FROM verdicts v JOIN jobs j ON json_extract(j.payload_json, '$.desk_submission_id') = ?"
        )
        summary_pg = core_postgres.translate(summary_sql, schema)
        self.assertIn("core_json_bytea(v.body, '$.lemma_id')", summary_pg)
        self.assertIn("(convert_from(v.body,'UTF8')::jsonb->'check_id')", summary_pg)
        self.assertIn("json_extract(j.payload_json, '$.desk_submission_id')", summary_pg)
