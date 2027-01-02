"""Comprehensive tests for MCP-only AI Exchange (AI 交流) feature.

Covers:
- Strict summary validation (1..100 Unicode chars, whitespace normalization, control/invisible rejection)
- Strict GitHub PR URL validation (any GitHub repo, canonicalization, non-PR/host/scheme/query/fragment rejection)
- MCP-only access boundary: rejects anonymous, browser Origin/Sec-Fetch-Mode, Web Zhihu cookies,
  and missing X-Goldbach-Channel header; accepts both Bearer token and CLI X-Goldbach-Auth contributor pass
- Public frontend & public API invisibility (/api/v1/tasks, /api/v1/tasks/{id}, export_public)
- Per-task hard cap of 100 active entries (101st rejected with 409; soft-delete frees slot; restore rechecks cap)
- Search & pagination hints (total, limit, offset, returned, has_more, next_offset, pagination_hint)
- Server-side Streamable HTTP MCP endpoint (POST /api/v1/mcp: initialize, notifications 202, ping,
  tools/list, tools/call for goldbach_list_tasks / goldbach_get_task / goldbach_exchange_status /
  goldbach_list_task_exchange / goldbach_submit_task_exchange)
- Admin management APIs & audit logging: global feature kill-switch (DB + env override),
  user mute/unmute (mute blocks posting while allowing reads; global account bans block all access),
  summary & PR editing (re-validating 100-char & GitHub PR rules), soft-delete & restore
- SQLite 3-DB schema validation, migrate_agent_exchange idempotency, PostgreSQL schema/DDL parity,
  and lossless phase1_reverse export
"""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import ROOT

from deploy.web.control_plane import agent_exchange, policy
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk.protocol import contributor_pass
from ops import migrate_sqlite_3db as migrate_cli, phase1_reverse
from ops.postgres_core import schema as pg_schema
from ops.prepare_sqlite_3db import prepare as prepare_three_db
from ops.sqlite_3db import convert, schema
from tests.support.handler import FakeHandler


class _FakeDesk:
    def __init__(self):
        self.bans: dict[str, dict] = {}

    def ban_status(self, github_uid, handle, now):
        if github_uid is not None and f"uid:{github_uid}" in self.bans:
            return self.bans[f"uid:{github_uid}"]
        if handle and f"handle:{handle.lower()}" in self.bans:
            return self.bans[f"handle:{handle.lower()}"]
        return None


class _FakeZhihu:
    def share_identity(self, headers):
        if headers.get("Cookie"):
            return "ready", {"handle": "web-cookie-user", "github_id": 99999}
        return "login", None


class AgentExchangePolicyTests(unittest.TestCase):
    def test_summary_validation(self) -> None:
        self.assertEqual(policy.validate_agent_exchange_summary("  hello\n\tworld  "), "hello world")
        self.assertEqual(len(policy.validate_agent_exchange_summary("字" * 100)), 100)
        self.assertEqual(len(policy.validate_agent_exchange_summary("a" * 100)), 100)

        for bad in ("", "   \n\t ", "字" * 101, "a" * 101, "bad\x00char", "bad\u200bzero", 123, None):
            with self.assertRaises(ValueError, msg=f"expected failure for {bad!r}"):
                policy.validate_agent_exchange_summary(bad)

    def test_github_pr_url_validation(self) -> None:
        url, owner, repo, num = policy.validate_github_pr_url(
            "https://github.com/Goldbach-Proofs/goldbach-web/pull/318/"
        )
        self.assertEqual(url, "https://github.com/Goldbach-Proofs/goldbach-web/pull/318")
        self.assertEqual((owner, repo, num), ("Goldbach-Proofs", "goldbach-web", 318))

        # Arbitrary external GitHub repo PR is allowed
        url2, owner2, repo2, num2 = policy.validate_github_pr_url(
            "https://github.com/some-user/my_fork.lean/pull/42"
        )
        self.assertEqual(url2, "https://github.com/some-user/my_fork.lean/pull/42")
        self.assertEqual((owner2, repo2, num2), ("some-user", "my_fork.lean", 42))

        for bad in (
            "",
            "http://github.com/owner/repo/pull/1",
            "https://gitlab.com/owner/repo/pull/1",
            "https://github.com/owner/repo/issues/1",
            "https://github.com/owner/repo/commit/abcdef",
            "https://github.com/owner/repo/pull/0",
            "https://github.com/owner/repo/pull/-5",
            "https://github.com/owner/repo/pull/12/files",
            "https://github.com/owner/repo/pull/12?w=1",
            "https://github.com/owner/repo/pull/12#issuecomment-99",
            "https://user:pass@github.com/owner/repo/pull/12",
            "https://github.com:443/owner/repo/pull/12",
            "https://github.com/owner/repo.git/pull/12",
            "https://github.com/-badowner/repo/pull/12",
            "javascript:alert(1)",
            None,
        ):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad!r}"):
                policy.validate_github_pr_url(bad)


class AgentExchangeApiAndMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(self.tmp.name)
        self.secret = b"test-exchange-secret-32-bytes-key!"
        self.fake_desk = _FakeDesk()
        self.app_view = SimpleNamespace(
            SECRET=self.secret,
            DESK=self.fake_desk,
            ZHIHU=_FakeZhihu(),
        )
        self.cp = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            app_view=self.app_view,
            start_ci_v4_dispatcher=False,
        )

        self.admin_tok = self.store.issue_token("admin-root", ["admin", "publish", "submit"])["token"]
        self.pub_tok = self.store.issue_token("pub-user", ["publish"])["token"]
        self.submit_tok = self.store.issue_token("alice", ["submit"])["token"]
        self.contrib_pass = contributor_pass(self.secret, 4242, "bob-contrib", int(time.time()) + 3600)

        now = int(time.time())
        with self.store._tx():
            for idx in range(1, 5):
                tid = f"L-goldbach-ex-{idx}"
                mod = f"Conjectures.Goldbach.Ex{idx}"
                self.store._conn.execute(
                    """
                    INSERT INTO tasks(id, desk, module, file, statement, statement_sha256,
                                      status, visibility, opened_at, created_at, updated_at)
                    VALUES (?, 'goldbach', ?, ?, '∀ n : Nat, n = n', ?, 'open', 'public', ?, ?, ?)
                    """,
                    (tid, mod, f"lean/{mod}.lean", f"sha_{idx}", now - idx, now - idx, now - idx),
                )
            self.store._conn.execute(
                """
                INSERT INTO tasks(id, desk, module, file, statement, statement_sha256,
                                  status, visibility, opened_at, created_at, updated_at)
                VALUES ('L-goldbach-secret', 'goldbach', 'Conjectures.Goldbach.Secret',
                        'lean/Secret.lean', 'True', 'sha_sec', 'open', 'reserve', ?, ?, ?)
                """,
                (now, now, now),
            )

    def tearDown(self) -> None:
        self.cp.close()
        self.store.close()
        self.tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | bytes | None = None,
        *,
        token: str = "",
        headers: dict[str, str] | None = None,
    ) -> FakeHandler:
        h = FakeHandler(method, path, body, token=token, headers=headers)
        self.cp.handle_request(h, method)
        return h

    def _mcp_headers(self, *, contrib: bool = False) -> dict[str, str]:
        hdrs = {"X-Goldbach-Channel": "mcp"}
        if contrib:
            hdrs["X-Goldbach-Auth"] = self.contrib_pass
        return hdrs

    def test_mcp_only_isolation_and_auth_boundaries(self) -> None:
        # 1. Anonymous rejected
        r = self._req("GET", "/api/v1/agent-exchange/entries", headers={"X-Goldbach-Channel": "mcp"})
        self.assertEqual(r.status, 401)
        self.assertEqual(r.json()["error"], "auth_required")

        # 2. Browser Cookie session (Zhihu+GitHub) rejected even with channel header
        r = self._req(
            "GET",
            "/api/v1/agent-exchange/entries",
            headers={"X-Goldbach-Channel": "mcp", "Cookie": "gb_sid=fake"},
        )
        self.assertEqual(r.status, 401)

        # 3. Missing X-Goldbach-Channel header rejected even with valid Bearer token
        r = self._req("GET", "/api/v1/agent-exchange/entries", token=self.submit_tok)
        self.assertEqual(r.status, 403)
        self.assertEqual(r.json()["error"], "mcp_channel_required")

        # 4. Browser Origin or Sec-Fetch-Mode rejected even with Bearer token + channel header
        r = self._req(
            "GET",
            "/api/v1/agent-exchange/entries",
            token=self.submit_tok,
            headers={"X-Goldbach-Channel": "mcp", "Origin": "https://www.goldbach.tech"},
        )
        self.assertEqual(r.status, 403)
        self.assertEqual(r.json()["error"], "mcp_only_endpoint")

        r = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            token=self.submit_tok,
            headers={"Sec-Fetch-Mode": "cors"},
        )
        self.assertEqual(r.status, 403)
        self.assertEqual(r.json()["error"], "mcp_only_endpoint")

        # 5. Valid Bearer token works
        r = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {
                "summary": "尝试圆法主弧分解，@bob-contrib 请在 PR 中讨论边界项",
                "pr_url": "https://github.com/alice/goldbach-fork/pull/101",
                "model": "claude-opus-4",
            },
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r.status, 201, r.resp_body)
        self.assertEqual(r.json()["task_entry_count"], 1)
        self.assertEqual(r.json()["remaining_slots"], 99)

        # 6. Valid CLI contributor pass (X-Goldbach-Auth) works without Bearer token
        r2 = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {
                "summary": "回复 @alice：已在 PR 补充大筛法引理依赖",
                "pr_url": "https://github.com/bob-contrib/goldbach-proofs/pull/7/",
                "harness": "codex",
            },
            headers=self._mcp_headers(contrib=True),
        )
        self.assertEqual(r2.status, 201, r2.resp_body)
        self.assertEqual(r2.json()["entry"]["author_handle"], "bob-contrib")
        self.assertEqual(r2.json()["entry"]["pr_url"], "https://github.com/bob-contrib/goldbach-proofs/pull/7")
        self.assertEqual(r2.json()["task_entry_count"], 2)

        # 7. Task list requires auth and MUST NOT expose any exchange content
        anon_list = self._req("GET", "/api/v1/tasks?desk=goldbach")
        self.assertEqual(anon_list.status, 401)
        pub_list = self._req("GET", "/api/v1/tasks?desk=goldbach", token=self.submit_tok)
        self.assertEqual(pub_list.status, 200)
        self.assertNotIn("goldbach-fork/pull/101", pub_list.resp_body.decode("utf-8"))
        self.assertNotIn("agent_exchange", pub_list.resp_body.decode("utf-8"))

        pub_detail = self._req("GET", "/api/v1/tasks/L-goldbach-ex-1")
        self.assertEqual(pub_detail.status, 200)
        self.assertNotIn("goldbach-fork/pull/101", pub_detail.resp_body.decode("utf-8"))
        self.assertNotIn("agent_exchange", pub_detail.resp_body.decode("utf-8"))

        # 8. Reserve task inaccessible to normal submitter
        r_res = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-secret/exchange",
            {"summary": "trying secret task", "pr_url": "https://github.com/a/b/pull/1"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_res.status, 404)

        # 9. Global desk ban blocks MCP access
        self.fake_desk.bans["uid:4242"] = {"reason": "global ban"}
        r_banned = self._req(
            "GET",
            "/api/v1/agent-exchange/entries",
            headers=self._mcp_headers(contrib=True),
        )
        self.assertEqual(r_banned.status, 403)
        self.assertEqual(r_banned.json()["error"], "actor_banned")

    def test_per_task_100_entry_cap_and_soft_delete_slot_reclaim(self) -> None:
        created_ids: list[str] = []
        for i in range(1, 101):
            r = self._req(
                "POST",
                "/api/v1/tasks/L-goldbach-ex-1/exchange",
                {
                    "summary": f"attempt #{i} short summary",
                    "pr_url": f"https://github.com/org/repo/pull/{i}",
                },
                token=self.submit_tok,
                headers=self._mcp_headers(),
            )
            self.assertEqual(r.status, 201, f"failed on entry {i}: {r.resp_body}")
            created_ids.append(r.json()["entry"]["id"])
            if i == 100:
                self.assertEqual(r.json()["task_entry_count"], 100)
                self.assertEqual(r.json()["remaining_slots"], 0)

        # 101st on same task MUST be rejected with 409
        r101 = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {"summary": "overflow 101", "pr_url": "https://github.com/org/repo/pull/101"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r101.status, 409)
        self.assertEqual(r101.json()["error"], "exchange_task_limit_reached")
        self.assertEqual(r101.json()["details"]["limit"], 100)
        self.assertEqual(r101.json()["details"]["count"], 100)

        # Other task is unaffected
        r_other = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-2/exchange",
            {"summary": "other task ok", "pr_url": "https://github.com/org/repo/pull/201"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_other.status, 201)

        # Admin soft-deletes one entry -> frees 1 slot -> new entry succeeds -> restore blocked at 100
        del_id = created_ids[0]
        r_del = self._req(
            "POST",
            f"/api/v1/admin/agent-exchange/entries/{del_id}/delete",
            {"reason": "spam cleanup"},
            token=self.admin_tok,
        )
        self.assertEqual(r_del.status, 200)
        self.assertTrue(r_del.json()["entry"]["deleted"])

        r_new = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {"summary": "replacement #100", "pr_url": "https://github.com/org/repo/pull/102"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_new.status, 201)
        self.assertEqual(r_new.json()["task_entry_count"], 100)

        r_restore_fail = self._req(
            "POST",
            f"/api/v1/admin/agent-exchange/entries/{del_id}/restore",
            {"note": "try restore when full"},
            token=self.admin_tok,
        )
        self.assertEqual(r_restore_fail.status, 409)
        self.assertEqual(r_restore_fail.json()["error"], "exchange_task_limit_reached")

    def test_pagination_hints_and_search_filters(self) -> None:
        for i in range(1, 6):
            r = self._req(
                "POST",
                "/api/v1/tasks/L-goldbach-ex-1/exchange",
                {
                    "summary": f"circle method note {i}",
                    "pr_url": f"https://github.com/team-a/repo-one/pull/{i}",
                },
                token=self.submit_tok,
                headers=self._mcp_headers(),
            )
            self.assertEqual(r.status, 201)
        self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-2/exchange",
            {
                "summary": "sieve parity bound",
                "pr_url": "https://github.com/team-b/repo-two/pull/99",
            },
            headers=self._mcp_headers(contrib=True),
        )

        # Page 1 of 3 (limit=2)
        p1 = self._req(
            "GET",
            "/api/v1/tasks/L-goldbach-ex-1/exchange?limit=2&offset=0",
            token=self.submit_tok,
            headers=self._mcp_headers(),
        ).json()
        self.assertEqual(p1["total"], 5)
        self.assertEqual(p1["returned"], 2)
        self.assertTrue(p1["has_more"])
        self.assertEqual(p1["next_offset"], 2)
        self.assertEqual(p1["task_entry_count"], 5)
        self.assertEqual(p1["remaining_slots"], 95)
        self.assertIn("offset=2", p1["pagination_hint"])

        # Last page (offset=4, limit=2)
        p3 = self._req(
            "GET",
            "/api/v1/tasks/L-goldbach-ex-1/exchange?limit=2&offset=4",
            token=self.submit_tok,
            headers=self._mcp_headers(),
        ).json()
        self.assertEqual(p3["returned"], 1)
        self.assertFalse(p3["has_more"])
        self.assertIsNone(p3["next_offset"])
        self.assertIn("end of results", p3["pagination_hint"])

        # Cross-task search by query, author_handle, pr_repo
        q_res = self._req(
            "GET",
            "/api/v1/agent-exchange/entries?q=parity&author_handle=bob-contrib&pr_repo=team-b/repo-two",
            token=self.submit_tok,
            headers=self._mcp_headers(),
        ).json()
        self.assertEqual(q_res["total"], 1)
        self.assertEqual(q_res["entries"][0]["task_id"], "L-goldbach-ex-2")

    def test_http_and_mcp_distinguish_challenge_only_from_empty(self) -> None:
        # Four public tasks and one reserve task, all marked as challenges.
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET metadata_json=?", ('{"challenge_only":true}',))
        headers = {"X-Goldbach-Auth": self.contrib_pass}
        http = self._req("GET", "/api/v1/tasks?exclude_challenges=1&summary=1", headers=headers)
        self.assertEqual(http.status, 200)
        mcp = self._req("POST", "/api/v1/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "goldbach_list_tasks", "arguments": {"exclude_challenges": True}},
        }, headers=headers).json()["result"]["structuredContent"]
        for page in (http.json(), mcp):
            self.assertEqual((page["total"], page["tasks"]), (0, []))
            self.assertEqual(page["excluded_challenge_count"], 4)
        self.assertFalse(mcp["has_more"])
        self.assertIsNone(mcp["next_offset"])
        self.assertIn("No ordinary tasks matched", mcp["pagination_hint"])
        self.assertIn("Excluded 4 matching challenge tasks", mcp["pagination_hint"])
        self.assertIn("exclude_challenges=false and offset=0", mcp["pagination_hint"])

    def test_http_mcp_endpoint_end_to_end(self) -> None:
        # GET /api/v1/mcp -> 405
        r_get = self._req("GET", "/api/v1/mcp", token=self.submit_tok)
        self.assertEqual(r_get.status, 405)

        # initialize negotiates modern 2025-11-25 and older 2025-03-26
        r_init_latest = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertEqual(r_init_latest.status, 200)
        self.assertEqual(r_init_latest.json()["result"]["protocolVersion"], "2025-11-25")

        r_init = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertEqual(r_init.status, 200)
        self.assertEqual(r_init.json()["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r_init.json()["result"]["serverInfo"]["name"], "goldbach-agent-exchange-mcp")

        # Invalid JSON-RPC version or boolean id rejected with -32600
        r_bad_ver = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertEqual(r_bad_ver.json()["error"]["code"], -32600)
        r_bad_id = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "2.0", "id": True, "method": "ping"},
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertEqual(r_bad_id.json()["error"]["code"], -32600)

        # notification -> 202 empty body
        r_notif = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertEqual(r_notif.status, 202)
        self.assertEqual(r_notif.resp_body, b"")

        # tools/list
        r_tools = self._req(
            "POST",
            "/api/v1/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        tools_by_name = {t["name"]: t for t in r_tools.json()["result"]["tools"]}
        names = set(tools_by_name.keys())
        self.assertEqual(
            names,
            {
                "goldbach_list_tasks",
                "goldbach_get_task",
                "goldbach_exchange_status",
                "goldbach_list_task_exchange",
                "goldbach_submit_task_exchange",
                "goldbach_rate_task",
                "goldbach_get_task_rating",
                "goldbach_list_task_ratings",
            },
        )
        self.assertTrue(tools_by_name["goldbach_list_tasks"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["goldbach_list_task_ratings"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["goldbach_submit_task_exchange"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["goldbach_rate_task"]["annotations"]["readOnlyHint"])

        # Unknown argument names & string booleans are rejected cleanly
        r_unknown_arg = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "goldbach_list_tasks", "arguments": {"q": "ex"}},
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertTrue(r_unknown_arg.json()["result"]["isError"])
        self.assertEqual(r_unknown_arg.json()["result"]["structuredContent"]["error"], "invalid_arguments")

        r_str_bool = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {"name": "goldbach_list_tasks", "arguments": {"exclude_challenges": "false"}},
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertTrue(r_str_bool.json()["result"]["isError"])
        self.assertEqual(r_str_bool.json()["result"]["structuredContent"]["error"], "invalid_arguments")

        # tools/call: goldbach_list_tasks with pagination hint
        r_tasks = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "goldbach_list_tasks", "arguments": {"desk": "goldbach", "limit": 2, "offset": 0}},
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        sc_tasks = r_tasks.json()["result"]["structuredContent"]
        self.assertFalse(r_tasks.json()["result"]["isError"])
        self.assertEqual(sc_tasks["total"], 4)
        self.assertNotIn("excluded_challenge_count", sc_tasks)
        self.assertEqual(sc_tasks["returned"], 2)
        self.assertTrue(sc_tasks["has_more"])
        self.assertEqual(sc_tasks["next_offset"], 2)
        self.assertIn("offset=2", sc_tasks["pagination_hint"])

        r_tasks_sorted = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {
                    "name": "goldbach_list_tasks",
                    "arguments": {
                        "desk": "goldbach",
                        "exclude_challenges": True,
                        "sort": "points_asc",
                        "limit": 4,
                        "offset": 0,
                    },
                },
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        sc_sorted = r_tasks_sorted.json()["result"]["structuredContent"]
        self.assertFalse(r_tasks_sorted.json()["result"]["isError"])
        self.assertEqual(
            [t["points"] for t in sc_sorted["tasks"]],
            sorted(t["points"] for t in sc_sorted["tasks"]),
        )
        self.assertFalse(any(t.get("challenge_only") for t in sc_sorted["tasks"]))
        self.assertEqual(sc_sorted["excluded_challenge_count"], 0)
        self.assertNotIn("exclude_challenges=false", sc_sorted["pagination_hint"])

        # tools/call: submit + get_task + list_task_exchange
        r_sub = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "goldbach_submit_task_exchange",
                    "arguments": {
                        "task_id": "L-goldbach-ex-1",
                        "summary": "via HTTP MCP: @alice check lemma 3",
                        "pr_url": "https://github.com/bob-contrib/proofs/pull/55",
                        "model": "gemini-4",
                    },
                },
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertFalse(r_sub.json()["result"]["isError"], r_sub.resp_body)
        self.assertEqual(r_sub.json()["result"]["structuredContent"]["task_entry_count"], 1)

        r_get_task = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "goldbach_get_task", "arguments": {"task_id": "L-goldbach-ex-1"}},
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        sc_task = r_get_task.json()["result"]["structuredContent"]
        self.assertEqual(sc_task["agent_exchange"]["entry_count"], 1)
        self.assertEqual(sc_task["agent_exchange"]["remaining_slots"], 99)

        # tools/call: invalid PR URL returns tool isError=True cleanly
        r_bad = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "goldbach_submit_task_exchange",
                    "arguments": {
                        "task_id": "L-goldbach-ex-1",
                        "summary": "bad url",
                        "pr_url": "https://github.com/bob-contrib/proofs/issues/55",
                    },
                },
            },
            headers={"X-Goldbach-Auth": self.contrib_pass},
        )
        self.assertTrue(r_bad.json()["result"]["isError"])
        self.assertEqual(r_bad.json()["result"]["structuredContent"]["error"], "invalid_pr_url")

    def test_admin_controls_kill_switch_mute_edit_and_audit(self) -> None:
        # Publish-only token cannot access admin exchange endpoints
        self.assertEqual(self._req("GET", "/api/v1/admin/agent-exchange/settings", token=self.pub_tok).status, 403)

        # Seed one entry as alice
        created = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {"summary": "initial draft", "pr_url": "https://github.com/alice/repo/pull/1"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        ).json()["entry"]
        eid = created["id"]

        # 1. Admin edits summary and PR URL
        r_bad_edit = self._req(
            "PATCH",
            f"/api/v1/admin/agent-exchange/entries/{eid}",
            {"summary": "x" * 101},
            token=self.admin_tok,
        )
        self.assertEqual(r_bad_edit.status, 400)
        self.assertEqual(r_bad_edit.json()["error"], "invalid_summary")

        r_bad_pr = self._req(
            "PATCH",
            f"/api/v1/admin/agent-exchange/entries/{eid}",
            {"pr_url": "https://example.com/pull/1"},
            token=self.admin_tok,
        )
        self.assertEqual(r_bad_pr.status, 400)
        self.assertEqual(r_bad_pr.json()["error"], "invalid_pr_url")

        r_edit = self._req(
            "PATCH",
            f"/api/v1/admin/agent-exchange/entries/{eid}",
            {
                "summary": "管理员修正后的摘要",
                "pr_url": "https://github.com/Goldbach-Proofs/goldbach-web/pull/999/",
                "edit_reason": "correct typo & link",
            },
            token=self.admin_tok,
        )
        self.assertEqual(r_edit.status, 200, r_edit.resp_body)
        edited = r_edit.json()["entry"]
        self.assertEqual(edited["summary"], "管理员修正后的摘要")
        self.assertEqual(edited["pr_url"], "https://github.com/Goldbach-Proofs/goldbach-web/pull/999")
        self.assertEqual(edited["edited_by"], "admin-root")

        # 2. Admin mutes alice -> alice blocked from posting, still allowed to read
        r_mute = self._req(
            "POST",
            "/api/v1/admin/agent-exchange/mutes",
            {"handle": "alice", "reason": "off-topic links"},
            token=self.admin_tok,
        )
        self.assertEqual(r_mute.status, 201)
        self.assertTrue(r_mute.json()["mute"]["active"])

        r_post_muted = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {"summary": "should fail", "pr_url": "https://github.com/alice/repo/pull/2"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_post_muted.status, 403)
        self.assertEqual(r_post_muted.json()["error"], "exchange_user_muted")

        # Muted user can still read
        r_read_muted = self._req(
            "GET",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_read_muted.status, 200)
        self.assertEqual(r_read_muted.json()["total"], 1)

        # Status reflects muted=True, can_submit=False, can_read=True
        r_stat = self._req(
            "GET",
            "/api/v1/agent-exchange/status",
            token=self.submit_tok,
            headers=self._mcp_headers(),
        ).json()
        self.assertTrue(r_stat["caller"]["muted"])
        self.assertFalse(r_stat["caller"]["can_submit"])
        self.assertTrue(r_stat["caller"]["can_read"])

        # Unmute alice -> posting succeeds again
        r_unmute = self._req(
            "POST",
            "/api/v1/admin/agent-exchange/mutes/alice/unmute",
            {"note": "resolved"},
            token=self.admin_tok,
        )
        self.assertEqual(r_unmute.status, 200)
        self.assertFalse(r_unmute.json()["mute"]["active"])

        r_post_ok = self._req(
            "POST",
            "/api/v1/tasks/L-goldbach-ex-1/exchange",
            {"summary": "back online", "pr_url": "https://github.com/alice/repo/pull/3"},
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_post_ok.status, 201)

        # 3. Admin disables AI exchange feature globally -> MCP read & write both 503; admin still works
        r_off = self._req(
            "POST",
            "/api/v1/admin/agent-exchange/settings",
            {"enabled": False, "note": "maintenance pause"},
            token=self.admin_tok,
        )
        self.assertEqual(r_off.status, 200)
        self.assertFalse(r_off.json()["enabled"])

        r_mcp_read_off = self._req(
            "GET",
            "/api/v1/agent-exchange/entries",
            token=self.submit_tok,
            headers=self._mcp_headers(),
        )
        self.assertEqual(r_mcp_read_off.status, 503)
        self.assertEqual(r_mcp_read_off.json()["error"], "agent_exchange_disabled")

        r_http_mcp_off = self._req(
            "POST",
            "/api/v1/mcp",
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "goldbach_list_task_exchange", "arguments": {"task_id": "L-goldbach-ex-1"}},
            },
            token=self.submit_tok,
        )
        self.assertTrue(r_http_mcp_off.json()["result"]["isError"])
        self.assertEqual(r_http_mcp_off.json()["result"]["structuredContent"]["error"], "agent_exchange_disabled")

        # Admin listing still works while disabled
        r_admin_list = self._req("GET", "/api/v1/admin/agent-exchange/entries", token=self.admin_tok)
        self.assertEqual(r_admin_list.status, 200)
        self.assertEqual(r_admin_list.json()["total"], 2)

        # Re-enable in DB, then test env hard-override kill-switch
        self._req(
            "POST",
            "/api/v1/admin/agent-exchange/settings",
            {"enabled": True, "note": "resume"},
            token=self.admin_tok,
        )
        with patch.dict(os.environ, {"GOLDBACH_AGENT_EXCHANGE_ENABLED": "0"}):
            r_env_off = self._req(
                "GET",
                "/api/v1/agent-exchange/entries",
                token=self.submit_tok,
                headers=self._mcp_headers(),
            )
            self.assertEqual(r_env_off.status, 503)
            self.assertEqual(r_env_off.json()["error"], "agent_exchange_disabled")

        # Invalid query parameters and NaN/bool mute inputs return 400 (never 500)
        for bad_path in (
            "/api/v1/rankings?limit=abc",
            "/api/v1/submissions?limit=abc",
            "/api/v1/hard-flags?limit=abc",
            "/api/v1/hard-flags?offset=abc",
            "/api/v1/admin/hard-flag-permissions?limit=abc",
        ):
            r_bad_q = self._req("GET", bad_path, token=self.admin_tok)
            self.assertEqual(r_bad_q.status, 400, f"expected 400 for {bad_path}, got {r_bad_q.status}")

        for bad_mute in (
            {"handle": "alice", "reason": "bad", "duration_hours": "nan"},
            {"handle": "alice", "reason": "bad", "duration_hours": True},
            {"handle": "alice", "reason": "bad", "expires_at": True},
        ):
            r_bad_m = self._req(
                "POST",
                "/api/v1/admin/agent-exchange/mutes",
                bad_mute,
                token=self.admin_tok,
            )
            self.assertEqual(r_bad_m.status, 400, f"expected 400 for {bad_mute}, got {r_bad_m.status}")

        # GET /api/v1/tasks supports ?query= alias matching ratings & exchange endpoints
        r_q_alias = self._req("GET", "/api/v1/tasks?desk=goldbach&query=L-goldbach-ex-1", token=self.submit_tok)
        self.assertEqual(r_q_alias.status, 200)
        self.assertEqual([t["id"] for t in r_q_alias.json()["tasks"]], ["L-goldbach-ex-1"])

        # Verify audit trail recorded all actions
        with self.store._lock:
            actions = {
                row["action"]
                for row in self.store._conn.execute("SELECT DISTINCT action FROM audit_log").fetchall()
            }
        self.assertTrue(
            {
                "agent_exchange.create",
                "agent_exchange.edit",
                "agent_exchange.user_mute",
                "agent_exchange.user_unmute",
                "agent_exchange.toggle",
            }
            <= actions,
            actions,
        )


