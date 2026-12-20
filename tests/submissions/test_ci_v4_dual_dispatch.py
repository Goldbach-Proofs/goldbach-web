"""Tests for dual-track CI v3/v4 dispatch, v3 drain isolation, main-only imports, and HMAC webhooks."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import struct
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests import enable_deploy_imports

enable_deploy_imports()

from web.control_plane import ci_v4, policy  # noqa: E402
from web.control_plane.router import ControlPlane, _bounded_gzip_decompress  # noqa: E402
from web.control_plane.store import PlatformStore, StoreError  # noqa: E402


class _FakeCiV4Client(ci_v4.CiV4Client):
    def __init__(self, token: str = "test-ci-v4-secret-token-123456"):
        super().__init__(base_url="http://127.0.0.1:8780", token=token)
        self.submitted: list[tuple[dict, bytes | None]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.job_logs: dict[str, bytes] = {}
        self.remote_jobs: dict[str, dict | Exception] = {}
        self.queried_jobs: list[str] = []
        self.log_error: Exception | None = None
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

    def get_job(self, job_id: str, *, timeout_s: float = 10.0):
        self.queried_jobs.append(job_id)
        entry = self.remote_jobs.get(job_id)
        if entry is None:
            raise ci_v4.CiV4HttpError(404, {"detail": {"code": "job_not_found", "message": f"unknown job {job_id}"}})
        if isinstance(entry, Exception):
            raise entry
        return 200, dict(entry)

    def get_job_log(
        self,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = ci_v4.DEFAULT_LOG_TAIL_BYTES,
        timeout_s: float = 2.5,
    ):
        if self.log_error is not None:
            raise self.log_error
        raw = self.job_logs.get(job_id)
        if raw is None:
            raise ci_v4.CiV4HttpError(404, {"code": "job_not_found"})
        total = len(raw)
        start = min(max(0, offset), total)
        chunk = raw[start : start + limit]
        return 200, {
            "job_id": job_id,
            "offset": start,
            "next_offset": start + len(chunk),
            "total_bytes": total,
            "finished": False,
            "content": chunk.decode("utf-8", errors="replace"),
        }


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


class TestCiV4ExtensionCapability(unittest.TestCase):
    def test_capability_requires_exact_authenticated_response(self):
        client = ci_v4.CiV4Client(base_url='https://ci.example', token='test')
        with patch.object(client, '_open', return_value=(200, {'verification_extension_seconds': 1800})) as opened:
            self.assertTrue(client.supports_verification_extension('alice'))
            request = opened.call_args.args[0]
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(request.full_url, 'https://ci.example/ci/v4/capabilities?submitter=alice')
            self.assertEqual(request.get_header('Authorization'), 'Bearer test')
        for status, value in [(200, True), (200, 1800.0), (200, '1800'), (200, 0), (404, 1800)]:
            with self.subTest(status=status, value=value), patch.object(
                client, '_open', return_value=(status, {'verification_extension_seconds': value})
            ):
                self.assertFalse(client.supports_verification_extension('alice'))
        with patch.object(client, '_open', side_effect=ci_v4.CiV4HttpError(404, {})):
            self.assertFalse(client.supports_verification_extension('alice'))


class TestCiV4PriorityCapability(unittest.TestCase):
    def test_capability_requires_exact_authenticated_boolean(self):
        client = ci_v4.CiV4Client(base_url='https://ci.example', token='test')
        with patch.object(client, '_open', return_value=(200, {'verification_priority': True})) as opened:
            self.assertTrue(client.supports_verification_priority('alice'))
            request = opened.call_args.args[0]
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(request.full_url, 'https://ci.example/ci/v4/capabilities?submitter=alice')
            self.assertEqual(request.get_header('Authorization'), 'Bearer test')
        for status, data in [(200, {}), (200, {'verification_priority': False}),
                             (200, {'verification_priority': 1}), (200, {'verification_priority': 'true'}),
                             (302, {'verification_priority': True}), (404, {'verification_priority': True})]:
            with self.subTest(status=status, data=data), patch.object(client, '_open', return_value=(status, data)):
                self.assertFalse(client.supports_verification_priority('alice'))
        for exc in [ci_v4.CiV4HttpError(404, {}), TimeoutError(), ValueError()]:
            with patch.object(client, '_open', side_effect=exc):
                self.assertFalse(client.supports_verification_priority('alice'))
        anonymous = ci_v4.CiV4Client(base_url='https://ci.example', token='')
        with patch.object(anonymous, '_open') as opened:
            self.assertFalse(anonymous.supports_verification_priority('alice'))
            opened.assert_not_called()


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
            # CI v4 is the sole runtime backend (legacy CI v3 dispatch is retired)
            self.assertEqual(ci_v4.effective_ci_dispatch_mode(), "v4")

        creds_dir = Path(self._tmp.name) / "creds"
        creds_dir.mkdir()
        (creds_dir / "ci-v4-token").write_text("file-token-abc\n", encoding="utf-8")
        with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(creds_dir)}, clear=True):
            self.assertEqual(ci_v4.get_ci_v4_token(), "file-token-abc")
            self.assertEqual(ci_v4.effective_ci_dispatch_mode(), "v4")

    def test_bundle_profiles_follow_authenticated_scopes(self) -> None:
        task_id = "L-goldbach-dual-a"
        module = "Conjectures.Goldbach.DualA"
        entry = policy.module_to_relpath(module)
        theorem = f"theorem {module} : 1 + 1 = 2 := rfl\n"
        files = {
            policy.module_to_relpath(f"{module}.Part{i}"): f"def part{i} : Nat := {i}\n".encode()
            for i in range(128)
        }
        files[entry] = ("".join(f"import {module}.Part{i}\n" for i in range(128)) + theorem).encode()
        many_json = json.dumps({
            "task_id": task_id,
            "bundle_profile": "admin",
            "files": [{"path": path, "content": data.decode()} for path, data in files.items()],
        }).encode()
        gbdl = bytearray(b"GBDL\x02" + struct.pack("<I", len(files)))
        for path, data in files.items():
            name = path.encode()
            gbdl.extend(struct.pack("<I", len(name)) + name + hashlib.sha256(data).digest())
            gbdl.extend(struct.pack("<I", len(data)) + data)
        tar, _ = ci_v4.build_tar_gz(files)
        bodies = (("application/json", many_json), ("application/gzip", gzip.compress(gbdl)), ("application/gzip", tar))
        padded_theorem = theorem.encode().ljust(policy.MAX_FILE_BYTES + 1, b" ")
        big_body = gzip.compress(b"GBDL\x01" + struct.pack("<I", len(padded_theorem)) + padded_theorem)

        for scopes, profile in (
            (["submit"], "standard"),
            (["submit", "publish"], "publish"),
            (["submit", "priority_queue"], "extended"),
            (["admin"], "admin"),
            (["super_admin"], "admin"),
        ):
            with self.subTest(scopes=scopes):
                token = self.store.issue_token(f"quota-{scopes[-1]}", scopes)["token"]
                auth = {"Authorization": f"Bearer {token}"}
                policy_request = _FakeHandler("GET", "/api/v1/policy", headers=auth)
                self.cp.handle_request(policy_request, "GET")
                policy_document = policy_request.json()
                self.assertEqual(policy_document["bundle_profile"], profile)
                archive_limit = (
                    policy.MAX_BUNDLE_ARCHIVE_BYTES
                    if profile in ("publish", "admin")
                    else policy.DEFAULT_MAX_BUNDLE_ARCHIVE_BYTES
                )
                self.assertEqual(policy_document["max_bundle_archive_bytes"], archive_limit)
                self.assertEqual(policy_document["allow_precompiled"], profile == "admin")
                self.assertEqual(
                    policy_document["max_bundle_decompressed_bytes"],
                    policy.MAX_DECOMPRESSED_BYTES if profile == "standard" else (
                        policy.EXTENDED_DECOMPRESSED_BYTES if profile == "extended" else policy.LARGE_BUNDLE_BYTES
                    ),
                )
                oversized = _FakeHandler(
                    "POST",
                    f"/api/v1/submissions?task_id={task_id}",
                    headers={**auth, "Content-Length": str(archive_limit + 1)},
                )
                self.cp.handle_request(oversized, "POST")
                self.assertEqual(oversized.status, 413, oversized.json())
                for content_type, body in bodies:
                    request = _FakeHandler(
                        "POST",
                        f"/api/v1/submissions?task_id={task_id}&bundle_profile=admin&priority=0",
                        body=body,
                        headers={**auth, "Content-Type": content_type, "X-Goldbach-Bundle-Profile": "admin"},
                    )
                    self.cp.handle_request(request, "POST")
                    self.assertEqual(request.status, 413 if profile == "standard" else 201, request.json())
                    if request.status == 201:
                        self.cp.ci_v4_dispatcher.dispatch_pending_once()
                        meta, archive = self.fake_client.submitted[-1]
                        self.assertEqual(meta["bundle_profile"], profile)
                        if content_type == "application/gzip":
                            self.assertNotIn("priority", meta)
                        self.assertEqual(len(gzip.decompress(archive)), ci_v4.submission_tar_size(files))
                    else:
                        self.assertEqual(request.json()["error"], "too_many_files")

                big = _FakeHandler(
                    "POST", f"/api/v1/submissions?task_id={task_id}", body=big_body,
                    headers={**auth, "Content-Type": "application/gzip"},
                )
                self.cp.handle_request(big, "POST")
                self.assertEqual(big.status, 201 if profile == "admin" else 413, big.json())
                if big.status == 201:
                    self.cp.ci_v4_dispatcher.dispatch_pending_once()
                    self.assertEqual(self.fake_client.submitted[-1][0]["bundle_profile"], "admin")

        public = _FakeHandler("GET", "/api/v1/policy")
        self.cp.handle_request(public, "GET")
        self.assertEqual(public.json()["bundle_profile"], "standard")
        self.assertEqual(public.json()["max_bundle_files"], 128)

    def test_decompression_budget_counts_all_gzip_data(self) -> None:
        budget = policy.EXTENDED_DECOMPRESSED_BYTES
        data = gzip.compress(b"x" * budget)
        self.assertEqual(len(_bounded_gzip_decompress(data, budget)), budget)
        with self.assertRaises(StoreError) as over_budget:
            _bounded_gzip_decompress(data + gzip.compress(b"x"), budget)
        self.assertEqual(over_budget.exception.code, "decompressed_payload_too_large")

    def test_dual_track_isolation_v3_drain_and_v4_webhook_lifecycle(self) -> None:
        # 1. Verify legacy /api/v1/worker/* endpoints are retired (404)
        h_legacy = _FakeHandler(
            "POST",
            "/api/v1/worker/lease",
            body=b'{"worker_id":"old-v3"}',
            headers={"Authorization": f"Bearer {self.store.issue_token('old-v3', ['worker'])['token']}"},
        )
        self.cp.handle_request(h_legacy, "POST")
        self.assertEqual(h_legacy.status, 404)

        # 2. Enqueue Job B on CI v4
        with patch.dict(os.environ, {"GOLDBACH_CI_V4_TOKEN": self.token}):
            sub_b = self.store.create_submission(
                task_id="L-goldbach-dual-b",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualB.lean": b"import Mathlib\nimport Conjectures.Goldbach.InMain\ntheorem Conjectures.Goldbach.DualB : 2 + 2 = 4 := rfl\n"},
                actor=self.alice,
                model="gemini-4-neon",
                harness="t3-code",
            )
            self.assertEqual(sub_b["ci_backend"], "v4")

            # CI v4 dispatcher pushes Job B with valid .tar.gz & callback_url
            n = self.cp.ci_v4_dispatcher.dispatch_pending_once()
            self.assertEqual(n, 1)
            self.assertEqual(len(self.fake_client.submitted), 1)
            meta, archive = self.fake_client.submitted[0]
            self.assertEqual(meta["job_id"], sub_b["job_id"])
            self.assertEqual(meta["kind"], "verify_proof")
            self.assertEqual(meta["tier"], "grh")
            self.assertNotIn("verification_extension_seconds", meta)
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

            # Task B is proved
            self.assertEqual(self.store.get_task("L-goldbach-dual-b")["status"], "proved")

            # CI v4 archive webhook marks DualB archived
            sha40 = "b" * 40
            archive = {
                "event_id": "evt-arch-1",
                "job_id": sub_b["job_id"],
                "task_id": "L-goldbach-dual-b",
                "module": "Conjectures.Goldbach.DualB",
                "archive_status": "archived",
                "desk": "unrelated",
                "commit_sha": sha40,
                "pr_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/9999",
            }
            self.cp.app_view = object()
            with patch("web.control_plane.bridge.sync_archived_to_desk"), patch(
                "web.control_plane.bridge.enqueue_ready_legacy_assemblies", return_value=[]
            ) as scan:
                h_arch = self._post_v4_webhook("/api/v1/ci-v4/archived", archive)
                replay = self._post_v4_webhook("/api/v1/ci-v4/archived", archive)
                self.assertTrue(replay.json()["duplicate"])
                scan.assert_called_once_with(self.cp.app_view, self.store, desk_slugs={"goldbach"})
            self.assertEqual(h_arch.status, 200)
            self.assertEqual(h_arch.json()["archived"], 1)

    def test_v4_disables_user_cuts_and_enforces_main_only_imports(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_V4_TOKEN": self.token}):
            # Complete DualA via CI v4 webhook (accepted, NOT yet archived to main)
            sub_a = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
            )
            h_done = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-duala-1", "event_type": "completed", "job_id": sub_a["job_id"], "verdict": "accepted", "manifest": {}},
            )
            self.assertEqual(h_done.status, 200)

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

            # 2. Importing unarchived DualA (not yet in main) is rejected on CI v4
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

    def test_task_freezes_desk_baseline_and_proof_flags(self) -> None:
        term_module = "YesMetaZFC.Tactic.ObtainDep"
        tactic_module = "YesMetaZFC.Tactic.Balance"
        manifest = json.dumps({"modules": {term_module: {}, tactic_module: {}}}).encode()
        identity = hashlib.sha256(manifest).hexdigest()
        index_path = self.state_dir / "verification-baselines" / f"{identity}.json"
        index_path.parent.mkdir()
        index_path.write_bytes(manifest)
        settings = {"flags": ["without-mathlib"], "baseline_id": identity}
        settings_path = self.state_dir / "verification-desks.json"
        settings_path.write_text(json.dumps({"goldbach": settings}))
        task_id = "L-goldbach-baseline"
        body = "(pack⟨0, 1⟩ : Nat × Nat).1 = 0 ∧ True"
        task = {
            "id": task_id,
            "statement": body,
            "imports": [term_module],
            "plain_statement": {"zh": "DSL 题面", "en": "DSL statement"},
            "proof_flags": ["without-choice"],
        }
        frozen = {"flags": ["without-choice", "without-mathlib"], "baseline_id": identity}

        res = self.store.create_tasks(desk="goldbach", items=[task], actor=self.alice)
        self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
        self.assertEqual(self.fake_client.submitted[-1][0]["verification"], frozen)
        out = self._post_v4_webhook("/api/v1/ci-v4/events", {
            "event_id": "verified-dsl-statement",
            "event_type": "completed",
            "job_id": f"{res['job_id']}__s0",
            "verdict": "accepted",
        })
        self.assertEqual(out.json()["verdict"], "accepted")
        settings_path.unlink()
        prepare = self.store.prepare_task_target(task_id)
        self.assertEqual(prepare["task"]["proof_flags"], frozen["flags"])
        self.assertEqual(prepare["task"]["baseline_id"], identity)
        self.assertIn(task_id, prepare["discussion"]["search_url"])
        self.assertIn(task_id, prepare["discussion"]["new_url"])
        self.assertTrue(prepare["template"].startswith(f"import {term_module}\n\n"))
        proof = (
            f"import {term_module}\nimport {tactic_module}\n"
            f"theorem {prepare['target_module']} : {body} := by\n"
            "  balance [And.intro, rfl, True.intro]\n"
        )
        self.store.create_submission(
            task_id=task_id, kind="prove", actor=self.alice,
            files={prepare["target_file"]: proof.encode()},
        )
        self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
        self.assertEqual(self.fake_client.submitted[-1][0]["verification"], frozen)

        # Missing baseline manifest after DR must fail closed with StoreError 503 instead of raw FileNotFoundError.
        from web.control_plane import verification as _verification
        index_path.unlink()
        _verification.baseline_modules.cache_clear()
        with self.assertRaises(StoreError) as missing_cm:
            self.store.create_submission(
                task_id=task_id, kind="prove", actor=self.alice,
                files={prepare["target_file"]: proof.encode()},
            )
        self.assertEqual(missing_cm.exception.code, "verification_baseline_unavailable")
        self.assertEqual(missing_cm.exception.status, 503)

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
        # 1. Seed a historical pre-v4 live cut directly in SQLite (preserving legacy cut assembly support)
        now = int(time.time())
        cut_sub_id = "sub_legacy_cut_01"
        cut_mod = "Conjectures.Cuts.Cut000000000000000000000001"
        cut_file = "lean/Conjectures/Cuts/Cut000000000000000000000001.lean"
        cut_src = b"import Mathlib\ntheorem cut_demo : (True -> True -> 1 + 1 = 2) := fun _ _ => rfl\n"
        cut_dir = self.store.submissions_dir / cut_sub_id
        cut_dir.mkdir(parents=True, exist_ok=True)
        (cut_dir / cut_file).parent.mkdir(parents=True, exist_ok=True)
        (cut_dir / cut_file).write_bytes(cut_src)
        (self.store.proofs_dir / cut_file).parent.mkdir(parents=True, exist_ok=True)
        (self.store.proofs_dir / cut_file).write_bytes(cut_src)
        children = [
            {
                "id": "L-goldbach-cut-child-0",
                "module": "Conjectures.Cuts.Child000000000000000000000000",
                "file": "lean/Conjectures/Cuts/Child000000000000000000000000.lean",
                "statement": "1 = 1",
            },
            {
                "id": "L-goldbach-cut-child-1",
                "module": "Conjectures.Cuts.Child000000000000000000000001",
                "file": "lean/Conjectures/Cuts/Child000000000000000000000001.lean",
                "statement": "2 = 2",
            },
        ]
        with self.store._tx():
            self.store._conn.execute(
                """
                INSERT INTO submissions(
                    id, desk, task_id, kind, module, entry_file, actor_id, handle,
                    bundle_sha256, file_count, total_bytes, files_json, uses_grh, state, created_at, finished_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cut_sub_id, "goldbach", "L-goldbach-dual-a", "cut", cut_mod, cut_file,
                    self.alice["actor_id"], self.alice["handle"],
                    "0" * 64, 1, len(cut_src),
                    json.dumps([{"path": cut_file, "sha256": "0" * 64, "bytes": len(cut_src)}]),
                    0, "accepted", now, now,
                ),
            )
            self.store._conn.execute(
                """
                INSERT INTO reductions(id, desk, parent_id, submission_id, module, file, decl_name, state, created_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                """,
                ("red_legacy_01", "goldbach", "L-goldbach-dual-a", cut_sub_id, cut_mod, cut_file, "cut_demo", "live", now),
            )
            for idx, child in enumerate(children):
                self.store._conn.execute(
                    """
                    INSERT INTO tasks(
                        id, desk, route_id, module, file, statement, statement_sha256, origin,
                        parent_id, depth, status, points_base, opened_at, depends_on_json,
                        imports_json, metadata_json, author_handle, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        child["id"], "goldbach", "default", child["module"], child["file"],
                        child["statement"], f"{idx}" * 64, "cut",
                        "L-goldbach-dual-a", 1, "open", 20, now, "[]", "[]", "{}", "alice", now, now,
                    ),
                )
                self.store._conn.execute(
                    "INSERT INTO reduction_premises(reduction_id, position, child_task_id) VALUES(?,?,?)",
                    ("red_legacy_01", idx, child["id"]),
                )

        # 2. Prove both children via v4 webhooks -> auto-queues assembly on v4!
        with patch.dict(os.environ, {"GOLDBACH_CI_V4_TOKEN": self.token}):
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

    def test_status_ci_v4_log_passthrough_privacy_tail_and_resilience(self) -> None:
        desk_head = "d" * 40
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            sub = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
                desk_submission_id=desk_head,
            )
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            job_id = sub["job_id"]
            sub_id = sub["submission_id"]

            # Simulate running stage webhook so ci_stage is populated
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-log-run", "event_type": "running", "job_id": job_id, "phase": "compiling", "worker_id": "grh-1"},
            )

            sample_log = (
                "[1/2] OK   Conjectures.Goldbach.DualA  (4j/4t)  wall=12.34s  peak=3.21GiB  olean=1.20MiB\n"
                "[OOM-BACKOFF] Conjectures.Goldbach.DualA hit OOM at 4j 4t (peak=16.00GiB); resuming with 2j 4t\n"
                "[FATAL] fetch https://oss.example.com/bundle.tar.gz?OSSAccessKeyId=AKIA&Signature=SECRET failed\n"
            )
            self.fake_client.job_logs[job_id] = sample_log.encode("utf-8")

            # 1. Owner GET /api/v1/submissions/{id} receives sanitized ci_log
            h_owner = _FakeHandler(
                "GET",
                f"/api/v1/submissions/{sub_id}",
                headers={"Authorization": f"Bearer {self.submitter_tok['token']}"},
            )
            self.cp.handle_request(h_owner, "GET")
            self.assertEqual(h_owner.status, 200)
            body_owner = h_owner.json()
            self.assertIn("[OOM-BACKOFF]", body_owner.get("ci_log", ""))
            self.assertIn("https://oss.example.com/bundle.tar.gz?<redacted>", body_owner.get("ci_log", ""))
            self.assertNotIn("Signature=SECRET", body_owner.get("ci_log", ""))
            self.assertFalse(body_owner.get("ci_log_truncated"))
            self.assertEqual(body_owner.get("ci_log_bytes"), len(sample_log.encode("utf-8")))

            # 2. Unauthenticated / non-owner viewer NEVER sees ci_log
            h_anon = _FakeHandler("GET", f"/api/v1/submissions/{sub_id}")
            self.cp.handle_request(h_anon, "GET")
            self.assertEqual(h_anon.status, 200)
            self.assertNotIn("ci_log", h_anon.json())

            # 3. Desk status helper resolves desk_submission_id and includes ci_stage + ci_log
            desk_extra = self.cp.fetch_ci_v4_log_fields(desk_submission_id=desk_head, include_stage=True)
            self.assertEqual(desk_extra.get("ci_stage"), "compiling")
            self.assertIn("[OOM-BACKOFF]", desk_extra.get("ci_log", ""))

            # 4. Oversized log truncates cleanly to tail line boundary
            big_lines = [f"[{i:04d}/2000] OK Mod{i:04d} (2j/4t) wall=1.00s peak=2.00GiB\n" for i in range(1, 1500)]
            self.fake_client.job_logs[job_id] = "".join(big_lines).encode("utf-8")
            tail_extra = self.cp.fetch_ci_v4_log_fields(submission_id=sub_id, max_bytes=2048)
            self.assertTrue(tail_extra.get("ci_log_truncated"))
            self.assertIn("[1499/2000]", tail_extra.get("ci_log", ""))
            self.assertTrue(tail_extra["ci_log"].startswith("["))

            # 5. Best-effort resilience: CI v4 log failure never breaks status endpoint
            self.fake_client.log_error = TimeoutError("tunnel timeout")
            h_resilient = _FakeHandler(
                "GET",
                f"/api/v1/submissions/{sub_id}",
                headers={"Authorization": f"Bearer {self.submitter_tok['token']}"},
            )
            self.cp.handle_request(h_resilient, "GET")
            self.assertEqual(h_resilient.status, 200)
            self.assertNotIn("ci_log", h_resilient.json())

    def test_v4_cancel_running_supersede_manual_and_resolved_task(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            bob_tok = self.store.issue_token(handle="bob", scopes=["submit"], label="bob-test")
            charlie_tok = self.store.issue_token(handle="charlie", scopes=["submit"], label="charlie-test")
            proof_code = "import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"

            def _submit_http(tok: str) -> dict:
                payload = json.dumps(
                    {
                        "task_id": "L-goldbach-dual-a",
                        "kind": "prove",
                        "files": [{"path": "lean/Conjectures/Goldbach/DualA.lean", "content": proof_code}],
                    }
                ).encode("utf-8")
                h = _FakeHandler(
                    "POST",
                    "/api/v1/submissions",
                    body=payload,
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                )
                self.cp.handle_request(h, "POST")
                self.assertEqual(h.status, 201, h.resp_body)
                return h.json()

            def _wait_cancelled(expected_job_id: str, expected_reason: str) -> None:
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    if (expected_job_id, expected_reason) in self.fake_client.cancelled:
                        return
                    time.sleep(0.01)
                self.fail(f"expected {(expected_job_id, expected_reason)} in {self.fake_client.cancelled}")

            # 1. Alice (a1) and Bob (b1) both submit and start running on the same task.
            sub_a1 = _submit_http(self.submitter_tok["token"])
            sub_b1 = _submit_http(bob_tok["token"])
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 2)
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-run-a1", "event_type": "running", "job_id": sub_a1["job_id"], "phase": "compiling", "worker_id": "std-1"},
            )
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-run-b1", "event_type": "running", "job_id": sub_b1["job_id"], "phase": "compiling", "worker_id": "std-2"},
            )

            # 2. Rule 1: Alice resubmits (a2) -> Alice's RUNNING a1 is superseded & cancelled on CI v4; Bob's b1 is untouched!
            sub_a2 = _submit_http(self.submitter_tok["token"])
            self.assertIn(sub_a1["submission_id"], sub_a2["superseded"])
            self.assertNotIn("_cancelled_v4_job_ids", sub_a2)
            _wait_cancelled(sub_a1["job_id"], "superseded_by_new_submission")
            self.assertEqual(self.store.get_submission(sub_a1["submission_id"], viewer=self.alice)["state"], "superseded")
            self.assertEqual(self.store.get_submission(sub_b1["submission_id"], viewer=self.alice)["state"], "running")

            # 3. Rule 3: Alice manually cancels her RUNNING a2 submission!
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-run-a2", "event_type": "running", "job_id": sub_a2["job_id"], "phase": "replaying", "worker_id": "std-1"},
            )
            h_cancel = _FakeHandler(
                "POST",
                f"/api/v1/submissions/{sub_a2['submission_id']}/cancel",
                headers={"Authorization": f"Bearer {self.submitter_tok['token']}"},
            )
            self.cp.handle_request(h_cancel, "POST")
            self.assertEqual(h_cancel.status, 200, h_cancel.resp_body)
            self.assertEqual(h_cancel.json()["state"], "cancelled")
            self.assertNotIn("_cancelled_v4_job_ids", h_cancel.json())
            _wait_cancelled(sub_a2["job_id"], "cancelled_by_user")
            self.assertEqual(self.store.get_submission(sub_a2["submission_id"], viewer=self.alice)["state"], "cancelled")

            # 4. Competing submitters (Alice a3 running, Charlie c1 queued) MUST NOT be cancelled
            # when Bob's b1 is ACCEPTED (1-hour shared reward pool window lets them finish!).
            sub_a3 = _submit_http(self.submitter_tok["token"])
            sub_c1 = _submit_http(charlie_tok["token"])
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 2)
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-run-a3", "event_type": "running", "job_id": sub_a3["job_id"], "phase": "compiling", "worker_id": "std-1"},
            )
            h_acc = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-acc-b1", "event_type": "completed", "job_id": sub_b1["job_id"], "verdict": "accepted"},
            )
            self.assertEqual(h_acc.status, 200)
            self.assertNotIn("_cancelled_v4_job_ids", h_acc.json())
            self.assertEqual(self.store.get_task("L-goldbach-dual-a")["status"], "proved")
            time.sleep(0.05)
            self.assertFalse(any(reason == "task_already_resolved" for _, reason in self.fake_client.cancelled))
            self.assertEqual(self.store.get_submission(sub_a3["submission_id"], viewer=self.alice)["state"], "running")
            self.assertEqual(self.store.get_submission(sub_c1["submission_id"], viewer=self.alice)["state"], "queued")

    def test_compile_profile_forwarded_to_ci_v4_and_validated(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            with self.assertRaises(StoreError) as cm:
                self.store.create_submission(
                    task_id="L-goldbach-dual-a",
                    kind="prove",
                    files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                    actor=self.alice,
                    compile_profile="99j9t",
                )
            self.assertEqual(cm.exception.code, "invalid_compile_profile")

            sub_legacy = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
                compile_profile="4j2t",
            )
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            pushed_meta, _ = self.fake_client.submitted[-1]
            self.assertEqual(pushed_meta["job_id"], sub_legacy["job_id"])
            self.assertEqual(pushed_meta["compile_profile"], "4j1t")

            sub = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
                compile_profile="2j1t",
            )
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            pushed_meta, _ = self.fake_client.submitted[-1]
            self.assertEqual(pushed_meta["job_id"], sub["job_id"])
            self.assertEqual(pushed_meta["compile_profile"], "2j1t")

    def test_desk_cancel_and_inflight_resubmit_syncs_leases(self) -> None:
        """Desk /api/desk/cancel and in-flight resubmit must cancel CI v4 jobs and close old Desk leases."""
        import hashlib
        import desk as desk_mod
        from web.control_plane import bridge as cp_bridge

        desk_db = Path(self._tmp.name) / "desk-cancel.sqlite3"
        desk_obj = desk_mod.Desk(
            str(desk_db),
            [
                {
                    "id": "L-goldbach-dual-a",
                    "module": "Conjectures.Goldbach.DualA",
                    "file": "lean/Conjectures/Goldbach/DualA.lean",
                    "statement": "1 + 1 = 2",
                    "imports": [],
                    "points": 100,
                }
            ],
            b"test-secret-bytes-for-desk-cancel",
            slug="goldbach",
        )

        class _FakeBoardCache:
            def __init__(self) -> None:
                self.invalidated = 0

            def invalidate_claim_counts(self, _d: Any) -> None:
                self.invalidated += 1

        class _FakeAppView:
            def __init__(self, d: Any) -> None:
                self.DESKS = {"goldbach": d}
                self.BOARD_CACHE = _FakeBoardCache()
                self.cache_invalidations = 0

            def invalidate_desk_cache(self, _d: Any, verdicts: bool = False) -> None:
                self.cache_invalidations += 1

        app_view = _FakeAppView(desk_obj)
        self.cp.app_view = app_view

        now = int(time.time())
        cpass = desk_mod.contributor_pass(desk_obj.secret, 4242, "alice", now + 3600)
        src1 = b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"
        src2 = b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := by rfl\n"
        sha1 = hashlib.sha256(src1).hexdigest()
        sha2 = hashlib.sha256(src2).hexdigest()
        stmt_sha = hashlib.sha256(b"1 + 1 = 2").hexdigest()

        def _submit_direct(tok: str, sha: str, profile: str = "auto") -> dict[str, Any]:
            body = {
                "gap": "L-goldbach-dual-a",
                "kind": "prove",
                "module": "Conjectures.Goldbach.DualA",
                "statement_sha256": stmt_sha,
                "source_sha256": sha,
                "kproof_sha256": None,
                "agent": {"model": "test-model", "harness": "codex", "harness_version": "1.0"},
                **({"compile_profile": profile} if profile != "auto" else {}),
            }
            st, res = desk_obj.dispatch(
                "/api/desk/submit-direct",
                body,
                {"Authorization": f"Bearer {tok}", "X-Goldbach-Auth": cpass},
                "127.0.0.1",
                b"{}",
            )
            self.assertEqual(st, 200, res)
            return res

        def _wait_cancelled(job_id: str, expected_reason: str) -> None:
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if any(jid == job_id and reason == expected_reason for jid, reason in self.fake_client.cancelled):
                    return
                time.sleep(0.02)
            self.fail(f"expected remote cancel ({job_id}, {expected_reason}), got {self.fake_client.cancelled}")

        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            # 1. Submit #1 via Desk + upload -> running on CI v4
            tok1 = "a" * 43
            rec1 = _submit_direct(tok1, sha1, profile="8j1t")
            sub1 = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": src1},
                actor=self.alice,
                desk_submission_id=rec1["submission_id"],
                compile_profile="8j1t",
            )
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-desk-run-1", "event_type": "running", "job_id": sub1["job_id"], "phase": "compiling", "worker_id": "grh-1"},
            )

            # 2. Submit #2 via Desk with a fresh token (new optimization / profile) -> supersedes #1 in store & Desk!
            tok2 = "b" * 43
            rec2 = _submit_direct(tok2, sha2, profile="2j1t")
            sub2 = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": src2},
                actor=self.alice,
                desk_submission_id=rec2["submission_id"],
                compile_profile="2j1t",
            )
            for old_jid in sub2.pop("_superseded_job_ids", ()):
                cp_bridge.sync_cancelled_to_desk(
                    app_view,
                    self.store,
                    old_jid,
                    reason="superseded_by_new_submission",
                    diagnostic="Superseded by newer submission.",
                )
            for old_v4 in sub2.pop("_cancelled_v4_job_ids", ()):
                self.cp.ci_v4_dispatcher.cancel_remote_async(old_v4, reason="superseded_by_new_submission")
            _wait_cancelled(sub1["job_id"], "superseded_by_new_submission")

            # Old Desk lease #1 must now be released with reason='superseded' (no ghost pending count)
            st1, status1 = desk_obj.dispatch("/api/desk/status", {}, {"Authorization": f"Bearer {tok1}"}, "127.0.0.1", b"{}")
            self.assertEqual(st1, 200)
            self.assertEqual(status1["state"], "released")
            self.assertEqual(status1["release_reason"], "superseded")

            # 3. Dispatch #2 to CI v4, then explicitly cancel via /api/desk/cancel + cp.cancel_desk_submission
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-desk-run-2", "event_type": "running", "job_id": sub2["job_id"], "phase": "compiling", "worker_id": "grh-2"},
            )
            st_can, res_can = desk_obj.dispatch(
                "/api/desk/cancel",
                {"reason": "abandoned"},
                {"Authorization": f"Bearer {tok2}", "X-Goldbach-Auth": cpass},
                "127.0.0.1",
                b"{}",
            )
            self.assertEqual(st_can, 200, res_can)
            self.assertTrue(res_can["cancelled"])
            self.assertEqual(res_can["submission_id"], rec2["submission_id"])
            cancelled_ids = self.cp.cancel_desk_submission(res_can["submission_id"], reason="cancelled_by_user")
            self.assertEqual(cancelled_ids, [sub2["job_id"]])
            _wait_cancelled(sub2["job_id"], "cancelled_by_user")
            self.assertEqual(self.store.get_submission(sub2["submission_id"], viewer=self.alice)["state"], "cancelled")

            # Idempotent second cancel returns 200 already_cancelled
            st_can2, res_can2 = desk_obj.dispatch(
                "/api/desk/cancel",
                {"reason": "abandoned"},
                {"Authorization": f"Bearer {tok2}", "X-Goldbach-Auth": cpass},
                "127.0.0.1",
                b"{}",
            )
            self.assertEqual(st_can2, 200)
            self.assertTrue(res_can2.get("already_cancelled"))

    def test_legacy_desk_reduction_auto_assembles_via_ci_v4(self) -> None:
        """Completed legacy Desk reductions must auto-queue CI v4 assembly and settle via reductions.complete()."""
        import hashlib
        import desk as desk_mod
        import reductions as red_mod
        from web.control_plane import bridge as cp_bridge
        from web.desk.schema import ensure_verdicts_table

        desk_db = Path(self._tmp.name) / "desk-legacy-asm.sqlite3"
        parent_stmt = "1 + 1 = 2"
        child1_stmt = "1 = 1"
        child2_stmt = "2 = 2"
        desk_obj = desk_mod.Desk(
            str(desk_db),
            [
                {
                    "id": "L-goldbach-dual-a",
                    "module": "Conjectures.Goldbach.DualA",
                    "file": "lean/Conjectures/Goldbach/DualA.lean",
                    "statement": parent_stmt,
                    "imports": [],
                    "points": 5000,
                }
            ],
            b"test-secret-legacy-asm",
            slug="goldbach",
        )

        # Register a legacy cut and prove both children directly in legacy Desk verdicts
        cut_mod = "Conjectures.Cuts.Cut" + "a" * 24
        cut_run = 1795872811796348
        cut_sha = hashlib.sha256(b"cut source").hexdigest()
        with desk_obj.transaction(write=True) as conn:
            ensure_verdicts_table(conn, desk_obj.db_path)
            conn.execute(
                "INSERT INTO verdicts VALUES (?, 1, ?)",
                (
                    cut_run,
                    json.dumps(
                        {
                            "lemma_id": "L-goldbach-dual-a",
                            "verdict": "ACCEPTED",
                            "kind": "cut",
                            "module": cut_mod,
                            "run_id": cut_run,
                            "manifest": {
                                "rests_on": [{"module": cut_mod, "sha256": cut_sha}],
                                "children": [child1_stmt, child2_stmt],
                            },
                        }
                    ).encode("utf-8"),
                ),
            )
            kids = []
            for idx, cstmt in enumerate([child1_stmt, child2_stmt]):
                ckey = red_mod.digest("goldbach\n" + cstmt)[:24]
                cid = f"L-goldbach-cut-{ckey}"
                cmod = f"Conjectures.Cuts.Task{ckey}"
                desc = {
                    "id": cid,
                    "module": cmod,
                    "file": f"lean/Conjectures/Cuts/Task{ckey}.lean",
                    "statement": cstmt,
                    "imports": [],
                    "parallel": True,
                }
                conn.execute("INSERT INTO cut_tasks(id, descriptor) VALUES (?, ?)", (cid, json.dumps(desc)))
                kids.append((cid, cmod))
            conn.execute(
                "INSERT INTO reductions(run, parent, module, state, reason) VALUES (?, ?, ?, 'live', NULL)",
                (cut_run, "L-goldbach-dual-a", cut_mod),
            )
            for idx, (cid, cmod) in enumerate(kids):
                conn.execute("INSERT INTO cut_premises(run, position, child) VALUES (?, ?, ?)", (cut_run, idx, cid))
                csha = hashlib.sha256(f"child-{idx}".encode()).hexdigest()
                crun = cut_run + 100 + idx
                conn.execute(
                    "INSERT INTO verdicts VALUES (?, 1, ?)",
                    (
                        crun,
                        json.dumps(
                            {
                                "lemma_id": cid,
                                "verdict": "ACCEPTED",
                                "kind": "prove",
                                "module": cmod,
                                "run_id": crun,
                                "manifest": {"rests_on": [{"module": cmod, "sha256": csha}]},
                            }
                        ).encode("utf-8"),
                    ),
                )

        class _FakeBoardCache:
            def invalidate_claim_counts(self, _d: Any) -> None:
                pass

        class _FakeAppView:
            def __init__(self, d: Any) -> None:
                self.DESKS = {"goldbach": d}
                self.BOARD_CACHE = _FakeBoardCache()
                self.invalidated = 0

            def invalidate_desk_cache(self, _d: Any, verdicts: bool = False) -> None:
                self.invalidated += 1

        app_view = _FakeAppView(desk_obj)
        self.cp.app_view = app_view

        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            queued = cp_bridge.enqueue_ready_legacy_assemblies(app_view, self.store)
            self.assertEqual(len(queued), 1)
            # Second scan is strictly idempotent
            self.assertEqual(cp_bridge.enqueue_ready_legacy_assemblies(app_view, self.store), [])

            asm_job_id = queued[0]
            self.assertEqual(self.cp.ci_v4_dispatcher.dispatch_pending_once(), 1)
            pushed_meta, _ = self.fake_client.submitted[-1]
            self.assertEqual(pushed_meta["job_id"], asm_job_id)
            self.assertEqual(pushed_meta["submitter"], "goldbach-assembly")
            self.assertEqual(pushed_meta["tier"], "grh")
            self.assertTrue(pushed_meta["module"].startswith("Conjectures.Cuts.Assembly"))

            # Simulate CI v4 ACCEPTED webhook -> completes legacy reduction via reductions.complete()
            h_acc = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {"event_id": "evt-legacy-asm-acc", "event_type": "completed", "job_id": asm_job_id, "verdict": "accepted"},
            )
            self.assertEqual(h_acc.status, 200, h_acc.resp_body)
            self.assertEqual(self.store.get_task("L-goldbach-dual-a")["status"], "proved")
            with desk_obj.transaction(write=False) as conn:
                asm_row = conn.execute(
                    "SELECT gap, run FROM assembled_proofs WHERE gap='L-goldbach-dual-a'"
                ).fetchone()
                self.assertIsNotNone(asm_row)
                self.assertEqual(asm_row["run"], cut_run)
                red_row = conn.execute("SELECT state FROM reductions WHERE run=?", (cut_run,)).fetchone()
                self.assertEqual(red_row["state"], "completed")
                self.assertIn("L-goldbach-dual-a", desk_obj.resolved_gaps(conn))

    def test_assembly_lock_blocks_parent_and_exclusive_subtasks_until_done(self) -> None:
        import desk as desk_mod
        import reductions as red_mod
        from web.control_plane import bridge as cp_bridge

        desk_db = Path(self._tmp.name) / "verdicts-lock.sqlite3"
        static_gaps = [
            {
                "id": "L-goldbach-dual-a",
                "title": "Dual A",
                "status": "open",
                "module": "Conjectures.Goldbach.DualA",
                "file": "lean/Conjectures/Goldbach/DualA.lean",
                "statement": "1 + 1 = 2",
                "imports": ["Mathlib"],
                "points": 5000,
                "role": "lemma",
                "difficulty": "high",
            },
            {
                "id": "L-goldbach-dual-b",
                "title": "Dual B",
                "status": "open",
                "module": "Conjectures.Goldbach.DualB",
                "file": "lean/Conjectures/Goldbach/DualB.lean",
                "statement": "2 + 2 = 4",
                "imports": ["Mathlib"],
                "points": 100,
                "role": "lemma",
                "difficulty": "low",
            },
        ]
        desk_obj = desk_mod.Desk(desk_db, static_gaps, b"secret-lock", slug="goldbach")
        child_exclusive = "L-goldbach-cut-333333333333333333333333"
        child_shared = "L-goldbach-cut-444444444444444444444444"
        with desk_obj.transaction(write=True) as conn:
            for cid, cmod in (
                (child_exclusive, "Conjectures.Cuts.Task333333333333333333333333"),
                (child_shared, "Conjectures.Cuts.Task444444444444444444444444"),
            ):
                desc = {
                    "id": cid,
                    "title": cid,
                    "status": "open",
                    "module": cmod,
                    "file": f"lean/{cmod.replace('.', '/')}.lean",
                    "statement": "1 = 1",
                    "imports": ["Mathlib"],
                    "points": 4800,
                    "role": "lemma",
                }
                conn.execute("INSERT INTO cut_tasks(id, descriptor) VALUES(?, ?)", (cid, json.dumps(desc)))
            # Reduction 1 under Dual A has exclusive child + shared child
            conn.execute(
                "INSERT INTO reductions(run, parent, module, state, reason) VALUES(1001, 'L-goldbach-dual-a', 'Conjectures.Cuts.Cutaaaa', 'live', NULL)"
            )
            conn.execute("INSERT INTO cut_premises(run, child, position) VALUES(1001, ?, 0)", (child_exclusive,))
            conn.execute("INSERT INTO cut_premises(run, child, position) VALUES(1001, ?, 1)", (child_shared,))
            # Reduction 2 under Dual B (not assembling) also uses child_shared
            conn.execute(
                "INSERT INTO reductions(run, parent, module, state, reason) VALUES(1002, 'L-goldbach-dual-b', 'Conjectures.Cuts.Cutbbbb', 'live', NULL)"
            )
            conn.execute("INSERT INTO cut_premises(run, child, position) VALUES(1002, ?, 0)", (child_shared,))

        class _FakeAppView:
            def __init__(self, d: Any) -> None:
                self.DESKS = {"goldbach": d}

        app_view = _FakeAppView(desk_obj)
        self.cp.app_view = app_view
        cp_bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", desk_obj, child_exclusive)
        cp_bridge.ensure_legacy_cut_task_seeded(self.store, "goldbach", desk_obj, child_shared)
        # Ensure depth > 0 exists in platform.sqlite3 so native_assembly_locked_tasks SQL is also exercised
        with self.store._tx():
            self.store._conn.execute("UPDATE tasks SET depth = 1 WHERE id IN (?, ?)", (child_exclusive, child_shared))
            self.store._conn.execute(
                "INSERT INTO reductions(id, desk, parent_id, submission_id, module, file, decl_name, state, created_at) "
                "VALUES('red_native_1', 'goldbach', 'L-goldbach-dual-a', 'sub_seed', 'Conjectures.Cuts.Cutnative1', 'lean/Conjectures/Cuts/Cutnative1.lean', 'Conjectures.Cuts.Cutnative1', 'live', 1)"
            )
            self.store._conn.execute(
                "INSERT INTO reduction_premises(reduction_id, position, child_task_id) VALUES('red_native_1', 0, ?)",
                (child_exclusive,),
            )

        with patch.dict(os.environ, {"GOLDBACH_CI_DISPATCH_MODE": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            asm_job_id = self.store.enqueue_legacy_assembly_job(
                desk="goldbach",
                parent_id="L-goldbach-dual-a",
                legacy_run=1001,
                plan_hash="e" * 64,
                module="Conjectures.Cuts.Assembly" + "e" * 24,
                entry_file="lean/Conjectures/Cuts/Assembly" + "e" * 24 + ".lean",
                statement="1 + 1 = 2",
                statement_sha256=red_mod.digest("1 + 1 = 2"),
                cut_module="Conjectures.Cuts.Cutaaaa",
                premises=[],
                imports=["Conjectures.Cuts.Cutaaaa"],
                source="import Mathlib\n",
            )
            self.assertIsNotNone(asm_job_id)

            # 1. Parent Dual A and its exclusive subtask are locked; Dual B and shared subtask remain open!
            lock_parent = self.cp.assembly_lock_info("goldbach", "L-goldbach-dual-a")
            self.assertIsNotNone(lock_parent)
            self.assertEqual(lock_parent["assembling_parent"], "L-goldbach-dual-a")

            lock_excl = self.cp.assembly_lock_info("goldbach", child_exclusive)
            self.assertIsNotNone(lock_excl)
            self.assertEqual(lock_excl["assembling_parent"], "L-goldbach-dual-a")

            self.assertIsNone(self.cp.assembly_lock_info("goldbach", "L-goldbach-dual-b"))
            self.assertIsNone(self.cp.assembly_lock_info("goldbach", child_shared))

            # 2. HTTP POST /api/v1/submissions rejects both parent and exclusive subtask with 409 task_assembling
            for tid, path_f, mod_name in (
                ("L-goldbach-dual-a", "lean/Conjectures/Goldbach/DualA.lean", "Conjectures.Goldbach.DualA"),
                (child_exclusive, "lean/Conjectures/Cuts/Task333333333333333333333333.lean", "Conjectures.Cuts.Task333333333333333333333333"),
            ):
                payload = json.dumps(
                    {
                        "task_id": tid,
                        "kind": "prove",
                        "files": [{"path": path_f, "content": f"import Mathlib\ntheorem {mod_name} : 1 = 1 := rfl\n"}],
                    }
                ).encode("utf-8")
                h = _FakeHandler(
                    "POST",
                    "/api/v1/submissions",
                    body=payload,
                    headers={"Authorization": f"Bearer {self.submitter_tok['token']}", "Content-Type": "application/json"},
                )
                self.cp.handle_request(h, "POST")
                self.assertEqual(h.status, 409, h.resp_body)
                self.assertEqual(h.json().get("error"), "task_assembling")

            # 3. Once the assembly job terminates (e.g. failed/rejected), the lock releases automatically
            with self.store._tx():
                self.store._conn.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (asm_job_id,))
            self.assertIsNone(self.cp.assembly_lock_info("goldbach", "L-goldbach-dual-a"))
            self.assertIsNone(self.cp.assembly_lock_info("goldbach", child_exclusive))

    def test_verify_and_assembly_forward_statement_imports_to_ci_v4(self) -> None:
        """Issue #80: tasks declaring verified statement imports must forward statement_imports to CI v4."""
        env = {
            "GOLDBACH_CI_DISPATCH_MODE": "v4",
            "GOLDBACH_CI_V4_URL": "http://127.0.0.1:8780",
            "GOLDBACH_CI_V4_TOKEN": self.token,
        }
        with patch.dict(os.environ, env):
            self.store.create_tasks(
                desk="goldbach",
                items=[
                    {
                        "id": "L-goldbach-with-ctx",
                        "module": "Conjectures.Goldbach.WithCtx",
                        "statement": "3 + 3 = 6",
                        "imports": ["Conjectures.Goldbach.InMain"],
                        "plain_statement": {"zh": "带依赖题面", "en": "Contextual statement"},
                    }
                ],
                actor=self.store.authenticate_token(self.admin["token"]),
                skip_lean_check=True,
            )
            sub_res = self.store.create_submission(
                task_id="L-goldbach-with-ctx",
                kind="prove",
                files={
                    "lean/Conjectures/Goldbach/WithCtx.lean": (
                        b"import Mathlib\nimport Conjectures.Goldbach.InMain\n"
                        b"theorem Conjectures.Goldbach.WithCtx : 3 + 3 = 6 := rfl\n"
                    )
                },
                actor=self.alice,
            )
            self.assertTrue(sub_res.get("job_id"))
            dispatcher = ci_v4.CiV4Dispatcher(self.store, client=self.fake_client, public_origin="https://www.goldbach.tech")
            self.assertGreaterEqual(dispatcher.dispatch_pending_once(), 1)
            verify_metas = [m for m, _ in self.fake_client.submitted if m.get("task_id") == "L-goldbach-with-ctx"]
            self.assertEqual(len(verify_metas), 1)
            self.assertEqual(verify_metas[0].get("statement_imports"), ["Conjectures.Goldbach.InMain"])

            # Also check legacy assembly forwarding preserves parent's statement_imports (distinct from proof imports)
            asm_job_id = self.store.enqueue_legacy_assembly_job(
                desk="goldbach",
                parent_id="L-goldbach-with-ctx",
                legacy_run=999,
                plan_hash="abc123def4567890",
                module="Conjectures.Cuts.Assembly" + "a" * 24,
                entry_file="lean/Conjectures/Cuts/Assembly" + "a" * 24 + ".lean",
                statement="3 + 3 = 6",
                statement_sha256=policy.sha256_text("3 + 3 = 6"),
                cut_module="Conjectures.Cuts.Cut9999",
                premises=[],
                imports=["Conjectures.Cuts.Cut9999"],
                source="import Mathlib\n",
            )
            self.assertIsNotNone(asm_job_id)
            self.assertGreaterEqual(dispatcher.dispatch_pending_once(), 1)
            asm_metas = [m for m, _ in self.fake_client.submitted if m.get("job_id") == asm_job_id]
            self.assertEqual(len(asm_metas), 1)
            self.assertEqual(asm_metas[0].get("statement_imports"), ["Conjectures.Goldbach.InMain"])

    def test_cancel_remote_async_retries_transient_connection_reset(self) -> None:
        attempts = 0
        done = []

        class _FlakyCancelClient(_FakeCiV4Client):
            def cancel_job(self, job_id: str, reason: str = "cancelled"):
                nonlocal attempts
                attempts += 1
                if attempts <= 2:
                    raise ConnectionResetError(104, "Connection reset by peer")
                done.append((job_id, reason))
                return 200, {"job_id": job_id, "cancelled": True}

        flaky = _FlakyCancelClient(token=self.token)
        dispatcher = ci_v4.CiV4Dispatcher(
            self.store,
            client=flaky,
            cancel_retry_delays=(0.0, 0.01, 0.01, 0.01),
        )
        dispatcher.cancel_remote_async("job_retry_cancel_1", reason="cancelled_by_user")
        deadline = time.monotonic() + 2.0
        while not done and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(attempts, 3)
        self.assertEqual(done, [("job_retry_cancel_1", "cancelled_by_user")])

    def test_cancel_during_dispatch_triggers_remote_cancel(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_BACKEND": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            sub_res = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
            )
            sub_id = sub_res["submission_id"]
            job_id = sub_res["job_id"]
            store_ref = self.store
            alice_ref = self.alice

            class _CancelMidSubmitClient(_FakeCiV4Client):
                def submit_job(self, meta: dict, bundle_tar_gz: bytes | None = None):
                    # Simulate user cancelling submission while submit_job() is in flight
                    store_ref.cancel_submission(sub_id, actor=alice_ref)
                    return super().submit_job(meta, bundle_tar_gz)

            racy_client = _CancelMidSubmitClient(token=self.token)
            dispatcher = ci_v4.CiV4Dispatcher(
                self.store,
                client=racy_client,
                cancel_retry_delays=(0.0, 0.01),
            )
            self.assertEqual(dispatcher.dispatch_pending_once(), 1)
            deadline = time.monotonic() + 2.0
            while not racy_client.cancelled and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(racy_client.cancelled, [(job_id, "cancelled_by_user")])

    def test_running_webhook_for_cancelled_job_triggers_self_heal_remote_cancel(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_BACKEND": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            sub_res = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
            )
            sub_id = sub_res["submission_id"]
            job_id = sub_res["job_id"]
            self.cp.ci_v4_dispatcher.dispatch_pending_once()
            # Cancel locally on Desk (simulating dropped remote cancel before CI Master started it)
            self.store.cancel_submission(sub_id, actor=self.alice)
            self.fake_client.cancelled.clear()

            # CI Master leases job and posts a `running` webhook callback
            payload = {
                "event_id": "evt-self-heal-1",
                "event_type": "running",
                "job_id": job_id,
                "phase": "compiling",
                "worker_id": "side3-grh-2",
            }
            h = self._post_v4_webhook("/api/v1/ci-v4/events", payload)
            self.assertEqual(h.status, 200, h.resp_body)
            resp = h.json()
            self.assertTrue(resp.get("ignored"))
            self.assertTrue(resp.get("needs_remote_cancel"))
            deadline = time.monotonic() + 2.0
            while not self.fake_client.cancelled and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.fake_client.cancelled, [(job_id, "cancelled_by_user")])

    def test_admin_cancel_webhook_propagates_diagnostic_and_phase_detail_fallback(self) -> None:
        with patch.dict(os.environ, {"GOLDBACH_CI_BACKEND": "v4", "GOLDBACH_CI_V4_TOKEN": self.token}):
            sub_res = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := rfl\n"},
                actor=self.alice,
            )
            sub_id = sub_res["submission_id"]
            job_id = sub_res["job_id"]
            self.cp.ci_v4_dispatcher.dispatch_pending_once()

            guidance = "管理员取消：未优化超大证明，请改用 decide +kernel 并压缩依赖深度后重试。"
            h = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {
                    "event_id": "evt-admin-cancel-guidance-1",
                    "event_type": "cancelled",
                    "job_id": job_id,
                    "phase": "cancelled",
                    "phase_detail": guidance,
                    "diagnostic": guidance,
                },
            )
            self.assertEqual(h.status, 200, h.resp_body)
            sub = self.store.get_submission(sub_id, viewer=self.alice)
            self.assertEqual(sub["state"], "cancelled")
            self.assertEqual(sub["diagnostic"], guidance)

            # Fallback when only phase_detail is populated
            sub_res2 = self.store.create_submission(
                task_id="L-goldbach-dual-a",
                kind="prove",
                files={"lean/Conjectures/Goldbach/DualA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.DualA : 1 + 1 = 2 := by decide\n"},
                actor=self.alice,
            )
            sub_id2 = sub_res2["submission_id"]
            job_id2 = sub_res2["job_id"]
            self.cp.ci_v4_dispatcher.dispatch_pending_once()

            fallback_msg = "cancelled by admin: phase_detail fallback"
            h2 = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {
                    "event_id": "evt-admin-cancel-guidance-2",
                    "event_type": "cancelled",
                    "job_id": job_id2,
                    "phase": "cancelled",
                    "phase_detail": fallback_msg,
                    "diagnostic": "",
                },
            )
            self.assertEqual(h2.status, 200, h2.resp_body)
            sub2 = self.store.get_submission(sub_id2, viewer=self.alice)
            self.assertEqual(sub2["state"], "cancelled")
            self.assertEqual(sub2["diagnostic"], fallback_msg)


