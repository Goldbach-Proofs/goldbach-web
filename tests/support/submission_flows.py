"""Submission scenarios shared by the original desk and both migrated backends."""
from __future__ import annotations

import gzip
import hashlib
import json


class SubmissionFlows:
    def verify_native_proof(self) -> None:
        cp = self.rt.current_app.CONTROL_PLANE
        submitter = cp.store.issue_token("alice", ["submit", "publish"], label="test-submitter")
        worker_tok = cp.store.issue_token("ci-worker", ["worker"], label="test-worker")

        # Pick an open seed task from the original fixture catalogue (requires Bearer auth)
        st, _, _ = self._req("GET", "/api/v1/tasks?desk=goldbach&status=open&limit=1")
        self.assertEqual(st, 401)
        st, _, raw = self._req(
            "GET",
            "/api/v1/tasks?desk=goldbach&status=open&limit=1",
            headers={"Authorization": f"Bearer {submitter['token']}"},
        )
        self.assertEqual(st, 200)
        tasks = json.loads(raw)["tasks"]
        self.assertTrue(tasks, "expected at least one open seed task")
        task = tasks[0]
        task_id = task["id"]
        stmt = task["statement"]

        # Submit proof via /api/v1/submissions
        proof_src = f"theorem solved_demo : {stmt} := by sorry_free_proof\n"
        payload = json.dumps({
            "task_id": task_id,
            "kind": "prove",
            "model": "test-model",
            "harness": "direct",
            "entry_file": task["file"],
            "source": proof_src,
        }).encode("utf-8")
        st, _, raw = self._req(
            "POST",
            "/api/v1/submissions",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {submitter['token']}",
            },
            body=payload,
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        sub = json.loads(raw)

        # Legacy /api/v1/worker/* pull-worker endpoints are retired (404)
        worker_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {worker_tok['token']}",
        }
        st, _, _ = self._req(
            "POST",
            "/api/v1/worker/lease",
            headers=worker_headers,
            body=json.dumps({"worker_id": "test-worker-1", "capabilities": ["standard"]}).encode("utf-8"),
        )
        self.assertEqual(st, 404)

        job_id = sub["job_id"]
        st, _, raw = self._post_v4_webhook(
            "/api/v1/ci-v4/events",
            {
                "event_type": "running",
                "job_id": job_id,
                "phase": "compiling",
                "worker_id": "std-1",
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        st, _, raw = self._post_v4_webhook(
            "/api/v1/ci-v4/events",
            {
                "event_type": "completed",
                "job_id": job_id,
                "verdict": "accepted",
                "worker_id": "std-1",
                "manifest": {
                    "engine": "elastic-ci-test",
                    "module": task["module"],
                    "kind": "prove",
                },
                "diagnostic": "",
                "metrics": {"total_ms": 15},
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # 1) task status is proved
        st, _, raw = self._req("GET", f"/api/v1/tasks/{task_id}")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["status"], "proved")

        # 2) /verified-imports.json preserves snapshot AND includes the newly proved module
        st, _, raw = self._req("GET", "/verified-imports.json")
        self.assertEqual(st, 200)
        vi = json.loads(raw)
        self.assertEqual(vi.get(self.seed_mod), self.seed_sha)
        self.assertIn(task["module"], vi)
        self.assertEqual(vi[task["module"]], hashlib.sha256(proof_src.encode("utf-8")).hexdigest())

        # 3) Original Desk DB was updated by bridge so original frontend sees it as proved!
        desk_obj = self.rt.current_app.DESKS["goldbach"]
        with desk_obj.transaction() as dconn:
            proved = desk_obj.proved_gaps(dconn)
        self.assertIn(task_id, proved)

        # 4) CI v4 archive webhook marks the proof archived
        st, _, raw = self._post_v4_webhook(
            "/api/v1/ci-v4/archived",
            {
                "job_id": job_id,
                "task_id": task_id,
                "module": task["module"],
                "archive_status": "archived",
                "commit_sha": "a" * 40,
                "pr_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/99999",
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        self.assertEqual(json.loads(raw)["archived"], 1)

    def verify_dynamic_task_through_legacy_cli(self, tid='L-goldbach-red-b-rough-three-damping',
                                                stmt='∀ n : Nat, n = n', lease_token='t' * 43):
        import struct
        import time

        from web.desk.protocol import contributor_pass

        cp = self.rt.current_app.CONTROL_PLANE
        admin = cp.store.issue_token("pub-dyn", ["admin", "publish", "submit"], label="test-dyn-pub")
        cp.store.issue_token("ci-worker-dyn", ["worker"], label="test-dyn-worker")

        # 1) Publish a dynamic task (not in local Git research/gaps.json!)
        st, _, raw = self._req(
            "POST",
            "/api/v1/tasks",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {admin['token']}"},
            body=json.dumps({
                "desk": "goldbach",
                "skip_lean_check": True,
                "tasks": [{
                    "id": tid,
                    "route_id": "correlation",
                    "statement": stmt,
                    "plain_statement": {"zh": "动态题兼容测试", "en": "Dynamic task legacy CLI compat test"},
                    "imports": [],
                }],
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))

        # 2) Legacy CLI prepare-task returns dynamic=True and matching_task accepts expected=None!
        st, _, raw = self._req(
            "POST",
            "/api/desk/prepare-task",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"gap": tid, "kind": "prove"}).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        prep = json.loads(raw)
        gap = prep["gap"]
        self.assertTrue(gap.get("dynamic"))
        self.assertEqual(gap["id"], tid)
        self.assertEqual(gap["statement"], stmt)

        # 3) Legacy CLI submit-direct routes upload_url to /api/v1/desk-upload!
        proof_src = f"theorem {gap['module']} : ({stmt}) := fun _ => rfl\n"
        proof_bytes = proof_src.encode("utf-8")
        source_sha = hashlib.sha256(proof_bytes).hexdigest()
        auth_pass = contributor_pass(self.rt.current_app.SECRET, 12345, "matthew-test", int(time.time()) + 3600)

        agent = {"model": "gpt-5", "harness": "codex", "harness_version": "1.0",
                 "reasoning_effort": "xhigh", "token_usage": 0, "task_time_ms": 4321}

        def submit_direct(**overrides):
            return self._req(
                "POST", "/api/desk/submit-direct",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {lease_token}",
                         "X-Goldbach-Auth": auth_pass},
                body=json.dumps({
                    "gap": tid, "kind": "prove", "module": gap["module"],
                    "statement_sha256": hashlib.sha256(stmt.encode("utf-8")).hexdigest(),
                    "source_sha256": source_sha, "kproof_sha256": None,
                    "agent": {**agent, **overrides},
                }).encode("utf-8"),
            )

        st, _, raw = submit_direct(usage_version=2)
        self.assertEqual(st, 400, raw)
        st, _, raw = submit_direct(task_time_ms=-1)
        self.assertEqual(st, 400, raw)
        st, _, raw = submit_direct(usage_version=1)
        self.assertEqual(st, 200, raw)
        receipt = json.loads(raw)
        st, _, raw = submit_direct(token_usage=1)
        self.assertEqual(st, 409, raw)
        st, _, raw = submit_direct()
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["submission_id"], receipt["submission_id"])
        self.assertTrue(receipt["upload_url"].endswith("/api/v1/desk-upload"), receipt)
        with self.rt.current_app.DESKS["goldbach"].transaction(write=False) as conn:
            row = conn.execute("SELECT model, reasoning_effort, token_usage, task_time_ms "
                               "FROM goldbach_leases WHERE head=?", (receipt["submission_id"],)).fetchone()
        self.assertEqual(tuple(row), ("gpt-5", "xhigh", 0, 4321))

        # 4) Legacy CLI PUTs GBDL v1 gzip bundle with signed X-Goldbach-Upload-Ticket
        gbdl_v1 = b"GBDL\x01" + struct.pack("<I", len(proof_bytes)) + proof_bytes + struct.pack("<I", 0)
        gz_bundle = gzip.compress(gbdl_v1)
        st, _, raw = self._req(
            "PUT",
            "/api/v1/desk-upload",
            headers={
                "Content-Type": "application/gzip",
                "X-Goldbach-Upload-Ticket": receipt["upload_ticket"],
            },
            body=gz_bundle,
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        upload_res = json.loads(raw)
        self.assertTrue(upload_res["received"])
        sub_id = upload_res["control_plane_submission_id"]
        with cp.store._lock:
            row = cp.store._conn.execute(
                "SELECT model, reasoning_effort, token_usage, task_time_ms FROM submissions WHERE id=?",
                (sub_id,),
            ).fetchone()
            payload, = cp.store._conn.execute("SELECT payload_json FROM jobs WHERE id=?", (upload_res["job_id"],)).fetchone()
        self.assertEqual(tuple(row), ("gpt-5", "xhigh", 0, 4321))
        fields = {"reasoning_effort", "token_usage", "task_time_ms"}
        self.assertTrue(fields.isdisjoint(json.loads(payload)))
        st, _, raw = self._req("GET", f"/api/v1/submissions/{sub_id}")
        self.assertEqual(st, 200, raw)
        self.assertTrue(fields.isdisjoint(json.loads(raw)))

        # 5) CI v4 webhook accepts & archives job -> legacy `goldbach.py status` shows accepted + published_sha!
        job_id = upload_res["job_id"]
        st, _, raw = self._post_v4_webhook(
            "/api/v1/ci-v4/events",
            {
                "event_type": "completed",
                "job_id": job_id,
                "verdict": "accepted",
                "manifest": {"engine": "leck", "module": gap["module"], "kind": "prove"},
                "diagnostic": "",
                "metrics": {"total_ms": 25},
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        st, _, raw = self._post_v4_webhook(
            "/api/v1/ci-v4/archived",
            {
                "job_id": job_id,
                "task_id": tid,
                "module": gap["module"],
                "archive_status": "archived",
                "commit_sha": "b" * 40,
                "pr_url": "https://example/pr/1",
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # Legacy `goldbach.py status` endpoint sees accepted + published_sha!
        st, _, raw = self._req(
            "POST",
            "/api/desk/status",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {lease_token}"},
            body=b"{}",
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        status_data = json.loads(raw)
        self.assertEqual(status_data["state"], "accepted")
        self.assertEqual(status_data["verdict"], "ACCEPTED")
        self.assertEqual(status_data["published_sha"], "b" * 40)

    def reject_and_check_records(self):
        """v3 verdicts use 16-digit microsecond run_ids and sync REJECTED rows into /api/records."""
        desk_obj = self.rt.current_app.DESKS["goldbach"]
        legacy_run_id = 1_700_000_000_000_000  # 16-digit older legacy microsecond run_id
        legacy_rec = json.dumps({
            "lemma_id": "L-legacy-old",
            "verdict": "ACCEPTED",
            "kind": "prove",
            "module": "Conjectures.LegacyOld",
            "run_id": legacy_run_id,
            "run_attempt": 1,
        }).encode("utf-8")
        from deploy.web.desk.schema import ensure_verdicts_table
        with desk_obj.transaction(write=True) as dconn:
            ensure_verdicts_table(dconn, desk_obj.db_path)
            dconn.execute("INSERT OR IGNORE INTO verdicts VALUES (?, 1, ?)", (legacy_run_id, legacy_rec))
        self.rt.current_app.invalidate_desk_cache(desk_obj, verdicts=True)

        cp = self.rt.current_app.CONTROL_PLANE
        submitter = cp.store.issue_token("bob", ["submit"], label="sub-rej")
        cp.store.issue_token("w-rej", ["worker"], label="w-rej")

        # Fetch an open task and submit directly via /api/v1/submissions (no desk_submission_id)
        st, _, raw = self._req(
            "GET",
            "/api/v1/tasks?desk=goldbach&status=open&limit=1",
            headers={"Authorization": f"Bearer {submitter['token']}"},
        )
        self.assertEqual(st, 200)
        task = json.loads(raw)["tasks"][0]
        task_id = task["id"]
        proof_src = f"import Mathlib\ntheorem {task['module']} : {task['statement']} := by trivial\n"
        st, _, raw = self._req(
            "POST",
            "/api/v1/submissions",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {submitter['token']}",
            },
            body=json.dumps({
                "task_id": task_id,
                "kind": "prove",
                "model": "test-model",
                "harness": "direct",
                "entry_file": task["file"],
                "source": proof_src,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        sub_rej = json.loads(raw)

        st, _, raw = self._post_v4_webhook(
            "/api/v1/ci-v4/events",
            {
                "event_type": "completed",
                "job_id": sub_rej["job_id"],
                "verdict": "rejected",
                "diagnostic": "REJECTED (source): lean compile failed",
                "metrics": {"total_ms": 420},
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # /api/records must place the new v3 REJECTED verdict ABOVE the 16-digit legacy run_id
        st, _, raw = self._req("GET", "/api/records?page=1&limit=5")
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        results = json.loads(raw)["results"]
        self.assertGreaterEqual(len(results), 2)
        self.assertEqual(results[0]["lemma_id"], task_id)
        self.assertEqual(results[0]["verdict"], "REJECTED")
        self.assertGreater(int(results[0]["run_id"]), legacy_run_id)

    def edit_and_hydrate_task(self) -> None:
        import time

        from web.desk.protocol import contributor_pass

        app = self.rt.current_app
        cp = app.CONTROL_PLANE
        pub = cp.store.issue_token("pub-sync", ["admin", "publish", "submit"], label="test-sync")
        pub_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {pub['token']}"}

        # 1) Publish a dynamic task without plain_statement (initially shows task ID as title)
        tid = "L-goldbach-blue-sync-close-patch-test"
        stmt = "∀ k : Nat, k + 0 = k"
        st, _, raw = self._req(
            "POST",
            "/api/v1/tasks",
            headers=pub_hdrs,
            body=json.dumps({
                "desk": "goldbach",
                "skip_lean_check": True,
                "tasks": [{"id": tid, "route_id": "correlation", "statement": stmt, "imports": []}],
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        st, _, raw = self._req("GET", f"/api/task?lemma={tid}")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["plain_statement"]["zh"], tid)

        # 2) PATCH metadata in control plane -> immediately updates Desk /api/task, /api/task-page, and app.GAPS
        st, _, raw = self._req(
            "PATCH",
            f"/api/v1/tasks/{tid}",
            headers=pub_hdrs,
            body=json.dumps({
                "plain_statement": {"zh": "蓝队 · 同步标题测试", "en": "Blue · Sync title test"},
                "brief": {"zh": "修订版简介", "en": "Revised brief"},
                "source": "https://example.org/discussion/1",
                "program": "correlation",
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        st, _, raw = self._req("GET", f"/api/task?lemma={tid}")
        self.assertEqual(st, 200)
        detail = json.loads(raw)
        self.assertEqual(detail["plain_statement"]["zh"], "蓝队 · 同步标题测试")
        self.assertEqual(detail["brief"]["zh"], "修订版简介")
        self.assertEqual(detail["source"], "https://example.org/discussion/1")
        self.assertEqual(detail["program"], "correlation")
        app_gap = next(g for g in app.GAPS if g.get("id") == tid)
        self.assertEqual(app_gap["plain_statement"]["zh"], "蓝队 · 同步标题测试")

        st, _, raw = self._req("GET", "/api/task-page?lang=zh&q=%E5%90%8C%E6%AD%A5%E6%A0%87%E9%A2%98%E6%B5%8B%E8%AF%95&limit=24")
        self.assertEqual(st, 200)
        self.assertEqual([g["id"] for g in json.loads(raw)["gaps"]], [tid])

        # 3) Claim via legacy Desk + register display heartbeat -> active_claims=1, reported_users=1
        auth_pass = contributor_pass(app.SECRET, 54321, "sync-worker", int(time.time()) + 3600)
        st, _, raw = self._req(
            "POST",
            "/api/desk/claim",
            headers={"Content-Type": "application/json", "X-Goldbach-Auth": auth_pass},
            body=json.dumps({"handle": "sync-worker", "gap": tid}).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        st, _, raw = self._req(
            "POST",
            "/api/desk/display-register",
            headers={"Content-Type": "application/json", "X-Goldbach-Auth": auth_pass},
            body=json.dumps({"gap": tid}).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        st, _, raw = self._req("GET", f"/api/task?lemma={tid}")
        detail = json.loads(raw)
        self.assertEqual(detail["active_claims"], 1)
        self.assertEqual(detail["reported_users"], 1)

        # 4) Close via control plane -> Desk sets claims_closed=True, releases active claim & display heartbeat
        close_reason = "冻结 Lean 陈述已修订。请使用 v2。"
        st, _, raw = self._req(
            "POST",
            f"/api/v1/tasks/{tid}/close",
            headers=pub_hdrs,
            body=json.dumps({"reason": close_reason}).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        st, _, raw = self._req("GET", f"/api/task?lemma={tid}")
        self.assertEqual(st, 200)
        detail = json.loads(raw)
        self.assertTrue(detail["claims_closed"])
        self.assertEqual(detail["claims_closed_reason"], close_reason)
        self.assertEqual(detail["active_claims"], 0)
        self.assertEqual(detail["reported_users"], 0)
        self.assertIsNone(detail["assignment"])

        st, _, raw = self._req(
            "POST",
            "/api/desk/claim",
            headers={"Content-Type": "application/json", "X-Goldbach-Auth": auth_pass},
            body=json.dumps({"handle": "sync-worker", "gap": tid}).encode("utf-8"),
        )
        self.assertEqual(st, 409, raw.decode("utf-8", "replace"))
        self.assertEqual(json.loads(raw)["error"], "claims_closed")

        # 5) Reopen via control plane -> Desk clears claims_closed
        st, _, raw = self._req(
            "POST",
            f"/api/v1/tasks/{tid}/reopen",
            headers=pub_hdrs,
            body=b"{}",
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        st, _, raw = self._req("GET", f"/api/task?lemma={tid}")
        self.assertFalse(json.loads(raw)["claims_closed"])

        # 6) Close both dynamic task and a seed task, then verify startup hydrate_dynamic_tasks() preserves closure
        st, _, raw = self._req(
            "POST",
            f"/api/v1/tasks/{tid}/close",
            headers=pub_hdrs,
            body=json.dumps({"reason": close_reason}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        seed_task = next(
            t for t in cp.store.list_tasks(desk="goldbach", status="open", limit=50)["tasks"]
            if t["origin"] == "seed"
        )
        seed_id = seed_task["id"]
        st, _, raw = self._req(
            "POST",
            f"/api/v1/tasks/{seed_id}/close",
            headers=pub_hdrs,
            body=json.dumps({"reason": "seed defective"}).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # Simulate cold startup in-memory state before hydration
        app.DESK.gaps.pop(tid, None)
        app.DESK.gaps[seed_id].pop("claims_closed", None)
        app.DESK.gaps[seed_id].pop("claims_closed_reason", None)
        cp.hydrate_dynamic_tasks()

        st, _, raw = self._req("GET", f"/api/task?lemma={tid}")
        self.assertTrue(json.loads(raw)["claims_closed"])
        self.assertEqual(json.loads(raw)["plain_statement"]["zh"], "蓝队 · 同步标题测试")
        st, _, raw = self._req("GET", f"/api/task?lemma={seed_id}")
        self.assertTrue(json.loads(raw)["claims_closed"])
        self.assertEqual(json.loads(raw)["claims_closed_reason"], "seed defective")
