"""Translate trusted GitHub App observations into project operations.

Callers fetch current GitHub snapshots outside the database lock. Responses are
commands for the installation worker, never for the participant-facing API.
"""
import re

from .. import project_claims as claims
from .project import REPORT_FIELDS, first_approval, require, require_approval


def register_pull(project, pr, files, spec):
    repo = project.config["repository"]
    require(pr["base"]["repo"]["full_name"] == repo and pr["base"]["ref"] == "main", "wrong_repository")
    require(pr["state"] == "open" and not pr["draft"], "not_ready_for_review")
    require(len(files) == pr["changed_files"] and all(
        item["status"] == "added" and item["mode"] == "100644" for item in files
    ), "not_append_only")
    paths = [item["filename"] for item in files]
    require(len({f.casefold() for f in paths}) == len(paths), "ambiguous_path")
    report = validate_body(project, pr, spec)
    if report:
        spec = dict(spec, report=report)
    return project.register(pr["number"], pr["head"]["sha"], pr["user"]["id"], paths, spec)


def validate_body(project, pr, spec):
    if spec.get("kind") == "implementation":
        t = project.get("task", spec.get("id"))
        lines = (pr.get("body") or "").strip().splitlines()
        require(t and lines and (lines[0] == f"Task: {project.slug}/{t['id']}" or
                (t.get("issue") and lines[0] == f"Closes #{t['issue']}")), "wrong_task")
        if not t.get("plan"):
            require(len(lines) == 1, "wrong_issue")
            return None
        report = "\n".join(lines[1:]).strip()
        require(not re.search(r"(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+(?:\S*/)?#\d+", report),
                "unexpected_issue_link")
        parts = re.split(r"(?m)^## (Declarations|Alignment|Checks)[ \t]*$", report)
        require(not parts[0] and tuple(parts[1::2]) == REPORT_FIELDS
                and all(part.strip() not in ("", "...", "…") for part in parts[2::2]), "completion_report_required")
        if "report" in spec:
            require(spec["report"] == report, "report_requires_new_commit")
        return report
    else:
        require(not re.search(r"(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+",
                              pr.get("body") or ""), "unexpected_issue_link")


def record_review(project, number, review):
    """GitHub provides the reviewer ID and commit. Ignore comments, including /approve."""
    if review["state"] not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
        return None
    p = project.get("pr", number)
    uid = review["user"]["id"]
    require(p and review["commit_id"] == p["sha"], "stale_revision")
    order = (review.get("submitted", 0), review["id"])
    if order <= tuple(p.get("dismissed_order", {}).get(str(uid), [0, 0])):
        return None
    previous = p["reviews"].get(str(uid))
    if previous and (previous.get("submitted", 0), previous["id"]) > order:
        return None
    if previous and previous["id"] == review["id"] and review["state"] != "DISMISSED":
        return None
    if review["state"] == "DISMISSED":
        if p["state"] == "merged":
            return None
        p.setdefault("dismissed_order", {})[str(uid)] = order
        if previous:
            del p["reviews"][str(uid)]
            if not p["reviews"]:
                paused = p.pop("review_stop", project.now)
                p["review_start"] = project.now - max(0, paused - p.get("review_start", p["registered"]))
            p["state"] = ("review" if not p["reviews"] else
                          "changes" if any(r["decision"] == "changes" for r in p["reviews"].values()) else "ci")
        return project.save("pr", number, p)
    decision = "approve" if review["state"] == "APPROVED" else "changes"
    p = project.review(number, p["sha"], uid, decision, review.get("body"), submitted=order[0])
    p["reviews"][str(uid)].update(id=review["id"], submitted=order[0])
    return project.save("pr", number, p)


def next_command(project, number):
    p = project.get("pr", number)
    require(p and p["state"] in ("ci", "verified"), "review_required")
    require_approval(p)
    data = dict(pr=number, head=p["sha"], project=project.slug, repo=project.config["repository"])
    if p["kind"] == "proposal":
        return dict(data, action="merge" if p["state"] == "verified" else "validate_specification", spec=p["spec"])
    uid = first_approval(p)
    task = project.get("task", p["task"])
    slot = claims.find(task, p["author"], project.now)
    require(task["revision"] == p["spec"]["revision"] and slot and slot.get("delivery") == number)
    return dict(data, action="merge" if p["state"] == "verified" else "verify",
                reviewer=int(uid), review=p["reviews"][uid]["id"], module=task["module"])
