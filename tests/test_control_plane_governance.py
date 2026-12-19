"""Unit tests for two-tier control-plane governance:
- Existing shared `publish` tokens act as member publisher tokens (publish, edit copy, delete unresolved dynamic tasks;
  propose routes as `pending`; cannot move tasks, cannot alter desks, cannot manage reserve pool).
- Dedicated `admin` super-admin tokens can move tasks across desks/routes, approve/reject/delete routes,
  manage desks (public/reserve/deleted), and toggle tasks/desks in the hidden reserve pool.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.board import BoardCache, desk_routes
from deploy.web.control_plane import bridge, ci_v4
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore


class _FakeHandler:
    def __init__(self, method: str, path: str, body: dict | None = None, token: str = ""):
        self.command = method
        self.path = path
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.status = 0
        self.resp_body = b""

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.status = status
        self.resp_body = body if isinstance(body, bytes) else str(body).encode("utf-8")

    def json(self):
        return json.loads(self.resp_body.decode("utf-8"))


class _FakeDesk:
    def __init__(self, slug: str):
        self.slug = slug
        self.gaps: dict[str, dict] = {}
        self.statement_hashes: dict[str, str] = {}

    def transaction(self, write: bool = False):
        class _Ctx:
            def __enter__(self_inner):
                class _Conn:
                    def execute(self_c, *args, **kwargs):
                        class _Cur:
                            def fetchone(self_f):
                                return None
                            def fetchall(self_f):
                                return []
                        return _Cur()
                return _Conn()
            def __exit__(self_inner, *args):
                return False
        return _Ctx()


class ControlPlaneGovernanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(self.tmp.name)
        self.admin_tok = self.store.issue_token("super-admin", ["admin", "publish", "submit"], label="super")["token"]
        self.member_tok = self.store.issue_token("task-publisher", ["publish"], label="member")["token"]
        self.submit_tok = self.store.issue_token("task-submitter", ["submit"], label="submitter")["token"]

        self.goldbach_desk = _FakeDesk("goldbach")
        self.erdos_desk = _FakeDesk("erdos")
        self.app = SimpleNamespace(
            DESKS={"goldbach": self.goldbach_desk, "erdos": self.erdos_desk},
            GAP_DESKS={},
            TASK_ROUTE={},
            GAPS=[],
            PROBLEMS={"erdos": {"gaps": [], "roadmap": []}},
            BOARD_CACHE=None,
        )
        self.router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
            app_view=self.app,
            start_ci_v4_dispatcher=False,
        )

    def tearDown(self):
        self.router.close()
        self.tmp.cleanup()

    def _call(self, method: str, path: str, body: dict | None = None, token: str = "") -> tuple[int, dict]:
        h = _FakeHandler(method, path, body=body, token=token)
        self.router.handle_request(h, method)
        return h.status, h.json()

    def _create_admin_task(self, tid: str, stmt: str, desk: str = "goldbach", visibility: str = "public") -> None:
        st, data = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": desk,
                "skip_lean_check": True,
                "id": tid,
                "statement": stmt,
                "visibility": visibility,
                "plain_statement": {"zh": f"测试命题 {tid}", "en": f"Test {tid}"},
            },
            token=self.admin_tok,
        )
        self.assertEqual(st, 201, data)

    def _warm_task_boards(self):
        cache = self.app.BOARD_CACHE = BoardCache()
        self.app.invalidate_desk_cache = lambda desk, **kw: cache.invalidate(
            desk, desks=self.app.DESKS, **kw)
        for desk in self.app.DESKS.values():
            cache.snapshots[desk] = (time.monotonic() + 10, {}, {"by_id": {}})
        return cache

    def test_first_public_task_evicts_only_the_empty_board(self):
        cache = self._warm_task_boards()
        self._create_admin_task("L-goldbach-board-first", "∀ n : Nat, n + 1 = n + 1")
        self.assertNotIn(self.goldbach_desk, cache.snapshots)
        self.assertIn(self.erdos_desk, cache.snapshots)

    def test_new_public_task_keeps_boards_but_hide_and_republish_evict(self):
        self._create_admin_task("L-goldbach-board-existing", "∀ n : Nat, n + 2 = n + 2")
        cache = self._warm_task_boards()
        tid = "L-goldbach-board-add"
        self._create_admin_task(tid, "∀ n : Nat, n + 1 = n + 1")
        for desk in self.app.DESKS.values():
            self.assertLess(cache.snapshots[desk][0], time.monotonic())
        self.assertNotIn(self.erdos_desk, cache.verdict_gen)
        for visibility in ("reserve", "public"):
            cache.snapshots[self.goldbach_desk] = (time.monotonic() + 10, {}, {})
            status, body = self._call("POST", f"/api/v1/tasks/{tid}/visibility",
                                      {"visibility": visibility}, self.admin_tok)
            self.assertEqual(status, 200, body)
            self.assertNotIn(self.goldbach_desk, cache.snapshots)

    def test_list_tasks_ranks_before_fetching_page_details(self):
        store = self.store
        db = store._conn
        prefix = "L-goldbach-page-"
        for i, suffix in enumerate(("a", "b", "c", "d", "e", "f", "hidden")):
            self._create_admin_task(prefix + suffix, f"∀ n : Nat, n + {i} = n + {i}",
                                    visibility="reserve" if suffix == "hidden" else "public")
        db.execute("UPDATE tasks SET points_base = 2, opened_at = 1000")
        db.execute("UPDATE tasks SET status = 'proved' WHERE id = ?", (prefix + "e",))
        db.execute("UPDATE tasks SET status = 'refuted' WHERE id = ?", (prefix + "f",))
        for suffix, deps, points in (("a", ["b", "f"], 90), ("b", ["d"], 80), ("c", ["e"], 2), ("d", [], 5)):
            db.execute("UPDATE tasks SET depends_on_json = ?, points_base = ? WHERE id = ?",
                       (json.dumps([prefix + d for d in deps]), points, prefix + suffix))

        statements = []
        db.set_trace_callback(statements.append)
        try:
            with patch.object(store, "_hydrate_task", wraps=store._hydrate_task) as hydrate:
                page = store.list_tasks(limit=2, offset=1, query="page-", desk="goldbach")
                self.assertEqual(hydrate.call_count, 2)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(page["total"], 4)
        self.assertEqual([(t["id"], t["readiness"]) for t in page["tasks"]],
                         [(prefix + "c", "ready"), (prefix + "b", "deps_incomplete")])
        details = [s for s in statements if "SELECT t.* FROM json_each(" in s]
        self.assertEqual(len(details), 1)
        page_ids = json.dumps([prefix + "c", prefix + "b"])
        self.assertIn(f"json_each('{page_ids}')", details[0])
        self.assertIn("t.id=ids.value", details[0])
        self.assertIn("d.visibility = 'public'", details[0])
        self.assertIn("t.visibility = 'public'", details[0])
        self.assertNotIn(prefix + "a", details[0])
        self.assertNotIn(prefix + "d", details[0])
        self.assertEqual(store.list_tasks(offset=3)["tasks"][0]["readiness"], "blocked_refuted")
        ready = store.list_tasks(ready_only=True, limit=1)
        self.assertEqual((ready["total"], ready["tasks"][0]["id"]), (2, prefix + "d"))
        self.assertEqual(store.list_tasks(offset=4), {"total": 4, "offset": 4, "limit": 50, "tasks": []})
        self.assertEqual(store.list_tasks(status="all", visibility="all", can_view_reserve=True,
                                          can_view_deleted=True)["total"], 7)

    def test_summary_is_a_small_projection_of_the_same_authorized_page(self):
        for i in range(4):
            self._create_admin_task(f"L-goldbach-small-{i}", f"∀ n : Nat, n + {i} = n + {i}",
                                    visibility="reserve" if i == 3 else "public")
        path = "/api/v1/tasks?desk=goldbach&q=small-&offset=1&limit=2"
        self.assertEqual(self._call("GET", path)[0], 401)
        status, full = self._call("GET", path, token=self.submit_tok)
        self.assertEqual((status, full["total"]), (200, 3))
        statements = []
        self.store._conn.set_trace_callback(statements.append)
        try:
            with patch.object(self.store, "_hydrate_task", side_effect=AssertionError):
                status, small = self._call("GET", path + "&summary=1", token=self.submit_tok)
        finally:
            self.store._conn.set_trace_callback(None)
        self.assertEqual(status, 200)
        fields = ("id", "desk", "status", "statement_sha256", "updated_at", "points", "readiness")
        self.assertIn("statement", full["tasks"][0])
        self.assertEqual(small, {**full, "tasks": [{k: t[k] for k in fields} for t in full["tasks"]]})
        pages = [s for s in statements if "t.id=ids.value" in s]
        self.assertEqual(len(pages), 1)
        page_ids = json.dumps([t["id"] for t in full["tasks"]])
        self.assertIn(f"json_each('{page_ids}')", pages[0])
        self.assertNotIn("t.*", pages[0])
        self.assertIn("d.visibility = 'public'", pages[0])
        self.assertIn("t.visibility = 'public'", pages[0])
        self.assertEqual(self._call("GET", path + "&summary=1&visibility=reserve", token=self.submit_tok)[0], 403)

    def test_member_can_publish_edit_copy_close_and_delete_but_cannot_move(self):
        # Member can publish (enqueues check_statement; cannot skip_lean_check)
        st, data = self._call(
            "POST",
            "/api/v1/tasks",
            {"desk": "goldbach", "id": "L-goldbach-mem-pub", "statement": "∀ n : Nat, n = n"},
            token=self.member_tok,
        )
        self.assertEqual(st, 202, data)
        self.assertEqual(data["status"], "checking")

        # Create a live published dynamic task to test edit/move/close/delete
        self._create_admin_task("L-goldbach-gov-one", "∀ n : Nat, n + 0 = n")
        self.assertIn("L-goldbach-gov-one", self.goldbach_desk.gaps)

        # Member CAN edit copy fields
        st, data = self._call(
            "PATCH",
            "/api/v1/tasks/L-goldbach-gov-one",
            {"brief": {"zh": "成员补充说明", "en": "Member brief"}},
            token=self.member_tok,
        )
        self.assertEqual(st, 200, data)
        self.assertEqual(data["brief"]["zh"], "成员补充说明")

        # Member CANNOT move task via PATCH (route_id / desk / program / visibility / points_base)
        for bad_patch in (
            {"route_id": "new-route"},
            {"desk": "erdos"},
            {"program": "grh"},
            {"visibility": "reserve"},
            {"points_base": 99},
        ):
            st, data = self._call("PATCH", "/api/v1/tasks/L-goldbach-gov-one", bad_patch, token=self.member_tok)
            self.assertEqual(st, 403, f"expected 403 for {bad_patch}, got {st} {data}")

        # Member CANNOT call /move endpoint
        st, _ = self._call("POST", "/api/v1/tasks/L-goldbach-gov-one/move", {"desk": "erdos"}, token=self.member_tok)
        self.assertEqual(st, 403)

        # Member CAN close and reopen dynamic task
        st, data = self._call("POST", "/api/v1/tasks/L-goldbach-gov-one/close", {"reason": "duplicate"}, token=self.member_tok)
        self.assertEqual(st, 200, data)
        self.assertEqual(data["status"], "closed")

        # Member CAN delete unresolved dynamic task (both DELETE and POST /delete)
        st, data = self._call("DELETE", "/api/v1/tasks/L-goldbach-gov-one", {"reason": "cleanup"}, token=self.member_tok)
        self.assertEqual(st, 200, data)
        self.assertTrue(data["deleted"])
        self.assertNotIn("L-goldbach-gov-one", self.goldbach_desk.gaps)

    def test_admin_can_move_task_across_desks_and_routes(self):
        self._create_admin_task("L-goldbach-move-me", "∀ a : Nat, a + 1 = Nat.succ a")
        self.assertIn("L-goldbach-move-me", self.goldbach_desk.gaps)

        st, data = self._call(
            "POST",
            "/api/v1/tasks/L-goldbach-move-me/move",
            {"desk": "erdos", "route_id": "sieve-exp", "program": "correlation", "points_base": 5, "reason": "rehome"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, data)
        self.assertEqual(data["desk"], "erdos")
        self.assertEqual(data["route_id"], "sieve-exp")
        self.assertEqual(data["program"], "correlation")
        self.assertNotIn("L-goldbach-move-me", self.goldbach_desk.gaps)
        self.assertIn("L-goldbach-move-me", self.erdos_desk.gaps)
        self.assertEqual(self.app.GAP_DESKS.get("L-goldbach-move-me"), "erdos")
        self.assertEqual(self.app.TASK_ROUTE.get("L-goldbach-move-me"), "sieve-exp")

        # Cross-desk PATCH must also preserve the new TASK_ROUTE & GAP_DESKS mapping
        st, pdata = self._call(
            "PATCH",
            "/api/v1/tasks/L-goldbach-move-me",
            {"desk": "goldbach", "route_id": "analytic-back"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, pdata)
        self.assertNotIn("L-goldbach-move-me", self.erdos_desk.gaps)
        self.assertIn("L-goldbach-move-me", self.goldbach_desk.gaps)
        self.assertEqual(self.app.GAP_DESKS.get("L-goldbach-move-me"), "goldbach")
        self.assertEqual(self.app.TASK_ROUTE.get("L-goldbach-move-me"), "analytic-back")

        # Deleting a route clears reassigned tasks' stale TASK_ROUTE back to default
        st, _ = self._call(
            "POST",
            "/api/v1/routes",
            {"desk": "goldbach", "id": "analytic-back", "title_zh": "临时路线", "title_en": "Temp"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 201)
        st, del_rt = self._call(
            "POST",
            "/api/v1/routes/goldbach/analytic-back/delete",
            {"reason": "cleanup"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, del_rt)
        self.assertEqual(self.app.TASK_ROUTE.get("L-goldbach-move-me"), "default")

    def test_member_can_create_route_directly_and_admin_can_modify_or_delete(self):
        # Member creates a new route directly -> 201 approved immediately on frontend
        st, data = self._call(
            "POST",
            "/api/v1/routes",
            {"desk": "goldbach", "id": "analytic-new", "title_zh": "新解析方向", "title_en": "New Analytic"},
            token=self.member_tok,
        )
        self.assertEqual(st, 201, data)
        self.assertEqual(data["status"], "approved")

        # Immediately appears in public GET /api/v1/routes and frontend desk_routes
        st, pub = self._call("GET", "/api/v1/routes?desk=goldbach")
        self.assertEqual(st, 200)
        self.assertEqual([r["id"] for r in pub["routes"]], ["analytic-new"])
        fe_routes = desk_routes(
            "goldbach", "zh",
            desks=self.app.DESKS, gaps=[], problems=self.app.PROBLEMS,
            goldbach_catalogue={"tracks": []}, approved_routes=pub["routes"],
        )
        self.assertIn("analytic-new", [r[0] for r in fe_routes])

        # Member CANNOT overwrite or delete an existing route
        st, _ = self._call(
            "POST",
            "/api/v1/routes",
            {"desk": "goldbach", "id": "analytic-new", "title_zh": "篡改", "title_en": "Hijack"},
            token=self.member_tok,
        )
        self.assertEqual(st, 403)
        st, _ = self._call("DELETE", "/api/v1/routes/goldbach/analytic-new", {}, token=self.member_tok)
        self.assertEqual(st, 403)

        # Admin CAN update and delete routes
        st, upd = self._call(
            "POST",
            "/api/v1/routes",
            {"desk": "goldbach", "id": "analytic-new", "title_zh": "管理员调整方向名", "title_en": "Admin Tuned"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 201, upd)
        self.assertEqual(upd["title_zh"], "管理员调整方向名")
        st, deleted = self._call("DELETE", "/api/v1/routes/goldbach/analytic-new", {"reason": "prune"}, token=self.admin_tok)
        self.assertEqual(st, 200, deleted)
        self.assertTrue(deleted["deleted"])

    def test_reserve_pool_visible_and_publishable_by_member_but_only_admin_moves_or_deletes_desks(self):
        # Member CAN submit new task directly into reserve pool
        st, mem_res = self._call(
            "POST",
            "/api/v1/tasks",
            {"desk": "goldbach", "id": "L-goldbach-mem-res", "statement": "∀ z : Nat, z = z", "visibility": "reserve"},
            token=self.member_tok,
        )
        self.assertEqual(st, 202, mem_res)
        self.assertEqual(mem_res["status"], "checking")

        # Admin-created reserve task: hidden from public frontend, anonymous API (401), and submit-only viewers
        self._create_admin_task("L-goldbach-res-a", "∀ x : Nat, 0 + x = x", visibility="reserve")
        self.assertNotIn("L-goldbach-res-a", self.goldbach_desk.gaps)
        st, _ = self._call("GET", "/api/v1/tasks?desk=goldbach")
        self.assertEqual(st, 401)
        st, pub_tasks = self._call("GET", "/api/v1/tasks?desk=goldbach", token=self.submit_tok)
        self.assertEqual(st, 200)
        self.assertEqual([t["id"] for t in pub_tasks["tasks"]], [])
        st, _ = self._call("GET", "/api/v1/tasks?visibility=reserve", token=self.submit_tok)
        self.assertEqual(st, 403)
        st, _ = self._call("GET", "/api/v1/tasks/L-goldbach-res-a")
        self.assertEqual(st, 404)

        # Member (publish) CAN view reserve pool tasks and fetch reserve task detail
        st, mem_view = self._call("GET", "/api/v1/tasks?visibility=reserve", token=self.member_tok)
        self.assertEqual(st, 200, mem_view)
        self.assertEqual([t["id"] for t in mem_view["tasks"]], ["L-goldbach-res-a"])
        st, mem_one = self._call("GET", "/api/v1/tasks/L-goldbach-res-a", token=self.member_tok)
        self.assertEqual(st, 200, mem_one)
        self.assertEqual(mem_one["visibility"], "reserve")

        # Member CANNOT toggle reserve <-> public visibility (admin controls frontend placement)
        st, _ = self._call("POST", "/api/v1/tasks/L-goldbach-res-a/visibility", {"visibility": "public"}, token=self.member_tok)
        self.assertEqual(st, 403)

        # Admin CAN promote reserve task to public frontend
        st, prom = self._call("POST", "/api/v1/tasks/L-goldbach-res-a/visibility", {"visibility": "public"}, token=self.admin_tok)
        self.assertEqual(st, 200, prom)
        self.assertIn("L-goldbach-res-a", self.goldbach_desk.gaps)

        # Member CANNOT move/delete desks
        st, _ = self._call("POST", "/api/v1/desks/erdos/visibility", {"visibility": "reserve"}, token=self.member_tok)
        self.assertEqual(st, 403)
        st, _ = self._call("DELETE", "/api/v1/desks/erdos", {}, token=self.member_tok)
        self.assertEqual(st, 403)

        # Admin CAN move erdos into reserve pool: hidden from public, visible to member & admin
        st, _ = self._call("POST", "/api/v1/desks/erdos/visibility", {"visibility": "reserve"}, token=self.admin_tok)
        self.assertEqual(st, 200)
        self.assertIn("erdos", self.store.hidden_desk_slugs())
        st, pub_desks = self._call("GET", "/api/v1/desks")
        self.assertNotIn("erdos", [d["slug"] for d in pub_desks["desks"]])
        st, mem_res_desks = self._call("GET", "/api/v1/desks?visibility=reserve", token=self.member_tok)
        self.assertIn("erdos", [d["slug"] for d in mem_res_desks["desks"]])

        # Member CAN publish into reserve desk directly
        st, mem_in_res_desk = self._call(
            "POST",
            "/api/v1/tasks",
            {"desk": "erdos", "id": "L-erdos-res-item", "statement": "∀ k : Nat, k = k"},
            token=self.member_tok,
        )
        self.assertEqual(st, 202, mem_in_res_desk)

        # Flagship goldbach is protected; admin can delete erdos
        st, _ = self._call("DELETE", "/api/v1/desks/goldbach", {}, token=self.admin_tok)
        self.assertEqual(st, 409)
        st, del_erdos = self._call("DELETE", "/api/v1/desks/erdos", {"reason": "retired"}, token=self.admin_tok)
        self.assertEqual(st, 200, del_erdos)
        self.assertTrue(del_erdos["deleted"])

    def test_admin_can_move_seed_tasks_across_desks_preserving_id_deps_verdicts_and_restarts(self):
        import sqlite3
        from contextlib import contextmanager

        class _SqliteDesk:
            def __init__(self, slug: str, db_path: Path):
                self.slug = slug
                self.db_path = db_path
                self.gaps: dict[str, dict] = {}
                self.statement_hashes: dict[str, str] = {}
                conn = sqlite3.connect(str(db_path))
                conn.executescript(
                    """
                    CREATE TABLE goldbach_leases (
                        token_hash TEXT PRIMARY KEY, gap TEXT NOT NULL, handle TEXT NOT NULL,
                        run_id INTEGER UNIQUE, verdict TEXT, finished_at INTEGER, points INTEGER
                    );
                    CREATE TABLE verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt));
                    CREATE TABLE goldbach_task_openings (gap TEXT PRIMARY KEY, opened_at INTEGER NOT NULL);
                    """
                )
                conn.commit()
                conn.close()

            @contextmanager
            def transaction(self, write: bool = False):
                conn = sqlite3.connect(str(self.db_path))
                try:
                    yield conn
                    if write:
                        conn.commit()
                finally:
                    conn.close()

            def proved_gaps(self, conn):
                return {r[0] for r in conn.execute("SELECT DISTINCT gap FROM goldbach_leases WHERE verdict='ACCEPTED'").fetchall()}

        gb_db = Path(self.tmp.name) / "gb.sqlite3"
        sp_db = Path(self.tmp.name) / "sp.sqlite3"
        gb_desk = _SqliteDesk("goldbach", gb_db)
        sp_desk = _SqliteDesk("sieve-parity", sp_db)

        gap_a = {
            "id": "L-sieve-parity-base",
            "module": "Conjectures.SieveParity.Base",
            "file": "lean/Conjectures/SieveParity/Base.lean",
            "statement": "∀ n : Nat, n = n",
            "plain_statement": {"zh": "筛法基础", "en": "Sieve base"},
            "brief": {"zh": "说明A", "en": "Brief A"},
            "track": "sieve-base",
            "depends_on": [],
            "imports": [],
        }
        gap_b = {
            "id": "L-sieve-parity-step",
            "module": "Conjectures.SieveParity.Step",
            "file": "lean/Conjectures/SieveParity/Step.lean",
            "statement": "∀ n : Nat, n + 0 = n",
            "plain_statement": {"zh": "筛法推进", "en": "Sieve step"},
            "brief": {"zh": "说明B", "en": "Brief B"},
            "track": "sieve-base",
            "depends_on": ["L-sieve-parity-base"],
            "imports": [],
        }
        sp_desk.gaps = {gap_a["id"]: dict(gap_a), gap_b["id"]: dict(gap_b)}

        # Seed a real ACCEPTED verdict record for gap_a in sieve-parity.sqlite3
        with sp_desk.transaction(write=True) as sc:
            sc.execute(
                "INSERT INTO goldbach_leases VALUES('th_1', 'L-sieve-parity-base', 'alice', 9001, 'ACCEPTED', 1700000000, 10)"
            )
            sc.execute("INSERT INTO verdicts VALUES(9001, 1, X'7b7d')")
            sc.execute("INSERT INTO goldbach_task_openings VALUES('L-sieve-parity-base', 1699999000)")

        app2 = SimpleNamespace(
            DESKS={"goldbach": gb_desk, "sieve-parity": sp_desk},
            GAP_DESKS={"L-sieve-parity-base": "sieve-parity", "L-sieve-parity-step": "sieve-parity"},
            TASK_ROUTE={"L-sieve-parity-base": "sieve-base", "L-sieve-parity-step": "sieve-base"},
            GAPS=[],
            PROBLEMS={"sieve-parity": {"gaps": [dict(gap_a), dict(gap_b)], "roadmap": []}},
            BOARD_CACHE=None,
        )
        bridge.seed_tasks_from_desks(self.store, app2.DESKS)
        router2 = ControlPlane(self.store, public_origin="https://www.goldbach.tech",
                               cli_path=Path(self.tmp.name) / "gb.py", app_view=app2, start_ci_v4_dispatcher=False)

        def call2(method, path, body, tok):
            h = _FakeHandler(method, path, body=body, token=tok)
            router2.handle_request(h, method)
            return h.status, h.json()

        # Member CANNOT move seed task
        st, _ = call2("POST", "/api/v1/tasks/L-sieve-parity-base/move", {"desk": "goldbach"}, self.member_tok)
        self.assertEqual(st, 403)

        # Admin moves proved seed task A first (even while B in old desk still depends on A!), preserving ID & verdicts
        st, res_a = call2(
            "POST",
            "/api/v1/tasks/L-sieve-parity-base/move",
            {"desk": "goldbach", "route_id": "sieve-migrated", "reason": "merge sieve-parity into goldbach"},
            self.admin_tok,
        )
        self.assertEqual(st, 200, res_a)
        self.assertEqual(res_a["id"], "L-sieve-parity-base")
        self.assertEqual(res_a["desk"], "goldbach")
        self.assertEqual(res_a["route_id"], "sieve-migrated")
        self.assertEqual(res_a["status"], "proved")
        self.assertNotIn("L-sieve-parity-base", sp_desk.gaps)
        self.assertIn("L-sieve-parity-base", gb_desk.gaps)
        self.assertEqual(gb_desk.gaps["L-sieve-parity-base"]["track"], "sieve-migrated")

        # Verify proof/verdict records were copied to goldbach DB
        with gb_desk.transaction() as gc:
            self.assertIn("L-sieve-parity-base", gb_desk.proved_gaps(gc))
            v_cnt = gc.execute("SELECT COUNT(*) FROM verdicts WHERE run_id = 9001").fetchone()[0]
            self.assertEqual(v_cnt, 1)

        # Admin moves dependent open seed task B next, preserving depends_on!
        st, res_b = call2(
            "POST",
            "/api/v1/tasks/L-sieve-parity-step/move",
            {"desk": "goldbach", "route_id": "sieve-migrated"},
            self.admin_tok,
        )
        self.assertEqual(st, 200, res_b)
        self.assertEqual(res_b["depends_on"], ["L-sieve-parity-base"])
        self.assertIn("L-sieve-parity-step", gb_desk.gaps)
        self.assertNotIn("L-sieve-parity-step", sp_desk.gaps)

        # Simulate container restart: static catalogue puts A and B back into sp_desk, then hydrate runs
        sp_desk.gaps = {gap_a["id"]: dict(gap_a), gap_b["id"]: dict(gap_b)}
        gb_desk.gaps = {}
        app2.GAPS = []
        app2.GAP_DESKS = {"L-sieve-parity-base": "sieve-parity", "L-sieve-parity-step": "sieve-parity"}
        bridge.seed_tasks_from_desks(self.store, app2.DESKS)
        bridge.sync_dynamic_tasks_to_desks(app2, self.store, task_ids=None)
        self.assertNotIn("L-sieve-parity-base", sp_desk.gaps)
        self.assertNotIn("L-sieve-parity-step", sp_desk.gaps)
        self.assertIn("L-sieve-parity-base", gb_desk.gaps)
        self.assertIn("L-sieve-parity-step", gb_desk.gaps)
        self.assertEqual(gb_desk.gaps["L-sieve-parity-base"]["track"], "sieve-migrated")
        self.assertEqual(gb_desk.gaps["L-sieve-parity-step"]["depends_on"], ["L-sieve-parity-base"])

    def test_refute_submission_with_target_module_and_route_refutations_closed_task(self):
        from deploy.web import board as web_board, pages as web_pages

        # 1. Regression for PUT /api/v1/desk-upload refute submissions (policy.MODULE_RE AttributeError)
        self._create_admin_task("L-goldbach-refute-target", "∀ n : Nat, n = n")
        actor_row = self.store.ensure_actor("alice")
        actor = {"actor_id": actor_row["id"], "handle": actor_row["handle"], "scopes": ["submit"]}
        target_mod = "Conjectures.Cuts.Refute0123456789abcdef01234567"
        target_file = "lean/Conjectures/Cuts/Refute0123456789abcdef01234567.lean"
        sub = self.store.create_submission(
            task_id="L-goldbach-refute-target",
            kind="refute",
            files={target_file: b"import Mathlib\ntheorem refute_seed : False := by trivial\n"},
            actor=actor,
            target_module=target_mod,
            target_file=target_file,
        )
        self.assertEqual(sub["module"], target_mod)
        self.assertEqual(sub["entry_file"], target_file)

        # 2. Regression for KeyError in pages.route_refutations when a static task is closed/removed
        sp_desk = SimpleNamespace(
            gaps={
                "L-square-packing-keep": {
                    "id": "L-square-packing-keep",
                    "plain_statement": {"zh": "保留题", "en": "Keep"},
                    "refutation": {"status": "verified", "pr": 42},
                }
            }
        )
        problems = {
            "square-packing": {
                "roadmap": [
                    {
                        "route_id": "seventeen-square-frontier",
                        "zh": ("十七正方形前沿", "说明"),
                        "en": ("17-square frontier", "desc"),
                        "tasks": [
                            {"id": "L-square-packing-keep", "zh": "保留题", "en": "Keep"},
                            {"id": "L-square-packing-seventeen-lower-4661", "zh": "已关闭题", "en": "Closed"},
                        ],
                    }
                ]
            }
        }
        routes = web_board.desk_routes(
            "square-packing",
            "zh",
            desks={"square-packing": sp_desk},
            gaps=[],
            problems=problems,
            goldbach_catalogue={},
        )
        self.assertEqual(len(routes), 1)
        self.assertEqual(list(routes[0][3].keys()), ["L-square-packing-keep"])

        fake_app = SimpleNamespace(DESKS={"square-packing": sp_desk})
        rendered = web_pages.route_refutations(
            fake_app,
            "square-packing",
            ["L-square-packing-keep", "L-square-packing-seventeen-lower-4661"],
            "zh",
        )
        self.assertIn("已证伪", rendered)
        self.assertIn("#42", rendered)

    def test_seed_refutation_and_bidirectional_depends_on_sync_and_dynamic_routes(self):
        from contextlib import closing, contextmanager
        import sqlite3
        from types import SimpleNamespace
        from web import board as web_board
        from web.control_plane import bridge

        class _RichDesk:
            def __init__(self, slug, db_path, gaps):
                self.slug = slug
                self.db_path = db_path
                self.gaps = {g["id"]: dict(g) for g in gaps}
                self.statement_hashes = {}
                with closing(sqlite3.connect(db_path)) as c:
                    c.execute(
                        "CREATE TABLE IF NOT EXISTS goldbach_leases (token_hash TEXT PRIMARY KEY, gap TEXT, handle TEXT, run_id INTEGER, kind TEXT, verdict TEXT, finished_at INTEGER, released_at INTEGER, release_reason TEXT, private_diagnostic TEXT, expires_at INTEGER, reward_pool_id INTEGER)"
                    )
                    c.execute("CREATE TABLE IF NOT EXISTS goldbach_task_openings (gap TEXT PRIMARY KEY, opened_at INTEGER)")
                    c.commit()

            @contextmanager
            def transaction(self, write=False):
                with closing(sqlite3.connect(self.db_path)) as c:
                    c.row_factory = sqlite3.Row
                    yield c
                    if write:
                        c.commit()

            def proved_gaps(self, conn):
                return {r[0] for r in conn.execute("SELECT gap FROM goldbach_leases WHERE kind='prove' AND verdict='ACCEPTED'")}

        db_gb = Path(self.tmp.name) / "rich_gb.sqlite3"
        gap_ref = {
            "id": "L-goldbach-seed-refuted",
            "module": "Conjectures.Goldbach.SeedRefuted",
            "file": "lean/Conjectures/Goldbach/SeedRefuted.lean",
            "statement": "∀ n : Nat, n = n + 1",
            "plain_statement": {"zh": "可反证种子题", "en": "Refutable seed"},
            "track": "t-base",
            "depends_on": [],
            "imports": [],
        }
        gap_ov = {
            "id": "L-goldbach-seed-overlay-sync",
            "module": "Conjectures.Goldbach.SeedOverlaySync",
            "file": "lean/Conjectures/Goldbach/SeedOverlaySync.lean",
            "statement": "∀ n : Nat, n + 2 = 2 + n",
            "plain_statement": {"zh": "叠加同步种子题", "en": "Overlay sync seed"},
            "track": "t-base",
            "depends_on": [],
            "imports": [],
        }
        gap_edit = {
            "id": "L-goldbach-seed-edited-deps",
            "module": "Conjectures.Goldbach.SeedEditedDeps",
            "file": "lean/Conjectures/Goldbach/SeedEditedDeps.lean",
            "statement": "∀ n : Nat, n + 3 = 3 + n",
            "plain_statement": {"zh": "手改依赖种子题", "en": "Edited deps seed"},
            "track": "t-base",
            "depends_on": [],
            "imports": [],
        }
        gb = _RichDesk("goldbach", db_gb, [gap_ref, gap_ov, gap_edit])
        with gb.transaction(write=True) as c:
            c.execute(
                "INSERT INTO goldbach_leases VALUES('th_ref', 'L-goldbach-seed-refuted', 'bob', 88, 'refute', 'ACCEPTED', 1700000000, NULL, NULL, NULL, 9999999999, NULL)"
            )

        # Seed into store: refuted seed task must become status='refuted'.
        bridge.seed_tasks_from_desks(self.store, {"goldbach": gb})
        self.assertEqual(self.store.get_task("L-goldbach-seed-refuted")["status"], "refuted")

        # Create a dynamic task and patch gap_edit's depends_on via admin API.
        st, _ = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "goldbach",
                "skip_lean_check": True,
                "tasks": [
                    {
                        "id": "L-goldbach-dyn-prereq",
                        "statement": "∀ n : Nat, n + 4 = 4 + n",
                        "route_id": "t-dyn",
                        "role": "target",
                        "plain_statement": {"zh": "动态前置", "en": "Dyn prereq"},
                    }
                ],
            },
            self.admin_tok,
        )
        self.assertEqual(st, 201)
        self.assertEqual(self.store.get_task("L-goldbach-dyn-prereq")["role"], "target")

        self.store.update_task_metadata(
            "L-goldbach-seed-edited-deps",
            {"depends_on": ["L-goldbach-dyn-prereq"]},
            actor_handle="admin",
            is_admin=True,
        )

        # Simulate container restart with a new static overlay edge on gap_ov, and fresh DESKS.
        gap_ov_v2 = {**gap_ov, "depends_on": ["L-goldbach-seed-refuted"]}
        gb_restarted = _RichDesk("goldbach", db_gb, [gap_ref, gap_ov_v2, gap_edit])
        app_restarted = SimpleNamespace(
            DESK=gb_restarted,
            DESKS={"goldbach": gb_restarted},
            GAP_DESKS={},
            TASK_ROUTE={},
            GAPS=[],
            PROBLEMS={},
            BOARD_CACHE=None,
            CONTROL_PLANE=SimpleNamespace(store=self.store),
            RELEASE_SHA="a" * 40,
            GOLDBACH_CATALOGUE={
                "tracks": [
                    {
                        "id": "t-base",
                        "title": {"zh": "基础路线", "en": "Base track"},
                        "description": {"zh": "基础", "en": "Base"},
                        "feeds": [],
                    }
                ]
            },
        )
        bridge.seed_tasks_from_desks(self.store, app_restarted.DESKS)
        bridge.sync_dynamic_tasks_to_desks(app_restarted, self.store, task_ids=None)

        # Unoverridden seed task refreshed depends_on into platform.sqlite3.
        self.assertEqual(
            self.store.get_task("L-goldbach-seed-overlay-sync")["depends_on"],
            ["L-goldbach-seed-refuted"],
        )
        # Overridden seed task kept its dynamic dependency across restart and hydrated it into live Desk.
        self.assertEqual(
            gb_restarted.gaps["L-goldbach-seed-edited-deps"]["depends_on"],
            ["L-goldbach-dyn-prereq"],
        )
        # Dynamic task preserved explicit role='target' and dynamic=True.
        self.assertEqual(gb_restarted.gaps["L-goldbach-dyn-prereq"]["role"], "target")
        self.assertTrue(gb_restarted.gaps["L-goldbach-dyn-prereq"]["dynamic"])

        # Dynamic route with feeds appears in both desk_routes and goldbach_tracks, with cycle guard.
        self.store.upsert_route(
            "goldbach",
            "t-dyn",
            title_zh="动态路线",
            title_en="Dynamic track",
            description_zh="说明",
            description_en="Desc",
            feeds=["t-base"],
            actor_handle="admin",
            is_admin=True,
        )
        # Adding a second route creating a potential cycle t-dyn -> t-base -> t-dyn must not crash.
        self.store.upsert_route(
            "goldbach",
            "t-base",
            title_zh="基础路线",
            title_en="Base track",
            feeds=["t-dyn"],
            actor_handle="admin",
            is_admin=True,
        )
        routes = web_board.desk_routes(
            "goldbach",
            "zh",
            desks=app_restarted.DESKS,
            gaps=[],
            problems={},
            goldbach_catalogue=app_restarted.GOLDBACH_CATALOGUE,
            approved_routes=self.store.list_routes(desk="goldbach", status="approved"),
        )
        by_rid = {r[0]: r for r in routes}
        self.assertIn("t-dyn", by_rid)
        self.assertEqual(by_rid["t-dyn"][4], [("t-base", "基础路线")])

        tracks, tracks_rev = web_board.goldbach_tracks(app_restarted)
        self.assertNotEqual(tracks_rev, app_restarted.RELEASE_SHA)
        by_tid = {t["id"]: t for t in tracks}
        self.assertIn("t-dyn", by_tid)
        # Feeds graph must remain strictly acyclic (cannot have both t-base->t-dyn and t-dyn->t-base).
        self.assertFalse("t-dyn" in by_tid["t-base"]["feeds"] and "t-base" in by_tid["t-dyn"]["feeds"])

        # board_overview must include updated tracks when client sends stale RELEASE_SHA, and omit on tracks_rev.
        fake_data = {
            "catalogue_revision": app_restarted.RELEASE_SHA,
            "tracks_revision": tracks_rev,
            "tracks": tracks,
            "gaps": [],
            "results": [],
            "desk": {"assignments": {}, "leaderboard": []},
            "counts": {"published": 0, "accepted": 0, "open": 0, "attempts": 0},
        }
        ov_stale = web_board.board_overview(gb_restarted, gb_restarted, fake_data, lang="zh", known_tracks=app_restarted.RELEASE_SHA)
        self.assertIn("tracks", ov_stale)
        ov_fresh = web_board.board_overview(gb_restarted, gb_restarted, fake_data, lang="zh", known_tracks=tracks_rev)
        self.assertNotIn("tracks", ov_fresh)

    def test_async_check_statement_preserves_metadata_role_cross_desk_depends_on_and_delete_guard(self):
        # 1) Create a prerequisite dynamic task on erdos.
        st, _ = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "erdos",
                "skip_lean_check": True,
                "tasks": [
                    {
                        "id": "L-erdos-cross-prereq",
                        "statement": "∀ n : Nat, n + 20 = 20 + n",
                        "plain_statement": {"zh": "跨站前置", "en": "Cross-desk prereq"},
                    }
                ],
            },
            self.admin_tok,
        )
        self.assertEqual(st, 201)

        # 2) Member cannot publish a goldbach task depending on an erdos task.
        st, err = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "goldbach",
                "tasks": [
                    {
                        "id": "L-goldbach-member-cross-fail",
                        "statement": "∀ n : Nat, n + 21 = 21 + n",
                        "depends_on": ["L-erdos-cross-prereq"],
                    }
                ],
            },
            self.member_tok,
        )
        self.assertEqual(st, 400, err)
        self.assertEqual(err["error"], "unknown_dependency")

        # 3) Admin publishes via async check_statement (skip_lean_check=False) with full metadata, role='target',
        #    and cross-desk depends_on; worker acceptance must preserve every field!
        st, queued = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "goldbach",
                "skip_lean_check": False,
                "tasks": [
                    {
                        "id": "L-goldbach-async-cross-target",
                        "statement": "∀ n : Nat, n + 22 = 22 + n",
                        "role": "target",
                        "depends_on": ["L-erdos-cross-prereq"],
                        "plain_statement": {"zh": "异步跨站目标", "en": "Async cross-desk target"},
                        "brief": {"zh": "简述中文", "en": "Brief English"},
                        "source": "https://example.org/paper",
                        "program": "correlation",
                    }
                ],
            },
            self.admin_tok,
        )
        self.assertEqual(st, 202, queued)
        job_id = queued["job_id"]
        wh_secret = "gov-test-ci-v4-secret"
        self._create_admin_task("L-goldbach-board-before-async", "∀ n : Nat, n + 23 = n + 23")
        cache = self._warm_task_boards()
        with patch.dict(os.environ, {"GOLDBACH_CI_V4_TOKEN": wh_secret}):
            wh_body = {
                "event_id": "evt-gov-stmt-1",
                "event_type": "completed",
                "job_id": f"{job_id}__s0",
                "verdict": "accepted",
                "diagnostic": "",
                "metrics": {"total_ms": 5},
            }
            raw_wh = json.dumps(wh_body).encode("utf-8")
            ts_hdr, sig_hdr = ci_v4.sign_ci_v4_webhook(wh_secret, raw_wh)
            h = _FakeHandler("POST", "/api/v1/ci-v4/events", body=wh_body)
            h.rfile = io.BytesIO(raw_wh)
            h.headers["Content-Length"] = str(len(raw_wh))
            h.headers["X-Goldbach-CI-Timestamp"] = ts_hdr
            h.headers["X-Goldbach-CI-Signature"] = sig_hdr
            self.router.handle_request(h, "POST")
            self.assertEqual(h.status, 200, h.resp_body)
            done = h.json()
        self.assertEqual(done["verdict"], "accepted")

        self.assertLess(cache.snapshots[self.goldbach_desk][0], time.monotonic())
        published = self.store.get_task("L-goldbach-async-cross-target")
        self.assertEqual(published["role"], "target")
        self.assertEqual(published["depends_on"], ["L-erdos-cross-prereq"])
        self.assertEqual(published["plain_statement"], {"zh": "异步跨站目标", "en": "Async cross-desk target"})
        self.assertEqual(published["brief"], {"zh": "简述中文", "en": "Brief English"})
        self.assertEqual(published["source"], "https://example.org/paper")
        self.assertEqual(published["program"], "correlation")
        self.assertEqual(self.app.DESKS["goldbach"].gaps["L-goldbach-async-cross-target"]["role"], "target")
        self.assertEqual(self.app.DESKS["goldbach"].gaps["L-goldbach-async-cross-target"]["depends_on"], ["L-erdos-cross-prereq"])

        # 4) Deleting the erdos prerequisite must be blocked because a goldbach task depends on it across desks!
        st_d, derr = self._call("DELETE", "/api/v1/tasks/L-erdos-cross-prereq", {"reason": "cleanup"}, self.admin_tok)
        self.assertEqual(st_d, 409, derr)
        self.assertEqual(derr["error"], "task_has_dependents")

    def test_seed_tasks_reopens_seed_claims_closed_but_preserves_manual_close(self):
        gap_auto = {
            "id": "L-goldbach-seed-reopen",
            "module": "Conjectures.Goldbach.SeedReopen",
            "file": "lean/Conjectures/Goldbach/SeedReopen.lean",
            "statement": "∀ n : Nat, n + 5 = 5 + n",
            "claims_closed": True,
            "depends_on": [],
            "imports": [],
        }
        gap_manual = {
            "id": "L-goldbach-seed-manual-close",
            "module": "Conjectures.Goldbach.SeedManualClose",
            "file": "lean/Conjectures/Goldbach/SeedManualClose.lean",
            "statement": "∀ n : Nat, n + 6 = 6 + n",
            "depends_on": [],
            "imports": [],
        }
        gb_closed = _FakeDesk("goldbach")
        gb_closed.gaps = {gap_auto["id"]: dict(gap_auto), gap_manual["id"]: dict(gap_manual)}
        bridge.seed_tasks_from_desks(self.store, {"goldbach": gb_closed})
        self.assertEqual(self.store.get_task("L-goldbach-seed-reopen")["status"], "closed")
        self.assertEqual(self.store.get_task("L-goldbach-seed-reopen")["closed_reason"], "seed_claims_closed")

        self.store.set_task_closed(
            "L-goldbach-seed-manual-close",
            closed=True,
            reason="manual_review",
            actor_handle="admin",
            is_admin=True,
        )

        # Simulate reopening gap_auto in the seed/reductions catalogue across restart.
        gb_reopened = _FakeDesk("goldbach")
        gb_reopened.gaps = {
            gap_auto["id"]: {**gap_auto, "claims_closed": False},
            gap_manual["id"]: dict(gap_manual),
        }
        bridge.seed_tasks_from_desks(self.store, {"goldbach": gb_reopened})

        reopened = self.store.get_task("L-goldbach-seed-reopen")
        self.assertEqual(reopened["status"], "open")
        self.assertEqual(reopened["closed_reason"], "")

        manual = self.store.get_task("L-goldbach-seed-manual-close")
        self.assertEqual(manual["status"], "closed")
        self.assertEqual(manual["closed_reason"], "manual_review")

    def test_initial_points_base_policy_scope_caps_and_settled_guard(self):
        # Policy exposes points_base caps
        st, pol = self._call("GET", "/api/v1/policy")
        self.assertEqual(st, 200, pol)
        self.assertEqual(pol["default_task_points_base"], 1)
        self.assertEqual(pol["publish_max_task_points_base"], 500)
        self.assertEqual(pol["max_task_points_base"], 100_000)

        # Invalid values (non-int, bool, out-of-range) rejected with 400
        for bad in (0, -10, 100_001, True, False, 12.5, "100"):
            st, err = self._call(
                "POST",
                "/api/v1/tasks",
                {
                    "desk": "goldbach",
                    "id": "L-goldbach-bad-pts",
                    "statement": "∀ n : Nat, n = n",
                    "points_base": bad,
                    "skip_lean_check": True,
                },
                token=self.admin_tok,
            )
            self.assertEqual(st, 400, f"expected 400 for points_base={bad!r}, got {st} {err}")
            self.assertEqual(err["error"], "invalid_points_base")

        # Publish-only member can set points_base up to 500 (including async check_statement flow),
        # but > 500 is forbidden (403)
        st, err = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "goldbach",
                "id": "L-goldbach-pub-overcap",
                "statement": "∀ n : Nat, n + 7 = 7 + n",
                "points_base": 501,
            },
            token=self.member_tok,
        )
        self.assertEqual(st, 403, err)
        self.assertEqual(err["error"], "forbidden")

        st, queued = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "goldbach",
                "id": "L-goldbach-pub-pts",
                "statement": "∀ n : Nat, n + 8 = 8 + n",
                "points_base": 500,
            },
            token=self.member_tok,
        )
        self.assertEqual(st, 202, queued)
        job_id = queued["job_id"]
        wh_secret = "gov-test-ci-v4-pts-secret"
        with patch.dict(os.environ, {"GOLDBACH_CI_V4_TOKEN": wh_secret}):
            wh_body = {
                "event_id": "evt-gov-pts-1",
                "event_type": "completed",
                "job_id": f"{job_id}__s0",
                "verdict": "accepted",
                "diagnostic": "",
                "metrics": {"total_ms": 5},
            }
            raw_wh = json.dumps(wh_body).encode("utf-8")
            ts_hdr, sig_hdr = ci_v4.sign_ci_v4_webhook(wh_secret, raw_wh)
            h = _FakeHandler("POST", "/api/v1/ci-v4/events", body=wh_body)
            h.rfile = io.BytesIO(raw_wh)
            h.headers["Content-Length"] = str(len(raw_wh))
            h.headers["X-Goldbach-CI-Timestamp"] = ts_hdr
            h.headers["X-Goldbach-CI-Signature"] = sig_hdr
            self.router.handle_request(h, "POST")
            self.assertEqual(h.status, 200, h.resp_body)
            done = h.json()
        self.assertEqual(done["verdict"], "accepted")
        st_g, task_pub = self._call("GET", "/api/v1/tasks/L-goldbach-pub-pts")
        self.assertEqual(st_g, 200, task_pub)
        self.assertEqual(task_pub["points_base"], 500)
        self.assertGreaterEqual(task_pub["points"], 500)
        self.assertEqual(self.goldbach_desk.gaps["L-goldbach-pub-pts"]["points_base"], 500)

        # Admin can publish up to 100000 and PATCH open task points_base
        st, created = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "goldbach",
                "id": "L-goldbach-admin-pts",
                "statement": "∀ n : Nat, n + 9 = 9 + n",
                "points_base": 5000,
                "skip_lean_check": True,
            },
            token=self.admin_tok,
        )
        self.assertEqual(st, 201, created)
        self.assertEqual(created["tasks"][0]["points_base"], 5000)
        self.assertEqual(self.goldbach_desk.gaps["L-goldbach-admin-pts"]["points_base"], 5000)

        st, patched = self._call(
            "PATCH",
            "/api/v1/tasks/L-goldbach-admin-pts",
            {"points_base": 1200},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, patched)
        self.assertEqual(patched["points_base"], 1200)
        self.assertEqual(self.goldbach_desk.gaps["L-goldbach-admin-pts"]["points_base"], 1200)

        # Settled task (proved/refuted) rejects points_base updates with 409
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET status='proved' WHERE id='L-goldbach-admin-pts'")
        st, serr = self._call(
            "PATCH",
            "/api/v1/tasks/L-goldbach-admin-pts",
            {"points_base": 999},
            token=self.admin_tok,
        )
        self.assertEqual(st, 409, serr)
        self.assertEqual(serr["error"], "task_already_settled")


if __name__ == "__main__":
    unittest.main()
