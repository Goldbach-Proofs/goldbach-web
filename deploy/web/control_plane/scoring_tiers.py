"""Rank-based diminishing returns (tiered scoring) configuration and evaluation.

High-scoring contributors solving low-point ("easy / small") tasks receive
reduced or zero points according to admin-configurable tiers stored in
`control_plane_settings`. Low-point tasks are naturally left for lighter/cheaper
models, while unsolved tasks accumulate points into higher tiers.

All changes are strictly non-retroactive: only future settlements evaluate the
active policy. Submissions are never hard-blocked; callers receive a structured
`scoring_preview` and bilingual warning so AI agents can decide whether to skip
or proceed.
"""

from __future__ import annotations

import copy
import json
import math
import sqlite3
import threading
import time
from typing import Any, Callable

from . import policy
from .errors import StoreError


MAX_TIERS = 16
MAX_TIER_NAME_CHARS = 64
MAX_NOTE_CHARS = 500

DEFAULT_TIERS: tuple[dict[str, Any], ...] = (
    {
        "name": "L1 新手 / 轻量档",
        "min_user_points": 0,
        "min_full_task_points": 0,
        "multiplier": 1.0,
        "zero_below_task_points": 0,
    },
    {
        "name": "L2 进阶档",
        "min_user_points": 3000,
        "min_full_task_points": 200,
        "multiplier": 0.3,
        "zero_below_task_points": 0,
    },
    {
        "name": "L3 高分档",
        "min_user_points": 10000,
        "min_full_task_points": 500,
        "multiplier": 0.1,
        "zero_below_task_points": 200,
    },
    {
        "name": "L4 顶分档",
        "min_user_points": 20000,
        "min_full_task_points": 1000,
        "multiplier": 0.0,
        "zero_below_task_points": 1000,
    },
)

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "exempt_refute": True,
    "exempt_cut": True,
    "tiers": [dict(t) for t in DEFAULT_TIERS],
}


def default_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONFIG)


def _has_settings_table(db: Any) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_plane_settings'"
    ).fetchone()
    return row is not None


def _ensure_settings_table_locked(conn: Any) -> None:
    if _has_settings_table(conn):
        return
    if not isinstance(conn, sqlite3.Connection):
        raise StoreError(
            "scoring_tiers_unavailable",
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


def _as_non_neg_int(value: Any, *, field: str, maximum: int = 10_000_000) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a non-negative integer")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number")
    ival = int(value)
    if ival != value:
        raise ValueError(f"{field} must be an integer")
    if ival < 0 or ival > maximum:
        raise ValueError(f"{field} must be between 0 and {maximum}")
    return ival


def _as_multiplier(value: Any, *, field: str = "multiplier") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number between 0.0 and 1.0")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
        raise ValueError(f"{field} must be between 0.0 and 1.0")
    return round(fval, 4)


