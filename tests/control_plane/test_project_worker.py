import hashlib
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

    def __init__(self):
        self.actions = []
        self.jobs = []
        self.base = "c"*40
        self.run_status = "accepted"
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
            if mode == "100644":
                raw = base64.b64decode(self.content)
                entry["sha"] = hashlib.sha1(b"blob %d\0" % len(raw)+raw).hexdigest()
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
            if path == "git/trees/" + self.base and self.base not in self.tree:
                return dict(tree=[], truncated=False)
            return self.tree[path.split("/")[-1]]
        if path == "git/blobs/"+self.file["sha"]:
            return dict(encoding="base64", sha=self.file["sha"], content=self.content)
        if path == f"pulls/{n}/reviews?per_page=100":
            return self.reviews
        if path == f"pulls/{n}/merge":
            assert data["sha"] == self.head and method == "PUT"
            self.pr.update(state="closed", merged=True)
            return self.pr
        if path.startswith("compare/"):
            after = self.base
            assert path == f"compare/{self.dispatched}...{after}"
            return dict(status="ahead", total_commits=1, commits=[dict(sha=after)],
                        base_commit=dict(sha=self.dispatched), merge_base_commit=dict(sha=self.dispatched),
                        files=[self.upstream])
        raise AssertionError(path)

    def submit_job(self, meta, bundle):
        assert hashlib.sha256(bundle).hexdigest() == meta["bundle_sha256"]
        assert meta["kind"] == "verify_project"
        self.jobs.append(meta)
        self.dispatched = self.base
        return 202, dict(job_id=meta["job_id"])

    def get_job(self, job_id):
        assert job_id == self.jobs[-1]["job_id"]
        return 200, dict(self.jobs[-1], status=self.run_status, target_main_sha=self.dispatched,
                         worker_id="std", phase="completed" if self.run_status == "accepted" else "compiling",
                         verdict="accepted" if self.run_status == "accepted" else None)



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
        self.worker = Worker(Store(), "liuxiv", cfg, self.api, self.api)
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
        self.assertEqual(api.actions, ["pulls/10/merge"])
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        api.prepare(11, 2, task["single_file"], {}, "Task: liuxiv/T000001"+REPORT)
        w.submit(2, 11)
        api.approve()
        review = api.reviews[0]
        review["user"]["id"] = 2
        w.sync(11)
        self.assertFalse(api.jobs)
        self.assertFalse(api.pr["merged"])
        review["user"]["id"] = 1
        w.sync(11)
        self.assertTrue(api.jobs)
        self.assertFalse(api.pr["merged"])
        w.sync(11)
        w.sync(11)
        self.assertTrue(api.pr["merged"])
        with w.transaction() as p:
            self.assertEqual(sorted(c["uid"] for c in p.rows("credit")), [1, 1, 2, 2])

    def test_reward_clock_pays_once_after_native_verification(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        w.sync(10)
        w.sync(10)
        with w.transaction() as p:
            t = p.get("task", "T000001")
            t["published_at"] -= 9 * 180
            p.save("task", t["id"], t)
            task = p.claim(2, t["id"])
            self.assertEqual(task["locked"], 10)
        api.prepare(11, 2, task["single_file"], {}, "Task: liuxiv/T000001"+REPORT)
        w.submit(2, 11)
        with w.transaction() as p:
            pr = p.get("pr", 11)
            pr["review_start"] -= 900
            p.save("pr", 11, pr)
        api.approve()
        for _ in range(4):
            w.sync(11)
        with w.transaction() as p:
            self.assertEqual(p.get("credit", "11/2")["points"], 10)
            self.assertEqual(p.get("credit", "11/3")["points"], 2)
            self.assertEqual(p.db.execute("SELECT sum(points) FROM point_adjustments").fetchone()[0], 14)
        self.assertEqual(len(api.jobs), 1)

    def competing_deliveries(self):
        w = self.worker
        w.submit(1, 10)
        self.api.approve()
        w.sync(10)
        w.sync(10)
        apis = []
        for uid, n in ((2, 11), (1, 12)):
            with w.transaction() as p:
                t = p.claim(uid, "T000001")
            api = API()
            path = t["single_file"] if n == 11 else t["directory"] + "Tower.lean"
            api.prepare(n, uid, path, {}, "Task: liuxiv/T000001"+REPORT)
            w.api = w.ci = api
            w.submit(uid, n)
            apis.append(api)
        return apis

    def test_two_verified_results_one_merge_even_after_lost_reply(self):
        w = self.worker
        first, second = self.competing_deliveries()
        with w.transaction() as p:
            self.assertEqual(p.work(2)["task"]["delivery"], 11)
            self.assertEqual(p.work(1)["task"]["delivery"], 12)
            self.assertEqual(p.work(3)["ready"][0]["reward"]["pool"], "development")
            self.assertEqual(len(p.work(3)["review_queue"]), 2)
        for n, api in ((11, first), (12, second)):
            w.api = w.ci = api
            api.approve()
            w.sync(n)
            w.sync(n)
            with w.transaction() as p:
                self.assertEqual(p.get("pr", n)["state"], "verified")
        with w.lease(11):
            w.sync(12)
            self.assertFalse(second.actions)
        with patch.object(w, "finish", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            w.sync(12)
        self.assertTrue(second.pr["merged"])
        w.api = lambda path, *args: (second if path.startswith("pulls/12") else first)(path, *args)
        w.sync(11)
        w.sync(11)
        w.sync(12)
        self.assertEqual(second.actions, ["pulls/12/merge"])
        self.assertFalse(first.actions)
        with w.transaction() as p:
            task = p.get("task", "T000001")
            self.assertEqual((task["state"], task["owner"], task["delivery"]), ("done", 1, 12))
            self.assertEqual(task["files"], [second.path])
            self.assertFalse(p.work(2)["task"])
            self.assertEqual(p.work(2)["pulls"][0]["winner_pr"], 12)
            with self.assertRaises(StoreError):
                p.merged(11, first.head)
            self.assertEqual([c["uid"] for c in p.rows("credit") if c["role"] == "implementation"], [1])
            self.assertEqual(p.db.execute("SELECT sum(points) FROM point_adjustments").fetchone()[0], 4)

    def test_github_refusal_does_not_block_alternate_delivery(self):
        from urllib.error import HTTPError
        w = self.worker
        first, second = self.competing_deliveries()
        def conflict(path, method="GET", data=None):
            if method == "PUT":
                raise HTTPError(path, 405, "not mergeable", {}, None)
            return first(path, method, data)
        w.api, w.ci = conflict, first
        first.approve()
        w.sync(11)
        w.sync(11)
        with self.assertRaisesRegex(StoreError, "merge failed"):
            w.sync(11)
        w.api = w.ci = second
        second.approve()
        for _ in range(3):
            w.sync(12)
        self.assertTrue(second.pr["merged"])
        self.assertFalse(first.pr["merged"])

    def test_close_releases_only_one_candidate(self):
        w = self.worker
        first, second = self.competing_deliveries()
        second.pr["state"] = "closed"
        w.sync(12)
        with w.transaction() as p:
            self.assertFalse(p.work(1)["task"])
            self.assertEqual(p.work(2)["task"]["delivery"], 11)
            self.assertEqual(p.work(1)["ready"][0]["claim_count"], 1)
        w.api = w.ci = first
        first.approve()
        for _ in range(3):
            w.sync(11)
        self.assertTrue(first.pr["merged"])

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
        self.assertEqual(api.actions, ["pulls/10/merge"])
        with w.transaction() as p:
            task = p.claim(2, "T000001")
            self.assertIsNone(task["issue"])
        api.prepare(11, 2, task["single_file"], {}, "Task: liuxiv/T000001"+REPORT)
        w.submit(2, 11)
        api.approve()
        for _ in range(4):
            w.sync(11)
        self.assertEqual(api.actions, ["pulls/10/merge", "pulls/11/merge"])
        with w.transaction() as p:
            self.assertEqual(p.get("task", "T000001")["state"], "done")
            self.assertEqual(len(p.rows("credit")), 4)

    def reviewed_implementation(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        w.sync(10)
        w.sync(10)
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        api.prepare(11, 2, task["directory"]+"Basic.lean", {}, "Task: liuxiv/T000001"+REPORT)
        w.submit(2, 11)
        api.approve()
        w.sync(11)

    def test_reject_foreign_receipt_and_retry_legacy(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.jobs[-1]["bundle_sha256"] = "0"*64
        with self.assertRaises(StoreError):
            w.sync(11)
        with w.transaction() as p:
            p.save("dispatch", 11, dict(run=55, head=api.head, review="legacy"))
            p.verify(11, api.head, True)
        w.sync(11)
        w.sync(11)
        self.assertFalse(api.pr["merged"])
        self.assertEqual(len(api.jobs), 2)

    def test_retry_exact_compiler_metadata_rejection_once(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        with w.transaction() as p:
            p.verify(11, api.head, False)
            p.save("dispatch", 11, dict(p.get("dispatch", 11), error="precompiled_policy_violation"))
        def rejected(_job_id):
            return 200, dict(api.jobs[-1], status="rejected", verdict="rejected", phase="completed",
                             error_code="precompiled_policy_violation",
                             diagnostic="M: unsupported environment extension Lean.Compiler.LCNF.specExtension")
        with patch.object(api, "get_job", side_effect=rejected):
            w.sync(11)
            self.assertEqual(len(api.jobs), 2)
            w.sync(11)
            w.sync(11)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 11)["state"], "failed")
        self.assertEqual(len(api.jobs), 2)
        self.assertFalse(api.pr["merged"])

    def test_only_recognized_metadata_can_retry(self):
        from deploy.web.control_plane.project_ci import inspect
        self.reviewed_implementation()
        with self.worker.transaction() as p:
            receipt = p.get("dispatch", 11)
        for extension, allowed in (("Lean.Meta.congrKindsExt", True), ("custom.extension", False)):
            result = dict(self.api.jobs[-1], status="rejected", verdict="rejected", phase="completed",
                          error_code="precompiled_policy_violation",
                          diagnostic="M: unsupported environment extension " + extension)
            with patch.object(self.api, "get_job", return_value=(200, result)):
                self.assertEqual(bool(inspect(self.api, receipt).get("retry")), allowed)

    def test_native_status_and_phase_recover_without_duplicate_build(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        with w.transaction() as p:
            p.save("dispatch", 11, dict(p.get("dispatch", 11), phase="retry", retry=True))
        w.sync(11)
        w.sync(11)
        self.assertTrue(api.pr["merged"])
        self.assertEqual(len(api.jobs), 1)

    def test_other_desks_do_not_starve_running_verification(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.base = "d"*40
        api.run_status = "running"
        w.sync(11)
        api.run_status = "accepted"
        w.sync(11)
        api.base = "e"*40
        w.sync(11)
        self.assertEqual(len(api.jobs), 1)
        self.assertTrue(api.pr["merged"])

    def test_stale_pr_base_does_not_override_live_main(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.base = "e"*40
        api.upstream["filename"] = "research/projects/liuxiv/tasks/T000012.json"
        w.sync(11)
        w.sync(11)
        self.assertEqual(len(api.jobs), 1)
        self.assertTrue(api.pr["merged"])

    def test_parallel_sibling_is_safe_but_edits_are_not(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        api.base = "d"*40
        api.upstream["filename"] = "lean/Conjectures/Liuxiv/Other.lean"
        w.sync(11)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 11)["state"], "verified")
        api.base = "e"*40
        api.upstream["status"] = "modified"
        w.sync(11)
        w.sync(11)
        self.assertEqual(len(api.jobs), 2)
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

    def test_old_change_requests_cannot_mask_current_reviews_or_block_publication(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        approval = api.reviews[0]
        # One stale veto by a different reviewer, another by the same reviewer
        # submitted on an old commit after approving the current head.
        for uid in (2, 3):
            api.reviews.append(dict(approval, user=dict(id=uid), state="CHANGES_REQUESTED",
                                    commit_id="a"*40, id=11+uid))
        w.sync(10)
        w.sync(10)
        self.assertTrue(api.pr["merged"])
        with w.transaction() as p:
            task = p.claim(2, "T000001")
        api.prepare(11, 2, task["single_file"], {}, "Task: liuxiv/T000001"+REPORT)
        w.submit(2, 11)
        api.approve()
        api.reviews.append(dict(api.reviews[0], user=dict(id=1), state="CHANGES_REQUESTED",
                                commit_id="b"*40, id=14))
        w.sync(11)
        self.assertEqual(len(api.jobs), 1)
        with patch.object(w.stop, "wait", side_effect=[False, True]):
            w.poll()
        self.assertEqual(api.actions, ["pulls/10/merge", "pulls/11/merge"])
        self.assertEqual(len(api.jobs), 1)

    def test_current_objection_survives_late_review_on_older_head(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        approval = api.reviews[0]
        api.reviews.extend([
            dict(approval, user=dict(id=2), state="CHANGES_REQUESTED", id=11),
            dict(approval, user=dict(id=2), commit_id="f"*40, id=12),
        ])
        w.sync(10)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 10)["state"], "changes")
        self.assertFalse(api.actions)

    def test_approval_for_another_head_never_dispatches_or_merges(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        api.reviews[0]["commit_id"] = "a"*40
        w.sync(10)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 10)["state"], "review")
        self.assertFalse(api.actions)
        self.assertFalse(api.jobs)

    def test_current_objection_arriving_between_ci_and_merge_still_blocks(self):
        self.reviewed_implementation()
        w, api = self.worker, self.api
        w.sync(11)
        api.reviews.append(dict(api.reviews[0], user=dict(id=1), state="CHANGES_REQUESTED", id=11))
        w.sync(11)
        with w.transaction() as p:
            self.assertEqual(p.get("pr", 11)["state"], "changes")
        self.assertFalse(api.pr["merged"])

    def test_delayed_review_requires_membership_at_submission_not_at_poll(self):
        w, api = self.worker, self.api
        w.submit(1, 10)
        api.approve()
        with w.transaction() as p:
            exp = p.member(3)["expires"]
        with patch("time.time", return_value=exp+10):
            with w.transaction() as p:
                p.join(3, "Member-3")
            valid = api.reviews[0]["submitted_at"]
            api.reviews[0]["submitted_at"] = datetime.fromtimestamp(exp+5, timezone.utc).isoformat()
            w.sync(10)
            with w.transaction() as p:
                self.assertEqual(p.get("pr", 10)["state"], "review")
            api.reviews[0]["submitted_at"] = valid
            w.sync(10)
            with w.transaction() as p:
                self.assertEqual(p.get("pr", 10)["state"], "verified")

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

    def test_preview_off(self):
        with patch.dict("os.environ", GOLDBACH_PROJECT_WORKER_ORIGIN="https://staging.goldbach.tech"):
            self.assertEqual(start_workers(None, "https://staging.goldbach.tech"), {})
            self.assertEqual(start_workers(None, "https://www.goldbach.tech"), {})

    def test_explicit_activation_requires_origin_project_and_accessible_main(self):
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
            with patch.object(GitHub, "__call__", return_value={}):
                with self.assertRaises(StoreError):
                    worker.activate()
            self.assertEqual(selected["phase"], "preview")
            with patch.object(GitHub, "__call__", side_effect=[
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
