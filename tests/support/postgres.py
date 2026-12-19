"""Create a private role and schema in an explicitly selected test database."""
import json
import os
import secrets
import sqlite3
import uuid
from contextlib import closing

from ops.postgres_core.schema import ident, read_schema
from ops.postgres_core.transfer import export_sqlite, import_sqlite
from ops.sqlite_3db import files
from tests import FIXTURES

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
            target.executescript("BEGIN;\n" + (FIXTURES / "core-staging-schema.sql").read_text())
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

    def connection(self,filename,*,write=False):
        if filename != "goldbach.sqlite3":
            return super().connection(filename, write=write)
        from deploy.web.core_postgres import connect
        return closing(connect(self.work / filename, read_only=not write))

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
        self.assertEqual(files.digest(self.graph),files.digest(self.work / "fact-graph.sqlite"))
