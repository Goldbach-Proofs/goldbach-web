"""Tests for /api/v1/tasks payload trimming, gzip, conditional ETag, and rate-limit tier."""

from __future__ import annotations

import gzip
import io
import json
import tempfile
import unittest
from types import SimpleNamespace

from deploy.web import rate_limit
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore


class _CapturingHandler:
    def __init__(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ):
        self.command = method
        self.path = path
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        self.headers = dict(headers or {})
        if body is not None:
            self.headers.setdefault("Content-Type", "application/json")
            self.headers.setdefault("Content-Length", str(len(raw)))
        self.status = 0
        self.body = b""
        self.reply_kwargs: dict[str, object] = {}

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.status = status
        self.body = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.reply_kwargs = {"content_type": content_type, **kwargs}


class V1TasksBandwidthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(self.tmp.name)
        self.admin_tok = self.store.issue_token("admin-u", ["admin", "publish", "submit"], label="adm")["token"]
        self.router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            app_view=None,
            start_ci_v4_dispatcher=False,
        )
        self.big_brief = {"zh": "中" * 30_000, "en": "E" * 30_000}
        self.stmts = [
            f"∀ n : Nat, {i} + " + " + ".join(["n"] * 200) + f" ≥ {i}"
            for i in range(30)
        ]
        self.store.upsert_desk("goldbach", "哥德巴赫", "Goldbach", visibility="public")
        for i in range(30):
            self._create_task(
                f"L-goldbach-bw-{i:02d}",
                self.stmts[i],
                self.big_brief,
                visibility="public",
            )
        self._create_task(
            "L-goldbach-bw-reserve",
            "∀ n : Nat, n = n",
            {"zh": "内部说明", "en": "Internal brief"},
            visibility="reserve",
        )

    def tearDown(self):
        self.router.close()
        self.tmp.cleanup()

    def _create_task(self, tid: str, stmt: str, brief: dict[str, str], *, visibility: str) -> None:
        h = _CapturingHandler(
            "POST",
            "/api/v1/tasks",
            headers={"Authorization": f"Bearer {self.admin_tok}"},
            body={
                "desk": "goldbach",
                "skip_lean_check": True,
                "id": tid,
                "statement": stmt,
                "plain_statement": {"zh": f"测试命题 {tid}", "en": f"Test {tid}"},
                "brief": brief,
                "visibility": visibility,
            },
        )
        self.router.handle_request(h, "POST")
        self.assertEqual(h.status, 201, h.body.decode("utf-8", "replace"))

    def _get(self, path: str, *, headers: dict[str, str] | None = None) -> _CapturingHandler:
        h = _CapturingHandler("GET", path, headers=headers)
        self.router.handle_request(h, "GET")
        return h

    def test_default_view_omits_brief_keeps_statement_and_caps_limit_at_100(self):
        h = self._get("/api/v1/tasks?desk=goldbach&limit=200")
        self.assertEqual(h.status, 200)
        data = json.loads(h.body.decode("utf-8"))
        self.assertEqual(data["limit"], 100)
        self.assertEqual(data["total"], 30)
        self.assertEqual(len(data["tasks"]), 30)
        first = data["tasks"][0]
        self.assertEqual(first["brief"], {})
        self.assertTrue(first["brief_omitted"])
        self.assertEqual(first["statement"], self.stmts[0])
        # 30 tasks * 60 KB brief (~1.8 MB) must not be in default response
        self.assertLess(len(h.body), 120_000)

    def test_compact_view_omits_statement_and_includes_preview(self):
        h = self._get("/api/v1/tasks?desk=goldbach&view=compact&limit=10")
        self.assertEqual(h.status, 200)
        data = json.loads(h.body.decode("utf-8"))
        first = data["tasks"][0]
        self.assertNotIn("statement", first)
        self.assertEqual(first["statement_chars"], len(self.stmts[0]))
        self.assertEqual(first["statement_preview"], self.stmts[0][:240])
        self.assertEqual(first["brief"], {})
        self.assertTrue(first["brief_omitted"])

    def test_full_view_and_include_brief_restore_brief_and_cap_limit_at_25(self):
        for query in ("view=full", "include_brief=1"):
            h = self._get(f"/api/v1/tasks?desk=goldbach&{query}&limit=100")
            self.assertEqual(h.status, 200)
            data = json.loads(h.body.decode("utf-8"))
            self.assertEqual(data["limit"], 25)
            self.assertEqual(len(data["tasks"]), 25)
            first = data["tasks"][0]
            self.assertEqual(first["brief"], self.big_brief)
            self.assertNotIn("brief_omitted", first)

    def test_invalid_view_returns_400(self):
        h = self._get("/api/v1/tasks?view=bogus")
        self.assertEqual(h.status, 400)
        self.assertEqual(json.loads(h.body.decode("utf-8"))["error"], "invalid_view")

    def test_single_task_detail_still_returns_full_brief_and_statement(self):
        h = self._get("/api/v1/tasks/L-goldbach-bw-00")
        self.assertEqual(h.status, 200)
        detail = json.loads(h.body.decode("utf-8"))
        self.assertEqual(detail["brief"], self.big_brief)
        self.assertEqual(detail["statement"], self.stmts[0])

    def test_gzip_and_etag_304_on_public_requests(self):
        raw_h = self._get("/api/v1/tasks?desk=goldbach&limit=30")
        gz_h = self._get("/api/v1/tasks?desk=goldbach&limit=30", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(gz_h.status, 200)
        self.assertEqual(gz_h.reply_kwargs.get("encoding"), "gzip")
        self.assertTrue(gz_h.reply_kwargs.get("vary"))
        self.assertEqual(gz_h.reply_kwargs.get("cache"), "public, max-age=10")
        self.assertLess(len(gz_h.body), len(raw_h.body) // 4)
        self.assertEqual(gzip.decompress(gz_h.body), raw_h.body)

        etag = gz_h.reply_kwargs.get("etag")
        self.assertTrue(etag)
        not_mod = self._get(
            "/api/v1/tasks?desk=goldbach&limit=30",
            headers={"Accept-Encoding": "gzip", "If-None-Match": str(etag)},
        )
        self.assertEqual(not_mod.status, 304)
        self.assertEqual(not_mod.body, b"")

        # gzip;q=0 must stay uncompressed
        no_gz = self._get("/api/v1/tasks?desk=goldbach&limit=5", headers={"Accept-Encoding": "gzip;q=0"})
        self.assertIsNone(no_gz.reply_kwargs.get("encoding"))

    def test_three_db_public_cache_uses_no_cache_with_etag(self):
        self.store.three_db_lifecycle = SimpleNamespace()
        h = self._get("/api/v1/tasks?desk=goldbach&limit=5", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.reply_kwargs.get("cache"), "public, no-cache")
        self.assertTrue(h.reply_kwargs.get("etag"))

    def test_authenticated_requests_never_use_public_cache(self):
        h = self._get(
            "/api/v1/tasks?desk=goldbach&visibility=reserve",
            headers={"Authorization": f"Bearer {self.admin_tok}", "Accept-Encoding": "gzip"},
        )
        self.assertEqual(h.status, 200)
        self.assertEqual(h.reply_kwargs.get("encoding"), "gzip")
        self.assertIsNone(h.reply_kwargs.get("cache"))
        self.assertIsNone(h.reply_kwargs.get("etag"))
        data = json.loads(gzip.decompress(h.body).decode("utf-8"))
        self.assertEqual([t["id"] for t in data["tasks"]], ["L-goldbach-bw-reserve"])

    def test_rate_limit_classification_for_v1_tasks(self):
        self.assertEqual(rate_limit.classify_http_policy("GET", "/api/v1/tasks?limit=100"), "search_graph")
        self.assertEqual(rate_limit.classify_http_policy("HEAD", "/api/v1/tasks"), "search_graph")
        self.assertEqual(rate_limit.classify_http_policy("POST", "/api/v1/tasks"), "control_plane_write")


if __name__ == "__main__":
    unittest.main()
