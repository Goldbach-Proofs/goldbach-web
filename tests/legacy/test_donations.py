"""Community donation disclosure: signatures, idempotent storage, reconciliation, and rendering."""

from tests import enable_deploy_imports
import base64
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

enable_deploy_imports()
import donations
from web.handler_post import PostRoutesMixin

# Two published primes give a 512-bit test key; the real Afdian key is checked separately.
_P, _Q = 2**255 - 19, 2**256 - 2**32 - 977
TEST_KEY = (_P * _Q, 65537, pow(65537, -1, (_P - 1) * (_Q - 1)))
# A fixed clock keeps the board tests independent of any global time patch left by earlier test modules.
FIXED_NOW = int(datetime(2026, 12, 6, 12, 0, tzinfo=donations.CN_TZ).timestamp())


def order(no, user, amount, *, remark="", status=2):
    return {"out_trade_no": no, "user_id": user, "plan_id": "plan", "month": 1, "total_amount": amount,
            "show_amount": amount, "status": status, "remark": remark}


def signed(order_obj):
    modulus, exponent, private = TEST_KEY
    message = "".join(str(order_obj[key]) for key in ("out_trade_no", "user_id", "plan_id", "total_amount")).encode()
    size = (modulus.bit_length() + 7) // 8
    suffix = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
    block = b"\x00\x01" + b"\xff" * (size - len(suffix) - 3) + b"\x00" + suffix
    signature = pow(int.from_bytes(block, "big"), private, modulus).to_bytes(size, "big")
    return {"ec": 200, "em": "ok",
            "data": {"type": "order", "order": order_obj, "sign": base64.b64encode(signature).decode()}}


class DonationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(directory) / "contributor-links.sqlite3")
        self.now = FIXED_NOW
        self.day = "20261206"
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.setup(db)

    def test_published_public_key_parses(self):
        modulus, exponent = donations.public_key()
        self.assertEqual(modulus.bit_length(), 2048)
        self.assertEqual(exponent, 65537)

    def test_stylesheet_is_loaded_for_inline_delivery(self):
        self.assertIn(".donations-scroll", donations.STYLE)
        self.assertNotIn("donations-figures", donations.STYLE)
        self.assertNotIn("</style", donations.STYLE.lower())

    def test_request_signature_matches_documented_vector(self):
        self.assertEqual(donations.sign_request("123", '{"a":333}', 1624339905, "abc"), "a4acc28b81598b7e5d84ebdc3e91710c")

    def test_api_call_signs_the_exact_body(self):
        captured = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            captured["body"] = json.loads(request.data)
            captured["agent"] = request.get_header("User-agent")
            return Response(json.dumps({"ec": 200, "em": "", "data": {"list": [], "total_page": 1}}).encode())

        with patch.object(donations, "urlopen", fake_urlopen):
            self.assertEqual(donations.api_call("query-order", "user", "token", {"page": 1, "per_page": 100}),
                             {"list": [], "total_page": 1})
        body = captured["body"]
        self.assertEqual(body["params"], '{"page":1,"per_page":100}')
        self.assertEqual(body["sign"], donations.sign_request("token", body["params"], body["ts"], "user"))
        # Cloudflare in front of ifdian.net rejects Python's default agent with error 1010.
        self.assertIn("GoldbachWeb", captured["agent"])

    def test_api_call_rejects_error_codes(self):
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch.object(donations, "urlopen", lambda request, timeout=None: Response(b'{"ec":400005,"em":"sign validation failed"}')):
            with self.assertRaises(RuntimeError):
                donations.api_call("query-order", "user", "token", {"page": 1})

    def test_webhook_signature_round_trip(self):
        payload = signed(order("2026010112000012345678901", "a" * 32, "5.00"))
        with patch.object(donations, "public_key", return_value=TEST_KEY[:2]):
            self.assertEqual(donations.verify_webhook(payload)["out_trade_no"], "2026010112000012345678901")
            tampered = json.loads(json.dumps(payload))
            tampered["data"]["order"]["total_amount"] = "6.00"
            with self.assertRaises(ValueError):
                donations.verify_webhook(tampered)
            unsigned = json.loads(json.dumps(payload))
            del unsigned["data"]["sign"]
            with self.assertRaises(ValueError):
                donations.verify_webhook(unsigned)
            with self.assertRaises(ValueError):
                donations.verify_webhook({"data": {"type": "sponsor"}})
        with patch.object(donations, "public_key", return_value=TEST_KEY[:2]):
            with self.assertRaises(ValueError) as caught:
                donations.verify_webhook(unsigned)
            self.assertEqual(str(caught.exception), "unsigned")

    def test_rsa_verify_rejects_wrong_message_or_signature(self):
        modulus, exponent, private = TEST_KEY
        message = b"order-signature-test"
        size = (modulus.bit_length() + 7) // 8
        suffix = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
        block = b"\x00\x01" + b"\xff" * (size - len(suffix) - 3) + b"\x00" + suffix
        signature = pow(int.from_bytes(block, "big"), private, modulus).to_bytes(size, "big")
        self.assertTrue(donations.rsa_verify(modulus, exponent, message, signature))
        self.assertFalse(donations.rsa_verify(modulus, exponent, message + b"x", signature))
        self.assertFalse(donations.rsa_verify(modulus, exponent, message, signature[:-1] + bytes([signature[-1] ^ 1])))
        self.assertFalse(donations.rsa_verify(modulus, exponent, message, signature[:-1]))

    def test_amounts_and_order_times(self):
        self.assertEqual(donations.cents("5.00"), 500)
        self.assertEqual(donations.cents("12.5"), 1250)
        self.assertEqual(donations.cents("bad"), 0)
        self.assertEqual(donations.cents("-1"), 0)
        self.assertEqual(donations.order_time("202106232138371083454010626", self.now), 1624455517)
        self.assertEqual(donations.order_time("not-a-time", self.now), self.now)
        self.assertEqual(donations.order_time("209901010000001", self.now), self.now)

    def test_store_orders_is_idempotent_and_keeps_webhook_rows_unconfirmed(self):
        first = order(self.day + "0900001111111", "a" * 32, "5.00")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(donations.store_orders(db, [first, first, {"bad": 1}], source="api", confirmed=True, now=self.now), (1, 0))
            self.assertEqual(donations.store_orders(db, [first], source="webhook", confirmed=0, now=self.now), (0, 0))
            self.assertEqual(donations.store_orders(db, [dict(first, total_amount="7.00")], source="api", confirmed=True, now=self.now), (0, 1))
        state = donations.sync_state(self.path)
        self.assertEqual((state["orders"], state["total_cents"], state["pending"]), (1, 700, 0))

    def test_board_rows_directives_and_escaping(self):
        orders = [
            order(self.day + "0900001111111", "a" * 32, "5.00"),
            order(self.day + "0930002222222", "b" * 32, "100.00", remark="匿名"),
            order(self.day + "1000003333333", "c" * 32, "20.00", remark="公开留言 <script>alert(1)</script>"),
            order("2026010112000044444444444", "d" * 32, "300.00"),
            order(self.day + "1100005555555", "e" * 32, "9.00", status=1),
        ]
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, orders, source="api", confirmed=True, now=self.now)
            donations.store_sponsors(db, [
                {"user": {"user_id": "a" * 32, "name": "陈牧之"}, "first_pay_time": 1, "last_pay_time": 2},
                {"user": {"user_id": "b" * 32, "name": "王小明"}},
                {"user": {"user_id": "c" * 32, "name": "一只素数"}},
            ])
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "1"}):
            html = donations.board(self.path, "zh", now=self.now)
            html_en = donations.board(self.path, "en", now=self.now)
        self.assertIn("爱发电捐赠榜", html)
        self.assertIn("前往捐赠", html)
        self.assertIn("感谢您支持科研事业！", html)
        self.assertNotIn("donations-figures", html)
        self.assertIn("累计捐赠", html)
        self.assertIn("陈牧之", html)
        self.assertIn("一只素数", html)
        self.assertNotIn("王小明", html)
        self.assertIn('data-anon="1"', html)
        self.assertIn("匿名支持者", html)
        # Amounts are public by default: the named supporters' sums are visible.
        self.assertIn('<div class="amount"><strong>¥5</strong></div>', html)
        self.assertIn('<div class="amount"><strong>¥20</strong></div>', html)
        self.assertIn('<div class="amount"><strong>¥300</strong></div>', html)
        # Only the anonymous row hides its amount.
        self.assertGreater(html.count("金额未公开"), 0)
        self.assertIn("隐藏金额", html)
        self.assertIn("共 4 位支持者", html)
        self.assertIn("全部捐赠将用于网站服务器、CDN、判题 CI 服务器、域名与存储等服务器运营费用", html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn('class="msg"', html)
        self.assertIn(donations.AFDIAN_URL, html)
        self.assertIn("Community donations", html_en)
        self.assertIn("Thank you for supporting scientific research!", html_en)

    def test_hidden_amount_directive_is_honoured(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, [
                order(self.day + "0900001111111", "a" * 32, "5.00", remark="隐藏金额"),
                order(self.day + "0930002222222", "c" * 32, "7.00"),
            ], source="api", confirmed=True, now=self.now)
            donations.store_sponsors(db, [
                {"user": {"user_id": "a" * 32, "name": "隐姓"}},
                {"user": {"user_id": "c" * 32, "name": "埋名"}},
            ])
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "1"}):
            html = donations.board(self.path, "zh", now=self.now)
        self.assertIn("隐姓", html)
        self.assertNotIn("¥5", html)
        self.assertIn("¥7", html)

    def test_board_empty_state_and_switch(self):
        # Shown by default; GOLDBACH_DONATIONS=0 hides the whole section.
        html = donations.board(self.path, "zh", now=self.now)
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "0"}):
            self.assertEqual(donations.board(self.path, "zh", now=self.now), "")
        self.assertIn("今天还没有捐赠", html)
        self.assertIn("共 0 位支持者", html)
        self.assertNotIn("donations-figures", html)

    def test_panel_pages_without_shipping_the_whole_ledger(self):
        orders = [order(self.day + f"12{i:02d}00{i:06d}", f"{i:032x}", "10.00") for i in range(25)]
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, orders, source="api", confirmed=True, now=self.now)
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "1"}):
            first = donations.panel(self.path, "zh", "today", 1, "", now=self.now)
            third = donations.panel(self.path, "zh", "today", 3, "", now=self.now)
            beyond = donations.panel(self.path, "zh", "today", 9, "", now=self.now)
        self.assertEqual((first["total"], first["pages"], first["page"]), (25, 3, 1))
        self.assertEqual(first["html"].count("<li"), 10)
        self.assertEqual((third["page"], third["html"].count("<li")), (3, 5))
        self.assertEqual(beyond["page"], 3)
        self.assertIn("共 25 位支持者", first["count_label"])
        self.assertIn('data-rank="21"', third['html'])
        self.assertIn("加载更多（还有 15 条）", first["more_label"])
        self.assertEqual(third["more_label"], "")

    def test_rank_by_public_paid_total_before_pagination(self):
        orders = [
            order('202611302359590001', 'c'*32, '1000.01'),
            order('202612010000000002', 'b'*32, '10'),
            order('202612060000000003', 'a'*32, '5.01'),
            order('202612060100000004', 'a'*32, '5'),
            order('202612060200000005', 'b'*32, '9.99'),
            order('202612060300000006', 'c'*32, '9.99'),
            order('202612060400000007', 'd'*32, '9000', remark='隐藏金额'),
            order('202612060500000008', 'e'*32, '8000', remark='匿名'),
            order('202612060600000009', 'b'*32, '5000', status=1),
        ]
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, orders, source='api', confirmed=True, now=self.now)
            donations.store_sponsors(db, [{'user': {'user_id': x*32, 'name': x}} for x in 'abcde'])
        def panel(tab, page=1):
            return donations.panel(self.path, 'zh', tab, page, size=2, now=self.now, structured=True)['items']
        for tab, names, best in [('today', 'acb', '¥10.01'), ('month', 'bac', '¥19.99'),
                                 ('cumulative', 'cba', '¥1,010')]:
            rows = panel(tab) + panel(tab, 2) + panel(tab, 3)
            self.assertEqual([r['name'] for r in rows[:3]], list(names))
            self.assertEqual([r.get('rank') for r in rows], [1, 2, 3, None, None])
            self.assertEqual(rows[0]['amount'], best)
            self.assertTrue(all(r['amount'] is None for r in rows[3:]))
            self.assertTrue(rows[-1]['anonymous'])
        self.assertEqual([r['name'] for r in panel('all')], ['d', 'c'])
        self.assertTrue(all('rank' not in r for r in panel('all')))

    def test_panel_search_excludes_anonymous_and_groups_them_last(self):
        orders = [order(self.day + f"09000{i:07d}", f"{i + 1:032x}", "5.00") for i in range(3)]
        orders += [order(self.day + f"10000{i:07d}", f"{i + 10:032x}", "5.00", remark="匿名") for i in range(2)]
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, orders, source="api", confirmed=True, now=self.now)
            donations.store_sponsors(db, [
                {"user": {"user_id": f"{i + 1:032x}", "name": name}} for i, name in enumerate(("Alice", "Bob", "Carol"))
            ])
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "1"}):
            all_page = donations.panel(self.path, "zh", "all", 1, "", now=self.now)
            found = donations.panel(self.path, "zh", "all", 1, "bo", now=self.now)
            hidden = donations.panel(self.path, "zh", "all", 1, "zzz", now=self.now)
        self.assertEqual(all_page["count_label"], "共 5 位支持者")
        self.assertEqual(all_page["html"].count("<li"), 4)
        self.assertIn('data-anon="1"', all_page["html"].split("<li")[-1])
        self.assertEqual(found["count_label"], "找到 1 位")
        self.assertEqual(found["html"].count("<li"), 1)
        self.assertIn("Bob", found["html"])
        self.assertTrue(hidden["empty"])
        self.assertEqual(hidden["empty_title"], "没有找到「zzz」")

    def test_public_index_coalesces_readers_and_tracks_committed_privacy_changes(self):
        uid = "a" * 32
        first = order(self.day + "1100001111111", uid, "23.00")
        second = order(self.day + "1200002222222", uid, "4.00", remark="隐藏金额")
        def query(q):
            return donations.panel(self.path, "zh", "all", query=q, structured=True)["items"]

        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, [first, second], source="api", confirmed=True)
            donations.store_sponsors(db, [{"user": {"user_id": uid, "name": "Straße_%"}}])
        with patch.object(donations, "_supporters", wraps=donations._supporters) as aggregate:
            with ThreadPoolExecutor(8) as workers:
                results = list(workers.map(query, ["", "STRASSE", "_%", "no match"] * 4))
            self.assertEqual(aggregate.call_count, 1)
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[0], results[2])
            self.assertIsNone(results[0][0]["amount"])
            self.assertEqual(results[3], [])
            with closing(sqlite3.connect(self.path)) as db, db:
                donations.store_sponsors(db, [{"user": {"user_id": uid, "name": "Renamed"}}])
                donations.store_orders(db, [dict(second, status=1)], source="api", confirmed=True)
            self.assertEqual(query("Straße"), [])
            self.assertEqual(query("Renamed")[0]["amount"], "¥23")
            self.assertEqual(aggregate.call_count, 2)
            with closing(sqlite3.connect(self.path)) as db:
                donations.store_orders(db, [dict(first, remark="匿名")], source="api", confirmed=True)
                db.rollback()
                self.assertEqual(query("Renamed")[0]["amount"], "¥23")
                self.assertEqual(aggregate.call_count, 2)
                donations.store_orders(db, [dict(first, remark="匿名")], source="api", confirmed=True)
                db.commit()
            self.assertEqual(query("Renamed"), [])
            self.assertTrue(query("")[0]["anonymous"])
            self.assertEqual(aggregate.call_count, 3)

    def test_public_index_paginates_anonymous_group_and_keeps_query_literals(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            for i, name in enumerate(("Alice", "A_%", "Secret")):
                uid = f"{i+1:032x}"
                item = order(self.day + f"1000{i:02d}111111", uid, "5.00", remark="匿名" if i == 2 else "")
                donations.store_orders(db, [item], source="api", confirmed=True, now=self.now)
                donations.store_sponsors(db, [{"user": {"user_id": uid, "name": name}}])
        def lookup(page=1, query=""):
            return donations.panel(self.path, "en", "all", page, query, size=2, structured=True)
        self.assertEqual([i["name"] for i in lookup()["items"]], ["A_%", "Alice"])
        self.assertEqual(lookup(100)["page"], 2)
        self.assertTrue(lookup(2)["items"][0]["anonymous"])
        self.assertEqual(lookup(query="_%")["total"], 1)
        self.assertEqual(lookup(query="Secret")["total"], 0)

    def test_donations_api_route_serves_pages(self):
        from urllib.parse import urlsplit
        from web.handler_get import GetRoutesMixin

        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, [order(self.day + "0900001111111", "a" * 32, "5.00")],
                                   source="api", confirmed=True, now=self.now)
            donations.store_sponsors(db, [{"user": {"user_id": "a" * 32, "name": "Alice"}}])

        class Handler(GetRoutesMixin):
            APP = SimpleNamespace(ZHIHU=SimpleNamespace(db=self.path))

            def reply(self, status, body, *args, **kwargs):
                self.response = (status, json.loads(body))
                return self.response

            def public_json(self, payload, cache=None, **kwargs):
                self.response = (200, payload)
                return self.response

        handler = Handler()
        # Enabled by default; GOLDBACH_DONATIONS=0 turns the endpoint off.
        handler._get_api_donations(urlsplit("/api/donations?tab=all&page=1&lang=zh"))
        self.assertEqual(handler.response[0], 200)
        self.assertEqual(handler.response[1]["count_label"], "共 1 位支持者")
        self.assertIn("Alice", handler.response[1]["html"])
        handler._get_api_donations(urlsplit("/api/frontend/donations?tab=cumulative"), structured=True)
        self.assertEqual(handler.response[0], 200)
        self.assertEqual(handler.response[1]["items"][0]["rank"], 1)
        for broken in ("/api/donations?tab=all&page=0", "/api/donations?tab=all&evil=1",
                       "/api/donations?tab=nope", "/api/donations?tab=all&q=" + "x" * 41,
                       "/api/donations?tab=all&page=1&page=2"):
            handler._get_api_donations(urlsplit(broken))
            self.assertEqual(handler.response[0], 400, broken)
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "0"}):
            handler._get_api_donations(urlsplit("/api/donations?tab=all"))
            self.assertEqual(handler.response[0], 404)

    def test_board_prefixes_the_api_url_for_sub_sites(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, [order(self.day + "0900001111111", "a" * 32, "5.00")],
                                   source="api", confirmed=True, now=self.now)
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "1"}):
            main_site = donations.board(self.path, "zh", now=self.now)
            sub_site = donations.board(self.path, "zh", now=self.now, prefix="../../")
        self.assertIn('data-donations-api="api/donations"', main_site)
        self.assertIn('data-donations-api="../../api/donations"', sub_site)
        self.assertIn('id="donations"', sub_site)

    def test_every_desk_reuses_the_same_disclosure(self):
        from web.handler_get import disclosure

        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, [order(self.day + "0900001111111", "a" * 32, "5.00")],
                                   source="api", confirmed=True, now=self.now)
        app = SimpleNamespace(ZHIHU=SimpleNamespace(db=self.path))
        with patch.dict(os.environ, {"GOLDBACH_DONATIONS": "1"}):
            for prefix in ("", "../../"):
                html = disclosure(app, "zh", prefix)
                self.assertIn("爱发电捐赠榜", html)
                self.assertIn(f'data-donations-api="{prefix}api/donations"', html)

    def test_sync_confirms_pending_and_purges_test_orders(self):
        pending = order(self.day + "1200006666666", "f" * 32, "50.00")
        test_order = order(self.day + "1200007777777", "9" * 32, "0.00")
        with closing(sqlite3.connect(self.path)) as db, db:
            donations.store_orders(db, [pending, test_order], source="webhook", confirmed=0, now=self.now - 90000)
        calls = []

        def call(endpoint, user_id, token, params):
            calls.append((endpoint, params))
            if endpoint == "query-sponsor":
                return {"list": [{"user": {"user_id": "a" * 32, "name": "陈牧之"}, "create_time": 1, "last_pay_time": 2}],
                        "total_page": 1}
            if "out_trade_no" in params:
                return {"list": [pending], "total_page": 1}
            return {"list": [order("2026010112000088888888888", "a" * 32, "5.00")], "total_page": 1}

        summary = donations.sync(self.path, "u", "t", call=call, now=self.now)
        state = donations.sync_state(self.path)
        self.assertEqual((state["orders"], state["pending"], state["total_cents"], state["sponsors"]), (2, 0, 5500, 1))
        self.assertEqual(state["last_sync_at"], self.now)
        self.assertEqual(summary["purged"], 1)
        self.assertIn(("query-order", {"out_trade_no": pending["out_trade_no"] + "," + test_order["out_trade_no"]}), calls)

    def test_sync_stops_after_an_unchanged_page(self):
        page = [order("2026010112000088888888888", "a" * 32, "5.00")]
        calls = []

        def call(endpoint, user_id, token, params):
            if endpoint == "query-order":
                calls.append(params["page"])
            return {"list": page if endpoint == "query-order" else [], "total_page": 5 if endpoint == "query-order" else 1}

        donations.sync(self.path, "u", "t", call=call, now=self.now)
        self.assertEqual(calls, [1, 2])
        calls.clear()
        donations.sync(self.path, "u", "t", call=call, now=self.now)
        self.assertEqual(calls, [1])

    def test_webhook_route_stores_unconfirmed_order(self):
        app = SimpleNamespace(ZHIHU=SimpleNamespace(db=self.path),
                              METRICS=SimpleNamespace(record_sqlite_error=lambda: None))

        class Handler(PostRoutesMixin):
            APP = app
            connection = SimpleNamespace(settimeout=lambda _t: None)

            def __init__(self, raw):
                self.rfile = io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw))}
                self.response = None

            def reply(self, status, body):
                self.response = (status, json.loads(body))
                return self.response

        payload = signed(order(self.day + "0900001111111", "a" * 32, "5.00"))
        with patch.object(donations, "public_key", return_value=TEST_KEY[:2]):
            handler = Handler(json.dumps(payload).encode())
            handler.afdian_webhook()
            self.assertEqual(handler.response, (200, {"ec": 200, "em": ""}))
            self.assertEqual(donations.sync_state(self.path), {"orders": 1, "total_cents": 0, "pending": 1,
                                                              "sponsors": 0, "last_sync_at": None})
            # A dashboard test or a replay without a valid signature never reaches the database.
            payload["data"]["sign"] = base64.b64encode(b"\x00" * 64).decode()
            handler = Handler(json.dumps(payload).encode())
            handler.afdian_webhook()
            self.assertEqual(handler.response, (200, {"ec": 400005, "em": "sign validation failed"}))
            handler = Handler(b"{}")
            handler.afdian_webhook()
            self.assertEqual(handler.response, (200, {"ec": 400001, "em": "params incomplete"}))
            unsigned = json.loads(json.dumps(payload))
            del unsigned["data"]["sign"]
            handler = Handler(json.dumps(unsigned).encode())
            handler.afdian_webhook()
            self.assertEqual(handler.response, (200, {"ec": 200, "em": "unsigned"}))
        oversized = Handler(b"x")
        oversized.headers["Content-Length"] = "9000"
        oversized.afdian_webhook()
        self.assertEqual(oversized.response[0], 400)
        self.assertEqual(donations.sync_state(self.path)["orders"], 1)


if __name__ == "__main__":
    unittest.main()
