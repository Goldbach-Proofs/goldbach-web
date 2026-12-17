"""Read-only public task event feed for post-archive proved/refuted tasks.

Events are derived from existing immutable truth (`tasks` and `verified_proofs`)
so no extra write path, outbox or schema migration is required for Phase 1.
A task is visible as an event only after:

* its status is `proved` or `refuted`;
* its entry proof row is archived (`verified_proofs.archived_commit_sha` and
  `verified_proofs.archived_at` populated); and
* both the task and its desk are public.

The feed is ordered by `(archived_at, task_id)` and uses an opaque cursor so
pollers can page forward without missing or duplicating events. Event IDs are
deterministic for idempotent consumers.
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import json
from typing import Any

EVENT_TYPE_BY_STATUS = {"proved": "task.proved", "refuted": "task.refuted"}
STATUS_BY_EVENT_TYPE = {value: key for key, value in EVENT_TYPE_BY_STATUS.items()}
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
CURSOR_VERSION = 1


def _store_error(code: str, message: str):
    from .store import StoreError

    return StoreError(code, message, status=400)


def _parse_limit(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_LIMIT
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise _store_error("invalid_limit", "limit must be an integer between 1 and 500")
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
    statuses = [STATUS_BY_EVENT_TYPE[item] for item in selected_types]
    cursor = decode_cursor(after)
    page_size = _parse_limit(limit)

    clauses = [
        "t.status IN (" + ",".join("?" for _ in statuses) + ")",
        "t.visibility = 'public'",
        "d.visibility = 'public'",
        "vp.module = t.resolved_module",
        "vp.archived_commit_sha IS NOT NULL",
        "vp.archived_commit_sha != ''",
        "vp.archived_at IS NOT NULL",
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
        clauses.append("(vp.archived_at > ? OR (vp.archived_at = ? AND t.id > ?))")
        params.extend([cursor_at, cursor_at, cursor_id])
    params.append(page_size + 1)

    sql = (
        "SELECT t.id AS task_id, t.desk, t.route_id, t.status AS task_status, "
        "t.statement_sha256, t.metadata_json, t.resolved_module, "
        "vp.module AS proof_module, vp.entry_file, vp.entry_sha256, "
        "vp.archived_commit_sha, vp.archived_at "
        "FROM tasks t "
        "JOIN desks d ON d.slug = t.desk "
        "JOIN verified_proofs vp ON vp.module = t.resolved_module AND vp.task_id = t.id "
        "WHERE " + " AND ".join(clauses) + " "
        "ORDER BY vp.archived_at ASC, t.id ASC LIMIT ?"
    )
    with store._read_core() as db:
        rows = db.execute(sql, params).fetchall()

    has_more = len(rows) > page_size
    rows = rows[:page_size]
    events = [_event_from_row(row) for row in rows]
    if rows:
        last = rows[-1]
        next_cursor = encode_cursor(int(last["archived_at"]), str(last["task_id"]))
    elif cursor is not None:
        next_cursor = encode_cursor(cursor[0], cursor[1])
    else:
        next_cursor = ""
    return {
        "schema_version": 1,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "events": events,
    }
