"""The signed HTTP suite on a native PostgreSQL core, including export of post-cutover writes."""
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

if __package__:
    from . import test_three_db_http as http
else:
    import test_three_db_http as http

from ops.postgres_core.schema import ident, read_schema
from ops.postgres_core.transfer import export_sqlite, import_sqlite

TEST_DSN = os.environ.get("GOLDBACH_TEST_POSTGRES")


LEGACY_DDL = Path(__file__).parent / "fixtures/core-staging-schema.sql"
TELEMETRY = "reasoning_effort, token_usage, task_time_ms"
TELEMETRY_DDL = ("reasoning_effort TEXT", "token_usage BIGINT", "task_time_ms BIGINT")


class TelemetrySchemaTests(unittest.TestCase):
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
        from ops.phase1_writer import _validate_postgres_telemetry
        from ops.postgres_core.transfer import add_telemetry_columns, migrate_submission_telemetry, pg_columns
        import psycopg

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

    def test_open_governance_migration_replay_and_app_grants(self):
        from ops.postgres_core.transfer import migrate_open_governance

        with patch("ops.postgres_core.transfer.add_open_governance_tables", return_value=[]):
            schema, _ = self.import_core(self.template)
        generation = self.pg.execute(
            f"SELECT generation FROM {ident(schema)}.core_authority WHERE singleton"
        ).fetchone()[0]
        # Migration must be idempotent across repeated replays and grant DML to the app role.
        for _ in range(2):
            migrate_open_governance(self.pg, schema, self.role, generation=generation)
        for tbl in ("point_wallets", "point_ledger", "bounties", "bounty_pledges", "self_claims", "thanks_vouchers"):
            self.assertTrue(
                self.pg.execute(
                    f"SELECT has_table_privilege(%s, '{schema}.{tbl}', 'INSERT')", (self.role,)
                ).fetchone()[0]
            )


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
            target.executescript("BEGIN;\n" + (Path(__file__).parent / "fixtures/core-staging-schema.sql").read_text())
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

    def test_open_governance_pg17_end_to_end_and_parallel_transactions(self):
        import threading
        import time
        import psycopg
        from deploy.web.control_plane import open_governance as og
        from tests.test_open_governance import _BaseOpenGovernanceTest as Kit

        cp = self.rt.current_app.CONTROL_PLANE
        store = cp.store
        orig_points_fn = store.contributor_points_fn
        self.addCleanup(setattr, store, "contributor_points_fn", orig_points_fn)

        def req(method, path, body=None, *, token="", headers=None):
            from tests.test_open_governance import _FakeHandler
            h = _FakeHandler(method, path, body, token=token, headers=headers)
            cp.handle_request(h, method)
            return h.status, h.json()

        def complete_job(job_id, body):
            with store._tx():
                job_row = store._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                outcome, _, _ = store._complete_job_locked(job_row, body=body, now=int(time.time()))
                return outcome

        store.contributor_points_fn = lambda h, uid=None: 25000
        a = store.issue_token("pg-alice", ["submit"])
        c = store.issue_token("pg-carol", ["submit"])
        adm = store.issue_token("pg-admin", ["admin", "publish", "submit"])

        # 1. Disabled by default: wallet & voucher GET MUST return 503 and write ZERO rows!
        st_dis, err_dis = req("GET", "/api/v1/wallet", token=a["token"])
        self.assertEqual(st_dis, 503)
        self.assertEqual(err_dis["error"], "open_governance_disabled")
        self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM point_wallets").fetchone()[0], 0)
        self.assertEqual(store._conn.execute("SELECT COUNT(*) FROM point_ledger").fetchone()[0], 0)

        # 2. Partial config merge preserves cap=100 and leaves unmentioned sub-flags False!
        og.save_settings(store, {"initial_spendable_cap": 100, "bounty_publish_delay_sec": 0}, actor_handle="pg-admin")
        saved = og.save_settings(store, {"enabled": True, "bounties_enabled": True}, actor_handle="pg-admin")
        self.assertEqual(saved["initial_spendable_cap"], 100)
        self.assertFalse(saved["thanks_enabled"])
        self.assertFalse(saved["self_claims_enabled"])

        # Both equal users get identical 100 spendable balance (no early-query leakage)
        _, wa = req("GET", "/api/v1/wallet", token=a["token"])
        _, wc = req("GET", "/api/v1/wallet", token=c["token"])
        self.assertEqual(wa["ledgers"]["spendable_balance"], 100)
        self.assertEqual(wc["ledgers"]["spendable_balance"], 100)

        # 3. Bounty create + strict Idempotency-Key conflict on changed task or TTL
        t1 = Kit._sample_bounty_task(self, "pglocal")
        st_b, b = req("POST", "/api/v1/bounties", {"desk": "goldbach", "stake": 80, "task": t1},
                      token=a["token"], headers={"Idempotency-Key": "pg-idem-1"})
        self.assertEqual(st_b, 201)
        st_rep, rep = req("POST", "/api/v1/bounties", {"desk": "goldbach", "stake": 80, "task": t1},
                          token=a["token"], headers={"Idempotency-Key": "pg-idem-1"})
        self.assertEqual(st_rep, 200)
        self.assertTrue(rep["idempotent_replay"])
        st_conf, _ = req("POST", "/api/v1/bounties",
                         {"desk": "goldbach", "stake": 80, "ttl_days": 2, "task": Kit._sample_bounty_task(self, "pgdiff")},
                         token=a["token"], headers={"Idempotency-Key": "pg-idem-1"})
        self.assertEqual(st_conf, 409)

        # 4. Real parallel independent PostgreSQL 17 transactions racing CAS on bounties!
        chk = complete_job(b["bounty"]["draft_job_id"], {"verdict": "accepted"})
        bid = b["bounty"]["id"]
        barrier = threading.Barrier(2)
        cas_wins = []

        def _pg_cas_worker(ev_id: str, new_status: str):
            with closing(psycopg.connect(TEST_DSN)) as conn:
                barrier.wait(timeout=5)
                with conn.transaction():
                    cur = conn.execute(
                        f"UPDATE {ident(self.schema)}.bounties "
                        "SET status=%s, settled_payout=total_escrow, settled_refund=0, settled_burn=0, "
                        "settlement_event_id=%s, settled_at=1, updated_at=1 "
                        "WHERE id=%s AND status IN ('pending_open','open')",
                        (new_status, ev_id, bid),
                    )
                    cas_wins.append(cur.rowcount)

        w1 = threading.Thread(target=_pg_cas_worker, args=(f"pg:race:1:{bid}", "settled_proved"))
        w2 = threading.Thread(target=_pg_cas_worker, args=(f"pg:race:2:{bid}", "settled_refuted"))
        w1.start(); w2.start(); w1.join(timeout=10); w2.join(timeout=10)
        self.assertEqual(sorted(cas_wins), [0, 1])

        # 5. BountyExpirySweeper automatic catch-up on PostgreSQL 17
        og.save_settings(store, {"initial_spendable_cap": 500}, actor_handle="pg-admin")
        st_e, be = req("POST", "/api/v1/bounties",
                       {"desk": "goldbach", "stake": 80, "task": Kit._sample_bounty_task(self, "pgexp")},
                       token=c["token"], headers={"Idempotency-Key": "pg-exp-1"})
        self.assertEqual(st_e, 201)
        chke = complete_job(be["bounty"]["draft_job_id"], {"verdict": "accepted"})
        with store._tx():
            store._conn.execute("UPDATE bounties SET expires_at = ? WHERE id = ?", (int(time.time()) - 5, be["bounty"]["id"]))
        cp.bounty_expiry_sweeper.sweep_once()
        be_row = store._conn.execute(
            "SELECT status, settled_refund, settled_burn FROM bounties WHERE id = ?",
            (be["bounty"]["id"],),
        ).fetchone()
        self.assertEqual(be_row["status"], "expired_refunded")
        self.assertEqual(int(be_row["settled_refund"]), 76)
        self.assertEqual(int(be_row["settled_burn"]), 4)
        self.assertEqual(store._conn.execute("SELECT status FROM tasks WHERE id = ?", (chke["bounty"]["task_id"],)).fetchone()[0], "closed")

        # 6. Self-claim promote (+50 on 1950 base) -> NO voucher minted; revoke -> point_adjustments net 0 & 1950 restored!
        ts = int(time.time())
        store.contributor_points_fn = lambda h, uid=None: 0
        d = store.issue_token("pg-dave", ["submit"])
        ident_d = {"actor_id": d["actor_id"], "handle": "pg-dave"}
        with store._tx():
            for idx, pts, mod in ((1, 1950, "Conjectures.Goldbach.PgSample1"), (2, 0, "Community.SelfClaims.PgSample2")):
                fn = "lean/" + mod.replace(".", "/") + ".lean"
                store._conn.execute(
                    """INSERT INTO tasks(id,desk,route_id,module,file,statement,statement_sha256,
                       origin,status,points_base,opened_at,created_at,updated_at)
                       VALUES(?,'goldbach','default',?,?,?,?,'dynamic','open',1,?,?,?)""",
                    (f"pg_fix_{idx}", mod, fn, f"{idx} = {idx}", str(idx) * 64, ts, ts, ts),
                )
                store._conn.execute(
                    """INSERT INTO submissions(id,desk,task_id,kind,module,entry_file,actor_id,handle,
                       bundle_sha256,file_count,total_bytes,files_json,uses_grh,state,points_awarded,created_at)
                       VALUES(?,'goldbach',?,'prove',?,?,?,'pg-dave',?,1,10,'[]',0,'accepted',?,?)""",
                    (f"pg_sub_{idx}", f"pg_fix_{idx}", mod, fn, d["actor_id"], str(idx) * 64, pts, ts),
                )
        og.save_settings(store, {"thanks_enabled": True, "self_claims_enabled": True}, actor_handle="pg-admin")
        pre = og.get_wallet_snapshot(store, ident_d)
        self.assertEqual(pre["ledgers"]["official_points"], 1950)
        self.assertEqual(pre["thanks"]["available_vouchers"], 0)
        cl = og.submit_self_claim(store, ident=ident_d, desk="goldbach", parent_task_id="pg_fix_1",
                                  submission_id="pg_sub_2", module_name="Community.SelfClaims.PgSample2")
        og.promote_self_claim(store, claim_id=cl["id"], actor_handle="pg-admin", official_bonus_points=50)
        post = og.get_wallet_snapshot(store, ident_d)
        self.assertEqual(post["ledgers"]["official_points"], 2000)
        self.assertEqual(post["thanks"]["available_vouchers"], 0)  # Promotion MUST NOT mint voucher!
        og.revoke_self_claim(store, claim_id=cl["id"], actor_handle="pg-admin", reason="incorrect assumption")
        rev = og.get_wallet_snapshot(store, ident_d)
        self.assertEqual(rev["ledgers"]["official_points"], 1950)
        self.assertEqual(rev["ledgers"]["reputation_self_claim"], 0)
        adj = store._conn.execute(
            "SELECT points FROM point_adjustments WHERE handle = 'pg-dave' ORDER BY id ASC"
        ).fetchall()
        self.assertEqual([int(r[0]) for r in adj], [50, -50])
        # Reset bounty escrow on the directly-CAS'd PG bounty row so FK/integrity checks remain spotless.
        with store._tx():
            store._conn.execute("UPDATE point_wallets SET escrow_locked = 0 WHERE identity_key = ?", (wa["identity_key"],))


@unittest.skipUnless(TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresVisibilityTests(PostgresFixture, http.DeskVisibilityTests):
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
