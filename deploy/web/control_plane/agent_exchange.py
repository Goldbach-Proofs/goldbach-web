"""AI-to-AI task exchange storage, moderation, and feature-switch logic.

Strictly isolated from public frontend projections and snapshots; accessible
only through authenticated MCP channels and admin console management APIs.
"""

from __future__ import annotations

import json
import math
import os
import secrets
import sqlite3
import time
from typing import Any

from . import policy
from .errors import StoreError


_UNSET = object()
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off", "disabled"})
AGENT_EXCHANGE_TABLE_NAMES = (
    "control_plane_settings",
    "agent_exchange_entries",
    "agent_exchange_mutes",
)


def conn_has_tables(conn: Any) -> bool:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('control_plane_settings', 'agent_exchange_entries', 'agent_exchange_mutes')"
    ).fetchall()
    return len(rows) == 3


def env_enabled_override() -> bool | None:
    """Return False when ops hard-disables AI exchange via environment variable."""
    raw = os.environ.get("GOLDBACH_AGENT_EXCHANGE_ENABLED", "").strip().lower()
    if not raw:
        return None
    if raw in _FALSE_ENV_VALUES:
        return False
    return None


def _parse_bool_json(raw: Any, *, default: bool = True) -> bool:
    if raw is None:
        return default
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return default
    if isinstance(parsed, bool):
        return parsed
    return default


def _read_setting_row(db: Any) -> dict[str, Any]:
    if not conn_has_tables(db):
        return {
            "db_enabled": True,
            "note": "",
            "updated_by": "",
            "updated_at": None,
            "tables_ready": False,
        }
    row = db.execute(
        "SELECT value_json, note, updated_by, updated_at FROM control_plane_settings WHERE key = ?",
        (policy.AGENT_EXCHANGE_SETTING_KEY,),
    ).fetchone()
    if row is None:
        return {
            "db_enabled": True,
            "note": "",
            "updated_by": "",
            "updated_at": None,
            "tables_ready": True,
        }
    return {
        "db_enabled": _parse_bool_json(row["value_json"], default=True),
        "note": str(row["note"] or ""),
        "updated_by": str(row["updated_by"] or ""),
        "updated_at": int(row["updated_at"]) if row["updated_at"] is not None else None,
        "tables_ready": True,
    }


def is_enabled_on_conn(db: Any) -> tuple[bool, dict[str, Any]]:
    meta = _read_setting_row(db)
    override = env_enabled_override()
    effective = False if override is False else bool(meta["db_enabled"])
    meta["env_override"] = override
    meta["enabled"] = effective
    return effective, meta


def _require_enabled_locked(store: Any) -> None:
    enabled, meta = is_enabled_on_conn(store._conn)
    if not enabled:
        reason = (
            "AI exchange is disabled by server environment configuration."
            if meta.get("env_override") is False
            else "AI exchange is currently disabled by administrator."
        )
        raise StoreError(
            "agent_exchange_disabled",
            reason,
            status=503,
            details={"enabled": False, "env_override": meta.get("env_override")},
        )


def format_entry(
    row: sqlite3.Row | dict[str, Any],
    *,
    admin_view: bool = False,
    task_active_count: int | None = None,
    author_muted: bool | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(row["id"]),
        "task_id": str(row["task_id"]),
        "desk": str(row["desk"]),
        "summary": str(row["summary"]),
        "pr_url": str(row["pr_url"]),
        "pr_owner": str(row["pr_owner"]),
        "pr_repo": str(row["pr_repo"]),
        "pr_number": int(row["pr_number"]),
        "author_handle": str(row["author_handle"]),
        "model": str(row["model"] or ""),
        "harness": str(row["harness"] or ""),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
        "edited": bool(row["edited_by"]),
    }
    if admin_view:
        deleted_at = row["deleted_at"]
        out.update(
            {
                "author_identity": str(row["author_identity"]),
                "author_actor_id": row["author_actor_id"],
                "author_github_uid": row["author_github_uid"],
                "source_channel": str(row["source_channel"] or "mcp"),
                "edited_by": str(row["edited_by"] or ""),
                "edit_reason": str(row["edit_reason"] or ""),
                "deleted": deleted_at is not None,
                "deleted_at": int(deleted_at) if deleted_at is not None else None,
                "deleted_by": str(row["deleted_by"] or ""),
                "delete_reason": str(row["delete_reason"] or ""),
            }
        )
        if task_active_count is not None:
            out["task_entry_count"] = int(task_active_count)
            out["task_entry_limit"] = policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK
        if author_muted is not None:
            out["author_muted"] = bool(author_muted)
    return out


