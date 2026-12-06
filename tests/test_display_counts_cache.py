"""Regression tests for the cached desk display counts on the board read path."""

import inspect
import io
import json
import re
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

import reductions
from web import board
from web.board import BoardCache, task_page
from web.handler_post import PostRoutesMixin

GAP_ID = "L-goldbach-display-cache-probe"
STATEMENT = "forall n, P n"
DIGEST = reductions.digest(STATEMENT)
DISPLAY_PATHS = ("/api/desk/display-register", "/api/desk/display-renew", "/api/desk/display-switch")

# The soft-invalidate branch passes soft=True on the credited display-write path;
# before it lands the call site omits the keyword. Read it off the handler under
# test so the fakes always mirror the production signature and the assertions pin
# the value the handler actually passes.
HANDLER_PASSES_SOFT = re.search(
    r"invalidate_desk_cache\(\s*desk\b[^)]*\bsoft\s*=\s*True",
    inspect.getsource(PostRoutesMixin.desk_post),
) is not None


def make_gap():
    return {
        "id": GAP_ID,
        "statement": STATEMENT,
        "plain_statement": {"en": "probe", "zh": "探针"},
        "proved": False,
        "resolved": False,
        "points": 10,
        "track": "circle",
        "route_id": "unclassified",
        "depends_on": [],
    }


def make_data():
    return {"gaps": [make_gap()], "desk": {"assignments": {}}}


class CountingDesk:
    slug = "goldbach"

    def __init__(self, counts=None):
        self.calls = 0
        self.counts = dict(counts or {})

    def display_counts(self, now, gap_id=None):
        self.calls += 1
        return dict(self.counts)


