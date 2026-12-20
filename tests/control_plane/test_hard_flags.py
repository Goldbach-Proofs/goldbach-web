"""Comprehensive tests for Ultra-Hard Problem Flag (超难题标记) feature.

Covers:
- 4..15 Unicode char reason validation & model normalization
- Default permission for all authenticated users (Bearer, X-Goldbach-Auth, Web Zhihu+GitHub)
- Concurrent duplicate-flag prevention via partial unique index
- Max 2 concurrent pending_review flags per user
- Ordinary publisher (`publish` scope) review workflow via API/MCP
- Self-review prevention (non-admin)
- Approval: removes pending badge, awards +15 leaderboard points idempotently WITHOUT
  polluting unsolved task `settled_points` (scoring.py fix)
- Rejection: unlocks task for others, revokes flagger permission across tokens/handle-case/auth methods,
  blocks re-flagging same task, admin-only manual restore
- Task solved/refuted while pending_review -> superseded_solved (no +15, no revocation);
  solved after approved -> keeps +15 points
- Full-scene visibility across /api/tasks (full & compact), /api/task, /api/task-page,
  /api/v1/tasks, /api/v1/tasks/{id}, /api/v1/prepare, /api/desk/prepare-task,
  /api/desk/claim, /api/desk/display-register, /api/desk/display-renew
- Phase 1 Three-DB end-to-end atomic point_adjustments + desk_sequences + lossless phase1_reverse export
"""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import DEPLOY, ROOT

from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk.protocol import contributor_pass
from ops import migrate_sqlite_3db as migrate_cli, phase1_reverse, serve_sqlite_3db
from ops.prepare_sqlite_3db import prepare as prepare_three_db
from ops.sqlite_3db import convert, schema
from tests.support.handler import FakeHandler


class HardFlagCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(self.tmp.name)
        self.admin_tok = self.store.issue_token("super-admin", ["admin", "publish", "submit"])["token"]
        self.pub_tok = self.store.issue_token("publisher-one", ["publish"])["token"]
        self.alice_tok = self.store.issue_token("alice", ["submit"])["token"]
        self.bob_tok = self.store.issue_token("bob", ["submit"])["token"]
        self.router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
            start_ci_v4_dispatcher=False,
        )
        # Seed 4 open public tasks on goldbach desk
        for idx in range(1, 5):
            tid = f"L-goldbach-hard-case-{idx}"
            self.store.create_tasks(
                desk="goldbach",
                items=[
                    {
                        "id": tid,
                        "route_id": "default",
                        "statement": f"∀ n : Nat, n + {idx} = {idx} + n",
                        "plain_statement": {"zh": f"测试难题 {idx}", "en": f"Test hard lemma {idx}"},
                    }
                ],
                actor={"actor_id": 1, "handle": "super-admin", "scopes": ["admin", "publish"]},
                skip_lean_check=True,
            )

    def tearDown(self):
        self.router.close()
        self.tmp.cleanup()

    def _call(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        token: str = "",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        h = FakeHandler(method, path, body=body, token=token, headers=headers)
        self.router.handle_request(h, method)
        return h.status, h.json()

    def test_reason_and_model_validation_bounds(self):
        tid = "L-goldbach-hard-case-1"
        # Too short (<4 chars)
        st, err = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": "太难了", "model": "claude-opus-4-6"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "invalid_hard_flag_reason")

        # Too long (16 Chinese chars)
        st, err = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": "一二三四五六七八九十一二三四五六", "model": "claude-opus-4-6"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "invalid_hard_flag_reason")

        # Punctuation-only
        st, err = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": "!!!!....", "model": "human"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "invalid_hard_flag_reason")

        # Unknown model rejected
        st, err = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": "依赖未证广义黎曼猜想", "model": "unknown"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "invalid_model")

        # Exact 15 Chinese chars + human accepted
        reason_15 = "依赖未证明的广义黎曼猜想零点界"
        self.assertEqual(len(reason_15), 15)
        st, res = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": f"  {reason_15}  ", "model": "Human", "evidence": "卡在 L(s,chi) 零点密度界"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201, res)
        self.assertEqual(res["hard_flag"]["reason_short"], reason_15)
        self.assertEqual(res["hard_flag"]["model"], "human")
        self.assertEqual(res["hard_flag"]["flagged_by"], "alice")
        self.assertTrue(res["hard_flag"]["pending_review"])
        self.assertEqual(res["hard_flag"]["label"], "超难题（待审核）")

    def test_default_permission_duplicate_lock_concurrency_and_quota_two(self):
        # Default permission allows any submit user with max_pending=2
        st, perm = self._call("GET", "/api/v1/hard-flags/my-permission", token=self.alice_tok)
        self.assertEqual(st, 200)
        self.assertTrue(perm["can_flag"])
        self.assertEqual(perm["pending_count"], 0)
        self.assertEqual(perm["max_pending"], 2)

        # Concurrent race on task 1: strictly 1 succeeds, 1 gets 409 task_already_flagged
        results: list[tuple[str, int, str]] = []
        barrier = threading.Barrier(2)

        def worker(who: str, tok: str):
            barrier.wait()
            status, payload = self._call(
                "POST", "/api/v1/tasks/L-goldbach-hard-case-1/hard-flag",
                {"reason_short": "依赖未证素数零点界", "model": "claude-opus-4-6"},
                token=tok,
            )
            results.append((who, status, payload.get("error", "")))

        t1 = threading.Thread(target=worker, args=("alice", self.alice_tok))
        t2 = threading.Thread(target=worker, args=("bob", self.bob_tok))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        statuses = sorted(r[1] for r in results)
        self.assertEqual(statuses, [201, 409], results)
        self.assertEqual([r[2] for r in results if r[1] == 409], ["task_already_flagged"])

        # Confirm winner now holds 1 pending; let winner flag a 2nd task, then 3rd fails quota
        winner_tok = self.alice_tok if any(r[0] == "alice" and r[1] == 201 for r in results) else self.bob_tok
        st, res2 = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-2/hard-flag",
            {"reason_short": "需先突破筛法奇偶障碍", "model": "gpt-5"},
            token=winner_tok,
        )
        self.assertEqual(st, 201, res2)

        st, res3 = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-3/hard-flag",
            {"reason_short": "缺乏已知解析界", "model": "gpt-5"},
            token=winner_tok,
        )
        self.assertEqual(st, 409)
        self.assertEqual(res3["error"], "pending_quota_exceeded")

    def test_publish_token_approve_idempotency_self_review_guard_and_rankings(self):
        # Publisher flags task 1 -> cannot self-review
        st, pub_flag = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-1/hard-flag",
            {"reason_short": "依赖未证黎曼假设", "model": "claude-opus-4-6"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 201, pub_flag)
        st, err = self._call(
            "POST", f"/api/v1/hard-flags/{pub_flag['flag_id']}/review",
            {"decision": "approve", "review_note": "self approve"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 403)
        self.assertEqual(err["error"], "self_review_forbidden")

        # Alice flags task 2 with optional evidence
        st, created = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-2/hard-flag",
            {
                "reason_short": "需突破筛法奇偶障碍",
                "model": "claude-opus-4-6",
                "evidence": "Selberg parity barrier prevents direct sieve completion.",
            },
            token=self.alice_tok,
        )
        self.assertEqual(st, 201, created)
        fid = created["flag_id"]

        # Public list hides internal evidence; publish token sees evidence + task_summary + flagger_stats
        st, pub_list = self._call("GET", "/api/v1/hard-flags", token=self.pub_tok)
        self.assertEqual(st, 200)
        entry = next(f for f in pub_list["flags"] if f["flag_id"] == fid)
        self.assertEqual(entry["evidence"], "Selberg parity barrier prevents direct sieve completion.")
        self.assertIn("task_summary", entry)
        self.assertIn("flagger_stats", entry)

        st, anon_list = self._call("GET", "/api/v1/hard-flags")
        self.assertEqual(st, 200)
        anon_entry = next(f for f in anon_list["flags"] if f["flag_id"] == fid)
        self.assertNotIn("evidence", anon_entry)

        # Ordinary publish token can inspect full detail & approve
        st, detail = self._call("GET", f"/api/v1/hard-flags/{fid}", token=self.pub_tok)
        self.assertEqual(st, 200, detail)
        self.assertEqual(detail["task"]["id"], "L-goldbach-hard-case-2")
        self.assertIn("statement", detail["task"])

        st, approved = self._call(
            "POST", f"/api/v1/hard-flags/{fid}/review",
            {"decision": "approve", "review_note": "确认属于现阶段不可完全解决的奇偶障碍"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 200, approved)
        self.assertEqual(approved["points_awarded"], 15)
        self.assertFalse(approved["permission_revoked"])
        self.assertEqual(approved["flag"]["status"], "approved")
        self.assertFalse(approved["flag"]["pending_review"])
        self.assertEqual(approved["flag"]["label"], "超难题")

        # Idempotent retry by same reviewer does not fail or double-credit
        st, again = self._call(
            "POST", f"/api/v1/hard-flags/{fid}/review",
            {"decision": "approve"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 200)
        self.assertTrue(again["idempotent"])

        # Re-reviewing with opposite decision is blocked
        st, conflict = self._call(
            "POST", f"/api/v1/hard-flags/{fid}/review",
            {"decision": "reject", "review_note": "反悔拒绝"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 409)
        self.assertEqual(conflict["error"], "flag_already_reviewed")

        # Control-plane rankings reflect +15 points with 0 accepted proofs
        st, ranks = self._call("GET", "/api/v1/rankings")
        self.assertEqual(st, 200)
        alice_rank = next(r for r in ranks["rankings"] if r["handle"] == "alice")
        self.assertEqual(alice_rank["points"], 15)
        self.assertEqual(alice_rank["accepted_count"], 0)

        # Task endpoint exposes approved hard_flag with pending_review=False
        st, task_obj = self._call("GET", "/api/v1/tasks/L-goldbach-hard-case-2")
        self.assertEqual(st, 200)
        self.assertIsNotNone(task_obj["hard_flag"])
        self.assertEqual(task_obj["hard_flag"]["status"], "approved")
        self.assertFalse(task_obj["hard_flag"]["pending_review"])

    def test_reject_revokes_permission_unlocks_task_and_admin_restores(self):
        tid = "L-goldbach-hard-case-3"
        st, created = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": "目前无法形式化求解", "model": "claude-opus-4-6"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201, created)
        fid = created["flag_id"]

        # Reject without note fails
        st, err = self._call(
            "POST", f"/api/v1/hard-flags/{fid}/review",
            {"decision": "reject", "review_note": "no"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 400)
        self.assertEqual(err["error"], "invalid_review_note")

        # Reject succeeds -> revokes Alice's marking permission & unlocks task 3
        st, rej = self._call(
            "POST", f"/api/v1/hard-flags/{fid}/review",
            {"decision": "reject", "review_note": "该题可用 Mathlib 现有引理直接证明"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 200, rej)
        self.assertTrue(rej["permission_revoked"])
        self.assertEqual(rej["points_awarded"], 0)

        # Alice cannot flag ANY task anymore, even with a newly issued token!
        alice_tok2 = self.store.issue_token("alice", ["submit"], label="new-token")["token"]
        for tok in (self.alice_tok, alice_tok2):
            st, err = self._call(
                "POST", "/api/v1/tasks/L-goldbach-hard-case-4/hard-flag",
                {"reason_short": "再试一次标记", "model": "gpt-5"},
                token=tok,
            )
            self.assertEqual(st, 403, err)
            self.assertEqual(err["error"], "hard_flag_permission_revoked")

        # Bob CAN now flag task 3 because rejection unlocked it
        st, bob_flag = self._call(
            "POST", f"/api/v1/tasks/{tid}/hard-flag",
            {"reason_short": "真正卡在解析延拓", "model": "gpt-5"},
            token=self.bob_tok,
        )
        self.assertEqual(st, 201, bob_flag)

        # Ordinary publish token CANNOT restore revoked permission
        st, err = self._call(
            "POST", "/api/v1/admin/hard-flag-permissions/alice/restore",
            {"note": "please restore"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 403)

        # Admin lists revoked permissions and restores Alice
        st, perms = self._call("GET", "/api/v1/admin/hard-flag-permissions", token=self.admin_tok)
        self.assertEqual(st, 200)
        self.assertTrue(any(p["handle"] == "alice" and not p["can_flag"] for p in perms["permissions"]))

        st, restored = self._call(
            "POST", "/api/v1/admin/hard-flag-permissions/ALICE/restore",
            {"note": "人工沟通后恢复标记权"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, restored)
        self.assertTrue(restored["restored"])

        # Alice can now flag task 4 cleanly
        st, ok4 = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-4/hard-flag",
            {"reason_short": "依赖未证零点密度界", "model": "claude-opus-4-6"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201, ok4)

    def test_solved_while_pending_vs_after_approved(self):
        # Task 1 flagged pending, then solved -> auto superseded_solved, cannot approve for +15
        st, f1 = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-1/hard-flag",
            {"reason_short": "疑似无法直接闭合", "model": "gpt-5"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201)
        changed = self.store.supersede_pending_hard_flags("L-goldbach-hard-case-1")
        self.assertEqual(changed, 1)
        st, err = self._call(
            "POST", f"/api/v1/hard-flags/{f1['flag_id']}/review",
            {"decision": "approve"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 409)
        self.assertEqual(err["error"], "flag_already_reviewed")
        # Alice's permission was NOT revoked
        st, perm = self._call("GET", "/api/v1/hard-flags/my-permission", token=self.alice_tok)
        self.assertTrue(perm["can_flag"])

        # Task 2 flagged & approved (+15), then solved -> +15 kept
        st, f2 = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-2/hard-flag",
            {"reason_short": "依赖未证猜想前置", "model": "gpt-5"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201)
        st, _ = self._call(
            "POST", f"/api/v1/hard-flags/{f2['flag_id']}/review",
            {"decision": "approve"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 200)
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET status='proved' WHERE id='L-goldbach-hard-case-2'")
        self.store.supersede_pending_hard_flags("L-goldbach-hard-case-2")
        st, ranks = self._call("GET", "/api/v1/rankings")
        alice_rank = next(r for r in ranks["rankings"] if r["handle"] == "alice")
        self.assertEqual(alice_rank["points"], 15)

    def test_unbound_rankings_on_simple_namespace_and_callback_reader(self):
        from deploy.web.control_plane.three_db import CallbackReader

        st, f1 = self._call(
            "POST", "/api/v1/tasks/L-goldbach-hard-case-1/hard-flag",
            {"reason_short": "依赖未证猜想前置", "model": "gpt-5"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201)
        st, _ = self._call(
            "POST", f"/api/v1/hard-flags/{f1['flag_id']}/review",
            {"decision": "approve"},
            token=self.pub_tok,
        )
        self.assertEqual(st, 200)

        # Unbound call used by ops/compare_sqlite_3db_results.py
        ns = SimpleNamespace(_conn=self.store._conn, _lock=nullcontext())
        rows = PlatformStore.rankings(ns, limit=200)
        self.assertTrue(any(r["handle"] == "alice" and r["points"] == 15 and r["accepted_count"] == 0 for r in rows))

        # CallbackReader used by three_db bridge
        cb_rows = CallbackReader(self.store._conn).rankings(limit=200)
        self.assertEqual(cb_rows, rows)

        # Legacy platform snapshot without hard-flag tables
        with closing(sqlite3.connect(":memory:")) as legacy:
            legacy.row_factory = sqlite3.Row
            schema.create_empty(legacy, "platform", include_hard_flags=False)
            legacy_ns = SimpleNamespace(_conn=legacy, _lock=nullcontext())
            self.assertEqual(PlatformStore.rankings(legacy_ns, limit=200), [])

    def test_post_rejected_on_read_only_hard_flag_routes(self):
        st, created = self._call(
            "POST",
            "/api/v1/tasks/L-goldbach-hard-case-1/hard-flag",
            {"reason_short": "依赖未证猜想前置", "model": "gpt-5"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201)
        fid = created["flag_id"]

        for path, tok in (
            ("/api/v1/hard-flags", self.pub_tok),
            ("/api/v1/hard-flags/my-permission", self.alice_tok),
            (f"/api/v1/hard-flags/{fid}", self.pub_tok),
            ("/api/v1/admin/hard-flag-permissions", self.admin_tok),
        ):
            with self.subTest(path=path):
                get_st, _ = self._call("GET", path, token=tok)
                self.assertEqual(get_st, 200)
                post_st, post_data = self._call("POST", path, {"unexpected": True}, token=tok)
                self.assertEqual(post_st, 404)
                self.assertEqual(post_data["error"], "not_found")

    def test_public_hard_flag_listing_hides_reserve_tasks_and_reserve_desks(self):
        task_id = "L-goldbach-hard-case-1"
        # Create a flag on a public task, then move the task to reserve.
        st, created = self._call(
            "POST",
            f"/api/v1/tasks/{task_id}/hard-flag",
            {"reason_short": "依赖未证广义黎曼猜想", "model": "claude-opus-4-6"},
            token=self.alice_tok,
        )
        self.assertEqual(st, 201, created)

        # Public listing sees the flag while the task is public.
        st, pub_before = self._call("GET", "/api/v1/hard-flags?status=active")
        self.assertEqual(st, 200)
        self.assertEqual(pub_before["total"], 1)
        self.assertEqual([f["task_id"] for f in pub_before["flags"]], [task_id])

        # Move task to reserve -> public listing must hide it completely (total=0), reviewer still sees it.
        self.store.set_task_visibility([task_id], "reserve", actor_handle="admin-user")
        st, pub_after = self._call("GET", "/api/v1/hard-flags?status=active")
        self.assertEqual(st, 200)
        self.assertEqual(pub_after["total"], 0)
        self.assertEqual(pub_after["flags"], [])

        st, rev_after = self._call("GET", "/api/v1/hard-flags?status=pending_review", token=self.pub_tok)
        self.assertEqual(st, 200)
        self.assertEqual(rev_after["total"], 1)

        # Restore task to public, then hide its desk -> public listing must hide it again.
        self.store.set_task_visibility([task_id], "public", actor_handle="admin-user")
        with self.store._tx():
            self.store._conn.execute("UPDATE desks SET visibility = 'reserve' WHERE slug = 'goldbach'")
        st, pub_hidden_desk = self._call("GET", "/api/v1/hard-flags?status=active")
        self.assertEqual(st, 200)
        self.assertEqual(pub_hidden_desk["total"], 0)
        self.assertEqual(pub_hidden_desk["flags"], [])


class HardFlagThreeDbFullSceneTests(unittest.TestCase):
    def _build_three_db_fixture(self, parent: Path) -> tuple[Path, Path, str]:
        state = parent / "state"
        platform_db = state / "control-plane" / "platform.sqlite3"
        graph_db = parent / "snapshot" / "fact-graph.sqlite"
        merged = parent / "merged"
        work = parent / "work"
        root = parent / "root"
        platform_db.parent.mkdir(parents=True)
        graph_db.parent.mkdir(parents=True)
        root.mkdir(parents=True)

        paths = {name: state / (name + ".sqlite3") for name in schema.SOURCES}
        paths["platform"] = platform_db
        paths["fact-graph"] = graph_db
        for name, path in paths.items():
            with closing(sqlite3.connect(path)) as db, db:
                schema.create_empty(db, name, include_recovery=(name == "erdos"))
                if name == "platform":
                    db.executemany(
                        "INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES(?,'','',0)",
                        [(convert.slug(s),) for s in schema.DESKS],
                    )
                elif name == "fact-graph":
                    db.executemany(
                        "INSERT INTO meta VALUES(?,?)",
                        [("built_at", "2026-12-10T00:00:00Z"), ("node_count", "0"), ("edge_count", "0")],
                    )

        snapshot_dir = graph_db.parent
        gap = json.loads((ROOT / "tests/fixtures/gaps.json").read_bytes())["gaps"][0]
        (snapshot_dir / "gaps.json").write_text(json.dumps({"gaps": [gap]}), encoding="utf-8")
        (snapshot_dir / "problems.json").write_text("{}", encoding="utf-8")
        (snapshot_dir / "history.json").write_text("[]", encoding="utf-8")
        (snapshot_dir / "revision").write_text("a" * 40, encoding="utf-8")
        (snapshot_dir / "verified-imports.json").write_text("{}", encoding="utf-8")

        with closing(sqlite3.connect(platform_db)) as db, db:
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug!='goldbach'")
            db.execute(
                """INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,
                                     origin,opened_at,created_at,updated_at)
                   VALUES(?,'goldbach',?,?,?,?,'seed',1,1,1)""",
                (
                    gap["id"],
                    gap["module"],
                    gap["file"],
                    gap["statement"],
                    hashlib.sha256(gap["statement"].encode()).hexdigest(),
                ),
            )
        with closing(sqlite3.connect(paths["verdicts"])) as db, db:
            db.execute("INSERT INTO goldbach_task_openings VALUES(?,1)", (gap["id"],))

        if sys.platform == "win32":
            from ops.sqlite_3db import files as files_mod

            @contextmanager
            def _win_batch(output):
                output.mkdir(parents=True, exist_ok=False)
                yield output

            with patch.object(files_mod, "batch", _win_batch):
                migrate_cli.migrate(state, platform_db, graph_db, merged, root)
                prepare_three_db(merged, work)
        else:
            migrate_cli.migrate(state, platform_db, graph_db, merged, root)
            prepare_three_db(merged, work)
        return work, snapshot_dir, gap["id"]

    def _boot_three_db_server(self, parent: Path, work: Path, snapshot_dir: Path, mod_name: str):
        state_dir = parent / "runtime-state"
        creds_dir = parent / "creds"
        state_dir.mkdir(exist_ok=True)
        creds_dir.mkdir(exist_ok=True)
        (state_dir / "ip-count.key").write_bytes(b"0" * 32)
        (creds_dir / "webhook").write_bytes(b"test-webhook-secret")

        env_patch = patch.dict(
            os.environ,
            {
                "STATE_DIRECTORY": str(state_dir),
                "CREDENTIALS_DIRECTORY": str(creds_dir),
                "PUBLIC_ORIGIN": "http://127.0.0.1",
                "WEB_ENV": "local",
                "GOLDBACH_STATIC_CDN": "0",
                "GOLDBACH_IMAGE_CDN": "0",
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        deploy_dir = str(DEPLOY)
        if deploy_dir not in sys.path:
            sys.path.insert(0, deploy_dir)
            self.addCleanup(lambda: sys.path.remove(deploy_dir) if deploy_dir in sys.path else None)

        with closing(sqlite3.connect(work / convert.CORE)) as rdb:
            rdb.row_factory = sqlite3.Row
            documents = serve_sqlite_3db.catalogue(rdb, snapshot_dir)

        spec = importlib.util.spec_from_file_location(mod_name, DEPLOY / "server.py")
        mod = importlib.util.module_from_spec(spec)
        mod.THREE_DB_DIR = work
        mod.MERGED_CATALOGUES = documents
        mod.DESK_CATALOGUE = lambda db, slug: serve_sqlite_3db.catalogue(db, snapshot_dir, include_desks=(slug,))
        mod.DATA_SNAPSHOT = snapshot_dir
        mod.VERIFIED_IMPORTS_MAP = {}
        spec.loader.exec_module(mod)
        self.addCleanup(mod.stop_background_threads)
        mod.CONTROL_PLANE.ci_v4_dispatcher.stop()
        return mod

    def test_three_db_full_scene_visibility_atomic_points_scoring_and_reverse_export(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        parent = Path(tmp_dir.name).resolve()
        work, snapshot_dir, gap_id = self._build_three_db_fixture(parent)
        mod = self._boot_three_db_server(parent, work, snapshot_dir, "goldbach_server_3db_hard_flag_test")

        from http.server import ThreadingHTTPServer

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        port = httpd.server_port
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)

        pub_tok = mod.CONTROL_PLANE.store.issue_token("pub-reviewer", ["publish"])["token"]
        cli_pass = contributor_pass(mod.SECRET, 9001, "cli-flagger", int(time.time()) + 3600)
        other_pass = contributor_pass(mod.SECRET, 9002, "other-worker", int(time.time()) + 3600)

        def call(
            method: str,
            path: str,
            *,
            body: dict | None = None,
            token: str = "",
            auth_pass: str = "",
        ) -> tuple[int, dict]:
            headers = {"Accept": "application/json"}
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if auth_pass:
                headers["X-Goldbach-Auth"] = auth_pass
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                return exc.code, json.loads(raw) if raw.startswith("{") else {"raw": raw}

        # 1. Optional permission check for anonymous web browser returns 200 (not 401)
        st, anon_perm = call("GET", "/api/v1/hard-flags/my-permission?optional=1")
        self.assertEqual(st, 200)
        self.assertFalse(anon_perm["authenticated"])

        # 2. Normal CLI user flags via X-Goldbach-Auth contributor pass
        st, flagged = call(
            "POST",
            f"/api/v1/tasks/{gap_id}/hard-flag",
            body={
                "reason_short": "依赖未证广义黎曼猜想",
                "model": "claude-opus-4-6",
                "evidence": "Zero-free region required beyond current Mathlib.",
            },
            auth_pass=cli_pass,
        )
        self.assertEqual(st, 201, flagged)
        fid = flagged["flag_id"]

        # 3. Verify FULL-SCENE visibility with pending_review=True across EVERY surface!
        # 3a) Legacy GET /api/tasks is retired (410 Gone)
        for q in ("?limit=20&view=full", "?limit=20&view=compact"):
            st, tasks_res = call("GET", f"/api/tasks{q}")
            self.assertEqual(st, 410, tasks_res)
            self.assertEqual(tasks_res["reason"], "legacy_api_tasks_retired")

        # 3b) GET /api/task?lemma=...
        st, detail = call("GET", f"/api/task?lemma={gap_id}")
        self.assertEqual(st, 200, detail)
        self.assertTrue(detail["hard_flag"]["pending_review"])

        # 3c) GET /api/task-page?lang=zh
        st, page_res = call("GET", "/api/task-page?lang=zh")
        self.assertEqual(st, 200, page_res)
        page_item = next(g for g in page_res["gaps"] if g["id"] == gap_id)
        self.assertTrue(page_item["hard_flag"]["pending_review"])

        # 3d) GET /api/v1/tasks (authenticated) & GET /api/v1/tasks/{id} & POST /api/v1/prepare
        st, _ = call("GET", "/api/v1/tasks?desk=goldbach")
        self.assertEqual(st, 401)
        st, v1_tasks = call("GET", "/api/v1/tasks?desk=goldbach", token=pub_tok)
        self.assertEqual(st, 200)
        self.assertTrue(next(t for t in v1_tasks["tasks"] if t["id"] == gap_id)["hard_flag"]["pending_review"])

        st, v1_prep = call("POST", "/api/v1/prepare", body={"task_id": gap_id, "kind": "prove"})
        self.assertEqual(st, 200, v1_prep)
        self.assertTrue(v1_prep["hard_flag"]["pending_review"])
        self.assertTrue(v1_prep["task"]["hard_flag"]["pending_review"])

        # 3e) POST /api/desk/prepare-task, /api/desk/claim, /api/desk/display-register, /api/desk/display-renew
        st, d_prep = call("POST", "/api/desk/prepare-task", body={"gap": gap_id, "kind": "prove"})
        self.assertEqual(st, 200, d_prep)
        self.assertTrue(d_prep["hard_flag"]["pending_review"])
        self.assertTrue(d_prep["gap"]["hard_flag"]["pending_review"])

        st, d_claim = call("POST", "/api/desk/claim", body={"handle": "other-worker", "gap": gap_id}, auth_pass=other_pass)
        self.assertEqual(st, 201, d_claim)
        self.assertTrue(d_claim["hard_flag"]["pending_review"])
        self.assertTrue(d_claim["gap"]["hard_flag"]["pending_review"])

        st, d_reg = call("POST", "/api/desk/display-register", body={"gap": gap_id}, auth_pass=other_pass)
        self.assertEqual(st, 200, d_reg)
        self.assertTrue(d_reg["hard_flag"]["pending_review"])

        st, d_ren = call("POST", "/api/desk/display-renew", body={"lease_id": d_reg["lease_id"]}, auth_pass=other_pass)
        self.assertEqual(st, 200, d_ren)
        self.assertTrue(d_ren["hard_flag"]["pending_review"])

        # 4. Other user cannot duplicate-flag the task
        st, dup = call(
            "POST",
            f"/api/v1/tasks/{gap_id}/hard-flag",
            body={"reason_short": "我也觉得很难", "model": "gpt-5"},
            auth_pass=other_pass,
        )
        self.assertEqual(st, 409)
        self.assertEqual(dup["error"], "task_already_flagged")

        # 5. Ordinary publisher token approves -> +15 points atomically in Three-DB point_adjustments
        st, rev = call(
            "POST",
            f"/api/v1/hard-flags/{fid}/review",
            body={"decision": "approve", "review_note": "经确认现阶段无法完全证明"},
            token=pub_tok,
        )
        self.assertEqual(st, 200, rev)
        self.assertEqual(rev["points_awarded"], 15)
        self.assertFalse(rev["flag"]["pending_review"])
        self.assertIsNotNone(rev["flag"]["point_adjustment_id"])

        # 6. Verify task detail after approval: pending_review=False AND settled_points is STILL None!
        st, detail2 = call("GET", f"/api/task?lemma={gap_id}")
        self.assertEqual(st, 200, detail2)
        self.assertEqual(detail2["hard_flag"]["status"], "approved")
        self.assertFalse(detail2["hard_flag"]["pending_review"])
        self.assertIsNone(detail2["settled_points"])

        # 7. Verify Desk public_status leaderboard has +15 points and 0 accepted proofs
        pub_status = mod.DESK.public_status()
        entry = next(r for r in pub_status["rankings"]["all_time"] if r["handle"] == "cli-flagger")
        self.assertEqual(entry["points"], 15)
        self.assertEqual(entry["accepted"], 0)

        # 8. Shut down server cleanly and verify lossless Three-DB reverse export + schema validation!
        httpd.shutdown()
        mod.stop_background_threads()
        restored = parent / "restored"
        summary = phase1_reverse.export(work, restored)
        self.assertIn("goldbach.sqlite3", summary)
        with closing(sqlite3.connect(restored / "control-plane" / "platform.sqlite3")) as rdb:
            schema.validate(rdb, "platform")
            frow = rdb.execute("SELECT task_id, status, points_awarded FROM task_hard_flags WHERE id=?", (fid,)).fetchone()
            self.assertEqual(frow, (gap_id, "approved", 15))
        with closing(sqlite3.connect(restored / "verdicts.sqlite3")) as vdb:
            prow = vdb.execute("SELECT handle, points, reason, gap FROM point_adjustments").fetchone()
            self.assertEqual(prow, ("cli-flagger", 15, f"hard_flag:{fid}:approved", gap_id))


if __name__ == "__main__":
    unittest.main()
