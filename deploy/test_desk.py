import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from deploy import github_identity, reductions
from deploy.desk import (
    CHECK_SECONDS,
    Desk,
    NO_RESEARCH_DEADLINE,
    RECOVER_FAILURE_GLOBAL_LIMIT,
    RECOVER_FAILURE_IP_LIMIT,
    _RECOVER_FAILURES,
    contributor_pass,
    fleet_pass,
)
from deploy import _legacy_cli_fixture as cli

GAPS = [
    {"id": f"L-goldbach-{i:03}", "statement": f"True {-i}"}
    for i in range(1, 6)
]
SECRET = b"test-secret"
BASE = "/api/desk/"
START = 1_000_000


class ClaimPriorityTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": folder}))
        self.gap = GAPS[0]["id"]
        self.desk = Desk(Path(folder) / "desk.sqlite3", [GAPS[0] | {"parallel": False}], SECRET)
        self.assertIs(self.desk.gaps[self.gap]["parallel"], False)
        self.earnings = {8: 30, 3: 30}
        self.enterContext(patch.object(self.desk, "wallet_earnings",
                                      side_effect=lambda conn, uid, now: self.earnings.get(uid, 0)))

    def claim(self, handle, uid=None, *, now=START, priority=False, **body):
        auth = contributor_pass(SECRET, uid, handle, START + 3600) if uid is not None else None
        if "gap" not in body and "candidates" not in body:
            body["gap"] = self.gap
        headers = {"X-Goldbach-Auth": auth} if auth else {}
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.dispatch(BASE + "claim", {"handle": handle, "priority": priority, **body},
                                      headers, "192.0.2.1", b"")

    def release(self, token):
        with patch("deploy.desk.time.time", return_value=START):
            self.assertEqual(self.desk.dispatch(BASE + "release", {}, {"Authorization": "Bearer " + token},
                                               "192.0.2.1", b"")[0], 200)

    def redemptions(self):
        with self.desk.transaction() as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT desk, github_uid, kind, target, cost FROM point_redemptions ORDER BY created_at, github_uid"
            )]

    def test_fifo_reservation_does_not_preempt_and_cannot_be_bypassed(self):
        status, holder = self.claim("holder")
        self.assertEqual(status, 201)
        first = self.claim("first", 8, priority=True)
        self.assertEqual(first, (409, {"error": "claim_priority_queued", "expires_at": START + 120}))
        self.assertEqual(self.claim("renamed", 8, priority=True, now=START + 20), first)
        self.assertEqual(self.claim("second", 3, priority=True), first)
        self.assertEqual(self.claim("holder", token=holder["lease"]["token"])[0], 201)
        self.assertEqual(self.redemptions(), [])
        self.release(holder["lease"]["token"])
        self.assertEqual(self.claim("other"), (409, {"error": "claim_priority_reserved", "expires_at": START + 120}))
        self.assertEqual(self.claim("other", gap=None), (409, {"error": "no_available_gap"}))
        self.assertEqual(self.claim("other", candidates=[self.gap]),
                         (409, {"error": "no_available_gap", "reasons": {self.gap: "claim_priority_reserved"}}))
        self.assertEqual(self.claim("second", 3, priority=True), first)
        status, won = self.claim("renamed", 8, priority=True)
        self.assertEqual(status, 201, won)
        lease = won["lease"]
        self.assertEqual(self.claim("renamed", 8, priority=True, token=lease["token"])[1]["lease"], lease)
        self.assertEqual(self.claim("renamed", 3, priority=True, token=lease["token"]),
                         (409, {"error": "lease_token_reused"}))
        self.assertEqual(self.redemptions(), [(self.desk.slug, 8, "claim_priority", self.desk.token_hash(lease["token"]), 30)])
        self.release(lease["token"])
        self.assertEqual(self.claim("second", 3, priority=True)[0], 201)

    def test_expired_or_insolvent_entries_do_not_block_ordinary_claims(self):
        holder = self.claim("holder")[1]["lease"]["token"]
        self.assertEqual(self.claim("first", 8, priority=True)[0], 409)
        self.earnings[8] = 29
        self.assertEqual(self.claim("first", 8, priority=True), (409, {"error": "insufficient_points"}))
        self.assertEqual(self.claim("second", 3, priority=True, now=START + 1)[0], 409)
        self.release(holder)
        self.assertEqual(self.claim("other"), (409, {"error": "claim_priority_reserved", "expires_at": START + 121}))
        self.assertEqual(self.claim("other", now=START + 121)[0], 201)
        self.assertEqual(self.redemptions(), [])

    def test_only_insolvent_waiter_does_not_reserve_free_task(self):
        holder = self.claim("holder")[1]["lease"]["token"]
        self.assertEqual(self.claim("first", 8, priority=True)[0], 409)
        self.earnings[8] = 0
        self.release(holder)
        self.assertEqual(self.claim("other")[0], 201)
        self.assertEqual(self.redemptions(), [])

    def test_queue_does_not_follow_changed_statement(self):
        holder = self.claim("holder")[1]["lease"]["token"]
        self.assertEqual(self.claim("first", 8, priority=True)[0], 409)
        self.release(holder)
        self.desk.gaps[self.gap]["statement"] = "True"
        self.assertEqual(self.claim("other")[0], 201)
        self.assertEqual(self.redemptions(), [])

    def test_same_uid_concurrent_retries_with_token_only_spend_once(self):
        body = {"handle": "alice", "gap": self.gap, "priority": True, "token": secrets.token_urlsafe(32)}
        auth = contributor_pass(SECRET, 8, "alice", START + 3600)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: self.desk.claim(body, "192.0.2.1", START, auth=auth), range(2)))
        self.assertEqual([status for status, _ in results], [201, 201])
        self.assertEqual(results[0][1]["lease"], results[1][1]["lease"])
        self.assertEqual(self.redemptions(), [(self.desk.slug, 8, "claim_priority", self.desk.token_hash(body["token"]), 30)])

    def test_opt_in_checks_authentication_selection_and_canonical_state(self):
        self.assertEqual(self.claim("alice", priority=True), (401, {"error": "invalid_contributor_pass"}))
        for kwargs in ({"gap": None}, {"candidates": [self.gap]}):
            self.assertEqual(self.claim("alice", 8, priority=True, **kwargs), (400, {"error": "claim_priority_requires_gap"}))
        self.assertEqual(self.claim("alice", 8, priority="true"), (400, {"error": "invalid_priority"}))
        self.desk.gaps[self.gap]["parallel"] = True
        self.assertEqual(self.claim("alice", 8, priority=True), (409, {"error": "claim_priority_unavailable"}))
        self.desk.gaps[self.gap].update(parallel=False, claims_closed=True)
        self.assertEqual(self.claim("alice", 8, priority=True), (409, {"error": "claims_closed"}))
        self.assertEqual(self.redemptions(), [])

    def test_unmigrated_database_still_allows_ordinary_nonparallel_claims(self):
        with self.desk.transaction(write=True) as conn:
            conn.execute("DROP TABLE point_claim_priority")
            conn.execute("DROP TABLE point_redemptions")
        self.assertEqual(self.claim("alice", 8, priority=True), (503, {"error": "claim_priority_not_ready"}))
        self.assertEqual(self.claim("other")[0], 201)

    def test_failed_redemption_rolls_back_new_lease(self):
        with patch.object(self.desk, "record_redemption", side_effect=RuntimeError("ledger write failed")):
            with self.assertRaisesRegex(RuntimeError, "ledger write failed"):
                self.claim("alice", 8, priority=True)
        self.assertEqual(self.redemptions(), [])
        self.assertEqual(self.claim("other")[0], 201)


