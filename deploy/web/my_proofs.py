"""Project a contributor's accepted proofs for the React application.

The public records are assembled from the control-plane store in one request so
the page does not have to resolve a GitHub handle, page through submissions or
fetch each task detail separately.
"""
from __future__ import annotations

import re
import time
from typing import Any

if __package__ and __package__.startswith("deploy."):
    from . import battle_ratings, share
else:
    from web import battle_ratings, share

HANDLE_RE = re.compile(r"^(?=.{1,39}$)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _text_pair(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {"zh": str(value.get("zh") or ""), "en": str(value.get("en") or "")}
    if isinstance(value, str):
        return {"zh": value, "en": ""}
    return {"zh": "", "en": ""}


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, (str, int, float))]


def _item(sub: dict[str, Any], task: dict[str, Any] | None) -> dict[str, Any]:
    task = task or {}
    rating = task.get("battle_rating") if isinstance(task.get("battle_rating"), dict) else {}
    power = rating.get("power")
    return {
        "task_id": str(sub.get("task_id") or task.get("id") or ""),
        "desk": str(sub.get("desk") or task.get("desk") or ""),
        "module": str(task.get("module") or sub.get("module") or ""),
        "file": str(task.get("file") or ""),
        "points": _int(task.get("points")),
        "points_awarded": _int(sub.get("points_awarded")),
        "rarity": str(rating.get("rarity") or rating.get("live_rarity") or ""),
        "power": int(power) if isinstance(power, (int, float)) and not isinstance(power, bool) else None,
        "plain": _text_pair(task.get("plain_statement")),
        "brief": _text_pair(task.get("brief")),
        "statement": str(task.get("statement") or ""),
        "source": str(task.get("source") or ""),
        "route_id": str(task.get("route_id") or ""),
        "program": str(task.get("program") or ""),
        "role": str(task.get("role") or ""),
        "challenge_only": bool(task.get("challenge_only")),
        "imports": _string_list(task.get("imports")),
        "depends_on": _string_list(task.get("depends_on")),
        "author_handle": str(task.get("author_handle") or ""),
        "submission": {
            **({"legacy": True} if sub.get("legacy") else {}),
            "id": str(sub.get("id") or ""),
            "kind": str(sub.get("kind") or "prove"),
            "model": str(sub.get("model") or ""),
            "harness": str(sub.get("harness") or ""),
            "harness_version": str(sub.get("harness_version") or ""),
            "created_at": _int(sub.get("created_at")),
            "finished_at": _int(sub.get("finished_at")),
            "elapsed_ms": _int(sub.get("elapsed_ms")),
            "file_count": _int(sub.get("file_count")),
            "total_bytes": _int(sub.get("total_bytes")),
        },
    }


def identity(zhihu: Any, headers: dict[str, str]) -> tuple[str, str]:
    """Return (state, handle) for the current site session."""
    if zhihu is None or not hasattr(zhihu, "share_identity"):
        return "login", ""
    state, ident = zhihu.share_identity(headers)
    if state == "ready" and isinstance(ident, dict) and ident.get("handle"):
        return "ready", str(ident["handle"])
    if state == "link":
        return "link", ""
    return "login", ""


def _apply_share_card_ratings(app: Any, items: list[dict[str, Any]], tasks: dict[str, dict[str, Any]]) -> None:
    """Use the share-card rating path so card tiers match contributor share cards."""
    desks = getattr(app, "DESKS", None)
    snapshot = getattr(app, "board_snapshot", None)
    if not isinstance(desks, dict) or not desks or not callable(snapshot):
        return
    cache = getattr(app, "BOARD_CACHE", None)
    snap_cache: dict[Any, Any] = {}
    by_desk: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        task = tasks.get(item["task_id"]) or {}
        desk_slug = str(task.get("desk") or item["desk"])
        if desk_slug in desks:
            by_desk.setdefault(desk_slug, []).append(item)
    for slug, entries in by_desk.items():
        ratings = share.desk_card_ratings(
            cache, desks[slug], snapshot,
            [entry["task_id"] for entry in entries], snap_cache=snap_cache,
        )
        for entry in entries:
            rating = ratings.get(entry["task_id"])
            if not isinstance(rating, dict):
                continue
            rarity = str(rating.get("rarity") or rating.get("live_rarity") or "")
            if rarity in battle_ratings.VALID_RARITIES:
                entry["rarity"] = rarity
            power = rating.get("power")
            if isinstance(power, (int, float)) and not isinstance(power, bool):
                entry["power"] = int(power)


def build(app: Any, *, handle: str, state: str) -> dict[str, Any]:
    store = getattr(getattr(app, "CONTROL_PLANE", None), "store", None)
    if store is None:
        raise ValueError("control plane store unavailable")
    submissions = store.list_accepted_submissions(handle=handle, public_only=True)
    tasks = store.get_public_tasks([sub["task_id"] for sub in submissions])
    # A task can leave the public catalogue between these two reads.
    items = [_item(sub, tasks[sub["task_id"]]) for sub in submissions if sub["task_id"] in tasks]
    _apply_share_card_ratings(app, items, tasks)
    return {
        "state": state,
        "handle": handle,
        "fetched_at": int(time.time()),
        "accepted_count": len(items),
        "items": items,
    }
