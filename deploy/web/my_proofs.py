"""Project a contributor's accepted proofs for the React application.

The public records are assembled from the control-plane store in one request so
the page does not have to resolve a GitHub handle, page through submissions or
fetch each task detail separately.
"""
from __future__ import annotations

from collections import OrderedDict
import re
from threading import Lock, Thread
import time
from typing import Any

if __package__ and __package__.startswith("deploy."):
    from . import battle_ratings, share
else:
    from web import battle_ratings, share

HANDLE_RE = re.compile(r"^(?=.{1,39}$)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
DEFAULT_PAGE_SIZE = 200
MAX_PAGE_SIZE = 200
MY_PROOFS_HISTORY_TTL = 60.0
MY_PROOFS_HISTORY_MAX = 256
MY_PROOFS_PAGE_TTL = 60.0
MY_PROOFS_PAGE_MAX = 256
MY_PROOFS_STALE_TTL = 180.0
_MY_PROOFS_FALLBACK_LOCK = Lock()
GRADE_KEYS = ("EX", "UR", "SSR", "SR", "R", "N", "C")
GRADE_RANK = {key: index for index, key in enumerate(GRADE_KEYS)}
VALID_SORTS = ("recent", "grade", "power", "alpha")
VALID_GRADES = frozenset({"all", "none", *GRADE_KEYS})
CARD_RARITIES = frozenset(GRADE_KEYS)


def _normalize_rarity(value: Any) -> str:
    text = str(value or "").strip().upper()
    return text if text in CARD_RARITIES else ""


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


def _rating_fields(rating: Any) -> tuple[str, int | None]:
    if not isinstance(rating, dict):
        return "", None
    rarity = _normalize_rarity(rating.get("rarity") or rating.get("live_rarity"))
    power = rating.get("power")
    if not isinstance(power, (int, float)) or isinstance(power, bool):
        return rarity, None
    return rarity, int(power)


def _item(sub: dict[str, Any], task: dict[str, Any] | None) -> dict[str, Any]:
    task = task or {}
    rating = task.get("battle_rating") if isinstance(task.get("battle_rating"), dict) else {}
    rarity, power = _rating_fields(rating)
    return {
        "task_id": str(sub.get("task_id") or task.get("id") or ""),
        "desk": str(sub.get("desk") or task.get("desk") or ""),
        "module": str(task.get("module") or sub.get("module") or ""),
        "file": str(task.get("file") or ""),
        "points": _int(task.get("points")),
        "points_awarded": _int(sub.get("points_awarded")),
        "rarity": rarity,
        "power": power,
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
            rarity, power = _rating_fields(rating)
            if rarity in CARD_RARITIES:
                entry["rarity"] = rarity
            if power is not None:
                entry["power"] = power


def _share_rating_map(app: Any, submissions: list[dict[str, Any]]) -> dict[str, dict[str, Any]] | None:
    """Return gap ratings for every submitted task from the share-card path."""
    desks = getattr(app, "DESKS", None)
    snapshot = getattr(app, "board_snapshot", None)
    if not isinstance(desks, dict) or not desks or not callable(snapshot):
        return None
    cache = getattr(app, "BOARD_CACHE", None)
    snap_cache: dict[Any, Any] = {}
    by_desk: dict[str, set[str]] = {}
    for sub in submissions:
        task_id = str(sub.get("task_id") or "")
        if task_id:
            by_desk.setdefault(str(sub.get("desk") or ""), set()).add(task_id)
    ratings: dict[str, dict[str, Any]] = {}
    for slug, task_ids in by_desk.items():
        desk = desks.get(slug)
        if desk is None:
            continue
        ratings.update(share.desk_card_ratings(cache, desk, snapshot, sorted(task_ids), snap_cache=snap_cache))
    return ratings


def _entry(sub: dict[str, Any], rating: Any = None, task: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(rating, dict) and rating:
        rarity, power = _rating_fields(rating)
    else:
        rarity, power = _rating_fields((task or {}).get("battle_rating"))
    return {
        "sub": sub,
        "task_id": str(sub.get("task_id") or ""),
        "desk": str(sub.get("desk") or (task or {}).get("desk") or ""),
        "rarity": rarity,
        "power": power,
        "accepted_at": _int(sub.get("finished_at")) or _int(sub.get("created_at")),
        "task": task,
    }


def _fallback_entries(store: Any, submissions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tasks = store.get_public_tasks([str(sub.get("task_id") or "") for sub in submissions])
    entries = []
    for sub in submissions:
        task_id = str(sub.get("task_id") or "")
        task = tasks.get(task_id)
        if task is None:
            continue
        entries.append(_entry(sub, None, task))
    return entries


def _fast_entries(store: Any, submissions: list[dict[str, Any]],
                  ratings: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    unique_ids = list(dict.fromkeys(
        task_id for task_id in (str(sub.get("task_id") or "") for sub in submissions) if task_id
    ))
    missing = [task_id for task_id in unique_ids if task_id not in ratings]
    if missing:
        tasks = store.get_public_tasks(missing)
        for task_id, task in tasks.items():
            rarity, power = _rating_fields(task.get("battle_rating"))
            ratings[task_id] = {"rarity": rarity, "power": power}
    entries = []
    for sub in submissions:
        task_id = str(sub.get("task_id") or "")
        rating = ratings.get(task_id)
        if rating is None:
            continue
        entries.append(_entry(sub, rating))
    return entries


def _hydrate_entries(store: Any, entries: list[dict[str, Any]]) -> None:
    pending = [entry for entry in entries if entry.get("task") is None]
    if not pending:
        return
    tasks = store.get_public_tasks([entry["task_id"] for entry in pending])
    for entry in pending:
        entry["task"] = tasks.get(entry["task_id"])


def _search_text(entry: dict[str, Any]) -> str:
    task = entry.get("task") or {}
    plain = _text_pair(task.get("plain_statement"))
    brief = _text_pair(task.get("brief"))
    return " ".join([
        entry["task_id"],
        str(task.get("module") or ""),
        entry["desk"],
        plain["zh"], plain["en"],
        brief["zh"], brief["en"],
        str(task.get("statement") or ""),
    ]).lower()


def _title_of(entry: dict[str, Any], lang: str) -> str:
    plain = _text_pair((entry.get("task") or {}).get("plain_statement"))
    if lang == "zh":
        return plain["zh"] or plain["en"] or entry["task_id"]
    return plain["en"] or plain["zh"] or entry["task_id"]


def _share_card_stats(app: Any, store: Any, handle: str, *, allow_stale: bool = False) -> dict[str, Any] | None:
    """Return the contributor share-card totals and ratings when available."""
    desks = getattr(app, "DESKS", None)
    snapshot = getattr(app, "board_snapshot", None)
    if (not isinstance(desks, dict) or not desks or not callable(snapshot)
            or getattr(store, "three_db_lifecycle", None) is None):
        return None
    hidden = set(store.hidden_desk_slugs()) if hasattr(store, "hidden_desk_slugs") else set()
    profiles = {"goldbach", *(getattr(app, "PROBLEMS", None) or {})}
    public = [(desk, "") for slug, desk in desks.items() if slug in profiles and slug not in hidden]
    if not public:
        return None
    cache = getattr(app, "BOARD_CACHE", None)
    kwargs: dict[str, Any] = {
        "overview_counts": lambda pubs: share.three_db_share_overview_counts(store, pubs),
        "site_rankings": lambda pubs: share.three_db_share_rankings(store, pubs),
        "credited_gaps": lambda accepted_desks, target_handle: share.three_db_share_credited_gaps(
            store, accepted_desks, target_handle
        ),
    }
    if allow_stale:
        kwargs["allow_stale"] = True
    return share.handle_card_ratings(cache, public, snapshot, handle, **kwargs)


def _stats(entries: list[dict[str, Any]]) -> dict[str, Any]:
    grades: dict[str, int] = {}
    desk_counts: dict[str, int] = {}
    total_points = 0
    for entry in entries:
        rarity = _normalize_rarity(entry.get("rarity"))
        grades[rarity] = grades.get(rarity, 0) + 1
        desk = entry.get("desk") or ""
        desk_counts[desk] = desk_counts.get(desk, 0) + 1
        total_points += _int((entry.get("sub") or {}).get("points_awarded"))
    highest = next((key for key in GRADE_KEYS if grades.get(key)), "")
    return {
        "accepted": len(entries),
        "desks": len([key for key in desk_counts if key]),
        "points": total_points,
        "highest": highest,
        "grades": grades,
        "desk_counts": desk_counts,
    }


def empty_payload(state: str, *, page: int = 1, limit: int = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
    return {
        "state": state,
        "handle": "",
        "fetched_at": int(time.time()),
        "accepted_count": 0,
        "total": 0,
        "page": max(1, int(page)),
        "limit": max(1, min(MAX_PAGE_SIZE, int(limit))),
        "pages": 0,
        "stats": {"accepted": 0, "desks": 0, "points": 0, "highest": "", "grades": {}, "desk_counts": {}},
        "items": [],
    }


def _cache_parts(app: Any, store: Any) -> tuple[tuple[Any, ...], tuple[Any, ...]] | None:
    """Return (structural_sig, verdict_sig) for cache scoping and SWR checks.

    structural_sig changes on desk visibility or catalogue updates (hard invalidation).
    verdict_sig changes on accepted verdicts (soft SWR invalidation in three-DB mode).
    """
    cache = getattr(app, "BOARD_CACHE", None)
    verdict_gen = getattr(cache, "verdict_gen", None)
    if cache is None or not isinstance(verdict_gen, dict):
        return None
    desks = getattr(app, "DESKS", None)
    if not isinstance(desks, dict) or not desks:
        return None
    hidden = set(store.hidden_desk_slugs()) if hasattr(store, "hidden_desk_slugs") else set()
    profiles = {"goldbach", *(getattr(app, "PROBLEMS", None) or {})}
    public = [desk for slug, desk in desks.items() if slug in profiles and slug not in hidden]
    if not public:
        return None
    rejection_gen = getattr(cache, "rejection_gen", None)
    if isinstance(rejection_gen, dict):
        verdict_sig = tuple(verdict_gen.get(desk, 0) - rejection_gen.get(desk, 0) for desk in public)
    else:
        verdict_sig = tuple(verdict_gen.get(desk, 0) for desk in public)
    public_key = tuple(id(desk) for desk in public)
    cat_epoch = getattr(store, "_catalogue_epoch", getattr(store, "_write_epoch", 0))
    return (public_key, cat_epoch), verdict_sig


def _store_cached_entry_locked(
    cache: Any,
    cache_attr: str,
    key: tuple[Any, ...],
    ttl: float,
    stale_ttl: float,
    maxsize: int,
    start_parts: tuple[tuple[Any, ...], tuple[Any, ...]],
    current_parts: tuple[tuple[Any, ...], tuple[Any, ...]] | None,
    value: Any,
    now_done: float,
) -> None:
    if current_parts is None or current_parts[0] != start_parts[0]:
        return
    if current_parts[1] == start_parts[1]:
        fresh_until = now_done + ttl
        stored_verdict_sig = start_parts[1]
    else:
        # An accepted verdict landed on some desk mid-build; retain as soft-stale
        # under the latest verdict signature so SWR callers never discard DB work.
        fresh_until = now_done - 0.001
        stored_verdict_sig = current_parts[1]
    store_map = getattr(cache, cache_attr, None)
    if not isinstance(store_map, OrderedDict):
        store_map = OrderedDict()
        setattr(cache, cache_attr, store_map)
    store_map[key] = (fresh_until, now_done + stale_ttl, stored_verdict_sig, value)
    store_map.move_to_end(key)
    while len(store_map) > maxsize:
        store_map.popitem(last=False)


def _cached_run(
    cache: Any,
    cache_attr: str,
    inflight_attr: str,
    refreshing_attr: str,
    key: tuple[Any, ...],
    ttl: float,
    stale_ttl: float,
    maxsize: int,
    parts_fn: Any,
    start_parts: tuple[tuple[Any, ...], tuple[Any, ...]],
    builder: Any,
    *,
    allow_stale: bool = False,
    bg_builder: Any | None = None,
) -> Any:
    refresh_lock = getattr(cache, "refresh_lock", None) or _MY_PROOFS_FALLBACK_LOCK
    now = time.monotonic()
    stale_value = None
    spawn_bg = False
    with refresh_lock:
        store_map = getattr(cache, cache_attr, None)
        if isinstance(store_map, OrderedDict):
            entry = store_map.get(key)
            if entry is not None:
                if entry[2] == start_parts[1] and entry[0] > now:
                    store_map.move_to_end(key)
                    return entry[3]
                if allow_stale and entry[1] > now:
                    store_map.move_to_end(key)
                    stale_value = entry[3]
                    refreshing = getattr(cache, refreshing_attr, None)
                    if not isinstance(refreshing, set):
                        refreshing = set()
                        setattr(cache, refreshing_attr, refreshing)
                    inflight = getattr(cache, inflight_attr, None)
                    if key not in refreshing and (not isinstance(inflight, dict) or key not in inflight):
                        refreshing.add(key)
                        spawn_bg = True
        if stale_value is None:
            inflight = getattr(cache, inflight_attr, None)
            if not isinstance(inflight, dict):
                inflight = {}
                setattr(cache, inflight_attr, inflight)
            flight = inflight.get(key)
            if flight is None:
                key_lock = Lock()
                inflight[key] = (key_lock, 1)
            else:
                key_lock = flight[0]
                inflight[key] = (key_lock, flight[1] + 1)

    if stale_value is not None:
        if spawn_bg:
            refresh_fn = bg_builder if bg_builder is not None else builder

            def _bg_refresh() -> None:
                try:
                    fresh_parts = parts_fn()
                    if fresh_parts is None or fresh_parts[0] != start_parts[0]:
                        return
                    value = refresh_fn()
                    now_done = time.monotonic()
                    cur_parts = parts_fn()
                    with refresh_lock:
                        _store_cached_entry_locked(
                            cache, cache_attr, key, ttl, stale_ttl, maxsize,
                            fresh_parts, cur_parts, value, now_done,
                        )
                except Exception:
                    pass
                finally:
                    with refresh_lock:
                        refreshing = getattr(cache, refreshing_attr, None)
                        if isinstance(refreshing, set):
                            refreshing.discard(key)

            try:
                Thread(target=_bg_refresh, name="my-proofs-swr", daemon=True).start()
            except RuntimeError:
                with refresh_lock:
                    refreshing = getattr(cache, refreshing_attr, None)
                    if isinstance(refreshing, set):
                        refreshing.discard(key)
        return stale_value

    try:
        with key_lock:
            now = time.monotonic()
            cur_parts = parts_fn()
            with refresh_lock:
                store_map = getattr(cache, cache_attr, None)
                if isinstance(store_map, OrderedDict):
                    entry = store_map.get(key)
                    if entry is not None and cur_parts is not None and entry[2] == cur_parts[1] and entry[0] > now:
                        store_map.move_to_end(key)
                        return entry[3]
            active_parts = cur_parts if cur_parts is not None else start_parts
            value = builder()
            now_done = time.monotonic()
            end_parts = parts_fn()
            with refresh_lock:
                _store_cached_entry_locked(
                    cache, cache_attr, key, ttl, stale_ttl, maxsize,
                    active_parts, end_parts, value, now_done,
                )
            return value
    finally:
        with refresh_lock:
            inflight = getattr(cache, inflight_attr, None)
            if isinstance(inflight, dict):
                flight = inflight.get(key)
                if flight is not None:
                    if flight[1] <= 1:
                        inflight.pop(key, None)
                    else:
                        inflight[key] = (flight[0], flight[1] - 1)


def _accepted_submissions(
    app: Any,
    store: Any,
    handle: str,
    parts: tuple[tuple[Any, ...], tuple[Any, ...]] | None,
    *,
    allow_stale: bool = False,
) -> list[dict[str, Any]]:
    if parts is None:
        return store.list_accepted_submissions(handle=handle, public_only=True)
    cache = getattr(app, "BOARD_CACHE", None)
    cached = _cached_run(
        cache,
        "_my_proofs_history_cache",
        "_my_proofs_history_inflight",
        "_my_proofs_history_refreshing",
        (handle.lower(), parts[0]),
        MY_PROOFS_HISTORY_TTL,
        MY_PROOFS_STALE_TTL,
        MY_PROOFS_HISTORY_MAX,
        lambda: _cache_parts(app, store),
        parts,
        lambda: tuple(store.list_accepted_submissions(handle=handle, public_only=True)),
        allow_stale=allow_stale,
    )
    return list(cached)


def _build_uncached(
    app: Any,
    store: Any,
    *,
    handle: str,
    state: str,
    page: int,
    limit: int,
    grade_filter: str,
    desk_filter: str,
    sort_key: str,
    needle: str,
    lang: str,
    parts: tuple[tuple[Any, ...], tuple[Any, ...]] | None,
    allow_stale: bool = False,
) -> dict[str, Any]:
    submissions = _accepted_submissions(app, store, handle, parts, allow_stale=allow_stale)
    share_stats = _share_card_stats(app, store, handle, allow_stale=allow_stale)
    if share_stats is not None:
        credited = share_stats["credited"]
        desk_ratings = share_stats["ratings"]
        entries = []
        for sub in submissions:
            slug = str(sub.get("desk") or "")
            task_id = str(sub.get("task_id") or "")
            if task_id not in credited.get(slug, ()):
                continue
            entries.append(_entry(sub, desk_ratings.get(slug, {}).get(task_id)))
        stats = {
            "accepted": share_stats["totals"]["accepted"],
            "desks": share_stats["totals"]["desks"],
            "points": share_stats["totals"]["points"],
            "highest": share_stats["highest"],
            "grades": share_stats["grades"],
            "desk_counts": share_stats["desk_counts"],
        }
    else:
        ratings = _share_rating_map(app, submissions)
        entries = (_fallback_entries(store, submissions) if ratings is None
                   else _fast_entries(store, submissions, ratings))
        stats = _stats(entries)
    if grade_filter in VALID_GRADES and grade_filter not in ("all", "none"):
        entries = [entry for entry in entries if entry["rarity"] == grade_filter]
    elif grade_filter == "none":
        entries = [entry for entry in entries if not entry["rarity"]]
    if desk_filter and desk_filter != "all":
        entries = [entry for entry in entries if entry["desk"] == desk_filter]
    if needle:
        _hydrate_entries(store, entries)
        entries = [entry for entry in entries if entry.get("task") is not None and needle in _search_text(entry)]
    if sort_key == "alpha":
        _hydrate_entries(store, entries)
        entries.sort(key=lambda entry: (_title_of(entry, lang).casefold(), -entry["accepted_at"]))
    elif sort_key == "grade":
        entries.sort(key=lambda entry: (
            GRADE_RANK.get(entry["rarity"], 7), -(entry["power"] or 0), -entry["accepted_at"],
        ))
    elif sort_key == "power":
        entries.sort(key=lambda entry: (-(entry["power"] or 0), -entry["accepted_at"]))
    else:
        entries.sort(key=lambda entry: -entry["accepted_at"])
    total = len(entries)
    pages = max(1, (total + limit - 1) // limit) if total else 0
    page = min(page, pages) if pages else 1
    page_entries = entries[(page - 1) * limit:(page - 1) * limit + limit]
    _hydrate_entries(store, page_entries)
    page_tasks: dict[str, dict[str, Any]] = {}
    items = []
    for entry in page_entries:
        task = entry.get("task")
        if task is None:
            continue
        page_tasks[entry["task_id"]] = task
        item = _item(entry["sub"], task)
        rarity = str(entry.get("rarity") or "")
        if rarity in CARD_RARITIES or rarity == "":
            item["rarity"] = rarity
        if entry.get("power") is not None:
            item["power"] = int(entry["power"])
        items.append(item)
    if share_stats is None:
        _apply_share_card_ratings(app, items, page_tasks)
    return {
        "state": state,
        "handle": handle,
        "fetched_at": int(time.time()),
        "accepted_count": stats["accepted"],
        "total": total,
        "page": page,
        "limit": limit,
        "pages": pages,
        "stats": stats,
        "items": items,
    }


def build(app: Any, *, handle: str, state: str, page: int = 1, limit: int = DEFAULT_PAGE_SIZE,
          grade: str = "all", desk: str = "all", sort: str = "recent", query: str = "",
          lang: str = "zh") -> dict[str, Any]:
    store = getattr(getattr(app, "CONTROL_PLANE", None), "store", None)
    if store is None:
        raise ValueError("control plane store unavailable")
    page = max(1, int(page or 1))
    limit = max(1, min(MAX_PAGE_SIZE, int(limit or DEFAULT_PAGE_SIZE)))
    grade_filter = str(grade or "all").strip()
    desk_filter = str(desk or "all").strip()
    needle = str(query or "").strip().lower()
    sort_key = str(sort or "recent").strip().lower()
    if sort_key not in VALID_SORTS:
        sort_key = "recent"
    parts = _cache_parts(app, store)
    if parts is None:
        return _build_uncached(
            app, store, handle=handle, state=state, page=page, limit=limit,
            grade_filter=grade_filter, desk_filter=desk_filter, sort_key=sort_key,
            needle=needle, lang=lang, parts=None, allow_stale=False,
        )
    allow_stale = bool(
        getattr(store, "three_db_lifecycle", None) is not None
        or getattr(store, "_my_proofs_swr_enabled", False)
    )
    cache = getattr(app, "BOARD_CACHE", None)
    page_key = (handle.lower(), state, page, limit, grade_filter, desk_filter, sort_key, needle, lang, parts[0])
    payload = _cached_run(
        cache,
        "_my_proofs_page_cache",
        "_my_proofs_page_inflight",
        "_my_proofs_page_refreshing",
        page_key,
        MY_PROOFS_PAGE_TTL,
        MY_PROOFS_STALE_TTL,
        MY_PROOFS_PAGE_MAX,
        lambda: _cache_parts(app, store),
        parts,
        lambda: _build_uncached(
            app, store, handle=handle, state=state, page=page, limit=limit,
            grade_filter=grade_filter, desk_filter=desk_filter, sort_key=sort_key,
            needle=needle, lang=lang, parts=_cache_parts(app, store), allow_stale=allow_stale,
        ),
        allow_stale=allow_stale,
        bg_builder=lambda: _build_uncached(
            app, store, handle=handle, state=state, page=page, limit=limit,
            grade_filter=grade_filter, desk_filter=desk_filter, sort_key=sort_key,
            needle=needle, lang=lang, parts=_cache_parts(app, store), allow_stale=False,
        ),
    )
    return {**payload, "fetched_at": int(time.time())}
