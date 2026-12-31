"""Regression tests for Batch 3 P0-1 and P0-2 performance optimizations."""

from __future__ import annotations

from contextlib import closing, contextmanager
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error

from deploy.desk import Desk
from deploy.web import core_postgres
from deploy.web.control_plane import _task_reads, project_github, scoring_tiers, three_db as cp_three_db
from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.project import Project
from deploy.web.control_plane.project_worker import Worker
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.routes import desks as desk_routes, projects as project_routes, tasks as task_routes
from deploy.web.control_plane.routes.request import Request
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk import postgres_scope, three_db as desk_three_db, three_db_lifecycle as lifecycle_mod
from deploy.web.projects import PROJECTS

from tests.support.sqlite import bootstrap, database, raw_copy


class _CaptureHandler:
    def __init__(self, headers=None, body=b"{}"):
        self.headers = dict(headers or {})
        self.body = body
        self.replies: list[tuple[int, bytes, str, dict]] = []

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.replies.append((status, body, content_type, kwargs))


def _insert_task(store: PlatformStore, task_id: str, *, desk: str = "goldbach", status: str = "open") -> None:
    now = int(time.time())
    with store._tx():
        store._conn.execute(
            """
            INSERT INTO tasks(
                id, desk, module, file, statement, statement_sha256,
                origin, depth, status, visibility, points_base, opened_at,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, 'dynamic', 0, ?, 'public', 1, ?, ?, ?)
            """,
            (
                task_id, desk, f"Mod.{task_id.replace('-', '_')}", f"{task_id}.lean",
                f"theorem t_{task_id.replace('-', '_')} : True := trivial",
                f"sha_{task_id}", status, now, now, now,
            ),
        )


