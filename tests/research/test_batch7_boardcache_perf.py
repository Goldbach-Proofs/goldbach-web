"""Regression tests for Batch 7 PR B: heartbeat rankings-only invalidation & bounded BoardCache prewarm."""

from __future__ import annotations

import io
import json
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from deploy.web import board
from deploy.web.board import BoardCache
from deploy.web.handler_post import PostRoutesMixin


class _DeskStub:
    def __init__(self, slug: str, gap_count: int = 0):
        self.slug = slug
        self.gaps = {
            f"L-{slug}-{i}": {"id": f"L-{slug}-{i}", "depends_on": []}
            for i in range(gap_count)
        }


class _CapturePostHandler(PostRoutesMixin):
    def __init__(self, app, payload: dict):
        self.APP = app
        self.connection = SimpleNamespace(settimeout=lambda _t: None)
        raw = json.dumps(payload).encode("utf-8")
        self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        self.rfile = io.BytesIO(raw)
        self.response = None

    def client_ip(self):
        return "127.0.0.1"

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.response = (status, json.loads(body.decode("utf-8")))


class Batch7HeartbeatInvalidationTests(unittest.TestCase):
    def test_invalidate_rankings_preserves_snapshot_scope_refs_and_global_graph(self):
        cache = BoardCache()
        desk = _DeskStub("goldbach", gap_count=2)
        desks = {"goldbach": desk}

        graph = board.global_graph_snapshot(cache, desks)
        cached_graph = cache.global_graph
        self.assertIsNotNone(cached_graph)
        future = time.monotonic() + 300
        snap_payload = (future, {"gaps": [], "counts": {"accepted": 0, "published": 2}}, {"by_id": {}})
        cache.snapshots[desk] = snap_payload
        cache._scope_refs_cache[desk] = ((2, 0, 0, 0), set(), ())
        cache.claim_counts[desk] = (future, {"L-goldbach-0": (1, 0)})
        rankings_data = ({"all_time": [{"handle": "alice", "points": 1}], "hour": []}, {})
        cache.rankings_snapshots[desk] = (future, rankings_data)
        gen_before = cache.gen.get(desk, 0)

        cache.invalidate_rankings(desk, soft=True)

        # Rankings snapshot moved to stale for SWR refresh.
        self.assertNotIn(desk, cache.rankings_snapshots)
        self.assertIn(desk, cache.rankings_snapshots_stale)
        self.assertIs(cache.rankings_snapshots_stale[desk][1], rankings_data)
        # Snapshot, generation, claim_counts, _scope_refs_cache and global_graph stay completely intact.
        self.assertIs(cache.snapshots[desk], snap_payload)
        self.assertEqual(cache.gen.get(desk, 0), gen_before)
        self.assertIn(desk, cache.claim_counts)
        self.assertIn(desk, cache._scope_refs_cache)
        self.assertIs(cache.global_graph, cached_graph)
        self.assertEqual(board.global_graph_snapshot(cache, desks), graph)

        # Hard rankings invalidation clears stale too without touching board snapshot.
        cache.invalidate_rankings(desk, soft=False)
        self.assertNotIn(desk, cache.rankings_snapshots_stale)
        self.assertIs(cache.snapshots[desk], snap_payload)
        self.assertIs(cache.global_graph, cached_graph)

    def test_display_renew_heartbeat_prefers_invalidate_rankings_cache(self):
        cache = BoardCache()
        desk = _DeskStub("goldbach", gap_count=1)
        desk.dispatch = lambda path, body, headers, client_ip, raw: (200, {"credited_now": 1, "gap": "L-goldbach-0"})
        desk_invalidated = []
        rankings_invalidated = []
        app = SimpleNamespace(
            DESKS={"goldbach": desk},
            BOARD_CACHE=cache,
            CONTROL_PLANE=None,
            invalidate_desk_cache=lambda d, **kw: desk_invalidated.append((d, kw)),
            invalidate_rankings_cache=lambda d, *, soft=True: rankings_invalidated.append((d, soft)),
        )

        handler = _CapturePostHandler(app, {"lease_id": 1})
        handler.desk_post(desk, "/api/desk/display-renew", "goldbach")

        self.assertEqual(handler.response[0], 200)
        self.assertEqual(rankings_invalidated, [(desk, True)])
        self.assertEqual(desk_invalidated, [])


