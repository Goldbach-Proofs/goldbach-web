"""Concurrent development slots on an engineering task. Read old singleton leases in place."""
LIMIT = 3


def slots(task):
    if task["state"] != "claimed":
        return []
    if "claims" in task:
        return task["claims"]
    return [{k: task[k] for k in ("owner", "until", "delivery") if k in task}]


def active(task, now):
    return [s for s in slots(task) if s.get("delivery") or s["until"] > now]


def find(task, uid, now):
    return next((s for s in active(task, now) if s["owner"] == uid), None)


def update(task, items, now):
    for k in ("owner", "until", "delivery", "claims"):
        task.pop(k, None)
    if items:
        task.update(state="claimed", claims=items)
    else:
        task.update(state="published", ready_since=now)


def summary(task, now):
    count = len(active(task, now))
    return dict(claim_count=count, claim_limit=LIMIT)


def featured(pulls):
    """Keep one card per task. Surface the oldest outstanding review first."""
    priority = {"review": 0, "verified": 1, "ci": 2}
    result = {}
    for p in sorted(pulls, key=lambda p: (priority.get(p["state"], 3), p["registered"], p["number"])):
        if p["state"] not in ("closed", "merged"):
            result.setdefault(p["task"], p)
    return result
