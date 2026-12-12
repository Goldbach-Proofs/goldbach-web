"""The signed HTTP suite on a native PostgreSQL core, including export of post-cutover writes."""
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import unittest
import uuid

if __package__:
    from . import test_three_db_http as http
else:
    import test_three_db_http as http

from ops.postgres_core.schema import ident, read_schema
from ops.postgres_core.transfer import export_sqlite, import_sqlite

TEST_DSN = os.environ.get("GOLDBACH_TEST_POSTGRES")


class PostgresFixture:
    def configure_core(self, creds):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        self.schema = "core_" + uuid.uuid4().hex
        role = "test_" + uuid.uuid4().hex
        password = secrets.token_hex(32)
        admin = psycopg.connect(TEST_DSN, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role),sql.Literal(password)))
        self.addCleanup(admin.execute,"DROP ROLE " + ident(role))
        for schema in (self.schema,"scope_" + self.schema.removeprefix("core_")):
            self.addCleanup(admin.execute,"DROP SCHEMA IF EXISTS " + ident(schema) + " CASCADE")
        params = conninfo_to_dict(TEST_DSN)
        params.update(user=role,password=password)
        (creds / "core-postgres").write_text(make_conninfo(**params))
        core = self.work / "goldbach.sqlite3"
        template = self.parent / "staging-layout.sqlite3"
        with closing(sqlite3.connect(template)) as target, closing(sqlite3.connect(core)) as source:
            target.executescript((Path(__file__).parent / "fixtures/core-staging-schema.sql").read_text())
            objects,tables = read_schema(target)
            # Test fixtures model several older app snapshots. Put their seed records in the deployed layout.
            for name in objects["trigger"]:
                target.execute("DROP TRIGGER " + ident(name))
            for t in tables:
                source_cols = [r[1] for r in source.execute(f"PRAGMA table_info({ident(t.name)})")]
                columns = [c for c in t.columns if c in source_cols]
                if columns:
                    fields = ",".join(map(ident,columns))
                    target.executemany(f"INSERT INTO {ident(t.name)}({fields}) VALUES ({','.join('?' for _ in columns)})",
                                       source.execute(f"SELECT {fields} FROM {ident(t.name)}"))
            for ddl in objects["trigger"].values():
                target.execute(ddl)
            target.commit()
        import_sqlite(template,admin,self.schema,role)
        self.template = template
        receipt = self.work / "workspace.json"
        receipt.write_text(json.dumps(dict(json.loads(receipt.read_bytes()),postgres_schema=self.schema)))

    def connection(self,filename):
        if filename != "goldbach.sqlite3":
            return super().connection(filename)
        from deploy.web.core_postgres import connect
        return closing(connect(self.work / filename,read_only=True))

    def tearDown(self):
        import psycopg
        target = self.parent / "restored.sqlite3"
        with closing(psycopg.connect(TEST_DSN,autocommit=True)) as pg:
            counts = export_sqlite(self.template,target,pg,self.schema)
        self.assertGreater(sum(counts.values()), 0)
        with closing(sqlite3.connect(target)) as restored:
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(restored.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.before,self.snapshot())
        self.assertEqual(http.files.digest(self.graph),http.files.digest(self.work / "fact-graph.sqlite"))


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresHTTPTests(PostgresFixture, http.ThreeDatabaseHTTPTests):
    def test_submission_priority_survives_legacy_template_and_reimport(self):
        import psycopg

        self.test_native_submission_and_signed_completion()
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
class PostgresVisibilityTests(PostgresFixture, http.DeskVisibilityTests):
    def test_scoped_verdict_index_keeps_types_and_prior_proofs(self):
        desk = self.app.DESKS["goldbach"]
        with desk.transaction(write=True) as db:
            for attempt, verdict in ((1, "ACCEPTED"), (2, "REJECTED")):
                body = dict(lemma_id="L-old", verdict=verdict, check_id=123, head_sha="abc")
                db.execute("INSERT INTO verdicts VALUES(?,?,?)", (7, attempt, json.dumps(body).encode()))
            hidden = dict(lemma_id=self.tid, verdict="ACCEPTED", check_id="456")
            db.execute("INSERT INTO verdicts VALUES(?,1,?)", (8, json.dumps(hidden).encode()))
        with desk.transaction() as db:
            rows = list(db.indexed_verdicts((self.tid,)))
            self.assertEqual(len(rows), 1)
            lemma, payload, proved, attempts = rows[0]
            self.assertEqual((lemma, proved, attempts), ("L-old", True, 2))
            self.assertEqual(json.loads(payload), dict(lemma_id="L-old", verdict="REJECTED",
                             kind="prove", run_id=7, run_attempt=2, check_id=123, head_sha="abc"))
            checks = {key: json.loads(value)["check_id"] for key, value, *_ in db.indexed_verdicts(())}
            self.assertEqual(checks, {"L-old": 123, self.tid: "456"})
