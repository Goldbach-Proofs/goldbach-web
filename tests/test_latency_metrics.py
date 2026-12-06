"""Regression tests: keep-alive idle wait must not be counted into latency_ms.

`Handler.handle_one_request` used to stamp `_req_started` before
`BaseHTTPRequestHandler.handle_one_request` read the request line, so the idle
wait on a reused keep-alive connection (up to 30s) leaked into `latency_ms` and
inflated the `>1000` bucket. These tests drive the real `deploy/server.py`
`Handler` against a scripted connection that idles before every request line.
"""

import importlib.util
import io
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy"))

IDLE_SECONDS = 0.4
VALID_REQUEST = [b"FOO /latency HTTP/1.1\r\n", b"Host: latency.test\r\n", b"\r\n"]
MALFORMED_REQUEST = [b"BOGUS\r\n"]


class _ScriptedRFile:
    """Feed one keep-alive connection's request lines/headers, idling before each request line."""

    def __init__(self, handler, requests, idle=IDLE_SECONDS):
        self._handler = handler
        self._requests = [list(request) for request in requests]
        self._index = 0
        self._idle = idle
        self.started_during_request_line = []

    def readline(self, limit=-1):
        if not self._requests:
            return b""
        if self._index == 0:
            time.sleep(self._idle)
            self.started_during_request_line.append(getattr(self._handler, "_req_started", "missing"))
        lines = self._requests[0]
        line = lines[self._index]
        self._index += 1
        if self._index >= len(lines):
            self._requests.pop(0)
            self._index = 0
        return line


class _MetricsRecorder:
    def __init__(self):
        self.records = []

    def record(self, method, path, code, latency_ms=None):
        self.records.append({"method": method, "path": path, "code": code, "latency_ms": latency_ms})

    def record_sqlite_error(self):
        pass


class LatencyMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        base = Path(cls._tmp.name)
        cls.snapshot = base / "snapshots" / ("a" * 40)
        cls.snapshot.mkdir(parents=True)
        shutil.copyfile(ROOT / "tests" / "fixtures" / "gaps.json", cls.snapshot / "gaps.json")
        shutil.copyfile(ROOT / "tests" / "fixtures" / "problems.json", cls.snapshot / "problems.json")
        (cls.snapshot / "revision").write_text("a" * 40, encoding="ascii")
        (cls.snapshot / "openings.json").write_text("{}", encoding="utf-8")
        state = base / "state"
        creds = base / "creds"
        state.mkdir()
        creds.mkdir()
        (creds / "webhook").write_bytes(b"test-webhook-secret\n")
        cls._env = patch.dict(os.environ, {
            "STATE_DIRECTORY": str(state),
            "CREDENTIALS_DIRECTORY": str(creds),
            "PUBLIC_ORIGIN": "https://latency.test",
            "GOLDBACH_STATIC_CDN": "0",
            "GOLDBACH_IMAGE_CDN": "0",
        })
        cls._env.start()
        spec = importlib.util.spec_from_file_location("goldbach_site_latency_test", ROOT / "deploy" / "server.py")
        cls.app = importlib.util.module_from_spec(spec)
        cls.app.DATA_SNAPSHOT = cls.snapshot
        cls.app.VERIFIED_IMPORTS_MAP = {}
        spec.loader.exec_module(cls.app)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.app.stop_background_threads()
        finally:
            cls._env.stop()
            cls._tmp.cleanup()

    def _handler(self, requests):
        handler = self.app.Handler.__new__(self.app.Handler)
        handler.rfile = _ScriptedRFile(handler, requests)
        handler.wfile = io.BytesIO()
        handler.connection = None
        handler.request = None
        handler.server = None
        handler.client_address = ("127.0.0.1", 43210)
        handler.close_connection = True
        return handler

    def test_idle_wait_before_request_line_is_excluded_from_latency(self):
        recorder = _MetricsRecorder()
        with patch.object(self.app, "METRICS", recorder):
            handler = self._handler([VALID_REQUEST])
            handler.handle_one_request()
        self.assertEqual(handler.rfile.started_during_request_line, [None])
        self.assertEqual(len(recorder.records), 1)
        latency_ms = recorder.records[0]["latency_ms"]
        self.assertIsInstance(latency_ms, (int, float))
        self.assertLess(latency_ms, IDLE_SECONDS * 1000 / 2)

    def test_failed_parse_request_on_reused_connection_records_no_latency(self):
        recorder = _MetricsRecorder()
        with patch.object(self.app, "METRICS", recorder):
            handler = self._handler([VALID_REQUEST, MALFORMED_REQUEST])
            handler.handle_one_request()
            self.assertIsNotNone(handler._req_started)
            handler.handle_one_request()
        self.assertEqual(handler.rfile.started_during_request_line, [None, None])
        self.assertEqual(len(recorder.records), 2)
        self.assertIsInstance(recorder.records[0]["latency_ms"], (int, float))
        self.assertIsNone(recorder.records[1]["latency_ms"])
        self.assertIsNone(handler._req_started)


if __name__ == "__main__":
    unittest.main()
