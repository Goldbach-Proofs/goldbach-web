import contextlib
import gzip
import hashlib
import io
import json
import os
import secrets
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy"))

from deploy import ban_actor, desk as desk_mod, github_identity
from deploy.web.handler_post import PostRoutesMixin
from deploy import _legacy_cli_fixture as cli


SECRET = b"test-secret-32-bytes-minimum-key!!"
SAMPLE_GAPS = [
    {
        "id": "L-goldbach-priv-1",
        "statement": "∀ n : Nat, n = n",
        "module": "Conjectures.Goldbach.PrivOne",
        "file": "lean/Conjectures/Goldbach/PrivOne.lean",
        "imports": [],
        "plain_statement": {"zh": "测试命题 1", "en": "Test lemma 1"},
    },
    {
        "id": "L-goldbach-priv-2",
        "statement": "∀ m : Nat, m + 0 = m",
        "module": "Conjectures.Goldbach.PrivTwo",
        "file": "lean/Conjectures/Goldbach/PrivTwo.lean",
        "imports": [],
        "plain_statement": {"zh": "测试命题 2", "en": "Test lemma 2"},
    },
]

FOLDER_FILES = [
    {"path": SAMPLE_GAPS[0]["file"], "sha256": "1" * 64, "bytes": 42},
    {"path": "lean/Conjectures/Goldbach/PrivOne/Helper.lean", "sha256": "2" * 64, "bytes": 7},
]
FOLDER_DIGEST = hashlib.sha256(json.dumps(FOLDER_FILES, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sign_body(raw_body):
    import hmac
    return "sha256=" + hmac.new(SECRET, raw_body, hashlib.sha256).hexdigest()


class ConfidentialDeskAndModerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.db_path = self.state_dir / "verdicts.sqlite3"
        self.desk = desk_mod.Desk(
            self.db_path,
            SAMPLE_GAPS,
            SECRET,
            openings={"L-goldbach-priv-1": 1000, "L-goldbach-priv-2": 1000},
            upload_url="https://upload.example/submissions/upload",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def signed_call(self, method_name, payload, now):
        raw = json.dumps(payload).encode("utf-8")
        return getattr(self.desk, method_name)(payload, sign_body(raw), raw, now)

    def issue_pass(self, handle, uid, now=2000):
        status, ch = self.desk.auth_challenge({"handle": handle}, "198.51.100.10", now)
        self.assertEqual(status, 200)
        with patch.object(
            github_identity,
            "verify_gist",
            # Mirror the real contract of `github_identity.verify_gist`, which returns
            # `(uid, login)`; a dict mock previously masked a production TypeError.
            return_value=(uid, handle),
        ):
            status, verified = self.desk.auth_verify(
                {
                    "handle": handle,
                    "gist": "a" * 32,
                    "challenge": ch["challenge"],
                    "expires_at": ch["expires_at"],
                },
                "198.51.100.10",
                now + 5,
            )
        self.assertEqual(status, 200)
        self.assertEqual(verified["github_uid"], uid)
        return verified["contributor_pass"]

    def test_display_is_unique_across_desks_and_old_heartbeats_cannot_move_it(self):
        a, b = (gap["id"] for gap in SAMPLE_GAPS)
        other = desk_mod.Desk(self.state_dir / "other.sqlite3", SAMPLE_GAPS, SECRET, slug="other")
        alice = self.issue_pass("alice", 101)
        bob = self.issue_pass("bob", 102)
        def report(desk, action, payload, auth=alice, now=2100):
            with patch.object(desk_mod.time, "time", return_value=now):
                return desk.display_lease(action, payload, auth, now)
        def register(_):
            return self.desk.display_lease("register", {"gap": a}, alice, 2100)
        with patch.object(desk_mod.time, "time", return_value=2100), ThreadPoolExecutor(4) as pool:
            responses = list(pool.map(register, range(8)))
        ids = {row["lease_id"] for status, row in responses if status == 200}
        self.assertEqual(len(responses), sum(s == 200 for s, _ in responses))
        self.assertEqual(len(ids), 1)
        first = ids.pop()
        self.assertEqual(report(other, "register", {"gap": b})[0], 409)
        self.assertEqual(report(self.desk, "renew", {"lease_id": first}, bob)[0], 410)
        self.assertEqual(report(self.desk, "register", {"gap": a}, bob)[0], 200)
        self.assertEqual(sum(self.desk.display_counts(2100).values()), 2)
        status, moved = report(other, "switch", {"lease_id": first, "gap": b})
        self.assertEqual(status, 200)
        self.assertGreater(moved["lease_id"], first)
        self.assertEqual(report(self.desk, "renew", {"lease_id": first})[0], 410)
        self.assertEqual(report(self.desk, "switch", {"gap": a, "lease_id": first})[0], 409)
        self.assertEqual(sum(self.desk.display_counts(2100).values()), 1)
        renewed = report(other, "renew", {"lease_id": moved["lease_id"]}, now=2160)[1]
        self.assertEqual(sum(other.display_counts(renewed["expires_at"] - 1).values()), 1)
        self.assertFalse(other.display_counts(renewed["expires_at"]))
        self.assertEqual(report(other, "renew", {"lease_id": moved["lease_id"]}, now=renewed["expires_at"])[0], 410)
        self.assertGreater(report(self.desk, "register", {"gap": a}, now=renewed["expires_at"])[1]["lease_id"],
                           moved["lease_id"])

    def test_continuous_heartbeat_awards_one_bonus_point_per_hour_and_labels_rankings(self):
        a, b = (gap["id"] for gap in SAMPLE_GAPS)
        other = desk_mod.Desk(self.state_dir / "other.sqlite3", SAMPLE_GAPS, SECRET, slug="other")
        alice = self.issue_pass("alice", 101)
        t0 = 10_000

        def report(desk, action, payload, now):
            with patch.object(desk_mod.time, "time", return_value=now):
                return desk.display_lease(action, payload, alice, now)

        status, first = report(self.desk, "register", {"gap": a}, t0)
        self.assertEqual(status, 200)
        self.assertEqual(first["elapsed_seconds"], 0)
        self.assertEqual(first["credited_hours"], 0)
        self.assertEqual(first["credited_now"], 0)
        self.assertEqual(first["heartbeat_bonus_points"], 0)
        self.assertEqual(first["next_bonus_at"], t0 + 3600)

        # Renew continuously every 120s without dropping; no credit before a full 3600s.
        lease_id = first["lease_id"]
        now = t0
        for _ in range(29):
            now += 120
            status, res = report(self.desk, "renew", {"lease_id": lease_id}, now)
            self.assertEqual(status, 200)
            self.assertEqual(res["credited_now"], 0)
            self.assertEqual(res["credited_hours"], 0)

        # Crossing 3600s awards +1 guaranteed point once, even under concurrent renew.
        now = t0 + 3600
        def renew_at_hour(_):
            return self.desk.display_lease("renew", {"lease_id": lease_id}, alice, now)
        with patch.object(desk_mod.time, "time", return_value=now), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(renew_at_hour, range(6)))
        self.assertTrue(all(code == 200 for code, _ in results))
        self.assertEqual(sum(body["credited_now"] for _, body in results), 1)
        self.assertTrue(all(body["credited_hours"] == 1 and body["heartbeat_bonus_points"] == 1 for _, body in results))

        # Leaderboard includes alice with +1 point and explicit heartbeat_points, without inflating proofs.
        with patch.object(desk_mod.time, "time", return_value=now + 10):
            rankings = self.desk.public_status()["rankings"]
        self.assertEqual(rankings["proofs"], 0)
        self.assertEqual(rankings["all_time"], [
            {"handle": "alice", "accepted": 0, "points": 1, "latest_accepted_at": now, "heartbeat_points": 1},
        ])
        self.assertEqual(rankings["hour"], [
            {"handle": "alice", "accepted": 0, "points": 1, "latest_accepted_at": now, "heartbeat_points": 1},
        ])

        # Silence past 180s expires the lease and resets the timer, while preserving previously credited points.
        after_drop = now + 200
        self.assertEqual(report(self.desk, "renew", {"lease_id": lease_id}, after_drop)[0], 410)
        status, second = report(self.desk, "register", {"gap": a}, after_drop)
        self.assertEqual(status, 200)
        self.assertEqual(second["credited_hours"], 0)
        self.assertEqual(second["heartbeat_bonus_points"], 1)

        # Switching tasks resets the timer as well; earning an hour on another desk stays isolated to that desk.
        status, switched = report(other, "switch", {"lease_id": second["lease_id"], "gap": b}, after_drop + 60)
        self.assertEqual(status, 200)
        self.assertEqual(switched["credited_hours"], 0)
        t_other = after_drop + 60
        for _ in range(30):
            t_other += 120
            status, other_res = report(other, "renew", {"lease_id": switched["lease_id"]}, t_other)
            self.assertEqual(status, 200)
        self.assertEqual(other_res["heartbeat_bonus_points"], 1)

        # Combine with a real accepted proof on the primary desk: points add up and heartbeat_points stays labeled.
        with self.desk.transaction(write=True) as conn:
            conn.execute("""
                INSERT INTO goldbach_leases (
                    token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at,
                    expires_at, absolute_expires_at, run_id, finished_at, verdict, points
                ) VALUES ('tok1', ?, 'hash', 'Alice', 101, 'net', 0, 0, 0, 77, ?, 'ACCEPTED', 10)
            """, (a, t_other))
        with patch.object(desk_mod.time, "time", return_value=t_other + 5):
            primary_rankings = self.desk.public_status()["rankings"]
            other_rankings = other.public_status()["rankings"]
        self.assertEqual(primary_rankings["proofs"], 1)
        self.assertEqual(primary_rankings["all_time"], [
            {"handle": "Alice", "accepted": 1, "points": 11, "latest_accepted_at": t_other, "heartbeat_points": 1},
        ])
        self.assertEqual(other_rankings["all_time"], [
            {"handle": "alice", "accepted": 0, "points": 1, "latest_accepted_at": t_other, "heartbeat_points": 1},
        ])

    def test_single_file_bundle_preserves_v1_frame(self):
        bundle = self.state_dir / "submission.gz"
        cli.write_bundle_gzip(bundle, b"lean")
        self.assertEqual(gzip.decompress(bundle.read_bytes()), b"GBDL\x01\x04\0\0\0lean\0\0\0\0")

    def test_folder_registration_reuses_the_submission_id(self):
        gap = SAMPLE_GAPS[0]
        body = {"gap": gap["id"], "module": gap["module"], "statement_sha256": hashlib.sha256(gap["statement"].encode()).hexdigest(),
                "files": FOLDER_FILES, "source_sha256": FOLDER_DIGEST, "kproof_sha256": None,
                "agent": {"model": "unknown", "harness": "codex"}}
        token = "Bearer " + secrets.token_urlsafe(32)
        auth = desk_mod.contributor_pass(SECRET, 101, "alice", 3000)
        status, first = self.desk.submit_direct(body, token, auth, "192.0.2.20", 2100)
        self.assertEqual(status, 200, first)
        status, retry = self.desk.submit_direct(body, token, auth, "192.0.2.20", 2101)
        self.assertEqual(status, 200, retry)
        self.assertEqual(retry["submission_id"], first["submission_id"])
        for receipt in (first, retry):
            ticket = desk_mod.verify_upload_ticket(SECRET, receipt["upload_ticket"], 2102)
            self.assertEqual(ticket["v"], 2)
            self.assertEqual(ticket["source_sha256"], FOLDER_DIGEST)
            self.assertIsNone(ticket["kproof_sha256"])
            self.assertNotIn("files", ticket)

    def test_folder_verdict_rejects_changed_files(self):
        gap = SAMPLE_GAPS[0]
        head = "a" * 40
        with self.desk.transaction(write=True) as conn:
            conn.execute("""
                INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,ip_key,claimed_at,
                    expires_at,absolute_expires_at,pr,head,run_id,target_module,source_sha256)
                VALUES ('token',?,'statement','alice','net',0,3000,3000,0,?,501,?,?)
            """, (gap["id"], head, gap["module"], FOLDER_DIGEST))
        files = [FOLDER_FILES[0], dict(FOLDER_FILES[1], bytes=8)]
        rests_on = [{"module": gap["module"], "sha256": "1" * 64},
                    {"module": gap["module"] + ".Helper", "sha256": "2" * 64}]
        manifest = {"files": files, "rests_on": rests_on, "defs": []}
        raw = json.dumps({"lemma_id": gap["id"], "module": gap["module"], "head_sha": head, "run_id": 501,
                          "run_attempt": 1, "verdict": "ACCEPTED", "manifest": manifest}).encode()
        handler = Mock()
        handler.APP.SECRET = SECRET
        handler.APP.gap_desk.return_value = self.desk
        handler.rfile = io.BytesIO(raw)
        handler.headers = {"Content-Length": str(len(raw)), "X-Goldbach-Signature": sign_body(raw)}
        PostRoutesMixin._post_verdict(handler, self.desk)
        handler.reply.assert_called_once_with(409, b'{"error":"submission files digest mismatch"}')

    def test_direct_submission_and_worker_share_one_row_without_claim(self):
        gap = SAMPLE_GAPS[0]
        bob = self.issue_pass("bob", 102)
        alice = self.issue_pass("alice", 101)
        self.assertEqual(self.desk.display_lease("register", {"gap": SAMPLE_GAPS[1]["id"]}, alice, 2100)[0], 200)
        token = "Bearer " + secrets.token_urlsafe(32)
        body = {"gap": gap["id"], "kind": "prove", "module": gap["module"],
                "statement_sha256": hashlib.sha256(gap["statement"].encode()).hexdigest(),
                "source_sha256": "1" * 64, "agent": {"model": "unknown", "harness": "codex", "harness_version": "1"}}
        def submit(data, auth=alice, key=token):
            return self.desk.submit_direct(data, key, auth, "192.0.2.20", 2110)
        self.assertEqual(submit(body, None)[0], 401)
        self.assertEqual(submit({**body, "source_sha256": "invalid"})[0], 400)
        with self.desk.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM goldbach_leases").fetchone()[0], 0)
        status, receipt = submit(body)
        self.assertEqual(status, 200, receipt)
        self.assertEqual(submit(body)[1]["submission_id"], receipt["submission_id"])
        self.assertEqual(submit(body, bob)[0], 409)
        self.assertEqual(submit(body, bob, "Bearer " + secrets.token_urlsafe(32))[0], 200)
        status, result = self.signed_call("authorize", {"gap": gap["id"], "pr": 0, "head": receipt["submission_id"],
            "kind": "prove", "handle": "alice", "module": gap["module"], "statement_sha256": body["statement_sha256"],
            "run_id": 501}, 2111)
        self.assertEqual(status, 200, result)
        self.assertTrue(submit(body)[1]["already_received"])
        with self.desk.transaction(write=True) as conn:
            verdict = {"lemma_id": gap["id"], "run_id": 501, "head_sha": receipt["submission_id"], "verdict": "ACCEPTED"}
            for now in (2112, 2113):
                with patch.object(desk_mod.time, "time", return_value=now):
                    self.desk.record_verdict(verdict, conn)
            self.assertEqual(conn.execute("SELECT count(*) FROM goldbach_leases").fetchone()[0], 2)
            row = conn.execute("SELECT github_uid,submitted_at,finished_at,verdict FROM goldbach_leases WHERE run_id=501")
            self.assertEqual(row.fetchone()[:], (101, 2110, 2112, "ACCEPTED"))

    def test_shared_pool_uses_intake_cutoff_and_one_exact_share_per_uid(self):
        self.enterContext(patch.dict(os.environ, {"GOLDBACH_SHARED_REWARDS": "1"}))
        gap = SAMPLE_GAPS[0]
        sha = hashlib.sha256(gap["statement"].encode()).hexdigest()
        def register(person, uid, now):
            token = "Bearer " + secrets.token_urlsafe(32)
            auth = desk_mod.contributor_pass(SECRET, uid, person, 90000)
            body = {"gap": gap["id"], "module": gap["module"], "statement_sha256": sha,
                    "source_sha256": "2" * 64, "agent": {"model": "demo", "harness": "codex"}}
            status, result = self.desk.submit_direct(body, token, auth, "192.0.2.8", now)
            self.assertEqual(status, 200, result)
            head = result["submission_id"]
            ticket = desk_mod.verify_upload_ticket(SECRET, result["upload_ticket"], now)
            self.assertTrue(ticket["shared_rewards"])
            return (head, person, token)
        def receive(sub, at):
            code, _ = self.signed_call("reward_receipt", {"gap": gap["id"], "submission": sub[0],
                "source_sha256": "2"*64, "received_at": at}, at+20)
            self.assertEqual(code, 200)
        def authorize(sub, run, now):
            return self.signed_call("authorize", {"head": sub[0], "gap": gap["id"], "handle": sub[1],
                "pr": 0, "run_id": run, "statement_sha256": sha, "module": gap["module"]}, now)[0]
        def finish(sub, run, now):
            with self.desk.transaction(write=True) as conn, patch.object(desk_mod.time, "time", return_value=now):
                self.desk.record_verdict({"lemma_id":gap["id"], "head_sha":sub[0], "verdict":"ACCEPTED",
                                          "run_id":run}, conn)
        early = register("alice", 101, 2100)
        first = register("bob", 102, 2110)
        self.assertEqual(authorize(first, 502, 2111), 503)
        receive(first, 2111)
        self.assertEqual(authorize(first, 502, 2112), 200)
        finish(first, 502, 2120)
        cutoff = 5720
        receive(early, 2101)
        last = register("carol", 103, cutoff-2)
        duplicate = register("alice", 101, cutoff-2)
        late = register("dave", 104, cutoff-1)
        receive(last, cutoff-1)
        receive(duplicate, cutoff-1)
        receive(late, cutoff)
        self.assertEqual(authorize(late, 505, cutoff+10), 409)
        with self.desk.transaction() as conn:
            self.assertEqual(self.desk.direct_task(conn, {"gap":gap["id"]}, cutoff)[0], 409)
        self.assertEqual(self.signed_call("publication_window", {"gap":gap["id"], "run_id":502}, cutoff-1)[1]["wait_seconds"], 1)
        self.assertEqual(self.signed_call("publication_window", {"gap":gap["id"], "run_id":502}, cutoff)[1]["wait_seconds"], 0)
        self.assertEqual(self.desk.finalize_rewards(cutoff, cutoff), 0)
        for run, sub in enumerate((last, duplicate, early), 510):
            self.assertEqual(authorize(sub, run, cutoff+2), 200)
            finish(sub, run, cutoff+3)
        self.assertEqual(self.desk.finalize_rewards(cutoff-1, cutoff+4), 0)
        self.assertEqual(self.desk.finalize_rewards(cutoff, cutoff+4), 1)
        self.assertEqual(self.desk.finalize_rewards(cutoff, cutoff+5), 0)
        quoted = self.desk.points(gap["id"], 2110)
        with self.desk.transaction() as conn:
            rows = conn.execute("SELECT github_uid,numerator,denominator FROM reward_shares ORDER BY github_uid")
            self.assertEqual([tuple(r) for r in rows], [(i, quoted, 3) for i in (101,102,103)])
        info = self.desk.lease_status(early[2], cutoff+6)[1]
        self.assertEqual(info["account_share"], {"numerator":quoted, "denominator":3})
        with patch.object(desk_mod.time, "time", return_value=cutoff+6):
            board = self.desk.public_status()
        self.assertEqual(len(board["rankings"]["all_time"]), 3)
        self.assertEqual(board["rankings"]["proofs"], 1)
        self.assertEqual(board["agent_rankings"]["proofs"], 1)
        self.assertAlmostEqual(sum(r["points"] for r in board["rankings"]["all_time"]), quoted)
        self.assertAlmostEqual(board["agent_rankings"]["harnesses"][0]["points"], quoted)

    def test_shared_pool_clock_skew_anchors_cutoff_and_isolates_corrupted_pools(self):
        self.enterContext(patch.dict(os.environ, {"GOLDBACH_SHARED_REWARDS": "1"}))
        a, b = SAMPLE_GAPS
        def accept(gap, uid, handle, submit_at, received_at, accept_at, run_id, *, intake_now=None):
            sha = hashlib.sha256(gap["statement"].encode()).hexdigest()
            token = "Bearer " + secrets.token_urlsafe(32)
            auth = desk_mod.contributor_pass(SECRET, uid, handle, 999999)
            body = {"gap": gap["id"], "module": gap["module"], "statement_sha256": sha,
                    "source_sha256": "3" * 64, "agent": {"model": "demo", "harness": "codex"}}
            st, res = self.desk.submit_direct(body, token, auth, "192.0.2.8", submit_at)
            self.assertEqual(st, 200, res)
            sub_id = res["submission_id"]
            self.assertEqual(self.signed_call("reward_receipt", {
                "gap": gap["id"], "submission": sub_id, "source_sha256": "3" * 64, "received_at": received_at
            }, received_at)[0], 200)
            self.assertEqual(self.signed_call("authorize", {
                "head": sub_id, "gap": gap["id"], "handle": handle, "pr": 0,
                "run_id": run_id, "statement_sha256": sha, "module": gap["module"]
            }, submit_at + 1)[0], 200)
            with self.desk.transaction(write=True) as conn, patch.object(desk_mod.time, "time", return_value=accept_at):
                self.desk.record_verdict({"lemma_id": gap["id"], "head_sha": sub_id, "verdict": "ACCEPTED",
                                          "run_id": run_id}, conn, intake_now=intake_now)
            return sub_id

        # CI is 4000s ahead. A queued opener starts the hour at acceptance, not at upload.
        accept(a, 101, "alice", submit_at=2000, received_at=6000, accept_at=2010, run_id=601, intake_now=6010)
        with self.desk.transaction() as conn:
            opened_at, closes_at = conn.execute(
                "SELECT opened_at, closes_at FROM reward_pools WHERE target=?", (a["id"],)
            ).fetchone()
        self.assertEqual((opened_at, closes_at), (2010, 5610))
        accept(a, 103, "carol", submit_at=5608, received_at=9609, accept_at=5700, run_id=603, intake_now=9700)
        with self.desk.transaction() as conn:
            self.assertEqual(self.desk.direct_task(conn, {"gap": a["id"]}, 5610)[0], 409)
        gate = self.signed_call("publication_window", {"gap": a["id"], "run_id": 601}, 5609)[1]
        self.assertEqual((gate["wait_seconds"], gate["closes_at"], gate["intake_closes_at"]), (1, 5610, 9610))
        self.assertEqual(self.desk.finalize_rewards(9609, 5700), 0)
        self.assertEqual(self.desk.finalize_rewards(9610, 5700), 1)
        with self.desk.transaction() as conn:
            self.assertEqual([tuple(r) for r in conn.execute(
                "SELECT github_uid,denominator FROM reward_shares ORDER BY github_uid")], [(101, 2), (103, 2)])

        # With CI behind, its watermark alone cannot close a window still open on the Desk.
        accept(b, 102, "bob", submit_at=6020, received_at=2021, accept_at=6025, run_id=602, intake_now=2025)
        gate = self.signed_call("publication_window", {"gap": b["id"], "run_id": 602}, 9624)[1]
        self.assertEqual((gate["wait_seconds"], gate["intake_closes_at"]), (1, 5625))
        self.assertEqual(self.desk.finalize_rewards(5625, 9624), 0)

        # A full batch of corrupted pools cannot keep a healthy pool out of the next batch.
        with self.desk.transaction(write=True) as conn:
            conn.executemany("""INSERT INTO reward_pools(target, version, opener, points, opened_at, closes_at)
                                VALUES (?, 'v1', 'deadbeef', 10, 1000, 4600)""",
                             [(f"L-corrupt-{i}",) for i in range(100)])
        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.desk.finalize_rewards(10000, 10000), 0)
        self.assertEqual(self.desk.finalize_rewards(10000, 10000), 1)
        with self.desk.transaction() as conn:
            b_final = conn.execute("SELECT finalized_at FROM reward_pools WHERE target=?", (b["id"],)).fetchone()[0]
            c_final = conn.execute("SELECT finalized_at FROM reward_pools WHERE target='L-corrupt-0'").fetchone()[0]
        self.assertEqual(b_final, 10000)
        self.assertIsNone(c_final)

    def test_grace_period_allows_display_report_respects_claims_closed_and_keeps_queued_shared_active(self):
        self.enterContext(patch.dict(os.environ, {"GOLDBACH_SHARED_REWARDS": "1"}))
        gap = SAMPLE_GAPS[0]
        sha = hashlib.sha256(gap["statement"].encode()).hexdigest()
        def register(uid, handle, submit_at, received_at):
            token = "Bearer " + secrets.token_urlsafe(32)
            auth = desk_mod.contributor_pass(SECRET, uid, handle, 999999)
            body = {"gap": gap["id"], "module": gap["module"], "statement_sha256": sha,
                    "source_sha256": "4" * 64, "agent": {"model": "demo", "harness": "codex"}}
            st, res = self.desk.submit_direct(body, token, auth, "192.0.2.9", submit_at)
            self.assertEqual(st, 200, res)
            sub_id = res["submission_id"]
            self.assertEqual(self.signed_call("reward_receipt", {
                "gap": gap["id"], "submission": sub_id, "source_sha256": "4" * 64, "received_at": received_at
            }, received_at)[0], 200)
            return token, sub_id, auth

        _, sub_a, _ = register(101, "alice", 2000, 2001)
        self.assertEqual(self.signed_call("authorize", {
            "head": sub_a, "gap": gap["id"], "handle": "alice", "pr": 0,
            "run_id": 701, "statement_sha256": sha, "module": gap["module"]
        }, 2002)[0], 200)
        record = {"lemma_id": gap["id"], "head_sha": sub_a, "verdict": "ACCEPTED", "run_id": 701, "run_attempt": 1}
        with self.desk.transaction(write=True) as conn, patch.object(desk_mod.time, "time", return_value=2010):
            conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt))")
            conn.execute("INSERT OR IGNORE INTO verdicts VALUES (?, 1, ?)", (701, json.dumps(record).encode()))
            self.desk.record_verdict(record, conn)

        # Grace period is open until 5610: display-register succeeds before cutoff and fails at cutoff.
        carol = desk_mod.contributor_pass(SECRET, 103, "carol", 999999)
        with patch.object(desk_mod.time, "time", return_value=2050):
            self.assertEqual(self.desk.display_lease("register", {"gap": gap["id"]}, carol, 2050)[0], 200)
        with patch.object(desk_mod.time, "time", return_value=5610):
            self.assertEqual(self.desk.display_lease("register", {"gap": gap["id"]}, carol, 5610)[0], 409)

        # Queued on-time shared submission stays pending past SUBMISSION_SECONDS without emitting 'expired'.
        bob_token, _, _ = register(102, "bob", 2050, 2051)
        later = 2050 + desk_mod.SUBMISSION_SECONDS + 100
        self.assertEqual(self.desk.lease_status(bob_token, later)[1]["state"], "submitted")
        with self.desk.transaction() as conn:
            self.assertEqual(self.desk.claim_summary_for(conn, gap["id"], later)["pending_verifications"], 1)
            self.assertEqual(self.desk.claim_counts(conn, later, gap["id"])[gap["id"]], (0, 1))
            self.assertEqual(self.desk.active_assignments(conn, later)[gap["id"]], "submitted")
        with patch.object(desk_mod.time, "time", return_value=later):
            status = self.desk.public_status()
        self.assertEqual(status["active"], 1)
        self.assertFalse(any(a["kind"] == "expired" for a in status["activities"]))

        # Maintainer claims_closed takes precedence even during an open grace period.
        self.desk.gaps[gap["id"]]["claims_closed"] = True
        try:
            with self.desk.transaction() as conn:
                self.assertEqual(self.desk.direct_task(conn, {"gap": gap["id"]}, now=2050)[0], 409)
            with patch.object(desk_mod.time, "time", return_value=2050):
                self.assertEqual(self.desk.display_lease("register", {"gap": gap["id"]}, carol, 2050)[0], 409)
        finally:
            self.desk.gaps[gap["id"]].pop("claims_closed", None)

    def test_cutover_preserves_target_with_an_older_claim(self):
        gap = SAMPLE_GAPS[0]
        with patch.dict(os.environ, {"GOLDBACH_SHARED_REWARDS": "0"}):
            self.assertEqual(self.desk.claim({"handle":"alice","gap":gap["id"]}, "192.0.2.8", 2100)[0], 201)
        with patch.dict(os.environ, {"GOLDBACH_SHARED_REWARDS":"1"}), self.desk.transaction(write=True) as conn:
            self.assertIsNone(self.desk.reward_pool(conn, gap, allocate=True))
            self.assertIsNotNone(self.desk.reward_pool(conn, SAMPLE_GAPS[1], allocate=True))

    def test_cli_prepare_submit_retry_and_status_without_claim(self):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.chdir(repo))
        cli.command("git", "init", "-b", "main")
        (repo / "research").mkdir()
        (repo / "research/gaps.json").write_text(json.dumps({"gaps": SAMPLE_GAPS}), encoding="utf-8")
        def commit(message):
            cli.command("git", "add", ".")
            cli.command("git", "-c", "user.name=Alice", "-c", "user.email=a@example.org", "commit", "-m", message)
        commit("catalogue")
        cli.command("git", "update-ref", "refs/remotes/origin/main", "HEAD")
        cli.command("git", "switch", "-c", "my-proof")
        gap = SAMPLE_GAPS[0]
        auth = self.issue_pass("alice", 101)
        self.enterContext(patch.object(desk_mod.time, "time", return_value=2110))
        self.enterContext(patch.object(cli, "authenticated_login", return_value="alice"))
        self.enterContext(patch.object(cli, "ensure_contributor_pass", return_value=auth))
        def request(action, data, token=None, *, problem="goldbach", auth_pass=None):
            headers = {"X-Goldbach-Auth": auth_pass, "Authorization": "Bearer " + (token or "")}
            status, result = self.desk.dispatch("/api/desk/" + action, data, headers, "192.0.2.1", b"{}")
            self.assertEqual(status, 200, result)
            return result
        self.enterContext(patch.object(cli, "desk", side_effect=request))
        upload = self.enterContext(patch.object(cli, "upload_private_bundle", return_value={}))
        def invoke(*args):
            with patch.object(sys, "argv", ["goldbach.py", *args]), contextlib.redirect_stdout(io.StringIO()) as out:
                cli.main()
            return out.getvalue()
        template = json.loads(invoke("prepare", gap["id"]))["template"]
        file = repo / gap["file"]
        file.parent.mkdir(parents=True)
        file.write_text(template.replace("  sorry", "  intro n\n  rfl"), encoding="utf-8")
        commit("proof")
        args = ("submit", "--gap", gap["id"], "--model", "unknown", "--harness", "codex")
        self.assertTrue(json.loads(invoke(*args))["submitted"])
        self.assertIn("already requested", invoke(*args))
        self.assertEqual(upload.call_count, 1)
        self.assertEqual(json.loads(invoke("status", "--gap", gap["id"], "--json"))["gap"], gap["id"])

    def test_private_submission_redacts_public_feed_until_accepted_and_published(self):
        now = 2000
        alice_pass = self.issue_pass("alice", 10001, now)
        status, claimed = self.desk.claim(
            {"handle": "alice", "gap": "L-goldbach-priv-1"},
            "198.51.100.10",
            now + 10,
            auth=alice_pass,
        )
        self.assertEqual(status, 201)
        lease_tok = claimed["lease"]["token"]

        src_sha = "1" * 64
        kp_sha = "2" * 64
        status, sub = self.desk.update_lease(
            "submit",
            {
                "source_sha256": src_sha,
                "kproof_sha256": kp_sha,
                "agent": {"model": "gpt-6.2-sol", "harness": "codex", "harness_version": "1.0"},
            },
            f"Bearer {lease_tok}",
            now + 20,
            auth=alice_pass,
        )
        self.assertEqual(status, 200)
        self.assertTrue(sub["private"])
        sub_id = sub["submission_id"]
        ticket = desk_mod.verify_upload_ticket(SECRET, sub["upload_ticket"], now + 25)
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket["submission_id"], sub_id)
        self.assertEqual(ticket["github_uid"], 10001)

        # poll_desk.py pending() must NOT return pr=0 private submissions
        _, pend = self.desk.pending(now + 30)
        self.assertEqual(pend["pending"], [])

        stmt_sha = hashlib.sha256(SAMPLE_GAPS[0]["statement"].encode("utf-8")).hexdigest()
        status, authz = self.signed_call(
            "authorize",
            {
                "pr": 0,
                "head": sub_id,
                "handle": "alice",
                "gap": "L-goldbach-priv-1",
                "run_id": 501,
                "kind": "prove",
                "module": "Conjectures.Goldbach.PrivOne",
                "statement_sha256": stmt_sha,
            },
            now + 40,
        )
        self.assertEqual(status, 200)

        # Public activities while checking must NOT expose handle, pr, or submission_id
        with patch("deploy.desk.time.time", return_value=now + 45):
            pub = self.desk.public_status()
        checking_events = [e for e in pub["activities"] if e["kind"] == "checking"]
        self.assertEqual(len(checking_events), 1)
        self.assertNotIn("handle", checking_events[0])
        self.assertNotIn("pr", checking_events[0])
        self.assertNotIn("head_sha", checking_events[0])

        # Record private diagnostic and reject: public feed stays anonymous, private status shows detail
        self.signed_call(
            "record_diagnostic",
            {"gap": "L-goldbach-priv-1", "head": sub_id, "run_id": 501, "diagnostic": "REJECTED (statement): type mismatch"},
            now + 50,
        )
        with self.desk.transaction(write=True) as conn:
            with patch("deploy.desk.time.time", return_value=now + 55):
                self.desk.record_verdict(
                    {
                        "lemma_id": "L-goldbach-priv-1",
                        "verdict": "REJECTED",
                        "run_id": 501,
                        "run_attempt": 1,
                        "manifest": None,
                        "head_sha": sub_id,
                    },
                    conn,
                )
        with patch("deploy.desk.time.time", return_value=now + 60):
            pub_after = self.desk.public_status()
        rejected_events = [e for e in pub_after["activities"] if e["kind"] == "rejected"]
        self.assertEqual(len(rejected_events), 1)
        self.assertNotIn("handle", rejected_events[0])
        self.assertNotIn("head_sha", rejected_events[0])

        status, priv = self.desk.lease_status(f"Bearer {lease_tok}", now + 60)
        self.assertEqual(status, 200)
        self.assertEqual(priv["state"], "rejected")
        self.assertIn("type mismatch", priv["diagnostic"])
        self.assertEqual(priv["submission_id"], sub_id)

    def test_kernel_verified_timestamp_wins_first_acceptance_and_published_backfills_sha(self):
        now = 5000
        alice_pass = self.issue_pass("alice", 20001, now)
        bob_pass = self.issue_pass("bob", 20002, now)

        _, c_alice = self.desk.claim({"handle": "alice", "gap": "L-goldbach-priv-1"}, "198.51.100.11", now + 1, auth=alice_pass)
        _, c_bob = self.desk.claim({"handle": "bob", "gap": "L-goldbach-priv-1"}, "198.51.100.12", now + 2, auth=bob_pass)

        _, s_alice = self.desk.update_lease(
            "submit",
            {"source_sha256": "a" * 64, "kproof_sha256": "b" * 64, "agent": {"model": "gpt-6.2-sol", "harness": "codex"}},
            f"Bearer {c_alice['lease']['token']}",
            now + 10,
            auth=alice_pass,
        )
        _, s_bob = self.desk.update_lease(
            "submit",
            {"source_sha256": "c" * 64, "kproof_sha256": None, "agent": {"model": "claude-opus-5-5", "harness": "claude-code"}},
            f"Bearer {c_bob['lease']['token']}",
            now + 12,
            auth=bob_pass,
        )
        stmt_sha = hashlib.sha256(SAMPLE_GAPS[0]["statement"].encode("utf-8")).hexdigest()
        self.signed_call("authorize", {
            "pr": 0, "head": s_alice["submission_id"], "handle": "alice",
            "gap": "L-goldbach-priv-1", "run_id": 701, "kind": "prove",
            "module": "Conjectures.Goldbach.PrivOne", "statement_sha256": stmt_sha,
        }, now + 20)
        self.signed_call("authorize", {
            "pr": 0, "head": s_bob["submission_id"], "handle": "bob",
            "gap": "L-goldbach-priv-1", "run_id": 702, "kind": "prove",
            "module": "Conjectures.Goldbach.PrivOne", "statement_sha256": stmt_sha,
        }, now + 21)

        # Alice passes Stage-1 KProof at t = now + 25 (2s later!)
        status, kv = self.signed_call("kernel_verified", {
            "run_id": 701, "gap": "L-goldbach-priv-1", "head": s_alice["submission_id"],
        }, now + 25)
        self.assertEqual(status, 200)
        self.assertEqual(kv["kernel_verified_at"], now + 25)

        # Bob finishes Stage-2 earlier at t = now + 80, Alice finishes Stage-2 at t = now + 120
        with self.desk.transaction(write=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt))")
            for run_id, sub_id, fin in ((702, s_bob["submission_id"], now + 80), (701, s_alice["submission_id"], now + 120)):
                rec = {
                    "lemma_id": "L-goldbach-priv-1",
                    "verdict": "ACCEPTED",
                    "run_id": run_id,
                    "run_attempt": 1,
                    "head_sha": sub_id,
                    "manifest": {"rests_on": [{"module": "Conjectures.Goldbach.PrivOne", "sha256": "f" * 64}], "defs": []},
                }
                conn.execute("INSERT INTO verdicts VALUES (?, 1, ?)", (run_id, json.dumps(rec).encode()))
                with patch("deploy.desk.time.time", return_value=fin):
                    self.desk.record_verdict(rec, conn)

        # Alice locks the score via kernel_verified_at = now + 25 < now + 80; Bob submitted before now + 25,
        # so Alice earns 100% of the locked score and Bob earns flat 50% (floor 1), while distinct proofs stays 1.
        with patch("deploy.desk.time.time", return_value=now + 130):
            pub = self.desk.public_status()
        by_handle = {r["handle"]: r for r in pub["rankings"]["all_time"]}
        self.assertEqual(pub["rankings"]["all_time"][0]["handle"], "alice")
        self.assertEqual(set(by_handle), {"alice", "bob"})
        self.assertEqual(by_handle["bob"]["points"], max(1, by_handle["alice"]["points"] // 2))
        self.assertEqual({m["name"] for m in pub["agent_rankings"]["models"]}, {"gpt-6.2-sol", "claude-opus-5-5"})
        self.assertEqual(pub["rankings"]["proofs"], 1)

        # Publish Alice's commit to main and verify backfill
        main_commit = "9" * 40
        status, pub_res = self.signed_call("record_published", {
            "run_id": 701,
            "gap": "L-goldbach-priv-1",
            "commit_sha": main_commit,
            "check_id": 888123,
        }, now + 135)
        self.assertEqual(status, 200)
        _, alice_status = self.desk.lease_status(f"Bearer {c_alice['lease']['token']}", now + 140)
        self.assertEqual(alice_status["published_sha"], main_commit)
        with self.desk.transaction() as conn:
            vbody = json.loads(conn.execute("SELECT body FROM verdicts WHERE run_id=701").fetchone()[0])
        self.assertEqual(vbody["head_sha"], main_commit)
        self.assertEqual(vbody["check_id"], 888123)

    def test_one_commit_can_publish_two_accepted_private_proofs(self):
        now = 7000
        alice_pass = self.issue_pass("alice", 20001, now)
        bob_pass = self.issue_pass("bob", 20002, now)
        _, c_alice = self.desk.claim({"handle": "alice", "gap": "L-goldbach-priv-1"}, "198.51.100.11", now + 1, auth=alice_pass)
        _, c_bob = self.desk.claim({"handle": "bob", "gap": "L-goldbach-priv-2"}, "198.51.100.12", now + 2, auth=bob_pass)
        _, s_alice = self.desk.update_lease(
            "submit",
            {"source_sha256": "a" * 64, "kproof_sha256": None, "agent": {"model": "gpt-6.2-sol", "harness": "codex"}},
            f"Bearer {c_alice['lease']['token']}",
            now + 10,
            auth=alice_pass,
        )
        _, s_bob = self.desk.update_lease(
            "submit",
            {"source_sha256": "c" * 64, "kproof_sha256": None, "agent": {"model": "claude-opus-5-5", "harness": "claude-code"}},
            f"Bearer {c_bob['lease']['token']}",
            now + 12,
            auth=bob_pass,
        )
        accepted = (
            (801, "L-goldbach-priv-1", "alice", s_alice["submission_id"], "Conjectures.Goldbach.PrivOne", 0),
            (802, "L-goldbach-priv-2", "bob", s_bob["submission_id"], "Conjectures.Goldbach.PrivTwo", 1),
        )
        for run_id, gap, handle, sub_id, module, index in accepted:
            status, _ = self.signed_call("authorize", {
                "pr": 0, "head": sub_id, "handle": handle, "gap": gap, "run_id": run_id, "kind": "prove",
                "module": module,
                "statement_sha256": hashlib.sha256(SAMPLE_GAPS[index]["statement"].encode("utf-8")).hexdigest(),
            }, now + 20 + index)
            self.assertEqual(status, 200)

        with self.desk.transaction(write=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt))")
            for run_id, gap, handle, sub_id, module, index in accepted:
                rec = {
                    "lemma_id": gap, "verdict": "ACCEPTED", "run_id": run_id, "run_attempt": 1,
                    "head_sha": sub_id,
                    "manifest": {"rests_on": [{"module": module, "sha256": "f" * 64}], "defs": []},
                }
                conn.execute("INSERT INTO verdicts VALUES (?, 1, ?)", (run_id, json.dumps(rec).encode()))
                with patch("deploy.desk.time.time", return_value=now + 40 + index):
                    self.desk.record_verdict(rec, conn)

        # One merge commit publishes both proofs; only the first lease may take it as its head.
        commit = "8" * 40
        for run_id, gap, *_ in accepted:
            status, _ = self.signed_call("record_published", {
                "run_id": run_id, "gap": gap, "commit_sha": commit,
            }, now + 60)
            self.assertEqual(status, 200)
        _, alice_status = self.desk.lease_status(f"Bearer {c_alice['lease']['token']}", now + 70)
        _, bob_status = self.desk.lease_status(f"Bearer {c_bob['lease']['token']}", now + 70)
        self.assertEqual(alice_status["published_sha"], commit)
        self.assertEqual(bob_status["published_sha"], commit)
        with self.desk.transaction() as conn:
            heads = dict(conn.execute("SELECT handle, head FROM goldbach_leases").fetchall())
        self.assertEqual(heads["alice"], commit)
        self.assertEqual(heads["bob"], s_bob["submission_id"])

    def test_moderation_event_is_audit_only_and_manual_ban_is_enforced(self):
        t0 = 10_000
        bad_pass = self.issue_pass("sloppyuser", 90001, t0)
        labmate_pass = self.issue_pass("goodlabmate", 90002, t0)

        # Repeated resource-limit or tamper CI reports are audit-only (no auto-throttle / auto-ban).
        for step, kind in enumerate(
            ("stage2_resource_limit", "stage2_resource_limit", "stage2_resource_limit", "stage2_resource_limit", "tamper"),
            start=1,
        ):
            status, res = self.signed_call("record_moderation_event", {
                "kind": kind,
                "handle": "sloppyuser",
                "github_uid": 90001,
                "detail": f"audit detail {step}",
            }, t0 + step * 10)
            self.assertEqual(status, 200)
            self.assertEqual(res["action"], "logged")
            self.assertEqual(res["strikes"], 0)
            self.assertFalse(res["throttled"])
            self.assertIsNone(res["expires_at"])
            self.assertIsNone(self.desk.ban_status(90001, "sloppyuser", t0 + step * 10))
        self.assertEqual(
            self.desk.strike_info(90001, "sloppyuser", t0 + 100),
            {"strikes": 0, "throttled": False, "anchor": t0 + 100},
        )
        # Reopen actor-moderation.sqlite3 and verify all 5 CI events were durably persisted.
        with closing(sqlite3.connect(self.state_dir / "actor-moderation.sqlite3")) as mconn:
            rows = mconn.execute(
                "SELECT kind, handle, github_uid, detail FROM moderation_events ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 5)
        self.assertEqual([r[0] for r in rows], [
            "stage2_resource_limit", "stage2_resource_limit", "stage2_resource_limit", "stage2_resource_limit", "tamper"
        ])
        self.assertEqual(rows[-1][3], "audit detail 5")

        # User can still claim after CI audit logs; open lease is revoked upon manual admin ban.
        c_status, _ = self.desk.claim({"handle": "sloppyuser", "gap": "L-goldbach-priv-2"}, "203.0.113.50", t0 + 110, auth=bad_pass)
        self.assertEqual(c_status, 201)

        t_ban = t0 + 120
        self.desk.ban_actor(github_uid=90001, handle="sloppyuser", reason="manual admin review", now=t_ban, duration_seconds=86400)
        b_status, b_err = self.desk.claim({"handle": "sloppyuser"}, "203.0.113.50", t_ban + 60, auth=bad_pass)
        self.assertEqual(b_status, 403)
        self.assertEqual(b_err["error"], "account_banned")

        # Labmate on the EXACT SAME NAT IP 203.0.113.50 is NOT affected.
        g_status, _ = self.desk.claim({"handle": "goodlabmate", "gap": "L-goldbach-priv-1"}, "203.0.113.50", t_ban + 60, auth=labmate_pass)
        self.assertEqual(g_status, 201)

        # Temporary manual ban expires after 24h; permanent manual ban persists across handle rename & IP change.
        self.assertIsNone(self.desk.ban_status(90001, "sloppyuser", t_ban + 25 * 3600))
        self.desk.ban_actor(github_uid=90001, handle="sloppyuser", reason="manual permanent ban", now=t_ban + 26 * 3600, duration_seconds=None)
        renamed_pass = desk_mod.contributor_pass(SECRET, 90001, "freshname", t_ban + 400 * 86400)
        r_status, r_err = self.desk.claim(
            {"handle": "freshname"}, "198.51.100.99", t_ban + 365 * 86400, auth=renamed_pass
        )
        self.assertEqual(r_status, 403)
        self.assertTrue(r_err["permanent"])

        # Admin CLI ban_actor.py --unban lifts the permanent ban cleanly.
        out = io.StringIO()
        with patch.object(sys, "argv", ["ban_actor.py", "--state-dir", str(self.state_dir), "--unban", "--uid", "90001"]),              contextlib.redirect_stdout(out):
            ban_actor.main()
        self.assertTrue(json.loads(out.getvalue())["unbanned"])
        self.assertIsNone(self.desk.ban_status(90001, "freshname", t_ban + 365 * 86400))


    def test_retry_pr_dispatch_valid_and_invalid(self):
        alice = self.issue_pass("alice", 101, int(desk_mod.time.time()))
        headers = {"X-Goldbach-Auth": alice}
        # Invalid retry_pr returns 400 rather than raising NameError.
        status_bad, err_bad = self.desk.dispatch(
            "/api/desk/claim",
            {"handle": "alice", "gap": SAMPLE_GAPS[0]["id"], "retry_pr": "not-an-int"},
            headers, "192.0.2.10", b"{}",
        )
        self.assertEqual(status_bad, 400)
        self.assertEqual(err_bad["error"], "invalid_pull_request")

        # Valid retry_pr succeeds via dispatch (no NameError on positive_id).
        status_ok, res_ok = self.desk.dispatch(
            "/api/desk/claim",
            {"handle": "alice", "gap": SAMPLE_GAPS[0]["id"], "retry_pr": 21},
            headers, "192.0.2.10", b"{}",
        )
        self.assertEqual(status_ok, 201, res_ok)

    def test_manual_ban_protects_submitted_and_received_in_flight_leases(self):
        now = 20_000
        alice = self.issue_pass("alice", 40401, now)
        # 1) Unsubmitted legacy claim
        st_c, _ = self.desk.claim({"handle": "alice", "gap": SAMPLE_GAPS[1]["id"]}, "192.0.2.5", now, auth=alice)
        self.assertEqual(st_c, 201)
        # 2) Direct submission received by CI but awaiting run_id assignment
        gap = SAMPLE_GAPS[0]
        sha = hashlib.sha256(gap["statement"].encode()).hexdigest()
        tok = "Bearer " + secrets.token_urlsafe(32)
        st_s, sub = self.desk.submit_direct(
            {"gap": gap["id"], "module": gap["module"], "statement_sha256": sha,
             "source_sha256": "a" * 64, "agent": {"model": "demo", "harness": "codex"}},
            tok, alice, "192.0.2.5", now + 5,
        )
        self.assertEqual(st_s, 200, sub)
        with self.desk.transaction(write=True) as conn:
            conn.execute("UPDATE goldbach_leases SET received_at = ? WHERE head = ?", (now + 6, sub["submission_id"]))

        # Ban via Desk API: unsubmitted claim revoked, in-flight submitted+received preserved.
        self.desk.ban_actor(github_uid=40401, handle="alice", reason="test", now=now + 10, duration_seconds=3600)
        with self.desk.transaction() as conn:
            unsub = conn.execute(
                "SELECT released_at FROM goldbach_leases WHERE gap = ?", (SAMPLE_GAPS[1]["id"],)
            ).fetchone()["released_at"]
            inflight = conn.execute(
                "SELECT released_at FROM goldbach_leases WHERE head = ?", (sub["submission_id"],)
            ).fetchone()["released_at"]
        self.assertIsNotNone(unsub)
        self.assertIsNone(inflight)

        # Ban via admin CLI ban_actor.py also preserves the in-flight submitted+received row.
        out = io.StringIO()
        with patch.object(sys, "argv", ["ban_actor.py", "--state-dir", str(self.state_dir), "--ban", "--uid", "40401", "--hours", "12"]),              contextlib.redirect_stdout(out):
            ban_actor.main()
        with self.desk.transaction() as conn:
            inflight_after_cli = conn.execute(
                "SELECT released_at FROM goldbach_leases WHERE head = ?", (sub["submission_id"],)
            ).fetchone()["released_at"]
        self.assertIsNone(inflight_after_cli)

    def test_concurrent_schema_migration_serialized_without_duplicate_column_error(self):
        import threading
        legacy_db = self.state_dir / "legacy-concurrent.sqlite3"
        # Create a minimal legacy DB missing reward_pool_id and other additive columns.
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE goldbach_leases (
                    token_hash TEXT PRIMARY KEY, gap TEXT NOT NULL, statement_sha256 TEXT NOT NULL,
                    handle TEXT NOT NULL, ip_key TEXT NOT NULL, claimed_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL, absolute_expires_at INTEGER NOT NULL,
                    pr INTEGER, head TEXT, submitted_at INTEGER, run_id INTEGER UNIQUE,
                    checking_at INTEGER, released_at INTEGER, release_reason TEXT,
                    finished_at INTEGER, verdict TEXT
                );
            """)
        barrier = threading.Barrier(2)
        errors = []
        def worker():
            try:
                barrier.wait(timeout=5)
                desk_mod.Desk(legacy_db, SAMPLE_GAPS, SECRET, slug="legacy")
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])

    def test_expired_display_leases_are_pruned_physically(self):
        gap_id = SAMPLE_GAPS[0]["id"]
        alice = self.issue_pass("alice", 501, 2000)
        bob = self.issue_pass("bob", 502, 2000)
        with patch.object(desk_mod.time, "time", return_value=2100):
            st, res = self.desk.display_lease("register", {"gap": gap_id}, alice, 2100)
            self.assertEqual(st, 200)
        # After alice's lease expires, bob registering prunes expired rows physically.
        later = res["expires_at"] + 10
        with patch.object(desk_mod.time, "time", return_value=later):
            st2, _ = self.desk.display_lease("register", {"gap": gap_id}, bob, later)
            self.assertEqual(st2, 200)
        with closing(sqlite3.connect(self.desk.display_db)) as dconn:
            uids = [r[0] for r in dconn.execute("SELECT github_uid FROM task_display_leases").fetchall()]
        self.assertEqual(uids, [502])

    def test_display_renew_stops_and_releases_when_gap_is_proved_or_closed(self):
        gap_id = SAMPLE_GAPS[0]["id"]
        other_gap = SAMPLE_GAPS[1]["id"]
        alice = self.issue_pass("alice", 601, 5000)
        self.desk.external_pending_fn = lambda: {gap_id: 2}
        try:
            with patch.object(desk_mod.time, "time", return_value=5100):
                st, reg = self.desk.display_lease("register", {"gap": gap_id}, alice, 5100)
                self.assertEqual(st, 200)
                self.assertEqual(reg["gap"], gap_id)
                self.assertFalse(reg["task_closed"])
                self.assertEqual(reg["gap_status"], "open")
                self.assertEqual(reg["pending_verifications"], 2)
                self.assertEqual(reg["reported_users"], 1)

            # While still open, renew succeeds and reports live pending_verifications.
            with patch.object(desk_mod.time, "time", return_value=5160):
                st_ok, ren = self.desk.display_lease("renew", {"lease_id": reg["lease_id"]}, alice, 5160)
                self.assertEqual(st_ok, 200)
                self.assertFalse(ren["task_closed"])
                self.assertEqual(ren["pending_verifications"], 2)
                self.assertEqual(ren["reported_users"], 1)

            # Another contributor settles the gap without calling report (writing the authoritative verdict row).
            with self.desk.transaction(write=True) as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS verdicts (
                        run_id INTEGER PRIMARY KEY,
                        body BLOB NOT NULL
                    )
                """)
                conn.execute(
                    "INSERT INTO verdicts(run_id, body) VALUES (?, ?)",
                    (999001, json.dumps({
                        "lemma_id": gap_id,
                        "verdict": "ACCEPTED",
                        "kind": "prove",
                        "handle": "rival",
                    }).encode("utf-8")),
                )

            # Subsequent renew-report MUST fail with 409 task_closed and release the stale display lease.
            with patch.object(desk_mod.time, "time", return_value=5200):
                st_closed, closed_res = self.desk.display_lease("renew", {"lease_id": reg["lease_id"]}, alice, 5200)
                self.assertEqual(st_closed, 409)
                self.assertEqual(closed_res["error"], "task_closed")
                self.assertTrue(closed_res["task_closed"])
                self.assertEqual(closed_res["gap_status"], "proved")
                self.assertTrue(closed_res["lease_released"])

            with closing(sqlite3.connect(self.desk.display_db)) as dconn:
                rows = dconn.execute("SELECT * FROM task_display_leases WHERE github_uid = 601").fetchall()
            self.assertEqual(rows, [])

            # Because the stale lease was auto-released, alice can immediately register a new gap without --replace.
            with patch.object(desk_mod.time, "time", return_value=5210):
                st_new, new_res = self.desk.display_lease("register", {"gap": other_gap}, alice, 5210)
                self.assertEqual(st_new, 200)
                self.assertEqual(new_res["gap"], other_gap)
        finally:
            self.desk.external_pending_fn = None

    def test_tamper_diagnostic_logged_and_cli_local_guard(self):
        now = 30_000
        self.issue_pass("cheater", 77777, now)
        status, res = self.signed_call("record_moderation_event", {
            "kind": "tamper",
            "handle": "cheater",
            "github_uid": 77777,
            "detail": "REJECTED (sorry): theorem depends on sorryAx",
        }, now + 5)
        self.assertEqual(status, 200)
        self.assertEqual(res["action"], "logged")
        self.assertIsNone(self.desk.ban_status(77777, "cheater", now + 999_999))

        # CLI local_check_proof catches sorry, forbidden set_option, modulo %, and passes clean theorem
        gap = SAMPLE_GAPS[0]
        with self.assertRaisesRegex(SystemExit, 'REFUSED.*"sorry"'):
            cli.local_check_proof(b"import Mathlib\ntheorem Conjectures.Goldbach.PrivOne : True := by sorry\n", gap, ROOT)
        with self.assertRaisesRegex(SystemExit, "Nat.mod"):
            cli.local_check_proof(b"import Mathlib\ntheorem Conjectures.Goldbach.PrivOne : 5% 2 = 1 := rfl\n", gap, ROOT)
        cli.local_check_proof(
            "import Mathlib\nset_option maxHeartbeats 400000 in\ntheorem Conjectures.Goldbach.PrivOne : ∀ n : Nat, n = n := fun n => rfl\n".encode("utf-8"),
            gap,
            ROOT,
        )

    def test_cli_accepts_pinned_grh_imports_and_scopes_the_legacy_wrapper(self):
        gap = SAMPLE_GAPS[0]

        def check(module, imports=()):
            proof = f"import {module}\ntheorem {gap['module']} : True := True.intro\n".encode()
            cli.local_check_proof(proof, {**gap, "imports": imports}, ROOT)

        for module in ("Main", "Statements", "Lib.Analytic.DirichletTheta", "New.Main"):
            with self.subTest(module=module):
                check(module)
        for module in ("Challenge", "GRHCompact.New.Main", "New", "Lib", "Main.Extra"):
            with self.subTest(module=module), self.assertRaisesRegex(SystemExit, "is not allowed"):
                check(module)
        for module in ("ResearchSupport.GRH", "ResearchSupport.GRHSource.Main"):
            with self.subTest(module=module):
                with self.assertRaisesRegex(SystemExit, "is not allowed"):
                    check(module)
                check(module, ("ResearchSupport.GRH",))


    def test_record_diagnostic_requires_run_id_and_reports_misses(self):
        # Issue #162: run_id is mandatory and a miss is reported, never answered with stored=true.
        now = 2000
        gap = SAMPLE_GAPS[0]
        sha = hashlib.sha256(gap["statement"].encode()).hexdigest()
        token = "Bearer " + secrets.token_urlsafe(32)
        auth = desk_mod.contributor_pass(SECRET, 10001, "alice", 90000)
        body = {"gap": gap["id"], "module": gap["module"], "statement_sha256": sha,
                "source_sha256": "2" * 64, "agent": {"model": "demo", "harness": "codex"}}
        status, sub = self.desk.submit_direct(body, token, auth, "192.0.2.8", now)
        self.assertEqual(status, 200, sub)
        sub_id = sub["submission_id"]
        status, _ = self.signed_call("authorize", {"pr": 0, "head": sub_id, "handle": "alice",
            "gap": gap["id"], "run_id": 501, "kind": "prove", "module": gap["module"],
            "statement_sha256": sha}, now + 10)
        self.assertEqual(status, 200)
        status, result = self.signed_call("record_diagnostic", {"gap": gap["id"], "head": sub_id,
            "run_id": 501, "diagnostic": "REJECTED (statement): type mismatch"}, now + 20)
        self.assertEqual(status, 200)
        self.assertTrue(result["stored"])
        status, result = self.signed_call("record_diagnostic", {"gap": gap["id"], "head": sub_id,
            "run_id": 999, "diagnostic": "late diagnostic"}, now + 30)
        self.assertEqual((status, result["error"]), (409, "no_matching_run"))
        status, result = self.signed_call("record_diagnostic", {"gap": gap["id"], "head": sub_id,
            "diagnostic": "no run id"}, now + 40)
        self.assertEqual((status, result["error"]), (400, "invalid_diagnostic"))

    def test_submit_direct_pr_zero_marker_matches_other_paths(self):
        # Issue #162: pr=0 is the private-direct storage marker accepted by /api/desk/submit,
        # update_lease and the status surface, so submit-direct accepts it too; a non-zero pr
        # still names a public PR and stays rejected here.
        now = 2000
        gap = SAMPLE_GAPS[0]
        sha = hashlib.sha256(gap["statement"].encode()).hexdigest()
        token = "Bearer " + secrets.token_urlsafe(32)
        auth = desk_mod.contributor_pass(SECRET, 10002, "bob", 90000)
        body = {"gap": gap["id"], "module": gap["module"], "statement_sha256": sha,
                "source_sha256": "3" * 64, "agent": {"model": "demo", "harness": "codex"},
                "pr": 0}
        status, result = self.desk.submit_direct(body, token, auth, "192.0.2.9", now)
        self.assertEqual(status, 200, result)
        body["pr"] = 12
        status, result = self.desk.submit_direct(body, token, auth, "192.0.2.9", now + 10)
        self.assertEqual((status, result["error"]), (400, "invalid_submission"))


if __name__ == "__main__":
    unittest.main()
