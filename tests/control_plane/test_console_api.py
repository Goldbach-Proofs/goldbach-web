"""Console reads use disposable platform and three-database workspaces."""

import json
from contextlib import closing
import os
from pathlib import Path
import tempfile
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from deploy.web.control_plane import console, operations_settings
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk.workbench import online_counts

from tests.support import postgres as pg
from tests.support.http_site import ThreeDatabaseHTTPFixture
from tests.support.handler import FakeHandler, console_request as request
from tests.support.sqlite import bootstrap, raw_copy


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = PlatformStore(root)
        self.router = ControlPlane(self.store, public_origin="http://localhost", start_ci_v4_dispatcher=False)
        self.addCleanup(self.router.close)
        self.admin = self.store.issue_token("admin", ["admin"])["token"]
        self.member = self.store.issue_token("member", ["publish"])["token"]

    def test_all_reads_enforce_live_management_scopes(self):
        worker = self.store.issue_token("worker", ["submit", "worker", "priority_queue"])["token"]
        expired = self.store.issue_token("expired", ["admin"], ttl_seconds=-5)["token"]
        for path in ("session", "overview", "overview?view=dashboard", "overview?view=progress", "dispatch?view=active",
                     "dispatch", "submissions", "audit", "jobs", "records?kind=bans", "services",
                     "/api/v1/routes?view=console", "/api/v1/tasks?view=console"):
            with self.subTest(path=path):
                request(self.router, path, status=401)
                request(self.router, path, worker, 403)
                request(self.router, path, expired, 401)
        for path in ("audit", "records?kind=points", "services"):
            request(self.router, path, self.member, 403)
        actor = request(self.router, "session", self.member)
        self.assertFalse(actor["is_admin"])
        self.assertFalse(actor["can_manage_tokens"])
        self.store.update_token_scopes(actor["token_id"], ["submit"])
        request(self.router, "overview", self.member, 403)
        request(self.router, "dispatch", self.member, 403)
        self.store.revoke_token(actor["token_id"])
        request(self.router, "session", self.member, 401)

    def test_session_tracks_token_management_policy(self):
        with patch.dict(os.environ, WEB_ENV="staging"):
            # Staging uses Authorization for the outer HTTP Basic gate.
            handler = FakeHandler("GET", "/api/v1/console/session")
            handler.headers.update({"Authorization": "Basic test", "X-Goldbach-Token": self.admin})
            self.router.handle_request(handler, "GET")
            self.assertEqual(handler.status, 200)
            admin = handler.json()
        self.assertEqual(admin["environment"], "staging")
        self.assertTrue(admin["is_admin"])
        self.assertTrue(admin["can_manage_tokens"])
        root = self.store.issue_token("owner", ["super_admin"])["token"]
        self.assertFalse(request(self.router, "session", self.admin)["can_manage_tokens"])
        owner = request(self.router, "session", root)
        self.assertTrue(owner["can_manage_tokens"])
        self.assertNotIn(root, json.dumps(owner))
        self.assertNotIn("token_hash", owner)
        request(self.router, "audit", root)
        request(self.router, "session?token=" + root, status=401)

    def seed(self, now):
        with self.store._tx():
            db = self.store._conn
            db.execute("UPDATE desks SET visibility='deleted' WHERE slug='legendre'")
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            db.executemany("""
                INSERT INTO tasks(id,desk,status,depends_on_json,visibility,module,file,statement,statement_sha256,
                                  opened_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,'statement','digest',0,0,0)
            """, [
                (key, desk, state, json.dumps(deps), vis, key, key)
                for key, desk, state, deps, vis in (
                    ("proof", "goldbach", "proved", [], "public"),
                    ("open", "goldbach", "open", ["proof"], "public"),
                    ("blocked", "goldbach", "open", ["open"], "public"),
                    ("secret", "goldbach", "open", [], "reserve"),
                    ("hidden", "erdos", "open", [], "public"),
                    ("removed", "legendre", "open", [], "public"),
                )
            ])
            db.execute("""
                INSERT INTO task_hard_flags(task_id,desk,status,reason_short,flagger_identity,flagger_handle,model,created_at)
                VALUES ('open','goldbach','pending_review','note','uid:1','test','model',0)
            """)
            db.execute("""
                INSERT INTO routes(desk,id,title_zh,title_en,status,created_at)
                VALUES('goldbach','new','zh','en','pending',0)
            """)
            db.executemany("""
                INSERT INTO submissions(id,desk,task_id,state,created_at,kind,module,entry_file,actor_id,handle,
                                        bundle_sha256,file_count,total_bytes,files_json,diagnostic)
                VALUES(?,?,?,?,?,'prove','module','file',1,'Alice','sha',1,1,'[]','do not expose')
            """, [
                ("a", "goldbach", "open", "accepted", now - 1),
                ("b", "goldbach", "open", "running", now - 1),
                ("c", "goldbach", "open", "rejected", now - 8 * 86400),
                ("d", "goldbach", "secret", "queued", now),
                ("e", "goldbach", "hidden", "queued", now),
                ("f", "erdos", "open", "queued", now),
            ])
            db.executemany("""
                INSERT INTO jobs(id,target_id,desk,created_at,kind,payload_json,ci_backend,lease_token)
                VALUES(?,?,?,?,'verify','{}','v4','do not expose')
            """, [("old", "b", "goldbach", 0), ("latest", "b", "goldbach", 1), ("private", "f", "erdos", 2)])

    def test_dispatch_returns_scoped_queue_and_worker_roster(self):
        now = 1_800_123_456
        self.seed(now)
        with self.store._tx():
            db = self.store._conn
            db.execute("INSERT INTO workers(worker_id,actor_id,last_seen_at) VALUES('node-a',1,?)", (now,))
            db.execute("UPDATE jobs SET ci_v4_next_retry_at=? WHERE id='old'", (now + 60,))
            db.execute("UPDATE jobs SET ci_v4_dispatched_at=? WHERE id='private'", (now,))
        # Alternate scopes to exercise both cached views and their isolation.
        with patch("time.time", return_value=now):
            for token in (self.member, self.admin, self.member):
                with self.subTest(public_only=token == self.member):
                    data = request(self.router, "dispatch", token)
                    public = token == self.member
                    self.assertIs(data["public_only"], public)
                    self.assertEqual(data["workers"], self.store.list_workers())
                    self.assertEqual(data["workers_online"], 1)
                    self.assertEqual(data["jobs"], {"queued": 2 if public else 3})
                    self.assertEqual(data["ci_v4_inflight"], 2 if public else 3)
                    self.assertEqual(data["ci_queue"], {
                        "v3_queued": 0, "v3_running": 0, "v4_ready": 1,
                        "v4_retry": 1, "v4_dispatched": 0 if public else 1, "v4_running": 0,
                    })
                    self.assertNotIn("do not expose", json.dumps(data))

    def test_active_dispatch_groups_creation_times_with_scoped_totals(self):
        now = 1_800_123_456
        self.seed(now)
        with self.store._tx():
            db = self.store._conn
            db.execute("""INSERT INTO workers(worker_id, actor_id, capabilities_json, last_seen_at, meta_json)
                          VALUES('node-a', 1, '["lean"]', ?, '{"do not expose": true}')""", (now - 180,))
            db.execute("UPDATE jobs SET created_at=?", (now - 3600,))
            db.execute("UPDATE jobs SET ci_v4_next_retry_at=? WHERE id='old'", (now + 1,))
            db.execute("UPDATE jobs SET created_at=?,ci_v4_dispatched_at=? WHERE id='private'",
                       (now - 86400, now))
            db.executemany("""INSERT INTO jobs(id,kind,desk,target_id,payload_json,ci_backend,state,created_at)
                              VALUES(?,'assembly','goldbach','a','{}',?,?,?)""", [
                ("young", "v4", "queued", now - 3599),
                ("day", "v4", "queued", now - 86400),
                ("old-running", "v4", "running", now - 86399),
                ("historic", "v4", "completed", 1),
                ("legacy", "v3", "running", now - 90000),
            ])
            db.execute("""UPDATE jobs SET kind='check_statement',ci_v4_subresults_json='{}'
                          WHERE id='old-running'""")
        with patch("time.time", return_value=now):
            for token in (self.member, self.admin, self.member):
                expected = request(self.router, "dispatch", token)
                with patch.object(self.store, "overview", side_effect=AssertionError("full overview")):
                    live = request(self.router, "dispatch?view=active", token)
                for key in ("ci_queue", "ci_v3_inflight", "ci_v4_inflight", "public_only"):
                    self.assertEqual(live[key], expected[key])
                self.assertEqual(live["jobs"], {"queued": 4 if token == self.member else 5, "running": 2})
                ages = live["job_ages"]
                self.assertEqual(ages["v4_ready"], {
                    "oldest_created_at": now - 86400, "under_1h": 1, "from_1h_to_24h": 1, "at_least_24h": 1,
                })
                self.assertEqual("v4_dispatched" in ages, token == self.admin)
                self.assertEqual(ages["v4_running"]["from_1h_to_24h"], 1)
                self.assertEqual(ages["v3_running"]["at_least_24h"], 1)
                self.assertEqual(live["pending_statement_batches"], 1)
                self.assertEqual(live["workers"][0]["capabilities"], ["lean"])
                self.assertTrue(live["workers"][0]["online"])
                self.assertNotIn("do not expose", json.dumps(live))
        with patch("time.time", return_value=now + 1):
            live = request(self.router, "dispatch?view=active", self.member)
            self.assertEqual(live["ci_queue"]["v4_retry"], 0)
            self.assertFalse(live["workers"][0]["online"])
            self.assertEqual(live["job_ages"]["v4_ready"]["under_1h"], 0)
        request(self.router, "dispatch?view=unknown", self.member, 400)

    def test_scope_aware_counts_and_dense_trends(self):
        now = 1_800_123_456
        self.seed(now)
        with patch("time.time", return_value=now):
            for period, count, step in (("24h", 24, 3600), ("7d", 7, 86400), ("30d", 30, 86400)):
                data = request(self.router, "overview?range=" + period, self.member)
                trend = data["trend"]
                self.assertEqual(len(trend), count)
                self.assertEqual((trend[0]["ts"] + 8 * 3600) % step, 0)
                self.assertEqual(trend[-1]["ts"] - trend[0]["ts"], step * (count - 1))
                self.assertEqual(trend[-1]["total"], 2)
                self.assertEqual(trend[-1]["accepted"], 1)
                self.assertEqual(sum(r["total"] for r in trend), 3 if period == "30d" else 2)
            admin = request(self.router, "overview", self.admin)
        self.assertEqual(admin["trend"][-1]["total"], 5)
        self.assertEqual(admin["jobs"]["queued"], 3)
        self.assertEqual(data["jobs"]["queued"], 2)
        self.assertEqual(data["tasks"]["open"], 4)
        desks = {desk["slug"]: desk for desk in data["desks"]}
        self.assertNotIn("legendre", desks)
        self.assertEqual(desks["goldbach"]["ready"], 2)
        self.assertEqual(desks["goldbach"]["total"], 4)
        self.assertEqual(desks["erdos"]["visibility"], "reserve")
        self.assertEqual((data["pending_flags"], data["pending_routes"]), (1, 1))
        # Global public overview must not pick up the console's reserve counts.
        self.assertEqual(self.store.overview(public_only=True)["tasks"]["open"], 2)

    def test_dashboard_and_progress_match_scoped_reads_without_caching_rows(self):
        now = 1_800_123_456
        self.seed(now)
        fields = ("id", "task_id", "handle", "state", "created_at")
        progress_keys = ("tasks", "desks", "pending_flags", "pending_routes", "generated_at")
        owner = self.store.issue_token("owner", ["super_admin"])["token"]
        with patch("time.time", return_value=now):
            for token in (self.member, self.admin, owner, self.member):
                with self.subTest(public=token == self.member):
                    full = request(self.router, "overview?range=7d", token)
                    self.assertNotIn("recent", full)
                    self.assertIn("ci_queue", full)
                    page = request(self.router, "submissions?limit=5", token)["submissions"]
                    # The two targeted reads bypass even a warm summary cache.
                    with patch.object(self.store, "overview", side_effect=AssertionError):
                        dashboard = request(self.router, "overview?view=dashboard&range=7d", token)
                        progress = request(self.router, "overview?view=progress", token)
                    self.assertEqual(progress, {k: full[k] for k in progress_keys})
                    self.assertEqual(dashboard, {
                        **progress, "trend": full["trend"], "range": "7d",
                        "jobs": {k: full["jobs"].get(k, 0) for k in ("queued", "running")},
                        "submissions": {"running": full["submissions"].get("running", 0)},
                        "recent": [{k: row[k] for k in fields} for row in page],
                    })
                    self.assertNotIn("do not expose", json.dumps(dashboard))
                    self.assertNotIn("recent", json.dumps(self.store._overview_cache))

    def test_dashboard_rechecks_sparse_visibility_scopes_and_revocation(self):
        now = 1_800_123_456
        self.seed(now)
        path = "overview?view=dashboard"
        with self.store._tx():
            db = self.store._conn
            db.executemany("""
                INSERT INTO submissions(id,desk,task_id,state,created_at,kind,module,entry_file,actor_id,handle,
                                        bundle_sha256,file_count,total_bytes,files_json)
                VALUES(?,'erdos','open','running',?,'prove','module','file',1,'private','sha',1,1,'[]')
            """, [("extra-" + str(i), now) for i in range(10)])
            db.execute("UPDATE jobs SET state='running' WHERE id='latest'")
            db.execute("""
                INSERT INTO jobs(id,target_id,kind,desk,created_at,payload_json)
                VALUES('assembly','missing','assembly','goldbach',10,'{}')
            """)
        actor = request(self.router, "session", self.admin)
        admin = request(self.router, path, self.admin)
        self.assertEqual(len(admin["recent"]), 5)
        self.assertEqual(admin["submissions"]["running"], 11)
        self.store.update_token_scopes(actor["token_id"], ["publish"])
        member = request(self.router, path, self.admin)
        self.assertEqual([row["id"] for row in member["recent"]], ["b", "a", "c"])
        self.assertEqual(member["jobs"], {"running": 1, "queued": 2})
        self.assertEqual(member["submissions"]["running"], 1)
        with self.store._tx():
            db.execute("UPDATE tasks SET desk='erdos' WHERE id='open'")
        hidden = request(self.router, path, self.admin)
        self.assertEqual(hidden["recent"], [])
        self.assertEqual(hidden["jobs"], {"running": 0, "queued": 1})
        self.assertEqual(hidden["submissions"]["running"], 0)
        self.store.revoke_token(actor["token_id"])
        request(self.router, path, self.admin, 401)
        request(self.router, "overview?view=progress", self.admin, 401)

    def test_research_views_match_visible_desk_options_and_existing_filters(self):
        self.seed(1_800_123_456)
        with self.store._tx():
            self.store._conn.executemany("""
                INSERT INTO routes(desk,id,title_zh,title_en,status,created_at)
                VALUES(?,'other','zh','en','pending',1)
            """, [("erdos",), ("legendre",)])
        paths = {
            "routes": "/api/v1/routes?status=all",
            "tasks": "/api/v1/tasks?visibility=all&status=all&limit=20",
        }
        fields = ("slug", "title_zh", "title_en", "visibility")
        owner = self.store.issue_token("owner", ["super_admin"])["token"]
        for token in (self.admin, self.member, owner):
            rows = request(self.router, "/api/v1/desks?include_hidden=1", token)["desks"]
            options = [{k: row[k] for k in fields} for row in rows]
            slugs = {d["slug"] for d in options}
            self.assertIn("erdos", slugs)
            self.assertEqual("legendre" in slugs, token != self.member)
            for key, path in paths.items():
                with self.subTest(key=key, public=token == self.member):
                    full = request(self.router, path, token)
                    self.assertNotIn("desks", full)
                    with patch.object(self.store, "list_desks", side_effect=AssertionError):
                        data = request(self.router, path + "&view=console", token)
                    allowed = [r for r in full[key] if r["desk"] in slugs]
                    self.assertEqual(data, {**full, key: allowed, "desks": options})
                    self.assertIn("erdos", {r["desk"] for r in data[key]})
                    self.assertEqual(any(r["desk"] == "legendre" for r in data[key]), token != self.member)
        path = paths["tasks"] + "&desk=goldbach&q=open&ready_only=1&summary=1"
        filtered = request(self.router, path + "&view=console", self.member)
        self.assertEqual([t["id"] for t in filtered["tasks"]], ["open"])
        self.assertEqual(filtered["tasks"], request(self.router, path, self.member)["tasks"])
        self.assertTrue(filtered["desks"])
        empty = request(self.router, path + "&view=console&offset=20", self.member)
        self.assertEqual(empty["tasks"], [])
        self.assertEqual(empty["desks"], filtered["desks"])

    def test_research_views_recheck_roles_on_every_read(self):
        self.seed(1_800_123_456)
        actor = request(self.router, "session", self.admin)
        paths = ("/api/v1/tasks?view=console&visibility=all", "/api/v1/routes?status=all&view=console")
        for path in paths:
            self.assertIn("legendre", {d["slug"] for d in request(self.router, path, self.admin)["desks"]})
        self.store.update_token_scopes(actor["token_id"], ["publish"])
        for path in paths:
            self.assertNotIn("legendre", {d["slug"] for d in request(self.router, path, self.admin)["desks"]})
        self.store.revoke_token(actor["token_id"])
        for path in paths:
            request(self.router, path, self.admin, 401)

    def test_progress_uses_global_prerequisites_but_counts_only_visible_tasks(self):
        self.seed(1_800_123_456)
        with self.store._tx():
            db = self.store._conn
            db.execute("UPDATE tasks SET status='proved' WHERE id='removed'")
            db.executemany("""
                INSERT INTO tasks(id,desk,status,depends_on_json,visibility,module,file,statement,statement_sha256,
                                  opened_at,created_at,updated_at)
                VALUES (?,'goldbach',?,?,?,?,?,'statement','digest',0,0,0)
            """, [
                (key, state, json.dumps(deps), vis, key, key)
                for key, state, deps, vis in (
                    ("dep-refuted", "refuted", [], "public"),
                    ("ref-blocked", "open", ["proof", "dep-refuted"], "public"),
                    ("missing", "open", ["undefined"], "public"),
                    ("ready1", "open", ["proof", "removed"], "public"),
                    ("ready2", "open", ["proof", "removed"], "reserve"),
                    ("invisible", "open", [], "deleted"),
                )
            ])
        page = request(self.router, "overview", self.member)
        desks = {desk["slug"]: desk for desk in page["desks"]}
        self.assertEqual(desks["goldbach"]["ready"], 4)
        self.assertEqual(desks["goldbach"]["open"], 7)
        self.assertEqual(desks["goldbach"]["refuted"], 1)
        self.assertNotIn("legendre", desks)
        with self.store._tx():
            db.execute("UPDATE tasks SET status='refuted' WHERE id='removed'")
        changed = request(self.router, "overview", self.member)
        self.assertEqual(next(d for d in changed["desks"] if d["slug"] == "goldbach")["ready"], 2)

    def test_pages_count_and_select_in_one_statement_with_exact_empty_totals(self):
        self.seed(1_800_123_456)
        for api, total in ((console.submissions, 3), (console.jobs, 2)):
            with self.subTest(api=api.__name__):
                actor = {"scopes": ["publish"]}
                statements = []
                self.store._conn.set_trace_callback(statements.append)
                try:
                    page = api(self.store, actor, {"limit": "1"}.get)
                finally:
                    self.store._conn.set_trace_callback(None)
                self.assertEqual(len(statements), 1)
                self.assertEqual(page["total"], total)
                self.assertNotIn("match_count", page[api.__name__][0])
                empty = api(self.store, actor, {"offset": str(total)}.get)
                self.assertEqual(empty["total"], total)
                self.assertEqual(empty[api.__name__], [])
                self.assertEqual(api(self.store, actor, {"desk": "unknown"}.get)["total"], 0)

    def test_paginated_submissions_respect_original_and_current_desk(self):
        self.seed(1_800_123_456)
        rows = request(self.router, "submissions?limit=1&offset=1", self.member)
        self.assertEqual(rows["total"], 3)
        self.assertEqual([s["id"] for s in rows["submissions"]], ["a"])
        page = request(self.router, "submissions?state=running&desk=goldbach&handle=alice&task_id=open", self.member)
        self.assertEqual(page["total"], 1)
        latest = page["submissions"][0]
        self.assertEqual((latest["job_id"], latest["ci_backend"]), ("latest", "v4"))
        self.assertNotIn("do not expose", json.dumps(page))
        self.assertEqual(request(self.router, "submissions?state=queued", self.member)["total"], 0)
        self.assertEqual(request(self.router, "submissions?state=queued", self.admin)["total"], 3)

    def test_jobs_match_operator_visibility_and_omit_sensitive_fields(self):
        self.seed(1_800_123_456)
        rows = request(self.router, "jobs?state=active&limit=1&ci_backend=v4&kind=verify", self.member)
        self.assertEqual(rows["total"], 2)
        self.assertEqual([j["id"] for j in rows["jobs"]], ["latest"])
        self.assertNotIn("lease_token", rows["jobs"][0])
        self.assertNotIn("payload_json", rows["jobs"][0])
        self.assertEqual(request(self.router, "jobs?desk=erdos", self.member)["total"], 0)
        self.assertEqual(request(self.router, "jobs?desk=erdos", self.admin)["total"], 1)

    def test_job_point_and_scan_visibility_match_and_recheck_after_moves(self):
        self.seed(1_800_123_456)
        with self.store._tx():
            self.store._conn.executemany("""
                INSERT INTO jobs(id,target_id,kind,desk,created_at,payload_json) VALUES(?,?,?,?,10,'{}')
            """, [
                ("hidden-desk", "b", "verify", "erdos"),
                ("hidden-source", "f", "verify", "goldbach"),
                ("missing-target", "missing", "verify", "goldbach"),
                ("assembly", "missing", "assembly", "goldbach"),
            ])
        def visible(filters=""):
            return [row["id"] for row in request(self.router, "jobs?" + filters, self.member)["jobs"]]
        self.assertEqual(visible(), ["assembly", "latest", "old"])
        self.assertEqual(visible("state=active"), visible())
        self.assertEqual(visible("id=hidden-desk"), [])
        self.assertEqual(visible("id=hidden-source"), [])
        submission = request(self.router, "submissions?state=running", self.member)["submissions"][0]
        self.assertEqual(submission["job_id"], "latest")
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET desk='erdos' WHERE id='open'")
        self.assertEqual(visible(), ["assembly"])
        self.assertEqual(visible("id=latest"), [])
        self.assertEqual(request(self.router, "submissions?task_id=open", self.member)["total"], 0)

    def test_audit_has_bounded_filters_and_no_detail_payloads(self):
        with self.store._tx():
            self.store._audit_locked("task.close", "Alice", "L-1", {"secret": self.admin})
            self.store._audit_locked("task.close", "Alice", "L-2", {"note": "private note"})
            self.store._audit_locked("task.delete", "Bob", self.admin)
        page = request(self.router, "audit?action=task.close&q=ALICE&limit=1&offset=1", self.admin)
        self.assertEqual(page["total"], 2)
        self.assertEqual([e["target"] for e in page["events"]], ["L-1"])
        self.assertIn("task.delete", page["actions"])
        everything = json.dumps(request(self.router, "audit", self.admin))
        for secret in (self.admin, "detail_json", "private note"):
            self.assertNotIn(secret, everything)
        for q in ("%", "private note", "' OR 1=1 --"):
            self.assertEqual(request(self.router, "audit?" + urlencode({"q": q}), self.admin)["total"], 0)

    def test_audit_totals_cover_actions_beyond_the_selector_limit(self):
        with self.store._tx():
            for n in range(210):
                self.store._audit_locked(f"test.{n:03d}", "Alice", f"L-{n}")
            self.store._audit_locked("test.209", "Bob", "L-extra")
        page = request(self.router, "audit?action=test.209&q=alice", self.admin)
        self.assertEqual(len(page["actions"]), 200)
        self.assertNotIn("test.209", page["actions"])
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["events"][0]["target"], "L-209")
        empty = request(self.router, "audit?action=test.209&offset=2", self.admin)
        self.assertEqual((empty["total"], empty["events"]), (2, []))

    def test_invalid_inputs(self):
        for query in ("overview?range=12h", "overview?view=other", "overview?view=progress&range=12h",
                      "audit?limit=101", "audit?offset=-1", "audit?q=%00",
                      "submissions?state=bogus", "submissions?offset=cat", "submissions?limit=0"):
            request(self.router, query, self.admin, 400)

    def test_admin_token_issue_and_scope_update_reject_malformed_payloads(self):
        def post(path: str, body: dict):
            h = FakeHandler("POST", path, body, token=self.admin)
            self.router.handle_request(h, "POST")
            return h.status, h.json()

        for bad_body in (
            {"handle": "alice", "scopes": "admin"},
            {"handle": "alice", "scopes": []},
            {"handle": "alice", "scopes": [123]},
            {"handle": "alice", "scopes": ["submit"], "ttl_seconds": "abc"},
            {"handle": "alice", "scopes": ["submit"], "ttl_seconds": 0},
            {"handle": "alice", "scopes": ["submit"], "ttl_seconds": -60},
            {"handle": "alice", "scopes": ["submit"], "ttl_seconds": True},
            {"handle": 123, "scopes": ["submit"]},
            {"handle": "alice", "scopes": ["submit"], "label": ["not-a-str"]},
        ):
            with self.subTest(bad_body=bad_body):
                st, payload = post("/api/v1/admin/tokens", bad_body)
                self.assertEqual(st, 400, payload)

        st, created = post("/api/v1/admin/tokens", {"handle": "alice", "scopes": ["submit"], "ttl_seconds": 3600})
        self.assertEqual(st, 201, created)
        tok_id = created["token_id"]
        st, bad_upd = post(f"/api/v1/admin/tokens/{tok_id}/scopes", {"scopes": [123]})
        self.assertEqual(st, 400, bad_upd)
        self.assertEqual(bad_upd["error"], "invalid_scopes")


