"""Offline tests for the short-lived CI log cache used by /api/desk/status polls."""

import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deploy.web import handler_post
from deploy.web.control_plane import ci_v4, router


class DeskStatusLogCacheTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.enterContext(patch.object(router, "time", SimpleNamespace(monotonic=lambda: self.now[0], time=time.time)))
        self.store = Mock()
        self.store.get_ci_v4_job_for_desk_submission.return_value = {
            "id": "job-1", "stage": "compiling", "ci_v4_dispatched_at": 1,
        }
        self.entry = {"ci_log": "hello", "ci_log_bytes": 5, "ci_log_truncated": False}
        self.fetch = Mock(return_value=dict(self.entry))
        self.client = SimpleNamespace(token="ci-token", fetch_job_log_tail=self.fetch)
        self.cp = router.ControlPlane.__new__(router.ControlPlane)
        self.cp.store = self.store
        self.cp.ci_v4_dispatcher = SimpleNamespace(client=self.client)
        self.cp._ci_log_cache = {}
        self.cp._ci_log_cache_lock = threading.Lock()

    def call(self):
        return router.ControlPlane.fetch_ci_v4_log_fields(
            self.cp, desk_submission_id="desk-sub", include_stage=True, use_cache=True
        )

    def test_successful_log_is_reused_briefly(self):
        first = self.call()
        second = self.call()
        self.assertEqual(first.get("ci_log"), "hello")
        self.assertEqual(second.get("ci_log"), "hello")
        self.assertEqual(self.fetch.call_count, 1)
        self.now[0] += router.ControlPlane._CI_LOG_SUCCESS_CACHE_S + 0.1
        self.call()
        self.assertEqual(self.fetch.call_count, 2)

    def test_failed_log_fetch_is_negatively_cached_but_stage_stays_fresh(self):
        self.fetch.return_value = None
        first = self.call()
        self.assertNotIn("ci_log", first)
        self.assertEqual(first.get("ci_stage"), "compiling")
        self.store.get_ci_v4_job_for_desk_submission.return_value = {
            "id": "job-1", "stage": "replaying", "ci_v4_dispatched_at": 1,
        }
        second = self.call()
        self.assertNotIn("ci_log", second)
        self.assertEqual(second.get("ci_stage"), "replaying")
        self.assertEqual(self.fetch.call_count, 1)
        self.now[0] += 12.1
        self.call()
        self.assertEqual(self.fetch.call_count, 2)

    def test_missing_token_is_not_negatively_cached(self):
        self.client.token = ""
        self.fetch.return_value = None
        self.call()
        self.call()
        self.assertEqual(self.fetch.call_count, 2)

    def test_cache_can_be_bypassed_for_direct_owner_reads(self):
        self.call()
        router.ControlPlane.fetch_ci_v4_log_fields(
            self.cp, desk_submission_id="desk-sub", include_stage=True, use_cache=False
        )
        self.assertEqual(self.fetch.call_count, 2)

    def test_empty_log_and_busy_slots_do_not_trigger_long_negative_cache(self):
        client = ci_v4.CiV4Client(base_url="https://ci.invalid", token="ci-token")
        self.cp.ci_v4_dispatcher = SimpleNamespace(client=client)
        self.enterContext(patch.object(ci_v4, "time", SimpleNamespace(monotonic=lambda: self.now[0])))

        # 404 (log not created yet) uses short empty TTL (2s), not 12s failure TTL.
        with patch.object(client, "get_job_log", side_effect=ci_v4.CiV4HttpError(404, {"code": "not_found"})) as fetch:
            self.assertNotIn("ci_log", self.call())
            self.assertNotIn("ci_log", self.call())
            self.assertEqual(fetch.call_count, 1)
            self.now[0] += 2.1
            self.call()
            self.assertEqual(fetch.call_count, 2)

        # Empty 200 (0 bytes) also uses short 2s empty TTL.
        self.cp._ci_log_cache.clear()
        with patch.object(client, "get_job_log", return_value=(200, {"job_id": "job-1", "total_bytes": 0, "content": ""})) as fetch:
            self.call()
            self.now[0] += 2.1
            self.call()
            self.assertEqual(fetch.call_count, 2)

        # Local semaphore saturation ("busy") must not write a negative cache entry.
        self.cp._ci_log_cache.clear()
        for _ in range(ci_v4._LOG_CONCURRENCY):
            self.assertTrue(client._log_slots.acquire(blocking=False))
        try:
            self.assertNotIn("ci_log", self.call())
        finally:
            for _ in range(ci_v4._LOG_CONCURRENCY):
                client._log_slots.release()
        self.assertEqual(self.cp._ci_log_cache, {})
        with patch.object(client, "get_job_log", return_value=(200, {"job_id": "job-1", "total_bytes": 2, "content": "ok"})):
            self.assertEqual(self.call().get("ci_log"), "ok")

        # True upstream failure (502 / TimeoutError) still uses the 12s negative TTL.
        self.cp._ci_log_cache.clear()
        with patch.object(client, "get_job_log", side_effect=TimeoutError("slow")) as fetch:
            self.call()
            self.now[0] += 5.0
            self.call()
            self.assertEqual(fetch.call_count, 1)
            self.now[0] += 7.1
            self.call()
            self.assertEqual(fetch.call_count, 2)

    def test_terminal_job_state_bypasses_cached_log_and_negative_cache(self):
        self.store.get_ci_v4_job_for_desk_submission.return_value = {
            "id": "job-1", "state": "running", "stage": "compiling", "ci_v4_dispatched_at": 1,
        }
        self.fetch.return_value = None
        self.assertNotIn("ci_log", self.call())
        self.assertEqual(self.fetch.call_count, 1)

        # Job transitions to terminal "completed" within the 12s window: must fetch fresh final log.
        self.store.get_ci_v4_job_for_desk_submission.return_value = {
            "id": "job-1", "state": "completed", "stage": "rejected", "ci_v4_dispatched_at": 1,
        }
        self.fetch.return_value = {"ci_log": "lean error: unknown identifier", "ci_log_bytes": 30, "ci_log_truncated": False}
        final = self.call()
        self.assertEqual(final.get("ci_log"), "lean error: unknown identifier")
        self.assertEqual(self.fetch.call_count, 2)

        # Subsequent terminal polls reuse the immutable final log for 300s without hitting CI again.
        self.now[0] += 120.0
        cached_final = self.call()
        self.assertEqual(cached_final.get("ci_log"), "lean error: unknown identifier")
        self.assertEqual(self.fetch.call_count, 2)

        # After 300s TTL expires (or webhook invalidation), terminal log refreshes cleanly.
        self.now[0] += 181.0
        self.call()
        self.assertEqual(self.fetch.call_count, 3)

    def test_terminal_empty_log_uses_short_ttl_not_terminal_300s_ttl(self):
        client = ci_v4.CiV4Client(base_url="https://ci.invalid", token="ci-token")
        self.cp.ci_v4_dispatcher = SimpleNamespace(client=client)
        self.enterContext(patch.object(ci_v4, "time", SimpleNamespace(monotonic=lambda: self.now[0])))
        self.store.get_ci_v4_job_for_desk_submission.return_value = {
            "id": "job-1", "state": "completed", "stage": "rejected", "ci_v4_dispatched_at": 1,
        }
        with patch.object(client, "get_job_log", return_value=(200, {"job_id": "job-1", "total_bytes": 0, "content": ""})) as fetch:
            self.assertNotIn("ci_log", self.call())
            self.assertNotIn("ci_log", self.call())
            self.assertEqual(fetch.call_count, 1)
            self.now[0] += 2.1
            self.call()
            self.assertEqual(fetch.call_count, 2)

    def test_webhook_event_invalidates_ci_log_cache(self):
        self.fetch.return_value = None
        self.call()
        self.assertEqual(len(self.cp._ci_log_cache), 1)
        self.cp.app_view = None
        self.cp._sync_completed_job_outcome = Mock()
        router.ControlPlane._handle_ci_v4_event_outcome(
            self.cp, {"job_id": "job-1"}, {"job_id": "job-1", "event_type": "running"}
        )
        self.assertEqual(self.cp._ci_log_cache, {})

        self.call()
        self.assertEqual(len(self.cp._ci_log_cache), 1)
        router.ControlPlane._handle_ci_v4_event_outcome(
            self.cp, {"job_id": "job-1"}, {"job_id": "job-1", "verdict": "rejected"}
        )
        self.assertEqual(self.cp._ci_log_cache, {})

    def test_stale_failure_does_not_overwrite_newer_successful_log(self):
        entered = threading.Event()
        release = threading.Event()
        calls = [0]

        def interleaved(job_id, *, max_bytes):
            calls[0] += 1
            if calls[0] == 1:
                entered.set()
                release.wait(timeout=5)
                self.now[0] = 102.5
                return None
            self.now[0] = 101.05
            return {"ci_log": "fresh-log", "ci_log_bytes": 9, "ci_log_truncated": False}

        self.client.fetch_job_log_tail = interleaved
        t = threading.Thread(target=self.call)
        t.start()
        self.assertTrue(entered.wait(timeout=5))
        self.now[0] = 101.0
        fresh = self.call()
        self.assertEqual(fresh.get("ci_log"), "fresh-log")
        release.set()
        t.join(timeout=5)
        # Subsequent poll within 3s of 101.05 must still return fresh-log, not the stale None.
        self.now[0] = 102.6
        self.assertEqual(self.call().get("ci_log"), "fresh-log")

    def test_cache_eviction_respects_ttl_and_max_entries_bound(self):
        orig_max = router.ControlPlane._CI_LOG_CACHE_MAX_ENTRIES
        self.enterContext(patch.object(router.ControlPlane, "_CI_LOG_CACHE_MAX_ENTRIES", 4))
        try:
            for i in range(6):
                self.store.get_ci_v4_job_for_desk_submission.return_value = {
                    "id": f"job-{i}", "state": "running", "stage": "compiling", "ci_v4_dispatched_at": 1,
                }
                self.now[0] += 0.1
                self.call()
            self.assertLessEqual(len(self.cp._ci_log_cache), 4)
            # Expired entries are purged on overflow using real TTL, not 5x TTL.
            self.now[0] += router.ControlPlane._CI_LOG_SUCCESS_CACHE_S + 1.0
            self.store.get_ci_v4_job_for_desk_submission.return_value = {
                "id": "job-fresh", "state": "running", "stage": "compiling", "ci_v4_dispatched_at": 1,
            }
            self.call()
            self.assertEqual(list(self.cp._ci_log_cache.keys()), [("job-fresh", ci_v4.DEFAULT_LOG_TAIL_BYTES, "active")])
        finally:
            self.assertEqual(orig_max, 512)

    def test_desk_status_handler_uses_cache_for_active_and_terminal_states(self):
        seen_use_cache = []

        class FakeHandler(handler_post.PostRoutesMixin):
            def __init__(self, state):
                self.headers = {"Content-Length": "2"}
                self.connection = SimpleNamespace(settimeout=lambda _t: None)
                self.rfile = SimpleNamespace(read=lambda _n: b"{}")
                self.replies = []
                self.cp = SimpleNamespace(
                    store=SimpleNamespace(),
                    fetch_ci_v4_log_fields=lambda **kw: (seen_use_cache.append(kw["use_cache"]) or {}),
                )
                self.APP = SimpleNamespace(CONTROL_PLANE=self.cp, BOARD_CACHE=Mock(), METRICS=Mock())
                self._state = state

            def client_ip(self):
                return "127.0.0.1"

            def reply(self, status, body, *args, **kwargs):
                self.replies.append((status, body))

        for state in ("checking", "rejected", "accepted"):
            h = FakeHandler(state)
            desk = SimpleNamespace(dispatch=lambda *a, **kw: (200, {"state": state, "submission_id": "sub-1"}))
            h.desk_post(desk, "/api/desk/status", "goldbach")
            self.assertTrue(seen_use_cache[-1])


if __name__ == "__main__":
    unittest.main()
