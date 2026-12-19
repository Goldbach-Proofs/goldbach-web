import sqlite3
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from deploy.web import impact


class ImpactScoreTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE verified_proofs(module TEXT PRIMARY KEY, submission_id TEXT);
            CREATE TABLE submissions(id TEXT PRIMARY KEY, handle TEXT);
            CREATE TABLE actor_identities(github_uid INTEGER, handle TEXT, updated_at INTEGER);
            CREATE TABLE control_plane_settings(
                key TEXT PRIMARY KEY, value_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL);
        """)
        for i, module, handle in (
            (1, "Research.A", "alice"), (2, "Research.B", "bob"),
            (3, "Research.C", "carol"), (4, "Research.D", "dave"),
            (5, "Research.E", "erin"), (1, "Research.A2", "alice"),
        ):
            sid = "s" + module.rsplit(".", 1)[1]
            self.db.execute("INSERT INTO submissions VALUES (?,?)", (sid, handle))
            self.db.execute("INSERT INTO actor_identities VALUES (?,?,?)", (i, handle, i))
            self.db.execute("INSERT INTO verified_proofs VALUES (?,?)", (module, sid))

    def tearDown(self):
        self.db.close()

    def settle(self, sources, points=1000, *, desk="goldbach"):
        return impact.settle(
            self.db, desk=desk, task_id="T", statement_sha256="target-sha",
            proof_submission_id="target", proof_module="Research.T",
            proof_sha256="proof-sha", base_points=points, sources=sources, now=100,
        )

    def test_direct_imports_only_and_account_dedup(self):
        result = self.settle({
            "lean/Research/T.lean": b"import Research.A\nimport Research.B\nimport Research.C\nimport Research.D\n",
            "lean/Research/H.lean": b"import Research.A\nimport Research.A2\nimport Mathlib.Tactic\n",
            "lean/Research/H2.lean": b"import Research.A2\n",
        })
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["contributor_count"], 4)
        self.assertEqual([(r["handle"], r["numerator"], r["denominator"]) for r in result["rewards"]],
                         [("alice", 1000, 4), ("bob", 1000, 4), ("carol", 1000, 4), ("dave", 1000, 4)])
        self.assertEqual(sum(Fraction(r["numerator"], r["denominator"]) for r in result["rewards"]), 1000)
        self.assertEqual(impact.direct_imports({"lean/Research/T.lean": b"import Research.A\nimport Research.E\n"}),
                         {"Research.A": ["Research.T"], "Research.E": ["Research.T"]})

    def test_second_call_is_idempotent(self):
        sources = {"lean/Research/T.lean": b"import Research.A\n"}
        first = self.settle(sources)
        second = self.settle(sources)
        self.assertEqual(first["id"], second["id"])
        count = self.db.execute(
            "SELECT count(*) FROM control_plane_settings WHERE key LIKE 'impact:v1:r:%'"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_no_platform_imports_is_a_zero_settlement(self):
        result = self.settle({"lean/Research/T.lean": b"import Mathlib.Tactic\n"})
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["contributor_count"], 0)
        self.assertEqual(result["rewards"], [])

    def test_unresolved_author_blocks_payment(self):
        self.db.execute("DELETE FROM actor_identities WHERE handle='bob'")
        result = self.settle({"lean/Research/T.lean": b"import Research.A\nimport Research.B\n"})
        self.assertEqual(result["status"], "pending_author")
        self.assertEqual(result["rewards"], [])
        self.db.execute("INSERT INTO actor_identities VALUES (2,'bob',2)")
        result = self.settle({"lean/Research/T.lean": b"import Research.A\nimport Research.B\n"})
        self.assertEqual(result["status"], "settled")
        self.assertEqual(result["contributor_count"], 2)

    def test_totals_include_recent_hour_and_exact_share(self):
        self.settle({"lean/Research/T.lean": b"import Research.A\nimport Research.B\nimport Research.C\n"}, points=100)
        totals = impact.site_totals(self.db, 100)
        self.assertAlmostEqual(totals[1]["total"], 100 / 3)
        self.assertAlmostEqual(totals[1]["hour"], 100 / 3)
        self.assertEqual(totals[1]["count"], 1)

    def test_desk_filter_matches_the_whole_slug_literally(self):
        for desk, points in (("lab_a", 10), ("lab_ab", 20), ("labxa", 40)):
            self.settle({"lean/Research/T.lean": b"import Research.A\n"}, points, desk=desk)
        self.assertEqual(impact.handle_totals(self.db, 100, desk="lab_a")["alice"]["total"], 10)
        self.assertEqual(impact.handle_totals(self.db, 100, desk="lab"), {})
        self.assertEqual(impact.site_totals(self.db, 100)[1]["total"], 70)

    def test_reward_range_ignores_other_settings_in_both_queries(self):
        for suffix in ("report", "revision:1", "s:unrelated"):
            impact._put_setting(self.db, impact.KEY_ROOT + suffix, {"other": 1}, 90, "goldbach:T")
        self.assertFalse(impact._has_any_rewards(self.db))
        self.settle({"lean/Research/T.lean": b"import Research.A\n"})
        self.assertEqual(impact.site_totals(self.db, 100)[1]["total"], 1000)
        self.assertEqual(impact.handle_totals(self.db, 100, desk="goldbach")["alice"]["total"], 1000)

    def test_unmigrated_database_reads_as_no_impact(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        self.assertFalse(impact.tables_ready(empty))
        self.assertEqual(impact.site_totals(empty, 100), {})
        self.assertEqual(impact.handle_totals(empty, 100), {})
        self.assertIsNone(impact.task_impact(empty, "goldbach", "T", "sha"))

    def test_desk_public_status_adds_impact_to_points_but_not_available_wallet(self):
        from deploy.desk import Desk
        now = 1_800_000_000
        with TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "impact.sqlite", [], b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute("""CREATE TABLE control_plane_settings(
                    key TEXT PRIMARY KEY, value_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL)""")
                impact._put_setting(
                    conn, impact.REWARD_PREFIX + "s:11",
                    {"github_uid": 11, "handle": "alice", "numerator": 1000,
                     "denominator": 1, "credited_at": now - 90}, now - 90, "test")
            with patch("deploy.web.desk.scoring.time.time", return_value=now):
                board = desk.public_status()["rankings"]["all_time"]
            self.assertEqual(board[0]["points"], 1000)
            self.assertEqual(board[0]["impact_points"], 1000)
            with desk.transaction() as conn:
                self.assertEqual(desk.wallet_earnings(conn, 11, now), 0)


class ThreeDatabaseImpactTests(unittest.TestCase):
    def test_public_status_reads_impact_with_shared_settings_present(self):
        from deploy.desk import Desk
        from ops.sqlite_3db import schema
        if __package__:
            from .test_sqlite_3db_lifecycle import CORE, bootstrap, database, raw_copy
        else:
            from test_sqlite_3db_lifecycle import CORE, bootstrap, database, raw_copy

        with TemporaryDirectory() as directory:
            root = Path(directory)
            raw_copy(root)
            with database(root / CORE) as db:
                schema.create_agent_exchange(db)
            bootstrap(root)
            desk = Desk.from_three_db(root, [dict(id="g", statement="g")], b"local")

            # Standby builds a board before the site ranking cache is warm.
            before = desk.public_status()["rankings"]["all_time"]
            self.assertFalse(any(row.get("impact_points") for row in before))
            with database(root / CORE) as db:
                impact._put_setting(
                    db, impact.REWARD_PREFIX + "s:11",
                    {"github_uid": 11, "handle": "alice", "numerator": 100,
                     "denominator": 2, "credited_at": 100}, 100, "goldbach:T")
            board = desk.public_status()["rankings"]["all_time"]
            credited = {row["handle"]: row["impact_points"] for row in board if "impact_points" in row}
            self.assertEqual(credited, {"alice": 50})


if __name__ == "__main__":
    unittest.main()