class ThreeDatabaseConsoleTests(unittest.TestCase):
    def test_workbench_uses_one_read_and_only_counts_mounted_active_pairs(self):
        from deploy.desk import Desk, WORKBENCH_WINDOW
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        now = 4000
        raw_copy(work)
        with closing(sqlite3.connect(work / "goldbach.sqlite3")) as db, db:
            # "old" is a real lease on both desks. A session must use the
            # handle from its own desk, and stale/expired sessions must not count.
            db.execute("UPDATE goldbach_leases SET handle='Bob' WHERE desk='erdos'")
            db.executemany("""
                INSERT INTO goldbach_leases(desk,lease_seq,token_hash,gap,statement_sha256,handle,ip_key,
                                            claimed_at,expires_at,absolute_expires_at,submitted_at,finished_at,released_at)
                VALUES('goldbach',?,?,'g','sha-g','A','ip',0,?,8000,?,?,?)
            """, [(21, "second", 8000, None, None, None), (22, "expired", now, None, None, None),
                  (23, "stale", 8000, None, None, None), (24, "submitted", 8000, 1, None, None),
                  (25, "finished", 8000, None, 1, None), (26, "released", 8000, None, None, 1)])
            db.executemany("INSERT INTO workbench_sessions VALUES(?,?,?,?)", [
                ("goldbach", "old", "one", now),
                ("goldbach", "second", "two", now - WORKBENCH_WINDOW + 1),
                ("erdos", "old", "three", now),
                ("goldbach", "stale", "stale", now - WORKBENCH_WINDOW),
                *(("goldbach", k, k, now) for k in ("expired", "submitted", "finished", "released")),
            ])
        bootstrap(work)
        desks = {k: Desk.from_three_db(work, [], b"test", slug=k) for k in ("goldbach", "erdos")}
        core = desks["goldbach"].three_db_lifecycle
        with patch.object(core, "_db", wraps=core._db) as opened:
            self.assertEqual(online_counts(desks, now), (3, 2))
            opened.assert_called_once_with(core.core_path)
        self.assertEqual(online_counts({"goldbach": desks["goldbach"]}, now), (2, 1))
        with closing(sqlite3.connect(work / "goldbach.sqlite3")) as db, db:
            db.execute("UPDATE goldbach_leases SET handle='a' WHERE desk='erdos'")
            db.execute("UPDATE workbench_sessions SET instance='one' WHERE desk='erdos'")
        self.assertEqual(online_counts(desks, now), (2, 1))
        custom = SimpleNamespace(online_workers=lambda ts: [("a", "one"), ("b", "other")])
        self.assertEqual(online_counts({**desks, "custom": custom}, now), (3, 2))
        self.assertEqual(online_counts({}, now), (0, 0))

    def test_active_sqlite_core_without_optional_flag_tables(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = root / "work"
        work.mkdir()
        raw_copy(work)
        with closing(sqlite3.connect(work / "goldbach.sqlite3")) as db, db:
            db.execute("""INSERT INTO point_adjustments (desk,id,handle,points,reason,effective_at,created_at)
                          VALUES ('goldbach',1,'abc',3,'private notes',1,1)""")
        bootstrap(work)
        store = PlatformStore(root / "vault", three_db_dir=work)
        router = ControlPlane(store, public_origin="http://localhost", start_ci_v4_dispatcher=False)
        self.addCleanup(router.close)
        token = store.issue_token("operator", ["admin"])["token"]
        self.assertEqual(request(router, "overview", token)["tasks"]["open"], 2)
        self.assertEqual(request(router, "overview?view=progress", token)["tasks"]["open"], 2)
        self.assertEqual(request(router, "overview?view=dashboard", token)["recent"], [])
        self.assertEqual(request(router, "submissions", token)["total"], 0)
        self.assertEqual(request(router, "audit?action=token.issue", token)["total"], 1)
        from deploy.desk import Desk
        desks = {name: Desk.from_three_db(work, [], b"test", slug=name) for name in ("goldbach", "erdos")}
        router.app_view = SimpleNamespace(DESKS=desks)
        points = request(router, "records?kind=points&handle=ABC", token)
        self.assertEqual(points["total"], 1)
        self.assertEqual(points["records"][0]["points"], 3)
        self.assertNotIn("private notes", json.dumps(points))
        self.assertEqual(request(router, "records?kind=points&desk=erdos", token)["total"], 0)
        with patch("deploy.web.control_plane.operations.time.time", return_value=6 * 86400 + 100):
            self.assertEqual(request(router, "operations/activity", token)["activity"]["summary"]["agents"], 0)
            report = request(router, "operations/points?ledger=desk&handle=ABC", token)
            self.assertEqual(report["net"], 3)
            self.assertEqual(report["items"][0]["kind"], "adjustment")
            self.assertNotIn("private notes", json.dumps(report))
            self.assertEqual(request(router, "operations/points?ledger=desk&desk=erdos", token)["total"], 0)
            self.assertEqual(request(router, "operations/points", token)["total"], 0)
            self.assertEqual(request(router, "operations/points?ledger=heartbeat", token)["net"], 1)
        for kind in ("proofs", "events", "strikes", "bans"):
            self.assertEqual(request(router, "records?kind=" + kind, token)["total"], 0)
        request(router, "records?kind=unknown", token, 400)
        request(router, "records?kind=points&desk=missing", token, 404)
        self.assertFalse((root / "vault" / "platform.sqlite3").exists())


@unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL test database")
class PostgresConsoleTests(pg.PostgresFixture, ThreeDatabaseHTTPFixture):
    def test_html_pv_links_postgres_login_to_the_activity_store(self):
        # Import after the HTTP fixture has initialized its local site.
        from zhihu_oauth import CANONICAL_HOSTS, COOKIE

        app = self.rt.current_app
        self.enterContext(patch.object(app.ZHIHU, "config", {"app_id": "fixture", "app_key": "fixture"}))
        with closing(app.ZHIHU._connect(write=True)) as db, db:
            profile = dict(subject="pv-fixture", name="Reader", avatar_url="", profile_url="")
            session = app.ZHIHU.session(db, "zh", profile)
            db.execute("""INSERT INTO links(subject,github_id,handle,name,avatar_url,profile_url)
                          VALUES('pv-fixture',12345,'console-reader','Reader','','')""")
        host = {"Host": sorted(CANONICAL_HOSTS)[0]}
        login = dict(host, Cookie=f"{COOKIE}={session}")
        for method, path, headers in (("GET", "/", login), ("HEAD", "/", login),
                                      ("GET", "/health", login), ("GET", "/", host)):
            self.assertEqual(self._req(method, path, headers=headers)[0], 200)
        token = app.CONTROL_PLANE.store.issue_token("console-admin", ["admin"])["token"]
        status, _, raw = self._req("GET", "/api/v1/console/operations/activity?handle=Console-Reader",
                                   headers={"X-Goldbach-Token": token})
        self.assertEqual(status, 200)
        report = json.loads(raw)["audience"]
        self.assertTrue(report["linked"])
        self.assertEqual(report["pv"], 2)
        self.assertEqual(sum(day["clients"]["observed"] for day in report["days"] if day["clients"]), 2)
        self.assertEqual(sum(day["selected"] or 0 for day in report["days"]), 1)
        self.assertNotIn(b"pv-fixture", raw)

    def test_console_reads_active_postgres_core(self):
        store = self.rt.current_app.CONTROL_PLANE.store
        tokens = {role: store.issue_token("console-" + role, [role])["token"] for role in ("admin", "publish")}

        def get(path, role="publish"):
            if not path.startswith("/"):
                path = "/api/v1/console/" + path
            status, headers, raw = self._req("GET", path, headers={"X-Goldbach-Token": tokens[role]})
            self.assertEqual(status, 200, raw)
            self.assertEqual(headers["Cache-Control"], "no-store")
            return json.loads(raw)

        self.assertEqual(get("session")["environment"], "staging")
        self.assertEqual(get("overview")["tasks"]["open"], 1)
        self.assertEqual(get("overview?view=progress")["tasks"]["open"], 1)
        self.assertEqual(get("overview?view=dashboard")["recent"], [])
        task = store.list_tasks(desk="goldbach", limit=1)["tasks"][0]
        tasks = get("/api/v1/tasks?view=console&desk=goldbach&limit=1")
        routes = get("/api/v1/routes?view=console&status=all")
        self.assertEqual(tasks["tasks"][0]["id"], task["id"])
        self.assertEqual(tasks["desks"], routes["desks"])
        self.assertIn("goldbach", {d["slug"] for d in routes["desks"]})
        self.assertEqual(get("dispatch?view=active")["job_ages"], {})
        created = store.create_submission(
            task_id=task["id"], kind="prove", actor=store.authenticate_token(tokens["publish"]),
            model="demo-model", harness="demo-tool",
            files={task["file"]: f"theorem demo : {task['statement']} := by sorry_free_proof\n".encode()},
        )
        rows = get("submissions?handle=console-publish")
        self.assertEqual(rows["total"], 1)
        self.assertEqual(rows["submissions"][0]["job_id"], created["job_id"])
        for role in tokens:
            dashboard = get("overview?view=dashboard", role)
            self.assertEqual([r["id"] for r in dashboard["recent"]], [rows["submissions"][0]["id"]])
            self.assertEqual(sum(r["total"] for r in dashboard["trend"]), 1)
        dispatch = get("dispatch")
        self.assertTrue(dispatch["public_only"])
        self.assertIn("v4_ready", dispatch["ci_queue"])
        self.assertIsInstance(dispatch["workers"], list)
        self.assertFalse(get("dispatch", "admin")["public_only"])
        active = get("dispatch?view=active")
        self.assertEqual(active["ci_queue"], dispatch["ci_queue"])
        jobs = get("jobs?id=" + created["job_id"])
        self.assertEqual(jobs["total"], 1)
        job, = jobs["jobs"]
        self.assertEqual((job["id"], job["ci_backend"], job["state"]), (created["job_id"], "v4", "queued"))
        self.assertEqual(active["job_ages"], {"v4_ready": {
            "under_1h": 1, "from_1h_to_24h": 0, "at_least_24h": 0, "oldest_created_at": job["created_at"],
        }})
        self.assertEqual(get("submissions?offset=1")["total"], 1)
        self.assertEqual(get("submissions?offset=1")["submissions"], [])
        self.assertEqual(sum(t["total"] for t in get("overview")["trend"]), 1)
        self.assertEqual(get("audit?q=token.issue", "admin")["total"], 2)
        self.assertGreaterEqual(get("jobs")["total"], 1)
        self.assertIn("donations", get("services", "admin"))
        # Fix only the HTTP report's clock. A host clock adjustment between
        # the write and the read must not move this fixture outside its window.
        clock = self.enterContext(patch("web.control_plane.operations.time"))
        clock.time.return_value = job["created_at"]
        self.assertEqual(get("operations/activity", "admin")["activity"]["summary"]["attempts"], 1)
        agent = get("operations/agent?handle=console-publish&model=demo-model&harness=demo-tool", "admin")
        self.assertEqual(agent["days"][0]["pending"], 1)
        self.assertIn("series", get("operations/load", "admin"))
        for ledger in ("platform", "desk", "heartbeat", "impact"):
            response = get("operations/points?ledger=" + ledger, "admin")
            self.assertEqual(response["total"], 0)
        cfg = get("operations/settings", "admin")
        self.assertTrue(cfg["writable"])
        operations_settings.save_settings(store, "console-admin", {
            "values": dict(cfg["values"], qps=130), "revision": cfg["revision"], "note": "test",
        })
        self.assertEqual(get("operations/settings", "admin")["values"]["qps"], 130)
        with store._tx():
            store._conn.execute("""
                INSERT INTO control_plane_settings(key,value_json,note,updated_by,updated_at)
                VALUES('impact:v1:r:sample:123',?,'goldbach:sample','impact_score',?)
            """, (json.dumps(dict(handle="console-publish", github_uid=123, numerator=10, denominator=3,
                                  credited_at=job["created_at"])), job["created_at"]))
        path = "operations/points?ledger=impact&handle=console-publish"
        clock.time.return_value = job["created_at"] - 1
        self.assertEqual(get(path, "admin")["total"], 0)
        clock.time.return_value = job["created_at"]
        reward = get(path, "admin")
        self.assertEqual(reward["generated_at"], job["created_at"])
        self.assertEqual(reward["net"], 10/3)
        self.assertEqual(reward["items"][0]["task"], "sample")
        for kind in ("points", "proofs", "events", "strikes", "bans"):
            self.assertIn("records", get("records?kind=" + kind, "admin"))
