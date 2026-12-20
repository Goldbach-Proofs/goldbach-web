"""An explicit claim and a resume must not rank unrelated tasks."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web.desk.claim import reductions
from deploy.web.desk.protocol import NETWORK_ACTIVE_LIMIT, contributor_pass


class ExplicitClaimTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        tasks = [
            {"id": f"L-goldbach-{i}", "statement": f"True {i}", "role": "lemma"}
            for i in range(40)
        ]
        self.desk = Desk(root / "verdicts.sqlite3", tasks, b"claim-test")
        self.task = tasks[0]["id"]
        self.remote = "L-other-consumer"
        catalogue = {**self.desk.gaps, self.remote: {"role": "target", "depends_on": [self.task]}}
        index = reductions.DependencyIndex(catalogue)
        self.desk.global_graph_fn = lambda: (catalogue, index)

    def request(self, *, ip="10.0.0.1", auth=None, **body):
        return self.desk.claim({"handle": "alice", **body}, ip, 1_000_000, auth=auth)

    def test_explicit_read_and_resume_resolve_once_without_ranking(self):
        with patch.object(self.desk, "dispatch_context", side_effect=AssertionError("unexpected ranking")), \
                patch.object(self.desk, "resolution_sets", wraps=self.desk.resolution_sets) as resolutions, \
                patch.object(reductions, "live_cut_children", side_effect=AssertionError("unexpected ranking")):
            code, receipt = self.request(gap=self.task)
            self.assertEqual(code, 201, receipt)
            self.assertEqual(resolutions.call_count, 1)
            lease = receipt["lease"]["token"]
            code, replay = self.request(gap=self.task, token=lease)
            self.assertEqual(code, 201, replay)
            self.assertEqual(replay["lease"], receipt["lease"])
            self.assertEqual(resolutions.call_count, 2)
            code, err = self.request(gap="L-unknown", token=lease)
            self.assertEqual((code, err["error"]), (409, "lease_token_reused"))
            code, err = self.request(gap="L-unknown")
            self.assertEqual((code, err["error"]), (404, "unknown_gap"))
            self.assertEqual(resolutions.call_count, 2)

    def test_external_resolution_and_refutation_are_evaluated_per_request(self):
        self.desk.external_resolved_fn = lambda: {self.remote}
        with patch.object(self.desk, "dispatch_context", side_effect=AssertionError("unexpected ranking")):
            code, err = self.request(gap=self.task)
            self.assertEqual((code, err["error"]), (409, "superseded_by_parent"))
            self.desk.external_refuted_fn = lambda: {self.remote}
            code, receipt = self.request(gap=self.task)
            self.assertEqual(code, 201, receipt)

    def test_shortlists_still_apply_full_ranking(self):
        self.assertEqual(self.request(gap=self.task, handle="bob", ip="10.0.0.2")[0], 201)
        with patch.object(self.desk, "dispatch_context", wraps=self.desk.dispatch_context) as rank:
            code, receipt = self.request(gap=None, candidates=[self.task, "L-goldbach-1"])
            self.assertEqual(code, 201, receipt)
            self.assertEqual(receipt["gap"]["id"], "L-goldbach-1")
            rank.assert_called_once()

    def test_explicit_load_skips_unrelated_workers_and_counts_parallel_claims(self):
        self.assertEqual(self.request(gap=self.task, handle="bob", ip="10.0.0.2")[0], 201)
        self.assertEqual(self.request(gap="L-goldbach-1", handle="carol", ip="10.0.0.3")[0], 201)
        self.assertEqual(self.request(gap="L-goldbach-2", handle="dave")[0], 201)
        with patch.object(self.desk, "_select_claim_candidate", wraps=self.desk._select_claim_candidate) as select:
            with patch.dict(self.desk.gaps[self.task], parallel=False):
                code, err = self.request(gap=self.task)
                self.assertEqual((code, err["reasons"][self.task]), (409, "already_claimed"))
            code, receipt = self.request(gap=self.task)
            self.assertEqual(code, 201, receipt)
            self.assertEqual((receipt["active_claims"], receipt["pending_verifications"]), (1, 0))
            loads = []
            for call in select.call_args_list:
                _, _, _, _, active, *_ = call.args
                loads.append(sorted(row["handle"] for row in active))
            self.assertEqual(loads, [["bob", "dave"], ["dave"]])

    def test_explicit_claim_checks_verified_owner_before_shared_network_quota(self):
        auth = contributor_pass(self.desk.secret, 42, "alice", 1_001_000)
        self.assertEqual(self.request(gap="L-goldbach-1", auth=auth)[0], 201)
        for i in range(NETWORK_ACTIVE_LIMIT):
            code, _ = self.request(gap="L-goldbach-2", handle=f"peer-{i}", ip=f"2001:db8::{i + 1}")
            self.assertEqual(code, 201)
        ip = "2001:db8::42"
        code, err = self.request(gap="", ip=ip, auth=auth)
        self.assertEqual((code, err["error"]), (404, "unknown_gap"))
        code, err = self.request(gap=self.task, ip=ip, auth=auth)
        self.assertEqual((code, err["error"]), (409, "handle_already_active"))
        code, err = self.request(gap=self.task, ip=ip, handle="bob")
        self.assertEqual((code, err["error"]), (429, "network_active_limit"))
