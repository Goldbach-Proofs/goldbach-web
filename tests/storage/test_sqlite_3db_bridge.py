"""Synthetic, locally initialized working copies only. No PlatformStore startup."""
from copy import deepcopy
import json
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy.desk import Desk
from deploy.web import board
from deploy.web.control_plane import bridge
from deploy.web.control_plane.three_db import callback_reader
from deploy.web.desk.protocol import submission_files_digest

from tests.support.archive import ARCHIVE, COMMIT, FILES, FINISHED, HEAD, M, BridgeFixture


class BridgeTests(BridgeFixture):
    def test_callback_reader_and_idempotent_write(self):
        with callback_reader(self.root) as store:
            self.assertEqual(store._conn.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(store.pending_v3_only_counts("goldbach"), {})
            with self.assertRaises(sqlite3.OperationalError):
                store._conn.execute("DELETE FROM jobs")
            self.assertTrue(bridge.sync_verified_to_desk(self.app, store, "j", {"verdict": "accepted"}))
            self.assertFalse(bridge.sync_verified_to_desk(self.app, store, "j", {"verdict": "accepted"}))
            self.assertEqual(self.verdict_count(), 1)

    def _check_board_refresh(self, apply_outcome, *, rejection=False):
        cache = self.app.BOARD_CACHE = board.BoardCache()
        desks = self.app.DESKS
        peer = desks["erdos"] = Desk.from_three_db(
            self.root, [dict(id="h", statement="h", depends_on=["g"])], b"local", slug="erdos")
        self.app.invalidate_desk_cache = lambda d, **kw: cache.invalidate(d, desks=desks, **kw)
        self.app.invalidate_rejection = lambda d: cache.invalidate_rejection(d, desks)
        graph = board.global_graph_snapshot(cache, desks)
        fresh = cache.snapshots[peer] = (time.monotonic() + 30, {}, {})
        updated = {"gaps": [], "counts": {"accepted": 1, "published": 1}}
        self.app.research_status = lambda *args, **kwargs: updated
        old = {"gaps": [], "counts": {"accepted": 0, "published": 1}}
        cache.snapshots[self.desk] = (time.monotonic() + 10, old, {})
        cache.verdict_cache[self.desk] = (("old",), ([], {}, 0))
        with patch.object(board, "Thread") as worker:
            self.assertTrue(apply_outcome())
            self.assertNotIn(self.desk, cache.verdict_cache)
            self.assertEqual(cache.verdict_gen[self.desk], 1)
            if rejection:
                self.assertNotIn(peer, cache.gen)
                self.assertIs(cache.snapshots[peer], fresh)
                self.assertIs(cache.global_graph[2], graph[1])
            else:
                self.assertEqual(cache.gen[peer], 1)
                self.assertLess(cache.snapshots[peer][0], time.monotonic())
                self.assertIsNone(cache.global_graph)
            # Hold the refresh until after the read, as when both build slots are busy.
            self.assertIs(board.board_snapshot(self.app, self.desk), old)
            self.assertEqual(cache.snapshot_misses, 0)
            worker.assert_called_once()
            worker.call_args.kwargs["target"]()
        self.assertIs(board.board_snapshot(self.app, self.desk), updated)
        self.assertEqual(cache.snapshot_builds, 1)
        bridge.invalidate_desk_views(self.app, {"goldbach"})
        self.assertNotIn(self.desk, cache.snapshots)
        self.assertLess(cache.snapshots[peer][0], time.monotonic())
        self.assertIsNone(cache.global_graph)

    def test_accepted_job_refreshes_board_without_blocking_reads(self):
        self._check_board_refresh(self.verified)

    def test_rejected_job_refreshes_board_without_blocking_reads(self):
        self._set_outcome("rejected")
        self._check_board_refresh(lambda: bridge.sync_rejected_to_desk(
            self.app, self.store, "j", {"verdict": "rejected"}), rejection=True)

    def test_native_rejection_without_a_receipt_only_refreshes_its_own_desk(self):
        self._set_outcome("rejected")
        self.payload.pop("desk_submission_id")
        self.db.execute("UPDATE jobs SET payload_json=?", (json.dumps(self.payload),))
        self.store.three_db_lifecycle = self.desk.three_db_lifecycle
        self.store._tx = lambda: self.db
        self.store.get_job = lambda job_id, viewer: dict(
            id=job_id, kind="verify", desk="goldbach", state="completed",
            result={"verdict": "rejected"}, payload=self.payload, finished_at=FINISHED)
        self.store.get_task = lambda task_id: dict(id=task_id, desk="goldbach", module=M)
        self._check_board_refresh(lambda: bridge.sync_rejected_to_desk(
            self.app, self.store, "j", {"verdict": "rejected"}), rejection=True)
        self.assertIsNone(self.lease()["verdict"])

    def test_rejection_after_catalogue_swap_keeps_broad_invalidation(self):
        cache = board.BoardCache()
        live = Desk.from_three_db(self.root, [dict(id="g", statement="g")], b"local")
        desks = {"goldbach": live}
        cache.snapshots[live] = (time.monotonic() + 30, {}, {})
        board.global_graph_snapshot(cache, desks)
        cache.invalidate_rejection(self.desk, desks)
        self.assertIsNone(cache.global_graph)
        self.assertLess(cache.snapshots[live][0], time.monotonic())
        self.assertEqual(cache.gen, {live: 1, self.desk: 1})

    def test_exact_receipt_archive_and_replays(self):
        self.assertTrue(self.verified())
        self.assertFalse(self.verified())
        self.assertEqual(self.verdict_count(), 1)
        self.assertEqual(self.lease()["verdict"], "ACCEPTED")
        self.assertEqual(self.archived(ARCHIVE, ARCHIVE), 1)
        self.assertEqual(self.archived(), 0)
        self.assertEqual(self.lease()["published_sha"], COMMIT)
        other = self.db.execute("""SELECT desk,verdict,published_sha FROM goldbach_leases
            WHERE desk='erdos' OR token_hash='other' ORDER BY desk""").fetchall()
        self.assertEqual(list(map(tuple, other)), [("erdos", None, None), ("goldbach", "ACCEPTED", None)])
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_no_partial_archive_or_overwrite(self):
        self.verified()
        with self.assertRaises(ValueError):
            self.archived(ARCHIVE, dict(module="absent", commit_sha=COMMIT))
        self.assertIsNone(self.lease()["published_sha"])
        for item in (dict(module=M, commit_sha="f"*40), dict(module=M, commit_sha="!"*40)):
            with self.assertRaises(ValueError):
                self.archived(item)
        self.db.execute("UPDATE goldbach_leases SET published_sha='preserve' WHERE desk='goldbach'")
        with self.assertRaises(ValueError):
            self.archived()
        self.assertEqual(self.lease()["published_sha"], "preserve")

    def test_missing_ambiguous_or_stale_evidence_fails_before_writes(self):
        saved = sqlite3.connect(":memory:")
        self.addCleanup(saved.close)
        self.db.backup(saved)
        for change in (
            "UPDATE jobs SET payload_json=json_remove(payload_json,'$.desk_submission_id')",
            "UPDATE jobs SET kind='assembly'",
            "UPDATE tasks SET task_rev=3 WHERE id='g'",
            "UPDATE jobs SET payload_json=json_set(payload_json,'$.task_rev',7)",
            "UPDATE goldbach_leases SET source_sha256='other'",
            "UPDATE submissions SET handle='someone-else'",
            "UPDATE verified_proofs SET entry_sha256='wrong'",
            "UPDATE jobs SET result_json='{}'",
            "UPDATE goldbach_leases SET head='" + HEAD + "',run_id=NULL WHERE token_hash='other'",
            "UPDATE goldbach_leases SET head='gone' WHERE desk='goldbach'",
        ):
            with self.subTest(change=change):
                self.db.execute(change)
                try:
                    with self.assertRaises(ValueError):
                        self.verified()
                    self.assertEqual(self.verdict_count(), 0)
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM goldbach_leases").fetchone()[0], 3)
                finally:
                    saved.backup(self.db)

    def test_replay_conflict_and_partial_write_roll_back(self):
        with patch.object(self.desk, "record_verdict", side_effect=sqlite3.IntegrityError("simulated")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.verified()
        self.assertEqual(self.verdict_count(), 0)
        self.assertIsNone(self.lease()["run_id"])
        self.verified()
        self.db.execute("UPDATE verdicts SET body=?", (b'{}',))
        with self.assertRaises(ValueError):
            self.verified()

    def _set_outcome(self, outcome):
        self.db.execute("UPDATE submissions SET state=?", (outcome,))
        state = {"cancelled": "cancelled", "rejected": "completed", "error": "failed"}[outcome]
        self.db.execute("UPDATE jobs SET result_json=?,state=?,stage=?",
                        (json.dumps(dict(verdict=outcome)), state, outcome))

    def test_rejected_job_is_idempotent(self):
        self._set_outcome("rejected")
        args = self.app, self.store, "j", dict(verdict="rejected")
        self.assertTrue(bridge.sync_rejected_to_desk(*args))
        self.assertFalse(bridge.sync_rejected_to_desk(*args))
        self.assertEqual(self.lease()["verdict"], "REJECTED")
        self.assertEqual(self.verdict_count(), 1)
        with self.assertRaises(ValueError):
            self.verified()

    def test_error_and_cancel_do_not_invent_verdicts(self):
        self._set_outcome("error")
        args = self.app, self.store, "j", dict(verdict="error")
        self.assertTrue(bridge.sync_rejected_to_desk(*args))
        self.assertFalse(bridge.sync_rejected_to_desk(*args))
        self.assertIsNone(self.lease()["verdict"])
        self.assertIsNone(self.lease()["finished_at"])
        self.assertEqual(self.lease()["released_at"], FINISHED)
        self.assertEqual(self.lease()["release_reason"], "abandoned")
        self.assertEqual(self.lease()["private_diagnostic"], "test")
        self.assertEqual(self.verdict_count(), 0)

        self.db.execute(
            "UPDATE goldbach_leases SET released_at=NULL, release_reason=NULL, private_diagnostic=NULL "
            "WHERE desk='goldbach' AND token_hash='old'"
        )
        self._set_outcome("cancelled")
        self.assertTrue(bridge.sync_cancelled_to_desk(self.app, self.store, "j"))
        self.assertFalse(bridge.sync_cancelled_to_desk(self.app, self.store, "j"))
        self.assertIsNone(self.lease()["verdict"])
        self.assertIsNone(self.lease()["finished_at"])
        self.assertEqual(self.lease()["released_at"], FINISHED)
        self.assertEqual(self.lease()["release_reason"], "abandoned")
        self.assertEqual(self.verdict_count(), 0)

    def test_refute_needs_existing_submitted_lease(self):
        self.payload["kind"] = "refute"
        self.db.execute("UPDATE jobs SET payload_json=?", (json.dumps(self.payload),))
        self.db.execute("UPDATE tasks SET status='refuted' WHERE id='g'")
        self.db.execute("UPDATE submissions SET kind='refute'")
        with self.assertRaises(ValueError):
            self.verified()
        self.db.execute("UPDATE goldbach_leases SET kind='refute' WHERE desk='goldbach' AND token_hash='old'")
        self.assertTrue(self.verified())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM goldbach_leases").fetchone()[0], 3)

    def test_concurrent_accepted_job_gets_its_own_receipt_and_no_canonical_archive(self):
        self.db.execute("UPDATE submissions SET state='superseded'")
        self.db.execute("UPDATE jobs SET stage='superseded'")
        self.db.execute("UPDATE tasks SET canonical_submission_id='winner' WHERE id='g'")
        self.db.execute("UPDATE verified_proofs SET submission_id='winner'")
        self.db.execute("INSERT INTO reward_pools(desk,id,target,version) VALUES('goldbach',1,'g','sha-g')")
        self.db.execute("""UPDATE goldbach_leases SET reward_pool_id=1,receipt_id=head,github_uid=42,points=12
            WHERE desk='goldbach' AND token_hash='old'""")
        self.assertTrue(self.verified())
        self.assertFalse(self.verified())
        pool = self.db.execute("SELECT opener, points, closes_at-opened_at FROM reward_pools").fetchone()
        self.assertEqual(tuple(pool), (HEAD, 12, 3600))
        with self.assertRaises(ValueError):
            self.archived()
        self.assertIsNone(self.lease()["published_sha"])

    def test_non_pool_superseded_lease_accept_reject_cancel_and_error(self):
        # Production GOLDBACH_SHARED_REWARDS=0: desk.settle() releases competing in-flight
        # leases with release_reason='superseded' before their CI v4 jobs finish.
        released_at = FINISHED - 120
        self.db.execute(
            "UPDATE goldbach_leases SET released_at=?, release_reason='superseded' WHERE desk='goldbach' AND token_hash='old'",
            (released_at,),
        )
        # 1) Concurrent accepted proof after winner already settled the gap
        self.db.execute("UPDATE submissions SET state='superseded'")
        self.db.execute("UPDATE jobs SET stage='superseded'")
        self.db.execute("UPDATE tasks SET canonical_submission_id='winner' WHERE id='g'")
        self.db.execute("UPDATE verified_proofs SET submission_id='winner'")
        self.assertTrue(self.verified())
        self.assertFalse(self.verified())
        lease = self.lease()
        self.assertEqual(lease["verdict"], "ACCEPTED")
        self.assertEqual(lease["finished_at"], FINISHED)
        self.assertEqual(lease["released_at"], released_at)
        self.assertEqual(lease["release_reason"], "superseded")
        self.assertEqual(self.verdict_count(), 1)
        with self.assertRaises(ValueError):
            self.archived()

        # 2) Rejected callback on a lease already marked superseded
        self.db.execute("DELETE FROM verdicts")
        self.db.execute(
            "UPDATE goldbach_leases SET run_id=NULL, verdict=NULL, finished_at=NULL, private_diagnostic=NULL "
            "WHERE desk='goldbach' AND token_hash='old'"
        )
        self._set_outcome("rejected")
        args = self.app, self.store, "j", dict(verdict="rejected")
        self.assertTrue(bridge.sync_rejected_to_desk(*args))
        self.assertFalse(bridge.sync_rejected_to_desk(*args))
        lease = self.lease()
        self.assertEqual(lease["verdict"], "REJECTED")
        self.assertEqual(lease["finished_at"], FINISHED)
        self.assertEqual(lease["released_at"], released_at)
        self.assertEqual(lease["release_reason"], "superseded")
        self.assertEqual(lease["private_diagnostic"], "test")

        # 3) Error & cancelled callbacks on a lease already marked superseded preserve release metadata
        self.db.execute("DELETE FROM verdicts")
        self.db.execute(
            "UPDATE goldbach_leases SET run_id=NULL, verdict=NULL, finished_at=NULL, private_diagnostic=NULL "
            "WHERE desk='goldbach' AND token_hash='old'"
        )
        self._set_outcome("error")
        self.assertTrue(bridge.sync_rejected_to_desk(self.app, self.store, "j", dict(verdict="error")))
        self.assertFalse(bridge.sync_rejected_to_desk(self.app, self.store, "j", dict(verdict="error")))
        lease = self.lease()
        self.assertEqual((lease["released_at"], lease["release_reason"], lease["private_diagnostic"]),
                         (released_at, "superseded", "test"))
        self.db.execute("UPDATE submissions SET state='superseded', diagnostic='cancelled after settle'")
        self.db.execute("UPDATE jobs SET state='cancelled', stage='superseded', result_json='{}'")
        self.assertTrue(bridge.sync_cancelled_to_desk(self.app, self.store, "j"))
        self.assertFalse(bridge.sync_cancelled_to_desk(self.app, self.store, "j"))
        lease = self.lease()
        self.assertEqual((lease["released_at"], lease["release_reason"], lease["private_diagnostic"]),
                         (released_at, "superseded", "cancelled after settle"))
        self.assertEqual(self.verdict_count(), 0)

    def test_corrupted_release_reason_still_rejected(self):
        self.db.execute(
            "UPDATE goldbach_leases SET released_at=?, release_reason='bogus' WHERE desk='goldbach' AND token_hash='old'",
            (FINISHED - 10,),
        )
        with self.assertRaises(ValueError):
            self.verified()
        self.assertEqual(self.verdict_count(), 0)

    def test_recover_bound_jobs_drains_superseded_outbox_head(self):
        released_at = FINISHED - 60
        self.db.execute(
            "UPDATE goldbach_leases SET released_at=?, release_reason='superseded' WHERE desk='goldbach' AND token_hash='old'",
            (released_at,),
        )
        self.db.execute("UPDATE submissions SET state='superseded'")
        self.db.execute("UPDATE jobs SET stage='superseded'")
        self.db.execute("UPDATE tasks SET canonical_submission_id='winner' WHERE id='g'")
        self.db.execute("UPDATE verified_proofs SET submission_id='winner'")
        job = self.db.execute("SELECT * FROM jobs WHERE id='j'").fetchone()
        bridge.queue_bound_job(self.db, job, "accepted", FINISHED)
        self.store.three_db_lifecycle = self.desk.three_db_lifecycle
        self.store._tx = lambda: self.db
        bridge.recover_bound_jobs(self.app, self.store)
        pending = self.db.execute("SELECT COUNT(*) FROM core_outbox WHERE processed_at IS NULL").fetchone()[0]
        self.assertEqual(pending, 0)
        self.assertEqual(self.lease()["verdict"], "ACCEPTED")
        self.assertEqual(self.lease()["released_at"], released_at)

    def test_helper_file_needs_confirmed_parent_commit(self):
        helper = dict(path="lean/Conjectures/Test/Extra.lean", sha256="d"*64, bytes=2)
        files = FILES + [helper]
        self.payload["files"] = files
        self.db.execute("UPDATE jobs SET payload_json=?", (json.dumps(self.payload),))
        self.db.execute("UPDATE submissions SET files_json=?,file_count=2", (json.dumps(files),))
        self.db.execute("UPDATE goldbach_leases SET source_sha256=? WHERE token_hash='old'",
                        (submission_files_digest(files),))
        self.db.execute("UPDATE verified_proofs SET archived_commit_sha=NULL")
        self.db.execute("""INSERT INTO verified_proofs(module,desk,task_id,submission_id,
            entry_file,entry_sha256,files_json,verified_at,archived_commit_sha,archived_at)
            VALUES(?,'goldbach','g','s',?,?,?,2,?,3)""", (M+".Extra", helper["path"],
                helper["sha256"], json.dumps([helper]), COMMIT))
        self.verified()
        entry = dict(module=M+".Extra", commit_sha=COMMIT)
        with self.assertRaises(ValueError):
            self.archived(entry)
        self.assertIsNone(self.lease()["published_sha"])
        self.db.execute("UPDATE verified_proofs SET archived_commit_sha=?", (COMMIT,))
        self.assertEqual(self.archived(entry, ARCHIVE), 1)

    def test_archive_must_match_a_single_verified_job_and_submitted_lease(self):
        self.verified()
        self.db.execute("""INSERT INTO jobs(id,kind,desk,target_id,owner_actor_id,payload_json,state,
            stage,result_json,created_at,finished_at)
            SELECT 'duplicate',kind,desk,target_id,owner_actor_id,payload_json,state,
            stage,result_json,created_at,finished_at FROM jobs WHERE id='j'""")
        with self.assertRaises(ValueError):
            self.archived()
        self.db.execute("DELETE FROM jobs WHERE id='duplicate'")
        self.db.execute("UPDATE verified_proofs SET submission_id='does-not-exist'")
        with self.assertRaises(ValueError):
            self.archived()
        self.assertIsNone(self.lease()["published_sha"])

    def test_legacy_entry_points_refuse_before_lock_or_view_changes(self):
        old = deepcopy((self.desk.gaps, self.desk.statement_hashes, self.app.GAP_DESKS,
                        self.app.TASK_ROUTE, self.app.GAPS))
        with self.assertRaises(ValueError):
            bridge.remove_task_from_desk(self.app, "goldbach", "g")
        with self.assertRaises(ValueError):
            bridge.sync_dynamic_tasks_to_desks(self.app, self.store)
        self.assertEqual(old, (self.desk.gaps, self.desk.statement_hashes, self.app.GAP_DESKS,
                               self.app.TASK_ROUTE, self.app.GAPS))
        with self.assertRaises(ValueError):
            bridge.seed_tasks_from_desks(self.store, self.app.DESKS)
        with self.assertRaises(ValueError):
            bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", self.desk, "g")
        with self.assertRaises(ValueError):
            bridge.enqueue_ready_legacy_assemblies(self.app, self.store)
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(ValueError, "控制面事务"):
            self.verified()
        self.db.rollback()
        other = sqlite3.connect(":memory:")
        self.addCleanup(other.close)
        self.store._conn = other
        with self.assertRaisesRegex(ValueError, "同批次"):
            self.archived()
        self.assertEqual(self.verdict_count(), 0)

    def test_reconcile_unsettled_bound_proofs_settles_and_backfills_idempotently(self):
        import time

        # Simulate a competing open lease claimed while the task was open before the
        # dual-write gap left tasks='proved' without a Desk verdict/lease settlement.
        future_exp = int(time.time()) + 3600
        self.db.execute("UPDATE tasks SET status='open' WHERE id='g'")
        self.db.execute(
            """INSERT INTO goldbach_leases(
                desk,lease_seq,task_rev,token_hash,gap,statement_sha256,handle,ip_key,
                claimed_at,expires_at,absolute_expires_at,kind,target_module,points)
            VALUES('goldbach',99,1,'rival','g',?,'bob','1.2.3.4',100,?,?, 'prove', ?, 500)""",
            (self.lease()["statement_sha256"], future_exp, future_exp, M),
        )
        self.db.execute("UPDATE tasks SET status='proved' WHERE id='g'")
        self.store.three_db_lifecycle = self.desk.three_db_lifecycle
        self.assertEqual(self.verdict_count(), 0)
        self.assertIsNone(self.lease()["verdict"])
        self.assertIsNone(self.lease()["published_sha"])

        res = bridge.reconcile_unsettled_bound_proofs(self.app, self.store)
        self.assertEqual(res, {"settled": 1, "archived": 1})
        self.assertEqual(self.verdict_count(), 1)
        winner = self.lease()
        self.assertEqual(winner["verdict"], "ACCEPTED")
        self.assertEqual(winner["finished_at"], FINISHED)
        self.assertEqual(winner["published_sha"], COMMIT)

        rival = self.db.execute(
            "SELECT released_at, release_reason FROM goldbach_leases WHERE desk='goldbach' AND token_hash='rival'"
        ).fetchone()
        self.assertIsNotNone(rival["released_at"])
        self.assertEqual(rival["release_reason"], "superseded")

        # Second call is a strict no-op.
        self.assertEqual(bridge.reconcile_unsettled_bound_proofs(self.app, self.store), {"settled": 0, "archived": 0})
        self.assertEqual(self.verdict_count(), 1)

    def test_reconcile_unsettled_bound_proofs_skips_when_accepted_verdict_exists(self):
        # Simulate rival-won verdict already present in verdicts table.
        self.db.execute(
            "INSERT INTO verdicts(desk,run_id,attempt,body) VALUES('goldbach',123456789,1,?)",
            (json.dumps({"lemma_id": "g", "verdict": "ACCEPTED", "kind": "prove"}).encode("utf-8"),),
        )
        self.store.three_db_lifecycle = self.desk.three_db_lifecycle
        res = bridge.reconcile_unsettled_bound_proofs(self.app, self.store)
        self.assertEqual(res, {"settled": 0, "archived": 0})
        self.assertIsNone(self.lease()["verdict"])
        self.assertEqual(self.verdict_count(), 1)

    def test_task_points_freezes_when_not_open(self):
        from deploy.web.control_plane.store import PlatformStore

        open_row = {"points_base": 1, "opened_at": 1000, "updated_at": 1000, "status": "open"}
        proved_row = {"points_base": 1, "opened_at": 1000, "updated_at": 2800, "status": "proved"}
        closed_row = {"points_base": 5, "opened_at": 1000, "updated_at": 1900, "status": "closed"}
        self.assertEqual(PlatformStore._task_points(None, open_row, now=4600), 1 + (4600 - 1000) // 180)
        self.assertEqual(PlatformStore._task_points(None, proved_row, now=100_000), 1 + (2800 - 1000) // 180)
        self.assertEqual(PlatformStore._task_points(None, closed_row, now=100_000), 5 + (1900 - 1000) // 180)

    def test_board_counts_open_excludes_retired_cuts(self):
        from deploy.web import board as board_mod
        from deploy.web.board import BoardCache

        cut_gap = {
            "id": "L-test-cut-retired",
            "statement": "True",
            "claims_closed": True,
            "claims_closed_reason": "cut_inactive",
        }
        open_gap = {
            "id": "L-test-open",
            "statement": "True",
        }
        db_path = self.root / "mini_board.sqlite3"
        c = sqlite3.connect(db_path)
        c.execute(
            "CREATE VIEW public_reward_pools AS "
            "SELECT NULL AS target, NULL AS version, NULL AS points, NULL AS opener_handle, "
            "NULL AS opened_at, NULL AS closes_at, NULL AS finalized_at WHERE 0"
        )
        c.commit()
        c.close()

        class _FakeDesk:
            slug = "test-desk"
            gaps = {cut_gap["id"]: cut_gap, open_gap["id"]: open_gap}
            refutation_targets = {}
            statement_hashes = {}

            def __init__(self, path):
                self.db_path = path

            def research_gaps(self, conn):
                return [cut_gap, open_gap]

            def resolution_group(self, ids):
                return set(ids)

            def points(self, key, now, conn):
                return 1

            def public_status(self):
                return {
                    "active": 0, "sessions": 0, "activities": [], "assignments": {},
                    "rankings": {"all_time": [], "hour": []},
                    "agent_rankings": {"providers": [], "models": [], "harnesses": []},
                }

        desk = _FakeDesk(db_path)
        app = SimpleNamespace(
            DESK=None,
            DESKS={"test-desk": desk},
            BOARD_CACHE=BoardCache(),
            RELEASE_SHA="a" * 40,
            TASK_ROUTE={},
            ZHIHU=SimpleNamespace(public_profiles=lambda handles: {}),
        )
        status = board_mod.research_status(app, desk)
        self.assertEqual(status["counts"]["published"], 2)
        self.assertEqual(status["counts"]["open"], 1)

    def test_ensure_legacy_cut_task_seeded_missing_returns_false_and_open_cut_seeds(self):
        from deploy.web.control_plane.policy import sha256_text
        from deploy.web.desk.three_db_lifecycle import Lifecycle

        self.store.three_db_lifecycle = self.desk.three_db_lifecycle
        self.store.proofs_dir = self.root / "proofs"
        self.store.proofs_dir.mkdir(exist_ok=True)
        self.store.task_exists = lambda tid: bool(
            self.db.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone()
        )
        self.store._tx = lambda: self.db

        # 1) Missing L-*-cut-* task ID must return False (not raise LifecycleError -> 500)
        missing_id = "L-goldbach-cut-" + "a" * 24
        self.assertFalse(bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", self.desk, missing_id))
        self.assertIsNone(self.desk.three_db_lifecycle.find_ticket("goldbach", missing_id))

        # 2) Open legacy cut task in three-DB mode must include closing_event and seed cleanly
        cut_id = "L-goldbach-cut-" + "b" * 24
        stmt = "theorem cut_open : True := by trivial"
        stmt_sha = sha256_text(stmt)
        desc = json.dumps({
            "id": cut_id,
            "module": "Conjectures.Cuts.CutB",
            "file": "lean/Conjectures/Cuts/CutB.lean",
            "statement": stmt,
            "role": "lemma",
        })
        now = int(time.time())
        self.db.execute(
            "INSERT INTO desk_reductions(desk,run,parent,module,state) VALUES('goldbach',7,'g','Conjectures.Cuts.Red7','live')",
        )
        self.db.execute(
            "INSERT INTO cut_premises(desk,run,position,child) VALUES('goldbach',7,0,?)",
            (cut_id,),
        )
        self.db.execute(
            "INSERT INTO cut_tasks(desk,id,descriptor) VALUES('goldbach',?,?)",
            (cut_id, desc),
        )
        self.db.execute(
            """INSERT INTO lifecycle_cut_tasks(desk,id,statement_sha256,status,task_rev,closing_event)
               VALUES('goldbach',?,?,'open',1,NULL)""",
            (cut_id, stmt_sha),
        )
        self.db.commit()

        ticket = self.desk.three_db_lifecycle.ticket("goldbach", cut_id)
        self.assertIsNone(ticket["closing_event"])
        self.assertEqual(ticket["source"], "cut")

        # When closing_event is set, seeding must return False without crashing
        self.db.execute(
            "UPDATE lifecycle_cut_tasks SET closing_event='ev-close-1' WHERE desk='goldbach' AND id=?",
            (cut_id,),
        )
        self.db.commit()
        self.assertFalse(bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", self.desk, cut_id))
        self.assertFalse(self.store.task_exists(cut_id))

        # Clear closing_event -> open cut task seeds cleanly into PlatformStore.tasks
        self.db.execute(
            "UPDATE lifecycle_cut_tasks SET closing_event=NULL WHERE desk='goldbach' AND id=?",
            (cut_id,),
        )
        self.db.commit()
        self.assertTrue(bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", self.desk, cut_id))
        self.assertTrue(self.store.task_exists(cut_id))

        # 3) Concurrent disappearance between find_ticket and _tx recheck returns False cleanly
        cut_id2 = "L-goldbach-cut-" + "c" * 24
        desc2 = json.dumps({
            "id": cut_id2,
            "module": "Conjectures.Cuts.CutC",
            "file": "lean/Conjectures/Cuts/CutC.lean",
            "statement": stmt,
            "role": "lemma",
        })
        self.db.execute(
            "INSERT INTO cut_premises(desk,run,position,child) VALUES('goldbach',7,1,?)",
            (cut_id2,),
        )
        self.db.execute("INSERT INTO cut_tasks(desk,id,descriptor) VALUES('goldbach',?,?)", (cut_id2, desc2))
        self.db.execute(
            """INSERT INTO lifecycle_cut_tasks(desk,id,statement_sha256,status,task_rev,closing_event)
               VALUES('goldbach',?,?,'open',1,NULL)""",
            (cut_id2, stmt_sha),
        )
        self.db.commit()
        real_find = Lifecycle._find_task
        calls = {"n": 0}
        def _disappear_on_second(db, desk, gap):
            calls["n"] += 1
            if calls["n"] == 2:
                return None
            return real_find(db, desk, gap)
        with patch.object(Lifecycle, "_find_task", staticmethod(_disappear_on_second)):
            self.assertFalse(bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", self.desk, cut_id2))
        self.assertFalse(self.store.task_exists(cut_id2))


if __name__ == "__main__":
    unittest.main()