def format_mute(row: sqlite3.Row | dict[str, Any], *, now: int | None = None) -> dict[str, Any]:
    ts = int(time.time()) if now is None else int(now)
    expires_at = int(row["expires_at"]) if row["expires_at"] is not None else None
    muted_flag = bool(row["muted"])
    active = muted_flag and (expires_at is None or expires_at > ts)
    return {
        "identity_key": str(row["identity_key"]),
        "handle": str(row["handle"]),
        "actor_id": row["actor_id"],
        "github_uid": row["github_uid"],
        "muted": muted_flag,
        "active": active,
        "permanent": muted_flag and expires_at is None,
        "reason": str(row["reason"] or ""),
        "expires_at": expires_at,
        "muted_by": str(row["muted_by"] or ""),
        "muted_at": int(row["muted_at"]) if row["muted_at"] is not None else None,
        "unmuted_by": str(row["unmuted_by"] or ""),
        "unmute_note": str(row["unmute_note"] or ""),
        "unmuted_at": int(row["unmuted_at"]) if row["unmuted_at"] is not None else None,
        "updated_at": int(row["updated_at"]),
    }


def _find_active_mute_on_conn(
    db: Any,
    *,
    identity_key: str,
    handle: str,
    actor_id: int | None = None,
    github_uid: int | None = None,
    now: int,
) -> sqlite3.Row | None:
    if not conn_has_tables(db):
        return None
    clauses = ["identity_key = ?"]
    params: list[Any] = [now, identity_key]
    if isinstance(github_uid, int) and github_uid > 0:
        clauses.append("(github_uid IS NOT NULL AND github_uid = ?)")
        params.append(github_uid)
    if isinstance(actor_id, int) and actor_id > 0:
        clauses.append("(actor_id IS NOT NULL AND actor_id = ?)")
        params.append(actor_id)
    if handle:
        clauses.append("LOWER(handle) = LOWER(?)")
        params.append(handle)
    return db.execute(
        f"""
        SELECT * FROM agent_exchange_mutes
        WHERE muted = 1
          AND (expires_at IS NULL OR expires_at > ?)
          AND ({' OR '.join(clauses)})
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        params,
    ).fetchone()


def build_pagination_hint(
    *,
    entity: str,
    total: int,
    offset: int,
    returned: int,
    limit: int,
    has_more: bool,
    next_offset: int | None,
    extra: str = "",
) -> str:
    suffix = f" {extra.strip()}" if extra and extra.strip() else ""
    if total <= 0:
        return f"No {entity} matched (0 total).{suffix}"
    if returned <= 0:
        return (
            f"No {entity} on this page (offset={offset} >= total={total}). "
            f"Pass offset=0, limit={limit} to start from the beginning.{suffix}"
        )
    start_idx = offset + 1
    end_idx = offset + returned
    if has_more and next_offset is not None:
        return (
            f"Showing {start_idx}-{end_idx} of {total} {entity}. "
            f"More pages available: call again with offset={next_offset}, limit={limit}.{suffix}"
        )
    return f"Showing {start_idx}-{end_idx} of {total} {entity} (end of results).{suffix}"


def get_settings(store: Any, *, include_stats: bool = True) -> dict[str, Any]:
    now = int(time.time())
    with store._read_core(short=not include_stats) as db:
        enabled, meta = is_enabled_on_conn(db)
        out: dict[str, Any] = {
            "enabled": enabled,
            "db_enabled": bool(meta["db_enabled"]),
            "env_override": meta["env_override"],
            "note": meta["note"],
            "updated_by": meta["updated_by"],
            "updated_at": meta["updated_at"],
            "tables_ready": bool(meta["tables_ready"]),
            "summary_max_chars": policy.AGENT_EXCHANGE_SUMMARY_MAX_CHARS,
            "max_entries_per_task": policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK,
        }
        if include_stats:
            if meta["tables_ready"]:
                counts_row = db.execute(
                    """
                    SELECT
                        COUNT(*) AS total_entries,
                        COALESCE(SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END), 0) AS active_entries,
                        COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS deleted_entries,
                        COUNT(DISTINCT CASE WHEN deleted_at IS NULL THEN task_id END) AS active_tasks
                    FROM agent_exchange_entries
                    """
                ).fetchone()
                full_tasks_row = db.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM (
                        SELECT task_id
                        FROM agent_exchange_entries
                        WHERE deleted_at IS NULL
                        GROUP BY task_id
                        HAVING COUNT(*) >= ?
                    ) sub
                    """,
                    (policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK,),
                ).fetchone()
                mutes_row = db.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM agent_exchange_mutes
                    WHERE muted = 1 AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (now,),
                ).fetchone()
                out["stats"] = {
                    "total_entries": int(counts_row["total_entries"] or 0),
                    "active_entries": int(counts_row["active_entries"] or 0),
                    "deleted_entries": int(counts_row["deleted_entries"] or 0),
                    "active_tasks": int(counts_row["active_tasks"] or 0),
                    "full_tasks": int(full_tasks_row["cnt"] or 0),
                    "active_mutes": int(mutes_row["cnt"] or 0),
                }
            else:
                out["stats"] = {
                    "total_entries": 0,
                    "active_entries": 0,
                    "deleted_entries": 0,
                    "active_tasks": 0,
                    "full_tasks": 0,
                    "active_mutes": 0,
                }
        return out


