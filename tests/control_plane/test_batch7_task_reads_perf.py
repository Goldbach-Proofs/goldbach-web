"""Regression tests for Batch 7 PR A: task ranking SQL join, pagination cache & 404 cache isolation."""

from __future__ import annotations

from pathlib import Path
import json
import tempfile
import threading
import time
import unittest
from unittest import mock

from deploy.web import core_postgres
from deploy.web.control_plane import _task_reads, store as store_mod
from deploy.web.control_plane.router import ControlPlane
from deploy.web.control_plane.routes import tasks as task_routes
from deploy.web.control_plane.routes.request import Request
from deploy.web.control_plane.store import PlatformStore


class _CaptureHandler:
    def __init__(self, headers=None, body=b"{}"):
        self.headers = dict(headers or {})
        self.body = body
        self.replies: list[tuple[int, bytes, str, dict]] = []

    def reply(self, status, body, content_type="application/json", **kwargs):
        self.replies.append((status, body, content_type, kwargs))


class Batch7PostgresTaskReadsSqlTests(unittest.TestCase):
    def test_postgres_ranked_ids_left_joins_verified_proofs_instead_of_correlated_subquery(self):
        for limit in (50, None):
            for ready_only in (False, True):
                captured = {}

                class _FakeCursor:
                    def fetchall(self):
                        return [(0, 0, None)] if limit is not None else []

                class _FakeDb:
                    def execute(self, sql, params):
                        captured["sql"] = sql
                        captured["params"] = params
                        return _FakeCursor()

                counts, ids = _task_reads._postgres_ranked_ids(
                    _FakeDb(),
                    "t.visibility = 'public' AND d.visibility = 'public'",
                    (1000, 1000),
                    ready_only,
                    0,
                    limit,
                    sort="points_desc",
                    open_only=False,
                )
                self.assertEqual((counts, ids), (_task_reads.TaskCounts(0), []))
                sql = captured["sql"]
                self.assertIn(
                    "LEFT JOIN verified_proofs vp ON t.status != 'open' "
                    "AND t.resolved_module != '' AND vp.module = t.resolved_module",
                    sql,
                )
                self.assertIn("COALESCE(NULLIF(vp.verified_at, 0),", sql)
                self.assertNotIn("SELECT NULLIF(vp.verified_at, 0) FROM verified_proofs", sql)
                self.assertIn(
                    "CASE WHEN t.depends_on_json NOT IN ('[]', '') THEN t.depends_on_json::json END",
                    sql,
                )
                translated = core_postgres.translate(sql, "core_test")
                self.assertIn("%s", translated)

    def test_postgres_ranked_ids_skips_verified_proofs_join_for_non_points_or_open_only(self):
        for sort_key, open_only, args in (
            ("newest", False, ()),
            ("updated_desc", False, ()),
            ("points_desc", True, (1000, 1000)),
        ):
            captured = {}

            class _FakeCursor:
                def fetchall(self):
                    return []

            class _FakeDb:
                def execute(self, sql, params):
                    captured["sql"] = sql
                    return _FakeCursor()

            counts, ids = _task_reads._postgres_ranked_ids(
                _FakeDb(), "TRUE", args, False, 0, None, sort=sort_key, open_only=open_only
            )
            self.assertEqual((counts, ids), (_task_reads.TaskCounts(0), []))
            self.assertNotIn("verified_proofs", captured["sql"])
            translated = core_postgres.translate(captured["sql"], "core_test")
            self.assertIn("ORDER BY", translated)

    def test_postgres_excluded_count_survives_an_empty_page_and_full_load(self):
        db = mock.Mock()
        db.execute.return_value.fetchall.return_value = [(2, 3, None)]
        counts, ids = _task_reads._postgres_ranked_ids(
            db, "t.desk = ?", ("goldbach",), True, 5, 2, sort="newest", exclude_challenges=True,
        )
        self.assertEqual((counts, ids), (_task_reads.TaskCounts(2, 3), []))
        sql, params = db.execute.call_args.args
        self.assertEqual(params, ("goldbach", 7, True, 7, 2, 5))
        self.assertEqual(core_postgres.translate(sql, "core_test").count("%s"), len(params))
        db.execute.return_value.fetchall.return_value = [("C", True), ("A", False), ("B", False)]
        counts, ids = _task_reads._postgres_ranked_ids(
            db, "TRUE", (), False, 1, None, sort="newest", exclude_challenges=True,
        )
        self.assertEqual((counts, ids), (_task_reads.TaskCounts(2, 1), ["B"]))

    def test_postgres_ranked_ids_full_mode_returns_total_and_slices_offset(self):
        class _FakeDb:
            def execute(self, sql, params):
                class _Cursor:
                    def fetchall(self):
                        return [(f"L-{i}", False) for i in range(1, 5)]

                return _Cursor()

        self.assertEqual(
            _task_reads._postgres_ranked_ids(_FakeDb(), "TRUE", (), False, 0, None, sort="newest"),
            (_task_reads.TaskCounts(4), ["L-1", "L-2", "L-3", "L-4"]),
        )
        self.assertEqual(
            _task_reads._postgres_ranked_ids(_FakeDb(), "TRUE", (), False, 2, None, sort="newest"),
            (_task_reads.TaskCounts(4), ["L-3", "L-4"]),
        )


