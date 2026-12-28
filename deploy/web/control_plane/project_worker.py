"""Opt-in PR reconciliation. No GitHub network calls inside a database transaction."""
from contextlib import contextmanager
import logging
import os
import threading
import time
import uuid

from ..projects import PROJECTS
from .errors import StoreError
from .project import Project, require
from .project_bridge import register_pull, record_review, next_command, mark_verified, task_issue
from .project_github import GitHub, snapshot

LOG = logging.getLogger(__name__)


class Worker:
    def __init__(self, store, slug, cfg, api):
        self.store, self.slug, self.cfg, self.api = store, slug, cfg, api
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True, name="project-"+slug)

    @contextmanager
    def transaction(self):
        require(self.cfg["phase"] == "active", "preview")
        with self.store._tx():
            yield Project(self.store._conn, self.slug, self.cfg, int(time.time()))

    def submit(self, uid, number):
        require(type(number) is int and 0 < number < 10**10, "invalid_pr")
        with self.transaction() as project:
            member = project.member(uid)
            require(member["role"] in ("architect", "developer"), "wrong_role")
        pr = self.api(f"pulls/{number}")
        require(pr["number"] == number)
        files, spec = snapshot(self.api, self.slug, self.cfg["root"], pr, uid)
        with self.transaction() as project:
            if spec is None:
                task = next((t for t in project.rows("task") if t.get("owner") == uid
                             and t["state"] == "claimed" and files[0]["filename"].startswith(t["directory"])), None)
                require(task, "claim_required")
                spec = dict(kind="implementation", id=task["id"], revision=task["revision"])
            p = register_pull(project, pr, files, spec)
            return dict(project=self.slug, pr=number, state=p["state"], head=p["sha"])

    def loop(self):
        while not self.stop.wait(30):
            try:
                with self.transaction() as project:
                    numbers = [r["number"] for r in project.rows("pr")
                               if r["state"] not in ("merged", "closed")]
                for number in numbers:
                    if self.stop.is_set():
                        return
                    try:
                        self.sync(number)
                    except Exception as exc:
                        LOG.warning("Project %s PR %s deferred (%s)", self.slug, number,
                                    exc.code if isinstance(exc, StoreError) else type(exc).__name__)
            except Exception as exc:
                LOG.warning("Project %s poll deferred (%s)", self.slug, type(exc).__name__)

    def sync(self, n):
        # Only one server replica may execute external writes for this PR.
        owner = uuid.uuid4().hex
        with self.transaction() as project:
            lease = project.get("worker", n)
            if lease and lease["until"] > project.now:
                return
            project.save("worker", n, dict(owner=owner, until=project.now+300))
        try:
            self._sync(n)
        finally:
            with self.transaction() as project:
                if project.get("worker", n)["owner"] == owner:
                    project.save("worker", n, dict(owner=owner, until=0))

    def _sync(self, n):
        api = self.api
        pr = api(f"pulls/{n}")
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        require(pr["number"] == n and pr["base"]["ref"] == "main"
                and pr["base"]["repo"]["full_name"] == self.cfg["repository"], "wrong_repository")
        with self.transaction() as project:
            p = project.get("pr", n)
            if not p or p["state"] in ("merged", "closed"):
                return
            if pr["merged"]:
                require(p["sha"] == head and p["state"] == "verified", "unverified_merge")
            if p["sha"] != head or pr["draft"] or (pr["state"] == "closed" and not pr["merged"]):
                p["state"] = "closed" if pr["state"] == "closed" else "outdated"
                project.save("pr", n, p)
                if p["state"] == "closed" and p["kind"] == "implementation":
                    t = project.get("task", p["task"])
                    if t.get("delivery") == n:
                        t.pop("delivery")
                        t.update(state="published", owner=None)
                        project.save("task", p["task"], t)
                return
            if p["state"] in ("failed", "outdated"):
                return
        if pr["merged"]:
            return self.finish(pr)
        reviews = api(f"pulls/{n}/reviews?per_page=100")
        require(len(reviews) < 100, "incomplete_review_history")
        latest = {}
        for review in sorted(reviews, key=lambda r: r["id"]):
            if review["state"] in ("APPROVED", "DISMISSED", "CHANGES_REQUESTED"):
                latest[review["user"]["id"]] = review
        with self.transaction() as project:
            p = project.get("pr", n)
            require(p["sha"] == head, "stale_revision")
            for uid, r in latest.items():
                if uid == p["author"] or r["commit_id"] != head:
                    continue
                m = project.get("member", uid)
                if r["state"] == "DISMISSED" or (m and m["role"] == "reviewer" and
                        m["expires"] > project.now and (r.get("body") or "").strip()):
                    record_review(project, n, r)
            p = project.get("pr", n)
            if p["state"] not in ("ci", "verified"):
                return
            require(not any(r["state"] == "CHANGES_REQUESTED" for r in latest.values()), "changes_requested")
            for uid, approval in p["reviews"].items():
                r = latest.get(int(uid))
                require(r and r["id"] == approval["id"] and r["state"] == "APPROVED"
                        and r["commit_id"] == head, "review_required")
            cmd = next_command(project, n)
            receipt = project.get("dispatch", n)
            if p["kind"] == "implementation":
                task = project.get("task", p["task"])
                require((pr.get("body") or "").strip() == f"Closes #{task['issue']}", "wrong_issue")
            if cmd["action"] == "validate_specification":
                project.verify(n, head, True)
                return
            if cmd["action"] == "merge":
                if p["kind"] == "implementation" and (not receipt or receipt["base"] != base):
                    p["state"] = "ci"
                    project.save("pr", n, p)
                    return
                project.save("intent", n, dict(head=head, base=base))
        if cmd["action"] == "merge":
            reply = api(f"pulls/{n}/merge", "PUT", dict(sha=head, merge_method="squash"))
            require(reply["merged"], "merge_failed")
            return self.finish(api(f"pulls/{n}"))
        check = cmd["check"]
        if not receipt or (receipt["head"], receipt["base"], receipt["review"]) != (head, base, check["external_id"]):
            created = api("check-runs", "POST", check)
            require(created["app"]["id"] == api.app_id, "wrong_app")
            result = api("actions/workflows/project-desk.yml/dispatches", "POST",
                         dict(ref="main", inputs=cmd["inputs"]))
            with self.transaction() as project:
                project.save("dispatch", n, dict(head=head, base=base, review=check["external_id"],
                                                  run=result["workflow_run_id"]))
            return
        run = api("actions/runs/" + str(receipt["run"]))
        if run["status"] == "completed":
            with self.transaction() as project:
                mark_verified(project, n, head, run, receipt["run"], base)

    def finish(self, pr):
        api = self.api
        n, head = pr["number"], pr["head"]["sha"]
        require(pr["merged"] and pr["base"]["ref"] == "main" and
                pr["base"]["repo"]["full_name"] == self.cfg["repository"], "invalid_merge")
        with self.transaction() as project:
            p = project.get("pr", n)
            require(p["state"] == "verified" and p["sha"] == head and
                    (project.get("intent", n) or {}).get("head") == head, "unverified_merge")
            if p["kind"] == "proposal":
                body = task_issue(project, n, pr)
            else:
                issue = project.get("task", p["task"])["issue"]
        if p["kind"] == "proposal":
            marker = body["body"].splitlines()[0]
            recent = api("issues?state=all&per_page=100&sort=updated&direction=desc")
            found = next((i for i in recent if (i.get("body") or "").startswith(marker)
                          and (i.get("performed_via_github_app") or {}).get("id") == api.app_id), None)
            if not found:
                found = api("issues", "POST", body)
            issue = found["number"]
        else:
            current = api(f"issues/{issue}")
            if current["state"] != "closed":
                api(f"issues/{issue}", "PATCH", dict(state="closed", state_reason="completed"))
        with self.transaction() as project:
            project.merged(n, head, issue)


def start_workers(store, origin):
    workers = {}
    if not origin or origin != os.environ.get("GOLDBACH_PROJECT_WORKER_ORIGIN"):
        return workers
    for slug, cfg in PROJECTS.items():
        if cfg["phase"] == "active":
            worker = Worker(store, slug, cfg, GitHub(cfg["repository"]))
            with worker.transaction():
                pass
            workers[slug] = worker
            worker.thread.start()
    return workers
