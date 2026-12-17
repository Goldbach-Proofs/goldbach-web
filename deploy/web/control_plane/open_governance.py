"""Open governance, three-ledger bounty escrow, community routes, thanks vouchers,
self-claimed research quotas, and read-only citation observations (RFC v1.1).

Design invariants:
1. Three-ledger firewall:
   - Ledger A (official_points): authoritative ranking points from official solving /
     approved hard-flags / explicit math-group promotions. NEVER mutated by bounty
     payouts, thanks vouchers, or pilot self-claims.
   - Ledger B (spendable_balance + escrow_locked): spendable balance synced 1:1 from
     official point increments (with optional initial cold-start cap) plus bounty
     payouts. Bounty settlement is strictly zero-minting (conservation invariant:
     total_escrow == settled_payout + settled_refund + settled_burn).
   - Ledger C (reputation_thanks + reputation_self_claim): non-spendable community
     reputation. Never unlocks governance tiers, never enters rankings, never spawns
     new vouchers.
2. Governance tiers (T0-T4) are completely decoupled from `scoring_tiers` (L1-L4).
3. All financial/ledger/voucher/self-claim mutations enforce strict DB-level unique
   and check constraints plus append-only ledger reversals (never DELETE/UPDATE).
4. Citation observations are strictly read-only, deduplicated by submission, exclude
   self-module & same-batch files, match exact (module, entry_sha256) -> actor, and
   always report missing attribution counts/rates.
5. Runtime code gracefully tolerates unmigrated databases (503 open_governance_unavailable)
   so PostgreSQL web roles without CREATE TABLE privileges never 500.
"""

from __future__ import annotations

from collections import defaultdict
import copy
import datetime
import json
import logging
import secrets
import sqlite3
import threading
import time
from typing import Any

from . import policy, scoring_tiers

LOG = logging.getLogger("goldbach.open_governance")


OPEN_GOVERNANCE_TABLE_NAMES: tuple[str, ...] = (
    "point_wallets",
    "point_ledger",
    "bounties",
    "bounty_pledges",
    "community_routes",
    "thanks_vouchers",
    "thanks_pair_cooldowns",
    "thanks_transfers",
    "self_claims",
    "lemma_citation_observations",
)

