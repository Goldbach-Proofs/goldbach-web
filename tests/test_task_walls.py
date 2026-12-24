"""Tests for structured task wall reports, mandatory evidence, reactions, and PG SQL compatibility."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import enable_deploy_imports

enable_deploy_imports()

from deploy.web import core_postgres
from deploy.web.control_plane import router as cp_router, store as cp_store, task_walls
from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.persistence.schema import TASK_WALLS_STATEMENTS
from ops.postgres_core import schema as pg_schema


class _FakeHeaders(dict):
    def get(self, key, default=None):
        low = key.lower()
        for k, v in self.items():
            if k.lower() == low:
                return v
        return default


class _FakeHandler:
    def __init__(
        self,
        method: str,
        path: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ):
        self.command = method
        self.path = path
        self.headers = _FakeHeaders(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self.rfile = io.BytesIO(body)
        self.status: int | None = None
        self.response_body: bytes = b""
        self.content_type: str = ""
        self.close_connection = False

    def reply(self, status: int, body: bytes, content_type: str = "application/json", **kwargs):
        self.status = status
        self.response_body = body
        self.content_type = content_type

    def client_ip(self) -> str:
        return "127.0.0.1"

    def json_body(self):
        return json.loads(self.response_body.decode("utf-8")) if self.response_body else None


class _FakeZhihu:
    def __init__(self, sessions: dict[str, tuple[str, dict | None]]):
        self.sessions = sessions

    def share_identity(self, headers):
        cookie = headers.get("Cookie") or ""
        return self.sessions.get(cookie, ("login", None))


class TaskWallsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.store = cp_store.PlatformStore(self.state_dir)
        self.tok_a = self.store.issue_token("alice", ["submit"])["token"]
        self.tok_b = self.store.issue_token("bob", ["submit"])["token"]
        self.zhihu = _FakeZhihu(
            {
                "gb-session=carol": (
                    "ready",
                    {"github_id": 9001, "handle": "carol-gh"},
                ),
            }
        )
        self.app_view = SimpleNamespace(
            SECRET=b"test-secret-for-task-walls-32byt",
            ZHIHU=self.zhihu,
            DESK=None,
            DESKS={"goldbach": object()},
        )
        self.cp = cp_router.ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            app_view=self.app_view,
            start_ci_v4_dispatcher=False,
        )
        now = int(time.time())
        with self.store._tx():
            self.store._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    status, origin, visibility, points_base, opened_at,
                    metadata_json, author_handle, created_at, updated_at
                )
                VALUES
                    ('L-goldbach-w1', 'goldbach', 'r-main', 'Conjectures.Goldbach.W1',
                     'lean/Conjectures/Goldbach/W1.lean', 'True', 'wsha1',
                     'open', 'seed', 'public', 20, ?,
                     '{}', 'seed-import', ?, ?),
                    ('L-goldbach-hidden', 'goldbach', 'r-main', 'Conjectures.Goldbach.WH',
                     'lean/Conjectures/Goldbach/WH.lean', 'True', 'wsha2',
                     'open', 'dynamic', 'reserve', 10, ?,
                     '{}', 'editor', ?, ?)
                """,
                (now - 200, now - 200, now - 200, now - 100, now - 100, now - 100),
            )

    def tearDown(self):
        self.cp.close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, *, payload=None, headers=None) -> tuple[int, dict]:
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        h = _FakeHandler(method, path, body=raw, headers=headers or {})
        self.cp.handle_request(h, method)
        return h.status, h.json_body()

    @staticmethod
    def _valid_payload(category: str = "route_dead_end", **overrides) -> dict:
        data = {
            "category": category,
            "attempted_route": "Direct circle method minor-arc bound",
            "exact_blocker": "Need Vinogradov cancellation beyond current range",
            "evidence": "Line 42: exact error 'unsolved goals: |S(alpha)| <= x / log^A x'.\nTried split at Q = x^(1/3).",
            "evidence_url": "https://github.com/Goldbach-Proofs/goldbach-web/issues/1",
            "repo_sha": "AbCdEf123456",
            "model": "gpt-5",
            "harness": "Codex",
        }
        data.update(overrides)
        return data

    def _auth(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def test_all_five_categories_create_and_read_back(self):
        for cat in task_walls.WALL_CATEGORIES:
            st, res = self._req(
                "POST",
                "/api/v1/tasks/L-goldbach-w1/walls",
                payload=self._valid_payload(cat),
                headers=self._auth(self.tok_a),
            )
            self.assertEqual(st, 201, res)
            wall = res["wall"]
            self.assertEqual(wall["category"], cat)
            self.assertEqual(wall["evidence_hint"], task_walls.CATEGORY_EVIDENCE_HINTS[cat])
            self.assertEqual(wall["repo_sha"], "abcdef123456")
            self.assertEqual(wall["harness"], "codex")
            self.assertEqual(wall["author_handle"], "alice")
            self.assertNotIn("author_identity", wall)
            self.assertFalse(wall["task_resolved"])
            self.assertFalse(wall["overridden_by_proof"])
            self.assertFalse(wall["stale"])

        st, listed = self._req("GET", "/api/v1/tasks/L-goldbach-w1/walls")
        self.assertEqual(st, 200)
        self.assertEqual(listed["task_id"], "L-goldbach-w1")
        self.assertEqual(listed["desk"], "goldbach")
        self.assertEqual(listed["task_status"], "open")
        self.assertEqual(listed["viewer"], {"authenticated": False, "auth_state": "login"})
        summary = listed["summary"]
        self.assertEqual(summary["total"], 5)
        self.assertEqual(summary["active_count"], 5)
        self.assertEqual(summary["overridden_count"], 0)
        self.assertTrue(summary["has_spec_defect"])
        self.assertTrue(summary["has_open_math_wall"])
        self.assertEqual(summary["by_category"], {c: 1 for c in task_walls.WALL_CATEGORIES})
        self.assertEqual({w["category"] for w in listed["walls"]}, set(task_walls.WALL_CATEGORIES))

    def test_report_validation_rejects_missing_evidence_and_bad_fields(self):
        cases = [
            ("missing evidence", {"evidence": None}),
            ("empty evidence", {"evidence": "   \n\t  "}),
            ("too short evidence", {"evidence": "1234567890123456789"}),
            ("control char in evidence", {"evidence": "valid length evidence\x07 with bell char"}),
            ("too long evidence", {"evidence": "x" * 10001}),
            ("invalid category", {"category": "too_hard"}),
            ("short attempted_route", {"attempted_route": "abc"}),
            ("short exact_blocker", {"exact_blocker": "too low"}),
            ("http evidence_url", {"evidence_url": "http://example.com/log"}),
            ("cred evidence_url", {"evidence_url": "https://user:pass@example.com/log"}),
            ("space evidence_url", {"evidence_url": "https://example.com/a b"}),
            ("long evidence_url", {"evidence_url": "https://example.com/" + "a" * 500}),
            ("short repo_sha", {"repo_sha": "abc123"}),
            ("non-hex repo_sha", {"repo_sha": "zzzzzzz"}),
            ("long repo_sha", {"repo_sha": "a" * 41}),
        ]
        for label, override in cases:
            with self.subTest(label=label):
                st, body = self._req(
                    "POST",
                    "/api/v1/tasks/L-goldbach-w1/walls",
                    payload=self._valid_payload(**override),
                    headers=self._auth(self.tok_a),
                )
                self.assertEqual(st, 400, f"{label}: {body}")

    def test_reaction_validation_and_upsert_deduplication(self):
        st, created = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-w1/walls",
            payload=self._valid_payload("route_dead_end"),
            headers=self._auth(self.tok_a),
        )
        self.assertEqual(st, 201)
        wall_id = created["wall"]["id"]

        for label, payload in (
            ("missing evidence", {"stance": "confirm"}),
            ("too short evidence", {"stance": "confirm", "evidence": "1234567"}),
            ("control char evidence", {"stance": "confirm", "evidence": "ok text \x00 bad"}),
            ("invalid stance", {"stance": "maybe", "evidence": "reproduced at line 42"}),
        ):
            with self.subTest(label=label):
                st, _ = self._req(
                    "POST",
                    f"/api/v1/walls/{wall_id}/react",
                    payload=payload,
                    headers=self._auth(self.tok_b),
                )
                self.assertEqual(st, 400)

        st, rx1 = self._req(
            "POST",
            f"/api/v1/walls/{wall_id}/react",
            payload={"stance": "confirm", "evidence": "Reproduced exact unsolved goal on lean 4.18."},
            headers=self._auth(self.tok_b),
        )
        self.assertEqual(st, 200)
        self.assertEqual(rx1["action"], "created")
        self.assertEqual(rx1["wall"]["confirm_count"], 1)
        self.assertEqual(rx1["wall"]["dispute_count"], 0)
        self.assertNotIn("actor_identity", rx1["reaction"])
        first_rx_id = rx1["reaction"]["id"]

        # Same actor updates existing reaction instead of double voting
        st, rx2 = self._req(
            "POST",
            f"/api/v1/walls/{wall_id}/react",
            payload={"stance": "dispute", "evidence": "Switched to large sieve; goal closes cleanly now."},
            headers=self._auth(self.tok_b),
        )
        self.assertEqual(st, 200)
        self.assertEqual(rx2["action"], "updated")
        self.assertEqual(rx2["reaction"]["id"], first_rx_id)
        self.assertEqual(rx2["wall"]["confirm_count"], 0)
        self.assertEqual(rx2["wall"]["dispute_count"], 1)
        self.assertEqual(len(rx2["wall"]["reactions"]), 1)

        # Second actor adds an independent reaction
        st, rx3 = self._req(
            "POST",
            f"/api/v1/walls/{wall_id}/react",
            payload={"stance": "confirm", "evidence": "Confirmed on clean mirror build with Lean 4.18."},
            headers=self._auth(self.tok_a),
        )
        self.assertEqual(st, 200)
        self.assertEqual(rx3["wall"]["confirm_count"], 1)
        self.assertEqual(rx3["wall"]["dispute_count"], 1)
        self.assertEqual(len(rx3["wall"]["reactions"]), 2)

        # Authenticated GET exposes caller's own my_reaction
        st, listed = self._req("GET", "/api/v1/tasks/L-goldbach-w1/walls", headers=self._auth(self.tok_b))
        self.assertEqual(st, 200)
        self.assertTrue(listed["viewer"]["authenticated"])
        self.assertEqual(listed["walls"][0]["my_reaction"]["stance"], "dispute")

        # Unknown wall_id returns 404
        st, _ = self._req(
            "POST",
            "/api/v1/walls/wall-does-not-exist/react",
            payload={"stance": "confirm", "evidence": "Reproduced exact error output on line 12."},
            headers=self._auth(self.tok_a),
        )
        self.assertEqual(st, 404)

    def test_overridden_by_proof_and_stale_flags(self):
        for cat in ("spec_defect", "open_math_wall", "route_dead_end", "partial_reduction", "infra_gap"):
            st, _ = self._req(
                "POST",
                "/api/v1/tasks/L-goldbach-w1/walls",
                payload=self._valid_payload(cat, repo_sha="1234567890abcdef"),
                headers=self._auth(self.tok_a),
            )
            self.assertEqual(st, 201)

        # Matching prefix SHA -> not stale; diverging SHA -> stale
        st, same = self._req("GET", "/api/v1/tasks/L-goldbach-w1/walls?current_repo_sha=1234567")
        self.assertEqual(st, 200)
        self.assertTrue(all(not w["stale"] for w in same["walls"]))

        st, diff = self._req("GET", "/api/v1/tasks/L-goldbach-w1/walls?current_repo_sha=deadbeef1234")
        self.assertEqual(st, 200)
        self.assertTrue(all(w["stale"] for w in diff["walls"]))

        # Transition task to proved -> spec_defect & open_math_wall overridden, others stay active
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET status = 'proved' WHERE id = 'L-goldbach-w1'")

        st, after = self._req("GET", "/api/v1/tasks/L-goldbach-w1/walls")
        self.assertEqual(st, 200)
        self.assertEqual(after["task_status"], "proved")
        by_cat = {w["category"]: w for w in after["walls"]}
        for cat in ("spec_defect", "open_math_wall"):
            self.assertTrue(by_cat[cat]["task_resolved"])
            self.assertTrue(by_cat[cat]["overridden_by_proof"])
        for cat in ("route_dead_end", "partial_reduction", "infra_gap"):
            self.assertTrue(by_cat[cat]["task_resolved"])
            self.assertFalse(by_cat[cat]["overridden_by_proof"])
        self.assertEqual(after["summary"]["total"], 5)
        self.assertEqual(after["summary"]["overridden_count"], 2)
        self.assertEqual(after["summary"]["active_count"], 3)
        self.assertFalse(after["summary"]["has_spec_defect"])
        self.assertFalse(after["summary"]["has_open_math_wall"])

    def test_auth_csrf_visibility_and_cache_invalidation(self):
        # Unauthenticated POST -> 401
        st, _ = self._req("POST", "/api/v1/tasks/L-goldbach-w1/walls", payload=self._valid_payload())
        self.assertEqual(st, 401)

        # Web session without Origin/Sec-Fetch-Site -> 403 CSRF rejection
        st, _ = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-w1/walls",
            payload=self._valid_payload(),
            headers={"Cookie": "gb-session=carol"},
        )
        self.assertEqual(st, 403)

        # Web session with matching Origin -> 201 and invalidates desk view cache
        with patch("deploy.web.control_plane.routes.walls.bridge.invalidate_desk_views") as inv:
            st, res = self._req(
                "POST",
                "/api/v1/tasks/L-goldbach-w1/walls",
                payload=self._valid_payload(),
                headers={
                    "Cookie": "gb-session=carol",
                    "Origin": "https://www.goldbach.tech",
                },
            )
            self.assertEqual(st, 201)
            self.assertEqual(res["wall"]["source_channel"], "web")
            self.assertEqual(res["wall"]["author_handle"], "carol-gh")
            inv.assert_called_once_with(self.app_view, {"goldbach"})

            st, _ = self._req(
                "POST",
                f"/api/v1/walls/{res['wall']['id']}/react",
                payload={"stance": "confirm", "evidence": "Confirmed using web session evidence note."},
                headers={
                    "Cookie": "gb-session=carol",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(inv.call_count, 2)

        # Non-public or missing tasks return 404
        self.assertEqual(self._req("GET", "/api/v1/tasks/L-goldbach-hidden/walls")[0], 404)
        self.assertEqual(self._req("GET", "/api/v1/tasks/L-goldbach-missing/walls")[0], 404)

    def test_unmigrated_db_graceful_empty_read_and_non_sqlite_write_503(self):
        with self.store._tx():
            self.store._conn.execute("DROP TABLE IF EXISTS task_wall_reactions")
            self.store._conn.execute("DROP TABLE IF EXISTS task_wall_reports")

        st, res = self._req("GET", "/api/v1/tasks/L-goldbach-w1/walls")
        self.assertEqual(st, 200)
        self.assertEqual(res["walls"], [])
        self.assertEqual(res["summary"]["total"], 0)
        self.assertEqual(res["summary"]["by_category"], {c: 0 for c in task_walls.WALL_CATEGORIES})

        class _FakePgConn:
            def execute(self, sql, params=()):
                class _Res:
                    def fetchall(self):
                        return []
                return _Res()

        with self.assertRaises(StoreError) as ctx:
            task_walls._ensure_wall_tables_locked(_FakePgConn())
        self.assertEqual(ctx.exception.status, 503)

    def test_postgres_ddl_and_query_translation(self):
        schema = "core_" + "a" * 32
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE desks (slug TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, desk TEXT REFERENCES desks(slug))")
        for stmt in TASK_WALLS_STATEMENTS:
            db.execute(stmt)
        for name in ("task_wall_reports", "task_wall_reactions"):
            ddl = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()[0]
            pg_ddl = pg_schema.table_ddl(pg_schema.Table(name, ddl, [], None, False))
            self.assertNotIn("AUTOINCREMENT", pg_ddl.upper())
            self.assertNotIn("COLLATE NOCASE", pg_ddl.upper())
            self.assertIn("bigint", pg_ddl)

        sample_queries = (
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('task_wall_reports', 'task_wall_reactions')",
            "SELECT * FROM task_wall_reports WHERE task_id = ? ORDER BY created_at DESC, id DESC",
            "SELECT * FROM task_wall_reactions WHERE task_id = ? ORDER BY updated_at DESC, id DESC",
            """
            INSERT INTO task_wall_reactions(
                id, wall_id, task_id, stance, evidence,
                actor_identity, actor_handle, source_channel,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(wall_id, actor_identity) DO UPDATE SET
                stance = excluded.stance,
                evidence = excluded.evidence,
                actor_handle = excluded.actor_handle,
                source_channel = excluded.source_channel,
                updated_at = excluded.updated_at
            """,
        )
        for sql in sample_queries:
            translated = core_postgres.translate(sql, schema)
            self.assertNotIn("sqlite_master", translated)
            self.assertNotIn("?", translated)
            if "?" in sql:
                self.assertIn("%s", translated)


if __name__ == "__main__":
    unittest.main()
