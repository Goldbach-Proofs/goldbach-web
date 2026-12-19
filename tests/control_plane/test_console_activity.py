"""Dashboard visibility, timeline boundaries and the single activity query."""

from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from unittest.mock import patch

from deploy.web.control_plane import console
from deploy.web.control_plane.store import PlatformStore


NOW = int(datetime(2027, 1, 2, tzinfo=timezone(timedelta(hours=8))).timestamp())


class DashboardActivityTests(unittest.TestCase):
    def setUp(self):
        self.store = PlatformStore(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.store.close)
        self.db = self.store._conn
        with self.store._tx():
            self.db.execute("INSERT INTO actors(id,handle,created_at) VALUES(1,'alice',0)")
            self.db.execute("""
                INSERT INTO tasks(id,desk,status,depends_on_json,visibility,module,file,statement,statement_sha256,
                                  opened_at,created_at,updated_at)
                VALUES('task','goldbach','open','[]','public','M','M.lean','statement','digest',0,0,0)
            """)

    def add_submissions(self, *entries):
        with self.store._tx():
            self.db.executemany("""
                INSERT INTO submissions(id,created_at,state,desk,task_id,kind,module,entry_file,actor_id,handle,
                                        bundle_sha256,file_count,total_bytes,files_json)
                VALUES(?,?,?,'goldbach','task','prove','M','M.lean',1,'alice','sha',1,1,'[]')
            """, entries)

    def read(self, period="24h", *, role="publish", view="dashboard"):
        with patch("time.time", return_value=NOW):
            return console.overview(self.store, {"scopes": [role]}, period, view=view)

    def test_midnight_boundaries_and_tied_recent_items(self):
        for period, count, step in (("24h", 24, 3600), ("7d", 7, 86400), ("30d", 30, 86400)):
            with self.subTest(period=period):
                start = NOW - (count - 1) * step
                with self.store._tx():
                    self.db.execute("DELETE FROM submissions")
                self.add_submissions(
                    ("old", start - 1, "accepted"), ("first", start, "accepted"),
                    ("last", start + step - 1, "running"), ("next", start + step, "accepted"),
                    ("a", NOW, "accepted"), ("b", NOW, "rejected"), ("future", NOW + 1, "accepted"),
                )
                dashboard = self.read(period)
                self.assertEqual([row["id"] for row in dashboard["recent"]], ["future", "b", "a", "next", "last"])
                trend = dashboard["trend"]
                self.assertEqual([row["ts"] for row in trend], list(range(start, NOW + 1, step)))
                self.assertEqual([(r["total"], r["accepted"]) for r in trend],
                                 [(2, 1), (1, 1)] + [(0, 0)] * (count - 3) + [(2, 1)])
                full = self.read(period, view="")
                self.assertEqual(full["trend"], trend)
                self.assertNotIn("recent", full)

    def test_empty_sections_preserve_counts_and_recheck_desk_visibility(self):
        with self.store._tx():
            self.db.execute("""
                INSERT INTO jobs(id,kind,desk,target_id,created_at,payload_json)
                VALUES('assembly','assembly','goldbach','other',0,'{}')
            """)
        empty = self.read()
        self.assertEqual(empty["jobs"], {"queued": 1, "running": 0})
        self.assertEqual(empty["recent"], [])
        self.assertFalse(any(row["total"] for row in empty["trend"]))
        self.add_submissions(("old", NOW - 40 * 86400, "running"))
        old = self.read()
        self.assertEqual(old["trend"], empty["trend"])
        self.assertEqual(old["recent"][0]["id"], "old")
        self.assertEqual(old["submissions"]["running"], 1)
        self.add_submissions(("new", NOW, "accepted"))
        with self.store._tx():
            self.db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            self.db.execute("UPDATE tasks SET desk='erdos' WHERE id='task'")
        for role in ("publish", "admin", "publish"):
            data = self.read(role=role)
            self.assertEqual(len(data["recent"]), 2 if role == "admin" else 0)
            self.assertEqual(data["trend"][-1]["accepted"], int(role == "admin"))
            self.assertEqual(data["submissions"]["running"], int(role == "admin"))

    def test_one_read_for_queue_recent_and_trend(self):
        self.add_submissions(*[(str(i), NOW - i * 3600, "accepted") for i in range(8)])
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            dashboard = self.read()
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(len(dashboard["recent"]), 5)
        self.assertEqual(sum(r["total"] for r in dashboard["trend"]), 8)
        self.assertEqual(sum(sql.lower().count("from submissions") for sql in statements), 1)


if __name__ == "__main__":
    unittest.main()
