"""Opt-in PR reconciliation. No GitHub network calls inside a database transaction."""
from contextlib import contextmanager
from datetime import datetime
import logging
import os
import threading
import time
import uuid
from urllib.error import HTTPError

from ..projects import PROJECTS
from .errors import StoreError
from .project import Project, require
from . import project_ci
from .. import project_rewards, project_claims as claims
from .ci_v4 import CiV4Client
from .project_bridge import register_pull, record_review, next_command, validate_body
from .project_github import GitHub, check_available, compatible_base, main_revision, snapshot

LOG = logging.getLogger(__name__)


class Worker:
    def __init__(self, store, slug, cfg, api, ci=None):
        self.ci = ci or CiV4Client()
        self.store, self.slug, self.cfg, self.api = store, slug, cfg, api
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True, name="project-"+slug)

    @contextmanager
    def _store_tx(self):
        if hasattr(self.store, "_project_epoch"):
            with self.store._tx(catalogue=False, project=True):
                yield
        elif hasattr(self.store, "_catalogue_epoch"):
            with self.store._tx(catalogue=False):
                yield
        else:
            with self.store._tx():
                yield

    @contextmanager
    def readonly(self):
        require(self.cfg["phase"] == "active", "preview")
        read_core = getattr(self.store, "_read_core", None)
        if callable(read_core):
            with read_core() as db:
                yield Project(db, self.slug, self.cfg, int(time.time()), read_only=True)
        else:
            with self.transaction() as project:
                yield project

    @contextmanager
    def transaction(self):
        require(self.cfg["phase"] == "active", "preview")
        with self._store_tx():
            yield Project(self.store._conn, self.slug, self.cfg, int(time.time()))

    def submit(self, uid, number):
        require(type(number) is int and 0 < number < 10**10, "invalid_pr")
        with self.readonly() as project:
            project.member(uid)
        pr = self.api(f"pulls/{number}")
        require(pr["number"] == number)
        files, spec = snapshot(self.api, self.slug, self.cfg["root"], pr, uid)
        with self.transaction() as project:
            if spec is None:
                task = next((t for t in project.rows("task") if claims.find(t, uid, project.now)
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
        with self._store_tx():
            db = self.store._conn
            require(db.execute("SELECT 1 FROM main.desks WHERE slug=? AND visibility='public'",
                               (self.slug,)).fetchone(), "unpublished_desk")
            project_rewards.initialize(Project(db, self.slug, self.cfg, int(time.time())))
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
                with self.readonly() as project:
                    pending = [r for r in project.rows("pr") if r["state"] not in ("merged", "closed")]
                # Inspect pending CI results before polling idle revisions.
                priority = {"verified": 0, "ci": 1, "review": 2}
                for item in sorted(pending, key=lambda r: priority.get(r["state"], 3)):
                    number = item["number"]
                    if self.stop.is_set():
                        return
                    try:
                        if self.sync(number) == "verified" and not self.stop.is_set():
                            # Re-fetch the head, reviews and main before merging, without
                            # waiting another full poll cycle after a successful result.
                            self.sync(number)
                    except Exception as exc:
                        LOG.warning("Project %s PR %s deferred (%s)", self.slug, number,
                                    exc.code if isinstance(exc, StoreError) else type(exc).__name__)
            except Exception as exc:
                LOG.warning("Project %s poll deferred (%s)", self.slug, type(exc).__name__)

    @contextmanager
    def lease(self, n):
        # Serialize competing deliveries across replicas, including single-file vs directory PRs.
        owner = uuid.uuid4().hex
        with self.transaction() as project:
            p = project.get("pr", n)
            if p and p["kind"] == "implementation":
                n = "task/" + p["task"]
            pending = project.get("merging", p["task"]) if p and p["kind"] == "implementation" else None
            lease = project.get("worker", n)
            acquired = p and p["state"] not in ("merged", "closed") and (not lease or lease["until"] <= project.now)
            if acquired:
                project.save("worker", n, dict(owner=owner, until=project.now+300))
        if not acquired:
            yield False
            return
        try:
            yield (n, owner, p["task"], pending)
        finally:
            with self.transaction() as project:
                if project.get("worker", n)["owner"] == owner:
                    project.save("worker", n, dict(owner=owner, until=0))

    def sync(self, n):
        with self.lease(n) as acquired:
            if acquired:
                return self._sync(n, acquired)

    def _sync(self, n, lease):
        key, owner, task_id, pending = lease
        # A lost response can mean GitHub merged before the ledger committed.
        # Resolve that delivery before letting a sibling issue another PUT.
        if pending and pending["number"] != n:
            previous = self.api(f"pulls/{pending['number']}")
            require(previous["number"] == pending["number"], "wrong_pr")
            if previous["merged"]:
                return self.finish(previous)
            if pending["until"] > time.time():
                return
            with self.transaction() as project:
                require(project.get("merging", task_id) == pending, "stale_revision")
                project.save("merging", task_id, None)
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
                    items = claims.active(t, project.now)
                    if any(s.get("delivery") == n for s in items):
                        claims.update(t, [s for s in items if s.get("delivery") != n], project.now)
                        project.save("task", p["task"], t)
                return
            if p["state"] == "failed" and (project.get("dispatch", n) or {}).get("run"):
                # Recheck failed legacy runs once on the native verifier.
                p["state"] = "ci"
                project.save("pr", n, p)
            rejected = project.get("dispatch", n) if p["state"] == "failed" else None
            if p["state"] == "outdated":
                return
        if p["state"] == "failed":
            if not (rejected and rejected.get("error") == "precompiled_policy_violation"
                    and rejected.get("head") == head and not rejected.get("compiler_retry")
                    and not rejected.get("checked_rejection")):
                return
            checked = project_ci.inspect(self.ci, rejected)
            with self.transaction() as project:
                require(project.get("pr", n) == p and project.get("dispatch", n) == rejected, "stale_revision")
                if not checked.get("compiler_retry"):
                    project.save("dispatch", n, dict(rejected, checked_rejection=True))
                    return
                p.pop("reason", None)
                p["state"] = "ci"
                project.save("pr", n, p)
                project.save("dispatch", n, checked)
            # Continue through the ordinary current-head and review checks.
        if pr["merged"]:
            return self.finish(pr)
        reviews = api(f"pulls/{n}/reviews?per_page=100")
        require(len(reviews) < 100, "incomplete_review_history")
        latest = {}
        for review in sorted(reviews, key=lambda r: (r.get("submitted_at") or "", r["id"])):
            # Filter before reducing by reviewer. A late review of a previous
            # commit must neither mask a current approval nor veto this revision.
            if review["state"] in ("APPROVED", "DISMISSED", "CHANGES_REQUESTED"):
                require(review.get("commit_id"), "incomplete_review_history")
                if review["commit_id"] != head:
                    continue
                submitted = int(datetime.fromisoformat(review["submitted_at"].replace("Z", "+00:00")).timestamp())
                latest[review["user"]["id"]] = dict(review, submitted=submitted)
        with self.transaction() as project:
            p = project.get("pr", n)
            require(p["sha"] == head and p["state"] not in ("closed", "merged"), "stale_revision")
            if "report" in p["spec"]:
                lines = (pr.get("body") or "").strip().splitlines()
                if "\n".join(lines[1:]).strip() != p["spec"]["report"]:
                    p.update(state="outdated", reason="report_requires_new_commit")
                    project.save("pr", n, p)
                    return
            validate_body(project, pr, p["spec"])
            for uid, r in latest.items():
                if uid == p["author"]:
                    continue
                if r["state"] == "DISMISSED" or (
                        p["registered"] <= r["submitted"] and (r.get("body") or "").strip()
                        and project.review_member(uid, r["submitted"])):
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
                return "verified"
        # GitHub keeps the PR's original base snapshot even after main advances.
        base = main_revision(api)
        if cmd["action"] == "merge":
            module = p["spec"]["module"] if p["kind"] == "proposal" else cmd["module"]
            eligible = p["kind"] == "proposal" or (
                receipt and receipt.get("job_id") and receipt.get("phase") == "accepted"
                and receipt["head"] == head and receipt["review"] == cmd["review"]
                and compatible_base(api, receipt["base"], base, self.cfg["root"], module))
            if eligible:
                check_available(api, base, self.cfg["root"], module)
            with self.transaction() as project:
                require(project.get("pr", n) == p, "stale_revision")
                if not eligible:
                    project.save("dispatch", n, {})
                    p["state"] = "ci"
                    project.save("pr", n, p)
                    return
                lock = project.get("worker", key)
                require(lock["owner"] == owner and lock["until"] > project.now, "lease_expired")
                if p["kind"] == "implementation":
                    pending = project.get("merging", p["task"])
                    require(not pending or pending["number"] == n, "merge_pending")
                    if pending:
                        # Do not keep extending the deadline ahead of the other candidates.
                        if pending["until"] <= project.now:
                            project.save("merging", p["task"], None)
                        return
                    project.save("merging", p["task"], dict(number=n, until=project.now+300))
                project.save("intent", n, dict(head=head, base=base))
            try:
                reply = api(f"pulls/{n}/merge", "PUT", dict(sha=head, merge_method="squash"))
            except HTTPError as exc:
                # An explicit refusal is definitive. A timeout or server error is ambiguous.
                if exc.code not in (403, 404, 405, 409, 422):
                    raise
                reply = {"merged": False}
            if not reply["merged"] and p["kind"] == "implementation":
                with self.transaction() as project:
                    if project.get("worker", key)["owner"] == owner:
                        project.save("merging", p["task"], None)
            require(reply["merged"], "merge_failed")
            return self.finish(api(f"pulls/{n}"))
        same = receipt and receipt.get("head") == head and receipt.get("review") == cmd["review"]
        # Reconcile receipts recorded before the v4 status/phase distinction
        # was made explicit. An accepted job should never need another build.
        legacy_retry = same and receipt.get("phase") == "retry" and "terminal_status" not in receipt
        if same and receipt.get("job_id") and (legacy_retry or not receipt.get("retry")):
            result = project_ci.inspect(self.ci, receipt)
            if result.get("phase") == "accepted" and not compatible_base(
                    api, result["base"], base, self.cfg["root"], cmd["module"]):
                result.update(retry=True, phase="waiting_for_main")
        else:
            if same and receipt.get("retry_after", 0) > time.time():
                return
            attempt = receipt.get("attempt", 0) + 1 if same else 1
            result = project_ci.submit(self.ci, api, self.cfg, self.slug, pr, p, cmd, base, attempt)
            if same and receipt.get("compiler_retry"):
                result["compiler_retry"] = True
        with self.transaction() as project:
            require(project.get("pr", n) == p and project.get("dispatch", n) == receipt, "stale_revision")
            if result.get("retry"):
                result.update(head=head, review=cmd["review"],
                              retry_after=project.now + min(1800, 60 * 2**min(5, result["attempt"] - 1)))
            elif result.get("error"):
                p["reason"] = result["error"]
                if type(result.get("line")) is int:
                    p["source_line"] = result["line"]
                project.save("pr", n, p)
                project.verify(n, head, False)
            elif result.get("phase") == "accepted" and result.get("base"):
                p = project.verify(n, head, True)
            if result != receipt:
                project.save("dispatch", n, result)
            if p["state"] == "verified":
                return "verified"

    def finish(self, pr):
        n, head = pr["number"], pr["head"]["sha"]
        require(pr["merged"] and pr["base"]["ref"] == "main" and
                pr["base"]["repo"]["full_name"] == self.cfg["repository"], "invalid_merge")
        with self.transaction() as project:
            p = project.get("pr", n)
            require(p["state"] == "verified" and p["sha"] == head and
                    (project.get("intent", n) or {}).get("head") == head, "unverified_merge")
            project.merged(n, head)
            if p["kind"] == "implementation":
                project.save("merging", p["task"], None)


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
