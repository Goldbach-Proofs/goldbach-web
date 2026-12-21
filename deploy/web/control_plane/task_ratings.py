"""Task 5-star ratings, private 100-char feedback, label thresholds, and board aggregation.

Privacy contract:
- Private `feedback` (<= 100 Unicode chars) is NEVER included in public board,
  task-page, task-detail, or snapshot outputs.
- Private `feedback` is only visible to administrators (`admin_view=True`) and to
  the author reading their own rating (`my_rating` / `my_ratings`).
- Deduplication key: `(task_id, rater_type, identity_key, model_key)`:
  - Human ratings use `rater_type='human'` and `model_key=''` (one updatable rating per account per task).
  - AI ratings use `rater_type='ai'` and `model_key=<normalized model or 'unknown'>`
    (one updatable rating per account + model per task).
"""

from __future__ import annotations

import copy
import json
import math
import secrets
import time
from typing import Any

from .. import battle_ratings
from . import _task_reads, policy
from .errors import StoreError


TASK_RATINGS_TABLE_NAMES = ("task_ratings",)

LABEL_DEFINITIONS: dict[str, dict[str, str]] = {
    "none": {"zh": "暂无评价", "en": "No ratings yet"},
    "well_reviewed": {"zh": "评价颇多", "en": "Well Reviewed"},
    "overwhelmingly_positive": {"zh": "好评如潮", "en": "Overwhelmingly Positive"},
    "mixed": {"zh": "褒贬不一", "en": "Mixed"},
    "overwhelmingly_negative": {"zh": "差评如潮", "en": "Overwhelmingly Negative"},
}

LABEL_ORDER: tuple[str, ...] = (
    "overwhelmingly_positive",
    "well_reviewed",
    "mixed",
    "overwhelmingly_negative",
    "none",
)

DEFAULT_LABEL_CONFIG: dict[str, Any] = {
    "positive_min_avg": 4.2,
    "negative_max_avg": 2.0,
    "mixed_below_avg": 3.5,
    "mixed_on_polarized": True,
    "positive_star_floor": 4,
    "negative_star_ceil": 2,
}


def default_label_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_LABEL_CONFIG)


def conn_has_table(conn: Any) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_ratings'"
    ).fetchone()
    return row is not None


def _has_settings_table(db: Any) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_plane_settings'"
    ).fetchone()
    return row is not None


def _ensure_settings_table_locked(conn: Any) -> None:
    import sqlite3
    if _has_settings_table(conn):
        return
    if not isinstance(conn, sqlite3.Connection):
        raise StoreError(
            "task_ratings_unavailable",
            "control_plane_settings table requires PostgreSQL core migration",
            status=503,
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS control_plane_settings (
            key         TEXT PRIMARY KEY,
            value_json  TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT '',
            updated_by  TEXT NOT NULL DEFAULT '',
            updated_at  INTEGER NOT NULL
        )
        """
    )


def _as_star_float(value: Any, *, field: str, lo: float = 1.0, hi: float = 5.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number between {lo} and {hi}")
    fval = float(value)
    if not math.isfinite(fval) or fval < lo or fval > hi:
        raise ValueError(f"{field} must be between {lo} and {hi}")
    return round(fval, 2)


def _as_star_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer between 1 and 5")
    if value < 1 or value > 5:
        raise ValueError(f"{field} must be between 1 and 5")
    return value


def validate_label_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize admin-configurable 5-tier rating label thresholds."""
    if not isinstance(raw, dict):
        raise ValueError("label config payload must be a JSON object")

    pos_min = _as_star_float(
        raw.get("positive_min_avg", DEFAULT_LABEL_CONFIG["positive_min_avg"]),
        field="positive_min_avg",
    )
    neg_max = _as_star_float(
        raw.get("negative_max_avg", DEFAULT_LABEL_CONFIG["negative_max_avg"]),
        field="negative_max_avg",
    )
    mixed_below = _as_star_float(
        raw.get("mixed_below_avg", DEFAULT_LABEL_CONFIG["mixed_below_avg"]),
        field="mixed_below_avg",
    )
    mixed_polarized = raw.get("mixed_on_polarized", DEFAULT_LABEL_CONFIG["mixed_on_polarized"])
    if not isinstance(mixed_polarized, bool):
        raise ValueError("mixed_on_polarized must be a boolean")
    pos_floor = _as_star_int(
        raw.get("positive_star_floor", DEFAULT_LABEL_CONFIG["positive_star_floor"]),
        field="positive_star_floor",
    )
    neg_ceil = _as_star_int(
        raw.get("negative_star_ceil", DEFAULT_LABEL_CONFIG["negative_star_ceil"]),
        field="negative_star_ceil",
    )

    if neg_max >= pos_min:
        raise ValueError("negative_max_avg must be strictly less than positive_min_avg")
    if mixed_below < neg_max or mixed_below > pos_min:
        raise ValueError("mixed_below_avg must lie between negative_max_avg and positive_min_avg")
    if neg_ceil >= pos_floor:
        raise ValueError("negative_star_ceil must be strictly less than positive_star_floor")

    return {
        "positive_min_avg": pos_min,
        "negative_max_avg": neg_max,
        "mixed_below_avg": mixed_below,
        "mixed_on_polarized": mixed_polarized,
        "positive_star_floor": pos_floor,
        "negative_star_ceil": neg_ceil,
    }


def _parse_stored_label_config(raw_json: Any) -> dict[str, Any]:
    if not raw_json:
        return default_label_config()
    try:
        return validate_label_config(json.loads(str(raw_json)))
    except (TypeError, ValueError):
        return default_label_config()


def get_label_config_on_conn(db: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    default_meta = {
        "is_default": True,
        "note": "",
        "updated_by": "",
        "updated_at": None,
    }
    if not _has_settings_table(db):
        return default_label_config(), default_meta
    row = db.execute(
        "SELECT value_json, note, updated_by, updated_at FROM control_plane_settings WHERE key = ?",
        (policy.TASK_RATING_CONFIG_SETTING_KEY,),
    ).fetchone()
    if row is None:
        return default_label_config(), default_meta
    cfg = _parse_stored_label_config(row["value_json"])
    return cfg, {
        "is_default": False,
        "note": str(row["note"] or ""),
        "updated_by": str(row["updated_by"] or ""),
        "updated_at": int(row["updated_at"]) if row["updated_at"] is not None else None,
    }


def get_label_settings(store: Any, *, include_admin_meta: bool = True) -> dict[str, Any]:
    with store._read_core(short=True) as db:
        cfg, meta = get_label_config_on_conn(db)
    out = dict(cfg)
    if include_admin_meta:
        out.update(meta)
    return out


def save_label_settings(
    store: Any,
    *,
    payload: dict[str, Any],
    actor_handle: str,
    note: Any = "",
) -> dict[str, Any]:
    try:
        cfg = validate_label_config(payload)
    except ValueError as exc:
        raise StoreError("invalid_task_rating_config", str(exc)) from exc

    clean_note = str(note or "").strip()
    if len(clean_note) > policy.TASK_RATING_NOTE_MAX_CHARS:
        raise StoreError(
            "invalid_note", f"note exceeds {policy.TASK_RATING_NOTE_MAX_CHARS} characters"
        )

    now = int(time.time())
    value_json = json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))
    with store._tx():
        _ensure_settings_table_locked(store._conn)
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
            (policy.TASK_RATING_CONFIG_SETTING_KEY, value_json, clean_note, actor_handle, now),
        )
        store._audit_locked(
            "task_rating_labels.update",
            actor_handle,
            policy.TASK_RATING_CONFIG_SETTING_KEY,
            {"config": cfg, "note": clean_note},
        )
    return get_label_settings(store, include_admin_meta=True)