class TestCiV4StaleJobReconciler(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "state"
        self.token = "test-ci-v4-reconcile-token-123456"
        self.store = PlatformStore(self.state_dir, baseline_verified_imports={"Conjectures.Goldbach.InMain": "a" * 64})
        self.fake_client = _FakeCiV4Client(token=self.token)
        self.cp = ControlPlane(
            self.store,
            public_origin="https://staging.goldbach.tech",
            ci_v4_client=self.fake_client,
            start_ci_v4_dispatcher=False,
        )
        self.admin_tok = self.store.issue_token(
            handle="admin", scopes=["admin", "publish", "submit", "worker"], issued_by="bootstrap"
        )
        self.alice_tok = self.store.issue_token(handle="alice", scopes=["submit", "publish"], issued_by="admin")
        self.admin = self.store.authenticate_token(self.admin_tok["token"])
        self.alice = self.store.authenticate_token(self.alice_tok["token"])
        self.store.create_tasks(
            desk="goldbach",
            items=[
                {
                    "id": "L-goldbach-rec-a",
                    "module": "Conjectures.Goldbach.RecA",
                    "statement": "1 + 1 = 2",
                    "plain_statement": {"zh": "A", "en": "A"},
                },
                {
                    "id": "L-goldbach-rec-b",
                    "module": "Conjectures.Goldbach.RecB",
                    "statement": "2 + 2 = 4",
                    "plain_statement": {"zh": "B", "en": "B"},
                },
            ],
            actor=self.admin,
            skip_lean_check=True,
        )

    def tearDown(self) -> None:
        self.cp.close()
        self._tmp.cleanup()

    def _age_dispatched(self, job_id: str, age_seconds: int) -> None:
        ts = int(time.time()) - age_seconds
        with self.store._tx():
            self.store._conn.execute(
                "UPDATE jobs SET created_at = ?, ci_v4_dispatched_at = ? WHERE id = ?",
                (ts, ts, job_id),
            )

    def test_get_job_client_request_shape(self) -> None:
        client = ci_v4.CiV4Client(base_url="https://ci.example/", token="secret-tok")
        with patch.object(client, "_open", return_value=(200, {"job_id": "job_1", "status": "accepted"})) as opened:
            status, doc = client.get_job("job_1__s0")
            self.assertEqual(status, 200)
            self.assertEqual(doc["status"], "accepted")
            req = opened.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.full_url, "https://ci.example/ci/v4/jobs/job_1__s0")
            self.assertEqual(req.get_header("Authorization"), "Bearer secret-tok")

    def test_reconcile_skips_fresh_jobs_and_converges_stale_accepted_with_archive(self) -> None:
        sub_res = self.store.create_submission(
            task_id="L-goldbach-rec-a",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecA : 1 + 1 = 2 := rfl\n"},
            actor=self.alice,
        )
        job_id = sub_res["job_id"]
        sub_id = sub_res["submission_id"]
        self.cp.ci_v4_dispatcher.dispatch_pending_once()

        # Fresh job (< 30 min) must not be polled.
        stats_fresh = self.cp.ci_v4_dispatcher.reconcile_stale_once(stale_after_s=1800)
        self.assertEqual(stats_fresh["checked"], 0)
        self.assertEqual(self.fake_client.queried_jobs, [])

        # Age beyond 30 min; CI Master already accepted and archived the proof.
        self._age_dispatched(job_id, 2400)
        commit_sha = "b" * 40
        self.fake_client.remote_jobs[job_id] = {
            "job_id": job_id,
            "module": "Conjectures.Goldbach.RecA",
            "status": "accepted",
            "verdict": "accepted",
            "worker_id": "grh-6",
            "attempt": 1,
            "finished_at": "2026-12-14T12:00:00Z",
            "diagnostic": "",
            "manifest": {"module": "Conjectures.Goldbach.RecA", "axioms": []},
            "metrics": {"total_ms": 4321},
            "archive_status": "archived",
            "archive_commit_sha": commit_sha,
            "archive_pr_url": "https://github.com/org/repo/pull/42",
        }
        stats = self.cp.ci_v4_dispatcher.reconcile_stale_once(stale_after_s=1800)
        self.assertEqual(stats["checked"], 1)
        self.assertEqual(stats["reconciled"], 1)
        self.assertEqual(stats["archived"], 1)

        task = self.store.get_task("L-goldbach-rec-a")
        self.assertEqual(task["status"], "proved")
        sub = self.store.get_submission(sub_id, viewer=self.alice)
        self.assertEqual(sub["state"], "accepted")
        with self.store._lock:
            vp = self.store._conn.execute(
                "SELECT archived_commit_sha, archived_pr_url FROM verified_proofs WHERE module = ?",
                ("Conjectures.Goldbach.RecA",),
            ).fetchone()
        self.assertIsNotNone(vp)
        self.assertEqual(vp["archived_commit_sha"], commit_sha)
        self.assertEqual(vp["archived_pr_url"], "https://github.com/org/repo/pull/42")

        # Repeat pass must be a clean no-op.
        self.fake_client.queried_jobs.clear()
        stats2 = self.cp.ci_v4_dispatcher.reconcile_stale_once(stale_after_s=1800)
        self.assertEqual(stats2["checked"], 0)
        self.assertEqual(self.fake_client.queried_jobs, [])

    def test_reconcile_rejected_and_cancelled_jobs(self) -> None:
        sub1 = self.store.create_submission(
            task_id="L-goldbach-rec-a",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecA : 1 + 1 = 2 := by decide\n"},
            actor=self.alice,
        )
        sub2 = self.store.create_submission(
            task_id="L-goldbach-rec-b",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecB.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecB : 2 + 2 = 4 := rfl\n"},
            actor=self.alice,
        )
        self.cp.ci_v4_dispatcher.dispatch_pending_once()
        self._age_dispatched(sub1["job_id"], 3000)
        self._age_dispatched(sub2["job_id"], 2900)

        self.fake_client.remote_jobs[sub1["job_id"]] = {
            "job_id": sub1["job_id"],
            "status": "rejected",
            "verdict": "rejected",
            "error_code": "compile_error",
            "diagnostic": "unsolved goals",
            "worker_id": "grh-2",
            "attempt": 1,
            "finished_at": "2026-12-14T12:05:00Z",
        }
        self.fake_client.remote_jobs[sub2["job_id"]] = {
            "job_id": sub2["job_id"],
            "status": "cancelled",
            "phase_detail": "cancelled by operator",
            "attempt": 1,
            "finished_at": "2026-12-14T12:06:00Z",
        }

        stats = self.cp.ci_v4_dispatcher.reconcile_stale_once(stale_after_s=1800)
        self.assertEqual(stats["reconciled"], 2)
        s1 = self.store.get_submission(sub1["submission_id"], viewer=self.alice)
        self.assertEqual(s1["state"], "rejected")
        self.assertIn("[compile_error]", s1["diagnostic"])
        self.assertIn("unsolved goals", s1["diagnostic"])
        s2 = self.store.get_submission(sub2["submission_id"], viewer=self.alice)
        self.assertEqual(s2["state"], "cancelled")
        self.assertEqual(s2["diagnostic"], "cancelled by operator")

    def test_reconcile_multi_statement_check_statement_publishes_only_missing_children(self) -> None:
        pub = self.store.create_tasks(
            desk="goldbach",
            items=[
                {
                    "id": "L-goldbach-rec-cs-1",
                    "module": "Conjectures.Goldbach.RecCs1",
                    "statement": "3 + 3 = 6",
                    "plain_statement": {"zh": "CS1", "en": "CS1"},
                },
                {
                    "id": "L-goldbach-rec-cs-2",
                    "module": "Conjectures.Goldbach.RecCs2",
                    "statement": "4 + 4 = 8",
                    "plain_statement": {"zh": "CS2", "en": "CS2"},
                },
            ],
            actor=self.alice,
            skip_lean_check=False,
        )
        job_id = pub["job_id"]
        self.cp.ci_v4_dispatcher.dispatch_pending_once()
        # Simulate child 0 already reported via normal webhook; child 1 webhook dropped.
        self.store.apply_ci_v4_event({
            "event_id": "evt-cs-child-0",
            "event_type": "completed",
            "job_id": f"{job_id}__s0",
            "verdict": "accepted",
            "status": "accepted",
            "worker_id": "stmt-1",
        })
        self._age_dispatched(job_id, 2400)
        self.fake_client.remote_jobs[f"{job_id}__s1"] = {
            "job_id": f"{job_id}__s1",
            "status": "accepted",
            "verdict": "accepted",
            "worker_id": "stmt-1",
            "attempt": 1,
            "finished_at": "2026-12-14T12:10:00Z",
        }

        stats = self.cp.ci_v4_dispatcher.reconcile_stale_once(stale_after_s=1800)
        self.assertEqual(self.fake_client.queried_jobs, [f"{job_id}__s1"])
        self.assertEqual(stats["reconciled"], 1)
        self.assertTrue(self.store.task_exists("L-goldbach-rec-cs-1"))
        self.assertTrue(self.store.task_exists("L-goldbach-rec-cs-2"))
        job = self.store.get_job(job_id, viewer=self.admin)
        self.assertEqual(job["state"], "completed")
        self.assertEqual(job["stage"], "accepted")

    def test_reconcile_active_job_uses_cooldown_and_syncs_running_phase(self) -> None:
        sub1 = self.store.create_submission(
            task_id="L-goldbach-rec-a",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecA : 1 + 1 = 2 := rfl\n"},
            actor=self.alice,
        )
        sub2 = self.store.create_submission(
            task_id="L-goldbach-rec-b",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecB.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecB : 2 + 2 = 4 := rfl\n"},
            actor=self.alice,
        )
        self.cp.ci_v4_dispatcher.dispatch_pending_once()
        self._age_dispatched(sub1["job_id"], 3600)
        self._age_dispatched(sub2["job_id"], 3000)

        self.fake_client.remote_jobs[sub1["job_id"]] = {
            "job_id": sub1["job_id"],
            "status": "running",
            "phase": "compiling",
            "worker_id": "grh-1",
            "attempt": 1,
        }
        self.fake_client.remote_jobs[sub2["job_id"]] = {
            "job_id": sub2["job_id"],
            "status": "rejected",
            "verdict": "rejected",
            "diagnostic": "type mismatch",
            "attempt": 1,
            "finished_at": "2026-12-14T12:12:00Z",
        }

        # With limit=1, pass 1 checks sub1 (still running -> progress synced + cooldown set).
        stats1 = self.cp.ci_v4_dispatcher.reconcile_stale_once(limit=1, stale_after_s=1800)
        self.assertEqual(stats1["still_active"], 1)
        self.assertEqual(stats1["progressed"], 1)
        j1 = self.store.get_job(sub1["job_id"], viewer=self.admin)
        self.assertEqual(j1["state"], "running")
        self.assertEqual(j1["stage"], "compiling")

        # Pass 2 skips sub1 on cooldown and converges sub2 without starvation!
        self.fake_client.queried_jobs.clear()
        stats2 = self.cp.ci_v4_dispatcher.reconcile_stale_once(limit=1, stale_after_s=1800)
        self.assertEqual(self.fake_client.queried_jobs, [sub2["job_id"]])
        self.assertEqual(stats2["reconciled"], 1)
        self.assertEqual(self.store.get_submission(sub2["submission_id"], viewer=self.alice)["state"], "rejected")

    def test_reconcile_404_missing_job_waits_for_threshold_and_transient_error_is_safe(self) -> None:
        sub1 = self.store.create_submission(
            task_id="L-goldbach-rec-a",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecA : 1 + 1 = 2 := rfl\n"},
            actor=self.alice,
        )
        sub2 = self.store.create_submission(
            task_id="L-goldbach-rec-b",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecB.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecB : 2 + 2 = 4 := rfl\n"},
            actor=self.alice,
        )
        self.cp.ci_v4_dispatcher.dispatch_pending_once()
        # sub1: 404 on remote, aged 40 min (< 7200s missing threshold) -> should NOT fail yet.
        self._age_dispatched(sub1["job_id"], 2400)
        # sub2: transient 503 error (newer than sub1 so pass 1 visits both sub1 then sub2) -> should NOT fail.
        self._age_dispatched(sub2["job_id"], 2100)
        self.fake_client.remote_jobs[sub2["job_id"]] = ci_v4.CiV4HttpError(503, {"error": "unavailable"})

        stats1 = self.cp.ci_v4_dispatcher.reconcile_stale_once(
            stale_after_s=1800, missing_after_s=7200, respect_cooldown=False
        )
        self.assertEqual(stats1["missing"], 0)
        self.assertEqual(stats1["errors"], 1)
        self.assertEqual(self.store.get_job(sub1["job_id"], viewer=self.admin)["state"], "queued")
        self.assertEqual(self.store.get_job(sub2["job_id"], viewer=self.admin)["state"], "queued")

        # Now age sub1 past missing_after_s (7200s) -> closes cleanly as error/ci_job_not_found.
        self._age_dispatched(sub1["job_id"], 7500)
        stats2 = self.cp.ci_v4_dispatcher.reconcile_stale_once(
            stale_after_s=1800, missing_after_s=7200, respect_cooldown=False
        )
        self.assertEqual(stats2["missing"], 1)
        self.assertEqual(stats2["reconciled"], 1)
        j1 = self.store.get_job(sub1["job_id"], viewer=self.admin)
        self.assertEqual(j1["state"], "failed")
        self.assertEqual(j1["stage"], "error")
        self.assertIn("ci_job_not_found", j1["result"]["diagnostic"])
        # sub2 still untouched after transient 503.
        self.assertEqual(self.store.get_job(sub2["job_id"], viewer=self.admin)["state"], "queued")

    def test_reconcile_superseded_accepted_does_not_overwrite_canonical_proof(self) -> None:
        bob_tok = self.store.issue_token(handle="bob", scopes=["submit"], issued_by="admin")
        bob = self.store.authenticate_token(bob_tok["token"])

        sub_alice = self.store.create_submission(
            task_id="L-goldbach-rec-a",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecA : 1 + 1 = 2 := rfl\n"},
            actor=self.alice,
        )
        sub_bob = self.store.create_submission(
            task_id="L-goldbach-rec-a",
            kind="prove",
            files={"lean/Conjectures/Goldbach/RecA.lean": b"import Mathlib\ntheorem Conjectures.Goldbach.RecA : 1 + 1 = 2 := by decide\n"},
            actor=bob,
        )
        self.cp.ci_v4_dispatcher.dispatch_pending_once()

        # Alice wins normally via webhook first.
        self.store.apply_ci_v4_event({
            "event_id": "evt-alice-wins",
            "event_type": "completed",
            "job_id": sub_alice["job_id"],
            "verdict": "accepted",
            "status": "accepted",
            "worker_id": "grh-1",
            "attempt": 1,
        })
        self.assertEqual(self.store.get_task("L-goldbach-rec-a")["canonical_submission_id"], sub_alice["submission_id"])

        # Bob's webhook dropped; reconciler sees accepted + archive_status=conflict.
        self._age_dispatched(sub_bob["job_id"], 2400)
        self.fake_client.remote_jobs[sub_bob["job_id"]] = {
            "job_id": sub_bob["job_id"],
            "module": "Conjectures.Goldbach.RecA",
            "status": "accepted",
            "verdict": "accepted",
            "worker_id": "grh-2",
            "attempt": 1,
            "finished_at": "2026-12-14T12:15:00Z",
            "archive_status": "conflict",
        }
        stats = self.cp.ci_v4_dispatcher.reconcile_stale_once(stale_after_s=1800)
        self.assertEqual(stats["reconciled"], 1)
        self.assertEqual(stats["archived"], 0)
        # Canonical proof stays Alice; Bob is cleanly closed as superseded.
        self.assertEqual(self.store.get_task("L-goldbach-rec-a")["canonical_submission_id"], sub_alice["submission_id"])
        self.assertEqual(self.store.get_submission(sub_bob["submission_id"], viewer=bob)["state"], "superseded")
        self.assertEqual(self.store.get_job(sub_bob["job_id"], viewer=self.admin)["state"], "completed")
        self.assertEqual(self.store.get_job(sub_bob["job_id"], viewer=self.admin)["stage"], "superseded")


if __name__ == "__main__":
    unittest.main()
