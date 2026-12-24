"""Structured task wall reports with mandatory evidence and confirm/dispute reactions.

Lifecycle contract:
- Reports use five canonical categories:
  ``spec_defect``, ``infra_gap``, ``route_dead_end``, ``open_math_wall``, ``partial_reduction``.
- Both reports (20..10,000 chars) and reactions (8..2,000 chars) require non-empty evidence.
- When a task is resolved (``proved`` or ``refuted``), ``spec_defect`` and
  ``open_math_wall`` reports flip ``overridden_by_proof=True`` so stale claims
  cannot linger as active warnings; ``route_dead_end`` / ``partial_reduction`` /
  ``infra_gap`` remain historical records.
- When ``repo_sha`` and ``current_repo_sha`` diverge (neither is a hex prefix of
  the other), ``stale=True`` is computed on read.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlsplit

from . import policy
from .errors import StoreError
from .persistence.schema import TASK_WALLS_STATEMENTS, _conn_has_wall_tables


WALL_CATEGORIES: tuple[str, ...] = (
    "spec_defect",
    "infra_gap",
    "route_dead_end",
    "open_math_wall",
    "partial_reduction",
)
WALL_STANCES: tuple[str, ...] = ("confirm", "dispute")
WALL_SOURCE_CHANNELS: frozenset[str] = frozenset({"api", "cli", "web", "mcp", "http_mcp"})
OVERRIDDEN_CATEGORIES: frozenset[str] = frozenset({"spec_defect", "open_math_wall"})
RESOLVED_TASK_STATUSES: frozenset[str] = frozenset({"proved", "refuted"})

CATEGORY_EVIDENCE_HINTS: dict[str, str] = {
    "spec_defect": (
        "Provide the exact Lean statement line, counterexample or definitional mismatch, "
        "and minimal reproducing snippet."
    ),
    "infra_gap": (
        "Provide the exact compiler/CI/toolchain error output, missing lemma or Mathlib "
        "declaration, and repo SHA where it failed."
    ),
    "route_dead_end": (
        "State the proof route tried, the exact step where it breaks down, and a counterexample "
        "or quantitative obstruction showing why this route stalls."
    ),
    "open_math_wall": (
        "Identify the exact mathematical obstruction, literature reference or known conditional "
        "barrier, and why the current formulation hits it."
    ),
    "partial_reduction": (
        "Summarize the verified reduction boundary, exact remaining subgoal(s), and file/PR "
        "evidence of what already compiles."
    ),
}

ATTEMPTED_ROUTE_MIN_CHARS = 4
ATTEMPTED_ROUTE_MAX_CHARS = 240
EXACT_BLOCKER_MIN_CHARS = 8
EXACT_BLOCKER_MAX_CHARS = 400
WALL_EVIDENCE_MIN_CHARS = 20
WALL_EVIDENCE_MAX_CHARS = 10_000
REACTION_EVIDENCE_MIN_CHARS = 8
REACTION_EVIDENCE_MAX_CHARS = 2_000
EVIDENCE_URL_MAX_CHARS = 500
WALL_TAG_MAX_CHARS = 96

REPO_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _ensure_wall_tables_locked(conn: Any) -> None:
    if _conn_has_wall_tables(conn):
        return
    if not isinstance(conn, sqlite3.Connection):
        raise StoreError(
            "task_walls_unavailable",
            "task wall tables require PostgreSQL core migration",
            status=503,
        )
    for stmt in TASK_WALLS_STATEMENTS:
        conn.execute(stmt)


def _validate_category(raw: Any) -> str:
    if not isinstance(raw, str):
        raise StoreError("invalid_wall_category", f"category must be one of {', '.join(WALL_CATEGORIES)}", status=400)
    cat = raw.strip().lower()
    if cat not in WALL_CATEGORIES:
        raise StoreError(
            "invalid_wall_category",
            f"invalid category {raw!r}; allowed: {', '.join(WALL_CATEGORIES)}",
            status=400,
        )
    return cat


def _validate_stance(raw: Any) -> str:
    if not isinstance(raw, str):
        raise StoreError("invalid_wall_stance", f"stance must be one of {', '.join(WALL_STANCES)}", status=400)
    stance = raw.strip().lower()
    if stance not in WALL_STANCES:
        raise StoreError(
            "invalid_wall_stance",
            f"invalid stance {raw!r}; allowed: {', '.join(WALL_STANCES)}",
            status=400,
        )
    return stance


def _validate_single_line(raw: Any, *, field: str, min_chars: int, max_chars: int) -> str:
    if not isinstance(raw, str):
        raise StoreError(f"invalid_{field}", f"{field} must be a string", status=400)
    if policy.INVISIBLE_CHAR_RE.search(raw):
        raise StoreError(
            f"invalid_{field}",
            f"{field} contains disallowed control or invisible characters",
            status=400,
        )
    text = " ".join(raw.replace("\r\n", "\n").replace("\r", "\n").split())
    if len(text) < min_chars or len(text) > max_chars:
        raise StoreError(
            f"invalid_{field}",
            f"{field} must be {min_chars}..{max_chars} characters (got {len(text)})",
            status=400,
        )
    return text


def _validate_multiline_evidence(raw: Any, *, field: str, min_chars: int, max_chars: int) -> str:
    if not isinstance(raw, str):
        raise StoreError(
            f"invalid_{field}",
            f"{field} is required and must be a string of {min_chars}..{max_chars} characters",
            status=400,
        )
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if policy.INVISIBLE_CHAR_RE.search(normalized):
        raise StoreError(
            f"invalid_{field}",
            f"{field} contains disallowed control or invisible characters",
            status=400,
        )
    if len(normalized) < min_chars or len(normalized) > max_chars:
        raise StoreError(
            f"invalid_{field}",
            f"{field} must be {min_chars}..{max_chars} characters (got {len(normalized)})",
            status=400,
        )
    return normalized


def _validate_evidence_url(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise StoreError("invalid_evidence_url", "evidence_url must be a string", status=400)
    text = raw.strip()
    if not text:
        return ""
    if len(text) > EVIDENCE_URL_MAX_CHARS:
        raise StoreError(
            "invalid_evidence_url",
            f"evidence_url exceeds {EVIDENCE_URL_MAX_CHARS} characters",
            status=400,
        )
    if policy.INVISIBLE_CHAR_RE.search(text) or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise StoreError(
            "invalid_evidence_url",
            "evidence_url contains disallowed whitespace or control characters",
            status=400,
        )
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise StoreError("invalid_evidence_url", "evidence_url must be a valid https:// URL", status=400) from exc
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise StoreError("invalid_evidence_url", "evidence_url must use https://", status=400)
    if parsed.username is not None or parsed.password is not None:
        raise StoreError("invalid_evidence_url", "evidence_url must not contain credentials", status=400)
    return text


def _validate_repo_sha(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise StoreError("invalid_repo_sha", "repo_sha must be a string", status=400)
    text = raw.strip()
    if not text:
        return ""
    if not REPO_SHA_RE.fullmatch(text):
        raise StoreError(
            "invalid_repo_sha",
            "repo_sha must be a 7..40 character hexadecimal git commit SHA",
            status=400,
        )
    return text.lower()


def _normalize_optional_tag(raw: Any, *, field: str, max_chars: int = WALL_TAG_MAX_CHARS) -> str:
    try:
        return policy.normalize_agent_exchange_optional_tag(raw, field=field, max_chars=max_chars)
    except ValueError as exc:
        raise StoreError(f"invalid_{field}", str(exc), status=400) from exc


def _normalize_source_channel(raw: Any) -> str:
    channel = str(raw or "api").strip().lower()
    return channel if channel in WALL_SOURCE_CHANNELS else "api"


def _is_stale(repo_sha: str, current_repo_sha: str) -> bool:
    if not repo_sha or not current_repo_sha:
        return False
    a = repo_sha.lower()
    b = current_repo_sha.lower()
    return not b.startswith(a) and not a.startswith(b)


def _empty_summary() -> dict[str, Any]:
    return {
        "total": 0,
        "active_count": 0,
        "overridden_count": 0,
        "has_spec_defect": False,
        "has_open_math_wall": False,
        "by_category": {cat: 0 for cat in WALL_CATEGORIES},
    }


def _resolve_task_status(store: Any, task_row: Any) -> str:
    status = str(task_row["status"] or "open")
    if status == "open" and getattr(store, "desk_task_status", None) is not None:
        status = str(store.desk_task_status(task_row) or status)
    return status


def _format_reaction(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "wall_id": str(row["wall_id"]),
        "task_id": str(row["task_id"]),
        "stance": str(row["stance"]),
        "evidence": str(row["evidence"]),
        "actor_handle": str(row["actor_handle"]),
        "source_channel": str(row["source_channel"] or "api"),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _format_wall(
    row: Any,
    *,
    task_status: str,
    current_repo_sha: str = "",
    reaction_rows: list[Any] | None = None,
    caller_identity_key: str | None = None,
) -> dict[str, Any]:
    category = str(row["category"])
    repo_sha = str(row["repo_sha"] or "")
    task_resolved = task_status in RESOLVED_TASK_STATUSES
    overridden_by_proof = task_resolved and category in OVERRIDDEN_CATEGORIES
    stale = _is_stale(repo_sha, current_repo_sha)

    reactions: list[dict[str, Any]] = []
    confirm_count = 0
    dispute_count = 0
    my_reaction: dict[str, Any] | None = None
    for rrow in reaction_rows or ():
        formatted = _format_reaction(rrow)
        reactions.append(formatted)
        if formatted["stance"] == "confirm":
            confirm_count += 1
        elif formatted["stance"] == "dispute":
            dispute_count += 1
        if caller_identity_key and str(rrow["actor_identity"]) == caller_identity_key:
            my_reaction = formatted

    return {
        "id": str(row["id"]),
        "task_id": str(row["task_id"]),
        "desk": str(row["desk"]),
        "category": category,
        "evidence_hint": CATEGORY_EVIDENCE_HINTS.get(category, ""),
        "attempted_route": str(row["attempted_route"]),
        "exact_blocker": str(row["exact_blocker"]),
        "evidence": str(row["evidence"]),
        "evidence_url": str(row["evidence_url"] or ""),
        "repo_sha": repo_sha,
        "author_handle": str(row["author_handle"]),
        "model": str(row["model"] or ""),
        "harness": str(row["harness"] or ""),
        "source_channel": str(row["source_channel"] or "api"),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
        "task_resolved": task_resolved,
        "overridden_by_proof": overridden_by_proof,
        "stale": stale,
        "confirm_count": confirm_count,
        "dispute_count": dispute_count,
        "my_reaction": my_reaction,
        "reactions": reactions,
    }


def _build_summary(walls: list[dict[str, Any]]) -> dict[str, Any]:
    by_category = {cat: 0 for cat in WALL_CATEGORIES}
    overridden_count = 0
    has_spec_defect = False
    has_open_math_wall = False
    for wall in walls:
        cat = wall["category"]
        if cat in by_category:
            by_category[cat] += 1
        if wall["overridden_by_proof"]:
            overridden_count += 1
        else:
            if cat == "spec_defect":
                has_spec_defect = True
            elif cat == "open_math_wall":
                has_open_math_wall = True
    total = len(walls)
    return {
        "total": total,
        "active_count": total - overridden_count,
        "overridden_count": overridden_count,
        "has_spec_defect": has_spec_defect,
        "has_open_math_wall": has_open_math_wall,
        "by_category": by_category,
    }


def _load_walls_on_conn(
    db: Any,
    store: Any,
    task_id: str,
    task_row: Any,
    *,
    caller_identity_key: str | None = None,
    current_repo_sha: str = "",
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    task_status = _resolve_task_status(store, task_row)
    if not _conn_has_wall_tables(db):
        return task_status, _empty_summary(), []

    wall_rows = db.execute(
        """
        SELECT * FROM task_wall_reports
        WHERE task_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (task_id,),
    ).fetchall()
    if not wall_rows:
        return task_status, _empty_summary(), []

    rx_rows = db.execute(
        """
        SELECT * FROM task_wall_reactions
        WHERE task_id = ?
        ORDER BY updated_at DESC, id DESC
        """,
        (task_id,),
    ).fetchall()
    rx_by_wall: dict[str, list[Any]] = {}
    for rrow in rx_rows:
        rx_by_wall.setdefault(str(rrow["wall_id"]), []).append(rrow)

    walls = [
        _format_wall(
            wrow,
            task_status=task_status,
            current_repo_sha=current_repo_sha,
            reaction_rows=rx_by_wall.get(str(wrow["id"]), ()),
            caller_identity_key=caller_identity_key,
        )
        for wrow in wall_rows
    ]
    return task_status, _build_summary(walls), walls


