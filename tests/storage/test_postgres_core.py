"""The signed HTTP suite on a native PostgreSQL core, including export of post-cutover writes."""
import json
import sqlite3
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ops.postgres_core.schema import ident, read_schema
from ops.postgres_core.transfer import export_sqlite, import_sqlite
from tests import FIXTURES
from tests.storage._http_contracts import SubmissionContract, VisibilityContract
from tests.support.http_site import ThreeDatabaseHTTPFixture
from tests.support.postgres import TEST_DSN, PostgresFixture

LEGACY_DDL = FIXTURES / "core-staging-schema.sql"
TELEMETRY = "reasoning_effort, token_usage, task_time_ms"
TELEMETRY_DDL = ("reasoning_effort TEXT", "token_usage BIGINT", "task_time_ms BIGINT")


class TelemetrySchemaTests(unittest.TestCase):
    def test_sealed_schema_preserves_reviewed_task_rating_tags(self):
        from ops.sqlite_3db import schema

        with closing(sqlite3.connect(":memory:")) as sl:
            sl.executescript(LEGACY_DDL.read_text(encoding="utf-8"))
            schema.create_task_ratings(sl)
            self.assertTrue(schema.validate_task_ratings(sl))
            sl.execute("ALTER TABLE task_ratings ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'")
            _, tables = read_schema(sl)
            self.assertEqual(next(t for t in tables if t.name == "task_ratings").columns[-1], "tags_json")
            sl.execute("ALTER TABLE task_ratings ADD COLUMN unreviewed TEXT")
            with self.assertRaisesRegex(ValueError, "Unsupported Goldbach schema"):
                read_schema(sl)

    def test_sealed_schema_accepts_fresh_lease_layout_and_telemetry_before_priority(self):
        ddl = LEGACY_DDL.read_text(encoding="utf-8").replace(
            "direct_submission INTEGER NOT NULL DEFAULT 0, task_rev INTEGER CHECK(task_rev>=1),",
            "direct_submission INTEGER NOT NULL DEFAULT 0,\n    " + ",\n    ".join(TELEMETRY_DDL) + ",",
        )
        with closing(sqlite3.connect(":memory:")) as sl:
            sl.executescript(ddl)
            sl.execute("ALTER TABLE goldbach_leases ADD COLUMN task_rev INTEGER CHECK(task_rev>=1)")
            for column in (*TELEMETRY_DDL, "priority INTEGER NOT NULL DEFAULT 0"):
                sl.execute(f"ALTER TABLE submissions ADD COLUMN {column}")
            _, tables = read_schema(sl)
            fields = {t.name: t.columns[-4:] for t in tables}
            self.assertEqual(fields["submissions"], [*TELEMETRY.split(", "), "priority"])
            self.assertEqual(fields["goldbach_leases"], [*TELEMETRY.split(", "), "task_rev"])
            sl.execute("ALTER TABLE actors ADD COLUMN unreviewed TEXT")
            with self.assertRaisesRegex(ValueError, "Unsupported Goldbach schema"):
                read_schema(sl)

    def test_sealed_schema_accepts_only_reviewed_telemetry_additions(self):
        for changes, accepted in (
            (TELEMETRY_DDL, True),
            (TELEMETRY_DDL[:-1], False),
            (TELEMETRY_DDL[::-1], False),
            ((*TELEMETRY_DDL[:2], "task_time_ms INTEGER"), False),
            ((*TELEMETRY_DDL[:2], "task_time_ms BIGINT DEFAULT 0"), False),
            ((*TELEMETRY_DDL[:2], "task_time_ms BIGINT NOT NULL"), False),
            ((*TELEMETRY_DDL, "unreviewed TEXT"), False),
        ):
            with self.subTest(changes=changes), closing(sqlite3.connect(":memory:")) as sl:
                sl.executescript(LEGACY_DDL.read_text(encoding="utf-8"))
                for table in ("submissions", "goldbach_leases"):
                    for column in changes:
                        sl.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                if accepted:
                    _, tables = read_schema(sl)
                    fields = {t.name: t.columns[-3:] for t in tables}
                    for table in ("submissions", "goldbach_leases"):
                        self.assertEqual(fields[table], TELEMETRY.split(", "))
                else:
                    with self.assertRaisesRegex(ValueError, "Unsupported Goldbach schema"):
                        read_schema(sl)

    def test_sealed_schema_accepts_only_reviewed_points_pair(self):
        from deploy.web.desk.wallet import POINTS_DDL

        for ddl, accepted in ((POINTS_DDL, True), (POINTS_DDL[:2], False),
                              ((POINTS_DDL[0], POINTS_DDL[2]), False),
                              ((*POINTS_DDL[:2], POINTS_DDL[2].replace('github_uid > 0', 'github_uid >= 0')), False)):
            with self.subTest(ddl=ddl), closing(sqlite3.connect(':memory:')) as sl:
                sl.executescript(LEGACY_DDL.read_text(encoding='utf-8'))
                read_schema(sl)
                for statement in ddl:
                    sl.execute(statement)
                if accepted:
                    _, tables = read_schema(sl)
                    self.assertTrue({'point_claim_priority', 'point_redemptions'} <= {t.name for t in tables})
                    sl.execute('ALTER TABLE actors ADD COLUMN unreviewed TEXT')
                with self.assertRaisesRegex(ValueError, 'Unsupported Goldbach schema'):
                    read_schema(sl)

    def test_sealed_schema_accepts_only_reviewed_submissions_active_index(self):
        from ops.sqlite_3db import schema

        with closing(sqlite3.connect(":memory:")) as sl:
            sl.executescript(LEGACY_DDL.read_text(encoding="utf-8"))
            read_schema(sl)
            schema.create_submissions_active_index(sl)
            objects, _ = read_schema(sl)
            self.assertIn("idx_submissions_active_state", objects["index"])
            sl.executescript(
                "DROP INDEX idx_submissions_active_state;"
                "CREATE INDEX idx_submissions_active_state ON submissions(state) WHERE state = 'queued';"
            )
            with self.assertRaisesRegex(ValueError, "Unsupported Goldbach schema"):
                read_schema(sl)

    def test_standby_validation_rejects_unmigrated_postgres_telemetry(self):
        from ops.phase1_writer import _validate_postgres_telemetry

        schema = "core_" + "a" * 32
        scope = "scope_" + "a" * 32
        full = {"id", "reasoning_effort", "token_usage", "task_time_ms"}

        class FakePG:
            def __init__(self, columns_by_target):
                self.columns_by_target = columns_by_target

            def execute(self, _sql, params):
                return [(col,) for col in self.columns_by_target.get(params, ())]

        complete = {
            (schema, "submissions"): full,
            (schema, "goldbach_leases"): full,
            (scope, "goldbach_leases"): full,
        }
        _validate_postgres_telemetry(FakePG(complete), schema)

        for missing_target in complete:
            with self.subTest(missing_target=missing_target):
                broken = {k: ({"id", "reasoning_effort"} if k == missing_target else v) for k, v in complete.items()}
                with self.assertRaisesRegex(ValueError, f"{missing_target[0]}\\.{missing_target[1]}.*telemetry migration"):
                    _validate_postgres_telemetry(FakePG(broken), schema)


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresTelemetryTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        self.pg = psycopg.connect(TEST_DSN, autocommit=True)
        self.addCleanup(self.pg.close)
        self.role = "test_" + uuid.uuid4().hex
        self.pg.execute(f"CREATE ROLE {ident(self.role)}")
        self.addCleanup(self.pg.execute, f"DROP ROLE {ident(self.role)}")
        directory = self.enterContext(TemporaryDirectory())
        self.template = Path(directory) / "legacy.sqlite3"
        with closing(sqlite3.connect(self.template)) as sl:
            sl.executescript(LEGACY_DDL.read_text(encoding="utf-8"))
            sl.executescript("""
                INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES ('desk','desk','desk',0);
                INSERT INTO actors(id,handle,created_at) VALUES (1,'actor',0);
                INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,opened_at,created_at,updated_at)
                    VALUES ('task','desk','Module','file','stmt','sha',0,0,0);
                INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
                    bundle_sha256,file_count,total_bytes,files_json,created_at)
                    VALUES ('sub','desk','task','prove','Module','file',1,'actor','hash',1,1,'[]',0);
                INSERT INTO goldbach_task_openings(desk,gap,opened_at) VALUES ('desk','task',0);
                INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,handle,ip_key,
                    claimed_at,expires_at,absolute_expires_at,task_rev)
                    VALUES ('desk',1,'token','task','sha','actor','ip',0,1,2,1);
            """)

    def import_core(self, source):
        schema = "core_" + uuid.uuid4().hex
        scope = "scope_" + schema[5:]
        for namespace in (schema, scope):
            self.addCleanup(self.pg.execute, f"DROP SCHEMA IF EXISTS {ident(namespace)} CASCADE")
        import_sqlite(source, self.pg, schema, self.role)
        return schema, scope

    def web_telemetry(self, schema, scope, expected):
        with self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {ident(self.role)}")
            self.pg.execute("SET LOCAL goldbach.desk TO 'desk'")
            self.assertEqual(self.pg.execute(
                f"SELECT {TELEMETRY}, rowid FROM {scope}.goldbach_leases").fetchall(), [(*expected, 1)])
            self.assertEqual(self.pg.execute(
                f"SELECT {TELEMETRY} FROM {schema}.submissions").fetchall(), [expected])

    def test_owner_migrates_legacy_core_and_preserves_web_grants_on_replay(self):
        import psycopg

        from ops.phase1_writer import _validate_postgres_telemetry
        from ops.postgres_core.transfer import (
            add_telemetry_columns,
            migrate_submission_telemetry,
            pg_columns,
        )

        with patch("ops.postgres_core.transfer.add_telemetry_columns"):
            schema, scope = self.import_core(self.template)
        with self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {ident(self.role)}")
            with self.assertRaisesRegex(ValueError, "telemetry migration"):
                _validate_postgres_telemetry(self.pg, schema)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {ident(self.role)}")
            migrate_submission_telemetry(self.pg, schema)
        legacy = self.template.with_name("unmigrated.sqlite3")
        export_sqlite(self.template, legacy, self.pg, schema)
        with closing(sqlite3.connect(legacy)) as sl:
            read_schema(sl)
            self.assertNotIn("token_usage", [r[1] for r in sl.execute("PRAGMA table_info(submissions)")])
        with self.pg.transaction():
            add_telemetry_columns(self.pg, schema)
            with self.assertRaisesRegex(ValueError, f"{scope}\\.goldbach_leases.*telemetry migration"):
                _validate_postgres_telemetry(self.pg, schema)
            raise psycopg.Rollback()
        migrate_submission_telemetry(self.pg, schema)
        with self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {ident(self.role)}")
            _validate_postgres_telemetry(self.pg, schema)
        self.web_telemetry(schema, scope, (None, None, None))
        expected = ("medium", 2**42, 0)
        self.write_telemetry(schema, expected)
        migrate_submission_telemetry(self.pg, schema)
        self.web_telemetry(schema, scope, expected)
        exported = self.template.with_name("migrated.sqlite3")
        export_sqlite(self.template, exported, self.pg, schema)
        with closing(sqlite3.connect(exported)) as sl:
            read_schema(sl)
            for namespace in (schema, scope):
                pg_fields = pg_columns(self.pg, namespace, "posted_reward_shares")
                sqlite_fields = [r[1] for r in sl.execute("PRAGMA table_info(posted_reward_shares)")]
                if namespace == scope:
                    sqlite_fields = [c for c in sqlite_fields if c not in ("desk", "lease_seq", "task_rev")]
                self.assertEqual([c for c in sqlite_fields if c not in TELEMETRY.split(", ")], pg_fields)
                self.assertEqual(set(sqlite_fields) - set(pg_fields), set(TELEMETRY.split(", ")))
        with self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {ident(self.role)}")
            self.pg.execute("SET LOCAL goldbach.desk TO 'other'")
            self.assertEqual(self.pg.execute(f"SELECT rowid FROM {scope}.goldbach_leases").fetchall(), [])

    def test_exports_existing_task_rating_tags_with_older_template(self):
        schema, _ = self.import_core(self.template)
        ratings = f"{schema}.task_ratings"
        self.pg.execute(f"ALTER TABLE {ratings} ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'")
        task_id, desk = self.pg.execute(f"SELECT id, desk FROM {schema}.tasks ORDER BY id LIMIT 1").fetchone()
        tags = '["missing_premise"]'
        self.pg.execute(
            f"INSERT INTO {ratings} (id,task_id,desk,rater_type,identity_key,stars,created_at,updated_at,tags_json) "
            "VALUES ('rating-tags',%s,%s,'human','rating-tags',2,1,1,%s)",
            (task_id, desk, tags),
        )
        output = self.template.with_name("rating-tags.sqlite3")
        counts = export_sqlite(self.template, output, self.pg, schema)
        self.assertEqual(counts["task_ratings"], 1)
        with closing(sqlite3.connect(output)) as sl:
            self.assertEqual(sl.execute("SELECT tags_json FROM task_ratings").fetchall(), [(tags,)])
        imported, _ = self.import_core(output)
        self.assertEqual(self.pg.execute(f"SELECT tags_json FROM {imported}.task_ratings").fetchall(), [(tags,)])

    def test_owner_points_migration_fences_writes_and_exports_with_old_template(self):
        import psycopg

        from ops.postgres_core.transfer import migrate_points

        schema, _ = self.import_core(self.template)
        for table in ('point_redemptions', 'point_claim_priority'):
            self.assertEqual(self.pg.execute(f'SELECT count(*) FROM {schema}.{table}').fetchone(), (0,))
        self.pg.execute(f'DROP TABLE {schema}.point_redemptions, {schema}.point_claim_priority')
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.pg.transaction():
            self.pg.execute(f'SET LOCAL ROLE {ident(self.role)}')
            migrate_points(self.pg, schema, self.role, generation=0)
        with self.assertRaisesRegex(ValueError, 'changed after the maintenance seal'):
            migrate_points(self.pg, schema, self.role, generation=1)
        self.assertIsNone(self.pg.execute('SELECT to_regclass(%s)', (f'{schema}.point_redemptions',)).fetchone()[0])
        migrate_points(self.pg, schema, self.role, generation=0)
        with self.pg.transaction():
            self.pg.execute(f'SET LOCAL ROLE {ident(self.role)}')
            self.pg.execute(f"INSERT INTO {schema}.point_redemptions VALUES('desk',7,'priority','t',20,1)")
            self.pg.execute(f"INSERT INTO {schema}.point_claim_priority VALUES('desk','g','s',7,2)")
        migrate_points(self.pg, schema, self.role, generation=2)
        self.pg.execute(f'UPDATE {schema}.core_authority SET writable=false')
        for table in ('point_redemptions', 'point_claim_priority'):
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction), self.pg.transaction():
                self.pg.execute(f'SET LOCAL ROLE {ident(self.role)}')
                self.pg.execute(f'DELETE FROM {schema}.{table}')
        output = self.template.with_name('points.sqlite3')
        counts = export_sqlite(self.template, output, self.pg, schema)
        with closing(sqlite3.connect(output)) as sl:
            read_schema(sl)
            self.assertEqual(sl.execute('SELECT cost FROM point_redemptions').fetchall(), [(20,)])
            self.assertEqual(sl.execute('SELECT queued_at FROM point_claim_priority').fetchall(), [(2,)])
        self.assertEqual({t: counts[t] for t in ('point_redemptions', 'point_claim_priority')},
                         {'point_redemptions': 1, 'point_claim_priority': 1})
        imported, _ = self.import_core(output)
        self.assertEqual(self.pg.execute(f'SELECT cost FROM {imported}.point_redemptions').fetchall(), [(20,)])
        self.assertEqual(self.pg.execute(f'SELECT queued_at FROM {imported}.point_claim_priority').fetchall(), [(2,)])

    def test_participant_install_export_reimport_and_fences(self):
        from types import SimpleNamespace
        import psycopg
        from ops.postgres_core import install_participants
        from ops.sqlite_3db.schema import PARTICIPANT_TABLES

        schema, _ = self.import_core(self.template)
        web = SimpleNamespace(info=SimpleNamespace(user=self.role))
        for table in PARTICIPANT_TABLES:
            self.pg.execute(f'DROP TABLE {schema}.{table}')
        self.pg.execute(f'ALTER TABLE {schema}.sponsor_logos DROP COLUMN access_type')
        self.pg.execute(f"""INSERT INTO {schema}.sponsor_logos(owner,name,submitted,state)
                           VALUES('a','Old',1,'approved'),('b','Queued',2,'pending')""")
        with patch.object(install_participants, '_active_schema', return_value=schema):
            self.assertEqual(install_participants.install(web, self.pg), {'legacy': 1, 'subscription': 1})
            with self.pg.transaction():
                self.pg.execute(f'SET LOCAL ROLE {ident(self.role)}')
                self.pg.execute(f"UPDATE {schema}.sponsor_logos SET state='approved' WHERE owner='b' AND state='archived'")
                self.pg.execute(f"INSERT INTO {schema}.participant_checkouts VALUES('b','code')")
                self.pg.execute(f"INSERT INTO {schema}.participant_payments VALUES('order','payer',100,1)")
                self.pg.execute(f"INSERT INTO {schema}.participant_subscriptions VALUES('b','payer',4294967297)")
            self.assertEqual(install_participants.install(web, self.pg), {'legacy': 1, 'subscription': 1})
        self.pg.execute(f'UPDATE {schema}.core_authority SET writable=false')
        for table in PARTICIPANT_TABLES:
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction), self.pg.transaction():
                self.pg.execute(f'SET LOCAL ROLE {ident(self.role)}')
                self.pg.execute(f'DELETE FROM {schema}.{table}')
        output = self.template.with_name('participants.sqlite3')
        counts = export_sqlite(self.template, output, self.pg, schema)
        self.assertTrue(all(counts[t] == 1 for t in PARTICIPANT_TABLES))
        imported, _ = self.import_core(output)
        self.assertEqual(self.pg.execute(f'SELECT state,access_type FROM {imported}.sponsor_logos ORDER BY owner').fetchall(),
                         [('approved', 'legacy'), ('approved', 'subscription')])
        self.assertEqual(self.pg.execute(f'SELECT expires_at FROM {imported}.participant_subscriptions').fetchone(),
                         (4294967297,))

    def write_telemetry(self, schema, expected):
        with self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {ident(self.role)}")
            for table in ("submissions", "goldbach_leases"):
                self.pg.execute(f"UPDATE {schema}.{table} SET ({TELEMETRY}) = (%s,%s,%s)", expected)

    def test_legacy_template_preserves_telemetry_in_export_and_reimport(self):
        schema, scope = self.import_core(self.template)
        self.web_telemetry(schema, scope, (None, None, None))
        expected = ("high", 2**40, 2**41)
        self.write_telemetry(schema, expected)
        output = self.template.with_name("export.sqlite3")
        export_sqlite(self.template, output, self.pg, schema)
        with closing(sqlite3.connect(output)) as sl:
            for table in ("submissions", "goldbach_leases"):
                self.assertEqual(sl.execute(f"SELECT {TELEMETRY} FROM {table}").fetchall(), [expected])
        self.web_telemetry(*self.import_core(output), expected)

    def test_import_and_export_preserve_submissions_active_index(self):
        from ops.postgres_core.transfer import pg_has_submissions_active_index

        schema, _ = self.import_core(self.template)
        self.assertTrue(pg_has_submissions_active_index(self.pg, schema))
        output = self.template.with_name("with-active-index.sqlite3")
        export_sqlite(self.template, output, self.pg, schema)
        with closing(sqlite3.connect(output)) as sl:
            objects, _ = read_schema(sl)
            self.assertIn("idx_submissions_active_state", objects["index"])
        reimported, _ = self.import_core(output)
        self.assertTrue(pg_has_submissions_active_index(self.pg, reimported))


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresHTTPTests(PostgresFixture, SubmissionContract, ThreeDatabaseHTTPFixture):
    def test_submission_priority_survives_legacy_template_and_reimport(self):
        import psycopg

        self.complete_native_submission()
        output = self.parent / "with-priority.sqlite3"
        second = "core_" + uuid.uuid4().hex
        with closing(psycopg.connect(TEST_DSN, autocommit=True)) as pg:
            table = ident(self.schema) + ".submissions"
            expected = pg.execute(f"SELECT id, priority FROM {table}").fetchall()
            self.assertEqual(len(expected), 1)
            self.assertGreater(expected[0][1], 0)  # The authenticated publish token used the priority queue.
            export_sqlite(self.template, output, pg, self.schema)
            with closing(sqlite3.connect(output)) as sl:
                read_schema(sl)
                self.assertEqual(sl.execute("SELECT id, priority FROM submissions").fetchall(), expected)
            try:
                import_sqlite(output, pg, second, pg.info.user)
                self.assertEqual(pg.execute(f"SELECT id, priority FROM {ident(second)}.submissions").fetchall(), expected)
            finally:
                pg.execute("DROP SCHEMA IF EXISTS " + ident("scope_" + second[5:]) + " CASCADE")
                pg.execute("DROP SCHEMA IF EXISTS " + ident(second) + " CASCADE")


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresVisibilityTests(PostgresFixture, VisibilityContract, ThreeDatabaseHTTPFixture):
    def test_handoff_public_projection_is_stable_and_tracks_visibility(self):
        from ops.phase1_handoff import public_scope
        before = public_scope(self.work)
        self.assertEqual(public_scope(self.work), before)
        self.call("/api/v1/desks/erdos/visibility", method="POST", scope="admin", visibility="public")
        self.assertNotEqual(public_scope(self.work), before)

    def test_scoped_verdict_index_keeps_types_and_prior_proofs(self):
        desk = self.app.DESKS["goldbach"]
        with desk.transaction(write=True) as db:
            for attempt, verdict in ((1, "ACCEPTED"), (2, "REJECTED")):
                body = dict(lemma_id="L-old", verdict=verdict, check_id=123, head_sha="abc")
                db.execute("INSERT INTO verdicts VALUES(?,?,?)", (7, attempt, json.dumps(body).encode()))
            hidden = dict(lemma_id=self.tid, verdict="ACCEPTED", check_id="456")
            db.execute("INSERT INTO verdicts VALUES(?,1,?)", (8, json.dumps(hidden).encode()))
            for run, kind, verdict in ((9, "cut", "ACCEPTED"), (11, "prove", "REJECTED"),
                                       (10, "refute", "ACCEPTED")):
                body = dict(lemma_id="L-cut", kind=kind, verdict=verdict, manifest={"note": "x" * 8192})
                db.execute("INSERT INTO verdicts VALUES(?,1,?)", (run, json.dumps(body).encode()))
        with desk.transaction() as db:
            rows = list(db.indexed_verdicts((self.tid, "L-cut")))
            self.assertEqual(len(rows), 1)
            lemma, payload, proved, attempts = rows[0]
            self.assertEqual((lemma, proved, attempts), ("L-old", True, 2))
            self.assertEqual(json.loads(payload), dict(lemma_id="L-old", verdict="REJECTED",
                             kind="prove", run_id=7, run_attempt=2, check_id=123, head_sha="abc"))
            all_rows = {key: (json.loads(value), proved, count)
                        for key, value, proved, count in db.indexed_verdicts(())}
            checks = {key: value["check_id"] for key, (value, _, _) in all_rows.items()}
            self.assertEqual(checks, {"L-old": 123, self.tid: "456", "L-cut": None})
            summary, proved, attempts = all_rows["L-cut"]
            self.assertEqual((summary["run_id"], summary["verdict"], proved, attempts),
                             (11, "REJECTED", False, 3))
            self.assertNotIn("manifest", summary)
