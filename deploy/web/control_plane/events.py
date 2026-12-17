"""Read-only public task event feed for post-archive proved/refuted tasks.

Events are derived from existing immutable truth (`tasks` and `verified_proofs`)
so no extra write path or outbox is required for Phase 1. A task is visible as
an event only after:

* its status is `proved` or `refuted`;
* its entry proof row is archived (`verified_proofs.archived_commit_sha` and
  `verified_proofs.archived_at` populated); and
* both the task and its desk are public.

The feed is ordered by `(verified_proofs.archived_at, verified_proofs.task_id)`
and uses an opaque cursor so pollers can page forward without missing or
duplicating events. Event IDs are deterministic for idempotent consumers.

Low-resource server optimizations:

* queries start from the small archived-proof slice via
  `idx_verified_proofs_archived(archived_at, task_id) WHERE archived_at IS NOT NULL`
  so empty/caught-up polls do not scan the full public task table;
* default page size is 50 (max 100);
* identical responses are cached in-process for a few seconds with an ETag
  (`If-None-Match` -> 304) and `Cache-Control: public, max-age=5`;
* after an unfiltered query reaches the latest event, a short-TTL watermark
  answers caught-up cursors with an empty page without touching the DB;
* concurrent identical cache misses are coalesced (singleflight).
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any

EVENT_TYPE_BY_STATUS = {"proved": "task.proved", "refuted": "task.refuted"}
STATUS_BY_EVENT_TYPE = {value: key for key, value in EVENT_TYPE_BY_STATUS.items()}
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
CURSOR_VERSION = 1
CACHE_TTL = max(0.0, float(os.environ.get("GOLDBACH_EVENT_CACHE_TTL", "5") or "5"))
WATERMARK_TTL = CACHE_TTL
CACHE_CONTROL = "public, max-age=5"
CACHE_MAX_ENTRIES = 256

_CACHE_LOCK = threading.Lock()


def _store_error(code: str, message: str):
    from .store import StoreError

    return StoreError(code, message, status=400)


def _parse_limit(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise _store_error("invalid_limit", "limit must be an integer between 1 and 100")
    return max(1, min(MAX_LIMIT, parsed))


def _parse_types(types: Any) -> list[str]:
    if types is None or types == "":
        selected = ["task.proved", "task.refuted"]
    elif isinstance(types, str):
        selected = [item.strip().lower() for item in types.split(",") if item.strip()]
    elif isinstance(types, (list, tuple)):
        selected = [str(item).strip().lower() for item in types if str(item).strip()]
    else:
        raise _store_error("invalid_types", "types must be a comma-separated event type list")
    if not selected:
        selected = ["task.proved", "task.refuted"]
    unknown = [item for item in selected if item not in STATUS_BY_EVENT_TYPE]
    if unknown:
        raise _store_error("invalid_types", f"unsupported event type(s): {', '.join(unknown)}")
    return list(dict.fromkeys(selected))


def encode_cursor(archived_at: int, task_id: str) -> str:
    payload = {"v": CURSOR_VERSION, "at": int(archived_at), "id": task_id}
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> tuple[int, str] | None:
    if cursor is None:
        return None
    value = str(cursor).strip()
    if not value:
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        data = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise _store_error("invalid_cursor", "cursor is not a valid event cursor")
    if (
        not isinstance(data, dict)
        or data.get("v") != CURSOR_VERSION
        or not isinstance(data.get("at"), int)
        or isinstance(data.get("at"), bool)
        or data["at"] < 0
        or not isinstance(data.get("id"), str)
        or not data["id"]
    ):
        raise _store_error("invalid_cursor", "cursor is not a valid event cursor")
    return int(data["at"]), data["id"]


def _event_from_row(row: Any) -> dict[str, Any]:
    task_id = str(row["task_id"])
    status = str(row["task_status"])
    event_type = EVENT_TYPE_BY_STATUS[status]
    entry_sha256 = str(row["entry_sha256"] or "").strip().lower()
    commit_sha = str(row["archived_commit_sha"] or "").strip().lower()
    archived_at = int(row["archived_at"])
    occurred_at = _dt.datetime.fromtimestamp(archived_at, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    source = ""
    try:
        meta = json.loads(row["metadata_json"] or "{}")
        if isinstance(meta, dict) and isinstance(meta.get("source"), str):
            source = meta["source"]
    except (TypeError, ValueError):
        source = ""
    digest_input = "|".join((task_id, event_type, entry_sha256, commit_sha))
    event_id = "sha256:" + hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
    return {
        "schema_version": 1,
        "event_id": event_id,
        "event_type": event_type,
        "occurred_at": occurred_at,
        "task_id": task_id,
        "desk": str(row["desk"]),
        "route_id": str(row["route_id"]),
        "module": str(row["proof_module"] or ""),
        "entry_file": str(row["entry_file"] or ""),
        "entry_sha256": entry_sha256,
        "statement_sha256": str(row["statement_sha256"] or "").lower(),
        "commit_sha": commit_sha,
        "source": source,
    }


def _serialize(payload: dict[str, Any]) -> tuple[bytes, str]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
    return raw, etag


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    validators = {item.strip().removeprefix("W/") for item in header.split(",")}
    return etag in validators or "*" in validators


def _cache_for(store: Any) -> dict[str, Any]:
    cache = getattr(store, "_event_feed_cache", None)
    if cache is None:
        with _CACHE_LOCK:
            cache = getattr(store, "_event_feed_cache", None)
            if cache is None:
                cache = {
                    "entries": OrderedDict(),
                    "inflight": {},
                    "watermark": None,  # (archived_at, task_id, stored_at_monotonic)
                }
                setattr(store, "_event_feed_cache", cache)
    return cache


def _cache_get(cache: dict[str, Any], key: tuple, now: float):
    entry = cache["entries"].get(key)
    if entry is None:
        return None
    expires_at, payload, raw, etag = entry
    if expires_at <= now:
        cache["entries"].pop(key, None)
        return None
    cache["entries"].move_to_end(key)
    return payload, raw, etag


def _cache_put(cache: dict[str, Any], key: tuple, payload: dict[str, Any], raw: bytes, etag: str, now: float):
    cache["entries"][key] = (now + CACHE_TTL, payload, raw, etag)
    cache["entries"].move_to_end(key)
    while len(cache["entries"]) > CACHE_MAX_ENTRIES:
        cache["entries"].popitem(last=False)


def _empty_payload(cursor: tuple[int, str] | None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "next_cursor": encode_cursor(cursor[0], cursor[1]) if cursor is not None else "",
        "has_more": False,
        "events": [],
    }


def _query_events(
    store: Any,
    *,
    statuses: list[str],
    cursor: tuple[int, str] | None,
    page_size: int,
    desk: str | None,
    task_id: str | None,
    route_id: str | None,
) -> tuple[list[Any], bool]:
    clauses = [
        "vp.archived_at IS NOT NULL",
        "vp.archived_commit_sha IS NOT NULL",
        "vp.archived_commit_sha != ''",
        "t.status IN (" + ",".join("?" for _ in statuses) + ")",
        "t.visibility = 'public'",
        "d.visibility = 'public'",
    ]
    params: list[Any] = list(statuses)
    if desk:
        clauses.append("t.desk = ?")
        params.append(str(desk))
    if task_id:
        clauses.append("t.id = ?")
        params.append(str(task_id))
    if route_id:
        clauses.append("t.route_id = ?")
        params.append(str(route_id))
    if cursor is not None:
        cursor_at, cursor_id = cursor
        clauses.append("(vp.archived_at > ? OR (vp.archived_at = ? AND vp.task_id > ?))")
        params.extend([cursor_at, cursor_at, cursor_id])
    params.append(page_size + 1)

    clauses.extend([
        "t.id = vp.task_id",
        "t.resolved_module = vp.module",
        "d.slug = t.desk",
    ])
    sql = (
        "SELECT t.id AS task_id, t.desk, t.route_id, t.status AS task_status, "
        "t.statement_sha256, t.metadata_json, t.resolved_module, "
        "vp.module AS proof_module, vp.entry_file, vp.entry_sha256, "
        "vp.archived_commit_sha, vp.archived_at "
        "FROM verified_proofs vp "
        "CROSS JOIN tasks t CROSS JOIN desks d "
        "WHERE " + " AND ".join(clauses) + " "
        "ORDER BY vp.archived_at ASC, vp.task_id ASC LIMIT ?"
    )
    with store._read_core() as db:
        rows = db.execute(sql, params).fetchall()
    has_more = len(rows) > page_size
    return list(rows[:page_size]), has_more


def _payload_for(
    store: Any,
    *,
    selected_types: list[str],
    cursor: tuple[int, str] | None,
    page_size: int,
    desk: str | None,
    task_id: str | None,
    route_id: str | None,
) -> dict[str, Any]:
    if cursor is not None:
        decode_cursor(encode_cursor(cursor[0], cursor[1]))  # validate canonical round-trip
    cache = _cache_for(store)
    key = (
        cursor,
        tuple(selected_types),
        page_size,
        desk or "",
        task_id or "",
        route_id or "",
    )
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _cache_get(cache, key, now)
        if cached is not None:
            return cached[0]
        watermark = cache.get("watermark")
        if (
            cursor is not None
            and watermark is not None
            and now - watermark[2] < WATERMARK_TTL
            and ((cursor[0] > watermark[0]) or (cursor[0] == watermark[0] and cursor[1] >= watermark[1]))
        ):
            payload = _empty_payload(cursor)
            raw, etag = _serialize(payload)
            _cache_put(cache, key, payload, raw, etag, now)
            return payload
        waiter = cache["inflight"].get(key)
        if waiter is None:
            waiter = threading.Event()
            cache["inflight"][key] = waiter
            creator = True
        else:
            creator = False
    if not creator:
        waiter.wait(timeout=5.0)
        with _CACHE_LOCK:
            cached = _cache_get(cache, key, time.monotonic())
            if cached is not None:
                return cached[0]
    try:
        statuses = [STATUS_BY_EVENT_TYPE[item] for item in selected_types]
        rows, has_more = _query_events(
            store,
            statuses=statuses,
            cursor=cursor,
            page_size=page_size,
            desk=desk,
            task_id=task_id,
            route_id=route_id,
        )
        events = [_event_from_row(row) for row in rows]
        if rows:
            last = rows[-1]
            next_cursor = encode_cursor(int(last["archived_at"]), str(last["task_id"]))
        elif cursor is not None:
            next_cursor = encode_cursor(cursor[0], cursor[1])
        else:
            next_cursor = ""
        payload = {
            "schema_version": 1,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "events": events,
        }
        raw, etag = _serialize(payload)
        now = time.monotonic()
        with _CACHE_LOCK:
            _cache_put(cache, key, payload, raw, etag, now)
            unfiltered = not (desk or task_id or route_id) and set(selected_types) == {
                "task.proved", "task.refuted",
            }
            if unfiltered and not has_more and rows:
                last = rows[-1]
                cache["watermark"] = (int(last["archived_at"]), str(last["task_id"]), now)
            cache["inflight"].pop(key, None)
            waiter.set()
        return payload
    except BaseException:
        with _CACHE_LOCK:
            cache["inflight"].pop(key, None)
            waiter.set()
        raise


def list_task_events(
    store: Any,
    *,
    after: str | None = None,
    types: Any = None,
    limit: Any = None,
    desk: str | None = None,
    task_id: str | None = None,
    route_id: str | None = None,
) -> dict[str, Any]:
    """Return public post-archive proved/refuted events after an opaque cursor."""
    selected_types = _parse_types(types)
    cursor = decode_cursor(after)
    page_size = _parse_limit(limit)
    return _payload_for(
        store,
        selected_types=selected_types,
        cursor=cursor,
        page_size=page_size,
        desk=desk or None,
        task_id=task_id or None,
        route_id=route_id or None,
    )


def event_feed_response(
    store: Any,
    *,
    after: str | None = None,
    types: Any = None,
    limit: Any = None,
    desk: str | None = None,
    task_id: str | None = None,
    route_id: str | None = None,
    if_none_match: str | None = None,
) -> tuple[int, bytes, str]:
    """Return (http_status, raw_json_bytes, etag) with conditional GET support."""
    selected_types = _parse_types(types)
    cursor = decode_cursor(after)
    page_size = _parse_limit(limit)
    cache = _cache_for(store)
    key = (
        cursor,
        tuple(selected_types),
        page_size,
        desk or "",
        task_id or "",
        route_id or "",
    )
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _cache_get(cache, key, now)
        if cached is not None:
            _, raw, etag = cached
            if _etag_matches(if_none_match, etag):
                return 304, b"", etag
            return 200, raw, etag
    payload = _payload_for(
        store,
        selected_types=selected_types,
        cursor=cursor,
        page_size=page_size,
        desk=desk or None,
        task_id=task_id or None,
        route_id=route_id or None,
    )
    raw, etag = _serialize(payload)
    if _etag_matches(if_none_match, etag):
        return 304, b"", etag
    return 200, raw, etag