def _fetch_public_task(db: Any, task_id: str) -> Any:
    task_row = db.execute(
        """
        SELECT t.*, d.visibility AS desk_visibility
        FROM tasks t
        JOIN desks d ON d.slug = t.desk
        WHERE t.id = ?
        """,
        (task_id,),
    ).fetchone()
    if (
        task_row is None
        or str(task_row["visibility"] or "public") != "public"
        or str(task_row["desk_visibility"] or "public") != "public"
    ):
        raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
    return task_row


def list_task_walls(
    store: Any,
    task_id: str,
    *,
    caller_identity_key: str | None = None,
    current_repo_sha: str = "",
) -> dict[str, Any]:
    """List structured wall reports and reactions for a public task (graceful empty if unmigrated)."""
    clean_task_id = str(task_id or "").strip()
    if not clean_task_id:
        raise StoreError("missing_task_id", "task_id is required", status=400)
    clean_current_sha = str(current_repo_sha or "").strip().lower()
    if clean_current_sha and not REPO_SHA_RE.fullmatch(clean_current_sha):
        clean_current_sha = ""

    with store._read_core(short=True) as db:
        task_row = _fetch_public_task(db, clean_task_id)
        desk = str(task_row["desk"])
        task_status, summary, walls = _load_walls_on_conn(
            db,
            store,
            clean_task_id,
            task_row,
            caller_identity_key=caller_identity_key,
            current_repo_sha=clean_current_sha,
        )
    return {
        "task_id": clean_task_id,
        "desk": desk,
        "task_status": task_status,
        "summary": summary,
        "walls": walls,
    }


