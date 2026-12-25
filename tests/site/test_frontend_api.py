"""Exercise the React data boundary through the same GET/HEAD router as the site."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy import sponsors
from deploy.web import community_submissions, pages
from deploy.web.handler_get import GetRoutesMixin
from deploy.zhihu_oauth import ZhihuOAuth


class Request(GetRoutesMixin):
    def __init__(self, app, path):
        self.APP = app
        self.path = path
        self.headers = {"Host": "www.goldbach.tech"}

    def language(self, url):
        return "zh"

    def reply(self, status, body, **kw):
        return status, json.loads(body), kw

    def public_json(self, payload, **kw):
        return self.reply(200, json.dumps(payload).encode(), **kw)


class FrontendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / "site.sqlite3"
        self.enterContext(patch.dict(os.environ, WEB_ENV="local", GOLDBACH_DONATIONS="1"))
        self.hidden = {"retired"}
        metadata = {
            "title": {"en": "Squares", "zh": "平方"},
            "formula": "n² + 1",
            "question": {"en": "Prime?", "zh": "是素数吗？"},
            "summary": {"en": "A problem", "zh": "一个问题"},
            "background": {"en": "Prior work", "zh": "前期研究"},
            "materials": [{"url": "https://example.org/paper", "zh": "论文", "en": "Paper"},
                          {"url": "file:///private", "zh": "内部", "en": "Internal"}],
            "gaps": [{"id": "not-in-profile"}],
        }
        desk = SimpleNamespace(gaps={"lemma": {"refutation": {"status": "verified", "pr": 12}}})
        self.app = SimpleNamespace(
            ZHIHU=ZhihuOAuth(self.db, None), PUBLIC_SITE="https://www.goldbach.tech/",
            CATALOGUE_ROOT=root, RELEASE_SHA="abc", THREE_DB_DIR=None,
            PROBLEMS={"quadratic-primes": metadata, "retired": metadata},
            DESKS={"goldbach": desk, "quadratic-primes": desk, "retired": desk},
            CONTROL_PLANE=SimpleNamespace(store=SimpleNamespace(hidden_desk_slugs=lambda: self.hidden)),
            desk_routes=lambda slug, lang: [("first", "A", "Desc", {"lemma": "Private statement"}, [("next", "B")])],
        )

    def get(self, path, status=200, *, head=False):
        request = Request(self.app, "/api/frontend/" + path)
        result, data, headers = request.do_HEAD() if head else request.do_GET()
        self.assertEqual(result, status, path)
        if path.partition("?")[0] == "account" and status == 200:
            self.assertEqual(headers["cache"], "private, no-store")
            self.assertEqual(headers["vary"], "Cookie")
        elif status == 200 and not path.startswith("donations"):
            self.assertEqual(headers["cache"], "public, no-cache")
        return data

    def test_directory_and_desk_metadata_obey_visibility(self):
        items = self.get("problems?lang=en")["items"]
        self.assertEqual([item["slug"] for item in items], ["goldbach", "quadratic-primes", "twin-primes"])
        self.assertEqual(items[1]["title"], "Squares")
        self.assertNotIn("gaps", items[1])
        self.assertTrue(self.get("desks/twin-primes")["preview"])
        self.app.THREE_DB_DIR = self.app.CATALOGUE_ROOT
        self.get("desks/twin-primes", 404)
        self.get("desks/retired", 404)
        self.get("desks/unknown", 404)
        data = self.get("desks/quadratic-primes?lang=zh", head=True)
        self.assertEqual(data["title"], "平方")
        self.assertEqual(data["materials"], [{"label": "论文", "url": "https://example.org/paper"}])
        self.assertEqual(data["baseline"]["exponent"], "1.323")
        self.assertIn("--problem quadratic-primes", data["prompt"])
        self.assertEqual(data["routes"][0]["total"], 1)
        self.assertEqual(data["routes"][0]["feeds"], [{"id": "next", "title": "B"}])
        self.assertEqual(data["routes"][0]["refutations"], ["已证伪 · #12"])
        self.assertNotIn("Private statement", str(data))
        self.assertNotIn("not-in-profile", str(data))
        self.assertEqual(self.get("desks/goldbach")["routes"], [])
        with patch.object(self.app.CONTROL_PLANE.store, "hidden_desk_slugs", side_effect=sqlite3.OperationalError):
            self.get("problems", 503)
            self.get("desks/quadratic-primes", 503)

    def test_directory_does_not_publish_unfiltered_html_on_database_failure(self):
        self.app.directory_page = lambda lang: pages.directory_page(self.app, lang)
        with patch.object(self.app.CONTROL_PLANE.store, "hidden_desk_slugs", side_effect=sqlite3.OperationalError):
            status, _, headers = Request(self.app, "/problems/").do_GET()
            self.assertEqual(status, 503)
            self.assertEqual(headers["cache"], "no-store")

    def test_public_metadata_never_reads_account_and_only_displays_approved_logos(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO sponsor_logos (owner,name,state,submitted,access_type) VALUES (?,?,?,1,?)",
                           [("internal", "Approved", "approved", "legacy"), ("second", "In review", "pending", "subscription"),
                            ("third", "Lapsed", "approved", "subscription")])
        with patch.object(self.app.ZHIHU, "account_data", side_effect=AssertionError("private read")):
            data = self.get("site?lang=en")
        self.assertEqual(data["donations"]["title"], "Community donations")
        self.assertNotIn("<code>", data["donations"]["note"])
        self.assertIn("蜀ICP备", data["filing"])
        self.assertEqual(data["walls"][0]["items"][0]["name"], "Approved")
        self.assertNotIn("internal", str(data))
        self.assertNotIn("In review", str(data))
        self.assertNotIn("Lapsed", str(data))
        self.assertIn("Admin", data["walls"][1]["link"])
        self.assertNotIn("account", data)
        self.assertTrue(any(group["kind"] == "core" for group in data["groups"]))
        self.assertNotIn("name", self.get("account?lang=en"))
        with patch.object(self.app.ZHIHU, "account_data", return_value={"name": "Test"}) as signed_in:
            self.assertEqual(self.get("account")["name"], "Test")
            self.assertEqual(signed_in.call_args.args[1], "zh")

    def test_site_shares_only_public_assets_and_rebuilds_after_expiry(self):
        with patch.object(sponsors, "connect_service", wraps=sponsors.connect_service) as connect:
            with ThreadPoolExecutor(max_workers=8) as workers:
                data = list(workers.map(self.get, ["site?lang=en"] * 16))
            self.assertEqual(connect.call_count, 1)
            self.assertTrue(connect.call_args.kwargs["pooled_read"])
            anon = Request(self.app, "/api/frontend/site?lang=zh")
            anon.headers["Host"] = "localhost"
            _, zh, _ = anon.do_GET()
            self.assertIsNone(zh["filing"])
            self.assertNotEqual(zh["walls"][0]["heading"], data[0]["walls"][0]["heading"])
            self.assertEqual(connect.call_count, 1)
            with patch.object(sponsors.time, "monotonic", return_value=time.monotonic() + 10):
                self.get("site")
            self.assertEqual(connect.call_count, 2)
            sponsors.invalidate_site_assets(self.app.ZHIHU)
            with patch.object(sponsors, "_logos", side_effect=sqlite3.OperationalError):
                self.assertEqual(self.get("site")["walls"], [])
            self.assertTrue(self.get("site")["walls"])
            self.assertEqual(connect.call_count, 4)

    def test_community_cursor_is_stable_across_insertions_and_withdrawals(self):
        insert = """INSERT INTO community_works
            (id,owner_uid,title,description,purpose,url,author,status,version)
            VALUES (?,'u',?,'D','P','https://example.org','Team',?,1)"""
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany(insert, [(i, str(i), "pending" if i == 4 else "approved") for i in range(1, 7)])
        with patch.object(community_submissions, "PUBLIC_PAGE_SIZE", 2):
            first = self.get("community")
            self.assertEqual([item["title"] for item in first["items"]], ["6", "5"])
            self.assertEqual(first["next_cursor"], "5")
            self.assertNotIn("id", first["items"][0])
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute(insert, (7, "7", "approved"))
                db.execute("UPDATE community_works SET status='withdrawn' WHERE id=3")
            last = self.get("community?before=" + first["next_cursor"])
            self.assertEqual([item["title"] for item in last["items"]], ["2", "1"])
            self.assertIsNone(last["next_cursor"])
            self.assertEqual(len(community_submissions.public_works(self.db)), 5)

    def test_community_filters_review_state_and_links(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("""INSERT INTO community_works
                (owner_uid,title,description,purpose,url,author,status,version)
                VALUES ('private',?,'D','P',?,'Team',?,1)""", [
                    ("Published", "https://example.org", "approved"),
                    ("Draft", "https://example.org", "pending"),
                    ("Invalid", "file:///private", "approved"),
                ])
        data = self.get("community?lang=en")
        self.assertEqual([item["title"] for item in data["items"]], ["Published"])
        self.assertNotIn("owner_uid", str(data))
        self.assertTrue(data["submit_url"].endswith("?lang=en"))

    def test_history_is_paginated_and_only_public_fields_are_transmitted(self):
        self.assertEqual(self.get("research-changes")["items"], [])
        history = [{"sha": "a" * 40, "at": str(i), "notes": "private"} for i in range(21)]
        history.append(dict(pr=17, run=5, provider="jenkins", at="now", title="New", actor="Team"))
        (self.app.CATALOGUE_ROOT / "history.json").write_text(json.dumps(history))
        data = self.get("research-changes")
        self.assertEqual(len(data["items"]), 20)
        self.assertTrue(data["items"][0]["run_url"].endswith("/runs/5"))
        self.assertNotIn("private", str(data))
        self.assertEqual(data["next_end"], 2)
        older = self.get("research-changes?end=2")
        self.assertEqual(older["previous_end"], 22)
        self.assertEqual(older["items"][0]["title"], "a" * 12)
        self.assertIsNone(older["next_end"])

    def test_donation_privacy_applies_before_json_serialization(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executemany("INSERT INTO afdian_sponsors(user_id,name) VALUES (?,?)",
                           [("p1", "Private donor"), ("p2", "Hidden amount"), ("p3", "Public donor")])
            db.executemany("""INSERT INTO afdian_orders
                (out_trade_no,user_id,total_cents,status,remark,created_at,confirmed,first_seen_at)
                VALUES ('order-'||?, ?, ?, 2, ?, ?, 1, 0)""",
                [(user, user, amount, note, int(time.time())) for user, amount, note in (
                    ("p1", 98765, "匿名"), ("p2", 12345, "隐藏金额 private note"), ("p3", 500, "公开留言 Hello")
                )])
        data = self.get("donations?tab=today")
        for key in ("html", "Private donor", "987", "123.45", "private note", "order-", "user_id", "remark"):
            self.assertNotIn(key, str(data))
        self.assertEqual(sum(row["amount"] is None for row in data["items"]), 2)
        self.assertIn("Hello", str(data))
        self.assertIn("¥5", str(data))
        self.assertEqual(self.get("donations?tab=all&q=Private")["items"], [])
        self.assertTrue(self.get("donations?tab=all")["items"][-1]["anonymous"])
        with patch.dict(os.environ, GOLDBACH_DONATIONS="0"):
            self.get("donations", 404)
            self.assertIsNone(self.get("site")["donations"])

    def test_invalid_queries(self):
        for path in ("site?lang=", "account?lang=de", "desks/goldbach?lang=en&lang=zh",
                     "problems?include_hidden=1", "research-changes?end=-1", "research-changes?end=",
                     "community?before=0", "community?before=-1", "community?before=9223372036854775808",
                     "community?before=1&before=2", "community?before=", "problems?before=2",
                     "donations?page=0", "donations?tab=unknown"):
            self.get(path, 400)
        self.get("unrelated", 404)
