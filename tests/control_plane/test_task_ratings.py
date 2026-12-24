"""Comprehensive tests for task 5-star ratings, private feedback, board API, HTTP MCP, and migrations."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import io
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from tests import enable_deploy_imports

enable_deploy_imports()

from deploy.web.control_plane import _rating_board, router as cp_router, store as cp_store, task_ratings
from deploy.web.desk.protocol import contributor_pass
from ops.postgres_core import schema as pg_schema
from ops.sqlite_3db import schema as s3_schema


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

    def rating_identity(self, headers):
        cookie = headers.get("Cookie") or ""
        return self.sessions.get(cookie, ("login", None))


class TaskRatingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.store = cp_store.PlatformStore(self.state_dir)
        self.secret = b"test-secret-for-task-ratings-32b"
        self.admin_tok = self.store.issue_token("admin-op", ["admin", "publish", "submit"])["token"]
        self.submit_tok = self.store.issue_token("ai-runner", ["submit"])["token"]
        self.zhihu = _FakeZhihu(
            {
                "goldbach-zhihu=u1": (
                    "ready",
                    {
                        "zhihu_uid": "zh-1001",
                        "display_name": "知乎用户甲",
                        "github_id": 7001,
                        "handle": "alice-gh",
                    },
                ),
                "goldbach-zhihu=u2": (
                    "ready",
                    {
                        "zhihu_uid": "zh-1002",
                        "display_name": "纯知乎用户乙",
                        "github_id": None,
                        "handle": "",
                    },
                ),
                "goldbach-zhihu=u3": (
                    "ready",
                    {
                        "zhihu_uid": "zh-1003",
                        "display_name": "知乎用户丙",
                        "github_id": None,
                        "handle": "",
                    },
                ),
            }
        )
        self.invalidated: list[set[str]] = []
        self.app_view = SimpleNamespace(
            SECRET=self.secret,
            ZHIHU=self.zhihu,
            DESK=None,
            DESKS={"goldbach": object(), "erdos": object()},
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
                    ('L-goldbach-r1', 'goldbach', 'r-main', 'Conjectures.Goldbach.R1',
                     'lean/Conjectures/Goldbach/R1.lean', 'True', 'sha1',
                     'open', 'seed', 'public', 20, ?,
                     '{"plain_statement":{"zh":"哥德巴赫核心引理一","en":"Goldbach lemma 1"},"source":"https://arxiv.org/abs/2501.00001","role":"lemma"}',
                     'seed-import', ?, ?),
                    ('L-goldbach-r2', 'goldbach', 'r-main', 'Conjectures.Goldbach.R2',
                     'lean/Conjectures/Goldbach/R2.lean', 'True', 'sha2',
                     'proved', 'dynamic', 'public', 50, ?,
                     '{"plain_statement":{"zh":"哥德巴赫动态引理二","en":"Goldbach lemma 2"},"source":"Community Note #42","challenge_only":true,"role":"lemma"}',
                     'math-editor', ?, ?),
                    ('L-goldbach-hidden', 'goldbach', 'r-main', 'Conjectures.Goldbach.Hidden',
                     'lean/Conjectures/Goldbach/Hidden.lean', 'True', 'sha3',
                     'open', 'dynamic', 'reserve', 10, ?,
                     '{"plain_statement":{"zh":"隐藏储备题","en":"Hidden reserve"}}',
                     'math-editor', ?, ?)
                """,
                (
                    now - 300, now - 300, now - 300,
                    now - 200, now - 200, now - 200,
                    now - 100, now - 100, now - 100,
                ),
            )

    def tearDown(self):
        self.cp.close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, *, payload=None, headers=None) -> tuple[int, dict]:
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        h = _FakeHandler(method, path, body=raw, headers=headers or {})
        self.cp.handle_request(h, method)
        return h.status, h.json_body()

    def test_five_tier_label_classification_and_config(self):
        # 0 ratings -> 暂无评价
        c0 = task_ratings.classify_rating_label(0, None)
        self.assertEqual(c0["label_key"], "none")
        self.assertEqual(c0["label_zh"], "暂无评价")

        # >= 4.2 -> 好评如潮
        c_pos = task_ratings.classify_rating_label(3, 4.33, positive_count=3, negative_count=0)
        self.assertEqual(c_pos["label_key"], "overwhelmingly_positive")
        self.assertEqual(c_pos["label_zh"], "好评如潮")

        # <= 2.0 -> 差评如潮
        c_neg = task_ratings.classify_rating_label(2, 1.5, positive_count=0, negative_count=2)
        self.assertEqual(c_neg["label_key"], "overwhelmingly_negative")
        self.assertEqual(c_neg["label_zh"], "差评如潮")

        # 3.5 <= avg < 4.2 without polarization -> 评价颇多
        c_well = task_ratings.classify_rating_label(2, 3.5, positive_count=1, negative_count=0)
        self.assertEqual(c_well["label_key"], "well_reviewed")
        self.assertEqual(c_well["label_zh"], "评价颇多")

        # polarized (both >=4 and <=2) in middle band -> 褒贬不一
        c_pol = task_ratings.classify_rating_label(2, 3.5, positive_count=1, negative_count=1)
        self.assertEqual(c_pol["label_key"], "mixed")
        self.assertEqual(c_pol["label_zh"], "褒贬不一")

        # avg < 3.5 -> 褒贬不一
        c_mid_low = task_ratings.classify_rating_label(2, 3.0, positive_count=0, negative_count=0)
        self.assertEqual(c_mid_low["label_key"], "mixed")
        self.assertEqual(c_mid_low["label_zh"], "褒贬不一")

        # Invalid thresholds rejected
        with self.assertRaises(ValueError):
            task_ratings.validate_label_config({"positive_min_avg": 2.0, "negative_max_avg": 3.0})

    def test_web_human_login_csrf_and_100_char_limit(self):
        # Anonymous POST rejected with 401
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 5, "feedback": "未登录测试"},
            headers={"Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 401)
        self.assertEqual(body["error"], "auth_required")

        # Signed-in Zhihu without Origin / Sec-Fetch-Site rejected by CSRF guard
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 5},
            headers={"Cookie": "goldbach-zhihu=u2"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["error"], "forbidden_origin")

        # Pure Zhihu account (no GitHub link required) succeeds
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 4, "feedback": "  题意清晰，很好！\n适合新手  "},
            headers={
                "Cookie": "goldbach-zhihu=u2",
                "Origin": "https://www.goldbach.tech",
                "User-Agent": "TestBrowser/2.0",
            },
        )
        self.assertEqual(st, 201)
        self.assertEqual(body["action"], "created")
        self.assertEqual(body["rating"]["stars"], 4)
        self.assertEqual(body["rating"]["feedback"], "题意清晰，很好！ 适合新手")
        self.assertEqual(body["rating_summary"]["label_zh"], "评价颇多")
        self.assertEqual(body["rating_summary"]["human_count"], 1)
        self.assertEqual(body["rating_summary"]["ai_count"], 0)

        # Updating same account overwrites rather than duplicating
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 5, "feedback": "字" * 100},
            headers={
                "Cookie": "goldbach-zhihu=u2",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(body["action"], "updated")
        self.assertEqual(body["rating_summary"]["rating_count"], 1)
        self.assertEqual(body["rating_summary"]["avg_stars"], 5.0)
        self.assertEqual(body["rating_summary"]["label_zh"], "好评如潮")

        # 101 Unicode chars rejected
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 5, "feedback": "字" * 101},
            headers={"Cookie": "goldbach-zhihu=u2", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(st, 400)
        self.assertEqual(body["error"], "invalid_feedback")

        # Invalid stars (bool, 0, 6) rejected
        for bad in (True, 0, 6, 3.5, "5"):
            st, body = self._req(
                "POST",
                "/api/v1/tasks/L-goldbach-r1/rating",
                payload={"stars": bad},
                headers={"Cookie": "goldbach-zhihu=u2", "Sec-Fetch-Site": "same-origin"},
            )
            self.assertEqual(st, 400, f"expected 400 for stars={bad!r}")
            self.assertEqual(body["error"], "invalid_stars")

        # Hidden reserve task returns 404 for normal users
        st, _ = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-hidden/rating",
            payload={"stars": 5},
            headers={"Cookie": "goldbach-zhihu=u2", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(st, 404)

    def test_human_and_ai_dedup_privacy_mcp_and_admin_provenance(self):
        # 1. Human (Zhihu + GitHub linked) rates R1 with 5 stars + private feedback
        st, _ = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 5, "feedback": "人类私密反馈-A"},
            headers={"Cookie": "goldbach-zhihu=u1", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 201)

        # 2. Same contributor via HTTP MCP rates R1 with two distinct models -> separate AI entries
        contrib_pass = contributor_pass(self.secret, 7001, "alice-gh", int(time.time()) + 3600)
        mcp_headers = {
            "X-Goldbach-Auth": contrib_pass,
            "X-Goldbach-Client-Name": "claude-desktop",
            "X-Goldbach-Client-Version": "1.2.3",
        }

        # Verify tools/list exposes the three new rating tools
        st, list_res = self._req(
            "POST",
            "/api/v1/mcp",
            payload={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers=mcp_headers,
        )
        self.assertEqual(st, 200)
        tool_names = {t["name"] for t in list_res["result"]["tools"]}
        self.assertTrue(
            {"goldbach_rate_task", "goldbach_get_task_rating", "goldbach_list_task_ratings"} <= tool_names
        )

        # AI model 1 rates 1 star (creates polarized mix with human 5 star -> avg 3.0 -> 褒贬不一)
        st, call_res = self._req(
            "POST",
            "/api/v1/mcp",
            payload={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "goldbach_rate_task",
                    "arguments": {
                        "task_id": "L-goldbach-r1",
                        "stars": 1,
                        "feedback": "AI私密反馈-模型1",
                        "model": "claude-opus-4-6",
                        "harness": "claude-code",
                    },
                },
            },
            headers=mcp_headers,
        )
        self.assertEqual(st, 200)
        self.assertFalse(call_res["result"]["isError"])
        sc = call_res["result"]["structuredContent"]
        self.assertEqual(sc["rating_summary"]["rating_count"], 2)
        self.assertEqual(sc["rating_summary"]["human_count"], 1)
        self.assertEqual(sc["rating_summary"]["ai_count"], 1)
        self.assertEqual(sc["rating_summary"]["avg_stars"], 3.0)
        self.assertEqual(sc["rating_summary"]["label_zh"], "褒贬不一")

        # AI model 2 from the same account creates a 3rd rating (different model_key)
        st, call_res2 = self._req(
            "POST",
            "/api/v1/mcp",
            payload={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "goldbach_rate_task",
                    "arguments": {
                        "task_id": "L-goldbach-r1",
                        "stars": 5,
                        "feedback": "AI私密反馈-模型2",
                        "model": "gemini-2.5-pro",
                        "harness": "antigravity",
                    },
                },
            },
            headers=mcp_headers,
        )
        self.assertEqual(st, 200)
        self.assertFalse(call_res2["result"]["isError"])
        sc2 = call_res2["result"]["structuredContent"]
        self.assertEqual(sc2["rating_summary"]["rating_count"], 3)
        self.assertEqual(sc2["rating_summary"]["ai_count"], 2)

        # Public board as anonymous MUST NOT contain any private feedback!
        st, board = self._req("GET", "/api/v1/task-ratings/board")
        self.assertEqual(st, 200)
        self.assertFalse(board["viewer"]["authenticated"])
        raw_board_json = json.dumps(board, ensure_ascii=False)
        self.assertNotIn("人类私密反馈-A", raw_board_json)
        self.assertNotIn("AI私密反馈-模型1", raw_board_json)
        self.assertNotIn("AI私密反馈-模型2", raw_board_json)
        self.assertEqual(board["total"], 2)  # hidden reserve excluded
        self.assertEqual([it["task_id"] for it in board["items"]], ["L-goldbach-r1", "L-goldbach-r2"])
        self.assertEqual(board["items"][1]["rating_summary"]["label_zh"], "暂无评价")

        # Signed-in user u3 reading R1 sees summary but NOT u1's or AI's feedback
        st, detail_u3 = self._req(
            "GET",
            "/api/v1/tasks/L-goldbach-r1/rating?optional=1",
            headers={"Cookie": "goldbach-zhihu=u3"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(detail_u3["authenticated"])
        self.assertIsNone(detail_u3["my_rating"])
        raw_u3 = json.dumps(detail_u3, ensure_ascii=False)
        self.assertNotIn("人类私密反馈-A", raw_u3)
        self.assertNotIn("AI私密反馈", raw_u3)

        # Signed-in user u1 reading R1 sees ONLY their own human feedback
        st, detail_u1 = self._req(
            "GET",
            "/api/v1/tasks/L-goldbach-r1/rating?optional=1",
            headers={"Cookie": "goldbach-zhihu=u1"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(detail_u1["my_rating"]["feedback"], "人类私密反馈-A")
        self.assertNotIn("AI私密反馈", json.dumps(detail_u1, ensure_ascii=False))

        # Admin endpoint requires admin scope (submit token gets 403)
        st, _ = self._req(
            "GET",
            "/api/v1/admin/task-ratings",
            headers={"Authorization": f"Bearer {self.submit_tok}"},
        )
        self.assertEqual(st, 403)

        # Admin sees all 3 ratings with full user, channel/model, task origin/source, and private feedback
        st, admin_res = self._req(
            "GET",
            "/api/v1/admin/task-ratings",
            headers={"X-Goldbach-Token": self.admin_tok},
        )
        self.assertEqual(st, 200)
        self.assertEqual(admin_res["total"], 3)
        self.assertEqual(admin_res["stats"]["human_active"], 1)
        self.assertEqual(admin_res["stats"]["ai_active"], 2)
        by_fb = {e["feedback"]: e for e in admin_res["entries"]}
        human_e = by_fb["人类私密反馈-A"]
        self.assertEqual(human_e["zhihu_uid"], "zh-1001")
        self.assertEqual(human_e["github_uid"], 7001)
        self.assertEqual(human_e["author_handle"], "alice-gh")
        self.assertEqual(human_e["source_channel"], "web")
        self.assertEqual(human_e["task_origin"], "seed")
        self.assertEqual(human_e["task_source"], "https://arxiv.org/abs/2501.00001")
        self.assertEqual(human_e["task_author_handle"], "seed-import")

        ai_e = by_fb["AI私密反馈-模型1"]
        self.assertEqual(ai_e["rater_type"], "ai")
        self.assertEqual(ai_e["source_channel"], "http_mcp")
        self.assertEqual(ai_e["model"], "claude-opus-4-6")
        self.assertEqual(ai_e["harness"], "claude-code")
        self.assertEqual(ai_e["client_name"], "claude-desktop")
        self.assertEqual(ai_e["client_version"], "1.2.3")
        self.assertEqual(ai_e["github_uid"], 7001)

        # Admin updates label settings & soft-deletes one rating
        st, saved_cfg = self._req(
            "POST",
            "/api/v1/admin/task-ratings/settings",
            payload={
                "positive_min_avg": 4.5,
                "negative_max_avg": 2.0,
                "mixed_below_avg": 3.5,
                "mixed_on_polarized": True,
                "positive_star_floor": 4,
                "negative_star_ceil": 2,
                "note": "调高好评门槛",
            },
            headers={"X-Goldbach-Token": self.admin_tok},
        )
        self.assertEqual(st, 200)
        self.assertEqual(saved_cfg["positive_min_avg"], 4.5)
        self.assertEqual(saved_cfg["updated_by"], "admin-op")

        st, del_res = self._req(
            "DELETE",
            f"/api/v1/admin/task-ratings/{ai_e['id']}",
            payload={"reason": "测试软删除"},
            headers={"X-Goldbach-Token": self.admin_tok},
        )
        self.assertEqual(st, 200)
        self.assertTrue(del_res["deleted"])
        # Remaining 2 ratings are both 5 stars -> avg 5.0 >= 4.5 -> 好评如潮
        self.assertEqual(del_res["rating_summary"]["rating_count"], 2)
        self.assertEqual(del_res["rating_summary"]["avg_stars"], 5.0)
        self.assertEqual(del_res["rating_summary"]["label_zh"], "好评如潮")

    def test_board_reuses_desk_graph_and_only_hydrates_the_page(self):
        board = self.store.list_task_rating_board
        with patch.object(_rating_board, "_build_desk", wraps=_rating_board._build_desk) as build:
            first = board(desk="goldbach", limit=1)
            self.assertEqual(build.call_count, 1)
            first["items"][0]["battle_rating"]["dims"]["I"] = -1
            parse = task_ratings._parse_task_metadata
            with patch.object(task_ratings, "_parse_task_metadata", wraps=parse) as parsed:
                self.assertEqual(board(desk="goldbach", q="no hits")["total"], 0)
                parsed.assert_not_called()
                second = board(desk="goldbach", q="COMMUNITY NOTE", limit=1)
                self.assertEqual(parsed.call_count, 1)
            self.assertEqual(second["items"][0]["order_index"], 2)
            self.assertEqual(second["items"][0]["task_id"], "L-goldbach-r2")
            zh = board(desk="goldbach", q="核心引理一")
            self.assertGreater(zh["items"][0]["battle_rating"]["dims"]["I"], 0)
            self.assertEqual(build.call_count, 1)
        self.assertEqual(board(desk="nonexistent")["total"], 0)
        self.assertEqual(board(q="Hidden reserve")["total"], 0)

    def test_board_caches_no_feedback_and_rechecks_external_writes_and_rollback(self):
        board = self.store.list_task_rating_board
        for user, score in (("one", 5), ("two", 2)):
            task_ratings.upsert_rating(
                self.store, task_id="L-goldbach-r1", stars=score, feedback="private-" + user,
                rater_type="human", identity_key=user, author_handle=user,
            )
        for user in ("one", "two"):
            item = board(caller_identity_key=user, limit=1)["items"][0]
            self.assertEqual(item["my_rating"]["feedback"], "private-" + user)
            self.assertEqual(item["rating_summary"]["avg_stars"], 3.5)
        self.assertNotIn("private-", repr(self.store._rating_board._desks))
        self.assertIsNone(board(limit=1)["items"][0]["my_rating"])
        self.assertEqual(board(limit=1, offset=1, caller_identity_key="one")["items"][0]["task_id"],
                         "L-goldbach-r2")
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.store._tx():
                self.store._conn.execute("UPDATE tasks SET visibility='reserve' WHERE id='L-goldbach-r1'")
                self.assertEqual(board()["total"], 1)
                raise RuntimeError("rollback")
        self.assertEqual(board()["total"], 2)
        with closing(sqlite3.connect(self.store.db_path)) as other, other:
            other.execute("UPDATE tasks SET visibility='reserve' WHERE id='L-goldbach-r1'")
        self.assertEqual(board()["total"], 1)
        self.assertEqual(board(q="核心引理一")["total"], 0)
        with self.store._tx():
            self.store._conn.execute("UPDATE desks SET visibility='reserve' WHERE slug='goldbach'")
        self.assertEqual(board()["total"], 0)
        self.assertNotIn("goldbach", self.store._rating_board._desks)

    def test_board_concurrent_misses_share_work_and_failures_release_admission(self):
        gate = Barrier(4)
        board = self.store.list_task_rating_board

        def search(i):
            gate.wait(timeout=5)
            return board(desk="goldbach", q=f"lemma {i}")["total"]

        with patch.object(_rating_board, "_build_desk", wraps=_rating_board._build_desk) as build:
            with ThreadPoolExecutor(4) as pool:
                self.assertEqual(list(pool.map(search, range(4))), [0, 1, 1, 0])
            self.assertEqual(build.call_count, 1)
        with patch.object(_rating_board, "_build_desk", side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                board(desk="erdos")
        self.assertEqual(board()["total"], 2)

        with ExitStack() as stack:
            for _ in range(_rating_board._MAX_IN_FLIGHT):
                stack.enter_context(self.store._rating_board._slots)
            h = _FakeHandler("GET", "/api/v1/task-ratings/board")
            with patch.object(h, "reply", wraps=h.reply) as reply:
                self.cp.handle_request(h, "GET")
                self.assertEqual(h.status, 429)
                self.assertEqual(h.json_body()["error"], "rating_board_busy")
                self.assertEqual(reply.call_args.kwargs["retry_after"], 2)
        self.assertEqual(board()["total"], 2)

    def test_rating_board_dynamic_points_exact_avg_and_desk_move_sync(self):
        # Set L-goldbach-r1 opened_at far enough in the past that dynamic points exceed points_base
        old_open = int(time.time()) - 36000  # +200 accrued points
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE tasks SET opened_at = ?, points_base = 1 WHERE id = 'L-goldbach-r1'",
                (old_open,),
            )

        # Create ratings whose per-task average rounds (5, 5, 4 -> 14/3 = 4.67) to verify exact overall average
        for idx, stars in enumerate((5, 5, 4), start=1):
            task_ratings.upsert_rating(
                self.store,
                task_id="L-goldbach-r1",
                stars=stars,
                rater_type="ai",
                identity_key=f"actor:{idx}",
                author_handle=f"bot{idx}",
                model=f"model-{idx}",
                source_channel="cli",
            )
        task_ratings.upsert_rating(
            self.store,
            task_id="L-goldbach-r2",
            stars=4,
            rater_type="ai",
            identity_key="actor:1",
            author_handle="bot1",
            model="model-1",
            source_channel="cli",
        )

        st, board = self._req("GET", "/api/v1/task-ratings/board?desk=goldbach")
        self.assertEqual(st, 200)
        by_id = {item["task_id"]: item for item in board["items"]}
        self.assertGreaterEqual(by_id["L-goldbach-r1"]["points"], 200)
        # Exact total = (5+5+4+4) / 4 = 18 / 4 = 4.50 (rounded-avg sum would give 18.01 / 4 = 4.5025)
        self.assertEqual(board["stats"]["overall_avg_stars"], 4.5)

        # Moving L-goldbach-r1 to desk 'erdos' must also update task_ratings.desk
        self.store.move_task("L-goldbach-r1", target_desk="erdos", actor_handle="admin-op")
        st_erdos, board_erdos = self._req("GET", "/api/v1/task-ratings/board?desk=erdos")
        self.assertEqual(st_erdos, 200)
        erdos_by_id = {item["task_id"]: item for item in board_erdos["items"]}
        self.assertIn("L-goldbach-r1", erdos_by_id)
        self.assertEqual(erdos_by_id["L-goldbach-r1"]["rating_summary"]["rating_count"], 3)

    def test_sqlite_3db_and_pg_schema_layout(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        s3_schema.create_empty(
            db,
            "platform",
            include_desk_profiles=True,
            include_hard_flags=True,
            include_agent_exchange=True,
            include_task_ratings=True,
        )
        s3_schema.validate(db, "platform")
        self.assertTrue(s3_schema.validate_task_ratings(db))
        objs, tables = pg_schema.task_ratings_layout()
        self.assertEqual([t.name for t in tables], ["task_ratings"])
        self.assertEqual(
            set(objs["index"].keys()),
            {
                "idx_task_ratings_task_active",
                "idx_task_ratings_desk_updated",
                "idx_task_ratings_identity",
                "idx_task_ratings_rater_channel",
            },
        )
        ddl = pg_schema.table_ddl(tables[0])
        self.assertIn("CREATE TABLE task_ratings", ddl)
        self.assertIn("UNIQUE(task_id, rater_type, identity_key, model_key)", ddl)

    def test_rating_quick_tags_validation_aggregation_and_lifecycle(self):
        from deploy.web.control_plane.errors import StoreError
        from deploy.web import core_postgres

        self.assertEqual(
            task_ratings.TASK_RATING_TAGS,
            (
                "missing_premise",
                "missing_deps",
                "dead_end_route",
                "heavy_compute",
                "clear_statement",
                "good_entry",
            ),
        )
        self.assertEqual(task_ratings.TASK_RATING_MAX_TAGS, 3)

        # Normalization + dedup preserving order
        self.assertEqual(
            task_ratings.validate_rating_tags(
                ["  Good_Entry ", "clear_statement", "good_entry", "CLEAR_STATEMENT", "heavy_compute"]
            ),
            ["good_entry", "clear_statement", "heavy_compute"],
        )
        self.assertEqual(task_ratings.validate_rating_tags(None), [])
        self.assertEqual(task_ratings.validate_rating_tags([]), [])

        # Reject invalid types, unknown tags, and > 3 unique tags with 400
        for bad in (
            "good_entry",
            {"good_entry": True},
            [123],
            ["not_a_real_tag"],
            ["missing_premise", "missing_deps", "dead_end_route", "heavy_compute"],
        ):
            with self.assertRaises(StoreError) as ctx:
                task_ratings.validate_rating_tags(bad)
            self.assertEqual(ctx.exception.status, 400, f"expected 400 for tags={bad!r}")

        # HTTP validation returns 400
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 4, "tags": ["unknown_tag"]},
            headers={"Cookie": "goldbach-zhihu=u1", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 400)
        self.assertEqual(body["error"], "invalid_tags")

        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={
                "stars": 4,
                "tags": ["missing_premise", "missing_deps", "dead_end_route", "heavy_compute"],
            },
            headers={"Cookie": "goldbach-zhihu=u1", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 400)
        self.assertEqual(body["error"], "invalid_tags")

        # Valid tags stored, deduped preserving order, returned in rating & rating_summary.tag_counts
        st, body = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={
                "stars": 5,
                "tags": [" Good_Entry", "CLEAR_STATEMENT", "good_entry"],
            },
            headers={"Cookie": "goldbach-zhihu=u1", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(body["rating"]["tags"], ["good_entry", "clear_statement"])
        self.assertEqual(
            body["rating_summary"]["tag_counts"],
            {"clear_statement": 1, "good_entry": 1},
        )

        # Second user adds overlapping tag
        st, body2 = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 3, "tags": ["heavy_compute", "good_entry"]},
            headers={"Cookie": "goldbach-zhihu=u2", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(body2["rating"]["tags"], ["heavy_compute", "good_entry"])
        self.assertEqual(
            body2["rating_summary"]["tag_counts"],
            {"heavy_compute": 1, "clear_statement": 1, "good_entry": 2},
        )

        # GET detail returns tags on my_rating and tag_counts on rating_summary
        st, detail = self._req(
            "GET",
            "/api/v1/tasks/L-goldbach-r1/rating?optional=1",
            headers={"Cookie": "goldbach-zhihu=u1"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(detail["my_rating"]["tags"], ["good_entry", "clear_statement"])
        self.assertEqual(
            detail["rating_summary"]["tag_counts"],
            {"heavy_compute": 1, "clear_statement": 1, "good_entry": 2},
        )

        # Board summary includes tag_counts (and empty {} for unrated task)
        st, board = self._req("GET", "/api/v1/task-ratings/board?desk=goldbach")
        self.assertEqual(st, 200)
        by_id = {item["task_id"]: item for item in board["items"]}
        self.assertEqual(
            by_id["L-goldbach-r1"]["rating_summary"]["tag_counts"],
            {"heavy_compute": 1, "clear_statement": 1, "good_entry": 2},
        )
        self.assertEqual(by_id["L-goldbach-r2"]["rating_summary"]["tag_counts"], {})

        # Admin listing includes tags on each entry
        st, admin_res = self._req(
            "GET",
            "/api/v1/admin/task-ratings?task_id=L-goldbach-r1",
            headers={"X-Goldbach-Token": self.admin_tok},
        )
        self.assertEqual(st, 200)
        by_handle = {e["zhihu_uid"]: e for e in admin_res["entries"]}
        self.assertEqual(by_handle["zh-1001"]["tags"], ["good_entry", "clear_statement"])
        self.assertEqual(by_handle["zh-1002"]["tags"], ["heavy_compute", "good_entry"])

        # Re-rating updates tags cleanly and recomputes tag_counts
        st, upd = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-r1/rating",
            payload={"stars": 2, "tags": ["missing_premise"]},
            headers={"Cookie": "goldbach-zhihu=u1", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(upd["action"], "updated")
        self.assertEqual(upd["rating"]["tags"], ["missing_premise"])
        self.assertEqual(
            upd["rating_summary"]["tag_counts"],
            {"missing_premise": 1, "heavy_compute": 1, "good_entry": 1},
        )

        # Soft-deleting a rating excludes its tags from tag_counts
        u2_id = by_handle["zh-1002"]["id"]
        st, del_res = self._req(
            "DELETE",
            f"/api/v1/admin/task-ratings/{u2_id}",
            payload={"reason": "test exclude deleted tags"},
            headers={"X-Goldbach-Token": self.admin_tok},
        )
        self.assertEqual(st, 200)
        self.assertEqual(del_res["rating_summary"]["tag_counts"], {"missing_premise": 1})

        # Confirm tag query translates cleanly for PostgreSQL 17
        pg_sql = core_postgres.translate(
            "SELECT task_id, tags_json FROM task_ratings "
            "WHERE deleted_at IS NULL AND desk = ? AND tags_json != '[]' AND tags_json != ''",
            "core_0123456789abcdef0123456789abcdef",
        )
        self.assertIn("tags_json != '[]'", pg_sql)
        self.assertIn("desk = %s", pg_sql)

    def test_rating_tags_legacy_read_and_idempotent_migration(self):
        from deploy.web.control_plane.persistence.schema import ensure_task_rating_tags_column

        legacy_dir = Path(self.tmp.name) / "legacy"
        legacy_dir.mkdir()
        now = int(time.time())
        base_store = cp_store.PlatformStore(legacy_dir)
        legacy_db = base_store.db_path
        with base_store._tx():
            base_store._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    status, origin, visibility, points_base, opened_at,
                    metadata_json, author_handle, created_at, updated_at
                )
                VALUES (
                    'L-goldbach-old', 'goldbach', 'r-main', 'Conjectures.Goldbach.Old',
                    'lean/Conjectures/Goldbach/Old.lean', 'True', 'sha-old',
                    'open', 'seed', 'public', 10, ?, '{}', 'seed-import', ?, ?
                )
                """,
                (now, now, now),
            )
            # Replace task_ratings with a pre-tag table lacking tags_json
            base_store._conn.execute("DROP TABLE task_ratings")
            base_store._conn.execute(
                """CREATE TABLE task_ratings (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    desk TEXT NOT NULL,
                    rater_type TEXT NOT NULL,
                    identity_key TEXT NOT NULL,
                    model_key TEXT NOT NULL DEFAULT '',
                    stars INTEGER NOT NULL,
                    feedback TEXT NOT NULL DEFAULT '',
                    actor_id INTEGER,
                    zhihu_uid TEXT NOT NULL DEFAULT '',
                    github_uid INTEGER,
                    author_handle TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    auth_method TEXT NOT NULL DEFAULT '',
                    source_channel TEXT NOT NULL DEFAULT 'web',
                    model TEXT NOT NULL DEFAULT '',
                    harness TEXT NOT NULL DEFAULT '',
                    client_name TEXT NOT NULL DEFAULT '',
                    client_version TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    deleted_at INTEGER,
                    deleted_by TEXT NOT NULL DEFAULT '',
                    delete_reason TEXT NOT NULL DEFAULT '',
                    UNIQUE(task_id, rater_type, identity_key, model_key)
                )"""
            )
            base_store._conn.execute(
                """INSERT INTO task_ratings(
                    id, task_id, desk, rater_type, identity_key, stars, created_at, updated_at
                ) VALUES ('rt-old', 'L-goldbach-old', 'goldbach', 'human', 'u-old', 5, ?, ?)""",
                (now, now),
            )
        base_store.close()

        # Graceful read BEFORE migration: returns tag_counts: {} and tags: []
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.row_factory = sqlite3.Row
            summaries = task_ratings.summaries_on_conn(conn, task_ids=["L-goldbach-old"])
            self.assertEqual(summaries["L-goldbach-old"]["tag_counts"], {})
            row = conn.execute("SELECT * FROM task_ratings WHERE id = 'rt-old'").fetchone()
            self.assertEqual(task_ratings._format_self_rating(row)["tags"], [])

        # Reopening PlatformStore automatically runs ensure_task_rating_tags_column
        migrated_store = cp_store.PlatformStore(legacy_dir)
        try:
            with migrated_store._read_core(short=True) as db:
                cols = {r[1] for r in db.execute("PRAGMA table_info(task_ratings)").fetchall()}
                self.assertIn("tags_json", cols)
                row_after = db.execute("SELECT * FROM task_ratings WHERE id = 'rt-old'").fetchone()
                self.assertEqual(row_after["tags_json"], "[]")
                self.assertEqual(task_ratings._format_self_rating(row_after)["tags"], [])
                # Second call is an idempotent no-op
                self.assertFalse(ensure_task_rating_tags_column(db))

            res = task_ratings.upsert_rating(
                migrated_store,
                task_id="L-goldbach-old",
                stars=4,
                tags=["good_entry"],
                rater_type="human",
                identity_key="u-old",
            )
            self.assertEqual(res["rating"]["tags"], ["good_entry"])
            self.assertEqual(res["rating_summary"]["tag_counts"], {"good_entry": 1})
        finally:
            migrated_store.close()

        # Also test direct helper migration on a fresh pre-tag table (True then False)
        with closing(sqlite3.connect(":memory:")) as mem:
            mem.execute("CREATE TABLE task_ratings (id TEXT PRIMARY KEY, stars INTEGER NOT NULL)")
            self.assertTrue(ensure_task_rating_tags_column(mem))
            self.assertFalse(ensure_task_rating_tags_column(mem))
            cols = {r[1] for r in mem.execute("PRAGMA table_info(task_ratings)").fetchall()}
            self.assertIn("tags_json", cols)


if __name__ == "__main__":
    unittest.main()
