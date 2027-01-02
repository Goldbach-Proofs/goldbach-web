"""Regression tests for Batch 2 performance optimizations."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from deploy.web import board, my_proofs, share
from deploy.web.control_plane import _task_reads, bridge
from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.routes import tasks as task_routes
from deploy.web.control_plane.routes.request import Request
from deploy.web.control_plane.store import PlatformStore
from deploy.web.desk import three_db_lifecycle as lifecycle_mod


class _CaptureHandler:
    def __init__(self, headers=None):
        self.headers = dict(headers or {})
        self.replies: list[tuple[int, bytes, str, dict]] = []

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.replies.append((status, body, content_type, kwargs))


class Batch2BoardAndBridgeTests(unittest.TestCase):
    def test_board_cache_tuning_constants_prevent_idle_thrash(self):
        self.assertGreaterEqual(board.SNAPSHOT_TTL, 300)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_COALESCE_S, 3.0)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_COALESCE_MAX_S, 60.0)
        self.assertGreaterEqual(board.SNAPSHOT_REFRESH_BUILD_MULT, 15.0)

    def test_rejected_and_cancelled_sync_soft_expire_without_eager_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                actor = store.ensure_actor("alice")
                with store._tx():
                    now = int(time.time())
                    store._conn.execute(
                        """
                        INSERT INTO tasks(
                            id, desk, module, file, statement, statement_sha256,
                            origin, depth, status, visibility, points_base, opened_at,
                            created_at, updated_at
                        ) VALUES('L-1','goldbach','M1','M1.lean','theorem t : True := trivial','sha1',
                                 'dynamic',0,'open','public',1,?,?,?)
                        """,
                        (now, now, now),
                    )
                    for jid, sub_id in (("job_rej", "sub_rej"), ("job_can", "sub_can")):
                        store._conn.execute(
                            """
                            INSERT INTO jobs(
                                id, kind, desk, target_id, state, ci_backend,
                                payload_json, created_at
                            ) VALUES(?, 'verify', 'goldbach', ?, 'completed', 'v4', ?, ?)
                            """,
                            (
                                jid,
                                sub_id,
                                json.dumps({"task_id": "L-1", "desk": "goldbach", "desk_submission_id": sub_id}),
                                now,
                            ),
                        )

                desk_db = Path(folder) / "desk.sqlite3"
                conn = sqlite3.connect(desk_db)
                conn.execute("CREATE TABLE verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY(run_id, attempt))")
                conn.execute(
                    """
                    CREATE TABLE goldbach_leases(
                        pr INTEGER, head TEXT, run_id INTEGER, verdict TEXT,
                        finished_at INTEGER, released_at INTEGER, release_reason TEXT,
                        private_diagnostic TEXT
                    )
                    """
                )
                conn.execute("INSERT INTO goldbach_leases VALUES (0, 'sub_rej', NULL, NULL, NULL, NULL, NULL, NULL)")
                conn.execute("INSERT INTO goldbach_leases VALUES (0, 'sub_can', NULL, NULL, NULL, NULL, NULL, NULL)")
                conn.commit()
                conn.close()

                class _Desk:
                    slug = "goldbach"
                    db_path = desk_db
                    gaps = {"L-1": {"id": "L-1"}}

                    @contextmanager
                    def transaction(self, write=False):
                        c = sqlite3.connect(self.db_path)
                        try:
                            yield c
                            if write:
                                c.commit()
                        finally:
                            c.close()

                desk = _Desk()
                cache = board.BoardCache()
                cache.snapshots[desk] = (time.monotonic() + 300, {"gaps": []}, {"by_id": {}})
                app = SimpleNamespace(
                    DESKS={"goldbach": desk},
                    BOARD_CACHE=cache,
                    invalidate_desk_cache=cache.invalidate,
                    research_status=mock.Mock(),
                )
                with mock.patch.object(board, "trigger_background_refresh") as refresh:
                    self.assertTrue(
                        bridge.sync_rejected_to_desk(
                            app, store, "job_rej", {"verdict": "rejected", "diagnostic": "fail"}
                        )
                    )
                    self.assertTrue(bridge.sync_cancelled_to_desk(app, store, "job_can", reason="cancelled"))
                refresh.assert_not_called()
                # Snapshot remains available for SWR (soft-expired).
                self.assertIn(desk, cache.snapshots)
                self.assertLessEqual(cache.snapshots[desk][0], time.monotonic())
            finally:
                store.close()

    def test_enqueue_ready_legacy_assemblies_skips_catalogue_when_no_plans(self):
        class _Desk:
            slug = "goldbach"
            gaps = {"L-1": {"id": "L-1"}}

            @contextmanager
            def transaction(self, write=False):
                c = sqlite3.connect(":memory:")
                c.execute("CREATE TABLE reductions(run INTEGER, parent TEXT, state TEXT)")
                c.execute("CREATE TABLE cut_premises(run INTEGER, child TEXT, position INTEGER)")
                try:
                    yield c
                finally:
                    c.close()

        app = SimpleNamespace(DESKS={"goldbach": _Desk()})
        store = SimpleNamespace(three_db_lifecycle=None)
        with (
            mock.patch.object(bridge._reductions, "catalogue", side_effect=AssertionError("should skip catalogue")),
            mock.patch.object(bridge._reductions, "assembly_plans", return_value=[]),
        ):
            self.assertEqual(bridge.enqueue_ready_legacy_assemblies(app, store, desk_slugs={"goldbach"}), [])


class Batch2TaskReadCacheAnd404Tests(unittest.TestCase):
    def test_ensure_legacy_task_checks_gap_desk_before_task_exists(self):
        store = SimpleNamespace(
            task_exists=mock.Mock(side_effect=AssertionError("must not query DB for non-legacy task_id"))
        )
        app_view = SimpleNamespace(gap_desk=mock.Mock(return_value=None))
        plane = SimpleNamespace(store=store, app_view=app_view)
        req = Request(plane=plane, handler=_CaptureHandler(), method="GET", path="/api/v1/tasks/task_deadbeef", query={})
        self.assertFalse(req.ensure_legacy_task("task_deadbeef"))
        app_view.gap_desk.assert_called_once_with("task_deadbeef")
        store.task_exists.assert_not_called()

    def test_public_task_list_cache_coalesces_serves_304_and_invalidates_on_write(self):
        # All four readers and the conditional GET must request the same points
        # bucket, including when the wall clock crosses a 180-second boundary.
        now = time.time()
        clock = mock.patch.object(task_routes, "time", SimpleNamespace(time=lambda: now))
        clock.start()
        self.addCleanup(clock.stop)
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                plane = ControlPlane(store, public_origin="https://example.test", start_ci_v4_dispatcher=False)
                # Enable PG task-read cache path in unit test.
                store._pg_task_read_cache_enabled = lambda: True

                started = threading.Event()
                release = threading.Event()
                calls = 0
                calls_lock = threading.Lock()
                orig_list = store.list_tasks

                def slow_list(**kwargs):
                    nonlocal calls
                    with calls_lock:
                        calls += 1
                        cur = calls
                    if cur == 1:
                        started.set()
                        release.wait(timeout=3.0)
                    return orig_list(**kwargs)

                store.list_tasks = slow_list
                plane._authenticate_task_reader = lambda _h: {"scopes": []}

                handlers = [_CaptureHandler() for _ in range(4)]

                def invoke(h):
                    req = Request(
                        plane=plane,
                        handler=h,
                        method="GET",
                        path="/api/v1/tasks",
                        query={"desk": ["goldbach"], "limit": ["10"], "summary": ["1"]},
                    )
                    task_routes.list_tasks(req)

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

                # Conditional GET with matching ETag returns 304 without calling list_tasks again.
                h_304 = _CaptureHandler({"If-None-Match": etag})
                invoke(h_304)
                self.assertEqual(calls, 1)
                self.assertEqual(h_304.replies[0][0], 304)

                # Local write invalidates the cache immediately (0ms stale).
                store._invalidate_read_caches()
                h_fresh = _CaptureHandler()
                invoke(h_fresh)
                self.assertEqual(calls, 2)
                self.assertEqual(h_fresh.replies[0][0], 200)
            finally:
                store.close()

    def test_public_task_detail_cache_handles_200_copy_and_negative_404(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                plane = ControlPlane(store, public_origin="https://example.test", start_ci_v4_dispatcher=False)
                store._pg_task_read_cache_enabled = lambda: True

                get_calls = 0

                def fake_get_task(tid, **_kw):
                    nonlocal get_calls
                    get_calls += 1
                    if tid == "L-hit":
                        return {"id": "L-hit", "desk": "goldbach", "points": 10}
                    raise StoreError("task_not_found", f"task {tid!r} not found", status=404)

                store.get_task = fake_get_task

                # 1. Cold 404 populates negative cache; second 404 skips get_task.
                for _ in range(2):
                    req404 = Request(plane=plane, handler=_CaptureHandler(), method="GET", path="/api/v1/tasks/task_missing", query={})
                    with self.assertRaises(StoreError) as cm:
                        task_routes.get_task(req404, "task_missing")
                    self.assertEqual(cm.exception.status, 404)
                self.assertEqual(get_calls, 1)

                # 2. Cold 200 populates cache; second 200 with preview handle doesn't pollute cached anon payload.
                h_anon = _CaptureHandler()
                req1 = Request(plane=plane, handler=h_anon, method="GET", path="/api/v1/tasks/L-hit", query={})
                task_routes.get_task(req1, "L-hit")
                self.assertEqual(get_calls, 2)
                self.assertEqual(h_anon.replies[0][0], 200)

                h_prev = _CaptureHandler()
                req2 = Request(
                    plane=plane,
                    handler=h_prev,
                    method="GET",
                    path="/api/v1/tasks/L-hit",
                    query={"handle": ["alice"]},
                )
                with mock.patch.object(
                    task_routes.scoring_tiers,
                    "evaluate_for_store",
                    return_value={"reduced": False, "effective_points": 10},
                ):
                    task_routes.get_task(req2, "L-hit")
                self.assertEqual(get_calls, 2)
                body_prev = json.loads(h_prev.replies[0][1])
                self.assertIn("scoring_preview", body_prev)

                h_anon2 = _CaptureHandler()
                req3 = Request(plane=plane, handler=h_anon2, method="GET", path="/api/v1/tasks/L-hit", query={})
                task_routes.get_task(req3, "L-hit")
                self.assertEqual(get_calls, 2)
                body_anon2 = json.loads(h_anon2.replies[0][1])
                self.assertNotIn("scoring_preview", body_anon2)

                # 3. Local invalidation clears both 200 and 404 entries immediately.
                store._invalidate_read_caches()
                h_anon3 = _CaptureHandler()
                task_routes.get_task(
                    Request(plane=plane, handler=h_anon3, method="GET", path="/api/v1/tasks/L-hit", query={}),
                    "L-hit",
                )
                self.assertEqual(get_calls, 3)
            finally:
                store.close()

    def test_postgres_ranked_ids_guards_empty_depends_on_json(self):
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
            _FakeDb(), "t.status = ?", (1000, 1000, "open"), False, 0, 10, sort="points_desc"
        )
        self.assertEqual((counts, ids), (_task_reads.TaskCounts(0), []))
        self.assertIn("CASE WHEN t.depends_on_json NOT IN ('[]', '') THEN t.depends_on_json::json END", captured["sql"])


class Batch2ArchivedAndDisplayTests(unittest.TestCase):
    def test_nudge_waiting_ci_v4_assemblies_skips_write_tx_when_none_waiting(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                with mock.patch.object(store, "_tx", side_effect=AssertionError("must not acquire write tx")):
                    self.assertEqual(store.nudge_waiting_ci_v4_assemblies(), 0)

                # Insert a waiting v4 assembly job and confirm it is nudged.
                now = int(time.time())
                with store._tx():
                    store._conn.execute(
                        """
                        INSERT INTO jobs(
                            id, kind, desk, target_id, state, ci_backend,
                            ci_v4_dispatched_at, ci_v4_next_retry_at, payload_json, created_at
                        ) VALUES('job_asm_1','assembly','goldbach','asm1','queued','v4',NULL,?,'{}',?)
                        """,
                        (now + 60, now),
                    )
                self.assertEqual(store.nudge_waiting_ci_v4_assemblies(), 1)
                self.assertEqual(store.nudge_waiting_ci_v4_assemblies(), 0)
            finally:
                store.close()

    def test_display_slots_uses_larger_limit_for_pg(self):
        sem_sqlite = lifecycle_mod._display_slots("ws-test-batch2", limit=lifecycle_mod.DISPLAY_SLOTS_SQLITE)
        sem_pg = lifecycle_mod._display_slots("ws-test-batch2", limit=lifecycle_mod.DISPLAY_SLOTS_PG)
        self.assertEqual(sem_sqlite._value, 4)
        self.assertEqual(sem_pg._value, 16)


class Batch2MyProofsAndShareCacheTests(unittest.TestCase):
    def test_my_proofs_skips_redundant_apply_share_card_ratings_when_share_stats_present(self):
        sub = {
            "id": "sub-1", "desk": "goldbach", "task_id": "L-1", "kind": "prove",
            "module": "M1", "handle": "Octocat", "created_at": 100, "finished_at": 120,
            "points_awarded": 10,
        }
        task = {"id": "L-1", "desk": "goldbach", "module": "M1", "points": 10}
        store = SimpleNamespace(
            list_accepted_submissions=lambda **kw: [sub],
            get_public_tasks=lambda ids: {"L-1": task},
            three_db_lifecycle=object(),
            hidden_desk_slugs=lambda: set(),
        )
        app = SimpleNamespace(
            CONTROL_PLANE=SimpleNamespace(store=store),
            DESKS={"goldbach": object()},
            PROBLEMS={},
            BOARD_CACHE=None,
            board_snapshot=lambda _d: {"by_id": {}},
        )
        share_stats = {
            "totals": {"accepted": 1, "desks": 1, "points": 10},
            "highest": "UR",
            "grades": {"UR": 1},
            "desk_counts": {"goldbach": 1},
            "credited": {"goldbach": {"L-1"}},
            "ratings": {"goldbach": {"L-1": {"rarity": "UR", "power": 72}}},
        }
        with (
            mock.patch.object(my_proofs.share, "handle_card_ratings", return_value=share_stats),
            mock.patch.object(my_proofs, "_apply_share_card_ratings", side_effect=AssertionError("redundant call")),
        ):
            payload = my_proofs.build(app, handle="Octocat", state="public")
        self.assertEqual(payload["items"][0]["rarity"], "UR")
        self.assertEqual(payload["items"][0]["power"], 72)

    def test_handle_card_ratings_caches_per_handle_and_invalidates_on_accepted_verdict(self):
        cache = board.BoardCache()

        class _Desk:
            slug = "goldbach"

        desk = _Desk()
        public = [(desk, "Goldbach")]
        builds = 0

        def fake_build(*args, **kwargs):
            nonlocal builds
            builds += 1
            return {
                "totals": {"accepted": builds, "desks": 1, "points": 10 * builds},
                "highest": "UR",
                "grades": {"UR": builds},
                "desk_counts": {"goldbach": builds},
                "credited": {"goldbach": {f"L-{builds}"}},
                "ratings": {"goldbach": {f"L-{builds}": {"rarity": "UR", "power": 70}}},
            }

        with mock.patch.object(share, "_build_handle_card_ratings", side_effect=fake_build):
            r1 = share.handle_card_ratings(cache, public, lambda _d: {}, "Octocat")
            r2 = share.handle_card_ratings(cache, public, lambda _d: {}, "octocat")
            self.assertEqual(builds, 1)
            self.assertEqual(r1, r2)

            # Rejection-only invalidation keeps verdict_gen - rejection_gen invariant -> stays cached.
            cache.invalidate_rejection(desk, {"goldbach": desk})
            r3 = share.handle_card_ratings(cache, public, lambda _d: {}, "Octocat")
            self.assertEqual(builds, 1)
            self.assertEqual(r3, r1)

            # Accepted verdict bumps verdict_gen -> recomputes immediately.
            cache.invalidate(desk, verdicts=True, soft=True)
            r4 = share.handle_card_ratings(cache, public, lambda _d: {}, "Octocat")
            self.assertEqual(builds, 2)
            self.assertEqual(r4["totals"]["accepted"], 2)


if __name__ == "__main__":
    unittest.main()