# Keep parents before children for PostgreSQL FK creation order.
OPEN_GOVERNANCE_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS point_wallets (
    identity_key                TEXT PRIMARY KEY,
    handle                      TEXT NOT NULL DEFAULT '',
    github_uid                  INTEGER,
    spendable_balance           INTEGER NOT NULL DEFAULT 0 CHECK (spendable_balance >= 0),
    escrow_locked               INTEGER NOT NULL DEFAULT 0 CHECK (escrow_locked >= 0),
    bounty_earned_total         INTEGER NOT NULL DEFAULT 0 CHECK (bounty_earned_total >= 0),
    reputation_thanks           INTEGER NOT NULL DEFAULT 0,
    reputation_self_claim       INTEGER NOT NULL DEFAULT 0,
    synced_official_pts         INTEGER NOT NULL DEFAULT 0 CHECK (synced_official_pts >= 0),
    voucher_milestone_bucket    INTEGER NOT NULL DEFAULT 0 CHECK (voucher_milestone_bucket >= 0),
    self_claim_milestone_bucket INTEGER NOT NULL DEFAULT 0 CHECK (self_claim_milestone_bucket >= 0),
    self_claim_credits          INTEGER NOT NULL DEFAULT 0 CHECK (self_claim_credits >= 0),
    self_claim_frozen_until     INTEGER NOT NULL DEFAULT 0,
    max_open_bounties_override  INTEGER CHECK (max_open_bounties_override IS NULL OR max_open_bounties_override >= 0),
    created_at                  INTEGER NOT NULL,
    updated_at                  INTEGER NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS point_ledger (
    id                    TEXT PRIMARY KEY,
    business_event_id     TEXT NOT NULL,
    entry_leg             TEXT NOT NULL,
    identity_key          TEXT NOT NULL,
    handle                TEXT NOT NULL DEFAULT '',
    ledger_type           TEXT NOT NULL CHECK (ledger_type IN ('spendable', 'escrow', 'reputation', 'burn')),
    delta                 INTEGER NOT NULL CHECK (delta <> 0),
    reason                TEXT NOT NULL,
    ref_type              TEXT NOT NULL,
    ref_id                TEXT NOT NULL,
    reversal_of_event_id  TEXT NOT NULL DEFAULT '',
    idempotency_key       TEXT NOT NULL UNIQUE,
    created_at            INTEGER NOT NULL,
    UNIQUE (business_event_id, entry_leg)
)""",
    """CREATE INDEX IF NOT EXISTS idx_point_ledger_identity_created
    ON point_ledger(identity_key, created_at DESC, id DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_point_ledger_ref
    ON point_ledger(ref_type, ref_id)""",
    """CREATE TABLE IF NOT EXISTS bounties (
    id                    TEXT PRIMARY KEY,
    task_id               TEXT UNIQUE,
    draft_job_id          TEXT UNIQUE,
    desk                  TEXT NOT NULL,
    route_id              TEXT NOT NULL DEFAULT '',
    title                 TEXT NOT NULL DEFAULT '',
    creator_identity_key  TEXT NOT NULL,
    creator_handle        TEXT NOT NULL,
    creator_stake         INTEGER NOT NULL CHECK (creator_stake >= 50),
    total_escrow          INTEGER NOT NULL CHECK (total_escrow >= 50),
    settled_payout        INTEGER NOT NULL DEFAULT 0 CHECK (settled_payout >= 0),
    settled_refund        INTEGER NOT NULL DEFAULT 0 CHECK (settled_refund >= 0),
    settled_burn          INTEGER NOT NULL DEFAULT 0 CHECK (settled_burn >= 0),
    status                TEXT NOT NULL CHECK (status IN (
                              'lean_checking', 'pending_open', 'open',
                              'settled_proved', 'settled_refuted',
                              'self_resolved', 'expired_refunded', 'rejected_check'
                          )),
    settlement_event_id   TEXT UNIQUE,
    opens_at              INTEGER,
    expires_at            INTEGER NOT NULL,
    winner_identity_key   TEXT NOT NULL DEFAULT '',
    winner_handle         TEXT NOT NULL DEFAULT '',
    winning_submission_id TEXT NOT NULL DEFAULT '',
    settled_at            INTEGER,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL,
    CHECK (
        status IN ('lean_checking', 'pending_open', 'open')
        OR (settlement_event_id IS NOT NULL AND total_escrow = settled_payout + settled_refund + settled_burn)
    )
)""",
    """CREATE INDEX IF NOT EXISTS idx_bounties_status_expires
    ON bounties(status, expires_at)""",
    """CREATE INDEX IF NOT EXISTS idx_bounties_creator_status
    ON bounties(creator_identity_key, status)""",
    """CREATE TABLE IF NOT EXISTS bounty_pledges (
    id                    TEXT PRIMARY KEY,
    bounty_id             TEXT NOT NULL REFERENCES bounties(id),
    identity_key          TEXT NOT NULL,
    handle                TEXT NOT NULL,
    is_creator_stake      INTEGER NOT NULL DEFAULT 0 CHECK (is_creator_stake IN (0, 1)),
    amount                INTEGER NOT NULL CHECK (amount >= 20),
    refunded_amount       INTEGER NOT NULL DEFAULT 0 CHECK (refunded_amount >= 0),
    burned_amount         INTEGER NOT NULL DEFAULT 0 CHECK (burned_amount >= 0),
    idempotency_key       TEXT NOT NULL UNIQUE,
    created_at            INTEGER NOT NULL,
    CHECK (refunded_amount + burned_amount <= amount)
)""",
    """CREATE INDEX IF NOT EXISTS idx_bounty_pledges_bounty
    ON bounty_pledges(bounty_id, created_at ASC)""",
    """CREATE TABLE IF NOT EXISTS community_routes (
    id                    TEXT PRIMARY KEY,
    desk                  TEXT NOT NULL,
    route_id              TEXT NOT NULL,
    title_zh              TEXT NOT NULL,
    title_en              TEXT NOT NULL DEFAULT '',
    description_zh        TEXT NOT NULL DEFAULT '',
    description_en        TEXT NOT NULL DEFAULT '',
    owner_identity_key    TEXT NOT NULL,
    owner_handle          TEXT NOT NULL,
    admission_path        TEXT NOT NULL CHECK (admission_path IN ('regular_rating', 'cold_start_proposal')),
    human_rating_count    INTEGER NOT NULL DEFAULT 0,
    human_rating_avg_x100 INTEGER NOT NULL DEFAULT 0,
    sample_tasks_json     TEXT NOT NULL DEFAULT '[]',
    tier                  TEXT NOT NULL DEFAULT 'community' CHECK (tier IN ('community', 'official')),
    status                TEXT NOT NULL CHECK (status IN ('pending_review', 'active', 'promoted', 'archived', 'rejected')),
    max_open_tasks        INTEGER NOT NULL DEFAULT 30 CHECK (max_open_tasks >= 1),
    reviewed_by           TEXT NOT NULL DEFAULT '',
    review_note           TEXT NOT NULL DEFAULT '',
    promoted_by           TEXT NOT NULL DEFAULT '',
    promoted_at           INTEGER,
    last_activity_at      INTEGER NOT NULL,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL,
    UNIQUE (desk, route_id)
)""",
    """CREATE INDEX IF NOT EXISTS idx_community_routes_owner_status
    ON community_routes(owner_identity_key, status)""",
    """CREATE TABLE IF NOT EXISTS thanks_vouchers (
    voucher_id            TEXT PRIMARY KEY,
    owner_identity_key    TEXT NOT NULL,
    owner_handle          TEXT NOT NULL DEFAULT '',
    face_value            INTEGER NOT NULL CHECK (face_value BETWEEN 10 AND 20),
    milestone_bucket      INTEGER NOT NULL CHECK (milestone_bucket >= 1),
    status                TEXT NOT NULL CHECK (status IN ('available', 'spent', 'expired')),
    expires_at            INTEGER NOT NULL,
    spent_at              INTEGER,
    created_at            INTEGER NOT NULL,
    UNIQUE (owner_identity_key, milestone_bucket)
)""",
    """CREATE INDEX IF NOT EXISTS idx_thanks_vouchers_owner_status
    ON thanks_vouchers(owner_identity_key, status, expires_at)""",
    """CREATE TABLE IF NOT EXISTS thanks_pair_cooldowns (
    pair_low              TEXT NOT NULL,
    pair_high             TEXT NOT NULL,
    last_transfer_id      TEXT NOT NULL,
    last_transfer_at      INTEGER NOT NULL,
    PRIMARY KEY (pair_low, pair_high),
    CHECK (pair_low < pair_high)
)""",
    """CREATE TABLE IF NOT EXISTS thanks_transfers (
    id                    TEXT PRIMARY KEY,
    voucher_id            TEXT NOT NULL UNIQUE REFERENCES thanks_vouchers(voucher_id),
    from_identity_key     TEXT NOT NULL,
    from_handle           TEXT NOT NULL DEFAULT '',
    to_identity_key       TEXT NOT NULL,
    to_handle             TEXT NOT NULL DEFAULT '',
    pair_low              TEXT NOT NULL,
    pair_high             TEXT NOT NULL,
    target_kind           TEXT NOT NULL CHECK (target_kind IN ('lemma', 'exchange', 'community_work')),
    target_id             TEXT NOT NULL,
    points                INTEGER NOT NULL CHECK (points BETWEEN 10 AND 20),
    reason                TEXT NOT NULL CHECK (length(trim(reason)) >= 10),
    created_at            INTEGER NOT NULL,
    CHECK (from_identity_key <> to_identity_key),
    CHECK (pair_low < pair_high),
    CHECK ((pair_low = from_identity_key AND pair_high = to_identity_key)
        OR (pair_low = to_identity_key AND pair_high = from_identity_key))
)""",
    """CREATE INDEX IF NOT EXISTS idx_thanks_transfers_pair_created
    ON thanks_transfers(pair_low, pair_high, created_at DESC)""",
    """CREATE INDEX IF NOT EXISTS idx_thanks_transfers_to_created
    ON thanks_transfers(to_identity_key, created_at DESC)""",
    """CREATE TABLE IF NOT EXISTS self_claims (
    id                     TEXT PRIMARY KEY,
    identity_key           TEXT NOT NULL,
    handle                 TEXT NOT NULL,
    desk                   TEXT NOT NULL,
    parent_task_id         TEXT NOT NULL,
    month_bucket           TEXT NOT NULL,
    slot_no                INTEGER NOT NULL CHECK (slot_no IN (1, 2)),
    submission_id          TEXT NOT NULL UNIQUE,
    module_name            TEXT NOT NULL,
    status                 TEXT NOT NULL CHECK (status IN ('checking', 'accepted', 'revoked', 'promoted')),
    reputation_reward      INTEGER NOT NULL DEFAULT 30 CHECK (reputation_reward >= 0),
    promotion_event_id     TEXT UNIQUE,
    promotion_official_pts INTEGER NOT NULL DEFAULT 0 CHECK (promotion_official_pts >= 0),
    promoted_by            TEXT NOT NULL DEFAULT '',
    promoted_at            INTEGER,
    revoked_by             TEXT NOT NULL DEFAULT '',
    revoke_reason          TEXT NOT NULL DEFAULT '',
    revoked_at             INTEGER,
    created_at             INTEGER NOT NULL,
    updated_at             INTEGER NOT NULL
)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_self_claims_month_slot
    ON self_claims(identity_key, month_bucket, slot_no)
    WHERE status <> 'revoked'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_self_claims_parent_once
    ON self_claims(identity_key, parent_task_id)
    WHERE status <> 'revoked'""",
    """CREATE TABLE IF NOT EXISTS lemma_citation_observations (
    citing_submission_id  TEXT NOT NULL,
    citing_identity_key   TEXT NOT NULL,
    target_module         TEXT NOT NULL,
    target_sha256         TEXT NOT NULL,
    target_identity_key   TEXT,
    evidence_level        TEXT NOT NULL CHECK (evidence_level IN ('manifest_rests_on', 'decl_used_constant')),
    observed_at           INTEGER NOT NULL,
    PRIMARY KEY (citing_submission_id, target_module, target_sha256, evidence_level),
    CHECK (target_identity_key IS NULL OR target_identity_key <> citing_identity_key)
)""",
    """CREATE INDEX IF NOT EXISTS idx_lemma_citations_target
    ON lemma_citation_observations(target_module, evidence_level)""",
)
OPEN_GOVERNANCE_DDL = ";\n".join(OPEN_GOVERNANCE_STATEMENTS) + ";\n"


DEFAULT_CONFIG: dict[str, Any] = {
    # All feature flags default conservatively to False so deployments must explicitly
    # opt in per phase (e.g., Phase 1 enables only enabled + bounties_enabled + citations_enabled).
    "enabled": False,
    "bounties_enabled": False,
    "community_routes_enabled": False,
    "thanks_enabled": False,
    "self_claims_enabled": False,
    "citations_enabled": False,
    # Governance tier thresholds (Ledger A official points; completely decoupled from scoring_tiers).
    "tier_t1_points": 1000,
    "tier_t2_points": 3000,
    "tier_t3_points": 10000,
    "tier_t4_points": 20000,
    # Wallet cold-start sync cap (D2).
    "initial_spendable_cap": 10000,
    # Bounty settings.
    "bounty_min_stake": 50,
    "bounty_pledge_min": 20,
    "bounty_max_open_base": 5,
    "bounty_max_open_t3": 10,
    "bounty_max_open_t4": 15,
    "bounty_publish_delay_sec": 600,
    "bounty_default_ttl_days": 14,
    "bounty_max_ttl_days": 30,
    "bounty_expire_fee_pct": 5,
    # Community route settings (dual-path admission).
    "community_route_max_active_per_owner": 2,
    "community_route_max_open_tasks": 30,
    "community_route_min_human_ratings": 10,
    "community_route_min_human_avg": 3.8,
    "community_route_cold_start_max_samples": 5,
    "t4_min_human_ratings": 20,
    "t4_min_human_avg": 4.0,
    # Thanks vouchers (Ledger C only).
    "thanks_milestone_step": 1000,
    "thanks_voucher_value": 15,
    "thanks_voucher_ttl_days": 90,
    "thanks_pair_cooldown_sec": 30 * 86400,
    # Self-claims (Phase 3 pilot: Ledger C only until explicit math-group promotion).
    "self_claim_milestone_step": 1000,
    "self_claim_starter_credit": 1,
    "self_claim_monthly_limit": 2,
    "self_claim_reputation_reward": 30,
    "self_claim_revoke_freeze_days": 60,
}

_ACTIVE_BOUNTY_STATUSES = ("lean_checking", "pending_open", "open")
_OPEN_BOUNTY_STATUSES = ("pending_open", "open")


def default_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONFIG)


def _store_error(code: str, message: str, *, status: int = 400, details: dict[str, Any] | None = None):
    from .store import StoreError
    return StoreError(code, message, status=status, details=details)


def conn_has_tables(db: Any) -> bool:
    placeholders = ",".join("?" for _ in OPEN_GOVERNANCE_TABLE_NAMES)
    rows = db.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
        OPEN_GOVERNANCE_TABLE_NAMES,
    ).fetchall()
    return len(rows) == len(OPEN_GOVERNANCE_TABLE_NAMES)


def _require_tables(db: Any) -> None:
    if not conn_has_tables(db):
        raise _store_error(
            "open_governance_unavailable",
            "open governance tables are not migrated on this database yet",
            status=503,
        )


def _has_settings_table(db: Any) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_plane_settings'"
    ).fetchone()
    return row is not None


def validate_config(raw: Any, *, base: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("open governance config must be a JSON object")
    unknown = sorted(set(raw.keys()) - set(DEFAULT_CONFIG.keys()) - {"tables_ready", "meta"})
    if unknown:
        raise ValueError(f"unknown open governance config keys: {', '.join(unknown)}")
    cfg = copy.deepcopy(base) if base is not None else default_config()
    for key in ("enabled", "bounties_enabled", "community_routes_enabled",
                "thanks_enabled", "self_claims_enabled", "citations_enabled"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key} must be a boolean")
            cfg[key] = raw[key]

    int_bounds: dict[str, tuple[int, int]] = {
        "tier_t1_points": (100, 100000),
        "tier_t2_points": (500, 200000),
        "tier_t3_points": (1000, 500000),
        "tier_t4_points": (2000, 1000000),
        "initial_spendable_cap": (0, 1000000),
        "bounty_min_stake": (50, 100000),
        "bounty_pledge_min": (20, 100000),
        "bounty_max_open_base": (1, 50),
        "bounty_max_open_t3": (1, 100),
        "bounty_max_open_t4": (1, 200),
        "bounty_publish_delay_sec": (0, 86400),
        "bounty_default_ttl_days": (1, 90),
        "bounty_max_ttl_days": (1, 180),
        "bounty_expire_fee_pct": (0, 25),
        "community_route_max_active_per_owner": (1, 20),
        "community_route_max_open_tasks": (1, 200),
        "community_route_min_human_ratings": (1, 200),
        "community_route_cold_start_max_samples": (1, 20),
        "t4_min_human_ratings": (1, 500),
        "thanks_milestone_step": (100, 100000),
        "thanks_voucher_value": (10, 20),
        "thanks_voucher_ttl_days": (7, 365),
        "thanks_pair_cooldown_sec": (60, 365 * 86400),
        "self_claim_milestone_step": (100, 100000),
        "self_claim_starter_credit": (0, 5),
        "self_claim_monthly_limit": (1, 2),
        "self_claim_reputation_reward": (0, 1000),
        "self_claim_revoke_freeze_days": (1, 365),
    }
    for key, (lo, hi) in int_bounds.items():
        if key in raw:
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
                raise ValueError(f"{key} must be an integer between {lo} and {hi}")
            cfg[key] = val

    for key in ("community_route_min_human_avg", "t4_min_human_avg"):
        if key in raw:
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not (1.0 <= float(val) <= 5.0):
                raise ValueError(f"{key} must be a number between 1.0 and 5.0")
            cfg[key] = round(float(val), 2)

    if not (cfg["tier_t1_points"] < cfg["tier_t2_points"] < cfg["tier_t3_points"] < cfg["tier_t4_points"]):
        raise ValueError("tier thresholds must be strictly increasing: t1 < t2 < t3 < t4")
    if cfg["bounty_default_ttl_days"] > cfg["bounty_max_ttl_days"]:
        raise ValueError("bounty_default_ttl_days cannot exceed bounty_max_ttl_days")
    if not (cfg["bounty_max_open_base"] <= cfg["bounty_max_open_t3"] <= cfg["bounty_max_open_t4"]):
        raise ValueError("bounty_max_open thresholds must satisfy base <= t3 <= t4")
    return cfg


def get_config_on_conn(db: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    meta = {"source": "default", "updated_by": "", "updated_at": 0, "note": ""}
    if not _has_settings_table(db):
        return default_config(), meta
    row = db.execute(
        "SELECT value_json, note, updated_by, updated_at FROM control_plane_settings WHERE key = ?",
        (policy.OPEN_GOVERNANCE_SETTING_KEY,),
    ).fetchone()
    if not row:
        return default_config(), meta
    try:
        parsed = json.loads(str(row["value_json"]))
        cfg = validate_config(parsed)
    except Exception:
        return default_config(), meta
    meta = {
        "source": "database",
        "updated_by": str(row["updated_by"] or ""),
        "updated_at": int(row["updated_at"] or 0),
        "note": str(row["note"] or ""),
    }
    return cfg, meta


def get_settings(store: Any, *, include_admin_meta: bool = False) -> dict[str, Any]:
    with store._read_core(short=True) as db:
        cfg, meta = get_config_on_conn(db)
        migrated = conn_has_tables(db)
    out = dict(cfg)
    out["tables_ready"] = migrated
    if include_admin_meta:
        out["meta"] = meta
    return out


def save_settings(store: Any, raw_config: Any, *, actor_handle: str, note: str = "") -> dict[str, Any]:
    """Merge a partial or full open_governance config update onto currently persisted settings."""
    if not isinstance(raw_config, dict):
        raise _store_error("invalid_open_governance_config", "open governance config must be a JSON object", status=400)
    clean_note = str(note or "").strip()[:500]
    now = int(time.time())
    with store._tx():
        if not _has_settings_table(store._conn):
            raise _store_error(
                "open_governance_unavailable",
                "control_plane_settings table requires migration",
                status=503,
            )
        current_cfg, _ = get_config_on_conn(store._conn)
        try:
            cfg = validate_config(raw_config, base=current_cfg)
        except ValueError as exc:
            raise _store_error("invalid_open_governance_config", str(exc), status=400) from exc
        store._conn.execute(
            """
            INSERT INTO control_plane_settings(key, value_json, note, updated_by, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                note       = excluded.note,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (
                policy.OPEN_GOVERNANCE_SETTING_KEY,
                json.dumps(cfg, ensure_ascii=False, separators=(",", ":")),
                clean_note,
                actor_handle,
                now,
            ),
        )
        store._audit_locked("open_governance.settings.update", actor_handle, policy.OPEN_GOVERNANCE_SETTING_KEY, {
            "enabled": cfg["enabled"],
            "bounties_enabled": cfg["bounties_enabled"],
            "community_routes_enabled": cfg["community_routes_enabled"],
            "thanks_enabled": cfg["thanks_enabled"],
            "self_claims_enabled": cfg["self_claims_enabled"],
            "citations_enabled": cfg["citations_enabled"],
            "note": clean_note,
        })
    return get_settings(store, include_admin_meta=True)


def _require_feature_enabled(cfg: dict[str, Any], flag: str | None = None) -> None:
    if not cfg.get("enabled"):
        raise _store_error("open_governance_disabled", "open governance pilot is currently disabled", status=503)
    if flag and not cfg.get(flag):
        raise _store_error(f"{flag}_disabled", f"{flag} is currently disabled", status=503)


def evaluate_governance_tier(cfg: dict[str, Any], official_points: int) -> dict[str, Any]:
    """Compute T0-T4 governance tier strictly from Ledger A official_points.

    Completely decoupled from scoring_tiers (L1-L4).
    """
    pts = max(0, int(official_points))
    if pts >= int(cfg["tier_t4_points"]):
        return {"code": "T4", "label": "负责人", "max_open_bounties": int(cfg["bounty_max_open_t4"])}
    if pts >= int(cfg["tier_t3_points"]):
        return {"code": "T3", "label": "骨干", "max_open_bounties": int(cfg["bounty_max_open_t3"])}
    if pts >= int(cfg["tier_t2_points"]):
        return {"code": "T2", "label": "进阶", "max_open_bounties": int(cfg["bounty_max_open_base"])}
    if pts >= int(cfg["tier_t1_points"]):
        return {"code": "T1", "label": "活跃", "max_open_bounties": 0}
    return {"code": "T0", "label": "见习", "max_open_bounties": 0}


def _table_exists(db: Any, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() is not None


def _parse_github_uid_from_key(identity_key: str) -> int | None:
    if identity_key.startswith("github:"):
        tail = identity_key[7:]
        if tail.isdigit() and int(tail) > 0:
            return int(tail)
    return None


def resolve_canonical_identity_on_conn(
    conn: Any,
    *,
    identity_key: str = "",
    handle: str = "",
    github_uid: int | None = None,
    actor_id: int | None = None,
) -> tuple[str, str, int | None]:
    """Unify Bearer (actor:<id>), CLI/Web (github:<uid>), and handle identities onto ONE wallet key."""
    raw_key = str(identity_key or "").strip()
    clean_handle = str(handle or "").strip()
    uid = int(github_uid) if isinstance(github_uid, int) and not isinstance(github_uid, bool) and github_uid > 0 else None
    if uid is None:
        uid = _parse_github_uid_from_key(raw_key)

    # 1. Recover github_uid from links table if available and not yet known.
    if uid is None and clean_handle and _table_exists(conn, "links"):
        link = conn.execute(
            "SELECT github_id, handle FROM links WHERE lower(handle) = ? LIMIT 1",
            (clean_handle.lower(),),
        ).fetchone()
        if link and link["github_id"]:
            uid = int(link["github_id"])
            if not clean_handle:
                clean_handle = str(link["handle"] or "")

    # 2. Reuse existing wallet if this github_uid or handle already has one (prevents dual wallets).
    if uid is not None:
        w = conn.execute(
            "SELECT identity_key, handle, github_uid FROM point_wallets WHERE github_uid = ? LIMIT 1",
            (uid,),
        ).fetchone()
        if w is not None:
            return str(w["identity_key"]), clean_handle or str(w["handle"] or ""), uid
        if clean_handle:
            w = conn.execute(
                """
                SELECT identity_key, handle, github_uid FROM point_wallets
                WHERE lower(handle) = ? AND (github_uid IS NULL OR github_uid = ?)
                ORDER BY CASE WHEN identity_key LIKE 'github:%' THEN 0 ELSE 1 END, created_at ASC
                LIMIT 1
                """,
                (clean_handle.lower(), uid),
            ).fetchone()
            if w is not None:
                return str(w["identity_key"]), clean_handle or str(w["handle"] or ""), uid
        return f"github:{uid}", clean_handle, uid

    if clean_handle:
        w = conn.execute(
            """
            SELECT identity_key, handle, github_uid FROM point_wallets
            WHERE lower(handle) = ?
            ORDER BY CASE WHEN identity_key LIKE 'github:%' THEN 0 ELSE 1 END, created_at ASC
            LIMIT 1
            """,
            (clean_handle.lower(),),
        ).fetchone()
        if w is not None:
            w_uid = int(w["github_uid"]) if w["github_uid"] is not None else None
            return str(w["identity_key"]), clean_handle or str(w["handle"] or ""), w_uid

    if raw_key:
        w = conn.execute(
            "SELECT identity_key, handle, github_uid FROM point_wallets WHERE identity_key = ?",
            (raw_key,),
        ).fetchone()
        if w is not None:
            w_uid = int(w["github_uid"]) if w["github_uid"] is not None else None
            return str(w["identity_key"]), clean_handle or str(w["handle"] or ""), w_uid

    if clean_handle:
        return f"handle:{clean_handle.lower()}", clean_handle, None
    if raw_key:
        return raw_key, clean_handle, None
    if isinstance(actor_id, int) and actor_id > 0:
        return f"actor:{actor_id}", clean_handle, None
    raise _store_error("auth_required", "authenticated contributor identity required", status=401)


def resolve_caller_identity_key(store: Any, ident: dict[str, Any]) -> str:
    """Resolve authenticated caller's canonical wallet identity_key using a short read."""
    with store._read_core(short=True) as db:
        if not conn_has_tables(db):
            return str(ident.get("identity_key") or "")
        canon_key, _, _ = resolve_canonical_identity_on_conn(
            db,
            identity_key=str(ident.get("identity_key") or ""),
            handle=str(ident.get("handle") or ""),
            github_uid=ident.get("github_uid"),
            actor_id=ident.get("actor_id"),
        )
        return canon_key


def _ensure_actor_id_locked(conn: Any, *, handle: str, actor_id: int | None, now: int) -> int:
    if isinstance(actor_id, int) and not isinstance(actor_id, bool) and actor_id > 0:
        row = conn.execute("SELECT id FROM actors WHERE id = ?", (actor_id,)).fetchone()
        if row is not None:
            return int(row["id"])
    clean = str(handle or "").strip()[:64] or "contributor"
    row = conn.execute("SELECT id FROM actors WHERE lower(handle) = ?", (clean.lower(),)).fetchone()
    if row is not None:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO actors(handle, display_name, created_at) VALUES(?, ?, ?)",
        (clean, clean, now),
    )
    if cur.lastrowid:
        return int(cur.lastrowid)
    created = conn.execute("SELECT id FROM actors WHERE lower(handle) = ?", (clean.lower(),)).fetchone()
    return int(created["id"]) if created is not None else 0


def _compute_official_points_on_conn(store: Any, db: Any, *, handle: str, github_uid: int | None) -> int:
    cp_pts = store._cp_contributor_points_on_conn(db, handle)
    desk_pts = 0
    if store.contributor_points_fn is not None:
        try:
            desk_pts = max(0, int(store.contributor_points_fn(handle, github_uid) or 0))
        except Exception:
            desk_pts = 0
    return max(0, max(cp_pts, desk_pts))


def _has_active_governance_strike_locked(db: Any, identity_key: str, handle: str, now: int) -> bool:
    """Return True if actor has revoked (unrestored) hard-flag permissions or active self-claim freeze."""
    norm_handle = str(handle or "").strip().lower()
    row = db.execute(
        """
        SELECT 1 FROM point_wallets
        WHERE self_claim_frozen_until > ?
          AND (identity_key = ? OR (? <> '' AND lower(handle) = ?))
        LIMIT 1
        """,
        (now, identity_key, norm_handle, norm_handle),
    ).fetchone()
    if row is not None:
        return True
    if _table_exists(db, "actor_hard_flag_permissions"):
        hf = db.execute(
            """
            SELECT 1 FROM actor_hard_flag_permissions
            WHERE can_flag = 0
              AND (identity_key = ? OR (? <> '' AND lower(handle) = ?))
            LIMIT 1
            """,
            (identity_key, norm_handle, norm_handle),
        ).fetchone()
        if hf is not None:
            return True
    return False


def _human_author_rating_stats_on_conn(db: Any, handle: str, *, identity_key: str = "") -> dict[str, Any]:
    """Aggregate ONLY non-self rater_type='human' non-deleted task_ratings on tasks authored by handle."""
    norm = str(handle or "").strip().lower()
    if not norm:
        return {"human_count": 0, "human_avg": 0.0, "human_avg_x100": 0}
    if not _table_exists(db, "task_ratings"):
        return {"human_count": 0, "human_avg": 0.0, "human_avg_x100": 0}
    row = db.execute(
        """
        SELECT COUNT(*) AS cnt, COALESCE(SUM(tr.stars), 0) AS star_sum
        FROM task_ratings tr
        JOIN tasks t ON tr.task_id = t.id
        WHERE tr.deleted_at IS NULL
          AND tr.rater_type = 'human'
          AND lower(t.author_handle) = ?
          AND lower(tr.author_handle) <> lower(t.author_handle)
          AND (? = '' OR tr.identity_key <> ?)
        """,
        (norm, identity_key, identity_key),
    ).fetchone()
    cnt = int(row["cnt"] or 0) if row else 0
    star_sum = int(row["star_sum"] or 0) if row else 0
    avg_x100 = (star_sum * 100) // cnt if cnt > 0 else 0
    return {
        "human_count": cnt,
        "human_avg": round(star_sum / cnt, 2) if cnt > 0 else 0.0,
        "human_avg_x100": avg_x100,
    }


def _append_ledger_locked(
    conn: Any,
    *,
    business_event_id: str,
    entry_leg: str,
    identity_key: str,
    handle: str,
    ledger_type: str,
    delta: int,
    reason: str,
    ref_type: str,
    ref_id: str,
    idempotency_key: str,
    now: int,
    reversal_of_event_id: str = "",
) -> str:
    if delta == 0:
        raise ValueError("ledger delta must be non-zero")
    if not idempotency_key or not idempotency_key.strip():
        raise _store_error("idempotency_key_required", "idempotency_key is required for ledger writes", status=400)
    led_id = "led_" + secrets.token_hex(12)
    conn.execute(
        """
        INSERT INTO point_ledger(
            id, business_event_id, entry_leg, identity_key, handle, ledger_type,
            delta, reason, ref_type, ref_id, reversal_of_event_id, idempotency_key, created_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            led_id,
            business_event_id,
            entry_leg,
            identity_key,
            handle,
            ledger_type,
            int(delta),
            reason,
            ref_type,
            ref_id,
            reversal_of_event_id,
            idempotency_key.strip(),
            int(now),
        ),
    )
    return led_id


def _promoted_self_claim_official_pts_on_conn(
    db: Any,
    *,
    handle: str,
    identity_key: str = "",
) -> int:
    """Sum official bonus points from currently promoted self-claims.

    RFC v1.1 §634: one-time math-group promotion awards official points ONLY — they MUST NOT
    derive new thanks vouchers, spendable balance, or self-claim credits.
    """
    if not _table_exists(db, "self_claims"):
        return 0
    norm = str(handle or "").strip().lower()
    row = db.execute(
        """
        SELECT COALESCE(SUM(promotion_official_pts), 0) AS pts
        FROM self_claims
        WHERE status = 'promoted' AND promotion_official_pts > 0
          AND (identity_key = ? OR (? <> '' AND lower(handle) = ?))
        """,
        (identity_key, norm, norm),
    ).fetchone()
    return max(0, int(row["pts"] or 0)) if row else 0


def _wallet_needs_sync(
    db: Any,
    row: Any,
    *,
    organic_official_pts: int,
    handle: str,
    github_uid: int | None,
    cfg: dict[str, Any],
) -> bool:
    if row is None:
        return True
    v_step = max(100, int(cfg["thanks_milestone_step"]))
    sc_step = max(100, int(cfg["self_claim_milestone_step"]))
    t1_pts = int(cfg["tier_t1_points"])
    prev_synced = int(row["synced_official_pts"])
    if organic_official_pts > prev_synced:
        return True
    if (organic_official_pts // v_step) > int(row["voucher_milestone_bucket"]):
        return True
    if (organic_official_pts // sc_step) > int(row["self_claim_milestone_bucket"]):
        return True
    if cfg.get("self_claims_enabled") and organic_official_pts >= t1_pts:
        if prev_synced < t1_pts:
            return True
        starter = int(cfg["self_claim_starter_credit"])
        if starter > 0 and int(row["self_claim_credits"]) == 0:
            has_any_claim = db.execute(
                "SELECT 1 FROM self_claims WHERE identity_key = ? LIMIT 1",
                (row["identity_key"],),
            ).fetchone()
            if has_any_claim is None:
                return True
    if handle and str(row["handle"] or "") != handle:
        return True
    if github_uid is not None and row["github_uid"] is None:
        return True
    return False


def sync_wallet_locked(
    store: Any,
    *,
    identity_key: str,
    handle: str,
    github_uid: int | None,
    cfg: dict[str, Any],
    now: int,
) -> dict[str, Any]:
    """Ensure wallet exists and monotonically sync organic Ledger A points -> Ledger B + vouchers/credits.

    Never mutates Ledger A. Uses organic_official_pts (= official_pts - promoted_self_claim_pts)
    so one-time self-claim promotions NEVER mint vouchers, spendable balance, or self-claim credits.
    """
    conn = store._conn
    official_pts = max(0, int(store._get_contributor_total_points_locked(handle=handle, github_uid=github_uid)))
    promoted_sc_pts = _promoted_self_claim_official_pts_on_conn(conn, handle=handle, identity_key=identity_key)
    organic_pts = max(0, official_pts - promoted_sc_pts)
    v_step = max(100, int(cfg["thanks_milestone_step"]))
    sc_step = max(100, int(cfg["self_claim_milestone_step"]))
    t1_pts = int(cfg["tier_t1_points"])
    thanks_on = bool(cfg.get("thanks_enabled"))
    self_claims_on = bool(cfg.get("self_claims_enabled"))

    row = conn.execute("SELECT * FROM point_wallets WHERE identity_key = ?", (identity_key,)).fetchone()
    if row is None:
        init_cap = int(cfg["initial_spendable_cap"])
        init_spendable = min(organic_pts, init_cap)
        init_v_bucket = organic_pts // v_step
        init_sc_bucket = organic_pts // sc_step
        starter_credits = int(cfg["self_claim_starter_credit"]) if (self_claims_on and organic_pts >= t1_pts) else 0
        conn.execute(
            """
            INSERT INTO point_wallets(
                identity_key, handle, github_uid, spendable_balance, escrow_locked,
                bounty_earned_total, reputation_thanks, reputation_self_claim,
                synced_official_pts, voucher_milestone_bucket, self_claim_milestone_bucket,
                self_claim_credits, self_claim_frozen_until, max_open_bounties_override,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?, 0, NULL, ?, ?)
            """,
            (
                identity_key, handle, github_uid, init_spendable,
                organic_pts, init_v_bucket, init_sc_bucket, starter_credits, now, now,
            ),
        )
        if init_spendable > 0:
            ev = f"wallet:init:{identity_key}"
            _append_ledger_locked(
                conn,
                business_event_id=ev,
                entry_leg="spendable_init",
                identity_key=identity_key,
                handle=handle,
                ledger_type="spendable",
                delta=init_spendable,
                reason="official_initial_sync",
                ref_type="wallet",
                ref_id=identity_key,
                idempotency_key=ev,
                now=now,
            )
    else:
        prev_synced = int(row["synced_official_pts"])
        prev_v_bucket = int(row["voucher_milestone_bucket"])
        prev_sc_bucket = int(row["self_claim_milestone_bucket"])
        delta_official = max(0, organic_pts - prev_synced)

        new_v_bucket = organic_pts // v_step
        new_sc_bucket = organic_pts // sc_step
        add_sc_credits = 0
        if self_claims_on and organic_pts >= t1_pts:
            bucket_gain = max(0, new_sc_bucket - prev_sc_bucket)
            starter = int(cfg["self_claim_starter_credit"])
            if prev_synced < t1_pts:
                add_sc_credits = max(starter, bucket_gain)
            else:
                add_sc_credits = bucket_gain
                if add_sc_credits == 0 and starter > 0 and int(row["self_claim_credits"]) == 0:
                    has_any_claim = conn.execute(
                        "SELECT 1 FROM self_claims WHERE identity_key = ? LIMIT 1",
                        (identity_key,),
                    ).fetchone()
                    if has_any_claim is None:
                        add_sc_credits = starter

        needs_row_update = (
            delta_official > 0
            or add_sc_credits > 0
            or new_v_bucket > prev_v_bucket
            or new_sc_bucket > prev_sc_bucket
            or (handle and str(row["handle"] or "") != handle)
            or (github_uid is not None and row["github_uid"] is None)
        )
        if needs_row_update:
            conn.execute(
                """
                UPDATE point_wallets
                SET handle = CASE WHEN ? <> '' THEN ? ELSE handle END,
                    github_uid = COALESCE(?, github_uid),
                    spendable_balance = spendable_balance + ?,
                    synced_official_pts = CASE WHEN ? > synced_official_pts THEN ? ELSE synced_official_pts END,
                    voucher_milestone_bucket = CASE WHEN ? > voucher_milestone_bucket THEN ? ELSE voucher_milestone_bucket END,
                    self_claim_milestone_bucket = CASE WHEN ? > self_claim_milestone_bucket THEN ? ELSE self_claim_milestone_bucket END,
                    self_claim_credits = self_claim_credits + ?,
                    updated_at = ?
                WHERE identity_key = ?
                """,
                (
                    handle, handle, github_uid, delta_official,
                    organic_pts, organic_pts,
                    new_v_bucket, new_v_bucket,
                    new_sc_bucket, new_sc_bucket,
                    add_sc_credits, now, identity_key,
                ),
            )
            if delta_official > 0:
                ev = f"wallet:sync:{identity_key}:{prev_synced}:{organic_pts}"
                _append_ledger_locked(
                    conn,
                    business_event_id=ev,
                    entry_leg="spendable_sync",
                    identity_key=identity_key,
                    handle=handle,
                    ledger_type="spendable",
                    delta=delta_official,
                    reason="official_sync",
                    ref_type="wallet",
                    ref_id=identity_key,
                    idempotency_key=ev,
                    now=now,
                )
        # Mint vouchers ONLY when thanks_enabled is active and organic official points cross a new milestone.
        if thanks_on and organic_pts >= t1_pts and new_v_bucket > prev_v_bucket:
            ttl_sec = int(cfg["thanks_voucher_ttl_days"]) * 86400
            face_value = int(cfg["thanks_voucher_value"])
            for bucket in range(prev_v_bucket + 1, new_v_bucket + 1):
                if bucket < 1:
                    continue
                vid = "vch_" + secrets.token_hex(10)
                conn.execute(
                    """
                    INSERT INTO thanks_vouchers(
                        voucher_id, owner_identity_key, owner_handle, face_value,
                        milestone_bucket, status, expires_at, spent_at, created_at
                    ) VALUES(?, ?, ?, ?, ?, 'available', ?, NULL, ?)
                    ON CONFLICT(owner_identity_key, milestone_bucket) DO NOTHING
                    """,
                    (vid, identity_key, handle, face_value, bucket, now + ttl_sec, now),
                )

    wallet_row = conn.execute("SELECT * FROM point_wallets WHERE identity_key = ?", (identity_key,)).fetchone()
    return {**dict(wallet_row), "official_points": official_pts, "organic_official_points": organic_pts}


def _build_wallet_snapshot_on_conn(
    db: Any,
    *,
    w: dict[str, Any],
    identity_key: str,
    handle: str,
    official_pts: int,
    cfg: dict[str, Any],
    now: int,
) -> dict[str, Any]:
    gov_tier = evaluate_governance_tier(cfg, official_pts)
    st_cfg, _ = scoring_tiers.get_config_on_conn(db)
    st_preview_300 = scoring_tiers.evaluate(st_cfg, user_points=official_pts, task_raw_points=300, kind="prove")

    override = w.get("max_open_bounties_override")
    effective_max_bounties = int(override) if override is not None else int(gov_tier["max_open_bounties"])
    open_bounties = int(db.execute(
        "SELECT COUNT(*) FROM bounties WHERE creator_identity_key = ? AND status IN ('lean_checking','pending_open','open')",
        (identity_key,),
    ).fetchone()[0])
    avail_vouchers = int(db.execute(
        "SELECT COUNT(*) FROM thanks_vouchers WHERE owner_identity_key = ? AND status = 'available' AND expires_at > ?",
        (identity_key, now),
    ).fetchone()[0])
    month_bucket = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).strftime("%Y-%m")
    month_claims_used = int(db.execute(
        "SELECT COUNT(*) FROM self_claims WHERE identity_key = ? AND month_bucket = ? AND status <> 'revoked'",
        (identity_key, month_bucket),
    ).fetchone()[0])
    human_ratings = _human_author_rating_stats_on_conn(db, handle, identity_key=identity_key)
    has_strike = _has_active_governance_strike_locked(db, identity_key, handle, now)

    return {
        "identity_key": identity_key,
        "handle": handle,
        "ledgers": {
            "official_points": official_pts,
            "spendable_balance": int(w["spendable_balance"]),
            "escrow_locked": int(w["escrow_locked"]),
            "bounty_earned_total": int(w["bounty_earned_total"]),
            "reputation_thanks": int(w["reputation_thanks"]),
            "reputation_self_claim": int(w["reputation_self_claim"]),
        },
        "governance_tier": gov_tier,
        "scoring_tier_independent_preview_300": st_preview_300,
        "bounties": {
            "open_count": open_bounties,
            "max_open": effective_max_bounties,
            "override": override,
        },
        "thanks": {
            "available_vouchers": avail_vouchers,
        },
        "self_claims": {
            "credits": int(w["self_claim_credits"]),
            "month_bucket": month_bucket,
            "month_used": month_claims_used,
            "month_limit": int(cfg["self_claim_monthly_limit"]),
            "frozen_until": int(w["self_claim_frozen_until"]),
        },
        "human_author_ratings": human_ratings,
        "has_active_strike": has_strike,
        "enabled": bool(cfg["enabled"]),
    }


def get_wallet_snapshot(store: Any, ident: dict[str, Any]) -> dict[str, Any]:
    now = int(time.time())
    raw_key = str(ident.get("identity_key") or "")
    raw_handle = str(ident.get("handle") or "")
    raw_uid = ident.get("github_uid")
    raw_actor_id = ident.get("actor_id")

    # Fast read-only path: when disabled, NEVER create wallets, ledger entries, or vouchers.
    with store._read_core(short=True) as db:
        _require_tables(db)
        cfg, _ = get_config_on_conn(db)
        _require_feature_enabled(cfg)
        canon_key, canon_handle, canon_uid = resolve_canonical_identity_on_conn(
            db, identity_key=raw_key, handle=raw_handle, github_uid=raw_uid, actor_id=raw_actor_id
        )
        official_pts = _compute_official_points_on_conn(store, db, handle=canon_handle, github_uid=canon_uid)
        promoted_sc_pts = _promoted_self_claim_official_pts_on_conn(db, handle=canon_handle, identity_key=canon_key)
        organic_pts = max(0, official_pts - promoted_sc_pts)
        row = db.execute("SELECT * FROM point_wallets WHERE identity_key = ?", (canon_key,)).fetchone()
        if not _wallet_needs_sync(
            db, row, organic_official_pts=organic_pts, handle=canon_handle, github_uid=canon_uid, cfg=cfg
        ):
            return _build_wallet_snapshot_on_conn(
                db, w=dict(row), identity_key=canon_key, handle=canon_handle, official_pts=official_pts, cfg=cfg, now=now
            )

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg)
        canon_key, canon_handle, canon_uid = resolve_canonical_identity_on_conn(
            store._conn, identity_key=raw_key, handle=raw_handle, github_uid=raw_uid, actor_id=raw_actor_id
        )
        w = sync_wallet_locked(
            store, identity_key=canon_key, handle=canon_handle, github_uid=canon_uid, cfg=cfg, now=now
        )
        return _build_wallet_snapshot_on_conn(
            store._conn,
            w=w,
            identity_key=canon_key,
            handle=canon_handle,
            official_pts=int(w["official_points"]),
            cfg=cfg,
            now=now,
        )


# ---------------------------------------------------------------------------
# Subsystem 1: Community Research Bounty Market
# ---------------------------------------------------------------------------

def _public_bounty(row: Any) -> dict[str, Any]:
    out = dict(row)
    out.pop("creator_identity_key", None)
    out.pop("winner_identity_key", None)
    return out


def _public_pledge(row: Any) -> dict[str, Any]:
    out = dict(row)
    out.pop("identity_key", None)
    out.pop("idempotency_key", None)
    return out


def _bounty_replay_matches_locked(
    conn: Any,
    *,
    existing_bounty: Any,
    existing_amount: int,
    desk: str,
    stake: int,
    eff_ttl: int,
    task_spec: dict[str, Any],
) -> bool:
    """Compare full canonical bounty request parameters against an existing bounty on Idempotency-Key replay."""
    if int(existing_amount) != int(stake):
        return False
    if str(existing_bounty["desk"]) != str(desk):
        return False
    stored_ttl = max(1, round((int(existing_bounty["expires_at"]) - int(existing_bounty["created_at"])) / 86400))
    if stored_ttl != int(eff_ttl):
        return False

    req_route = str(task_spec.get("route_id") or "default").strip() or "default"
    stored_route = str(existing_bounty["route_id"] or "default").strip() or "default"
    if req_route != stored_route:
        return False

    # Inspect canonical stored task specification from tasks (if published) or pending_task_drafts.
    stored_task: dict[str, Any] | None = None
    if existing_bounty["task_id"]:
        trow = conn.execute(
            "SELECT id, module, file, route_id, statement_sha256, imports_json FROM tasks WHERE id = ?",
            (existing_bounty["task_id"],),
        ).fetchone()
        if trow is not None:
            stored_task = {
                "id": str(trow["id"]),
                "module": str(trow["module"]),
                "file": str(trow["file"]),
                "statement_sha256": str(trow["statement_sha256"]),
                "imports": sorted(str(x).strip() for x in json.loads(trow["imports_json"] or "[]") if str(x).strip()),
            }
    if stored_task is None and existing_bounty["draft_job_id"]:
        drow = conn.execute(
            "SELECT tasks_json FROM pending_task_drafts WHERE job_id = ?",
            (existing_bounty["draft_job_id"],),
        ).fetchone()
        if drow is not None:
            try:
                items = json.loads(drow["tasks_json"] or "[]")
                if items and isinstance(items[0], dict):
                    it = items[0]
                    st_sha = str(it.get("statement_sha256") or "")
                    if not st_sha and it.get("statement"):
                        st_sha = policy.sha256_text(policy.normalize_statement(str(it["statement"])))
                    stored_task = {
                        "id": str(it.get("id") or ""),
                        "module": str(it.get("module") or ""),
                        "file": str(it.get("file") or ""),
                        "statement_sha256": st_sha,
                        "imports": sorted(str(x).strip() for x in (it.get("imports") or []) if str(x).strip()),
                    }
            except Exception:
                stored_task = None

    if stored_task is None:
        return False

    req_id = str(task_spec.get("id") or "").strip()
    if req_id and req_id != stored_task["id"]:
        return False
    req_mod = str(task_spec.get("module") or "").strip()
    if req_mod and req_mod != stored_task["module"]:
        return False
    req_file = str(task_spec.get("file") or "").strip().lstrip("/")
    stored_file = stored_task["file"].strip().lstrip("/")
    if req_file and req_file.removeprefix("lean/") != stored_file.removeprefix("lean/"):
        return False

    req_stmt_raw = str(task_spec.get("statement") or "")
    req_stmt_sha = policy.sha256_text(policy.normalize_statement(req_stmt_raw)) if req_stmt_raw.strip() else ""
    if req_stmt_sha != stored_task["statement_sha256"]:
        return False

    raw_imports = task_spec.get("imports")
    req_imports = sorted(str(x).strip() for x in raw_imports if str(x).strip()) if isinstance(raw_imports, list) else []
    if req_imports != stored_task["imports"]:
        return False
    return True


def create_bounty(
    store: Any,
    *,
    ident: dict[str, Any],
    desk: str,
    task_spec: dict[str, Any],
    stake: int,
    ttl_days: int | None = None,
    idempotency_key: str,
    skip_lean_check: bool = False,
) -> dict[str, Any]:
    """Create a bounty task backed by Ledger B escrow and CI v4 check_statement."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _store_error("idempotency_key_required", "Idempotency-Key header or field is required", status=400)
    idem = idempotency_key.strip()[:128]
    if isinstance(stake, bool) or not isinstance(stake, int):
        raise _store_error("invalid_stake", "stake must be an integer", status=400)
    if ttl_days is not None and (isinstance(ttl_days, bool) or not isinstance(ttl_days, int)):
        raise _store_error("invalid_ttl", "ttl_days must be an integer", status=400)
    if not isinstance(task_spec, dict):
        raise _store_error("invalid_bounty_task", "task specification must be a JSON object", status=400)

    now = int(time.time())
    raw_key = str(ident.get("identity_key") or "")
    raw_handle = str(ident.get("handle") or "").strip()
    raw_uid = ident.get("github_uid")
    raw_actor_id = ident.get("actor_id")
    is_admin = "admin" in (ident.get("scopes") or ())
    if skip_lean_check and not is_admin:
        raise _store_error("forbidden", "skip_lean_check requires admin scope", status=403)

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg, "bounties_enabled")

        identity_key, handle, github_uid = resolve_canonical_identity_on_conn(
            store._conn,
            identity_key=raw_key,
            handle=raw_handle,
            github_uid=raw_uid,
            actor_id=raw_actor_id,
        )
        scoped_idem = f"create:{identity_key}:{idem}"

        eff_ttl = int(cfg["bounty_default_ttl_days"]) if ttl_days is None else int(ttl_days)

        # Idempotent replay check before mutating anything (compare full canonical request payload).
        existing_pledge = store._conn.execute(
            "SELECT bounty_id, amount FROM bounty_pledges WHERE idempotency_key = ?",
            (scoped_idem,),
        ).fetchone()
        if existing_pledge is not None:
            row = store._conn.execute("SELECT * FROM bounties WHERE id = ?", (existing_pledge["bounty_id"],)).fetchone()
            if row is None or not _bounty_replay_matches_locked(
                store._conn,
                existing_bounty=row,
                existing_amount=int(existing_pledge["amount"]),
                desk=desk,
                stake=stake,
                eff_ttl=eff_ttl,
                task_spec=task_spec,
            ):
                raise _store_error(
                    "idempotency_key_conflict",
                    "idempotency_key was already used with different bounty parameters",
                    status=409,
                )
            return {"bounty": dict(row), "idempotent_replay": True}

        desk_row = store._conn.execute("SELECT slug, visibility FROM desks WHERE slug = ?", (desk,)).fetchone()
        if not desk_row or str(desk_row["visibility"] or "public") != "public":
            raise _store_error("desk_not_found", f"public desk {desk!r} not found", status=404)

        w = sync_wallet_locked(store, identity_key=identity_key, handle=handle, github_uid=github_uid, cfg=cfg, now=now)
        official_pts = int(w["official_points"])
        gov_tier = evaluate_governance_tier(cfg, official_pts)
        if official_pts < int(cfg["tier_t2_points"]):
            raise _store_error(
                "tier_too_low",
                f"creating bounties requires at least {cfg['tier_t2_points']} official points (T2)",
                status=403,
            )
        if _has_active_governance_strike_locked(store._conn, identity_key, handle, now):
            raise _store_error("governance_restricted", "account has active moderation/strike restriction", status=403)

        min_stake = int(cfg["bounty_min_stake"])
        if stake < min_stake:
            raise _store_error("stake_too_low", f"minimum bounty stake is {min_stake}", status=400)

        override = w.get("max_open_bounties_override")
        max_open = int(override) if override is not None else int(gov_tier["max_open_bounties"])
        open_cnt = int(store._conn.execute(
            "SELECT COUNT(*) FROM bounties WHERE creator_identity_key = ? AND status IN ('lean_checking','pending_open','open')",
            (identity_key,),
        ).fetchone()[0])
        if open_cnt >= max_open:
            raise _store_error("bounty_open_limit_reached", f"max concurrent open bounties ({max_open}) reached", status=409)

        if int(w["spendable_balance"]) < stake:
            raise _store_error("insufficient_spendable_balance", "insufficient Ledger B spendable balance", status=409)

        if not (1 <= eff_ttl <= int(cfg["bounty_max_ttl_days"])):
            raise _store_error("invalid_ttl", f"ttl_days must be between 1 and {cfg['bounty_max_ttl_days']}", status=400)

        # Pass valid points_base=1 through batch validator; bounty tasks are always public and settle 0 Ledger A points.
        item = copy.deepcopy(task_spec)
        item["points_base"] = 1
        item["visibility"] = "public"
        meta = dict(item.get("metadata") or {})
        meta["open_governance_kind"] = "bounty"
        meta["bounty_creator"] = handle
        item["metadata"] = meta

        prepared = store._validate_task_batch_locked(desk, [item], is_admin=False)
        if len(prepared) != 1:
            raise _store_error("invalid_bounty_task", "bounty must contain exactly one task", status=400)

        bounty_id = "bnt_" + secrets.token_hex(12)
        pledge_id = "plg_" + secrets.token_hex(12)
        prepared[0].setdefault("metadata", {})["bounty_id"] = bounty_id
        delay_sec = int(cfg["bounty_publish_delay_sec"])
        expires_at = now + eff_ttl * 86400

        # Atomic debit from spendable -> escrow_locked.
        cur = store._conn.execute(
            """
            UPDATE point_wallets
            SET spendable_balance = spendable_balance - ?,
                escrow_locked = escrow_locked + ?,
                updated_at = ?
            WHERE identity_key = ? AND spendable_balance >= ?
            """,
            (stake, stake, now, identity_key, stake),
        )
        if cur.rowcount != 1:
            raise _store_error("insufficient_spendable_balance", "insufficient Ledger B spendable balance", status=409)

        ev = f"bounty:create:{bounty_id}"
        _append_ledger_locked(
            store._conn,
            business_event_id=ev,
            entry_leg="spendable_debit",
            identity_key=identity_key,
            handle=handle,
            ledger_type="spendable",
            delta=-stake,
            reason="bounty_lock",
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{scoped_idem}:debit",
            now=now,
        )
        _append_ledger_locked(
            store._conn,
            business_event_id=ev,
            entry_leg="escrow_credit",
            identity_key=identity_key,
            handle=handle,
            ledger_type="escrow",
            delta=stake,
            reason="bounty_lock",
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{scoped_idem}:escrow",
            now=now,
        )

        task_id: str | None = None
        draft_job_id: str | None = None
        status = "lean_checking"
        opens_at: int | None = None
        ci_backend = store.current_dispatch_mode()

        if skip_lean_check:
            created = store._insert_validated_tasks_locked(
                desk, prepared, author_handle=handle, origin="bounty", lean_checked_at=now
            )
            task_id = str(created[0]["id"])
            store._conn.execute(
                "UPDATE tasks SET points_base = 0, visibility = 'public', updated_at = ? WHERE id = ?",
                (now, task_id),
            )
            opens_at = now + delay_sec
            status = "pending_open" if delay_sec > 0 else "open"
        else:
            draft_job_id = "job_" + secrets.token_hex(12)
            actor_id = _ensure_actor_id_locked(store._conn, handle=handle, actor_id=raw_actor_id, now=now)
            payload = {
                "desk": desk,
                "allow_cross_desk": False,
                "priority": 0,  # Low priority queue isolated from official/admin high-priority lanes
                "open_governance_bounty_id": bounty_id,
                "statements": [
                    {"id": prepared[0]["id"], "statement": prepared[0]["statement"], "imports": prepared[0]["imports"]}
                ],
            }
            store._conn.execute(
                """
                INSERT INTO jobs(
                    id, kind, desk, target_id, owner_actor_id, capability, ci_backend,
                    payload_json, state, stage, created_at
                ) VALUES(?, 'check_statement', ?, ?, ?, 'statement', ?, ?, 'queued', 'queued', ?)
                """,
                (
                    draft_job_id, desk, draft_job_id, actor_id, ci_backend,
                    json.dumps(payload, ensure_ascii=False), now,
                ),
            )
            store._conn.execute(
                """
                INSERT INTO pending_task_drafts(job_id, desk, actor_id, handle, tasks_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (draft_job_id, desk, actor_id, handle, json.dumps(prepared, ensure_ascii=False), now),
            )

        bounty_title = str(
            task_spec.get("title_zh")
            or task_spec.get("title_en")
            or prepared[0].get("title_zh")
            or prepared[0].get("title_en")
            or prepared[0]["id"]
        ).strip()[:160]
        store._conn.execute(
            """
            INSERT INTO bounties(
                id, task_id, draft_job_id, desk, route_id, title,
                creator_identity_key, creator_handle, creator_stake, total_escrow,
                settled_payout, settled_refund, settled_burn, status, settlement_event_id,
                opens_at, expires_at, winner_identity_key, winner_handle, winning_submission_id,
                settled_at, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, NULL, ?, ?, '', '', '', NULL, ?, ?)
            """,
            (
                bounty_id, task_id, draft_job_id, desk, str(prepared[0].get("route_id") or ""),
                bounty_title,
                identity_key, handle, stake, stake, status, opens_at, expires_at, now, now,
            ),
        )
        store._conn.execute(
            """
            INSERT INTO bounty_pledges(
                id, bounty_id, identity_key, handle, is_creator_stake, amount,
                refunded_amount, burned_amount, idempotency_key, created_at
            ) VALUES(?, ?, ?, ?, 1, ?, 0, 0, ?, ?)
            """,
            (pledge_id, bounty_id, identity_key, handle, stake, scoped_idem, now),
        )
        bounty_row = store._conn.execute("SELECT * FROM bounties WHERE id = ?", (bounty_id,)).fetchone()
        return {
            "bounty": dict(bounty_row),
            "pledge_id": pledge_id,
            "ci_backend": ci_backend,
            "idempotent_replay": False,
        }


def pledge_bounty(
    store: Any,
    *,
    bounty_id: str,
    ident: dict[str, Any],
    amount: int,
    idempotency_key: str,
) -> dict[str, Any]:
    """Add crowdfunded Ledger B balance to an active bounty."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise _store_error("idempotency_key_required", "Idempotency-Key header or field is required", status=400)
    idem = idempotency_key.strip()[:128]
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise _store_error("invalid_amount", "amount must be an integer", status=400)

    now = int(time.time())
    raw_key = str(ident.get("identity_key") or "")
    raw_handle = str(ident.get("handle") or "").strip()
    raw_uid = ident.get("github_uid")
    raw_actor_id = ident.get("actor_id")

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg, "bounties_enabled")

        identity_key, handle, github_uid = resolve_canonical_identity_on_conn(
            store._conn,
            identity_key=raw_key,
            handle=raw_handle,
            github_uid=raw_uid,
            actor_id=raw_actor_id,
        )
        scoped_idem = f"pledge:{identity_key}:{bounty_id}:{idem}"

        existing = store._conn.execute(
            "SELECT * FROM bounty_pledges WHERE idempotency_key = ?",
            (scoped_idem,),
        ).fetchone()
        if existing is not None:
            if int(existing["amount"]) != amount or str(existing["bounty_id"]) != bounty_id:
                raise _store_error(
                    "idempotency_key_conflict",
                    "idempotency_key was already used with different pledge parameters",
                    status=409,
                )
            b = store._conn.execute("SELECT * FROM bounties WHERE id = ?", (existing["bounty_id"],)).fetchone()
            return {"bounty": _public_bounty(b), "pledge": _public_pledge(existing), "idempotent_replay": True}

        if amount < int(cfg["bounty_pledge_min"]):
            raise _store_error("pledge_too_low", f"minimum pledge is {cfg['bounty_pledge_min']}", status=400)

        bounty = store._conn.execute("SELECT * FROM bounties WHERE id = ?", (bounty_id,)).fetchone()
        if not bounty:
            raise _store_error("bounty_not_found", f"bounty {bounty_id!r} not found", status=404)
        if bounty["status"] not in _OPEN_BOUNTY_STATUSES:
            raise _store_error("bounty_not_pledgeable", f"bounty is {bounty['status']}", status=409)
        if int(bounty["expires_at"]) <= now:
            raise _store_error("bounty_expired", "bounty has expired", status=409)

        w = sync_wallet_locked(store, identity_key=identity_key, handle=handle, github_uid=github_uid, cfg=cfg, now=now)
        if int(w["spendable_balance"]) < amount:
            raise _store_error("insufficient_spendable_balance", "insufficient Ledger B spendable balance", status=409)

        cur = store._conn.execute(
            """
            UPDATE point_wallets
            SET spendable_balance = spendable_balance - ?,
                escrow_locked = escrow_locked + ?,
                updated_at = ?
            WHERE identity_key = ? AND spendable_balance >= ?
            """,
            (amount, amount, now, identity_key, amount),
        )
        if cur.rowcount != 1:
            raise _store_error("insufficient_spendable_balance", "insufficient Ledger B spendable balance", status=409)

        pledge_id = "plg_" + secrets.token_hex(12)
        ev = f"bounty:pledge:{bounty_id}:{pledge_id}"
        _append_ledger_locked(
            store._conn,
            business_event_id=ev,
            entry_leg="spendable_debit",
            identity_key=identity_key,
            handle=handle,
            ledger_type="spendable",
            delta=-amount,
            reason="bounty_pledge_lock",
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{scoped_idem}:debit",
            now=now,
        )
        _append_ledger_locked(
            store._conn,
            business_event_id=ev,
            entry_leg="escrow_credit",
            identity_key=identity_key,
            handle=handle,
            ledger_type="escrow",
            delta=amount,
            reason="bounty_pledge_lock",
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{scoped_idem}:escrow",
            now=now,
        )
        store._conn.execute(
            """
            INSERT INTO bounty_pledges(
                id, bounty_id, identity_key, handle, is_creator_stake, amount,
                refunded_amount, burned_amount, idempotency_key, created_at
            ) VALUES(?, ?, ?, ?, 0, ?, 0, 0, ?, ?)
            """,
            (pledge_id, bounty_id, identity_key, handle, amount, scoped_idem, now),
        )
        upd = store._conn.execute(
            """
            UPDATE bounties
            SET total_escrow = total_escrow + ?, updated_at = ?
            WHERE id = ? AND status IN ('pending_open', 'open')
            """,
            (amount, now, bounty_id),
        )
        if upd.rowcount != 1:
            raise _store_error("bounty_not_pledgeable", "bounty closed concurrently", status=409)

        b_out = store._conn.execute("SELECT * FROM bounties WHERE id = ?", (bounty_id,)).fetchone()
        p_out = store._conn.execute("SELECT * FROM bounty_pledges WHERE id = ?", (pledge_id,)).fetchone()
        return {"bounty": _public_bounty(b_out), "pledge": _public_pledge(p_out), "idempotent_replay": False}


def validate_bounty_submission_readonly(conn: Any, task_id: str, now: int) -> Any:
    """Strictly read-only guard (safe outside _tx() on PostgreSQL Core) checking preview window & expiry."""
    if not conn_has_tables(conn):
        return None
    b = conn.execute("SELECT id, status, opens_at, expires_at FROM bounties WHERE task_id = ?", (task_id,)).fetchone()
    if not b:
        return None
    if b["status"] == "pending_open" and b["opens_at"] is not None and int(b["opens_at"]) > now:
        remaining = int(b["opens_at"]) - now
        raise _store_error(
            "bounty_public_preview_window",
            f"bounty task is in public preview window for {remaining}s before submissions open",
            status=409,
            details={"bounty_id": b["id"], "opens_at": int(b["opens_at"]), "retry_after_sec": remaining},
        )
    if b["status"] not in _OPEN_BOUNTY_STATUSES:
        raise _store_error("bounty_closed", f"bounty is already {b['status']}", status=409)
    if int(b["expires_at"]) <= now:
        raise _store_error("bounty_expired", "bounty has expired", status=409)
    return b


def open_bounty_on_submission_tx_locked(conn: Any, task_id: str, now: int) -> None:
    """Re-validate bounty window & expiry inside _tx() and atomically transition pending_open -> open."""
    b = validate_bounty_submission_readonly(conn, task_id, now)
    if b is not None and b["status"] == "pending_open" and (b["opens_at"] is None or int(b["opens_at"]) <= now):
        conn.execute(
            "UPDATE bounties SET status='open', updated_at=? WHERE id=? AND status='pending_open'",
            (now, b["id"]),
        )


check_bounty_submission_allowed_locked = open_bounty_on_submission_tx_locked


def is_non_official_task_locked(conn: Any, task: Any) -> bool:
    """Return True if task is a bounty task or belongs to an ACTIVE unpromoted community route.

    Such tasks NEVER award Ledger A official points via submissions.points_awarded,
    Desk scoring/reward pools, cuts, or hard-flag rewards.
    """
    if str(task["origin"] or "") == "bounty":
        return True
    if not conn_has_tables(conn):
        return False
    b = conn.execute("SELECT 1 FROM bounties WHERE task_id = ?", (task["id"],)).fetchone()
    if b:
        return True
    route_id = str(task["route_id"] or "").strip()
    if route_id:
        cr = conn.execute(
            "SELECT 1 FROM community_routes WHERE desk = ? AND route_id = ? AND status = 'active' AND tier = 'community'",
            (task["desk"], route_id),
        ).fetchone()
        if cr is not None:
            return True
    return False


def _refund_bounty_full_locked(
    conn: Any,
    bounty: Any,
    *,
    allowed_statuses: tuple[str, ...],
    target_status: str,
    event_prefix: str,
    reason: str,
    now: int,
) -> dict[str, Any] | None:
    """Atomically refund 100% of escrowed pledges (zero burn) with exact conservation check."""
    bounty_id = str(bounty["id"])
    total = int(bounty["total_escrow"])
    ev = f"{event_prefix}:{bounty_id}"
    ph = ",".join("?" for _ in allowed_statuses)
    cur = conn.execute(
        f"""
        UPDATE bounties
        SET status = ?,
            settled_payout = 0,
            settled_refund = ?,
            settled_burn = 0,
            settlement_event_id = ?,
            settled_at = ?,
            updated_at = ?
        WHERE id = ? AND status IN ({ph})
        """,
        (target_status, total, ev, now, now, bounty_id, *allowed_statuses),
    )
    if cur.rowcount != 1:
        return None

    pledges = conn.execute(
        "SELECT * FROM bounty_pledges WHERE bounty_id = ? ORDER BY created_at ASC, id ASC",
        (bounty_id,),
    ).fetchall()
    refund_sum = 0
    for plg in pledges:
        amt = int(plg["amount"])
        refund_sum += amt
        conn.execute(
            "UPDATE bounty_pledges SET refunded_amount = ?, burned_amount = 0 WHERE id = ?",
            (amt, plg["id"]),
        )
        conn.execute(
            """
            UPDATE point_wallets
            SET escrow_locked = escrow_locked - ?,
                spendable_balance = spendable_balance + ?,
                updated_at = ?
            WHERE identity_key = ?
            """,
            (amt, amt, now, plg["identity_key"]),
        )
        _append_ledger_locked(
            conn,
            business_event_id=ev,
            entry_leg=f"escrow_debit:{plg['id']}",
            identity_key=plg["identity_key"],
            handle=plg["handle"],
            ledger_type="escrow",
            delta=-amt,
            reason=reason,
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{ev}:escrow:{plg['id']}",
            now=now,
        )
        _append_ledger_locked(
            conn,
            business_event_id=ev,
            entry_leg=f"refund:{plg['id']}",
            identity_key=plg["identity_key"],
            handle=plg["handle"],
            ledger_type="spendable",
            delta=amt,
            reason=reason,
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{ev}:refund:{plg['id']}",
            now=now,
        )
    if refund_sum != total:
        raise _store_error("escrow_invariant_violation", f"refund sum mismatch on {target_status}", status=500)
    return {"bounty_id": bounty_id, "status": target_status, "refunded": refund_sum, "burned": 0}


def on_bounty_statement_checked_locked(
    store: Any,
    *,
    job_id: str,
    final_verdict: str,
    published_tasks: list[dict[str, Any]],
    now: int,
) -> dict[str, Any] | None:
    """Called inside store.finish_job(check_statement) or cancel transaction."""
    conn = store._conn
    if not conn_has_tables(conn):
        return None
    bounty = conn.execute("SELECT * FROM bounties WHERE draft_job_id = ?", (job_id,)).fetchone()
    if not bounty or bounty["status"] != "lean_checking":
        return None
    cfg, _ = get_config_on_conn(conn)
    bounty_id = str(bounty["id"])

    if final_verdict == "accepted" and published_tasks:
        task_id = str(published_tasks[0]["id"])
        delay_sec = int(cfg["bounty_publish_delay_sec"])
        opens_at = now + delay_sec
        new_status = "pending_open" if delay_sec > 0 else "open"
        conn.execute(
            """
            UPDATE bounties
            SET task_id = ?, status = ?, opens_at = ?, updated_at = ?
            WHERE id = ? AND status = 'lean_checking'
            """,
            (task_id, new_status, opens_at, now, bounty_id),
        )
        conn.execute(
            "UPDATE tasks SET origin = 'bounty', points_base = 0, visibility = 'public', updated_at = ? WHERE id = ?",
            (now, task_id),
        )
        return {"bounty_id": bounty_id, "status": new_status, "task_id": task_id, "opens_at": opens_at}

    # Pre-check failed, errored, or cancelled: AC-1 — 100% free refund (zero burn)!
    return _refund_bounty_full_locked(
        conn,
        bounty,
        allowed_statuses=("lean_checking",),
        target_status="rejected_check",
        event_prefix="bounty:check_failed",
        reason="bounty_check_failed_refund",
        now=now,
    )


def refund_bounty_on_task_closed_or_deleted_locked(
    store: Any,
    *,
    task_id: str,
    reason: str,
    now: int,
) -> dict[str, Any] | None:
    """Called inside store.set_task_closed(closed=True) and store.delete_task() so escrow is never stranded."""
    conn = store._conn
    if not conn_has_tables(conn):
        return None
    bounty = conn.execute("SELECT * FROM bounties WHERE task_id = ?", (task_id,)).fetchone()
    if not bounty or bounty["status"] not in _OPEN_BOUNTY_STATUSES:
        return None
    clean_reason = ("bounty_admin_refund:" + str(reason or "closed").strip())[:80]
    return _refund_bounty_full_locked(
        conn,
        bounty,
        allowed_statuses=_OPEN_BOUNTY_STATUSES,
        target_status="expired_refunded",
        event_prefix="bounty:task_closed",
        reason=clean_reason,
        now=now,
    )


def settle_bounty_on_verify_locked(
    store: Any,
    *,
    task: Any,
    sub: Any,
    kind: str,
    now: int,
) -> dict[str, Any] | None:
    """Atomically settle a bounty inside store.finish_job(verify) transaction.

    AC-2 / AC-3: Single atomic CAS from ('pending_open','open') -> terminal state with
    unique settlement_event_id. Enforces total_escrow == payout + refund + burn.
    Credits ONLY Ledger B (spendable_balance); NEVER writes Ledger A!
    """
    conn = store._conn
    if not conn_has_tables(conn):
        return None
    bounty = conn.execute("SELECT * FROM bounties WHERE task_id = ?", (task["id"],)).fetchone()
    if not bounty:
        return None
    if bounty["status"] not in _OPEN_BOUNTY_STATUSES:
        return {"bounty_id": bounty["id"], "already_settled": True, "status": bounty["status"]}

    # Guard against late submissions created after expiry (on-time submissions may still finish CI).
    sub_keys = sub.keys() if hasattr(sub, "keys") else ()
    sub_created = int(sub["created_at"]) if ("created_at" in sub_keys and sub["created_at"] is not None) else now
    if sub_created > int(bounty["expires_at"]):
        return {"bounty_id": str(bounty["id"]), "expired_before_submission": True}

    cfg, _ = get_config_on_conn(conn)
    bounty_id = str(bounty["id"])
    total = int(bounty["total_escrow"])
    sub_id = str(sub["id"])
    raw_solver_handle = str(sub["handle"] or "").strip()
    raw_solver_actor_id = int(sub["actor_id"]) if ("actor_id" in sub_keys and sub["actor_id"]) else None
    solver_identity_key, solver_handle, solver_uid = resolve_canonical_identity_on_conn(
        conn, handle=raw_solver_handle, actor_id=raw_solver_actor_id
    )

    # Match creator either by canonical identity_key or normalized handle.
    creator_key = str(bounty["creator_identity_key"])
    creator_handle_l = str(bounty["creator_handle"] or "").lower()
    is_self_solve = (
        solver_identity_key == creator_key
        or (solver_handle and creator_handle_l and solver_handle.lower() == creator_handle_l)
    )
    pledges = conn.execute(
        "SELECT * FROM bounty_pledges WHERE bounty_id = ? ORDER BY created_at ASC, id ASC",
        (bounty_id,),
    ).fetchall()
    ev = f"bounty:settle:{bounty_id}:{sub_id}"

    if is_self_solve:
        fee_pct = int(cfg["bounty_expire_fee_pct"])
        payout = 0
        total_refund = 0
        total_burn = 0
        plan: list[tuple[Any, int, int]] = []
        for plg in pledges:
            amt = int(plg["amount"])
            is_creator_pledge = (
                int(plg["is_creator_stake"]) == 1
                or str(plg["identity_key"]) == creator_key
                or (creator_handle_l and str(plg["handle"] or "").lower() == creator_handle_l)
            )
            if is_creator_pledge:
                ref = (amt * (100 - fee_pct)) // 100
                brn = amt - ref
            else:
                # Non-creator crowdfunders always get 100% refund on creator self-solve!
                ref = amt
                brn = 0
            total_refund += ref
            total_burn += brn
            plan.append((plg, ref, brn))

        if payout + total_refund + total_burn != total:
            raise _store_error("escrow_invariant_violation", "self-solve conservation failed", status=500)

        cur = conn.execute(
            """
            UPDATE bounties
            SET status = 'self_resolved',
                settled_payout = 0,
                settled_refund = ?,
                settled_burn = ?,
                settlement_event_id = ?,
                winner_identity_key = ?,
                winner_handle = ?,
                winning_submission_id = ?,
                settled_at = ?,
                updated_at = ?
            WHERE id = ? AND status IN ('pending_open', 'open')
            """,
            (total_refund, total_burn, ev, solver_identity_key, solver_handle, sub_id, now, now, bounty_id),
        )
        if cur.rowcount != 1:
            return {"bounty_id": bounty_id, "already_settled": True}

        for plg, ref, brn in plan:
            amt = int(plg["amount"])
            conn.execute(
                "UPDATE bounty_pledges SET refunded_amount = ?, burned_amount = ? WHERE id = ?",
                (ref, brn, plg["id"]),
            )
            conn.execute(
                """
                UPDATE point_wallets
                SET escrow_locked = escrow_locked - ?,
                    spendable_balance = spendable_balance + ?,
                    updated_at = ?
                WHERE identity_key = ?
                """,
                (amt, ref, now, plg["identity_key"]),
            )
            _append_ledger_locked(
                conn,
                business_event_id=ev,
                entry_leg=f"escrow_debit:{plg['id']}",
                identity_key=plg["identity_key"],
                handle=plg["handle"],
                ledger_type="escrow",
                delta=-amt,
                reason="bounty_self_resolved",
                ref_type="bounty",
                ref_id=bounty_id,
                idempotency_key=f"{ev}:escrow:{plg['id']}",
                now=now,
            )
            if ref > 0:
                _append_ledger_locked(
                    conn,
                    business_event_id=ev,
                    entry_leg=f"refund:{plg['id']}",
                    identity_key=plg["identity_key"],
                    handle=plg["handle"],
                    ledger_type="spendable",
                    delta=ref,
                    reason="bounty_self_resolved_refund",
                    ref_type="bounty",
                    ref_id=bounty_id,
                    idempotency_key=f"{ev}:refund:{plg['id']}",
                    now=now,
                )
            if brn > 0:
                _append_ledger_locked(
                    conn,
                    business_event_id=ev,
                    entry_leg=f"fee_burn:{plg['id']}",
                    identity_key=plg["identity_key"],
                    handle=plg["handle"],
                    ledger_type="burn",
                    delta=-brn,
                    reason="bounty_self_resolved_fee_burn",
                    ref_type="bounty",
                    ref_id=bounty_id,
                    idempotency_key=f"{ev}:burn:{plg['id']}",
                    now=now,
                )
        return {
            "bounty_id": bounty_id,
            "status": "self_resolved",
            "payout": 0,
            "refunded": total_refund,
            "burned": total_burn,
        }

    # Third-party prove OR refute (refutation earns 100% too!)
    terminal_status = "settled_refuted" if kind == "refute" else "settled_proved"
    cur = conn.execute(
        """
        UPDATE bounties
        SET status = ?,
            settled_payout = ?,
            settled_refund = 0,
            settled_burn = 0,
            settlement_event_id = ?,
            winner_identity_key = ?,
            winner_handle = ?,
            winning_submission_id = ?,
            settled_at = ?,
            updated_at = ?
        WHERE id = ? AND status IN ('pending_open', 'open')
        """,
        (terminal_status, total, ev, solver_identity_key, solver_handle, sub_id, now, now, bounty_id),
    )
    if cur.rowcount != 1:
        return {"bounty_id": bounty_id, "already_settled": True}

    # Ensure winner wallet exists (synced monotonically from official points, without modifying Ledger A).
    sync_wallet_locked(store, identity_key=solver_identity_key, handle=solver_handle, github_uid=solver_uid, cfg=cfg, now=now)

    debited_sum = 0
    for plg in pledges:
        amt = int(plg["amount"])
        debited_sum += amt
        conn.execute(
            "UPDATE point_wallets SET escrow_locked = escrow_locked - ?, updated_at = ? WHERE identity_key = ?",
            (amt, now, plg["identity_key"]),
        )
        _append_ledger_locked(
            conn,
            business_event_id=ev,
            entry_leg=f"escrow_debit:{plg['id']}",
            identity_key=plg["identity_key"],
            handle=plg["handle"],
            ledger_type="escrow",
            delta=-amt,
            reason=f"bounty_{terminal_status}",
            ref_type="bounty",
            ref_id=bounty_id,
            idempotency_key=f"{ev}:escrow:{plg['id']}",
            now=now,
        )
    if debited_sum != total:
        raise _store_error("escrow_invariant_violation", "escrow sum mismatch on payout", status=500)

    conn.execute(
        """
        UPDATE point_wallets
        SET spendable_balance = spendable_balance + ?,
            bounty_earned_total = bounty_earned_total + ?,
            updated_at = ?
        WHERE identity_key = ?
        """,
        (total, total, now, solver_identity_key),
    )
    _append_ledger_locked(
        conn,
        business_event_id=ev,
        entry_leg="winner_credit",
        identity_key=solver_identity_key,
        handle=solver_handle,
        ledger_type="spendable",
        delta=total,
        reason=f"bounty_{terminal_status}_payout",
        ref_type="bounty",
        ref_id=bounty_id,
        idempotency_key=f"{ev}:payout",
        now=now,
    )
    return {
        "bounty_id": bounty_id,
        "status": terminal_status,
        "payout": total,
        "winner_handle": solver_handle,
        "refunded": 0,
        "burned": 0,
    }


def settle_bounty_on_assembly_locked(
    store: Any,
    *,
    parent: Any,
    reduction: Any,
    sub_ref: str,
    now: int,
) -> dict[str, Any] | None:
    """Settle or refund a bounty when its parent task is proved via automatic cut assembly."""
    conn = store._conn
    if not conn_has_tables(conn):
        return None
    bounty = conn.execute("SELECT * FROM bounties WHERE task_id = ?", (parent["id"],)).fetchone()
    if not bounty or bounty["status"] not in _OPEN_BOUNTY_STATUSES:
        return None
    if reduction is not None and reduction["submission_id"]:
        cut_sub = conn.execute("SELECT * FROM submissions WHERE id = ?", (reduction["submission_id"],)).fetchone()
        if cut_sub is not None and str(cut_sub["handle"] or "").strip():
            return settle_bounty_on_verify_locked(store, task=parent, sub=cut_sub, kind="prove", now=now)
    return _refund_bounty_full_locked(
        conn,
        bounty,
        allowed_statuses=_OPEN_BOUNTY_STATUSES,
        target_status="expired_refunded",
        event_prefix="bounty:assembly_refund",
        reason="bounty_assembly_no_single_winner_refund",
        now=now,
    )


def expire_overdue_bounties(store: Any, *, now: int | None = None, checking_timeout_sec: int = 3600) -> dict[str, Any]:
    """AC-3 & AC-5: Atomically expire overdue bounties + sweep stuck lean_checking bounties with exact conservation."""
    ts = int(time.time()) if now is None else int(now)
    expired_items: list[dict[str, Any]] = []

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        fee_pct = int(cfg["bounty_expire_fee_pct"])

        # 1. Sweep stuck lean_checking bounties (100% free refund, zero burn).
        stuck_checking = store._conn.execute(
            """
            SELECT * FROM bounties
            WHERE status = 'lean_checking' AND (created_at <= ? OR expires_at <= ?)
            ORDER BY created_at ASC, id ASC
            """,
            (ts - max(60, int(checking_timeout_sec)), ts),
        ).fetchall()
        for bounty in stuck_checking:
            res = _refund_bounty_full_locked(
                store._conn,
                bounty,
                allowed_statuses=("lean_checking",),
                target_status="rejected_check",
                event_prefix="bounty:check_timeout",
                reason="bounty_check_timeout_refund",
                now=ts,
            )
            if res is not None:
                if bounty["draft_job_id"]:
                    store._conn.execute(
                        """
                        UPDATE jobs
                        SET state='cancelled', stage='timeout', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                        WHERE id=? AND state IN ('queued', 'running')
                        """,
                        (ts, bounty["draft_job_id"]),
                    )
                expired_items.append({
                    "bounty_id": str(bounty["id"]),
                    "desk": str(bounty["desk"]),
                    "task_id": bounty["task_id"],
                    "status": "rejected_check",
                    "total_escrow": int(bounty["total_escrow"]),
                    "refunded": res["refunded"],
                    "burned": 0,
                })

        # 2. Expire overdue pending_open / open bounties (per-pledge floor refund + burn conservation).
        candidates = store._conn.execute(
            """
            SELECT * FROM bounties
            WHERE status IN ('pending_open', 'open') AND expires_at <= ?
            ORDER BY expires_at ASC, id ASC
            """,
            (ts,),
        ).fetchall()

        for bounty in candidates:
            bounty_id = str(bounty["id"])
            total = int(bounty["total_escrow"])
            pledges = store._conn.execute(
                "SELECT * FROM bounty_pledges WHERE bounty_id = ? ORDER BY created_at ASC, id ASC",
                (bounty_id,),
            ).fetchall()
            total_refund = 0
            total_burn = 0
            plan: list[tuple[Any, int, int]] = []
            for plg in pledges:
                amt = int(plg["amount"])
                ref = (amt * (100 - fee_pct)) // 100
                brn = amt - ref
                total_refund += ref
                total_burn += brn
                plan.append((plg, ref, brn))

            if total_refund + total_burn != total:
                raise _store_error("escrow_invariant_violation", "expire refund conservation failed", status=500)

            ev = f"bounty:expire:{bounty_id}"
            cur = store._conn.execute(
                """
                UPDATE bounties
                SET status = 'expired_refunded',
                    settled_payout = 0,
                    settled_refund = ?,
                    settled_burn = ?,
                    settlement_event_id = ?,
                    settled_at = ?,
                    updated_at = ?
                WHERE id = ? AND status IN ('pending_open', 'open')
                """,
                (total_refund, total_burn, ev, ts, ts, bounty_id),
            )
            if cur.rowcount != 1:
                continue

            if bounty["task_id"]:
                store._conn.execute(
                    "UPDATE tasks SET status = 'closed', closed_reason = 'bounty_expired', updated_at = ? WHERE id = ? AND status = 'open'",
                    (ts, bounty["task_id"]),
                )

            for plg, ref, brn in plan:
                amt = int(plg["amount"])
                store._conn.execute(
                    "UPDATE bounty_pledges SET refunded_amount = ?, burned_amount = ? WHERE id = ?",
                    (ref, brn, plg["id"]),
                )
                store._conn.execute(
                    """
                    UPDATE point_wallets
                    SET escrow_locked = escrow_locked - ?,
                        spendable_balance = spendable_balance + ?,
                        updated_at = ?
                    WHERE identity_key = ?
                    """,
                    (amt, ref, ts, plg["identity_key"]),
                )
                _append_ledger_locked(
                    store._conn,
                    business_event_id=ev,
                    entry_leg=f"escrow_debit:{plg['id']}",
                    identity_key=plg["identity_key"],
                    handle=plg["handle"],
                    ledger_type="escrow",
                    delta=-amt,
                    reason="bounty_expired",
                    ref_type="bounty",
                    ref_id=bounty_id,
                    idempotency_key=f"{ev}:escrow:{plg['id']}",
                    now=ts,
                )
                if ref > 0:
                    _append_ledger_locked(
                        store._conn,
                        business_event_id=ev,
                        entry_leg=f"refund:{plg['id']}",
                        identity_key=plg["identity_key"],
                        handle=plg["handle"],
                        ledger_type="spendable",
                        delta=ref,
                        reason="bounty_expired_refund",
                        ref_type="bounty",
                        ref_id=bounty_id,
                        idempotency_key=f"{ev}:refund:{plg['id']}",
                        now=ts,
                    )
                if brn > 0:
                    _append_ledger_locked(
                        store._conn,
                        business_event_id=ev,
                        entry_leg=f"fee_burn:{plg['id']}",
                        identity_key=plg["identity_key"],
                        handle=plg["handle"],
                        ledger_type="burn",
                        delta=-brn,
                        reason="bounty_expired_fee_burn",
                        ref_type="bounty",
                        ref_id=bounty_id,
                        idempotency_key=f"{ev}:burn:{plg['id']}",
                        now=ts,
                    )
            expired_items.append({
                "bounty_id": bounty_id,
                "desk": str(bounty["desk"]),
                "task_id": bounty["task_id"],
                "status": "expired_refunded",
                "total_escrow": total,
                "refunded": total_refund,
                "burned": total_burn,
            })

    return {"expired_count": len(expired_items), "items": expired_items}


def list_bounties(store: Any, *, status: str | None = None, desk: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    lim = max(1, min(200, int(limit)))
    with store._read_core(short=True) as db:
        if not conn_has_tables(db):
            return []
        clauses = ["1=1"]
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if desk:
            clauses.append("desk = ?")
            params.append(desk)
        params.append(lim)
        rows = db.execute(
            f"SELECT * FROM bounties WHERE {' AND '.join(clauses)} ORDER BY total_escrow DESC, created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [_public_bounty(r) for r in rows]


def get_bounty(store: Any, bounty_id: str) -> dict[str, Any]:
    with store._read_core(short=True) as db:
        _require_tables(db)
        row = db.execute("SELECT * FROM bounties WHERE id = ?", (bounty_id,)).fetchone()
        if not row:
            raise _store_error("bounty_not_found", f"bounty {bounty_id!r} not found", status=404)
        pledges = db.execute(
            "SELECT * FROM bounty_pledges WHERE bounty_id = ? ORDER BY created_at ASC, id ASC",
            (bounty_id,),
        ).fetchall()
        return {"bounty": _public_bounty(row), "pledges": [_public_pledge(p) for p in pledges]}


# ---------------------------------------------------------------------------
# Subsystem 2: Community Autonomous Research Routes (Dual-Path Admission)
# ---------------------------------------------------------------------------

def _public_community_route(row: Any) -> dict[str, Any]:
    out = dict(row)
    out.pop("owner_identity_key", None)
    out.pop("reviewed_by", None)
    out.pop("review_note", None)
    out.pop("sample_tasks_json", None)
    return out


def propose_community_route(
    store: Any,
    *,
    ident: dict[str, Any],
    desk: str,
    route_id: str,
    title_zh: str,
    title_en: str = "",
    description_zh: str = "",
    description_en: str = "",
    sample_tasks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """T3+ application for an isolated community route (regular rating OR cold-start proposal)."""
    clean_desk = str(desk or "").strip()
    clean_route = str(route_id or "").strip()
    clean_title = str(title_zh or "").strip()
    clean_title_en = str(title_en or "").strip()
    clean_desc_zh = str(description_zh or "").strip()
    clean_desc_en = str(description_en or "").strip()
    if not clean_desk or not clean_route or not clean_title:
        raise _store_error("invalid_route", "desk, route_id, and title_zh are required", status=400)
    if clean_route == "default" or not policy.ROUTE_ID_RE.fullmatch(clean_route):
        raise _store_error(
            "invalid_route_id",
            "route_id must match allowed identifier format and cannot be 'default'",
            status=400,
        )
    if len(clean_title) > 120 or len(clean_title_en) > 120:
        raise _store_error("invalid_route", "title_zh and title_en must be at most 120 characters", status=400)
    if len(clean_desc_zh) > 1000 or len(clean_desc_en) > 1000:
        raise _store_error("invalid_route", "description_zh and description_en must be at most 1000 characters", status=400)

    samples = list(sample_tasks or [])
    if any(not isinstance(s, dict) for s in samples):
        raise _store_error("invalid_sample_tasks", "every sample task must be a JSON object", status=400)
    samples_json = json.dumps(samples, ensure_ascii=False)
    if len(samples_json.encode("utf-8")) > 16384:
        raise _store_error("sample_tasks_too_large", "sample_tasks payload exceeds 16 KiB limit", status=400)

    now = int(time.time())
    raw_key = str(ident.get("identity_key") or "")
    raw_handle = str(ident.get("handle") or "").strip()
    raw_uid = ident.get("github_uid")
    raw_actor_id = ident.get("actor_id")

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg, "community_routes_enabled")

        identity_key, handle, github_uid = resolve_canonical_identity_on_conn(
            store._conn,
            identity_key=raw_key,
            handle=raw_handle,
            github_uid=raw_uid,
            actor_id=raw_actor_id,
        )

        desk_row = store._conn.execute("SELECT slug, visibility FROM desks WHERE slug = ?", (clean_desk,)).fetchone()
        if not desk_row or str(desk_row["visibility"] or "public") != "public":
            raise _store_error("desk_not_found", f"public desk {clean_desk!r} not found", status=404)

        existing_route = store._conn.execute(
            "SELECT 1 FROM routes WHERE desk = ? AND id = ?",
            (clean_desk, clean_route),
        ).fetchone()
        if existing_route is not None:
            raise _store_error(
                "route_already_exists",
                f"official or existing route {clean_desk}/{clean_route} already exists",
                status=409,
            )

        w = sync_wallet_locked(store, identity_key=identity_key, handle=handle, github_uid=github_uid, cfg=cfg, now=now)
        official_pts = int(w["official_points"])
        if official_pts < int(cfg["tier_t3_points"]):
            raise _store_error(
                "tier_too_low",
                f"creating community routes requires at least {cfg['tier_t3_points']} official points (T3)",
                status=403,
            )
        if _has_active_governance_strike_locked(store._conn, identity_key, handle, now):
            raise _store_error("governance_restricted", "account has active strike restriction", status=403)

        active_cnt = int(store._conn.execute(
            "SELECT COUNT(*) FROM community_routes WHERE owner_identity_key = ? AND status IN ('pending_review', 'active')",
            (identity_key,),
        ).fetchone()[0])
        max_routes = int(cfg["community_route_max_active_per_owner"])
        if active_cnt >= max_routes:
            raise _store_error("community_route_limit_reached", f"max {max_routes} active/pending community routes", status=409)

        ratings = _human_author_rating_stats_on_conn(store._conn, handle, identity_key=identity_key)
        min_samples = int(cfg["community_route_min_human_ratings"])
        min_avg = float(cfg["community_route_min_human_avg"])

        if ratings["human_count"] >= min_samples:
            if ratings["human_avg"] < min_avg:
                raise _store_error(
                    "rating_below_threshold",
                    f"human task rating average {ratings['human_avg']:.2f} is below required {min_avg:.2f}",
                    status=403,
                    details=ratings,
                )
            admission_path = "regular_rating"
        else:
            # Cold-start path when human rating sample size is insufficient!
            max_cs = int(cfg["community_route_cold_start_max_samples"])
            if not (1 <= len(samples) <= max_cs):
                raise _store_error(
                    "cold_start_samples_required",
                    f"human ratings ({ratings['human_count']}) < {min_samples}: submit 1..{max_cs} sample tasks for math-group cold-start review",
                    status=400,
                    details={"human_ratings": ratings, "min_human_ratings": min_samples, "max_samples": max_cs},
                )
            admission_path = "cold_start_proposal"

        cid = "crt_" + secrets.token_hex(10)
        try:
            store._conn.execute(
                """
                INSERT INTO community_routes(
                    id, desk, route_id, title_zh, title_en, description_zh, description_en,
                    owner_identity_key, owner_handle, admission_path,
                    human_rating_count, human_rating_avg_x100, sample_tasks_json,
                    tier, status, max_open_tasks, reviewed_by, review_note, promoted_by, promoted_at,
                    last_activity_at, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'community', 'pending_review', ?, '', '', '', NULL, ?, ?, ?)
                """,
                (
                    cid, clean_desk, clean_route, clean_title, clean_title_en,
                    clean_desc_zh, clean_desc_en,
                    identity_key, handle, admission_path,
                    ratings["human_count"], ratings["human_avg_x100"],
                    samples_json,
                    int(cfg["community_route_max_open_tasks"]), now, now, now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _store_error("route_already_exists", f"route {clean_desk}/{clean_route} already exists", status=409) from exc

        row = store._conn.execute("SELECT * FROM community_routes WHERE id = ?", (cid,)).fetchone()
        return dict(row)


def review_community_route(
    store: Any,
    *,
    route_pk: str,
    approve: bool,
    actor_handle: str,
    note: str = "",
) -> dict[str, Any]:
    now = int(time.time())
    clean_note = str(note or "").strip()[:500]
    with store._tx():
        _require_tables(store._conn)
        row = store._conn.execute("SELECT * FROM community_routes WHERE id = ?", (route_pk,)).fetchone()
        if not row:
            raise _store_error("community_route_not_found", f"community route {route_pk!r} not found", status=404)
        if row["status"] != "pending_review":
            raise _store_error("invalid_state", f"community route is already {row['status']}", status=409)
        if approve:
            if row["route_id"] == "default" or not policy.ROUTE_ID_RE.fullmatch(str(row["route_id"])):
                raise _store_error("invalid_route_id", "cannot approve invalid or reserved route_id", status=400)
            existing_route = store._conn.execute(
                "SELECT 1 FROM routes WHERE desk = ? AND id = ?",
                (row["desk"], row["route_id"]),
            ).fetchone()
            if existing_route is not None:
                raise _store_error(
                    "route_already_exists",
                    f"route {row['desk']}/{row['route_id']} already exists in routes",
                    status=409,
                )
        new_status = "active" if approve else "rejected"
        store._conn.execute(
            """
            UPDATE community_routes
            SET status = ?, reviewed_by = ?, review_note = ?, updated_at = ?, last_activity_at = ?
            WHERE id = ? AND status = 'pending_review'
            """,
            (new_status, actor_handle, clean_note, now, now, route_pk),
        )
        if approve:
            # Plain INSERT only — never overwrite an existing official route!
            try:
                store._conn.execute(
                    """
                    INSERT INTO routes(
                        desk, id, title_zh, title_en, description_zh, description_en,
                        feeds_json, created_at, status, requested_by, reviewed_by, reviewed_at, review_note
                    )
                    VALUES(?, ?, ?, ?, ?, ?, '[]', ?, 'approved', ?, ?, ?, ?)
                    """,
                    (
                        row["desk"], row["route_id"], row["title_zh"], row["title_en"] or row["title_zh"],
                        row["description_zh"], row["description_en"],
                        now, row["owner_handle"], actor_handle, now, clean_note,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise _store_error(
                    "route_already_exists",
                    f"route {row['desk']}/{row['route_id']} already exists in routes",
                    status=409,
                ) from exc
        store._audit_locked(f"open_governance.route.{new_status}", actor_handle, route_pk, {"note": clean_note})
        out = store._conn.execute("SELECT * FROM community_routes WHERE id = ?", (route_pk,)).fetchone()
        return dict(out)


def promote_community_route(
    store: Any,
    *,
    route_pk: str,
    actor_handle: str,
    note: str = "",
) -> dict[str, Any]:
    """Promote an active community route into the official track (math-group/admin only)."""
    now = int(time.time())
    clean_note = str(note or "").strip()[:500]
    with store._tx():
        _require_tables(store._conn)
        row = store._conn.execute("SELECT * FROM community_routes WHERE id = ?", (route_pk,)).fetchone()
        if not row:
            raise _store_error("community_route_not_found", f"community route {route_pk!r} not found", status=404)
        if row["status"] != "active" or row["tier"] != "community":
            raise _store_error("invalid_state", "only active community routes can be promoted", status=409)
        store._conn.execute(
            """
            UPDATE community_routes
            SET tier = 'official', status = 'promoted', promoted_by = ?, promoted_at = ?,
                review_note = CASE WHEN ? <> '' THEN ? ELSE review_note END, updated_at = ?
            WHERE id = ? AND status = 'active'
            """,
            (actor_handle, now, clean_note, clean_note, now, route_pk),
        )
        store._audit_locked("open_governance.route.promote", actor_handle, route_pk, {"note": clean_note})
        out = store._conn.execute("SELECT * FROM community_routes WHERE id = ?", (route_pk,)).fetchone()
        return dict(out)


def list_community_routes(
    store: Any,
    *,
    desk: str | None = None,
    status: str | None = None,
    include_all: bool = False,
) -> list[dict[str, Any]]:
    with store._read_core(short=True) as db:
        if not conn_has_tables(db):
            return []
        clauses = ["1=1"]
        params: list[Any] = []
        if desk:
            clauses.append("desk = ?")
            params.append(desk)
        if include_all:
            if status:
                clauses.append("status = ?")
                params.append(status)
        else:
            if status:
                if status not in ("active", "promoted"):
                    return []
                clauses.append("status = ?")
                params.append(status)
            else:
                clauses.append("status IN ('active', 'promoted')")
        rows = db.execute(
            f"SELECT * FROM community_routes WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, id DESC LIMIT 200",
            params,
        ).fetchall()
        return [dict(r) for r in rows] if include_all else [_public_community_route(r) for r in rows]


# ---------------------------------------------------------------------------
# Subsystem 3: Atomic Thanks Vouchers (Ledger C only) & Read-Only Citation Report
# ---------------------------------------------------------------------------

def list_thanks_vouchers(store: Any, ident: dict[str, Any]) -> list[dict[str, Any]]:
    now = int(time.time())
    raw_key = str(ident.get("identity_key") or "")
    raw_handle = str(ident.get("handle") or "")
    raw_uid = ident.get("github_uid")
    raw_actor_id = ident.get("actor_id")

    with store._read_core(short=True) as db:
        _require_tables(db)
        cfg, _ = get_config_on_conn(db)
        _require_feature_enabled(cfg, "thanks_enabled")
        canon_key, canon_handle, canon_uid = resolve_canonical_identity_on_conn(
            db, identity_key=raw_key, handle=raw_handle, github_uid=raw_uid, actor_id=raw_actor_id
        )
        official_pts = _compute_official_points_on_conn(store, db, handle=canon_handle, github_uid=canon_uid)
        promoted_sc_pts = _promoted_self_claim_official_pts_on_conn(db, handle=canon_handle, identity_key=canon_key)
        organic_pts = max(0, official_pts - promoted_sc_pts)
        row = db.execute("SELECT * FROM point_wallets WHERE identity_key = ?", (canon_key,)).fetchone()
        if not _wallet_needs_sync(
            db, row, organic_official_pts=organic_pts, handle=canon_handle, github_uid=canon_uid, cfg=cfg
        ):
            rows = db.execute(
                "SELECT * FROM thanks_vouchers WHERE owner_identity_key = ? ORDER BY milestone_bucket DESC",
                (canon_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg, "thanks_enabled")
        canon_key, canon_handle, canon_uid = resolve_canonical_identity_on_conn(
            store._conn, identity_key=raw_key, handle=raw_handle, github_uid=raw_uid, actor_id=raw_actor_id
        )
        sync_wallet_locked(store, identity_key=canon_key, handle=canon_handle, github_uid=canon_uid, cfg=cfg, now=now)
        rows = store._conn.execute(
            "SELECT * FROM thanks_vouchers WHERE owner_identity_key = ? ORDER BY milestone_bucket DESC",
            (canon_key,),
        ).fetchall()
        return [dict(r) for r in rows]


def _resolve_verified_recipient_locked(
    conn: Any,
    *,
    to_identity_key: str,
    to_handle: str,
) -> tuple[str, str, int | None, bool]:
    """Strictly resolve thanks recipient from verified DB records — never trust caller-paired key+handle."""
    raw_key = str(to_identity_key or "").strip()
    raw_handle = str(to_handle or "").strip()
    if not raw_key and not raw_handle:
        raise _store_error("invalid_recipient", "to_identity_key or to_handle is required", status=400)

    # 1. Existing wallet lookup.
    w_by_key = (
        conn.execute(
            "SELECT identity_key, handle, github_uid FROM point_wallets WHERE identity_key = ?",
            (raw_key,),
        ).fetchone()
        if raw_key
        else None
    )
    w_by_handle = (
        conn.execute(
            """
            SELECT identity_key, handle, github_uid FROM point_wallets
            WHERE lower(handle) = ?
            ORDER BY CASE WHEN identity_key LIKE 'github:%' THEN 0 ELSE 1 END, created_at ASC
            LIMIT 1
            """,
            (raw_handle.lower(),),
        ).fetchone()
        if raw_handle
        else None
    )
    if w_by_key is not None and w_by_handle is not None:
        if str(w_by_key["identity_key"]) != str(w_by_handle["identity_key"]):
            raise _store_error("recipient_mismatch", "to_identity_key and to_handle refer to different accounts", status=400)
        uid = int(w_by_key["github_uid"]) if w_by_key["github_uid"] is not None else None
        return str(w_by_key["identity_key"]), str(w_by_key["handle"] or ""), uid, True
    if w_by_key is not None:
        w_handle = str(w_by_key["handle"] or "")
        if raw_handle and w_handle and w_handle.lower() != raw_handle.lower():
            raise _store_error("recipient_mismatch", "to_handle does not match recipient wallet", status=400)
        uid = int(w_by_key["github_uid"]) if w_by_key["github_uid"] is not None else None
        return str(w_by_key["identity_key"]), w_handle, uid, True
    if w_by_handle is not None:
        w_key = str(w_by_handle["identity_key"])
        w_uid = int(w_by_handle["github_uid"]) if w_by_handle["github_uid"] is not None else None
        w_handle = str(w_by_handle["handle"] or "")
        if raw_key:
            allowed_keys = {w_key}
            if w_uid is not None:
                allowed_keys.add(f"github:{w_uid}")
            if w_handle:
                allowed_keys.add(f"handle:{w_handle.lower()}")
                arow = conn.execute("SELECT id FROM actors WHERE lower(handle) = ?", (w_handle.lower(),)).fetchone()
                if arow is not None:
                    allowed_keys.add(f"actor:{int(arow['id'])}")
            if raw_key not in allowed_keys:
                raise _store_error("recipient_mismatch", "to_identity_key does not match recipient handle", status=400)
        return w_key, w_handle, w_uid, True

    # 2. Verified GitHub links lookup.
    parsed_uid = _parse_github_uid_from_key(raw_key)
    if _table_exists(conn, "links"):
        link = None
        if parsed_uid is not None:
            link = conn.execute(
                "SELECT github_id, handle FROM links WHERE github_id = ? LIMIT 1",
                (parsed_uid,),
            ).fetchone()
        elif raw_handle:
            link = conn.execute(
                "SELECT github_id, handle FROM links WHERE lower(handle) = ? LIMIT 1",
                (raw_handle.lower(),),
            ).fetchone()
        if link is not None:
            l_uid = int(link["github_id"])
            l_handle = str(link["handle"] or "")
            if raw_handle and l_handle.lower() != raw_handle.lower():
                raise _store_error("recipient_mismatch", "to_handle does not match linked GitHub account", status=400)
            if raw_key and raw_key not in (f"github:{l_uid}", f"handle:{l_handle.lower()}"):
                arow = conn.execute("SELECT id FROM actors WHERE lower(handle) = ?", (l_handle.lower(),)).fetchone()
                if not (arow is not None and raw_key == f"actor:{int(arow['id'])}"):
                    raise _store_error("recipient_mismatch", "to_identity_key does not match linked account", status=400)
            return f"github:{l_uid}", l_handle, l_uid, False

    # 3. Verified actors lookup.
    actor = None
    if raw_key.startswith("actor:") and raw_key[6:].isdigit():
        actor = conn.execute("SELECT id, handle FROM actors WHERE id = ?", (int(raw_key[6:]),)).fetchone()
    elif raw_key.startswith("handle:") and raw_key[7:]:
        actor = conn.execute("SELECT id, handle FROM actors WHERE lower(handle) = ?", (raw_key[7:].lower(),)).fetchone()
    elif raw_handle:
        actor = conn.execute("SELECT id, handle FROM actors WHERE lower(handle) = ?", (raw_handle.lower(),)).fetchone()
    if actor is not None:
        a_id = int(actor["id"])
        a_handle = str(actor["handle"] or "")
        if raw_handle and a_handle.lower() != raw_handle.lower():
            raise _store_error("recipient_mismatch", "to_handle does not match actor account", status=400)
        if raw_key and raw_key not in (f"actor:{a_id}", f"handle:{a_handle.lower()}"):
            raise _store_error("recipient_mismatch", "to_identity_key does not match actor account", status=400)
        ckey, chandle, cuid = resolve_canonical_identity_on_conn(conn, handle=a_handle, actor_id=a_id)
        return ckey, chandle, cuid, False

    # 4. Fallback to Desk leases (for GitHub-verified Desk solvers without an actors row yet).
    if _table_exists(conn, "goldbach_leases"):
        lrow = None
        if parsed_uid is not None:
            lrow = conn.execute(
                "SELECT github_uid, handle FROM goldbach_leases WHERE github_uid = ? ORDER BY claimed_at DESC LIMIT 1",
                (parsed_uid,),
            ).fetchone()
        elif raw_handle:
            lrow = conn.execute(
                "SELECT github_uid, handle FROM goldbach_leases WHERE lower(handle) = ? ORDER BY claimed_at DESC LIMIT 1",
                (raw_handle.lower(),),
            ).fetchone()
        if lrow is not None:
            g_uid = int(lrow["github_uid"]) if lrow["github_uid"] is not None else None
            g_handle = str(lrow["handle"] or "")
            if raw_handle and g_handle and g_handle.lower() != raw_handle.lower():
                raise _store_error("recipient_mismatch", "to_handle does not match contributor record", status=400)
            allowed = set()
            if g_uid is not None:
                allowed.add(f"github:{g_uid}")
            if g_handle:
                allowed.add(f"handle:{g_handle.lower()}")
            if raw_key and raw_key not in allowed:
                raise _store_error("recipient_mismatch", "to_identity_key does not match contributor record", status=400)
            ckey, chandle, cuid = resolve_canonical_identity_on_conn(conn, handle=g_handle, github_uid=g_uid)
            return ckey, chandle, cuid, False

    raise _store_error("recipient_not_found", "recipient account was not found", status=404)


def send_thanks(
    store: Any,
    *,
    ident: dict[str, Any],
    voucher_id: str,
    to_identity_key: str,
    to_handle: str,
    target_kind: str,
    target_id: str,
    reason: str,
    now: int | None = None,
) -> dict[str, Any]:
    """Atomically spend one voucher to credit recipient Ledger C reputation with 30-day bidirectional cooldown."""
    ts = int(time.time()) if now is None else int(now)
    raw_from_key = str(ident.get("identity_key") or "")
    raw_from_handle = str(ident.get("handle") or "")
    raw_from_uid = ident.get("github_uid")
    raw_from_actor_id = ident.get("actor_id")
    clean_target_id = str(target_id or "").strip()
    clean_reason = str(reason or "").strip()

    if target_kind not in ("lemma", "exchange", "community_work"):
        raise _store_error("invalid_target_kind", "target_kind must be lemma, exchange, or community_work", status=400)
    if not clean_target_id or len(clean_target_id) > 160:
        raise _store_error("invalid_target_id", "target_id must be 1..160 characters", status=400)
    if len(clean_reason) < 10 or len(clean_reason) > 500:
        raise _store_error("invalid_reason", "reason must be 10..500 non-space characters", status=400)

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg, "thanks_enabled")

        from_key, from_handle, from_uid = resolve_canonical_identity_on_conn(
            store._conn,
            identity_key=raw_from_key,
            handle=raw_from_handle,
            github_uid=raw_from_uid,
            actor_id=raw_from_actor_id,
        )
        to_key, canon_to_handle, canon_to_uid, recipient_has_wallet = _resolve_verified_recipient_locked(
            store._conn,
            to_identity_key=to_identity_key,
            to_handle=to_handle,
        )

        if (
            from_key == to_key
            or (from_handle and canon_to_handle and from_handle.lower() == canon_to_handle.lower())
            or (from_uid is not None and canon_to_uid is not None and from_uid == canon_to_uid)
        ):
            raise _store_error("self_thanks_forbidden", "vouchers cannot be spent on yourself", status=400)

        if _has_active_governance_strike_locked(store._conn, from_key, from_handle, ts):
            raise _store_error("governance_restricted", "account has active strike restriction", status=403)

        v = store._conn.execute(
            "SELECT * FROM thanks_vouchers WHERE voucher_id = ? AND owner_identity_key = ?",
            (voucher_id, from_key),
        ).fetchone()
        if not v:
            raise _store_error("voucher_not_found", f"voucher {voucher_id!r} not found", status=404)
        if v["status"] != "available":
            raise _store_error("voucher_not_available", f"voucher is already {v['status']}", status=409)
        if int(v["expires_at"]) <= ts:
            raise _store_error("voucher_expired", "voucher has expired", status=409)

        pair_low, pair_high = (from_key, to_key) if from_key < to_key else (to_key, from_key)
        cooldown_sec = int(cfg["thanks_pair_cooldown_sec"])
        cd = store._conn.execute(
            "SELECT last_transfer_at FROM thanks_pair_cooldowns WHERE pair_low = ? AND pair_high = ?",
            (pair_low, pair_high),
        ).fetchone()
        if cd is not None and abs(ts - int(cd["last_transfer_at"])) < cooldown_sec:
            wait = cooldown_sec - abs(ts - int(cd["last_transfer_at"]))
            raise _store_error(
                "thanks_pair_cooldown",
                f"bidirectional cooldown active between this account pair ({wait}s remaining)",
                status=409,
                details={"retry_after_sec": wait},
            )

        # Atomic voucher CAS.
        upd = store._conn.execute(
            "UPDATE thanks_vouchers SET status = 'spent', spent_at = ? WHERE voucher_id = ? AND status = 'available'",
            (ts, voucher_id),
        )
        if upd.rowcount != 1:
            raise _store_error("voucher_already_spent", "voucher was already spent concurrently", status=409)

        transfer_id = "thx_" + secrets.token_hex(12)
        pts = int(v["face_value"])
        store._conn.execute(
            """
            INSERT INTO thanks_transfers(
                id, voucher_id, from_identity_key, from_handle, to_identity_key, to_handle,
                pair_low, pair_high, target_kind, target_id, points, reason, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transfer_id, voucher_id, from_key, from_handle, to_key, canon_to_handle,
                pair_low, pair_high, target_kind, clean_target_id, pts, clean_reason, ts,
            ),
        )
        store._conn.execute(
            """
            INSERT INTO thanks_pair_cooldowns(pair_low, pair_high, last_transfer_id, last_transfer_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(pair_low, pair_high) DO UPDATE SET
                last_transfer_id = excluded.last_transfer_id,
                last_transfer_at = excluded.last_transfer_at
            """,
            (pair_low, pair_high, transfer_id, ts),
        )

        # Increment ONLY Ledger C reputation_thanks on existing wallet; if recipient has no wallet yet,
        # initialize strictly from DB-verified identity (never caller-supplied handle).
        if not recipient_has_wallet:
            sync_wallet_locked(
                store,
                identity_key=to_key,
                handle=canon_to_handle,
                github_uid=canon_to_uid,
                cfg=cfg,
                now=ts,
            )
        store._conn.execute(
            "UPDATE point_wallets SET reputation_thanks = reputation_thanks + ?, updated_at = ? WHERE identity_key = ?",
            (pts, ts, to_key),
        )
        ev = f"thanks:transfer:{transfer_id}"
        _append_ledger_locked(
            store._conn,
            business_event_id=ev,
            entry_leg="reputation_credit",
            identity_key=to_key,
            handle=canon_to_handle,
            ledger_type="reputation",
            delta=pts,
            reason="thanks_received",
            ref_type="thanks",
            ref_id=transfer_id,
            idempotency_key=ev,
            now=ts,
        )
        row = store._conn.execute("SELECT * FROM thanks_transfers WHERE id = ?", (transfer_id,)).fetchone()
        return dict(row)


def build_citations_report(store: Any, *, limit: int = 20) -> dict[str, Any]:
    """Read-only citation observation report (RFC v1.1).

    Strictly deduplicates per submission, restricts to public desks/tasks, excludes
    self-module and same-batch internal files, matches exact (module, entry_sha256) ->
    stable actor, explicitly reports missing attribution counts/rates, and NEVER awards points.
    """
    lim = max(1, min(100, int(limit)))
    with store._read_core(short=False) as db:
        cfg, _ = get_config_on_conn(db)
        _require_feature_enabled(cfg, "citations_enabled")

        sub_modules: dict[str, set[str]] = defaultdict(set)
        mod_sha_actor: dict[tuple[str, str], str] = {}
        total_vp = 0
        for r in db.execute(
            """
            SELECT vp.module, vp.submission_id, vp.entry_sha256, s.actor_id, s.handle
            FROM verified_proofs vp
            JOIN tasks t ON vp.task_id = t.id
            JOIN desks d ON t.desk = d.slug
            LEFT JOIN submissions s ON vp.submission_id = s.id
            WHERE d.visibility = 'public' AND t.visibility = 'public'
            """
        ).fetchall():
            total_vp += 1
            sub_id = str(r["submission_id"] or "")
            mod = str(r["module"] or "")
            sha = str(r["entry_sha256"] or "")
            if sub_id:
                sub_modules[sub_id].add(mod)
            actor_key = ""
            if r["actor_id"] is not None:
                actor_key = f"actor:{int(r['actor_id'])}"
            elif r["handle"]:
                actor_key = f"handle:{str(r['handle']).lower()}"
            if actor_key and mod and sha:
                mod_sha_actor[(mod, sha)] = actor_key

        seen_sub: set[tuple[str, ...]] = set()
        raw_entries = 0
        dedup_entries = 0
        excluded_self_module = 0
        excluded_same_batch = 0
        external_entries = 0
        exact_matched = 0
        missing_attribution = 0
        same_actor = 0
        cross_actor = 0
        distinct_citers: dict[str, set[str]] = defaultdict(set)
        distinct_subs: dict[str, set[str]] = defaultdict(set)

        for r in db.execute(
            """
            SELECT vp.module, vp.submission_id, vp.entry_sha256, vp.manifest_json, s.actor_id, s.handle
            FROM verified_proofs vp
            JOIN tasks t ON vp.task_id = t.id
            JOIN desks d ON t.desk = d.slug
            LEFT JOIN submissions s ON vp.submission_id = s.id
            WHERE d.visibility = 'public' AND t.visibility = 'public'
              AND vp.manifest_json IS NOT NULL AND vp.manifest_json <> ''
            """
        ).fetchall():
            try:
                manifest = json.loads(str(r["manifest_json"]))
            except Exception:
                continue
            rests = manifest.get("rests_on") or []
            if not rests:
                continue
            raw_entries += len(rests)
            sub_id = str(r["submission_id"] or "")
            mod = str(r["module"] or "")
            sha = str(r["entry_sha256"] or "")
            dkey = ("sub", sub_id) if sub_id else ("mod", mod, sha)
            if dkey in seen_sub:
                continue
            seen_sub.add(dkey)

            src_actor = ""
            if r["actor_id"] is not None:
                src_actor = f"actor:{int(r['actor_id'])}"
            elif r["handle"]:
                src_actor = f"handle:{str(r['handle']).lower()}"
            batch_mods = sub_modules.get(sub_id, {mod}) if sub_id else {mod}
            seen_targets: set[tuple[str, str]] = set()

            for item in rests:
                if not isinstance(item, dict):
                    continue
                tmod = str(item.get("module") or "")
                tsha = str(item.get("sha256") or "")
                if not tmod or (tmod, tsha) in seen_targets:
                    continue
                seen_targets.add((tmod, tsha))
                dedup_entries += 1
                if tmod == mod:
                    excluded_self_module += 1
                    continue
                if tmod in batch_mods:
                    excluded_same_batch += 1
                    continue
                external_entries += 1
                dst_actor = mod_sha_actor.get((tmod, tsha))
                if not dst_actor or not src_actor:
                    missing_attribution += 1
                    continue
                exact_matched += 1
                if src_actor == dst_actor:
                    same_actor += 1
                else:
                    cross_actor += 1
                    distinct_citers[tmod].add(src_actor)
                    distinct_subs[tmod].add(sub_id or f"{mod}:{sha}")

        missing_rate = round(missing_attribution / external_entries, 4) if external_entries > 0 else 0.0
        top_modules = sorted(
            (
                {
                    "module": m,
                    "distinct_citing_actors": len(actors),
                    "distinct_citing_submissions": len(distinct_subs[m]),
                    "evidence_level": "manifest_rests_on",
                }
                for m, actors in distinct_citers.items()
            ),
            key=lambda x: (-x["distinct_citing_actors"], -x["distinct_citing_submissions"], x["module"]),
        )[:lim]

        return {
            "read_only_observation": True,
            "awards_points": False,
            "notice": "Module-level rests_on observation only (not declaration-level used_constants); do not use directly for automated point awards while missing_attribution_rate is high.",
            "stats": {
                "total_verified_proof_rows": total_vp,
                "unique_submissions_with_rests_on": len(seen_sub),
                "raw_rests_on_entries": raw_entries,
                "deduplicated_entries": dedup_entries,
                "excluded_self_module": excluded_self_module,
                "excluded_same_batch": excluded_same_batch,
                "external_entries": external_entries,
                "exact_sha256_both_actor_matched": exact_matched,
                "missing_attribution_count": missing_attribution,
                "missing_attribution_rate": missing_rate,
                "matched_same_actor": same_actor,
                "matched_cross_actor": cross_actor,
            },
            "top_modules_by_distinct_citers": top_modules,
        }


# ---------------------------------------------------------------------------
# Subsystem 4: Self-Claimed Research Quotas (Phase 3 Pilot: Ledger C only)
# ---------------------------------------------------------------------------

def submit_self_claim(
    store: Any,
    *,
    ident: dict[str, Any],
    desk: str,
    parent_task_id: str,
    submission_id: str,
    module_name: str,
    now: int | None = None,
) -> dict[str, Any]:
    """Claim an isolated self-authored result using a monthly slot (max 2/mo, max 1/parent).

    Awards ONLY Ledger C reputation_self_claim (default 30). Official points require explicit
    math-group promotion via promote_self_claim().
    """
    ts = int(time.time()) if now is None else int(now)
    raw_key = str(ident.get("identity_key") or "")
    raw_handle = str(ident.get("handle") or "").strip()
    raw_uid = ident.get("github_uid")
    raw_actor_id = ident.get("actor_id")
    clean_desk = str(desk or "").strip()
    clean_parent = str(parent_task_id or "").strip()
    clean_sub = str(submission_id or "").strip()
    clean_mod = str(module_name or "").strip()

    if not clean_desk or not clean_parent or not clean_sub or not clean_mod:
        raise _store_error("invalid_self_claim", "desk, parent_task_id, submission_id, and module_name are required", status=400)
    if not clean_mod.startswith("Community.SelfClaims."):
        raise _store_error(
            "invalid_self_claim_namespace",
            "self-claimed modules must live under isolated namespace Community.SelfClaims.*",
            status=400,
        )

    month_bucket = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m")

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        _require_feature_enabled(cfg, "self_claims_enabled")

        identity_key, handle, github_uid = resolve_canonical_identity_on_conn(
            store._conn,
            identity_key=raw_key,
            handle=raw_handle,
            github_uid=raw_uid,
            actor_id=raw_actor_id,
        )

        desk_row = store._conn.execute("SELECT slug, visibility FROM desks WHERE slug = ?", (clean_desk,)).fetchone()
        if not desk_row or str(desk_row["visibility"] or "public") != "public":
            raise _store_error("desk_not_found", f"public desk {clean_desk!r} not found", status=404)

        parent_row = store._conn.execute(
            "SELECT id, desk, visibility FROM tasks WHERE id = ?",
            (clean_parent,),
        ).fetchone()
        if not parent_row or str(parent_row["desk"]) != clean_desk or str(parent_row["visibility"] or "public") != "public":
            raise _store_error("parent_task_not_found", f"public parent task {clean_parent!r} on desk {clean_desk!r} not found", status=404)

        w = sync_wallet_locked(store, identity_key=identity_key, handle=handle, github_uid=github_uid, cfg=cfg, now=ts)
        if int(w["official_points"]) < int(cfg["tier_t1_points"]):
            raise _store_error("tier_too_low", f"self-claims require >= {cfg['tier_t1_points']} official points (T1)", status=403)
        if _has_active_governance_strike_locked(store._conn, identity_key, handle, ts):
            raise _store_error("self_claim_frozen", "account is currently frozen or restricted from self-claims", status=403)
        if int(w["self_claim_credits"]) < 1:
            raise _store_error("no_self_claim_credits", "no available self-claim research credits", status=409)

        # Verify submission exists, belongs to caller, was accepted by CI, is unscored prove on same desk, and matches isolated namespace.
        sub_row = store._conn.execute(
            "SELECT id, desk, kind, handle, state, module, points_awarded FROM submissions WHERE id = ?",
            (clean_sub,),
        ).fetchone()
        if not sub_row:
            raise _store_error("submission_not_found", f"verified submission {clean_sub!r} not found", status=404)
        if str(sub_row["state"]) != "accepted":
            raise _store_error("submission_not_accepted", f"submission {clean_sub!r} is {sub_row['state']}, not accepted", status=409)
        if str(sub_row["desk"]) != clean_desk:
            raise _store_error("submission_desk_mismatch", "submission desk must match self-claim desk", status=400)
        if str(sub_row["kind"]) != "prove":
            raise _store_error("submission_kind_invalid", "self-claim submission must have kind='prove'", status=400)
        if int(sub_row["points_awarded"] or 0) != 0:
            raise _store_error("submission_already_officially_scored", "officially scored submissions cannot be double-claimed", status=409)
        if not handle or str(sub_row["handle"] or "").lower() != handle.lower():
            raise _store_error("submission_owner_mismatch", "self-claim submission must belong to the authenticated caller", status=403)
        if str(sub_row["module"] or "") != clean_mod:
            raise _store_error("submission_module_mismatch", "module_name must match the verified submission module", status=400)

        # Pick first available slot_no in 1..monthly_limit atomically inside transaction.
        limit = int(cfg["self_claim_monthly_limit"])
        used_slots = {
            int(r["slot_no"])
            for r in store._conn.execute(
                "SELECT slot_no FROM self_claims WHERE identity_key = ? AND month_bucket = ? AND status <> 'revoked'",
                (identity_key, month_bucket),
            ).fetchall()
        }
        chosen_slot = next((s for s in range(1, limit + 1) if s not in used_slots), None)
        if chosen_slot is None:
            raise _store_error("monthly_self_claim_limit_reached", f"monthly limit ({limit}) reached for {month_bucket}", status=409)

        claim_id = "scl_" + secrets.token_hex(12)
        rep_pts = int(cfg["self_claim_reputation_reward"])
        try:
            store._conn.execute(
                """
                INSERT INTO self_claims(
                    id, identity_key, handle, desk, parent_task_id, month_bucket, slot_no,
                    submission_id, module_name, status, reputation_reward,
                    promotion_event_id, promotion_official_pts, promoted_by, promoted_at,
                    revoked_by, revoke_reason, revoked_at, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'accepted', ?, NULL, 0, '', NULL, '', '', NULL, ?, ?)
                """,
                (claim_id, identity_key, handle, clean_desk, clean_parent, month_bucket, chosen_slot,
                 clean_sub, clean_mod, rep_pts, ts, ts),
            )
        except sqlite3.IntegrityError as exc:
            raise _store_error("self_claim_conflict", f"duplicate parent/slot/submission self-claim: {exc}", status=409) from exc

        cur = store._conn.execute(
            """
            UPDATE point_wallets
            SET self_claim_credits = self_claim_credits - 1,
                reputation_self_claim = reputation_self_claim + ?,
                updated_at = ?
            WHERE identity_key = ? AND self_claim_credits >= 1
            """,
            (rep_pts, ts, identity_key),
        )
        if cur.rowcount != 1:
            raise _store_error("no_self_claim_credits", "self-claim credit consumed concurrently", status=409)

        if rep_pts > 0:
            ev = f"self_claim:accept:{claim_id}"
            _append_ledger_locked(
                store._conn,
                business_event_id=ev,
                entry_leg="reputation_credit",
                identity_key=identity_key,
                handle=handle,
                ledger_type="reputation",
                delta=rep_pts,
                reason="self_claim_reputation",
                ref_type="self_claim",
                ref_id=claim_id,
                idempotency_key=ev,
                now=ts,
            )

        row = store._conn.execute("SELECT * FROM self_claims WHERE id = ?", (claim_id,)).fetchone()
        return dict(row)


def promote_self_claim(
    store: Any,
    *,
    claim_id: str,
    actor_handle: str,
    official_bonus_points: int = 0,
    note: str = "",
) -> dict[str, Any]:
    """Explicit math-group promotion of a self-claim into trusted official status (one-time, idempotent)."""
    if isinstance(official_bonus_points, bool) or not isinstance(official_bonus_points, int) or official_bonus_points < 0:
        raise _store_error("invalid_points", "official_bonus_points must be a non-negative integer", status=400)
    now = int(time.time())
    with store._tx():
        _require_tables(store._conn)
        row = store._conn.execute("SELECT * FROM self_claims WHERE id = ?", (claim_id,)).fetchone()
        if not row:
            raise _store_error("self_claim_not_found", f"self claim {claim_id!r} not found", status=404)
        if row["status"] != "accepted":
            raise _store_error("invalid_state", f"self claim is already {row['status']}", status=409)
        ev = f"self_claim:promote:{claim_id}"
        cur = store._conn.execute(
            """
            UPDATE self_claims
            SET status = 'promoted',
                promotion_event_id = ?,
                promotion_official_pts = ?,
                promoted_by = ?,
                promoted_at = ?,
                updated_at = ?
            WHERE id = ? AND status = 'accepted'
            """,
            (ev, official_bonus_points, actor_handle, now, now, claim_id),
        )
        if cur.rowcount != 1:
            raise _store_error("already_promoted", "self claim promoted concurrently", status=409)

        if official_bonus_points > 0 and _table_exists(store._conn, "point_adjustments") and _table_exists(store._conn, "desk_sequences"):
            w = store._conn.execute(
                "SELECT github_uid FROM point_wallets WHERE identity_key = ?",
                (row["identity_key"],),
            ).fetchone()
            gh_uid = int(w["github_uid"]) if (w is not None and w["github_uid"] is not None) else _parse_github_uid_from_key(str(row["identity_key"]))
            store._conn.execute(
                "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES (?, 'point_adjustments', 0)",
                (row["desk"],),
            )
            seq = store._conn.execute(
                """
                UPDATE desk_sequences SET last_id = last_id + 1
                WHERE desk = ? AND entity = 'point_adjustments'
                RETURNING last_id
                """,
                (row["desk"],),
            ).fetchone()
            if not seq:
                raise _store_error("sequence_error", "unable to allocate point_adjustments sequence", status=500)
            adj_id = int(seq[0])
            store._conn.execute(
                """
                INSERT INTO point_adjustments(
                    desk, id, handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    row["desk"], adj_id, row["handle"], gh_uid, official_bonus_points,
                    f"self_claim:{claim_id}:promoted", row["parent_task_id"], now, now,
                ),
            )

        store._audit_locked("open_governance.self_claim.promote", actor_handle, claim_id, {
            "official_bonus_points": official_bonus_points,
            "note": str(note or "").strip()[:500],
        })
        out = store._conn.execute("SELECT * FROM self_claims WHERE id = ?", (claim_id,)).fetchone()
        return dict(out)


def revoke_self_claim(
    store: Any,
    *,
    claim_id: str,
    actor_handle: str,
    reason: str,
    now: int | None = None,
) -> dict[str, Any]:
    """AC-6: Revoke an accepted OR promoted self-claim with append-only negative reversals + 60d freeze.

    If the self-claim was promoted with official_bonus_points > 0, also appends a negative
    point_adjustments reversal entry (in 3DB/PG) and transitions status='revoked' so main
    leaderboard, point_adjustments, wallets, and audit log remain strictly consistent.
    """
    clean_reason = str(reason or "").strip()
    if len(clean_reason) < 5:
        raise _store_error("reason_required", "revoke reason must be at least 5 characters", status=400)
    ts = int(time.time()) if now is None else int(now)

    with store._tx():
        _require_tables(store._conn)
        cfg, _ = get_config_on_conn(store._conn)
        row = store._conn.execute("SELECT * FROM self_claims WHERE id = ?", (claim_id,)).fetchone()
        if not row:
            raise _store_error("self_claim_not_found", f"self claim {claim_id!r} not found", status=404)
        if row["status"] == "revoked":
            raise _store_error("already_revoked", "self claim is already revoked", status=409)
        if row["status"] not in ("accepted", "promoted"):
            raise _store_error(
                "invalid_state",
                f"only accepted or promoted self-claims can be revoked (current status: {row['status']})",
                status=409,
            )

        was_promoted = str(row["status"]) == "promoted"
        promo_pts = int(row["promotion_official_pts"] or 0) if was_promoted else 0

        cur = store._conn.execute(
            """
            UPDATE self_claims
            SET status = 'revoked', revoked_by = ?, revoke_reason = ?, revoked_at = ?, updated_at = ?
            WHERE id = ? AND status IN ('accepted', 'promoted')
            """,
            (actor_handle, clean_reason[:500], ts, ts, claim_id),
        )
        if cur.rowcount != 1:
            raise _store_error("already_revoked", "self claim status changed concurrently", status=409)

        rep_pts = int(row["reputation_reward"] or 0)
        freeze_until = ts + int(cfg["self_claim_revoke_freeze_days"]) * 86400
        store._conn.execute(
            """
            UPDATE point_wallets
            SET reputation_self_claim = reputation_self_claim - ?,
                self_claim_frozen_until = CASE WHEN ? > self_claim_frozen_until THEN ? ELSE self_claim_frozen_until END,
                updated_at = ?
            WHERE identity_key = ?
            """,
            (rep_pts, freeze_until, freeze_until, ts, row["identity_key"]),
        )
        if rep_pts > 0:
            ev = f"self_claim:revoke:{claim_id}"
            _append_ledger_locked(
                store._conn,
                business_event_id=ev,
                entry_leg="reputation_reversal",
                identity_key=row["identity_key"],
                handle=row["handle"],
                ledger_type="reputation",
                delta=-rep_pts,
                reason="self_claim_revoked_reversal",
                ref_type="self_claim",
                ref_id=claim_id,
                reversal_of_event_id=f"self_claim:accept:{claim_id}",
                idempotency_key=ev,
                now=ts,
            )

        reversal_adj_id: int | None = None
        if promo_pts > 0 and _table_exists(store._conn, "point_adjustments") and _table_exists(store._conn, "desk_sequences"):
            w = store._conn.execute(
                "SELECT github_uid FROM point_wallets WHERE identity_key = ?",
                (row["identity_key"],),
            ).fetchone()
            gh_uid = (
                int(w["github_uid"])
                if (w is not None and w["github_uid"] is not None)
                else _parse_github_uid_from_key(str(row["identity_key"]))
            )
            store._conn.execute(
                "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES (?, 'point_adjustments', 0)",
                (row["desk"],),
            )
            seq = store._conn.execute(
                """
                UPDATE desk_sequences SET last_id = last_id + 1
                WHERE desk = ? AND entity = 'point_adjustments'
                RETURNING last_id
                """,
                (row["desk"],),
            ).fetchone()
            if not seq:
                raise _store_error("sequence_error", "unable to allocate point_adjustments sequence", status=500)
            reversal_adj_id = int(seq[0])
            store._conn.execute(
                """
                INSERT INTO point_adjustments(
                    desk, id, handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    row["desk"], reversal_adj_id, row["handle"], gh_uid, -promo_pts,
                    f"self_claim:{claim_id}:revoked_reversal", row["parent_task_id"], ts, ts,
                ),
            )

        store._audit_locked("open_governance.self_claim.revoke", actor_handle, claim_id, {
            "reason": clean_reason[:500],
            "freeze_until": freeze_until,
            "was_promoted": was_promoted,
            "reversed_official_pts": promo_pts,
            "reversal_adjustment_id": reversal_adj_id,
        })
        out = store._conn.execute("SELECT * FROM self_claims WHERE id = ?", (claim_id,)).fetchone()
        return dict(out)


def list_self_claims(store: Any, *, identity_key: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    with store._read_core(short=True) as db:
        if not conn_has_tables(db):
            return []
        clauses = ["1=1"]
        params: list[Any] = []
        if identity_key:
            clauses.append("identity_key = ?")
            params.append(identity_key)
        if status:
            clauses.append("status = ?")
            params.append(status)
        rows = db.execute(
            f"SELECT * FROM self_claims WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT 200",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


class BountyExpirySweeper:
    """Periodic background sweeper that automatically refunds overdue and stuck lean_checking bounties.

    Runs an immediate catch-up pass on startup (covering any bounties that expired during downtime),
    uses a read-only fast precheck to avoid write locks when idle, and stops cleanly on ControlPlane.close().
    """

    def __init__(
        self,
        store: Any,
        *,
        interval_sec: float = 60.0,
        on_expired: Any = None,
        checking_timeout_sec: int = 3600,
    ):
        self.store = store
        self.interval_sec = max(0.05, float(interval_sec))
        self.on_expired = on_expired
        self.checking_timeout_sec = max(60, int(checking_timeout_sec))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="open-governance-bounty-sweeper",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout: float | None = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)

    def wake(self) -> None:
        self._wake.set()

    def sweep_once(self, *, now: int | None = None) -> dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        with self.store._read_core(short=True) as db:
            if not conn_has_tables(db):
                return {"expired_count": 0, "items": []}
            due = db.execute(
                """
                SELECT 1 FROM bounties
                WHERE (status IN ('pending_open', 'open') AND expires_at <= ?)
                   OR (status = 'lean_checking' AND (created_at <= ? OR expires_at <= ?))
                LIMIT 1
                """,
                (ts, ts - self.checking_timeout_sec, ts),
            ).fetchone()
            if due is None:
                return {"expired_count": 0, "items": []}
        res = expire_overdue_bounties(self.store, now=ts, checking_timeout_sec=self.checking_timeout_sec)
        if res.get("expired_count") and self.on_expired is not None:
            try:
                self.on_expired(res)
            except Exception:
                LOG.exception("bounty expiry post-sweep callback failed")
        return res

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sweep_once()
            except Exception:
                if not self._stop.is_set():
                    LOG.exception("bounty expiry sweeper tick failed")
            self._wake.wait(self.interval_sec)
            self._wake.clear()
