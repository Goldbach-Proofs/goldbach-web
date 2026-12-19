import hashlib
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPSConnection
from unittest.mock import patch

from tests.legacy.test_desk_scale import DeskServerTestCase
from deploy.desk import contributor_pass
from tests.legacy import _legacy_cli_fixture as cli


class WorkbenchTests(DeskServerTestCase):
    def configure_catalogue(self, folder):
        (folder / "zhihu-oauth").write_text('{"app_id":"test","app_key":"test"}')

    def setUp(self):
        super().setUp()
        self.poll = "/api/desk/workbench-poll"
        self.stats = "/internal/workbench/online"
        with closing(sqlite3.connect(self.folder / "contributor-links.sqlite3")) as db, db:
            db.execute("INSERT INTO site_admins(subject) VALUES ('tester')")
            sid = hashlib.sha256(b"fixture-cookie").hexdigest()
            db.execute("INSERT INTO sessions(sid,csrf,lang,expires,subject) VALUES (?,?,?,?,?)",
                       (sid, "test", "en", int(time.time()) + 600, "tester"))

    def summary(self, status=200, host="www.goldbach.tech"):
        with closing(HTTPSConnection("127.0.0.1", self.port, context=self.context)) as conn:
            conn.request("GET", self.stats, headers={"Host": host,
                                                     "Cookie": "__Host-goldbach-zhihu=fixture-cookie"})
            response = conn.getresponse()
            self.assertEqual(response.status, status)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return json.load(response)

    def count(self):
        return self.summary()["online_instances"]

    def test_public_task_counts_follow_display_report_only(self):
        self.assertEqual(self.request("/api/tasks?limit=1", expected=410)["error"], "endpoint_retired")
        tasks = self.request("/api/task-page?state=available&limit=1")["gaps"]
        gap = tasks[0]["id"]
        self.assertEqual(tasks[0]["reported_users"], 0)
        auth = contributor_pass(self.secret, 123, "alice", int(time.time()) + 600)
        self.request("/api/desk/display-register", {"gap": gap}, expected=401)
        lease = self.request("/api/desk/display-register", {"gap": gap}, auth=auth)
        self.request("/api/desk/display-renew", {"lease_id": lease["lease_id"]}, auth=auth)
        self.assertEqual(self.request("/api/task?lemma=" + gap)["reported_users"], 1)
        small_res = self.request("/problems/square-packing/api/task-page?state=available&limit=1")
        small_gap = small_res["gaps"][0]["id"]
        bob_auth = contributor_pass(self.secret, 124, "bob", int(time.time()) + 600)
        small_lease = self.request("/problems/square-packing/api/desk/display-register", {"gap": small_gap}, auth=bob_auth)
        self.assertIn("lease_id", small_lease)
        self.assertEqual(self.request("/problems/square-packing/api/task?lemma=" + small_gap)["reported_users"], 1)
        page = self.request("/api/task-page?focus=" + gap)
        self.assertEqual(next(g for g in page["gaps"] if g["id"] == gap)["reported_users"], 1)
        self.assertEqual(self.count(), 0)

    def test_private_summary_requires_current_admin_session(self):
        self.summary(status=403, host="www.movan.tech")
        with closing(sqlite3.connect(self.folder / "contributor-links.sqlite3")) as db, db:
            db.execute("DELETE FROM site_admins WHERE subject='tester'")
        self.summary(status=403)
        with closing(sqlite3.connect(self.folder / "contributor-links.sqlite3")) as db, db:
            db.execute("INSERT INTO site_admins(subject) VALUES ('tester')")
            db.execute("UPDATE sessions SET expires=0")
        self.summary(status=403)

    def claim(self, i):
        result = self.request("/api/desk/claim", {"handle": f"test-{i}"},
                              ip=f"10.{i}.1.1", expected=201)
        return result["lease"]["token"]

    def test_window_dedup_and_lease_lifecycle(self):
        self.request(self.stats, expected=403)
        self.request(self.poll, {}, expected=401)
        workers = [(self.claim(i), {"instance_id": f"{i:032x}"}) for i in range(10)]
        for token, body in workers:
            self.request(self.poll, body, token=token)
            self.request(self.poll, body, token=token)
        self.assertEqual(self.count(), 10)
        token, body = workers[-1]
        self.request(self.poll, workers[0][1], token=token, expected=409)
        self.request("/api/desk/workbench-close", workers[0][1], token=token)
        self.assertEqual(self.count(), 10)
        # Advance just the four silent workers to the edge of the three-minute window.
        with closing(sqlite3.connect(self.folder / "verdicts.sqlite3")) as db, db:
            db.executemany("UPDATE workbench_sessions SET last_seen=? WHERE instance=?",
                           [(int(time.time()) - 180, b["instance_id"]) for _, b in workers[:4]])
        self.assertEqual(self.count(), 6)
        self.request("/api/desk/release", {}, token=token)
        self.assertEqual(self.count(), 5)
        self.request(self.poll, body, token=token, expected=410)

    def test_foreground_worker_closes_on_exit(self):
        token = self.claim(0)
        done = self.folder / "finish"
        script = ("import pathlib,sys,time\n"
                  "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(.05)\n"
                  "sys.exit(7)")
        with patch.object(cli, "SITE", f"https://127.0.0.1:{self.port}"), patch.dict(
                os.environ, {"SSL_CERT_FILE": str(self.folder / "fullchain.pem"), "NO_PROXY": "127.0.0.1"}):
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(cli.run_workbench, {"token": token},
                                     [sys.executable, "-c", script, str(done)], "a" * 32)
                try:
                    deadline = time.monotonic() + 10
                    while self.count() == 0 and time.monotonic() < deadline:
                        time.sleep(.1)
                    self.assertEqual(self.count(), 1)
                finally:
                    done.touch()
                self.assertEqual(future.result(timeout=10), 7)
        self.assertEqual(self.count(), 0)
