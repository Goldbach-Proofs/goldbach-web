"""A runtime request is counted once and sent to one access log sink."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import json
import logging
import os
import time
import unittest
from unittest.mock import patch

from tests.control_plane import test_control_plane_integration as control

from web import logging_util


class RuntimeAccessTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LOG_DIR": ""}))
        self.site = control.ControlPlaneIntegrationTests()
        self.site.setUp()
        self.addCleanup(self.site.tearDown)
        self.rt = self.site.rt
        self.logs = self.site.state_dir / "logs"
        self.addCleanup(self.close_logs)

    def close_logs(self):
        for key, logger in list(logging_util._LOGGER_CACHE.items()):
            if key[1] in {str(self.logs / name) for name in ("access.jsonl", "events.jsonl")}:
                for handler in logger.handlers[:]:
                    logger.removeHandler(handler)
                    handler.close()
                del logging_util._LOGGER_CACHE[key]

    def records(self):
        return [json.loads(line) for file in self.logs.glob("access.jsonl*")
                for line in file.read_bytes().splitlines()]

    def test_access_is_not_duplicated_to_stderr_and_metrics_count_once(self):
        app = self.rt.current_app
        before = app.METRICS.snapshot()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status, headers, _ = self.site._req("GET", "/api/tools?probe=private")
            self.assertEqual(status, 200)
            self.assertEqual(self.site._req("HEAD", "/api/metrics")[0], 200)
        self.assertNotIn("/api/tools", stderr.getvalue())
        self.assertNotIn("/api/metrics", stderr.getvalue())
        first, second = self.records()
        self.assertEqual(first["request_id"], headers["X-Request-Id"])
        self.assertEqual((first["path"], second["method"], second["bytes"]), ("/api/tools", "HEAD", 0))
        after = app.METRICS.snapshot()
        self.assertEqual(after["requests"]["total"] - before["requests"]["total"], 1)
        self.assertEqual(after["excluded"]["self"] - before["excluded"]["self"], 1)

    def test_failed_file_write_or_rotation_uses_redacted_stderr(self):
        handler = self.rt.ACCESS_LOGGER.handlers[0]
        for rotate in (False, True):
            target, method = (handler, "doRollover") if rotate else (handler.stream, "write")
            stderr = io.StringIO()
            with self.subTest(rotate=rotate), redirect_stderr(stderr), patch.object(logging, "raiseExceptions", False), \
                    patch.object(handler, "shouldRollover", return_value=rotate), \
                    patch.object(target, method, side_effect=OSError("log unavailable")):
                status, headers, _ = self.site._req("GET", "/api/tools?probe=private")
                self.assertEqual(status, 200)
                row = json.loads(stderr.getvalue())
                self.assertEqual(row["request_id"], headers["X-Request-Id"])
                self.assertEqual(row["path"], "/api/tools")
                self.assertNotIn("private", stderr.getvalue())
        self.assertEqual(self.records(), [])
        self.assertEqual(self.site._req("GET", "/api/tools")[0], 200)
        self.assertEqual(len(self.records()), 1)

    def test_record_construction_error_logs_only_request_id_and_status(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), patch.object(self.rt, "classify_client", side_effect=ValueError("private")):
            status, headers, _ = self.site._req("GET", "/api/tools?probe=private")
        self.assertEqual(status, 200)
        self.assertEqual(stderr.getvalue().strip(),
                         f"access_log_error request_id={headers['X-Request-Id']} status=200")
        self.assertEqual(self.records(), [])

    def test_rotation_preserves_concurrent_requests_and_auth_rejections(self):
        limiter = self.rt.current_app.RATE_LIMITER
        before = limiter.snapshot()["auth_failures"]
        self.assertEqual(self.site._req("GET", "/health", headers={"X-Goldbach-Staging-Auth": ""})[0], 401)
        self.assertEqual(limiter.snapshot()["auth_failures"], before + 1)
        self.rt.ACCESS_LOGGER.handlers[0].rolloverAt = int(time.time()) - 1
        with ThreadPoolExecutor(6) as pool:
            replies = list(pool.map(lambda _: self.site._req("GET", "/api/tools"), range(12)))
        self.assertEqual(len(list(self.logs.glob("access.jsonl*"))), 2)
        rows = self.records()
        self.assertEqual(sum(row["status"] == 401 for row in rows), 1)
        self.assertCountEqual([row["request_id"] for row in rows if row["status"] == 200],
                              [headers["X-Request-Id"] for _, headers, _ in replies])

    def test_default_access_and_error_logging_remain_available(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), patch.object(self.rt, "ACCESS_LOGGER", None), \
                patch.object(self.rt, "_build_access_logger", return_value=None):
            self.assertEqual(self.site._req("GET", "/api/tools?probe=private")[0], 200)
        self.assertIn("GET /api/tools HTTP", stderr.getvalue())
        self.assertNotIn("private", stderr.getvalue())
        self.assertEqual(self.records(), [])

        original = self.rt.handler.do_GET

        def warn(handler):
            handler.log_error("test diagnostic")
            logging_util.emit_event("test_warning", level="WARN")
            original(handler)

        with redirect_stderr(stderr), patch.object(self.rt.handler, "do_GET", warn):
            status, headers, _ = self.site._req("GET", "/api/tools")
        self.assertEqual(status, 200)
        self.assertIn("test diagnostic", stderr.getvalue())
        self.assertEqual(self.records()[0]["request_id"], headers["X-Request-Id"])
        event = json.loads((self.logs / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((event["request_id"], event["event"]), (headers["X-Request-Id"], "test_warning"))
