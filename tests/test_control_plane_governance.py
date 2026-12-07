"""Unit tests for two-tier control-plane governance:
- Existing shared `publish` tokens act as member publisher tokens (publish, edit copy, delete unresolved dynamic tasks;
  propose routes as `pending`; cannot move tasks, cannot alter desks, cannot manage reserve pool).
- Dedicated `admin` super-admin tokens can move tasks across desks/routes, approve/reject/delete routes,
  manage desks (public/reserve/deleted), and toggle tasks/desks in the hidden reserve pool.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.board import desk_routes
from deploy.web.control_plane import bridge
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
        )

    def tearDown(self):
        self.store.close()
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

        # Admin-created reserve task: hidden from public frontend and anonymous API
        self._create_admin_task("L-goldbach-res-a", "∀ x : Nat, 0 + x = x", visibility="reserve")
        self.assertNotIn("L-goldbach-res-a", self.goldbach_desk.gaps)
        st, pub_tasks = self._call("GET", "/api/v1/tasks?desk=goldbach")
        self.assertEqual(st, 200)
        self.assertEqual([t["id"] for t in pub_tasks["tasks"]], [])
        st, _ = self._call("GET", "/api/v1/tasks?visibility=reserve")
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
        router2 = ControlPlane(self.store, public_origin="https://www.goldbach.tech", cli_path=Path(self.tmp.name) / "gb.py", app_view=app2)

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


if __name__ == "__main__":
    unittest.main()
