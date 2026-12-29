"""Project desk workflow. Callers supply authenticated identities and verified GitHub events."""
from __future__ import annotations

import json
import re

from ..projects import GUIDES
from .errors import StoreError

DDL = """CREATE TABLE IF NOT EXISTS project_entries (
    project TEXT NOT NULL,
    kind TEXT NOT NULL,
    key_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(project, kind, key_id)
)"""
LEASE = 3600


def require(condition, code="invalid_transition"):
    if not condition:
        raise StoreError(code, code.replace("_", " "), status=409)


def valid_module(name):
    """Basic shape only. Independent review checks the mathematical meaning."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Za-z0-9]{2,79}", name):
        return False
    return bool(re.search(r"[a-z].*[a-z]", name)) and not re.fullmatch(
        r"(?i)(?:test|temp|tmp|demo|example|foo|bar|baz|newfolder|folder|file|module|proof|"
        r"task|solution|submission|contributor[s]?|main|basic|untitled|placeholder|todo|aux|con|nul|prn)[0-9]*", name)


def imports(task):
    if task["state"] != "done":
        return []
    return ["import " + f.removeprefix("lean/").removesuffix(".lean").replace("/", ".")
            for f in sorted(task["files"])]


def _prefix(slug, kind):
    return f"project:v1:{slug}:{kind}:"


def entries(db, slug, kind):
    if getattr(db, "pg", None) is not None:
        # Match the impact ledger's indexed range and guard against collation differences.
        root = _prefix(slug, kind)
        prefix = root + "a:"
        rows = db.execute(
            "SELECT value_json FROM main.control_plane_settings WHERE key>=? AND key<? "
            "AND substr(key,1,?)=? ORDER BY key", (prefix, root+"b:", len(prefix), prefix))
    else:
        rows = db.execute("SELECT payload FROM project_entries WHERE project=? AND kind=? ORDER BY key_id",
                          (slug, kind))
    return [json.loads(r[0]) for r in rows.fetchall()]


class Project:
    """Run each command inside one core write transaction. Keep task desks untouched."""

    def __init__(self, db, slug, config, now):
        self.db, self.slug, self.config, self.now = db, slug, config, now
        # PostgreSQL's runtime role has DML only. Its existing writer transaction
        # already takes the core advisory lock. Preserve legacy SQLite project data.
        self.pg = getattr(db, "pg", None) is not None
        if not self.pg:
            db.execute(DDL)

    def get(self, kind, key):
        if self.pg:
            row = self.db.execute("SELECT value_json FROM main.control_plane_settings WHERE key=?",
                                  (_prefix(self.slug, kind)+"a:"+str(key),)).fetchone()
        else:
            row = self.db.execute(
                "SELECT payload FROM project_entries WHERE project=? AND kind=? AND key_id=?",
                (self.slug, kind, str(key))).fetchone()
        return json.loads(row[0]) if row else None

    def rows(self, kind):
        return entries(self.db, self.slug, kind)

    def save(self, kind, key, value):
        if self.pg:
            self.db.execute(
                """INSERT INTO main.control_plane_settings(key,value_json,note,updated_by,updated_at)
                   VALUES(?,?,?,'project_desk',?) ON CONFLICT(key) DO UPDATE SET
                   value_json=excluded.value_json, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
                (_prefix(self.slug, kind)+"a:"+str(key), json.dumps(value, ensure_ascii=False),
                 f"{self.slug} {kind}", self.now))
            return value
        self.db.execute(
            "INSERT INTO project_entries(project,kind,key_id,payload) VALUES(?,?,?,?) "
            "ON CONFLICT(project,kind,key_id) DO UPDATE SET payload=excluded.payload",
            (self.slug, kind, str(key), json.dumps(value, ensure_ascii=False)))
        return value

    def member(self, uid, role=None):
        m = self.get("member", uid)
        require(m and m["expires"] > self.now, "join_required")
        require(not role or role == m["role"], "wrong_role")
        return m

    def join(self, uid, handle):
        old = self.get("member", uid)
        if old and old["expires"] > self.now:
            return old
        require(type(uid) is int and uid > 0 and re.fullmatch(r"[A-Za-z0-9-]{1,39}", handle), "github_required")
        members = self.rows("member")
        active = [m["role"] for m in members if m["expires"] > self.now]
        weights = self.config["weights"]
        role = min(weights, key=lambda r: active.count(r) / weights[r])
        # An architect with a pending revision must be able to resubmit after expiry.
        if any(p["author"] == uid and p["kind"] == "proposal" and p["state"] not in ("merged", "closed")
               for p in self.rows("pr")):
            role = "architect"
        # Keep the original developer available for fixes while a PR is outstanding.
        for task in self.rows("task"):
            if task.get("owner") == uid and task["state"] == "claimed" and task.get("delivery"):
                role = "developer"
                task["until"] = self.now + LEASE
                self.save("task", task["id"], task)
        return self.save("member", uid, dict(uid=uid, handle=handle, role=role, joined=self.now, expires=self.now + LEASE))

    def proposal_id(self, uid):
        """Reserve a stable draft number inside the same transaction as work()."""
        draft = self.get("draft", uid)
        if draft:
            return draft
        serial = self.get("serial", "proposal") or 0
        used = {r["task"] for r in self.rows("pr")}
        while True:
            serial += 1
            task = f"T{serial:06d}"
            if task not in used and not self.get("task", task) and not self.get("reserved", task):
                break
        self.save("serial", "proposal", serial)
        self.save("reserved", task, uid)
        return self.save("draft", uid, task)

    def work(self, uid):
        m = self.member(uid)
        role = m["role"]
        tasks = self.rows("task")
        result = dict(m, project=self.slug, phase=self.config["phase"],
                      repository=self.config["repository"], root=self.config["root"],
                      module_index=[dict(id=t["id"], module=t["module"], goal=t["goal"], imports=imports(t))
                                    for t in tasks if t["state"] == "done"],
                      instructions=dict(zip(("zh", "en"), GUIDES[role])))
        if role != "reviewer":
            result["submit_after_each_push"] = f"goldbach-cli project submit {self.slug} <PR_NUMBER>"
            result["pulls"] = [dict(pr=p["number"], state=p["state"], head=p["sha"])
                               for p in self.rows("pr") if p["author"] == uid and p["state"] != "merged"]
        if role == "architect":
            proposals = [r for r in self.rows("pr") if r["kind"] == "proposal"
                         and r["state"] not in ("merged", "closed")]
            mine = next((r for r in proposals if r["author"] == uid
                         and r["state"] in ("changes", "outdated", "failed")), None)
            task = mine["task"] if mine else self.proposal_id(uid)
            result.update(action="revise" if mine else "propose", papers=self.config["papers"],
                          path=f"research/projects/{self.slug}/tasks/{task}.json",
                          template=mine["spec"] if mine else dict(kind="proposal", id=task,
                                        source=self.config["papers"][0]["url"], location="",
                                        module="", goal="", dependencies=[], acceptance=""),
                          pending=[dict(id=r["task"], module=r["spec"]["module"], goal=r["spec"]["goal"], pr=r["number"],
                                        state=r["state"]) for r in proposals],
                          existing=[dict(id=t["id"], module=t["module"], goal=t["goal"], state=t["state"],
                                         dependencies=t["dependencies"], issue=t["issue"]) for t in tasks])
            if mine:
                result["revise_pr"] = mine["number"]
        elif role == "developer":
            mine = next((t for t in tasks if t.get("owner") == uid and t["state"] == "claimed"
                         and t["until"] > self.now), None)
            available = [t for t in tasks if self.ready(t)]
            result.update(action="implement" if mine else ("claim" if available else "wait"),
                          task=mine, ready=available[:20])
            if mine:
                result["dependency_imports"] = [line for d in mine["dependencies"]
                                                for line in imports(self.get("task", d))]
                result["required_pr_body"] = f"Closes #{mine['issue']}"
        else:
            pending = [p for p in self.rows("pr") if p["state"] == "review" and p["author"] != uid
                       and str(uid) not in p["reviews"]]
            result.update(action="review" if pending else "wait", pr=pending[0] if pending else None)
            if pending and pending[0]["kind"] == "implementation":
                result["approved_task"] = self.get("task", pending[0]["task"])
        return result

    def ready(self, t):
        if t["state"] == "claimed" and t["until"] <= self.now:
            return not t.get("delivery")
        return t["state"] == "published" and all(
            self.get("task", dep)["state"] == "done" for dep in t["dependencies"])

    def claim(self, uid, task):
        m = self.member(uid, "developer")
        t = self.get("task", task)
        require(t and self.ready(t), "not_ready")
        require(not any(x.get("owner") == uid and x["state"] == "claimed" and
                        (x["until"] > self.now or x.get("delivery")) for x in self.rows("task")), "already_busy")
        stem = f"{self.config['root']}/{t['module']}"
        t.update(state="claimed", owner=uid, directory=stem+"/", single_file=stem+".lean", until=m["expires"])
        return self.save("task", task, t)

    def renew(self, uid):
        m = self.member(uid)
        m["expires"] = self.now + LEASE
        for t in self.rows("task"):
            if t.get("owner") == uid and t["state"] == "claimed" and t["until"] > self.now:
                t["until"] = m["expires"]
                self.save("task", t["id"], t)
        return self.save("member", uid, m)

    def register(self, number, sha, uid, files, spec):
        """files is the complete list of newly added regular files from the trusted diff."""
        require(type(number) is int and number > 0 and re.fullmatch("[a-f0-9]{40}", sha))
        task = spec.get("id", "")
        require(isinstance(task, str) and re.fullmatch(r"T[0-9]{6,12}", task), "invalid_task")
        old = self.get("pr", number)
        kind = spec.get("kind")
        require(kind in ("proposal", "implementation"))
        if old:
            require((old["author"], old["kind"], old["task"]) == (uid, kind, task))
            if old["sha"] == sha and old["state"] != "outdated":
                return old
            require(old["state"] not in ("closed", "merged") and sha not in old["history"], "stale_revision")
        t = self.get("task", task)
        if kind == "proposal":
            self.member(uid, "architect")
            require(self.get("reserved", task) in (None, uid), "reserved_proposal")
            require(not t and files == [f"research/projects/{self.slug}/tasks/{task}.json"])
            require(spec.get("source") in [p["url"] for p in self.config["papers"]])
            require(all(isinstance(spec.get(k), str) and spec[k].strip() for k in ("goal", "location", "acceptance")))
            module = spec.get("module")
            require(valid_module(module), "invalid_module")
            require(not any(p["kind"] == "proposal" and p["state"] != "closed" and p["number"] != number
                            and p["spec"]["module"].casefold() == module.casefold()
                            for p in self.rows("pr")), "module_taken")
            deps = spec.get("dependencies")
            require(isinstance(deps, list) and all(isinstance(d, str) and self.get("task", d)
                                                   for d in deps), "unknown_dependency")
            require(not any(p["task"] == task and p["number"] != number and p["state"] != "closed"
                            for p in self.rows("pr")))
            if self.get("draft", uid) == task:
                self.save("draft", uid, None)
        else:
            self.member(uid, "developer")
            require(t and t["state"] == "claimed" and t["owner"] == uid and t["until"] > self.now)
            require(t.get("delivery", number) == number and spec.get("revision") == t["revision"])
            require(files == [t["single_file"]] or files and all(re.fullmatch(re.escape(t["directory"]) + r"(?:[A-Za-z][A-Za-z0-9_]*/)*"
                                          r"[A-Za-z][A-Za-z0-9_]*\.lean", path) for path in files), "invalid_path")
            t["delivery"] = number
            self.save("task", task, t)
        history = old["history"] + ([old["sha"]] if old["sha"] != sha else []) if old else []
        return self.save("pr", number, dict(number=number, task=task, sha=sha, author=uid, kind=kind,
                         state="review", registered=self.now, spec=spec, reviews={}, history=history, files=files))

    def review(self, number, sha, uid, decision, evidence):
        p = self.get("pr", number)
        require(p and p["sha"] == sha and p["state"] in ("review", "changes", "ci", "verified"), "stale_revision")
        require(uid != p["author"], "self_review")
        self.member(uid, "reviewer")
        require(decision in ("approve", "changes") and isinstance(evidence, str) and evidence.strip())
        p["reviews"][str(uid)] = dict(decision=decision, evidence=evidence)
        blocked = any(r["decision"] == "changes" for r in p["reviews"].values())
        p["state"] = "changes" if blocked else "ci"
        return self.save("pr", number, p)

    def verify(self, number, sha, success):
        p = self.get("pr", number)
        require(p and p["sha"] == sha and p["state"] == "ci" and type(success) is bool)
        p["state"] = "verified" if success else "failed"
        return self.save("pr", number, p)

    def merged(self, number, sha, issue):
        live = self.config["phase"] == "active"
        require(not live or self.db.in_transaction, "transaction_required")
        p = self.get("pr", number)
        require(p and p["sha"] == sha and p["state"] in ("verified", "merged"))
        if p["state"] == "merged":
            return p
        if p["kind"] == "proposal":
            require(type(issue) is int and issue > 0)
            t = {k: p["spec"][k] for k in ("id", "source", "location", "module", "goal", "dependencies", "acceptance")}
            t.update(state="published", revision=sha, issue=issue, proposal=number)
        else:
            t = self.get("task", p["task"])
            require(t["delivery"] == number and t["issue"] == issue)
            t.update(state="done", files=p["files"])
        self.save("task", p["task"], t)
        for uid in (p["author"], int(first_approval(p))):
            role = "review" if uid != p["author"] else p["kind"]
            if live:
                self._award(p, uid, role)
            self.save("credit", f"{number}/{uid}", dict(uid=uid, pr=number, points=1,
                      role=role, settled=live, at=self.now))
        p["state"] = "merged"
        return self.save("pr", number, p)

    def _award(self, pr, uid, role):
        # Share the same core transaction and per-desk ID allocator as other awards.
        # GitHub PR numbers are unrelated to the existing Lean run_id namespace.
        try:
            from ...proofmesh_receiver import insert_point_adjustment
        except ImportError:
            from proofmesh_receiver import insert_point_adjustment
        member = self.get("member", uid)
        require(member and member.get("handle"), "github_required")
        reason = f"project:{self.slug}:{role}:{self.config['repository']}#{pr['number']}@{pr['sha']}"
        insert_point_adjustment(self.db, dict(desk=self.slug, gap=pr["task"]),
                                member["handle"], uid, 1, reason, None, self.now)


def first_approval(pr):
    """Review ids can be allocated when a draft opens, before submission."""
    return min(pr["reviews"], key=lambda uid: (pr["reviews"][uid].get("submitted", 0),
                                                pr["reviews"][uid].get("id", 0)))