class Batch3CatalogueEpochAndCacheTests(unittest.TestCase):
    def test_operational_writes_preserve_catalogue_epoch_and_caches(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                _insert_task(store, "L-ep-1")
                store._pg_task_read_cache_enabled = lambda: True

                # Populate catalogue caches.
                list_calls = 0

                def build_list():
                    nonlocal list_calls
                    list_calls += 1
                    return {"total": 1, "tasks": [{"id": "L-ep-1"}]}

                desks_calls = 0

                def build_desks():
                    nonlocal desks_calls
                    desks_calls += 1
                    return {"desks": [{"slug": "goldbach"}]}

                detail_calls = 0

                def load_detail():
                    nonlocal detail_calls
                    detail_calls += 1
                    return {"id": "L-ep-1", "desk": "goldbach"}

                store.get_cached_public_task_list_json(("k",), build_list)
                store.get_cached_public_desks_json(build_desks)
                store.get_cached_public_task_detail("L-ep-1", 1, load_detail)
                store.get_cached_public_task_detail("L-missing", 1, lambda: None)
                hidden_before = store.hidden_desk_slugs()
                self.assertEqual(hidden_before, set())
                self.assertIsNone(store.active_hard_flag_for_task("L-ep-1"))
                self.assertIsNotNone(store._active_hard_flags_cache)
                self.assertIsNotNone(store._hidden_desk_slugs_cache)
                self.assertEqual(store.verified_proof_count(), 0)
                self.assertIn("proofs", store._overview_cache)

                cat_epoch = store._catalogue_epoch
                write_epoch = store._write_epoch

                # Token & actor operational writes must NOT bump _catalogue_epoch.
                tok = store.issue_token("worker-op", ["submit"])
                store.update_token_scopes(tok["token_id"], ["submit", "publish"])
                store.revoke_token(tok["token_id"])
                self.assertEqual(store._catalogue_epoch, cat_epoch)
                self.assertGreater(store._write_epoch, write_epoch)

                # Queue / dispatch / cancel / rejected CI v4 writes must NOT bump _catalogue_epoch.
                now = int(time.time())
                with store._tx(catalogue=False):
                    store._conn.execute(
                        """
                        INSERT INTO submissions(
                            id, desk, task_id, kind, module, entry_file, actor_id, handle,
                            model, harness, harness_version, bundle_sha256, file_count, total_bytes,
                            files_json, uses_grh, priority, state, created_at
                        ) VALUES('sub1','goldbach','L-ep-1','prove','M1','M1.lean',?,'worker-op',
                                 'm','h','1','b',1,10,'[]',0,0,'queued',?)
                        """,
                        (tok["actor_id"], now),
                    )
                    store._conn.execute(
                        """
                        INSERT INTO jobs(
                            id, kind, desk, target_id, state, ci_backend, payload_json, created_at
                        ) VALUES('job1','verify','goldbach','sub1','queued','v4',?,?)
                        """,
                        (json.dumps({"task_id": "L-ep-1", "desk": "goldbach"}), now),
                    )
                store.mark_ci_v4_dispatched_many(["job1"])
                store.apply_ci_v4_event({
                    "event_id": "ev-run", "job_id": "job1", "event_type": "running", "phase": "compiling", "attempt": 1
                })
                store.apply_ci_v4_event({
                    "event_id": "ev-rej", "job_id": "job1", "event_type": "completed",
                    "verdict": "rejected", "diagnostic": "type mismatch", "attempt": 1,
                })
                store.prune_leck_observations()
                self.assertEqual(store._catalogue_epoch, cat_epoch)

                # All catalogue caches MUST still hit!
                store.get_cached_public_task_list_json(("k",), build_list)
                store.get_cached_public_desks_json(build_desks)
                store.get_cached_public_task_detail("L-ep-1", 1, load_detail)
                self.assertEqual((list_calls, desks_calls, detail_calls), (1, 1, 1))
                self.assertIsNotNone(store._active_hard_flags_cache)
                self.assertIsNotNone(store._hidden_desk_slugs_cache)
                self.assertIn("proofs", store._overview_cache)

                # A real catalogue write (hard flag / desk / task) MUST bump _catalogue_epoch and clear caches.
                store.create_hard_flag(
                    task_id="L-ep-1",
                    reason_short="深层解析估计",
                    model="gpt-5",
                    flagger={"handle": "alice", "github_uid": 101},
                )
                self.assertEqual(store._catalogue_epoch, cat_epoch + 1)
                self.assertIsNone(store._active_hard_flags_cache)
                self.assertIsNone(store._desks_cache)
                self.assertIsNone(store._hidden_desk_slugs_cache)
                self.assertEqual(store._task_list_cache, {})
                self.assertEqual(store._task_detail_cache, {})
                flag = store.active_hard_flag_for_task("L-ep-1")
                self.assertIsNotNone(flag)
                self.assertEqual(flag["task_id"], "L-ep-1")
                # Returned copy must not mutate cached entry.
                flag["reason_short"] = "mutated"
                self.assertEqual(store.active_hard_flag_for_task("L-ep-1")["reason_short"], "深层解析估计")
            finally:
                store.close()

    def test_public_task_list_cache_serves_publish_and_admin_callers_for_public_visibility(self):
        now = time.time()
        with (
            mock.patch.object(task_routes, "time", SimpleNamespace(time=lambda: now)),
            tempfile.TemporaryDirectory() as folder,
        ):
            store = PlatformStore(Path(folder) / "cp")
            try:
                plane = ControlPlane(store, public_origin="https://example.test", start_ci_v4_dispatcher=False)
                store._pg_task_read_cache_enabled = lambda: True

                calls = 0
                orig_list = store.list_tasks

                def counting_list(**kwargs):
                    nonlocal calls
                    calls += 1
                    return orig_list(**kwargs)

                store.list_tasks = counting_list

                # 1. Anonymous public call populates cache.
                plane._authenticate_task_reader = lambda _h: {"scopes": []}
                h1 = _CaptureHandler()
                task_routes.list_tasks(Request(plane=plane, handler=h1, method="GET", path="/api/v1/tasks", query={"summary": ["1"]}))
                self.assertEqual(calls, 1)
                etag = h1.replies[0][3]["etag"]

                # 2. Admin / publish caller requesting default public view hits the SAME cache & 304!
                plane._authenticate_task_reader = lambda _h: {"scopes": ["admin", "publish"]}
                h2 = _CaptureHandler({"If-None-Match": etag})
                task_routes.list_tasks(Request(plane=plane, handler=h2, method="GET", path="/api/v1/tasks", query={"summary": ["1"]}))
                self.assertEqual(calls, 1)
                self.assertEqual(h2.replies[0][0], 304)

                # 3. Admin caller requesting visibility=reserve bypasses the public cache.
                h3 = _CaptureHandler()
                task_routes.list_tasks(
                    Request(plane=plane, handler=h3, method="GET", path="/api/v1/tasks",
                            query={"summary": ["1"], "visibility": ["reserve"]})
                )
                self.assertEqual(calls, 2)
                self.assertEqual(h3.replies[0][0], 200)
            finally:
                store.close()

    def test_public_desks_cache_coalesces_returns_304_and_invalidates_on_catalogue_write(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                plane = ControlPlane(store, public_origin="https://example.test", start_ci_v4_dispatcher=False)
                store._pg_task_read_cache_enabled = lambda: True

                started = threading.Event()
                release = threading.Event()
                calls = 0
                lock = threading.Lock()
                orig = store.list_desks

                def slow_desks(**kwargs):
                    nonlocal calls
                    with lock:
                        calls += 1
                        cur = calls
                    if cur == 1:
                        started.set()
                        release.wait(timeout=3.0)
                    return orig(**kwargs)

                store.list_desks = slow_desks

                handlers = [_CaptureHandler() for _ in range(4)]

                def invoke(h, query=None):
                    req = Request(plane=plane, handler=h, method="GET", path="/api/v1/desks", query=query or {})
                    desk_routes.list_desks(req)

                threads = [threading.Thread(target=invoke, args=(h,)) for h in handlers]
                for t in threads:
                    t.start()
                self.assertTrue(started.wait(timeout=2.0))
                time.sleep(0.05)
                release.set()
                for t in threads:
                    t.join(timeout=3.0)

                self.assertEqual(calls, 1)
                self.assertTrue(all(h.replies[0][0] == 200 for h in handlers))
                etag = handlers[0].replies[0][3]["etag"]

                # Conditional 304 hit.
                h_304 = _CaptureHandler({"If-None-Match": etag})
                invoke(h_304)
                self.assertEqual(calls, 1)
                self.assertEqual(h_304.replies[0][0], 304)

                # Non-catalogue write keeps cache warm.
                store._invalidate_read_caches(catalogue=False)
                h_warm = _CaptureHandler({"If-None-Match": etag})
                invoke(h_warm)
                self.assertEqual(calls, 1)
                self.assertEqual(h_warm.replies[0][0], 304)

                # Catalogue write invalidates immediately.
                store._invalidate_read_caches(catalogue=True)
                h_fresh = _CaptureHandler()
                invoke(h_fresh)
                self.assertEqual(calls, 2)
                self.assertEqual(h_fresh.replies[0][0], 200)
            finally:
                store.close()


class Batch3PostgresSqlAndArchiveTests(unittest.TestCase):
    def test_postgres_ranked_ids_splits_empty_deps_and_optimizes_open_only(self):
        captured = {}

        class _FakeCursor:
            def fetchall(self):
                return [(0, 0, None)]

        class _FakeDb:
            def execute(self, sql, params):
                captured["sql"] = sql
                captured["params"] = params
                return _FakeCursor()

        counts, ids = _task_reads._postgres_ranked_ids(
            _FakeDb(), "t.status = ?", (1000, 1000, "open"), False, 0, 10, sort="points_desc", open_only=True
        )
        self.assertEqual((counts, ids), (_task_reads.TaskCounts(0), []))
        sql = captured["sql"]
        self.assertIn("dep_ranked AS (", sql)
        self.assertIn("WHERE COALESCE(depends_on_json, '') IN ('[]', '')", sql)
        self.assertIn("WHERE COALESCE(t.depends_on_json, '') NOT IN ('[]', '')", sql)
        self.assertIn("CASE WHEN t.depends_on_json NOT IN ('[]', '') THEN t.depends_on_json::json END", sql)
        # Open-only fast path must skip verified_proofs subquery and metadata_json::jsonb cast.
        self.assertNotIn("verified_proofs", sql)
        self.assertNotIn("settled_at", sql)
        # Ensure PG translator handles the SQL cleanly.
        translated = core_postgres.translate(sql, "core_test")
        self.assertIn("%s", translated)

    def test_archive_module_candidates_and_pg_pk_lookup(self):
        data = {
            "files": [
                {"path": "lean/Conjectures/Goldbach/Sample.lean"},
                {"path": "lean/Conjectures/Goldbach/Sample/Helper.lean"},
                {"path": "lean/Conjectures/Goldbach/Unrelated.lean"},
                {"path": "README.md"},
            ]
        }
        cands = cp_three_db._archive_module_candidates(None, "verify", data, "sub1", "Conjectures.Goldbach.Sample")
        self.assertEqual(cands, ["Conjectures.Goldbach.Sample", "Conjectures.Goldbach.Sample.Helper"])
        self.assertEqual(
            cp_three_db._archive_module_candidates(None, "assembly", {}, "asm1", "Conjectures.Goldbach.Asm1"),
            ["Conjectures.Goldbach.Asm1"],
        )

        executed = []

        class _FakePgDb:
            pg = object()

            def execute(self, sql, params):
                executed.append((sql, params))
                return SimpleNamespace(fetchall=lambda: [("Conjectures.Goldbach.Sample", None)])

        rows = cp_three_db._select_archive_proof_rows(_FakePgDb(), "goldbach", "sub1", "Conjectures.Goldbach.Sample", cands)
        self.assertEqual(len(rows), 1)
        self.assertIn("module = ANY(?::text[])", executed[0][0])
        self.assertNotIn("instr(", executed[0][0])


class Batch3DeskLifecycleAndPrepareTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        receipt = bootstrap(self.work)
        (self.work / "workspace.json").write_text(json.dumps(receipt), encoding="utf-8")
        self.core = lifecycle_mod.Lifecycle(self.work)
        self.now = 1800000000
        with database(self.work / "goldbach.sqlite3") as db:
            row = db.execute(
                "SELECT id, statement_sha256 FROM lifecycle_tasks WHERE desk='goldbach' AND status='open' LIMIT 1"
            ).fetchone()
        self.gap_id, self.gap_sha = row[0], row[1]

    def test_display_core_snapshot_uses_single_query_and_preserves_all_states(self):
        # 1. Normal register + renew should execute only 1 core SELECT per display call.
        queries: list[str] = []
        orig_connect = lifecycle_mod._connect

        def tracing_connect(path, write=False, *, spare_for=None):
            conn = orig_connect(path, write=write, spare_for=spare_for)
            if path == self.core.core_path:
                conn.set_trace_callback(lambda s: queries.append(s))
            return conn

        with mock.patch.object(lifecycle_mod, "_connect", side_effect=tracing_connect):
            st, reg = self.core.display("register", uid=42, handle="Alice", desk="goldbach", gap=self.gap_id, now=self.now)
            self.assertEqual(st, 200)
            self.assertEqual(reg["gap_status"], "open")
            queries.clear()
            st2, ren = self.core.display(
                "renew", uid=42, handle="Alice", desk="goldbach", lease_id=reg["lease_id"], now=self.now + 60
            )
            self.assertEqual(st2, 200)
            self.assertEqual(ren["gap"], self.gap_id)
            selects = [q for q in queries if "lifecycle_workspace" not in q and q.strip().upper().startswith(("SELECT", "WITH"))]
            self.assertEqual(len(selects), 1)

        # 2. Unknown gap returns 404.
        st_unk, body_unk = self.core.display("register", uid=42, handle="Alice", desk="goldbach", gap="L-no-such", now=self.now)
        self.assertEqual((st_unk, body_unk["error"]), (404, "unknown_gap"))

        # 3. Banned user returns 403 account_banned even for an unknown gap.
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute(
                "INSERT INTO actor_bans(actor_key, github_uid, handle, reason, created_at, expires_at) VALUES('uid:99', 99, 'Bob', 'spam', ?, NULL)",
                (self.now,),
            )
        st_ban, body_ban = self.core.display("register", uid=99, handle="Bob", desk="goldbach", gap="L-no-such", now=self.now)
        self.assertEqual((st_ban, body_ban["error"], body_ban["permanent"]), (403, "account_banned", True))

        # 4. Proved via assembled_proofs closes the task as 'proved'.
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute("INSERT INTO assembled_proofs(desk, gap, run, certificate) VALUES('goldbach', ?, 1, '{}')", (self.gap_id,))
        st_asm, body_asm = self.core.display("register", uid=42, handle="Alice", desk="goldbach", gap=self.gap_id, now=self.now)
        self.assertEqual((st_asm, body_asm["error"], body_asm["gap_status"]), (409, "task_closed", "proved"))

        # 5. Open reward pool window allows display with reward_window_open.
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute(
                "INSERT INTO reward_pools(desk, id, target, version, opener, points, opened_at, closes_at) VALUES('goldbach', 1, ?, ?, 'op', 10, ?, ?)",
                (self.gap_id, self.gap_sha, self.now - 10, self.now - 10 + 3600),
            )
        st_pool, body_pool = self.core.display("register", uid=42, handle="Alice", desk="goldbach", gap=self.gap_id, now=self.now)
        self.assertEqual((st_pool, body_pool["gap_status"]), (200, "reward_window_open"))

    def test_prepare_task_direct_task_and_gap_is_resolved_on_three_db_desk(self):
        import hashlib
        with database(self.work / "goldbach.sqlite3") as db:
            t_row = db.execute(
                "SELECT id, statement, module, file FROM tasks WHERE desk='goldbach' AND id=?",
                (self.gap_id,),
            ).fetchone()
            real_sha = hashlib.sha256(t_row[1].encode("utf-8")).hexdigest()
            db.execute(
                "UPDATE tasks SET statement_sha256=? WHERE desk='goldbach' AND id=?",
                (real_sha, self.gap_id),
            )
        gap_def = {
            "id": t_row[0],
            "statement": t_row[1],
            "module": t_row[2],
            "file": t_row[3],
            "role": "lemma",
            "dynamic": True,
            "points": 1,
        }
        desk = Desk.from_three_db(self.core, [gap_def], b"secret", slug="goldbach")
        with desk.transaction() as conn:
            st, res = desk.direct_task(conn, {"gap": self.gap_id, "kind": "prove"}, now=self.now)
            self.assertEqual(st, 200)
            self.assertEqual(res["gap"]["id"], self.gap_id)
            self.assertFalse(desk.gap_is_resolved(conn, self.gap_id))

        # Mark proved via verdicts and confirm both direct_task and gap_is_resolved detect it.
        verdict_body = json.dumps({"lemma_id": self.gap_id, "verdict": "ACCEPTED", "kind": "prove"}).encode()
        with database(self.work / "goldbach.sqlite3") as db:
            db.execute("INSERT INTO verdicts(desk, run_id, attempt, body) VALUES('goldbach', 999, 1, ?)", (verdict_body,))
        with desk.transaction() as conn:
            self.assertTrue(desk.gap_is_resolved(conn, self.gap_id))
            st2, res2 = desk.direct_task(conn, {"gap": self.gap_id, "kind": "prove"}, now=self.now)
            self.assertEqual((st2, res2["error"]), (409, "task_closed"))

    def test_pg_connections_skip_duplicate_identity_query_and_check_workspace(self):
        class _FakePgConn:
            pg = object()

            def __init__(self, workspace):
                self.workspace = workspace
                self.in_transaction = False
                self.executed = []

            def execute(self, sql, args=()):
                self.executed.append(sql)
                return SimpleNamespace(fetchone=lambda: None)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        good = _FakePgConn(self.core._workspace)
        with mock.patch.object(lifecycle_mod, "_connect", return_value=good):
            with self.core._db(self.core.core_path) as db:
                self.assertIs(db, good)
        self.assertFalse(any("lifecycle_workspace" in s for s in good.executed))

        bad = _FakePgConn("wrong-workspace")
        with mock.patch.object(lifecycle_mod, "_connect", return_value=bad):
            with self.assertRaises(lifecycle_mod.LifecycleError):
                with self.core._db(self.core.core_path):
                    pass

    def test_display_and_prepare_sql_translate_cleanly_for_postgres(self):
        # Verify display snapshot SQL translates cleanly via core_postgres.translate.
        captured = []

        class _CapDb:
            def execute(self, sql, params):
                captured.append(sql)
                return SimpleNamespace(fetchone=lambda: None)

        lifecycle_mod.Lifecycle._display_core_snapshot(_CapDb(), 1, "a", "goldbach", "L-1", 1000)
        translated = core_postgres.translate(captured[0], "core_test")
        self.assertIn("core_json_bytea", translated)
        self.assertIn("ON TRUE", translated)

        # Verify gap_is_resolved combined SQL and _prepare_single_gap SQL validate on SQLite projection model.
        fields = (
            ("assembled_proofs", ("gap", "certificate")),
            ("goldbach_leases", ("pr", "head", "run_id", "handle", "target_module", "kind", "verdict", "gap")),
            ("verdicts", ("run_id", "attempt", "body")),
        )
        m = postgres_scope._ProjectionModel(fields)
        m.check(
            """SELECT 1 WHERE EXISTS(SELECT 1 FROM assembled_proofs WHERE gap IN (?))
               OR EXISTS(SELECT 1 FROM goldbach_leases WHERE kind='refute' AND verdict='ACCEPTED' AND gap IN (?))
               OR EXISTS(SELECT 1 FROM verdicts
                         WHERE json_extract(CAST(body AS TEXT),'$.lemma_id') IN (?)
                           AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                           AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove')""",
            3,
        )
        m.check(
            """SELECT r.has_ref, r.pr, r.head, r.run_id, r.handle, r.target_module,
                      (SELECT certificate FROM assembled_proofs WHERE gap=? LIMIT 1) AS asm_cert
               FROM (SELECT 1) AS _one
               LEFT JOIN (
                   SELECT 1 AS has_ref, pr, head, run_id, handle, target_module FROM goldbach_leases
                   WHERE kind='refute' AND verdict='ACCEPTED' AND gap=? ORDER BY run_id ASC LIMIT 1
               ) r ON TRUE""",
            2,
        )


class Batch3ProjectLiuxivPerfTests(unittest.TestCase):
    def test_project_work_eliminates_n_plus_1_and_runs_read_only_off_lock(self):
        cfg = dict(PROJECTS["liuxiv"], phase="active")
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                now = int(time.time())
                with store._tx():
                    store._conn.execute(
                        "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES('liuxiv', 'L', 'L', ?)",
                        (now,),
                    )
                with store._tx(catalogue=False):
                    p = Project(store._conn, "liuxiv", cfg, now)
                    p.join(1, "Alice")
                    # Seed 10 chained tasks where T000001 is done and T000002..T000010 depend on prior tasks.
                    p.save("task", "T000001", {
                        "id": "T000001", "module": "BaseMod", "goal": "g1", "location": "s1",
                        "source": cfg["papers"][0]["url"], "dependencies": [], "acceptance": "a",
                        "state": "done", "revision": 1, "issue": None, "files": ["lean/Conjectures/Liuxiv/BaseMod.lean"],
                        "published_at": now - 600, "done_at": now - 300, "delivery": 1,
                    })
                    for i in range(2, 11):
                        tid = f"T{i:06d}"
                        prev = f"T{i - 1:06d}"
                        p.save("task", tid, {
                            "id": tid, "module": f"Mod{i:02d}X", "goal": f"g{i}", "location": f"s{i}",
                            "source": cfg["papers"][0]["url"], "dependencies": [prev], "acceptance": "a",
                            "state": "published", "revision": 1, "issue": None, "published_at": now - 100,
                        })
                    p.claim(1, "T000002")

                # Verify work() performs zero per-task get("task", ...) queries!
                with store._tx(catalogue=False):
                    p = Project(store._conn, "liuxiv", cfg, now)
                    task_gets = []
                    orig_get = p.get

                    def spy_get(kind, key):
                        if kind == "task":
                            task_gets.append(key)
                        return orig_get(kind, key)

                    p.get = spy_get
                    res = p.work(1)
                    self.assertEqual(task_gets, [])
                    self.assertEqual(res["task"]["id"], "T000002")
                    self.assertEqual(res["dependency_imports"], ["import Conjectures.Liuxiv.BaseMod"])

                # Now member 1 has a reserved draft; POST /projects/liuxiv/work MUST skip _tx()!
                plane = ControlPlane(store, public_origin="https://example.test", start_ci_v4_dispatcher=False)
                plane._read_json = lambda _h: {}
                plane._authenticate_hard_flag_user = lambda _h, require_csrf=True: {"github_uid": 1, "handle": "Alice"}
                cat_epoch = store._catalogue_epoch
                write_epoch = store._write_epoch
                h = _CaptureHandler(body=b"{}")
                with mock.patch.dict(project_routes.PROJECTS, {"liuxiv": cfg}), \
                     mock.patch.object(store, "_tx", side_effect=AssertionError("read-only /work must not call _tx")):
                    req = Request(plane=plane, handler=h, method="POST", path="/api/v1/projects/liuxiv/work", query={})
                    project_routes.participant(req, "liuxiv", "work")
                self.assertEqual(h.replies[0][0], 200)
                self.assertEqual(store._catalogue_epoch, cat_epoch)
                self.assertEqual(store._write_epoch, write_epoch)

                # Member 2 without a draft falls back to _tx(catalogue=False), preserving _catalogue_epoch.
                with store._tx(catalogue=False):
                    Project(store._conn, "liuxiv", cfg, now).join(2, "Bob")
                plane._authenticate_hard_flag_user = lambda _h, require_csrf=True: {"github_uid": 2, "handle": "Bob"}
                cat_epoch = store._catalogue_epoch
                h2 = _CaptureHandler(body=b"{}")
                with mock.patch.dict(project_routes.PROJECTS, {"liuxiv": cfg}):
                    req2 = Request(plane=plane, handler=h2, method="POST", path="/api/v1/projects/liuxiv/work", query={})
                    project_routes.participant(req2, "liuxiv", "work")
                self.assertEqual(h2.replies[0][0], 200)
                self.assertEqual(store._catalogue_epoch, cat_epoch)

                # Worker.readonly() uses _read_core() off _tx().
                w = Worker(store, "liuxiv", cfg, api=lambda *a, **kw: {})
                with mock.patch.object(store, "_tx", side_effect=AssertionError("readonly must not call _tx")):
                    with w.readonly() as p_ro:
                        self.assertEqual(p_ro.member(1)["handle"], "Alice")
                        self.assertEqual(len(p_ro.rows("task")), 10)
            finally:
                store.close()

    def test_github_tree_cache_and_keepalive_pool(self):
        sha = "a" * 40
        with (
            mock.patch.dict(
                "os.environ",
                GOLDBACH_PROJECT_APP_ID="27",
                GOLDBACH_PROJECT_INSTALLATION_ID="31",
                GOLDBACH_PROJECT_KEY_B64="fixture",
            ),
            mock.patch("deploy.web.control_plane.project_github.jwt", return_value="jwt"),
            mock.patch("deploy.web.control_plane.project_github.request") as mock_req,
        ):
            mock_req.side_effect = [
                {"token": "tok1", "repositories": [{"full_name": "org/repo"}], "permissions": project_github.PERMISSIONS},
                {"truncated": False, "tree": [{"path": "lean", "mode": "040000", "sha": "b" * 40}]},
                {"truncated": True, "tree": [{"path": "big", "mode": "040000", "sha": "c" * 40}]},
                {"truncated": True, "tree": [{"path": "big", "mode": "040000", "sha": "c" * 40}]},
            ]
            gh = project_github.GitHub("org/repo")
            t1 = gh(f"git/trees/{sha}")
            t1["tree"][0]["path"] = "mutated"
            t2 = gh(f"git/trees/{sha}")
            # Second call hits immutable tree cache and returns unmutated copy!
            self.assertEqual(t2["tree"][0]["path"], "lean")
            self.assertEqual(mock_req.call_count, 2)

            # Truncated trees must NOT be cached.
            sha2 = "d" * 40
            gh(f"git/trees/{sha2}")
            gh(f"git/trees/{sha2}")
            self.assertEqual(mock_req.call_count, 4)

        # Keep-alive pool reuses idle GET connection, retries once on RemoteDisconnected, and raises HTTPError on 302.
        created = []

        class _FakeResp:
            def __init__(self, status, body, headers=None, will_close=False):
                self.status = status
                self.reason = "OK" if status == 200 else "Found"
                self._body = body
                self.headers = headers or {}
                self.will_close = will_close

            def read(self):
                return self._body

        class _FakeConn:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = 0
                self.closed = False

            def request(self, method, path, body=None, headers=None):
                self.calls += 1
                self._next = self.responses.pop(0)
                if isinstance(self._next, Exception):
                    raise self._next

            def getresponse(self):
                return self._next

            def close(self):
                self.closed = True

        pool = project_github._KeepAlivePool()
        specs = [
            [
                _FakeResp(200, b'{"ok":1}'),
                _FakeResp(200, b'{"ok":2}'),
                http.client.RemoteDisconnected("closed"),
            ],
            [
                _FakeResp(200, b'{"ok":3}'),
                _FakeResp(302, b'', headers={"Location": "https://evil.example"}),
            ],
        ]

        def make_conn():
            c = _FakeConn(specs.pop(0))
            created.append(c)
            return c

        pool._new_conn = make_conn
        with mock.patch.object(project_github, "_POOL", pool):
            self.assertEqual(project_github.request("repos/o/r/pulls/1", "t"), {"ok": 1})
            self.assertEqual(project_github.request("repos/o/r/pulls/2", "t"), {"ok": 2})
            # Both GETs reused the exact same connection!
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].calls, 2)
            # Stale reused connection drops -> transparently retries on a fresh connection!
            self.assertEqual(project_github.request("repos/o/r/pulls/3", "t"), {"ok": 3})
            self.assertEqual(len(created), 2)
            self.assertTrue(created[0].closed)
            # 302 redirect is rejected with HTTPError (matching NoRedirect).
            with self.assertRaises(urllib.error.HTTPError) as cm:
                project_github.request("repos/o/r/pulls/4", "t")
            self.assertEqual(cm.exception.code, 302)


if __name__ == "__main__":
    unittest.main()
