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
        impact.ensure_schema(self.db)

    def tearDown(self):
        self.db.close()

    def settle(self, sources, points=1000):
        return impact.settle(
            self.db, desk="goldbach", task_id="T", statement_sha256="target-sha",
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
        count = self.db.execute("SELECT count(*) FROM impact_rewards").fetchone()[0]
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

    def test_unmigrated_database_reads_as_no_impact(self):
        empty = sqlite3.connect(":memory:")
        self.addCleanup(empty.close)
        self.assertFalse(impact.tables_ready(empty))
        self.assertEqual(impact.site_totals(empty, 100), {})
        self.assertEqual(impact.handle_totals(empty, 100), {})
        self.assertIsNone(impact.task_impact(empty, "T"))

    def test_desk_public_status_adds_impact_to_points_but_not_available_wallet(self):
        from deploy.desk import Desk
        now = 1_800_000_000
        with TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "impact.sqlite", [], b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute(
                    """INSERT INTO impact_settlements
                       (id,desk,task_id,statement_sha256,proof_submission_id,proof_module,
                        proof_sha256,base_points,status,contributor_count,created_at,settled_at)
                       VALUES ('s','goldbach','T','sha','p','M','sha',1000,'settled',1,?,?)""",
                    (now - 100, now - 90),
                )
                conn.execute(
                    """INSERT INTO impact_rewards
                       (settlement_id,github_uid,handle,numerator,denominator,credited_at)
                       VALUES ('s',11,'alice',1000,1,?)""",
                    (now - 90,),
                )
            with patch("deploy.web.desk.scoring.time.time", return_value=now):
                board = desk.public_status()["rankings"]["all_time"]
            self.assertEqual(board[0]["points"], 1000)
            self.assertEqual(board[0]["impact_points"], 1000)
            with desk.transaction() as conn:
                self.assertEqual(desk.wallet_earnings(conn, 11, now), 0)


if __name__ == "__main__":
    unittest.main()
