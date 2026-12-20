from tests import enable_deploy_imports
import gzip
import io
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

from tests.legacy import _legacy_cli_fixture as goldbach

enable_deploy_imports()
from web.handler_get import GetRoutesMixin, LEGACY_API_TASKS_RETIRED_BODY, LEGACY_TASKS_STATUS


class TaskListingTests(unittest.TestCase):
    def test_legacy_api_tasks_is_retired_with_410_and_excluded_from_handoff_snapshot(self):
        from ops.phase1_handoff import public_responses
        from ops.serve_sqlite_3db import make_handler

        app = MagicMock(ASSET_VERSIONS={})
        for name in ("board_overview", "task_page", "catalogue_status", "counts", "rankings_page"):
            getattr(app, name).return_value = {}
        local = make_handler(app, published=True)
        handler = object.__new__(local)
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        frozen = public_responses(app)
        for path in ("/api/tasks", "/api/tasks?limit=3", "/api/tasks?view=compact"):
            self.assertNotIn(path, frozen)
            for method in ("GET", "HEAD"):
                handler.send_header.reset_mock()
                handler.send_response.reset_mock()
                handler.headers = {"Accept-Encoding": "gzip"}
                handler.command = method
                handler.wfile = io.BytesIO()
                handler._get_api_tasks(app.DESK, urlsplit(path))
                handler.send_response.assert_called_with(410, LEGACY_TASKS_STATUS)
                body = handler.wfile.getvalue()
                if method == "GET":
                    self.assertEqual(body, LEGACY_API_TASKS_RETIRED_BODY)
                    payload = json.loads(body)
                    self.assertEqual(payload["error"], "endpoint_retired")
                    self.assertEqual(payload["reason"], "legacy_api_tasks_retired")
                    self.assertEqual(payload["replacement"], "/api/v1/tasks")
                else:
                    self.assertEqual(body, b"")

    def test_status_hint_is_static_and_rejects_line_breaks(self):
        handler = MagicMock()
        GetRoutesMixin._send_reply_status(handler, 410)
        handler.send_response.assert_called_once_with(410)
        self.assertIn("Upgrade goldbach-proofs-cli", LEGACY_TASKS_STATUS)
        self.assertIn("/releases/latest", LEGACY_TASKS_STATUS)
        with self.assertRaises(ValueError):
            GetRoutesMixin._send_reply_status(handler, 410, "Gone\r\nBad: value")

    def test_legacy_api_tasks_returns_410_regardless_of_view_or_query(self):
        handler = MagicMock()
        for query in ("", "?limit=20", "?view=full", "?view=compact", "?view=invalid"):
            handler.reply.reset_mock()
            GetRoutesMixin._get_api_tasks(handler, object(), urlsplit("/api/tasks" + query))
            handler.reply.assert_called_once_with(
                410, LEGACY_API_TASKS_RETIRED_BODY, cache="public, max-age=3600",
                reason_phrase=LEGACY_TASKS_STATUS,
            )

    def test_downloads_only_the_requested_count_from_the_tasks_api(self):
        payload = {"problem": "twin-primes", "available": 10, "tasks": [{"id": "one"}]}
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.headers = {"Content-Encoding": "gzip"}
        response.read.return_value = gzip.compress(json.dumps(payload).encode())
        with patch.object(goldbach.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(goldbach.list_tasks("twin-primes", 1), payload)
        self.assertTrue(opener.open.call_args.args[0].full_url.endswith("/problems/twin-primes/api/tasks?limit=1"))
        self.assertEqual(opener.open.call_count, 1)

    def test_large_requests_use_bounded_pages(self):
        def response(items):
            reply = MagicMock()
            reply.__enter__.return_value.headers = {"Content-Encoding": "gzip"}
            reply.__enter__.return_value.read.return_value = gzip.compress(json.dumps({
                "problem": "twin-primes", "available": 101, "tasks": items,
            }).encode())
            return reply
        opener = MagicMock()
        opener.open.side_effect = [response([{"id": str(i)} for i in range(100)]), response([{"id": "100"}])]
        with patch.object(goldbach.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(len(goldbach.list_tasks("twin-primes", 101)["tasks"]), 101)
        self.assertTrue(opener.open.call_args.args[0].full_url.endswith("/api/tasks?limit=1&offset=100"))

    def test_optional_flags_are_forwarded_and_malformed_payloads_rejected(self):
        payload = {"problem": "goldbach", "available": 1, "tasks": [{"id": "L-goldbach-1", "readiness": "ready"}]}
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.headers = {"Content-Encoding": "gzip"}
        response.read.return_value = gzip.compress(json.dumps(payload).encode())
        with patch.object(goldbach.urllib.request, "build_opener", return_value=opener):
            out = goldbach.list_tasks("goldbach", 5, ready_only=True, include_challenges=True, full_statement=True)
        self.assertEqual(out, payload)
        self.assertTrue(
            opener.open.call_args.args[0].full_url.endswith(
                "/api/tasks?limit=5&ready_only=1&include_challenges=1&full_statement=1"
            )
        )

        bad_response = MagicMock()
        bad_response.__enter__.return_value.headers = {}
        bad_response.__enter__.return_value.read.return_value = b'{"unexpected": true}'
        opener.open.side_effect = [bad_response]
        with patch.object(goldbach.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                goldbach.list_tasks("goldbach", 5)
