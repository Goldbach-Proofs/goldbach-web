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
    keys = ("id", "module", "state", "kind", "claimant", "architect", "pr", "ci_phase", "paper_id", "archived")
    return dict({k: row[k] for k in keys if k in row},
                goal=row["goal"][:140], waiting_count=len(row["waiting"]),
                has_job=bool(row.get("ci_job")))


def matches(row, needle):
    return not needle or any(needle in str(value).casefold() for value in (
        row["id"], row["module"], row["goal"], row.get("paper_id", ""), row.get("location", ""), row.get("pr", ""),
        row.get("original_spec", {}).get("goal", ""),
        row.get("claimant") or "", row.get("architect") or "", *row.get("reviewers", []),
        row.get("plan", {}).get("statement", ""), *row.get("imports", []),
    ))


def page(rows, view, *, query="", stage="", number=1, task=""):
    if view == "task":
        selected = next((row for row in rows if row["id"] == task), None)
        if not selected:
            raise StoreError("unknown_task", "Unknown project task", status=404)
        return {"task": selected}
    if (view not in ("board", "columns", "list", "lane") or len(query) > 160 or number < 1
            or (stage and stage not in LANES) or (view == "lane" and not stage)):
        raise StoreError("invalid_query", "Invalid board query", status=400)
    needle = query.strip().casefold()
    groups = {key: [] for key in LANES}
    selected = []
    # Stable order within each edition. Leave the review queue in its original order.
    for row in sorted(rows, key=lambda r: bool(r.get("archived") and lane(r) == "ready")):
        if matches(row, needle):
            key = lane(row)
            groups[key].append(row)
            if not stage or key == stage:
                selected.append(row)
    counts = {key: len(items) for key, items in groups.items()}
    info = dict(counts=counts, total=sum(counts.values()), column_size=PER_COLUMN, list_size=PER_LIST)
    if view == "board":
        review = next((card(t) for t in rows if t["state"] == "review"), None)
        info.update(states=dict(Counter(row["state"] for row in rows)), review=review,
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
