"""Check status output from the downloadable Goldbach CLI bundle."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from tools import goldbach


class CliStatusTests(unittest.TestCase):
    def render_status(self, info, *, as_json=False):
        output = io.StringIO()
        with patch.object(goldbach, "poll_status", return_value=info), contextlib.redirect_stdout(output):
            goldbach.show_status({}, as_json=as_json)
        return output.getvalue()

    def test_superseded_status_shows_release_and_quote_without_credit(self):
        output = self.render_status({
            "gap": "L-goldbach-example",
            "kind": "refute",
            "state": "released",
            "points": 55,
            "release_reason": "superseded",
        })

        self.assertIn("Released:   superseded\n", output)
        self.assertIn("Quoted points: 55\n", output)
        self.assertNotIn("Account credit:", output)

    def test_superseded_status_shows_competing_account_and_run_when_recorded(self):
        output = self.render_status({
            "gap": "L-goldbach-example",
            "kind": "prove",
            "state": "released",
            "handle": "alice",
            "release_reason": "superseded",
            "superseded_by": "bob",
            "superseded_run_id": 202,
        })

        self.assertIn("Released:   superseded by @bob\n", output)
        self.assertIn("Superseded: @bob (run 202)\n", output)
        self.assertIn("do not resubmit it here", output)

    def test_shared_reward_shows_receipt_and_only_reports_credit_after_settlement(self):
        info = {
            "gap": "L-goldbach-example",
            "kind": "prove",
            "state": "accepted",
            "verdict": "ACCEPTED",
            "points": 7,
            "received_at": 1000,
            "reward_pool": {"points": 12, "closes_at": 4600, "finalized_at": None},
        }
        pending = self.render_status(info)

        self.assertIn("Quoted points: 7\n", pending)
        self.assertIn("CI received: 1970-01-01 00:16:40 UTC\n", pending)
        self.assertIn("Shared pool: 12 points, pool closes 1970-01-01 01:16:40 UTC\n", pending)
        self.assertNotIn("Account credit:", pending)

        info["reward_pool"]["finalized_at"] = 4601
        info["account_share"] = {"numerator": 12, "denominator": 2}
        self.assertIn("Account credit: 12/2 points\n", self.render_status(info))

    def test_json_status_preserves_payload(self):
        info = {"state": "released", "points": 55, "release_reason": "superseded"}

        self.assertEqual(json.loads(self.render_status(info, as_json=True)), info)
