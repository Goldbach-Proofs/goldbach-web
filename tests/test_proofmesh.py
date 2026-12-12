"""Cross-site credit stays scoped to the authoritative Desk."""

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deploy.desk import Desk
from deploy.web.desk import proofmesh as pm
from deploy.web.desk.protocol import contributor_pass


class ProofMeshTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.key = secrets.token_hex()
        self.enterContext(
            patch.dict(os.environ, GOLDBACH_PROOFMESH_UID="91", GOLDBACH_PROOFMESH_SECRET=self.key)
        )
        self.now = 10000
        self.enterContext(patch("time.time", side_effect=lambda: self.now))
        self.gap = "L-demo"
        self.desk = Desk(
            Path(tmp) / "db",
            [{"id": self.gap, "statement": "True"}],
            secrets.token_bytes(32),
            {self.gap: 100},
        )
        self.app = SimpleNamespace(
            DESK=self.desk, DESKS={"goldbach": self.desk}, invalidate_desk_cache=Mock()
        )
        self.batch = {
            "desk": "goldbach",
            "gap": self.gap,
            "run_id": 123,
            "submission_id": "receipt",
            "version": 1,
            "total": 10,
            "members": [[1, "alice", 3], [2, "bob", 7]],
        }

    def post(self, operation, body, *, offset=0):
        path = pm.PREFIX + operation
        raw = json.dumps(body).encode()
        stamp = str(self.now + offset)
        msg = f"POST\n{path}\n{stamp}\n".encode() + raw
        headers = {
            "X-PM-Time": stamp,
            "X-PM-Signature": hmac.new(self.key.encode(), msg, hashlib.sha256).hexdigest(),
        }
        return pm.dispatch(self.app, path, headers, raw)

    def test_personal_priority_and_single_hour(self):
        auth = contributor_pass(self.desk.secret, 2, "bob", self.now + 7200)
        self.desk.display_lease("register", {"gap": self.gap}, auth, self.now)
        payload = {
            "start": [
                {"uid": uid, "handle": name, "desk": "goldbach", "gap": self.gap}
                for uid, name in ((1, "alice"), (2, "bob"))
            ]
        }
        self.assertEqual(self.post("heartbeat", payload, offset=-60)[0], 401)
        status, result = self.post("heartbeat", payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["changes"][2]["error"], "already_reporting")
        lease = result["changes"][1]["lease_id"]
        for _ in range(60):
            self.now += 60
            self.post("heartbeat", {"renew": [lease]})
        self.post("heartbeat", {"renew": [lease]})
        row = self.desk.public_status()["rankings"]["hour"][0]
        self.assertEqual((row["points"], row["proofmesh_heartbeat_points"]), (1, 1))
        auth = contributor_pass(self.desk.secret, 1, "alice", self.now + 7200)
        self.desk.display_lease("register", {"gap": self.gap}, auth, self.now)
        self.assertEqual(self.post("heartbeat", {"renew": [lease]})[1]["inactive"], [lease])

    def test_credits_once_from_qualified_receipt_and_reversal(self):
        self.assertEqual(self.post("distributions", self.batch)[0], 409)
        with self.desk.transaction(write=True) as db:
            db.execute(
                """INSERT INTO goldbach_leases(token_hash, gap, statement_sha256, handle,
                github_uid, ip_key, claimed_at, expires_at, absolute_expires_at, submitted_at, run_id,
                finished_at, verdict, points, model, harness, receipt_id, kind)
                VALUES ('demo',?,'','team',91,'',0,0,0,100,123,9000,'ACCEPTED',101,'m','h','receipt','prove')""",
                (self.gap,),
            )
        for _ in range(2):
            status, result = self.post("distributions", self.batch)
            self.assertEqual(status, 200)
            self.assertEqual(result["awards"], {"1": 31, "2": 71})
        self.assertEqual(self.post("distributions", {**self.batch, "total": 11})[0], 409)
        rankings = self.desk.public_status()["rankings"]
        self.assertEqual(rankings["proofs"], 1)
        for window in ("all_time", "hour"):
            self.assertEqual(
                [(r["handle"], r["points"]) for r in rankings[window]],
                [("bob", 71), ("alice", 31), ("team", 0)],
            )
            self.assertEqual(rankings[window][0]["proofmesh_solve_points"], 71)
        with self.desk.transaction(write=True) as db:
            db.execute("UPDATE goldbach_leases SET verdict='REJECTED' WHERE run_id=123")
        self.assertFalse(self.desk.public_status()["rankings"]["all_time"])
        self.assertEqual(self.post("distributions", self.batch)[1]["state"], "no_credit")

    def test_partial_binding_and_pool_fraction_round_once(self):
        from fractions import Fraction

        self.assertEqual(pm.awards(self.batch, Fraction(101, 3)), {"1": 11, "2": 24})
        with self.assertRaises(ValueError):
            pm.validate(dict(self.batch, members=[[1, "alice", 3], [1, "alice", 7]]), 91)
        with self.assertRaises(ValueError):
            pm.validate(dict(self.batch, total=9), 91)