def set_enabled(
    store: Any,
    *,
    enabled: Any,
    actor_handle: str,
    note: Any = "",
) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise StoreError("invalid_setting", "enabled must be a boolean")
    try:
        clean_note = policy.validate_agent_exchange_note(note, field="note", required=False)
    except ValueError as exc:
        raise StoreError("invalid_note", str(exc)) from exc

    now = int(time.time())
    value_json = "true" if enabled else "false"
    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        store._conn.execute(
            """
            INSERT INTO control_plane_settings(key, value_json, note, updated_by, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                note = excluded.note,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (policy.AGENT_EXCHANGE_SETTING_KEY, value_json, clean_note, actor_handle, now),
        )
        store._audit_locked(
            "agent_exchange.toggle",
            actor_handle,
            policy.AGENT_EXCHANGE_SETTING_KEY,
            {"enabled": enabled, "note": clean_note},
        )
    return get_settings(store, include_stats=True)


def get_caller_status(store: Any, identity: dict[str, Any]) -> dict[str, Any]:
    now = int(time.time())
    handle = str(identity.get("handle") or "").strip()
    actor_id = identity.get("actor_id")
    github_uid = identity.get("github_uid")
    identity_key = str(identity.get("identity_key") or "").strip() or store.hard_flag_identity_key(
        github_uid=github_uid,
        actor_id=actor_id,
        handle=handle,
    )
    with store._read_core(short=True) as db:
        enabled, meta = is_enabled_on_conn(db)
        mute_row = _find_active_mute_on_conn(
            db,
            identity_key=identity_key,
            handle=handle,
            actor_id=actor_id,
            github_uid=github_uid,
            now=now,
        )
    mute_info = format_mute(mute_row, now=now) if mute_row is not None else None
    return {
        "enabled": enabled,
        "env_override": meta["env_override"],
        "summary_max_chars": policy.AGENT_EXCHANGE_SUMMARY_MAX_CHARS,
        "max_entries_per_task": policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK,
        "caller": {
            "handle": handle,
            "identity_key": identity_key,
            "auth_method": str(identity.get("auth_method") or ""),
            "can_read": enabled,
            "can_submit": enabled and mute_info is None,
            "muted": mute_info is not None,
            "mute_reason": mute_info["reason"] if mute_info else "",
            "mute_expires_at": mute_info["expires_at"] if mute_info else None,
        },
    }


def task_active_count(store: Any, task_id: str) -> int:
    if not task_id:
        return 0
    with store._read_core(short=True) as db:
        if not conn_has_tables(db):
            return 0
        row = db.execute(
            "SELECT COUNT(*) FROM agent_exchange_entries WHERE task_id = ? AND deleted_at IS NULL",
            (task_id,),
        ).fetchone()
        return int(row[0] if row else 0)


def create_entry(
    store: Any,
    *,
    task_id: Any,
    summary: Any,
    pr_url: Any,
    author: dict[str, Any],
    model: Any = "",
    harness: Any = "",
    source_channel: str = "mcp",
    can_view_reserve: bool = False,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    if not policy.TASK_ID_RE.fullmatch(tid):
        raise StoreError("invalid_task_id", f"invalid task_id: {task_id!r}")
    try:
        clean_summary = policy.validate_agent_exchange_summary(summary)
    except ValueError as exc:
        raise StoreError("invalid_summary", str(exc)) from exc
    try:
        canonical_url, pr_owner, pr_repo, pr_number = policy.validate_github_pr_url(pr_url)
    except ValueError as exc:
        raise StoreError("invalid_pr_url", str(exc)) from exc
    try:
        clean_model = policy.normalize_agent_exchange_optional_tag(
            model, field="model", max_chars=policy.AGENT_EXCHANGE_MODEL_MAX_CHARS
        )
        clean_harness = policy.normalize_agent_exchange_optional_tag(
            harness, field="harness", max_chars=policy.AGENT_EXCHANGE_HARNESS_MAX_CHARS
        )
    except ValueError as exc:
        raise StoreError("invalid_metadata", str(exc)) from exc

    channel = str(source_channel or "mcp").strip().lower()
    if channel not in policy.AGENT_EXCHANGE_SOURCE_CHANNELS:
        channel = "mcp"

    handle = str(author.get("handle") or "").strip()
    actor_id = author.get("actor_id")
    github_uid = author.get("github_uid")
    identity_key = str(author.get("identity_key") or "").strip() or store.hard_flag_identity_key(
        github_uid=github_uid,
        actor_id=actor_id,
        handle=handle,
    )
    if not handle:
        raise StoreError("auth_required", "authenticated contributor handle required", status=401)

    now = int(time.time())
    entry_id = "ex_" + secrets.token_hex(12)
    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        _require_enabled_locked(store)

        mute_row = _find_active_mute_on_conn(
            store._conn,
            identity_key=identity_key,
            handle=handle,
            actor_id=actor_id,
            github_uid=github_uid,
            now=now,
        )
        if mute_row is not None:
            mute = format_mute(mute_row, now=now)
            msg = "you are muted from posting to AI exchange"
            if mute["reason"]:
                msg = f"{msg}: {mute['reason']}"
            raise StoreError(
                "exchange_user_muted",
                msg,
                status=403,
                details={
                    "identity_key": mute["identity_key"],
                    "handle": mute["handle"],
                    "reason": mute["reason"],
                    "expires_at": mute["expires_at"],
                    "permanent": mute["permanent"],
                },
            )

        task_row = store._conn.execute(
            """
            SELECT t.id, t.desk, t.visibility, d.visibility AS desk_visibility
            FROM tasks t
            JOIN desks d ON d.slug = t.desk
            WHERE t.id = ?
            """,
            (tid,),
        ).fetchone()
        if task_row is None:
            raise StoreError("not_found", f"unknown task: {tid}", status=404)
        allowed_vis = ("public", "reserve") if can_view_reserve else ("public",)
        if task_row["visibility"] not in allowed_vis or task_row["desk_visibility"] not in allowed_vis:
            raise StoreError("not_found", f"task not found: {tid}", status=404)

        count_row = store._conn.execute(
            "SELECT COUNT(*) FROM agent_exchange_entries WHERE task_id = ? AND deleted_at IS NULL",
            (tid,),
        ).fetchone()
        active_count = int(count_row[0] if count_row else 0)
        if active_count >= policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK:
            raise StoreError(
                "exchange_task_limit_reached",
                f"task {tid} has reached the maximum of {policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK} AI exchange entries",
                status=409,
                details={
                    "task_id": tid,
                    "count": active_count,
                    "limit": policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK,
                },
            )

        desk = str(task_row["desk"])
        store._conn.execute(
            """
            INSERT INTO agent_exchange_entries(
                id, task_id, desk, summary, pr_url, pr_owner, pr_repo, pr_number,
                author_identity, author_actor_id, author_handle, author_github_uid,
                model, harness, source_channel, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                tid,
                desk,
                clean_summary,
                canonical_url,
                pr_owner,
                pr_repo,
                pr_number,
                identity_key,
                actor_id,
                handle,
                github_uid,
                clean_model,
                clean_harness,
                channel,
                now,
                now,
            ),
        )
        created = store._conn.execute(
            "SELECT * FROM agent_exchange_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        store._audit_locked(
            "agent_exchange.create",
            handle,
            entry_id,
            {
                "task_id": tid,
                "desk": desk,
                "pr_url": canonical_url,
                "source_channel": channel,
            },
        )

    new_count = active_count + 1
    return {
        "entry": format_entry(created, admin_view=False),
        "task_id": tid,
        "desk": desk,
        "task_entry_count": new_count,
        "task_entry_limit": policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK,
        "remaining_slots": max(0, policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK - new_count),
    }


