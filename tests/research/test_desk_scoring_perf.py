"""Regression tests for desk counts in public status and progress reads."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy.desk import Desk


class AssignmentSummaryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.desk = Desk(Path(folder) / "desk.sqlite3", [], b"test")

    def check_summary(self, now, sessions, active, assignments):
        with patch("deploy.web.desk.scoring.time.time", return_value=now):
            status = self.desk.public_status()
        self.assertIs(type(status["sessions"]), int)
        self.assertIs(type(status["active"]), int)
        self.assertEqual((status["sessions"], status["active"], status["assignments"]),
                         (sessions, active, assignments))
        with self.desk.transaction() as db:
            self.assertEqual(self.desk.active_assignments(db, now), assignments)

    def test_empty_and_expired_desks_keep_integer_totals(self):
        self.check_summary(100, 0, 0, {})
        with self.desk.transaction(write=True) as db:
            db.execute("""INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,
                          ip_key,claimed_at,expires_at,absolute_expires_at)
                          VALUES ('t','g','sha','user','ip',1,100,100)""")
        self.check_summary(99, 1, 1, {"g": "working"})
        self.check_summary(100, 1, 0, {})

    def test_one_read_counts_each_live_lease_and_keeps_the_highest_phase_per_gap(self):
        with self.desk.transaction(write=True) as db:
            db.executemany("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                    claimed_at,absolute_expires_at,expires_at,submitted_at,run_id,
                    reward_pool_id,received_at,released_at,finished_at)
                VALUES (?,?,'sha','user','ip',1,500,?,?,?,?,?,?,?)
            """, [
                ("working", "g", 110, None, None, None, None, None, None),
                ("submitted", "g", 110, 0, None, None, None, None, None),
                ("checking", "g", 110, 1, 0, 1, 1, None, None),
                ("received", "h", 100, 0, None, 2, 0, None, None),
                ("no-receipt", "i", 99, 1, None, 3, None, None, None),
                ("no-pool", "j", 99, 1, None, None, 1, None, None),
                ("released", "k", 110, 1, None, 4, 1, 0, None),
                ("finished", "l", 99, 1, None, 5, 1, None, 0),
            ])
        self.check_summary(100, 8, 4, {"g": "checking", "h": "submitted"})
        self.check_summary(110, 8, 2, {"g": "checking", "h": "submitted"})
        with self.desk.transaction() as db:
            statements = []
            db.set_trace_callback(statements.append)
            self.desk._assignment_summary(db, 100)
            db.set_trace_callback(None)
        self.assertEqual(len(statements), 1)


class RecentActivityTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.desk = Desk(Path(folder) / "desk.sqlite3", [], b"test")

    def activities(self):
        with patch("deploy.web.desk.scoring.time.time", return_value=100):
            return self.desk.public_status()["activities"]

    def test_same_second_order_and_separate_lease_and_failure_cursors(self):
        with self.desk.transaction(write=True) as db:
            db.execute("""
                INSERT INTO goldbach_leases(rowid,token_hash,gap,statement_sha256,handle,ip_key,
                    claimed_at,expires_at,absolute_expires_at,pr,head,run_id,submitted_at,checking_at,
                    finished_at,verdict,released_at,release_reason,direct_submission,reward_pool_id,received_at)
                VALUES (5,'a','g','s','Alice','k',100,100,100,8,'sha',77,100,100,100,'REJECTED',NULL,NULL,0,NULL,NULL),
                       (6,'b','g','s','Bob','k',100,100,100,9,'hide',NULL,NULL,NULL,NULL,NULL,100,'done',1,NULL,NULL),
                       (7,'c','g','s','Cal','k',100,100,100,9,'hide',NULL,NULL,NULL,NULL,NULL,NULL,NULL,1,NULL,NULL),
                       (8,'d','g','s','Dan','k',100,100,100,9,'hide',NULL,NULL,NULL,NULL,NULL,NULL,NULL,1,1,1)
            """)
            db.execute("INSERT INTO goldbach_check_failures VALUES(5,100,'g','private',0,'hide')")
        public = dict(handle="Alice", pr=8, run_id=77, head_sha="sha")
        expected = [
            dict(kind="released", reason="done"), dict(kind="rejected", **public),
            dict(kind="error", run_id=5), dict(kind="expired"), dict(kind="checking", **public),
            dict(kind="submitted"), dict(kind="claimed"),
        ]
        self.assertEqual(self.activities(), [dict(at=100, lemma_id="g", **row) for row in expected])

    def test_private_verdict_only_reveals_accepted_handle_and_published_commit(self):
        with self.desk.transaction(write=True) as db:
            db.executemany("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,
                    claimed_at,expires_at,absolute_expires_at,pr,head,run_id,finished_at,
                    verdict,published_sha,direct_submission)
                VALUES (?,'g','s',?,'k',1,500,500,0,?,?,?,?,?,1)
            """, [("r", "private", "head-r", 1, 100, "REJECTED", "hidden"),
                  ("a", "accepted", "head-a", 2, 99, "ACCEPTED", "published"),
                  ("n", "pending", "head-n", 3, None, "ACCEPTED", None)])
        self.assertEqual(self.activities(), [
            dict(kind="rejected", lemma_id="g", run_id=1, at=100),
            dict(kind="accepted", lemma_id="g", run_id=2, at=99, handle="accepted", head_sha="published"),
            dict(kind="accepted", lemma_id="g", run_id=3, handle="pending"),
        ])


class RankingQueryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.desk = Desk(Path(folder) / "desk.sqlite3", [], b"test")
        self.enterContext(patch("deploy.web.desk.scoring.time.time", return_value=86401))

    def test_approval_ties_and_actor_aliases_feed_both_rankings_once(self):
        with self.desk.transaction(write=True) as db:
            db.executemany("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,github_uid,ip_key,
                    claimed_at,expires_at,absolute_expires_at,submitted_at,received_at,run_id,
                    kernel_verified_at,finished_at,verdict,points,model,harness,pr,head)
                VALUES (?,'g','sha',?,?,'ip',1,100,100,?,?,?,?,?,'ACCEPTED',?,?,?,?,?)
            """, [
                ("a", "first", 1, 2, None, 10, 86396, 86399, 9, "gpt-5", "other", 101, "old"),
                ("b", "renamed", 1, 3, None, 11, 86397, 86398, 50, "ignored", "other", None, None),
                ("c", "second", 2, None, 86396, 12, 86396, 86399, 50, "GPT-5", "codex", None, None),
                ("d", "late", 3, 86397, None, 13, 86399, 86400, 50, "ignored", "other", None, None),
            ])
        with patch("deploy.desk.HISTORICAL_HARNESSES", {(101, "old"): "minimax-code"}):
            status = self.desk.public_status()
            with self.desk.transaction() as db:
                direct = self.desk.agent_rankings(db, 86401)
                statements = []
                db.set_trace_callback(statements.append)
                self.desk._ranking_inputs(db, 86401)
                db.set_trace_callback(None)
        self.assertEqual(len(statements), 1)
        self.assertEqual(statements[0].count("FROM posted_reward_shares"), 1)
        self.assertEqual(status["agent_rankings"], direct)
        self.assertEqual([(r["handle"], r["points"]) for r in status["rankings"]["all_time"]],
                         [("first", 9), ("second", 4)])
        self.assertEqual((status["rankings"]["proofs"], direct["proofs"]), (1, 1))
        self.assertEqual([(r["name"], r["points"]) for r in direct["models"]], [("gpt-5", 13)])
        self.assertEqual([(r["name"], r["points"]) for r in direct["harnesses"]],
                         [("minimax-code", 9), ("codex", 4)])

    def test_fractional_shares_keep_ties_and_hour_boundary_across_midnight(self):
        with self.desk.transaction(write=True) as db:
            for pool, at in enumerate((82800, 82801, 86401, 86402, None), 1):
                gap = f"p{pool}"
                db.execute("INSERT INTO reward_pools(id,target,version,points,finalized_at) VALUES(?,?,'v',1,?)",
                           (pool, gap, at))
                for uid, handle in enumerate(("Alice", "Zoe", "Bob"), 1):
                    receipt = f"{gap}-{uid}"
                    db.execute("""INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,
                        github_uid,ip_key,claimed_at,expires_at,absolute_expires_at,reward_pool_id,
                        receipt_id,verdict,model,harness)
                        VALUES (?,?,'sha',?,?,'ip',1,10,10,?,?,'ACCEPTED','gpt-5','codex')""",
                               (receipt, gap, handle, uid, pool, receipt))
                    db.execute("INSERT INTO reward_shares VALUES(?,?,?,1,3)", (pool, uid, receipt))
            db.execute("""INSERT INTO point_adjustments(handle,points,reason,effective_at,created_at)
                          VALUES ('Alice',-1,'correction',86401,86401)""")
        status = self.desk.public_status()
        rankings, agents = status["rankings"], status["agent_rankings"]
        self.assertEqual((rankings["proofs"], agents["proofs"]), (3, 3))
        self.assertEqual([(r["handle"], r["accepted"]) for r in rankings["all_time"]],
                         [("Bob", 3), ("Zoe", 3), ("Alice", 3)])
        for row, score in zip(rankings["all_time"], (1.0, 1.0, 0.0)):
            self.assertAlmostEqual(row["points"], score)
        self.assertEqual([r["accepted"] for r in rankings["hour"]], [2, 2, 2])
        self.assertEqual(agents["models"][0]["accepted"], 9)
        self.assertAlmostEqual(agents["models"][0]["points"], 3.0)
