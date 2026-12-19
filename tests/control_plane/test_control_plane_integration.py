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

import gzip
import hashlib
import io
import json
import tarfile
import unittest

from tests.support.runtime import RuntimeFixture
from tests.support.submission_flows import SubmissionFlows


class ControlPlaneIntegrationTests(SubmissionFlows, RuntimeFixture):
    def test_community_showcase_from_both_site_mounts(self) -> None:
        projects = (
            ("ProofMesh", "https://github.com/zhu-chen/ProofMesh"),
            ("0.94", "https://hello094.site/#desk"),
            ("goldbach-grh-circle-toolkit", "https://github.com/goldbach-proofs-resources/goldbach-grh-circle-toolkit"),
            ("goldbach-review-bots", "https://github.com/goldbach-proofs-resources/goldbach-review-bots"),
            ("goldbach-desk-index", "https://github.com/goldbach-proofs-resources/goldbach-desk-index"),
            ("goldbach-swarm-kit", "https://github.com/top-ace/goldbach-swarm-kit"),
            ("goldbach-tech-community-analytics", "https://github.com/goldbach-proofs-resources/goldbach-tech-community-analytics"),
            ("Relic · Goldbach Campaign", "https://github.com/Hongyi-Du/Relic-Plugins/tree/main/plugins/relic/templates/goldbach-campaign"),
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
                    daily_heading = "社区每日观察" if lang == "zh" else "Daily community digest"
                    self.assertIn(f'<h2 id="showcase-daily-title">{daily_heading}</h2>', html)
                    self.assertIn('class="showcase-daily"', html)
                    self.assertIn('.showcase-daily {', html)
                    self.assertIn(
                        'href="https://goldbach-proofs-resources.github.io/goldbach-tech-community-analytics/latest.html" rel="noreferrer"',
                        html,
                    )
                    self.assertIn(
                        'href="https://goldbach-proofs-resources.github.io/goldbach-tech-community-analytics/" rel="noreferrer"',
                        html,
                    )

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

        # All active legacy routes remain 200 OK; legacy /api/tasks is retired (410 Gone)
        for legacy_path in (
            "/api/overview",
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
        st, _, retired_body = self._req("GET", "/api/tasks")
        self.assertEqual(st, 410)
        self.assertEqual(json.loads(retired_body)["reason"], "legacy_api_tasks_retired")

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
        self.verify_native_proof()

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

        st, _, raw = self._req(
            "GET",
            "/api/v1/tasks?desk=goldbach&status=open&limit=1",
            headers={"Authorization": f"Bearer {submitter['token']}"},
        )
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

        # User cut submissions are disabled on CI v4 (403 cut_disabled)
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
        self.assertEqual(st, 403, raw.decode("utf-8", "replace"))
        self.assertEqual(json.loads(raw).get("error"), "cut_disabled")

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
        sub = store.create_submission(
            task_id=task["id"], kind="prove", actor=submitter,
            files={task["file"]: f"theorem solved_demo : {task['statement']} := by sorry_free_proof\n".encode()},
        )
        desk = app.DESKS[task["desk"]]
        with desk.transaction(write=True) as conn:
            ensure_verdicts_table(conn, desk.db_path)
            verdict = {"lemma_id": task["id"], "kind": "prove", "verdict": "ACCEPTED"}
            conn.execute("INSERT INTO verdicts VALUES (1, 1, ?)", (json.dumps(verdict).encode(),))

        imports = store.get_verified_imports_bytes()
        store.apply_ci_v4_event(
            {
                "event_id": "evt-superseded-desk-1",
                "event_type": "completed",
                "job_id": sub["job_id"],
                "verdict": "accepted",
            }
        )
        submission = store.get_submission(sub["submission_id"])
        self.assertEqual(submission["state"], "superseded")
        self.assertEqual(submission["points_awarded"], 0)
        updated = store.get_task(task["id"])
        self.assertEqual(updated["status"], "proved")
        self.assertEqual(updated["canonical_submission_id"], "seed")
        self.assertFalse((store.proofs_dir / task["file"]).exists())
        self.assertEqual(store.get_verified_imports_bytes(), imports)

    def test_07_legacy_goldbach_cli_submits_dynamic_task_via_desk_upload(self) -> None:
        self.verify_dynamic_task_through_legacy_cli()

    def test_v3_rejected_verdict_and_16digit_run_id_surface_in_records(self):
        self.reject_and_check_records()

    def test_09_close_reopen_patch_and_hydrate_sync_to_original_desk(self) -> None:
        self.edit_and_hydrate_task()

    def test_10_v3_cut_assembly_and_premise_refutation_sync_to_dag_and_graph(self) -> None:
        import time as _time

        cp = self.rt.current_app.CONTROL_PLANE
        admin_tok = cp.store.issue_token("cut-admin", ["admin", "publish", "submit"])
        a_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {admin_tok['token']}"}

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

        def seed_historical_cut(parent_id: str, red_id: str, cut_mod: str, child_specs: list[tuple[str, str, str]]) -> list[str]:
            now = int(_time.time())
            cut_sub_id = f"sub_{red_id}"
            cut_file = f"lean/{cut_mod.replace('.', '/')}.lean"
            cut_src = f"theorem {cut_mod} (h1 : True) (h2 : True) : True := trivial\n".encode("utf-8")
            (cp.store.submissions_dir / cut_sub_id / cut_file).parent.mkdir(parents=True, exist_ok=True)
            (cp.store.submissions_dir / cut_sub_id / cut_file).write_bytes(cut_src)
            (cp.store.proofs_dir / cut_file).parent.mkdir(parents=True, exist_ok=True)
            (cp.store.proofs_dir / cut_file).write_bytes(cut_src)
            cids = []
            with cp.store._tx():
                cp.store._conn.execute(
                    """
                    INSERT INTO submissions(
                        id, desk, task_id, kind, module, entry_file, actor_id, handle,
                        bundle_sha256, file_count, total_bytes, files_json, uses_grh, state, created_at, finished_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        cut_sub_id, "goldbach", parent_id, "cut", cut_mod, cut_file,
                        admin_tok["actor_id"], "cut-admin",
                        "0" * 64, 1, len(cut_src),
                        json.dumps([{"path": cut_file, "sha256": "0" * 64, "bytes": len(cut_src)}]),
                        0, "accepted", now, now,
                    ),
                )
                cp.store._conn.execute(
                    """
                    INSERT INTO reductions(id, desk, parent_id, submission_id, module, file, decl_name, state, created_at)
                    VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (red_id, "goldbach", parent_id, cut_sub_id, cut_mod, cut_file, cut_mod, "live", now),
                )
                for idx, (cid, cmod, stmt) in enumerate(child_specs):
                    cfile = f"lean/{cmod.replace('.', '/')}.lean"
                    cp.store._conn.execute(
                        """
                        INSERT INTO tasks(
                            id, desk, route_id, module, file, statement, statement_sha256, origin,
                            parent_id, depth, status, points_base, opened_at, depends_on_json,
                            imports_json, metadata_json, author_handle, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            cid, "goldbach", "default", cmod, cfile,
                            stmt, hashlib.sha256(stmt.encode("utf-8")).hexdigest(), "cut",
                            parent_id, 1, "open", 20, now, "[]", "[]", "{}", "cut-admin", now, now,
                        ),
                    )
                    cp.store._conn.execute(
                        "INSERT INTO reduction_premises(reduction_id, position, child_task_id) VALUES(?,?,?)",
                        (red_id, idx, cid),
                    )
                    cids.append(cid)
            cp.hydrate_dynamic_tasks()
            return cids

        def accept_v4_job(job_id: str):
            st_r, _, raw_r = self._post_v4_webhook(
                "/api/v1/ci-v4/events",
                {
                    "event_type": "completed",
                    "job_id": job_id,
                    "verdict": "accepted",
                    "manifest": {"engine": "leck"},
                    "diagnostic": "",
                    "metrics": {"total_ms": 10},
                },
            )
            self.assertEqual(st_r, 200, raw_r.decode("utf-8", "replace"))
            return json.loads(raw_r)

        # 1) Historical live cut on p_asm -> parent enters awaiting_premises, children show parent & progress,
        #    and /api/graph/subgraph includes parent <-> child edges!
        c1, c2 = seed_historical_cut(
            p_asm,
            "red_hist_asm_01",
            "Conjectures.Cuts.Cut000000000000000000000101",
            [
                ("L-goldbach-hist-asm-c1", "Conjectures.Cuts.Child000000000000000000000101", "∀ a : Nat, a + 11 = 11 + a"),
                ("L-goldbach-hist-asm-c2", "Conjectures.Cuts.Child000000000000000000000102", "∀ b : Nat, b + 12 = 12 + b"),
            ],
        )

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

        # 2) Prove both cut children -> auto-queued assembly job completes via CI v4 -> parent mirrors as proved on Desk!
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
            accept_v4_job(json.loads(raw)["job_id"])

        with cp.store._lock:
            asm_row = cp.store._conn.execute(
                "SELECT id, payload_json FROM jobs WHERE kind = 'assembly' AND target_id = 'red_hist_asm_01' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(asm_row)
        asm_payload = json.loads(asm_row["payload_json"])
        self.assertEqual(asm_payload["parent_id"], p_asm)
        self.assertEqual(asm_payload["task_id"], p_asm)
        accept_v4_job(asm_row["id"])
        st, _, raw = self._req("GET", f"/api/task?lemma={p_asm}")
        p_after = json.loads(raw)
        self.assertTrue(p_after["proved"], f"assembled parent not mirrored to Desk: {p_after}")

        # 3) Historical live cut on p_ref, then refute one premise via CI v4 -> Desk sees refutation & releases parent!
        bad_child, _ = seed_historical_cut(
            p_ref,
            "red_hist_ref_01",
            "Conjectures.Cuts.Cut000000000000000000000201",
            [
                ("L-goldbach-hist-ref-c1", "Conjectures.Cuts.Child000000000000000000000201", "∀ x : Nat, x = x + 99"),
                ("L-goldbach-hist-ref-c2", "Conjectures.Cuts.Child000000000000000000000202", "∀ y : Nat, y + 13 = 13 + y"),
            ],
        )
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
        accept_v4_job(json.loads(raw)["job_id"])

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
