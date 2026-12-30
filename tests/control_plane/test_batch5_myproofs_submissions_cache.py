"""Batch 5 PR 1 regression tests:
- /api/frontend/my-proofs accepted-history & page-level LRU + single-flight caches
- Instant invalidation on accepted verdicts and catalogue epoch changes (rejections preserve cache)
- /api/v1/submissions public list pre-encoded LRU + single-flight + ETag/304 + write_epoch invalidation
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web import board, my_proofs, share
from deploy.web.control_plane import router
from deploy.web.control_plane.routes import submissions as submissions_route
from deploy.web.control_plane.routes.request import Request
from deploy.web.control_plane.store import PlatformStore


class _FakeHandler:
    def __init__(self, headers: dict[str, str] | None = None):
        self.headers = dict(headers or {})
        self.replies: list[tuple[int, bytes, dict]] = []

    def reply(self, status: int, body: bytes, content_type: str = "application/json", **kwargs):
        self.replies.append((status, body, kwargs))


class Batch5MyProofsAndSubmissionsCacheTests(unittest.TestCase):
    def _make_my_proofs_app(self):
        cache = board.BoardCache()

        class _Desk:
            slug = "goldbach"
            gaps: dict = {}

        desk = _Desk()
        list_calls = 0
        task_calls = 0
        entered = threading.Event()
        release = threading.Event()
        block_first = [False]

        class _Store:
            def __init__(self):
                self._catalogue_epoch = 1
                self.three_db_lifecycle = None

            def hidden_desk_slugs(self):
                return set()

            def list_accepted_submissions(self, *, handle, public_only=False):
                nonlocal list_calls
                list_calls += 1
                if block_first[0] and list_calls == 1:
                    entered.set()
                    release.wait(timeout=5.0)
                return [
                    {
                        "id": "sub-1", "desk": "goldbach", "task_id": "L-1", "kind": "prove",
                        "module": "Goldbach.One", "handle": handle, "points_awarded": 10,
                        "created_at": 100, "finished_at": 120,
                    },
                    {
                        "id": "sub-2", "desk": "goldbach", "task_id": "L-2", "kind": "prove",
                        "module": "Goldbach.Two", "handle": handle, "points_awarded": 20,
                        "created_at": 110, "finished_at": 130,
                    },
                ]

            def get_public_tasks(self, task_ids):
                nonlocal task_calls
                task_calls += 1
                return {
                    tid: {
                        "id": tid, "desk": "goldbach", "module": f"Goldbach.{tid}",
                        "file": f"Goldbach/{tid}.lean", "points": 10,
                        "battle_rating": {"rarity": "SSR", "power": 70},
                        "plain_statement": {"zh": f"命题 {tid}", "en": f"Task {tid}"},
                        "brief": {"zh": "", "en": ""}, "statement": f"theorem {tid} : True := trivial",
                    }
                    for tid in task_ids
                }

        store = _Store()
        app = SimpleNamespace(
            BOARD_CACHE=cache,
            DESKS={"goldbach": desk},
            PROBLEMS={},
            CONTROL_PLANE=SimpleNamespace(store=store),
            board_snapshot=lambda _d: {"gaps": []},
        )
        return app, store, desk, cache, lambda: (list_calls, task_calls), entered, release, block_first

    def test_my_proofs_caches_page_and_history_with_single_flight_and_precise_invalidation(self):
        app, store, desk, cache, counts, entered, release, block_first = self._make_my_proofs_app()
        with patch.object(my_proofs, "_share_rating_map", return_value={"L-1": {"rarity": "SSR", "power": 70}, "L-2": {"rarity": "R", "power": 40}}):
            # 1. Concurrent identical requests collapse via single-flight to 1 list + 1 task hydration.
            block_first[0] = True
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(my_proofs.build, app, handle="Octocat", state="public", page=1, limit=1)
                    for _ in range(4)
                ]
                self.assertTrue(entered.wait(timeout=3.0))
                time.sleep(0.03)
                release.set()
                results = [f.result(timeout=5.0) for f in futs]
            self.assertEqual(counts(), (1, 1))
            for res in results:
                self.assertEqual([i["task_id"] for i in res["items"]], ["L-2"])
                self.assertEqual(res["total"], 2)

            # 2. Switching page misses page cache, reuses cached accepted history, only hydrates page 2.
            page2 = my_proofs.build(app, handle="Octocat", state="public", page=2, limit=1)
            self.assertEqual([i["task_id"] for i in page2["items"]], ["L-1"])
            self.assertEqual(counts(), (1, 2))

            # 3. Rejection verdict (both verdict_gen and rejection_gen bump) keeps cache hot.
            cache.verdict_gen[desk] = cache.verdict_gen.get(desk, 0) + 1
            cache.rejection_gen[desk] = cache.rejection_gen.get(desk, 0) + 1
            my_proofs.build(app, handle="Octocat", state="public", page=1, limit=1)
            self.assertEqual(counts(), (1, 2))

            # 4. Accepted verdict (only verdict_gen bumps) invalidates immediately.
            cache.verdict_gen[desk] = cache.verdict_gen.get(desk, 0) + 1
            my_proofs.build(app, handle="Octocat", state="public", page=1, limit=1)
            self.assertEqual(counts(), (2, 3))

            # 5. Catalogue epoch change invalidates immediately.
            store._catalogue_epoch += 1
            my_proofs.build(app, handle="Octocat", state="public", page=1, limit=1)
            self.assertEqual(counts(), (3, 4))

    def test_my_proofs_swr_serves_stale_on_verdict_move_and_hard_invalidates_on_catalogue(self):
        app, store, desk, cache, counts, _entered, _release, _block = self._make_my_proofs_app()
        store._my_proofs_swr_enabled = True
        bg_started = threading.Event()
        bg_release = threading.Event()
        version = [1]
        orig_list = store.list_accepted_submissions

        def dynamic_list(*, handle, public_only=False):
            rows = orig_list(handle=handle, public_only=public_only)
            if version[0] == 2:
                bg_started.set()
                bg_release.wait(timeout=5.0)
                return rows + [{
                    "id": "sub-3", "desk": "goldbach", "task_id": "L-3", "kind": "prove",
                    "module": "Goldbach.Three", "handle": handle, "points_awarded": 30,
                    "created_at": 140, "finished_at": 150,
                }]
            return rows

        store.list_accepted_submissions = dynamic_list
        ratings = {
            "L-1": {"rarity": "SSR", "power": 70},
            "L-2": {"rarity": "R", "power": 40},
            "L-3": {"rarity": "UR", "power": 90},
        }
        with patch.object(my_proofs, "_share_rating_map", return_value=ratings):
            # Cold build caches page 1.
            first = my_proofs.build(app, handle="Octocat", state="public", page=1, limit=2)
            self.assertEqual(first["total"], 2)
            self.assertEqual(counts(), (1, 1))

            # Cross-desk accepted verdict moves verdict_gen: SWR returns cached page
            # immediately without blocking on slow DB refresh and updates in background.
            version[0] = 2
            cache.verdict_gen[desk] = cache.verdict_gen.get(desk, 0) + 1
            t0 = time.monotonic()
            stale = my_proofs.build(app, handle="Octocat", state="public", page=1, limit=2)
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(stale["total"], 2)
            self.assertTrue(bg_started.wait(timeout=3.0))

            # Duplicate poll while background refresh is active does not spawn a second build.
            stale2 = my_proofs.build(app, handle="Octocat", state="public", page=1, limit=2)
            self.assertEqual(stale2["total"], 2)
            self.assertEqual(counts()[0], 2)

            # Release background refresh and confirm updated cache is served.
            bg_release.set()
            deadline = time.monotonic() + 3.0
            refreshed = None
            while time.monotonic() < deadline:
                refreshed = my_proofs.build(app, handle="Octocat", state="public", page=1, limit=2)
                if refreshed["total"] == 3:
                    break
                time.sleep(0.01)
            self.assertEqual(refreshed["total"], 3)

            # Catalogue epoch change (e.g., hiding a desk) bypasses SWR and rebuilds synchronously.
            version[0] = 1
            store._catalogue_epoch += 1
            hard = my_proofs.build(app, handle="Octocat", state="public", page=1, limit=2)
            self.assertEqual(hard["total"], 2)

    def test_handle_card_ratings_swr_and_mid_build_retention(self):
        cache = board.BoardCache()

        class _Desk:
            slug = "goldbach"

        desk = _Desk()
        public = [(desk, "Goldbach")]
        builds = 0
        bg_started = threading.Event()
        bg_release = threading.Event()

        def fake_build(*args, **kwargs):
            nonlocal builds
            builds += 1
            if builds == 1:
                # Simulate another desk accepting a verdict mid-build.
                cache.invalidate(desk, verdicts=True, soft=True)
            elif builds == 2:
                bg_started.set()
                bg_release.wait(timeout=5.0)
            return {
                "totals": {"accepted": builds, "desks": 1, "points": 10 * builds},
                "highest": "UR",
                "grades": {"UR": builds},
                "desk_counts": {"goldbach": builds},
                "credited": {"goldbach": {f"L-{builds}"}},
                "ratings": {"goldbach": {f"L-{builds}": {"rarity": "UR", "power": 70}}},
            }

        with patch.object(share, "_build_handle_card_ratings", side_effect=fake_build):
            # Build 1 has a mid-build verdict move: stored soft-stale instead of discarded.
            r1 = share.handle_card_ratings(cache, public, lambda _d: {}, "Octocat", allow_stale=True)
            self.assertEqual(r1["totals"]["accepted"], 1)
            self.assertEqual(builds, 1)

            # Immediate next SWR caller receives soft-stale result without blocking and refreshes in bg.
            t0 = time.monotonic()
            r2 = share.handle_card_ratings(cache, public, lambda _d: {}, "Octocat", allow_stale=True)
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(r2["totals"]["accepted"], 1)
            self.assertTrue(bg_started.wait(timeout=3.0))

            bg_release.set()
            deadline = time.monotonic() + 3.0
            r3 = None
            while time.monotonic() < deadline:
                r3 = share.handle_card_ratings(cache, public, lambda _d: {}, "Octocat", allow_stale=True)
                if r3["totals"]["accepted"] == 2:
                    break
                time.sleep(0.01)
            self.assertEqual(r3["totals"]["accepted"], 2)
            self.assertEqual(builds, 2)

    def test_public_submissions_list_cache_single_flight_etag_and_write_invalidation(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                calls = 0
                entered = threading.Event()
                release = threading.Event()

                def slow_list(*, public_only=False, handle=None, task_id=None, limit=30):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        entered.set()
                        release.wait(timeout=5.0)
                    return [{"id": f"sub-{calls}", "state": "queued"}]

                plane = router.ControlPlane.__new__(router.ControlPlane)
                plane.store = store
                plane.optional_auth = lambda _h: None

                with (
                    patch.object(store, "_pg_task_read_cache_enabled", return_value=True),
                    patch.object(store, "list_submissions", side_effect=slow_list),
                ):
                    def run_req(headers=None):
                        h = _FakeHandler(headers)
                        req = Request(plane=plane, handler=h, method="GET", path="/api/v1/submissions", query={"limit": ["10"]})
                        submissions_route.list_submissions(req)
                        return h.replies[0]

                    # Concurrent callers collapse into a single list_submissions query.
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        futs = [pool.submit(run_req) for _ in range(4)]
                        self.assertTrue(entered.wait(timeout=3.0))
                        time.sleep(0.03)
                        release.set()
                        replies = [f.result(timeout=5.0) for f in futs]
                    self.assertEqual(calls, 1)
                    etag = replies[0][2]["etag"]
                    self.assertTrue(etag)
                    for status, body, kw in replies:
                        self.assertEqual(status, 200)
                        self.assertIn(b"sub-1", body)
                        self.assertEqual(kw["etag"], etag)

                    # Conditional request with matching ETag returns 304 without querying DB.
                    status_304, body_304, _ = run_req({"If-None-Match": etag})
                    self.assertEqual(status_304, 304)
                    self.assertEqual(body_304, b"")
                    self.assertEqual(calls, 1)

                    # Unrelated operational write (_tx(catalogue=False)) must NOT churn the public micro-cache.
                    with store._tx(catalogue=False):
                        pass
                    status_still_304, body_still_304, _ = run_req({"If-None-Match": etag})
                    self.assertEqual(status_still_304, 304)
                    self.assertEqual(body_still_304, b"")
                    self.assertEqual(calls, 1)

                    # Catalogue/visibility write (_tx(catalogue=True)) bumps _catalogue_epoch & invalidates immediately.
                    with store._tx(catalogue=True):
                        pass
                    status_fresh, body_fresh, _ = run_req()
                    self.assertEqual(status_fresh, 200)
                    self.assertIn(b"sub-2", body_fresh)
                    self.assertEqual(calls, 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
