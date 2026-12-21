"""Regression tests for Root Cause 3 (single-task prepare-task / submit-direct / share_recent_lemmas)
and Root Cause 4 (PlatformStore._lock decoupling, verified-index & pending-counts caches,
display_lease write-lock minimization, and ban_status caching).
"""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests import enable_deploy_imports

enable_deploy_imports()

from desk import Desk
import reductions
from web.control_plane import policy
from web.control_plane.persistence import vault
from web.control_plane.store import PlatformStore, StoreError
from web.desk.protocol import contributor_pass
from web.share import share_recent_lemmas

SECRET = b"root-cause-3-4-test-secret-bytes"


class SingleTaskReductionEquivalenceTests(unittest.TestCase):
    def test_is_static_task_superseded_matches_full_graph_on_complex_dags_and_cycles(self):
        static_gaps = {
            "L-target-1": {"id": "L-target-1", "role": "target", "depends_on": ["L-lem-a", "L-cond-1"]},
            "L-lem-a": {"id": "L-lem-a", "role": "lemma", "depends_on": ["L-lem-b"]},
            "L-lem-b": {"id": "L-lem-b", "role": "lemma", "depends_on": []},
            "L-cond-1": {"id": "L-cond-1", "role": "conditional", "depends_on": ["L-lem-c"]},
            "L-lem-c": {"id": "L-lem-c", "role": "lemma", "depends_on": []},
            # Dangling conditional -> must NOT mark L-lem-dangling superseded
            "L-cond-dangling": {"id": "L-cond-dangling", "role": "conditional", "depends_on": ["L-lem-dangling"]},
            "L-lem-dangling": {"id": "L-lem-dangling", "role": "lemma", "depends_on": []},
            # Static reduction with unverified bridge
            "L-sr-parent": {
                "id": "L-sr-parent",
                "role": "target",
                "depends_on": [],
                "static_reductions": [{"inputs": ["L-sr-in"], "bridge": "L-sr-bridge", "bridge_verified": False}],
            },
            "L-sr-in": {"id": "L-sr-in", "role": "lemma", "depends_on": []},
            "L-sr-bridge": {"id": "L-sr-bridge", "role": "lemma", "depends_on": ["L-sr-bridge-dep"]},
            "L-sr-bridge-dep": {"id": "L-sr-bridge-dep", "role": "lemma", "depends_on": []},
            # Dynamic lemma must NEVER be superseded
            "L-dyn": {"id": "L-dyn", "role": "lemma", "dynamic": True, "depends_on": []},
            "L-target-dyn": {"id": "L-target-dyn", "role": "target", "depends_on": ["L-dyn"]},
            # Refuted downstream prevents superseding
            "L-ref-target": {"id": "L-ref-target", "role": "target", "depends_on": ["L-ref-lem"]},
            "L-ref-lem": {"id": "L-ref-lem", "role": "lemma", "depends_on": []},
            # Artificial cycle must terminate cleanly and return False
            "L-cyc-a": {"id": "L-cyc-a", "role": "lemma", "depends_on": ["L-cyc-b"]},
            "L-cyc-b": {"id": "L-cyc-b", "role": "lemma", "depends_on": ["L-cyc-a"]},
        }
        scenarios = [
            (set(), set()),
            ({"L-target-1"}, set()),
            ({"L-target-1", "L-sr-parent", "L-target-dyn"}, set()),
            ({"L-target-1", "L-sr-parent", "L-ref-target"}, {"L-ref-target"}),
            ({"L-lem-a", "L-cond-1"}, set()),
            ({"L-target-1", "L-lem-a"}, {"L-cond-1"}),
        ]
        for resolved, refuted in scenarios:
            expected = reductions.superseded_static_tasks(
                static_gaps, resolved, global_gaps=static_gaps, refuted_ids=refuted
            )
            for gid in static_gaps:
                got = reductions.is_static_task_superseded(
                    gid,
                    static_gaps,
                    lambda x, r=resolved: x in r,
                    lambda x, f=refuted: x in f,
                    global_gaps=static_gaps,
                )
                self.assertEqual(
                    got,
                    gid in expected,
                    f"Mismatch for {gid} with resolved={resolved}, refuted={refuted}",
                )

    def test_is_cut_task_active_and_single_live_incoming_depth_match_full_queries(self):
        with tempfile.TemporaryDirectory() as folder:
            gaps = [
                {
                    "id": "L-root",
                    "module": "Conjectures.Goldbach.Root",
                    "file": "lean/Conjectures/Goldbach/Root.lean",
                    "statement": "True",
                    "imports": [],
                    "role": "target",
                }
            ]
            desk = Desk(Path(folder) / "desk.sqlite3", gaps, SECRET)
            with desk.transaction(write=True) as conn:
                for cid, stmt in (
                    ("L-goldbach-cut-a1", "1 = 1"),
                    ("L-goldbach-cut-b1", "2 = 2"),
                    ("L-goldbach-cut-orphan", "3 = 3"),
                    ("L-goldbach-cut-deadparent", "4 = 4"),
                ):
                    desc = reductions.target({"id": cid, "statement": stmt}, "Conjectures.Cuts.Task" + cid[-2:])
                    conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (cid, json.dumps(desc)))
                # L-root -> L-goldbach-cut-a1 -> L-goldbach-cut-b1 (depth 2, active)
                conn.execute("INSERT INTO reductions VALUES (1, 'L-root', 'Conjectures.Cuts.Cut1', 'live', NULL)")
                conn.execute("INSERT INTO cut_premises VALUES (1, 1, 'L-goldbach-cut-a1')")
                conn.execute("INSERT INTO reductions VALUES (2, 'L-goldbach-cut-a1', 'Conjectures.Cuts.Cut2', 'live', NULL)")
                conn.execute("INSERT INTO cut_premises VALUES (2, 1, 'L-goldbach-cut-b1')")
                # Superseded reduction -> L-goldbach-cut-deadparent (inactive)
                conn.execute("INSERT INTO reductions VALUES (3, 'L-root', 'Conjectures.Cuts.Cut3', 'superseded', NULL)")
                conn.execute("INSERT INTO cut_premises VALUES (3, 1, 'L-goldbach-cut-deadparent')")

                inactive_full = reductions.inactive_tasks(conn, desk.gaps)
                incoming_full, _ = reductions.live_depths(conn)
                for gid in ("L-root", "L-goldbach-cut-a1", "L-goldbach-cut-b1", "L-goldbach-cut-orphan", "L-goldbach-cut-deadparent"):
                    self.assertEqual(
                        reductions.is_cut_task_active(conn, gid, desk.gaps),
                        gid not in inactive_full,
                        f"Active mismatch for {gid}",
                    )
                    self.assertEqual(
                        reductions.single_live_incoming_depth(conn, gid),
                        incoming_full.get(gid, 0),
                        f"Depth mismatch for {gid}",
                    )


