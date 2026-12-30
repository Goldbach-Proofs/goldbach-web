"""Regression tests for Batch 4 P0-A:
- Lock-free GET/HEAD require_auth() for console/read endpoints
- _points_epoch isolation keeping _cp_points_cache warm across operational writes
- Hot-query indexes on submissions, task_hard_flags, and goldbach_leases
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk.schema import init_desk_db
from ops.postgres_core import schema as pg_schema, transfer as pg_transfer
from ops.sqlite_3db import schema as sqlite_3db_schema


class _FakeHandler:
    def __init__(self, method: str, path: str, *, token: str = "", body: bytes = b""):
        self.command = method
        self.path = path
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body:
            headers["Content-Length"] = str(len(body))
            headers["Content-Type"] = "application/json"
        self.headers = headers
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}
        self.response_body: bytes = b""

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, key: str, value: str) -> None:
        self.response_headers[key.lower()] = value

    def end_headers(self) -> None:
        pass

    def reply(self, code: int, body: bytes, content_type: str = "application/json", **_kw) -> None:
        self.status = code
        self.response_headers["content-type"] = content_type
        self.response_body = body


class _DeskStub:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.display_db = db_path.parent / "display.sqlite3"
        self.gaps: dict = {}
        self.refutation_targets: dict = {}
        self.slug = "goldbach"


class Batch4P0ATests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = PlatformStore(self.root / "vault")
        self.plane = ControlPlane(self.store, public_origin="https://www.goldbach.tech")
        self.admin_tok = self.store.issue_token("alice-admin", ["admin", "publish", "submit"])
        self.store.upsert_desk("goldbach", title_zh="哥德巴赫", title_en="Goldbach", visibility="public")

    def tearDown(self):
        self.plane.close()
        self._tmp.cleanup()

    def _call(self, method: str, path: str, *, token: str = "", body: bytes = b"") -> tuple[int, dict]:
        h = _FakeHandler(method, path, token=token, body=body)
        self.plane.handle_request(h, method)
        raw = h.response_body or h.wfile.getvalue()
        return int(h.status or 0), json.loads(raw.decode("utf-8")) if raw else {}

    def test_console_get_uses_lock_free_read_only_auth(self):
        # GET /api/v1/console/session must route through authenticate_token_read_only
        # so it never blocks behind PlatformStore._lock held by concurrent writers.
        from contextlib import contextmanager

        ro_conn = sqlite3.connect(str(self.store.db_path), timeout=5.0, check_same_thread=False)
        ro_conn.row_factory = sqlite3.Row
        self.addCleanup(ro_conn.close)

        @contextmanager
        def _unlocked_read_core(*, short: bool = False):
            yield ro_conn

        with patch.object(
            self.store,
            "authenticate_token_read_only",
            wraps=self.store.authenticate_token_read_only,
        ) as spy_ro, patch.object(
            self.store,
            "authenticate_token",
            side_effect=AssertionError("GET console endpoint must not take writer-locked authenticate_token"),
        ), patch.object(
            self.store,
            "_read_core",
            side_effect=_unlocked_read_core,
        ):
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                with self.store._lock:
                    status, body = pool.submit(
                        self._call, "GET", "/api/v1/console/session", token=self.admin_tok["token"]
                    ).result(timeout=5)
            finally:
                pool.shutdown(wait=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["handle"], "alice-admin")
        self.assertTrue(body["is_admin"])
        self.assertEqual(spy_ro.call_count, 1)

        # Revoked token is still immediately rejected on the lock-free GET path.
        self.assertTrue(self.store.revoke_token(self.admin_tok["token_id"]))
        status2, body2 = self._call("GET", "/api/v1/console/session", token=self.admin_tok["token"])
        self.assertEqual(status2, 401)
        self.assertEqual(body2["error"], "token_revoked")

    def test_mutating_require_auth_stays_on_writer_locked_authenticate_token(self):
        with patch.object(
            self.store,
            "authenticate_token",
            wraps=self.store.authenticate_token,
        ) as spy_rw:
            payload = json.dumps({"handle": "bob", "scopes": ["submit"]}).encode("utf-8")
            status, body = self._call("POST", "/api/v1/admin/tokens", token=self.admin_tok["token"], body=payload)
        self.assertEqual(status, 201)
        self.assertEqual(body["handle"], "bob")
        self.assertGreaterEqual(spy_rw.call_count, 1)

    def test_points_epoch_survives_operational_writes_and_invalidates_on_points_writes(self):
        # Enable scoring points cache (default 30s on PG; simulate non-zero TTL on SQLite).
        with patch.object(self.store, "_scoring_cache_ttl", return_value=30.0):
            with patch.object(
                self.store,
                "_cp_contributor_points_on_conn",
                wraps=self.store._cp_contributor_points_on_conn,
            ) as spy_pts:
                p1 = self.store.get_contributor_total_points(handle="alice-admin")
                self.assertEqual(p1, 0)
                self.assertEqual(spy_pts.call_count, 1)

                # Operational writes (catalogue=False, points=False) must NOT evict _cp_points_cache
                # or bump _points_epoch.
                ep_before = self.store._points_epoch
                with self.store._tx(catalogue=False):
                    self.store._conn.execute(
                        "UPDATE actors SET display_name = 'Alice Ops' WHERE lower(handle) = 'alice-admin'"
                    )
                self.assertEqual(self.store._points_epoch, ep_before)

                p2 = self.store.get_contributor_total_points(handle="alice-admin")
                self.assertEqual(p2, 0)
                self.assertEqual(spy_pts.call_count, 1)

                # Explicit points=True write (e.g. post-commit impact settlement) MUST bump
                # _points_epoch and evict _cp_points_cache.
                with self.store._tx(catalogue=False, points=True):
                    pass
                self.assertEqual(self.store._points_epoch, ep_before + 1)

                p3 = self.store.get_contributor_total_points(handle="alice-admin")
                self.assertEqual(p3, 0)
                self.assertEqual(spy_pts.call_count, 2)

                # Catalogue write (catalogue=True) also bumps _points_epoch and evicts cache.
                with self.store._tx(catalogue=True):
                    pass
                self.assertEqual(self.store._points_epoch, ep_before + 2)
                self.store.get_contributor_total_points(handle="alice-admin")
                self.assertEqual(spy_pts.call_count, 3)

    def test_hot_query_indexes_installed_and_used_by_planner(self):
        # 1. PlatformStore installs submissions & task_hard_flags indexes and SQLite uses them.
        sub_plan = " ".join(
            str(r[3])
            for r in self.store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT COALESCE(SUM(points_awarded), 0) "
                "FROM submissions WHERE state = 'accepted' AND lower(handle) = 'alice-admin'"
            ).fetchall()
        )
        self.assertIn("idx_submissions_accepted_lower_handle", sub_plan)

        list_plan = " ".join(
            str(r[3])
            for r in self.store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM submissions ORDER BY created_at DESC, id DESC LIMIT 30"
            ).fetchall()
        )
        self.assertIn("idx_submissions_created_id", list_plan)

        hf_plan = " ".join(
            str(r[3])
            for r in self.store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT COALESCE(SUM(points_awarded), 0) "
                "FROM task_hard_flags WHERE status = 'approved' AND points_awarded > 0 AND lower(flagger_handle) = 'alice-admin'"
            ).fetchall()
        )
        self.assertIn("idx_task_hard_flags_approved_lower_flagger", hf_plan)

        # 2. Desk schema installs goldbach_leases_direct_uid_time and SQLite uses it.
        desk_db = self.root / "desk.sqlite3"
        init_desk_db(_DeskStub(desk_db), {})
        with sqlite3.connect(desk_db) as dconn:
            lease_plan = " ".join(
                str(r[3])
                for r in dconn.execute(
                    "EXPLAIN QUERY PLAN SELECT claimed_at FROM goldbach_leases "
                    "WHERE github_uid = 42 AND direct_submission = 1 AND claimed_at > 100 "
                    "ORDER BY claimed_at DESC LIMIT 1 OFFSET 9"
                ).fetchall()
            )
            self.assertIn("goldbach_leases_direct_uid_time", lease_plan)

    def test_pg_batch4_perf_index_ddls_and_concurrent_migration_helper(self):
        ddls = pg_schema.batch4_perf_index_ddls()
        self.assertEqual(
            set(ddls.keys()),
            {
                "idx_submissions_accepted_lower_handle",
                "idx_submissions_created_id",
                "idx_task_hard_flags_approved_lower_flagger",
                "goldbach_leases_direct_uid_time",
            },
        )
        # Validate concurrent migration SQL generation on a mock PG connection.
        executed: list[str] = []

        class _FakeResult:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakePG:
            def execute(self, sql, params=None):
                s = str(sql)
                executed.append(s)
                if "relkind='i'" in s:
                    return _FakeResult([])
                if "relkind='r'" in s:
                    return _FakeResult([(1,)])
                return _FakeResult([])

        created = pg_transfer.migrate_batch4_perf_indexes(_FakePG(), "core_" + "0" * 32, concurrently=True)
        self.assertEqual(set(created), set(ddls.keys()))
        create_stmts = [s for s in executed if s.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS ")]
        self.assertEqual(len(create_stmts), 4)

        # Validate SQLite 3-DB optional index validator accepts valid batch4 indexes.
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE submissions (id TEXT, handle TEXT, state TEXT, created_at INTEGER)")
            db.execute("CREATE TABLE task_hard_flags (flagger_handle TEXT, status TEXT, points_awarded INTEGER)")
            db.execute("CREATE TABLE goldbach_leases (desk TEXT, github_uid INTEGER, claimed_at INTEGER, direct_submission INTEGER)")
            sqlite_3db_schema.create_batch4_perf_indexes(db, include_hard_flags=True, include_desk_direct_uid=False)
            db.execute(
                "CREATE INDEX IF NOT EXISTS goldbach_leases_direct_uid_time "
                "ON goldbach_leases(desk, github_uid, claimed_at DESC) WHERE direct_submission = 1"
            )
            self.assertTrue(sqlite_3db_schema.validate_batch4_perf_indexes(db))


if __name__ == "__main__":
    unittest.main()