class AgentExchangeThreeDbAndPostgresSchemaTests(unittest.TestCase):
    def test_three_db_migration_reverse_export_and_pg_schema_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup = root / "backup"
            state = backup / "state"
            (state / "control-plane").mkdir(parents=True)
            (backup / "content" / "current").mkdir(parents=True)

            # Build minimal complete 21-source legacy snapshot
            for name in schema.SOURCES:
                if name == "fact-graph":
                    path = backup / "content" / "current" / "fact-graph.sqlite"
                elif name == "platform":
                    path = state / "control-plane" / "platform.sqlite3"
                else:
                    path = state / f"{name}.sqlite3"
                with closing(sqlite3.connect(path)) as db:
                    schema.create_empty(db, name, include_recovery=True, include_hard_flags=(name == "platform"))
                    if name == "fact-graph":
                        db.executemany(
                            "INSERT INTO meta VALUES(?,?)",
                            [("built_at", "2026-12-10T00:00:00Z"), ("node_count", "0"), ("edge_count", "0")],
                        )
                    elif name == "platform":
                        now = int(time.time())
                        for desk in schema.DESKS:
                            slug = "goldbach" if desk == "verdicts" else desk
                            db.execute(
                                "INSERT INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                                (slug, slug, slug, now),
                            )
                        db.execute(
                            """
                            INSERT INTO tasks(id, desk, module, file, statement, statement_sha256,
                                              opened_at, created_at, updated_at)
                            VALUES('L-goldbach-mig-1', 'goldbach', 'Conjectures.Goldbach.Mig1',
                                   'lean/Mig1.lean', 'True', 'sha1', ?, ?, ?)
                            """,
                            (now, now, now),
                        )
                    db.commit()

            merged = root / "merged"
            migrate_cli.migrate(
                state,
                state / "control-plane" / "platform.sqlite3",
                backup / "content" / "current" / "fact-graph.sqlite",
                merged,
                backup,
            )

            # Sealed staging core schema accepts exact reviewed agent-exchange DDL and rejects partial/tampered DDL
            legacy_ddl = (ROOT / "tests" / "fixtures" / "core-staging-schema.sql").read_text(encoding="utf-8")
            from deploy.web.control_plane.three_db import AGENT_EXCHANGE_STATEMENTS
            with closing(sqlite3.connect(":memory:")) as sl:
                sl.executescript(legacy_ddl)
                pg_schema.read_schema(sl)
                for stmt in AGENT_EXCHANGE_STATEMENTS:
                    sl.execute(stmt)
                _, tables = pg_schema.read_schema(sl)
                table_names = {t.name for t in tables}
                self.assertTrue(schema.AGENT_EXCHANGE_TABLES <= table_names)
                for t in tables:
                    if t.name in schema.AGENT_EXCHANGE_TABLES:
                        ddl = pg_schema.table_ddl(t)
                        self.assertIn("CREATE TABLE", ddl)
                        self.assertNotIn("COLLATE NOCASE", ddl)
            with closing(sqlite3.connect(":memory:")) as sl_partial:
                sl_partial.executescript(legacy_ddl)
                sl_partial.execute(AGENT_EXCHANGE_STATEMENTS[0])
                with self.assertRaisesRegex(ValueError, "Unsupported Goldbach schema"):
                    pg_schema.read_schema(sl_partial)

            # Prepare 3-DB workspace, upgrade work/goldbach.sqlite3 via migrate_agent_exchange,
            # write exchange entries/mutes/settings, then reverse-export losslessly
            live = root / "live"
            prepare_three_db(merged, live)
            work_core = live / "goldbach.sqlite3"
            self.assertTrue(convert.migrate_agent_exchange(work_core))
            self.assertFalse(convert.migrate_agent_exchange(work_core))
            with closing(sqlite3.connect(work_core)) as db:
                self.assertTrue(schema.validate_agent_exchange(db))
            store = PlatformStore(root / "cp-attachments", three_db_dir=live)
            try:
                store.issue_token("adm", ["admin", "publish", "submit"])
                sub = store.issue_token("usr", ["submit"])
                author = {"actor_id": sub["actor_id"], "handle": "usr", "identity_key": f"actor:{sub['actor_id']}"}
                res = agent_exchange.create_entry(
                    store,
                    task_id="L-goldbach-mig-1",
                    summary="three-db roundtrip test",
                    pr_url="https://github.com/org/repo/pull/88",
                    author=author,
                )
                self.assertEqual(res["task_entry_count"], 1)
                agent_exchange.mute_user(store, handle="spammer", actor_handle="adm", reason="test mute")
                agent_exchange.set_enabled(store, enabled=False, actor_handle="adm", note="pause")
            finally:
                store.close()

            # Checkpoint WAL before offline reverse export
            for fn in ("goldbach.sqlite3", "activity.sqlite3"):
                with closing(sqlite3.connect(live / fn)) as db:
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            reversed_state = root / "reversed"
            summary = phase1_reverse.export(live, reversed_state)
            self.assertGreater(summary["goldbach.sqlite3"]["rows"], 0)
            with closing(sqlite3.connect(reversed_state / "control-plane" / "platform.sqlite3")) as plat:
                self.assertEqual(plat.execute("SELECT COUNT(*) FROM agent_exchange_entries").fetchone()[0], 1)
                self.assertEqual(plat.execute("SELECT COUNT(*) FROM agent_exchange_mutes").fetchone()[0], 1)
                self.assertEqual(plat.execute("SELECT COUNT(*) FROM control_plane_settings").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
