import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zhihu_oauth as oauth
from deploy.web.governance import Governance
from deploy.web.handler_auth import AuthAndSponsorMixin
from deploy.web.handler_get import GetRoutesMixin
from deploy.web.handler_post import PostRoutesMixin


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "governance.json"
        self.config.write_text(json.dumps({
            "administrators": ["1"], "data_stewards": ["4"],
            "sources": {"mcp:fixture": {"scope": "read fixture", "approved_by": "source-owner", "expires": 200}},
        }))
        clock = patch("deploy.web.governance.time.time", return_value=100)
        clock.start()
        self.addCleanup(clock.stop)
        self.app = Governance(self.root / "governance.sqlite3", self.config)

    def test_roles_are_independent_and_revocation_persists(self):
        self.assertEqual(self.app.permissions("1"), {"manage_access"})
        self.assertEqual(self.app.permissions("4"), {"dispose_data"})
        self.assertEqual(self.app.permissions("2"), set())
        self.assertEqual(self.app.change("2", "grant", "3", "viewer", "on duty"), 403)
        self.assertEqual(self.app.change("1", "grant", "2", "operator", "on duty"), 200)
        self.assertEqual(self.app.permissions("2"), {"view", "assign", "close"})
        self.assertEqual(self.app.change("1", "grant", "2", "viewer", "read only"), 200)
        self.assertEqual(self.app.permissions("2"), {"view"})
        self.assertEqual(self.app.change("1", "revoke", "2", "", "rotation ended"), 200)
        restarted = Governance(self.app.db_path, self.config)
        self.assertEqual(restarted.permissions("2"), set())
        with closing(sqlite3.connect(self.app.db_path)) as db:
            self.assertEqual(db.execute("SELECT actor,action,target,previous,current FROM governance_audit ORDER BY id").fetchall(),
                             [("1", "grant", "2", "", "operator"), ("1", "grant", "2", "operator", "viewer"),
                              ("1", "revoke", "2", "viewer", "")])

    def test_manager_cannot_grant_privileged_roles(self):
        for role in ("manage_access", "data_steward"):
            self.assertEqual(self.app.change("1", "grant", "2", role, "not allowed"), 400)
        self.assertEqual(self.app.permissions("2"), set())

    def test_source_requires_current_approval_and_pause_survives_restart(self):
        self.assertTrue(self.app.source_enabled("mcp:fixture"))
        self.assertEqual(self.app.change("1", "resume", "mcp:unknown", "", "unknown"), 404)
        self.assertEqual(self.app.change("1", "pause", "mcp:fixture", "", "paused"), 200)
        app = Governance(self.app.db_path, self.config)
        self.assertFalse(app.source_enabled("mcp:fixture"))
        with patch("deploy.web.governance.time.time", return_value=200):
            self.assertFalse(app.source_enabled("mcp:fixture"))
            self.assertEqual(app.change("1", "resume", "mcp:fixture", "", "expired"), 404)
        self.assertEqual(app.change("1", "resume", "mcp:fixture", "", "approved"), 200)
        self.assertTrue(app.source_enabled("mcp:fixture"))
        os.unlink(self.config)
        self.assertFalse(app.source_enabled("mcp:fixture"))
        self.assertEqual(app.permissions("1"), set())

    def test_http_session_and_form_gates(self):
        identity = oauth.ZhihuOAuth(self.root / "identity.sqlite3", {"app_id": "test", "app_key": "test"})
        with closing(sqlite3.connect(identity.db)) as db, db:
            db.executemany("INSERT INTO sessions (sid,csrf,lang,expires,subject) VALUES (?,?,'zh',?,?)",
                           [(oauth.digest(token), "csrf", expires, subject) for token, expires, subject in
                            [("manager", 300, "1"), ("member", 300, "2"), ("expired", 100, "1"), ("guest", 300, None)]])
            db.execute("INSERT INTO site_admins(subject) VALUES ('2')")
        app = SimpleNamespace(ZHIHU=identity, GOVERNANCE=self.app)

        class Handler(AuthAndSponsorMixin, GetRoutesMixin, PostRoutesMixin, BaseHTTPRequestHandler):
            APP = app

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        def request(token, fields=None, *, host=None, origin=oauth.ORIGIN):
            headers = {"Host": host or next(iter(oauth.CANONICAL_HOSTS)), "Origin": origin,
                       "Cookie": f"{oauth.COOKIE}={token}", "Content-Type": "application/x-www-form-urlencoded"}
            with closing(HTTPConnection(*server.server_address, timeout=5)) as conn:
                conn.request("GET" if fields is None else "POST", "/internal/governance",
                             body=None if fields is None else urlencode(fields), headers=headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read().decode()

        for token in ("unknown", "expired", "guest"):
            self.assertEqual(request(token)[0], 401)
        self.assertEqual(request("manager", host="other.example")[0], 401)
        self.assertEqual(request("member")[0], 403)
        status, headers, body = request("manager")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn('name="csrf" value="csrf"', body)
        change = {"csrf": "csrf", "target": "2", "role": "viewer", "reason": "test", "action": "grant"}
        self.assertEqual(request("manager", change, origin="https://other.example")[0], 403)
        self.assertEqual(request("manager", {**change, "csrf": "invalid"})[0], 403)
        self.assertEqual(request("manager", change)[0], 303)
        self.assertEqual(request("member")[0], 200)
        self.assertEqual(request("member", change)[0], 403)
        self.assertEqual(request("manager", {**change, "action": "revoke"})[0], 303)
        self.assertEqual(request("member")[0], 403)
