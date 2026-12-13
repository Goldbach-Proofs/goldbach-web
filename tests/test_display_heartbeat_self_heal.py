"""Tests for self-healing display-renew recovery and opt-in display-register replace."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy import desk as desk_mod
from deploy import reductions
from deploy.desk import Desk, contributor_pass
from deploy.web.desk.three_db_lifecycle import Lifecycle

if __package__:
    from .test_sqlite_3db_lifecycle import CLOSE, bootstrap, database, raw_copy
else:
    from test_sqlite_3db_lifecycle import CLOSE, bootstrap, database, raw_copy


SECRET = b"1" * 32


class ThreeDbHeartbeatSelfHealTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        g_sha = reductions.digest("g")
        h_sha = reductions.digest("h")
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute("UPDATE tasks SET statement_sha256=? WHERE desk='goldbach' AND id='g'", (g_sha,))
            db.execute("UPDATE tasks SET statement_sha256=? WHERE desk='erdos' AND id='h'", (h_sha,))
        with database(self.work / "activity.sqlite3") as db:
            db.execute("UPDATE task_display_leases SET statement_sha256=? WHERE desk='goldbach' AND gap='g'", (g_sha,))
        receipt = bootstrap(self.work)
        (self.work / "workspace.json").write_text(json.dumps(receipt), encoding="utf-8")
        self.core = Lifecycle(self.work)
        g_gap = [{"id": "g", "statement": "g", "module": "g", "file": "g", "imports": []}]
        h_gap = [{"id": "h", "statement": "h", "module": "h", "file": "h", "imports": []}]
        self.goldbach = Desk.from_three_db(self.core, g_gap, SECRET, slug="goldbach")
        self.erdos = Desk.from_three_db(self.core, h_gap, SECRET, slug="erdos")
        self.alice = contributor_pass(SECRET, 1, "a", 20_000)
        self.bob = contributor_pass(SECRET, 2, "b", 20_000)
        self.unmapped_user = contributor_pass(SECRET, 3, "c", 20_000)

    def test_renew_with_gap_recovers_expired_lease_and_adopts_same_gap_without_reset(self):
        # Lease 10 for uid=1 on goldbach/g expires at 3720. Renew at 3800 without auto_recover -> 410.
        st_plain, _ = self.goldbach.display_lease("renew", {"lease_id": 10}, self.alice, 3800)
        self.assertEqual(st_plain, 410)
        st_gap_only, _ = self.goldbach.display_lease("renew", {"lease_id": 10, "gap": "g"}, self.alice, 3800)
        self.assertEqual(st_gap_only, 410)

        # Renew at 3800 WITH auto_recover=True + gap -> self-heals into a fresh lease (timer reset).
        st_rec, rec = self.goldbach.display_lease(
            "renew", {"lease_id": 10, "gap": "g", "auto_recover": True}, self.alice, 3800
        )
        self.assertEqual(st_rec, 200, rec)
        self.assertTrue(rec["recovered"])
        self.assertEqual(rec["previous_lease_id"], 10)
        self.assertGreater(rec["lease_id"], 10)
        self.assertEqual(rec["elapsed_seconds"], 0)
        self.assertEqual(rec["credited_hours"], 0)
        new_id = rec["lease_id"]

        # Subsequent tick from an external loop still passing OLD lease_id=10 + gap="g" + auto_recover=True
        # adopts the live lease new_id WITHOUT resetting created_at, earning +1h at 3800+3600.
        st_adopt, adopt = self.goldbach.display_lease(
            "renew", {"lease_id": 10, "gap": "g", "auto_recover": True}, self.alice, 3860
        )
        self.assertEqual(st_adopt, 200, adopt)
        self.assertEqual(adopt["lease_id"], new_id)
        self.assertTrue(adopt["recovered"])
        self.assertEqual(adopt["elapsed_seconds"], 60)

        now = 3860
        while now < 3800 + 3600:
            now += 120
            st_tick, tick = self.goldbach.display_lease(
                "renew", {"lease_id": 10, "gap": "g", "auto_recover": True}, self.alice, now
            )
            self.assertEqual(st_tick, 200, tick)
            self.assertEqual(tick["lease_id"], new_id)
        self.assertEqual(tick["credited_hours"], 1)
        self.assertEqual(tick["credited_now"], 1)

    def test_renew_with_gap_never_hijacks_different_active_task(self):
        # uid=1 is active on goldbach/g (lease 10, expires 3720).
        # A stale loop on erdos/h with old lease_id=999 must NOT hijack goldbach/g.
        st, body = self.erdos.display_lease(
            "renew", {"lease_id": 999, "gap": "h", "auto_recover": True}, self.alice, 3600
        )
        self.assertEqual(st, 409)
        self.assertEqual(body["error"], "already_reporting")
        self.assertEqual((body["lease_id"], body["desk"], body["gap"]), (10, "goldbach", "g"))
        # Original lease 10 is completely intact.
        st_ok, ok = self.goldbach.display_lease("renew", {"lease_id": 10}, self.alice, 3650)
        self.assertEqual(st_ok, 200)
        self.assertEqual(ok["lease_id"], 10)

    def test_renew_with_gap_fails_closed_when_task_is_closed(self):
        self.core.close("goldbach", "g", **CLOSE)
        st, body = self.goldbach.display_lease(
            "renew", {"lease_id": 10, "gap": "g", "auto_recover": True}, self.alice, 3800
        )
        self.assertEqual(st, 409)
        self.assertEqual(body["error"], "task_closed")
        self.assertTrue(body["task_closed"])
        self.assertFalse(body["lease_released"])

    def test_register_with_replace_switches_atomically_and_preserves_same_gap_and_unmapped_guard(self):
        # Same gap with replace=True keeps existing lease & streak intact.
        st_same, same = self.goldbach.display_lease(
            "register", {"gap": "g", "replace": True}, self.alice, 3600
        )
        self.assertEqual(st_same, 200)
        self.assertEqual(same["lease_id"], 10)
        self.assertNotIn("replaced_lease_id", same)

        # Different desk/gap without replace -> 409 already_reporting.
        st_conflict, _ = self.erdos.display_lease("register", {"gap": "h"}, self.alice, 3600)
        self.assertEqual(st_conflict, 409)

        # Different desk/gap with replace=True -> atomically replaces lease 10.
        st_rep, rep = self.erdos.display_lease(
            "register", {"gap": "h", "replace": True}, self.alice, 3600
        )
        self.assertEqual(st_rep, 200, rep)
        self.assertEqual(rep["replaced_lease_id"], 10)
        self.assertGreater(rep["lease_id"], 10)
        self.assertEqual(rep["elapsed_seconds"], 0)
        self.assertEqual(rep["credited_hours"], 0)

        # Unmapped display lease (uid=3, task_rev IS NULL) is still protected even with replace=True.
        st_unmapped, body_unmapped = self.erdos.display_lease(
            "register", {"gap": "h", "replace": True}, self.unmapped_user, 3600
        )
        self.assertEqual(st_unmapped, 409)
        self.assertEqual(body_unmapped["error"], "unmapped_display_lease")


class SingleDbHeartbeatSelfHealTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.gaps = [
            {"id": "L-goldbach-a", "statement": "True", "module": "M.A", "file": "lean/A.lean", "imports": []},
            {"id": "L-goldbach-b", "statement": "1 = 1", "module": "M.B", "file": "lean/B.lean", "imports": []},
        ]
        self.desk = Desk(self.parent / "goldbach.sqlite3", self.gaps, SECRET, slug="goldbach")
        self.alice = contributor_pass(SECRET, 101, "alice", 20_000)

    def test_single_db_renew_recovery_and_register_replace(self):
        with patch.object(desk_mod.time, "time", return_value=2000):
            st, reg = self.desk.display_lease("register", {"gap": "L-goldbach-a"}, self.alice, 2000)
            self.assertEqual(st, 200)
        first_id = reg["lease_id"]

        # After expiry at 2300: plain renew -> 410, renew with auto_recover+gap -> 200 recovered.
        with patch.object(desk_mod.time, "time", return_value=2300):
            self.assertEqual(self.desk.display_lease("renew", {"lease_id": first_id}, self.alice, 2300)[0], 410)
            self.assertEqual(
                self.desk.display_lease("renew", {"lease_id": first_id, "gap": "L-goldbach-a"}, self.alice, 2300)[0],
                410,
            )
            st_rec, rec = self.desk.display_lease(
                "renew", {"lease_id": first_id, "gap": "L-goldbach-a", "auto_recover": True}, self.alice, 2300
            )
            self.assertEqual(st_rec, 200, rec)
            self.assertTrue(rec["recovered"])
            self.assertEqual(rec["previous_lease_id"], first_id)
            self.assertGreater(rec["lease_id"], first_id)

        # Switching to L-goldbach-b with replace=True works atomically.
        with patch.object(desk_mod.time, "time", return_value=2360):
            st_rep, rep = self.desk.display_lease(
                "register", {"gap": "L-goldbach-b", "replace": True}, self.alice, 2360
            )
            self.assertEqual(st_rep, 200, rep)
            self.assertEqual(rep["replaced_lease_id"], rec["lease_id"])
            self.assertEqual(rep["gap"], "L-goldbach-b")

            # Stale renew for L-goldbach-a must NOT hijack L-goldbach-b.
            st_hijack, hijack = self.desk.display_lease(
                "renew", {"lease_id": first_id, "gap": "L-goldbach-a", "auto_recover": True}, self.alice, 2370
            )
            self.assertEqual(st_hijack, 409)
            self.assertEqual(hijack["error"], "already_reporting")
            self.assertEqual(hijack["gap"], "L-goldbach-b")


if __name__ == "__main__":
    unittest.main()