def validate_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize a scoring-tiers configuration payload."""
    if not isinstance(raw, dict):
        raise ValueError("config payload must be a JSON object")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")

    exempt_refute = raw.get("exempt_refute", True)
    if not isinstance(exempt_refute, bool):
        raise ValueError("exempt_refute must be a boolean")

    exempt_cut = raw.get("exempt_cut", True)
    if not isinstance(exempt_cut, bool):
        raise ValueError("exempt_cut must be a boolean")

    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, list) or not raw_tiers:
        raise ValueError("tiers must be a non-empty list")
    if len(raw_tiers) > MAX_TIERS:
        raise ValueError(f"tiers cannot exceed {MAX_TIERS} entries")

    normalized: list[dict[str, Any]] = []
    seen_min_points: set[int] = set()
    for idx, item in enumerate(raw_tiers):
        if not isinstance(item, dict):
            raise ValueError(f"tiers[{idx}] must be an object")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"tiers[{idx}].name is required")
        if len(name) > MAX_TIER_NAME_CHARS:
            raise ValueError(f"tiers[{idx}].name exceeds {MAX_TIER_NAME_CHARS} characters")
        min_user = _as_non_neg_int(item.get("min_user_points"), field=f"tiers[{idx}].min_user_points")
        if min_user in seen_min_points:
            raise ValueError(f"duplicate min_user_points: {min_user}")
        seen_min_points.add(min_user)
        min_full = _as_non_neg_int(item.get("min_full_task_points", 0), field=f"tiers[{idx}].min_full_task_points")
        multiplier = _as_multiplier(item.get("multiplier", 1.0), field=f"tiers[{idx}].multiplier")
        zero_below = _as_non_neg_int(
            item.get("zero_below_task_points", 0),
            field=f"tiers[{idx}].zero_below_task_points",
        )
        if zero_below > min_full:
            raise ValueError(
                f"tiers[{idx}].zero_below_task_points ({zero_below}) cannot exceed min_full_task_points ({min_full})"
            )
        normalized.append(
            {
                "name": name,
                "min_user_points": min_user,
                "min_full_task_points": min_full,
                "multiplier": multiplier,
                "zero_below_task_points": zero_below,
            }
        )

    normalized.sort(key=lambda t: t["min_user_points"])
    if normalized[0]["min_user_points"] != 0:
        raise ValueError("the lowest tier must have min_user_points = 0")

    return {
        "enabled": enabled,
        "exempt_refute": exempt_refute,
        "exempt_cut": exempt_cut,
        "tiers": normalized,
    }


def _parse_stored_config(raw_json: Any) -> dict[str, Any]:
    if not raw_json:
        return default_config()
    try:
        parsed = json.loads(str(raw_json))
        return validate_config(parsed)
    except (TypeError, ValueError):
        return default_config()


def get_config_on_conn(db: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if not _has_settings_table(db):
        return default_config(), {
            "is_default": True,
            "note": "",
            "updated_by": "",
            "updated_at": None,
        }
    row = db.execute(
        "SELECT value_json, note, updated_by, updated_at FROM control_plane_settings WHERE key = ?",
        (policy.SCORING_TIERS_SETTING_KEY,),
    ).fetchone()
    if row is None:
        return default_config(), {
            "is_default": True,
            "note": "",
            "updated_by": "",
            "updated_at": None,
        }
    cfg = _parse_stored_config(row["value_json"])
    return cfg, {
        "is_default": False,
        "note": str(row["note"] or ""),
        "updated_by": str(row["updated_by"] or ""),
        "updated_at": int(row["updated_at"]) if row["updated_at"] is not None else None,
    }


def get_settings(store: Any, *, include_admin_meta: bool = True) -> dict[str, Any]:
    with store._read_core(short=True) as db:
        cfg, meta = get_config_on_conn(db)
    out = dict(cfg)
    if include_admin_meta:
        out.update(meta)
    return out


def save_settings(
    store: Any,
    *,
    payload: dict[str, Any],
    actor_handle: str,
    note: Any = "",
) -> dict[str, Any]:
    try:
        cfg = validate_config(payload)
    except ValueError as exc:
        raise StoreError("invalid_scoring_tiers", str(exc)) from exc

    clean_note = str(note or "").strip()
    if len(clean_note) > MAX_NOTE_CHARS:
        raise StoreError("invalid_note", f"note exceeds {MAX_NOTE_CHARS} characters")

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
            (policy.SCORING_TIERS_SETTING_KEY, value_json, clean_note, actor_handle, now),
        )
        store._audit_locked(
            "scoring_tiers.update",
            actor_handle,
            policy.SCORING_TIERS_SETTING_KEY,
            {"enabled": cfg["enabled"], "tier_count": len(cfg["tiers"]), "note": clean_note},
        )
    return get_settings(store, include_admin_meta=True)


def match_tier(config: dict[str, Any], user_points: int) -> dict[str, Any]:
    tiers = config.get("tiers") or DEFAULT_TIERS
    pts = max(0, int(user_points))
    matched = tiers[0]
    for tier in tiers:
        if pts >= int(tier["min_user_points"]):
            matched = tier
        else:
            break
    return matched


def evaluate(
    config: dict[str, Any],
    *,
    user_points: int,
    task_raw_points: int,
    kind: str = "prove",
) -> dict[str, Any]:
    """Compute effective points and AI-facing warning for (user_points, task_raw_points, kind)."""
    u_pts = max(0, int(user_points))
    raw_pts = max(0, int(task_raw_points))
    norm_kind = str(kind or "prove").strip().lower()
    tier = match_tier(config, u_pts)
    tier_name = str(tier["name"])
    min_full = int(tier.get("min_full_task_points") or 0)
    zero_below = int(tier.get("zero_below_task_points") or 0)
    tier_mult = float(tier.get("multiplier", 1.0))

    base = {
        "enabled": bool(config.get("enabled", True)),
        "kind": norm_kind,
        "user_points": u_pts,
        "user_tier": tier_name,
        "tier_min_user_points": int(tier["min_user_points"]),
        "tier_min_full_task_points": min_full,
        "tier_zero_below_task_points": zero_below,
        "task_raw_points": raw_pts,
        "multiplier": 1.0,
        "expected_points": raw_pts,
        "reduced": False,
        "reason": "full_credit",
        "warning": "",
    }

    if not config.get("enabled", True):
        base["reason"] = "policy_disabled"
        return base

    if norm_kind == "cut" and config.get("exempt_cut", True):
        base["reason"] = "exempt_cut"
        return base

    if norm_kind == "refute" and config.get("exempt_refute", True):
        base["reason"] = "exempt_refute"
        return base

    if raw_pts >= min_full:
        return base

    if zero_below > 0 and raw_pts < zero_below:
        eff_mult = 0.0
        expected = 0
        reason = "below_zero_threshold"
    else:
        eff_mult = tier_mult
        expected = 0 if eff_mult <= 0.0 else int(math.floor(raw_pts * eff_mult + 1e-9))
        reason = "tier_diminished"

    reduced = expected < raw_pts
    warning = ""
    if reduced:
        if expected == 0:
            warning = (
                f"【分段计分提醒 / Tiered Scoring Notice】你当前总积分 {u_pts} 分（{tier_name}），"
                f"本题当前分值 {raw_pts} 分低于你所在档位的全额门槛（{min_full} 分）。"
                f"按当前分段策略，完成本题实际可得 0 分（不计分）。请自行评估是否值得继续，"
                f"或优先选择 ≥ {min_full} 分的高分题，把低分题留给轻量模型。"
                f" / Your total score is {u_pts} ({tier_name}); this task ({raw_pts} pts) is below your "
                f"tier's full-credit threshold ({min_full} pts) and will award 0 points. "
                f"Consider skipping it and picking a task >= {min_full} pts."
            )
        else:
            pct = int(round(eff_mult * 100))
            warning = (
                f"【分段计分提醒 / Tiered Scoring Notice】你当前总积分 {u_pts} 分（{tier_name}），"
                f"本题当前分值 {raw_pts} 分低于你所在档位的全额门槛（{min_full} 分）。"
                f"按当前分段策略（系数 {pct}%），完成本题预计仅得 {expected} 分（原分 {raw_pts} 分）。"
                f"请自行评估是否继续，或优先选择 ≥ {min_full} 分的高分题。"
                f" / Your total score is {u_pts} ({tier_name}); this task ({raw_pts} pts) is below your "
                f"tier's full-credit threshold ({min_full} pts) and will award only {expected} pts ({pct}%). "
                f"Consider picking a task >= {min_full} pts."
            )

    base.update(
        {
            "multiplier": eff_mult,
            "expected_points": expected,
            "reduced": reduced,
            "reason": reason,
            "warning": warning,
        }
    )
    return base


def _cached_config_for_store(store: Any) -> dict[str, Any]:
    ttl_fn = getattr(store, "_scoring_cache_ttl", None)
    lock = getattr(store, "_scoring_cache_lock", None)
    nested = getattr(store, "_tx_thread", None) == threading.get_ident()
    ttl = min(15.0, float(ttl_fn())) if (callable(ttl_fn) and lock is not None and not nested) else 0.0
    if ttl > 0.0:
        now_mono = time.monotonic()
        with lock:
            entry = getattr(store, "_scoring_tiers_cache", None)
            if entry is not None and now_mono < entry[0]:
                return entry[1]
        start_epoch = getattr(store, "_catalogue_epoch", getattr(store, "_write_epoch", 0))
        with store._read_core(short=True) as db:
            cfg, meta = get_config_on_conn(db)
        done_mono = time.monotonic()
        with lock:
            if getattr(store, "_catalogue_epoch", getattr(store, "_write_epoch", 0)) == start_epoch:
                store._scoring_tiers_cache = (done_mono + ttl, cfg, meta)
        return cfg
    with store._read_core(short=True) as db:
        cfg, _ = get_config_on_conn(db)
    return cfg


def prefetch_for_store(
    store: Any,
    *,
    handle: str = "",
    github_uid: int | None = None,
) -> Callable[[int, str], dict[str, Any]]:
    """Read scoring config and contributor points outside any desk write transaction."""
    cfg = _cached_config_for_store(store)
    user_points = store.get_contributor_total_points(handle=handle, github_uid=github_uid)

    def _evaluate_prefetched(task_raw_points: int, kind: str = "prove") -> dict[str, Any]:
        return evaluate(
            cfg,
            user_points=user_points,
            task_raw_points=task_raw_points,
            kind=kind,
        )

    return _evaluate_prefetched


def evaluate_for_store(
    store: Any,
    *,
    handle: str = "",
    github_uid: int | None = None,
    task_raw_points: int,
    kind: str = "prove",
) -> dict[str, Any]:
    """Read live config and contributor's current points from store, then evaluate."""
    cfg = _cached_config_for_store(store)
    user_points = store.get_contributor_total_points(handle=handle, github_uid=github_uid)
    return evaluate(cfg, user_points=user_points, task_raw_points=task_raw_points, kind=kind)