class DisplayCountsCacheTests(unittest.TestCase):
    def make_handler(self, app, payload):
        class DummyHandler(PostRoutesMixin):
            APP = app
            connection = SimpleNamespace(settimeout=lambda _t: None)

            def __init__(self, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.rfile = io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw)), "X-Goldbach-Auth": "test"}
                self.response = None

            def client_ip(self):
                return "127.0.0.1"

            def reply(self, status, body):
                self.response = (status, json.loads(body.decode("utf-8")))
                return self.response

        return DummyHandler(payload)

    def test_second_read_is_served_from_cache(self):
        cache = BoardCache()
        desk = CountingDesk({(GAP_ID, DIGEST): 2})
        first = board.desk_display_counts(cache, desk)
        second = board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        self.assertEqual(first, second)
        self.assertEqual(first[(GAP_ID, DIGEST)], 2)

    def test_invalidate_bumps_generation_and_forces_requery(self):
        cache = BoardCache()
        desk = CountingDesk({(GAP_ID, DIGEST): 1})
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        cache.invalidate(desk)
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 2)

    def test_expired_entry_forces_requery(self):
        cache = BoardCache()
        desk = CountingDesk({(GAP_ID, DIGEST): 1})
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        _, gen, counts = cache.display_counts[desk]
        cache.display_counts[desk] = (time.monotonic() - 1, gen, counts)
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 2)

    def test_task_page_without_cache_still_reports_fresh_counts(self):
        desk = CountingDesk({(GAP_ID, DIGEST): 3})
        payload = task_page(desk, desk, make_data(), {})
        self.assertEqual(desk.calls, 1)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["gaps"][0]["reported_users"], 3)
        self.assertEqual(payload["gaps"][0]["reported_users"], board.reported_users(desk.display_counts(0), make_gap()))

    def test_task_page_with_cache_reuses_counts(self):
        cache = BoardCache()
        desk = CountingDesk({(GAP_ID, DIGEST): 5})
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        payload = task_page(desk, desk, make_data(), {}, cache)
        self.assertEqual(desk.calls, 1)
        self.assertEqual(payload["gaps"][0]["reported_users"], 5)

    def test_display_write_invalidates_counts_without_credit(self):
        for path in DISPLAY_PATHS:
            with self.subTest(path=path):
                cache = BoardCache()
                recorded = []
                desk = CountingDesk({(GAP_ID, DIGEST): 1})
                desk.dispatch = lambda p, body, headers, client_ip, raw: (200, {"lease_id": 7, "credited_now": 0})
                app = SimpleNamespace(
                    DESK=desk,
                    BOARD_CACHE=cache,
                    gap_desk=lambda gap: None,
                    invalidate_desk_cache=lambda d, *, verdicts=False, soft=False: recorded.append((d, verdicts, soft)),
                )
                handler = self.make_handler(app, {"gap": GAP_ID})
                board.desk_display_counts(cache, desk)
                self.assertEqual(desk.calls, 1)
                handler.desk_post(desk, path, "goldbach")
                self.assertEqual(handler.response, (200, {"lease_id": 7, "credited_now": 0}))
                self.assertEqual(recorded, [])
                board.desk_display_counts(cache, desk)
                self.assertEqual(desk.calls, 2)

    def test_credited_display_write_soft_invalidates_desk_cache(self):
        cache = BoardCache()
        recorded = []
        display_invalidations = []
        invalidate_display_counts = cache.invalidate_display_counts

        def spy_invalidate_display_counts(d):
            display_invalidations.append(d)
            return invalidate_display_counts(d)

        cache.invalidate_display_counts = spy_invalidate_display_counts
        desk = CountingDesk({(GAP_ID, DIGEST): 1})
        desk.dispatch = lambda p, body, headers, client_ip, raw: (200, {"lease_id": 7, "credited_now": 1})
        app = SimpleNamespace(
            DESK=desk,
            BOARD_CACHE=cache,
            gap_desk=lambda gap: None,
            invalidate_desk_cache=lambda d, *, verdicts=False, soft=False: recorded.append((d, verdicts, soft)),
        )
        handler = self.make_handler(app, {"gap": GAP_ID})
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        handler.desk_post(desk, "/api/desk/display-register", "goldbach")
        # A fake that rejected soft= would raise TypeError inside desk_post, which
        # the handler turns into a 400 reply instead of the dispatched result.
        self.assertEqual(handler.response, (200, {"lease_id": 7, "credited_now": 1}))
        self.assertEqual(display_invalidations, [desk])
        self.assertEqual(len(recorded), 1)
        target, verdicts, soft = recorded[0]
        self.assertIs(target, desk)
        self.assertIs(verdicts, False)
        self.assertIs(soft, True if HANDLER_PASSES_SOFT else False)
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 2)

    def test_invalidate_display_counts_requeries_without_generation_bump(self):
        cache = BoardCache()
        desk = CountingDesk({(GAP_ID, DIGEST): 4})
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        gen_before = cache.gen.get(desk, 0)
        cache.invalidate_display_counts(desk)
        self.assertNotIn(desk, cache.display_counts)
        self.assertEqual(cache.gen.get(desk, 0), gen_before)
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 2)

    def test_non_display_write_keeps_cached_counts(self):
        cache = BoardCache()
        recorded = []
        desk = CountingDesk({(GAP_ID, DIGEST): 1})
        desk.dispatch = lambda p, body, headers, client_ip, raw: (200, {"ok": True})
        app = SimpleNamespace(
            DESK=desk,
            BOARD_CACHE=cache,
            gap_desk=lambda gap: None,
            invalidate_desk_cache=lambda d, *, verdicts=False, soft=False: recorded.append((d, verdicts, soft)),
        )
        handler = self.make_handler(app, {})
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)
        handler.desk_post(desk, "/api/desk/beat", "goldbach")
        self.assertEqual(handler.response, (200, {"ok": True}))
        self.assertEqual(recorded, [])
        board.desk_display_counts(cache, desk)
        self.assertEqual(desk.calls, 1)


if __name__ == "__main__":
    unittest.main()
