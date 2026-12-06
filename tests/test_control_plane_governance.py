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


if __name__ == "__main__":
    unittest.main()
