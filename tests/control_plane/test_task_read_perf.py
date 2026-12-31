"""Catalogue projections must retain the previous Python ranking and permission rules."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy.web.control_plane import _task_reads, task_ratings
from deploy.web.control_plane.store import PlatformStore, StoreError
from benchmarks.task_reads import NOW, seed, tid

from ops.postgres_core.schema import ident
from tests.support import postgres as pg
from tests.support.sqlite import bootstrap, raw_copy


class CatalogueChecks:
    def external_write(self, sql, *params):
        if not isinstance(self.other, sqlite3.Connection):
            sql = sql.replace("?", "%s")
        self.other.execute(sql, params)

    def assert_page(self, *, desk=None, status="open", ready_only=False, exclude_challenges=False,
                    sort="points_desc", query=None, visibility="public",
                    can_view_reserve=False, can_view_deleted=False, limit=50, offset=0):
        """Independent Python reference for the pre-SQL ranking algorithm."""
        args = dict(desk=desk, status=status, ready_only=ready_only,
                    exclude_challenges=exclude_challenges, sort=sort, query=query,
                    visibility=visibility, can_view_reserve=can_view_reserve,
                    can_view_deleted=can_view_deleted, limit=limit, offset=offset)
        rows = [dict(row) for row in self.store._conn.execute(
            "SELECT t.*, d.visibility AS desk_visibility FROM tasks t JOIN desks d ON d.slug=t.desk"
        )]
        statuses = {r["id"]: r["status"] for r in rows}
        vis = visibility if can_view_reserve else "public"
        ranked = []
        for row in rows:
            if desk and row["desk"] != desk:
                continue
            if status and status != "all" and row["status"] != status:
                continue
            if vis == "public" and (row["visibility"] != "public" or row["desk_visibility"] != "public"):
                continue
            if vis == "reserve" and "reserve" not in (row["visibility"], row["desk_visibility"]):
                continue
            if (vis != "all" or not can_view_deleted) and row["desk_visibility"] == "deleted":
                continue
            meta = json.loads(row["metadata_json"] or "{}")
            if exclude_challenges and bool(meta.get("challenge_only", False)):
                continue
            if query and not any(query.strip().lower() in row[k].lower() for k in ("id", "statement", "metadata_json")):
                continue
            deps = json.loads(row["depends_on_json"] or "[]")
            rank = (2 if any(statuses.get(d) == "refuted" for d in deps)
                    else 1 if any(statuses.get(d) != "proved" for d in deps) else 0)
            if ready_only and rank:
                continue
            points = self.store._calc_task_points(
                row["points_base"], row["opened_at"], row["status"], row["updated_at"], self.clock.return_value
            )
            if sort == "points_desc":
                key = -points
            elif sort == "points_asc":
                key = points
            elif sort == "newest":
                key = -(row["opened_at"] or row["created_at"] or 0)
            elif sort == "updated_desc":
                key = -(row["updated_at"] or 0)
            else:
                raise AssertionError(f"unexpected sort {sort!r}")
            ranked.append((rank, key, row["id"], points))
        ranked.sort()
        start, size = max(0, offset), max(1, min(200, limit))
        expected = [(name, pts, ("ready", "deps_incomplete", "blocked_refuted")[rank])
                    for rank, _key, name, pts in ranked[start:start + size]]
        full = self.store.list_tasks(**args)
        self.assertEqual((full["total"], full["limit"], full["offset"]), (len(ranked), size, start))
        self.assertEqual([(t["id"], t["points"], t["readiness"]) for t in full["tasks"]], expected)
        fields = ("id", "desk", "status", "statement_sha256", "updated_at", "points", "readiness", "challenge_only")
        summary = self.store.list_tasks(summary=True, **args)
        self.assertEqual(summary, {**full, "tasks": [{k: t[k] for k in fields} for t in full["tasks"]]})

    def test_rank_bounds_ties_and_visibility_match_python(self):
        with self.store._tx():
            db = self.store._conn
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            db.execute("UPDATE tasks SET visibility='reserve' WHERE id=?", (tid(4),))
            db.execute("UPDATE tasks SET opened_at=0, updated_at=0, points_base=0 WHERE id=?", (tid(6),))
            db.execute("UPDATE tasks SET depends_on_json='', points_base=-5 WHERE id=?", (tid(16),))
            db.execute("UPDATE tasks SET opened_at=?, updated_at=? WHERE id=?", (NOW + 60, NOW - 10, tid(32)))
            db.execute("UPDATE tasks SET depends_on_json=?, opened_at=? WHERE id=?",
                       (json.dumps(["missing", tid(1)]), NOW - 179, tid(12)))
            db.execute("UPDATE tasks SET depends_on_json='[]', opened_at=?, points_base=7 WHERE id IN (?,?)",
                       (NOW - 179, tid(8), tid(24)))
        for args in (
            {}, dict(limit=4, offset=2), dict(ready_only=True, desk="goldbach"),
            dict(status=None, visibility="reserve", can_view_reserve=True),
            dict(status="all", visibility="all", can_view_reserve=True, limit=500),
            dict(status="proved", query="saMple 1", limit=10), dict(desk="erdos", visibility="all"),
            dict(limit=0, offset=-1), dict(status="all", offset=10**40), dict(status="closed"),
        ):
            with self.subTest(**args):
                self.assert_page(**args)
        self.assertEqual(self.store.get_task(tid(12))["readiness"], "blocked_refuted")
        self.assertEqual(self.store.get_task(tid(8))["points"], 7)
        self.clock.return_value += 1
        self.assertEqual(self.store.get_task(tid(8))["points"], 8)
        self.assert_page()
        with self.store._tx():
            self.store._conn.execute("UPDATE desks SET visibility='deleted' WHERE slug='erdos'")
        for can_delete in (True, False):
            self.assert_page(status="all", visibility="all", can_view_reserve=True, can_view_deleted=can_delete)
        for reserve, deleted in ((False, True), (True, False), (False, False)):
            with self.assertRaises(StoreError) as denied:
                self.store.get_task(tid(0), can_view_reserve=reserve, can_view_deleted=deleted)
            self.assertEqual(denied.exception.code, "task_not_found")
        self.assertEqual(self.store.get_task(tid(0))["id"], tid(0))

    def test_external_commit_after_ranking_rechecks_page_and_dependencies(self):
        self.external_write("UPDATE tasks SET depends_on_json=? WHERE id=?", json.dumps([tid(6)]), tid(8))
        self.assertEqual(self.store.get_task(tid(8))["readiness"], "ready")
        self.external_write("UPDATE tasks SET status='refuted' WHERE id=?", tid(6))
        self.assertEqual(self.store.get_task(tid(8))["readiness"], "blocked_refuted")
        self.assert_page(ready_only=True)
        ranked = _task_reads.ranked_ids
        hidden = []

        def hide_first(*args, **kwargs):
            count, ids = ranked(*args, **kwargs)
            hidden.append(ids[0])
            self.external_write("UPDATE tasks SET visibility='reserve' WHERE id=?", ids[0])
            return count, ids

        with patch.object(_task_reads, "ranked_ids", hide_first):
            page = self.store.list_tasks(desk="goldbach", limit=3)
        self.assertEqual(len(page["tasks"]), 2)
        self.assertNotIn(hidden[0], {row["id"] for row in page["tasks"]})
        with self.assertRaises(StoreError):
            self.store.get_task(hidden[0], can_view_reserve=False)
        self.assert_page()

    def test_scattered_dependencies_and_full_page_visibility_recheck(self):
        def candidate(i):
            ids = [tid(2 + 4 * ((i + 7 * k) % 20)) for k in range(16)]
            if i % 4 == 1:
                ids[-1] = "missing"
            if i % 4 == 3:
                ids[-2:] = ["missing", tid(1)]
            return (tid(i), "erdos" if i % 5 == 0 else "goldbach", f"Task{i}", f"Task{i}.lean",
                    NOW - 180 * i, json.dumps(ids))

        with self.store._tx():
            self.store._conn.executemany("""
                INSERT INTO tasks(id,desk,module,file,statement,statement_sha256,opened_at,
                                  depends_on_json,created_at,updated_at)
                VALUES(?,?,?,?,'sample','test',?,?,1,1)
            """, (candidate(i) for i in range(100, 360)))
        self.assert_page(limit=12)
        self.assert_page(limit=200, offset=5)
        self.assert_page(limit=200, offset=180)
        self.assert_page(limit=200, ready_only=True)
        ranked = _task_reads.ranked_ids
        desks = dict(self.store._conn.execute("SELECT id, desk FROM tasks"))
        visible = []

        def hide_desk_and_task(*args, **kwargs):
            count, ids = ranked(*args, **kwargs)
            self.assertEqual(len(ids), 200)
            remaining = [i for i in ids if desks[i] != "erdos"]
            self.assertLess(len(remaining), len(ids))
            self.external_write("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")
            self.external_write("UPDATE tasks SET visibility='reserve' WHERE id=?", remaining[0])
            visible.extend(remaining[1:])
            return count, ids

        with patch.object(_task_reads, "ranked_ids", hide_desk_and_task):
            page = self.store.list_tasks(limit=200)
        self.assertEqual([row["id"] for row in page["tasks"]], visible)

    def test_public_battle_rating_follows_external_visibility_changes(self):
        self.store._battle_topology_pg_ttl_s = 0.0
        a, b = tid(44), tid(48)
        self.external_write("UPDATE tasks SET depends_on_json='[]' WHERE desk='goldbach'")
        self.external_write("UPDATE tasks SET route_id='alpha', metadata_json=? WHERE id=?",
                            json.dumps({"plain_statement": {"en": "x" * 234}}), a)
        self.external_write("UPDATE tasks SET route_id='beta', depends_on_json=? WHERE id=?",
                            json.dumps([a]), b)
        for visibility, expected in (("reserve", (52, "R")), ("public", (53, "SR")), ("reserve", (52, "R"))):
            self.external_write("UPDATE tasks SET visibility=? WHERE id=?", visibility, b)
            detail = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
            self.assertEqual((detail["power"], detail["rarity"]), expected)
            page = self.store.list_tasks(query=a, limit=1)
            self.assertEqual(page["tasks"][0]["battle_rating"], detail)

    def test_public_battle_topology_cache_hits_and_invalidates_across_writes(self):
        self.store._battle_topology_pg_ttl_s = 0.0
        a, b = tid(44), tid(48)
        self.external_write("UPDATE tasks SET depends_on_json='[]' WHERE desk='goldbach'")
        self.external_write("UPDATE tasks SET route_id='alpha', metadata_json=? WHERE id=?",
                            json.dumps({"plain_statement": {"en": "x" * 234}}), a)
        self.external_write("UPDATE tasks SET route_id='beta', visibility='reserve', depends_on_json=? WHERE id=?",
                            json.dumps([a]), b)
        # Warm cache for goldbach
        base = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
        self.assertEqual((base["power"], base["rarity"]), (52, "R"))

        real_fetch = task_ratings.public_battle_rows_for_desks
        fetches = []

        def tracked_fetch(db, desks):
            fetches.append(list(desks))
            return real_fetch(db, desks)

        with patch.object(task_ratings, "public_battle_rows_for_desks", side_effect=tracked_fetch):
            self.assertEqual(self.store.get_task(a, can_view_reserve=False)["battle_rating"], base)
            self.assertEqual(self.store.list_tasks(query=a, limit=1)["tasks"][0]["battle_rating"], base)
            self.assertEqual(self.store.get_public_tasks([a])[a]["battle_rating"], base)
            self.assertEqual(fetches, [])

            # Non-topology status update on PG leaves the topology fingerprint intact.
            self.external_write("UPDATE tasks SET status='proved' WHERE id=?", b)
            _ = self.store.get_task(a, can_view_reserve=False)
            if not isinstance(self.other, sqlite3.Connection):
                self.assertEqual(fetches, [])
            fetches.clear()

            # External visibility change must immediately miss and refresh.
            self.external_write("UPDATE tasks SET visibility='public' WHERE id=?", b)
            boosted = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
            self.assertEqual((boosted["power"], boosted["rarity"]), (53, "SR"))
            self.assertEqual(fetches, [["goldbach"]])
            fetches.clear()
            self.assertEqual(self.store.get_task(a, can_view_reserve=False)["battle_rating"], boosted)
            self.assertEqual(fetches, [])

            # External approved route change must also invalidate topology cache.
            self.external_write(
                "INSERT INTO routes(desk,id,title_zh,title_en,feeds_json,created_at,status) "
                "VALUES('goldbach','cache-extra','','',?,1,'approved')",
                json.dumps(["alpha"]),
            )
            routed = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
            self.assertEqual(routed["dims"]["I"], boosted["dims"]["I"] + 3)
            self.assertEqual(fetches, [["goldbach"]])
            fetches.clear()
            self.assertEqual(self.store.get_task(a, can_view_reserve=False)["battle_rating"], routed)
            self.assertEqual(fetches, [])

            # Nested transaction rollback must see uncommitted writes without poisoning cache.
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with self.store._tx():
                    self.store._conn.execute("UPDATE tasks SET visibility='reserve' WHERE id=?", (b,))
                    inside = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
                    self.assertEqual(inside["dims"]["I"], routed["dims"]["I"] - 3)
                    raise RuntimeError("rollback")
            fetches.clear()
            after = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
            self.assertEqual(after, routed)
            if not isinstance(self.other, sqlite3.Connection):
                self.assertEqual(fetches, [])
            fetches.clear()
            self.assertEqual(self.store.get_task(a, can_view_reserve=False)["battle_rating"], routed)
            self.assertEqual(fetches, [])

    def test_flags_proof_and_reduction_projection(self):
        task = self.store.get_task(tid(6))
        proof = task["verified_proof"]
        self.assertEqual(proof["module"], "Conjectures.Bench.T6")
        self.assertEqual(set(proof), {"module", "entry_file", "entry_sha256", "decl_name", "verified_at", "submission_id"})
        self.assertEqual(task["hard_flag"], self.store.active_hard_flag_for_task(tid(6)))
        self.assertNotIn("evidence", task["hard_flag"])
        self.assertNotIn("flagger_identity", task["hard_flag"])
        self.assertNotIn("review_note", task["hard_flag"])
        self.assertIn("Solved", self.store.get_task(tid(7))["hard_flag"]["label_en"])
        reductions = self.store.get_task(tid(4))["reductions"]
        self.assertEqual(len(reductions), 24)
        self.assertEqual([row["id"] for row in reductions], [f"r{i}" for i in reversed(range(24))])
        self.assertEqual(reductions[0]["premises"], [tid(i) for i in range(23, 27)])
        self.assertFalse(any(key.startswith("_") for key in task))
        self.external_write("UPDATE task_hard_flags SET status='revoked' WHERE task_id=?", tid(6))
        self.assertIsNone(self.store.get_task(tid(6))["hard_flag"])
        self.assertNotIn(tid(6), self.store.active_hard_flags_for_desk("goldbach"))

    def test_nested_reader_respects_rollback(self):
        before = self.store.list_tasks(summary=True)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.store._tx():
                self.store._conn.execute("UPDATE tasks SET status='proved' WHERE id=?", (tid(8),))
                self.assertEqual(self.store.get_task(tid(8))["status"], "proved")
                self.assertEqual(self.store.list_tasks()["total"], before["total"] - 1)
                raise RuntimeError("rollback")
        self.assertEqual(self.store.list_tasks(summary=True), before)

    def test_excluded_challenges_use_the_same_scope_and_readiness_before_paging(self):
        # 4 is ready, 8 has an open prerequisite, 12 has a refuted prerequisite.
        with self.store._tx():
            db = self.store._conn
            db.execute("UPDATE tasks SET metadata_json=? WHERE id IN (?,?,?,?,?,?)",
                       (json.dumps({"challenge_only": True, "brief": {"en": "needle"}}),
                        tid(4), tid(8), tid(12), tid(16), tid(20), tid(6)))
            db.execute("UPDATE tasks SET visibility='reserve' WHERE id=?", (tid(16),))
            db.execute("UPDATE desks SET visibility='reserve' WHERE slug='erdos'")

        for filters, expected in (
            ({}, 3), ({"ready_only": True}, 1), ({"query": tid(8), "ready_only": True}, 0),
            ({"desk": "erdos"}, 0), ({"status": "proved"}, 1),
            ({"visibility": "reserve", "can_view_reserve": True}, 2),
            ({"visibility": "all", "can_view_reserve": False}, 3),
        ):
            with self.subTest(**filters):
                args = {"query": "needle", **filters}
                all_tasks = self.store.list_tasks(**args)
                self.assertNotIn("excluded_challenge_count", all_tasks)
                self.assertEqual(all_tasks["total"], expected)
                for summary in (False, True):
                    page = self.store.list_tasks(**args, exclude_challenges=True, summary=summary, limit=1)
                    self.assertEqual((page["total"], page["tasks"]), (0, []))
                    self.assertEqual(page["excluded_challenge_count"], expected)

    def test_excluded_challenges_survive_rank_cache_prefix_and_full_load(self):
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET metadata_json=? WHERE id IN (?,?)",
                                     (json.dumps({"challenge_only": True}), tid(4), tid(8)))
        # PostgreSQL's three-DB fixture also seeds two legacy tasks.
        ordinary_total = self.store.list_tasks(summary=True)["total"] - 2
        with (
            patch.object(self.store, "_pg_task_read_cache_enabled", return_value=True),
            patch("deploy.web.control_plane.store.TASK_RANKED_IDS_PREFIX_LIMIT", 2),
            patch.object(_task_reads, "ranked_ids", wraps=_task_reads.ranked_ids) as rank,
        ):
            args = dict(exclude_challenges=True, limit=1, use_ranked_cache=True)
            for offset in (0, 1, 3, 100):
                page = self.store.list_tasks(**args, offset=offset, summary=bool(offset))
                self.assertEqual((page["total"], page["excluded_challenge_count"]), (ordinary_total, 2))
                self.assertEqual(len(page["tasks"]), int(offset < ordinary_total))
            self.assertEqual([call.kwargs["limit"] for call in rank.call_args_list], [2, None])
            self.store.set_ci_closing({tid(4): self.store.get_task(tid(4))["statement_sha256"]})
            self.assertEqual(self.store.list_tasks(**args)["excluded_challenge_count"], 1)

    def test_exclude_challenges_and_sort_modes_match_python(self):
        with self.store._tx():
            db = self.store._conn
            db.execute(
                "UPDATE tasks SET metadata_json=? WHERE id IN (?,?)",
                (json.dumps({"challenge_only": True, "brief": {"en": "hard challenge"}}), tid(4), tid(8)),
            )
            db.execute(
                "UPDATE tasks SET metadata_json=? WHERE id=?",
                (json.dumps({"challenge_only": False}), tid(12)),
            )
        for args in (
            dict(exclude_challenges=True),
            dict(exclude_challenges=True, ready_only=True, desk="goldbach"),
            dict(sort="points_asc", limit=10),
            dict(sort="newest", limit=10),
            dict(sort="updated_desc", limit=10),
            dict(exclude_challenges=True, sort="points_asc", limit=5, offset=2),
            dict(exclude_challenges=True, sort="newest", desk="goldbach", limit=5),
        ):
            with self.subTest(**args):
                self.assert_page(**args)
        summary_all = self.store.list_tasks(summary=True, limit=200)
        by_id = {row["id"]: row for row in summary_all["tasks"]}
        self.assertTrue(by_id[tid(4)]["challenge_only"])
        self.assertTrue(by_id[tid(8)]["challenge_only"])
        self.assertFalse(by_id[tid(12)]["challenge_only"])
        summary_regular = self.store.list_tasks(summary=True, exclude_challenges=True, limit=200)
        self.assertEqual(summary_regular["total"], summary_all["total"] - 2)
        self.assertEqual(summary_regular["excluded_challenge_count"], 2)
        self.assertFalse(any(row["challenge_only"] for row in summary_regular["tasks"]))
        with self.assertRaises(StoreError) as bad_sort:
            self.store.list_tasks(sort="bogus")
        self.assertEqual(bad_sort.exception.code, "invalid_sort")

    def test_settled_task_points_stay_frozen_after_metadata_visibility_and_route_edits(self):
        # Issue #492: editing title/visibility/route of a proved or closed task must NOT inflate points,
        # and already-corrupted tasks (updated_at > verified_proofs.verified_at) must immediately heal.
        target_proved = tid(6)  # seeded as status='proved' with verified_proofs row
        target_closed = tid(8)  # open task we will close, edit, and reopen
        t0 = NOW - 180 * 104
        t_proved = NOW
        t_later = NOW + 180 * 25  # +75 minutes (+25 points if erroneously using updated_at)

        with self.store._tx():
            db = self.store._conn
            db.execute(
                "UPDATE tasks SET points_base=1, opened_at=?, updated_at=?, metadata_json='{}' WHERE id=?",
                (t0, t_later, target_proved),  # simulate already-corrupted OQ02 where updated_at > verified_at
            )
            db.execute(
                "UPDATE verified_proofs SET verified_at=? WHERE module=(SELECT resolved_module FROM tasks WHERE id=?)",
                (t_proved, target_proved),
            )
            db.execute(
                "UPDATE tasks SET points_base=1, opened_at=?, updated_at=?, metadata_json='{}' WHERE id=?",
                (t0, t0, target_closed),
            )

        # 1) Already-corrupted proved task immediately heals back to 105 across get_task, list_tasks, summary, and hard_flag.
        detail = self.store.get_task(target_proved, can_view_reserve=True)
        self.assertEqual(detail["points"], 105)
        full_list = {t["id"]: t for t in self.store.list_tasks(status="all", limit=200)["tasks"]}
        summary_list = {t["id"]: t for t in self.store.list_tasks(status="all", summary=True, limit=200)["tasks"]}
        self.assertEqual(full_list[target_proved]["points"], 105)
        self.assertEqual(summary_list[target_proved]["points"], 105)

        # Editing plain_statement (title) even further into the future must NOT inflate points.
        with patch("time.time", return_value=t_later + 180 * 50):
            updated = self.store.update_task_metadata(
                target_proved,
                {"plain_statement": {"zh": "修正标题", "en": "Edited title"}},
                actor_handle="admin",
                is_admin=True,
            )
        self.assertEqual(updated["points"], 105)
        self.assertEqual(self.store.get_task(target_proved, can_view_reserve=True)["points"], 105)

        # 2) Closed task without a verified_proofs row freezes at close time across metadata/visibility edits,
        #    and resumes accruing points if reopened.
        with patch("time.time", return_value=t_proved):
            closed = self.store.set_task_closed(
                target_closed, closed=True, reason="pause", actor_handle="admin", is_admin=True,
            )
        self.assertEqual(closed["points"], 105)
        with patch("time.time", return_value=t_later):
            edited = self.store.update_task_metadata(
                target_closed,
                {"plain_statement": {"zh": "关闭后改标题", "en": "Edited while closed"}},
                actor_handle="admin",
                is_admin=True,
            )
            self.assertEqual(edited["points"], 105)
            self.store.set_task_visibility([target_closed], "reserve", actor_handle="admin")
            self.assertEqual(self.store.get_task(target_closed, can_view_reserve=True)["points"], 105)
            # Reopening clears settled_at so open points accrue again at t_later (= 130).
            reopened = self.store.set_task_closed(
                target_closed, closed=False, reason="resume", actor_handle="admin", is_admin=True,
            )
            self.assertEqual(reopened["points"], 130)

class SQLiteCatalogueTests(CatalogueChecks, unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("time.time", return_value=NOW))
        root = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(PlatformStore(root)))
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            seed(db, tasks=80, flags=32, cuts=24, deps=3)
        self.other = self.enterContext(closing(sqlite3.connect(self.store.db_path, isolation_level=None)))

    def test_bounds_queries_and_never_fetches_private_flag_fields(self):
        reads = []
        self.store._conn.set_trace_callback(reads.append)
        try:
            def sql_reads():
                return [sql for sql in reads if not sql.lstrip().startswith("PRAGMA ")]

            self.store.get_task(tid(4))
            self.assertLessEqual(len(sql_reads()), 4)
            self.assertEqual(sum("reduction_premises" in sql for sql in reads), 1)
            self.assertEqual(sum("FROM routes" in sql for sql in reads), 1)
            self.assertFalse(any("evidence" in sql or "flagger_identity" in sql or "f.*" in sql for sql in reads))
            reads.clear()
            self.assertEqual(self.store.get_task(tid(8))["reductions"], [])
            self.assertEqual(len(sql_reads()), 1)
            self.assertEqual(sum("FROM routes" in sql for sql in reads), 0)
            self.other.execute("UPDATE tasks SET route_id='alpha' WHERE id=?", (tid(8),))
            reads.clear()
            self.assertEqual(self.store.get_task(tid(8))["reductions"], [])
            self.assertEqual(len(sql_reads()), 2)
            self.assertEqual(sum("FROM routes" in sql for sql in reads), 1)
            reads.clear()
            self.assertEqual(self.store.get_task(tid(8))["reductions"], [])
            self.assertEqual(len(sql_reads()), 1)
            reads.clear()
            self.store.list_tasks(limit=4, status="all")
            self.assertLessEqual(len(sql_reads()), 3)
            self.assertFalse(any("evidence" in sql or "flagger_identity" in sql or "f.*" in sql for sql in reads))
            reads.clear()
            self.store.list_tasks(limit=4, status="all")
            self.assertEqual(len(sql_reads()), 2)
            self.assertEqual(sum("FROM routes" in sql for sql in reads), 0)
            reads.clear()
            self.store.list_tasks(limit=4, summary=True)
            self.assertEqual(len(reads), 2)
            self.assertFalse(any("task_hard_flags" in sql or "t.*" in sql or ", t.metadata_json" in sql for sql in reads))
        finally:
            self.store._conn.set_trace_callback(None)

    def test_excluded_count_reuses_the_ranking_query(self):
        reads = []
        self.store._conn.set_trace_callback(reads.append)
        try:
            self.store.list_tasks(summary=True, exclude_challenges=True, limit=1)
            self.assertEqual(len(reads), 2)  # ranking and page hydration
            reads.clear()
            self.store.list_tasks(summary=True, exclude_challenges=True, query="no-such-task")
            self.assertEqual(len(reads), 1)
        finally:
            self.store._conn.set_trace_callback(None)

    def test_cross_desk_flags_retain_existing_page_filter(self):
        self.other.execute("UPDATE task_hard_flags SET desk='erdos' WHERE task_id=?", (tid(4),))
        page = self.store.list_tasks(desk="goldbach")
        self.assertIsNone(next(t["hard_flag"] for t in page["tasks"] if t["id"] == tid(4)))
        self.assertEqual(self.store.get_task(tid(4))["hard_flag"]["desk"], "erdos")


class SQLiteReaderTests(unittest.TestCase):
    def test_fresh_snapshot_between_rank_and_page_without_flag_tables(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        work = root / "work"
        work.mkdir()
        raw_copy(work)
        bootstrap(work)
        store = self.enterContext(closing(PlatformStore(root / "vault", three_db_dir=work)))
        other = self.enterContext(closing(sqlite3.connect(store.db_path, isolation_level=None)))
        ranked = _task_reads.ranked_ids

        def hide_desk(*args, **kwargs):
            result = ranked(*args, **kwargs)
            other.execute("UPDATE desks SET visibility='reserve' WHERE slug='goldbach'")
            return result

        self.assertIsNone(store.get_task("g")["hard_flag"])
        with patch.object(_task_reads, "ranked_ids", hide_desk):
            page = store.list_tasks(desk="goldbach")
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["tasks"], [])

    def test_three_db_share_rankings_aggregates_core_and_activity(self):
        from types import SimpleNamespace
        from deploy.web import share

        root = Path(self.enterContext(TemporaryDirectory()))
        work = root / "work"
        work.mkdir()
        raw_copy(work)
        now = int(NOW)
        with closing(sqlite3.connect(work / "goldbach.sqlite3")) as db, db:
            db.execute(
                """
                INSERT INTO goldbach_leases(
                    desk, lease_seq, token_hash, gap, statement_sha256, handle, github_uid,
                    ip_key, claimed_at, expires_at, absolute_expires_at, pr, head, kind,
                    target_module, submitted_at, run_id, finished_at, verdict, points
                ) VALUES ('goldbach', 101, 'tok-share-1', 'hist-g', 'sha', 'Alice', 77, 'ip', ?, ?, ?, 0, 'aa',
                          'prove', 'M', ?, 101, ?, 'ACCEPTED', 45)
                """,
                (now - 300, now, now, now - 200, now - 100),
            )
        with closing(sqlite3.connect(work / "activity.sqlite3")) as act, act:
            act.execute(
                """
                INSERT INTO display_heartbeat_credits(
                    desk, lease_id, hour_index, github_uid, handle, gap, points, credited_at
                ) VALUES ('erdos', 99, 1, 77, 'Alice', 'hist-e', 5, ?)
                """,
                (now - 50,),
            )
        bootstrap(work)
        store = self.enterContext(closing(PlatformStore(root / "vault", three_db_dir=work)))
        with patch("time.time", return_value=NOW):
            totals, accepted_desks = share.three_db_share_rankings(
                store,
                [(SimpleNamespace(slug="goldbach"), "Goldbach"), (SimpleNamespace(slug="erdos"), "Erdos")],
            )
        self.assertEqual(totals["alice"]["points"], 50.0)
        self.assertEqual(totals["alice"]["accepted"], 1)
        self.assertEqual(totals["alice"]["desks"], 2)
        self.assertEqual([d.slug for d in accepted_desks["alice"]], ["goldbach"])


@unittest.skipUnless(pg.TEST_DSN, "requires a disposable PostgreSQL database")
class PostgresCatalogueTests(CatalogueChecks, unittest.TestCase):
    def setUp(self):
        import psycopg
        from deploy.web import core_postgres
        self.parent = Path(self.enterContext(TemporaryDirectory()))
        self.work, creds = self.parent / "work", self.parent / "creds"
        self.work.mkdir()
        creds.mkdir()
        raw_copy(self.work)
        with closing(sqlite3.connect(self.work / "goldbach.sqlite3")) as db, db:
            seed(db, tasks=80, flags=32, cuts=24, deps=3)
        (self.work / "workspace.json").write_text(json.dumps(bootstrap(self.work)), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(creds), GOLDBACH_DONATIONS="0"))
        pg.PostgresFixture.configure_core(self, creds)
        self.addCleanup(core_postgres.close_pools)
        self.store = self.enterContext(closing(PlatformStore(self.parent / "vault", three_db_dir=self.work)))
        self.other = self.enterContext(closing(psycopg.connect(pg.TEST_DSN, autocommit=True)))
        self.other.execute(f"SET search_path TO {ident(self.schema)}")
        self.clock = self.enterContext(patch("time.time", return_value=NOW))

    def test_postgres_three_db_share_rankings_and_scoring_caches(self):
        from types import SimpleNamespace
        from deploy.web import share
        from deploy.web.control_plane import scoring_tiers

        now = int(NOW)
        row = self.store._conn.execute(
            "SELECT statement_sha256, task_rev FROM tasks WHERE id=?", (tid(4),)
        ).fetchone()
        with self.store._tx():
            self.store._conn.execute(
                "INSERT OR IGNORE INTO goldbach_task_openings(desk, gap, opened_at) VALUES ('goldbach', ?, ?)",
                (tid(4), now - 600),
            )
            self.store._conn.execute(
                """
                INSERT INTO goldbach_leases(
                    desk, lease_seq, token_hash, gap, statement_sha256, task_rev, handle, github_uid,
                    ip_key, claimed_at, expires_at, absolute_expires_at, pr, head, kind,
                    target_module, submitted_at, run_id, finished_at, verdict, points
                ) VALUES ('goldbach', 201, 'tok-pg-share-1', ?, ?, ?, 'Alice', 77, 'ip', ?, ?, ?, 0, 'aa',
                          'prove', 'M', ?, 201, ?, 'ACCEPTED', 80)
                """,
                (tid(4), row["statement_sha256"], row["task_rev"], now - 300, now, now, now - 200, now - 100),
            )
        totals, accepted_desks = share.three_db_share_rankings(
            self.store,
            [(SimpleNamespace(slug="goldbach"), "Goldbach"), (SimpleNamespace(slug="erdos"), "Erdos")],
        )
        self.assertEqual(totals["alice"]["points"], 80.0)
        self.assertEqual(totals["alice"]["accepted"], 1)
        self.assertEqual([d.slug for d in accepted_desks["alice"]], ["goldbach"])

        # Scoring tier evaluation caches config & CP points on PostgreSQL and invalidates on save_settings.
        ev1 = scoring_tiers.evaluate_for_store(self.store, handle="alice", task_raw_points=50, kind="prove")
        self.assertTrue(ev1["enabled"])
        with patch.object(scoring_tiers, "get_config_on_conn", side_effect=AssertionError("should hit config cache")), \
             patch.object(self.store, "_cp_contributor_points_on_conn", side_effect=AssertionError("should hit cp points cache")):
            ev2 = scoring_tiers.evaluate_for_store(self.store, handle="alice", task_raw_points=50, kind="prove")
        self.assertEqual(ev2, ev1)
        cfg = scoring_tiers.default_config()
        cfg["enabled"] = False
        scoring_tiers.save_settings(self.store, payload=cfg, actor_handle="admin", note="disable")
        ev3 = scoring_tiers.evaluate_for_store(self.store, handle="alice", task_raw_points=50, kind="prove")
        self.assertFalse(ev3["enabled"])

    def test_postgres_battle_topology_ttl_avoids_per_request_fingerprint_scan(self):
        a, b = tid(44), tid(48)
        self.external_write("UPDATE tasks SET depends_on_json='[]' WHERE desk='goldbach'")
        self.external_write("UPDATE tasks SET route_id='alpha', metadata_json=? WHERE id=?",
                            json.dumps({"plain_statement": {"en": "x" * 234}}), a)
        self.external_write("UPDATE tasks SET route_id='beta', visibility='reserve', depends_on_json=? WHERE id=?",
                            json.dumps([a]), b)
        mono = [1000.0]
        with patch("deploy.web.control_plane.persistence.tasks.time.monotonic", side_effect=lambda: mono[0]):
            base = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
            self.assertEqual((base["power"], base["rarity"]), (52, "R"))
            with patch.object(task_ratings, "public_battle_fingerprints_pg",
                              wraps=task_ratings.public_battle_fingerprints_pg) as fp_spy:
                # Within the 10s TTL window, repeated reads must NOT re-scan tasks for fingerprints.
                mono[0] += 5.0
                self.assertEqual(self.store.get_task(a, can_view_reserve=False)["battle_rating"], base)
                self.assertEqual(self.store.list_tasks(query=a, limit=1)["tasks"][0]["battle_rating"], base)
                self.assertEqual(fp_spy.call_count, 0)

                # Local _tx() commit immediately invalidates the topology cache (0ms lag).
                with self.store._tx():
                    self.store._conn.execute("UPDATE tasks SET visibility='public' WHERE id=?", (b,))
                boosted = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
                self.assertEqual((boosted["power"], boosted["rarity"]), (53, "SR"))
                self.assertGreater(fp_spy.call_count, 0)
                fp_spy.reset_mock()

                # External PG mutation converges automatically once TTL elapses.
                self.external_write("UPDATE tasks SET visibility='reserve' WHERE id=?", b)
                mono[0] += 5.0
                self.assertEqual(self.store.get_task(a, can_view_reserve=False)["battle_rating"], boosted)
                self.assertEqual(fp_spy.call_count, 0)
                mono[0] += 6.0
                after_ttl = self.store.get_task(a, can_view_reserve=False)["battle_rating"]
                self.assertEqual((after_ttl["power"], after_ttl["rarity"]), (52, "R"))
                self.assertGreater(fp_spy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
