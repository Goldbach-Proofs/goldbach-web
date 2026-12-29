"""Translate trusted GitHub App observations into project operations.

Callers fetch current GitHub snapshots outside the database lock. Responses are
commands for the installation worker, never for the participant-facing API.
"""
import json
import re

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
        require(t and lines and lines[0] == f"Closes #{t['issue']}", "wrong_issue")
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
            p["state"] = ("review" if not p["reviews"] else
                          "changes" if any(r["decision"] == "changes" for r in p["reviews"].values()) else "ci")
        return project.save("pr", number, p)
    decision = "approve" if review["state"] == "APPROVED" else "changes"
    p = project.review(number, p["sha"], uid, decision, review.get("body"))
    p["reviews"][str(uid)].update(id=review["id"], submitted=order[0])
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
    body = "\n\n".join([marker, spec["source"], spec["location"], f"## Lean module\n`{spec['module']}`", "## Goal", spec["goal"],
                         "## Dependencies", deps or "None", "## Acceptance", spec["acceptance"],
                         f"Approved in #{number} @ `{p['sha']}`",
                         f"Claim after all dependencies merge with `goldbach-cli project claim {project.slug} {p['task']}`."])
    if plan := spec.get("plan"):
        body += (f"\n\n## Paper analysis and estimate\n{plan['paper_analysis']}\n\n{plan['paper_estimate']}"
                 f"\n\n## Lean target\n```lean\n{plan['statement']}\n```"
                 f"\n\n## PR estimate\n{plan['lean_lines']} Lean lines · {plan['files']} files · {plan['modules']} modules · "
                 f"{plan['compile_minutes']} min compile · {plan['replay_minutes']} min replay"
                 "\n\nFill in Declarations, Alignment and Checks from `required_pr_body`. "
                 "A separate reviewer must check the approved statement against the code before CI.")
    return dict(title=f"[{project.slug}] {p['task']} {spec['module']} " + " ".join(spec["goal"].split())[:140],
                body=body)


def issue_status(project, task):
    """Only publish GitHub-visible information. The website remains the claim authority."""
    if task["state"] == "done":
        return f"Merged in #{task['delivery']}"
    if task.get("delivery"):
        return f"Implementation in #{task['delivery']}"
    if task["state"] == "claimed" and task["until"] > project.now:
        member = project.get("member", task["owner"])
        return f"Claimed by `{member['handle']}`"
    waiting = [project.get("task", dep) for dep in task["dependencies"]]
    pending = [f"#{t['issue']}" for t in waiting if t["state"] != "done"]
    return "Waiting for " + ", ".join(pending) if pending else "Ready to claim"


def next_command(project, number):
    p = project.get("pr", number)
    require(p and p["state"] in ("ci", "verified"), "review_required")
    require_approval(p)
    data = dict(pr=number, head=p["sha"], project=project.slug, repo=project.config["repository"])
    if p["state"] == "verified":
        return dict(data, action="merge", sha=p["sha"])
    if p["kind"] == "proposal":
        return dict(data, action="validate_specification", spec=p["spec"])
    uid = first_approval(p)
    task = project.get("task", p["task"])
    require(task["revision"] == p["spec"]["revision"] and task["delivery"] == number)
    # Keep the existing workflow input name and bind it to the reviewed file or folder.
    target = task["single_file"] if p["files"] == [task["single_file"]] else task["directory"]
    receipt = dict(pr=number, reviewer=int(uid), review=p["reviews"][uid]["id"], directory=target)
    return dict(data, action="verify", check=dict(name="Project / Peer review", head_sha=p["sha"],
                external_id=json.dumps(receipt, separators=(",", ":")), status="completed", conclusion="success"),
                workflow="project-desk.yml", inputs=dict(pr=str(number), head=p["sha"], directory=target))


def mark_verified(project, number, head, run, expected_run_id, base):
    require(run["id"] == expected_run_id and run["event"] == "workflow_dispatch" and
            run["repository"]["full_name"] == project.config["repository"] and
            run["head_branch"] == "main" and run["head_sha"] == base and
            run["path"] == ".github/workflows/project-desk.yml" and
            run["display_title"] == f"Project PR {number} at {head}" and
            run["status"] == "completed", "invalid_ci_receipt")
    return project.verify(number, head, run["conclusion"] == "success")