class Batch7RankedIdsPaginationCacheTests(unittest.TestCase):
    def _seed_store(self, root: Path, count: int = 12) -> PlatformStore:
        store = PlatformStore(root / "cp")
        now = int(time.time())
        with store._tx():
            for i in range(count):
                tid = f"L-goldbach-b7-{i:02d}"
                status = "open" if i < count - 2 else "proved"
                store._conn.execute(
                    """
                    INSERT INTO tasks(
                        id, desk, module, file, statement, statement_sha256,
                        origin, depth, status, visibility, points_base, opened_at,
                        created_at, updated_at
                    ) VALUES(?, 'goldbach', ?, ?, 'theorem t : True := trivial', ?,
                             'dynamic', 0, ?, 'public', ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        f"Conjectures.Goldbach.B7_{i:02d}",
                        f"lean/Conjectures/Goldbach/B7_{i:02d}.lean",
                        f"sha-{i:02d}",
                        status,
                        100 - i,
                        now - 1000,
                        now - 1000,
                        now - i,
                    ),
                )
        return store

    def test_ranked_ids_cache_shares_prefix_upgrades_on_deep_page_and_respects_invalidation(self):
        with tempfile.TemporaryDirectory() as folder:
            store = self._seed_store(Path(folder), count=12)
            try:
                store._pg_task_read_cache_enabled = lambda: True
                orig_ranked = _task_reads.ranked_ids
                seen_limits: list[int | None] = []

                def counting_ranked(*args, **kwargs):
                    seen_limits.append(kwargs.get("limit"))
                    return orig_ranked(*args, **kwargs)

                with (
                    mock.patch.object(store_mod, "TASK_RANKED_IDS_PREFIX_LIMIT", 5),
                    mock.patch.object(_task_reads, "ranked_ids", side_effect=counting_ranked),
                ):
                    # Default store.list_tasks() (use_ranked_cache=False) stays strict/uncached
                    # and passes the exact requested limit to ranked_ids.
                    strict = store.list_tasks(
                        desk="goldbach", status="all", sort="newest", summary=True, limit=2, offset=0
                    )
                    self.assertEqual(strict["total"], 12)
                    self.assertEqual(len(strict["tasks"]), 2)
                    self.assertEqual(seen_limits, [2])
                    seen_limits.clear()

                    # First shallow page with use_ranked_cache=True fetches prefix of 5.
                    p1 = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=2,
                        offset=0,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(p1["total"], 12)
                    self.assertEqual(len(p1["tasks"]), 2)
                    self.assertEqual(seen_limits, [5])

                    # Different offset, limit, and summary=False within prefix reuse cache (0 SQL rank).
                    p2 = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=False,
                        limit=3,
                        offset=2,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(p2["total"], 12)
                    self.assertEqual(len(p2["tasks"]), 3)
                    self.assertEqual(seen_limits, [5])
                    self.assertTrue(
                        set(t["id"] for t in p1["tasks"]).isdisjoint(t["id"] for t in p2["tasks"])
                    )

                    # Deep page beyond prefix triggers ONE full-IDs load (limit=None).
                    p3 = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=3,
                        offset=6,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(p3["total"], 12)
                    self.assertEqual(len(p3["tasks"]), 3)
                    self.assertEqual(seen_limits, [5, None])

                    # Remaining pages and past-end offset all hit cached full tuple.
                    p4 = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=3,
                        offset=9,
                        use_ranked_cache=True,
                    )
                    p5 = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=3,
                        offset=12,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(len(p4["tasks"]), 3)
                    self.assertEqual(p5["tasks"], [])
                    self.assertEqual(seen_limits, [5, None])

                    # Operational write (catalogue=False) must NOT invalidate ranked IDs cache.
                    store._invalidate_read_caches(catalogue=False)
                    p4_again = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=3,
                        offset=9,
                        use_ranked_cache=True,
                    )
                    self.assertEqual([t["id"] for t in p4_again["tasks"]], [t["id"] for t in p4["tasks"]])
                    self.assertEqual(seen_limits, [5, None])

                    # Search queries and reserve visibility must bypass public ranked IDs cache.
                    store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        query="b7-01",
                        limit=5,
                        offset=0,
                        use_ranked_cache=True,
                    )
                    store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        visibility="reserve",
                        can_view_reserve=True,
                        limit=5,
                        offset=0,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(seen_limits, [5, None, 5, 5])

                    # Catalogue invalidation clears ranked IDs cache immediately.
                    store._invalidate_read_caches(catalogue=True)
                    store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=2,
                        offset=0,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(seen_limits, [5, None, 5, 5, 5])

                    # set_ci_closing clears ranked IDs cache immediately.
                    store.set_ci_closing({"L-goldbach-b7-00": "sha-00"})
                    store.list_tasks(
                        desk="goldbach",
                        status="open",
                        sort="newest",
                        summary=True,
                        limit=2,
                        offset=0,
                        use_ranked_cache=True,
                    )
                    self.assertEqual(seen_limits, [5, None, 5, 5, 5, 5])
            finally:
                store.close()

    def test_public_http_route_list_tasks_reuses_ranked_ids_cache_across_offsets(self):
        with tempfile.TemporaryDirectory() as folder:
            store = self._seed_store(Path(folder), count=12)
            try:
                plane = ControlPlane(store, public_origin="https://example.test", start_ci_v4_dispatcher=False)
                plane._authenticate_task_reader = lambda _h: {"scopes": []}
                store._pg_task_read_cache_enabled = lambda: True
                orig_ranked = _task_reads.ranked_ids
                seen_limits: list[int | None] = []

                def counting_ranked(*args, **kwargs):
                    seen_limits.append(kwargs.get("limit"))
                    return orig_ranked(*args, **kwargs)

                def call_route(offset: int, limit: int = 2) -> dict:
                    h = _CaptureHandler()
                    task_routes.list_tasks(
                        Request(
                            plane=plane,
                            handler=h,
                            method="GET",
                            path="/api/v1/tasks",
                            query={
                                "desk": ["goldbach"],
                                "status": ["all"],
                                "sort": ["newest"],
                                "summary": ["1"],
                                "limit": [str(limit)],
                                "offset": [str(offset)],
                            },
                        )
                    )
                    self.assertEqual(h.replies[0][0], 200)
                    return json.loads(h.replies[0][1].decode("utf-8"))

                with (
                    mock.patch.object(store_mod, "TASK_RANKED_IDS_PREFIX_LIMIT", 5),
                    mock.patch.object(_task_reads, "ranked_ids", side_effect=counting_ranked),
                ):
                    p0 = call_route(0, 2)
                    p2 = call_route(2, 3)
                    p6 = call_route(6, 3)
                    p9 = call_route(9, 3)
                    self.assertEqual(p0["total"], 12)
                    self.assertEqual([len(p["tasks"]) for p in (p0, p2, p6, p9)], [2, 3, 3, 3])
                    self.assertEqual(seen_limits, [5, None])
            finally:
                store.close()

    def test_ranked_ids_cache_single_flight_coalesces_concurrent_deep_pagination(self):
        with tempfile.TemporaryDirectory() as folder:
            store = self._seed_store(Path(folder), count=12)
            try:
                store._pg_task_read_cache_enabled = lambda: True
                orig_ranked = _task_reads.ranked_ids
                started = threading.Event()
                release = threading.Event()
                calls = 0
                lock = threading.Lock()

                def slow_ranked(*args, **kwargs):
                    nonlocal calls
                    with lock:
                        calls += 1
                        cur = calls
                    if cur == 1:
                        started.set()
                        release.wait(timeout=3.0)
                    return orig_ranked(*args, **kwargs)

                results: list[dict] = []
                res_lock = threading.Lock()

                def fetch_page(off: int):
                    out = store.list_tasks(
                        desk="goldbach",
                        status="all",
                        sort="newest",
                        summary=True,
                        limit=2,
                        offset=off,
                        use_ranked_cache=True,
                    )
                    with res_lock:
                        results.append(out)

                with (
                    mock.patch.object(store_mod, "TASK_RANKED_IDS_PREFIX_LIMIT", 4),
                    mock.patch.object(_task_reads, "ranked_ids", side_effect=slow_ranked),
                ):
                    threads = [threading.Thread(target=fetch_page, args=(off,)) for off in (6, 8, 10, 6)]
                    for t in threads:
                        t.start()
                    self.assertTrue(started.wait(timeout=2.0))
                    time.sleep(0.05)
                    release.set()
                    for t in threads:
                        t.join(timeout=3.0)

                self.assertEqual(calls, 1)
                self.assertEqual(len(results), 4)
                self.assertTrue(all(r["total"] == 12 and len(r["tasks"]) == 2 for r in results))
            finally:
                store.close()


class Batch7NegativeCacheIsolationTests(unittest.TestCase):
    def test_404_scan_flood_does_not_evict_hot_200_task_details(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                store._pg_task_read_cache_enabled = lambda: True
                load_counts: dict[str, int] = {}

                def loader(tid: str):
                    def _load():
                        load_counts[tid] = load_counts.get(tid, 0) + 1
                        if tid.startswith("L-hot-"):
                            return {"id": tid, "desk": "goldbach", "points": 42}
                        return None

                    return _load

                with (
                    mock.patch.object(store_mod, "TASK_DETAIL_CACHE_MAX", 8),
                    mock.patch.object(store_mod, "TASK_MISSING_CACHE_MAX", 10),
                ):
                    # Populate hot 200 task detail.
                    task, raw = store.get_cached_public_task_detail("L-hot-1", 100, loader("L-hot-1"))
                    self.assertIsNotNone(task)
                    self.assertIsNotNone(raw)
                    self.assertEqual(load_counts["L-hot-1"], 1)

                    # Flood 30 unique 404 task IDs (3x the missing LRU cap and >3x detail cap).
                    for i in range(30):
                        tid = f"task_{i:032x}"
                        miss_task, miss_raw = store.get_cached_public_task_detail(tid, 100, loader(tid))
                        self.assertIsNone(miss_task)
                        self.assertIsNone(miss_raw)

                    # Missing cache stayed bounded, and repeat 404 of a recent ID still hits.
                    self.assertLessEqual(len(store._task_missing_cache), 10)
                    recent_tid = f"task_{29:032x}"
                    self.assertEqual(load_counts[recent_tid], 1)
                    store.get_cached_public_task_detail(recent_tid, 100, loader(recent_tid))
                    self.assertEqual(load_counts[recent_tid], 1)

                    # Hot 200 task detail was NEVER evicted by the 404 flood!
                    task2, raw2 = store.get_cached_public_task_detail("L-hot-1", 100, loader("L-hot-1"))
                    self.assertEqual(task2["id"], "L-hot-1")
                    self.assertEqual(raw2, raw)
                    self.assertEqual(load_counts["L-hot-1"], 1)

                    # Catalogue invalidation clears both positive and negative caches.
                    store._invalidate_read_caches(catalogue=True)
                    self.assertEqual(store._task_detail_cache, {})
                    self.assertEqual(store._task_missing_cache, {})

                    store.get_cached_public_task_detail(recent_tid, 100, loader(recent_tid))
                    self.assertEqual(load_counts[recent_tid], 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
