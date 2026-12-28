import base64
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from deploy.web.control_plane.errors import StoreError
from deploy.web.control_plane.project_worker import Worker, start_workers
from deploy.web.projects import PROJECTS


class API:
    app_id = 27

    def __init__(self):
        self.actions = []
        self.issues = []
        self.base = "c"*40
        self.repo = dict(full_name=PROJECTS["liuxiv"]["repository"])

    def prepare(self, n, uid, path, data, body=""):
        self.tree = {}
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
        self.reviews.append(dict(id=10, user=dict(id=3), commit_id=self.head, body="verified", state="APPROVED"))

    def __call__(self, path, method="GET", data=None):
        n = self.pr["number"]
        if method != "GET":
            self.actions.append(path)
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
            issue = dict(data, number=20, performed_via_github_app=dict(id=self.app_id), state="open")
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
            return dict(workflow_run_id=55)
        if path == "actions/runs/55":
            return dict(id=55, event="workflow_dispatch", repository=self.repo, head_branch="main",
                        head_sha=self.base, path=".github/workflows/project-desk.yml",
                        display_title=f"Project PR {n} at {self.head}", status="completed", conclusion="success")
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
            spec.update(location="Section 2", goal="definition", acceptance="exact signature")
            self.source = spec["source"]
            self.api.prepare(10, 1, "research/projects/liuxiv/tasks/T000001.json", spec)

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
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        api.prepare(11, 2, task["directory"]+"Basic.lean", {}, "Closes #20")
        w.submit(2, 11)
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
        with w.transaction() as p:
            self.assertEqual(p.get("task", "T000001")["state"], "done")
            self.assertEqual(len(p.rows("credit")), 4)
            self.assertEqual(p.db.execute("SELECT SUM(points) FROM point_adjustments").fetchone()[0], 4)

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

    def test_preview_off(self):
        with patch.dict("os.environ", GOLDBACH_PROJECT_WORKER_ORIGIN="https://staging.goldbach.tech"):
            self.assertEqual(start_workers(None, "https://staging.goldbach.tech"), {})
            self.assertEqual(start_workers(None, "https://www.goldbach.tech"), {})
