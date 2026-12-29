"""HTTP compatibility at the boundary between ControlPlane and its route modules."""

from inspect import signature
import unittest
from unittest.mock import Mock

from deploy.web.control_plane import ControlPlane, StoreError, routes
from deploy.web.control_plane.store import PlatformStore
from tests.support.handler import FakeHandler


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock(spec=PlatformStore)
        self.store.authenticate_token.return_value = {"handle": "alice", "scopes": ["admin", "publish"]}
        self.store.try_authenticate_token.return_value = None
        self.plane = ControlPlane(self.store, public_origin="http://localhost", start_ci_v4_dispatcher=False)
        self.addCleanup(self.plane.close)

    def request(self, method, path, body=None, *, status=200):
        handler = FakeHandler(method, path, body, token="example")
        self.plane.handle_request(handler, method)
        self.assertEqual(handler.status, status, handler.resp_body)
        return handler

    def test_route_signatures_accept_captured_segments(self):
        for method, entries in routes._EXACT.items():
            for path, handler in entries.items():
                with self.subTest(method=method, path=path):
                    signature(handler).bind(None)
        for method, entries in routes._PATTERNS.items():
            for pattern, handler in entries:
                with self.subTest(method=method, pattern=pattern.pattern):
                    signature(handler).bind(None, *["segment"] * pattern.groups)

    def test_post_delete_aliases_ignore_query_overrides(self):
        resources = (
            ("desks/d", self.store.delete_desk, ("d",), "admin"),
            ("tasks/t", self.store.delete_task, ("t",), "publish"),
            ("routes/d/r", self.store.delete_route, ("d", "r"), "admin"),
        )
        for path, delete, ids, scope in resources:
            delete.return_value = {"deleted": True, "desk": "d"}
            for method, suffix in (("POST", "/delete"), ("DELETE", "")):
                for body in ({}, {"reason": "body", "hard": True}):
                    with self.subTest(path=path, method=method, body=body):
                        url = f"/api/v1/{path}{suffix}?reason=query&hard=yes"
                        response = self.request(method, url, body)
                        self.assertEqual(response.json(), delete.return_value)
                        self.store.authenticate_token.assert_called_with("example", required_scope=scope)
                        kwargs = {
                            "actor_handle": "alice",
                            "reason": body.get("reason", "query" if method == "DELETE" else ""),
                        }
                        if path.startswith("desks/"):
                            kwargs["hard"] = bool(body) or method == "DELETE"
                        if path.startswith("tasks/"):
                            kwargs["is_admin"] = True
                        delete.assert_called_once_with(*ids, **kwargs)
                        delete.reset_mock()

    def test_authorization_failure_does_not_consume_request_body(self):
        details = {"retry_after_seconds": 30}
        self.store.authenticate_token.side_effect = StoreError(
            "busy", "please retry", status=429, details=details
        )
        response = self.request("POST", "/api/v1/tasks/t/delete", b"not json", status=429)
        self.assertEqual(response.rfile.tell(), 0)
        self.assertEqual(response.response_options, {"retry_after": 30})
        self.assertEqual(response.json(), {"error": "busy", "message": "please retry", "details": details})
        self.store.delete_task.assert_not_called()

    def test_head_and_get_share_path_decoding_and_query_selection(self):
        self.store.get_task.return_value = {"id": "a b"}
        self.store.rankings.return_value = []
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                self.request(method, "/api/v1/tasks/a%20b///")
                self.store.get_task.assert_called_with("a b", can_view_reserve=False, can_view_deleted=False)
                self.request(method, "/api/v1/rankings?limit=4&limit=9")
                self.store.rankings.assert_called_with(limit=4)

    def test_unknown_paths_and_methods_remain_distinct(self):
        for method, path in (
            ("GET", "/api/v1/tasks/a%2Fb"),
            ("HEAD", "/api/v1/hard-flags/0"),
            ("DELETE", "/api/v1/desks/d/extra"),
            ("PATCH", "/api/v1/tasks"),
            ("PUT", "/api/v1/tasks/t"),
            ("POST", "/api/v1/tasks/t/reopened"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path, status=404).json()["error"], "not_found")
        self.assertEqual(
            self.request("OPTIONS", "/api/v1/tasks", status=405).json()["error"], "method_not_allowed"
        )
        self.store.authenticate_token.assert_not_called()

    def test_optional_auth_is_memoized_per_request(self):
        self.store.try_authenticate_token.return_value = {"handle": "alice", "scopes": ["publish"]}
        self.store.get_task.return_value = {"id": "L-1"}
        self.request("GET", "/api/v1/tasks/L-1")
        self.store.try_authenticate_token.assert_called_once_with("example")
