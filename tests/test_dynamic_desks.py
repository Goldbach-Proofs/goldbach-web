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
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane import policy
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore
from ops import migrate_sqlite_3db as migrate_cli, phase1_reverse, serve_sqlite_3db
from ops.prepare_sqlite_3db import prepare as prepare_three_db
from ops.sqlite_3db import convert, schema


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
        self.store = PlatformStore(
            self.tmp.name,
            static_desk_profiles={
                "erdos": {
                    "slug": "erdos",
                    "title_zh": "Erdős 问题集",
                    "title_en": "Erdős Problems",
                    "summary_zh": "静态目录中的 Erdős 摘要",
                    "summary_en": "Static catalogue Erdős summary",
                    "question_zh": "静态 Erdős 问题？",
                    "question_en": "Static Erdős question?",
                    "formula": "E(n)",
                    "background_zh": "静态背景说明",
                    "background_en": "Static background note",
                    "materials": [
                        {"zh": "静态资料", "en": "Static ref", "url": "https://www.erdosproblems.com/"},
                    ],
                }
            },
        )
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
        h = _FakeHandler(method, path, body=body, token=token)
        self.router.handle_request(h, method)
        return h.status, h.json()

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

    def test_flagship_goldbach_profile_remains_immutable_while_seed_desks_support_overlay(self):
        # Flagship goldbach profile stays managed by static templates (409 even for admin)
        for payload in (
            {"formula": "2n = p + q"},
            {"materials": []},
            {"question_zh": "新问题"},
            {"summary_en": "new summary"},
        ):
            st, err = self._call("PATCH", "/api/v1/desks/goldbach", payload, token=self.admin_tok)
            self.assertEqual(st, 409, f"expected 409 for {payload}, got {st}: {err}")
            self.assertEqual(err["error"], "immutable_seed_profile")

        # GET /api/v1/desks/erdos merges static baseline before any desk_profiles row exists (2A)
        st, before = self._call("GET", "/api/v1/desks/erdos")
        self.assertEqual(st, 200, before)
        self.assertEqual(before["origin"], "seed")
        self.assertEqual(before["formula"], "E(n)")
        self.assertEqual(before["question_zh"], "静态 Erdős 问题？")
        self.assertEqual(before["summary_en"], "Static catalogue Erdős summary")
        self.assertEqual(len(before["materials"]), 1)
        with self.store._lock:
            row = self.store._conn.execute("SELECT 1 FROM desk_profiles WHERE slug = 'erdos'").fetchone()
            self.assertIsNone(row)

        # Publish token can partially PATCH non-goldbach seed desk without clobbering untouched fields
        st, patched = self._call(
            "PATCH",
            "/api/v1/desks/erdos",
            {"formula": "E_new(n)", "summary_zh": "更新后的 Erdős 摘要"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, patched)
        self.assertEqual(patched["origin"], "seed")
        self.assertEqual(patched["formula"], "E_new(n)")
        self.assertEqual(patched["summary_zh"], "更新后的 Erdős 摘要")
        self.assertEqual(patched["summary_en"], "Static catalogue Erdős summary")
        self.assertEqual(patched["question_zh"], "静态 Erdős 问题？")
        self.assertEqual(patched["title_zh"], "Erdős 问题集")
        self.assertEqual(len(patched["materials"]), 1)

        # Saved as origin='seed' and does NOT consume MAX_DYNAMIC_DESKS quota
        with self.store._lock:
            prow = self.store._conn.execute(
                "SELECT formula, origin FROM desk_profiles WHERE slug = 'erdos'"
            ).fetchone()
            self.assertEqual(tuple(prow), ("E_new(n)", "seed"))
        with patch.object(policy, "MAX_DYNAMIC_DESKS", 1):
            st, dyn = self._call("POST", "/api/v1/desks", _sample_desk(slug="quota-lab"), token=self.publish_tok)
            self.assertEqual(st, 201, dyn)

        # Explicit blanking of required fields fails with 400; clearing optional materials/background succeeds
        for bad_patch in ({"formula": ""}, {"question_zh": "   "}, {"summary_en": ""}, {"title_zh": ""}):
            st, err = self._call("PATCH", "/api/v1/desks/erdos", bad_patch, token=self.publish_tok)
            self.assertEqual(st, 400, f"expected 400 for {bad_patch}, got {st}: {err}")
        st, cleared = self._call(
            "PATCH",
            "/api/v1/desks/erdos",
            {"materials": [], "background_zh": "", "background_en": ""},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, cleared)
        self.assertEqual(cleared["materials"], [])
        self.assertEqual(cleared["background_zh"], "")
        self.assertEqual(cleared["background_en"], "")

        # Publish token still CANNOT change seed desk visibility (requires admin)
        st, err = self._call(
            "PATCH",
            "/api/v1/desks/erdos",
            {"formula": "E_2(n)", "visibility": "reserve"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 403, err)

        # No-op visibility in same PATCH is still allowed for publish
        st, noop_vis = self._call(
            "PATCH",
            "/api/v1/desks/erdos",
            {"formula": "E_2(n)", "visibility": "public"},
            token=self.publish_tok,
        )
        self.assertEqual(st, 200, noop_vis)
        self.assertEqual(noop_vis["formula"], "E_2(n)")


class DynamicDeskThreeDbAndReverseTests(unittest.TestCase):
    """Verify dynamic desk creation under real three-db workspace + catalogue reload + lossless reverse export."""

    def _build_three_db_fixture(
        self,
        parent: Path,
        *,
        problems_payload: dict | None = None,
    ) -> tuple[Path, Path, Path]:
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
        (snapshot_dir / "problems.json").write_text(
            json.dumps(problems_payload or {}, ensure_ascii=False),
            encoding="utf-8",
        )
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

        deploy_dir = str(ROOT / "deploy")
        if deploy_dir not in sys.path:
            sys.path.insert(0, deploy_dir)
            self.addCleanup(lambda: sys.path.remove(deploy_dir) if deploy_dir in sys.path else None)

        with closing(sqlite3.connect(work / convert.CORE)) as rdb:
            rdb.row_factory = sqlite3.Row
            documents = serve_sqlite_3db.catalogue(rdb, snapshot_dir)

        spec = importlib.util.spec_from_file_location(mod_name, ROOT / "deploy" / "server.py")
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

        # Public listing and detail APIs immediately reflect points_base
        st, raw = call("GET", "/problems/bounty-lab/api/tasks?view=compact&limit=10")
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

    def test_three_db_seed_desk_profile_override_hot_reload_and_reverse_export(self):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        parent = Path(tmp_dir.name).resolve()
        seed_problems = {
            "erdos": {
                "title": {"zh": "Erdős 静态标题", "en": "Erdős Static Title"},
                "question": {"zh": "原始静态问题？", "en": "Original static question?"},
                "summary": {"zh": "原始静态摘要。", "en": "Original static summary."},
                "formula": "E_static(n)",
                "background": {"zh": "原始静态背景。", "en": "Original static background."},
                "materials": [
                    {"zh": "原始资料", "en": "Original ref", "url": "https://www.erdosproblems.com/"}
                ],
                "roadmap": [],
                "gaps": [],
            }
        }
        work, snapshot_dir, _ = self._build_three_db_fixture(parent, problems_payload=seed_problems)
        mod = self._boot_three_db_server(parent, work, snapshot_dir, "goldbach_server_3db_seed_override_test")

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

        pub_tok = mod.CONTROL_PLANE.store.issue_token("seed-editor", ["publish"])["token"]
        admin_tok = mod.CONTROL_PLANE.store.issue_token("seed-admin", ["admin", "publish"])["token"]

        # 1. Unedited reserve seed desk returns merged static baseline via GET without touching desk_profiles
        st, raw = call("GET", "/api/v1/desks/erdos", token=pub_tok)
        self.assertEqual(st, 200, raw)
        detail = json.loads(raw)
        self.assertEqual(detail["origin"], "seed")
        self.assertEqual(detail["visibility"], "reserve")
        self.assertEqual(detail["title_zh"], "Erdős 静态标题")
        self.assertEqual(detail["formula"], "E_static(n)")
        self.assertEqual(detail["question_zh"], "原始静态问题？")
        self.assertEqual(len(detail["materials"]), 1)
        with mod.CONTROL_PLANE.store._lock:
            self.assertFalse(mod.CONTROL_PLANE.store._has_desk_profiles_locked())

        # 2. Publish token can edit profile while reserve (preserving untouched static fields)
        st, raw = call(
            "PATCH",
            "/api/v1/desks/erdos",
            body={"formula": "E_live(n)", "summary_zh": "上线前修订摘要。"},
            token=pub_tok,
        )
        self.assertEqual(st, 200, raw)
        edited = json.loads(raw)
        self.assertEqual(edited["origin"], "seed")
        self.assertEqual(edited["formula"], "E_live(n)")
        self.assertEqual(edited["summary_zh"], "上线前修订摘要。")
        self.assertEqual(edited["question_zh"], "原始静态问题？")
        self.assertEqual(len(edited["materials"]), 1)

        # 3. Admin promotes reserve -> public; promoted page picks up saved desk_profiles override immediately
        st, raw = call("POST", "/api/v1/desks/erdos/visibility", body={"visibility": "public"}, token=admin_tok)
        self.assertEqual(st, 200, raw)
        st, html = call("GET", "/problems/erdos/?lang=zh")
        self.assertEqual(st, 200)
        text = html.decode("utf-8")
        self.assertIn("E_live(n)", text)
        self.assertIn("上线前修订摘要。", text)
        self.assertIn("原始静态问题？", text)
        self.assertIn("原始资料", text)

        # 4. Live PATCH on public seed desk refreshes HTML immediately WITHOUT flushing goldbach BoardCache
        gold_cache_before = mod.BOARD_CACHE
        st, raw = call(
            "PATCH",
            "/api/v1/desks/erdos",
            body={
                "question_zh": "热更新后的问题？",
                "question_en": "Hot-reloaded question?",
                "materials": [],
                "background_zh": "",
                "background_en": "",
            },
            token=pub_tok,
        )
        self.assertEqual(st, 200, raw)
        self.assertIs(mod.BOARD_CACHE, gold_cache_before)

        st, html_zh = call("GET", "/problems/erdos/?lang=zh")
        self.assertEqual(st, 200)
        zh_text = html_zh.decode("utf-8")
        self.assertIn("热更新后的问题？", zh_text)
        self.assertIn("E_live(n)", zh_text)
        self.assertNotIn("原始资料", zh_text)

        st, dir_html = call("GET", "/problems/?lang=en")
        self.assertEqual(st, 200)
        self.assertIn("Hot-reloaded question?", dir_html.decode("utf-8"))

        # 5. Cold three-DB reload (serve_sqlite_3db.catalogue) persists seed override and cleared materials
        reloaded = serve_sqlite_3db.catalogue(mod.CONTROL_PLANE.store._conn, snapshot_dir)
        self.assertEqual(reloaded["erdos"]["formula"], "E_live(n)")
        self.assertEqual(reloaded["erdos"]["question"]["zh"], "热更新后的问题？")
        self.assertEqual(reloaded["erdos"]["question"]["en"], "Hot-reloaded question?")
        self.assertEqual(reloaded["erdos"]["summary"]["zh"], "上线前修订摘要。")
        self.assertNotIn("materials", reloaded["erdos"])
        self.assertNotIn("background", reloaded["erdos"])

        # 6. Lossless reverse export preserves desk_profiles with origin='seed'
        httpd.shutdown()
        httpd.server_close()
        mod.stop_background_threads()
        restored = parent / "restored-seed"
        summary = phase1_reverse.export(work, restored)
        self.assertIn("goldbach.sqlite3", summary)
        with closing(sqlite3.connect(restored / "control-plane" / "platform.sqlite3")) as rdb:
            prow = rdb.execute("SELECT formula, origin, materials_json FROM desk_profiles WHERE slug='erdos'").fetchone()
            self.assertEqual(prow, ("E_live(n)", "seed", "[]"))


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

        deploy_dir = str(ROOT / "deploy")
        added_path = deploy_dir not in sys.path
        if added_path:
            sys.path.insert(0, deploy_dir)
            self.addCleanup(lambda: sys.path.remove(deploy_dir) if deploy_dir in sys.path else None)

        spec = importlib.util.spec_from_file_location("goldbach_server_dyn_test", ROOT / "deploy" / "server.py")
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
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["tasks"], [])

        st, _, body = self._http("GET", "/problems/collatz-lab/join-zh.txt")
        self.assertEqual(st, 200)
        self.assertIn("collatz-lab", body.decode("utf-8"))

        # 3. Publish a task onto the new desk and verify it shows up on the new desk's tasks API
        st, _, raw = self._http(
            "POST",
            "/api/v1/tasks",
            body={
                "desk": "collatz-lab",
                "skip_lean_check": True,
                "id": "L-collatz-lab-base",
                "route_id": "stopping-time",
                "statement": "∀ n : Nat, n = n",
                "plain_statement": {"zh": "基础恒等式", "en": "Base identity"},
            },
            token=admin_tok,
        )
        self.assertEqual(st, 201, raw)
        st, _, body = self._http("GET", "/problems/collatz-lab/api/tasks?view=compact&limit=5")
        self.assertEqual(st, 200)
        self.assertEqual([t["id"] for t in json.loads(body)["tasks"]], ["L-collatz-lab-base"])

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
        spec2 = importlib.util.spec_from_file_location("goldbach_server_dyn_test_reloaded", ROOT / "deploy" / "server.py")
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


if __name__ == "__main__":
    unittest.main()
