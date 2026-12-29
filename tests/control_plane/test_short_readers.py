"""Short reads must not exhaust the core pool or split a task's visibility snapshot."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.web import core_postgres as core
from deploy.web.control_plane import _rating_board, _task_reads
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.store import PlatformStore, StoreError
from deploy.web.core_pool import NoSpareSession, SessionPool

from tests.support import postgres as pg
from tests.support.sqlite import bootstrap, raw_copy

requires_pg = unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL test database")


class ShortReaderTests(unittest.TestCase):
    @requires_pg
    def test_project_join_with_restricted_postgres_role(self):
        from deploy.web.control_plane.project import Project
        from deploy.web.control_plane.routes.projects import progress
        from deploy.web.projects import PROJECTS

        store = self.start(postgres=True)
        cfg = PROJECTS["liuxiv"]
        with store._tx():
            db = store._conn
            self.assertFalse(db.execute("SELECT has_schema_privilege(current_schema(), 'CREATE')").fetchone()[0])
            project = Project(db, "liuxiv", cfg, 100)
            self.assertEqual(project.join(42, "First")["roles"], cfg["roles"])
            project.join(43, "Second")
            project.join(44, "Third")
            spec = project.work(42)["template"]
            from tests.control_plane.project_fixtures import PLAN
            spec.update(plan=PLAN, module="GlobalFunctionField", goal="Define F", location="Section 1", acceptance="Check F")
            project.register(12, "a"*40, 42, ["research/projects/liuxiv/tasks/T000001.json"], spec)
        with store._tx():
            project = Project(store._conn, "liuxiv", cfg, 120)
            self.assertEqual(project.renew(42)["roles"], cfg["roles"])
            self.assertEqual(project.work(44)["pr"]["number"], 12)
            self.assertEqual(Project(store._conn, "other", cfg, 120).rows("member"), [])
        self.assertEqual(progress(store, "liuxiv", 120)[0]["goal"], "Define F")
        self.assertEqual(progress(store, "other", 120), [])
        with store._tx():
            db = store._conn
            db.execute("INSERT INTO main.desks(slug,title_zh,title_en,created_at) VALUES('liuxiv','','',1)")
            project = Project(db, "liuxiv", dict(cfg, phase="active"), 130)
            project.review(12, "a"*40, 44, "approve", "checked definition")
            project.verify(12, "a"*40, True)
            project.merged(12, "a"*40, 23)
            task = project.claim(43, "T000001")
            project.register(13, "b"*40, 43, [task["directory"]+"Field.lean"],
                             dict(kind="implementation", id=task["id"], revision=task["revision"]))
            project.review(13, "b"*40, 44, "approve", "checked Lean implementation")
            project.verify(13, "b"*40, True)
            project.merged(13, "b"*40, 23)
        with store._tx():
            db = store._conn
            project = Project(db, "liuxiv", dict(cfg, phase="active"), 140)
            project.merged(13, "b"*40, 23)
            awards = db.execute("SELECT github_uid,points FROM main.point_adjustments "
                                "WHERE desk='liuxiv' ORDER BY id")
            self.assertEqual([tuple(r) for r in awards], [(42, 1), (44, 1), (43, 1), (44, 1)])
        self.assertEqual(progress(store, "liuxiv", 140)[0]["state"], "done")

    def start(self, *, postgres=False):
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.parent / "work"
        self.work.mkdir()
        raw_copy(self.work)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        if postgres:
            creds = self.parent / "credentials"
            creds.mkdir()
            self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_PG_POOL_SIZE="4"))
            pg.PostgresFixture.configure_core(self, creds)
            core.close_pools()
            self.addCleanup(core.close_pools)
        self.store = PlatformStore(self.parent / "vault", three_db_dir=self.work)
        self.addCleanup(self.store.close)
        self.worker = self.enterContext(ThreadPoolExecutor(1))
        return self.store

    def short_connection(self):
        with self.store._read_core(short=True) as db:
            return db

    @requires_pg
    def test_rating_index_only_rebuilds_changed_desks_and_observes_visibility(self):
        store = self.start(postgres=True)
        board = store.list_task_rating_board
        with patch.object(_rating_board, "_build_desk", wraps=_rating_board._build_desk) as build:
            initial = board()
            self.assertEqual({i["task_id"] for i in initial["items"]}, {"g", "h"})
            build.reset_mock()
            self.assertEqual(board(q="not-present")["total"], 0)
            self.assertEqual(board(desk="goldbach")["total"], 1)
            build.assert_not_called()
            # PostgreSQL row versions must catch edits without any clock tick.
            with store._tx():
                store._conn.execute("UPDATE tasks SET metadata_json = ? WHERE id = 'g'",
                                    (json.dumps({"plain_zh": "new public text"}),))
            self.assertEqual(board(q="PUBLIC TEXT")["total"], 1)
            self.assertEqual([c.args[1] for c in build.call_args_list], ["goldbach"])
            with store._tx():
                store._conn.execute("UPDATE tasks SET visibility = 'reserve' WHERE id = 'g'")
            self.assertEqual(board(q="PUBLIC TEXT")["total"], 0)
            self.assertEqual([i["task_id"] for i in board()["items"]], ["h"])

    @requires_pg
    def test_rating_board_refreshes_non_task_inputs_and_private_feedback(self):
        store = self.start(postgres=True)

        def item():
            return store.list_task_rating_board(desk="goldbach", caller_identity_key="reader")["items"][0]

        with store._tx():
            store._conn.execute("UPDATE tasks SET route_id='alpha' WHERE id='g'")
        initial = item()
        with store._tx():
            store._conn.execute(
                """INSERT INTO routes(desk,id,title_zh,title_en,feeds_json,created_at)
                   VALUES('goldbach','alpha','a','a','["beta"]',1)"""
            )
        routed = item()
        self.assertGreater(routed["battle_rating"]["dims"]["I"], initial["battle_rating"]["dims"]["I"])
        with store._tx():
            store._conn.execute(
                """INSERT INTO task_hard_flags(task_id,desk,status,reason_short,flagger_identity,
                                              flagger_handle,model,created_at)
                   VALUES('g','goldbach','approved','test','reviewer','reviewer','test',1)"""
            )
        flagged = item()
        self.assertGreater(flagged["battle_rating"]["dims"]["L"], routed["battle_rating"]["dims"]["L"])
        with store._tx():
            store._conn.execute(
                """INSERT INTO task_ratings(id,task_id,desk,rater_type,identity_key,stars,feedback,
                                           created_at,updated_at)
                   VALUES('r','g','goldbach','human','reader',2,'private',1,1)"""
            )
        rated = item()
        self.assertGreater(rated["battle_rating"]["dims"]["E"], flagged["battle_rating"]["dims"]["E"])
        self.assertEqual(rated["my_rating"]["feedback"], "private")
        with store._tx():
            store._conn.execute("UPDATE task_ratings SET stars=5, feedback='edited' WHERE id='r'")
        with patch.object(_rating_board, "_build_desk", side_effect=AssertionError("unexpected rebuild")):
            edited = item()
            self.assertEqual(edited["my_rating"]["feedback"], "edited")
            self.assertEqual(edited["rating_summary"]["avg_stars"], 5)
        with store._tx():
            store._conn.execute("UPDATE task_ratings SET deleted_at=3 WHERE id='r'")
        self.assertEqual(item()["battle_rating"], flagged["battle_rating"])
        self.assertIsNone(item()["my_rating"])

    @requires_pg
    def test_rating_board_reader_keeps_one_snapshot_without_blocking_writes(self):
        store = self.start(postgres=True)
        entered, release = Event(), Event()
        select = _rating_board._select

        def pause(*args, **kwargs):
            result = select(*args, **kwargs)
            entered.set()
            self.assertTrue(release.wait(5))
            return result

        with patch.object(_rating_board, "_select", side_effect=pause):
            read = self.worker.submit(store.list_task_rating_board, desk="goldbach")
            try:
                self.assertTrue(entered.wait(5))
                with store._tx():
                    store._conn.execute("UPDATE tasks SET metadata_json = ? WHERE id = 'g'",
                                        (json.dumps({"plain_zh": "after refresh"}),))
            finally:
                release.set()
            self.assertNotEqual(read.result(timeout=5)["items"][0]["plain_zh"], "after refresh")
        self.assertEqual(store.list_task_rating_board(q="after refresh")["total"], 1)

    def test_last_slot_is_reserved_and_closed_pool_is_an_error(self):
        pool = SessionPool(1, 0, 60, 600)
        with self.assertRaises(NoSpareSession):
            pool.checkout((), self.fail, None, spare_only=True)
        self.assertEqual(pool.stats()["timeouts"], 0)
        pool.close()
        with self.assertRaisesRegex(sqlite3.OperationalError, "closed"):
            pool.checkout((), self.fail, None, spare_only=True)

    def test_sqlite_point_reads_keep_the_platform_connection_under_contention(self):
        store = self.start()
        ready = Event()

        def read():
            ready.set()
            return self.short_connection()

        with patch.object(store.three_db_lifecycle, "_db", side_effect=AssertionError("unexpected checkout")):
            with store._lock:
                pending = self.worker.submit(read)
                self.assertTrue(ready.wait(5))
            self.assertIs(pending.result(timeout=5), store._conn)

    @requires_pg
    def test_disabled_full_and_last_slot_reuse_the_writer_without_a_pool_wait(self):
        store = self.start(postgres=True)
        self.assertIs(self.short_connection(), store._conn)
        connect = core.connect
        unavailable = Event()

        def borrow(*args, **kwargs):
            try:
                return connect(*args, **kwargs)
            except NoSpareSession:
                unavailable.set()
                raise

        for size, busy in ((0, 0), (1, 0), (3, 2), (3, 3)):
            with self.subTest(size=size, busy=busy), ExitStack() as stack:
                core.close_pools()
                stack.enter_context(patch.dict(os.environ, GOLDBACH_PG_POOL_SIZE=str(size), GOLDBACH_PG_POOL_WAIT="0"))
                for _ in range(busy):
                    stack.enter_context(store._read_core())
                unavailable.clear()
                with patch.object(core, "connect", borrow), store._lock:
                    pending = self.worker.submit(self.short_connection)
                    self.assertTrue(unavailable.wait(5))
                    self.assertFalse(pending.done())
                self.assertIs(pending.result(timeout=5), store._conn)
                stats = core.pool_stats() or {}
                self.assertEqual(stats.get("timeouts", 0), 0)
                self.assertEqual(stats.get("opened", 0), busy)

    @requires_pg
    def test_rollback_reuse_and_shutdown_do_not_retry_the_reader_body(self):
        store = self.start(postgres=True)
        core.close_pools()
        seen = []

        def read(action):
            with store._read_core(short=True) as db:
                self.assertIsNot(db, store._conn)
                seen.append(db.pg)
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
                if action == "error":
                    db.execute("SELECT 1/0")
                if action == "body":
                    raise NoSpareSession("body")
                if action == "close":
                    core.close_pools()
                return db.execute("SELECT 1").fetchone()[0]

        with store._lock:
            with self.assertRaisesRegex(sqlite3.OperationalError, "22012"):
                self.worker.submit(read, "error").result(timeout=5)
            self.assertEqual(core.pool_stats()["busy"], 0)
            with self.assertRaisesRegex(NoSpareSession, "body"):
                self.worker.submit(read, "body").result(timeout=5)
            self.assertEqual(self.worker.submit(read, "close").result(timeout=5), 1)
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(pg is seen[0] for pg in seen))
        self.assertTrue(seen[0].closed)

    @requires_pg
    def test_missing_or_mismatched_workspace_and_permission_errors_propagate(self):
        store = self.start(postgres=True)
        with store._lock:
            for binding in (None, (("core_" + "0" * 32, store._conn.workspace), False)):
                with patch.object(core, "_receipt", return_value=binding):
                    with self.assertRaisesRegex(ValueError, "workspace"):
                        self.worker.submit(store.get_task, "g").result(timeout=5)
            with patch.object(core, "_validate", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(PermissionError, "denied"):
                    self.worker.submit(store.get_task, "g").result(timeout=5)
        self.assertEqual(core.pool_stats()["busy"], 0)

    @requires_pg
    def test_token_checks_still_wait_for_revocation_and_nested_reads_follow_rollback(self):
        store = self.start(postgres=True)
        cp = ControlPlane(store, public_origin="", ci_v4_client=SimpleNamespace(token=""),
                          start_ci_v4_dispatcher=False)
        token = store.issue_token("author", ["publish"])

        def request(auth=False):
            headers = {"Authorization": "Bearer " + token["token"]} if auth else {}
            replies = []
            cp.handle_request(SimpleNamespace(path="/api/v1/tasks/g", headers=headers,
                                              reply=lambda code, *_args, **_kw: replies.append(code)), "GET")
            return replies

        hide = "UPDATE tasks SET visibility='reserve' WHERE id='g'"
        with self.assertRaisesRegex(RuntimeError, "undo"):
            with store._tx():
                store._conn.execute(hide)
                self.assertIs(self.short_connection(), store._conn)
                self.assertEqual(request(), [404])
                self.assertEqual(self.worker.submit(request).result(timeout=5), [200])
                raise RuntimeError("undo")
        self.assertEqual(request(), [200])
        with store._tx():
            store._conn.execute(hide)
        self.assertEqual(request(True), [200])
        # Authenticated GET /api/v1/tasks/<id> uses lock-free read-only token auth so it
        # does not queue behind unrelated writers holding store._lock, while direct
        # write-path authenticate_token() still serializes with concurrent revocations.
        checking = Event()
        authenticate = store.authenticate_token

        def auth(*args, **kwargs):
            checking.set()
            return authenticate(*args, **kwargs)

        with patch.object(store, "authenticate_token", auth), store._lock:
            self.assertEqual(self.worker.submit(request).result(timeout=5), [404])
            self.assertEqual(self.worker.submit(request, True).result(timeout=5), [200])
            pending_write_auth = self.worker.submit(store.authenticate_token, token["token"])
            self.assertTrue(checking.wait(5))
            self.assertTrue(store.revoke_token(token["token_id"]))
        with self.assertRaises(StoreError) as caught:
            pending_write_auth.result(timeout=5)
        self.assertEqual(caught.exception.code, "token_revoked")
        # Committed revocation is visible immediately on the lock-free read path (no stale auth cache).
        self.assertEqual(request(True), [404])

    @requires_pg
    def test_public_metadata_cannot_include_cuts_added_after_the_task_is_hidden(self):
        store = self.start(postgres=True)
        ready, resume = Event(), Event()
        reductions = _task_reads.reductions

        def add(key):
            store._conn.execute("""INSERT INTO reductions(id,desk,parent_id,submission_id,module,file,created_at)
                                   VALUES(?,'goldbach','g','sub',?,?,1)""", (key, key, key + ".lean"))

        def pause(db, task_id):
            ready.set()
            self.assertTrue(resume.wait(5))
            return reductions(db, task_id)

        with store._tx():
            add("public")
        with patch.object(_task_reads, "reductions", pause), store._lock:
            pending = self.worker.submit(store.get_task, "g", can_view_reserve=False, can_view_deleted=False)
            try:
                self.assertTrue(ready.wait(5))
                with store._tx():
                    store._conn.execute("UPDATE tasks SET visibility='reserve' WHERE id='g'")
                    add("private")
            finally:
                resume.set()
            self.assertEqual([r["id"] for r in pending.result(timeout=5)["reductions"]], ["public"])

    @requires_pg
    def test_control_plane_point_reads_bypass_writer_lock(self):
        store = self.start(postgres=True)
        actor = store.ensure_actor("reader-alpha", "Reader Alpha")
        token = store.issue_token("reader-alpha", ["submit"])
        with store._tx():
            store._conn.execute(
                """
                INSERT INTO submissions(
                    id, desk, task_id, kind, module, entry_file, actor_id, handle,
                    bundle_sha256, file_count, total_bytes, files_json, state, created_at
                ) VALUES('sub_read_1', 'goldbach', 'g', 'prove', 'M.Read1', 'M/Read1.lean', ?, 'reader-alpha',
                         'sha', 1, 10, '[]', 'queued', 100)
                """,
                (actor["id"],),
            )
            store._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, owner_actor_id, ci_backend, payload_json, state, stage, created_at
                ) VALUES('job_read_1', 'verify', 'goldbach', 'sub_read_1', ?, 'v4',
                         '{"desk_submission_id":"desk-receipt-1"}', 'queued', 'queued', 100)
                """,
                (actor["id"],),
            )

        def run_reads():
            self.assertTrue(store.task_exists("g"))
            self.assertTrue(store.has_desk_submission("desk-receipt-1"))
            self.assertEqual(store.get_ci_v4_job_for_desk_submission("desk-receipt-1")["id"], "job_read_1")
            self.assertEqual(store.get_ci_v4_job_for_submission("sub_read_1")["id"], "job_read_1")
            self.assertEqual(store.get_submission("sub_read_1")["id"], "sub_read_1")
            self.assertEqual(store.get_job("job_read_1")["id"], "job_read_1")
            self.assertEqual(store.ensure_actor("reader-alpha")["id"], actor["id"])
            self.assertEqual(store.get_desk("goldbach")["slug"], "goldbach")
            self.assertEqual(store.list_dynamic_desk_profiles(), [])
            self.assertEqual(store.get_task_desk("g"), "goldbach")
            self.assertEqual(store.active_assembly_job_ids("goldbach"), ())
            self.assertEqual(store.active_assembly_jobs("goldbach"), [])
            self.assertEqual(store.archived_proof_desks(["M.Read1"]), set())
            self.assertFalse(store.has_active_super_admin())
            self.assertTrue(any(t["id"] == token["token_id"] for t in store.list_tokens()))
            self.assertEqual(store.list_workers(), [])
            self.assertEqual(store.rankings(limit=10), [])
            return "ok"

        with store._lock:
            self.assertEqual(self.worker.submit(run_reads).result(timeout=5), "ok")

    def test_read_methods_delegate_to_read_core_and_request_memoizes_optional_auth(self):
        store = self.start()
        actor = store.ensure_actor("cached-user", "Cached User")
        token = store.issue_token("cached-user", ["publish"])
        with store._tx():
            store._conn.execute(
                """
                INSERT INTO submissions(
                    id, desk, task_id, kind, module, entry_file, actor_id, handle,
                    bundle_sha256, file_count, total_bytes, files_json, state, created_at
                ) VALUES('sub_local_1', 'goldbach', 'g', 'prove', 'M.Local1', 'M/Local1.lean', ?, 'cached-user',
                         'sha', 1, 10, '[]', 'queued', 100)
                """,
                (actor["id"],),
            )
            store._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, owner_actor_id, ci_backend, payload_json, state, stage, created_at
                ) VALUES('job_local_1', 'verify', 'goldbach', 'sub_local_1', ?, 'v4',
                         '{"desk_submission_id":"desk-local-1"}', 'queued', 'queued', 100)
                """,
                (actor["id"],),
            )

        calls = []
        orig_read_core = PlatformStore._read_core

        def spy_read_core(self_store, *, short=False):
            calls.append(short)
            return orig_read_core(self_store, short=short)

        with patch.object(PlatformStore, "_read_core", spy_read_core):
            self.assertTrue(store.task_exists("g"))
            self.assertTrue(store.has_desk_submission("desk-local-1"))
            self.assertEqual(store.get_ci_v4_job_for_desk_submission("desk-local-1")["id"], "job_local_1")
            self.assertEqual(store.get_ci_v4_job_for_submission("sub_local_1")["id"], "job_local_1")
            self.assertEqual(store.get_submission("sub_local_1")["id"], "sub_local_1")
            self.assertEqual(store.get_job("job_local_1")["id"], "job_local_1")
            self.assertEqual(store.ensure_actor("cached-user")["id"], actor["id"])
            self.assertEqual(store.get_desk("goldbach")["slug"], "goldbach")
            self.assertEqual(store.active_assembly_job_ids("goldbach"), ())
            self.assertEqual(store.list_tokens()[0]["id"], token["token_id"])
            self.assertFalse(store.has_active_super_admin())
            self.assertEqual(store.archived_proof_desks(["M.Local1"]), set())
            self.assertEqual(store.list_workers(), [])
            self.assertEqual(store.rankings(limit=10), [])
        self.assertGreaterEqual(len(calls), 14)

        # New actor creation still inserts via _tx()
        created = store.ensure_actor("brand-new-actor", "Brand New")
        self.assertEqual(created["handle"], "brand-new-actor")

        # GET /api/v1/tasks/g should call try_authenticate_token only once per HTTP request
        cp = ControlPlane(store, public_origin="", ci_v4_client=SimpleNamespace(token=""),
                          start_ci_v4_dispatcher=False)
        self.addCleanup(cp.close)
        replies = []
        with patch.object(store, "try_authenticate_token", wraps=store.try_authenticate_token) as spy_auth:
            cp.handle_request(
                SimpleNamespace(
                    path="/api/v1/tasks/g",
                    headers={"Authorization": "Bearer " + token["token"]},
                    reply=lambda code, body, *_args, **_kw: replies.append((code, body)),
                ),
                "GET",
            )
        self.assertEqual(replies[0][0], 200)
        self.assertEqual(spy_auth.call_count, 1)
