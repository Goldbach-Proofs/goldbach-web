"""Contract tests for the ProofMesh score-report receiver (deploy/proofmesh_receiver.py).

Covers the #540-shaped channel: signature verification (raw hex HMAC-SHA256
plus replay window), body validation, server-authoritative award planning
(deterministic largest-remainder split), point_adjustments idempotency with
login-carried handles, and the pending/no_credit/posted status mapping.
"""

import hashlib
import hmac
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy"))

from deploy import credit_points, proofmesh_receiver as receiver
from deploy.web.handler_get import GetRoutesMixin
from deploy.web.handler_post import PostRoutesMixin

ROUTE_SECRET = b"route-test-secret-32-bytes-long!!"
STATUS_PATH = "/api/internal/proofmesh/credit-status"


def status_target(desk, submission_id):
    return STATUS_PATH + "?" + "&".join([f"desk={desk}", f"submission_id={submission_id}"])

SECRET = b"unit-test-secret-32-bytes-min!!"
RECEIVER_PATH = "/api/internal/proofmesh/distributions"
NOW = 1_765_756_800

BATCH = {
    "desk": "D1",
    "gap": "L-g1",
    "submission_id": "S1",
    "run_id": 42,
    "version": 1,
    # `total` is the sender's weight denominator (2+1+1), never a payout: the
    # receiver computes whole-point awards from the desk's own per-run amount.
    "total": 4,
    "members": [
        {"uid": 101, "login": "alice", "weight": 2},
        {"uid": 102, "login": "bob", "weight": 1},
        {"uid": 103, "login": "carol", "weight": 1},
    ],
}

# The desk's authoritative award for run 42, in whole points.
POOL_POINTS = 100


def sign(raw: bytes, unix_time: int = NOW) -> str:
    return hmac.new(
        SECRET, receiver.signature_message("POST", RECEIVER_PATH, str(unix_time), raw), hashlib.sha256
    ).hexdigest()


class ProofMeshReceiverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = credit_points.open_verdicts(Path(self.tmp.name) / "verdicts.sqlite3")
        # batch_status consults the desk's acceptance evidence (X2), which needs
        # the lease table present; open_verdicts only creates point_adjustments.
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS goldbach_leases (
                run_id INTEGER, gap TEXT, target TEXT, kernel_verified_at INTEGER,
                finished_at INTEGER, kind TEXT, verdict TEXT, reward_pool_id INTEGER,
                github_uid INTEGER, points INTEGER
            );
            CREATE TABLE IF NOT EXISTS goldbach_resolution_targets (gap TEXT);
            """
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_signature_roundtrip_and_rejects(self):
        raw = json.dumps(BATCH).encode("utf-8")
        good = sign(raw)
        self.assertTrue(
            receiver.verify_signature(SECRET, "POST", RECEIVER_PATH, str(NOW), raw, good, NOW)
        )
        self.assertFalse(
            receiver.verify_signature(SECRET, "POST", RECEIVER_PATH, str(NOW), raw + b"x", good, NOW)
        )
        self.assertFalse(
            receiver.verify_signature(b"x" + SECRET, "POST", RECEIVER_PATH, str(NOW), raw, good, NOW)
        )
        self.assertFalse(
            receiver.verify_signature(SECRET, "POST", RECEIVER_PATH, str(NOW - 301), raw, good, NOW)
        )
        self.assertFalse(
            receiver.verify_signature(SECRET, "POST", RECEIVER_PATH, "not-a-number", raw, good, NOW)
        )
        self.assertFalse(
            receiver.verify_signature(SECRET, "POST", RECEIVER_PATH, str(NOW), raw, "", NOW)
        )

    def test_parse_batch_validation(self):
        parsed = receiver.parse_batch(BATCH)
        self.assertEqual(parsed["run_id"], 42)
        self.assertEqual(len(parsed["members"]), 3)
        broken = dict(BATCH, desk="")
        with self.assertRaises(ValueError):
            receiver.parse_batch(broken)
        broken = dict(BATCH, total=-1)
        with self.assertRaises(ValueError):
            receiver.parse_batch(broken)
        duplicate = dict(BATCH, members=[BATCH["members"][0], BATCH["members"][0]])
        with self.assertRaises(ValueError):
            receiver.parse_batch(duplicate)
        zero_weight = dict(
            BATCH, members=[dict(BATCH["members"][0], weight=0), BATCH["members"][1]]
        )
        with self.assertRaises(ValueError):
            receiver.parse_batch(zero_weight)

    def test_plan_awards_is_deterministic_and_sums_to_pool(self):
        batch = receiver.parse_batch(BATCH)
        self.assertEqual(
            receiver.plan_awards(batch, POOL_POINTS), [(101, 50), (102, 25), (103, 25)]
        )
        tie = receiver.parse_batch(
            dict(BATCH, total=3, members=[{"uid": 101, "login": "a", "weight": 1},
                                           {"uid": 102, "login": "b", "weight": 1},
                                           {"uid": 103, "login": "c", "weight": 1}])
        )
        awards = receiver.plan_awards(tie, 10)
        self.assertEqual(sum(points for _, points in awards), 10)
        self.assertEqual(awards, [(101, 4), (102, 3), (103, 3)])
        self.assertEqual(receiver.plan_awards(receiver.parse_batch(dict(BATCH, total=4)), 0), [])

    def test_parse_batch_rejects_total_below_weight_sum_and_reserves_unbound(self):
        # X1 guard: `total` is the full weight denominator. It must cover the
        # member weights (equal = all bound; larger = unbound shares reserved).
        with self.assertRaises(ValueError):
            receiver.parse_batch(dict(BATCH, total=3))
        reserved = receiver.parse_batch(dict(BATCH, total=8))
        self.assertEqual(reserved["weight_total"], 4)
        self.assertEqual(reserved["total"], 8)
        # Half the pool is reserved for the unbound 4/8 share.
        self.assertEqual(receiver.plan_awards(reserved, 100), [(101, 25), (102, 13), (103, 12)])
        self.assertEqual(sum(points for _, points in receiver.plan_awards(reserved, 100)), 50)

    def test_claim_batch_is_idempotent_and_detects_body_conflict(self):
        receiver.ensure_signing_keys(self.conn)
        # Terminal lease owned by 101 that receives no_credit (e.g. REJECTED):
        # recorded under (desk, submission_id) so a changed body conflicts (X3).
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', 'REJECTED', 101, 100, ?)", (NOW - 10,)
        )
        self.conn.commit()
        raw = json.dumps(BATCH).encode("utf-8")
        batch = receiver.parse_batch(BATCH)
        status, awards = receiver.claim_batch(self.conn, batch, raw, NOW, 101)
        self.assertEqual(status, "no_credit")
        self.assertEqual(awards, [])
        # A changed body under the same key is a loud conflict, not a silent
        # return of the prior decision (X3).
        changed = dict(BATCH, version=2)
        with self.assertRaises(receiver.BatchConflict):
            receiver.claim_batch(self.conn, receiver.parse_batch(changed), json.dumps(changed).encode(), NOW, 101)

    def test_pre_acceptance_and_non_owner_no_credit_do_not_squat_unique_run_id(self):
        receiver.ensure_signing_keys(self.conn)

        # Case A: Non-owner (uid 202) submits before run 42 even has a lease row.
        evil = dict(BATCH, submission_id="S-evil-pre", run_id=42)
        status, awards = receiver.claim_batch(
            self.conn, receiver.parse_batch(evil), json.dumps(evil).encode("utf-8"), NOW, 202
        )
        self.assertEqual((status, awards), ("no_credit", []))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM proofmesh_distribution_batches").fetchone()[0],
            0,
        )

        # Case B: Lease 42 exists for uid 101 while CI verdict is still NULL (in-flight).
        # Neither attacker 202 nor an early-reporting owner 101 may burn UNIQUE(desk, run_id).
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', NULL, 101, 100, NULL)"
        )
        self.conn.commit()
        evil_inflight = dict(BATCH, submission_id="S-evil-inflight", run_id=42)
        self.assertEqual(
            receiver.claim_batch(
                self.conn,
                receiver.parse_batch(evil_inflight),
                json.dumps(evil_inflight).encode("utf-8"),
                NOW,
                202,
            ),
            ("no_credit", []),
        )
        early_raw = json.dumps(BATCH).encode("utf-8")
        self.assertEqual(
            receiver.claim_batch(self.conn, receiver.parse_batch(BATCH), early_raw, NOW, 101),
            ("no_credit", []),
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM proofmesh_distribution_batches").fetchone()[0],
            0,
        )

        # Once CI marks run 42 ACCEPTED, owner 101's retry must succeed cleanly (no 409 DoS).
        self.conn.execute(
            "UPDATE goldbach_leases SET verdict='ACCEPTED', finished_at=? WHERE run_id=42",
            (NOW - 5,),
        )
        self.conn.commit()
        # Case C: Typo in gap must not burn UNIQUE(desk, run_id) either.
        typo = dict(BATCH, submission_id="S-typo", gap="L-wrong")
        self.assertEqual(
            receiver.claim_batch(
                self.conn, receiver.parse_batch(typo), json.dumps(typo).encode("utf-8"), NOW, 101
            ),
            ("no_credit", []),
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM proofmesh_distribution_batches").fetchone()[0],
            0,
        )
        # Real batch now posts.
        status_ok, awards_ok = receiver.claim_batch(
            self.conn, receiver.parse_batch(BATCH), early_raw, NOW, 101
        )
        self.assertEqual(status_ok, "posted")
        self.assertEqual(awards_ok, [(101, 50), (102, 25), (103, 25)])

        # Case D: Non-owner cannot occupy UNIQUE(desk, run_id) for a terminal REJECTED run.
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (99, 'L-g9', 'prove', 'REJECTED', 101, 100, ?)",
            (NOW - 5,),
        )
        self.conn.commit()
        evil_rej = dict(BATCH, submission_id="S-evil-rej", run_id=99, gap="L-g9")
        self.assertEqual(
            receiver.claim_batch(
                self.conn, receiver.parse_batch(evil_rej), json.dumps(evil_rej).encode("utf-8"), NOW, 202
            ),
            ("no_credit", []),
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM proofmesh_distribution_batches WHERE run_id = 99"
            ).fetchone()[0],
            0,
        )

    def test_claim_batch_forbids_cross_signer_replay_and_uses_tx_before_savepoint(self):
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', 'ACCEPTED', 101, 100, ?)",
            (NOW - 10,),
        )
        self.conn.commit()

        # Wrapper enforcing PostgreSQL transaction rules: SAVEPOINT outside a tx fails (25P01).
        sql_log = []

        class _StrictPgLikeConn:
            def __init__(self, inner):
                self._inner = inner

            @property
            def in_transaction(self):
                return self._inner.in_transaction

            def execute(self, sql, params=()):
                cmd = " ".join(sql.strip().upper().split())
                sql_log.append((cmd, self._inner.in_transaction))
                if cmd.startswith("SAVEPOINT ") and not self._inner.in_transaction:
                    raise RuntimeError("25P01: SAVEPOINT can only be used in transaction blocks")
                return self._inner.execute(sql, params)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

        strict = _StrictPgLikeConn(self.conn)
        raw = json.dumps(BATCH).encode("utf-8")
        batch = receiver.parse_batch(BATCH)
        status, awards = receiver.claim_batch(strict, batch, raw, NOW, 101)
        self.assertEqual(status, "posted")
        self.assertEqual(awards, [(101, 50), (102, 25), (103, 25)])

        begin_idx = next(i for i, (cmd, _) in enumerate(sql_log) if cmd == "BEGIN IMMEDIATE")
        sp_idx = next(i for i, (cmd, in_tx) in enumerate(sql_log) if cmd.startswith("SAVEPOINT "))
        self.assertLess(begin_idx, sp_idx)
        self.assertTrue(sql_log[sp_idx][1], "SAVEPOINT must execute inside an active transaction")

        # Cross-signer replay of an existing (desk, submission_id) must raise BatchForbidden
        # (even with a mutated body, closing the submission_id existence oracle).
        with self.assertRaises(receiver.BatchForbidden):
            receiver.claim_batch(self.conn, batch, raw, NOW, 202)
        mutated = dict(BATCH, version=9)
        with self.assertRaises(receiver.BatchForbidden):
            receiver.claim_batch(
                self.conn, receiver.parse_batch(mutated), json.dumps(mutated).encode("utf-8"), NOW, 202
            )

    def test_apply_awards_is_idempotent_and_reports_status(self):
        batch = receiver.parse_batch(BATCH)
        awards = receiver.plan_awards(batch, POOL_POINTS)
        first = receiver.apply_awards(self.conn, batch, awards, NOW, 101, "alice")
        self.assertEqual(first, awards)
        replay = receiver.apply_awards(self.conn, batch, awards, NOW, 101, "alice")
        self.assertEqual(first, replay)
        rows = self.conn.execute("SELECT COUNT(*) FROM point_adjustments").fetchone()[0]
        self.assertEqual(rows, 3)
        handles = [
            row[0]
            for row in self.conn.execute(
                "SELECT handle FROM point_adjustments ORDER BY github_uid"
            )
        ]
        self.assertEqual(handles, ["alice", "bob", "carol"])
        run_ids = [
            row[0]
            for row in self.conn.execute(
                "SELECT run_id FROM point_adjustments ORDER BY github_uid"
            )
        ]
        # Owner row carries the batch run_id (audit link); per-UID rows stay NULL
        # so the UNIQUE index does not collide across the cluster split.
        self.assertEqual(run_ids, [42, None, None])
        status = receiver.credit_status(self.conn, batch)
        self.assertEqual(status["status"], "posted")
        self.assertEqual(
            status["awards"],
            [{"uid": 101, "points": 50}, {"uid": 102, "points": 25}, {"uid": 103, "points": 25}],
        )
        self.assertEqual(receiver.credit_status(self.conn, dict(batch, desk="D2"))["status"], "unknown")

    def test_batch_status_maps_existing_credit_reasons(self):
        batch = receiver.parse_batch(BATCH)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, target, kernel_verified_at, finished_at,"
            " kind, verdict, reward_pool_id, github_uid, points) VALUES (42, 'L-g1', NULL, NULL, NULL,"
            " 'proof', 'ACCEPTED', NULL, 101, 100)"
        )
        self.conn.commit()
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="run already holds first-solution points",
        ):
            self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "posted")
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="run is ACCEPTED in a shared reward pool awaiting settlement",
        ):
            self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "pending")
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="account already holds posted shared-reward points for this pool",
        ):
            self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "no_credit")
        with patch.object(credit_points, "existing_credit_reason", return_value=None):
            # No hold and no pool: a late run is refused, not minted.
            self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "no_credit")

    def test_batch_status_production_shape_without_mocks(self):
        # X2-A: exercise the real credit-state path with production data shape
        # (kind='prove', finished_at set, no mocked existing_credit_reason).
        # A genuine first solution is already credited through the lease, so the
        # receiver must not post it again (that would double the points against
        # scoring.py); a later submission for the same gap is what the receiver
        # records, because the first-solution rule gives the later run nothing.
        batch = receiver.parse_batch(BATCH)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, target, kernel_verified_at, finished_at,"
            " kind, verdict, reward_pool_id, github_uid, points)"
            " VALUES (42, 'L-g1', NULL, NULL, ?, 'prove', 'ACCEPTED', NULL, 101, 100)",
            (NOW - 100,),
        )
        self.conn.commit()
        # Genuine first solution: the lease holds the pool, so the receiver
        # posts the split (and will book the offset at record time).
        self.assertTrue(credit_points.holds_first_solution_points(self.conn, 42, NOW))
        self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "posted")

        # A later accepted run for the same gap is not the first solution; the
        # receiver records it (the first-solution rule awards it nothing).
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, target, kernel_verified_at, finished_at,"
            " kind, verdict, reward_pool_id, github_uid, points)"
            " VALUES (43, 'L-g1', NULL, NULL, ?, 'prove', 'ACCEPTED', NULL, 102, 100)",
            (NOW - 50,),
        )
        self.conn.commit()
        late = receiver.parse_batch(dict(BATCH, submission_id="S2", run_id=43))
        self.assertFalse(credit_points.holds_first_solution_points(self.conn, 43, NOW))
        # A late run the first-solution rule awards nothing: refuse, do not mint.
        self.assertEqual(receiver.batch_status(self.conn, late, NOW), "no_credit")

    def test_batch_status_fails_closed_without_lease_evidence(self):
        # X2: a valid signature is not entitlement. Without an ACCEPTED, non-cut
        # lease for the reported run the batch is refused whatever the body says.
        batch = receiver.parse_batch(BATCH)
        self.assertEqual(receiver.run_verdict(self.conn, batch), "no_lease_evidence")
        self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "no_credit")
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points)"
            " VALUES (42, 'L-g1', 'cut', 'ACCEPTED', 101, 100)"
        )
        self.conn.commit()
        self.assertEqual(receiver.run_verdict(self.conn, batch), "cut_kind")
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points)"
            " VALUES (43, 'L-g2', 'proof', 'REJECTED', 101, 100)"
        )
        self.conn.commit()
        self.assertEqual(receiver.run_verdict(self.conn, dict(batch, run_id=43)), "not_accepted")


    def test_run_verdict_rejects_gap_mismatch(self):
        batch = receiver.parse_batch(BATCH)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points)"
            " VALUES (42, 'L-other', 'proof', 'ACCEPTED', 101, 100)"
        )
        self.conn.commit()
        self.assertEqual(receiver.run_verdict(self.conn, batch), "gap_mismatch")
        self.assertEqual(receiver.batch_status(self.conn, batch, NOW), "no_credit")

    def test_owner_binding_refuses_non_owner_signer(self):
        # A valid key is not entitlement: a signer who is neither the lease
        # owner nor a reported member must not mint.
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', 'ACCEPTED', 101, 100, ?)", (NOW - 100,)
        )
        self.conn.commit()
        batch = receiver.parse_batch(BATCH)
        raw = json.dumps(BATCH).encode("utf-8")
        # signer 999 is not the owner (101) and not a member.
        status, awards = receiver.claim_batch(self.conn, batch, raw, NOW, 999)
        self.assertEqual(status, "no_credit")
        self.assertEqual(awards, [])

    def test_cross_desk_run_cannot_reclaim(self):
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', 'ACCEPTED', 101, 100, ?)", (NOW - 100,)
        )
        self.conn.commit()
        batch = receiver.parse_batch(BATCH)
        raw = json.dumps(BATCH).encode("utf-8")
        first, _ = receiver.claim_batch(self.conn, batch, raw, NOW, 101)
        self.assertEqual(first, "posted")
        # The same run under a different desk must not mint a second copy.
        other = receiver.parse_batch(dict(BATCH, desk="D2"))
        status, awards = receiver.claim_batch(
            self.conn, other, json.dumps(dict(BATCH, desk="D2")).encode(), NOW + 1, 101
        )
        self.assertEqual(status, "no_credit")
        self.assertEqual(awards, [])

    def test_run_binding_is_unique_per_desk_and_run(self):
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points)"
            " VALUES (42, 'L-g1', 'proof', 'ACCEPTED', 101, 100)"
        )
        self.conn.commit()
        raw = json.dumps(BATCH).encode("utf-8")
        batch = receiver.parse_batch(BATCH)
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="run already holds first-solution points",
        ):
            status, awards = receiver.claim_batch(self.conn, batch, raw, NOW, 101)
        self.assertEqual(status, "posted")
        # The same run under a different submission_id must not post twice.
        second = dict(BATCH, submission_id="S2")
        raw2 = json.dumps(second).encode("utf-8")
        try:
            receiver.claim_batch(self.conn, receiver.parse_batch(second), raw2, NOW + 1, 101)
        except Exception as exc:  # noqa: BLE001
            self.assertIsNotNone(exc)
        else:
            self.fail("same run under a second submission must not post twice")

    def test_pending_batch_re_evaluates_on_retry(self):
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, reward_pool_id,"
            " github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', 'ACCEPTED', NULL, 101, NULL, ?)" , (NOW - 100,)
        )
        self.conn.commit()
        raw = json.dumps(BATCH).encode("utf-8")
        batch = receiver.parse_batch(BATCH)
        # No authoritative pool yet: pending, and the batch is parked.
        status, awards = receiver.claim_batch(self.conn, batch, raw, NOW, 101)
        self.assertEqual(status, "pending")
        # The pool settles; the retry must post instead of staying parked.
        self.conn.execute(
            "UPDATE goldbach_leases SET points = 100 WHERE run_id = 42"
        )
        self.conn.commit()
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="run already holds first-solution points",
        ):
            status2, awards2 = receiver.claim_batch(self.conn, batch, raw, NOW + 5, 101)
        self.assertEqual(status2, "posted")
        self.assertEqual(awards2, [(101, 50), (102, 25), (103, 25)])

    def test_no_credit_with_nonempty_awards_is_rejected(self):
        # The receiver never accepts a no_credit response naming awards.
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points)"
            " VALUES (42, 'L-g1', 'proof', 'ACCEPTED', 101, 100)"
        )
        self.conn.commit()
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="run already holds first-solution points",
        ):
            self.assertEqual(receiver.batch_status(self.conn, receiver.parse_batch(BATCH), NOW), "posted")
        # An already-settled shared reward refuses a second copy.
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="account already holds posted shared-reward points for this pool",
        ):
            self.assertEqual(
                receiver.batch_status(self.conn, receiver.parse_batch(BATCH), NOW), "no_credit"
            )

    def test_signing_key_provision_lookup_rotate(self):
        first = receiver.provision_signing_key(self.conn, 101, NOW, secret="fixed-secret")
        self.assertEqual(first, "fixed-secret")
        self.assertEqual(receiver.lookup_signing_secret(self.conn, 101), b"fixed-secret")
        rotated = receiver.provision_signing_key(self.conn, 101, NOW + 1)
        self.assertNotEqual(rotated, "fixed-secret")
        self.assertEqual(len(rotated), 43)
        self.assertEqual(receiver.lookup_signing_secret(self.conn, 101), rotated.encode("utf-8"))
        self.assertIsNone(receiver.lookup_signing_secret(self.conn, 999))


    def test_reverse_appends_negative_rows_and_keeps_original_ledger(self):
        receiver.ensure_signing_keys(self.conn)
        self.conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points)"
            " VALUES (42, 'L-g1', 'proof', 'ACCEPTED', 101, 100)"
        )
        self.conn.commit()
        raw = json.dumps(BATCH).encode("utf-8")
        batch = receiver.parse_batch(BATCH)
        with patch.object(
            credit_points,
            "existing_credit_reason",
            return_value="run already holds first-solution points",
        ):
            status, awards = receiver.claim_batch(self.conn, batch, raw, NOW, 101)
        self.assertEqual(status, "posted")
        self.assertEqual(awards, [(101, 50), (102, 25), (103, 25)])

        result = receiver.reverse_batch(self.conn, "D1", "S1", NOW + 10)
        self.assertEqual(result["status"], "reversed")
        # The reversal undoes the three award rows (-100) AND the offset (+100),
        # so the batch's net contribution returns to zero.
        self.assertEqual(sum(row["points"] for row in result["reversal"]), 0)
        stats = self.conn.execute(
            "SELECT COUNT(*), SUM(points) FROM point_adjustments"
        ).fetchone()
        self.assertEqual(stats[0], 8)
        self.assertEqual(stats[1], 0)
        negative = self.conn.execute(
            "SELECT points FROM point_adjustments WHERE points < 0"
        ).fetchall()
        self.assertEqual(sorted(row[0] for row in negative), [-100, -50, -25, -25])
        # Original positive award rows stay untouched (append-only ledger).
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM point_adjustments WHERE points > 0 AND reason NOT LIKE '%:offset'"
            ).fetchone()[0],
            3,
        )

        # Repeating the reversal is a no-op returning the same reversal rows.
        again = receiver.reverse_batch(self.conn, "D1", "S1", NOW + 20)
        self.assertEqual(again["status"], "reversed")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM point_adjustments").fetchone()[0], 8
        )
        read = receiver.credit_status(self.conn, {"desk": "D1", "submission_id": "S1"})
        self.assertEqual(read["status"], "reversed")
        self.assertEqual(len(read["reversal"]), 3)
        self.assertEqual(len(read["awards"]), 3)

        self.conn.execute(
            "INSERT INTO proofmesh_distribution_batches (desk, submission_id, run_id, version,"
            " gap, body_digest, weight_total, total_units, reserved_units, status, signer_uid,"
            " created_at) VALUES ('D1','S2',43,1,'L-g1','x',1,0,0,'no_credit',101,1)"
        )
        self.conn.commit()
        with self.assertRaises(ValueError):
            receiver.reverse_batch(self.conn, "D1", "S2", NOW + 30)
        with self.assertRaises(KeyError):
            receiver.reverse_batch(self.conn, "D1", "NOPE", NOW + 30)


class ProofMeshConservationTests(unittest.TestCase):
    """X2-B: the receiver's point_adjustments must not double-count against the
    desk's own lease/pool credit (scoring.py sums both). Driven through the real
    Desk harness so wallet_earnings reflects the production aggregation."""

    def setUp(self):
        import tempfile
        from deploy.desk import Desk

        self.tmp = tempfile.TemporaryDirectory()
        self.desk = Desk(Path(self.tmp.name) / "conservation.sqlite", [], b"conservation-secret")

    def tearDown(self):
        self.tmp.cleanup()

    def _wallet(self, uid, now):
        with self.desk.transaction() as conn:
            return self.desk.wallet_earnings(conn, uid, now)

    def test_first_solution_split_keeps_site_total_at_the_pool(self):
        # The distribution is a *split* of a run the desk already credits. It
        # posts the members' shares and books an equal negative offset against
        # the lease owner, so the site total for a 100-point gap stays 100.
        now = NOW
        batch = receiver.parse_batch(BATCH)
        with self.desk.transaction(write=True) as conn:
            conn.execute(
                """
                INSERT INTO goldbach_leases (
                    token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at,
                    expires_at, absolute_expires_at, run_id, finished_at, verdict, points, kind
                ) VALUES ('t42', 'L-g1', 'h', 'alice', 101, 'net', 0, 0, 0, 42, ?, 'ACCEPTED', 100, 'prove')
                """,
                (now - 100,),
            )
            conn.commit()
            status, awards = receiver.claim_batch(
                conn, batch, json.dumps(BATCH).encode("utf-8"), now, 101
            )
            self.assertEqual(status, "posted")
            self.assertEqual(sum(points for _, points in awards), 100)
            # Every member holds exactly their share; the lease owner's lease
            # credit is cancelled by the offset, so the site total is 100.
            self.assertEqual(self.desk.wallet_earnings(conn, 101, now), 50)
            self.assertEqual(self.desk.wallet_earnings(conn, 102, now), 25)
            self.assertEqual(self.desk.wallet_earnings(conn, 103, now), 25)
            total = sum(
                self.desk.wallet_earnings(conn, uid, now) for uid in (101, 102, 103)
            )
            self.assertEqual(total, 100, "a 100-point gap must total 100, not 200")

            # A later accepted run for the same gap is not the first solution:
            # the first-solution rule awards it nothing, so refuse, do not mint.
            late = receiver.parse_batch(dict(BATCH, submission_id="S2", run_id=43))
            conn.execute(
                """
                INSERT INTO goldbach_leases (
                    token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at,
                    expires_at, absolute_expires_at, run_id, finished_at, verdict, points, kind
                ) VALUES ('t43', 'L-g1', 'h', 'bob', 102, 'net', 0, 0, 0, 43, ?, 'ACCEPTED', 100, 'prove')
                """,
                (now - 50,),
            )
            conn.commit()
            status, awards = receiver.claim_batch(
                conn, late, json.dumps(dict(BATCH, submission_id="S2", run_id=43)).encode("utf-8"), now, 102
            )
            self.assertEqual(status, "no_credit")
            self.assertEqual(awards, [])

        # Per-desk public leaderboard aggregates by `handle` with HAVING SUM(points) > 0:
        # the offset row must carry the lease owner's real handle (never `uid:<id>`),
        # otherwise the lease owner keeps 100 while members get 100 (2x inflation).
        board = {
            row["handle"]: row["points"]
            for row in self.desk.public_status()["rankings"]["all_time"]
        }
        self.assertEqual(board, {"alice": 50, "bob": 25, "carol": 25})
        self.assertNotIn("uid:101", board)
        self.assertEqual(sum(board.values()), 100)

        # Reversing the batch cancels both awards and the offset on the real handle.
        with self.desk.transaction(write=True) as conn:
            rev = receiver.reverse_batch(conn, "D1", "S1", now + 10)
            self.assertEqual(rev["status"], "reversed")
        board_after = {
            row["handle"]: row["points"]
            for row in self.desk.public_status()["rankings"]["all_time"]
        }
        self.assertEqual(board_after, {"alice": 100})

    def test_leaderboard_conservation_when_lease_owner_gets_zero_share(self):
        # Lease owner `dave` (uid 101) delegates 100% of the split to bob and carol.
        now = NOW
        split = dict(
            BATCH,
            submission_id="S-delegated",
            total=100,
            members=[
                {"uid": 102, "login": "bob", "weight": 50},
                {"uid": 103, "login": "carol", "weight": 50},
            ],
        )
        batch = receiver.parse_batch(split)
        with self.desk.transaction(write=True) as conn:
            conn.execute(
                """
                INSERT INTO goldbach_leases (
                    token_hash, gap, statement_sha256, handle, github_uid, ip_key, claimed_at,
                    expires_at, absolute_expires_at, run_id, finished_at, verdict, points, kind
                ) VALUES ('t42', 'L-g1', 'h', 'dave', 101, 'net', 0, 0, 0, 42, ?, 'ACCEPTED', 100, 'prove')
                """,
                (now - 100,),
            )
            conn.commit()
            status, awards = receiver.claim_batch(
                conn, batch, json.dumps(split).encode("utf-8"), now, 101
            )
            self.assertEqual(status, "posted")
            self.assertEqual(awards, [(102, 50), (103, 50)])
            self.assertEqual(self.desk.wallet_earnings(conn, 101, now), 0)
            self.assertEqual(self.desk.wallet_earnings(conn, 102, now), 50)
            self.assertEqual(self.desk.wallet_earnings(conn, 103, now), 50)

        board = {
            row["handle"]: row["points"]
            for row in self.desk.public_status()["rankings"]["all_time"]
        }
        self.assertEqual(board.get("bob"), 50)
        self.assertEqual(board.get("carol"), 50)
        self.assertEqual(board.get("dave", 0), 0)
        self.assertNotIn("uid:101", board)
        self.assertEqual(sum(board.values()), 100)


class _FakeHandler(PostRoutesMixin, GetRoutesMixin):
    """Minimal request surface; inherits the real route methods so the
    production handler code (not a hand-rolled duplicate) is what gets tested."""

    def __init__(
        self,
        db_path,
        path,
        headers,
        raw=b"",
        *,
        use_db_attr=False,
        rate_limiter=None,
        desks=None,
        invalidate_desk_cache=None,
        board_cache=None,
    ):
        app_attrs = {"DB": str(db_path)} if use_db_attr else {"ADMIN_DB_PATH": str(db_path)}
        if rate_limiter is not None:
            app_attrs["RATE_LIMITER"] = rate_limiter
        if desks is not None:
            app_attrs["DESKS"] = desks
        if invalidate_desk_cache is not None:
            app_attrs["invalidate_desk_cache"] = invalidate_desk_cache
        if board_cache is not None:
            app_attrs["BOARD_CACHE"] = board_cache
        self.APP = SimpleNamespace(**app_attrs)
        self.path = path
        self.headers = headers
        self.rfile = io.BytesIO(raw)
        self.connection = SimpleNamespace(settimeout=lambda _seconds: None)
        self._body_consumed = False
        self.replies = []

    def reply(self, status, body):
        self.replies.append((status, body))
        return body

    def reply_rate_limited(self, decision):
        self.replies.append((429, b'{"error":"rate_limited"}'))
        return b'{"error":"rate_limited"}'

    def client_ip(self):
        return "127.0.0.1"


def _signed_headers(method, path, raw, secret=ROUTE_SECRET, uid=101, unix_time=None):
    unix_time = int(time.time()) if unix_time is None else unix_time
    return {
        "Content-Length": str(len(raw)),
        "X-PM-Uid": str(uid),
        "X-PM-Time": str(unix_time),
        "X-PM-Signature": hmac.new(
            secret, receiver.signature_message(method, path, str(unix_time), raw), hashlib.sha256
        ).hexdigest(),
    }


class ProofMeshRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "verdicts.sqlite3"
        conn = credit_points.open_verdicts(self.db_path)
        receiver.provision_signing_key(conn, 101, NOW, secret=ROUTE_SECRET.decode("utf-8"))
        # batch_status consults the desk first-solution rule, which needs the
        # lease/target tables present (production verdicts DB has them via the
        # desk schema; open_verdicts only creates point_adjustments).
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS goldbach_leases (
                run_id INTEGER, gap TEXT, target TEXT, kernel_verified_at INTEGER,
                finished_at INTEGER, kind TEXT, verdict TEXT, reward_pool_id INTEGER,
                github_uid INTEGER, points INTEGER
            );
            CREATE TABLE IF NOT EXISTS goldbach_resolution_targets (gap TEXT);
            """
        )
        # X2 gate: the route only posts when the desk holds an ACCEPTED, non-cut
        # lease for the reported run, and X1 takes the payout from that lease's
        # own points (whole points), never from the sender's weight denominator.
        conn.execute(
            "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, points, finished_at)"
            " VALUES (42, 'L-g1', 'prove', 'ACCEPTED', 101, 100, 1_000_000)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_post_route_lands_posted_and_get_route_reads_it_back(self):
        raw = json.dumps(BATCH).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        post = _FakeHandler(self.db_path, path, _signed_headers("POST", path, raw), raw)
        PostRoutesMixin.proofmesh_distributions_post(post)
        self.assertEqual(len(post.replies), 1)
        self.assertEqual(post.replies[0][0], 200)
        self.assertEqual(json.loads(post.replies[0][1])["status"], "posted")
        get_path = STATUS_PATH + "?desk=D1&submission_id=S1"
        get = _FakeHandler(
            self.db_path, get_path, _signed_headers("GET", status_target("D1", "S1"), b"")
        )
        GetRoutesMixin.proofmesh_credit_status_get(get)
        self.assertEqual(len(get.replies), 1)
        self.assertEqual(get.replies[0][0], 200)
        status = json.loads(get.replies[0][1])
        self.assertEqual(status["status"], "posted")
        self.assertEqual(
            status["awards"],
            [{"uid": 101, "points": 50}, {"uid": 102, "points": 25}, {"uid": 103, "points": 25}],
        )

    def test_routes_work_with_production_app_db_attribute(self):
        # Production deploy/server.py exposes self.APP.DB (never ADMIN_DB_PATH).
        raw = json.dumps(BATCH).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        post = _FakeHandler(
            self.db_path, path, _signed_headers("POST", path, raw), raw, use_db_attr=True
        )
        PostRoutesMixin.proofmesh_distributions_post(post)
        self.assertEqual(len(post.replies), 1)
        self.assertEqual(post.replies[0][0], 200)
        self.assertEqual(json.loads(post.replies[0][1])["status"], "posted")

        get_path = STATUS_PATH + "?desk=D1&submission_id=S1"
        get = _FakeHandler(
            self.db_path,
            get_path,
            _signed_headers("GET", status_target("D1", "S1"), b""),
            use_db_attr=True,
        )
        GetRoutesMixin.proofmesh_credit_status_get(get)
        self.assertEqual(len(get.replies), 1)
        self.assertEqual(get.replies[0][0], 200)
        self.assertEqual(json.loads(get.replies[0][1])["status"], "posted")

    def test_owner_spoofing_via_members_and_credit_status_idor_are_rejected(self):
        # Provision a second valid signer (uid 202) and verify:
        # 1) uid 202 cannot claim uid 101's run_id by inserting itself in `members`.
        # 2) uid 202 cannot read uid 101's posted batch via GET credit-status.
        other_secret = b"other-signer-secret-32-bytes-ok!"
        conn = credit_points.open_verdicts(self.db_path)
        receiver.provision_signing_key(conn, 202, NOW, secret=other_secret.decode("utf-8"))
        conn.close()

        spoof = dict(
            BATCH,
            submission_id="S-spoof",
            total=1,
            members=[{"uid": 202, "login": "eve", "weight": 1}],
        )
        raw_spoof = json.dumps(spoof).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        post_spoof = _FakeHandler(
            self.db_path,
            path,
            _signed_headers("POST", path, raw_spoof, secret=other_secret, uid=202),
            raw_spoof,
            use_db_attr=True,
        )
        PostRoutesMixin.proofmesh_distributions_post(post_spoof)
        self.assertEqual(len(post_spoof.replies), 1)
        self.assertEqual(post_spoof.replies[0][0], 200)
        self.assertEqual(json.loads(post_spoof.replies[0][1]), {"status": "no_credit", "awards": []})

        # Legitimate owner posts S1; uid 202 must receive 403 reading S1.
        raw_ok = json.dumps(BATCH).encode("utf-8")
        post_ok = _FakeHandler(
            self.db_path, path, _signed_headers("POST", path, raw_ok), raw_ok, use_db_attr=True
        )
        PostRoutesMixin.proofmesh_distributions_post(post_ok)
        self.assertEqual(json.loads(post_ok.replies[0][1])["status"], "posted")

        idor_get = _FakeHandler(
            self.db_path,
            STATUS_PATH + "?desk=D1&submission_id=S1",
            _signed_headers("GET", status_target("D1", "S1"), b"", secret=other_secret, uid=202),
            use_db_attr=True,
        )
        GetRoutesMixin.proofmesh_credit_status_get(idor_get)
        self.assertEqual(len(idor_get.replies), 1)
        self.assertEqual(idor_get.replies[0][0], 403)

    def test_get_route_enforces_rate_limiter_and_handles_missing_tables(self):
        deny = SimpleNamespace(
            check_bucket=lambda bucket, ip: SimpleNamespace(allowed=False, retry_after=10)
        )
        throttled = _FakeHandler(
            self.db_path,
            STATUS_PATH + "?desk=D1&submission_id=S1",
            _signed_headers("GET", status_target("D1", "S1"), b""),
            use_db_attr=True,
            rate_limiter=deny,
        )
        GetRoutesMixin.proofmesh_credit_status_get(throttled)
        self.assertEqual(throttled.replies[0][0], 429)

        # Fresh DB with no proofmesh_* tables yet must return 401 (never 500) on read-only GET.
        fresh_path = Path(self.tmp.name) / "fresh.sqlite3"
        fresh_conn = credit_points.open_verdicts(fresh_path)
        fresh_conn.close()
        missing = _FakeHandler(
            fresh_path,
            STATUS_PATH + "?desk=D1&submission_id=S1",
            _signed_headers("GET", status_target("D1", "S1"), b""),
            use_db_attr=True,
        )
        GetRoutesMixin.proofmesh_credit_status_get(missing)
        self.assertEqual(missing.replies[0][0], 401)

    def test_post_route_rejects_bad_signature_and_unknown_signer(self):
        raw = json.dumps(BATCH).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        bad = _FakeHandler(self.db_path, path, _signed_headers("POST", path, raw, secret=b"x"), raw)
        PostRoutesMixin.proofmesh_distributions_post(bad)
        self.assertEqual(bad.replies[0][0], 401)
        unknown = _FakeHandler(self.db_path, path, _signed_headers("POST", path, raw, uid=999), raw)
        PostRoutesMixin.proofmesh_distributions_post(unknown)
        self.assertEqual(unknown.replies[0][0], 401)

    def test_get_route_rejects_missing_params_and_bad_signature(self):
        get = _FakeHandler(self.db_path, STATUS_PATH, _signed_headers("GET", STATUS_PATH, b""))
        GetRoutesMixin.proofmesh_credit_status_get(get)
        self.assertEqual(get.replies[0][0], 400)
        bad = _FakeHandler(
            self.db_path,
            STATUS_PATH + "?desk=D1&submission_id=S1",
            _signed_headers("GET", status_target("D1", "S1"), b"", secret=b"x"),
        )
        GetRoutesMixin.proofmesh_credit_status_get(bad)
        self.assertEqual(bad.replies[0][0], 401)
        # A signature minted for one batch selector cannot read another (X5).
        swapped = _FakeHandler(
            self.db_path,
            STATUS_PATH + "?desk=D1&submission_id=S2",
            _signed_headers("GET", status_target("D1", "S1"), b""),
        )
        GetRoutesMixin.proofmesh_credit_status_get(swapped)
        self.assertEqual(swapped.replies[0][0], 401)

    def test_routes_precheck_headers_before_db_and_use_pooled_connections(self):
        from deploy.web import handler_get as hg, handler_post as hp
        from deploy.web.three_db_guard import connect_service as real_connect

        calls = []

        def tracked_connect(path, **kwargs):
            calls.append(dict(kwargs))
            return real_connect(path, **kwargs)

        raw = json.dumps(BATCH).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        with patch.object(hp, "connect_service", side_effect=tracked_connect), patch.object(
            hg, "connect_service", side_effect=tracked_connect
        ):
            # 1) Stale timestamp / malformed signature / uid<=0 fail before touching DB.
            stale_post = _FakeHandler(
                self.db_path,
                path,
                _signed_headers("POST", path, raw, unix_time=int(time.time()) - 600),
                raw,
                use_db_attr=True,
            )
            PostRoutesMixin.proofmesh_distributions_post(stale_post)
            self.assertEqual(stale_post.replies[0][0], 401)

            bad_sig_fmt = _FakeHandler(
                self.db_path,
                STATUS_PATH + "?desk=D1&submission_id=S1",
                {"X-PM-Uid": "101", "X-PM-Time": str(int(time.time())), "X-PM-Signature": "not-hex"},
                use_db_attr=True,
            )
            GetRoutesMixin.proofmesh_credit_status_get(bad_sig_fmt)
            self.assertEqual(bad_sig_fmt.replies[0][0], 401)
            self.assertEqual(calls, [], "malformed/expired auth headers must not open DB connections")

            # 2) Bad HMAC on POST uses ONLY pooled read-only connection (never opens write session).
            bad_hmac = _FakeHandler(
                self.db_path,
                path,
                _signed_headers("POST", path, raw, secret=b"wrong-secret"),
                raw,
                use_db_attr=True,
            )
            PostRoutesMixin.proofmesh_distributions_post(bad_hmac)
            self.assertEqual(bad_hmac.replies[0][0], 401)
            self.assertEqual(calls, [{"timeout": 30, "read_only": True, "pooled_read": True}])
            calls.clear()

            # 3) Valid HMAC + bad JSON body on POST never opens write session.
            bad_body = b'{"desk": ""}'
            bad_json = _FakeHandler(
                self.db_path,
                path,
                _signed_headers("POST", path, bad_body),
                bad_body,
                use_db_attr=True,
            )
            PostRoutesMixin.proofmesh_distributions_post(bad_json)
            self.assertEqual(bad_json.replies[0][0], 400)
            self.assertEqual(calls, [{"timeout": 30, "read_only": True, "pooled_read": True}])
            calls.clear()

            # 4) Valid POST uses pooled read-only auth then pooled write session.
            good_post = _FakeHandler(
                self.db_path, path, _signed_headers("POST", path, raw), raw, use_db_attr=True
            )
            PostRoutesMixin.proofmesh_distributions_post(good_post)
            self.assertEqual(good_post.replies[0][0], 200)
            self.assertEqual(
                calls,
                [
                    {"timeout": 30, "read_only": True, "pooled_read": True},
                    {"timeout": 30, "pooled_write": True},
                ],
            )
            calls.clear()

            # 5) Valid GET uses pooled read-only session.
            good_get = _FakeHandler(
                self.db_path,
                STATUS_PATH + "?desk=D1&submission_id=S1",
                _signed_headers("GET", status_target("D1", "S1"), b""),
                use_db_attr=True,
            )
            GetRoutesMixin.proofmesh_credit_status_get(good_get)
            self.assertEqual(good_get.replies[0][0], 200)
            self.assertEqual(calls, [{"timeout": 30, "read_only": True, "pooled_read": True}])

    def test_post_route_invalidates_real_desk_object_and_site_rankings_cache(self):
        from deploy.web.board import BoardCache

        class _DummyTarget:
            def __init__(self, slug):
                self.slug = slug

        desk_obj = _DummyTarget("D1")
        site_rankings_obj = _DummyTarget("site_rankings")
        cache = BoardCache()
        cache.site_rankings = site_rankings_obj
        cache.rankings_snapshots[desk_obj] = (9999999999.0, {"stale": True})
        cache.rankings_snapshots[site_rankings_obj] = (9999999999.0, {"stale": True})
        cache.snapshots[desk_obj] = (9999999999.0, {"stale": True})

        calls = []

        def invalidate(target, *, verdicts=False, soft=False):
            calls.append((target, verdicts))
            cache.invalidate(target, verdicts=verdicts, desks={"D1": desk_obj}, soft=soft)

        raw = json.dumps(BATCH).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        post = _FakeHandler(
            self.db_path,
            path,
            _signed_headers("POST", path, raw),
            raw,
            use_db_attr=True,
            desks={"D1": desk_obj},
            invalidate_desk_cache=invalidate,
            board_cache=cache,
        )
        PostRoutesMixin.proofmesh_distributions_post(post)
        self.assertEqual(post.replies[0][0], 200)
        self.assertEqual(json.loads(post.replies[0][1])["status"], "posted")
        self.assertEqual(calls, [(desk_obj, False), (site_rankings_obj, False)])
        self.assertNotIn(desk_obj, cache.rankings_snapshots)
        self.assertNotIn(site_rankings_obj, cache.rankings_snapshots)
        self.assertNotIn(desk_obj, cache.snapshots)


class ProofMeshCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cli_provision_key_with_db_and_state_dir(self):
        import contextlib

        db_path = self.root / "legacy.sqlite3"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = receiver.main(["--db", str(db_path), "provision-key", "--uid", "101"])
        self.assertEqual(rc, 0)
        secret = out.getvalue().strip()
        self.assertTrue(secret)
        conn = credit_points.open_verdicts(db_path)
        try:
            self.assertEqual(receiver.lookup_signing_secret(conn, 101), secret.encode("utf-8"))
        finally:
            conn.close()

        state_dir = self.root / "legacy_state"
        state_dir.mkdir()
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = receiver.main(["--state-dir", str(state_dir), "provision-key", "--uid", "202"])
        self.assertEqual(rc2, 0)
        secret2 = out2.getvalue().strip()
        conn2 = credit_points.open_verdicts(state_dir / "verdicts.sqlite3")
        try:
            self.assertEqual(receiver.lookup_signing_secret(conn2, 202), secret2.encode("utf-8"))
        finally:
            conn2.close()

        # Verify reverse subcommand works end-to-end with --db as well.
        conn = credit_points.open_verdicts(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS goldbach_leases (
                    run_id INTEGER, gap TEXT, target TEXT, kernel_verified_at INTEGER,
                    finished_at INTEGER, kind TEXT, verdict TEXT, reward_pool_id INTEGER,
                    github_uid INTEGER, handle TEXT, points INTEGER
                );
                CREATE TABLE IF NOT EXISTS goldbach_resolution_targets (gap TEXT);
                """
            )
            conn.execute(
                "INSERT INTO goldbach_leases (run_id, gap, kind, verdict, github_uid, handle, points, finished_at)"
                " VALUES (42, 'L-g1', 'prove', 'ACCEPTED', 101, 'alice', 100, 1000000)"
            )
            conn.commit()
            batch = receiver.parse_batch(BATCH)
            status, _ = receiver.claim_batch(conn, batch, json.dumps(BATCH).encode("utf-8"), NOW, 101)
            self.assertEqual(status, "posted")
        finally:
            conn.close()

        rev_out = io.StringIO()
        with contextlib.redirect_stdout(rev_out):
            rc3 = receiver.main(["--db", str(db_path), "reverse", "--desk", "D1", "--submission-id", "S1"])
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(rev_out.getvalue())["status"], "reversed")

    def test_cli_rejects_conflicting_missing_and_three_db_flags(self):
        import contextlib
        from unittest.mock import patch

        db_path = self.root / "legacy.sqlite3"
        state_dir = self.root / "state"
        state_dir.mkdir()
        managed_dir = self.root / "managed"
        managed_dir.mkdir()
        (managed_dir / "goldbach.sqlite3").write_bytes(b"")

        cases = [
            ["--environment", "production", "--db", str(db_path), "provision-key", "--uid", "101"],
            ["--db", str(db_path), "--state-dir", str(state_dir), "provision-key", "--uid", "101"],
            ["provision-key", "--uid", "101"],
            ["--db", str(managed_dir / "verdicts.sqlite3"), "provision-key", "--uid", "101"],
            ["--state-dir", str(managed_dir), "provision-key", "--uid", "101"],
        ]
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("STATE_DIRECTORY", None)
            for argv in cases:
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                    receiver.main(argv)
                self.assertEqual(cm.exception.code, 2, (argv, err.getvalue()))


class ProofMeshMergedThreeDbTests(unittest.TestCase):
    """Exercise the merged three-DB / PostgreSQL core table shape (desk column +
    desk_sequences, no DeskConnection wrapper) end-to-end through real routes."""

    def setUp(self):
        import sqlite3

        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "merged.sqlite3"
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE desks (slug TEXT PRIMARY KEY);
            INSERT INTO desks(slug) VALUES ('D1'), ('D2');
            CREATE TABLE desk_sequences (
                desk TEXT NOT NULL,
                entity TEXT NOT NULL,
                last_id INTEGER NOT NULL,
                PRIMARY KEY (desk, entity)
            );
            INSERT INTO desk_sequences(desk, entity, last_id)
            VALUES ('D1', 'point_adjustments', 0), ('D2', 'point_adjustments', 0);
            CREATE TABLE goldbach_leases (
                desk TEXT NOT NULL,
                run_id BIGINT,
                gap TEXT NOT NULL,
                kernel_verified_at INTEGER,
                finished_at INTEGER,
                kind TEXT NOT NULL DEFAULT 'prove',
                verdict TEXT,
                reward_pool_id INTEGER,
                github_uid INTEGER,
                points INTEGER
            );
            CREATE TABLE goldbach_resolution_targets (
                desk TEXT NOT NULL,
                gap TEXT NOT NULL,
                target TEXT NOT NULL,
                PRIMARY KEY (desk, gap)
            );
            CREATE TABLE point_adjustments (
                desk TEXT NOT NULL,
                id INTEGER NOT NULL,
                handle TEXT NOT NULL,
                github_uid INTEGER,
                points INTEGER NOT NULL,
                reason TEXT NOT NULL,
                gap TEXT,
                run_id BIGINT,
                effective_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (desk, id),
                UNIQUE (desk, run_id)
            );
            """
        )
        receiver.provision_signing_key(conn, 101, NOW, secret=ROUTE_SECRET.decode("utf-8"))
        # Desk D2 has an earlier solve for the same gap name 'L-g1'; D1's run 42
        # must still qualify as first solution within desk D1.
        conn.execute(
            "INSERT INTO goldbach_leases (desk, run_id, gap, finished_at, kind, verdict, github_uid, points)"
            " VALUES ('D2', 10, 'L-g1', 900000, 'prove', 'ACCEPTED', 202, 100)"
        )
        conn.execute(
            "INSERT INTO goldbach_leases (desk, run_id, gap, finished_at, kind, verdict, github_uid, points)"
            " VALUES ('D1', 42, 'L-g1', 1000000, 'prove', 'ACCEPTED', 101, 100)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_three_db_post_get_and_reverse_allocate_sequences(self):
        import sqlite3

        raw = json.dumps(BATCH).encode("utf-8")
        path = "/api/internal/proofmesh/distributions"
        post = _FakeHandler(
            self.db_path, path, _signed_headers("POST", path, raw), raw, use_db_attr=True
        )
        PostRoutesMixin.proofmesh_distributions_post(post)
        self.assertEqual(len(post.replies), 1)
        self.assertEqual(post.replies[0][0], 200)
        body = json.loads(post.replies[0][1])
        self.assertEqual(body["status"], "posted")
        self.assertEqual(
            body["awards"],
            [{"uid": 101, "points": 50}, {"uid": 102, "points": 25}, {"uid": 103, "points": 25}],
        )

        get = _FakeHandler(
            self.db_path,
            STATUS_PATH + "?desk=D1&submission_id=S1",
            _signed_headers("GET", status_target("D1", "S1"), b""),
            use_db_attr=True,
        )
        GetRoutesMixin.proofmesh_credit_status_get(get)
        self.assertEqual(len(get.replies), 1)
        self.assertEqual(get.replies[0][0], 200)
        self.assertEqual(json.loads(get.replies[0][1])["status"], "posted")

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            ids = [
                (r["desk"], r["id"], r["points"])
                for r in conn.execute("SELECT desk, id, points FROM point_adjustments ORDER BY id")
            ]
            self.assertEqual(ids, [("D1", 1, 50), ("D1", 2, 25), ("D1", 3, 25), ("D1", 4, -100)])
            rev = receiver.reverse_batch(conn, "D1", "S1", NOW + 10)
            self.assertEqual(rev["status"], "reversed")
            total, count = conn.execute(
                "SELECT SUM(points), COUNT(*) FROM point_adjustments WHERE desk = 'D1'"
            ).fetchone()
            self.assertEqual((total, count), (0, 8))
            last_id = conn.execute(
                "SELECT last_id FROM desk_sequences WHERE desk='D1' AND entity='point_adjustments'"
            ).fetchone()[0]
            self.assertEqual(last_id, 8)
        finally:
            conn.close()

    def test_postgres_core_schema_layout_registers_proofmesh_tables(self):
        import sqlite3
        from ops.postgres_core import schema as pg_schema
        from ops.sqlite_3db import schema as s3_schema

        db = sqlite3.connect(":memory:")
        try:
            s3_schema.create_proofmesh(db)
            self.assertTrue(s3_schema.validate_proofmesh(db))
        finally:
            db.close()

        objs, tables = pg_schema.proofmesh_layout()
        self.assertEqual(
            [t.name for t in tables],
            [
                "proofmesh_distribution_awards",
                "proofmesh_distribution_batches",
                "proofmesh_signing_keys",
            ],
        )
        self.assertEqual(objs["index"], {})
        for table in tables:
            ddl = pg_schema.table_ddl(table)
            self.assertIn(f"CREATE TABLE {table.name}", ddl)
            self.assertNotIn("INTEGER", ddl)

    def test_connect_service_pooled_write_uses_bounded_pg_pool_and_explicit_tx(self):
        from deploy.web import core_postgres, three_db_guard

        work_dir = Path(self.tmp.name) / "three_db_work"
        work_dir.mkdir()
        core_file = work_dir / "goldbach.sqlite3"
        core_file.write_bytes(b"")
        (work_dir / "workspace.json").write_text('{"workspace_id":"ws1"}', encoding="utf-8")

        with self.assertRaises(ValueError):
            three_db_guard.connect_service(core_file, read_only=True, pooled_write=True)
        with self.assertRaises(ValueError):
            three_db_guard.connect_service(core_file, pooled_read=True, pooled_write=True)

        sentinel = object()
        with patch.object(core_postgres, "connect", return_value=sentinel) as pg_connect:
            conn = three_db_guard.connect_service(core_file, timeout=30, pooled_write=True)
            self.assertIs(conn, sentinel)
            pg_connect.assert_called_once_with(
                core_file, read_only=False, pooled=True, implicit=False
            )

    def test_pending_transition_guard_prevents_double_award_insert_on_lost_race(self):
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            receiver.ensure_signing_keys(conn)
            # Start with a pending batch on D1/S1 (no points recorded yet).
            conn.execute("UPDATE goldbach_leases SET points = NULL WHERE desk='D1' AND run_id=42")
            conn.commit()
            raw = json.dumps(BATCH).encode("utf-8")
            batch = receiver.parse_batch(BATCH)
            status, _ = receiver.claim_batch(conn, batch, raw, NOW, 101)
            self.assertEqual(status, "pending")

            # Simulate another writer winning the pending -> posted transition right
            # before our UPDATE executes: rowcount == 0 must NOT re-insert awards.
            conn.execute("UPDATE goldbach_leases SET points = 100 WHERE desk='D1' AND run_id=42")
            conn.commit()

            class _RacingConn:
                def __init__(self, inner):
                    self._inner = inner
                    self._raced = False

                @property
                def in_transaction(self):
                    return self._inner.in_transaction

                def execute(self, sql, params=()):
                    if (
                        not self._raced
                        and "UPDATE proofmesh_distribution_batches" in sql
                        and "status='pending'" in sql
                    ):
                        self._raced = True
                        # Simulate another committed writer updating status & inserting awards beforehand.
                        self._inner.execute(
                            "UPDATE proofmesh_distribution_batches SET status='posted', total_units=100"
                            " WHERE desk='D1' AND submission_id='S1'"
                        )
                        self._inner.execute(
                            "INSERT INTO proofmesh_distribution_awards"
                            " (desk, submission_id, github_uid, handle, points, weight, created_at)"
                            " VALUES ('D1','S1',101,'alice',50,2,?), ('D1','S1',102,'bob',25,1,?),"
                            " ('D1','S1',103,'carol',25,1,?)",
                            (NOW, NOW, NOW),
                        )
                        self._inner.commit()
                    return self._inner.execute(sql, params)

                def commit(self):
                    return self._inner.commit()

                def rollback(self):
                    return self._inner.rollback()

            with patch.object(receiver, "_record_posted", wraps=receiver._record_posted) as record_spy:
                status2, awards2 = receiver.claim_batch(_RacingConn(conn), batch, raw, NOW + 5, 101)
            record_spy.assert_not_called()
            self.assertEqual(status2, "posted")
            self.assertEqual(awards2, [(101, 50), (102, 25), (103, 25)])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM proofmesh_distribution_awards").fetchone()[0],
                3,
            )

            # Lock timeout on BEGIN IMMEDIATE must propagate (never run unlocked).
            class _LockedConn:
                in_transaction = False

                def execute(self, sql, params=()):
                    if sql == "BEGIN IMMEDIATE":
                        raise sqlite3.OperationalError("PostgreSQL LockNotAvailable (55P03)")
                    return conn.execute(sql, params)

            with self.assertRaisesRegex(sqlite3.OperationalError, "55P03"):
                receiver.claim_batch(_LockedConn(), batch, raw, NOW + 10, 101)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