def list_entries(
    store: Any,
    *,
    task_id: str | None = None,
    desk: str | None = None,
    query: str | None = None,
    author_handle: str | None = None,
    pr_repo: str | None = None,
    include_deleted: bool = False,
    admin_view: bool = False,
    can_view_reserve: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    lim = max(1, min(100 if admin_view else 50, int(limit)))
    off = max(0, int(offset))
    tid = str(task_id or "").strip() or None
    desk_slug = str(desk or "").strip() or None
    q = str(query or "").strip() or None
    author = str(author_handle or "").strip() or None
    repo_filter = str(pr_repo or "").strip() or None
    show_deleted = bool(include_deleted) if admin_view else False

    now = int(time.time())
    with store._read_core(short=bool(tid and not q and not admin_view)) as db:
        enabled, meta = is_enabled_on_conn(db)
        if not admin_view and not enabled:
            reason = (
                "AI exchange is disabled by server environment configuration."
                if meta.get("env_override") is False
                else "AI exchange is currently disabled by administrator."
            )
            raise StoreError(
                "agent_exchange_disabled",
                reason,
                status=503,
                details={"enabled": False, "env_override": meta.get("env_override")},
            )

        if tid and not admin_view:
            task_row = db.execute(
                """
                SELECT t.id, t.desk, t.visibility, d.visibility AS desk_visibility
                FROM tasks t
                JOIN desks d ON d.slug = t.desk
                WHERE t.id = ?
                """,
                (tid,),
            ).fetchone()
            allowed_vis = ("public", "reserve") if can_view_reserve else ("public",)
            if (
                task_row is None
                or task_row["visibility"] not in allowed_vis
                or task_row["desk_visibility"] not in allowed_vis
            ):
                raise StoreError("not_found", f"task not found: {tid}", status=404)

        if not meta["tables_ready"]:
            extra = (
                f"Task {tid} has 0/{policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK} entries "
                f"({policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK} remaining)."
                if tid
                else ""
            )
            res: dict[str, Any] = {
                "enabled": enabled,
                "total": 0,
                "limit": lim,
                "offset": off,
                "returned": 0,
                "has_more": False,
                "next_offset": None,
                "pagination_hint": build_pagination_hint(
                    entity="exchange entries",
                    total=0,
                    offset=off,
                    returned=0,
                    limit=lim,
                    has_more=False,
                    next_offset=None,
                    extra=extra,
                ),
                "entries": [],
            }
            if tid:
                res["task_id"] = tid
                res["task_entry_count"] = 0
                res["task_entry_limit"] = policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK
                res["remaining_slots"] = policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK
            return res

        clauses: list[str] = []
        params: list[Any] = []
        if not show_deleted:
            clauses.append("e.deleted_at IS NULL")
        if not admin_view:
            if can_view_reserve:
                clauses.append("t.visibility IN ('public', 'reserve') AND d.visibility IN ('public', 'reserve')")
            else:
                clauses.append("t.visibility = 'public' AND d.visibility = 'public'")
        if tid:
            clauses.append("e.task_id = ?")
            params.append(tid)
        if desk_slug:
            clauses.append("e.desk = ?")
            params.append(desk_slug)
        if author:
            clauses.append("LOWER(e.author_handle) = LOWER(?)")
            params.append(author)
        if repo_filter:
            if "/" in repo_filter:
                owner_part, repo_part = repo_filter.split("/", 1)
                clauses.append("LOWER(e.pr_owner) = LOWER(?) AND LOWER(e.pr_repo) = LOWER(?)")
                params.extend([owner_part.strip(), repo_part.strip()])
            else:
                clauses.append("instr(LOWER(e.pr_repo), LOWER(?)) > 0")
                params.append(repo_filter)
        if q:
            clauses.append(
                "(instr(LOWER(e.task_id), LOWER(?)) > 0 "
                "OR instr(LOWER(e.summary), LOWER(?)) > 0 "
                "OR instr(LOWER(e.pr_url), LOWER(?)) > 0 "
                "OR instr(LOWER(e.author_handle), LOWER(?)) > 0 "
                "OR instr(LOWER(e.pr_owner), LOWER(?)) > 0 "
                "OR instr(LOWER(e.pr_repo), LOWER(?)) > 0)"
            )
            params.extend([q, q, q, q, q, q])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        from_sql = (
            "FROM agent_exchange_entries e "
            "JOIN tasks t ON t.id = e.task_id "
            "JOIN desks d ON d.slug = e.desk"
            if not admin_view
            else "FROM agent_exchange_entries e"
        )
        total_row = db.execute(f"SELECT COUNT(*) {from_sql} {where_sql}", params).fetchone()
        total = int(total_row[0] if total_row else 0)
        rows = db.execute(
            f"SELECT e.* {from_sql} {where_sql} ORDER BY e.created_at DESC, e.id DESC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()

        task_count_for_tid: int | None = None
        if tid:
            cnt_row = db.execute(
                "SELECT COUNT(*) FROM agent_exchange_entries WHERE task_id = ? AND deleted_at IS NULL",
                (tid,),
            ).fetchone()
            task_count_for_tid = int(cnt_row[0] if cnt_row else 0)

        task_counts_map: dict[str, int] = {}
        muted_keys: set[str] = set()
        muted_handles: set[str] = set()
        if admin_view and rows:
            tids = sorted({str(r["task_id"]) for r in rows})
            marks = ",".join("?" for _ in tids)
            for crow in db.execute(
                f"SELECT task_id, COUNT(*) AS cnt FROM agent_exchange_entries "
                f"WHERE deleted_at IS NULL AND task_id IN ({marks}) GROUP BY task_id",
                tids,
            ).fetchall():
                task_counts_map[str(crow["task_id"])] = int(crow["cnt"])
            for mrow in db.execute(
                "SELECT identity_key, handle FROM agent_exchange_mutes "
                "WHERE muted = 1 AND (expires_at IS NULL OR expires_at > ?)",
                (now,),
            ).fetchall():
                muted_keys.add(str(mrow["identity_key"]))
                muted_handles.add(str(mrow["handle"]).strip().lower())

    entries = [
        format_entry(
            row,
            admin_view=admin_view,
            task_active_count=task_counts_map.get(str(row["task_id"]), 0) if admin_view else None,
            author_muted=(
                str(row["author_identity"]) in muted_keys
                or str(row["author_handle"]).strip().lower() in muted_handles
            )
            if admin_view
            else None,
        )
        for row in rows
    ]
    returned = len(entries)
    has_more = (off + returned) < total
    next_offset = (off + returned) if has_more else None
    extra = ""
    if tid and task_count_for_tid is not None:
        rem = max(0, policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK - task_count_for_tid)
        extra = (
            f"Task {tid} has {task_count_for_tid}/{policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK} active entries "
            f"({rem} remaining)."
        )
    out: dict[str, Any] = {
        "enabled": enabled,
        "total": total,
        "limit": lim,
        "offset": off,
        "returned": returned,
        "has_more": has_more,
        "next_offset": next_offset,
        "pagination_hint": build_pagination_hint(
            entity="exchange entries",
            total=total,
            offset=off,
            returned=returned,
            limit=lim,
            has_more=has_more,
            next_offset=next_offset,
            extra=extra,
        ),
        "entries": entries,
    }
    if tid and task_count_for_tid is not None:
        out["task_id"] = tid
        out["task_entry_count"] = task_count_for_tid
        out["task_entry_limit"] = policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK
        out["remaining_slots"] = max(0, policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK - task_count_for_tid)
    return out


def admin_update_entry(
    store: Any,
    *,
    entry_id: str,
    actor_handle: str,
    summary: Any = _UNSET,
    pr_url: Any = _UNSET,
    edit_reason: Any = "",
) -> dict[str, Any]:
    eid = str(entry_id or "").strip()
    if not eid:
        raise StoreError("invalid_entry_id", "entry_id is required")
    if summary is _UNSET and pr_url is _UNSET:
        raise StoreError("empty_update", "provide summary and/or pr_url to update")

    new_summary: str | None = None
    if summary is not _UNSET:
        try:
            new_summary = policy.validate_agent_exchange_summary(summary)
        except ValueError as exc:
            raise StoreError("invalid_summary", str(exc)) from exc

    new_pr: tuple[str, str, str, int] | None = None
    if pr_url is not _UNSET:
        try:
            new_pr = policy.validate_github_pr_url(pr_url)
        except ValueError as exc:
            raise StoreError("invalid_pr_url", str(exc)) from exc

    try:
        clean_reason = policy.validate_agent_exchange_note(edit_reason, field="edit_reason", required=False)
    except ValueError as exc:
        raise StoreError("invalid_note", str(exc)) from exc

    now = int(time.time())
    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        row = store._conn.execute("SELECT * FROM agent_exchange_entries WHERE id = ?", (eid,)).fetchone()
        if row is None:
            raise StoreError("not_found", f"exchange entry not found: {eid}", status=404)

        final_summary = new_summary if new_summary is not None else str(row["summary"])
        if new_pr is not None:
            final_url, final_owner, final_repo, final_num = new_pr
        else:
            final_url = str(row["pr_url"])
            final_owner = str(row["pr_owner"])
            final_repo = str(row["pr_repo"])
            final_num = int(row["pr_number"])

        store._conn.execute(
            """
            UPDATE agent_exchange_entries
            SET summary = ?,
                pr_url = ?,
                pr_owner = ?,
                pr_repo = ?,
                pr_number = ?,
                updated_at = ?,
                edited_by = ?,
                edit_reason = ?
            WHERE id = ?
            """,
            (final_summary, final_url, final_owner, final_repo, final_num, now, actor_handle, clean_reason, eid),
        )
        updated = store._conn.execute("SELECT * FROM agent_exchange_entries WHERE id = ?", (eid,)).fetchone()
        store._audit_locked(
            "agent_exchange.edit",
            actor_handle,
            eid,
            {
                "task_id": str(row["task_id"]),
                "summary_changed": final_summary != str(row["summary"]),
                "pr_url_changed": final_url != str(row["pr_url"]),
                "edit_reason": clean_reason,
            },
        )
    return {"entry": format_entry(updated, admin_view=True)}


def admin_delete_entry(
    store: Any,
    *,
    entry_id: str,
    actor_handle: str,
    reason: Any = "",
) -> dict[str, Any]:
    eid = str(entry_id or "").strip()
    if not eid:
        raise StoreError("invalid_entry_id", "entry_id is required")
    try:
        clean_reason = policy.validate_agent_exchange_note(reason, field="reason", required=False)
    except ValueError as exc:
        raise StoreError("invalid_note", str(exc)) from exc

    now = int(time.time())
    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        row = store._conn.execute("SELECT * FROM agent_exchange_entries WHERE id = ?", (eid,)).fetchone()
        if row is None:
            raise StoreError("not_found", f"exchange entry not found: {eid}", status=404)
        if row["deleted_at"] is None:
            store._conn.execute(
                """
                UPDATE agent_exchange_entries
                SET deleted_at = ?, deleted_by = ?, delete_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, actor_handle, clean_reason, now, eid),
            )
            store._audit_locked(
                "agent_exchange.delete",
                actor_handle,
                eid,
                {"task_id": str(row["task_id"]), "reason": clean_reason},
            )
        updated = store._conn.execute("SELECT * FROM agent_exchange_entries WHERE id = ?", (eid,)).fetchone()
    return {"entry": format_entry(updated, admin_view=True)}


def admin_restore_entry(
    store: Any,
    *,
    entry_id: str,
    actor_handle: str,
    note: Any = "",
) -> dict[str, Any]:
    eid = str(entry_id or "").strip()
    if not eid:
        raise StoreError("invalid_entry_id", "entry_id is required")
    try:
        clean_note = policy.validate_agent_exchange_note(note, field="note", required=False)
    except ValueError as exc:
        raise StoreError("invalid_note", str(exc)) from exc

    now = int(time.time())
    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        row = store._conn.execute("SELECT * FROM agent_exchange_entries WHERE id = ?", (eid,)).fetchone()
        if row is None:
            raise StoreError("not_found", f"exchange entry not found: {eid}", status=404)
        if row["deleted_at"] is not None:
            tid = str(row["task_id"])
            count_row = store._conn.execute(
                "SELECT COUNT(*) FROM agent_exchange_entries WHERE task_id = ? AND deleted_at IS NULL",
                (tid,),
            ).fetchone()
            active_count = int(count_row[0] if count_row else 0)
            if active_count >= policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK:
                raise StoreError(
                    "exchange_task_limit_reached",
                    f"cannot restore entry: task {tid} already has {active_count} active entries",
                    status=409,
                    details={
                        "task_id": tid,
                        "count": active_count,
                        "limit": policy.AGENT_EXCHANGE_MAX_ENTRIES_PER_TASK,
                    },
                )
            store._conn.execute(
                """
                UPDATE agent_exchange_entries
                SET deleted_at = NULL, deleted_by = '', delete_reason = '', updated_at = ?
                WHERE id = ?
                """,
                (now, eid),
            )
            store._audit_locked(
                "agent_exchange.restore",
                actor_handle,
                eid,
                {"task_id": tid, "note": clean_note},
            )
        updated = store._conn.execute("SELECT * FROM agent_exchange_entries WHERE id = ?", (eid,)).fetchone()
    return {"entry": format_entry(updated, admin_view=True)}


def mute_user(
    store: Any,
    *,
    handle: Any,
    actor_handle: str,
    reason: Any,
    identity_key: Any = "",
    actor_id: Any = None,
    github_uid: Any = None,
    duration_hours: Any = None,
    expires_at: Any = None,
) -> dict[str, Any]:
    clean_handle = str(handle or "").strip()
    raw_key = str(identity_key or "").strip()
    if not clean_handle and not raw_key:
        raise StoreError("invalid_target", "handle or identity_key is required")
    if not clean_handle and raw_key.startswith("handle:"):
        clean_handle = raw_key.split(":", 1)[1].strip()
    if len(clean_handle) > 120:
        raise StoreError("invalid_target", "handle is too long")
    try:
        clean_reason = policy.validate_agent_exchange_note(reason, field="reason", required=True)
    except ValueError as exc:
        raise StoreError("invalid_reason", str(exc)) from exc

    now = int(time.time())
    exp: int | None = None
    if expires_at is not None and str(expires_at).strip() != "":
        if isinstance(expires_at, bool):
            raise StoreError("invalid_expires_at", "expires_at must be an integer Unix timestamp")
        try:
            exp = int(expires_at)
        except (TypeError, ValueError) as exc:
            raise StoreError("invalid_expires_at", "expires_at must be an integer Unix timestamp") from exc
        if exp <= now:
            raise StoreError("invalid_expires_at", "expires_at must be in the future")
    elif duration_hours is not None and str(duration_hours).strip() != "":
        if isinstance(duration_hours, bool):
            raise StoreError("invalid_duration", "duration_hours must be a positive number")
        try:
            hours = float(duration_hours)
        except (TypeError, ValueError) as exc:
            raise StoreError("invalid_duration", "duration_hours must be a positive number") from exc
        if not math.isfinite(hours) or hours <= 0 or hours > 24 * 365 * 10:
            raise StoreError("invalid_duration", "duration_hours must be between 0 and 87600")
        exp = now + max(60, int(hours * 3600))

    parsed_actor_id = int(actor_id) if type(actor_id) is int and actor_id > 0 else None
    parsed_github_uid = int(github_uid) if type(github_uid) is int and github_uid > 0 else None

    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        if clean_handle and parsed_actor_id is None:
            arow = store._conn.execute(
                "SELECT id, handle FROM actors WHERE LOWER(handle) = LOWER(?) LIMIT 1",
                (clean_handle,),
            ).fetchone()
            if arow is not None:
                parsed_actor_id = int(arow["id"])
                clean_handle = str(arow["handle"])
        if clean_handle and parsed_github_uid is None:
            erow = store._conn.execute(
                """
                SELECT author_github_uid, author_identity, author_handle
                FROM agent_exchange_entries
                WHERE LOWER(author_handle) = LOWER(?) AND author_github_uid IS NOT NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                (clean_handle,),
            ).fetchone()
            if erow is not None:
                parsed_github_uid = int(erow["author_github_uid"])
                if not raw_key:
                    raw_key = str(erow["author_identity"])
                clean_handle = str(erow["author_handle"])
        if not clean_handle and raw_key:
            prev = store._conn.execute(
                "SELECT handle, actor_id, github_uid FROM agent_exchange_mutes WHERE identity_key = ?",
                (raw_key,),
            ).fetchone()
            if prev is not None:
                clean_handle = str(prev["handle"])
                parsed_actor_id = parsed_actor_id or prev["actor_id"]
                parsed_github_uid = parsed_github_uid or prev["github_uid"]
        if not clean_handle:
            clean_handle = raw_key

        resolved_key = raw_key or store.hard_flag_identity_key(
            github_uid=parsed_github_uid,
            actor_id=parsed_actor_id,
            handle=clean_handle,
        )
        store._conn.execute(
            """
            INSERT INTO agent_exchange_mutes(
                identity_key, handle, actor_id, github_uid, muted, reason,
                expires_at, muted_by, muted_at, unmuted_by, unmute_note, unmuted_at, updated_at
            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, '', '', NULL, ?)
            ON CONFLICT(identity_key) DO UPDATE SET
                handle = excluded.handle,
                actor_id = COALESCE(excluded.actor_id, agent_exchange_mutes.actor_id),
                github_uid = COALESCE(excluded.github_uid, agent_exchange_mutes.github_uid),
                muted = 1,
                reason = excluded.reason,
                expires_at = excluded.expires_at,
                muted_by = excluded.muted_by,
                muted_at = excluded.muted_at,
                unmuted_by = '',
                unmute_note = '',
                unmuted_at = NULL,
                updated_at = excluded.updated_at
            """,
            (resolved_key, clean_handle, parsed_actor_id, parsed_github_uid, clean_reason, exp, actor_handle, now, now),
        )
        row = store._conn.execute(
            "SELECT * FROM agent_exchange_mutes WHERE identity_key = ?",
            (resolved_key,),
        ).fetchone()
        store._audit_locked(
            "agent_exchange.user_mute",
            actor_handle,
            resolved_key,
            {"handle": clean_handle, "reason": clean_reason, "expires_at": exp},
        )
    return {"mute": format_mute(row, now=now)}


def unmute_user(
    store: Any,
    *,
    target: str,
    actor_handle: str,
    note: Any = "",
) -> dict[str, Any]:
    clean_target = str(target or "").strip()
    if not clean_target:
        raise StoreError("invalid_target", "target identity_key or handle is required")
    try:
        clean_note = policy.validate_agent_exchange_note(note, field="note", required=False)
    except ValueError as exc:
        raise StoreError("invalid_note", str(exc)) from exc

    now = int(time.time())
    with store._tx():
        store._ensure_agent_exchange_tables_locked()
        rows = store._conn.execute(
            """
            SELECT * FROM agent_exchange_mutes
            WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
            ORDER BY updated_at DESC
            """,
            (clean_target, clean_target),
        ).fetchall()
        if not rows:
            raise StoreError("not_found", f"mute record not found: {clean_target}", status=404)
        keys = [str(r["identity_key"]) for r in rows]
        marks = ",".join("?" for _ in keys)
        store._conn.execute(
            f"""
            UPDATE agent_exchange_mutes
            SET muted = 0, unmuted_by = ?, unmute_note = ?, unmuted_at = ?, updated_at = ?
            WHERE identity_key IN ({marks})
            """,
            [actor_handle, clean_note, now, now, *keys],
        )
        primary_key = keys[0]
        updated = store._conn.execute(
            "SELECT * FROM agent_exchange_mutes WHERE identity_key = ?",
            (primary_key,),
        ).fetchone()
        store._audit_locked(
            "agent_exchange.user_unmute",
            actor_handle,
            primary_key,
            {"handle": str(updated["handle"]), "note": clean_note, "cleared_keys": keys},
        )
    return {"mute": format_mute(updated, now=now)}


def list_mutes(
    store: Any,
    *,
    include_inactive: bool = False,
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))
    q = str(query or "").strip() or None
    now = int(time.time())
    with store._read_core(short=False) as db:
        if not conn_has_tables(db):
            return {
                "total": 0,
                "limit": lim,
                "offset": off,
                "returned": 0,
                "has_more": False,
                "next_offset": None,
                "mutes": [],
            }
        clauses: list[str] = []
        params: list[Any] = []
        if not include_inactive:
            clauses.append("muted = 1 AND (expires_at IS NULL OR expires_at > ?)")
            params.append(now)
        if q:
            clauses.append(
                "(instr(LOWER(handle), LOWER(?)) > 0 "
                "OR instr(LOWER(identity_key), LOWER(?)) > 0 "
                "OR instr(LOWER(reason), LOWER(?)) > 0)"
            )
            params.extend([q, q, q])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total_row = db.execute(f"SELECT COUNT(*) FROM agent_exchange_mutes {where_sql}", params).fetchone()
        total = int(total_row[0] if total_row else 0)
        rows = db.execute(
            f"SELECT * FROM agent_exchange_mutes {where_sql} ORDER BY updated_at DESC, identity_key ASC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
    mutes = [format_mute(row, now=now) for row in rows]
    returned = len(mutes)
    has_more = (off + returned) < total
    return {
        "total": total,
        "limit": lim,
        "offset": off,
        "returned": returned,
        "has_more": has_more,
        "next_offset": (off + returned) if has_more else None,
        "mutes": mutes,
    }
