"""Translate trusted GitHub App observations into project operations.

Callers fetch current GitHub snapshots outside the database lock. Responses are
commands for the installation worker, never for the participant-facing API.
"""
import json
import re

from .project import require


def register_pull(project, pr, files, spec):
    repo = project.config["repository"]
    require(pr["base"]["repo"]["full_name"] == repo and pr["base"]["ref"] == "main", "wrong_repository")
    require(pr["state"] == "open" and not pr["draft"], "not_ready_for_review")
    require(len(files) == pr["changed_files"] and all(
        item["status"] == "added" and item["mode"] == "100644" for item in files
    ), "not_append_only")
    paths = [item["filename"] for item in files]
    require(len({f.casefold() for f in paths}) == len(paths), "ambiguous_path")
    if spec.get("kind") == "implementation":
        t = project.get("task", spec.get("id"))
        require(t and (pr.get("body") or "").strip() == f"Closes #{t['issue']}", "wrong_issue")
    else:
        require(not re.search(r"(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+",
                              pr.get("body") or ""), "unexpected_issue_link")
    return project.register(pr["number"], pr["head"]["sha"], pr["user"]["id"], paths, spec)


def record_review(project, number, review):
    """GitHub provides the reviewer ID and commit. Ignore comments, including /approve."""
    if review["state"] not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
        return None
    p = project.get("pr", number)
    uid = review["user"]["id"]
    require(p and review["commit_id"] == p["sha"], "stale_revision")
    if review["id"] <= p.get("dismissed_through", {}).get(str(uid), 0):
        return None
    previous = p["reviews"].get(str(uid))
    if previous and previous["id"] > review["id"]:
        return None
    if previous and previous["id"] == review["id"] and review["state"] != "DISMISSED":
        return None
    if review["state"] == "DISMISSED":
        if p["state"] == "merged":
            return None
        p.setdefault("dismissed_through", {})[str(uid)] = review["id"]
        if previous:
            del p["reviews"][str(uid)]
            p["state"] = "review"
        return project.save("pr", number, p)
    decision = "approve" if review["state"] == "APPROVED" else "changes"
    p = project.review(number, p["sha"], uid, decision, review.get("body"))
    p["reviews"][str(uid)]["id"] = review["id"]
    return project.save("pr", number, p)


def task_issue(project, number, merged):
    """Render the frozen announcement only after observing its GitHub merge."""
    p = project.get("pr", number)
    repo = project.config["repository"]
    require(p and p["kind"] == "proposal" and p["state"] in ("verified", "merged")
            and merged["merged"] is True and merged["number"] == number
            and merged["head"]["sha"] == p["sha"] and merged["base"]["ref"] == "main"
            and merged["base"]["repo"]["full_name"] == repo, "invalid_merge")
    spec = p["spec"]
    deps = ", ".join("#" + str(project.get("task", dep)["issue"]) for dep in spec["dependencies"])
    marker = f"<!-- project:{project.slug}/{p['task']}@{p['sha']} -->"
    body = "\n\n".join([marker, spec["source"], spec["location"], "## Goal", spec["goal"],
                         "## Dependencies", deps or "None", "## Acceptance", spec["acceptance"],
                         f"Approved in #{number} @ `{p['sha']}`"])
    return dict(title=f"[{project.slug}] {p['task']} " + " ".join(spec["goal"].split())[:140],
                body=body)


def next_command(project, number):
    p = project.get("pr", number)
    require(p and p["state"] in ("ci", "verified"), "review_required")
    require(p["reviews"] and all(r["decision"] == "approve" for r in p["reviews"].values()))
    data = dict(pr=number, head=p["sha"], project=project.slug, repo=project.config["repository"])
    if p["state"] == "verified":
        return dict(data, action="merge", sha=p["sha"])
    if p["kind"] == "proposal":
        return dict(data, action="validate_specification", spec=p["spec"])
    uid = next(iter(p["reviews"]))
    task = project.get("task", p["task"])
    require(task["revision"] == p["spec"]["revision"] and task["delivery"] == number)
    receipt = dict(pr=number, reviewer=int(uid), review=p["reviews"][uid]["id"], directory=task["directory"])
    return dict(data, action="verify", check=dict(name="Project / Peer review", head_sha=p["sha"],
                external_id=json.dumps(receipt, separators=(",", ":")), status="completed", conclusion="success"),
                workflow="project-desk.yml", inputs=dict(pr=str(number), head=p["sha"], directory=task["directory"]))


def mark_verified(project, number, head, run, expected_run_id, base):
    require(run["id"] == expected_run_id and run["event"] == "workflow_dispatch" and
            run["repository"]["full_name"] == project.config["repository"] and
            run["head_branch"] == "main" and run["head_sha"] == base and
            run["path"] == ".github/workflows/project-desk.yml" and
            run["display_title"] == f"Project PR {number} at {head}" and
            run["status"] == "completed", "invalid_ci_receipt")
    return project.verify(number, head, run["conclusion"] == "success")
