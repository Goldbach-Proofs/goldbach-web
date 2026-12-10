"""Reviewed staging variants, generated locally. Never use a live snapshot in CI."""
from contextlib import closing
import sqlite3

from ops.sqlite_3db import convert, schema

if __package__:
    from .test_sqlite_3db_migration import SnapshotFixture
else:
    from test_sqlite_3db_migration import SnapshotFixture


def add_staging_desks(case):
    """Mirror the 15 desk inventories, including four opening-only databases."""
    case.edit("platform", """
        INSERT INTO desks(slug,title_zh,title_en,created_at)
        VALUES('planar-jacobian','','',1),('tfc','','',2);
    """)
    for name in ("planar-jacobian", "tfc"):
        case.paths[name] = case.state / (name + ".sqlite3")
        with closing(sqlite3.connect(case.paths[name])) as db:
            schema.create_empty(db, name, include_recovery=True)
    for name in schema.DESKS:
        case.edit(name, schema._sections()["open-gap"] +
                  ("" if name == "erdos" else schema._sections()["recovery"]))
    for i, name in enumerate(("legendre", "sieve-parity", "planar-jacobian", "tfc"), 1):
        case.edit(name, f"""
            DROP TABLE verdicts;
            INSERT INTO goldbach_task_openings(gap,opened_at) VALUES('shared',{i});
        """)
    case.edit("contributor-links", """
        CREATE TABLE mirrored_cdn_logos (logo_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
        INSERT INTO mirrored_cdn_logos VALUES(7,13),(11,42);
    """)


class StagingMigrationTests(SnapshotFixture):
    def test_staging_opening_only_desks_and_logos_round_trip(self):
        add_staging_desks(self)
        before = self.snapshot()
        report = self.migrate()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(report["summary"]["source_databases"], 23)
        self.assertEqual(report["summary"]["uninitialized_verdicts_desks"],
                         ["legendre", "planar-jacobian", "sieve-parity", "tfc"])
        self.assertEqual(report["outputs"][convert.CORE]["business_tables"], 51)
        logos = report["sources"]["contributor-links"]["checks"]["mirrored_cdn_logos"]
        self.assertEqual(logos["rows"], 2)
        self.assertEqual(logos["source_sha256"], logos["target_sha256"])
        self.assertEqual(logos["source_sha256"], logos["split_sha256"])
        with convert.reader(self.out / convert.CORE) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM desk_sequences").fetchone(), (75,))
            self.assertEqual(db.execute("SELECT count(*) FROM verdicts").fetchone(), (0,))
            self.assertEqual(db.execute(
                "SELECT desk,opened_at FROM goldbach_task_openings WHERE gap='shared' ORDER BY opened_at"
            ).fetchall(), [("legendre", 1), ("sieve-parity", 2), ("planar-jacobian", 3), ("tfc", 4)])
            self.assertEqual(db.execute("SELECT logo_id, revision FROM mirrored_cdn_logos ORDER BY logo_id")
                             .fetchall(), [(7, 13), (11, 42)])

    def test_incomplete_new_desk_set_and_missing_platform_slug_fail_closed(self):
        add_staging_desks(self)
        path = self.paths["tfc"]
        path.rename(self.parent / path.name)
        with self.assertRaisesRegex(ValueError, "tfc"):
            self.migrate()
        self.assert_clean()
        (self.parent / path.name).rename(path)
        self.edit("platform", "DELETE FROM desks WHERE slug='planar-jacobian'")
        with self.assertRaisesRegex(ValueError, "desks.slug"):
            self.migrate()
        self.assert_clean()

    def test_missing_verdicts_rejects_other_desk_activity_and_deleted_rows(self):
        add_staging_desks(self)
        for desk, sql in (
                ("tfc", "INSERT INTO goldbach_check_failures VALUES(1,2,'g','user',3,'h')"),
                ("sieve-parity", "INSERT INTO sqlite_sequence VALUES('point_adjustments',1)"),
                ("legendre", "INSERT INTO workbench_sessions VALUES('a','b',2)"),
                ("planar-jacobian", "DROP TABLE consumed_recover_challenges"),
                ("erdos", "DROP TABLE verdicts")):
            with self.subTest(desk=desk):
                self.edit(desk, sql)
                with convert.reader(self.paths[desk]) as db, self.assertRaisesRegex(ValueError, "verdicts"):
                    schema.validate(db, desk)

    def test_changed_mirror_and_open_gap_definitions_fail_closed(self):
        add_staging_desks(self)
        for name, sql, reason in (
                ("contributor-links", """DROP TABLE mirrored_cdn_logos;
                    CREATE TABLE mirrored_cdn_logos (logo_id INTEGER PRIMARY KEY, revision INTEGER);""",
                 "mirrored_cdn_logos"),
                ("verdicts", """DROP INDEX goldbach_leases_open_gap;
                    CREATE INDEX goldbach_leases_open_gap ON goldbach_leases(gap, expires_at, submitted_at,
                        reward_pool_id, received_at) WHERE released_at IS NULL;""", "goldbach_leases_open_gap")):
            with self.subTest(name=name):
                self.edit(name, sql)
                with convert.reader(self.paths[name]) as db, self.assertRaisesRegex(ValueError, reason):
                    schema.validate(db, name)