def classify_rating_label(
    rating_count: int,
    avg_stars: float | None,
    *,
    positive_count: int = 0,
    negative_count: int = 0,
    config: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Classify a task into one of the five canonical rating labels."""
    cfg = config or DEFAULT_LABEL_CONFIG
    if rating_count <= 0 or avg_stars is None:
        key = "none"
    elif avg_stars >= float(cfg["positive_min_avg"]):
        key = "overwhelmingly_positive"
    elif avg_stars <= float(cfg["negative_max_avg"]):
        key = "overwhelmingly_negative"
    elif avg_stars < float(cfg["mixed_below_avg"]) or (
        bool(cfg.get("mixed_on_polarized", True)) and positive_count > 0 and negative_count > 0
    ):
        key = "mixed"
    else:
        key = "well_reviewed"
    text = LABEL_DEFINITIONS[key]
    return {
        "label_key": key,
        "label_zh": text["zh"],
        "label_en": text["en"],
    }


def empty_rating_summary(config: dict[str, Any] | None = None) -> dict[str, Any]:
    label = classify_rating_label(0, None, config=config)
    return {
        "rating_count": 0,
        "avg_stars": None,
        "human_count": 0,
        "human_avg_stars": None,
        "ai_count": 0,
        "ai_avg_stars": None,
        "distribution": {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0},
        "label_key": label["label_key"],
        "label_zh": label["label_zh"],
        "label_en": label["label_en"],
        "last_rated_at": None,
    }


def _build_summary_from_bucket(
    bucket: dict[str, Any],
    *,
    config: dict[str, Any],
) -> dict[str, Any]:
    count = int(bucket["count"])
    if count <= 0:
        return empty_rating_summary(config=config)
    avg = round(float(bucket["star_sum"]) / count, 2)
    h_count = int(bucket["human_count"])
    h_avg = round(float(bucket["human_sum"]) / h_count, 2) if h_count > 0 else None
    a_count = int(bucket["ai_count"])
    a_avg = round(float(bucket["ai_sum"]) / a_count, 2) if a_count > 0 else None
    dist = bucket["dist"]
    pos_floor = int(config.get("positive_star_floor", 4))
    neg_ceil = int(config.get("negative_star_ceil", 2))
    pos_count = sum(dist[s] for s in range(pos_floor, 6))
    neg_count = sum(dist[s] for s in range(1, neg_ceil + 1))
    label = classify_rating_label(
        count,
        avg,
        positive_count=pos_count,
        negative_count=neg_count,
        config=config,
    )
    return {
        "rating_count": count,
        "avg_stars": avg,
        "human_count": h_count,
        "human_avg_stars": h_avg,
        "ai_count": a_count,
        "ai_avg_stars": a_avg,
        "distribution": {str(s): int(dist[s]) for s in range(1, 6)},
        "label_key": label["label_key"],
        "label_zh": label["label_zh"],
        "label_en": label["label_en"],
        "last_rated_at": int(bucket["last_rated_at"]) if bucket["last_rated_at"] else None,
    }


def _empty_bucket() -> dict[str, Any]:
    return {
        "count": 0,
        "star_sum": 0,
        "human_count": 0,
        "human_sum": 0,
        "ai_count": 0,
        "ai_sum": 0,
        "dist": {1: 0, 2: 0, 3: 0, 4: 0, 5: 0},
        "last_rated_at": 0,
    }


def _aggregate_rows_to_summaries(
    rows: list[Any],
    *,
    config: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        tid = str(row["task_id"])
        stars = int(row["stars"])
        if stars < 1 or stars > 5:
            continue
        rater_type = str(row["rater_type"] or "human")
        cnt = int(row["cnt"])
        max_upd = int(row["max_updated_at"] or 0)
        b = buckets.setdefault(tid, _empty_bucket())
        b["count"] += cnt
        b["star_sum"] += stars * cnt
        b["dist"][stars] += cnt
        if rater_type == "ai":
            b["ai_count"] += cnt
            b["ai_sum"] += stars * cnt
        else:
            b["human_count"] += cnt
            b["human_sum"] += stars * cnt
        if max_upd > b["last_rated_at"]:
            b["last_rated_at"] = max_upd
    return {
        tid: _build_summary_from_bucket(bucket, config=config)
        for tid, bucket in buckets.items()
    }


def summaries_on_conn(
    db: Any,
    *,
    desk: str | None = None,
    task_ids: list[str] | set[str] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    if not conn_has_table(db):
        return {}
    cfg = config if config is not None else get_label_config_on_conn(db)[0]
    where = ["deleted_at IS NULL"]
    params: list[Any] = []
    if desk:
        where.append("desk = ?")
        params.append(str(desk))
    if task_ids is not None:
        id_list = sorted({str(t) for t in task_ids if t})
        if not id_list:
            return {}
        marks = ",".join("?" for _ in id_list)
        where.append(f"task_id IN ({marks})")
        params.extend(id_list)
    rows = db.execute(
        f"""
        SELECT task_id, rater_type, stars, COUNT(*) AS cnt, MAX(updated_at) AS max_updated_at
        FROM task_ratings
        WHERE {' AND '.join(where)}
        GROUP BY task_id, rater_type, stars
        """,
        params,
    ).fetchall()
    return _aggregate_rows_to_summaries(rows, config=cfg)


def summaries_for_desk(store: Any, desk: str) -> dict[str, dict[str, Any]]:
    with store._read_core(short=True) as db:
        return summaries_on_conn(db, desk=desk)


def summaries_for_tasks(store: Any, task_ids: list[str] | set[str]) -> dict[str, dict[str, Any]]:
    with store._read_core(short=True) as db:
        return summaries_on_conn(db, task_ids=task_ids)


def summary_for_task(store: Any, task_id: str) -> dict[str, Any]:
    with store._read_core(short=True) as db:
        cfg, _ = get_label_config_on_conn(db)
        out = summaries_on_conn(db, task_ids=[task_id], config=cfg)
        return out.get(task_id) or empty_rating_summary(config=cfg)


def _format_self_rating(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "task_id": str(row["task_id"]),
        "desk": str(row["desk"]),
        "rater_type": str(row["rater_type"]),
        "stars": int(row["stars"]),
        "feedback": str(row["feedback"] or ""),
        "model": str(row["model"] or ""),
        "harness": str(row["harness"] or ""),
        "source_channel": str(row["source_channel"] or "web"),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _parse_task_metadata(metadata_json: Any) -> dict[str, Any]:
    if not metadata_json:
        return {}
    try:
        meta = json.loads(str(metadata_json))
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _extract_task_plain(meta: dict[str, Any]) -> tuple[str, str]:
    raw = meta.get("plain_statement")
    if isinstance(raw, dict):
        zh = str(raw.get("zh") or raw.get("en") or "").strip()
        en = str(raw.get("en") or raw.get("zh") or "").strip()
        return zh, en
    if isinstance(raw, str):
        text = raw.strip()
        return text, text
    zh = str(meta.get("plain_zh") or "").strip()
    en = str(meta.get("plain_en") or zh).strip()
    return zh, en


def _extract_task_source(meta: dict[str, Any]) -> str:
    return str(meta.get("source") or "").strip()


def _extract_task_role(meta: dict[str, Any]) -> str:
    return str(meta.get("role") or "lemma").strip() or "lemma"


def _extract_task_challenge_only(meta: dict[str, Any]) -> bool:
    return bool(meta.get("challenge_only"))


def upsert_rating(
    store: Any,
    *,
    task_id: str,
    stars: Any,
    feedback: Any = "",
    rater_type: str,
    identity_key: str,
    actor_id: int | None = None,
    zhihu_uid: str = "",
    github_uid: int | None = None,
    author_handle: str = "",
    display_name: str = "",
    auth_method: str = "",
    source_channel: str = "web",
    model: Any = "",
    harness: Any = "",
    client_name: Any = "",
    client_version: Any = "",
    allow_hidden_task: bool = False,
) -> dict[str, Any]:
    """Create or update a task rating (1..5 stars + optional <=100-char private feedback)."""
    clean_task_id = str(task_id or "").strip()
    if not clean_task_id or not policy.TASK_ID_RE.fullmatch(clean_task_id):
        raise StoreError("invalid_task_id", f"invalid task_id: {clean_task_id!r}", status=400)

    try:
        clean_stars = policy.validate_task_rating_stars(stars)
    except ValueError as exc:
        raise StoreError("invalid_stars", str(exc), status=400) from exc

    try:
        clean_feedback = policy.validate_task_rating_feedback(feedback)
    except ValueError as exc:
        raise StoreError("invalid_feedback", str(exc), status=400) from exc

    clean_rater_type = str(rater_type or "").strip().lower()
    if clean_rater_type not in policy.TASK_RATING_RATER_TYPES:
        raise StoreError("invalid_rater_type", f"invalid rater_type: {rater_type!r}", status=400)

    clean_channel = str(source_channel or "").strip().lower()
    if clean_channel not in policy.TASK_RATING_SOURCE_CHANNELS:
        raise StoreError("invalid_source_channel", f"invalid source_channel: {source_channel!r}", status=400)

    clean_identity = str(identity_key or "").strip()
    if not clean_identity:
        raise StoreError("unauthorized", "missing rater identity", status=401)

    try:
        clean_model = (
            policy.normalize_task_rating_model(model)
            if clean_rater_type == "ai"
            else ""
        )
        clean_harness = (
            policy.normalize_agent_exchange_optional_tag(
                harness, field="harness", max_chars=policy.TASK_RATING_HARNESS_MAX_CHARS
            ).lower()
            if clean_rater_type == "ai"
            else ""
        )
        clean_client_name = policy.normalize_agent_exchange_optional_tag(
            client_name, field="client_name", max_chars=policy.TASK_RATING_CLIENT_MAX_CHARS
        )
        clean_client_version = policy.normalize_agent_exchange_optional_tag(
            client_version, field="client_version", max_chars=policy.TASK_RATING_CLIENT_MAX_CHARS
        )
    except ValueError as exc:
        raise StoreError("invalid_rating_metadata", str(exc), status=400) from exc

    model_key = (clean_model.lower() if clean_model else "unknown") if clean_rater_type == "ai" else ""
    clean_zhihu = str(zhihu_uid or "").strip()[:64]
    clean_handle = str(author_handle or "").strip()[:120]
    clean_display = str(display_name or clean_handle or clean_identity).strip()[:120]
    clean_auth_method = str(auth_method or "").strip()[:64]

    now = int(time.time())
    new_id = f"rt-{secrets.token_hex(12)}"

    with store._tx():
        store._ensure_task_ratings_table_locked()

        task_row = store._conn.execute(
            """
            SELECT t.id, t.desk, t.visibility AS task_visibility, d.visibility AS desk_visibility
            FROM tasks t
            JOIN desks d ON d.slug = t.desk
            WHERE t.id = ?
            """,
            (clean_task_id,),
        ).fetchone()
        if task_row is None:
            raise StoreError("task_not_found", f"task {clean_task_id!r} not found", status=404)
        if not allow_hidden_task and (
            str(task_row["task_visibility"] or "public") != "public"
            or str(task_row["desk_visibility"] or "public") != "public"
        ):
            raise StoreError("task_not_found", f"task {clean_task_id!r} not found", status=404)

        desk = str(task_row["desk"])
        existing = store._conn.execute(
            """
            SELECT id, deleted_at
            FROM task_ratings
            WHERE task_id = ? AND rater_type = ? AND identity_key = ? AND model_key = ?
            """,
            (clean_task_id, clean_rater_type, clean_identity, model_key),
        ).fetchone()
        action = "updated" if (existing is not None and existing["deleted_at"] is None) else "created"

        store._conn.execute(
            """
            INSERT INTO task_ratings(
                id, task_id, desk, rater_type, identity_key, model_key,
                stars, feedback, actor_id, zhihu_uid, github_uid,
                author_handle, display_name, auth_method, source_channel,
                model, harness, client_name, client_version,
                created_at, updated_at, deleted_at, deleted_by, delete_reason
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '', '')
            ON CONFLICT(task_id, rater_type, identity_key, model_key) DO UPDATE SET
                desk = excluded.desk,
                stars = excluded.stars,
                feedback = excluded.feedback,
                actor_id = excluded.actor_id,
                zhihu_uid = excluded.zhihu_uid,
                github_uid = excluded.github_uid,
                author_handle = excluded.author_handle,
                display_name = excluded.display_name,
                auth_method = excluded.auth_method,
                source_channel = excluded.source_channel,
                model = excluded.model,
                harness = excluded.harness,
                client_name = excluded.client_name,
                client_version = excluded.client_version,
                updated_at = excluded.updated_at,
                deleted_at = NULL,
                deleted_by = '',
                delete_reason = ''
            """,
            (
                new_id,
                clean_task_id,
                desk,
                clean_rater_type,
                clean_identity,
                model_key,
                clean_stars,
                clean_feedback,
                actor_id,
                clean_zhihu,
                github_uid,
                clean_handle,
                clean_display,
                clean_auth_method,
                clean_channel,
                clean_model,
                clean_harness,
                clean_client_name,
                clean_client_version,
                now,
                now,
            ),
        )
        saved_row = store._conn.execute(
            """
            SELECT *
            FROM task_ratings
            WHERE task_id = ? AND rater_type = ? AND identity_key = ? AND model_key = ?
            """,
            (clean_task_id, clean_rater_type, clean_identity, model_key),
        ).fetchone()
        cfg, _ = get_label_config_on_conn(store._conn)
        summary = summaries_on_conn(store._conn, task_ids=[clean_task_id], config=cfg).get(
            clean_task_id
        ) or empty_rating_summary(config=cfg)

    return {
        "action": action,
        "desk": desk,
        "task_id": clean_task_id,
        "rating": _format_self_rating(saved_row),
        "rating_summary": summary,
    }


def get_task_rating_detail(
    store: Any,
    *,
    task_id: str,
    caller_identity_key: str | None = None,
    caller_rater_type: str | None = None,
    caller_model: str | None = None,
    allow_hidden_task: bool = False,
) -> dict[str, Any]:
    """Return public rating summary for a task plus the caller's own rating(s) if signed in."""
    clean_task_id = str(task_id or "").strip()
    if not clean_task_id or not policy.TASK_ID_RE.fullmatch(clean_task_id):
        raise StoreError("invalid_task_id", f"invalid task_id: {clean_task_id!r}", status=400)

    with store._read_core(short=True) as db:
        task_row = db.execute(
            """
            SELECT t.id, t.desk, t.visibility AS task_visibility, d.visibility AS desk_visibility
            FROM tasks t
            JOIN desks d ON d.slug = t.desk
            WHERE t.id = ?
            """,
            (clean_task_id,),
        ).fetchone()
        if task_row is None:
            raise StoreError("task_not_found", f"task {clean_task_id!r} not found", status=404)
        if not allow_hidden_task and (
            str(task_row["task_visibility"] or "public") != "public"
            or str(task_row["desk_visibility"] or "public") != "public"
        ):
            raise StoreError("task_not_found", f"task {clean_task_id!r} not found", status=404)

        cfg, _ = get_label_config_on_conn(db)
        summary = summaries_on_conn(db, task_ids=[clean_task_id], config=cfg).get(
            clean_task_id
        ) or empty_rating_summary(config=cfg)

        my_ratings: list[dict[str, Any]] = []
        my_rating: dict[str, Any] | None = None
        if caller_identity_key and conn_has_table(db):
            rows = db.execute(
                """
                SELECT *
                FROM task_ratings
                WHERE task_id = ? AND identity_key = ? AND deleted_at IS NULL
                ORDER BY updated_at DESC, id DESC
                """,
                (clean_task_id, caller_identity_key),
            ).fetchall()
            my_ratings = [_format_self_rating(r) for r in rows]
            if caller_rater_type == "human":
                for item in my_ratings:
                    if item["rater_type"] == "human":
                        my_rating = item
                        break
            elif caller_rater_type == "ai":
                wanted_model = ""
                if caller_model:
                    try:
                        wanted_model = policy.normalize_task_rating_model(caller_model).lower()
                    except ValueError:
                        wanted_model = str(caller_model).strip().lower()
                for item in my_ratings:
                    if item["rater_type"] != "ai":
                        continue
                    if not wanted_model or (item["model"].lower() or "unknown") == wanted_model:
                        my_rating = item
                        break
            elif my_ratings:
                my_rating = my_ratings[0]

    return {
        "task_id": clean_task_id,
        "desk": str(task_row["desk"]),
        "rating_summary": summary,
        "my_rating": my_rating,
        "my_ratings": my_ratings,
        "feedback_max_chars": policy.TASK_RATING_FEEDBACK_MAX_CHARS,
    }


def _battle_track(row, meta):
    route = row["route_id"] or ""
    core = row["desk"] == "goldbach" and route in ("", "default") and row["origin"] == "seed"
    return str(meta.get("track") or ("" if core else (route or "default")))


def _list_json(value):
    try:
        values = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return values if isinstance(values, list) else []


def battle_input(row, meta):
    """Keep card inputs independent of the endpoint's response projection."""
    zh, en = _extract_task_plain(meta)
    return {
        "id": row["id"], "desk": row["desk"], "route_id": row["route_id"] or "",
        "track": _battle_track(row, meta), "program": str(meta.get("program") or ""),
        "role": _extract_task_role(meta), "status": row["status"] or "open",
        "plain_zh": zh, "plain_en": en, "challenge_only": _extract_task_challenge_only(meta),
        "resolved_module": row["resolved_module"], "canonical_submission_id": row["canonical_submission_id"],
    }


def public_battle_rows(db, rows):
    """Read one narrow graph for the desks on this page, independent of its filters."""
    desks = sorted({r["desk"] for r in rows if r["visibility"] == r["_desk_visibility"] == "public"})
    if not desks:
        return []
    marks = ",".join("?" for _ in desks)
    # Only missing/unclassified route IDs need the metadata fallback for an
    # edge endpoint. Do not fetch statements or hydrate the rest of the desk.
    return db.execute(f"""
        SELECT t.desk, t.id, t.route_id, t.origin, t.depends_on_json,
               CASE WHEN trim(t.route_id) IN ('', 'unclassified') THEN t.metadata_json END AS meta,
               NULL AS feeds
        FROM tasks t JOIN desks d ON d.slug=t.desk
        WHERE t.desk IN ({marks}) AND t.visibility='public' AND d.visibility='public'
        UNION ALL
        SELECT r.desk, r.id, NULL, NULL, NULL, NULL, r.feeds_json
        FROM routes r JOIN desks d ON d.slug=r.desk
        WHERE r.desk IN ({marks}) AND d.visibility='public' AND r.status='approved'
    """, (*desks, *desks)).fetchall()


def public_battle_topologies(graph):
    """Build the graph after releasing the reader. Most tasks have no edges."""
    by_desk = {}
    for row in graph:
        desk = row["desk"]
        if desk not in by_desk:
            by_desk[desk] = ({}, {}, [])
        gap_route, dependencies, routes = by_desk[desk]
        tid = row["id"]
        if row["feeds"] is not None:
            routes.append({"id": tid, "feeds": _list_json(row["feeds"])})
            continue
        route = (row["route_id"] or "").strip()
        if not route or route == "unclassified":
            meta = _parse_task_metadata(row["meta"])
            route = (_battle_track(row, meta) or meta.get("program") or "default").strip()
        gap_route[tid] = route or "default"
        if row["depends_on_json"] not in ("", "[]"):
            dependencies[tid] = [p for p in _list_json(row["depends_on_json"]) if isinstance(p, str)]
    return {desk: battle_ratings.desk_battle_topology(*data) for desk, data in by_desk.items()}


def list_rating_board(
    store: Any,
    *,
    desk: str = "",
    label: str = "",
    status: str = "all",
    rarity: str = "all",
    q: str = "",
    sort: str = "order",
    limit: int = 24,
    offset: int = 0,
    caller_identity_key: str | None = None,
    caller_rater_type: str = "human",
) -> dict[str, Any]:
    """Return paginated public task rating board (strictly excluding others' private feedback)."""
    clean_desk = str(desk or "").strip().lower()
    clean_label = str(label or "").strip().lower()
    if clean_label and clean_label != "all" and clean_label not in LABEL_DEFINITIONS:
        raise StoreError(
            "invalid_label",
            f"invalid label filter {label!r}; allowed: all, {', '.join(LABEL_DEFINITIONS)}",
            status=400,
        )
    clean_status = str(status or "all").strip().lower()
    if clean_status not in ("all", "open", "proved", "refuted", "closed"):
        raise StoreError("invalid_status", f"invalid status filter {status!r}", status=400)
    try:
        clean_rarity = battle_ratings.normalize_rarity_filter(rarity)
    except ValueError as exc:
        raise StoreError(
            "invalid_rarity",
            f"invalid rarity filter {rarity!r}; allowed: all, {', '.join(battle_ratings.RARITY_ORDER)}",
            status=400,
        ) from exc
    clean_sort = str(sort or "order").strip().lower()
    if clean_sort not in ("order", "rating_desc", "rating_asc", "count_desc", "recent", "power_desc", "power_asc"):
        raise StoreError(
            "invalid_sort",
            f"invalid sort {sort!r}; allowed: order, rating_desc, rating_asc, count_desc, recent, power_desc, power_asc",
            status=400,
        )
    clean_q = str(q or "").strip().lower()
    safe_limit = max(1, min(100, int(limit)))
    safe_offset = max(0, int(offset))

    with store._read_core(short=True) as db:
        cfg, _ = get_label_config_on_conn(db)
        desk_rows = db.execute(
            """
            SELECT slug, title_zh, title_en
            FROM desks
            WHERE visibility = 'public'
            ORDER BY CASE WHEN slug = 'goldbach' THEN 0 ELSE 1 END, slug ASC
            """
        ).fetchall()
        desks = [
            {
                "slug": str(r["slug"]),
                "title_zh": str(r["title_zh"] or r["slug"]),
                "title_en": str(r["title_en"] or r["title_zh"] or r["slug"]),
            }
            for r in desk_rows
        ]

        where = ["d.visibility = 'public'", "t.visibility = 'public'"]
        params: list[Any] = []
        if clean_desk and clean_desk != "all":
            where.append("t.desk = ?")
            params.append(clean_desk)

        # Fetch all public tasks in the target desk(s) before applying status
        # filtering so cross-route degrees and reverse-dependency impact stay
        # invariant across status tabs.
        task_rows = db.execute(
            f"""
            SELECT
                t.id, t.desk, t.route_id, t.status, t.origin,
                t.points_base, t.opened_at, t.updated_at, t.metadata_json,
                t.depends_on_json, t.resolved_module, t.canonical_submission_id,
                t.author_handle, t.created_at,
                d.title_zh AS desk_title_zh, d.title_en AS desk_title_en
            FROM tasks t
            JOIN desks d ON d.slug = t.desk
            WHERE {' AND '.join(where)}
            ORDER BY
                CASE WHEN t.desk = 'goldbach' THEN 0 ELSE 1 END,
                t.desk ASC,
                t.created_at ASC,
                t.id ASC
            """,
            params,
        ).fetchall()

        routes_by_desk: dict[str, list[dict[str, Any]]] = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routes'").fetchone():
            rt_sql = "SELECT desk, id, feeds_json FROM routes WHERE status='approved'"
            rt_params: list[Any] = []
            if clean_desk and clean_desk != "all":
                rt_sql += " AND desk = ?"
                rt_params.append(clean_desk)
            for rr in db.execute(rt_sql, rt_params).fetchall():
                feeds = _list_json(rr["feeds_json"])
                routes_by_desk.setdefault(str(rr["desk"]), []).append(
                    {"id": str(rr["id"]), "feeds": feeds}
                )

        approved_hard_flags: set[str] = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_hard_flags'").fetchone():
            hf_sql = "SELECT task_id FROM task_hard_flags WHERE status = 'approved'"
            hf_params: list[Any] = []
            if clean_desk and clean_desk != "all":
                hf_sql += " AND desk = ?"
                hf_params.append(clean_desk)
            approved_hard_flags = {str(r[0]) for r in db.execute(hf_sql, hf_params).fetchall()}

        summaries = summaries_on_conn(
            db,
            desk=(clean_desk if clean_desk and clean_desk != "all" else None),
            config=cfg,
        )

        my_by_task: dict[str, dict[str, Any]] = {}
        if caller_identity_key and conn_has_table(db):
            my_rows = db.execute(
                """
                SELECT *
                FROM task_ratings
                WHERE identity_key = ? AND rater_type = ? AND deleted_at IS NULL
                ORDER BY updated_at DESC, id DESC
                """,
                (caller_identity_key, caller_rater_type),
            ).fetchall()
            for r in my_rows:
                tid = str(r["task_id"])
                if tid not in my_by_task:
                    my_by_task[tid] = _format_self_rating(r)

    now = int(time.time())
    label_counts = {k: 0 for k in LABEL_DEFINITIONS}
    rarity_counts = {tier: 0 for tier in battle_ratings.RARITY_ORDER}
    total_ratings = 0
    human_ratings = 0
    ai_ratings = 0
    rated_tasks = 0
    star_sum_total = 0

    # Precompute cross-route connectivity and reverse dependencies across all
    # public tasks per desk before applying status/search/label/rarity filters.
    desk_buckets: dict[str, list[dict[str, Any]]] = {}
    parsed_rows: list[tuple[Any, dict[str, Any], str, str, str, str, dict[str, Any]]] = []
    for row in task_rows:
        tid = str(row["id"])
        meta = _parse_task_metadata(row["metadata_json"])
        source = _extract_task_source(meta)
        br_input = battle_input(row, meta)
        plain_zh, plain_en = br_input["plain_zh"], br_input["plain_en"]
        route_id, desk_slug = br_input["route_id"], br_input["desk"]
        br_input["depends_on"] = _list_json(row["depends_on_json"])
        br_input["hard_flag"] = tid in approved_hard_flags
        br_input["rating_summary"] = summaries.get(tid) or empty_rating_summary(config=cfg)
        desk_buckets.setdefault(desk_slug, []).append(br_input)
        parsed_rows.append((row, meta, source, plain_zh, plain_en, route_id, br_input))

    for d_slug, d_items in desk_buckets.items():
        battle_ratings.attach_desk_battle_ratings(
            d_items, desk_slug=d_slug, tracks=routes_by_desk.get(d_slug)
        )

    items: list[dict[str, Any]] = []
    seq_index = 0
    for row, meta, source, plain_zh, plain_en, route_id, br_input in parsed_rows:
        row_status = str(row["status"] or "open")
        if clean_status != "all" and row_status != clean_status:
            continue
        seq_index += 1
        tid = str(row["id"])
        if clean_q:
            haystack = " ".join(
                (tid, plain_zh, plain_en, route_id, str(row["desk"]), source)
            ).lower()
            if clean_q not in haystack:
                continue

        summary = br_input["rating_summary"]
        br = br_input["battle_rating"]
        label_counts[summary["label_key"]] += 1
        rarity_counts[br["rarity"]] += 1
        rc = int(summary["rating_count"])
        if rc > 0:
            rated_tasks += 1
            total_ratings += rc
            human_ratings += int(summary["human_count"])
            ai_ratings += int(summary["ai_count"])
            dist = summary.get("distribution") or {}
            star_sum_total += sum(s * int(dist.get(str(s), 0)) for s in range(1, 6))

        if clean_label and clean_label != "all" and summary["label_key"] != clean_label:
            continue
        if clean_rarity != "all" and br["rarity"] != clean_rarity:
            continue

        opened_at = int(row["opened_at"] or now)
        effective_now = now if row_status == "open" else int(row["updated_at"] or opened_at)
        dynamic_points = max(1, int(row["points_base"] or 1)) + max(0, effective_now - opened_at) // _task_reads.POINT_STEP_SECONDS

        items.append(
            {
                "order_index": seq_index,
                "task_id": tid,
                "desk": str(row["desk"]),
                "desk_title_zh": str(row["desk_title_zh"] or row["desk"]),
                "desk_title_en": str(row["desk_title_en"] or row["desk_title_zh"] or row["desk"]),
                "route_id": route_id,
                "role": _extract_task_role(meta),
                "status": row_status,
                "origin": str(row["origin"] or "seed"),
                "plain_zh": plain_zh,
                "plain_en": plain_en,
                "points": dynamic_points,
                "challenge_only": _extract_task_challenge_only(meta),
                "source": source,
                "rating_summary": summary,
                "battle_rating": br,
                "my_rating": my_by_task.get(tid),
            }
        )

    if clean_sort == "rating_desc":
        items.sort(
            key=lambda it: (
                0 if it["rating_summary"]["rating_count"] > 0 else 1,
                -(it["rating_summary"]["avg_stars"] or 0.0),
                -it["rating_summary"]["rating_count"],
                it["order_index"],
            )
        )
    elif clean_sort == "rating_asc":
        items.sort(
            key=lambda it: (
                0 if it["rating_summary"]["rating_count"] > 0 else 1,
                (it["rating_summary"]["avg_stars"] or 99.0),
                -it["rating_summary"]["rating_count"],
                it["order_index"],
            )
        )
    elif clean_sort == "count_desc":
        items.sort(
            key=lambda it: (
                -it["rating_summary"]["rating_count"],
                -(it["rating_summary"]["avg_stars"] or 0.0),
                it["order_index"],
            )
        )
    elif clean_sort == "recent":
        items.sort(
            key=lambda it: (
                0 if it["rating_summary"]["last_rated_at"] else 1,
                -(it["rating_summary"]["last_rated_at"] or 0),
                it["order_index"],
            )
        )
    elif clean_sort == "power_desc":
        items.sort(
            key=lambda it: (
                -int((it.get("battle_rating") or {}).get("power") or 0),
                it["order_index"],
            )
        )
    elif clean_sort == "power_asc":
        items.sort(
            key=lambda it: (
                int((it.get("battle_rating") or {}).get("power") or 0),
                it["order_index"],
            )
        )

    total_filtered = len(items)
    page_items = items[safe_offset : safe_offset + safe_limit]

    return {
        "total": total_filtered,
        "limit": safe_limit,
        "offset": safe_offset,
        "sort": clean_sort,
        "stats": {
            "total_tasks": sum(label_counts.values()),
            "rated_tasks": rated_tasks,
            "total_ratings": total_ratings,
            "human_ratings": human_ratings,
            "ai_ratings": ai_ratings,
            "overall_avg_stars": round(star_sum_total / total_ratings, 2) if total_ratings > 0 else None,
            "label_counts": label_counts,
            "rarity_counts": rarity_counts,
        },
        "label_config": cfg,
        "desks": desks,
        "items": page_items,
    }


def list_admin_ratings(
    store: Any,
    *,
    desk: str = "",
    task_id: str = "",
    rater_type: str = "",
    source_channel: str = "",
    stars: int | None = None,
    q: str = "",
    include_deleted: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Admin-only view with full rater identity, channel/model provenance, task origin, and private feedback."""
    clean_desk = str(desk or "").strip().lower()
    clean_task = str(task_id or "").strip()
    clean_rater = str(rater_type or "").strip().lower()
    if clean_rater and clean_rater not in policy.TASK_RATING_RATER_TYPES:
        raise StoreError("invalid_rater_type", f"invalid rater_type: {rater_type!r}", status=400)
    clean_channel = str(source_channel or "").strip().lower()
    if clean_channel and clean_channel not in policy.TASK_RATING_SOURCE_CHANNELS:
        raise StoreError("invalid_source_channel", f"invalid source_channel: {source_channel!r}", status=400)
    clean_stars: int | None = None
    if stars is not None and str(stars).strip() != "":
        try:
            clean_stars = policy.validate_task_rating_stars(int(stars))
        except (TypeError, ValueError) as exc:
            raise StoreError("invalid_stars", str(exc), status=400) from exc
    clean_q = str(q or "").strip().lower()
    safe_limit = max(1, min(100, int(limit)))
    safe_offset = max(0, int(offset))

    with store._read_core(short=True) as db:
        cfg, cfg_meta = get_label_config_on_conn(db)
        if not conn_has_table(db):
            return {
                "tables_ready": False,
                "total": 0,
                "limit": safe_limit,
                "offset": safe_offset,
                "stats": {
                    "total_active": 0,
                    "human_active": 0,
                    "ai_active": 0,
                    "rated_tasks": 0,
                    "with_feedback": 0,
                    "avg_stars": None,
                    "channels": {},
                },
                "label_settings": {**cfg, **cfg_meta},
                "entries": [],
            }

        stats_rows = db.execute(
            """
            SELECT rater_type, source_channel, stars,
                   CASE WHEN feedback != '' THEN 1 ELSE 0 END AS has_fb,
                   task_id
            FROM task_ratings
            WHERE deleted_at IS NULL
            """
        ).fetchall()
        total_active = len(stats_rows)
        human_active = sum(1 for r in stats_rows if r["rater_type"] == "human")
        ai_active = sum(1 for r in stats_rows if r["rater_type"] == "ai")
        rated_tasks_set = {str(r["task_id"]) for r in stats_rows}
        with_feedback = sum(1 for r in stats_rows if int(r["has_fb"]))
        star_sum = sum(int(r["stars"]) for r in stats_rows)
        channels: dict[str, int] = {}
        for r in stats_rows:
            ch = str(r["source_channel"] or "web")
            channels[ch] = channels.get(ch, 0) + 1

        where = []
        params: list[Any] = []
        if not include_deleted:
            where.append("r.deleted_at IS NULL")
        if clean_desk:
            where.append("r.desk = ?")
            params.append(clean_desk)
        if clean_task:
            where.append("r.task_id = ?")
            params.append(clean_task)
        if clean_rater:
            where.append("r.rater_type = ?")
            params.append(clean_rater)
        if clean_channel:
            where.append("r.source_channel = ?")
            params.append(clean_channel)
        if clean_stars is not None:
            where.append("r.stars = ?")
            params.append(clean_stars)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        rows = db.execute(
            f"""
            SELECT
                r.*,
                t.origin AS task_origin,
                t.author_handle AS task_author_handle,
                t.route_id AS task_route_id,
                t.status AS task_status,
                t.parent_id AS task_parent_id,
                t.metadata_json AS task_metadata_json,
                d.title_zh AS desk_title_zh,
                d.title_en AS desk_title_en
            FROM task_ratings r
            JOIN tasks t ON t.id = r.task_id
            LEFT JOIN desks d ON d.slug = r.desk
            {where_sql}
            ORDER BY r.updated_at DESC, r.id DESC
            """,
            params,
        ).fetchall()

        task_summaries = summaries_on_conn(
            db,
            task_ids={str(r["task_id"]) for r in rows},
            config=cfg,
        )

    entries: list[dict[str, Any]] = []
    for r in rows:
        task_meta = _parse_task_metadata(r["task_metadata_json"])
        task_source = _extract_task_source(task_meta)
        task_plain_zh, task_plain_en = _extract_task_plain(task_meta)
        if clean_q:
            haystack = " ".join(
                (
                    str(r["id"]),
                    str(r["task_id"]),
                    str(r["desk"]),
                    str(r["display_name"] or ""),
                    str(r["author_handle"] or ""),
                    str(r["identity_key"] or ""),
                    str(r["zhihu_uid"] or ""),
                    str(r["github_uid"] or ""),
                    str(r["feedback"] or ""),
                    str(r["model"] or ""),
                    str(r["harness"] or ""),
                    str(r["client_name"] or ""),
                    str(r["source_channel"] or ""),
                    str(r["task_origin"] or ""),
                    str(r["task_author_handle"] or ""),
                    task_source,
                    task_plain_zh,
                    task_plain_en,
                )
            ).lower()
            if clean_q not in haystack:
                continue

        tid = str(r["task_id"])
        deleted_at = r["deleted_at"]
        entries.append(
            {
                "id": str(r["id"]),
                "task_id": tid,
                "desk": str(r["desk"]),
                "desk_title_zh": str(r["desk_title_zh"] or r["desk"]),
                "desk_title_en": str(r["desk_title_en"] or r["desk_title_zh"] or r["desk"]),
                "stars": int(r["stars"]),
                "feedback": str(r["feedback"] or ""),
                "rater_type": str(r["rater_type"]),
                "identity_key": str(r["identity_key"]),
                "actor_id": r["actor_id"],
                "zhihu_uid": str(r["zhihu_uid"] or ""),
                "github_uid": r["github_uid"],
                "author_handle": str(r["author_handle"] or ""),
                "display_name": str(r["display_name"] or ""),
                "auth_method": str(r["auth_method"] or ""),
                "source_channel": str(r["source_channel"] or "web"),
                "model": str(r["model"] or ""),
                "model_key": str(r["model_key"] or ""),
                "harness": str(r["harness"] or ""),
                "client_name": str(r["client_name"] or ""),
                "client_version": str(r["client_version"] or ""),
                "created_at": int(r["created_at"]),
                "updated_at": int(r["updated_at"]),
                "deleted": deleted_at is not None,
                "deleted_at": int(deleted_at) if deleted_at is not None else None,
                "deleted_by": str(r["deleted_by"] or ""),
                "delete_reason": str(r["delete_reason"] or ""),
                "task_origin": str(r["task_origin"] or "seed"),
                "task_author_handle": str(r["task_author_handle"] or ""),
                "task_route_id": str(r["task_route_id"] or ""),
                "task_status": str(r["task_status"] or "open"),
                "task_parent_id": str(r["task_parent_id"] or ""),
                "task_source": task_source,
                "task_plain_zh": task_plain_zh,
                "task_plain_en": task_plain_en,
                "task_rating_summary": task_summaries.get(tid) or empty_rating_summary(config=cfg),
            }
        )

    total_filtered = len(entries)
    return {
        "tables_ready": True,
        "total": total_filtered,
        "limit": safe_limit,
        "offset": safe_offset,
        "stats": {
            "total_active": total_active,
            "human_active": human_active,
            "ai_active": ai_active,
            "rated_tasks": len(rated_tasks_set),
            "with_feedback": with_feedback,
            "avg_stars": round(star_sum / total_active, 2) if total_active > 0 else None,
            "channels": channels,
        },
        "label_settings": {**cfg, **cfg_meta},
        "entries": entries[safe_offset : safe_offset + safe_limit],
    }


def delete_admin_rating(
    store: Any,
    *,
    rating_id: str,
    actor_handle: str,
    reason: Any = "",
) -> dict[str, Any]:
    """Soft-delete a rating from admin console and record an audit log entry."""
    clean_id = str(rating_id or "").strip()
    if not clean_id:
        raise StoreError("invalid_rating_id", "rating_id is required", status=400)
    clean_reason = " ".join(str(reason or "").split())
    if len(clean_reason) > policy.TASK_RATING_NOTE_MAX_CHARS:
        raise StoreError(
            "invalid_reason", f"reason exceeds {policy.TASK_RATING_NOTE_MAX_CHARS} characters", status=400
        )

    now = int(time.time())
    with store._tx():
        store._ensure_task_ratings_table_locked()
        row = store._conn.execute(
            "SELECT id, task_id, desk, identity_key, stars, rater_type, deleted_at FROM task_ratings WHERE id = ?",
            (clean_id,),
        ).fetchone()
        if row is None:
            raise StoreError("rating_not_found", f"rating {clean_id!r} not found", status=404)
        if row["deleted_at"] is not None:
            raise StoreError("already_deleted", f"rating {clean_id!r} is already deleted", status=409)

        store._conn.execute(
            """
            UPDATE task_ratings
            SET deleted_at = ?, deleted_by = ?, delete_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, actor_handle, clean_reason, now, clean_id),
        )
        store._audit_locked(
            "task_rating.delete",
            actor_handle,
            clean_id,
            {
                "task_id": str(row["task_id"]),
                "desk": str(row["desk"]),
                "identity_key": str(row["identity_key"]),
                "rater_type": str(row["rater_type"]),
                "stars": int(row["stars"]),
                "reason": clean_reason,
            },
        )
        cfg, _ = get_label_config_on_conn(store._conn)
        summary = summaries_on_conn(store._conn, task_ids=[str(row["task_id"])], config=cfg).get(
            str(row["task_id"])
        ) or empty_rating_summary(config=cfg)

    return {
        "deleted": True,
        "rating_id": clean_id,
        "task_id": str(row["task_id"]),
        "desk": str(row["desk"]),
        "rating_summary": summary,
    }
