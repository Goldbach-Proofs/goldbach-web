from tests import DEPLOY
import io
import re
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock, patch

sys.path.insert(0, str(DEPLOY))
import zhihu_oauth as oauth
from web.handler_auth import AuthAndSponsorMixin


DESK = "/auth/zhihu/community"
REVIEWERS = "GOLDBACH_COMMUNITY_REVIEWER_UIDS"


class CommunitySubmissionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "identity.sqlite3"
        self.app = oauth.ZhihuOAuth(self.db, {"app_id": "fixture", "app_key": "fixture"})
        reviewers = patch.dict("os.environ", {REVIEWERS: " 202, invalid,101 "})
        reviewers.start()
        self.addCleanup(reviewers.stop)
        self.host = urlsplit(oauth.ORIGIN).netloc
        self.author = self.session("101", 'Author <&"')
        self.reviewer = self.session("202", "Reviewer")
        self.other = self.session("303", "Other")
        self.fields = {"title": '<Title "&">', "description": "</textarea><b>description</b>",
                       "purpose": "For the community", "url": "https://example.org/work?a=1&b=2"}

    def session(self, uid=None, name=""):
        profile = {"subject": uid, "name": name} if uid else None
        with closing(sqlite3.connect(self.db)) as db, db:
            token = self.app.session(db, "en", profile)
            csrf, = db.execute("SELECT csrf FROM sessions WHERE sid=?", (oauth.digest(token),)).fetchone()
        return f"{oauth.COOKIE}={token}", csrf

    def request(self, method, path=DESK, session=("", ""), *, fields=None, origin=oauth.ORIGIN, host=None):
        cookie, csrf = session
        headers = {"Host": self.host if host is None else host, "Cookie": cookie}
        params = {"lang": "en"}
        if method == "POST":
            if origin is not None:
                headers["Origin"] = origin
            params["csrf"] = csrf
        return self.app.handle(method, path, {**params, **(fields or {})}, headers)

    def post(self, action, session, fields=None, **kwargs):
        return self.request("POST", f"{DESK}/{action}", session, fields=fields, **kwargs)

    def mutate(self, action, session, version, **fields):
        return self.post(action, session, {"id": "1", "version": str(version), **fields})[0]

    def test_fixed_oauth_round_trip_and_untrusted_next(self):
        status, headers, _ = self.request("GET")
        self.assertEqual((status, headers["Location"]), (303, "/auth/zhihu?lang=en&next=community"))
        for next_step, destination in (("community", DESK + "?lang=en"),
                                       ("https://other.invalid/", "/auth/zhihu")):
            with self.subTest(next_step=next_step):
                status, headers, body = self.request("GET", "/auth/zhihu", fields={"next": next_step})
                self.assertEqual(status, 200)
                if next_step == "community":
                    self.assertIn(b'name="next" value="community"', body)
                else:
                    self.assertNotIn(next_step.encode(), body)
                session = headers["Set-Cookie"].split(";", 1)[0], re.search(rb'name="csrf" value="([^"]+)"', body)[1].decode()
                status, headers, _ = self.request("POST", "/auth/zhihu/start", session, fields={"next": next_step})
                self.assertEqual(status, 303)
                state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
                with patch.object(oauth, "exchange_profile", return_value={"subject": "404", "name": "Fixture"}):
                    status, headers, _ = self.request("GET", "/auth/zhihu/callback", session,
                                                      fields={"state": state, "authorization_code": "fixture", "next": "https://other.invalid/"})
                self.assertEqual((status, headers["Location"]), (303, destination))

    def test_real_session_canonical_host_origin_and_csrf_required(self):
        pending = self.session()
        self.assertEqual(self.request("GET", session=self.author, host="other.invalid")[0], 400)
        self.assertEqual(self.request("GET", session=pending)[0], 303)
        for session, origin, expected in ((pending, oauth.ORIGIN, 403), (("", ""), oauth.ORIGIN, 403),
                                          (self.author, None, 403), (self.author, "https://other.invalid", 403),
                                          ((self.author[0], self.other[1]), oauth.ORIGIN, 403)):
            with self.subTest(origin=origin, session=session):
                self.assertEqual(self.post("create", session, self.fields, origin=origin)[0], expected)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE sessions SET expires=0")
        self.assertEqual(self.post("create", self.author, self.fields)[0], 403)

    def test_private_listing_escaping_and_approved_projection_follow_review_lifecycle(self):
        from web.community_submissions import public_works

        self.assertEqual(self.post("create", self.author, {**self.fields, "author": "Injected"})[0], 303)
        self.assertEqual(public_works(self.db), [])
        author_page = self.request("GET", session=self.author)[2]
        self.assertIn(b'&lt;Title &quot;&amp;&quot;&gt;', author_page)
        self.assertIn(b'&lt;/textarea&gt;&lt;b&gt;description&lt;/b&gt;', author_page)
        self.assertNotIn(b"</textarea><b>description</b>", author_page)
        self.assertIn(b'href="/community/?lang=en"', author_page)
        self.assertIn(b"input:not([type=checkbox]),textarea,button{", author_page)
        self.assertNotIn(b"description&lt;/b&gt;", self.request("GET", session=self.other)[2])
        self.assertIn(b"description&lt;/b&gt;", self.request("GET", session=self.reviewer)[2])
        self.assertEqual(self.mutate("approve", self.reviewer, 1, actor_uid="303"), 303)
        self.assertEqual(public_works(self.db), [{**self.fields, "author": 'Author <&"'}])
        self.assertEqual(self.mutate("edit", self.author, 1, **self.fields), 409)
        self.assertEqual(self.mutate("edit", self.author, 2, **{**self.fields, "title": "Revised"}), 303)
        self.assertEqual(public_works(self.db), [])
        self.assertEqual(self.mutate("reject", self.reviewer, 3), 303)
        self.assertEqual(self.mutate("approve", self.reviewer, 4), 409)
        self.assertEqual(self.mutate("edit", self.author, 4, **self.fields), 303)
        self.assertEqual(self.mutate("approve", self.reviewer, 5), 303)
        self.assertEqual(self.mutate("withdraw", self.reviewer, 6), 303)
        self.assertEqual(public_works(self.db), [])
        with closing(sqlite3.connect(self.db)) as db:
            events = db.execute("SELECT action,actor_uid,version FROM community_work_audit ORDER BY version").fetchall()
        self.assertEqual(events, [("create", "101", 1), ("approve", "202", 2), ("edit", "101", 3),
                                  ("reject", "202", 4), ("edit", "101", 5), ("approve", "202", 6),
                                  ("withdraw", "202", 7)])

    def test_independent_reviewer_allowlist_owner_only_edit_and_no_self_review(self):
        self.assertEqual(self.post("create", self.author, self.fields)[0], 303)
        self.assertEqual(self.mutate("edit", self.reviewer, 1, **self.fields), 404)
        self.assertEqual(self.mutate("approve", self.other, 1), 403)
        self.assertEqual(self.mutate("approve", self.author, 1), 403)
        with patch.dict("os.environ", {REVIEWERS: ""}):
            self.assertEqual(self.mutate("approve", self.reviewer, 1), 403)
        self.assertEqual(self.mutate("withdraw", self.reviewer, 1), 409)
        self.assertEqual(self.mutate("approve", self.reviewer, 1), 303)
        self.assertEqual(self.mutate("reject", self.reviewer, 1), 409)

    def test_concurrent_review_only_commits_one_decision_and_audit_event(self):
        self.assertEqual(self.post("create", self.author, self.fields)[0], 303)
        ready = Barrier(2)

        def decide(action):
            ready.wait(timeout=5)
            return self.mutate(action, self.reviewer, 1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(decide, ("approve", "reject"))), [303, 409])
        with closing(sqlite3.connect(self.db)) as db:
            work = db.execute("SELECT status,version FROM community_works").fetchone()
            events = db.execute("SELECT after_status,version FROM community_work_audit ORDER BY version").fetchall()
        self.assertIn(work, [("approved", 2), ("rejected", 2)])
        self.assertEqual(events, [("pending", 1), work])

    def test_public_reader_does_not_create_an_uninitialized_database(self):
        from web.community_submissions import public_works

        new_path = self.db.with_name("missing.sqlite3")
        self.assertEqual(public_works(new_path), [])
        self.assertFalse(new_path.exists())
        with closing(sqlite3.connect(new_path)):
            self.assertEqual(public_works(new_path), [])

    def test_rejects_unsafe_or_malformed_links_and_allows_http(self):
        for url in ("javascript:alert(1)", "//example.org", "https:///work", "https://user@example.org/work",
                    "https://example.org\\work", "https://example.org/\nwork", "https://exa mple.org/",
                    "https://example.org:65536/", "https://%65xample.org/", "https://example.org:/"):
            with self.subTest(url=url):
                self.assertEqual(self.post("create", self.author, {**self.fields, "url": url})[0], 400)
        self.assertEqual(self.post("create", self.author, {**self.fields, "url": "http://example.org/work"})[0], 303)
        self.assertEqual(self.post("create", self.author, {**self.fields, "url": "  https://example.org/trimmed  "})[0], 303)
        with closing(sqlite3.connect(self.db)) as db:
            stored = [row[0] for row in db.execute("SELECT url FROM community_works ORDER BY id")]
        self.assertEqual(stored, ["http://example.org/work", "https://example.org/trimmed"])

    def test_http_form_parser_and_private_response_headers(self):
        handler = AuthAndSponsorMixin()
        handler.APP = SimpleNamespace(ZHIHU=self.app)
        handler.command = "POST"
        handler.headers = Message()
        body = urlencode({**self.fields, "description": "作" * 700, "purpose": "品" * 240,
                          "lang": "en", "csrf": self.author[1]}).encode()
        self.assertGreater(len(body), 8192)
        for key, value in {"Host": self.host, "Origin": oauth.ORIGIN, "Cookie": self.author[0],
                           "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))}.items():
            handler.headers[key] = value
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        handler.connection, handler.end_headers = Mock(), Mock()
        handler.send_response, handler.send_header = Mock(), Mock()
        handler.zhihu_request(DESK + "/create")
        handler.send_response.assert_called_once_with(303)
        handler.send_header.assert_any_call("Cache-Control", "no-store")
        handler.send_header.assert_any_call("Referrer-Policy", "same-origin")
