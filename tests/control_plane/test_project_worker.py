import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.project_github import GitHub, PERMISSIONS
from deploy.web.control_plane.project_worker import Worker, start_workers
from deploy.web.projects import PROJECTS
from tests.control_plane.project_fixtures import PLAN, REPORT


class API:
    app_id = 27

    def issue_bot_id(self):
        return 501

    def __init__(self):
        self.actions = []
        self.issues = []
        self.base = "c"*40
        self.run_status = "completed"
        self.upstream = dict(status="added", filename="lean/Conjectures/Other/Result.lean")
        self.repo = dict(full_name=PROJECTS["liuxiv"]["repository"])

    def prepare(self, n, uid, path, data, body=""):
        self.tree = {self.base: dict(tree=[], truncated=False)}
        self.content = base64.b64encode(json.dumps(data).encode()).decode()
        self.path = path
        self.head = f"{n:040x}"
        self.pr = dict(number=n, head=dict(sha=self.head), base=dict(repo=self.repo, ref="main", sha=self.base),
                       body=body, changed_files=1, state="open", merged=False, draft=False, user=dict(id=uid))
        self.reviews = []
        tree = self.head
        for i, part in enumerate(path.split("/")):
            mode = "100644" if part.endswith((".lean", ".json")) else "040000"
            entry = dict(path=part, sha=str(i+1)*40, mode=mode, size=100)
            self.tree[tree] = dict(tree=[entry], truncated=False)
            tree = entry["sha"]
        self.file = dict(status="added", filename=path, sha=tree)

    def approve(self):
        self.reviews.append(dict(id=10, user=dict(id=3), commit_id=self.head, body="verified", state="APPROVED",
                                 submitted_at=datetime.now(timezone.utc).isoformat()))

    def __call__(self, path, method="GET", data=None):
        n = self.pr["number"]
        if method != "GET":
            self.actions.append(path)
        if path == "git/ref/heads/main":
            return dict(ref="refs/heads/main", object=dict(type="commit", sha=self.base))
        if path == f"pulls/{n}":
            return self.pr
        if path == f"pulls/{n}/files?per_page=100":
            return [self.file.copy()]
        if path.startswith("git/trees/"):
            return self.tree[path.split("/")[-1]]
        if path == "git/blobs/"+self.file["sha"]:
            return dict(encoding="base64", sha=self.file["sha"], content=self.content)
        if path == f"pulls/{n}/reviews?per_page=100":
            return self.reviews
        if path == f"pulls/{n}/merge":
            assert data["sha"] == self.head and method == "PUT"
            self.pr.update(state="closed", merged=True)
            return self.pr
        if path.startswith("issues?"):
            return self.issues
        if path == "issues" and method == "POST":
            issue = dict(data, number=20, performed_via_github_app=None,
                         user=dict(id=501, type="Bot"), state="open")
            self.issues.append(issue)
            return issue
        if path == "issues/20":
            if data:
                self.issues[0].update(data)
            return self.issues[0]
        if path == "check-runs":
            assert data["head_sha"] == self.head
            return dict(app=dict(id=self.app_id))
        if path == "actions/workflows/project-desk.yml/dispatches":
            assert data["ref"] == "main" and data["inputs"]["head"] == self.head
            self.assert_target = data["inputs"]["directory"]
            assert self.path == self.assert_target or (self.assert_target.endswith("/") and self.path.startswith(self.assert_target))
            if getattr(self, "disabled", False):
                raise RuntimeError("Actions disabled")
            self.dispatched = self.base
            return dict(workflow_run_id=55)
        if path.startswith("compare/"):
            after = self.base
            assert path == f"compare/{self.dispatched}...{after}"
            return dict(status="ahead", total_commits=1, commits=[dict(sha=after)],
                        base_commit=dict(sha=self.dispatched), merge_base_commit=dict(sha=self.dispatched),
                        files=[self.upstream])
        if path == "actions/runs/55":
            return dict(id=55, event="workflow_dispatch", repository=self.repo, head_branch="main",
                        head_sha=self.dispatched, path=".github/workflows/project-desk.yml",
                        display_title=f"Project PR {n} at {self.head}", status=self.run_status, conclusion="success")
        raise AssertionError(path)


