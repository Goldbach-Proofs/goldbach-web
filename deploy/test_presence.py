import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.desk import Desk
from deploy.presence import SitePresence


class PresenceTests(unittest.TestCase):
    def test_visits_are_deduplicated_and_expire_after_the_last_visible_ping(self):
        counts = SitePresence([])
        with patch("deploy.presence.time.monotonic") as clock:
            clock.return_value = 100
            self.assertEqual(counts.snapshot()["visitors"], 0)
            self.assertEqual(counts.snapshot("first")["visitors"], 1)
            self.assertEqual(counts.snapshot("second")["visitors"], 2)
            clock.return_value = 140
            self.assertEqual(counts.snapshot("first")["visitors"], 2)
            clock.return_value = 190
            self.assertEqual(counts.snapshot()["visitors"], 1)
            clock.return_value = 230
            self.assertEqual(counts.snapshot()["visitors"], 0)

    def test_knows_visitor_checks_without_refreshing_expiry(self):
        counts = SitePresence([])
        with patch("deploy.presence.time.monotonic") as clock:
            clock.return_value = 100
            self.assertFalse(counts.knows_visitor("first"))
            counts.visitor_count("first")
            clock.return_value = 160
            self.assertTrue(counts.knows_visitor("first"))
            # Checking knows_visitor at t=160 must NOT refresh last-seen from 100.
            clock.return_value = 191
            self.assertFalse(counts.knows_visitor("first"))
            self.assertEqual(counts.visitor_count(), 0)

    def test_agent_seats_count_only_unfinished_unsubmitted_live_leases_across_desks(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desks = [Desk(folder / f"{i}.sqlite3", [], b"test") for i in range(2)]
        counts = SitePresence(desks)
        for desk in desks:
            with desk.transaction(write=True) as conn:
                rows = [
                    ("working", None, None, None, 201),
                    ("expired", None, None, None, 200),
                    ("submitted", 150, None, None, 300),
                    ("released", None, 160, None, 300),
                    ("finished", None, None, 170, 300),
                ]
                conn.executemany("""
                    INSERT INTO goldbach_leases
                      (gap, statement_sha256, handle, ip_key, claimed_at, absolute_expires_at,
                       token_hash, submitted_at, released_at, finished_at, expires_at)
                    VALUES ('test', 'test', 'user', 'local', 100, 500, ?, ?, ?, ?, ?)
                """, rows)
        with patch("deploy.presence.time.time", return_value=200), patch("deploy.presence.time.monotonic", return_value=50):
            snap = counts.snapshot()
            self.assertEqual(snap["agents"], 0)
            self.assertEqual(snap["reported_agents"], 0)
            self.assertEqual(snap["legacy_agents"], 2)
        with patch("deploy.presence.time.time", return_value=210), patch("deploy.presence.time.monotonic", return_value=60):
            snap = counts.snapshot()
            self.assertEqual(snap["agents"], 0)
            self.assertEqual(snap["legacy_agents"], 0)

    def test_agent_seats_count_live_display_heartbeats_separately_from_legacy_leases(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gap = {"id": "L-goldbach-p1", "statement": "∀ n : Nat, n = n", "module": "M.One", "file": "lean/One.lean", "imports": []}
        desk = Desk(folder / "goldbach.sqlite3", [gap], b"0" * 32, slug="goldbach")
        with desk.transaction(write=True) as conn:
            conn.execute("""
                INSERT INTO goldbach_leases
                  (gap, statement_sha256, handle, ip_key, claimed_at, absolute_expires_at,
                   token_hash, submitted_at, released_at, finished_at, expires_at)
                VALUES ('L-goldbach-p1', 'sha', 'legacy', 'local', 100, 253402300799, 'tok', NULL, NULL, NULL, 253402300799)
            """)
        from deploy.desk import contributor_pass
        auth = contributor_pass(b"0" * 32, 701, "alice", 5000)
        with patch("deploy.web.desk.display.time.time", return_value=200):
            st, res = desk.display_lease("register", {"gap": "L-goldbach-p1"}, auth, 200)
            self.assertEqual(st, 200)
        counts = SitePresence([desk])
        with patch("deploy.presence.time.time", return_value=250), patch("deploy.presence.time.monotonic", return_value=50):
            snap = counts.snapshot()
            self.assertEqual(snap["agents"], 1)
            self.assertEqual(snap["reported_agents"], 1)
            self.assertEqual(snap["legacy_agents"], 1)
        with patch("deploy.presence.time.time", return_value=res["expires_at"] + 1), patch("deploy.presence.time.monotonic", return_value=65):
            snap = counts.snapshot()
            self.assertEqual(snap["agents"], 0)
            self.assertEqual(snap["reported_agents"], 0)
            self.assertEqual(snap["legacy_agents"], 1)