class DirectTaskAndShareFastPathTests(unittest.TestCase):
    def test_direct_task_and_share_recent_lemmas_never_invoke_full_research_gaps(self):
        with tempfile.TemporaryDirectory() as folder:
            gaps = [
                {
                    "id": "L-parent",
                    "module": "Conjectures.Goldbach.Parent",
                    "file": "lean/Conjectures/Goldbach/Parent.lean",
                    "statement": "1 = 1",
                    "brief": {"en": "Parent brief", "zh": "父任务"},
                    "imports": [],
                    "role": "target",
                    "depends_on": ["L-child-superseded"],
                },
                {
                    "id": "L-child-superseded",
                    "module": "Conjectures.Goldbach.Child",
                    "file": "lean/Conjectures/Goldbach/Child.lean",
                    "statement": "2 = 2",
                    "brief": {"en": "Child brief", "zh": "子任务"},
                    "imports": [],
                    "role": "lemma",
                    "depends_on": [],
                },
                {
                    "id": "L-open",
                    "module": "Conjectures.Goldbach.Open",
                    "file": "lean/Conjectures/Goldbach/Open.lean",
                    "statement": "3 = 3",
                    "brief": {"en": "Open brief", "zh": "开放任务"},
                    "imports": [],
                    "role": "lemma",
                    "depends_on": [],
                },
            ]
            desk = Desk(Path(folder) / "desk.sqlite3", gaps, SECRET)
            now = int(time.time())
            with desk.transaction(write=True) as conn:
                # Mark L-parent proved -> L-child-superseded becomes superseded_by_parent!
                conn.execute("INSERT INTO assembled_proofs VALUES ('L-parent', 101, '{}')")
                # Insert an active cut task and an orphaned cut task
                active_cut = "L-goldbach-cut-" + "a" * 24
                orphan_cut = "L-goldbach-cut-" + "b" * 24
                for cid, stmt in ((active_cut, "4 = 4"), (orphan_cut, "5 = 5")):
                    desc = reductions.target(
                        {"id": cid, "statement": stmt, "brief": {"en": f"Brief {cid}", "zh": f"简述 {cid}"}},
                        "Conjectures.Cuts.Task" + cid[-24:],
                    )
                    conn.execute("INSERT INTO cut_tasks VALUES (?, ?)", (cid, json.dumps(desc)))
                conn.execute("INSERT INTO reductions VALUES (10, 'L-open', 'Conjectures.Cuts.Cut10', 'live', NULL)")
                conn.execute("INSERT INTO cut_premises VALUES (10, 1, ?)", (active_cut,))
                # Record an accepted lease on L-parent for share_recent_lemmas
                conn.execute(
                    """
                    INSERT INTO goldbach_leases(
                        token_hash, gap, statement_sha256, handle, ip_key,
                        claimed_at, expires_at, absolute_expires_at,
                        run_id, kind, finished_at, verdict, points
                    ) VALUES ('tok_p', 'L-parent', ?, 'alice', 'ip1', ?, ?, ?, 101, 'prove', ?, 'ACCEPTED', 50)
                    """,
                    (reductions.digest("1 = 1"), now - 100, now + 100, now + 100, now - 10),
                )

            with (
                mock.patch.object(desk, "research_gaps", side_effect=AssertionError("research_gaps must not run")),
                mock.patch.object(reductions, "task_dispatch_metrics", side_effect=AssertionError("task_dispatch_metrics must not run")),
            ):
                with desk.transaction() as conn:
                    # Unknown task -> 404
                    self.assertEqual(desk.direct_task(conn, {"gap": "L-missing"})[0], 404)
                    # Proved parent -> 409 task_closed
                    self.assertEqual(desk.direct_task(conn, {"gap": "L-parent"})[0], 409)
                    # Superseded child lemma -> 409 task_closed
                    self.assertEqual(desk.direct_task(conn, {"gap": "L-child-superseded"})[0], 409)
                    # Orphaned inactive cut -> 409 task_closed
                    self.assertEqual(desk.direct_task(conn, {"gap": orphan_cut})[0], 409)
                    # Active cut -> 200
                    st, res = desk.direct_task(conn, {"gap": active_cut})
                    self.assertEqual(st, 200)
                    self.assertEqual(res["gap"]["id"], active_cut)
                    # Open static task (prove + refute) -> 200 + discussion links
                    st, res = desk.direct_task(conn, {"gap": "L-open"})
                    self.assertEqual(st, 200)
                    self.assertEqual(res["gap"]["id"], "L-open")
                    self.assertIn("L-open", res["discussion"]["search_url"])
                    self.assertIn("L-open", res["discussion"]["new_url"])
                    st_ref, res_ref = desk.direct_task(conn, {"gap": "L-open", "kind": "refute"})
                    self.assertEqual(st_ref, 200)
                    self.assertTrue(res_ref["gap"]["module"].startswith("Conjectures.Cuts.Refute"))
                    self.assertIn("L-open", res_ref["discussion"]["search_url"])

                # share_recent_lemmas also skips research_gaps
                lemmas = share_recent_lemmas(desk, "alice", "en", limit=3)
                self.assertEqual(len(lemmas), 1)
                self.assertEqual(lemmas[0]["id"], "L-parent")
                self.assertEqual(lemmas[0]["brief"], "Parent brief")


