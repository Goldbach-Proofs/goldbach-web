from tests import DEPLOY
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from deploy.desk import Desk


CLI = DEPLOY / "credit_points.py"


def run_cli(db_path, *args):
    return subprocess.run(
        [sys.executable, str(CLI), "--db", str(db_path), *args],
        capture_output=True, text=True,
    )


class CreditPointsGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = int(datetime.now(timezone.utc).timestamp())

    def make_desk(self, directory):
        self.db_path = Path(directory) / "verdicts.sqlite3"
        return Desk(self.db_path, [], b"test-secret")

    def insert_lease(self, conn, run_id, handle, *, gap="L-closed", verdict="ACCEPTED",
                     finished_at=None, points=855, kind="prove", kernel_verified_at=None):
        conn.execute("""
            INSERT INTO goldbach_leases (
                token_hash, gap, statement_sha256, handle, ip_key, claimed_at,
                expires_at, absolute_expires_at, run_id, finished_at, verdict, points,
                kind, kernel_verified_at
            ) VALUES (?, ?, 'hash', ?, 'net', 0, 0, 0, ?, ?, ?, ?, ?, ?)
        """, (
            f"t{run_id}", gap, handle, run_id,
            self.now - 600 if finished_at is None else finished_at,
            verdict, points, kind, kernel_verified_at,
        ))

    def rankings(self, desk):
        with patch("deploy.desk.time.time", return_value=self.now):
            return desk.public_status()["rankings"]

    def adjustments(self, desk):
        with desk.transaction() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM point_adjustments ORDER BY id")]

    def assert_blocked(self, result, run_id):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("warning", result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["credited"])
        self.assertTrue(payload["blocked"])
        self.assertEqual(payload["run_id"], run_id)

    def test_refuses_credit_for_first_solution_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "winner")
            result = run_cli(self.db_path, "--credit", "--run-id", "100", "--reason", "mistake")
            self.assert_blocked(result, 100)
            self.assertEqual(self.adjustments(desk), [])
            self.assertEqual(self.rankings(desk)["all_time"], [
                {"handle": "winner", "accepted": 1, "points": 855, "latest_accepted_at": self.now - 600},
            ])

    def test_refuses_credit_for_winner_with_explicit_points(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "winner")
            result = run_cli(
                self.db_path, "--credit", "--run-id", "100", "--points", "855", "--reason", "mistake",
            )
            self.assert_blocked(result, 100)
            self.assertEqual(self.adjustments(desk), [])

    def test_force_credits_first_solution_winner_and_revoke_still_works(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "winner")
            result = run_cli(self.db_path, "--credit", "--run-id", "100", "--reason", "deliberate", "--force")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["credited"])
            rankings = self.rankings(desk)
            self.assertEqual(rankings["all_time"][0]["points"], 1710)
            self.assertEqual(rankings["proofs"], 1)
            revoked = run_cli(self.db_path, "--revoke", "--run-id", "100")
            self.assertEqual(revoked.returncode, 0, revoked.stderr)
            self.assertTrue(json.loads(revoked.stdout)["revoked"])
            self.assertEqual(self.adjustments(desk), [])

    def test_allows_credit_for_accepted_non_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "winner", finished_at=self.now - 600)
                self.insert_lease(conn, 101, "runner-up", finished_at=self.now - 300)
            result = run_cli(self.db_path, "--credit", "--run-id", "101", "--reason", "compensation")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["credited"])
            self.assertEqual(self.rankings(desk)["all_time"], [
                {"handle": "winner", "accepted": 1, "points": 855, "latest_accepted_at": self.now - 600},
                {"handle": "runner-up", "accepted": 0, "points": 855, "latest_accepted_at": self.now - 300},
            ])

    def test_allows_credit_for_rejected_run(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 98, "victim", verdict="REJECTED", points=805)
            result = run_cli(self.db_path, "--credit", "--run-id", "98", "--reason", "false_positive")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["credited"])

    def test_allows_credit_without_run_id(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_desk(directory)
            result = run_cli(
                self.db_path, "--credit", "--handle", "victim", "--points", "805", "--reason", "manual",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["credited"])
            self.assertIsNone(payload["run_id"])

    def test_guard_follows_kernel_verified_at_ordering(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "kernel-first", finished_at=self.now - 300,
                                  kernel_verified_at=self.now - 900)
                self.insert_lease(conn, 101, "finished-first", finished_at=self.now - 600)
            self.assertEqual([row["handle"] for row in self.rankings(desk)["all_time"]], ["kernel-first"])
            self.assert_blocked(
                run_cli(self.db_path, "--credit", "--run-id", "100", "--reason", "mistake"), 100,
            )
            allowed = run_cli(self.db_path, "--credit", "--run-id", "101", "--reason", "compensation")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertTrue(json.loads(allowed.stdout)["credited"])

    def test_guard_breaks_ties_by_run_id(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "lower-run", finished_at=self.now - 600)
                self.insert_lease(conn, 101, "higher-run", finished_at=self.now - 600)
            self.assertEqual([row["handle"] for row in self.rankings(desk)["all_time"]], ["lower-run"])
            self.assert_blocked(
                run_cli(self.db_path, "--credit", "--run-id", "100", "--reason", "mistake"), 100,
            )
            allowed = run_cli(self.db_path, "--credit", "--run-id", "101", "--reason", "compensation")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_guard_spans_prove_and_refute_of_one_target(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                conn.execute("INSERT OR IGNORE INTO goldbach_resolution_targets (gap, target) VALUES (?, ?)",
                             ("L-prove", "T-shared"))
                conn.execute("INSERT OR IGNORE INTO goldbach_resolution_targets (gap, target) VALUES (?, ?)",
                             ("L-refute", "T-shared"))
                self.insert_lease(conn, 100, "prover", gap="L-prove", finished_at=self.now - 600)
                self.insert_lease(conn, 101, "refuter", gap="L-refute", finished_at=self.now - 300)
            self.assertEqual([row["handle"] for row in self.rankings(desk)["all_time"]], ["prover"])
            self.assert_blocked(
                run_cli(self.db_path, "--credit", "--run-id", "100", "--reason", "mistake"), 100,
            )
            allowed = run_cli(self.db_path, "--credit", "--run-id", "101", "--reason", "compensation")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_refusal_does_not_consume_adjustment_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 100, "winner")
                self.insert_lease(conn, 98, "victim", verdict="REJECTED", points=805)
            self.assert_blocked(
                run_cli(self.db_path, "--credit", "--run-id", "100", "--reason", "mistake"), 100,
            )
            allowed = run_cli(self.db_path, "--credit", "--run-id", "98", "--reason", "false_positive")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual([row["id"] for row in self.adjustments(desk)], [1])

    def test_duplicate_run_id_still_reports_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                self.insert_lease(conn, 98, "victim", verdict="REJECTED", points=805)
            first = run_cli(self.db_path, "--credit", "--run-id", "98", "--reason", "compensation")
            self.assertTrue(json.loads(first.stdout)["credited"])
            second = run_cli(self.db_path, "--credit", "--run-id", "98", "--reason", "compensation")
            self.assertEqual(second.returncode, 0, second.stderr)
            payload = json.loads(second.stdout)
            self.assertFalse(payload["credited"])
            self.assertTrue(payload["duplicate"])
            self.assertEqual(len(self.adjustments(desk)), 1)

    def test_list_is_unaffected(self):
        with tempfile.TemporaryDirectory() as directory:
            self.make_desk(directory)
            result = run_cli(self.db_path, "--list")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["adjustments"], [])

    def test_blocks_shared_pool_posted_and_pending_runs_unless_forced(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = self.make_desk(directory)
            with desk.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO reward_pools(id,target,version,opener,points,opened_at,closes_at,finalized_at) "
                    "VALUES (1,'L-goldbach-sample','v1','sub-a',7,1000,4600,4610)"
                )
                conn.execute(
                    "INSERT INTO reward_pools(id,target,version,opener,points,opened_at,closes_at,finalized_at) "
                    "VALUES (2,'L-goldbach-other','v2','sub-p',12,1000,4600,NULL)"
                )
                for run_id, uid, handle, sub, pool_id, gap in (
                    (510, 101, "alice", "sub-a", 1, "L-goldbach-sample"),
                    (511, 102, "bob", "sub-b", 1, "L-goldbach-sample"),
                    (512, 101, "alice", "sub-a-dup", 1, "L-goldbach-sample"),
                    (520, 103, "carol", "sub-p", 2, "L-goldbach-other"),
                ):
                    conn.execute(
                        """INSERT INTO goldbach_leases (
                            token_hash,gap,statement_sha256,handle,github_uid,ip_key,claimed_at,expires_at,
                            absolute_expires_at,pr,head,submitted_at,run_id,finished_at,verdict,points,
                            reward_pool_id,received_at,receipt_id,direct_submission
                        ) VALUES (?,?,'sha',?,?,'net',900,0,0,0,?,950,?,1050,'ACCEPTED',7,?,960,?,1)""",
                        (f"tok-{run_id}", gap, handle, uid, sub, run_id, pool_id, sub),
                    )
                conn.execute(
                    "INSERT INTO reward_shares(pool_id,github_uid,submission,numerator,denominator) VALUES (1,101,'sub-a',7,2)"
                )
                conn.execute(
                    "INSERT INTO reward_shares(pool_id,github_uid,submission,numerator,denominator) VALUES (1,102,'sub-b',7,2)"
                )
            # Posted shared-pool share (both primary run 510, co-winner 511, and same-UID retry 512) are blocked.
            for run_id in (510, 511, 512):
                res = run_cli(self.db_path, "--credit", "--run-id", str(run_id), "--reason", "accidental double credit")
                self.assertEqual(res.returncode, 1)
                self.assertTrue(json.loads(res.stdout)["blocked"])
                self.assertIn("shared-reward", json.loads(res.stdout)["reason"])
            # Pending-settlement shared-pool run 520 is also blocked without --force.
            pending = run_cli(self.db_path, "--credit", "--run-id", "520", "--reason", "premature credit")
            self.assertEqual(pending.returncode, 1)
            self.assertTrue(json.loads(pending.stdout)["blocked"])
            self.assertIn("awaiting settlement", json.loads(pending.stdout)["reason"])
            # Explicit --force still succeeds.
            forced = run_cli(self.db_path, "--credit", "--run-id", "510", "--reason", "explicit bonus", "--force")
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertTrue(json.loads(forced.stdout)["credited"])


if __name__ == "__main__":
    unittest.main()
