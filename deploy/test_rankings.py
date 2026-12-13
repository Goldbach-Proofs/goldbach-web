import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.desk import Desk


class RankingTests(unittest.TestCase):
    def test_wallet_earnings_follow_github_uid_not_handle(self):
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "rankings.sqlite", [], b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute("""
                    INSERT INTO goldbach_leases (
                        token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at,
                        expires_at, absolute_expires_at, run_id, finished_at, verdict, points
                    ) VALUES ('first', 'lemma', 'hash', 'old-name', 11, 'net', 0, 0, 0, 1, ?, 'ACCEPTED', 12)
                """, (now - 10,))
                conn.executemany("""
                    INSERT INTO point_adjustments (handle, github_uid, points, reason, effective_at, created_at)
                    VALUES (?, ?, ?, 'test', ?, ?)
                """, [
                    ('new-name', 11, -2, now, now),
                    ('old-name', 22, 8, now, now),
                    ('new-name', None, 99, now, now),
                    ('new-name', 11, 99, now + 1, now),
                ])
            with desk.transaction() as conn:
                self.assertEqual(desk.wallet_earnings(conn, 11, now), 10)
                self.assertEqual(desk.wallet_earnings(conn, 22, now), 8)
                self.assertEqual(desk.wallet_earnings(conn, 33, now), 0)

    def test_wallet_redemption_changes_available_but_not_rankings(self):
        from deploy.web.desk.protocol import contributor_pass

        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "rankings.sqlite", [], b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute("""INSERT INTO point_adjustments
                    (handle, github_uid, points, reason, effective_at, created_at)
                    VALUES ('alice', 11, 25, 'test', ?, ?)""", (now, now))
            with patch("deploy.desk.time.time", return_value=now):
                before = desk.public_status()["rankings"]
                status, _ = desk.dispatch("/api/desk/points-wallet", {"github_uid": 11}, {}, "", b"")
                self.assertEqual(status, 401)
                with desk.transaction(write=True) as conn:
                    desk.record_redemption(conn, 11, "verification_extension", "submission-1", 10, now)
                headers = {"X-Goldbach-Auth": contributor_pass(desk.secret, 11, "alice", now + 60)}
                status, wallet = desk.dispatch("/api/desk/points-wallet", {"github_uid": 22}, headers, "", b"")
                self.assertEqual(status, 200)
                self.assertEqual(wallet["available_points"], 15)
                self.assertEqual(wallet["spent_points"], 10)
                self.assertEqual(desk.public_status()["rankings"], before)

    def test_wallet_redemption_rolls_back_with_effect(self):
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "rankings.sqlite", [], b"test-secret")
            with self.assertRaises(RuntimeError):
                with desk.transaction(write=True) as conn:
                    desk.record_redemption(conn, 11, "badge", "badge-1", 1, now)
                    raise RuntimeError("effect failed")
            with desk.transaction() as conn:
                self.assertEqual(desk.points_wallet(conn, 11, now)["spent_points"], 0)

    def test_first_acceptance_per_lemma_and_rolling_hour(self):
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "rankings.sqlite", [], b"test-secret")
            with patch("deploy.desk.time.time", return_value=now):
                self.assertEqual(desk.public_status()["rankings"], {
                    "all_time": [], "hour": [], "contributors": 0, "proofs": 0, "latest_accepted_at": None,
                })
            with desk.transaction(write=True) as conn:
                rows = [
                    ("alpha", "first", 10, now - 7200, "ACCEPTED"),
                    ("beta", "first", 11, now - 5, "ACCEPTED"),
                    ("alpha", "first", 12, now - 3, "ACCEPTED"),
                    ("alpha", "second", 13, now - 3600, "ACCEPTED"),
                    ("gamma", "third", 14, now - 120, "ACCEPTED"),
                    ("beta", "fourth", 15, now - 60, "REJECTED"),
                ]
                conn.executemany("""
                    INSERT INTO goldbach_leases (
                        token_hash, gap, statement_sha256, handle, ip_key, claimed_at,
                        expires_at, absolute_expires_at, run_id, finished_at, verdict
                    ) VALUES (?, ?, 'hash', ?, 'network', 0, 0, 0, ?, ?, ?)
                """, [(str(run), gap, handle, run, at, verdict) for handle, gap, run, at, verdict in rows])
                conn.execute("UPDATE goldbach_leases SET points = 9 WHERE run_id = 14")
            with patch("deploy.desk.time.time", return_value=now):
                payload = desk.public_status()
            self.assertEqual(payload["rankings"], {
                "all_time": [
                    {"handle": "gamma", "accepted": 1, "points": 9, "latest_accepted_at": now - 120},
                    {"handle": "alpha", "accepted": 2, "points": 2, "latest_accepted_at": now - 3600},
                ],
                "hour": [
                    {"handle": "gamma", "accepted": 1, "points": 9, "latest_accepted_at": now - 120},
                    {"handle": "alpha", "accepted": 1, "points": 1, "latest_accepted_at": now - 3600},
                ],
                "contributors": 2,
                "proofs": 3,
                "latest_accepted_at": now - 120,
            })
            self.assertEqual(payload["leaderboard"][1], {"handle": "alpha", "accepted": 2})

    def test_point_adjustments_credit_without_displacing_winners_or_inflating_proofs(self):
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as directory:
            desk = Desk(Path(directory) / "rankings.sqlite", [], b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute("""
                    INSERT INTO goldbach_leases (
                        token_hash, gap, statement_sha256, handle, ip_key, claimed_at,
                        expires_at, absolute_expires_at, run_id, finished_at, verdict, points
                    ) VALUES ('w1', 'L-closed', 'hash', 'winner', 'net', 0, 0, 0, 100, ?, 'ACCEPTED', 855)
                """, (now - 600,))
                # Two historical false-positive compensations on the same gap: one older than 1h, one within 1h.
                conn.execute("""
                    INSERT INTO point_adjustments (
                        handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                    ) VALUES
                        ('victim-a', 1001, 805, 'kproof_redeclares_false_positive', 'L-closed', 98, ?, ?),
                        ('victim-b', 1002, 836, 'kproof_redeclares_false_positive', 'L-closed', 99, ?, ?)
                """, (now - 7200, now, now - 1200, now))
            with patch("deploy.desk.time.time", return_value=now):
                rankings = desk.public_status()["rankings"]
            # Formal proof count remains 1, legitimate winner keeps 855 pts, and both victims receive their points.
            self.assertEqual(rankings["proofs"], 1)
            self.assertEqual(rankings["contributors"], 3)
            self.assertEqual(rankings["all_time"], [
                {"handle": "winner", "accepted": 1, "points": 855, "latest_accepted_at": now - 600},
                {"handle": "victim-b", "accepted": 0, "points": 836, "latest_accepted_at": now - 1200},
                {"handle": "victim-a", "accepted": 0, "points": 805, "latest_accepted_at": now - 7200},
            ])
            self.assertEqual(rankings["hour"], [
                {"handle": "winner", "accepted": 1, "points": 855, "latest_accepted_at": now - 600},
                {"handle": "victim-b", "accepted": 0, "points": 836, "latest_accepted_at": now - 1200},
            ])

    def test_additional_proofs_attribution_task_detail_share_card_and_cli(self):
        now = 1_800_000_000
        sha256 = "a" * 64
        commit_sha = "b" * 40
        archive_path = "lean/Archive/Goldbach/Sample__victim_a.lean"
        gaps = [
            {
                "id": "L-sample",
                "plain_statement": {"zh": "样例命题", "en": "Sample lemma"},
                "statement": "theorem T : True",
                "brief": {"zh": "样例简述", "en": "Sample brief"},
                "file": "lean/Conjectures/Goldbach/Sample.lean",
                "module": "Conjectures.Goldbach.Sample",
            },
            {
                "id": "L-other",
                "plain_statement": {"zh": "另一命题", "en": "Other lemma"},
                "statement": "theorem U : True",
                "brief": {"zh": "另一简述", "en": "Other brief"},
                "file": "lean/Conjectures/Goldbach/Other.lean",
                "module": "Conjectures.Goldbach.Other",
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "verdicts.sqlite3"
            desk = Desk(db_path, gaps, b"test-secret")
            with desk.transaction(write=True) as conn:
                conn.execute("""
                    INSERT INTO goldbach_leases (
                        token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at,
                        expires_at, absolute_expires_at, submitted_at, run_id, finished_at, verdict, points, source_sha256
                    ) VALUES
                        ('w1', 'L-sample', 'hash', 'winner', 2001, 'net', 0, 0, 0, ?, 100, ?, 'ACCEPTED', 855, 'c'),
                        ('v1', 'L-sample', 'hash', 'victim-a', 1001, 'net', 0, 0, 0, ?, 98, ?, 'REJECTED', 805, ?)
                """, (now - 600, now - 500, now - 7200, now - 7100, sha256))
                conn.execute("""
                    INSERT INTO point_adjustments (
                        handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                    ) VALUES ('victim-a', 1001, 805, 'kproof_redeclares_false_positive', 'L-sample', 98, ?, ?)
                """, (now - 7200, now))

            cli = Path(__file__).resolve().parent / "record_additional_proof.py"
            env_py = [sys.executable, str(cli), "--db", str(db_path)]
            # Mismatched source SHA-256 is rejected.
            bad = subprocess.run(
                env_py + [
                    "--record", "--run-id", "98", "--source-sha256", "0" * 64,
                    "--commit-sha", commit_sha, "--file-path", archive_path,
                    "--reason", "kproof_redeclares_false_positive",
                ],
                capture_output=True, text=True,
            )
            self.assertNotEqual(bad.returncode, 0)

            # Valid record succeeds and reads handle/gap/submitted_at/source_sha256 from lease.
            ok = subprocess.run(
                env_py + [
                    "--record", "--run-id", "98", "--reverified-at", str(now - 60),
                    "--commit-sha", commit_sha, "--file-path", archive_path,
                    "--reason", "kproof_redeclares_false_positive",
                ],
                check=True, capture_output=True, text=True,
            )
            created = json.loads(ok.stdout)
            self.assertTrue(created["recorded"])
            self.assertEqual(created["handle"], "victim-a")
            self.assertEqual(created["gap"], "L-sample")
            self.assertEqual(created["source_sha256"], sha256)

            # Duplicate run_id is idempotent.
            dup = subprocess.run(
                env_py + [
                    "--record", "--run-id", "98", "--reverified-at", str(now - 60),
                    "--commit-sha", commit_sha, "--file-path", archive_path,
                    "--reason", "kproof_redeclares_false_positive",
                ],
                check=True, capture_output=True, text=True,
            )
            self.assertTrue(json.loads(dup.stdout)["duplicate"])

            # Non-counting academic archive entry does not increment accepted count.
            subprocess.run(
                env_py + [
                    "--record", "--gap", "L-sample", "--handle", "alt-author",
                    "--original-submitted-at", str(now - 300), "--reverified-at", str(now - 60),
                    "--source-sha256", "d" * 64, "--commit-sha", "e" * 40,
                    "--file-path", "lean/Archive/Goldbach/Sample__alt.lean",
                    "--reason", "independent_proof", "--no-count",
                ],
                check=True, capture_output=True, text=True,
            )

            with patch("deploy.desk.time.time", return_value=now):
                rankings = desk.public_status()["rankings"]
                # Winner keeps first-solve proof & 855 pts; victim-a gets 1 proof & 805 pts; alt-author is not counted.
                self.assertEqual(rankings["all_time"], [
                    {"handle": "winner", "accepted": 1, "points": 855, "latest_accepted_at": now - 500},
                    {"handle": "victim-a", "accepted": 1, "points": 805, "latest_accepted_at": now - 7200},
                ])
                # Historical original_submitted_at (2h ago) stays out of the 1h rolling window.
                self.assertEqual(rankings["hour"], [
                    {"handle": "winner", "accepted": 1, "points": 855, "latest_accepted_at": now - 500},
                ])

                with desk.transaction() as conn:
                    extra = desk.additional_proofs_for(conn, "L-sample")
                    self.assertEqual(len(extra), 2)
                    self.assertEqual(extra[0]["handle"], "victim-a")
                    self.assertEqual(extra[0]["commit_sha"], commit_sha)
                    self.assertEqual(extra[0]["original_submitted_at"], now - 7200)
                    self.assertEqual(extra[0]["reverified_at"], now - 60)
                    self.assertEqual(desk.additional_proofs_for(conn, "L-other"), [])

            # Exercise server.py task_detail, task_detail_cached, and share_recent_lemmas when Pillow is available.
            try:
                import PIL  # noqa: F401
                has_pillow = True
            except ModuleNotFoundError:
                has_pillow = False
            if has_pillow:
                deploy_dir = Path(__file__).resolve().parent
                srv_dir = Path(directory) / "srv"
                srv_dir.mkdir()
                for py_file in deploy_dir.glob("*.py"):
                    shutil.copy2(py_file, srv_dir / py_file.name)
                shutil.copytree(deploy_dir / "web", srv_dir / "web")
                for txt_file in ("china-apnic.txt",):
                    if (deploy_dir / txt_file).is_file():
                        shutil.copy2(deploy_dir / txt_file, srv_dir / txt_file)
                (srv_dir / "gaps.json").write_text(json.dumps({"gaps": gaps}), encoding="utf-8")
                (srv_dir / "webhook").write_bytes(b"test-secret\n")
                probe = f"""
import json
from unittest.mock import patch
import server
now = {now}
with patch.object(server.time, "time", return_value=now), patch.object(server.desk.time if hasattr(server, "desk") else server.time, "time", return_value=now):
    d1 = server.task_detail(server.DESK, "L-sample")
    d2 = server.task_detail(server.DESK, "L-other")
    c1 = server.task_detail_cached(server.DESK, "L-sample")
    c2 = server.task_detail_cached(server.DESK, "L-other")
    rec = server.share_recent_lemmas(server.DESK, "victim-a", "zh")
print(json.dumps({{"d1": d1.get("additional_proofs"), "d2_has": "additional_proofs" in d2,
                  "c1": c1.get("additional_proofs"), "c2_has": "additional_proofs" in c2,
                  "rec": rec}}))
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", probe],
                    cwd=srv_dir,
                    env={**os.environ, "CREDENTIALS_DIRECTORY": str(srv_dir), "STATE_DIRECTORY": str(directory)},
                    check=True, capture_output=True, text=True,
                )
                out = json.loads(res.stdout)
                self.assertEqual(len(out["d1"]), 2)
                self.assertFalse(out["d2_has"])
                self.assertEqual(len(out["c1"]), 2)
                self.assertFalse(out["c2_has"])
                self.assertEqual(out["rec"], [{
                    "id": "L-sample",
                    "brief": "样例简述",
                    "points": 805,
                    "finished_at": now - 7200,
                }])

            # Revoke cleans up by run_id.
            rev = subprocess.run(env_py + ["--revoke", "--run-id", "98"], check=True, capture_output=True, text=True)
            self.assertTrue(json.loads(rev.stdout)["revoked"])


if __name__ == "__main__":
    unittest.main()
