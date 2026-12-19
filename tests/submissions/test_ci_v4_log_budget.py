"""Optional owner log reads share a short budget and never queue other requests."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from deploy.web.control_plane import ci_v4
from deploy.web.control_plane.router import ControlPlane


class LogBudgetTests(unittest.TestCase):
    def setUp(self):
        self.client = ci_v4.CiV4Client(base_url="https://ci.invalid", token="test")
        self.clock = 100.0
        self.enterContext(patch.object(ci_v4, "time", SimpleNamespace(monotonic=lambda: self.clock)))
        self.opener = self.enterContext(patch.object(ci_v4.urllib.request, "build_opener")).return_value

    def test_busy_client_returns_stage_and_releases_slots_after_failure(self):
        count = ci_v4._LOG_CONCURRENCY
        entered, release = Barrier(count + 1, timeout=5), Event()

        def blocked(*args, **kwargs):
            entered.wait()
            release.wait(5)
            raise TimeoutError

        store = Mock()
        store.get_ci_v4_job_for_desk_submission.return_value = {
            "id": "job", "stage": "checking", "ci_v4_dispatched_at": 1,
        }
        cp = SimpleNamespace(store=store, ci_v4_dispatcher=SimpleNamespace(client=self.client))
        other = ci_v4.CiV4Client(token="other")
        sample = (200, {"total_bytes": 2, "content": "ok"})
        with patch.object(self.client, "get_job_log", side_effect=blocked) as fetch, \
                ThreadPoolExecutor(max_workers=count) as pool:
            jobs = [pool.submit(self.client.fetch_job_log_tail, str(i)) for i in range(count)]
            try:
                entered.wait()
                result = ControlPlane.fetch_ci_v4_log_fields(cp, desk_submission_id="s", include_stage=True)
                self.assertEqual(result, {"ci_stage": "checking"})
                self.assertEqual(fetch.call_count, count)
                with patch.object(other, "get_job_log", return_value=sample):
                    self.assertEqual(other.fetch_job_log_tail("j")["ci_log"], "ok")
                with patch.object(self.client, "_open", return_value=(200, {})) as send:
                    self.client.cancel_job("job")
                    send.assert_called_once()
            finally:
                release.set()
            for job in jobs:
                self.assertIsNone(job.result(timeout=5))
        with patch.object(self.client, "get_job_log", return_value=sample):
            self.assertEqual(self.client.fetch_job_log_tail("j")["ci_log"], "ok")

    def test_head_and_tail_share_remaining_time_and_sanitize_the_selected_log(self):
        def read(job_id, *, offset, limit, timeout_s):
            self.clock += 0.5 if offset else 1.75
            text = "head" if offset == 0 else "partial\nok https://example.invalid/job?signature=secret"
            return 200, {"job_id": job_id, "total_bytes": 4096, "content": text}

        with patch.object(self.client, "get_job_log", side_effect=read) as fetch:
            result = self.client.fetch_job_log_tail("j", max_bytes=1024)
        self.assertEqual([c.kwargs["offset"] for c in fetch.call_args_list], [0, 3072])
        self.assertEqual([c.kwargs["timeout_s"] for c in fetch.call_args_list], [2.5, 0.75])
        self.assertEqual(result, {"ci_log": "ok https://example.invalid/job?<redacted>",
                                  "ci_log_bytes": 4096, "ci_log_truncated": True})

    def test_expired_budget_or_invalid_tail_keeps_only_the_sanitized_head(self):
        head = {"total_bytes": 4096, "content": "https://example.invalid/head?token=secret"}
        for expired in (True, False):
            def read(job_id, *, offset, **kwargs):
                self.clock += 0.5 if expired else 0.1
                return 200, head if offset == 0 else {"job_id": "other", "content": "private"}

            with patch.object(self.client, "get_job_log", side_effect=read) as fetch:
                result = self.client.fetch_job_log_tail("j", max_bytes=1024, timeout_s=0.5)
            self.assertEqual(fetch.call_count, 1 if expired else 2)
            self.assertEqual(result, {"ci_log": "https://example.invalid/head?<redacted>",
                                      "ci_log_bytes": 4096, "ci_log_truncated": True})

    def test_invalid_first_part_does_not_break_status(self):
        for data in (None, {}, {"total_bytes": "bad", "content": "x"}, {"content": []},
                     {"total_bytes": -1, "content": "x"}, {"content": "\ud800"},
                     {"content": "x" * 1025}, {"content": "sensitive", "job_id": "other"}):
            with self.subTest(data_type=type(data)), patch.object(self.client, "get_job_log", return_value=(200, data)):
                self.assertIsNone(self.client.fetch_job_log_tail("j", max_bytes=1024))

    def test_fragmented_body_stops_between_reads_and_closes_response(self):
        def fragment(size):
            self.clock += 1.0
            return b" "

        response = BytesIO()
        response.read1 = Mock(side_effect=fragment)
        self.opener.open.return_value = response
        self.assertIsNone(self.client.fetch_job_log_tail("j"))
        self.assertEqual(response.read1.call_count, 3)
        self.assertTrue(response.closed)

    def test_oversized_wire_response_and_http_errors_do_not_affect_dispatch(self):
        response = BytesIO(b" " * 65536 + b'{"content":"ok"}')
        response.status = 200
        self.opener.open.return_value = response
        self.assertIsNone(self.client.fetch_job_log_tail("j", max_bytes=1024))
        self.assertTrue(response.closed)
        error = HTTPError("https://ci.invalid", 422, "invalid", {}, BytesIO(b'{"detail":"pending"}'))
        self.opener.open.side_effect = error
        with self.assertRaises(ci_v4.CiV4HttpError) as caught:
            self.client.cancel_job("j")
        self.assertEqual(caught.exception.body, {"detail": "pending"})
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], self.client.timeout_s)
