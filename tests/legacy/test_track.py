"""Run with python -m unittest tests.legacy.test_track -v (Python 3.11+ and OpenSSL)."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from http.client import HTTPSConnection

from tests.legacy.test_desk_scale import DeskServerTestCase


class LinkClickTrackingTest(DeskServerTestCase):
    def raw(self, method, path, payload=None):
        with closing(HTTPSConnection("127.0.0.1", self.port, timeout=45, context=self.context)) as conn:
            conn.request(method, path, body=payload, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body

    def clicks(self):
        return self.request("/api/track")["clicks"]

    def restart_server(self):
        self.stop_server()
        launcher = """
from server import Server, Handler

class FixtureHandler(Handler):
    def log_request(self, *args):
        pass

with Server(('127.0.0.1', 0), FixtureHandler) as server:
    print(server.server_port, flush=True)
    server.serve_forever()
"""
        self.server = subprocess.Popen(
            [sys.executable, "-B", "-c", launcher], cwd=self.folder,
            env={**os.environ, "CREDENTIALS_DIRECTORY": str(self.folder), "STATE_DIRECTORY": str(self.folder)},
            stdout=subprocess.PIPE, text=True,
        )
        self.port = int(self.server.stdout.readline())

    def test_initial_counts_are_zero_and_never_cached(self):
        status, headers, body = self.raw("GET", "/api/track")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        clicks = json.loads(body)["clicks"]
        self.assertEqual(clicks["zhihu-question"], 0)
        for key in ("zhihu-outbound", "github-outbound", "community-qr-open", "copy-home-prompt", "copy-lemma-prompt", "share-card-export", "js-error"):
            self.assertEqual(clicks[key], 0)

    def test_zhihu_outbound_records_each_destination(self):
        for _ in range(2):
            self.assertEqual(self.request("/api/track", {"key": "zhihu-outbound", "target": "zhihu.com/question/1"}), {"ok": True})
        self.assertEqual(self.request("/api/track", {"key": "zhihu-outbound", "target": "zhihu.com/people/cg-22-2"}), {"ok": True})
        self.assertEqual(self.request("/api/track", {"key": "zhihu-outbound"}), {"ok": True})
        payload = self.request("/api/track")
        self.assertEqual(payload["clicks"]["zhihu-outbound"], 4)
        self.assertEqual(payload["targets"]["zhihu-outbound"], [
            {"target": "zhihu.com/question/1", "total": 2},
            {"target": "zhihu.com/people/cg-22-2", "total": 1},
        ])
        daily = self.request("/api/track?days=7")
        self.assertEqual(sum(sum(day.values()) for day in daily["daily_targets"]["zhihu-outbound"].values()), 3)

    def test_invalid_targets_are_rejected(self):
        before = self.request("/api/track")
        for target in ("", "https://zhihu.com/x", "a b", "x?y=1", "x#y", "a" * 401, 5, ["a"]):
            self.request("/api/track", {"key": "zhihu-outbound", "target": target}, expected=400)
        self.assertEqual(self.request("/api/track"), before)

    def test_valid_key_accumulates(self):
        self.assertEqual(self.request("/api/track", {"key": "zhihu-question"}), {"ok": True})
        self.assertEqual(self.clicks()["zhihu-question"], 1)
        for _ in range(2):
            self.assertEqual(self.request("/api/track", {"key": "zhihu-question"}), {"ok": True})
        self.assertEqual(self.clicks()["zhihu-question"], 3)
        self.assertEqual(self.request("/api/track", {"key": "copy-home-prompt"}), {"ok": True})
        daily_resp = self.request("/api/track?days=7")
        self.assertEqual(daily_resp["clicks"]["copy-home-prompt"], 1)
        self.assertGreaterEqual(len(daily_resp["daily"]), 1)
        self.assertEqual(daily_resp["daily"][0]["clicks"]["zhihu-question"], 3)
        self.assertEqual(daily_resp["daily"][0]["clicks"]["copy-home-prompt"], 1)

    def test_unknown_or_malformed_keys_are_rejected(self):
        before = self.clicks()
        for body in ({"key": "other"}, {}, {"key": 5}, {"key": ["zhihu-question"]}, {"key": None}):
            self.request("/api/track", body, expected=400)
        self.assertEqual(self.clicks(), before)

    def test_non_json_body_is_rejected(self):
        before = self.clicks()
        for payload in (b"", b"not json", b'["zhihu-question"]', b'"zhihu-question"', b"null", b"7"):
            status, _, _ = self.raw("POST", "/api/track", payload)
            self.assertEqual(status, 400, payload)
        self.assertEqual(self.clicks(), before)

    def test_oversized_body_is_rejected(self):
        before = self.clicks()
        payload = json.dumps({"key": "zhihu-question", "pad": "x" * 1100}).encode()
        self.assertGreater(len(payload), 1024)
        status, _, _ = self.raw("POST", "/api/track", payload)
        self.assertEqual(status, 413)
        self.assertEqual(self.clicks(), before)

    def test_counts_survive_a_restart(self):
        for _ in range(3):
            self.request("/api/track", {"key": "zhihu-question"})
        self.assertEqual(self.clicks()["zhihu-question"], 3)
        self.restart_server()
        self.assertEqual(self.clicks()["zhihu-question"], 3)
        with closing(sqlite3.connect(self.folder / "link-clicks.sqlite3")) as conn:
            self.assertEqual([row[1] for row in conn.execute("PRAGMA table_info(link_clicks)")], ["key", "total"])
            self.assertEqual(conn.execute("SELECT key, total FROM link_clicks").fetchall(), [("zhihu-question", 3)])
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")


if __name__ == "__main__":
    unittest.main()
