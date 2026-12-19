"""Unit tests for legacy /api/tasks retirement, /api/v1/tasks auth/426/ETag lockdown,
and ops/sync_verified_imports_cdn.py.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy"))

from ops import sync_verified_imports_cdn as vi_sync
from web.control_plane.router import ControlPlane, MAX_FULL_TASK_LIST_LIMIT
from web.control_plane.store import PlatformStore
from web.desk.protocol import contributor_pass


class _FakeHandler:
    def __init__(self, path: str, headers: dict[str, str] | None = None):
        self.path = path
        self.headers = headers or {}
        self.status: int | None = None
        self.body: bytes = b""
        self.kwargs: dict = {}

    def reply(self, status: int, body: bytes, content_type: str = "application/json", **kwargs) -> None:
        self.status = status
        self.body = body
        self.kwargs = {"content_type": content_type, **kwargs}


class V1TasksLockdownTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = PlatformStore(self.tmp.name)
        self.addCleanup(self.store.close)
        self.admin_tok = self.store.issue_token("admin-u", ["admin", "publish", "submit"])["token"]
        self.pub_tok = self.store.issue_token("pub-u", ["publish"])["token"]
        self.sub_tok = self.store.issue_token("sub-u", ["submit"])["token"]
        self.router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
        )
        self.addCleanup(self.router.close)
        self.store.create_tasks(
            desk="goldbach",
            items=[{"id": "L-goldbach-lockdown-1", "statement": "∀ n : Nat, n = n", "visibility": "public"}],
            actor={"actor_id": 1, "handle": "admin-u", "scopes": ["admin", "publish"]},
            skip_lean_check=True,
        )

    def _call(self, path: str, *, token: str = "", extra_headers: dict[str, str] | None = None) -> _FakeHandler:
        hdrs = dict(extra_headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        h = _FakeHandler(path, hdrs)
        self.router.handle_request(h, "GET")
        return h

    def test_v1_tasks_requires_valid_token_and_rejects_anonymous_or_fake(self) -> None:
        h_anon = self._call("/api/v1/tasks?limit=10")
        self.assertEqual(h_anon.status, 401)
        h_fake = self._call("/api/v1/tasks?limit=10", token="gb_invalid_fake_token")
        self.assertEqual(h_fake.status, 401)

        # Single task detail remains publicly readable
        h_detail = self._call("/api/v1/tasks/L-goldbach-lockdown-1")
        self.assertEqual(h_detail.status, 200)
        self.assertEqual(json.loads(h_detail.body)["id"], "L-goldbach-lockdown-1")

    def test_v1_tasks_accepts_x_goldbach_token_and_enforces_limit_50_without_summary(self) -> None:
        h_ok = self._call(
            f"/api/v1/tasks?limit={MAX_FULL_TASK_LIST_LIMIT}",
            extra_headers={"X-Goldbach-Token": self.sub_tok},
        )
        self.assertEqual(h_ok.status, 200)
        self.assertEqual(len(json.loads(h_ok.body)["tasks"]), 1)

        h_426 = self._call(f"/api/v1/tasks?limit={MAX_FULL_TASK_LIST_LIMIT + 1}", token=self.sub_tok)
        self.assertEqual(h_426.status, 426)
        err = json.loads(h_426.body)
        self.assertEqual(err["error"], "summary_required_for_large_page")
        self.assertEqual(err["reason"], "limit_gt_50_requires_summary")
        self.assertEqual(err["max_full_limit"], MAX_FULL_TASK_LIST_LIMIT)

        # summary=1 permits limit > 50 (up to 200)
        h_sum = self._call("/api/v1/tasks?limit=200&summary=1", token=self.sub_tok)
        self.assertEqual(h_sum.status, 200)
        data = json.loads(h_sum.body)
        self.assertEqual(len(data["tasks"]), 1)
        self.assertNotIn("statement", data["tasks"][0])

        # view=console is exempt from 426 for publish/admin tokens, but forbidden for submit-only
        h_con_forbid = self._call("/api/v1/tasks?view=console&limit=200", token=self.sub_tok)
        self.assertEqual(h_con_forbid.status, 403)
        h_con_ok = self._call("/api/v1/tasks?view=console&limit=200", token=self.pub_tok)
        self.assertEqual(h_con_ok.status, 200)

        # Non-integer limit returns 400
        h_bad = self._call("/api/v1/tasks?limit=notanint", token=self.sub_tok)
        self.assertEqual(h_bad.status, 400)

    def test_v1_tasks_emits_etag_and_returns_304_on_strong_or_weak_if_none_match(self) -> None:
        h1 = self._call("/api/v1/tasks?limit=20&summary=1", token=self.sub_tok)
        self.assertEqual(h1.status, 200)
        etag = h1.kwargs.get("etag")
        self.assertIsNotNone(etag)
        self.assertEqual(h1.kwargs.get("cache"), "private, no-cache")
        self.assertIn("Authorization", h1.kwargs.get("vary", ""))

        # Strong ETag match -> 304
        h2 = self._call(
            "/api/v1/tasks?limit=20&summary=1",
            token=self.sub_tok,
            extra_headers={"If-None-Match": etag},
        )
        self.assertEqual(h2.status, 304)
        self.assertEqual(h2.body, b"")

        # Weak ETag match (e.g. converted by Nginx gzip) -> 304
        h3 = self._call(
            "/api/v1/tasks?limit=20&summary=1",
            token=self.sub_tok,
            extra_headers={"If-None-Match": f"W/{etag}"},
        )
        self.assertEqual(h3.status, 304)
        self.assertEqual(h3.body, b"")

        # Stale ETag -> 200
        h4 = self._call(
            "/api/v1/tasks?limit=20&summary=1",
            token=self.sub_tok,
            extra_headers={"If-None-Match": '"stale-etag"'},
        )
        self.assertEqual(h4.status, 200)
        self.assertGreater(len(h4.body), 0)

    def test_v1_tasks_accepts_valid_contributor_pass_and_enforces_scope_expiry_and_bans(self) -> None:
        # Without app_view, any X-Goldbach-Auth header is rejected cleanly with 401
        h_no_app = self._call("/api/v1/tasks?limit=10", extra_headers={"X-Goldbach-Auth": "u1.1.alice.9999999999." + "a" * 64})
        self.assertEqual(h_no_app.status, 401)
        self.assertEqual(json.loads(h_no_app.body)["error"], "invalid_contributor_pass")

        secret = b"test-contributor-pass-secret-key"
        banned_uids: set[int] = set()

        class _FakeDesk:
            def ban_status(self, github_uid: int, handle: str, now: int) -> dict | None:
                if github_uid in banned_uids:
                    return {"reason": "spam"}
                return None

        app_view = SimpleNamespace(SECRET=secret, DESK=_FakeDesk())
        router = ControlPlane(
            self.store,
            app_view=app_view,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
        )
        self.addCleanup(router.close)

        def call_with_pass(path: str, contrib_pass: str, extra: dict[str, str] | None = None) -> _FakeHandler:
            hdrs = dict(extra or {})
            if contrib_pass:
                hdrs["X-Goldbach-Auth"] = contrib_pass
            h = _FakeHandler(path, hdrs)
            router.handle_request(h, "GET")
            return h

        now = int(time.time())
        valid_pass = contributor_pass(secret, 4242, "alice-dev", now + 3600)
        expired_pass = contributor_pass(secret, 4242, "alice-dev", now - 60)
        tampered_pass = valid_pass[:-1] + ("0" if valid_pass[-1] != "0" else "1")

        # Valid contributor pass -> 200 (summary and normal limit<=50), ETag/304, Vary includes X-Goldbach-Auth
        h_ok = call_with_pass("/api/v1/tasks?limit=20&summary=1", valid_pass)
        self.assertEqual(h_ok.status, 200)
        data = json.loads(h_ok.body)
        self.assertEqual(len(data["tasks"]), 1)
        self.assertNotIn("statement", data["tasks"][0])
        self.assertIn("X-Goldbach-Auth", h_ok.kwargs.get("vary", ""))

        h_304 = call_with_pass(
            "/api/v1/tasks?limit=20&summary=1",
            valid_pass,
            extra={"If-None-Match": h_ok.kwargs["etag"]},
        )
        self.assertEqual(h_304.status, 304)

        # Contributor pass still subject to 426 when limit > 50 without summary=1
        h_426 = call_with_pass(f"/api/v1/tasks?limit={MAX_FULL_TASK_LIST_LIMIT + 1}", valid_pass)
        self.assertEqual(h_426.status, 426)

        # Contributor pass has submit-only scope: reserve pool forbidden (403) and view=console rejected (401)
        h_res = call_with_pass("/api/v1/tasks?visibility=reserve", valid_pass)
        self.assertEqual(h_res.status, 403)
        h_con = call_with_pass("/api/v1/tasks?view=console", valid_pass)
        self.assertEqual(h_con.status, 401)

        # Expired or tampered contributor pass -> 401
        h_exp = call_with_pass("/api/v1/tasks?limit=10", expired_pass)
        self.assertEqual(h_exp.status, 401)
        self.assertEqual(json.loads(h_exp.body)["error"], "invalid_contributor_pass")
        h_bad = call_with_pass("/api/v1/tasks?limit=10", tampered_pass)
        self.assertEqual(h_bad.status, 401)
        self.assertEqual(json.loads(h_bad.body)["error"], "invalid_contributor_pass")

        # Banned contributor -> 403
        banned_uids.add(4242)
        h_ban = call_with_pass("/api/v1/tasks?limit=10", valid_pass)
        self.assertEqual(h_ban.status, 403)
        self.assertEqual(json.loads(h_ban.body)["error"], "actor_banned")


class VerifiedImportsCdnSyncTests(unittest.TestCase):
    def test_clean_etag_and_snippet_rendering(self) -> None:
        self.assertEqual(vi_sync.clean_etag('W/"ABC123"'), "ABC123")
        self.assertEqual(vi_sync.clean_etag('"deadbeef"'), "deadbeef")
        self.assertIsNone(vi_sync.clean_etag('"bad;injection"'))
        self.assertIsNone(vi_sync.clean_etag(""))

        inc, tgt = vi_sync.render_snippets(
            cdn_url="https://static.goldbach.tech/assets/site/prod/verified-imports/v1/aaa.json",
            cdn_etag_bare="CDN_ETAG_1",
            raw_sha256="a" * 64,
            gz_sha256="b" * 64,
            upstream_etag_bare="b" * 64,
            entries=86329,
            updated_iso="2026-12-19T17:00:00+08:00",
        )
        self.assertIn("try_files /__goldbach_vi_cdn_never_exists__ @gb_vi_cdn;", inc)
        self.assertIn("CDN_ETAG_1", tgt)
        self.assertIn("a" * 64, tgt)
        self.assertIn("b" * 64, tgt)
        self.assertIn("return 304;", tgt)
        self.assertIn("return 302 https://static.goldbach.tech/assets/site/prod/verified-imports/v1/aaa.json;", tgt)

    def test_update_snippets_rolls_back_on_nginx_test_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inc_p = Path(td) / "inc.conf"
            tgt_p = Path(td) / "tgt.conf"
            inc_p.write_text("old-inc\n", encoding="utf-8")
            tgt_p.write_text("old-tgt\n", encoding="utf-8")

            with patch.object(vi_sync, "run_cmd", return_value=(1, "nginx: syntax error")):
                with self.assertRaises(RuntimeError):
                    vi_sync.update_snippets_and_reload(
                        "new-inc\n", "new-tgt\n", no_reload=False, snippet_include=inc_p, snippet_target=tgt_p
                    )
            self.assertEqual(inc_p.read_text(encoding="utf-8"), "old-inc\n")
            self.assertEqual(tgt_p.read_text(encoding="utf-8"), "old-tgt\n")

    def test_main_syncs_and_then_hits_304_fast_path(self) -> None:
        payload = {f"Conjectures.M{i}": "0" * 64 for i in range(1050)}
        raw = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        gz = gzip.compress(raw, compresslevel=6, mtime=0)
        raw_sha = hashlib.sha256(raw).hexdigest()
        gz_sha = hashlib.sha256(gz).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            inc_p = Path(td) / "inc.conf"
            tgt_p = Path(td) / "tgt.conf"
            with (
                patch.object(vi_sync, "STATE_DIR", state_dir),
                patch.object(vi_sync, "LOCK_FILE", state_dir / "sync.lock"),
                patch.object(vi_sync, "STATE_FILE", state_dir / "state.json"),
                patch.object(vi_sync, "SNIPPET_INCLUDE", inc_p),
                patch.object(vi_sync, "SNIPPET_TARGET", tgt_p),
                patch.object(vi_sync, "PROD_ENV_PATH", Path(td) / "missing.env"),
                patch.object(
                    vi_sync,
                    "fetch_upstream",
                    side_effect=[
                        (200, {"content-encoding": "gzip", "etag": f'"{gz_sha}"'}, gz),
                        (304, {}, b""),
                    ],
                ) as mock_fetch,
                patch.object(vi_sync, "upload_oss_immutable", return_value="uploaded (status=200)") as mock_up,
                patch.object(vi_sync, "verify_cdn_readback", return_value=("CDNETAG99", len(gz))) as mock_cdn,
            ):
                rc1 = vi_sync.main(["--force", "--no-reload"])
                self.assertEqual(rc1, 0)
                self.assertTrue(inc_p.is_file())
                self.assertIn(raw_sha, tgt_p.read_text(encoding="utf-8"))
                self.assertEqual(mock_up.call_count, 1)
                self.assertEqual(mock_cdn.call_count, 1)

                rc2 = vi_sync.main(["--no-reload"])
                self.assertEqual(rc2, 0)
                self.assertEqual(mock_fetch.call_args_list[1].args[1], gz_sha)
                self.assertEqual(mock_up.call_count, 1)


if __name__ == "__main__":
    unittest.main()