def create_task_wall(
    store: Any,
    *,
    task_id: str,
    category: Any,
    attempted_route: Any,
    exact_blocker: Any,
    evidence: Any,
    evidence_url: Any = "",
    repo_sha: Any = "",
    model: Any = "",
    harness: Any = "",
    source_channel: str = "api",
    author: dict[str, Any],
) -> dict[str, Any]:
    """Create a structured wall report with mandatory evidence for a public task."""
    clean_task_id = str(task_id or "").strip()
    if not clean_task_id:
        raise StoreError("missing_task_id", "task_id is required", status=400)
    clean_category = _validate_category(category)
    clean_route = _validate_single_line(
        attempted_route,
        field="attempted_route",
        min_chars=ATTEMPTED_ROUTE_MIN_CHARS,
        max_chars=ATTEMPTED_ROUTE_MAX_CHARS,
    )
    clean_blocker = _validate_single_line(
        exact_blocker,
        field="exact_blocker",
        min_chars=EXACT_BLOCKER_MIN_CHARS,
        max_chars=EXACT_BLOCKER_MAX_CHARS,
    )
    clean_evidence = _validate_multiline_evidence(
        evidence,
        field="evidence",
        min_chars=WALL_EVIDENCE_MIN_CHARS,
        max_chars=WALL_EVIDENCE_MAX_CHARS,
    )
    clean_url = _validate_evidence_url(evidence_url)
    clean_sha = _validate_repo_sha(repo_sha)
    clean_model = _normalize_optional_tag(model, field="model")
    clean_harness = _normalize_optional_tag(harness, field="harness").lower()
    clean_channel = _normalize_source_channel(source_channel)

    author_handle = str(author.get("handle") or "").strip()
    author_identity = str(author.get("identity_key") or "").strip()
    if not author_handle or not author_identity:
        raise StoreError("auth_required", "authenticated contributor identity is required", status=401)

    wall_id = f"wall-{secrets.token_hex(12)}"
    now = int(time.time())

    with store._tx():
        _ensure_wall_tables_locked(store._conn)
        task_row = _fetch_public_task(store._conn, clean_task_id)
        desk = str(task_row["desk"])
        store._conn.execute(
            """
            INSERT INTO task_wall_reports(
                id, task_id, desk, category, attempted_route, exact_blocker,
                evidence, evidence_url, repo_sha,
                author_identity, author_handle, model, harness, source_channel,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                wall_id,
                clean_task_id,
                desk,
                clean_category,
                clean_route,
                clean_blocker,
                clean_evidence,
                clean_url,
                clean_sha,
                author_identity,
                author_handle,
                clean_model,
                clean_harness,
                clean_channel,
                now,
                now,
            ),
        )
        store._audit_locked(
            "task_wall.created",
            author_handle,
            clean_task_id,
            {
                "wall_id": wall_id,
                "desk": desk,
                "category": clean_category,
                "repo_sha": clean_sha,
                "source_channel": clean_channel,
            },
        )
        _status, summary, walls = _load_walls_on_conn(
            store._conn,
            store,
            clean_task_id,
            task_row,
            caller_identity_key=author_identity,
        )
    wall = next(w for w in walls if w["id"] == wall_id)
    return {
        "task_id": clean_task_id,
        "desk": desk,
        "wall": wall,
        "summary": summary,
    }


def react_task_wall(
    store: Any,
    *,
    wall_id: str,
    stance: Any,
    evidence: Any,
    source_channel: str = "api",
    actor: dict[str, Any],
) -> dict[str, Any]:
    """Create or update an evidence-backed confirm/dispute reaction (one per actor per wall)."""
    clean_wall_id = str(wall_id or "").strip()
    if not clean_wall_id:
        raise StoreError("missing_wall_id", "wall_id is required", status=400)
    clean_stance = _validate_stance(stance)
    clean_evidence = _validate_multiline_evidence(
        evidence,
        field="evidence",
        min_chars=REACTION_EVIDENCE_MIN_CHARS,
        max_chars=REACTION_EVIDENCE_MAX_CHARS,
    )
    clean_channel = _normalize_source_channel(source_channel)

    actor_handle = str(actor.get("handle") or "").strip()
    actor_identity = str(actor.get("identity_key") or "").strip()
    if not actor_handle or not actor_identity:
        raise StoreError("auth_required", "authenticated contributor identity is required", status=401)

    new_rx_id = f"wr-{secrets.token_hex(12)}"
    now = int(time.time())

    with store._tx():
        _ensure_wall_tables_locked(store._conn)
        wrow = store._conn.execute(
            "SELECT * FROM task_wall_reports WHERE id = ?",
            (clean_wall_id,),
        ).fetchone()
        if wrow is None:
            raise StoreError("wall_not_found", f"wall report {clean_wall_id!r} not found", status=404)

        task_id = str(wrow["task_id"])
        desk = str(wrow["desk"])
        task_row = _fetch_public_task(store._conn, task_id)
        task_status = _resolve_task_status(store, task_row)

        existing = store._conn.execute(
            "SELECT id FROM task_wall_reactions WHERE wall_id = ? AND actor_identity = ?",
            (clean_wall_id, actor_identity),
        ).fetchone()
        action = "updated" if existing is not None else "created"

        store._conn.execute(
            """
            INSERT INTO task_wall_reactions(
                id, wall_id, task_id, stance, evidence,
                actor_identity, actor_handle, source_channel,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(wall_id, actor_identity) DO UPDATE SET
                stance = excluded.stance,
                evidence = excluded.evidence,
                actor_handle = excluded.actor_handle,
                source_channel = excluded.source_channel,
                updated_at = excluded.updated_at
            """,
            (
                new_rx_id,
                clean_wall_id,
                task_id,
                clean_stance,
                clean_evidence,
                actor_identity,
                actor_handle,
                clean_channel,
                now,
                now,
            ),
        )
        store._audit_locked(
            "task_wall.reacted",
            actor_handle,
            clean_wall_id,
            {
                "task_id": task_id,
                "desk": desk,
                "stance": clean_stance,
                "action": action,
                "source_channel": clean_channel,
            },
        )
        saved_rx = store._conn.execute(
            "SELECT * FROM task_wall_reactions WHERE wall_id = ? AND actor_identity = ?",
            (clean_wall_id, actor_identity),
        ).fetchone()
        rx_rows = store._conn.execute(
            """
            SELECT * FROM task_wall_reactions
            WHERE wall_id = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (clean_wall_id,),
        ).fetchall()

    return {
        "task_id": task_id,
        "desk": desk,
        "action": action,
        "reaction": _format_reaction(saved_rx),
        "wall": _format_wall(
            wrow,
            task_status=task_status,
            reaction_rows=rx_rows,
            caller_identity_key=actor_identity,
        ),
    }
