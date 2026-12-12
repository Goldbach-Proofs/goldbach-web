"""Regression tests for auto-assembly vs CI v4 Merge Train race handling."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

from web.control_plane.ci_v4 import (
    ASSEMBLY_UNMERGED_MAX_RETRIES,
    CiV4Client,
    CiV4Dispatcher,
    CiV4HttpError,
)
from web.control_plane.store import PlatformStore


class _StubCiV4Client(CiV4Client):
    def __init__(self, responses: list[Exception | tuple[int, dict]]) -> None:
        super().__init__(base_url="http://ci-v4.test", token="test-token")
        self._responses = list(responses)
        self.submitted: list[dict] = []

    def submit_job(self, meta: dict, bundle_bytes: bytes | None) -> tuple[int, dict]:
        self.submitted.append(meta)
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _seed_open_task(store: PlatformStore, task_id: str, module: str) -> None:
    now = int(time.time())
    with store._tx():
        store._conn.execute(
            """
            INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at)
            VALUES('goldbach', 'Goldbach', 'Goldbach', ?)
            """,
            (now,),
        )
        store._conn.execute(
            """
            INSERT OR REPLACE INTO tasks(
                id, desk, route_id, module, file, statement, statement_sha256,
                origin, depth, status, points_base, opened_at, imports_json,
                metadata_json, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,'cut',1,'open',100,?,'[]','{}',?,?)
            """,
            (
                task_id,
                "goldbach",
                "main",
                module,
                f"lean/{module.replace('.', '/')}.lean",
                "True",
                "a" * 64,
                now,
                now,
                now,
            ),
        )


def _enqueue_sample_legacy_assembly(store: PlatformStore, parent_id: str) -> str | None:
    return store.enqueue_legacy_assembly_job(
        desk="goldbach",
        parent_id=parent_id,
        legacy_run=1795926558765298,
        plan_hash="aec06a5c1d53aa39002689a76155d653",
        module="Conjectures.Cuts.Assemblyaec06a5c1d53aa39002689a7",
        entry_file="lean/Conjectures/Cuts/Assemblyaec06a5c1d53aa39002689a7.lean",
        statement="True",
        statement_sha256="a" * 64,
        cut_module="Conjectures.Cuts.Cut566529e7a39697e4e1231e92",
        premises=[{"id": "child-1", "module": "Conjectures.Cuts.Taska9051c7eb801df007d777fa8", "sha256": "b" * 64}],
        imports=[
            "Conjectures.Cuts.Cut566529e7a39697e4e1231e92",
            "Conjectures.Cuts.Taska9051c7eb801df007d777fa8",
        ],
        source="import Mathlib\ntheorem Conjectures.Cuts.Assemblyaec06a5c1d53aa39002689a7 : True := trivial\n",
    )


class AutoAssemblyMergeRaceTests(unittest.TestCase):
    def test_enqueue_legacy_assembly_requeues_after_unmerged_422_but_blocks_real_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PlatformStore(Path(tmp))
            try:
                _seed_open_task(store, "L-goldbach-cut-parent", "Conjectures.Cuts.TaskParent")
                jid1 = _enqueue_sample_legacy_assembly(store, "L-goldbach-cut-parent")
                self.assertIsNotNone(jid1)
                # While queued, duplicate enqueue is blocked
                self.assertIsNone(_enqueue_sample_legacy_assembly(store, "L-goldbach-cut-parent"))

                # Simulate historical CI v4 422 due to premise not yet merged in main
                store.reject_ci_v4_dispatch(
                    jid1,
                    "bundle failed static guard (1 violation(s)): external module 'Conjectures.Cuts.Taska9051c7eb801df007d777fa8' is not merged in main branch",
                )
                # Must allow re-enqueueing once premises are merged!
                jid2 = _enqueue_sample_legacy_assembly(store, "L-goldbach-cut-parent")
                self.assertIsNotNone(jid2)
                self.assertNotEqual(jid1, jid2)

                # Simulate a genuine Lean compile failure -> MUST block further re-enqueueing
                store.reject_ci_v4_dispatch(jid2, "[compile_error] type mismatch in theorem body")
                self.assertIsNone(_enqueue_sample_legacy_assembly(store, "L-goldbach-cut-parent"))
            finally:
                store.close()

    def test_unarchived_verified_modules_tracks_pending_merge_train(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PlatformStore(Path(tmp))
            try:
                now = int(time.time())
                with store._tx():
                    store._conn.execute(
                        """
                        INSERT INTO verified_proofs(
                            module, desk, task_id, submission_id, entry_file, entry_sha256,
                            decl_name, files_json, manifest_json, verified_at, ci_backend,
                            archived_commit_sha
                        ) VALUES
                            ('Conjectures.Cuts.PendingMod', 'goldbach', 't1', 's1', 'lean/A.lean', 'aa', 'A', '[]', '{}', ?, 'v4', NULL),
                            ('Conjectures.Cuts.ArchivedMod', 'goldbach', 't2', 's2', 'lean/B.lean', 'bb', 'B', '[]', '{}', ?, 'v4', ?),
                            ('Conjectures.Cuts.StaleUnarchivedMod', 'goldbach', 't3', 's3', 'lean/C.lean', 'cc', 'C', '[]', '{}', ?, 'v4', NULL)
                        """,
                        (now, now, "c" * 40, now - 7200),
                    )
                pending = store.unarchived_verified_modules(
                    [
                        "Conjectures.Cuts.PendingMod",
                        "Conjectures.Cuts.ArchivedMod",
                        "Conjectures.Cuts.StaleUnarchivedMod",
                        "Conjectures.Cuts.LegacyBaselineMod",
                    ]
                )
                self.assertEqual(pending, {"Conjectures.Cuts.PendingMod"})
            finally:
                store.close()

    def test_dispatcher_retries_assembly_422_unmerged_dep_and_sets_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PlatformStore(Path(tmp))
            try:
                _seed_open_task(store, "L-goldbach-cut-parent", "Conjectures.Cuts.TaskParent")
                jid = _enqueue_sample_legacy_assembly(store, "L-goldbach-cut-parent")
                self.assertIsNotNone(jid)
                assert jid is not None

                err_422 = CiV4HttpError(
                    422,
                    {
                        "code": "static_guard_failed",
                        "message": "bundle failed static guard (1 violation(s))",
                        "details": [
                            {
                                "file": "lean/Conjectures/Cuts/Assembly.lean",
                                "message": "external module 'Conjectures.Cuts.Taska9051c7eb801df007d777fa8' is not merged in main branch",
                            }
                        ],
                    },
                )
                client = _StubCiV4Client([err_422, (202, {"job_id": jid})])
                dispatcher = CiV4Dispatcher(store, client=client, public_origin="https://www.goldbach.tech")

                # First attempt hits 422 unmerged dep -> must stay queued for retry, NOT rejected!
                items = store.list_pending_ci_v4_jobs(limit=10)
                self.assertEqual(len(items), 1)
                ok1 = dispatcher._dispatch_one(items[0])
                self.assertFalse(ok1)
                self.assertEqual(client.submitted[0]["priority"], 5)

                row = store._conn.execute(
                    "SELECT state, stage, ci_v4_attempts, ci_v4_last_error, ci_v4_next_retry_at FROM jobs WHERE id = ?",
                    (jid,),
                ).fetchone()
                self.assertEqual(row["state"], "queued")
                self.assertEqual(row["ci_v4_attempts"], 1)
                self.assertGreater(row["ci_v4_next_retry_at"], 0)
                self.assertIn("is not merged in main branch", row["ci_v4_last_error"])

                # Simulate /api/v1/ci-v4/archived nudging waiting assemblies immediately
                self.assertEqual(store.nudge_waiting_ci_v4_assemblies(), 1)
                items2 = store.list_pending_ci_v4_jobs(limit=10)
                self.assertEqual(len(items2), 1)
                self.assertEqual(items2[0]["ci_v4_attempts"], 1)
                ok2 = dispatcher._dispatch_one(items2[0])
                self.assertTrue(ok2)

                row2 = store._conn.execute("SELECT state, stage FROM jobs WHERE id = ?", (jid,)).fetchone()
                self.assertEqual(row2["stage"], "submitted_v4")
            finally:
                store.close()

    def test_dispatcher_permanently_rejects_assembly_after_max_unmerged_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PlatformStore(Path(tmp))
            try:
                _seed_open_task(store, "L-goldbach-cut-parent", "Conjectures.Cuts.TaskParent")
                jid = _enqueue_sample_legacy_assembly(store, "L-goldbach-cut-parent")
                assert jid is not None
                with store._tx():
                    store._conn.execute(
                        "UPDATE jobs SET ci_v4_attempts = ?, ci_v4_next_retry_at = 0 WHERE id = ?",
                        (ASSEMBLY_UNMERGED_MAX_RETRIES, jid),
                    )
                err_422 = CiV4HttpError(
                    422,
                    "bundle failed static guard: external module 'Conjectures.Cuts.Missing' is not merged in main branch",
                )
                client = _StubCiV4Client([err_422])
                dispatcher = CiV4Dispatcher(store, client=client, public_origin="https://www.goldbach.tech")
                items = store.list_pending_ci_v4_jobs(limit=10)
                ok = dispatcher._dispatch_one(items[0])
                self.assertFalse(ok)
                row = store._conn.execute("SELECT state, stage, result_json FROM jobs WHERE id = ?", (jid,)).fetchone()
                self.assertEqual(row["state"], "completed")
                self.assertEqual(row["stage"], "rejected")
                self.assertIn("is not merged in main branch", json.loads(row["result_json"])["diagnostic"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