class WorkerTest(unittest.TestCase):
    def setUp(self):
        cfg = dict(PROJECTS["liuxiv"], phase="active")
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        schema = Path(__file__).resolve().parents[1] / "fixtures" / "core-staging-schema.sql"
        db.executescript(schema.read_text(encoding="utf-8"))
        db.execute("INSERT INTO desks(slug,title_zh,title_en,created_at) VALUES ('liuxiv','','',1)")
        class Store:
            _conn = db
            def _tx(self):
                db.execute("BEGIN IMMEDIATE")
                return db
        self.api = API()
        self.worker = Worker(Store(), "liuxiv", cfg, self.api)
        with self.worker.transaction() as p:
            for i in (1,2,3):
                p.join(i, f"Member-{i}")
            spec = p.work(1)["template"]
            spec.update(plan=PLAN, module="GlobalFunctionField", location="Section 2", goal="definition", acceptance="exact signature")
            self.source = spec["source"]
            self.api.prepare(10, 1, "research/projects/liuxiv/tasks/T000001.json", spec)

    def test_repository_collision(self):
        api = self.api
        api.tree[api.base] = dict(tree=[dict(path="lean", mode="040000", sha="L")], truncated=False)
        api.tree["L"] = dict(tree=[dict(path="Conjectures", mode="040000", sha="C")], truncated=False)
        api.tree["C"] = dict(tree=[dict(path="Liuxiv", mode="040000", sha="D")], truncated=False)
        for name in ("globalfunctionfield.lean", "GlobalFunctionField"):
            api.tree["D"] = dict(tree=[dict(path=name)], truncated=False)
            with self.assertRaisesRegex(StoreError, "module taken"):
                self.worker.submit(1, 10)

    def test_two_members_swap_roles_and_cannot_approve_their_own_pr(self):
        w, api = self.worker, self.api
        # Both leases predate the end of exclusive roles.
        with w.transaction() as p:
            for uid, role in ((1, "architect"), (2, "developer")):
                p.save("member", uid, dict(p.member(uid), role=role))
        w.submit(1, 10)
        api.approve()
        review = api.reviews[0]
        review["user"]["id"] = 1
        w.sync(10)
        self.assertFalse(api.actions)
        review["user"]["id"] = 2
        review["state"] = "COMMENTED"
        w.sync(10)
        self.assertFalse(api.actions)
        review["state"] = "APPROVED"
        w.sync(10)
        w.sync(10)
        self.assertEqual(len(api.issues), 1)
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        api.prepare(11, 2, task["single_file"], {}, "Closes #20"+REPORT)
        w.submit(2, 11)
        api.approve()
        review = api.reviews[0]
        review["user"]["id"] = 2
        w.sync(11)
        self.assertNotIn("check-runs", api.actions)
        self.assertFalse(api.pr["merged"])
        review["user"]["id"] = 1
        w.sync(11)
        self.assertIn("check-runs", api.actions)
        self.assertFalse(api.pr["merged"])
        w.sync(11)
        w.sync(11)
        self.assertTrue(api.pr["merged"])
        with w.transaction() as p:
            self.assertEqual(sorted(c["uid"] for c in p.rows("credit")), [1, 1, 2, 2])

    def test_complete_cycle(self):
        w, api = self.worker, self.api
        with self.assertRaises(StoreError):
            w.submit(2, 10)
        w.submit(1, 10)
        w.sync(10)
        self.assertEqual(api.actions, [])
        api.approve()
        w.sync(10)
        with patch("deploy.web.control_plane.project.Project.merged", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                w.sync(10)
        w.sync(10)
        self.assertEqual(len(api.issues), 1)
        self.assertIn(self.source, api.issues[0]["body"])
        self.assertIn(PLAN["statement"], api.issues[0]["body"])
        self.assertIn("GlobalFunctionField", api.issues[0]["title"])
        w.sync_issues()
        self.assertIn("Ready to claim", api.issues[0]["body"])
        api.issues[0]["body"] += "\nHuman notes"
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        w.sync_issues()
        self.assertIn("Claimed by `Member-2`", api.issues[0]["body"])
        self.assertNotIn("Ready to claim", api.issues[0]["body"])
        writes = len(api.actions)
        w.sync_issues()
        self.assertEqual(writes, len(api.actions))
        api.prepare(11, 2, task["single_file"], {}, "Closes #20"+REPORT)
        w.submit(2, 11)
        w.sync_issues()
        self.assertIn("Implementation in #11", api.issues[0]["body"])
        with w.transaction() as p:
            self.assertEqual(p.work(3)["approved_task"]["revision"], task["revision"])
        w.sync(11)
        self.assertNotIn("check-runs", api.actions)
        api.approve()
        w.sync(11)
        self.assertEqual(api.actions[-2:], ["check-runs", "actions/workflows/project-desk.yml/dispatches"])
        w.sync(11)
        w.sync(11)
        w.sync(11)
        self.assertEqual(api.issues[0]["state"], "closed")
        w.sync_issues()
        self.assertIn("Merged in #11", api.issues[0]["body"])
        self.assertTrue(api.issues[0]["body"].endswith("\nHuman notes"))
        self.assertEqual(api.issues[0]["body"].count("<!-- project-status -->"), 1)
        with w.transaction() as p:
            self.assertEqual(p.get("task", "T000001")["state"], "done")
            self.assertEqual(p.get("task", "T000001")["report"], REPORT.strip())
            self.assertEqual(len(p.rows("credit")), 4)
            self.assertEqual(p.db.execute("SELECT SUM(points) FROM point_adjustments").fetchone()[0], 4)

    def reviewed_implementation(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        w.sync(10)
        w.sync(10)
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        api.prepare(11, 2, task["directory"]+"Basic.lean", {}, "Closes #20"+REPORT)
        w.submit(2, 11)
        api.approve()
        w.sync(11)

    def test_dispatch_retry_reuses_review_check_and_never_merges_without_run(self):
        w, api = self.worker, self.api
        api.disabled = True
        with self.assertRaisesRegex(RuntimeError, "Actions disabled"):
            self.reviewed_implementation()
        with w.transaction() as p:
            self.assertIsNone(p.get("dispatch", 11)["run"])
            self.assertEqual(p.get("pr", 11)["state"], "ci")
        api.disabled = False
        w.sync(11)
        self.assertFalse(api.pr["merged"])
        self.assertEqual(api.actions.count("check-runs"), 1)
        with w.transaction() as p:
            self.assertEqual(p.get("dispatch", 11)["run"], 55)

    def test_other_desks_do_not_starve_running_verification(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.base = "d"*40
        api.run_status = "in_progress"
        w.sync(11)
        api.run_status = "completed"
        w.sync(11)
        api.base = "e"*40
        w.sync(11)
        self.assertEqual(api.actions.count("check-runs"), 1)
        self.assertTrue(api.pr["merged"])

    def test_stale_pr_base_does_not_override_live_main(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.base = "e"*40
        api.upstream["filename"] = "research/projects/liuxiv/tasks/T000012.json"
        w.sync(11)
        w.sync(11)
        self.assertEqual(api.actions.count("check-runs"), 1)
        self.assertTrue(api.pr["merged"])

    def test_unrelated_edits_and_project_changes_require_a_new_run(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.base = "d"*40
        api.upstream["status"] = "modified"
        w.sync(11)
        self.assertEqual(api.actions.count("check-runs"), 2)
        w.sync(11)
        api.base = "e"*40
        api.upstream.update(status="added", filename="lean/Conjectures/Liuxiv/Other.lean")
        w.sync(11)
        w.sync(11)
        self.assertEqual(api.actions.count("check-runs"), 3)
        self.assertFalse(api.pr["merged"])

    def test_report_edit_invalidates_the_approved_head(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.pr["body"] += " altered"
        w.sync(11)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 11)["state"], "outdated")
        self.assertFalse(api.pr["merged"])
        with self.assertRaisesRegex(StoreError, "report requires new commit"):
            w.submit(2, 11)

    def test_revoke_before_merge_and_revise(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        w.sync(10)
        api.reviews[0]["state"] = "DISMISSED"
        w.sync(10)
        api.pr["head"]["sha"] = "b"*40
        w.sync(10)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 10)["state"], "outdated")
        self.assertFalse(api.actions)

    def test_approval_must_follow_registration_and_body_is_rechecked(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        api.reviews[0]["submitted_at"] = "2020-01-01T00:00:00Z"
        w.sync(10)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 10)["state"], "review")
        api.approve()
        api.reviews[-1]["id"] = 9
        w.sync(10)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 10)["state"], "verified")
        api.pr["body"] = "Closes #999"
        with self.assertRaises(StoreError):
            w.sync(10)
        self.assertFalse(api.actions)

    def test_only_the_authenticated_app_or_its_bot_can_own_an_issue(self):
        w = self.worker
        self.assertTrue(w.owns_issue(dict(performed_via_github_app=dict(id=self.api.app_id))))
        self.assertTrue(w.owns_issue(dict(user=dict(type="Bot", id=501))))
        for user in (None, dict(type="User", id=501), dict(type="Bot", id=502)):
            self.assertFalse(w.owns_issue(dict(user=user)))
        self.assertFalse(w.owns_issue(dict(user=dict(type="Bot", id=501), pull_request={})))

    def test_signed_app_bot_lookup(self):
        with patch.dict("os.environ", GOLDBACH_PROJECT_APP_ID="27", GOLDBACH_PROJECT_INSTALLATION_ID="31",
                        GOLDBACH_PROJECT_KEY_B64="fixture"), patch("deploy.web.control_plane.project_github.jwt",
                        return_value="signed"), patch("deploy.web.control_plane.project_github.request") as request:
            api = GitHub("org/repo")
            api.token = "installation"
            request.side_effect = [dict(id=27, slug="desk"), dict(type="Bot", id=501, login="desk[bot]")]
            self.assertEqual(api.issue_bot_id(), 501)
            self.assertEqual(api.issue_bot_id(), 501)
            self.assertEqual(request.call_count, 2)
            request.assert_called_with("users/desk%5Bbot%5D", "installation")

    def test_expired_claim_and_foreign_issue(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        w.sync(10)
        w.sync(10)
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        w.sync_issues()
        self.assertIn("Claimed by", api.issues[0]["body"])
        with patch("deploy.web.control_plane.project_worker.time.time", return_value=task["until"]+1):
            w.sync_issues()
            self.assertIn("Ready to claim", api.issues[0]["body"])
        api.issues[0]["performed_via_github_app"] = dict(id=9000)
        writes = len(api.actions)
        with self.assertRaises(StoreError):
            w.update_issue(task, "Claimed by someone else")
        self.assertEqual(len(api.actions), writes)

    def test_preview_off(self):
        with patch.dict("os.environ", GOLDBACH_PROJECT_WORKER_ORIGIN="https://staging.goldbach.tech"):
            self.assertEqual(start_workers(None, "https://staging.goldbach.tech"), {})
            self.assertEqual(start_workers(None, "https://www.goldbach.tech"), {})

    def test_explicit_activation_requires_origin_project_and_healthy_workflow(self):
        origin = "https://www.goldbach.tech"
        selected = dict(PROJECTS["liuxiv"], phase="preview")
        other = dict(selected)
        with patch.dict(PROJECTS, {"liuxiv": selected, "second": other}, clear=True), \
             patch.dict("os.environ", GOLDBACH_PROJECT_WORKER_ORIGIN=origin,
                        GOLDBACH_ACTIVE_PROJECTS="liuxiv", GOLDBACH_PROJECT_APP_ID="27",
                        GOLDBACH_PROJECT_INSTALLATION_ID="31"), \
             patch("threading.Thread.start"):
            self.assertEqual(start_workers(None, "https://staging.goldbach.tech"), {})
            workers = start_workers(self.worker.store, origin)
            self.assertEqual(list(workers), ["liuxiv"])
            worker = workers["liuxiv"]
            self.assertEqual(selected["phase"], "preview")
            with patch.object(GitHub, "__call__", return_value={"state": "disabled_manually",
                                                               "path": ".github/workflows/project-desk.yml"}):
                with self.assertRaises(StoreError):
                    worker.activate()
            self.assertEqual(selected["phase"], "preview")
            with patch.object(GitHub, "__call__", side_effect=[
                {"state": "active", "path": ".github/workflows/project-desk.yml"},
                {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "c"*40}},
            ]):
                worker.activate()
            self.assertEqual(selected["phase"], "active")
            self.assertEqual(other["phase"], "preview")
            worker.stop.set()
            worker.loop()
            self.assertEqual(selected["phase"], "preview")

    def test_installation_token_scope_is_checked(self):
        with patch.dict("os.environ", GOLDBACH_PROJECT_APP_ID="27", GOLDBACH_PROJECT_INSTALLATION_ID="31",
                        GOLDBACH_PROJECT_KEY_B64="fixture"), \
             patch("deploy.web.control_plane.project_github.jwt", return_value="fixture"), \
             patch("deploy.web.control_plane.project_github.request") as request:
            api = GitHub("org/repo")
            for repos, permissions in [(["org/repo", "org/other"], PERMISSIONS), (["org/repo"], {})]:
                request.return_value = dict(repositories=[dict(full_name=r) for r in repos], permissions=permissions)
                with self.assertRaises(StoreError):
                    api.check_installation()
                self.assertEqual(request.call_args.args[-1], dict(repositories=["repo"], permissions=PERMISSIONS))
            self.assertEqual(api.refresh, 0)
