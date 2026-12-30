"""Batch 4 P1 regression tests:
- activity.sqlite3 in-process write mutex, bounded BEGIN IMMEDIATE lock retry & post-commit heartbeat reads
- create_submission fast-path skipping redundant compresslevel=9 gzip size pass when uncompressed tar is below cap
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from deploy.web.control_plane import ci_v4, policy
from deploy.web.control_plane.store import PlatformStore, StoreError
from deploy.web.desk import three_db_lifecycle as lifecycle_mod
from deploy.web.desk.three_db_lifecycle import Lifecycle
from tests.support.sqlite import bootstrap, raw_copy


class Batch4P1ActivityAndUploadTests(unittest.TestCase):
    def test_concurrent_display_renewals_serialize_cleanly_and_read_post_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder) / "work"
            work.mkdir()
            raw_copy(work)
            (work / "workspace.json").write_text(json.dumps(bootstrap(work)), encoding="utf-8")

            svc = Lifecycle(work)
            # Register 10 distinct users on the same desk/gap then concurrently renew all 10.
            lease_ids = []
            for uid in range(100, 110):
                status, body = svc.display("register", uid=uid, handle=f"user{uid}", desk="goldbach", gap="g", now=3650)
                self.assertEqual(status, 200, body)
                lease_ids.append((uid, body["lease_id"]))

            reader_calls = 0
            orig_reader = svc.activity_reader

            def counting_reader():
                nonlocal reader_calls
                reader_calls += 1
                return orig_reader()

            with patch.object(svc, "activity_reader", side_effect=counting_reader):
                with ThreadPoolExecutor(max_workers=10) as pool:
                    futs = [
                        pool.submit(
                            svc.display, "renew", uid=uid, handle=f"user{uid}",
                            desk="goldbach", lease_id=lid, now=3660,
                        )
                        for uid, lid in lease_ids
                    ]
                    results = [f.result(timeout=10.0) for f in futs]

            for status, body in results:
                self.assertEqual(status, 200, body)
                self.assertGreaterEqual(body["reported_users"], 10)
            # Each renew uses activity_reader once for lookup AND once post-commit for aggregates.
            self.assertGreaterEqual(reader_calls, 20)

    def test_activity_write_retries_transient_begin_immediate_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder) / "work"
            work.mkdir()
            raw_copy(work)
            (work / "workspace.json").write_text(json.dumps(bootstrap(work)), encoding="utf-8")
            svc = Lifecycle(work)

            orig_connect = lifecycle_mod._connect
            attempts = {"count": 0}

            class _FlakyConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, *args, **kwargs):
                    if sql == "BEGIN IMMEDIATE" and attempts["count"] == 0:
                        attempts["count"] += 1
                        raise sqlite3.OperationalError("database is locked")
                    return self._inner.execute(sql, *args, **kwargs)

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def close(self):
                    return self._inner.close()

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            def flaky_connect(path, write=False, *, spare_for=None):
                conn = orig_connect(path, write=write, spare_for=spare_for)
                if write and path == svc.activity_path:
                    return _FlakyConn(conn)
                return conn

            with patch.object(lifecycle_mod, "_connect", side_effect=flaky_connect):
                status, body = svc.display("register", uid=555, handle="retryuser", desk="goldbach", gap="g", now=3650)
            self.assertEqual(status, 200, body)
            self.assertEqual(attempts["count"], 1)

    def test_create_submission_skips_gzip_size_pass_for_small_bundle_but_enforces_cap_when_near_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            store = PlatformStore(Path(folder) / "cp")
            try:
                actor = store.ensure_actor("alice")
                actor_ctx = {"actor_id": actor["id"], "handle": actor["handle"], "scopes": ["submit", "publish"]}
                store.upsert_desk(
                    slug="goldbach", title_zh="G", title_en="G", visibility="public", actor_handle="admin"
                )
                store.create_tasks(
                    desk="goldbach",
                    items=[
                        {
                            "id": "L-goldbach-p1-fast",
                            "module": "Conjectures.Goldbach.P1Fast",
                            "statement": "True",
                            "plain_statement": {"zh": "快速测试", "en": "Fast test"},
                        }
                    ],
                    actor=actor_ctx,
                    skip_lean_check=True,
                )
                lean_src = b"import Mathlib\ntheorem Conjectures.Goldbach.P1Fast : True := by trivial\n"

                # Small submission: uncompressed tar << max_bundle_archive_bytes -> skip submission_tar_gz_size!
                with patch.object(ci_v4, "submission_tar_gz_size", side_effect=AssertionError("redundant gzip pass")):
                    sub = store.create_submission(
                        task_id="L-goldbach-p1-fast",
                        kind="prove",
                        files={"lean/Conjectures/Goldbach/P1Fast.lean": lean_src},
                        actor=actor_ctx,
                    )
                self.assertTrue(sub["submission_id"])

                # Near/over archive limit: must still invoke submission_tar_gz_size and reject when too large.
                limits = policy.bundle_limits_for_scopes(actor_ctx["scopes"])
                store.create_tasks(
                    desk="goldbach",
                    items=[
                        {
                            "id": "L-goldbach-p1-large",
                            "module": "Conjectures.Goldbach.P1Large",
                            "statement": "1 + 1 = 2",
                            "plain_statement": {"zh": "大包测试", "en": "Large bundle test"},
                        }
                    ],
                    actor=actor_ctx,
                    skip_lean_check=True,
                )
                large_src = b"import Mathlib\ntheorem Conjectures.Goldbach.P1Large : 1 + 1 = 2 := rfl\n"
                with (
                    patch.object(ci_v4, "submission_tar_size", return_value=limits.max_bundle_archive_bytes),
                    patch.object(
                        ci_v4,
                        "submission_tar_gz_size",
                        side_effect=ci_v4.SubmissionArchiveTooLarge("too big"),
                    ) as gz_check,
                ):
                    with self.assertRaises(StoreError) as cm:
                        store.create_submission(
                            task_id="L-goldbach-p1-large",
                            kind="prove",
                            files={"lean/Conjectures/Goldbach/P1Large.lean": large_src},
                            actor=actor_ctx,
                        )
                self.assertEqual(cm.exception.code, "compressed_payload_too_large")
                self.assertEqual(cm.exception.status, 413)
                gz_check.assert_called_once()
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
