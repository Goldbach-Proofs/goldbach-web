"""Tests for dual-track CI v3/v4 dispatch, v3 drain isolation, main-only imports, and HMAC webhooks."""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy"
if str(DEPLOY_DIR) not in sys.path:
    sys.path.insert(0, str(DEPLOY_DIR))

from web.control_plane import ci_v4, policy  # noqa: E402
from web.control_plane.router import ControlPlane  # noqa: E402
from web.control_plane.store import PlatformStore, StoreError  # noqa: E402


class _FakeCiV4Client(ci_v4.CiV4Client):
    def __init__(self, token: str = "test-ci-v4-secret-token-123456"):
        super().__init__(base_url="http://127.0.0.1:8780", token=token)
        self.submitted: list[tuple[dict, bytes | None]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.next_error: Exception | None = None

    def submit_job(self, meta: dict, bundle_tar_gz: bytes | None = None):
        if self.next_error is not None:
            err = self.next_error
            self.next_error = None
            raise err
        self.submitted.append((meta, bundle_tar_gz))
        return 202, {"job_id": meta["job_id"], "status": "queued"}

    def cancel_job(self, job_id: str, reason: str = "cancelled"):
        self.cancelled.append((job_id, reason))
        return 200, {"job_id": job_id, "cancelled": True}


class _FakeHandler:
    def __init__(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None):
        self.command = method
        self.path = path
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self.rfile = io.BytesIO(body)
        self.status = 0
        self.resp_body = b""
        self.resp_type = ""

    def reply(self, status: int, body: bytes, content_type: str = "application/json", *_args):
        self.status = status
        self.resp_body = body
        self.resp_type = content_type

    def json(self) -> dict:
        return json.loads(self.resp_body.decode("utf-8"))


class TestCiV4DualDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "state"
        self.token = "test-ci-v4-secret-token-123456"
        self.baseline = {"Conjectures.Goldbach.InMain": "a" * 64}
        self.store = PlatformStore(self.state_dir, baseline_verified_imports=self.baseline)
        self.fake_client = _FakeCiV4Client(token=self.token)
        self.cp = ControlPlane(
            self.store,
            public_origin="https://staging.goldbach.tech",
            ci_v4_client=self.fake_client,
            start_ci_v4_dispatcher=False,
        )
        self.admin = self.store.issue_token(
            handle="admin", scopes=["admin", "publish", "submit", "worker"], issued_by="bootstrap"
        )
        self.submitter_tok = self.store.issue_token(handle="alice", scopes=["submit", "publish"], issued_by="admin")
        self.worker_tok = self.store.issue_token(handle="v3-worker", scopes=["worker"], issued_by="admin")
        self.alice = self.store.authenticate_token(self.submitter_tok["token"])
        self.worker = self.store.authenticate_token(self.worker_tok["token"])

        # Publish two open tasks directly (skip Lean check)
        self.store.create_tasks(
            desk="goldbach",
            items=[
                {
                    "id": "L-goldbach-dual-a",
                    "module": "Conjectures.Goldbach.DualA",
                    "statement": "1 + 1 = 2",
                    "plain_statement": {"zh": "A", "en": "A"},
                },
                {
                    "id": "L-goldbach-dual-b",
                    "module": "Conjectures.Goldbach.DualB",
                    "statement": "2 + 2 = 4",
                    "plain_statement": {"zh": "B", "en": "B"},
                },
            ],
            actor=self.store.authenticate_token(self.admin["token"]),
            skip_lean_check=True,
        )

    def tearDown(self) -> None:
        self.cp.close()
        self._tmp.cleanup()

    def _post_v4_webhook(self, path: str, payload: dict, *, secret: str | None = None, ts_offset: int = 0) -> _FakeHandler:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ts, sig = ci_v4.sign_ci_v4_webhook(secret or self.token, raw, timestamp=int(time.time()) + ts_offset)
        h = _FakeHandler(
            "POST",
            path,
            body=raw,
            headers={
                "Content-Type": "application/json",
                "X-Goldbach-CI-Timestamp": ts,
                "X-Goldbach-CI-Signature": sig,
            },
        )
        self.cp.handle_request(h, "POST")
        return h

    def test_switch_default_and_credentials_file_and_rollback(self) -> None:
        self.assertEqual(ci_v4.DEFAULT_CI_DISPATCH_MODE, "v4")
        with patch.dict(os.environ, {}, clear=True):
            # Unconfigured env falls back to v3 safely
            self.assertEqual(ci_v4.effective_ci_dispatch_mode(), "v3")

        creds_dir = Path(self._tmp.name) / "creds"
        creds_dir.mkdir()
        (creds_dir / "ci-v4-token").write_text("file-token-abc\n", encoding="utf-8")
        with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(creds_dir)}, clear=True):
            self.assertEqual(ci_v4.get_ci_v4_token(), "file-token-abc")
            self.assertEqual(ci_v4.effective_ci_dispatch_mode(), "v4")
            with patch.object(ci_v4, "DEFAULT_CI_DISPATCH_MODE", "v3"):
                self.assertEqual(ci_v4.effective_ci_dispatch_mode(), "v3")

    def test_dual_track_isolation_v3_drain_and_v4_webhook_lifecycle(self) -> None:
        # 1. Enqueue Job A under v3
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v3", "GOLDBACH_CI_V4_TOKEN": self.token}):
            sub_a = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
            )
            self.assertEqual(sub_a["ci_backend"], "v3")

        # 2. Flip switch to v4 and enqueue Job B
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            sub_b = self.store.create_submission(
                task_id="L-goldbach-dual-b",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualB.lean": b"import Mathlib\nimport Conjectures.Goldbach.InMain\ntheorem Conjectures.Goldbach.DualB : 2 + 2 = 4 := rfl\n"},
                actor=self.alice,
                model="gemini-4-neon",
                harness="t3-code",
            )
            self.assertEqual(sub_b["ci_backend"], "v4")

            # Legacy v3 worker ONLY leases Job A and NEVER sees Job B!
            leased_1 = self.store.worker_lease_job(actor=self.worker, worker_id="old-v3", capabilities=["standard"])
            self.assertIsNotNone(leased_1)
            assert leased_1 is not None
            self.assertEqual(leased_1["job_id"], sub_a["job_id"])
            leased_2 = self.store.worker_lease_job(actor=self.worker, worker_id="old-v3", capabilities=["standard"])
            self.assertIsNone(leased_2)

            # CI v4 dispatcher pushes ONLY Job B with valid .tar.gz & callback_url
            n = self.cp.ci_v4_dispatcher.dispatch_pending_once()
            self.assertEqual(n, 1)
            self.assertEqual(len(self.fake_client.submitted), 1)
            meta, archive = self.fake_client.submitted[0]
            self.assertEqual(meta["job_id"], sub_b["job_id"])
            self.assertEqual(meta["kind"], "verify_proof")
            self.assertEqual(meta["tier"], "standard")
            self.assertEqual(meta["callback_url"], "https://staging.goldbach.tech/api/v1/ci-v4")
            assert archive is not None
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
                self.assertEqual(tf.getnames(), ["lean/Conjectures/Goldbach/DualB.lean"])

            # Invalid webhook signature -> 401
            bad_h = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-bad", "event_type": "running", "job_id": sub_b["job_id"]},
                secret="wrong-secret",
            )
            self.assertEqual(bad_h.status, 401)

            # Valid webhooks: running -> phase(compiled) -> completed(accepted)
            h_run = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-1", "event_type": "running", "job_id": sub_b["job_id"], "phase": "fetching_bundle", "worker_id": "std-1"},
            )
            self.assertEqual(h_run.status, 200)
            h_cmp = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-2", "event_type": "phase", "job_id": sub_b["job_id"], "phase": "compiled", "worker_id": "std-1"},
            )
            self.assertEqual(h_cmp.status, 200)
            h_done = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {
                    "event_id": "evt-3",
                    "event_type": "completed",
                    "job_id": sub_b["job_id"],
                    "verdict": "accepted",
                    "worker_id": "std-1",
                    "manifest": {"module": "Conjectures.Goldbach.DualB", "axioms": ["propext"]},
                    "metrics": {"total_ms": 1234},
                },
            )
            self.assertEqual(h_done.status, 200)
            self.assertEqual(h_done.json()["verdict"], "accepted")

            # Duplicate event_id is idempotent
            h_dup = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-3", "event_type": "completed", "job_id": sub_b["job_id"], "verdict": "accepted"},
            )
            self.assertEqual(h_dup.status, 200)
            self.assertTrue(h_dup.json().get("duplicate"))

            # Task B is proved, AND v3's Merge Train does NOT see Job B (no duplicate PR race!)
            self.assertEqual(self.store.get_task("L-goldbach-dual-b")["status"], "proved")
            self.assertEqual(self.store.list_unarchived_proofs(), [])

            # Meanwhile in-flight v3 Job A finishes normally and appears in v3's archive queue!
            self.store.worker_complete_job(
                sub_a["job_id"],
                actor=self.worker,
                lease_token=leased_1["lease_token"],
                body={"verdict": "accepted", "manifest": {"module": "Conjectures.Goldbach.DualA"}},
            )
            v3_unarchived = self.store.list_unarchived_proofs()
            self.assertEqual([x["module"] for x in v3_unarchived], ["Conjectures.Goldbach.DualA"])

            # CI v4 archive webhook marks DualB archived
            sha40 = "b" * 40
            h_arch = self._post_v4_webhook(
                "/api/v1/ci-v4/archived",
                {
                    "event_id": "evt-arch-1",
                    "job_id": sub_b["job_id"],
                    "task_id": "L-goldbach-dual-b",
                    "module": "Conjectures.Goldbach.DualB",
                    "archive_status": "archived",
                    "commit_sha": sha40,
                    "pr_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/9999",
                },
            )
            self.assertEqual(h_arch.status, 200)
            self.assertEqual(h_arch.json()["archived"], 1)

    def test_v4_disables_user_cuts_and_enforces_main_only_imports(self) -> None:
        # Complete DualA on v3 so it exists in local verified_proofs but NOT in baseline (main)
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v3"}):
            sub_a = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
            )
            leased = self.store.worker_lease_job(actor=self.worker, worker_id="old-v3", capabilities=["standard"])
            assert leased is not None
            self.store.worker_complete_job(
                sub_a["job_id"],
                actor=self.worker,
                lease_token=leased["lease_token"],
                body={"verdict": "accepted", "manifest": {}},
            )

        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            # 1. Ordinary user cut submissions are disabled on CI v4
            with self.assertRaises(StoreError) as cm_cut:
                self.store.create_submission(
                    task_id="L-goldbach-dual-b",
                    kind="cut",
                    files={"Proof.lean": b"import Mathlib\ntheorem t : True := trivial\n"},
                    actor=self.alice,
                )
            self.assertEqual(cm_cut.exception.code, "cut_disabled")
            self.assertEqual(cm_cut.exception.status, 403)

            # 2. Importing DualA (not in main baseline) is rejected on CI v4
            with self.assertRaises(StoreError) as cm_imp:
                self.store.create_submission(
                    task_id="L-goldbach-dual-b",
                    kind="prove",
                    files={
                        "lean/Conjectures/Goldbach/DualB.lean": (
                            b"import Mathlib\nimport Conjectures.Goldbach.DualA\n"
                            b"theorem Conjectures.Goldbach.DualB : 2 + 2 = 4 := rfl\n"
                        )
                    },
                    actor=self.alice,
                )
            self.assertEqual(cm_imp.exception.code, "static_guard_failed")

    def test_v4_multi_statement_check_and_permanent_422_rejection(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            res = self.store.create_tasks(
                desk="goldbach",
                items=[
                    {
                        "id": "L-goldbach-st-1",
                        "module": "Conjectures.Goldbach.St1",
                        "statement": "3 = 3",
                        "plain_statement": {"zh": "s1", "en": "s1"},
                    },
                    {
                        "id": "L-goldbach-st-2",
                        "module": "Conjectures.Goldbach.St2",
                        "statement": "4 = 4",
                        "plain_statement": {"zh": "s2", "en": "s2"},
                    },
                ],
                actor=self.alice,
                skip_lean_check=False,
            )
            self.assertEqual(res["ci_backend"], "v4")
            job_id = res["job_id"]
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            self.assertEqual(len(self.fake_client.submitted), 2)
            self.assertEqual(self.fake_client.submitted[0][0]["job_id"], f"{job_id}__s0")
            self.assertEqual(self.fake_client.submitted[1][0]["job_id"], f"{job_id}__s1")

            h0 = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-s0", "event_type": "completed", "job_id": f"{job_id}__s0", "verdict": "accepted"},
            )
            self.assertTrue(h0.json().get("partial"))
            with self.assertRaises(StoreError):
                self.store.get_task("L-goldbach-st-1")

            h1 = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-s1", "event_type": "completed", "job_id": f"{job_id}__s1", "verdict": "accepted"},
            )
            self.assertEqual(h1.json()["verdict"], "accepted")
            self.assertIsNotNone(self.store.get_task("L-goldbach-st-1"))
            self.assertIsNotNone(self.store.get_task("L-goldbach-st-2"))

            # Permanent HTTP 422 from CI v4 marks submission rejected immediately
            self.fake_client.next_error = ci_v4.CiV4HttpError(
                422, {"code": "static_guard_failed", "message": "bad import"}
            )
            sub_bad = self.store.create_submission(
                task_id="L-goldbach-st-1",
                kind="prove",
                files={"lean/Conjectures/Goldbach/St1.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.St1 : 3 = 3 := rfl\n"},
                actor=self.alice,
            )
            self.cp.ci_v4_dispatcher.dispatch_pending_once()
            sub_view = self.store.get_submission(sub_bad["submission_id"], viewer=self.alice)
            self.assertEqual(sub_view["state"], "rejected")
            self.assertIn("bad import", sub_view["diagnostic"])

    def test_v4_handles_legacy_cut_assembly_via_verify_proof(self) -> None:
        # 1. Create a legacy live cut under v3
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v3"}):
            sub_cut = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="cut",
                files={"Proof.lean": b"import Mathlib\ntheorem cut_demo : (True -> True -> 1 + 1 = 2) := fun _ _ => rfl\n"},
                actor=self.alice,
            )
            leased_cut = self.store.worker_lease_job(actor=self.worker, worker_id="old-v3", capabilities=["standard"])
            assert leased_cut is not None
            cut_res = self.store.worker_complete_job(
                sub_cut["job_id"],
                actor=self.worker,
                lease_token=leased_cut["lease_token"],
                body={"verdict": "accepted", "children": ["1 = 1", "2 = 2"]},
            )
            children = cut_res["children"]
            self.assertEqual(len(children), 2)

        # 2. Switch to v4: prove both children via v4 webhooks -> auto-queues assembly on v4!
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            for idx, child in enumerate(children):
                c_mod = child["module"]
                c_file = child["file"]
                sub_c = self.store.create_submission(
                    task_id=child["id"],
                    kind="prove",
                    files={c_file: f"import Mathlib\ntheorem {c_mod} : {idx + 1} = {idx + 1} := rfl\n".encode()},
                    actor=self.alice,
                )
                self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
                h = self._post_v4_webhook(
                    "/api/v1/ci-v4/events",
                    {"event_id": f"evt-child-{idx}", "event_type": "completed", "job_id": sub_c["job_id"], "verdict": "accepted"},
                )
                self.assertEqual(h.status, 200)

            # Assembly job should now be queued on ci_backend='v4' and dispatched as verify_proof
            self.fake_client.submitted.clear()
            dispatched = self.cp.ci_v4_dispatcher.dispatch_pending_once()
            self.assertEqual(dispatched, 1)
            asm_meta, asm_bundle = self.fake_client.submitted[0]
            self.assertEqual(asm_meta["kind"], "verify_proof")
            self.assertEqual(asm_meta["task_id"], "L-goldbach-dual-a")
            self.assertEqual(asm_meta["frozen_statement"], "1 + 1 = 2")
            assert asm_bundle is not None

            # Complete assembly via v4 webhook -> parent task L-goldbach-dual-a becomes proved!
            h_asm = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-asm-done", "event_type": "completed", "job_id": asm_meta["job_id"], "verdict": "accepted"},
            )
            self.assertEqual(h_asm.status, 200)
            self.assertEqual(self.store.get_task("L-goldbach-dual-a")["status"], "proved")

    def test_v4_archive_marks_helpers_and_unlocks_external_imports(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            # 1. Submit and accept a 2-file bundle (entry + helper) on task A
            sub_a = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={
                    "lean/Conjectures/Goldbach/DualA.lean": (
                        b"import Mathlib\nimport Conjectures.Goldbach.DualA.Helper\n"
                        b"theorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := helper_one_plus_one\n"
                    ),
                    "lean/Conjectures/Goldbach/DualA/Helper.lean": (
                        b"import Mathlib\nlemma helper_one_plus_one : 1 + 1 = 2 := rfl\n"
                    ),
                },
                actor=self.alice,
            )
            h_acc = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-bundle-acc", "event_type": "completed", "job_id": sub_a["job_id"], "verdict": "accepted"},
            )
            self.assertEqual(h_acc.status, 200)

            # 2. Before /archived lands, importing DualA or DualA.Helper is STILL blocked under v4
            with self.assertRaises(StoreError) as cm:
                self.store.create_submission(
                    task_id="L-goldbach-dual-b",
                    kind="prove",
                    files={
                        "lean/Conjectures/Goldbach/DualB.lean": (
                            b"import Mathlib\nimport Conjectures.Goldbach.DualA\n"
                            b"theorem Conjectures.Goldbach.DualB : 2 + 2 = 4 := rfl\n"
                        )
                    },
                    actor=self.alice,
                )
            self.assertEqual(cm.exception.code, "static_guard_failed")

            # 3. Once /archived lands for entry module DualA, BOTH DualA and DualA.Helper get archived metadata
            h_arch = self._post_v4_webhook(
                "/api/v1/ci-v4/archived",
                {
                    "event_id": "evt-bundle-arch",
                    "job_id": sub_a["job_id"],
                    "module": "Conjectures.Goldbach.DualA",
                    "archive_status": "archived",
                    "commit_sha": "deadbeef" * 5,
                    "pr_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/9999",
                },
            )
            self.assertEqual(h_arch.status, 200)
            rows = {
                r["module"]: dict(r)
                for r in self.store._conn.execute(
                    "SELECT module, archived_commit_sha, archived_pr_url FROM verified_proofs "
                    "WHERE module LIKE 'Conjectures.Goldbach.DualA%'"
                ).fetchall()
            }
            self.assertEqual(rows["Conjectures.Goldbach.DualA"]["archived_commit_sha"], "deadbeef" * 5)
            self.assertEqual(rows["Conjectures.Goldbach.DualA.Helper"]["archived_commit_sha"], "deadbeef" * 5)
            self.assertEqual(
                rows["Conjectures.Goldbach.DualA.Helper"]["archived_pr_url"],
                "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/9999",
            )

            # 4. Now task B can immediately import BOTH DualA and DualA.Helper without server restart!
            sub_b = self.store.create_submission(
                task_id="L-goldbach-dual-b",
                kind="prove",
                files={
                    "lean/Conjectures/Goldbach/DualB.lean": (
                        b"import Mathlib\nimport Conjectures.Goldbach.DualA\n"
                        b"import Conjectures.Goldbach.DualA.Helper\n"
                        b"theorem Conjectures.Goldbach.DualB : 2 + 2 = 4 := rfl\n"
                    )
                },
                actor=self.alice,
            )
            self.assertEqual(sub_b["ci_backend"], "v4")

    def test_v4_legacy_cut_tasks_seed_upload_atomicity_and_verdict_bridge(self) -> None:
        import gzip
        import hashlib
        import struct
        import types

        import desk as desk_mod
        from web.control_plane import bridge
        from web.desk.protocol import sign_upload_ticket

        cut_id = "L-goldbach-cut-0ad539d62a93ecfbfe274a9d"
        cut_mod = "Conjectures.Cuts.Task0ad539d62a93ecfbfe274a9d"
        cut_file = "lean/Conjectures/Cuts/Task0ad539d62a93ecfbfe274a9d.lean"
        cut_stmt = "1 + 1 = 2"
        lazy_cut_id = "L-goldbach-cut-10797a62cd6af1a82d2f6e56"
        lazy_cut_mod = "Conjectures.Cuts.Task10797a62cd6af1a82d2f6e56"
        lazy_cut_file = "lean/Conjectures/Cuts/Task10797a62cd6af1a82d2f6e56.lean"

        static_gaps = [
            {
                "id": "L-goldbach-dual-a",
                "module": "Conjectures.Goldbach.DualA",
                "file": "lean/Conjectures/Goldbach/DualA.lean",
                "statement": "1 + 1 = 2",
                "imports": [],
                "depends_on": [],
                "parallel": True,
            }
        ]
        desk_db = Path(self._tmp.name) / "desk_goldbach.sqlite3"
        desk_secret = b"desk-test-secret-0123456789abcdef"
        desk_obj = desk_mod.Desk(desk_db, static_gaps, desk_secret, slug="goldbach")
        now = int(time.time())

        cut_desc = json.dumps(
            {
                "id": cut_id,
                "module": cut_mod,
                "file": cut_file,
                "statement": cut_stmt,
                "plain_statement": {"zh": "拆题前提", "en": "Cut premise"},
                "brief": {"zh": "遗留拆题", "en": "Legacy cut"},
                "track": "representations",
                "depth": 4,
                "imports": [],
                "depends_on": [],
            }
        )
        orphan_head = "a" * 40
        with desk_obj.transaction(write=True) as dconn:
            dconn.execute(
                "INSERT INTO reductions(run, parent, module, state, reason) VALUES (?, ?, ?, 'live', NULL)",
                (9001, "L-goldbach-dual-a", "Conjectures.Cuts.Cut9001"),
            )
            dconn.execute("INSERT INTO cut_premises(run, position, child) VALUES (?, ?, ?)", (9001, 0, cut_id))
            dconn.execute("INSERT INTO cut_tasks(id, descriptor) VALUES (?, ?)", (cut_id, cut_desc))
            # Simulate an already-stuck lease left behind by the old 404 bug (received_at + checking_at set, run_id NULL)
            dconn.execute(
                """
                INSERT INTO goldbach_leases (
                    token_hash, gap, statement_sha256, handle, ip_key,
                    claimed_at, expires_at, absolute_expires_at,
                    pr, head, kind, target_module, submitted_at, received_at, checking_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'prove', ?, ?, ?, ?)
                """,
                (
                    "orphan-tok",
                    cut_id,
                    hashlib.sha256(cut_stmt.encode()).hexdigest(),
                    "alice",
                    "127.0.0.1",
                    now - 60,
                    now + 3600,
                    now + 7200,
                    orphan_head,
                    cut_mod,
                    now - 50,
                    now - 45,
                    now - 45,
                ),
            )

        app_view = types.SimpleNamespace(
            SECRET=desk_secret,
            DESKS={"goldbach": desk_obj},
            GAP_DESKS={"L-goldbach-dual-a": "goldbach"},
            TASK_ROUTE={},
            GAPS=list(static_gaps),
            PROBLEMS={},
            BOARD_CACHE=None,
            invalidate_desk_cache=lambda *_a, **_kw: None,
        )
        self.cp.app_view = app_view

        # 1. Startup seed imports legacy cut_tasks AND heals orphaned stuck leases
        bridge.seed_tasks_from_desks(self.store, app_view.DESKS)
        seeded_task = self.store.get_task(cut_id)
        self.assertEqual(seeded_task["status"], "open")
        self.assertEqual(seeded_task["module"], cut_mod)
        with desk_obj.transaction(write=False) as dconn:
            row = dconn.execute(
                "SELECT received_at, checking_at FROM goldbach_leases WHERE token_hash = 'orphan-tok'"
            ).fetchone()
        self.assertIsNone(row["received_at"])
        self.assertIsNone(row["checking_at"])

        # sync_dynamic_tasks_to_desks must not duplicate legacy cut_tasks into static desk.gaps
        bridge.sync_dynamic_tasks_to_desks(app_view, self.store)
        self.assertNotIn(cut_id, desk_obj.gaps)

        def make_v1_bundle(src: bytes) -> bytes:
            raw = b"GBDL\x01" + struct.pack("<I", len(src)) + src + struct.pack("<I", 0)
            return gzip.compress(raw)

        def post_desk_upload(gap_id: str, mod: str, fpath: str, sub_head: str, src: bytes) -> _FakeHandler:
            ticket = sign_upload_ticket(
                desk_secret,
                {
                    "v": 2,
                    "problem": "goldbach",
                    "submission_id": sub_head,
                    "gap": gap_id,
                    "kind": "prove",
                    "module": mod,
                    "file": fpath,
                    "handle": "alice",
                    "source_sha256": hashlib.sha256(src).hexdigest(),
                    "kproof_sha256": None,
                    "expires_at": now + 600,
                },
            )
            h = _FakeHandler(
                "PUT",
                "/api/v1/desk-upload",
                body=make_v1_bundle(src),
                headers={"X-Goldbach-Upload-Ticket": ticket},
            )
            self.cp.handle_request(h, "PUT")
            return h

        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            # 2. Failed upload (422 static_guard_failed) must NOT mark goldbach_leases received_at / checking_at!
            bad_src = f"import Mathlib\ntheorem {cut_mod} : 1 + 1 = 2 := by sorry\n".encode()
            h_bad = post_desk_upload(cut_id, cut_mod, cut_file, orphan_head, bad_src)
            self.assertEqual(h_bad.status, 422)
            with desk_obj.transaction(write=False) as dconn:
                row = dconn.execute(
                    "SELECT received_at, checking_at FROM goldbach_leases WHERE token_hash = 'orphan-tok'"
                ).fetchone()
            self.assertIsNone(row["received_at"])
            self.assertIsNone(row["checking_at"])

            # 3. Valid upload on the healed lease succeeds, sets received_at/checking_at, and queues CI v4 job
            good_src = f"import Mathlib\ntheorem {cut_mod} : 1 + 1 = 2 := rfl\n".encode()
            h_ok = post_desk_upload(cut_id, cut_mod, cut_file, orphan_head, good_src)
            self.assertEqual(h_ok.status, 200, h_ok.resp_body)
            ok_payload = h_ok.json()
            self.assertEqual(ok_payload["ci_backend"], "v4")
            with desk_obj.transaction(write=False) as dconn:
                row = dconn.execute(
                    "SELECT received_at, checking_at FROM goldbach_leases WHERE token_hash = 'orphan-tok'"
                ).fetchone()
            self.assertIsNotNone(row["received_at"])
            self.assertIsNotNone(row["checking_at"])

            # Duplicate upload returns already_received without creating a second job
            h_dup = post_desk_upload(cut_id, cut_mod, cut_file, orphan_head, good_src)
            self.assertEqual(h_dup.status, 200)
            self.assertTrue(h_dup.json().get("already_received"))

            # 4. Accepted CI v4 webhook bridges back to Desk even though cut_id is not in static desk_obj.gaps
            h_acc = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {
                    "event_id": "evt-legacy-cut-acc",
                    "event_type": "completed",
                    "job_id": ok_payload["job_id"],
                    "verdict": "accepted",
                },
            )
            self.assertEqual(h_acc.status, 200)
            with desk_obj.transaction(write=False) as dconn:
                lrow = dconn.execute(
                    "SELECT verdict, run_id, finished_at FROM goldbach_leases WHERE token_hash = 'orphan-tok'"
                ).fetchone()
                vrow = dconn.execute(
                    "SELECT 1 FROM verdicts WHERE json_extract(CAST(body AS TEXT), '$.lemma_id') = ?",
                    (cut_id,),
                ).fetchone()
            self.assertEqual(lrow["verdict"], "ACCEPTED")
            self.assertIsNotNone(lrow["run_id"])
            self.assertIsNotNone(lrow["finished_at"])
            self.assertIsNotNone(vrow)

            # 5. A legacy cut_tasks row added after startup is lazy-seeded transparently on /api/v1/desk-upload
            lazy_desc = json.dumps(
                {
                    "id": lazy_cut_id,
                    "module": lazy_cut_mod,
                    "file": lazy_cut_file,
                    "statement": "2 + 2 = 4",
                    "track": "representations",
                    "depth": 2,
                    "imports": [],
                    "depends_on": [],
                }
            )
            with desk_obj.transaction(write=True) as dconn:
                dconn.execute("INSERT INTO cut_premises(run, position, child) VALUES (?, ?, ?)", (9001, 1, lazy_cut_id))
                dconn.execute("INSERT INTO cut_tasks(id, descriptor) VALUES (?, ?)", (lazy_cut_id, lazy_desc))
            self.assertFalse(self.store.task_exists(lazy_cut_id))
            lazy_src = f"import Mathlib\ntheorem {lazy_cut_mod} : 2 + 2 = 4 := rfl\n".encode()
            h_lazy = post_desk_upload(lazy_cut_id, lazy_cut_mod, lazy_cut_file, "b" * 40, lazy_src)
            self.assertEqual(h_lazy.status, 200, h_lazy.resp_body)
            self.assertTrue(self.store.task_exists(lazy_cut_id))

            # 6. Rejected CI v4 job forwards real diagnostic (not generic fallback) to Desk goldbach_leases
            rej_head = "c" * 40
            with desk_obj.transaction(write=True) as dconn:
                dconn.execute(
                    """
                    INSERT INTO goldbach_leases (
                        token_hash, gap, statement_sha256, handle, ip_key,
                        claimed_at, expires_at, absolute_expires_at,
                        pr, head, kind, target_module, submitted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'prove', ?, ?)
                    """,
                    (
                        "rej-tok",
                        lazy_cut_id,
                        hashlib.sha256(b"2 + 2 = 4").hexdigest(),
                        "alice",
                        "127.0.0.1",
                        now - 10,
                        now + 3600,
                        now + 7200,
                        rej_head,
                        lazy_cut_mod,
                        now - 5,
                    ),
                )
            h_up_rej = post_desk_upload(lazy_cut_id, lazy_cut_mod, lazy_cut_file, rej_head, lazy_src)
            self.assertEqual(h_up_rej.status, 200)
            rej_job_id = h_up_rej.json()["job_id"]
            real_diag = "Stack overflow detected. Aborting. (exit 134)"
            h_rej = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {
                    "event_id": "evt-legacy-cut-rej",
                    "event_type": "completed",
                    "job_id": rej_job_id,
                    "verdict": "rejected",
                    "diagnostic": real_diag,
                },
            )
            self.assertEqual(h_rej.status, 200)
            self.assertEqual(h_rej.json().get("diagnostic"), real_diag)
            with desk_obj.transaction(write=False) as dconn:
                rrow = dconn.execute(
                    "SELECT verdict, private_diagnostic FROM goldbach_leases WHERE token_hash = 'rej-tok'"
                ).fetchone()
            self.assertEqual(rrow["verdict"], "REJECTED")
            self.assertIn("Stack overflow detected", rrow["private_diagnostic"])


if __name__ == "__main__":
    unittest.main()
