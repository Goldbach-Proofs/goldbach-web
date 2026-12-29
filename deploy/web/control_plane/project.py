"""Project desk workflow. Callers supply authenticated identities and verified GitHub events."""
from __future__ import annotations

import json
import re

from ..projects import CI_LIMITS, GUIDES, roadmap_text, task_view, reward_guide
from .errors import StoreError
from .. import project_rewards as rewards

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


def plan_template():
    return dict(paper_analysis="", paper_estimate="", statement="", lean_lines=0, files=0, modules=0,
                compile_minutes=0, replay_minutes=0)


def validate_plan(plan):
    require(isinstance(plan, dict) and all(isinstance(plan.get(key), str) and plan[key].strip()
            for key in ("paper_analysis", "paper_estimate", "statement")), "missing_project_plan")
    for key in ("lean_lines", "files", "modules", "compile_minutes", "replay_minutes"):
        value = plan.get(key)
        require(type(value) is int and value > 0, "invalid_estimate")
        if key in CI_LIMITS:
            require(value <= CI_LIMITS[key], "split_task_for_ci")
    require(plan["modules"] >= plan["files"], "invalid_estimate")


REPORT_FIELDS = ("Declarations", "Alignment", "Checks")


def pr_body(slug, task):
    body = f"Task: {slug}/{task['id']}"
    if task.get("plan"):
        body += "".join(f"\n\n## {field}\n..." for field in REPORT_FIELDS)
    return body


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

    def member(self, uid):
        m = self.get("member", uid)
        require(m and m["expires"] > self.now, "join_required")
        # Old leases may still contain a fixed role and contributor directory.
        return dict(uid=uid, handle=m["handle"], joined=m["joined"], expires=m["expires"], roles=list(GUIDES))

    def join(self, uid, handle):
        old = self.get("member", uid)
        if old and old["expires"] > self.now:
            return self.member(uid)
        require(type(uid) is int and uid > 0 and re.fullmatch(r"[A-Za-z0-9-]{1,39}", handle), "github_required")
        for task in self.rows("task"):
            if task.get("owner") == uid and task["state"] == "claimed" and task.get("delivery"):
                task["until"] = self.now + LEASE
                self.save("task", task["id"], task)
        return self.save("member", uid, dict(uid=uid, handle=handle, roles=list(GUIDES),
                                             joined=self.now, expires=self.now + LEASE))

    def proposal_id(self, uid):
        """Reserve a stable draft number inside the same transaction as work()."""
        draft = self.get("draft", uid)
        if draft:
            return draft
        return self.save("draft", uid, self.next_id(uid))

    def next_id(self, uid):
        serial = self.get("serial", "proposal") or 0
        used = {r["task"] for r in self.rows("pr")}
        while True:
            serial += 1
            task = f"T{serial:06d}"
            if task not in used and not self.get("task", task) and not self.get("reserved", task) and not self.get("task", task):
                break
        self.save("serial", "proposal", serial)
        self.save("reserved", task, uid)
        return task

    def work(self, uid):
        m = self.member(uid)
        tasks, pulls = self.rows("task"), self.rows("pr")
        proposals = [p for p in pulls if p["kind"] == "proposal" and p["state"] not in ("merged", "closed")]
        revision = next((p for p in proposals if p["author"] == uid
                         and p["state"] in ("changes", "outdated", "failed")), None)
        draft = revision["task"] if revision else self.proposal_id(uid)
        mine = next((t for t in tasks if t.get("owner") == uid and t["state"] == "claimed"
                     and t["until"] > self.now), None)
        # Only project into a working view after computing ownership and eligibility.
        display = {t["id"]: task_view(self.slug, self.config, t) for t in tasks}
        active = {p["task"]: p for p in pulls if p["state"] not in ("merged", "closed")}
        rewards.enrich(display.values(), {t["id"]: t for t in tasks}, active, self.now)
        ready = [display[t["id"]] for t in tasks if self.ready(t)]
        ready.sort(key=lambda t: (-t["reward"]["points"], -t["blocking"], t["id"]))
        reviews = sorted((p for p in pulls if p["state"] == "review" and p["author"] != uid
                          and str(uid) not in p["reviews"]), key=lambda p: (-rewards.review(p, self.now)["points"], p["registered"], p["number"]))
        # action is a suggestion for clients that expect a single next step, never a permission.
        actions = []
        if revision:
            actions.append("revise")
        if mine and not mine.get("split_pr"):
            actions.append("implement")
        if reviews:
            actions.append("review")
        if ready and not mine:
            actions.append("claim")
        if not revision:
            actions.append("propose")
        result = dict(m, project=self.slug, phase=self.config["phase"],
                      repository=self.config["repository"], root=self.config["root"],
                      module_index=[dict(id=t["id"], module=t["module"], goal=t["goal"], imports=imports(t))
                                    for t in tasks if t["state"] == "done"],
                      instructions={lang: "\n".join(filter(None, [roadmap_text(self.slug, lang), reward_guide(lang),
                                              *(role+" · "+pair[i] for role, pair in GUIDES.items())]))
                                    for i, lang in enumerate(("zh", "en"))},
                      actions=actions, action=actions[0], papers=self.config["papers"], ci_limits=CI_LIMITS,
                      submit_after_each_push=f"goldbach-cli project submit {self.slug} <PR_NUMBER>",
                      pulls=[dict(pr=p["number"], state=p["state"], head=p["sha"], reason=p.get("reason"))
                             for p in pulls if p["author"] == uid and p["state"] != "merged"],
                      path=f"research/projects/{self.slug}/tasks/{draft}.json",
                      template=revision["spec"] if revision else dict(kind="proposal", id=draft,
                                    source=self.config["papers"][0]["url"], location="",
                                    module="", goal="", dependencies=[], acceptance="", plan=plan_template()),
                      pending=[dict(id=p["task"], module=p["spec"]["module"],
                                    goal=task_view(self.slug, self.config, p["spec"])["goal"],
                                    pr=p["number"], state=p["state"]) for p in proposals],
                      existing=[dict(id=t["id"], module=t["module"], goal=t["goal"], state=t["state"],
                                     dependencies=t["dependencies"], issue=t["issue"]) for t in display.values()],
                      task=mine, ready=ready,
                      board=f"https://www.goldbach.tech/problems/?project={self.slug}#project-progress",
                      review_queue=[dict(pr=p["number"], kind=p["kind"], task=p["task"], head=p["sha"],
                                         reward=rewards.review(p, self.now), split_parent=(p["spec"].get("split") or {}).get("parent"))
                                    for p in reviews],
                      pr=reviews[0] if reviews else None)
        if revision:
            result["revise_pr"] = revision["number"]
        if reviews and reviews[0]["spec"].get("split"):
            result["split_review"] = dict(parent=display[reviews[0]["spec"]["split"]["parent"]],
                                          proposal=reviews[0]["spec"])
        if mine:
            result["task"] = display[mine["id"]]
            if not mine.get("delivery") and not mine.get("split_pr") and not revision:
                result["split_template"] = dict(result["template"], split=dict(
                    parent=mine["id"], revision=mine["revision"], reason="", additional=[], weights=[1, 1]))
            result["dependency_imports"] = [line for d in mine["dependencies"] for line in imports(self.get("task", d))]
            result["required_pr_body"] = pr_body(self.slug, mine)
        if reviews and reviews[0]["kind"] == "implementation":
            result["approved_task"] = display[reviews[0]["task"]]
        return result

    def ready(self, t):
        if t.get("split_pr"):
            return False
        if t["state"] == "claimed" and t["until"] <= self.now:
            return not t.get("delivery")
        return t["state"] == "published" and all(
            self.get("task", dep)["state"] == "done" for dep in t["dependencies"])

    def claim(self, uid, task):
        m = self.member(uid)
        t = self.get("task", task)
        require(t and self.ready(t), "not_ready")
        require(not any(x.get("owner") == uid and x["state"] == "claimed" and
                        (x["until"] > self.now or x.get("delivery")) for x in self.rows("task")), "already_busy")
        stem = f"{self.config['root']}/{t['module']}"
        clock = rewards.development(t, {d: self.get("task", d) for d in t["dependencies"]}, self.now)
        t.update(locked=clock["points"], wait_seconds=clock["seconds"])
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
        require("split" not in spec or (kind == "proposal" and isinstance(spec["split"], dict)
                                       and bool(spec["split"])), "invalid_split")
        if old:
            require((old["author"], old["kind"], old["task"]) == (uid, kind, task))
            require((old["spec"].get("split") or {}).get("parent") ==
                    (spec.get("split") or {}).get("parent"), "split_parent_changed")
            if old["sha"] == sha and kind == "implementation":
                require(old["spec"].get("report") == spec.get("report"), "report_requires_new_commit")
            if old["sha"] == sha and old["state"] != "outdated":
                return old
            require(old["state"] not in ("closed", "merged") and sha not in old["history"], "stale_revision")
        t = self.get("task", task)
        if kind == "proposal":
            self.member(uid)
            require(self.get("reserved", task) in (None, uid), "reserved_proposal")
            require(not t and files == [f"research/projects/{self.slug}/tasks/{task}.json"])
            # A registered proposal can keep its original citation while being revised.
            source = spec.get("source")
            require(source in [p["url"] for p in self.config["papers"]] or
                    (old and source == old["spec"]["source"] and
                     any(source == p["original"] for p in self.config.get("archive", ()))),
                    "use_current_paper_url_from_template")
            require(all(isinstance(spec.get(k), str) and spec[k].strip() for k in ("goal", "location", "acceptance")))
            if source in [p["url"] for p in self.config["papers"]]:
                require(not any(p["id"] in spec["location"] for p in self.config.get("archive", ())),
                        "cite_current_paper_in_location")
            # Keep already-registered legacy announcements revisable during rollout.
            if not old or "plan" in old["spec"] or "plan" in spec:
                validate_plan(spec.get("plan"))
            module = spec.get("module")
            require(valid_module(module), "invalid_module")
            deps = spec.get("dependencies")
            require(isinstance(deps, list) and all(isinstance(d, str) and self.get("task", d)
                                                   for d in deps), "unknown_dependency")
            require(not any(p["task"] == task and p["number"] != number and p["state"] != "closed"
                            for p in self.rows("pr")))
            parent = self.validate_split(spec, number, uid) if spec.get("split") else None
            names = [item["module"].casefold() for item in rewards.parts(spec)]
            require(len(names) == len(set(names)) and
                    not any(item["module"].casefold() in names for p in self.rows("pr")
                            if p["kind"] == "proposal" and p["state"] != "closed" and p["number"] != number
                            for item in rewards.parts(p["spec"])), "module_taken")
            if parent:
                parent["split_pr"] = number
                self.save("task", parent["id"], parent)
            if self.get("draft", uid) == task:
                self.save("draft", uid, None)
        else:
            self.member(uid)
            require(t and t["state"] == "claimed" and t["owner"] == uid and t["until"] > self.now)
            require(not t.get("split_pr"), "split_in_review")
            require(t.get("delivery", number) == number and spec.get("revision") == t["revision"])
            require(files == [t["single_file"]] or files and all(re.fullmatch(re.escape(t["directory"]) + r"(?:[A-Za-z][A-Za-z0-9_]*/)*"
                                          r"[A-Za-z][A-Za-z0-9_]*\.lean", path) for path in files), "invalid_path")
            t["delivery"] = number
            self.save("task", task, t)
        history = old["history"] + ([old["sha"]] if old["sha"] != sha else []) if old else []
        previous = list(old.get("rejections", [])) if old else []
        if old and old["sha"] != sha and (entry := rewards.rejection(old)):
            if not any(r["sha"] == entry["sha"] or r["evidence"] == entry["evidence"] for r in previous):
                previous.append(entry)
        return self.save("pr", number, dict(rejections=previous, review_start=self.now, number=number, task=task, sha=sha, author=uid, kind=kind,
                         state="review", registered=self.now, spec=spec, reviews={}, history=history, files=files))

    def validate_split(self, spec, number, uid):
        split = spec["split"]
        key = split.get("parent")
        parent = self.get("task", key) if isinstance(key, str) else None
        require(parent and parent["state"] == "claimed" and parent["owner"] == uid
                and parent["revision"] == split.get("revision") and not parent.get("delivery")
                and parent.get("split_pr", number) == number
                and (parent["until"] > self.now or parent.get("split_pr") == number), "split_not_owned")
        extra, weights = split.get("additional"), split.get("weights")
        require(isinstance(split.get("reason"), str) and split["reason"].strip()
                and isinstance(extra, list) and isinstance(weights, list) and len(weights) == len(extra) + 2
                and all(type(w) is int and 0 < w <= 1000000 for w in weights), "invalid_split")
        earlier = set()
        for part in rewards.parts(spec):
            require(isinstance(part, dict) and valid_module(part.get("module"))
                    and (part is spec or not ({"id", "kind", "split"} & part.keys()))
                    and part.get("source") == spec["source"] and all(
                        isinstance(part.get(k), str) and part[k].strip() for k in ("goal", "location", "acceptance"))
                    and not any(p["id"] in part["location"] for p in self.config.get("archive", ())),
                    "invalid_split_child")
            validate_plan(part.get("plan"))
            # New edges only point to completed work or earlier siblings. No back edges.
            deps, after = part.get("dependencies"), part.get("after", [])
            require(isinstance(deps, list) and all(isinstance(d, str) and
                    (self.get("task", d) or {}).get("state") == "done" for d in deps)
                    and isinstance(after, list) and all(isinstance(m, str) and m in earlier for m in after),
                    "split_dependency")
            earlier.add(part["module"])
        return parent

    def publish_split(self, p):
        spec = p["spec"]
        parent = self.validate_split(spec, p["number"], p["author"])
        parts = rewards.parts(spec)
        points = rewards.allocate(parent.get("locked", 1), spec["split"]["weights"])
        ids = {}
        for i, item in enumerate(parts):
            key = p["task"] if i == 0 else self.next_id(p["author"])
            child = {k: item[k] for k in ("module", "goal", "source", "location", "plan", "acceptance")}
            deps = [*parent["dependencies"], *item["dependencies"], *(ids[m] for m in item.get("after", []))]
            child.update(id=key, parent=parent["id"], dependencies=list(dict.fromkeys(deps)),
                         state="published", base_points=points[i], published_at=self.now,
                         proposal=p["number"], revision=p["sha"], issue=None)
            self.save("task", key, child)
            ids[item["module"]] = key
        parent["dependencies"].extend(ids.values())
        parent.setdefault("children", []).extend(ids.values())
        for key in ("split_pr", "locked", "ready_since", "owner", "until"):
            parent.pop(key, None)
        parent.update(state="published", base_points=points[-1], wait_seconds=0)
        self.save("task", parent["id"], parent)
        return self.get("task", p["task"])

    def review(self, number, sha, uid, decision, evidence, submitted=None):
        p = self.get("pr", number)
        require(p and p["sha"] == sha and p["state"] in ("review", "changes", "ci", "verified"), "stale_revision")
        require(uid != p["author"], "self_review")
        self.member(uid)
        require(decision in ("approve", "changes") and isinstance(evidence, str) and evidence.strip())
        p.setdefault("review_stop", min(self.now, submitted) if submitted else self.now)
        p["reviews"][str(uid)] = dict(decision=decision, evidence=evidence)
        blocked = any(r["decision"] == "changes" for r in p["reviews"].values())
        p["state"] = "changes" if blocked else "ci"
        return self.save("pr", number, p)

    def verify(self, number, sha, success):
        p = self.get("pr", number)
        require(p and p["sha"] == sha and p["state"] == "ci" and type(success) is bool)
        require_approval(p)
        p["state"] = "verified" if success else "failed"
        return self.save("pr", number, p)

    def merged(self, number, sha, issue=None):
        live = self.config["phase"] == "active"
        require(not live or self.db.in_transaction, "transaction_required")
        p = self.get("pr", number)
        require(p and p["sha"] == sha and p["state"] in ("verified", "merged"))
        if p["state"] == "merged":
            return p
        require_approval(p)
        if p["spec"].get("split"):
            t = self.publish_split(p)
        elif p["kind"] == "proposal":
            require(issue is None or (type(issue) is int and issue > 0))
            t = {k: p["spec"][k] for k in ("id", "source", "location", "module", "goal", "dependencies", "acceptance")}
            if "plan" in p["spec"]:
                t["plan"] = p["spec"]["plan"]
            t.update(state="published", published_at=self.now, revision=sha, issue=issue, proposal=number)
        else:
            t = self.get("task", p["task"])
            require(t["delivery"] == number and (issue is None or t["issue"] == issue))
            t.update(state="done", completed_at=self.now, files=p["files"])
            if "report" in p["spec"]:
                t["report"] = p["spec"]["report"]
        self.save("task", p["task"], t)
        author_points = t.get("locked", 1) if p["kind"] == "implementation" else 1
        self.credit(p, p["author"], p["kind"], author_points, live)
        reviewer = first_approval(p)
        approved = p["reviews"][reviewer]
        points = rewards.review(p, approved.get("submitted") or self.now)["points"] if "review_start" in p else 1
        self.credit(p, int(reviewer), "review", points, live)
        for r in p.get("rejections", []):
            self.credit(dict(p, sha=r["sha"]), r["uid"], "changes", r["points"], live)
        p["state"] = "merged"
        return self.save("pr", number, p)

    def credit(self, p, uid, role, points, live):
        key = f"{p['number']}/{uid}"
        if role == "changes":
            key += "/" + p["sha"]
        if self.get("credit", key):
            return
        if live and points:
            self._award(p, uid, role, points)
        self.save("credit", key, dict(uid=uid, pr=p["number"], points=points, head=p["sha"],
                                     role=role, settled=live, at=self.now))

    def _award(self, pr, uid, role, points):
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
                                member["handle"], uid, points, reason, None, self.now)


def require_approval(pr):
    # The review set is cleared on every new PR head.
    require(pr["reviews"] and str(pr["author"]) not in pr["reviews"]
            and all(r["decision"] == "approve" for r in pr["reviews"].values()), "review_required")


def first_approval(pr):
    """Review ids can be allocated when a draft opens, before submission."""
    return min(pr["reviews"], key=lambda uid: (pr["reviews"][uid].get("submitted", 0),
                                                pr["reviews"][uid].get("id", 0)))
