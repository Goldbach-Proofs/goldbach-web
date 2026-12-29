"""Opt-in PR reconciliation. No GitHub network calls inside a database transaction."""
from contextlib import contextmanager
from datetime import datetime
import logging
import os
import threading
import time
import uuid

from ..projects import PROJECTS
from .errors import StoreError
from .project import Project, require
from .project_bridge import (register_pull, record_review, next_command, mark_verified, task_issue,
                             issue_status, validate_body)
from .project_github import GitHub, check_available, compatible_base, main_revision, snapshot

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
            project.member(uid)
        pr = self.api(f"pulls/{number}")
        require(pr["number"] == number)
        files, spec = snapshot(self.api, self.slug, self.cfg["root"], pr, uid)
        with self.transaction() as project:
            if spec is None:
                task = next((t for t in project.rows("task") if t.get("owner") == uid
                             and t["state"] == "claimed" and (files[0]["filename"] == t["single_file"]
                             or files[0]["filename"].startswith(t["directory"]))), None)
                require(task, "claim_required")
                spec = dict(kind="implementation", id=task["id"], revision=task["revision"])
            p = register_pull(project, pr, files, spec)
            return dict(project=self.slug, pr=number, state=p["state"], head=p["sha"])

    def activate(self):
        # Verify the real installation before exposing claims. No network calls
        # under the core writer lock or on the web application's startup path.
        self.api.check_installation()
        with self.store._tx():
            db = self.store._conn
            require(db.execute("SELECT 1 FROM main.desks WHERE slug=? AND visibility='public'",
                               (self.slug,)).fetchone(), "unpublished_desk")
            Project(db, self.slug, self.cfg, int(time.time()))
        if not self.stop.is_set():
            self.cfg["phase"] = "active"

    def loop(self):
        try:
            while not self.stop.is_set():
                try:
                    self.activate()
                    break
                except Exception as exc:
                    LOG.warning("Project %s in preview, integration unavailable (%s)",
                                self.slug, type(exc).__name__)
                    self.stop.wait(90)
            self.poll()
        finally:
            self.cfg["phase"] = "preview"

    def poll(self):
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
                self.sync_issues()
            except Exception as exc:
                LOG.warning("Project %s poll deferred (%s)", self.slug, type(exc).__name__)

    @contextmanager
    def lease(self, n):
        # Only one server replica may execute external writes for this PR or issue.
        owner = uuid.uuid4().hex
        with self.transaction() as project:
            lease = project.get("worker", n)
            acquired = not lease or lease["until"] <= project.now
            if acquired:
                project.save("worker", n, dict(owner=owner, until=project.now+300))
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            with self.transaction() as project:
                if project.get("worker", n)["owner"] == owner:
                    project.save("worker", n, dict(owner=owner, until=0))

    def sync(self, n):
        with self.lease(n) as acquired:
            if acquired:
                self._sync(n)

    def sync_issues(self):
        with self.transaction() as project:
            last = {m["id"]: m["status"] for m in project.rows("issue_sync")}
            pending = [t for t in project.rows("task") if t.get("proposal")
                       and last.get(t["id"]) != issue_status(project, t)]
        for t in pending:
            if self.stop.is_set():
                return
            try:
                with self.lease(t["id"]) as acquired:
                    if not acquired:
                        continue
                    with self.transaction() as project:
                        task = project.get("task", t["id"])
                        status = issue_status(project, task)
                        if (project.get("issue_sync", t["id"]) or {}).get("status") == status:
                            continue
                    self.update_issue(task, status)
            except Exception as exc:
                LOG.warning("Project %s issue %s deferred (%s)", self.slug, t["issue"],
                            exc.code if isinstance(exc, StoreError) else type(exc).__name__)

    def owns_issue(self, issue):
        if "pull_request" in issue:
            return False
        app = issue.get("performed_via_github_app")
        if app is not None:
            return app.get("id") == self.api.app_id
        user = issue.get("user") or {}
        return user.get("type") == "Bot" and user.get("id") == self.api.issue_bot_id()

    def update_issue(self, task, status):
        path = f"issues/{task['issue']}"
        issue = self.api(path)
        marker = f"<!-- project:{self.slug}/{task['id']}@{task['revision']} -->"
        text = issue.get("body") or ""
        require(issue["number"] == task["issue"] and self.owns_issue(issue)
                and text.startswith(marker + "\n"), "wrong_issue")
        start, end = "\n\n<!-- project-status -->\n", "\n<!-- /project-status -->"
        require(text.count(start) == text.count(end) <= 1, "invalid_status_markers")
        prefix, _, rest = text.partition(start)
        previous, _, suffix = rest.partition(end)
        require(start not in text or (end in rest and "\n" not in previous), "invalid_status_markers")
        updated = prefix + start + "**Status** · " + status + end + suffix
        if updated != text:
            response = self.api(path, "PATCH", dict(body=updated))
            require(response.get("body") == updated, "issue_sync_failed")
        with self.transaction() as project:
            project.save("issue_sync", task["id"], dict(id=task["id"], status=status))

    def _sync(self, n):
        api = self.api
        pr = api(f"pulls/{n}")
        head = pr["head"]["sha"]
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
        for review in sorted(reviews, key=lambda r: (r.get("submitted_at") or "", r["id"])):
            if review["state"] in ("APPROVED", "DISMISSED", "CHANGES_REQUESTED"):
                submitted = int(datetime.fromisoformat(review["submitted_at"].replace("Z", "+00:00")).timestamp())
                latest[review["user"]["id"]] = dict(review, submitted=submitted)
        with self.transaction() as project:
            p = project.get("pr", n)
            require(p["sha"] == head, "stale_revision")
            if "report" in p["spec"]:
                lines = (pr.get("body") or "").strip().splitlines()
                if "\n".join(lines[1:]).strip() != p["spec"]["report"]:
                    p.update(state="outdated", reason="report_requires_new_commit")
                    project.save("pr", n, p)
                    return
            validate_body(project, pr, p["spec"])
            for uid, r in latest.items():
                if uid == p["author"] or r["commit_id"] != head:
                    continue
                m = project.get("member", uid)
                if r["state"] == "DISMISSED" or (m and
                        max(p["registered"], m["joined"]) <= r["submitted"] < m["expires"] and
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
            if cmd["action"] == "validate_specification":
                project.verify(n, head, True)
                return
        # GitHub keeps the PR's original base snapshot even after main advances.
        base = main_revision(api)
        if cmd["action"] == "merge":
            if p["kind"] == "proposal":
                check_available(api, base, self.cfg["root"], p["spec"]["module"])
            eligible = p["kind"] == "proposal" or (receipt and receipt.get("run") and receipt["head"] == head
                       and compatible_base(api, receipt["base"], base, self.cfg["root"]))
            with self.transaction() as project:
                require(project.get("pr", n) == p, "stale_revision")
                if not eligible:
                    p["state"] = "ci"
                    project.save("pr", n, p)
                    return
                project.save("intent", n, dict(head=head, base=base))
            reply = api(f"pulls/{n}/merge", "PUT", dict(sha=head, merge_method="squash"))
            require(reply["merged"], "merge_failed")
            return self.finish(api(f"pulls/{n}"))
        check = cmd["check"]
        same_review = receipt and (receipt["head"], receipt["review"]) == (head, check["external_id"])
        if same_review and receipt.get("run"):
            run = api("actions/runs/" + str(receipt["run"]))
            if run["status"] != "completed":
                return
            original = receipt["base"]
            if run["head_sha"] == original and compatible_base(api, original, base, self.cfg["root"]):
                with self.transaction() as project:
                    mark_verified(project, n, head, run, receipt["run"], original)
                return
        # A disabled workflow can reject dispatch after accepting the review check.
        # Persist the check so retries do not flood the PR. A check alone never verifies a proof.
        if not same_review or receipt.get("run"):
            created = api("check-runs", "POST", check)
            require(created["app"]["id"] == api.app_id, "wrong_app")
            with self.transaction() as project:
                project.save("dispatch", n, dict(head=head, base=base, review=check["external_id"], run=None))
        result = api("actions/workflows/project-desk.yml/dispatches", "POST",
                     dict(ref="main", inputs=cmd["inputs"]))
        with self.transaction() as project:
            project.save("dispatch", n, dict(head=head, base=base, review=check["external_id"],
                                              run=result["workflow_run_id"]))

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
                          and self.owns_issue(i)), None)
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
    enabled = {name.strip() for name in os.environ.get("GOLDBACH_ACTIVE_PROJECTS", "").split(",")}
    for slug, cfg in PROJECTS.items():
        if slug not in enabled:
            continue
        try:
            worker = Worker(store, slug, cfg, GitHub(cfg["repository"]))
            worker.thread.start()
            workers[slug] = worker
        except (KeyError, ValueError, RuntimeError) as exc:
            LOG.warning("Project %s remains in preview (%s)", slug, type(exc).__name__)
    return workers
