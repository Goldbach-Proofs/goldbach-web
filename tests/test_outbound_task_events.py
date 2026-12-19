"""Tests for the public post-archive outbound task event feed."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane import events
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore, StoreError


class _FakeHandler:
    def __init__(self, method: str, path: str, headers: dict | None = None):
        self.command = method
        self.path = path
        self.rfile = io.BytesIO(b"")
        self.headers = {"Content-Length": "0", **(headers or {})}
        self.status = 0
        self.resp_body = b""
        self.kwargs: dict = {}

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.status = status
        self.resp_body = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.kwargs = kwargs

    def json(self):
        return json.loads(self.resp_body.decode("utf-8"))


class OutboundTaskEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(self.tmp.name)
        self._seq = 0

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed(
        self,
        task_id: str,
        *,
        status: str = "proved",
        desk: str = "goldbach",
        visibility: str = "public",
        desk_visibility: str | None = None,
        archived_at: int | None = 100,
        archived_commit_sha: str | None = "a" * 40,
        entry_sha: str | None = None,
        source: str = "",
        route_id: str = "route-1",
    ) -> tuple[str, str]:
        self._seq += 1
        module = f"Conjectures.Test.{task_id.replace('-', '')}"
        entry_file = f"lean/Conjectures/Test/{task_id}.lean"
        statement_sha = hashlib.sha256(f"stmt:{task_id}".encode()).hexdigest()
        entry_sha = entry_sha or hashlib.sha256(f"proof:{task_id}".encode()).hexdigest()
        now = 1000 + self._seq
        with self.store._tx():
            if desk_visibility is not None:
                self.store._conn.execute(
                    "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at, visibility) VALUES(?,?,?,?,?)",
                    (desk, desk, desk, now, desk_visibility),
                )
            self.store._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, parent_id, depth, status, points_base, opened_at,
                    depends_on_json, imports_json, metadata_json, author_handle,
                    lean_checked_at, resolved_module, resolved_sha256, resolved_decl,
                    canonical_submission_id, visibility, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    task_id, desk, route_id, module, entry_file, f"statement {task_id}", statement_sha,
                    "dynamic", None, 0, status, 1, now, "[]", "[]",
                    json.dumps({"source": source}, ensure_ascii=False), "tester",
                    now, module, entry_sha, f"decl_{task_id}", f"sub_{task_id}",
                    visibility, now, now,
                ),
            )
            self.store._conn.execute(
                """
                INSERT INTO verified_proofs(
                    module, desk, task_id, submission_id, entry_file, entry_sha256,
                    decl_name, files_json, manifest_json, verified_at, ci_backend,
                    archived_commit_sha, archived_pr_url, archived_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    module, desk, task_id, f"sub_{task_id}", entry_file, entry_sha,
                    f"decl_{task_id}", "[]", "{}", now, "v4",
                    archived_commit_sha, "https://example.test/pr/1" if archived_commit_sha else "",
                    archived_at,
                ),
            )
        return module, entry_sha

    def test_only_archived_public_proved_and_refuted_tasks_emit(self):
        proved_module, proved_sha = self._seed(
            "L-proved-1", archived_at=100, archived_commit_sha="c" * 40, source="https://example.test/paper",
        )
        self._seed("L-refuted-1", status="refuted", archived_at=120, archived_commit_sha="d" * 40)
        # Not archived yet.
        self._seed("L-unarchived", archived_at=None, archived_commit_sha=None)
        # Archived timestamp but missing commit sha.
        self._seed("L-no-commit", archived_at=130, archived_commit_sha="")
        # Private task.
        self._seed("L-private-task", visibility="reserve", archived_at=110)
        # Public task on private desk.
        self._seed(
            "L-private-desk", desk="private-desk", desk_visibility="reserve", archived_at=111,
        )
        # Archived but still open (not a terminal event state).
        self._seed("L-open", status="open", archived_at=112)

        out = events.list_task_events(self.store)
        self.assertEqual(out["schema_version"], 1)
        self.assertEqual([item["task_id"] for item in out["events"]], ["L-proved-1", "L-refuted-1"])
        self.assertFalse(out["has_more"])
        proved = out["events"][0]
        self.assertEqual(proved["event_type"], "task.proved")
        self.assertEqual(proved["occurred_at"], "1970-01-01T00:01:40Z")
        self.assertEqual(proved["module"], proved_module)
        self.assertEqual(proved["entry_sha256"], proved_sha)
        self.assertEqual(proved["commit_sha"], "c" * 40)
        self.assertEqual(proved["source"], "https://example.test/paper")
        self.assertEqual(proved["desk"], "goldbach")
        self.assertEqual(proved["route_id"], "route-1")
        self.assertEqual(proved["entry_file"], "lean/Conjectures/Test/L-proved-1.lean")
        self.assertEqual(proved["statement_sha256"], hashlib.sha256(b"stmt:L-proved-1").hexdigest())
        expected_id = "sha256:" + hashlib.sha256(
            f"L-proved-1|task.proved|{proved_sha}|{'c' * 40}".encode()
        ).hexdigest()
        self.assertEqual(proved["event_id"], expected_id)
        refuted = out["events"][1]
        self.assertEqual(refuted["event_type"], "task.refuted")
        # Same cursor input returns identical event bytes (deterministic).
        out_again = events.list_task_events(self.store)
        self.assertEqual(out_again, out)

    def test_cursor_pagination_repeatability_and_filters(self):
        self._seed("L-1", archived_at=100)
        self._seed("L-2", archived_at=100)
        self._seed("L-3", status="refuted", archived_at=120)

        first = events.list_task_events(self.store, limit=1)
        self.assertTrue(first["has_more"])
        self.assertEqual([e["task_id"] for e in first["events"]], ["L-1"])
        again = events.list_task_events(self.store, after=first["next_cursor"], limit=1)
        self.assertEqual([e["task_id"] for e in again["events"]], ["L-2"])
        self.assertTrue(again["has_more"])
        third = events.list_task_events(self.store, after=again["next_cursor"], limit=1)
        self.assertEqual([e["task_id"] for e in third["events"]], ["L-3"])
        self.assertFalse(third["has_more"])
        # Repeating the same cursor before a restart is stable.
        self.assertEqual(events.list_task_events(self.store, after=first["next_cursor"], limit=1), again)
        # Empty page preserves a canonical cursor so pollers can keep polling.
        empty = events.list_task_events(self.store, after=third["next_cursor"], limit=10)
        self.assertEqual(empty["events"], [])
        self.assertFalse(empty["has_more"])
        self.assertTrue(empty["next_cursor"])
        self.assertEqual(events.list_task_events(self.store, after=empty["next_cursor"])["events"], [])

        proven_only = events.list_task_events(self.store, types="task.proved")
        self.assertEqual([e["task_id"] for e in proven_only["events"]], ["L-1", "L-2"])
        refuted_only = events.list_task_events(self.store, types=["task.refuted"])
        self.assertEqual([e["task_id"] for e in refuted_only["events"]], ["L-3"])
        self.assertEqual(events.list_task_events(self.store, task_id="L-2")["events"][0]["task_id"], "L-2")
        self.assertEqual(events.list_task_events(self.store, desk="goldbach", route_id="route-1")["events"][0]["task_id"], "L-1")
        self.assertEqual(events.list_task_events(self.store, desk="other")["events"], [])

        for kwargs, code in (
            ({"types": "task.unknown"}, "invalid_types"),
            ({"after": "not-a-cursor"}, "invalid_cursor"),
            ({"limit": "nope"}, "invalid_limit"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(StoreError) as ctx:
                    events.list_task_events(self.store, **kwargs)
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(ctx.exception.status, 400)

    def test_cache_and_watermark_short_circuit_db_queries(self):
        self._seed("L-cache-1", archived_at=100)
        self._seed("L-cache-2", archived_at=200)
        calls = []
        original = events._query_events

        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        with mock.patch.object(events, "_query_events", side_effect=counted):
            first = events.list_task_events(self.store)
            self.assertEqual([e["task_id"] for e in first["events"]], ["L-cache-1", "L-cache-2"])
            self.assertEqual(len(calls), 1)
            # Identical request within TTL is served from the response cache.
            self.assertEqual(events.list_task_events(self.store), first)
            self.assertEqual(len(calls), 1)
            # A different query key whose cursor is caught up to the cached
            # latest watermark returns an empty page without touching the DB.
            caught_up = events.list_task_events(
                self.store, after=first["next_cursor"], types="task.proved",
            )
            self.assertEqual(caught_up["events"], [])
            self.assertFalse(caught_up["has_more"])
            self.assertEqual(len(calls), 1)
            # A cold query after the watermark with a filter that cannot match
            # still short-circuits via the watermark.
            filtered = events.list_task_events(
                self.store, after=first["next_cursor"], desk="no-such-desk",
            )
            self.assertEqual(filtered["events"], [])
            self.assertEqual(len(calls), 1)

    def test_http_endpoint_public_read(self):
        self._seed("L-http-1", archived_at=200, archived_commit_sha="e" * 40)
        self._seed("L-http-private", visibility="reserve", archived_at=201)
        app = SimpleNamespace(
            DESKS={}, GAP_DESKS={}, TASK_ROUTE={}, GAPS=[],
            PROBLEMS={}, BOARD_CACHE=None,
        )
        router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
            app_view=app,
            start_ci_v4_dispatcher=False,
        )
        try:
            handler = _FakeHandler("GET", "/api/v1/events?limit=10&types=task.proved")
            router.handle_request(handler, "GET")
            self.assertEqual(handler.status, 200)
            self.assertIn("max-age=5", handler.kwargs.get("cache", ""))
            etag = handler.kwargs.get("etag")
            self.assertTrue(etag)
            payload = handler.json()
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual([e["task_id"] for e in payload["events"]], ["L-http-1"])
            self.assertTrue(payload["next_cursor"])
            self.assertFalse(payload["has_more"])

            # Conditional GET with matching ETag returns 304 and no body.
            handler_304 = _FakeHandler(
                "GET", "/api/v1/events?limit=10&types=task.proved",
                headers={"If-None-Match": etag},
            )
            router.handle_request(handler_304, "GET")
            self.assertEqual(handler_304.status, 304)
            self.assertEqual(handler_304.resp_body, b"")
            self.assertEqual(handler_304.kwargs.get("etag"), etag)

            handler2 = _FakeHandler("GET", "/api/v1/events?after=bad")
            router.handle_request(handler2, "GET")
            self.assertEqual(handler2.status, 400)
            self.assertEqual(handler2.json()["error"], "invalid_cursor")
        finally:
            router.close()


if __name__ == "__main__":
    unittest.main()
