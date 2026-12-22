"""Tests for publish-scoped dynamic research desk launching, live mounting, and three-db compatibility."""

from __future__ import annotations

from contextlib import closing
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import DEPLOY, ROOT

from deploy.web.control_plane import policy
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from ops import migrate_sqlite_3db as migrate_cli, phase1_reverse, serve_sqlite_3db
from ops.prepare_sqlite_3db import prepare as prepare_three_db
from ops.sqlite_3db import convert, schema
from tests.support.handler import FakeHandler


def _sample_desk(**overrides):
    doc = {
        "slug": "collatz-lab",
        "title_zh": "考拉兹研究台",
        "title_en": "Collatz Research Desk",
        "question_zh": "每个正整数在 3n+1 迭代下是否最终到达 1？",
        "question_en": "Does every positive integer eventually reach 1 under the 3n+1 map?",
        "summary_zh": "围绕停时、密度界与局部轨道开展 Lean 4 协作证明。",
        "summary_en": "Collaborative Lean 4 formalization on stopping times and density bounds.",
        "formula": "T(n) = n/2 or 3n+1",
        "visibility": "reserve",
        "routes": [
            {
                "id": "stopping-time",
                "title_zh": "停时估计",
                "title_en": "Stopping Time Estimates",
                "description_zh": "几乎所有正整数的有限停时界。",
                "description_en": "Finite stopping-time bounds for almost all integers.",
            }
        ],
    }
    doc.update(overrides)
    return doc


class DynamicDeskGovernanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PlatformStore(self.tmp.name)
        self.admin_tok = self.store.issue_token("super-admin", ["admin", "publish", "submit"])["token"]
        self.publish_tok = self.store.issue_token("desk-publisher", ["publish"])["token"]
        self.submit_tok = self.store.issue_token("plain-submitter", ["submit"])["token"]
        self.router = ControlPlane(
            self.store,
            public_origin="https://www.goldbach.tech",
            cli_path=Path(self.tmp.name) / "gb.py",
            start_ci_v4_dispatcher=False,
        )

    def tearDown(self):
        self.router.close()
        self.tmp.cleanup()

    def _call(self, method: str, path: str, body: dict | None = None, token: str = "") -> tuple[int, dict]:
        h = FakeHandler(method, path, body=body, token=token)
        self.router.handle_request(h, method)
        return h.status, h.json()

    def test_desk_totals_keep_private_counts_out_of_public_lists(self):
        with self.store._tx():
            db = self.store._conn
            db.executemany("INSERT INTO desks(slug,title_zh,title_en,visibility,created_at) VALUES(?, '', '', ?, 1)",
                           [("a-public", "public"), ("a-empty", "reserve"), ("a-gone", "deleted")])
            db.executemany("""
                INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,status,visibility,
                                  opened_at,created_at,updated_at)
                VALUES(?,'a-public',?,?,'test','test',?,?,0,0,0)
            """, [(f"test-{i}", f"Test{i}", f"file-{i}", state, visibility)
                  for i, (state, visibility) in enumerate([
                      ("open", "public"), ("proved", "public"), ("refuted", "public"),
                      ("open", "reserve"), ("proved", "reserve"), ("open", "deleted"),
                  ])])

        def desks(token=""):
            status, result = self._call("GET", "/api/v1/desks?include_hidden=1", token=token)
            self.assertEqual(status, 200)
            return {d["slug"]: d for d in result["desks"]}

        for token in ("", self.submit_tok):
            rows = desks(token)
            self.assertNotIn("a-empty", rows)
            self.assertNotIn("a-gone", rows)
            public = rows["a-public"]
            self.assertNotIn("reserve_tasks", public)
            self.assertEqual((public["open_tasks"], public["proved_tasks"], public["total_tasks"]), (1, 1, 3))
        for token in (self.publish_tok, self.admin_tok):
            rows = desks(token)
            self.assertEqual("a-gone" in rows, token == self.admin_tok)
            keys = ("open_tasks", "proved_tasks", "reserve_tasks", "total_tasks")
            self.assertEqual([rows["a-public"][k] for k in keys], [1, 1, 2, 6])
            self.assertEqual([rows["a-empty"][k] for k in keys], [0, 0, 0, 0])

    def test_publish_token_can_dry_run_create_update_and_promote_dynamic_desk(self):
        # Submit-only token is rejected
        st, _ = self._call("POST", "/api/v1/desks", _sample_desk(), token=self.submit_tok)
        self.assertEqual(st, 403)

        # Dry-run succeeds without persisting
        st, dry = self._call("POST", "/api/v1/desks?dry_run=1", _sample_desk(), token=self.publish_tok)
        self.assertEqual(st, 200, dry)
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["ok"])
        st, _ = self._call("GET", "/api/v1/desks/collatz-lab", token=self.publish_tok)
        self.assertEqual(st, 404)

        # Create reserve desk + initial route using publish token
        st, created = self._call("POST", "/api/v1/desks", _sample_desk(), token=self.publish_tok)
        self.assertEqual(st, 201, created)
        self.assertEqual(created["slug"], "collatz-lab")
        self.assertEqual(created["visibility"], "reserve")
        self.assertEqual(created["origin"], "dynamic")
        self.assertEqual(created["created_by"], "desk-publisher")
        self.assertEqual([r["id"] for r in created["routes"]], ["stopping-time"])

        # Reserve desk hidden from anonymous, visible to publish token
        st, _ = self._call("GET", "/api/v1/desks/collatz-lab")
        self.assertEqual(st, 404)
        st, anon_list = self._call("GET", "/api/v1/desks")
        self.assertNotIn("collatz-lab", [d["slug"] for d in anon_list["desks"]])
        st, pub_detail = self._call("GET", "/api/v1/desks/collatz-lab", token=self.publish_tok)
        self.assertEqual(st, 200, pub_detail)
        self.assertEqual(pub_detail["formula"], "T(n) = n/2 or 3n+1")

        # Duplicate desk rejected with 409
        st, dup = self._call("POST", "/api/v1/desks", _sample_desk(), token=self.publish_tok)
        self.assertEqual(st, 409, dup)

        # Publish token can publish tasks directly onto the newly created reserve desk
        st, task_res = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "collatz-lab",
                "id": "L-collatz-lab-base",
                "route_id": "stopping-time",
                "statement": "∀ n : Nat, n = n",
                "plain_statement": {"zh": "基础恒等式", "en": "Base identity"},
            },
            token=self.publish_tok,
        )
        self.assertEqual(st, 202, task_res)

        # Publish token can edit dynamic desk metadata & promote reserve -> public
        st, updated = self._call(
            "PATCH",
            "/api/v1/desks/collatz-lab",
            {
                "formula": "n -> n/2 | 3n+1",
                "materials": [{"zh": "陶哲轩论文", "en": "Tao paper", "url": "https://arxiv.org/abs/1909.03562"}],
            },
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, updated)
        self.assertEqual(updated["formula"], "n -> n/2 | 3n+1")
        self.assertEqual(len(updated["materials"]), 1)

        st, promoted = self._call(
            "POST",
            "/api/v1/desks/collatz-lab/visibility",
            {"visibility": "public", "reason": "initial launch"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, promoted)
        self.assertEqual(promoted["visibility"], "public")

        # Now visible anonymously
        st, anon_detail = self._call("GET", "/api/v1/desks/collatz-lab")
        self.assertEqual(st, 200, anon_detail)
        self.assertEqual(anon_detail["visibility"], "public")

        # Publish token CANNOT delete dynamic desk or mutate seed desks
        st, _ = self._call(
            "POST",
            "/api/v1/desks/collatz-lab/visibility",
            {"visibility": "deleted"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 403)
        st, _ = self._call("DELETE", "/api/v1/desks/collatz-lab", {}, token=self.publish_tok)
        self.assertEqual(st, 403)
        st, _ = self._call("PATCH", "/api/v1/desks/goldbach", {"title_zh": "篡改"}, token=self.publish_tok)
        self.assertEqual(st, 403)
        st, _ = self._call("POST", "/api/v1/desks/erdos/visibility", {"visibility": "reserve"}, token=self.publish_tok)
        self.assertEqual(st, 403)

        # Admin can PATCH visibility on seed desks even when DB title_zh/title_en are empty strings
        with self.store._lock:
            self.store._conn.execute("UPDATE desks SET title_zh = '', title_en = '' WHERE slug = 'erdos'")
            self.store._conn.commit()
        st, patched_seed = self._call(
            "PATCH",
            "/api/v1/desks/erdos",
            {"visibility": "reserve"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, patched_seed)
        self.assertEqual(patched_seed["visibility"], "reserve")

        # Soft-deleted dynamic desk cannot be resurrected by non-admin publish token
        st, _ = self._call(
            "POST",
            "/api/v1/desks/collatz-lab/visibility",
            {"visibility": "deleted"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200)
        st, _ = self._call(
            "POST",
            "/api/v1/desks/collatz-lab/visibility",
            {"visibility": "public"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 409)

    def test_validation_rejects_bad_slugs_materials_and_route_feeds(self):
        for bad_slug in ("goldbach", "platform", "verdicts", "cuts", "BadUpper", "with-2-digit", "a" * 33):
            st, _ = self._call("POST", "/api/v1/desks", _sample_desk(slug=bad_slug), token=self.publish_tok)
            self.assertEqual(st, 400, f"expected 400 for slug {bad_slug!r}, got {st}")

        for bad_url in ("javascript:alert(1)", "http://", "https://", "https://example.com/has space"):
            st, _ = self._call(
                "POST",
                "/api/v1/desks",
                _sample_desk(materials=[{"zh": "坏链接", "en": "Bad", "url": bad_url}]),
                token=self.publish_tok,
            )
            self.assertEqual(st, 400, f"expected 400 for url {bad_url!r}, got {st}")

        # Self-cycle in routes[].feeds rejected
        st, _ = self._call(
            "POST",
            "/api/v1/desks",
            _sample_desk(
                routes=[{"id": "r1", "title_zh": "路线1", "title_en": "R1", "feeds": ["r1"]}]
            ),
            token=self.publish_tok,
        )
        self.assertEqual(st, 400)

        # Multi-node cycle in routes[].feeds rejected
        st, err = self._call(
            "POST",
            "/api/v1/desks",
            _sample_desk(
                routes=[
                    {"id": "r1", "title_zh": "路线1", "title_en": "R1", "feeds": ["r2"]},
                    {"id": "r2", "title_zh": "路线2", "title_en": "R2", "feeds": ["r1"]},
                ]
            ),
            token=self.publish_tok,
        )
        self.assertEqual(st, 400, err)

        # Duplicate acyclic feeds are deduplicated cleanly
        st, created = self._call(
            "POST",
            "/api/v1/desks",
            _sample_desk(
                slug="acyclic-lab",
                routes=[
                    {"id": "r1", "title_zh": "路线1", "title_en": "R1", "feeds": ["r2", "r2"]},
                    {"id": "r2", "title_zh": "路线2", "title_en": "R2", "feeds": []},
                ],
            ),
            token=self.publish_tok,
        )
        self.assertEqual(st, 201, created)
        feeds_by_id = {r["id"]: r["feeds"] for r in created["routes"]}
        self.assertEqual(feeds_by_id["r1"], ["r2"])

    def test_dynamic_desk_quota_enforced(self):
        with patch.object(policy, "MAX_DYNAMIC_DESKS", 2):
            for slug in ("alpha-lab", "beta-lab"):
                st, res = self._call("POST", "/api/v1/desks", _sample_desk(slug=slug), token=self.publish_tok)
                self.assertEqual(st, 201, res)

            # Both dry_run and real POST reject when quota is reached
            st, dry_err = self._call(
                "POST", "/api/v1/desks?dry_run=1", _sample_desk(slug="gamma-lab"), token=self.publish_tok
            )
            self.assertEqual(st, 409, dry_err)
            self.assertEqual(dry_err["error"], "desk_limit_exceeded")

            st, err = self._call("POST", "/api/v1/desks", _sample_desk(slug="gamma-lab"), token=self.publish_tok)
            self.assertEqual(st, 409, err)
            self.assertEqual(err["error"], "desk_limit_exceeded")

            # Soft-deleting one active dynamic desk frees a quota slot
            st, _ = self._call("DELETE", "/api/v1/desks/beta-lab", {}, token=self.admin_tok)
            self.assertEqual(st, 200)
            st, created = self._call("POST", "/api/v1/desks", _sample_desk(slug="gamma-lab"), token=self.publish_tok)
            self.assertEqual(st, 201, created)

    def test_seed_desk_profile_cannot_be_mutated_via_patch(self):
        for payload in (
            {"formula": "x = 1"},
            {"materials": []},
            {"question_zh": "新问题"},
            {"summary_en": "new summary"},
        ):
            st, err = self._call("PATCH", "/api/v1/desks/erdos", payload, token=self.admin_tok)
            self.assertEqual(st, 409, f"expected 409 for {payload}, got {st}: {err}")
            self.assertEqual(err["error"], "immutable_seed_profile")

        # Title-only PATCH by admin on seed desk still works without writing desk_profiles
        st, ok = self._call("PATCH", "/api/v1/desks/erdos", {"title_zh": "埃尔德什研究台"}, token=self.admin_tok)
        self.assertEqual(st, 200, ok)
        with self.store._lock:
            has_profiles = self.store._has_desk_profiles_locked()
            if has_profiles:
                row = self.store._conn.execute("SELECT 1 FROM desk_profiles WHERE slug = 'erdos'").fetchone()
                self.assertIsNone(row)

    def test_reserve_to_public_resets_opened_at_across_desk_and_task_paths(self):
        st, created = self._call(
            "POST", "/api/v1/desks", _sample_desk(slug="oeis-lab", visibility="reserve"), token=self.publish_tok
        )
        self.assertEqual(st, 201, created)

        task_specs = [
            ("L-oeis-lab-open-pub", "public", "∀ n : Nat, n + 0 = n"),
            ("L-oeis-lab-open-res", "reserve", "∀ n : Nat, 0 + n = n"),
            ("L-oeis-lab-closed", "public", "∀ n : Nat, n = n"),
            ("L-oeis-lab-move-me", "public", "∀ n : Nat, n + 1 = Nat.succ n"),
        ]
        for tid, vis, stmt in task_specs:
            st, res = self._call(
                "POST",
                "/api/v1/tasks",
                {
                    "desk": "oeis-lab",
                    "skip_lean_check": True,
                    "id": tid,
                    "visibility": vis,
                    "points_base": 25,
                    "statement": stmt,
                    "plain_statement": {"zh": tid, "en": tid},
                },
                token=self.admin_tok,
            )
            self.assertEqual(st, 201, res)

        st, closed = self._call(
            "POST",
            "/api/v1/tasks/L-oeis-lab-closed/close",
            {"reason": "hold"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, closed)

        stale_ts = int(time.time()) - 7200
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE tasks SET opened_at = ? WHERE desk = 'oeis-lab'",
                (stale_ts,),
            )

        # 1. Moving an open public task from a reserve desk to a public desk resets opened_at
        st, moved = self._call(
            "POST",
            "/api/v1/tasks/L-oeis-lab-move-me/move",
            {"desk": "erdos", "reason": "promote"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, moved)
        self.assertGreaterEqual(moved["opened_at"], stale_ts + 7190)
        self.assertEqual(moved["points"], 25)

        # 2. Promoting the reserve desk to public resets open public tasks only (not reserve or closed tasks)
        st, promoted = self._call(
            "POST",
            "/api/v1/desks/oeis-lab/visibility",
            {"visibility": "public", "reason": "launch"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, promoted)

        t_pub = self.store.get_task("L-oeis-lab-open-pub", can_view_reserve=True)
        t_res = self.store.get_task("L-oeis-lab-open-res", can_view_reserve=True)
        t_cls = self.store.get_task("L-oeis-lab-closed", can_view_reserve=True)
        self.assertGreaterEqual(t_pub["opened_at"], stale_ts + 7190)
        self.assertEqual(t_pub["points"], 25)
        self.assertEqual(t_res["opened_at"], stale_ts)
        self.assertEqual(t_cls["opened_at"], stale_ts)

        # 3. Promoting a reserve task to public via task visibility endpoint resets opened_at
        st, vis_res = self._call(
            "POST",
            "/api/v1/tasks/L-oeis-lab-open-res/visibility",
            {"visibility": "public", "reason": "release"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, vis_res)
        t_res_after = self.store.get_task("L-oeis-lab-open-res", can_view_reserve=True)
        self.assertGreaterEqual(t_res_after["opened_at"], stale_ts + 7190)
        self.assertEqual(t_res_after["points"], 25)

        # 4. Desk reserve -> public via PATCH with metadata (update_desk path) also resets opened_at
        st, _ = self._call(
            "POST",
            "/api/v1/desks/oeis-lab/visibility",
            {"visibility": "reserve", "reason": "pause"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200)
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE tasks SET opened_at = ? WHERE id = 'L-oeis-lab-open-pub'",
                (stale_ts,),
            )
        st, patched = self._call(
            "PATCH",
            "/api/v1/desks/oeis-lab",
            {"visibility": "public", "title_zh": "OEIS 研究台"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, patched)
        t_pub_after = self.store.get_task("L-oeis-lab-open-pub", can_view_reserve=True)
        self.assertGreaterEqual(t_pub_after["opened_at"], stale_ts + 7190)
        self.assertEqual(t_pub_after["points"], 25)

    def test_dynamic_task_challenge_only_create_patch_and_validation(self):
        st, created = self._call(
            "POST", "/api/v1/desks", _sample_desk(slug="oeis-chall", visibility="public"), token=self.publish_tok
        )
        self.assertEqual(st, 201, created)

        # Invalid non-boolean challenge_only rejected on create
        st, bad = self._call(
            "POST",
            "/api/v1/tasks",
            {
                "desk": "oeis-chall",
                "skip_lean_check": True,
                "id": "L-oeis-chall-bad",
                "challenge_only": "yes",
                "statement": "∀ n : Nat, n = n",
                "plain_statement": {"zh": "坏参数", "en": "bad"},
            },
            token=self.admin_tok,
        )
        self.assertEqual(st, 400, bad)
        self.assertEqual(bad["error"], "invalid_challenge_only")

        # Create one challenge_only=True task and one normal task
        for tid, is_chall, stmt in (
            ("L-oeis-chall-hard", True, "∀ n : Nat, n + 0 = n"),
            ("L-oeis-chall-norm", False, "∀ n : Nat, 0 + n = n"),
        ):
            st, res = self._call(
                "POST",
                "/api/v1/tasks",
                {
                    "desk": "oeis-chall",
                    "skip_lean_check": True,
                    "id": tid,
                    "role": "target",
                    "challenge_only": is_chall,
                    "points_base": 450 if is_chall else 20,
                    "statement": stmt,
                    "plain_statement": {"zh": tid, "en": tid},
                },
                token=self.admin_tok,
            )
            self.assertEqual(st, 201, res)

        t_hard = self.store.get_task("L-oeis-chall-hard")
        t_norm = self.store.get_task("L-oeis-chall-norm")
        self.assertIs(t_hard["challenge_only"], True)
        self.assertIs(t_norm["challenge_only"], False)

        # Invalid non-boolean rejected on PATCH
        st, bad_patch = self._call(
            "PATCH",
            "/api/v1/tasks/L-oeis-chall-hard",
            {"challenge_only": 1},
            token=self.admin_tok,
        )
        self.assertEqual(st, 400, bad_patch)
        self.assertEqual(bad_patch["error"], "invalid_challenge_only")

        # PATCH toggles challenge_only False -> True -> False
        st, patched = self._call(
            "PATCH",
            "/api/v1/tasks/L-oeis-chall-hard",
            {"challenge_only": False},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, patched)
        self.assertIs(patched["challenge_only"], False)

        st, patched2 = self._call(
            "PATCH",
            "/api/v1/tasks/L-oeis-chall-norm",
            {"challenge_only": True},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, patched2)
        self.assertIs(patched2["challenge_only"], True)


class DynamicDeskThreeDbAndReverseTests(unittest.TestCase):
    """Verify dynamic desk creation under real three-db workspace + catalogue reload + lossless reverse export."""

    def _build_three_db_fixture(self, parent: Path) -> tuple[Path, Path, Path]:
        root = parent / "backup_snap"
        state = root / "state"
        platform_db = state / "control-plane" / "platform.sqlite3"
        graph_db = root / "content" / "current" / "fact-graph.sqlite"
        merged = parent / "merged"
        work = parent / "work"

        paths = {s: state / (s + ".sqlite3") for s in schema.SOURCES}
        paths.update({"platform": platform_db, "fact-graph": graph_db})
        for name, path in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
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

        migrate_cli.migrate(state, platform_db, graph_db, merged, root)
        prepare_three_db(merged, work)
        return work, snapshot_dir, root

    def test_site_rankings_across_desks(self):
        from deploy.desk import Desk
        from deploy.web.desk.wallet import raw_core

        with tempfile.TemporaryDirectory() as tmp:
            work, snapshot, _ = self._build_three_db_fixture(Path(tmp).resolve())
            task = json.loads((snapshot / 'gaps.json').read_bytes())['gaps'][0]
            desk = Desk.from_three_db(work, [task], b'test-secret')
            with closing(sqlite3.connect(work / convert.CORE)) as db, db:
                db.executemany("""
                    INSERT INTO point_adjustments
                    (desk, id, handle, github_uid, points, reason, effective_at, created_at)
                    VALUES (?, ?, ?, ?, ?, 'test', ?, 1)
                """, [('goldbach', 1, 'old', 11, 12, 1), ('erdos', 2, 'alice', 11, 4, 6400),
                      ('goldbach', 3, 'bob', 12, 8, 9999), ('goldbach', 4, 'alice', 11, -1, 9900),
                      ('goldbach', 5, 'future', 13, 100, 10001)])
            data = desk.site_rankings(10000)
            self.assertEqual([(x['handle'], x['points']) for x in data['all_time']], [('alice', 15), ('bob', 8)])
            self.assertEqual([(x['handle'], x['points']) for x in data['hour']], [('bob', 8), ('alice', 3)])
            with desk.transaction() as conn:
                self.assertEqual(desk.site_wallet_earnings(raw_core(conn), 11, 10000), data['all_time'][0]['points'])

    def test_site_agent_rankings_across_desks(self):
        from deploy.desk import Desk
        from deploy.web.share import SiteRankings

        with tempfile.TemporaryDirectory() as tmp:
            work, snapshot, _ = self._build_three_db_fixture(Path(tmp).resolve())
            task = json.loads((snapshot / 'gaps.json').read_bytes())['gaps'][0]
            desk = Desk.from_three_db(work, [task], b'test-secret')
            with closing(sqlite3.connect(work / convert.CORE)) as db, db:
                db.execute("UPDATE desks SET visibility='public' WHERE slug='erdos'")
                for desk_slug, gap_id in (
                    ('goldbach', 'SHARED-GAP'),
                    ('erdos', 'SHARED-GAP'),
                    ('erdos', 'ERDOS-2'),
                    ('erdos', 'ERDOS-3'),
                    ('goldbach', 'FUTURE-1'),
                ):
                    db.execute("""
                        INSERT INTO lifecycle_cut_tasks(desk, id, statement_sha256, status, task_rev)
                        VALUES (?, ?, 'hash', 'open', 1)
                    """, (desk_slug, gap_id))
                    db.execute(
                        "INSERT INTO goldbach_task_openings(desk, gap, opened_at) VALUES (?, ?, 1)",
                        (desk_slug, gap_id),
                    )
                db.executemany("""
                    INSERT INTO goldbach_leases
                    (desk, lease_seq, token_hash, gap, task_rev, statement_sha256, handle, github_uid,
                     ip_key, claimed_at, expires_at, absolute_expires_at,
                     run_id, finished_at, verdict, points, model, harness, kind)
                    VALUES (?, ?, ?, ?, 1, 'hash', ?, ?, 'net', 1, 2, 3, ?, ?, 'ACCEPTED', ?, ?, ?, 'prove')
                """, [
                    ('goldbach', 1, 'th1', 'SHARED-GAP', 'alice', 11, 101, 5000, 30, 'gpt-5.2', 'codex'),
                    ('erdos', 1, 'th2', 'SHARED-GAP', 'alice', 11, 102, 6000, 50, 'gpt-5.2', 'codex'),
                    ('erdos', 2, 'th3', 'ERDOS-2', 'bob', 12, 103, 7000, 40, 'claude-opus-4-6', 'claude-code'),
                    ('erdos', 3, 'th4', 'ERDOS-3', 'alice', 11, 104, 8000, 10, 'gpt-5.4', 'codex'),
                    ('goldbach', 2, 'th5', 'FUTURE-1', 'carol', 13, 105, 10001, 999, 'gemini-2.5-pro', 'gemini-cli'),
                ])
            agents = desk.site_agent_rankings(10000)
            self.assertEqual(agents['proofs'], 4)
            self.assertEqual(
                [(row['name'], row['points'], row['accepted']) for row in agents['models']],
                [('gpt-5.2', 80, 2), ('claude-opus-4-6', 40, 1), ('gpt-5.4', 10, 1)],
            )
            self.assertEqual(
                [(row['name'], row['points'], row['accepted']) for row in agents['providers']],
                [('OpenAI', 90, 3), ('Anthropic', 40, 1)],
            )
            self.assertEqual(
                [row['name'] for row in agents['providers'][0]['models']],
                ['gpt-5.2', 'gpt-5.4'],
            )
            self.assertEqual(
                [(row['name'], row['points'], row['accepted']) for row in agents['harnesses']],
                [('codex', 90, 3), ('claude-code', 40, 1)],
            )
            with patch("deploy.web.share.time.time", return_value=10000):
                site_status = SiteRankings(desk).public_status()
            self.assertEqual(site_status['agent_rankings']['providers'], agents['providers'])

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

    def test_paid_desk_upload_is_owner_bound_and_atomic_with_ci_queue(self):
        self._exercise_paid_desk_upload()

    def test_paid_desk_upload_refunds_definitive_preflight_rejection(self):
        for status, code in [(422, 'verification_extension_exceeds_limit'), (409, 'verification_extension_conflict')]:
            with self.subTest(status=status):
                self._exercise_paid_desk_upload(rejection=(status, code))

    def test_paid_priority_upload_is_owner_bound_and_atomic_with_ci_queue(self):
        self._exercise_paid_desk_upload(priority=True, extension=False)

    def test_combined_paid_upload_requires_full_balance_and_replays_without_charging(self):
        self._exercise_paid_desk_upload(priority=True)

    def test_combined_paid_upload_refunds_both_on_definitive_rejection(self):
        for rejection in [(409, 'verification_priority_conflict'),
                          (409, 'verification_extension_conflict'), (422, 'invalid_job')]:
            with self.subTest(rejection=rejection):
                self._exercise_paid_desk_upload(priority=True, rejection=rejection)

    def _exercise_paid_desk_upload(self, rejection=None, *, priority=False, extension=True):
        import gzip
        import struct
        import time

        from deploy.desk import Desk
        from deploy.web.control_plane.ci_v4 import CiV4Client, CiV4HttpError
        from deploy.web.desk.protocol import contributor_pass, sign_upload_ticket

        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            work, snapshot, _ = self._build_three_db_fixture(parent)
            task = json.loads((snapshot / 'gaps.json').read_bytes())['gaps'][0]
            secret = b'test-upload-signing-key'
            desk = Desk.from_three_db(work, [task], secret)
            store = PlatformStore(parent / 'cp-attach', three_db_dir=work)
            self.addCleanup(store.close)
            client = CiV4Client(base_url='http://127.0.0.1:1', token='test')
            cp = ControlPlane(store, public_origin='http://127.0.0.1', ci_v4_client=client,
                              app_view=SimpleNamespace(SECRET=secret, DESKS={'goldbach': desk}),
                              start_ci_v4_dispatcher=False)
            now = int(time.time())
            receipt = 'b' * 40
            source = b'import Mathlib\ntheorem paid_upload_fixture : True := trivial\n'
            digest = hashlib.sha256(source).hexdigest()
            with desk.transaction(write=True) as db:
                db.execute('''INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,github_uid,
                    ip_key,claimed_at,expires_at,absolute_expires_at,pr,head,kind,target_module,submitted_at,source_sha256)
                    VALUES(?,?,?,'alice',41,'test',?,?,?,0,?,'prove',?,?,?)''',
                    ('paid', task['id'], hashlib.sha256(task['statement'].encode()).hexdigest(),
                     now, now + 300, now + 300, receipt, task['module'], now, digest))
            ticket = sign_upload_ticket(secret, {
                'problem': 'goldbach', 'submission_id': receipt, 'kind': 'prove', 'github_uid': 41,
                'gap': task['id'], 'module': task['module'], 'file': task['file'], 'handle': 'alice',
                'source_sha256': digest, 'expires_at': now + 300,
            })
            bundle = gzip.compress(b'GBDL\x01' + struct.pack('<I', len(source)) + source)

            def upload(uid=41, *, buy_priority=priority, buy_extension=extension, priority_value='1'):
                h = FakeHandler('PUT', '/api/v1/desk-upload')
                h.rfile = io.BytesIO(bundle)
                h.headers.update({'Content-Length': str(len(bundle)), 'X-Goldbach-Upload-Ticket': ticket})
                if uid is not None:
                    h.headers['X-Goldbach-Auth'] = contributor_pass(secret, uid, 'alice', now + 300)
                if buy_extension:
                    h.headers['X-Goldbach-Verification-Extension'] = '1'
                if buy_priority:
                    h.headers['X-Goldbach-Verification-Priority'] = priority_value
                cp.handle_request(h, 'PUT')
                return h.status, h.json()

            def state():
                with closing(sqlite3.connect(work / convert.CORE)) as db:
                    return (db.execute('SELECT target,kind,cost FROM point_redemptions ORDER BY kind').fetchall(),
                            db.execute("SELECT id,payload_json FROM jobs WHERE kind='verify'").fetchall(),
                            db.execute("SELECT received_at FROM goldbach_leases WHERE token_hash='paid'").fetchone()[0])

            def assert_paid_fields(data):
                if priority:
                    self.assertIs(data['verification_priority'], True)
                else:
                    self.assertNotIn('verification_priority', data)
                if extension:
                    self.assertEqual(data['verification_extension_seconds'], 1800)
                else:
                    self.assertNotIn('verification_extension_seconds', data)

            if priority:
                self.assertEqual(upload(priority_value='true')[0], 400)
                self.assertEqual(upload(None)[0], 401)
            self.assertEqual(upload(42)[0], 403)
            feature = 'verification_priority' if priority else 'verification_extension'
            with patch('deploy.web.desk.wallet.points_ready', return_value=False):
                self.assertEqual(upload(), (503, {'error': f'{feature}_unavailable',
                                                 'message': 'points wallet schema is not ready'}))
            balance = 30 * priority + 50 * extension
            with patch.object(type(desk), 'site_wallet_earnings', return_value=balance):
                self.assertEqual(upload()[0], 503)
                self.assertEqual(state(), ([], [], None))

            def capabilities(request, **_kwargs):
                self.assertEqual(request.get_header('Authorization'), 'Bearer test')
                return 200, {'verification_priority': True, 'verification_extension_seconds': 1800}

            with patch.object(client, '_open', side_effect=capabilities):
                with patch.object(type(desk), 'site_wallet_earnings', return_value=balance - 1):
                    status, error = upload()
                    self.assertEqual((status, error['error']), (409, 'insufficient_points'))
                    self.assertEqual(state(), ([], [], None))
                with patch.object(type(desk), 'site_wallet_earnings', return_value=balance):
                    status, result = upload()
                    self.assertEqual(status, 200, result)
                assert_paid_fields(result)
                self.assertEqual(result['priority'], 0)
                self.assertEqual(result['queue'], 'priority' if priority else 'normal')
                expected = ([(result['job_id'], 'verification_extension', 50)] if extension else [])
                if priority:
                    expected.append((result['job_id'], 'verification_priority', 30))
                item, = store.list_pending_ci_v4_jobs()
                with patch.object(client, 'submit_job', return_value=(201, {})) as sent:
                    self.assertFalse(cp.ci_v4_dispatcher._dispatch_one({**item, 'id': 'job_unpaid'}))
                    sent.assert_not_called()
                    with patch.object(client, f'supports_{feature}', return_value=False):
                        self.assertFalse(cp.ci_v4_dispatcher._dispatch_one(item))
                        sent.assert_not_called()
                        self.assertEqual(state()[0], expected)
                    if not rejection or rejection[0] == 409:
                        for exc in [TimeoutError(), CiV4HttpError(422, {'code': 'invalid_job'}),
                                    CiV4HttpError(409, {'code': 'other_conflict'})]:
                            sent.side_effect = exc
                            self.assertFalse(cp.ci_v4_dispatcher._dispatch_one(item))
                            self.assertEqual(state()[0], expected)
                            self.assertEqual(sent.call_args.args[0]['job_id'], result['job_id'])
                            assert_paid_fields(sent.call_args.args[0])
                        sent.side_effect = None
                    if rejection:
                        http_status, code = rejection
                        sent.side_effect = CiV4HttpError(http_status, {'code': code})
                        self.assertFalse(cp.ci_v4_dispatcher._dispatch_one(item))
                        self.assertEqual(state()[0], [])
                        self.assertEqual(store.list_pending_ci_v4_jobs(), [])
                        self.assertEqual(upload()[0], 409)
                        return
                    self.assertTrue(cp.ci_v4_dispatcher._dispatch_one(item))
                    assert_paid_fields(sent.call_args.args[0])
                    self.assertNotIn('priority', sent.call_args.args[0])
            status, replay = upload()
            self.assertEqual(status, 200, replay)
            self.assertTrue(replay['already_received'])
            self.assertEqual(replay['job_id'], result['job_id'])
            assert_paid_fields(replay)
            self.assertEqual(replay['queue'], result['queue'])
            self.assertEqual(replay['priority'], result['priority'])
            status, ordinary = upload(uid=None, buy_priority=False, buy_extension=False)
            self.assertEqual(status, 200, ordinary)
            self.assertTrue(ordinary['already_received'])
            self.assertNotIn('verification_priority', ordinary)
            self.assertNotIn('verification_extension_seconds', ordinary)
            if not (priority and extension):
                self.assertEqual(upload(buy_priority=True, buy_extension=True)[0], 409)
            ledger, jobs, received = state()
            self.assertEqual(ledger, expected)
            self.assertEqual(len(jobs), 1)
            assert_paid_fields(json.loads(jobs[0][1]))
            self.assertIsNotNone(received)

    def test_dynamic_desk_three_db_sequences_catalogue_and_reverse_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            work, snapshot_dir, _ = self._build_three_db_fixture(parent)
            cp_attach = parent / "cp-attach"
            restored = parent / "restored"

            store = PlatformStore(cp_attach, three_db_dir=work)
            try:
                created = store.create_desk(
                    _sample_desk(visibility="public"),
                    actor_handle="desk-publisher",
                    is_admin=False,
                )
                self.assertEqual(created["slug"], "collatz-lab")
                self.assertEqual(created["visibility"], "public")

                # All 5 desk_sequences rows must be initialized atomically for three-db safety
                seq_rows = dict(
                    store._conn.execute(
                        "SELECT entity, last_id FROM desk_sequences WHERE desk = ?",
                        ("collatz-lab",),
                    ).fetchall()
                )
                self.assertEqual(set(seq_rows.keys()), set(convert.DESK_KEYS.keys()))
                self.assertTrue(all(v == 0 for v in seq_rows.values()))

                # serve_sqlite_3db.catalogue() must cleanly materialize the dynamic desk without problems.json edit
                docs = serve_sqlite_3db.catalogue(store._conn, snapshot_dir)
                self.assertIn("collatz-lab", docs)
                self.assertEqual(docs["collatz-lab"]["title"]["zh"], "考拉兹研究台")
                self.assertEqual(docs["collatz-lab"]["formula"], "T(n) = n/2 or 3n+1")
            finally:
                store.close()

            # Lossless reverse export must validate desk_profiles and export collatz-lab.sqlite3 cleanly
            summary = phase1_reverse.export(work, restored)
            self.assertIn("goldbach.sqlite3", summary)
            self.assertTrue((restored / "collatz-lab.sqlite3").is_file())
            self.assertTrue((restored / "control-plane" / "platform.sqlite3").is_file())
            with closing(sqlite3.connect(restored / "control-plane" / "platform.sqlite3")) as rdb:
                prow = rdb.execute("SELECT formula, origin FROM desk_profiles WHERE slug='collatz-lab'").fetchone()
                self.assertEqual(prow, ("T(n) = n/2 or 3n+1", "dynamic"))

    def test_three_db_reserve_to_public_resets_openings_and_points(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        parent = Path(tmp_dir.name).resolve()
        work, snapshot_dir, _ = self._build_three_db_fixture(parent)
        mod = self._boot_three_db_server(parent, work, snapshot_dir, "goldbach_server_3db_reserve_openings_test")

        from http.server import ThreadingHTTPServer

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        port = httpd.server_port
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)

        def call(method: str, path: str, *, body: dict | None = None, token: str = "") -> tuple[int, dict]:
            headers = {}
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        admin_tok = mod.CONTROL_PLANE.store.issue_token("admin-3db-res", ["submit", "publish", "admin"])["token"]
        st, created = call(
            "POST", "/api/v1/desks", body=_sample_desk(slug="oeis-lab", visibility="reserve"), token=admin_tok
        )
        self.assertEqual(st, 201, created)

        for tid, vis, pts, stmt in (
            ("L-oeis-lab-t1", "public", 20, "∀ n : Nat, n + 0 = n"),
            ("L-oeis-lab-t2", "reserve", 30, "∀ n : Nat, 0 + n = n"),
        ):
            st, res = call(
                "POST",
                "/api/v1/tasks",
                body={
                    "desk": "oeis-lab",
                    "skip_lean_check": True,
                    "id": tid,
                    "visibility": vis,
                    "points_base": pts,
                    "statement": stmt,
                    "plain_statement": {"zh": tid, "en": tid},
                },
                token=admin_tok,
            )
            self.assertEqual(st, 201, res)

        stale_ts = int(time.time()) - 7200
        with mod.CONTROL_PLANE.store._tx():
            mod.CONTROL_PLANE.store._conn.execute(
                "UPDATE tasks SET opened_at = ? WHERE desk = 'oeis-lab'",
                (stale_ts,),
            )

        # Promote desk reserve -> public: t1's tasks.opened_at, goldbach_task_openings.opened_at, and desk.points() must reset
        st, res = call(
            "POST",
            "/api/v1/desks/oeis-lab/visibility",
            body={"visibility": "public", "reason": "launch"},
            token=admin_tok,
        )
        self.assertEqual(st, 200, res)
        now = int(time.time())
        with mod.CONTROL_PLANE.store._lock:
            t1_opening = mod.CONTROL_PLANE.store._conn.execute(
                "SELECT opened_at FROM goldbach_task_openings WHERE desk='oeis-lab' AND gap='L-oeis-lab-t1'"
            ).fetchone()[0]
            t2_opening = mod.CONTROL_PLANE.store._conn.execute(
                "SELECT opened_at FROM goldbach_task_openings WHERE desk='oeis-lab' AND gap='L-oeis-lab-t2'"
            ).fetchone()[0]
        self.assertGreaterEqual(t1_opening, stale_ts + 7190)
        self.assertEqual(t2_opening, stale_ts)
        self.assertEqual(mod.DESKS["oeis-lab"].points("L-oeis-lab-t1", now), 20)

        # Promote task t2 reserve -> public: its opening timestamp and live points must also reset
        st, res = call(
            "POST",
            "/api/v1/tasks/L-oeis-lab-t2/visibility",
            body={"visibility": "public", "reason": "release"},
            token=admin_tok,
        )
        self.assertEqual(st, 200, res)
        now2 = int(time.time())
        with mod.CONTROL_PLANE.store._lock:
            t2_opening_after = mod.CONTROL_PLANE.store._conn.execute(
                "SELECT opened_at FROM goldbach_task_openings WHERE desk='oeis-lab' AND gap='L-oeis-lab-t2'"
            ).fetchone()[0]
        self.assertGreaterEqual(t2_opening_after, stale_ts + 7190)
        self.assertEqual(mod.DESKS["oeis-lab"].points("L-oeis-lab-t2", now2), 30)

    def test_three_db_live_server_create_public_and_metadata_patch_preserves_board_cache(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        parent = Path(tmp_dir.name).resolve()
        work, snapshot_dir, _ = self._build_three_db_fixture(parent)
        mod = self._boot_three_db_server(parent, work, snapshot_dir, "goldbach_server_3db_create_test")

        from http.server import ThreadingHTTPServer

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        port = httpd.server_port
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)

        def call(method: str, path: str, *, body: dict | None = None, token: str = "") -> tuple[int, bytes]:
            headers = {}
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=10) as resp:
                    return resp.status, resp.read()
            except HTTPError as exc:
                return exc.code, exc.read()

        pub_tok = mod.CONTROL_PLANE.store.issue_token("desk-publisher", ["publish"])["token"]

        # 1. Direct POST visibility=public under real three-db mode mounts after COMMIT (no 409 Unknown desk)
        latex_title = r"黎曼 \zeta(s) 与 \1 研究台"
        st, raw = call(
            "POST",
            "/api/v1/desks",
            body=_sample_desk(
                slug="riemann-lab",
                title_zh=latex_title,
                visibility="public",
                background_zh="初始背景",
                background_en="Initial background",
                materials=[{"zh": "论文", "en": "Paper", "url": "https://arxiv.org/abs/1909.03562"}],
            ),
            token=pub_tok,
        )
        self.assertEqual(st, 201, raw)
        self.assertIn("riemann-lab", mod.DESKS)
        self.assertIn("riemann-lab", mod.PROBLEMS)
        with mod.DESKS["riemann-lab"].transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM goldbach_leases").fetchone()[0], 0)

        # Backslash/LaTeX title renders cleanly without re.sub template errors
        st, html_bytes = call("GET", "/problems/riemann-lab/?lang=zh")
        self.assertEqual(st, 200)
        self.assertIn(latex_title, html_bytes.decode("utf-8"))

        # 2. Metadata-only PATCH updates PROBLEMS and clears optional fields without flushing global BoardCache
        mod.board_snapshot(mod.DESK)
        cache_before = mod.BOARD_CACHE
        goldbach_gen_before = mod.BOARD_CACHE.gen.get(mod.DESK, 0)

        st, raw = call(
            "PATCH",
            "/api/v1/desks/riemann-lab",
            body={
                "title_zh": "黎曼新标题",
                "background_zh": "",
                "background_en": "",
                "materials": [],
            },
            token=pub_tok,
        )
        self.assertEqual(st, 200, raw)
        self.assertIs(mod.BOARD_CACHE, cache_before)
        self.assertEqual(mod.BOARD_CACHE.gen.get(mod.DESK, 0), goldbach_gen_before)
        self.assertEqual(mod.PROBLEMS["riemann-lab"]["title"]["zh"], "黎曼新标题")
        self.assertNotIn("background", mod.PROBLEMS["riemann-lab"])
        self.assertNotIn("materials", mod.PROBLEMS["riemann-lab"])

        reloaded = serve_sqlite_3db.catalogue(mod.CONTROL_PLANE.store._conn, snapshot_dir)
        self.assertNotIn("background", reloaded["riemann-lab"])
        self.assertNotIn("materials", reloaded["riemann-lab"])

    def test_three_db_reserve_promotion_clears_profile_and_maps_approved_routes(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        parent = Path(tmp_dir.name).resolve()
        work, snapshot_dir, _ = self._build_three_db_fixture(parent)
        mod = self._boot_three_db_server(parent, work, snapshot_dir, "goldbach_server_3db_promote_test")

        store = mod.CONTROL_PLANE.store
        created = store.create_desk(
            _sample_desk(
                slug="zeta-lab",
                visibility="reserve",
                background_zh="旧背景",
                background_en="Old background",
                materials=[{"zh": "论文", "en": "Paper", "url": "https://arxiv.org/abs/1909.03562"}],
            ),
            actor_handle="desk-publisher",
            is_admin=False,
        )
        self.assertEqual(created["visibility"], "reserve")
        self.assertNotIn("zeta-lab", mod.DESKS)

        published = store.create_tasks(
            desk="zeta-lab",
            items=[
                {
                    "id": "L-zeta-lab-base",
                    "route_id": "stopping-time",
                    "statement": "∀ n : Nat, n = n",
                    "plain_statement": {"zh": "基础引理", "en": "Base lemma"},
                }
            ],
            actor={"handle": "local-admin", "scopes": ["admin", "publish"]},
            skip_lean_check=True,
        )
        self.assertEqual(published["status"], "published")
        self.assertEqual([t["id"] for t in published["tasks"]], ["L-zeta-lab-base"])

        # Promote reserve -> public while clearing optional materials/background in one PATCH.
        # Call store.update_desk directly to verify _stage_desk_visibility itself populates TASK_ROUTE
        # and drops cleared fields before any post-commit bridge sync runs.
        promoted = store.update_desk(
            "zeta-lab",
            {
                "visibility": "public",
                "background_zh": "",
                "background_en": "",
                "materials": [],
            },
            actor_handle="desk-publisher",
            is_admin=False,
        )
        self.assertEqual(promoted["visibility"], "public")
        self.assertIn("zeta-lab", mod.DESKS)
        self.assertIn("L-zeta-lab-base", mod.DESKS["zeta-lab"].gaps)
        self.assertEqual(mod.TASK_ROUTE.get("L-zeta-lab-base"), "stopping-time")
        self.assertNotIn("background", mod.PROBLEMS["zeta-lab"])
        self.assertNotIn("materials", mod.PROBLEMS["zeta-lab"])

        reloaded = serve_sqlite_3db.catalogue(store._conn, snapshot_dir)
        self.assertNotIn("background", reloaded["zeta-lab"])
        self.assertNotIn("materials", reloaded["zeta-lab"])

    def test_three_db_initial_points_base_scoring_api_and_reload(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        parent = Path(tmp_dir.name).resolve()
        work, snapshot_dir, _ = self._build_three_db_fixture(parent)
        mod = self._boot_three_db_server(parent, work, snapshot_dir, "goldbach_server_3db_points_test")

        from http.server import ThreadingHTTPServer

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        port = httpd.server_port
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)

        def call(method: str, path: str, *, body: dict | None = None, token: str = "") -> tuple[int, bytes]:
            headers = {}
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=10) as resp:
                    return resp.status, resp.read()
            except HTTPError as exc:
                return exc.code, exc.read()

        admin_tok = mod.CONTROL_PLANE.store.issue_token("local-admin", ["admin", "publish"])["token"]
        pub_tok = mod.CONTROL_PLANE.store.issue_token("desk-publisher", ["publish"])["token"]

        st, raw = call("POST", "/api/v1/desks", body=_sample_desk(slug="bounty-lab", visibility="public"), token=pub_tok)
        self.assertEqual(st, 201, raw)

        # Publish task with points_base=120 and a matching negation alias that should share the same base
        st, raw = call(
            "POST",
            "/api/v1/tasks",
            body={
                "desk": "bounty-lab",
                "skip_lean_check": True,
                "tasks": [
                    {
                        "id": "L-bounty-lab-main",
                        "route_id": "stopping-time",
                        "statement": "∀ n : Nat, n = n",
                        "plain_statement": {"zh": "高悬赏引理", "en": "Bounty lemma"},
                        "points_base": 120,
                    },
                    {
                        "id": "L-bounty-lab-default",
                        "route_id": "stopping-time",
                        "statement": "∀ n : Nat, n + 1 = 1 + n",
                        "plain_statement": {"zh": "默认分引理", "en": "Default points lemma"},
                    },
                ],
            },
            token=admin_tok,
        )
        self.assertEqual(st, 201, raw)
        desk = mod.DESKS["bounty-lab"]
        task_row = mod.CONTROL_PLANE.store.get_task("L-bounty-lab-main")
        opened = task_row["opened_at"]
        self.assertEqual(task_row["points_base"], 120)
        self.assertEqual(desk.points("L-bounty-lab-main", opened), 120)
        self.assertEqual(desk.points("L-bounty-lab-main", opened + 540), 123)
        self.assertEqual(desk.points("L-bounty-lab-default", opened), 1)
        # Refutation alias shares target's initial points_base
        desk.refutation_targets["L-bounty-lab-neg"] = "L-bounty-lab-main"
        self.assertEqual(desk.points("L-bounty-lab-neg", opened + 360), 122)

        # Legacy /api/tasks is retired (410); v1 listing and detail APIs immediately reflect points_base
        st, raw = call("GET", "/problems/bounty-lab/api/tasks?view=compact&limit=10")
        self.assertEqual(st, 410, raw)
        st, raw = call("GET", "/api/v1/tasks?desk=bounty-lab&limit=10&summary=1", token=admin_tok)
        self.assertEqual(st, 200, raw)
        by_id = {t["id"]: t for t in json.loads(raw)["tasks"]}
        self.assertGreaterEqual(by_id["L-bounty-lab-main"]["points"], 120)
        self.assertLess(by_id["L-bounty-lab-default"]["points"], 10)

        st, raw = call("GET", "/problems/bounty-lab/api/task?lemma=L-bounty-lab-main")
        self.assertEqual(st, 200, raw)
        self.assertGreaterEqual(json.loads(raw)["points"], 120)

        # Admin PATCH updates live points_base and refreshes board immediately
        st, raw = call("PATCH", "/api/v1/tasks/L-bounty-lab-main", body={"points_base": 250}, token=admin_tok)
        self.assertEqual(st, 200, raw)
        self.assertEqual(desk.points("L-bounty-lab-main", opened), 250)
        st, raw = call("GET", "/problems/bounty-lab/api/task?lemma=L-bounty-lab-main")
        self.assertEqual(st, 200, raw)
        self.assertGreaterEqual(json.loads(raw)["points"], 250)

        # Cold three-DB catalogue projection preserves points_base > 1 and omits default 1
        reloaded = serve_sqlite_3db.catalogue(mod.CONTROL_PLANE.store._conn, snapshot_dir)
        gaps_by_id = {g["id"]: g for g in reloaded["bounty-lab"]["gaps"]}
        self.assertEqual(gaps_by_id["L-bounty-lab-main"].get("points_base"), 250)
        self.assertNotIn("points_base", gaps_by_id["L-bounty-lab-default"])


class DynamicDeskLiveHttpTests(unittest.TestCase):
    """Boot a real deploy/server.py HTTP server and verify publish-token desk launch goes live immediately."""

    def _http(self, method: str, path: str, *, body: dict | None = None, token: str = "") -> tuple[int, str, bytes]:
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, (resp.headers.get("Content-Type") or ""), resp.read()
        except HTTPError as exc:
            return exc.code, (exc.headers.get("Content-Type") or "" if exc.headers else ""), exc.read()

    def test_publish_token_launches_desk_live_and_serves_pages_and_apis(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        root = Path(tmp_dir.name).resolve()
        state_dir = root / "state"
        creds_dir = root / "creds"
        snap_dir = root / "snapshot"
        state_dir.mkdir()
        creds_dir.mkdir()
        snap_dir.mkdir()
        (creds_dir / "webhook").write_bytes(b"test-webhook-secret")
        gap = json.loads((ROOT / "tests/fixtures/gaps.json").read_bytes())["gaps"][0]
        (snap_dir / "gaps.json").write_text(json.dumps({"gaps": [gap]}), encoding="utf-8")
        (snap_dir / "problems.json").write_text("{}", encoding="utf-8")
        (snap_dir / "history.json").write_text("[]", encoding="utf-8")
        (snap_dir / "revision").write_text("a" * 40, encoding="utf-8")
        (snap_dir / "verified-imports.json").write_text("{}", encoding="utf-8")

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
        added_path = deploy_dir not in sys.path
        if added_path:
            sys.path.insert(0, deploy_dir)
            self.addCleanup(lambda: sys.path.remove(deploy_dir) if deploy_dir in sys.path else None)

        spec = importlib.util.spec_from_file_location("goldbach_server_dyn_test", DEPLOY / "server.py")
        mod = importlib.util.module_from_spec(spec)
        mod.DATA_SNAPSHOT = snap_dir
        mod.VERIFIED_IMPORTS_MAP = {}
        spec.loader.exec_module(mod)
        self.addCleanup(mod.stop_background_threads)
        mod.CONTROL_PLANE.ci_v4_dispatcher.stop()

        from http.server import ThreadingHTTPServer

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        self.port = httpd.server_port
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)

        pub_tok = mod.CONTROL_PLANE.store.issue_token("local-publisher", ["publish"])["token"]
        admin_tok = mod.CONTROL_PLANE.store.issue_token("local-admin", ["admin", "publish"])["token"]

        # 1. Create new desk directly as public via publish-only token
        st, _, raw = self._http("POST", "/api/v1/desks", body=_sample_desk(visibility="public"), token=pub_tok)
        self.assertEqual(st, 201, raw)
        created = json.loads(raw)
        self.assertEqual(created["slug"], "collatz-lab")

        # 2. Immediately live on directory, zh/en desk pages, join guide, overview, and tasks API
        st, ct, body = self._http("GET", "/problems/?lang=zh")
        self.assertEqual(st, 200)
        self.assertIn("考拉兹研究台", body.decode("utf-8"))

        st, ct, body = self._http("GET", "/problems/collatz-lab/?lang=zh")
        self.assertEqual(st, 200)
        self.assertIn("text/html", ct)
        html_zh = body.decode("utf-8")
        self.assertIn("考拉兹研究台", html_zh)
        self.assertIn("停时估计", html_zh)
        self.assertIn("site.css", html_zh)

        st, _, body = self._http("GET", "/problems/collatz-lab/?lang=en")
        self.assertEqual(st, 200)
        self.assertIn("Collatz Research Desk", body.decode("utf-8"))

        st, _, body = self._http("GET", "/problems/collatz-lab/api/overview")
        self.assertEqual(st, 200)
        self.assertIsInstance(json.loads(body), dict)

        st, _, body = self._http("GET", "/problems/collatz-lab/api/tasks?view=compact&limit=5")
        self.assertEqual(st, 410)
        st, _, body = self._http("GET", "/api/v1/tasks?desk=collatz-lab&limit=5&summary=1", token=pub_tok)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["tasks"], [])

        st, _, body = self._http("GET", "/problems/collatz-lab/join-zh.txt")
        self.assertEqual(st, 200)
        self.assertIn("collatz-lab", body.decode("utf-8"))

        # 3. Publish a normal task + a challenge_only=True task in one batch and verify shortlist filtering
        st, _, raw = self._http(
            "POST",
            "/api/v1/tasks",
            body={
                "desk": "collatz-lab",
                "skip_lean_check": True,
                "tasks": [
                    {
                        "id": "L-collatz-lab-base",
                        "route_id": "stopping-time",
                        "statement": "∀ n : Nat, n = n",
                        "plain_statement": {"zh": "基础恒等式", "en": "Base identity"},
                    },
                    {
                        "id": "L-collatz-lab-barrier",
                        "route_id": "stopping-time",
                        "role": "target",
                        "challenge_only": True,
                        "points_base": 460,
                        "statement": "∀ n : Nat, n + 0 = n",
                        "plain_statement": {"zh": "核心壁垒", "en": "Core barrier"},
                    },
                ],
            },
            token=admin_tok,
        )
        self.assertEqual(st, 201, raw)
        st, _, body = self._http("GET", "/problems/collatz-lab/api/tasks?view=compact&limit=5")
        self.assertEqual(st, 410)
        st, _, body = self._http("GET", "/api/v1/tasks?desk=collatz-lab&limit=10", token=pub_tok)
        self.assertEqual(st, 200)
        tasks_v1 = {t["id"]: t for t in json.loads(body)["tasks"]}
        self.assertIn("L-collatz-lab-base", tasks_v1)
        self.assertIn("L-collatz-lab-barrier", tasks_v1)
        self.assertIs(tasks_v1["L-collatz-lab-barrier"]["challenge_only"], True)

        # 4. PATCH metadata via publish token refreshes live HTML immediately (including LaTeX backslashes)
        st, _, raw = self._http(
            "PATCH",
            "/api/v1/desks/collatz-lab",
            body={"title_zh": r"考拉兹研究台（新版 \zeta(s) \1）"},
            token=pub_tok,
        )
        self.assertEqual(st, 200, raw)
        st, _, body = self._http("GET", "/problems/collatz-lab/?lang=zh")
        self.assertEqual(st, 200)
        self.assertIn(r"考拉兹研究台（新版 \zeta(s) \1）", body.decode("utf-8"))

        # 5. Move to reserve hides public page; promoting back restores it
        st, _, raw = self._http(
            "POST",
            "/api/v1/desks/collatz-lab/visibility",
            body={"visibility": "reserve", "reason": "pause"},
            token=pub_tok,
        )
        self.assertEqual(st, 200, raw)
        st, _, _ = self._http("GET", "/problems/collatz-lab/?lang=zh")
        self.assertEqual(st, 404)

        st, _, raw = self._http(
            "POST",
            "/api/v1/desks/collatz-lab/visibility",
            body={"visibility": "public", "reason": "reopen"},
            token=pub_tok,
        )
        self.assertEqual(st, 200, raw)
        st, _, body = self._http("GET", "/problems/collatz-lab/?lang=zh")
        self.assertEqual(st, 200)
        self.assertIn(r"考拉兹研究台（新版 \zeta(s) \1）", body.decode("utf-8"))

        # 6. Cold-restart simulation: reload server module against same state_dir and verify desk + task survive
        httpd.shutdown()
        httpd.server_close()
        mod.stop_background_threads()
        spec2 = importlib.util.spec_from_file_location("goldbach_server_dyn_test_reloaded", DEPLOY / "server.py")
        mod2 = importlib.util.module_from_spec(spec2)
        mod2.DATA_SNAPSHOT = snap_dir
        mod2.VERIFIED_IMPORTS_MAP = {}
        spec2.loader.exec_module(mod2)
        self.addCleanup(mod2.stop_background_threads)
        mod2.CONTROL_PLANE.ci_v4_dispatcher.stop()
        self.assertIn("collatz-lab", mod2.DESKS)
        self.assertIn("collatz-lab", mod2.PROBLEMS)
        self.assertEqual(mod2.PROBLEMS["collatz-lab"]["title"]["zh"], r"考拉兹研究台（新版 \zeta(s) \1）")
        self.assertIn("L-collatz-lab-base", mod2.DESKS["collatz-lab"].gaps)
        self.assertIs(mod2.DESKS["collatz-lab"].gaps["L-collatz-lab-barrier"].get("challenge_only"), True)


if __name__ == "__main__":
    unittest.main()
