"""Project-only clocks. Timestamps live in the existing transactional project ledger."""
import os
import re
from collections import defaultdict


def interval(name, default):
    value = os.getenv("GOLDBACH_PROJECT_" + name + "_MINUTES", "")
    return 60 * (int(value) if re.fullmatch(r"[1-9][0-9]{0,5}", value) else default)


DEVELOP = interval("DEVELOP", 3)
REVIEW = interval("REVIEW", 15)


def initialize(project):
    """Start existing queues once, without retroactive or per-tick writes."""
    if project.get("settings", "rewards"):
        return
    for task in project.rows("task"):
        if task["state"] != "done" and "published_at" not in task:
            task.update(published_at=project.now)
            project.save("task", task["id"], task)
    for pr in project.rows("pr"):
        if pr["state"] == "review" and "review_start" not in pr:
            pr["review_start"] = project.now
            project.save("pr", pr["number"], pr)
    project.save("settings", "rewards", dict(start=project.now))


def development(t, tasks, now):
    elapsed = t.get("wait_seconds", 0)
    start = t.get("ready_since", t.get("published_at", now))
    running = t["state"] == "published" and not t.get("split_pr")
    if t["state"] == "claimed" and not t.get("delivery") and not t.get("split_pr"):
        running = t["until"] <= now
        start = max(start, t["until"])
    for dep in t["dependencies"]:
        if tasks[dep]["state"] != "done":
            running = False
        start = max(start, tasks[dep].get("completed_at", 0))
    if running:
        elapsed += max(0, now - start)
    points = t.get("base_points", 1) + elapsed // DEVELOP
    if not running:
        points = t.get("locked", points)
    return dict(points=points, seconds=elapsed, step=DEVELOP if running else 0, pool="development")


def review(pr, now):
    start = pr.get("review_start", pr["registered"])
    elapsed = max(0, pr.get("review_stop", now) - start)
    return dict(points=1 + elapsed // REVIEW, seconds=elapsed,
                step=REVIEW if pr["state"] == "review" else 0,
                pool="proposal" if pr["kind"] == "proposal" else "review")


def rejection(pr):
    """A paid request for changes needs a locating reference and actionable evidence."""
    candidates = []
    for uid, r in pr["reviews"].items():
        if r["decision"] != "changes" or not r.get("id"):
            continue
        body = r["evidence"].strip().replace("\r\n", "\n")
        sections = re.fullmatch(r"(?:Finding|问题)[:：](.+?)\n(?:Fix|建议)[:：](.+)", body, re.S | re.I)
        if (sections and pr["task"] in sections[1] and len(sections[1].strip()) >= 20
                and len(sections[2].strip()) >= 12):
            candidates.append((r["submitted"], r["id"], int(uid), body))
    if candidates:
        at, rid, uid, body = min(candidates)
        return dict(uid=uid, sha=pr["sha"], evidence=body, review=rid,
                    points=review(pr, at)["points"])


def enrich(rows, tasks, pulls, now):
    """Shared projections for the board and CLI. Count distinct unfinished descendants."""
    downstream = defaultdict(set)
    for t in tasks.values():
        if t["state"] != "done":
            for dep in t["dependencies"]:
                downstream[dep].add(t["id"])
    for row in rows:
        key = row["id"]
        t = tasks.get(key)
        pr = pulls.get(key)
        seen, stack = set(), list(downstream[key])
        while stack:
            node = stack.pop()
            if node not in seen:
                seen.add(node)
                stack.extend(downstream[node])
        row["blocking"] = len(seen)
        if t:
            row["created"] = t.get("published_at", 0)
            if t.get("parent"):
                row["parent"] = t["parent"]
            if t.get("children"):
                row["children"] = t["children"]
                row["children_done"] = sum(tasks[d]["state"] == "done" for d in t["children"])
            if t.get("split_pr"):
                row["split_pr"] = t["split_pr"]
            if t["state"] == "done":
                if "locked" in t:
                    row["earned"] = t["locked"]
                continue
            row["development"] = development(t, tasks, now)
            row["reward"] = row["development"]
        elif pr:
            row["created"] = pr["registered"]
            split = pr["spec"].get("split")
            if split:
                row["split_parent"] = split["parent"]
                row["split_reason"] = split["reason"]
                row["weights"] = split["weights"]
                row["split_modules"] = [s["module"] for s in parts(pr["spec"])]
        if pr and pr["state"] == "review":
            row["reward"] = review(pr, now)
    return rows


def parts(spec):
    return [spec, *spec["split"]["additional"]] if spec.get("split") else [spec]


def allocate(total, weights):
    """Largest remainders keep every point, including when total < number of parts."""
    units = sum(weights)
    shares = [total * w // units for w in weights]
    order = sorted(range(len(weights)), key=lambda i: -(total * weights[i] % units))
    for i in order[:total - sum(shares)]:
        shares[i] += 1
    return shares