class StoreLockDecouplingAndCachingTests(unittest.TestCase):
    def _setup_store_with_task(self, root: Path):
        store = PlatformStore(root / "cp")
        now = int(time.time())
        actor = store.ensure_actor("alice")
        with store._tx():
            store._conn.execute(
                """
                INSERT INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, depth, status, closed_reason, points_base, opened_at,
                    depends_on_json, imports_json, metadata_json, author_handle,
                    lean_checked_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "L-goldbach-locktest",
                    "goldbach",
                    "default",
                    "Conjectures.Goldbach.LockTest",
                    "lean/Conjectures/Goldbach/LockTest.lean",
                    "1 = 1",
                    policy.sha256_text("1 = 1"),
                    "seed",
                    0,
                    "open",
                    "",
                    10,
                    now,
                    "[]",
                    "[]",
                    "{}",
                    "seed",
                    now,
                    now,
                    now,
                ),
            )
        return store, {"actor_id": actor["id"], "handle": actor["handle"], "scopes": ["submit"]}

    def _assert_store_lock_is_free_from_other_thread(self, store: PlatformStore) -> bool:
        acquired = []

        def _probe():
            ok = store._lock.acquire(blocking=False)
            if ok:
                store._lock.release()
            acquired.append(ok)

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        return bool(acquired and acquired[0])

    def test_create_submission_and_ci_event_do_not_hold_store_lock_during_disk_io(self):
        with tempfile.TemporaryDirectory() as folder:
            store, actor = self._setup_store_with_task(Path(folder))
            try:
                guard_free = []
                write_free = []
                orig_guard = policy.static_guard_files
                orig_write = vault.atomic_write_bytes
                orig_copy = vault.atomic_copy_path

                def _spy_guard(*a, **kw):
                    guard_free.append(self._assert_store_lock_is_free_from_other_thread(store))
                    return orig_guard(*a, **kw)

                def _spy_write(path, data):
                    write_free.append((Path(path).name, self._assert_store_lock_is_free_from_other_thread(store)))
                    return orig_write(path, data)

                def _spy_copy(path, source):
                    write_free.append((Path(path).name, self._assert_store_lock_is_free_from_other_thread(store)))
                    return orig_copy(path, source)

                proof_src = b"theorem Conjectures.Goldbach.LockTest : 1 = 1 := rfl\n"
                with (
                    mock.patch.object(policy, "static_guard_files", side_effect=_spy_guard),
                    mock.patch.object(vault, "atomic_write_bytes", side_effect=_spy_write),
                    mock.patch.object(vault, "atomic_copy_path", side_effect=_spy_copy),
                ):
                    sub = store.create_submission(
                        task_id="L-goldbach-locktest",
                        kind="prove",
                        files={"lean/Conjectures/Goldbach/LockTest.lean": proof_src},
                        actor=actor,
                    )
                    self.assertEqual(guard_free, [True])
                    self.assertTrue(write_free and all(ok for _, ok in write_free))

                    # Now accept the job via apply_ci_v4_event and verify proof vault + verified-imports.json
                    # disk fsync writes ALSO run without holding store._lock!
                    write_free.clear()
                    res = store.apply_ci_v4_event({
                        "event_id": "evt_accept_1",
                        "event_type": "completed",
                        "job_id": sub["job_id"],
                        "verdict": "accepted",
                        "manifest": {},
                    })
                    self.assertEqual(res["verdict"], "accepted")
                    names = [name for name, _ in write_free]
                    self.assertIn("LockTest.lean", names)
                    self.assertIn("verified-imports.json", names)
                    self.assertTrue(all(ok for _, ok in write_free), f"lock held during writes: {write_free}")

                # Verified index cache serves verified_imports_sha256() and get_verified_imports_bytes()
                # without acquiring store._lock (hold store._lock from main thread and call from worker thread).
                sha_out = []
                with store._lock:
                    def _read_cached():
                        sha_out.append((store.verified_imports_sha256(), len(store.get_verified_imports_bytes())))

                    t = threading.Thread(target=_read_cached)
                    t.start()
                    t.join(timeout=2.0)
                self.assertEqual(len(sha_out), 1)
                self.assertEqual(len(sha_out[0][0]), 64)
                self.assertGreater(sha_out[0][1], 10)
            finally:
                store.close()

    def test_create_submission_cleans_up_staged_files_on_phase3_toctou_conflict(self):
        with tempfile.TemporaryDirectory() as folder:
            store, actor = self._setup_store_with_task(Path(folder))
            try:
                orig_write = vault.atomic_write_bytes

                def _close_task_after_write(path, data):
                    orig_write(path, data)
                    # Simulate another worker resolving the task during Phase 2 disk I/O!
                    with store._tx():
                        store._conn.execute("UPDATE tasks SET status='proved' WHERE id='L-goldbach-locktest'")

                proof_src = b"theorem Conjectures.Goldbach.LockTest : 1 = 1 := rfl\n"
                with mock.patch.object(vault, "atomic_write_bytes", side_effect=_close_task_after_write):
                    with self.assertRaises(StoreError) as ctx:
                        store.create_submission(
                            task_id="L-goldbach-locktest",
                            kind="prove",
                            files={"lean/Conjectures/Goldbach/LockTest.lean": proof_src},
                            actor=actor,
                        )
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "task_not_open")
                # No orphaned submission files left behind on disk.
                remaining = list(store.submissions_dir.rglob("*.lean"))
                self.assertEqual(remaining, [])
            finally:
                store.close()

    def test_pending_v3_only_counts_serves_lock_free_cache_and_invalidates_on_tx_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            store, actor = self._setup_store_with_task(Path(folder))
            try:
                self.assertEqual(store.pending_v3_only_counts("goldbach"), {})

                # Second read hits cache without needing store._lock!
                cached_res = []
                with store._lock:
                    t = threading.Thread(target=lambda: cached_res.append(store.pending_v3_only_counts("goldbach")))
                    t.start()
                    t.join(timeout=2.0)
                self.assertEqual(cached_res, [{}])

                # Creating a submission commits _tx(), immediately invalidating pending cache!
                proof_src = b"theorem Conjectures.Goldbach.LockTest : 1 = 1 := rfl\n"
                sub = store.create_submission(
                    task_id="L-goldbach-locktest",
                    kind="prove",
                    files={"lean/Conjectures/Goldbach/LockTest.lean": proof_src},
                    actor=actor,
                )
                self.assertEqual(store.pending_v3_only_counts("goldbach"), {"L-goldbach-locktest": 1})

                # Cancelling immediately clears cache again.
                store.cancel_submission(sub["submission_id"], actor=actor)
                self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
            finally:
                store.close()

    def test_list_tasks_and_get_task_release_store_lock_during_ranking_and_hydration(self):
        with tempfile.TemporaryDirectory() as folder:
            store, _actor = self._setup_store_with_task(Path(folder))
            try:
                readiness_lock_free = []
                hydrate_lock_free = []
                orig_readiness = store._task_readiness
                orig_hydrate = store._hydrate_task

                def _spy_readiness(*a, **kw):
                    readiness_lock_free.append(self._assert_store_lock_is_free_from_other_thread(store))
                    return orig_readiness(*a, **kw)

                def _spy_hydrate(*a, **kw):
                    hydrate_lock_free.append(self._assert_store_lock_is_free_from_other_thread(store))
                    return orig_hydrate(*a, **kw)

                with (
                    mock.patch.object(store, "_task_readiness", side_effect=_spy_readiness),
                    mock.patch.object(store, "_hydrate_task", side_effect=_spy_hydrate),
                ):
                    listed = store.list_tasks(desk="goldbach", status="open", limit=10)
                    self.assertEqual(listed["total"], 1)
                    self.assertEqual(listed["tasks"][0]["id"], "L-goldbach-locktest")
                    self.assertTrue(readiness_lock_free and all(readiness_lock_free))
                    self.assertTrue(hydrate_lock_free and all(hydrate_lock_free))

                    hydrate_lock_free.clear()
                    detail = store.get_task("L-goldbach-locktest")
                    self.assertEqual(detail["id"], "L-goldbach-locktest")
                    self.assertEqual(hydrate_lock_free, [True])
            finally:
                store.close()

    def test_overview_uses_lock_free_short_ttl_cache_and_invalidates_on_write(self):
        with tempfile.TemporaryDirectory() as folder:
            store, actor = self._setup_store_with_task(Path(folder))
            try:
                first = store.overview(public_only=True)
                self.assertEqual(first["tasks"].get("open"), 1)
                self.assertEqual(first["submissions"], {})

                # While main thread holds store._lock, another thread still gets cached overview immediately.
                cached_out = []
                with store._lock:
                    t = threading.Thread(target=lambda: cached_out.append(store.overview(public_only=True)))
                    t.start()
                    t.join(timeout=2.0)
                self.assertEqual(len(cached_out), 1)
                self.assertEqual(cached_out[0]["tasks"].get("open"), 1)

                # Mutating returned dict does not poison the cache.
                cached_out[0]["tasks"]["open"] = 999
                self.assertEqual(store.overview(public_only=True)["tasks"].get("open"), 1)

                # Committing a write via _tx() immediately invalidates overview cache.
                proof_src = b"theorem Conjectures.Goldbach.LockTest : 1 = 1 := rfl\n"
                store.create_submission(
                    task_id="L-goldbach-locktest",
                    kind="prove",
                    files={"lean/Conjectures/Goldbach/LockTest.lean": proof_src},
                    actor=actor,
                )
                after_sub = store.overview(public_only=True)
                self.assertEqual(after_sub["submissions"].get("queued"), 1)

                # Direct SQLite write outside _tx() also invalidates via total_changes token.
                store._conn.execute("UPDATE tasks SET status = 'proved' WHERE id = 'L-goldbach-locktest'")
                after_direct = store.overview(public_only=True)
                self.assertEqual(after_direct["tasks"].get("proved"), 1)
                self.assertNotIn("open", after_direct["tasks"])
            finally:
                store.close()


class ModerationBanCacheAndDisplayLeaseTests(unittest.TestCase):
    def test_ban_status_cache_avoids_redundant_db_opens_and_invalidates_immediately(self):
        with tempfile.TemporaryDirectory() as folder:
            gaps = [
                {
                    "id": "L-open-1",
                    "module": "Conjectures.Goldbach.OpenOne",
                    "file": "lean/Conjectures/Goldbach/OpenOne.lean",
                    "statement": "1 = 1",
                    "imports": [],
                    "role": "lemma",
                }
            ]
            desk = Desk(Path(folder) / "desk.sqlite3", gaps, SECRET)
            now = int(time.time())

            # First ban_status populates cache; subsequent calls do not invoke moderation_tx()!
            self.assertIsNone(desk.ban_status(1001, "alice", now))
            with mock.patch.object(desk, "moderation_tx", side_effect=AssertionError("should hit ban cache")):
                self.assertIsNone(desk.ban_status(1001, "alice", now))
                self.assertIsNone(desk.ban_status(2002, "bob", now))

            # Banning alice immediately invalidates cache and enforces temporary vs permanent precedence.
            desk.ban_actor(github_uid=1001, handle="alice", reason="temp abuse", now=now, duration_seconds=60)
            st = desk.ban_status(1001, "alice", now + 10)
            self.assertIsNotNone(st)
            self.assertFalse(st["permanent"])
            self.assertEqual(st["reason"], "temp abuse")
            self.assertIsNone(desk.ban_status(1001, "alice", now + 120))

            # Permanent ban takes precedence.
            desk.ban_actor(github_uid=1001, handle="alice", reason="perm abuse", now=now + 5, duration_seconds=None)
            st2 = desk.ban_status(1001, "alice", now + 10)
            self.assertIsNotNone(st2)
            self.assertTrue(st2["permanent"])
            self.assertEqual(st2["reason"], "perm abuse")

    def test_display_register_and_renew_work_cleanly_after_write_lock_split(self):
        with tempfile.TemporaryDirectory() as folder:
            gaps = [
                {
                    "id": "L-disp-1",
                    "module": "Conjectures.Goldbach.DispOne",
                    "file": "lean/Conjectures/Goldbach/DispOne.lean",
                    "statement": "1 = 1",
                    "imports": [],
                    "role": "lemma",
                }
            ]
            desk = Desk(Path(folder) / "desk.sqlite3", gaps, SECRET)
            now = int(time.time())
            auth = contributor_pass(SECRET, 777, "alice", now + 3600)

            code1, reg = desk.display_lease("register", {"gap": "L-disp-1"}, auth, now)
            self.assertEqual(code1, 200, reg)
            self.assertEqual(reg["reported_users"], 1)
            self.assertEqual(reg["heartbeat_bonus_points"], 0)

            code2, ren = desk.display_lease("renew", {"lease_id": reg["lease_id"]}, auth, now + 60)
            self.assertEqual(code2, 200, ren)
            self.assertEqual(ren["lease_id"], reg["lease_id"])
            self.assertEqual(ren["reported_users"], 1)


if __name__ == "__main__":
    unittest.main()
