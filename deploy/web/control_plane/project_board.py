"""Small card projections for the website. The legacy CLI keeps its full response."""
from collections import Counter

from .errors import StoreError

LANES = ("proposal", "blocked", "ready", "work", "review", "ci", "done")
PER_COLUMN = 4
PER_LIST = 10


def lane(row):
    if row.get("kind") == "proposal":
        return "proposal"
    if row["state"] in ("changes", "outdated", "failed", "claimed"):
        return "work"
    return "ci" if row["state"] == "verified" else row["state"]


def card(row):
    keys = ("id", "module", "state", "kind", "claimant", "architect", "pr", "ci_phase", "paper_id", "archived",
            "reward", "earned", "blocking", "claim_count", "claim_limit", "claimable")
    return dict({k: row[k] for k in keys if k in row},
                goal=row["goal"][:140], waiting_count=len(row["waiting"]),
                has_job=bool(row.get("ci_job")))


def matches(row, needle):
    return not needle or any(needle in str(value).casefold() for value in (
        row["id"], row["module"], row["goal"], row.get("paper_id", ""), row.get("location", ""), row.get("pr", ""),
        row.get("original_spec", {}).get("goal", ""),
        *(d.get("handle") or "" for d in row.get("developers", [])),
        *(d.get("pr", "") for d in row.get("developers", [])),
        row.get("claimant") or "", row.get("architect") or "", *row.get("reviewers", []),
        row.get("plan", {}).get("statement", ""), *row.get("imports", []),
    ))


def page(rows, view, *, query="", stage="", number=1, task="", order="default"):
    if view in ("task", "developers"):
        if number < 1:
            raise StoreError("invalid_query", "Invalid board query", status=400)
        selected = next((row for row in rows if row["id"] == task), None)
        if not selected:
            raise StoreError("unknown_task", "Unknown project task", status=404)
        # Include the first page with the task. Further pages omit the full proof report.
        developers = selected.get("developers", [])
        pages = max(1, (len(developers) + PER_LIST - 1) // PER_LIST)
        current = min(number, pages)
        items = developers[(current-1)*PER_LIST:current*PER_LIST]
        if view == "developers":
            return dict(developers=items, page=current, pages=pages, total=len(developers))
        if pages > 1:
            selected = dict(selected, developers=items, developer_pages=pages)
        return {"task": selected}
    if (view not in ("board", "columns", "list", "lane") or len(query) > 160 or number < 1
            or (stage and stage not in LANES) or (view == "lane" and not stage)):
        raise StoreError("invalid_query", "Invalid board query", status=400)
    needle = query.strip().casefold()
    groups = {key: [] for key in LANES}
    selected = []
    keys = {
        "default": lambda r: bool(r.get("archived") and lane(r) == "ready"),
        "points": lambda r: -r.get("reward", {}).get("points", 0),
        "waiting": lambda r: -r.get("reward", {}).get("seconds", 0),
        "blocking": lambda r: -r.get("blocking", 0),
        "newest": lambda r: -r.get("created", 0),
    }
    if order not in keys:
        raise StoreError("invalid_query", "Invalid sort", status=400)
    for row in sorted(rows, key=keys[order]):
        if matches(row, needle):
            key = lane(row)
            groups[key].append(row)
            if not stage or key == stage:
                selected.append(row)
    counts = {key: len(items) for key, items in groups.items()}
    info = dict(counts=counts, total=sum(counts.values()), column_size=PER_COLUMN, list_size=PER_LIST)
    if view == "board":
        review = next((card(t) for t in rows if t["state"] == "review"), None)
        maxima = {}
        for r in rows:
            clock = r.get("reward")
            if clock and clock["step"]:
                pool = clock["pool"]
                if pool not in maxima or clock["points"] > maxima[pool]["points"]:
                    maxima[pool] = dict(clock, id=r["id"])
        info.update(claimable=sum(bool(t.get("claimable")) for t in rows), maxima=maxima, states=dict(Counter(row["state"] for row in rows)), review=review,
                    published=sum(row.get("kind") != "proposal" for row in rows))
    if view in ("board", "columns"):
        cards = [card(row) for group in groups.values() for row in group[:PER_COLUMN]]
    else:
        size = PER_COLUMN if view == "lane" else PER_LIST
        pages = max(1, (len(selected) + size - 1) // size)
        current = min(number, pages)
        info.update(page=current, pages=pages)
        cards = [card(row) for row in selected[(current-1)*size:current*size]]
    return dict(board=info, progress=cards)
