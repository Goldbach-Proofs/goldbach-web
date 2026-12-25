"""A live child edge alone does not make a generated task available."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy import reductions
from deploy.desk import Desk
from deploy.web import board
from deploy.web.desk import display


class CutReachabilityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        roots = [{"id": "root", "statement": "True"}, {"id": "other", "statement": "2 = 2"}]
        self.desk = Desk(Path(folder.name) / "desk.sqlite3", roots, b"test")
        self.app = SimpleNamespace(
            DESK=None, DESKS={"goldbach": self.desk}, TASK_ROUTE={}, RELEASE_SHA="local",
            BOARD_CACHE=board.BoardCache(), ZHIHU=SimpleNamespace(public_profiles=lambda _: {}),
        )
        self.app.research_status = lambda desk, **kw: board.research_status(self.app, desk, **kw)
        parent = "L-goldbach-cut-" + reductions.digest("goldbach\n3 = 3")[:24]
        self.child = "L-goldbach-cut-" + reductions.digest("goldbach\n4 = 4")[:24]
        with self.desk.transaction(write=True) as db:
            for key, statement in ((parent, "3 = 3"), (self.child, "4 = 4")):
                desc = reductions.target({"id": key, "statement": statement}, "Conjectures.Cuts.Task" + key[-24:])
                db.execute("INSERT INTO cut_tasks VALUES (?, ?)", (key, json.dumps(desc)))
                db.execute("INSERT INTO goldbach_task_openings VALUES (?, 1)", (key,))
            db.executemany("INSERT INTO reductions VALUES (?, ?, ?, ?, ?)", [
                (1, "root", "Cut1", "surplus", "duplicate_cut"),
                (2, parent, "Cut2", "live", None),
                (3, "other", "Cut3", "surplus", "duplicate_cut"),
            ])
            db.executemany("INSERT INTO cut_premises VALUES (?, 1, ?)", [
                (1, parent), (2, self.child), (3, parent),
            ])

    def set_alternative(self, active):
        with self.desk.transaction(write=True) as db:
            db.execute("UPDATE reductions SET state=?, reason=? WHERE run=3",
                       ("live", None) if active else ("surplus", "duplicate_cut"))
        self.app.BOARD_CACHE.invalidate(self.desk, verdicts=True)

    def test_ready_child_tracks_last_live_root(self):
        for active in (False, True, False):
            self.set_alternative(active)
            detail = board.task_detail_cached(self.app, self.desk, self.child)
            self.assertEqual(detail["readiness"], "ready")
            self.assertEqual(detail["claims_closed"], not active)
            if not active:
                self.assertEqual(detail["claims_closed_reason"], "cut_inactive")
            for listing in (board.available_tasks(self.desk, 10, ready_only=True, include_challenges=True),
                            board.available_tasks_cached(self.app, self.desk, 10, ready_only=True,
                                                         include_challenges=True)):
                self.assertEqual(self.child in {row["id"] for row in listing["tasks"]}, active)
                self.assertEqual(listing["available"], len(listing["tasks"]))
            code, result = self.desk.dispatch("/api/desk/prepare-task", {"gap": self.child}, {}, "127.0.0.1", b"{}")
            self.assertEqual(code, 200 if active else 409)
            if not active:
                self.assertEqual(result["error"], "task_closed")
                self.assertEqual(self.desk.claim({"gap": self.child, "handle": "reader"}, "127.0.0.1", 100),
                                 (409, {"error": "cut_inactive"}))

    def test_display_releases_lease_when_last_live_root_disappears(self):
        with patch.object(display, "verify_contributor_pass", return_value=(7, "reader")), \
                patch.object(display.time, "time", return_value=100):
            self.set_alternative(True)
            code, receipt = self.desk.display_lease("register", {"gap": self.child}, None, 100)
            self.assertEqual(code, 200)
            self.assertEqual(receipt["gap_status"], "open")
            renewal = {"lease_id": receipt["lease_id"]}
            self.set_alternative(False)
            code, result = self.desk.display_lease("renew", renewal, None, 101)
            self.assertEqual(code, 409)
            self.assertEqual(result["gap_status"], "cut_inactive")
            self.assertTrue(result["lease_released"])
            self.assertEqual(self.desk.display_lease("renew", renewal, None, 102)[0], 410)
            self.assertEqual(self.desk.display_lease("register", {"gap": self.child}, None, 103)[0], 409)
            self.set_alternative(True)
            self.assertEqual(self.desk.display_lease("register", {"gap": self.child}, None, 104)[0], 200)