class DeskTests(unittest.TestCase):
    def setUp(self):
        _RECOVER_FAILURES.clear()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": folder, "GOLDBACH_CUTS_ENABLED": "1"}))
        self.db = Path(folder) / "verdicts.sqlite3"
        self.desk = Desk(self.db, GAPS, SECRET)

    def test_parallel_shortlists_distribute_and_count_other_attempts(self):
        ids = [gap["id"] for gap in GAPS]
        self.desk.gaps = {g["id"]: {**g, "parallel": True} for g in GAPS}

        def claim_one(i):
            body = {"handle": f"agent-{i}", "candidates": ids}
            content = json.dumps(body, separators=(",", ":")).encode()
            return self.desk.dispatch(BASE + "claim", body, {}, f"10.{i}.1.1", content)

        with patch("deploy.desk.time.time", return_value=START), ThreadPoolExecutor(max_workers=12) as workers:
            receipts = list(workers.map(claim_one, range(100)))
        self.assertTrue(all(code == 201 for code, _ in receipts), [r for r in receipts if r[0] != 201])
        for gap in ids:
            loads = sorted(r["active_claims"] for _, r in receipts if r["gap"]["id"] == gap)
            self.assertEqual(loads, list(range(20)))
        first = receipts[0][1]
        self.assertEqual(self.submit(first["lease"]["token"])[0], 200)
        with self.desk.transaction() as conn:
            self.assertEqual(self.desk.claim_counts(conn, START)[first["gap"]["id"]], (19, 1))

    def test_legacy_skirt_cut_resolves_migrated_import(self):
        task = "L-goldbach-cut-2227bc30cdcedfaeb5f95979"
        statement = "∀ n : ℕ, n = n"
        module = "Conjectures.Cuts.Task2227bc30cdcedfaeb5f95979"
        legacy = "PEqualNP.Outside.L_goldbach_skirt_paired_annulus_kernel"
        canonical = "Conjectures.Goldbach.SkirtPairedAnnulusKernel"
        descriptor = {
            "id": task, "statement": statement, "module": module,
            "file": "lean/Conjectures/Cuts/Task2227bc30cdcedfaeb5f95979.lean",
            "imports": [legacy],
        }
        stored = json.dumps(descriptor)
        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (task, stored))
            conn.execute("INSERT INTO reductions VALUES (1, ?, ?, 'live', NULL)",
                         (GAPS[0]["id"], "Conjectures.Cuts.TestParent"))
            conn.execute("INSERT INTO cut_premises VALUES (1, 1, ?)", (task,))
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (task, START))
            detail = next(self.desk.research_gaps(conn, task))
        self.assertEqual(detail["imports"], [canonical])
        self.assertEqual(detail["statement"], statement)

        code, receipt = self.request("claim", {"gap": task, "handle": "legacy-cut-test"})
        self.assertEqual(code, 201, receipt)
        self.assertEqual(receipt["gap"]["imports"], [canonical])
        resolved = self.desk.resolve_module(module)["gap"]
        self.assertEqual(resolved, {**descriptor, "imports": [canonical], "parallel": True})
        with self.desk.transaction() as conn:
            row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (task,)).fetchone()
        self.assertEqual(row[0], stored)

    def test_challenges_require_explicit_claim(self):
        self.desk.gaps = {g["id"]: {**g, "challenge_only": True} for g in GAPS}
        automatic = {"handle": "alice"}
        self.assertEqual(self.request("claim", automatic)[0], 409)
        self.desk.gaps[GAPS[2]["id"]]["challenge_only"] = False
        code, result = self.request("claim", automatic)
        self.assertEqual(code, 201)
        self.assertEqual(result["gap"]["id"], GAPS[2]["id"])
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": GAPS[0]["id"]})[0], 201)

    def test_sibling_lookup_uses_frozen_prove_leases_and_requires_signature(self):
        gap = GAPS[0]["id"]
        with self.desk.transaction(write=True) as conn:
            for i, (pr, head, kind, statement, verdict) in enumerate([
                (10, "1", "prove", "frozen", "ACCEPTED"), (11, "2", "prove", "frozen", None),
                (12, "3", "prove", "old", None), (13, "4", "cut", "frozen", None),
                (0, "5", "prove", "frozen", None), (14, "6", "prove", "frozen", "ACCEPTED"),
                # Neither an older accepted head nor another frozen statement certifies head 2.
                (11, "7", "prove", "frozen", "ACCEPTED"), (11, "2", "prove", "old", "ACCEPTED"),
            ], 1):
                conn.execute("""INSERT INTO goldbach_leases
                    (token_hash,gap,handle,ip_key,statement_sha256,claimed_at,expires_at,
                     absolute_expires_at,pr,head,run_id,kind,verdict,finished_at)
                    VALUES (?,?,?,?,?,1,2,2,?,?,?,?,?,?)""",
                    (str(i), gap, "author", "ip", statement, pr, head*40,
                     i if verdict else None, kind, verdict, 2 if verdict else None))
        body = {"gap": gap, "run_id": 1}
        self.assertEqual(self.request("proof-siblings", body)[0], 401)
        code, response = self.request("proof-siblings", body, sign=True)
        self.assertEqual(code, 200)
        self.assertEqual([(s["pr"], s["head"], s["accepted"]) for s in response["siblings"]],
                         [(11, "2"*40, 0), (14, "6"*40, 1), (11, "7"*40, 1)])
        after = response["siblings"][-1]["cursor"]
        self.assertEqual(self.request("proof-siblings", body | {"after": after}, sign=True)[1], {"siblings": []})

    def test_closing_new_claims_honors_an_existing_lease(self):
        token = self.claim()
        gap = GAPS[0] | {"parallel": True, "challenge_only": True, "claims_closed": True}
        self.desk = Desk(self.db, [gap], SECRET)
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": gap["id"]}),
                         (409, {"error": "claims_closed"}))
        self.assertEqual(self.request("claim", {"handle": "bob"})[0], 409)
        with patch("deploy.desk.time.time", return_value=START):
            self.assertEqual(self.desk.progress_snapshot(), (0, 1, 0, {gap["id"]}))
        self.assertEqual(self.request("beat", {}, token=token)[0], 200)
        self.assertEqual(self.submit(token)[0], 200)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.record(102, gap["id"], "ACCEPTED")
        self.assertEqual(self.desk.progress(), (1, 1, 0))

    def test_reviewed_joshi_abc_cut_claims(self):
        closed = "L-joshi-abc-cut-8276d91cf4975adb111708a7"
        challenge = "L-joshi-abc-cut-53a9700fed425748e86d8e29"
        parent = GAPS[0] | {"challenge_only": True}
        self.desk = Desk(self.db, [parent], SECRET, slug="joshi-abc")

        def insert_cut(conn, gap_id, statement, position):
            module = "Conjectures.Cuts.Task" + gap_id.removeprefix("L-joshi-abc-cut-")
            gap = reductions.target({"id": gap_id, "statement": statement}, module)
            stored = json.dumps(gap)
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (gap_id, stored))
            conn.execute("INSERT INTO cut_premises VALUES (1, ?, ?)", (position, gap_id))
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (gap_id, START))
            return gap, stored

        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO reductions VALUES (1, ?, ?, 'live', NULL)",
                         (parent["id"], "Conjectures.Cuts.TestParent"))
            frozen, stored = insert_cut(conn, closed, "∀ n : ℕ, n = n", 1)
            insert_cut(conn, challenge, "True", 2)

        old_claim = {"handle": "alice", "candidates": [closed]}
        with patch.object(reductions, "CUT_CLAIMS_CLOSED", frozenset()):
            code, receipt = self.request("claim", old_claim)
        self.assertEqual(code, 201, receipt)
        token = receipt["lease"]["token"]
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": closed}),
                         (409, {"error": "claims_closed"}))
        self.assertEqual(self.request("claim", {"handle": "bob"}),
                         (409, {"error": "no_available_gap"}))
        self.assertEqual(self.request("claim", {"handle": "bob", "candidates": [closed]}),
                         (409, {"error": "no_available_gap", "reasons": {closed: "claims_closed"}}))
        self.assertEqual(self.request("claim", {"handle": "bob", "candidates": [challenge]}),
                         (409, {"error": "no_available_gap", "reasons": {challenge: "explicit_claim_only"}}))
        code, explicit = self.request("claim", {"handle": "bob", "gap": challenge})
        self.assertEqual(code, 201, explicit)
        self.assertIs(explicit["gap"]["challenge_only"], True)

        code, replay = self.request("claim", {**old_claim, "token": token})
        self.assertEqual(code, 201, replay)
        self.assertEqual(replay["lease"], receipt["lease"])
        self.assertEqual(self.request("beat", {}, token=token)[0], 200)
        self.assertEqual(self.submit(token)[0], 200)
        auth = self.authorization(gap=closed, module=frozen["module"],
                                  statement_sha256=reductions.digest(frozen["statement"]))
        self.assertEqual(self.request("authorize", auth, sign=True), (200, {"authorized": True}))
        self.assertEqual(self.desk.resolve_module(frozen["module"])["gap"],
                         frozen | {"claims_closed": True, "parallel": True})

        with self.desk.transaction(write=True) as conn:
            detail = next(self.desk.research_gaps(conn, closed))
            self.assertIs(detail["claims_closed"], True)
            self.assertEqual(detail["cut_reason"], "claims_closed")
            self.assertEqual(conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (closed,)).fetchone()[0],
                             stored)
            children = [child for child, in conn.execute("SELECT child FROM cut_premises WHERE run=1 ORDER BY position")]
            self.assertEqual(children, [closed, challenge])
            statement = "∀ n : ℕ, n + 0 = n"
            unreviewed = "L-joshi-abc-cut-" + reductions.digest("joshi-abc\n" + statement)[:24]
            insert_cut(conn, unreviewed, statement, 3)

        code, automatic = self.request("claim", {"handle": "carol"})
        self.assertEqual(code, 201, automatic)
        self.assertEqual(automatic["gap"]["id"], unreviewed)
        code, shortlist = self.request("claim", {"handle": "dan", "candidates": [closed, challenge, unreviewed]},
                                       ip="192.0.2.4")
        self.assertEqual(code, 201, shortlist)
        self.assertEqual(shortlist["gap"]["id"], unreviewed)
        self.record(102, closed, "ACCEPTED")
        self.assertEqual(self.desk.progress()[:2], (1, 4))

    def test_claim_reports_exact_reasons_for_unknown_inactive_and_resolved_candidates(self):
        orphan = "L-goldbach-cut-deadbeefdeadbeefdeadbeef"
        with self.desk.transaction(write=True) as conn:
            gap = reductions.target({"id": orphan, "statement": "2 = 2"}, "Conjectures.Cuts.Taskdeadbeefdeadbeefdeadbeef")
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (orphan, json.dumps(gap)))
            detail = next(self.desk.research_gaps(conn, orphan))
            self.assertIs(detail["claims_closed"], True)
            self.assertEqual(detail["claims_closed_reason"], "cut_inactive")
            self.assertEqual(detail["cut_reason"], "cut_inactive")
        self.record(201, GAPS[0]["id"], "ACCEPTED")
        missing = "L-goldbach-cut-000000000000000000000000"
        self.assertEqual(
            self.request("claim", {"handle": "alice", "kind": "refute", "candidates": [missing, orphan, GAPS[0]["id"]]}),
            (409, {"error": "no_available_gap", "reasons": {
                missing: "unknown_gap",
                orphan: "cut_inactive",
                GAPS[0]["id"]: "already_resolved",
            }}),
        )
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"]}),
            (409, {"error": "no_available_gap", "reasons": {GAPS[0]["id"]: "already_resolved"}}),
        )

    def test_twin_primes_challenges_and_closed_generated_claims(self):
        parent = {"id": "L-twin-primes-endpoint", "statement": "True", "challenge_only": True}
        closed = "L-twin-primes-cut-eab152a8e7bb4b1e20729adb"
        challenge = "L-twin-primes-cut-3567d85768c92b3b8658392f"
        self.desk = Desk(self.db, [parent], SECRET, slug="twin-primes")
        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO reductions VALUES (1, ?, ?, 'live', NULL)",
                         (parent["id"], "Conjectures.Cuts.TestParent"))
            for pos, (gap_id, statement) in enumerate(((closed, "True"), (challenge, "1 = 1"))):
                module = "Conjectures.Cuts.Task" + gap_id.removeprefix("L-twin-primes-cut-")
                gap = reductions.target({"id": gap_id, "statement": statement}, module)
                conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (gap_id, json.dumps(gap)))
                conn.execute("INSERT INTO cut_premises VALUES (1, ?, ?)", (pos, gap_id))
                conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (gap_id, START))

        old_claim = {"handle": "alice", "candidates": [closed]}
        with patch.object(reductions, "TWIN_PRIME_CUT_CLAIMS_CLOSED", frozenset()):
            code, receipt = self.request("claim", old_claim)
        self.assertEqual(code, 201, receipt)
        self.assertEqual(self.request("claim", {"handle": "bob", "gap": closed}),
                         (409, {"error": "claims_closed"}))
        self.assertEqual(self.request("claim", {"handle": "bob"}),
                         (409, {"error": "no_available_gap"}))
        self.assertEqual(
            self.request("claim", {"handle": "bob", "candidates": [parent["id"], closed, challenge]}),
            (409, {"error": "no_available_gap", "reasons": {
                parent["id"]: "explicit_claim_only",
                closed: "claims_closed",
                challenge: "explicit_claim_only",
            }}),
        )
        for handle, gap_id in (("bob", challenge), ("carol", parent["id"])):
            code, explicit = self.request("claim", {"handle": handle, "gap": gap_id})
            self.assertEqual(code, 201, explicit)
            self.assertIs(explicit["gap"]["challenge_only"], True)

        token = receipt["lease"]["token"]
        code, replay = self.request("claim", {**old_claim, "token": token})
        self.assertEqual(code, 201, replay)
        self.assertEqual(replay["lease"], receipt["lease"])
        self.assertEqual(self.request("beat", {}, token=token)[0], 200)
        self.assertEqual(self.submit(token)[0], 200)
        gap = receipt["gap"]
        auth = self.authorization(gap=closed, module=gap["module"],
                                  statement_sha256=reductions.digest(gap["statement"]))
        self.assertEqual(self.request("authorize", auth, sign=True), (200, {"authorized": True}))

    def request(self, path, body, *, token=None, sign=False, now=START, ip="2001:db8::1"):
        content = json.dumps(body, separators=(",", ":")).encode()
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if sign:
            headers["X-Goldbach-Signature"] = "sha256=" + hmac.new(SECRET, content, hashlib.sha256).hexdigest()
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.dispatch(BASE + path, body, headers, ip, content)

    def claim(self, handle="Alice", **options):
        status, data = self.request("claim", {"handle": handle, "gap": GAPS[0]["id"]}, **options)
        self.assertEqual(status, 201, data)
        return data["lease"]["token"]

    def submit(self, token, *, pr=8, head="a" * 40):
        return self.request("submit", {"pr": pr, "head": head, "agent": {"model": "test-model", "harness": "codex"}}, token=token)

    def test_pr_submission_persists_and_freezes_private_telemetry(self):
        token = self.claim()
        agent = {"model": "test-model", "harness": "codex", "reasoning_effort": "low",
                 "token_usage": 0, "task_time_ms": None}
        body = {"pr": 8, "head": "a" * 40, "agent": agent}
        self.assertEqual(self.request("submit", {**body, "agent": {**agent, "token_usage": -1}}, token=token),
                         (400, {"error": "invalid_token_usage"}))
        self.assertEqual(self.request("submit", body, token=token)[0], 200)
        self.assertEqual(self.request("submit", {**body, "agent": {**agent, "token_usage": 1}}, token=token),
                         (409, {"error": "submission_metadata_frozen"}))
        self.assertEqual(self.request("submit", body, token=token)[0], 200)
        self.assertEqual(self.request("submit", {"pr": 8, "head": "a" * 40}, token=token)[0], 200)
        with self.desk.transaction(write=False) as conn:
            row = conn.execute("SELECT model, reasoning_effort, token_usage, task_time_ms "
                               "FROM goldbach_leases WHERE pr=8").fetchone()
        self.assertEqual(tuple(row), ("test-model", "low", 0, None))

    def test_missing_gist_spam_cannot_lock_out_the_global_auth_quota(self):
        # #138 part 1: a missing gist is noise, not credential guessing, so
        # 404-derived failures from many networks must not trip the global
        # bucket and 429 every other user for an hour.
        missing = github_identity.GithubProofError("github_proof_mismatch", 422, gist_missing=True)
        with patch.object(github_identity, "verify_gist", side_effect=missing) as verify:
            for i in range(RECOVER_FAILURE_GLOBAL_LIMIT):
                ip = f"10.0.0.{i}"
                status, data = self.desk.auth_challenge({"handle": f"victim{i}"}, ip, START)
                self.assertEqual(status, 200)
                status, _ = self.desk.auth_verify(
                    {"handle": f"victim{i}", "gist": "f" * 32,
                     "expires_at": data["expires_at"], "challenge": data["challenge"]},
                    ip, START)
                self.assertEqual(status, 422)
        self.assertEqual(verify.call_count, RECOVER_FAILURE_GLOBAL_LIMIT)
        with patch.object(github_identity, "verify_gist", return_value=(7, "fresh")):
            status, data = self.desk.auth_challenge({"handle": "fresh"}, "10.9.9.9", START)
            self.assertEqual(status, 200)
            status, _ = self.desk.auth_verify(
                {"handle": "fresh", "gist": "f" * 32,
                 "expires_at": data["expires_at"], "challenge": data["challenge"]},
                "10.9.9.9", START)
        self.assertEqual(status, 200, data)

    def test_guessing_storm_still_caps_the_global_auth_quota(self):
        mismatch = github_identity.GithubProofError("github_proof_mismatch", 422)
        with patch.object(github_identity, "verify_gist", side_effect=mismatch):
            for i in range(RECOVER_FAILURE_GLOBAL_LIMIT):
                ip = f"10.1.0.{i}"
                status, data = self.desk.auth_challenge({"handle": f"h{i:02d}"}, ip, START)
                self.assertEqual(status, 200)
                status, _ = self.desk.auth_verify(
                    {"handle": f"h{i:02d}", "gist": "f" * 32,
                     "expires_at": data["expires_at"], "challenge": data["challenge"]},
                    ip, START)
                self.assertEqual(status, 422)
        with patch.object(github_identity, "verify_gist", return_value=(8, "fresh")) as verify:
            status, data = self.desk.auth_challenge({"handle": "fresh"}, "10.8.8.8", START + 1)
            self.assertEqual(status, 200)
            status, _ = self.desk.auth_verify(
                {"handle": "fresh", "gist": "f" * 32,
                 "expires_at": data["expires_at"], "challenge": data["challenge"]},
                "10.8.8.8", START + 1)
        self.assertEqual(status, 429)
        verify.assert_not_called()

    def test_missing_gist_failures_still_cap_each_network(self):
        missing = github_identity.GithubProofError("github_proof_mismatch", 422, gist_missing=True)
        with patch.object(github_identity, "verify_gist", side_effect=missing):
            for _ in range(RECOVER_FAILURE_IP_LIMIT):
                status, data = self.desk.auth_challenge({"handle": "sq"}, "10.4.4.4", START)
                self.assertEqual(status, 200)
                status, _ = self.desk.auth_verify(
                    {"handle": "sq", "gist": "f" * 32,
                     "expires_at": data["expires_at"], "challenge": data["challenge"]},
                    "10.4.4.4", START)
                self.assertEqual(status, 422)
            with patch.object(github_identity, "verify_gist", side_effect=missing) as verify:
                status, data = self.desk.auth_challenge({"handle": "sq"}, "10.4.4.4", START)
                self.assertEqual(status, 200)
                status, _ = self.desk.auth_verify(
                    {"handle": "sq", "gist": "f" * 32,
                     "expires_at": data["expires_at"], "challenge": data["challenge"]},
                    "10.4.4.4", START)
        self.assertEqual(status, 429)
        verify.assert_not_called()

    def test_anonymous_self_reported_handle_cannot_lock_verified_claim(self):
        # #138 part 2: an unauthenticated claim under a self-reported handle
        # must not hold the verified handle out of claiming.
        status, data = self.desk.claim({"handle": "alice", "gap": GAPS[0]["id"]}, "10.5.0.1", START)
        self.assertEqual(status, 201, data)
        verified = contributor_pass(SECRET, 7, "alice", START + 3600)
        status, data = self.desk.claim(
            {"handle": "alice", "gap": GAPS[1]["id"]}, "10.5.0.2", START + 1, None, verified)
        self.assertEqual(status, 201, data)

    def test_unbound_leases_still_cap_their_own_network(self):
        status, _ = self.desk.claim({"handle": "bob", "gap": GAPS[0]["id"]}, "10.6.0.1", START)
        self.assertEqual(status, 201)
        status, data = self.desk.claim({"handle": "bob", "gap": GAPS[1]["id"]}, "10.6.0.1", START + 1)
        self.assertEqual(status, 409, data)
        # A different network is not blocked by someone else's unbound lease.
        status, data = self.desk.claim({"handle": "bob", "gap": GAPS[1]["id"]}, "10.6.0.2", START + 1)
        self.assertEqual(status, 201, data)

    def test_verified_uid_still_caps_its_own_unsubmitted_leases(self):
        verified = contributor_pass(SECRET, 7, "alice", START + 3600)
        status, _ = self.desk.claim(
            {"handle": "alice", "gap": GAPS[0]["id"]}, "10.7.0.1", START, None, verified)
        self.assertEqual(status, 201)
        status, data = self.desk.claim(
            {"handle": "alice", "gap": GAPS[1]["id"]}, "10.7.0.2", START + 1, None, verified)
        self.assertEqual(status, 409, data)

    def authorization(self, **changes):
        result = {
            "pr": 8,
            "head": "a" * 40,
            "handle": "Alice",
            "gap": GAPS[0]["id"],
            "run_id": 102,
            "statement_sha256": hashlib.sha256(GAPS[0]["statement"].encode()).hexdigest(),
        }
        result.update(changes)
        return result

    def record(self, run_id, lemma_id, verdict, attempt=1):
        data = {"run_id": run_id, "lemma_id": lemma_id, "verdict": verdict, "run_attempt": attempt}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS verdicts (
                    run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt)
                )
            """)
            conn.execute("INSERT INTO verdicts VALUES (?, ?, ?)", (run_id, attempt, json.dumps(data).encode()))
            self.desk.record_verdict(data, conn)

    def status(self, now=START):
        with patch("deploy.desk.time.time", return_value=now):
            return self.desk.public_status()

    def test_pending_pr_keeps_authorization_while_next_task_is_claimed(self):
        first = self.claim()
        self.assertEqual(self.submit(first)[0], 200)
        status, second = self.request("claim", {"handle": "Alice"})
        self.assertEqual(status, 201)
        self.assertNotEqual(second["gap"]["id"], GAPS[0]["id"])
        self.assertEqual(self.request("claim", {"handle": "Alice"})[0], 409)
        self.assertEqual(self.submit(second["lease"]["token"], pr=9, head="b"*40)[0], 200)
        self.assertEqual(self.request("claim", {"handle": "Alice"})[0], 409)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)

    def test_pending_is_private_and_lists_submitted_unchecked_lease(self):
        self.assertEqual(self.request("pending", {})[0], 401)
        token = self.claim()
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "working"})
        self.assertEqual(self.request("pending", {}, sign=True)[1], {"pending": []})
        self.assertEqual(self.submit(token)[0], 200)
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "submitted"})
        self.assertEqual(self.request("pending", {}, sign=True)[1], {"pending": [
            {"pr": 8, "head": "a" * 40, "handle": "alice", "gap": GAPS[0]["id"]}
        ]})
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "checking"})
        self.assertEqual(self.request("pending", {}, sign=True)[1], {"pending": []})

    def test_prior_proofs_are_ineligible_and_uncredited(self):
        self.record(99, GAPS[0]["id"], "ACCEPTED")
        self.assertEqual(self.request("claim", {"handle": "Bob", "gap": GAPS[0]["id"]})[0], 409)
        self.assertEqual(self.request("claim", {"handle": "Bob"})[1]["gap"]["id"], GAPS[1]["id"])
        self.assertEqual(self.status()["leaderboard"], [])

    def test_participants_can_claim_the_same_gap_concurrently(self):
        def claim(i):
            return self.desk.claim({"handle": f"Agent{i}", "gap": GAPS[0]["id"]}, f"192.0.2.{i}", START)[0]

        with ThreadPoolExecutor(max_workers=8) as workers:
            outcomes = list(workers.map(claim, range(1, 17)))
        self.assertEqual(outcomes, [201] * 16)

    def test_research_claim_survives_a_week_without_heartbeat(self):
        token = self.claim()
        later = START + 7 * 86400
        self.assertEqual(self.status(later)["active"], 1)
        code, lease = self.request("beat", {}, token=token, now=later)
        self.assertEqual(code, 200)
        self.assertEqual(lease["expires_at"], NO_RESEARCH_DEADLINE)
        self.assertEqual(self.request("release", {}, token=token, now=later)[0], 200)
        self.assertEqual(self.status(later)["active"], 0)

    def test_automatic_claim_prefers_a_route_milestone(self):
        self.desk.gaps[GAPS[1]["id"]]["role"] = "endpoint"
        code, result = self.request("claim", {"handle": "alice"})
        self.assertEqual(code, 201)
        self.assertEqual(result["gap"]["id"], GAPS[1]["id"])

    def test_only_a_matching_signed_workflow_can_authorize(self):
        token = self.claim()
        self.assertEqual(self.submit(token)[0], 200)
        self.assertEqual(self.request("authorize", self.authorization())[0], 401)
        for changes in (
            {"head": "b" * 40},
            {"handle": "Mallory"},
            {"statement_sha256": "0" * 64},
            {"pr": 9},
        ):
            self.assertEqual(self.request("authorize", self.authorization(**changes), sign=True)[0], 409)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True), (200, {"authorized": True}))
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.assertEqual(self.request("authorize", self.authorization(run_id=103), sign=True)[0], 409)
        self.assertEqual(self.request("release", {}, token=token)[0], 409)

    def test_unverified_submission_cannot_poison_a_pr_head(self):
        other_status, other = self.request("claim", {"handle": "Mallory", "gap": GAPS[1]["id"]})
        self.assertEqual(other_status, 201)
        self.assertEqual(self.submit(other["lease"]["token"])[0], 200)
        self.assertEqual(self.submit(self.claim())[0], 200)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)

    def test_only_matching_verdict_releases_lease_and_credits_verified_author(self):
        token = self.claim()
        self.assertEqual(self.submit(token)[0], 200)
        before = self.status()
        self.assertFalse(any("handle" in item or "pr" in item for item in before["activities"]))
        self.assertNotIn(token.encode(), self.db.read_bytes())
        self.assertNotIn(b"2001:db8", self.db.read_bytes())
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        self.record(102, GAPS[1]["id"], "ACCEPTED")
        self.assertEqual(self.status()["active"], 1)
        with patch("deploy.desk.time.time", return_value=START + 1):
            self.record(102, GAPS[0]["id"], "ACCEPTED", 2)
        outcome = self.status(START + 1)
        self.assertEqual(outcome["active"], 0)
        self.assertEqual(outcome["activities"][0]["kind"], "accepted")
        self.assertEqual(outcome["leaderboard"], [{"handle": "alice", "accepted": 1}])

    def test_refutation_uses_original_opening_and_shares_first_acceptance(self):
        original, negative = GAPS[:2]
        negative = {**negative, "statement": f'¬ ({original["statement"]})'}
        db = self.db.with_name("refutation.sqlite3")
        desk = Desk(db, [original, negative], SECRET,
                    {original["id"]: START - 360, negative["id"]: START})
        self.assertEqual(desk.points(negative["id"], START), 3)
        with desk.transaction(write=True) as conn:
            for run, gap, handle, points in (
                (1, negative["id"], "refuter", 3), (2, original["id"], "prover", 4)
            ):
                conn.execute("""INSERT INTO goldbach_leases
                    (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at,
                     absolute_expires_at, run_id, finished_at, verdict, points)
                    VALUES (?, ?, '', ?, '', 0, 0, 0, ?, ?, 'ACCEPTED', ?)""",
                    (str(run), gap, handle, run, START + run, points))
        with patch("deploy.desk.time.time", return_value=START + 100):
            rankings = desk.public_status()["rankings"]["all_time"]
        self.assertEqual([(row["handle"], row["points"]) for row in rankings], [("refuter", 3)])

    def test_points_use_publication_age_and_freeze_when_submitted(self):
        gap = GAPS[0]["id"]
        db = self.db.with_name("points.sqlite3")
        self.db = db
        self.desk = Desk(db, GAPS, SECRET, {gap: START - 359})
        self.assertEqual(self.desk.points(gap, START), 2)
        self.assertEqual(self.desk.points(gap, START + 1), 3)
        token = self.claim()
        status, submission = self.submit(token)
        self.assertEqual((status, submission["points"]), (200, 2))
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 200)
        with patch("deploy.desk.time.time", return_value=START + 720):
            self.record(102, gap, "ACCEPTED")
        self.desk = Desk(db, GAPS, SECRET, {gap: START})
        self.assertEqual(self.desk.openings[gap], START - 359)
        self.assertEqual(self.status(START + 720)["rankings"]["all_time"][0]["points"], 2)

    def test_submissions_registered_before_points_keep_their_registration_value(self):
        original, late, retired = GAPS[0]["id"], GAPS[2]["id"], "L-goldbach-retired"
        catalogue = [GAPS[0], {**GAPS[1], "statement": f'¬ ({GAPS[0]["statement"]})'}, *GAPS[2:]]
        db = self.db.with_name("legacy-points.sqlite3")
        Desk(db, catalogue, SECRET, {original: START - 720, late: START + 100})
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("ALTER TABLE goldbach_leases DROP COLUMN points")
            conn.executemany("""INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at,
                 absolute_expires_at, submitted_at, run_id, finished_at, verdict, model, harness)
                VALUES (?, ?, '', ?, '', 0, 0, 0, ?, ?, ?, 'ACCEPTED', ?, ?)""",
                [("proof", original, "alice", START + 359, 1, START + 400, "model-a", "codex"),
                 ("early", late, "alice", START + 50, 2, START + 401, "model-a", "codex"),
                 ("refutation", catalogue[1]["id"], "bob", START + 360, 3, START + 399, "model-b", "claude-code"),
                 ("retired", retired, "bob", START + 360, 4, START + 403, "model-b", "claude-code")])
            conn.execute("""INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at)
                VALUES ('claim', ?, '', 'carol', '', 0, 0, 0)""", (late,))
            conn.execute("""INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at,
                 submitted_at)
                VALUES ('undated', ?, '', 'carol', '', 0, 0, 0, 'soon')""", (late,))
        reopened = Desk(db, catalogue, SECRET)
        stored = {"proof": 6, "early": 1, "refutation": 7, "retired": 1, "claim": None, "undated": None}
        with reopened.transaction() as conn:
            self.assertEqual(dict(conn.execute("SELECT token_hash, points FROM goldbach_leases")), stored)
        with patch("deploy.desk.time.time", return_value=START + 1000):
            status = reopened.public_status()
        # Under concurrent half-credit scoring, bob wins first (7 pts) and alice submitted at START+359 <= START+399,
        # so alice earns half of the locked score: max(1, 7 // 2) = 3 (plus each player's separate 1-pt task).
        self.assertEqual([(row["handle"], row["accepted"], row["points"]) for row in status["rankings"]["all_time"]],
                         [("bob", 2, 8), ("alice", 2, 4)])
        self.assertEqual(status["agent_rankings"]["models"], [
            {"name": "model-b", "accepted": 2, "points": 8}, {"name": "model-a", "accepted": 2, "points": 4}])
        with Desk(db, catalogue, SECRET, {original: START}).transaction() as conn:
            self.assertEqual(dict(conn.execute("SELECT token_hash, points FROM goldbach_leases")), stored)

    def test_concurrent_pre_approval_half_credit_and_post_approval_exclusion(self):
        gap = GAPS[0]["id"]
        db = self.db.with_name("concurrent-credit.sqlite3")
        desk = Desk(db, GAPS, SECRET, {gap: START - 900})
        with desk.transaction(write=True) as conn:
            conn.executemany(
                """INSERT INTO goldbach_leases
                (token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at, expires_at,
                 absolute_expires_at, submitted_at, run_id, finished_at, verdict, points, model, harness)
                VALUES (?, ?, '', ?, ?, '', 0, 0, 0, ?, ?, ?, 'ACCEPTED', ?, ?, ?)""",
                [
                    # 1. alice is first approved at START+200 -> locks score at 101 (100% = 101)
                    ("alice-1", gap, "alice", 101, START + 100, 10, START + 200, 101, "model-a", "codex"),
                    # 2. alice submits a second accepted proof before START+200 -> deduplicated (no double credit)
                    ("alice-2", gap, "alice", 101, START + 120, 11, START + 260, 105, "model-a", "codex"),
                    # 3. bob submitted at START+150 <= START+200 -> earns flat half: 101 // 2 = 50
                    ("bob-1", gap, "bob", 102, START + 150, 12, START + 400, 112, "model-b", "claude-code"),
                    # 4. dave submitted at START+190 <= START+200 -> also earns flat half: 50 (not 25)
                    ("dave-1", gap, "dave", 104, START + 190, 14, START + 450, 118, "model-d", "codex"),
                    # 5. carol submitted at START+201 > START+200 (after first approval) -> excluded (0 points)
                    ("carol-1", gap, "carol", 103, START + 201, 13, START + 300, 115, "model-c", "antigravity"),
                ],
            )
        with patch("deploy.desk.time.time", return_value=START + 1000):
            status = desk.public_status()
        self.assertEqual(
            [(r["handle"], r["accepted"], r["points"]) for r in status["rankings"]["all_time"]],
            [("alice", 1, 101), ("dave", 1, 50), ("bob", 1, 50)],
        )
        self.assertEqual(status["rankings"]["proofs"], 1)
        self.assertEqual(
            [(m["name"], m["accepted"], m["points"]) for m in status["agent_rankings"]["models"]],
            [("model-a", 1, 101), ("model-b", 1, 50), ("model-d", 1, 50)],
        )
        self.assertEqual(status["agent_rankings"]["proofs"], 1)

    def test_network_limit_groups_ipv6_neighbors_without_leaking_addresses(self):
        for i in range(1, 4):
            self.assertEqual(self.request("claim", {"handle": f"Agent{i}"}, ip=f"2001:db8::{i}")[0], 201)
        self.assertEqual(self.request("claim", {"handle": "Agent4"}, ip="2001:db8::4")[0], 429)
        self.assertEqual(self.request("claim", {"handle": "Agent4"}, ip="2001:db8:0:1::4")[0], 201)

    def test_automatic_claims_spread_across_programs(self):
        programs = ["foundation", "foundation", "coverage", "coverage", "exceptions"]
        self.desk = Desk(self.db, [g | {"program": p} for g, p in zip(GAPS, programs)], SECRET)
        allocated = []
        for handle in ("ada", "bob", "carol"):
            status, assignment = self.request("claim", {"handle": handle})
            self.assertEqual(status, 201)
            allocated.append(assignment["gap"]["program"])
        self.assertEqual(allocated, ["foundation", "coverage", "exceptions"])

    def test_parallel_leases_preserve_checking_and_release_unstarted_after_acceptance(self):
        self.desk = Desk(self.db, [GAPS[0] | {"parallel": True}], SECRET)
        tokens = [self.claim(handle) for handle in ("Alice", "Bob", "Carol")]
        for i, token in enumerate(tokens):
            self.assertEqual(self.submit(token, pr=8+i)[0], 200)
        for i, handle in enumerate(("Alice", "Bob")):
            body = self.authorization(pr=8+i, handle=handle, run_id=102+i)
            self.assertEqual(self.request("authorize", body, sign=True)[0], 200)
        self.assertEqual(self.status()["assignments"], {GAPS[0]["id"]: "checking"})
        with patch("deploy.desk.time.time", return_value=START+1):
            self.record(102, GAPS[0]["id"], "ACCEPTED")
        self.assertEqual(self.request("beat", {}, token=tokens[2])[0], 410)
        self.assertEqual(self.status(START+1)["active"], 1)
        self.assertEqual(self.request("pending", {}, sign=True)[1]["pending"], [])
        self.assertEqual(self.request("claim", {"handle": "Dave", "gap": GAPS[0]["id"]})[0], 409)

    def test_statement_changed_after_claim_cannot_authorize(self):
        self.assertEqual(self.submit(self.claim())[0], 200)
        updated = [GAPS[0] | {"statement": "different statement"}, *GAPS[1:]]
        self.desk = Desk(self.db, updated, SECRET)
        self.assertEqual(self.request("authorize", self.authorization(), sign=True)[0], 409)

    def test_new_cuts_are_frozen_unless_enabled(self):
        with patch.dict(os.environ, {"GOLDBACH_CUTS_ENABLED": "0"}):
            self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut"}),
                             (409, {"error": "cuts_closed"}))
            self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut",
                                                    "token": secrets.token_urlsafe(32)}),
                             (409, {"error": "cuts_closed"}))
            with self.desk.transaction() as conn:
                detail = next(self.desk.research_gaps(conn, GAPS[0]["id"]))
            self.assertFalse(detail["takes_cuts"])
            self.assertEqual(detail["cut_reason"], "cuts_closed")
            # Proofs and refutations keep working while cuts are frozen.
            self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"]})[0], 201)
            self.assertEqual(self.request("claim", {"handle": "bob", "gap": GAPS[1]["id"], "kind": "refute"})[0], 201)

    def test_frozen_cuts_record_late_verdicts_without_publishing_children(self):
        from deploy import reductions
        with patch.dict(os.environ, {"GOLDBACH_CUTS_ENABLED": "0"}):
            lease = {"run_id": 7, "pr": 1, "head": "a" * 40, "finished_at": START,
                     "target_module": "Conjectures.Cuts.Cut1"}
            with self.desk.transaction(write=True) as conn:
                reductions.register(conn, GAPS[0], lease, ["∀ n : ℕ, n = 0", "∀ n : ℕ, n + 0 = n"],
                                    {gap["id"]: gap for gap in GAPS}, "goldbach", set(), set())
                state, reason = conn.execute("SELECT state, reason FROM reductions WHERE run=7").fetchone()
                children, = conn.execute("SELECT COUNT(*) FROM cut_tasks").fetchone()
        self.assertEqual((state, reason), ("surplus", "cuts_closed"))
        self.assertEqual(children, 0)

    def test_idempotent_claim_replays_lost_response_without_duplicate_lease(self):
        self.assertEqual(self.request("claim", {"handle": "alice", "token": "short"}),
                         (400, {"error": "invalid_claim"}))
        supplied = secrets.token_urlsafe(32)
        code1, first = self.request(
            "claim", {"handle": "Alice", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied}
        )
        self.assertEqual(code1, 201)
        self.assertEqual(first["lease"]["token"], supplied)
        self.assertTrue(first["gap"]["module"].startswith("Conjectures.Cuts.Cut"))

        # Without the client token, the account is blocked by the active unsubmitted lease.
        self.assertEqual(self.request("claim", {"handle": "Alice", "gap": GAPS[0]["id"], "kind": "cut"}),
                         (409, {"error": "handle_already_active"}))

        # Retrying with the same client token replays the exact receipt and module without adding rows.
        code2, replay = self.request(
            "claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied}
        )
        self.assertEqual(code2, 201)
        self.assertEqual(replay, first)
        with self.desk.transaction() as conn:
            count, = conn.execute("SELECT COUNT(*) FROM goldbach_leases").fetchone()
        self.assertEqual(count, 1)

        # Mismatched handle, kind, gap, or post-release reuse cannot replay the token.
        for mismatched in (
            {"handle": "bob", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied},
            {"handle": "alice", "gap": GAPS[0]["id"], "kind": "prove", "token": supplied},
            {"handle": "alice", "gap": GAPS[1]["id"], "kind": "cut", "token": supplied},
        ):
            self.assertEqual(self.request("claim", mismatched), (409, {"error": "lease_token_reused"}))
        self.assertEqual(self.request("release", {"reason": "other"}, token=supplied)[0], 200)
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "kind": "cut", "token": supplied}),
            (409, {"error": "lease_token_reused"}),
        )

        # If a task's statement changes or it gets solved while the response was lost, replay releases and returns 409.
        token2 = secrets.token_urlsafe(32)
        self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "token": token2})[0], 201)
        self.desk = Desk(self.db, [GAPS[0] | {"statement": "updated statement"}, *GAPS[1:]], SECRET)
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": GAPS[0]["id"], "token": token2}),
            (409, {"error": "no_available_gap"}),
        )
        # Alice is immediately free to claim another task without being stuck in handle_already_active.
        self.assertEqual(self.request("claim", {"handle": "alice", "gap": GAPS[1]["id"]})[0], 201)

    def test_recover_challenge_withholds_lease_targets_before_ownership(self):
        # recover-challenge answers an unauthenticated caller without querying leases, so it must
        # disclose neither lease targets nor lease existence/counts for any handle or gap filter (#136).
        expected_keys = {"handle", "expires_at", "challenge", "filename", "proof_text"}

        # Idle/nonexistent handle, active single-lease handle, gap/kind probes, and multi-lease fleet
        # handles all receive the exact same HTTP 200 challenge shape with fresh nonces.
        code_idle, idle = self.request("recover-challenge", {"handle": "no-such-user"})
        self.assertEqual(code_idle, 200)
        self.assertEqual(set(idle), expected_keys)

        self.claim("witness")
        code_one, one = self.request("recover-challenge", {"handle": "witness"})
        code_one_dup, one_dup = self.request("recover-challenge", {"handle": "witness"})
        self.assertEqual((code_one, code_one_dup), (200, 200))
        self.assertEqual(set(one), expected_keys)
        self.assertNotEqual(one["challenge"], one_dup["challenge"])

        # Gap/kind filters must not act as an unauthenticated existence oracle.
        code_hit, hit = self.request("recover-challenge", {"handle": "witness", "gap": GAPS[0]["id"], "kind": "prove"})
        code_miss, miss = self.request("recover-challenge", {"handle": "witness", "gap": GAPS[1]["id"], "kind": "cut"})
        self.assertEqual((code_hit, code_miss), (200, 200))
        self.assertEqual(set(hit), expected_keys)
        self.assertEqual(set(miss), expected_keys)

        # Scope tampering and non-canonical base64url trailing bits are rejected before Gist fetch.
        gist_id = "e" * 32
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "witness",
                        "gap": GAPS[1]["id"],
                        "challenge": hit["challenge"],
                        "gist": gist_id,
                        "expires_at": hit["expires_at"],
                    },
                ),
                (401, {"error": "invalid_challenge"}),
            )
            # Flip the unused least-significant bit of the 43rd base64url character.
            alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            tweaked = one["challenge"][:-1] + alphabet[alphabet.index(one["challenge"][-1]) ^ 1]
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "witness",
                        "challenge": tweaked,
                        "gist": gist_id,
                        "expires_at": one["expires_at"],
                    },
                ),
                (401, {"error": "invalid_challenge"}),
            )
            opener.assert_not_called()

        # Multi-lease fleet handle: recover-challenge reveals nothing; only after Gist ownership
        # proof does recover() return 409 multiple_unsubmitted_leases with the owner's lease list.
        fpass = fleet_pass(SECRET, "witness-fleet", START + 3600)
        with patch("deploy.desk.time.time", return_value=START):
            for idx in (0, 1):
                status, _ = self.desk.dispatch(
                    BASE + "claim", {"handle": "witness-fleet", "gap": GAPS[idx]["id"]},
                    {"X-Goldbach-Fleet": fpass}, "198.51.100.9", b"{}",
                )
                self.assertEqual(status, 201)
        code_multi, multi = self.request("recover-challenge", {"handle": "witness-fleet"})
        self.assertEqual(code_multi, 200)
        self.assertEqual(set(multi), expected_keys)

        fleet_gist = {
            "id": gist_id,
            "owner": {"id": 88, "type": "User", "login": "witness-fleet"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": multi["proof_text"]}},
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(fleet_gist).encode())
            status, refusal = self.request(
                "recover",
                {
                    "handle": "witness-fleet",
                    "challenge": multi["challenge"],
                    "gist": gist_id,
                    "expires_at": multi["expires_at"],
                },
            )
        self.assertEqual((status, refusal["error"]), (409, "multiple_unsubmitted_leases"))
        self.assertEqual(refusal["lease_count"], 2)
        self.assertEqual({item["gap"] for item in refusal["leases"]}, {GAPS[0]["id"], GAPS[1]["id"]})

        # Replaying the consumed challenge is blocked without calling GitHub again.
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "witness-fleet",
                        "challenge": multi["challenge"],
                        "gist": gist_id,
                        "expires_at": multi["expires_at"],
                    },
                ),
                (409, {"error": "challenge_already_used"}),
            )
            opener.assert_not_called()

        # A challenge issued before a lease is claimed cannot release that later lease.
        code_early, early = self.request("recover-challenge", {"handle": "late-claimer"}, now=START)
        self.assertEqual(code_early, 200)
        with patch("deploy.desk.time.time", return_value=START + 10):
            self.assertEqual(
                self.request("claim", {"handle": "late-claimer", "gap": GAPS[2]["id"]}, now=START + 10)[0],
                201,
            )
        early_gist = {
            "id": gist_id,
            "owner": {"id": 89, "type": "User", "login": "late-claimer"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": early["proof_text"]}},
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(early_gist).encode())
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "late-claimer",
                        "challenge": early["challenge"],
                        "gist": gist_id,
                        "expires_at": early["expires_at"],
                    },
                    now=START + 10,
                ),
                (404, {"error": "no_unsubmitted_lease"}),
            )

    def test_gist_recovery_releases_only_unsubmitted_leases_and_prevents_replay(self):
        # An orphaned unsubmitted lease (lost response / wiped checkout) blocks normal claiming.
        self.claim("skayla2007")
        self.assertEqual(self.request("claim", {"handle": "skayla2007"}),
                         (409, {"error": "handle_already_active"}))

        code, challenge = self.request("recover-challenge", {"handle": "skayla2007"})
        self.assertEqual(code, 200)
        self.assertEqual(set(challenge), {"handle", "expires_at", "challenge", "filename", "proof_text"})
        gist_id = "f" * 32
        gist_doc = {
            "id": gist_id,
            "owner": {"id": 4587, "type": "User", "login": "Skayla2007"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": challenge["proof_text"]}},
        }

        # Missing challenge, expired window, and cross-purpose Zhihu proof are rejected.
        self.assertEqual(
            self.request(
                "recover",
                {"handle": "skayla2007", "gist": gist_id, "expires_at": challenge["expires_at"]},
            ),
            (400, {"error": "invalid_challenge"}),
        )
        self.assertEqual(
            self.request(
                "recover",
                {
                    "handle": "skayla2007",
                    "challenge": challenge["challenge"],
                    "gist": gist_id,
                    "expires_at": challenge["expires_at"],
                },
                now=challenge["expires_at"],
            ),
            (410, {"error": "challenge_expired"}),
        )
        zhihu_doc = {
            **gist_doc,
            "files": {
                github_identity.PROOF_FILENAME: {
                    "truncated": False,
                    "content": github_identity.proof_text(challenge["challenge"], "skayla2007", purpose="zhihu_link"),
                }
            },
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(zhihu_doc).encode())
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": challenge["challenge"],
                        "gist": gist_id,
                        "expires_at": challenge["expires_at"],
                    },
                ),
                (422, {"error": "github_proof_mismatch"}),
            )

        # An attacker IP exhausting its own failed-proof bucket cannot grief skayla2007's IP from recovering.
        for _ in range(RECOVER_FAILURE_IP_LIMIT):
            with patch.object(github_identity.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(b"{}")
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": challenge["challenge"],
                        "gist": gist_id,
                        "expires_at": challenge["expires_at"],
                    },
                    ip="198.51.100.77",
                )
        self.assertEqual(
            self.request(
                "recover",
                {
                    "handle": "skayla2007",
                    "challenge": challenge["challenge"],
                    "gist": gist_id,
                    "expires_at": challenge["expires_at"],
                },
                ip="198.51.100.77",
            ),
            (429, {"error": "recover_rate_limit"}),
        )

        # End-to-end CLI recover_lease creates a temporary secret gist, releases the orphan, and deletes the gist.
        gh_calls = []
        captured_gist = {}

        def capture_gh(args, **kwargs):
            gh_calls.append(("check_output", tuple(args)))
            if "gists" in args:
                captured_gist["body"] = kwargs["input"].decode("utf-8")
                return json.dumps({"id": gist_id}).encode()
            raise cli.subprocess.CalledProcessError(128, args)

        def fake_run(args, **kwargs):
            gh_calls.append(("run", tuple(args)))
            return None

        used_challenge = {}

        def fake_desk(action, data, token=None, *, problem="goldbach"):
            status, body = self.request(action, data, token=token)
            if status >= 400:
                raise cli.DeskRefusal(action, status, body["error"], details=body)
            if action == "recover-challenge":
                used_challenge.clear()
                used_challenge.update(body)
            return body

        with patch.object(cli, "authenticated_login", return_value="skayla2007"), patch.object(
            cli, "desk", side_effect=fake_desk
        ), patch.object(cli.subprocess, "check_output", side_effect=capture_gh), patch.object(
            cli.subprocess, "run", side_effect=fake_run
        ), patch.object(github_identity.urllib.request, "build_opener") as opener, redirect_stdout(io.StringIO()):
            opener.return_value.open.side_effect = lambda req, timeout=6: io.BytesIO(
                json.dumps({
                    **gist_doc,
                    "files": {
                        github_identity.PROOF_FILENAME: {
                            "truncated": False,
                            "content": json.loads(captured_gist["body"])["files"][
                                github_identity.PROOF_FILENAME
                            ]["content"],
                        }
                    },
                }).encode()
            )
            cli.recover_lease("other")

        self.assertIn(("run", ("gh", "api", "--method", "DELETE", f"gists/{gist_id}")), gh_calls)

        # Account can immediately claim a new task; replaying the consumed gist/challenge cannot release it!
        new_token = self.claim("skayla2007")
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": used_challenge["challenge"],
                        "gist": gist_id,
                        "expires_at": used_challenge["expires_at"],
                    },
                ),
                (409, {"error": "challenge_already_used"}),
            )
            opener.assert_not_called()

        # Submitted PR leases are never treated as orphaned unsubmitted leases (checked after Gist proof).
        self.assertEqual(self.submit(new_token)[0], 200)
        sub_code, sub_ch = self.request("recover-challenge", {"handle": "skayla2007"})
        self.assertEqual(sub_code, 200)
        sub_doc = {
            **gist_doc,
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": sub_ch["proof_text"]}},
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(sub_doc).encode())
            self.assertEqual(
                self.request(
                    "recover",
                    {
                        "handle": "skayla2007",
                        "challenge": sub_ch["challenge"],
                        "gist": gist_id,
                        "expires_at": sub_ch["expires_at"],
                    },
                ),
                (404, {"error": "no_unsubmitted_lease"}),
            )

        # Fleet accounts with multiple unsubmitted leases must disambiguate with gap or all=True after Gist proof.
        fpass = fleet_pass(SECRET, "fleet-user", START + 3600)
        with patch("deploy.desk.time.time", return_value=START):
            for idx in (0, 1):
                code, _ = self.desk.dispatch(
                    BASE + "claim", {"handle": "fleet-user", "gap": GAPS[idx]["id"]},
                    {"X-Goldbach-Fleet": fpass}, "198.51.100.9", b"{}",
                )
                self.assertEqual(code, 201)
        multi_code, multi_ch = self.request("recover-challenge", {"handle": "fleet-user"})
        self.assertEqual(multi_code, 200)
        multi_doc = {
            "id": gist_id,
            "owner": {"id": 99, "type": "User", "login": "fleet-user"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": multi_ch["proof_text"]}},
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(multi_doc).encode())
            m_code, m_body = self.request(
                "recover",
                {
                    "handle": "fleet-user",
                    "challenge": multi_ch["challenge"],
                    "gist": gist_id,
                    "expires_at": multi_ch["expires_at"],
                },
            )
        self.assertEqual((m_code, m_body["error"], m_body["lease_count"]), (409, "multiple_unsubmitted_leases", 2))
        self.assertEqual({item["gap"] for item in m_body["leases"]}, {GAPS[0]["id"], GAPS[1]["id"]})

        # CLI surfaces the post-auth lease list on 409 and still deletes the temporary secret gist.
        gh_calls.clear()
        with patch.object(cli, "authenticated_login", return_value="fleet-user"), patch.object(
            cli, "desk", side_effect=fake_desk
        ), patch.object(cli.subprocess, "check_output", side_effect=capture_gh), patch.object(
            cli.subprocess, "run", side_effect=fake_run
        ), patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = lambda req, timeout=6: io.BytesIO(
                json.dumps({
                    "id": gist_id,
                    "owner": {"id": 99, "type": "User", "login": "fleet-user"},
                    "files": {
                        github_identity.PROOF_FILENAME: {
                            "truncated": False,
                            "content": json.loads(captured_gist["body"])["files"][
                                github_identity.PROOF_FILENAME
                            ]["content"],
                        }
                    },
                }).encode()
            )
            with self.assertRaises(SystemExit) as cm:
                cli.recover_lease("other")
        self.assertIn(GAPS[0]["id"], str(cm.exception))
        self.assertIn(GAPS[1]["id"], str(cm.exception))
        self.assertIn(("run", ("gh", "api", "--method", "DELETE", f"gists/{gist_id}")), gh_calls)

        code, scoped = self.request("recover-challenge", {"handle": "fleet-user", "gap": GAPS[0]["id"]})
        self.assertEqual(code, 200)
        scoped_doc = {
            "id": gist_id,
            "owner": {"id": 99, "type": "User", "login": "fleet-user"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": scoped["proof_text"]}},
        }
        with patch.object(github_identity.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(scoped_doc).encode())
            res_code, res_body = self.request(
                "recover",
                {
                    "handle": "fleet-user",
                    "gap": GAPS[0]["id"],
                    "challenge": scoped["challenge"],
                    "gist": gist_id,
                    "expires_at": scoped["expires_at"],
                },
            )
        self.assertEqual((res_code, res_body["gaps"]), (200, [GAPS[0]["id"]]))

        # Valid recoveries do NOT increment failure quota, so shared university NAT users never block one another;
        # only failed Gist proofs (422) count toward RECOVER_FAILURE_IP_LIMIT, and X-Goldbach-Fleet isolates fleets behind NAT.
        nat_ip = "203.0.113.88"
        for _ in range(RECOVER_FAILURE_IP_LIMIT):
            with patch.object(github_identity.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(b"{}")
                c2 = self.request("recover-challenge", {"handle": "fleet-user"}, ip=nat_ip)[1]
                self.request(
                    "recover",
                    {
                        "handle": "fleet-user",
                        "challenge": c2["challenge"],
                        "gist": gist_id,
                        "expires_at": c2["expires_at"],
                    },
                    ip=nat_ip,
                )
        c3 = self.request("recover-challenge", {"handle": "fleet-user"}, ip=nat_ip)[1]
        self.assertEqual(
            self.request(
                "recover",
                {
                    "handle": "fleet-user",
                    "challenge": c3["challenge"],
                    "gist": gist_id,
                    "expires_at": c3["expires_at"],
                },
                ip=nat_ip,
            ),
            (429, {"error": "recover_rate_limit"}),
        )
        # Even behind that exhausted NAT IP, a registered fleet pass gets its own bucket and succeeds.
        fleet_doc = {
            "id": gist_id,
            "owner": {"id": 99, "type": "User", "login": "fleet-user"},
            "files": {github_identity.PROOF_FILENAME: {"truncated": False, "content": c3["proof_text"]}},
        }
        with patch("deploy.desk.time.time", return_value=START), patch.object(
            github_identity.urllib.request, "build_opener"
        ) as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(fleet_doc).encode())
            code_f, body_f = self.desk.dispatch(
                BASE + "recover",
                {
                    "handle": "fleet-user",
                    "challenge": c3["challenge"],
                    "gist": gist_id,
                    "expires_at": c3["expires_at"],
                },
                {"X-Goldbach-Fleet": fpass},
                nat_ip,
                b"{}",
            )
        self.assertEqual((code_f, body_f["count"]), (200, 1))

    def test_authorize_dry_run_checks_eligibility_without_locking_lease(self):
        token = self.claim(handle="Alice")
        self.assertEqual(self.submit(token)[0], 200)
        dry_body = {
            "pr": 8,
            "head": "a" * 40,
            "handle": "Alice",
            "gap": GAPS[0]["id"],
            "run_id": 102,
            "dry_run": True,
        }
        self.assertEqual(self.request("authorize", dry_body, sign=True), (200, {"authorized": True}))
        # Lease remains unlocked (run_id IS NULL), so release or real authorize with another run_id succeeds.
        self.assertEqual(
            self.request("authorize", self.authorization(run_id=103), sign=True),
            (200, {"authorized": True}),
        )
        # Subsequent dry_run for a different run_id now sees head_already_authorized / submission_unavailable.
        self.assertEqual(self.request("authorize", dry_body | {"run_id": 104}, sign=True)[0], 409)
        self.record(103, GAPS[0]["id"], "ACCEPTED")
        # Another contributor on a parallel or pre-existing lease sees gap_already_proved on dry_run.
        self.assertEqual(
            self.request("authorize", dry_body | {"handle": "Bob", "pr": 9}, sign=True),
            (409, {"error": "no_matching_submission"}),
        )

    def test_claim_summary_anonymizes_claimers_and_tracks_history_and_settled_points(self):
        gap = GAPS[0]["id"]
        self.desk = Desk(
            self.db,
            [{**g, "parallel": True, "plain_statement": {"zh": "测试", "en": "Test"}} for g in GAPS],
            SECRET,
            openings={gap: START},
        )
        agent = {"model": "test-model", "harness": "codex"}

        # 1. Alice claims and voluntarily releases.
        t_alice_1 = self.claim(handle="Alice", now=START + 10)
        self.assertEqual(self.request("release", {}, token=t_alice_1, now=START + 20)[0], 200)

        # 2. Bob submits and gets REJECTED.
        t_bob = self.claim(handle="Bob", now=START + 30, ip="198.51.100.2")
        self.assertEqual(
            self.request("submit", {"pr": 11, "head": "b" * 40, "agent": agent},
                         token=t_bob, now=START + 40, ip="198.51.100.2")[0],
            200,
        )
        self.assertEqual(
            self.request("authorize", self.authorization(pr=11, head="b" * 40, handle="Bob", run_id=201),
                         sign=True, now=START + 50)[0],
            200,
        )
        self.record(201, gap, "REJECTED")

        # 3. Carol submits, gets authorized, and her check expires without verdict.
        t_carol = self.claim(handle="Carol", now=START + 60, ip="198.51.100.3")
        self.assertEqual(
            self.request("submit", {"pr": 12, "head": "c" * 40, "agent": agent},
                         token=t_carol, now=START + 70, ip="198.51.100.3")[0],
            200,
        )
        self.assertEqual(
            self.request("authorize", self.authorization(pr=12, head="c" * 40, handle="Carol", run_id=202),
                         sign=True, now=START + 80)[0],
            200,
        )

        # 4. Later (after Carol's check expires), Alice re-claims (same user!) and submits; Dave claims and is working.
        later = START + CHECK_SECONDS + 200
        t_alice_2 = self.claim(handle="alice", now=later, ip="198.51.100.4")
        self.assertEqual(
            self.request("submit", {"pr": 13, "head": "d" * 40, "agent": agent},
                         token=t_alice_2, now=later + 360, ip="198.51.100.4")[0],
            200,
        )
        self.claim(handle="Dave", now=later + 370, ip="198.51.100.5")

        with self.desk.transaction() as conn:
            summary = self.desk.claim_summary_for(conn, gap, later + 400)

        self.assertEqual(summary["active_claimers"], 2)
        self.assertEqual(summary["active_claims"], 1)
        self.assertEqual(summary["pending_verifications"], 1)
        self.assertIsNone(summary["settled_points"])
        self.assertEqual(summary["claim_history"], {
            "total_claims": 5,
            "unique_claimers": 4,
            "accepted": 0,
            "rejected": 1,
            "released": 1,
            "expired": 1,
            "interrupted": 0,
        })
        serialized = json.dumps(summary)
        for handle in ("Alice", "alice", "Bob", "Carol", "Dave"):
            self.assertNotIn(handle, serialized)

        # 5. Alice's second submission is authorized and ACCEPTED -> settled_points is locked and Dave is superseded.
        self.assertEqual(
            self.request("authorize", self.authorization(pr=13, head="d" * 40, handle="alice", run_id=203),
                         sign=True, now=later + 410)[0],
            200,
        )
        with patch("deploy.desk.time.time", return_value=later + 420):
            self.record(203, gap, "ACCEPTED")
        with self.desk.transaction() as conn:
            settled = self.desk.claim_summary_for(conn, gap, later + 430)
        self.assertEqual(settled["active_claimers"], 0)
        self.assertEqual(settled["active_claims"], 0)
        self.assertEqual(settled["pending_verifications"], 0)
        self.assertEqual(settled["settled_points"], self.desk.points(gap, later + 360))
        self.assertEqual(settled["claim_history"], {
            "total_claims": 5,
            "unique_claimers": 4,
            "accepted": 1,
            "rejected": 1,
            "released": 2,
            "expired": 1,
            "interrupted": 0,
        })

    def test_supersede_endpoint_scopes_target_identity_and_protects_started_or_shared_leases(self):
        gap = GAPS[0]["id"]
        stmt_hash = reductions.digest(GAPS[0]["statement"])
        cut_id = "L-goldbach-cut-a1b2c3d4e5f60718293a4b5c"
        cut_stmt = "∀ n : ℕ, n = n"
        cut_hash = reductions.digest(cut_stmt)
        cut_mod = "Conjectures.Cuts.Taska1b2c3d4e5f60718293a4b5c"
        head_old = "a" * 40
        head_new = "b" * 40
        head_started = "c" * 40
        head_shared = "d" * 40
        tok_prove = "p" * 43
        tok_refute = "r" * 43
        tok_started = "s" * 43
        tok_shared = "w" * 43
        tok_cut = "k" * 43

        with self.desk.transaction(write=True) as conn:
            conn.execute(
                "INSERT INTO cut_tasks VALUES (?, ?)",
                (cut_id, json.dumps({"id": cut_id, "statement": cut_stmt, "module": cut_mod})),
            )
            for tok, g_id, s_hash, kind, mod, head, run_id, pool_id in (
                (tok_prove, gap, stmt_hash, "prove", "Conjectures.Goldbach.Demo", head_old, None, None),
                (tok_refute, gap, stmt_hash, "refute", "Conjectures.Goldbach.RefuteDemo", head_old, None, None),
                (tok_started, gap, stmt_hash, "prove", None, head_started, 901, None),
                (tok_shared, gap, stmt_hash, "prove", "Conjectures.Goldbach.Demo", head_shared, None, 1),
                (tok_cut, cut_id, cut_hash, "prove", None, "e" * 40, None, None),
            ):
                conn.execute(
                    """INSERT INTO goldbach_leases
                       (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at,
                        absolute_expires_at, pr, head, submitted_at, run_id, kind, target_module, reward_pool_id)
                       VALUES (?, ?, ?, 'alice', 'ip', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                    (
                        self.desk.token_hash(tok),
                        g_id,
                        s_hash,
                        START,
                        START + 3600,
                        START + 7200,
                        head,
                        START + 10,
                        run_id,
                        kind,
                        mod,
                        pool_id,
                    ),
                )

        valid_body = {
            "pr": 0,
            "gap": gap,
            "head": head_old,
            "handle": "Alice",
            "superseded_head": head_new,
            "kind": "prove",
            "module": "Conjectures.Goldbach.Demo",
            "statement_sha256": stmt_hash,
        }
        self.assertEqual(self.request("supersede", valid_body, sign=False), (401, {"error": "invalid_signature"}))

        for bad in (
            {**valid_body, "pr": 12},
            {**valid_body, "pr": -1},
            {**valid_body, "pr": False},
            {**valid_body, "pr": 0.0},
            {**valid_body, "superseded_head": head_old},
            {**valid_body, "kind": "unknown"},
            {**valid_body, "module": "   "},
            {**valid_body, "statement_sha256": "not-a-sha"},
        ):
            self.assertEqual(self.request("supersede", bad, sign=True)[0], 400)

        code, res = self.request("supersede", valid_body, sign=True, now=START + 50)
        self.assertEqual((code, res), (200, {"stored": True, "released": 1, "protected": False}))

        _, prove_status = self.desk.lease_status(f"Bearer {tok_prove}", START + 60)
        self.assertEqual(prove_status["state"], "released")
        self.assertEqual(prove_status["release_reason"], "superseded")
        self.assertEqual(prove_status["superseded_by"], "alice")
        self.assertEqual(prove_status["superseded_head"], head_new)
        self.assertIn(head_new[:12], prove_status["diagnostic"])

        # Sibling refute lease on the same gap/head is untouched.
        self.assertEqual(self.desk.lease_status(f"Bearer {tok_refute}", START + 60)[1]["state"], "submitted")

        # Started (run_id set) and shared-reward (reward_pool_id set) leases report protected=True and released=0.
        self.desk.gaps[gap]["module"] = "Conjectures.Goldbach.Demo"
        self.assertEqual(
            self.request("supersede", {**valid_body, "head": head_started}, sign=True, now=START + 70),
            (200, {"stored": True, "released": 0, "protected": True}),
        )
        self.assertEqual(
            self.request("supersede", {**valid_body, "head": head_shared}, sign=True, now=START + 70),
            (200, {"stored": True, "released": 0, "protected": True}),
        )

        # Dynamic cut task resolves its default module via reductions.catalogue when target_module is NULL.
        self.assertEqual(
            self.request(
                "supersede",
                {
                    "pr": 0,
                    "gap": cut_id,
                    "head": "e" * 40,
                    "handle": "alice",
                    "superseded_head": head_new,
                    "kind": "prove",
                    "module": cut_mod,
                    "statement_sha256": cut_hash,
                },
                sign=True,
                now=START + 80,
            ),
            (200, {"stored": True, "released": 1, "protected": False}),
        )

    def test_beat_empty_pending_and_hot_reload_init_do_not_take_write_lock(self):
        token = self.claim()
        # Hold an external SQLite write lock to prove beat, empty pending(), and hot-reload Desk() stay read-only.
        with closing(sqlite3.connect(self.db, timeout=1)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                beat_code, beat_body = self.request("beat", {}, token=token, now=START + 10)
                self.assertEqual(beat_code, 200, beat_body)
                pend_code, pend_body = self.desk.pending(START + 10)
                self.assertEqual(pend_code, 200)
                self.assertEqual(pend_body, {"pending": []})
                reloaded = Desk(self.db, GAPS, SECRET)
                self.assertIn(GAPS[0]["id"], reloaded.openings)
            finally:
                writer.rollback()

    def test_concurrent_desk_writes_and_beats_have_no_lock_errors(self):
        import concurrent.futures
        tokens = [
            self.claim(handle=f"agent{i}", ip=f"2001:db8:{i}::1")
            for i in range(6)
        ]
        errors = []

        def worker(idx):
            try:
                tok = tokens[idx % len(tokens)]
                inst = f"{(idx % len(tokens)) + 1:032x}"
                for step in range(8):
                    if idx % 2 == 0:
                        st, body = self.request("beat", {}, token=tok, now=START + step)
                        assert st == 200, (st, body)
                    else:
                        st, body = self.request(
                            "workbench-poll",
                            {"instance_id": inst},
                            token=tok,
                            now=START + step,
                        )
                        assert st == 200, (st, body)
            except Exception as exc:
                errors.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(worker, range(12)))
        self.assertEqual(errors, [])

    def test_all_desks_block_challenge_only_in_shortlists_but_allow_explicit_claim(self):
        gaps = [
            {"id": "L-joshi-abc-open", "statement": "True 1", "role": "lemma"},
            {"id": "L-joshi-abc-hard", "statement": "True 2", "role": "target", "challenge_only": True},
        ]
        self.desk = Desk(self.db, gaps, SECRET, slug="joshi-abc")
        self.assertEqual(
            self.request("claim", {"handle": "alice", "candidates": ["L-joshi-abc-hard"]}),
            (409, {"error": "no_available_gap", "reasons": {"L-joshi-abc-hard": "explicit_claim_only"}}),
        )
        code, explicit = self.request("claim", {"handle": "alice", "gap": "L-joshi-abc-hard"})
        self.assertEqual(code, 201, explicit)
        self.assertEqual(explicit["gap"]["id"], "L-joshi-abc-hard")

    def test_dag_readiness_dispatch_and_pr23_closed_cut_does_not_lock_parent(self):
        stalled_cut = next(iter(reductions.STALLED_CUT_CLAIMS_CLOSED))
        gaps = [
            {"id": "L-goldbach-leaf", "statement": "True 1", "role": "lemma"},
            {"id": "L-goldbach-mid", "statement": "True 2", "role": "lemma", "depends_on": ["L-goldbach-leaf"]},
            {
                "id": "L-goldbach-parent-sr",
                "statement": "True 3",
                "role": "target",
                "static_reductions": [{"inputs": ["L-goldbach-leaf"], "bridge": "L-goldbach-bridge"}],
            },
            {"id": "L-goldbach-bridge", "statement": "True 4", "role": "conditional"},
            {"id": "L-goldbach-stalled-parent", "statement": "True 5", "role": "target"},
        ]
        self.desk = Desk(self.db, gaps, SECRET)
        # Attach a live cut to L-goldbach-stalled-parent whose child is a PR #23 closed stalled cut.
        cut_desc = json.dumps({
            "id": stalled_cut,
            "statement": "True 99",
            "module": "Conjectures.Cuts.Task" + stalled_cut.removeprefix("L-goldbach-cut-"),
            "file": "lean/Conjectures/Cuts/Task" + stalled_cut.removeprefix("L-goldbach-cut-") + ".lean",
            "imports": [],
        })
        with self.desk.transaction(write=True) as conn:
            conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (stalled_cut, cut_desc))
            conn.execute(
                "INSERT INTO reductions VALUES (77, 'L-goldbach-stalled-parent', 'Conjectures.Cuts.Cut77', 'live', NULL)"
            )
            conn.execute("INSERT INTO cut_premises VALUES (77, 1, ?)", (stalled_cut,))
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (stalled_cut, START))
            by_id = {g["id"]: g for g in self.desk.research_gaps(conn)}

        self.assertEqual(by_id["L-goldbach-leaf"]["readiness"], "ready")
        self.assertEqual(by_id["L-goldbach-mid"]["readiness"], "deps_incomplete")
        self.assertEqual(by_id["L-goldbach-mid"]["unproved_deps"], ["L-goldbach-leaf"])
        self.assertEqual(by_id["L-goldbach-parent-sr"]["readiness"], "awaiting_premises")
        self.assertEqual(by_id["L-goldbach-bridge"]["reduction_progress"], "0/2")
        # PR #23 closed cut child must NOT pin its parent into awaiting_premises or get near_assembly_score.
        self.assertEqual(by_id["L-goldbach-stalled-parent"]["readiness"], "ready")
        self.assertTrue(by_id[stalled_cut]["claims_closed"])
        self.assertIsNone(by_id[stalled_cut].get("claims_closed_reason"))
        self.assertEqual(by_id[stalled_cut]["near_assembly_score"], 0)

        # Auto-claim selects a ready premise before deps_incomplete and skips awaiting_premises parent.
        code, rec = self.request("claim", {"handle": "alice"})
        self.assertEqual(code, 201)
        self.assertIn(rec["gap"]["id"], {"L-goldbach-leaf", "L-goldbach-bridge"})

    def test_superseded_static_retirement_guardrails_and_reward_pool_protection(self):
        gaps = [
            {"id": "L-goldbach-aux", "statement": "True 1", "role": "lemma"},
            {"id": "L-goldbach-target", "statement": "True 2", "role": "target", "depends_on": ["L-goldbach-aux"]},
            # Conditional/bridge pass-through guardrail (joshi-abc pattern):
            {"id": "L-goldbach-hyp", "statement": "True 3", "role": "lemma"},
            {"id": "L-goldbach-cond", "statement": "True 4", "role": "conditional", "depends_on": ["L-goldbach-hyp"]},
            {
                "id": "L-goldbach-uncond",
                "statement": "True 5",
                "role": "target",
                "static_reductions": [{"inputs": ["L-goldbach-hyp"], "bridge": "L-goldbach-cond"}],
            },
            # Target depending on another target must never be auto-retired.
            {"id": "L-goldbach-subtarget", "statement": "True 6", "role": "target"},
            {"id": "L-goldbach-toptarget", "statement": "True 7", "role": "endpoint", "depends_on": ["L-goldbach-subtarget"]},
        ]
        self.desk = Desk(self.db, gaps, SECRET)
        # Alice holds an unsubmitted lease on L-goldbach-aux (non-pool) AND Bob holds a reward-pool lease on L-goldbach-aux.
        with self.desk.transaction(write=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB)")
            conn.execute(
                """INSERT INTO goldbach_leases
                   (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at, kind, reward_pool_id)
                   VALUES ('t1', 'L-goldbach-aux', 'h1', 'alice', 'ip1', ?, ?, ?, 'prove', NULL)""",
                (START, START + 3600, START + 3600),
            )
            conn.execute(
                """INSERT INTO reward_pools (target, version, opener, points, opened_at, closes_at)
                   VALUES ('L-goldbach-aux', 'v1', 'r1', 10, ?, ?)""",
                (START, START + 3600),
            )
            pool_id = conn.execute("SELECT id FROM reward_pools WHERE target='L-goldbach-aux'").fetchone()[0]
            conn.execute(
                """INSERT INTO goldbach_leases
                   (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at, kind, reward_pool_id)
                   VALUES ('t2', 'L-goldbach-aux', 'h1', 'bob', 'ip2', ?, ?, ?, 'prove', ?)""",
                (START, START + 3600, START + 3600, pool_id),
            )
            # Mark L-goldbach-cond, L-goldbach-target, and L-goldbach-toptarget as accepted proofs.
            for rid, gid in ((101, "L-goldbach-cond"), (102, "L-goldbach-target"), (103, "L-goldbach-toptarget")):
                conn.execute(
                    "INSERT INTO verdicts VALUES (?, 1, ?)",
                    (rid, json.dumps({"lemma_id": gid, "verdict": "ACCEPTED", "kind": "prove"}).encode()),
                )
            self.desk.settle(conn, "L-goldbach-target", "prove", START + 10)
            by_id = {g["id"]: g for g in self.desk.research_gaps(conn)}
            leases = {
                r["token_hash"]: (r["released_at"], r["release_reason"])
                for r in conn.execute("SELECT token_hash, released_at, release_reason FROM goldbach_leases")
            }

        # L-goldbach-aux is retired; non-pool lease released as superseded, pool lease preserved!
        self.assertTrue(by_id["L-goldbach-aux"]["claims_closed"])
        self.assertEqual(by_id["L-goldbach-aux"]["claims_closed_reason"], "superseded_by_parent")
        self.assertEqual(leases["t1"], (START + 10, "superseded"))
        self.assertEqual(leases["t2"], (None, None))
        # Claiming retired lemma returns 409 superseded_by_parent.
        self.assertEqual(
            self.request("claim", {"handle": "charlie", "gap": "L-goldbach-aux"}),
            (409, {"error": "superseded_by_parent"}),
        )
        # Conditional/bridge pass-through: L-goldbach-cond is proved, but L-goldbach-uncond is open -> L-goldbach-hyp NOT retired!
        self.assertFalse(by_id["L-goldbach-hyp"].get("claims_closed", False))
        # Standalone target is NEVER auto-retired even though endpoint is proved!
        self.assertFalse(by_id["L-goldbach-subtarget"].get("claims_closed", False))

    def test_deleted_task_edge_cases_dangling_deps_orphan_cuts_and_inflight_verdict(self):
        gaps = [
            {"id": "L-goldbach-consumer", "statement": "True 1", "role": "lemma", "depends_on": ["L-goldbach-removed"]},
            {"id": "L-goldbach-surviving", "statement": "True 2", "role": "target", "reductions": True},
        ]
        self.desk = Desk(self.db, gaps, SECRET)
        orphan_c1 = "L-goldbach-cut-" + "1" * 24
        orphan_gc = "L-goldbach-cut-" + "2" * 24
        shared_c = "L-goldbach-cut-" + "3" * 24
        with self.desk.transaction(write=True) as conn:
            for cid, stmt in ((orphan_c1, "Orphan C1"), (orphan_gc, "Orphan GC"), (shared_c, "Shared C")):
                desc = json.dumps({
                    "id": cid, "statement": stmt,
                    "module": "Conjectures.Cuts.Task" + cid.removeprefix("L-goldbach-cut-"),
                    "file": "lean/Conjectures/Cuts/Task" + cid.removeprefix("L-goldbach-cut-") + ".lean",
                    "imports": [], "reductions": True,
                })
                conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (cid, desc))
                conn.execute("INSERT INTO goldbach_task_openings VALUES (?, ?)", (cid, START))
            # Live cuts from a deleted static parent (depth 1 + depth 2), plus shared_c also linked from surviving parent.
            conn.execute("INSERT INTO reductions VALUES (501, 'L-goldbach-removed', 'Conjectures.Cuts.Cut501', 'live', NULL)")
            conn.execute("INSERT INTO cut_premises VALUES (501, 0, ?)", (orphan_c1,))
            conn.execute("INSERT INTO cut_premises VALUES (501, 1, ?)", (shared_c,))
            conn.execute("INSERT INTO reductions VALUES (502, ?, 'Conjectures.Cuts.Cut502', 'live', NULL)", (orphan_c1,))
            conn.execute("INSERT INTO cut_premises VALUES (502, 0, ?)", (orphan_gc,))
            conn.execute("INSERT INTO reductions VALUES (503, 'L-goldbach-surviving', 'Conjectures.Cuts.Cut503', 'live', NULL)")
            conn.execute("INSERT INTO cut_premises VALUES (503, 0, ?)", (shared_c,))
            # In-flight authorized cut lease for another deleted static task.
            conn.execute(
                """INSERT INTO goldbach_leases
                   (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at,
                    pr, head, submitted_at, run_id, checking_at, kind, target_module)
                   VALUES ('th-del', 'L-goldbach-deleted-inflight', 'h0', 'alice', 'ip1', ?, ?, ?,
                           99, ?, ?, 504, ?, 'cut', 'Conjectures.Cuts.Cut504')""",
                (START, START + 3600, START + 3600, "a" * 40, START, START),
            )
            by_id = {g["id"]: g for g in self.desk.research_gaps(conn)}

        # 1. Consumer referencing a deleted prerequisite is NOT stuck in deps_incomplete.
        self.assertEqual(by_id["L-goldbach-consumer"]["readiness"], "ready")
        self.assertNotIn("unproved_deps", by_id["L-goldbach-consumer"])

        # 2. Orphaned cut children (depth 1 and nested depth 2) become cut_inactive, while shared_c stays active.
        self.assertEqual(by_id[orphan_c1].get("claims_closed_reason"), "cut_inactive")
        self.assertEqual(by_id[orphan_gc].get("claims_closed_reason"), "cut_inactive")
        self.assertIsNone(by_id[shared_c].get("claims_closed_reason"))
        self.assertFalse(by_id[shared_c].get("claims_closed", False))
        self.assertEqual(
            self.request("claim", {"handle": "bob", "gap": orphan_c1}),
            (409, {"error": "cut_inactive"}),
        )

        # 3. In-flight cut verdict arriving after static parent deletion records surplus(parent_removed) without crashing.
        with self.desk.transaction(write=True) as conn:
            self.desk.record_verdict(
                {
                    "run_id": 504,
                    "run_attempt": 1,
                    "lemma_id": "L-goldbach-deleted-inflight",
                    "verdict": "ACCEPTED",
                    "kind": "cut",
                    "head_sha": "a" * 40,
                    "manifest": {"children": ["∀ x : ℕ, x = x", "∀ x y : ℕ, x + y = y + x"]},
                },
                conn,
            )
            row = conn.execute("SELECT state, reason FROM reductions WHERE run=504").fetchone()
            self.assertEqual((row["state"], row["reason"]), ("surplus", "parent_removed"))

    def test_verdict_head_sha_may_match_published_sha_of_non_first_lease(self):
        # One merge commit can publish several accepted proofs: only the first lease
        # takes the commit as its head, the others keep their registered head and
        # record the publication in published_sha. A verdict declaring the published
        # commit must be accepted for those leases too; comparing only against head
        # raised ValueError out of the verdict store, past the sqlite3.Error guard,
        # dropping the connection with no status line.
        registered = "a" * 40
        published = "b" * 40
        with self.desk.transaction(write=True) as conn:
            conn.execute(
                """INSERT INTO goldbach_leases
                   (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at,
                    absolute_expires_at, pr, head, submitted_at, run_id, kind, target_module,
                    reward_pool_id, published_sha)
                   VALUES (?, ?, ?, 'alice', 'ip', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.desk.token_hash("p" * 43),
                    "L-goldbach-p160",
                    "s" * 64,
                    START,
                    START + 3600,
                    START + 3600,
                    registered,
                    START,
                    5160,
                    "prove",
                    None,
                    None,
                    published,
                ),
            )
            record = {
                "run_id": 5160,
                "run_attempt": 1,
                "lemma_id": "L-goldbach-p160",
                "verdict": "ACCEPTED",
                "kind": "prove",
                "head_sha": published,
            }
            self.desk.record_verdict(record, conn)
            row = conn.execute(
                "SELECT verdict, finished_at FROM goldbach_leases WHERE run_id = 5160"
            ).fetchone()
            self.assertEqual(row["verdict"], "ACCEPTED")
        # The widened comparison is not a blanket accept: a head_sha matching neither
        # the registered head nor the published sha must still be rejected.
        with self.desk.transaction(write=True) as conn:
            with self.assertRaises(ValueError):
                self.desk.record_verdict({**record, "head_sha": "c" * 40}, conn)

    def test_static_reduction_unlocks_when_all_premises_proved_including_multi_path(self):
        gaps = [
            {"id": "L-goldbach-i1", "statement": "True 1", "role": "lemma"},
            {"id": "L-goldbach-b1", "statement": "True 2", "role": "conditional"},
            {"id": "L-goldbach-i2", "statement": "True 3", "role": "lemma"},
            {"id": "L-goldbach-b2", "statement": "True 4", "role": "conditional"},
            {
                "id": "L-goldbach-single-sr",
                "statement": "True 5",
                "role": "target",
                "depends_on": ["L-goldbach-i1", "L-goldbach-b1"],
                "static_reductions": [{"inputs": ["L-goldbach-i1"], "bridge": "L-goldbach-b1"}],
            },
            {
                "id": "L-goldbach-multi-sr",
                "statement": "True 6",
                "role": "target",
                "depends_on": ["L-goldbach-i1", "L-goldbach-b1", "L-goldbach-i2", "L-goldbach-b2"],
                "static_reductions": [
                    {"inputs": ["L-goldbach-i1"], "bridge": "L-goldbach-b1"},
                    {"inputs": ["L-goldbach-i2"], "bridge": "L-goldbach-b2"},
                ],
            },
            {"id": "L-goldbach-dead-cut-parent", "statement": "True 7", "role": "target"},
        ]
        self.desk = Desk(self.db, gaps, SECRET)
        with self.desk.transaction(write=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB)")
            # Attach a live cut whose premise was later deleted from the catalogue.
            conn.execute(
                "INSERT INTO reductions VALUES (601, 'L-goldbach-dead-cut-parent', 'Conjectures.Cuts.Cut601', 'live', NULL)"
            )
            conn.execute("INSERT INTO cut_premises VALUES (601, 0, 'L-goldbach-deleted-premise')")
            before = {g["id"]: g for g in self.desk.research_gaps(conn)}

        # Before premises are proved, both static-reduction targets await premises; deleted cut premise does NOT pin parent.
        self.assertEqual(before["L-goldbach-single-sr"]["readiness"], "awaiting_premises")
        self.assertEqual(before["L-goldbach-multi-sr"]["readiness"], "awaiting_premises")
        self.assertEqual(before["L-goldbach-dead-cut-parent"]["readiness"], "ready")

        # Once SR1 (i1 + b1) is completely proved, BOTH single-SR and multi-SR targets immediately unlock to ready!
        with self.desk.transaction(write=True) as conn:
            for rid, gid in ((610, "L-goldbach-i1"), (611, "L-goldbach-b1")):
                conn.execute(
                    "INSERT INTO verdicts VALUES (?, 1, ?)",
                    (rid, json.dumps({"lemma_id": gid, "verdict": "ACCEPTED", "kind": "prove"}).encode()),
                )
            after = {g["id"]: g for g in self.desk.research_gaps(conn)}

        self.assertEqual(after["L-goldbach-single-sr"]["readiness"], "ready")
        self.assertEqual(after["L-goldbach-single-sr"]["reduction_progress"], "2/2")
        self.assertEqual(after["L-goldbach-single-sr"]["near_assembly_score"], 1200)
        self.assertNotIn("unproved_deps", after["L-goldbach-single-sr"])
        self.assertEqual(after["L-goldbach-multi-sr"]["readiness"], "ready")
        self.assertEqual(after["L-goldbach-multi-sr"]["reduction_progress"], "2/2")
        self.assertNotIn("unproved_deps", after["L-goldbach-multi-sr"])
        # Unused alternative SR2 premises stop getting near_assembly_score or blocking_count once SR1 is satisfied.
        self.assertEqual(after["L-goldbach-i2"]["near_assembly_score"], 0)
        self.assertEqual(after["L-goldbach-b2"]["near_assembly_score"], 0)
        self.assertEqual(after["L-goldbach-b2"]["blocking_count"], 0)

        # Auto-claim prioritizes the 100%-ready static-reduction target ahead of unused alternative premises!
        code, rec = self.request("claim", {"handle": "alice"})
        self.assertEqual(code, 201)
        self.assertIn(rec["gap"]["id"], {"L-goldbach-single-sr", "L-goldbach-multi-sr"})

    def test_superseded_static_determinism_multihop_and_resume_rejection(self):
        # Diamond H -> B (conditional/bridge) -> P and H -> P, plus 2-hop chain L1 -> L2 -> P.
        gaps = [
            {"id": "L-goldbach-h", "statement": "True 1", "role": "lemma"},
            {"id": "L-goldbach-b", "statement": "True 2", "role": "conditional", "depends_on": ["L-goldbach-h"]},
            {"id": "L-goldbach-l1", "statement": "True 3", "role": "lemma"},
            {"id": "L-goldbach-l2", "statement": "True 4", "role": "lemma", "depends_on": ["L-goldbach-l1"]},
            {
                "id": "L-goldbach-p",
                "statement": "True 5",
                "role": "target",
                "depends_on": ["L-goldbach-h", "L-goldbach-b", "L-goldbach-l2"],
                "static_reductions": [{"inputs": ["L-goldbach-h"], "bridge": "L-goldbach-b"}],
            },
            # Cross-desk consumer whose settlement happens on another desk (so local leases stay unreleased).
            {"id": "L-goldbach-xaux", "statement": "True 6", "role": "lemma"},
            {"id": "L-goldbach-xaux-pool", "statement": "True 7", "role": "lemma"},
        ]
        # Deterministic regardless of node ordering (verify both dict insertion orders).
        gmap_fwd = {g["id"]: g for g in gaps}
        gmap_rev = {g["id"]: g for g in reversed(gaps)}
        self.assertEqual(
            reductions.superseded_static_tasks(gmap_fwd, {"L-goldbach-p"}),
            {"L-goldbach-h", "L-goldbach-l1", "L-goldbach-l2"},
        )
        self.assertEqual(
            reductions.superseded_static_tasks(gmap_rev, {"L-goldbach-p"}),
            {"L-goldbach-h", "L-goldbach-l1", "L-goldbach-l2"},
        )

        # Resume rejection when a cross-desk parent settles (without releasing local lease),
        # while protecting active reward-pool leases.
        self.desk = Desk(self.db, gaps, SECRET)
        ext_resolved = set()
        ext_target = {
            "id": "L-twin-primes-parent",
            "role": "target",
            "depends_on": ["L-goldbach-xaux", "L-goldbach-xaux-pool"],
        }
        full_graph = {**self.desk.gaps, "L-twin-primes-parent": ext_target}
        self.desk.external_resolved_fn = lambda: set(ext_resolved)
        self.desk.global_graph_fn = lambda: (full_graph, None)

        code1, rec1 = self.request("claim", {"handle": "alice", "gap": "L-goldbach-xaux"})
        self.assertEqual(code1, 201)
        tok1 = rec1["lease"]["token"]
        code2, rec2 = self.request("claim", {"handle": "bob", "gap": "L-goldbach-xaux-pool"})
        self.assertEqual(code2, 201)
        tok2 = rec2["lease"]["token"]
        with self.desk.transaction(write=True) as conn:
            conn.execute(
                """INSERT INTO reward_pools (target, version, opener, points, opened_at, closes_at)
                   VALUES ('L-goldbach-xaux-pool', 'v1', 'r1', 10, ?, ?)""",
                (START, START + 3600),
            )
            pid = conn.execute("SELECT id FROM reward_pools WHERE target='L-goldbach-xaux-pool'").fetchone()[0]
            conn.execute(
                "UPDATE goldbach_leases SET reward_pool_id=? WHERE token_hash=?",
                (pid, self.desk.token_hash(tok2)),
            )

        # Now the cross-desk target is proved on twin-primes.
        ext_resolved.add("L-twin-primes-parent")
        # Non-pool lease resume MUST be rejected and marked superseded.
        self.assertEqual(
            self.request("claim", {"handle": "alice", "gap": "L-goldbach-xaux", "token": tok1}),
            (409, {"error": "no_available_gap"}),
        )
        # Active reward-pool lease resume remains protected.
        code2_res, _ = self.request("claim", {"handle": "bob", "gap": "L-goldbach-xaux-pool", "token": tok2})
        self.assertEqual(code2_res, 201)

    def test_settle_avoids_unique_run_id_null_index_scan(self):
        # Regression: SQLite assumes UNIQUE(run_id) has cardinality 1 even for `run_id IS NULL`,
        # causing settle()'s executemany across thousands of historical inactive cut tasks to scan
        # tens of thousands of unsubmitted leases per task (50-90s write-lock stalls).
        with self.desk.transaction(write=False) as conn:
            plan_rows = conn.execute(
                """EXPLAIN QUERY PLAN
                   UPDATE goldbach_leases SET released_at = ?, release_reason = 'superseded'
                   WHERE gap = ? AND released_at IS NULL AND finished_at IS NULL
                     AND +run_id IS NULL AND expires_at > ? AND reward_pool_id IS NULL""",
                (START, "L-goldbach-a", START),
            ).fetchall()
            plan_text = " ".join(str(r[-1]) for r in plan_rows)
            self.assertNotIn("sqlite_autoindex_goldbach_leases_2", plan_text)
            self.assertIn("goldbach_leases_gap", plan_text)

            active_plan = conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT DISTINCT gap FROM goldbach_leases
                   WHERE released_at IS NULL AND finished_at IS NULL
                     AND +run_id IS NULL AND expires_at > ? AND reward_pool_id IS NULL""",
                (START,),
            ).fetchall()
            active_text = " ".join(str(r[-1]) for r in active_plan)
            self.assertNotIn("sqlite_autoindex_goldbach_leases_2", active_text)

        # Functional check: settle() still supersedes open unsubmitted leases on the settled gap.
        gap_id = next(iter(self.desk.gaps))
        code, rec = self.request("claim", {"handle": "alice", "gap": gap_id})
        self.assertEqual(code, 201)
        tok_hash = self.desk.token_hash(rec["lease"]["token"])
        with self.desk.transaction(write=True) as conn:
            self.desk.settle(conn, gap_id, "prove", START + 10)
            row = conn.execute(
                "SELECT released_at, release_reason FROM goldbach_leases WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            self.assertEqual(row["released_at"], START + 10)
            self.assertEqual(row["release_reason"], "superseded")

    def test_dynamic_task_not_auto_retired_and_refuted_consumer_does_not_retire_lemma(self):
        gaps = {
            "L-goldbach-dyn-helper": {
                "id": "L-goldbach-dyn-helper",
                "role": "lemma",
                "dynamic": True,
                "statement": "theorem dyn_h : True",
                "depends_on": [],
            },
            "L-goldbach-dyn-parent": {
                "id": "L-goldbach-dyn-parent",
                "role": "target",
                "dynamic": True,
                "statement": "theorem dyn_p : True",
                "depends_on": ["L-goldbach-dyn-helper"],
            },
            "L-goldbach-static-helper": {
                "id": "L-goldbach-static-helper",
                "role": "lemma",
                "statement": "theorem st_h : True",
                "depends_on": [],
            },
            "L-goldbach-refuted-target": {
                "id": "L-goldbach-refuted-target",
                "role": "target",
                "statement": "theorem ref_t : False",
                "depends_on": ["L-goldbach-static-helper"],
            },
        }
        # Proved parent must NOT retire a dynamic control-plane task; refuted parent must NOT retire a static lemma.
        superseded = reductions.superseded_static_tasks(
            gaps,
            resolved_ids={"L-goldbach-dyn-parent", "L-goldbach-refuted-target"},
            refuted_ids={"L-goldbach-refuted-target"},
        )
        self.assertNotIn("L-goldbach-dyn-helper", superseded)
        self.assertNotIn("L-goldbach-static-helper", superseded)

        # End-to-end Desk.settle() on refute must not release leases on upstream static lemma.
        db_path = self.desk.db_path.with_name("refute-retire.sqlite3")
        desk = Desk(db_path, list(gaps.values()), b"test-secret")
        code, rec = desk.claim({"handle": "alice", "gap": "L-goldbach-static-helper"}, "127.0.0.1", START)
        self.assertEqual(code, 201)
        tok_hash = desk.token_hash(rec["lease"]["token"])
        with desk.transaction(write=True) as conn:
            desk.settle(conn, "L-goldbach-refuted-target", "refute", START + 5)
            row = conn.execute(
                "SELECT released_at, release_reason FROM goldbach_leases WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            self.assertIsNone(row["released_at"])

    def test_refuted_dependency_sets_blocked_refuted_and_verified_bridge_reduction_unlocks(self):
        from web.board import available_tasks

        gaps = [
            {
                "id": "L-goldbach-refuted-base",
                "role": "lemma",
                "statement": "theorem ref_base : False",
                "plain_statement": {"zh": "反证前提", "en": "Refuted base"},
                "depends_on": [],
            },
            {
                "id": "L-goldbach-blocked-by-refuted",
                "role": "target",
                "statement": "theorem blocked_ref : True",
                "plain_statement": {"zh": "被反证阻塞", "en": "Blocked by refuted"},
                "depends_on": ["L-goldbach-refuted-base"],
            },
            {
                "id": "L-goldbach-ready-free",
                "role": "lemma",
                "statement": "theorem ready_free : True",
                "plain_statement": {"zh": "就绪题", "en": "Ready task"},
                "depends_on": [],
            },
            {
                "id": "L-goldbach-sr-in1",
                "role": "lemma",
                "statement": "theorem sr_in1 : True",
                "plain_statement": {"zh": "归约前提1", "en": "SR in 1"},
                "depends_on": [],
            },
            {
                "id": "L-goldbach-sr-in2",
                "role": "lemma",
                "statement": "theorem sr_in2 : True",
                "plain_statement": {"zh": "归约前提2", "en": "SR in 2"},
                "depends_on": [],
            },
            {
                "id": "L-goldbach-sr-parent",
                "role": "target",
                "statement": "theorem sr_parent : True",
                "plain_statement": {"zh": "归约母题", "en": "SR parent"},
                "depends_on": ["L-goldbach-sr-in1", "L-goldbach-sr-in2"],
                "static_reductions": [
                    {
                        "inputs": ["L-goldbach-sr-in1", "L-goldbach-sr-in2"],
                        "bridge": "L-goldbach-sr-recovery",
                        "bridge_verified": True,
                    }
                ],
            },
        ]
        db_path = self.desk.db_path.with_name("refuted-dep.sqlite3")
        desk = Desk(db_path, gaps, b"test-secret")
        with desk.transaction(write=True) as conn:
            conn.execute(
                """INSERT INTO goldbach_leases
                   (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at,
                    run_id, kind, verdict, finished_at)
                   VALUES ('ref1', 'L-goldbach-refuted-base', 'sha', 'bob', 'ip', ?, ?, ?, 701, 'refute', 'ACCEPTED', ?)""",
                (START, START + 60, START + 60, START + 1),
            )
            by_id = {g["id"]: g for g in desk.research_gaps(conn)}
        self.assertEqual(by_id["L-goldbach-blocked-by-refuted"]["readiness"], "blocked_refuted")
        self.assertEqual(by_id["L-goldbach-blocked-by-refuted"]["unproved_deps"], ["L-goldbach-refuted-base"])
        self.assertEqual(by_id["L-goldbach-sr-parent"]["readiness"], "awaiting_premises")
        self.assertEqual(by_id["L-goldbach-sr-in1"]["reduction_progress"], "0/2")

        ready_list = available_tasks(desk, 20, ready_only=True)["tasks"]
        ready_ids = [t["id"] for t in ready_list]
        self.assertIn("L-goldbach-ready-free", ready_ids)
        self.assertNotIn("L-goldbach-blocked-by-refuted", ready_ids)
        self.assertNotIn("L-goldbach-sr-parent", ready_ids)

        all_list = available_tasks(desk, 20, ready_only=False)["tasks"]
        all_ids = [t["id"] for t in all_list]
        self.assertLess(all_ids.index("L-goldbach-ready-free"), all_ids.index("L-goldbach-blocked-by-refuted"))

        # Once both verified-bridge inputs are proved, parent unlocks to ready with score 1200.
        m2 = reductions.task_dispatch_metrics(
            {g["id"]: g for g in gaps},
            resolved_ids={"L-goldbach-sr-in1", "L-goldbach-sr-in2"},
            refuted_ids={"L-goldbach-refuted-base"},
        )
        self.assertEqual(m2["L-goldbach-sr-parent"]["readiness"], "ready")
        self.assertEqual(m2["L-goldbach-sr-parent"]["near_assembly_score"], 1200)
        self.assertEqual(m2["L-goldbach-sr-parent"]["reduction_progress"], "2/2")


if __name__ == "__main__":
    unittest.main()
