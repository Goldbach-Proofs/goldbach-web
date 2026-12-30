"""Batch 5 PR 2 regression tests:
- Tightened ControlPlane status CI v4 log fetch timeout (_CI_LOG_STATUS_TIMEOUT_S <= 1.0) & inflight wait
- Stale-While-Revalidate (SWR) for active /api/desk/status CI log polls when dispatcher is enabled
- Pre-encoded LRU + single-flight + ETag/304 + write_epoch invalidation for GET /api/v1/projects/<slug>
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

from deploy.web.control_plane import ci_v4, router
from deploy.web.control_plane.routes import projects as projects_route
from deploy.web.control_plane.routes.request import Request
from deploy.web.control_plane.store import PlatformStore


class _FakeHandler:
    def __init__(self, headers: dict[str, str] | None = None):
        self.headers = dict(headers or {})
        self.replies: list[tuple[int, bytes, dict]] = []

    def reply(self, status: int, body: bytes, content_type: str = "application/json", **kwargs):
        self.replies.append((status, body, kwargs))


class Batch5DeskStatusAndProjectsCacheTests(unittest.TestCase):
    def test_ci_log_timeout_and_swr_active_poll_return_immediately(self):
        self.assertLessEqual(router.ControlPlane._CI_LOG_STATUS_TIMEOUT_S, 1.0)
        self.assertLessEqual(router.ControlPlane._CI_LOG_INFLIGHT_WAIT_S, 1.5)
        self.assertEqual(ci_v4._LOG_TIMEOUT_S, 2.5)

        # Verify real CiV4Client receives the tighter ControlPlane status timeout budget.
        seen_timeouts: list[float] = []
        real_client = ci_v4.CiV4Client(base_url="https://ci.invalid", token="ci-token")
        cp_budget = router.ControlPlane.__new__(router.ControlPlane)
        cp_budget.ci_v4_dispatcher = SimpleNamespace(client=real_client)
        cp_budget._ci_log_cache = {}
        cp_budget._ci_log_cache_lock = threading.Lock()
        cp_budget._ci_log_inflight = {}
        cp_budget._ci_log_swr_enabled = False
        cp_budget._ci_log_swr_refreshing = set()

        def capture_get(job_id, *, offset, limit, timeout_s):
            seen_timeouts.append(timeout_s)
            return 200, {"job_id": job_id, "total_bytes": 2, "content": "ok"}

        with patch.object(real_client, "get_job_log", side_effect=capture_get):
            out = cp_budget._fetch_log_tail_cached("job-budget", 4096, terminal=False)
        self.assertEqual(out["ci_log"], "ok")
        self.assertEqual(len(seen_timeouts), 1)
        self.assertLessEqual(seen_timeouts[0], router.ControlPlane._CI_LOG_STATUS_TIMEOUT_S)

        now = [100.0]
        bg_started = threading.Event()
        bg_release = threading.Event()
        calls = 0

        def fake_fetch(job_id, *, max_bytes=0):
            nonlocal calls
            calls += 1
            if calls == 1:
                return "ok", {"ci_log": "initial-log", "ci_log_bytes": 11, "ci_log_truncated": False}
            bg_started.set()
            bg_release.wait(timeout=5.0)
            return "ok", {"ci_log": "refreshed-log", "ci_log_bytes": 13, "ci_log_truncated": False}

        client = SimpleNamespace(token="ci-token", fetch_job_log_tail_with_status=fake_fetch)
        cp = router.ControlPlane.__new__(router.ControlPlane)
        cp.ci_v4_dispatcher = SimpleNamespace(client=client)
        cp._ci_log_cache = {}
        cp._ci_log_cache_lock = threading.Lock()
        cp._ci_log_inflight = {}
        cp._ci_log_swr_enabled = True
        cp._ci_log_swr_refreshing = set()

        with patch.object(router, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time)):
            # Cold fetch populates cache.
            first = cp._fetch_log_tail_cached("job-swr", 4096, terminal=False)
            self.assertEqual(first["ci_log"], "initial-log")
            self.assertEqual(calls, 1)

            # Advance past fresh TTL (6s) but inside stale window (30s):
            # caller must return stale payload immediately without blocking on slow upstream.
            now[0] += cp._CI_LOG_SUCCESS_CACHE_S + 1.0
            t0 = time.monotonic()
            stale = cp._fetch_log_tail_cached("job-swr", 4096, terminal=False)
            self.assertLess(time.monotonic() - t0, 0.2)
            self.assertEqual(stale["ci_log"], "initial-log")
            self.assertTrue(bg_started.wait(timeout=3.0))

            # Duplicate poll while background refresh is in flight must not spawn another fetch.
            stale2 = cp._fetch_log_tail_cached("job-swr", 4096, terminal=False)
            self.assertEqual(stale2["ci_log"], "initial-log")
            self.assertEqual(calls, 2)

            # Release background refresh and wait for updated cache entry to land.
            now[0] += 0.5
            bg_release.set()
            deadline = time.monotonic() + 3.0
            refreshed = None
            while time.monotonic() < deadline:
                refreshed = cp._fetch_log_tail_cached("job-swr", 4096, terminal=False)
                if refreshed and refreshed.get("ci_log") == "refreshed-log":
                    break
                time.sleep(0.01)
            self.assertEqual(refreshed["ci_log"], "refreshed-log")
            self.assertEqual(calls, 2)

    def test_project_overview_cache_single_flight_etag_and_write_invalidation(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                calls = 0
                entered = threading.Event()
                release = threading.Event()

                def slow_progress(_store, slug, _now):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        entered.set()
                        release.wait(timeout=5.0)
                    return [
                        {
                            "id": f"T00000{calls}",
                            "module": f"Mod{calls}",
                            "goal": "Goal",
                            "state": "ready",
                            "waiting": [],
                            "dependencies": [],
                            "acceptance": "ok",
                            "location": "§1",
                            "source": "https://example.org",
                        }
                    ]

                cfg = {
                    "phase": "active",
                    "title": {"zh": "测试工程", "en": "Test Project"},
                    "repository": "Goldbach-Proofs/example",
                    "root": "lean/Conjectures/Test",
                    "papers": [],
                }
                plane = router.ControlPlane.__new__(router.ControlPlane)
                plane.store = store

                with (
                    patch.object(store, "_pg_task_read_cache_enabled", return_value=True),
                    patch.dict(projects_route.PROJECTS, {"demo-proj": cfg}, clear=False),
                    patch.object(store, "hidden_desk_slugs", return_value=set()),
                    patch.object(projects_route, "progress", side_effect=slow_progress),
                    patch.object(projects_route, "project_prompt", return_value="prompt"),
                ):
                    def run_req(headers=None, query=None):
                        h = _FakeHandler(headers)
                        req = Request(
                            plane=plane,
                            handler=h,
                            method="GET",
                            path="/api/v1/projects/demo-proj",
                            query=query or {"lang": ["zh"], "view": ["board"]},
                        )
                        projects_route.overview(req, "demo-proj")
                        return h.replies[0]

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
                        self.assertIn(b"T000001", body)
                        self.assertEqual(kw["etag"], etag)

                    # Conditional request hits 304 without calling progress().
                    status_304, body_304, _ = run_req(headers={"If-None-Match": etag})
                    self.assertEqual(status_304, 304)
                    self.assertEqual(body_304, b"")
                    self.assertEqual(calls, 1)

                    # Unrelated operational write (_tx(catalogue=False)) must NOT churn project overview cache.
                    with store._tx(catalogue=False):
                        pass
                    status_still_304, body_still_304, _ = run_req(headers={"If-None-Match": etag})
                    self.assertEqual(status_still_304, 304)
                    self.assertEqual(body_still_304, b"")
                    self.assertEqual(calls, 1)

                    # Project write (_tx(catalogue=False, project=True)) bumps _project_epoch -> instant invalidation.
                    with store._tx(catalogue=False, project=True):
                        pass
                    status_fresh, body_fresh, _ = run_req()
                    self.assertEqual(status_fresh, 200)
                    self.assertIn(b"T000002", body_fresh)
                    self.assertEqual(calls, 2)

                    # Catalogue/visibility write (_tx(catalogue=True)) also invalidates project overview immediately.
                    with store._tx(catalogue=True):
                        pass
                    status_cat, body_cat, _ = run_req()
                    self.assertEqual(status_cat, 200)
                    self.assertIn(b"T000003", body_cat)
                    self.assertEqual(calls, 3)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
