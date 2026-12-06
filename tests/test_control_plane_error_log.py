"""Regression tests for control-plane unexpected-error handling (500 path).

Covers the two invariants of the `except Exception` clause in `ControlPlane.handle_request`:
1. The client keeps receiving the unchanged API contract
   `{"error": "internal_error", "message": str(exc)}` with status 500.
2. Every unexpected error emits exactly one structured `control_plane_error` event carrying
   path / method / traceback so production 500s in /api/metrics can be traced to a request.
"""

import contextlib
import importlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(ROOT), str(ROOT / "deploy")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from web.control_plane import router as cp_router  # noqa: E402
from web.control_plane.store import PlatformStore  # noqa: E402


class FakeHandler:
    """Minimal stand-in for the BaseHTTPRequestHandler surface used by ControlPlane.handle_request."""

    def __init__(self, path: str, headers: dict | None = None):
        self.path = path
        self.headers = headers or {}
        self.command = "GET"
        self.rfile = io.BytesIO(b"")
        self._body_consumed = False
        self.responses: list[tuple[int, bytes, str]] = []

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.responses.append((status, body, content_type))

    @property
    def last(self) -> tuple[int, bytes, str]:
        self.assert_responded()
        return self.responses[-1]

    def assert_responded(self) -> None:
        if not self.responses:
            raise AssertionError("handler never received a response")


class ControlPlaneErrorLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = PlatformStore(Path(self._tmp.name) / "control-plane")
        self.addCleanup(self.store.close)
        self.cp = cp_router.ControlPlane(self.store, public_origin="https://example.invalid")

    def _handle(self, path: str, method: str = "GET") -> FakeHandler:
        handler = FakeHandler(path)
        self.cp.handle_request(handler, method)
        return handler

    def test_01_unexpected_error_keeps_message_in_500_body(self) -> None:
        # `GET /api/v1/tasks?limit=notanint` reaches the generic except clause on an
        # unauthenticated route: int("notanint") raises ValueError inside list_tasks wiring.
        raised: list[BaseException] = []

        def _capture(*args, **kwargs):
            exc = sys.exc_info()[1]
            if exc is not None:
                raised.append(exc)

        with patch.object(cp_router, "emit_event", create=True, side_effect=_capture) as emit:
            handler = self._handle("/api/v1/tasks?limit=notanint")
        status, raw, content_type = handler.last
        self.assertEqual(status, 500)
        self.assertEqual(content_type, "application/json")
        # The logging seam is what makes this test fail on the unfixed router: without it
        # the event is never emitted, so the raised exception is never captured either.
        emit.assert_called_once()
        self.assertEqual(len(raised), 1)
        self.assertIsInstance(raised[0], ValueError)
        self.assertIn("notanint", str(raised[0]))
        self.assertEqual(
            json.loads(raw.decode("utf-8")),
            {"error": "internal_error", "message": str(raised[0])},
        )

    def test_02_unexpected_error_emits_one_structured_event_with_traceback(self) -> None:
        stderr = io.StringIO()
        with patch.object(cp_router, "emit_event", create=True) as emit:
            with contextlib.redirect_stderr(stderr):
                handler = self._handle("/api/v1/tasks?limit=notanint")
        self.assertEqual(handler.last[0], 500)
        emit.assert_called_once()
        args, kwargs = emit.call_args
        self.assertEqual(args[0], "control_plane_error")
        self.assertEqual(kwargs.get("level"), "ERROR")
        self.assertEqual(kwargs.get("path"), "/api/v1/tasks")
        self.assertEqual(kwargs.get("method"), "GET")
        tb = kwargs.get("traceback") or ""
        self.assertIn("Traceback", tb)
        self.assertIn("ValueError", tb)
        self.assertIn("Traceback", stderr.getvalue())

    def test_03_store_error_response_unchanged(self) -> None:
        with patch.object(cp_router, "emit_event", create=True) as emit:
            handler = self._handle("/api/v1/no-such-route")
        status, raw, _ = handler.last
        self.assertEqual(status, 404)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["error"], "not_found")
        self.assertEqual(payload["message"], "unknown GET /api/v1/no-such-route")
        emit.assert_not_called()

    def test_04_successful_request_unaffected(self) -> None:
        with patch.object(cp_router, "emit_event", create=True) as emit:
            handler = self._handle("/api/v1/desks")
        status, raw, _ = handler.last
        self.assertEqual(status, 200)
        payload = json.loads(raw.decode("utf-8"))
        self.assertIn("desks", payload)
        self.assertTrue(payload["desks"])
        emit.assert_not_called()

    def test_05_logging_seam_resolves_via_relative_import(self) -> None:
        # router.py is imported as `web.control_plane.router` (deploy/ on sys.path) and reaches
        # emit_event through `from ..logging_util import emit_event`. Assert the relative import
        # resolved to the shared logging module without importing a second router copy, which
        # would leave a duplicated ControlPlane/emit_event in sys.modules for every later test.
        self.assertEqual(cp_router.__name__, "web.control_plane.router")
        self.assertEqual(cp_router.__package__, "web.control_plane")
        self.assertEqual(cp_router.__spec__.parent, "web.control_plane")
        self.assertIs(sys.modules["web.control_plane.router"], cp_router)
        logging_util = importlib.import_module("web.logging_util")
        seam = getattr(cp_router, "emit_event", None)
        self.assertIsNotNone(seam)
        self.assertIs(seam, logging_util.emit_event)


if __name__ == "__main__":
    unittest.main()
