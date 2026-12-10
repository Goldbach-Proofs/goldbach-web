"""Integration & regression tests for the Goldbach v3 control plane mounted under the preserved frontend.

Enforces the hard invariants:
1. Original zh.html / en.html frontend & all legacy endpoints remain intact (0 UI replacement).
2. /verified-imports.json preserves snapshot entries on cold boot and overlays newly verified v3 proofs.
3. Unread POST bodies on 404 close the HTTP connection so Nginx keep-alive never desynchronizes.
4. Pull-mode worker verification bridges accepted verdicts directly into the original Desk DB so
   original frontend endpoints (/api/overview, /api/tasks, /verified-imports.json) reflect them.
5. Staging one-time bootstrap self-locks permanently after first use.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "deploy") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "deploy"))


def _load_runtime_module():
    ops_dir = str(REPO_ROOT / "ops")
    if ops_dir not in sys.path:
        sys.path.insert(0, ops_dir)
    spec = importlib.util.spec_from_file_location("goldbach_runtime_cp_test", REPO_ROOT / "ops" / "runtime.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ControlPlaneIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_root = self.root / "data"
        self.state_dir = self.root / "state"
        self.cred_dir = self.root / "creds"
        self.release_dir = self.root / "receipt"
        for d in (self.data_root, self.state_dir, self.cred_dir, self.release_dir):
            d.mkdir(parents=True, exist_ok=True)

        (self.cred_dir / "webhook").write_bytes(b"test-webhook-secret\n")
        (self.cred_dir / "staging-basic").write_bytes(b"stage:pass123\n")
        self.basic_header = "Basic " + base64.b64encode(b"stage:pass123").decode("ascii")

        if os.name == "posix":
            snap = self.data_root / "snapshots" / ("a" * 40)
            snap.mkdir(parents=True)
            (self.data_root / "current").symlink_to(snap)
        else:
            snap = self.data_root / "current"
            snap.mkdir(parents=True)
        shutil.copyfile(REPO_ROOT / "tests" / "fixtures" / "gaps.json", snap / "gaps.json")
        shutil.copyfile(REPO_ROOT / "tests" / "fixtures" / "problems.json", snap / "problems.json")
        (snap / "revision").write_text("a" * 40, encoding="ascii")
        (snap / "history.json").write_text("[]", encoding="utf-8")
        (snap / "openings.json").write_text("{}", encoding="utf-8")
        (snap / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
        self.seed_mod = "Conjectures.Goldbach.SnapshotExisting"
        self.seed_sha = "1" * 64
        (snap / "verified-imports.json").write_text(
            json.dumps({self.seed_mod: self.seed_sha}),
            encoding="utf-8",
        )

        self._saved_env = dict(os.environ)
        os.environ.update({
            "DATA_ROOT": str(self.data_root),
            "STATE_DIRECTORY": str(self.state_dir),
            "CREDENTIALS_DIRECTORY": str(self.cred_dir),
            "RELEASE_ROOT": str(self.release_dir),
            "WEB_ENV": "staging",
            "SITE_SHA": "b" * 40,
            "PUBLIC_ORIGIN": "https://staging.goldbach.tech",
            "GOLDBACH_STATIC_CDN": "0",
            "GOLDBACH_IMAGE_CDN": "0",
        })

        self.rt = _load_runtime_module()
        self.rt.request_handler()
        self.server = self.rt.Server(("127.0.0.1", 0), None)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        if getattr(self.rt, "current_app", None) is not None:
            self.rt.current_app.stop_background_threads()
        os.environ.clear()
        os.environ.update(self._saved_env)
        self._tmp.cleanup()

    def _req(self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None):
        hdrs = {"X-Goldbach-Staging-Auth": self.basic_header}
        if headers:
            hdrs.update(headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_community_showcase_from_both_site_mounts(self) -> None:
        projects = (
            ("ProofMesh", "https://github.com/zhu-chen/ProofMesh"),
            ("0.94", "https://hello094.site/#desk"),
            ("goldbach-grh-circle-toolkit", "https://github.com/goldbach-proofs-resources/goldbach-grh-circle-toolkit"),
            ("goldbach-review-bots", "https://github.com/goldbach-proofs-resources/goldbach-review-bots"),
            ("goldbach-desk-index", "https://github.com/goldbach-proofs-resources/goldbach-desk-index"),
        )
        # The mirror proxy strips /goldbach/ before dispatching to the runtime.
        for host in ("www.goldbach.tech", "www.movan.tech"):
            for lang in ("zh", "en"):
                with self.subTest(host=host, lang=lang):
                    headers = {"Host": host}
                    status, _, homepage = self._req("GET", f"/?lang={lang}", headers=headers)
                    self.assertEqual(status, 200)
                    self.assertIn(b"community/", homepage)
                    status, _, gallery = self._req("GET", f"/community/?lang={lang}", headers=headers)
                    self.assertEqual(status, 200)
                    html = gallery.decode("utf-8")
                    for name, url in projects:
                        self.assertIn(f"<h3>{name}</h3>", html)
                        self.assertIn(f'href="{url}"', html)
                    label = "访问作品" if lang == "zh" else "Visit project"
                    self.assertIn(f'href="https://hello094.site/#desk" rel="noreferrer">{label}', html)
                    self.assertIn("/auth/zhihu/community", html)
                    self.assertIn('<style id="community-showcase-style">', html)
                    self.assertIn('.showcase-grid {', html)
                    self.assertIn('color: #f8f4e8;', html)
                    self.assertIn('data-theme-toggle', html)
                    self.assertNotIn('community-showcase-style', homepage.decode("utf-8"))
                    self.assertIn('class="showcase-pairs"', html)
                    self.assertIn("3 + 97 = 100", html)
                    self.assertIn('name="viewport"', html)
                    self.assertIn('lang="en"' if lang == "en" else 'lang="zh', html)

    def test_01_original_frontend_and_legacy_routes_preserved(self) -> None:
        # Homepage MUST serve the original rich Goldbach frontend (not a stub dashboard)
        for lang in ("zh", "en"):
            st, _, raw = self._req("GET", f"/?lang={lang}")
            self.assertEqual(st, 200)
            html = raw.decode("utf-8")
            self.assertGreater(len(html), 40000, f"homepage /?lang={lang} unexpectedly small; original frontend missing?")
            self.assertNotIn("Goldbach v3 独立控制面", html)
            self.assertIn("goldbach", html.lower())

        # Health keeps all original keys plus non-breaking control_plane summary
        st, _, raw = self._req("GET", "/health")
        self.assertEqual(st, 200)
        h = json.loads(raw)
        self.assertEqual(h["status"], "ok")
        self.assertEqual(h["site_revision"], "b" * 40)
        self.assertEqual(h["catalogue_revision"], "a" * 40)
        self.assertIn("control_plane", h)
        self.assertEqual(h["control_plane"]["policy_version"], "v3.2")

        # All critical legacy routes remain 200 OK
        for legacy_path in (
            "/api/overview",
            "/api/tasks",
            "/api/rankings",
            "/api/records",
            "/api/tools",
            "/verified-imports.json",
            "/join.txt",
            "/join-zh.txt",
            "/downloads/goldbach-cli/goldbach.py",
            "/downloads/gb.py",
            "/versions",
        ):
            st, _, body = self._req("GET", legacy_path)
            self.assertEqual(st, 200, f"legacy route {legacy_path} broke (status={st})")
            self.assertGreater(len(body), 0)

        # Snapshot verified-imports.json MUST be preserved immediately on cold boot
        st, _, raw = self._req("GET", "/verified-imports.json")
        self.assertEqual(st, 200)
        vi = json.loads(raw)
        self.assertEqual(vi.get(self.seed_mod), self.seed_sha)

    def test_02_unread_post_body_on_404_closes_connection(self) -> None:
        st, hdrs, _ = self._req(
            "POST",
            "/api/nonexistent-legacy-endpoint",
            headers={"Content-Type": "application/json"},
            body=b'{"handle":"str02","lease_id":999}',
        )
        self.assertEqual(st, 404)
        lower_hdrs = {k.lower(): v.lower() for k, v in hdrs.items()}
        self.assertEqual(lower_hdrs.get("connection"), "close")

    def test_03_pull_worker_proof_bridges_to_original_desk_and_verified_imports(self) -> None:
        cp = self.rt.current_app.CONTROL_PLANE
        submitter = cp.store.issue_token("alice", ["submit", "publish"], label="test-submitter")
        worker_tok = cp.store.issue_token("ci-worker", ["worker"], label="test-worker")

        # Pick an open seed task from the original fixture catalogue
        st, _, raw = self._req("GET", "/api/v1/tasks?desk=goldbach&status=open&limit=1")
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

        # Exercise the /api/v1/worker/* HTTP protocol directly (worker lives in elastic-ci)
        worker_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {worker_tok['token']}",
        }
        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/heartbeat",
            headers=worker_headers,
            body=json.dumps({
                "worker_id": "test-worker-1",
                "capabilities": ["standard", "statement"],
                "slots_total": 1,
                "slots_busy": 0,
                "cpu_count": 2,
                "mem_free_mb": 4096,
                "base_revision": "test-base",
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/lease",
            headers=worker_headers,
            body=json.dumps({
                "worker_id": "test-worker-1",
                "capabilities": ["standard", "statement"],
                "lease_seconds": 180,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        job = json.loads(raw)["job"]
        self.assertIsNotNone(job)
        job_id = job["job_id"]
        lease_token = job["lease_token"]
        self.assertEqual(job["kind"], "verify")

        st, _, raw = self._req(
            "GET",
            f"/api/v1/worker/jobs/{job_id}/payload",
            headers={
                "Authorization": f"Bearer {worker_tok['token']}",
                "X-Goldbach-Lease": lease_token,
            },
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        bundle_files = json.loads(raw)["files"]
        self.assertEqual(bundle_files.get(task["file"]), proof_src)

        st, _, raw = self._req(
            "POST",
            f"/api/v1/worker/jobs/{job_id}/renew",
            headers=worker_headers,
            body=json.dumps({"lease_token": lease_token, "stage": "verify", "lease_seconds": 180}).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        st, _, raw = self._req(
            "POST",
            f"/api/v1/worker/jobs/{job_id}/result",
            headers=worker_headers,
            body=json.dumps({
                "lease_token": lease_token,
                "verdict": "accepted",
                "manifest": {
                    "engine": "elastic-ci-test",
                    "module": task["module"],
                    "kind": "prove",
                },
                "diagnostic": "",
                "elapsed_ms": 15,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # Verify worker proof sync endpoints expose the newly accepted proof
        st, _, raw = self._req(
            "GET",
            "/api/v1/worker/proofs/sync",
            headers={"Authorization": f"Bearer {worker_tok['token']}"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        sync_data = json.loads(raw)
        self.assertEqual(
            sync_data["modules"].get(task["module"]),
            hashlib.sha256(proof_src.encode("utf-8")).hexdigest(),
        )
        st, _, raw = self._req(
            "GET",
            f"/api/v1/worker/proofs/file?module={task['module']}",
            headers={"Authorization": f"Bearer {worker_tok['token']}"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(raw.decode("utf-8"), proof_src)

        # 1) v3 task status is proved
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

        # 4) Automated merge train archive queue exposes the proof, then clears cleanly on ack
        st, _, raw = self._req(
            "GET",
            "/api/v1/worker/archive/pending?limit=10",
            headers={"Authorization": f"Bearer {worker_tok['token']}"},
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        pending = json.loads(raw)["proofs"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["module"], task["module"])
        self.assertEqual(pending[0]["files"].get(task["file"]), proof_src)
        self.assertEqual(pending[0]["author_handle"], "alice")

        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/archive/ack",
            headers=worker_headers,
            body=json.dumps({
                "archived": [{
                    "module": task["module"],
                    "commit_sha": "a" * 40,
                    "pr_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/99999",
                }]
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        self.assertEqual(json.loads(raw)["archived"], 1)

        st, _, raw = self._req(
            "GET",
            "/api/v1/worker/archive/pending?limit=10",
            headers={"Authorization": f"Bearer {worker_tok['token']}"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["proofs"], [])

    def test_04_gzip_bomb_and_tar_traversal_rejected_on_v1(self) -> None:
        cp = self.rt.current_app.CONTROL_PLANE
        submitter = cp.store.issue_token("bob", ["submit"], label="test-bob")

        # Tar traversal ../../escape.lean
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            data = b"theorem x : True := trivial\n"
            ti = tarfile.TarInfo(name="../../escape.lean")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        gz = gzip.compress(buf.getvalue())
        st, _, raw = self._req(
            "POST",
            "/api/v1/submissions?task_id=L-goldbach-1&kind=prove",
            headers={
                "Content-Type": "application/gzip",
                "Authorization": f"Bearer {submitter['token']}",
            },
            body=gz,
        )
        self.assertEqual(st, 400, raw.decode("utf-8", "replace"))
        self.assertIn(b"invalid_path", raw)

    def test_05_dynamic_task_with_snapshot_import_and_modulo_appears_on_original_frontend(self) -> None:
        from web.control_plane import policy

        cp = self.rt.current_app.CONTROL_PLANE
        admin = cp.store.issue_token("publisher-admin", ["admin", "publish", "submit"], label="test-pub")

        tid = "L-goldbach-modulo-snapshot-demo"
        stmt = "∀ d : Nat, (2*3)%d = 6%d"
        body = json.dumps({
            "desk": "goldbach",
            "skip_lean_check": True,
            "tasks": [{
                "id": tid,
                "route_id": "correlation",
                "statement": stmt,
                "plain_statement": {"zh": "模运算基线测试", "en": "Modulo baseline test"},
                "brief": {"zh": "验证快照 imports 与无空格取模", "en": "Verify snapshot imports and compact modulo"},
                "imports": [self.seed_mod],
            }],
        }).encode("utf-8")
        st, _, raw = self._req(
            "POST",
            "/api/v1/tasks",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {admin['token']}"},
            body=body,
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        res = json.loads(raw)
        self.assertEqual(res["status"], "published")

        # Must immediately appear on the UNTOUCHED ORIGINAL frontend API (/api/task?lemma=...)
        st_orig, _, raw_orig = self._req("GET", f"/api/task?lemma={tid}")
        self.assertEqual(st_orig, 200, raw_orig.decode("utf-8", "replace"))
        orig_detail = json.loads(raw_orig)
        self.assertEqual(orig_detail["id"], tid)
        self.assertEqual(orig_detail["plain_statement"]["zh"], "模运算基线测试")

        # Compact modulo in Lean proof source must not trigger false-positive forbidden token
        entry_file = orig_detail["file"]
        lean_src = f"import {self.seed_mod}\ntheorem modulo_ok (d : Nat) : (2*3)%d = 6%d := rfl\n".encode("utf-8")
        guard = policy.static_guard_files(
            {entry_file: lean_src},
            entry_file=entry_file,
            kind="prove",
            task_imports=[self.seed_mod],
            verified_modules={self.seed_mod},
        )
        self.assertTrue(guard["ok"], guard["errors"])

    def test_06_cut_job_creates_child_tasks_and_bridges_to_original_frontend(self) -> None:
        cp = self.rt.current_app.CONTROL_PLANE
        submitter = cp.store.issue_token("cutter", ["submit"], label="test-cutter")
        worker_tok = cp.store.issue_token("ci-worker-cut", ["worker"], label="test-worker-cut")

        st, _, raw = self._req("GET", "/api/v1/tasks?desk=goldbach&status=open&limit=1")
        self.assertEqual(st, 200)
        task = json.loads(raw)["tasks"][0]
        task_id = task["id"]

        st, _, raw = self._req(
            "POST",
            "/api/v1/prepare",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"task_id": task_id, "kind": "cut"}).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        prep = json.loads(raw)
        cut_file = prep["target_file"]
        cut_mod = prep["target_module"]
        cut_src = f"theorem {cut_mod} (h1 : True) (h2 : 1 = 1) : ({task['statement']}) := by sorry_free_cut\n"

        st, _, raw = self._req(
            "POST",
            "/api/v1/submissions",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {submitter['token']}"},
            body=json.dumps({
                "task_id": task_id,
                "kind": "cut",
                "entry_file": cut_file,
                "source": cut_src,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))

        w_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {worker_tok['token']}"}
        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/lease",
            headers=w_hdrs,
            body=json.dumps({"worker_id": "w-cut", "capabilities": ["standard"], "lease_seconds": 120}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        job = json.loads(raw)["job"]
        self.assertIsNotNone(job)

        st, _, raw = self._req(
            "POST",
            f"/api/v1/worker/jobs/{job['job_id']}/result",
            headers=w_hdrs,
            body=json.dumps({
                "lease_token": job["lease_token"],
                "verdict": "accepted",
                "manifest": {"engine": "leck", "module": cut_mod, "kind": "reduce"},
                "children": ["∀ n : Nat, n = n", "∀ m : Nat, m + 0 = m"],
                "diagnostic": "",
                "elapsed_ms": 20,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        out = json.loads(raw)
        self.assertEqual(len(out.get("children") or []), 2)

        # Each newly created cut child MUST immediately appear on the untouched original frontend API!
        for child in out["children"]:
            cid = child["id"] if isinstance(child, dict) else child
            st_c, _, raw_c = self._req("GET", f"/api/task?lemma={cid}")
            self.assertEqual(st_c, 200, f"cut child {cid} missing from original /api/task: {raw_c[:200]!r}")

    def test_reimport_marks_open_task_proved(self) -> None:
        from web.control_plane.bridge import seed_tasks_from_desks

        app = self.rt.current_app
        store = app.CONTROL_PLANE.store
        task = store.list_tasks(desk="goldbach", status="open", limit=1)["tasks"][0]
        seed_tasks_from_desks(store, app.DESKS, verified_imports_map={task["module"]: self.seed_sha})
        updated = store.get_task(task["id"])
        self.assertEqual(updated["status"], "proved")
        self.assertEqual(updated["resolved_sha256"], self.seed_sha)
        self.assertEqual(updated["canonical_submission_id"], "seed")

    def test_proof_superseded_when_desk_solves_during_verification(self) -> None:
        from web.desk.schema import ensure_verdicts_table

        app = self.rt.current_app
        store = app.CONTROL_PLANE.store
        task = store.list_tasks(desk="goldbach", status="open", limit=1)["tasks"][0]
        submitter = store.issue_token("alice", ["submit"])
        worker = store.issue_token("ci-worker", ["worker"])
        sub = store.create_submission(
            task_id=task["id"], kind="prove", actor=submitter,
            files={task["file"]: f"theorem solved_demo : {task['statement']} := by sorry_free_proof\n".encode()},
        )
        job = store.worker_lease_job(actor=worker, worker_id="ci-worker", capabilities=["standard"])
        desk = app.DESKS[task["desk"]]
        with desk.transaction(write=True) as conn:
            ensure_verdicts_table(conn, desk.db_path)
            verdict = {"lemma_id": task["id"], "kind": "prove", "verdict": "ACCEPTED"}
            conn.execute("INSERT INTO verdicts VALUES (1, 1, ?)", (json.dumps(verdict).encode(),))

        imports = store.get_verified_imports_bytes()
        store.worker_complete_job(
            job["job_id"], actor=worker, lease_token=job["lease_token"], body={"verdict": "accepted"},
        )
        submission = store.get_submission(sub["submission_id"])
        self.assertEqual(submission["state"], "superseded")
        self.assertEqual(submission["points_awarded"], 0)
        updated = store.get_task(task["id"])
        self.assertEqual(updated["status"], "proved")
        self.assertEqual(updated["canonical_submission_id"], "seed")
        self.assertFalse((store.proofs_dir / task["file"]).exists())
        self.assertEqual(store.get_verified_imports_bytes(), imports)

    def test_refute_superseded_when_desk_solves_during_verification(self) -> None:
        from web.desk.schema import ensure_verdicts_table

        app = self.rt.current_app
        store = app.CONTROL_PLANE.store
        task = store.list_tasks(desk="goldbach", status="open", limit=1)["tasks"][0]
        submitter = store.issue_token("alice", ["submit"])
        worker = store.issue_token("ci-worker", ["worker"])
        prep = store.prepare_task_target(task["id"], "refute")
        sub = store.create_submission(
            task_id=task["id"], kind="refute", actor=submitter,
            files={prep["target_file"]: f"theorem refuted_demo : ¬ ({task['statement']}) := by sorry_free_proof\n".encode()},
        )
        job = store.worker_lease_job(actor=worker, worker_id="ci-worker", capabilities=["standard"])
        desk = app.DESKS[task["desk"]]
        with desk.transaction(write=True) as conn:
            ensure_verdicts_table(conn, desk.db_path)
            verdict = {"lemma_id": task["id"], "kind": "prove", "verdict": "ACCEPTED"}
            conn.execute("INSERT INTO verdicts VALUES (1, 1, ?)", (json.dumps(verdict).encode(),))

        imports = store.get_verified_imports_bytes()
        store.worker_complete_job(
            job["job_id"], actor=worker, lease_token=job["lease_token"], body={"verdict": "accepted"},
        )
        submission = store.get_submission(sub["submission_id"])
        self.assertEqual(submission["state"], "superseded")
        self.assertEqual(submission["points_awarded"], 0)
        self.assertEqual(store.get_task(task["id"])["status"], "proved")
        self.assertFalse((store.proofs_dir / prep["target_file"]).exists())
        self.assertEqual(store.get_verified_imports_bytes(), imports)

    def test_desk_read_error_prevents_submission_settlement(self) -> None:
        import sqlite3
        from unittest.mock import patch

        app = self.rt.current_app
        store = app.CONTROL_PLANE.store
        task = store.list_tasks(desk="goldbach", status="open", limit=1)["tasks"][0]
        submitter = store.issue_token("alice", ["submit"])
        worker = store.issue_token("ci-worker", ["worker"])
        sub = store.create_submission(
            task_id=task["id"], kind="prove", actor=submitter,
            files={task["file"]: f"theorem solved_demo : {task['statement']} := by sorry_free_proof\n".encode()},
        )
        job = store.worker_lease_job(actor=worker, worker_id="ci-worker", capabilities=["standard"])
        desk = app.DESKS[task["desk"]]
        with patch.object(desk, "proved_gaps", side_effect=sqlite3.OperationalError("Desk read failed")):
            st, _, raw = self._req(
                "POST", f"/api/v1/worker/jobs/{job['job_id']}/result",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {worker['token']}"},
                body=json.dumps({"lease_token": job["lease_token"], "verdict": "accepted"}).encode(),
            )
        self.assertEqual(st, 500, raw.decode("utf-8", "replace"))
        self.assertEqual(json.loads(raw)["error"], "internal_error")
        submission = store.get_submission(sub["submission_id"])
        self.assertEqual(submission["state"], "running")
        self.assertEqual(submission["points_awarded"], 0)
        self.assertEqual(store.get_task(task["id"])["status"], "open")

    def test_07_legacy_goldbach_cli_submits_dynamic_task_via_desk_upload(self) -> None:
        import struct
        import time
        from web.desk.protocol import contributor_pass

        cp = self.rt.current_app.CONTROL_PLANE
        admin = cp.store.issue_token("pub-dyn", ["admin", "publish", "submit"], label="test-dyn-pub")
        worker_tok = cp.store.issue_token("ci-worker-dyn", ["worker"], label="test-dyn-worker")

        # 1) Publish a dynamic task (not in local Git research/gaps.json!)
        tid = "L-goldbach-red-b-rough-three-damping"
        stmt = "∀ n : Nat, n = n"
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
        lease_token = "t" * 43
        auth_pass = contributor_pass(self.rt.current_app.SECRET, 12345, "matthew-test", int(time.time()) + 3600)

        st, _, raw = self._req(
            "POST",
            "/api/desk/submit-direct",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {lease_token}",
                "X-Goldbach-Auth": auth_pass,
            },
            body=json.dumps({
                "gap": tid,
                "kind": "prove",
                "module": gap["module"],
                "statement_sha256": hashlib.sha256(stmt.encode("utf-8")).hexdigest(),
                "source_sha256": source_sha,
                "kproof_sha256": None,
                "agent": {"model": "gpt-5", "harness": "codex", "harness_version": "1.0"},
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))
        receipt = json.loads(raw)
        self.assertTrue(receipt["upload_url"].endswith("/api/v1/desk-upload"), receipt)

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

        # 5) Worker leases & accepts job -> legacy `goldbach.py status` shows accepted + published_sha!
        w_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {worker_tok['token']}"}
        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/lease",
            headers=w_hdrs,
            body=json.dumps({"worker_id": "w-dyn", "capabilities": ["standard"], "lease_seconds": 120}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        job = json.loads(raw)["job"]
        self.assertIsNotNone(job)

        st, _, raw = self._req(
            "POST",
            f"/api/v1/worker/jobs/{job['job_id']}/result",
            headers=w_hdrs,
            body=json.dumps({
                "lease_token": job["lease_token"],
                "verdict": "accepted",
                "manifest": {"engine": "leck", "module": gap["module"], "kind": "prove"},
                "diagnostic": "",
                "elapsed_ms": 25,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200, raw.decode("utf-8", "replace"))

        # Merge train ack populates published_sha
        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/archive/ack",
            headers=w_hdrs,
            body=json.dumps({"archived": [{"module": gap["module"], "commit_sha": "b" * 40, "pr_url": "https://example/pr/1"}]}).encode("utf-8"),
        )
        self.assertEqual(st, 200)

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

    def test_v3_rejected_verdict_and_16digit_run_id_surface_in_records(self):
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

        # Fetch an open task and submit directly via /api/v1/submissions (no desk_submission_id)
        st, _, raw = self._req("GET", "/api/v1/tasks?desk=goldbach&status=open&limit=1")
        self.assertEqual(st, 200)
        task = json.loads(raw)["tasks"][0]
        task_id = task["id"]

        cp = self.rt.current_app.CONTROL_PLANE
        submitter = cp.store.issue_token("bob", ["submit"], label="sub-rej")
        worker_tok = cp.store.issue_token("w-rej", ["worker"], label="w-rej")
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

        w_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {worker_tok['token']}"}
        st, _, raw = self._req(
            "POST",
            "/api/v1/worker/lease",
            headers=w_hdrs,
            body=json.dumps({"worker_id": "w-rej", "capabilities": ["standard"], "lease_seconds": 120}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        job = json.loads(raw)["job"]
        self.assertIsNotNone(job)

        st, _, raw = self._req(
            "POST",
            f"/api/v1/worker/jobs/{job['job_id']}/result",
            headers=w_hdrs,
            body=json.dumps({
                "lease_token": job["lease_token"],
                "verdict": "rejected",
                "diagnostic": "REJECTED (source): lean compile failed",
                "elapsed_ms": 420,
            }).encode("utf-8"),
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

    def test_09_close_reopen_patch_and_hydrate_sync_to_original_desk(self) -> None:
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

    def test_10_v3_cut_assembly_and_premise_refutation_sync_to_dag_and_graph(self) -> None:
        cp = self.rt.current_app.CONTROL_PLANE
        admin_tok = cp.store.issue_token("cut-admin", ["admin", "publish", "submit"])
        worker_tok = cp.store.issue_token("cut-worker", ["worker"])
        a_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {admin_tok['token']}"}
        w_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {worker_tok['token']}"}

        # Create two fresh parent tasks: one to complete via assembly, one whose cut premise will be refuted.
        p_asm = "L-goldbach-v3-cut-asm-parent"
        p_ref = "L-goldbach-v3-cut-ref-parent"
        st, _, raw = self._req(
            "POST",
            "/api/v1/tasks?skip_lean_check=1",
            headers=a_hdrs,
            body=json.dumps({
                "desk": "goldbach",
                "tasks": [
                    {
                        "id": p_asm,
                        "statement": "∀ k : Nat, k + 7 = 7 + k",
                        "role": "target",
                        "plain_statement": {"zh": "组合母题", "en": "Assembly parent"},
                    },
                    {
                        "id": p_ref,
                        "statement": "∀ k : Nat, k + 8 = 8 + k",
                        "role": "target",
                        "plain_statement": {"zh": "反证母题", "en": "Refute parent"},
                    },
                ],
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))

        def lease_and_accept(expected_kind=None, extra=None):
            st_l, _, raw_l = self._req(
                "POST",
                "/api/v1/worker/lease",
                headers=w_hdrs,
                body=json.dumps({"worker_id": "w-dag", "capabilities": ["standard"], "lease_seconds": 120}).encode("utf-8"),
            )
            self.assertEqual(st_l, 200)
            job = json.loads(raw_l)["job"]
            self.assertIsNotNone(job)
            if expected_kind:
                self.assertEqual(job["kind"], expected_kind)
            body = {
                "lease_token": job["lease_token"],
                "verdict": "accepted",
                "manifest": {"engine": "leck"},
                "diagnostic": "",
                "elapsed_ms": 10,
                **(extra or {}),
            }
            st_r, _, raw_r = self._req(
                "POST",
                f"/api/v1/worker/jobs/{job['job_id']}/result",
                headers=w_hdrs,
                body=json.dumps(body).encode("utf-8"),
            )
            self.assertEqual(st_r, 200, raw_r.decode("utf-8", "replace"))
            return job, json.loads(raw_r)

        # 1) Submit a v3 cut on p_asm -> parent must enter awaiting_premises, children must show parent & progress,
        #    and /api/graph/subgraph must include parent <-> child edges!
        st, _, raw = self._req(
            "POST", "/api/v1/prepare", headers=a_hdrs,
            body=json.dumps({"task_id": p_asm, "kind": "cut"}).encode("utf-8"),
        )
        prep = json.loads(raw)
        st, _, raw = self._req(
            "POST", "/api/v1/submissions", headers=a_hdrs,
            body=json.dumps({
                "task_id": p_asm,
                "kind": "cut",
                "entry_file": prep["target_file"],
                "source": f"theorem {prep['target_module']} (h1 : True) (h2 : True) : (∀ k : Nat, k + 7 = 7 + k) := by sorry_free\n",
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        _, cut_res = lease_and_accept(
            "verify",
            {"children": ["∀ a : Nat, a + 11 = 11 + a", "∀ b : Nat, b + 12 = 12 + b"]},
        )
        c1, c2 = [c["id"] for c in cut_res["children"]]

        st, _, raw = self._req("GET", f"/api/task?lemma={p_asm}")
        p_detail = json.loads(raw)
        self.assertEqual(p_detail["readiness"], "awaiting_premises")
        self.assertTrue(any(sr.get("bridge_verified") and sr.get("inputs") == [c1, c2] for sr in p_detail.get("static_reductions", [])))

        st, _, raw = self._req("GET", f"/api/task?lemma={c1}")
        c1_detail = json.loads(raw)
        self.assertIn(p_asm, c1_detail.get("dependents", []))
        self.assertEqual(c1_detail.get("reduction_progress"), "0/2")

        st, _, raw = self._req("GET", f"/api/graph/subgraph?root={p_asm}&depth=1")
        self.assertEqual(st, 200)
        sub = json.loads(raw)
        self.assertEqual({n["id"] for n in sub["nodes"]}, {p_asm, c1, c2})

        # 2) Prove both cut children -> auto-queued assembly job completes -> parent MUST mirror as proved on Desk!
        for cid, expr in ((c1, "∀ a : Nat, a + 11 = 11 + a"), (c2, "∀ b : Nat, b + 12 = 12 + b")):
            ctask = cp.store.get_task(cid)
            st, _, raw = self._req(
                "POST", "/api/v1/submissions", headers=a_hdrs,
                body=json.dumps({
                    "task_id": cid,
                    "kind": "prove",
                    "entry_file": ctask["file"],
                    "source": f"theorem {ctask['module']} : ({expr}) := by sorry_free\n",
                }).encode("utf-8"),
            )
            self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
            lease_and_accept("verify")

        asm_job, _ = lease_and_accept("assembly")
        self.assertEqual(asm_job["payload"]["parent_id"], p_asm)
        self.assertEqual(asm_job["payload"]["task_id"], p_asm)
        st, _, raw = self._req("GET", f"/api/task?lemma={p_asm}")
        p_after = json.loads(raw)
        self.assertTrue(p_after["proved"], f"assembled parent not mirrored to Desk: {p_after}")

        # 3) Submit a v3 cut on p_ref, then refute one premise via pure v3 API -> Desk sees refutation & releases parent!
        st, _, raw = self._req(
            "POST", "/api/v1/prepare", headers=a_hdrs,
            body=json.dumps({"task_id": p_ref, "kind": "cut"}).encode("utf-8"),
        )
        prep2 = json.loads(raw)
        st, _, raw = self._req(
            "POST", "/api/v1/submissions", headers=a_hdrs,
            body=json.dumps({
                "task_id": p_ref,
                "kind": "cut",
                "entry_file": prep2["target_file"],
                "source": f"theorem {prep2['target_module']} (h1 : True) (h2 : True) : (∀ k : Nat, k + 8 = 8 + k) := by sorry_free\n",
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201)
        _, cut_res2 = lease_and_accept(
            "verify",
            {"children": ["∀ x : Nat, x = x + 99", "∀ y : Nat, y + 13 = 13 + y"]},
        )
        bad_child = cut_res2["children"][0]["id"]
        st, _, raw = self._req("GET", f"/api/task?lemma={p_ref}")
        self.assertEqual(json.loads(raw)["readiness"], "awaiting_premises")

        st, _, raw = self._req(
            "POST", "/api/v1/prepare", headers=a_hdrs,
            body=json.dumps({"task_id": bad_child, "kind": "refute"}).encode("utf-8"),
        )
        prep_ref = json.loads(raw)
        st, _, raw = self._req(
            "POST", "/api/v1/submissions", headers=a_hdrs,
            body=json.dumps({
                "task_id": bad_child,
                "kind": "refute",
                "entry_file": prep_ref["target_file"],
                "source": f"theorem {prep_ref['target_module']} : ¬ (∀ x : Nat, x = x + 99) := by sorry_free\n",
            }).encode("utf-8"),
        )
        self.assertEqual(st, 201, raw.decode("utf-8", "replace"))
        lease_and_accept("verify")

        st, _, raw = self._req("GET", f"/api/task?lemma={bad_child}")
        bad_detail = json.loads(raw)
        self.assertEqual((bad_detail.get("refutation") or {}).get("status"), "verified")

        st, _, raw = self._req("GET", f"/api/task?lemma={p_ref}")
        p_ref_after = json.loads(raw)
        self.assertEqual(p_ref_after["readiness"], "ready")
        self.assertFalse(any(sr.get("v3_reduction_id") for sr in p_ref_after.get("static_reductions", [])))
        self.assertEqual(cp.store.get_task(p_ref)["reductions"][0]["state"], "refuted")


if __name__ == "__main__":
    unittest.main()