class Batch7BoundedPrewarmTests(unittest.TestCase):
    def test_warm_desks_warms_primary_and_hottest_within_budget_then_background_skips_hidden(self):
        cache = BoardCache()
        primary = _DeskStub("goldbach", gap_count=10)
        hot_a = _DeskStub("langlands-bridges", gap_count=500)
        hot_b = _DeskStub("erdos", gap_count=200)
        tail_c = _DeskStub("bsd", gap_count=50)
        tail_d = _DeskStub("legendre", gap_count=20)
        hidden_e = _DeskStub("secret-desk", gap_count=999)
        desks = {d.slug: d for d in (primary, hot_a, hot_b, tail_c, tail_d, hidden_e)}

        built_order: list[str] = []

        def fake_research_status(desk, **_kw):
            built_order.append(desk.slug)
            return {
                "gaps": [{"id": gid, "resolved": False, "depends_on": []} for gid in desk.gaps],
                "counts": {"accepted": 0, "published": len(desk.gaps)},
            }

        stop = Event()
        app = SimpleNamespace(
            DESK=primary,
            DESKS=desks,
            BOARD_CACHE=cache,
            CONTROL_PLANE=SimpleNamespace(store=SimpleNamespace(hidden_desk_slugs=lambda: {"secret-desk"})),
            research_status=fake_research_status,
        )

        thread = board.warm_desks(
            app,
            sync_budget_s=10.0,
            sync_max_desks=3,
            background=True,
            stop_event=stop,
            yield_s=0.0,
        )
        # Primary + top 2 hottest non-hidden desks warmed synchronously before returning.
        self.assertEqual(built_order[:3], ["goldbach", "langlands-bridges", "erdos"])
        self.assertIsNotNone(cache.global_graph)
        self.assertIsNotNone(thread)
        thread.join(timeout=3.0)
        self.assertFalse(thread.is_alive())

        # Background thread warmed remaining public desks in size order, skipping hidden desk.
        self.assertEqual(built_order, ["goldbach", "langlands-bridges", "erdos", "bsd", "legendre"])
        self.assertNotIn(hidden_e, cache.snapshots)
        for d in (primary, hot_a, hot_b, tail_c, tail_d):
            self.assertIn(d, cache.snapshots)
        # Background builds were accounted as background (not foreground).
        self.assertEqual(cache.snapshot_foreground_builds, 3)
        self.assertEqual(cache.snapshot_builds, 5)

    def test_warm_desks_respects_sync_budget_and_stop_event(self):
        cache = BoardCache()
        primary = _DeskStub("goldbach", gap_count=10)
        hot_a = _DeskStub("langlands-bridges", gap_count=500)
        hot_b = _DeskStub("erdos", gap_count=200)
        desks = {d.slug: d for d in (primary, hot_a, hot_b)}
        built: list[str] = []

        def fake_research_status(desk, **_kw):
            built.append(desk.slug)
            return {"gaps": [], "counts": {"accepted": 0, "published": 0}}

        stop = Event()
        app = SimpleNamespace(
            DESK=primary,
            DESKS=desks,
            BOARD_CACHE=cache,
            CONTROL_PLANE=None,
            research_status=fake_research_status,
        )

        # sync_budget_s=0 stops synchronous secondary warming immediately after primary.
        stop.set()
        thread = board.warm_desks(
            app,
            sync_budget_s=0.0,
            sync_max_desks=6,
            background=True,
            stop_event=stop,
            yield_s=0.0,
        )
        self.assertIsNone(thread)
        self.assertEqual(built, ["goldbach"])

    def test_warm_desks_background_skips_desks_already_warmed_by_foreground(self):
        cache = BoardCache()
        primary = _DeskStub("goldbach", gap_count=10)
        hot_a = _DeskStub("langlands-bridges", gap_count=500)
        desks = {d.slug: d for d in (primary, hot_a)}
        # Pre-populate hot_a as if a foreground request already built it.
        cache.snapshots[hot_a] = (time.monotonic() + 300, {"gaps": []}, {"by_id": {}})
        built: list[str] = []

        def fake_research_status(desk, **_kw):
            built.append(desk.slug)
            return {"gaps": [], "counts": {"accepted": 0, "published": 0}}

        app = SimpleNamespace(
            DESK=primary,
            DESKS=desks,
            BOARD_CACHE=cache,
            CONTROL_PLANE=None,
            research_status=fake_research_status,
        )

        thread = board.warm_desks(
            app,
            sync_budget_s=0.0,
            sync_max_desks=1,
            background=True,
            stop_event=Event(),
            yield_s=0.0,
        )
        if thread is not None:
            thread.join(timeout=3.0)
        self.assertEqual(built, ["goldbach"])


if __name__ == "__main__":
    unittest.main()
