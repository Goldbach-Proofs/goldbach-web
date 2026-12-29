"""Schema drift checks using only synthetic, in-memory SQLite databases."""

import sqlite3
import unittest

from ops.sqlite_3db import schema


class SourceSchemaTests(unittest.TestCase):
    def connect(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        return db

    def test_snapshot_and_recovery_upgrade(self):
        self.assertEqual((len(set(schema.SOURCES)), len(set(schema.DESKS))), (21, 13))
        for upgraded, expected_count in ((False, 265), (True, 278)):
            total = 0
            for name in schema.SOURCES:
                with self.subTest(name=name, upgraded=upgraded):
                    db = self.connect()
                    schema.create_empty(db, name, include_recovery=upgraded)
                    schema.validate(db, name)
                    tables = {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
                    )}
                    total += len(tables)
                    self.assertEqual("consumed_recover_challenges" in tables,
                                     upgraded and name in schema.DESKS)
            self.assertEqual(total, expected_count)

    def test_click_target_schema_rejects_changed_composite_key(self):
        db = self.connect()
        schema.create_empty(db, "link-clicks", include_click_targets=True)
        schema.validate(db, "link-clicks")
        db.executescript("""DROP TABLE link_click_targets_daily;
                         CREATE TABLE link_click_targets_daily (
                           day TEXT NOT NULL, key TEXT NOT NULL, target TEXT NOT NULL,
                           total INTEGER NOT NULL DEFAULT 0,
                           PRIMARY KEY(day,target,key)) WITHOUT ROWID;""")
        with self.assertRaisesRegex(ValueError, "link_click_targets_daily"):
            schema.validate(db, "link-clicks")

    def test_history_is_per_desk_and_fresh_dev_has_no_history(self):
        for upgraded in (False, True):
            db = self.connect()
            schema.create_empty(db, "verdicts", include_recovery=upgraded)
            db.execute("DROP TABLE goldbach_baseline_replays")
            with self.assertRaisesRegex(ValueError, "goldbach_baseline_replays"):
                schema.validate(db, "verdicts")
            # This exact inventory is valid for erdos. It is incomplete for verdicts.
            schema.validate(db, "erdos")
            for table in ("dynamic_routes", "dynamic_task_audit", "dynamic_tasks"):
                db.execute(f"DROP TABLE {table}")
            if upgraded:
                for name in schema.DESKS:
                    schema.validate(db, name)
            else:
                with self.assertRaisesRegex(ValueError, "dynamic_tasks"):
                    schema.validate(db, "verdicts")

    def test_three_lease_column_orders(self):
        source = self.connect()
        schema.create_empty(source, "verdicts")
        statements = dict(source.execute(
            "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
            " ORDER BY rowid"
        ))
        # The fixture has one declaration per line, including the comma inside CHECK(...).
        lines = statements["goldbach_leases"].splitlines()[1:-1]
        fields = {line.split()[0]: line.strip().rstrip(",") for line in lines}
        self.assertEqual(len(fields), 38)
        original = list(fields)
        # The second and third layouts gained kind/target_module earlier. In the
        # third, the reward and receipt fields also predate the proof diagnostics.
        earlier_kind = original[:17] + original[23:25] + original[17:23] + original[25:]
        earlier_pool = earlier_kind[:27] + earlier_kind[34:] + earlier_kind[27:34]
        for order, nineteenth in ((original, "model"), (earlier_kind, "target_module"),
                                  (earlier_pool, "target_module")):
            with self.subTest(columns=order):
                self.assertEqual(order[18], nineteenth)
                db = self.connect()
                statements["goldbach_leases"] = (
                    "CREATE TABLE goldbach_leases (" + ", ".join(fields[k] for k in order) + ")"
                )
                db.executescript(";\n".join(statements.values()) + ";")
                schema.validate(db, "verdicts")

    def test_reject_missing_extra_and_changed_objects(self):
        for sql, obj in (
            ("ALTER TABLE goldbach_leases DROP COLUMN private_diagnostic", "goldbach_leases"),
            ("ALTER TABLE goldbach_leases ADD COLUMN surprise TEXT", "goldbach_leases"),
            ("DROP TABLE dynamic_task_audit", "dynamic_task_audit"),
            ("DROP TABLE verdicts", "verdicts"),
            ("DROP INDEX consumed_recover_challenges_expires", "consumed_recover_challenges_expires"),
            ("CREATE INDEX extra ON verdicts(body)", "extra"),
            ("DROP INDEX shared_receipt; CREATE INDEX shared_receipt ON goldbach_leases(receipt_id)"
             " WHERE receipt_id IS NOT NULL", "shared_receipt"),
            ("CREATE TRIGGER side_effect AFTER DELETE ON verdicts BEGIN DELETE FROM reward_shares; END",
             "side_effect"),
            ("DROP VIEW public_reward_pools; CREATE VIEW public_reward_pools AS SELECT * FROM reward_pools",
             "public_reward_pools"),
        ):
            with self.subTest(sql=sql):
                db = self.connect()
                schema.create_empty(db, "verdicts", include_recovery=True)
                db.executescript(sql)
                with self.assertRaisesRegex(ValueError, obj):
                    schema.validate(db, "verdicts")

    def test_reject_constraint_drift_with_identical_column_names(self):
        for name, table, before, after in (
            ("verdicts", "reward_shares", "CHECK(numerator>0)", "CHECK(numerator>=0)"),
            ("verdicts", "reward_shares", "REFERENCES reward_pools(id)", ""),
            ("verdicts", "goldbach_leases", "DEFAULT 'prove'", "DEFAULT 'PROVE'"),
            ("platform", "actors", "COLLATE NOCASE", ""),
            ("page-views", "visitor_ips", "WITHOUT ROWID", ""),
            ("fact-graph", "nodes", "id TEXT PRIMARY KEY,\n    desk TEXT NOT NULL,",
             "desk TEXT NOT NULL,\n    id TEXT PRIMARY KEY,"),
            ("fact-graph", "edges", "PRIMARY KEY (src, dst, kind)", "PRIMARY KEY (dst, src, kind)"),
        ):
            with self.subTest(table=table, change=before):
                source = self.connect()
                schema.create_empty(source, name)
                db = self.connect()
                for obj, sql in source.execute(
                    "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL"
                    " AND name NOT GLOB 'sqlite_*' ORDER BY rowid"
                ):
                    if obj == table:
                        self.assertIn(before, sql)
                        sql = sql.replace(before, after)
                    db.execute(sql)
                with self.assertRaisesRegex(ValueError, table):
                    schema.validate(db, name)

    def test_submissions_active_state_optional_index(self):
        from pathlib import Path
        import tempfile
        from deploy.web.control_plane.store import PlatformStore

        # Source schema validator accepts baseline platform without index and upgraded platform with index
        db = self.connect()
        schema.create_empty(db, "platform", include_submissions_active_index=True)
        schema.validate(db, "platform")
        self.assertTrue(schema.validate_submissions_active_index(db))

        # Drifted partial index definition is rejected
        db.executescript(
            "DROP INDEX idx_submissions_active_state;"
            "CREATE INDEX idx_submissions_active_state ON submissions(state) WHERE state = 'queued';"
        )
        with self.assertRaisesRegex(ValueError, "idx_submissions_active_state"):
            schema.validate(db, "platform")
        with self.assertRaisesRegex(ValueError, "active-state index"):
            schema.validate_submissions_active_index(db)

        # Fresh PlatformStore installs the index and SQLite uses it for active submission counts
        with tempfile.TemporaryDirectory() as td:
            store = PlatformStore(Path(td) / "vault")
            self.addCleanup(store.close)
            plan = " ".join(
                str(r["detail"])
                for r in store._conn.execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT desk, task_id, COUNT(*) FROM submissions "
                    "WHERE state IN ('queued', 'running') GROUP BY desk, task_id"
                ).fetchall()
            )
            self.assertIn("idx_submissions_active_state", plan)
