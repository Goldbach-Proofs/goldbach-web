"""Bridge between Goldbach v3 control-plane store and the preserved original Desk/Frontend runtime.

Responsibilities:
- Seed existing catalogue tasks from `deploy/server.py` DESKS into PlatformStore (idempotent, <100ms).
- Mirror accepted v3 pull-worker proofs back into the original Desk `verdicts` table and invalidate
  BOARD_CACHE so the untouched original frontend immediately displays newly verified lemmas.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from . import policy
from .store import PlatformStore
from ..dep_overlay import apply_runtime_proof_imports
from ..desk.protocol import RELEASE_REASONS, submission_files_digest
from ..desk.scoring import ScoringMixin
from ..logging_util import emit_event

LOG = logging.getLogger(__name__)

try:
    if __package__ and __package__.startswith("deploy."):
        from ... import reductions as _reductions
    else:
        import reductions as _reductions  # type: ignore[no-redef]
except ImportError:
    _reductions = None

_VALID_ROLES = frozenset({"lemma", "target", "conditional", "endpoint"})
_RELEASED_LEASE_REASONS = frozenset(RELEASE_REASONS | {"refused"})
_RECOVER_LOCK_GUARD = threading.Lock()
_FALLBACK_RECOVER_LOCK = threading.Lock()
_RECOVER_JOB_LOCKS: dict[tuple[int, str], list[Any]] = {}


def _full_recovery_lock(store: Any) -> threading.Lock:
    lock = getattr(store, "_recover_lock", None)
    if lock is None:
        with _RECOVER_LOCK_GUARD:
            lock = getattr(store, "_recover_lock", None)
            if lock is None:
                lock = threading.Lock()
                try:
                    setattr(store, "_recover_lock", lock)
                except AttributeError:
                    return _FALLBACK_RECOVER_LOCK
    return lock


def _acquire_job_recovery_lock(store: Any, job_id: str, timeout: float | None) -> threading.Lock:
    key = (id(store), job_id)
    with _RECOVER_LOCK_GUARD:
        entry = _RECOVER_JOB_LOCKS.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _RECOVER_JOB_LOCKS[key] = entry
        entry[1] += 1
        lock: threading.Lock = entry[0]
    acquired = lock.acquire(timeout=timeout) if timeout is not None else lock.acquire()
    if not acquired:
        with _RECOVER_LOCK_GUARD:
            entry[1] -= 1
            if entry[1] == 0 and _RECOVER_JOB_LOCKS.get(key) is entry:
                _RECOVER_JOB_LOCKS.pop(key, None)
        raise TimeoutError(f"Recovery already in progress for job {job_id}")
    return lock


def _release_job_recovery_lock(store: Any, job_id: str, lock: threading.Lock) -> None:
    key = (id(store), job_id)
    lock.release()
    with _RECOVER_LOCK_GUARD:
        entry = _RECOVER_JOB_LOCKS.get(key)
        if entry is not None and entry[0] is lock:
            entry[1] -= 1
            if entry[1] == 0:
                _RECOVER_JOB_LOCKS.pop(key, None)


def _valid_bound_lease_release(lease) -> bool:
    if lease["released_at"] is None:
        return True
    return (
        isinstance(lease["released_at"], int)
        and lease["released_at"] > 0
        and lease["release_reason"] in _RELEASED_LEASE_REASONS
    )


def _parse_cut_descriptor(raw_json: str) -> dict[str, Any] | None:
    try:
        if _reductions is not None:
            gap = _reductions.cut_descriptor(raw_json)
        else:
            gap = {**json.loads(raw_json), "parallel": True}
        return gap if isinstance(gap, dict) else None
    except (ValueError, TypeError):
        return None


def _desk_cut_descriptors(conn: sqlite3.Connection, static_gaps: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Load legacy Desk SQLite `cut_tasks` rows, marking inactive cuts as claims_closed."""
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cut_tasks'").fetchone():
            return {}
        rows = conn.execute("SELECT id, descriptor FROM cut_tasks").fetchall()
    except sqlite3.Error:
        return {}
    if not rows:
        return {}
    inactive: set[str] = set()
    if _reductions is not None:
        try:
            inactive = set(_reductions.inactive_tasks(conn, static_gaps))
        except (sqlite3.Error, ValueError, KeyError):
            inactive = set()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        tid = str(row[0] or "").strip()
        if not tid or tid in static_gaps:
            continue
        gap = _parse_cut_descriptor(row[1])
        if gap is None:
            continue
        if tid in inactive:
            gap = {**gap, "claims_closed": True}
        out[tid] = gap
    return out


def _desk_has_task(desk_obj: Any, task_id: str) -> bool:
    if desk_obj is None or not task_id:
        return False
    if task_id in (getattr(desk_obj, "gaps", None) or {}):
        return True
    try:
        with desk_obj.transaction() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cut_tasks'").fetchone():
                return False
            return conn.execute("SELECT 1 FROM cut_tasks WHERE id = ? LIMIT 1", (task_id,)).fetchone() is not None
    except (sqlite3.Error, AttributeError):
        return False


def ensure_legacy_cut_task_seeded(
    store: PlatformStore,
    slug: str,
    desk_obj: Any,
    task_id: str,
    *,
    verified_imports_map: dict[str, str] | None = None,
) -> bool:
    """Lazy-seed a single legacy Desk `cut_tasks` row into PlatformStore if missing."""
    lifecycle = getattr(desk_obj, "three_db_lifecycle", None)
    if lifecycle is not None:
        paired = getattr(store, "three_db_lifecycle", None)
        if paired is None or paired.core_path != lifecycle.core_path or paired._workspace != lifecycle._workspace:
            raise ValueError("三库禁止从未绑定的拆题记录补造平台任务")
    if desk_obj is None or not task_id or store.task_exists(task_id):
        return False
    binding: dict[str, Any] | None = None
    if lifecycle is not None:
        binding = lifecycle.find_ticket(slug, task_id)
        if binding is None or binding["source"] != "cut" or binding["status"] != "open" or binding["closing_event"]:
            return False
    static_gaps = getattr(desk_obj, "gaps", None) or {}
    vmap = verified_imports_map if verified_imports_map is not None else getattr(store, "_baseline_verified_imports", {}) or {}
    try:
        with desk_obj.transaction() as dconn:
            if not dconn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cut_tasks'").fetchone():
                return False
            row = dconn.execute("SELECT descriptor FROM cut_tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return False
            gap = _parse_cut_descriptor(row[0])
            if gap is None:
                return False
            proved_in_desk = set(desk_obj.proved_gaps(dconn))
            refuted_in_desk = _desk_refuted_gaps(dconn)
            if _reductions is not None:
                try:
                    if task_id in _reductions.inactive_tasks(dconn, static_gaps):
                        gap = {**gap, "claims_closed": True}
                except (sqlite3.Error, ValueError, KeyError):
                    pass
    except (sqlite3.Error, AttributeError):
        return False

    tid = str(gap.get("id", "")).strip()
    mod = str(gap.get("module", "")).strip()
    fpath = str(gap.get("file", "")).strip()
    stmt = policy.normalize_statement(str(gap.get("statement", "")))
    if not (tid and mod and fpath and stmt):
        return False
    if not fpath.startswith("lean/Conjectures/") or not fpath.endswith(".lean"):
        return False
    try:
        policy.safe_join(store.proofs_dir, fpath)
    except ValueError:
        return False

    ref = gap.get("refutation") if isinstance(gap, dict) else None
    if tid in refuted_in_desk or (isinstance(ref, dict) and ref.get("status") == "verified"):
        status = "refuted"
    elif tid in proved_in_desk or mod in vmap:
        status = "proved"
    elif gap.get("claims_closed"):
        status = "closed"
    else:
        status = "open"
    resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
    closed_reason = (
        "seed_claims_closed" if status == "closed"
        else "seed_refuted" if status == "refuted"
        else ""
    )
    meta = {
        "plain_statement": gap.get("plain_statement") or {},
        "brief": gap.get("brief") or {},
        "source": gap.get("source") or "",
        "program": gap.get("program") or "",
        "role": gap.get("role") if gap.get("role") in _VALID_ROLES else "lemma",
        "legacy_cut_task": True,
    }
    if gap.get("challenge_only"):
        meta["challenge_only"] = True
    static_deps = [d for d in (gap.get("depends_on") or []) if isinstance(d, str)]
    now = int(time.time())
    with store._tx():
        if lifecycle is not None:
            current = lifecycle._find_task(store._conn, slug, task_id)
            if (current is None or current != binding or tid != task_id or policy.sha256_text(stmt) != current["statement_sha256"]
                    or status != "open" or not store._conn.execute(
                        """SELECT 1 FROM cut_premises p JOIN desk_reductions r USING(desk,run)
                           WHERE p.desk=? AND p.child=? AND r.state='live'""", (slug, tid)).fetchone()):
                return False
        store._conn.execute(
            "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
            (slug, slug, slug, now),
        )
        cur = store._conn.execute(
            """
            INSERT OR IGNORE INTO tasks(
                id, desk, route_id, module, file, statement, statement_sha256,
                origin, depth, status, closed_reason, points_base, opened_at,
                depends_on_json, imports_json, metadata_json, author_handle,
                lean_checked_at, resolved_module, resolved_sha256,
                canonical_submission_id, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                tid, slug, str(gap.get("track") or gap.get("route") or "default"),
                mod, fpath, stmt, policy.sha256_text(stmt),
                "seed", int(gap.get("depth") or 0), status, closed_reason,
                1, now,
                json.dumps(static_deps),
                json.dumps(gap.get("imports") or []),
                json.dumps(meta, ensure_ascii=False),
                "seed-import", now,
                *resolution,
                now, now,
            ),
        )
        if cur.rowcount and lifecycle is not None:
            # The existing cut already has a live fence and version. Keep them on promotion.
            store._conn.execute("UPDATE tasks SET task_rev=? WHERE id=? AND desk=?",
                                (current["task_rev"],tid,slug))
            store._conn.execute("DELETE FROM lifecycle_cut_tasks WHERE desk=? AND id=?", (slug,tid))
        return cur.rowcount > 0


def _desk_refuted_gaps(conn: sqlite3.Connection) -> set[str]:
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(goldbach_leases)").fetchall()}
        if not {"gap", "kind", "verdict"} <= cols:
            return set()
        return {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT gap FROM goldbach_leases WHERE kind='refute' AND verdict='ACCEPTED'"
            ).fetchall()
        }
    except sqlite3.Error:
        return set()


def _sync_control_plane_reductions(
    app: Any,
    store: PlatformStore,
    *,
    parent_ids: set[str] | list[str] | None = None,
) -> set[str]:
    """Project live v3 control-plane cuts onto live Desk static_reductions (bridge_verified=True)."""
    desks = getattr(app, "DESKS", None) or {}
    if not desks:
        return set()

    with store._lock:
        if parent_ids is None:
            red_rows = store._conn.execute(
                "SELECT id, parent_id, module FROM reductions WHERE state = 'live' ORDER BY created_at ASC"
            ).fetchall()
        else:
            pids = sorted({str(p).strip() for p in parent_ids if str(p).strip()})
            if not pids:
                return set()
            ph = ",".join("?" for _ in pids)
            red_rows = store._conn.execute(
                f"SELECT id, parent_id, module FROM reductions WHERE state = 'live' AND parent_id IN ({ph}) ORDER BY created_at ASC",
                tuple(pids),
            ).fetchall()
        live_by_parent: dict[str, list[dict[str, Any]]] = {}
        for r in red_rows:
            prems = [
                p["child_task_id"]
                for p in store._conn.execute(
                    "SELECT child_task_id FROM reduction_premises WHERE reduction_id = ? ORDER BY position ASC",
                    (r["id"],),
                ).fetchall()
            ]
            if not prems:
                continue
            red_mod = str(r["module"] or "").strip()
            live_by_parent.setdefault(r["parent_id"], []).append({
                "inputs": prems,
                "bridge": red_mod or r["id"],
                "bridge_verified": True,
                "v3_reduction_id": r["id"],
                "request_id": r["id"],
                "bridge_plain_statement": {
                    "zh": f"已核验拆题归约 ({red_mod})" if red_mod else "已核验拆题归约",
                    "en": f"Verified cut reduction ({red_mod})" if red_mod else "Verified cut reduction",
                },
            })

    target_parents: set[str] = set(live_by_parent.keys())
    if parent_ids is not None:
        target_parents |= {str(p).strip() for p in parent_ids if str(p).strip()}
    else:
        for desk_obj in desks.values():
            for gid, gap in (getattr(desk_obj, "gaps", None) or {}).items():
                if any(isinstance(sr, dict) and sr.get("v3_reduction_id") for sr in (gap.get("static_reductions") or ())):
                    target_parents.add(gid)

    if not target_parents:
        return set()

    goldbach_gaps = getattr(app, "GAPS", None)
    problems = getattr(app, "PROBLEMS", None)
    gap_indexes: dict[int, dict[str, int]] = {}
    touched: set[str] = set()
    for slug, desk_obj in desks.items():
        gaps_map = getattr(desk_obj, "gaps", None) or {}
        for pid in target_parents:
            gap = gaps_map.get(pid)
            if not isinstance(gap, dict):
                continue
            current_srs = list(gap.get("static_reductions") or ())
            base_srs = [sr for sr in current_srs if not (isinstance(sr, dict) and sr.get("v3_reduction_id"))]
            merged_srs = [*base_srs, *live_by_parent.get(pid, ())]
            if merged_srs == current_srs:
                continue
            updated = dict(gap)
            if merged_srs:
                updated["static_reductions"] = merged_srs
            else:
                updated.pop("static_reductions", None)
            desk_obj.gaps[pid] = updated
            if slug == "goldbach":
                _upsert_gap_list(goldbach_gaps, pid, updated, indexes=gap_indexes)
            elif isinstance(problems, dict) and slug in problems:
                _upsert_gap_list(problems[slug].get("gaps"), pid, updated, indexes=gap_indexes)
            touched.add(slug)
    if touched:
        cache = getattr(app, "BOARD_CACHE", None)
        if cache is not None and hasattr(cache, "invalidate_scope_refs"):
            for slug in touched:
                desk_obj = desks.get(slug)
                if desk_obj is not None:
                    cache.invalidate_scope_refs(desk_obj)
    return touched


def _invalidate_desk_cache(
    app: Any,
    desk_obj: Any,
    *,
    verdicts: bool = False,
    soft: bool = False,
    trigger_refresh: bool = False,
    rejection: bool = False,
) -> None:
    """Invalidate a desk's board cache, tolerating legacy test mocks without a `soft` kwarg."""
    snapshots = getattr(getattr(app, "BOARD_CACHE", None), "snapshots", None)
    warm = trigger_refresh and isinstance(snapshots, dict) and desk_obj in snapshots
    inv = getattr(app, "invalidate_desk_cache", None)
    local = getattr(app, "invalidate_rejection", None) if rejection else None
    if callable(local):
        local(desk_obj)
    elif callable(inv):
        if soft:
            try:
                inv(desk_obj, verdicts=verdicts, soft=True)
            except TypeError:
                inv(desk_obj, verdicts=verdicts)
        else:
            inv(desk_obj, verdicts=verdicts)
    if warm and callable(getattr(app, "research_status", None)):
        try:
            from .. import board as _board
        except ImportError:
            from web import board as _board  # type: ignore[no-redef]
        _board.trigger_background_refresh(app, desk_obj)


def _apply_control_plane_proof_imports(
    app: Any,
    store: PlatformStore,
    *,
    relpaths: list[str] | set[str] | tuple[str, ...] | None = None,
) -> set[str]:
    """Scan control-plane/proofs/ for verified Lean imports and sync edges into live DESKS + gap lists."""
    desks = getattr(app, "DESKS", None) or {}
    proofs_dir = getattr(store, "proofs_dir", None)
    if not desks or not proofs_dir:
        return set()
    touched_by_desk = apply_runtime_proof_imports(desks, proofs_dir, relpaths=relpaths)
    if not touched_by_desk:
        return set()
    goldbach_gaps = getattr(app, "GAPS", None)
    problems = getattr(app, "PROBLEMS", None)
    gap_indexes: dict[int, dict[str, int]] = {}
    for slug, tids in touched_by_desk.items():
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
        for tid in tids:
            gap = desk_obj.gaps.get(tid)
            if gap is None:
                continue
            if slug == "goldbach":
                _upsert_gap_list(goldbach_gaps, tid, gap, indexes=gap_indexes)
            elif isinstance(problems, dict) and slug in problems:
                _upsert_gap_list(problems[slug].get("gaps"), tid, gap, indexes=gap_indexes)
    cache = getattr(app, "BOARD_CACHE", None)
    if cache is not None and hasattr(cache, "invalidate_scope_refs"):
        for slug in touched_by_desk:
            desk_obj = desks.get(slug)
            if desk_obj is not None:
                cache.invalidate_scope_refs(desk_obj)
    return set(touched_by_desk.keys())


def _sitewide_desk_points_ttl(store: PlatformStore) -> float:
    raw = os.getenv("GOLDBACH_SCORING_POINTS_CACHE_TTL")
    if raw is not None and raw.strip() != "":
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    # On PostgreSQL, cache the single sitewide aggregation briefly (30s) so bursts of
    # /prepare and /submit-direct stay sub-millisecond; on SQLite keep instant reads (0s).
    return 30.0 if getattr(store._conn, "pg", None) is not None else 0.0


def _query_three_db_desk_points_maps(store: PlatformStore) -> tuple[dict[str, float], dict[int, float]]:
    """Aggregate sitewide Desk leaderboard/wallet points from the merged core + activity DBs."""
    now = int(time.time())
    credit_points = _reductions.CREDIT_POINTS if _reductions is not None else 1
    sql = f"""
        {ScoringMixin.qualified_acceptances_cte(sitewide=True)}
        , credited_all AS (
            SELECT handle, github_uid, points FROM qualified WHERE actor_pos = 1
            UNION ALL
            SELECT handle, github_uid, credit AS points
            FROM main.posted_reward_shares
            WHERE credited_at <= ?
            UNION ALL
            SELECT l.handle, l.github_uid, {credit_points} AS points
            FROM main.desk_reductions AS r
            JOIN main.goldbach_leases AS l ON l.desk = r.desk AND l.run_id = r.run
            WHERE l.kind = 'cut' AND l.verdict = 'ACCEPTED' AND r.reason IS NULL
              AND EXISTS (SELECT 1 FROM main.cut_premises AS p WHERE p.desk = r.desk AND p.run = r.run)
              AND l.finished_at <= ?
            UNION ALL
            SELECT handle, github_uid, points
            FROM main.point_adjustments
            WHERE effective_at <= ?
        )
        SELECT lower(COALESCE(handle, '')) AS norm_handle,
               COALESCE(github_uid, 0) AS uid,
               COALESCE(SUM(points), 0) AS pts
        FROM credited_all
        GROUP BY lower(COALESCE(handle, '')), COALESCE(github_uid, 0)
    """
    by_handle: dict[str, float] = {}
    by_uid: dict[int, float] = {}
    from .. import impact as impact_score
    with store._read_core(short=False) as db:
        rows = db.execute(sql, (now, now, now, now)).fetchall()
        impact_totals = impact_score.site_totals(db, now)
    for row in rows:
        norm = str(row[0] or "").strip().lower()
        uid = int(row[1] or 0)
        pts = float(row[2] or 0.0)
        if norm:
            by_handle[norm] = by_handle.get(norm, 0.0) + pts
        if uid > 0:
            by_uid[uid] = by_uid.get(uid, 0.0) + pts
    for uid, item in impact_totals.items():
        pts = float(item["total"])
        if uid > 0:
            by_uid[uid] = by_uid.get(uid, 0.0) + pts
        norm = str(item.get("handle") or "").strip().lower()
        if norm:
            by_handle[norm] = by_handle.get(norm, 0.0) + pts

    lifecycle = getattr(store, "three_db_lifecycle", None)
    if lifecycle is not None:
        try:
            with lifecycle.activity_reader() as act_db:
                hb_rows = act_db.execute(
                    """
                    SELECT lower(COALESCE(handle, '')) AS norm_handle,
                           COALESCE(github_uid, 0) AS uid,
                           COALESCE(SUM(points), 0) AS pts
                    FROM display_heartbeat_credits
                    WHERE credited_at <= ?
                    GROUP BY lower(COALESCE(handle, '')), COALESCE(github_uid, 0)
                    """,
                    (now,),
                ).fetchall()
            for row in hb_rows:
                norm = str(row[0] or "").strip().lower()
                uid = int(row[1] or 0)
                pts = float(row[2] or 0.0)
                if norm:
                    by_handle[norm] = by_handle.get(norm, 0.0) + pts
                if uid > 0:
                    by_uid[uid] = by_uid.get(uid, 0.0) + pts
        except Exception:
            LOG.warning("Failed to read display_heartbeat_credits for scoring tiers", exc_info=True)
    return by_handle, by_uid


def bind_scoring_tiers(
    store: PlatformStore,
    desks: dict[str, Any],
    *,
    app_view: Any = None,
) -> Any:
    """Wire sitewide contributor points lookup and Desk scoring-tier evaluator for all modes."""
    cache_lock = threading.Lock()
    refresh_lock = threading.Lock()
    stop_event = threading.Event()
    # Single immutable snapshot tuple (expires_at_mono, by_handle, by_uid) | None
    # so lock-free fast-path reads never observe torn writes across fields.
    cached_snapshot: list[tuple[float, dict[str, float], dict[int, float]] | None] = [None]
    refreshing: list[bool] = [False]
    bg_threads: list[threading.Thread] = []

    def _refresh_points_maps(
        ttl: float,
        *,
        skip_if_loaded: bool = False,
    ) -> tuple[dict[str, float], dict[int, float]]:
        with refresh_lock:
            snap = cached_snapshot[0]
            if skip_if_loaded and snap is not None:
                return snap[1], snap[2]
            if stop_event.is_set():
                return (snap[1], snap[2]) if snap is not None else ({}, {})
            by_handle, by_uid = _query_three_db_desk_points_maps(store)
            expires = (time.monotonic() + ttl) if ttl > 0.0 else 0.0
            with cache_lock:
                cached_snapshot[0] = (expires, by_handle, by_uid)
            return by_handle, by_uid

    def _start_bg_refresh(ttl: float) -> None:
        def _bg() -> None:
            try:
                _refresh_points_maps(ttl)
            except Exception:
                if not stop_event.is_set():
                    LOG.warning("Background scoring-tier points refresh failed", exc_info=True)
            finally:
                with cache_lock:
                    refreshing[0] = False
                    bg_threads[:] = [
                        t for t in bg_threads if t is not threading.current_thread() and t.is_alive()
                    ]

        thread = threading.Thread(target=_bg, name="scoring-points-refresh", daemon=True)
        with cache_lock:
            if stop_event.is_set():
                refreshing[0] = False
                return
            bg_threads.append(thread)
        try:
            thread.start()
        except BaseException:
            with cache_lock:
                refreshing[0] = False
                bg_threads[:] = [t for t in bg_threads if t is not thread and t.is_alive()]
            raise

    def _stop_bg_refresh(timeout: float | None = 2.0) -> None:
        stop_event.set()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        with cache_lock:
            active = [t for t in bg_threads if t.is_alive() and t is not threading.current_thread()]
        for thread in active:
            if deadline is None:
                thread.join()
            else:
                rem = max(0.0, deadline - time.monotonic())
                thread.join(timeout=rem)
        # Also drain any in-flight foreground cold_miss / ttl==0 scan holding refresh_lock
        # before store.close() shuts down the PostgreSQL pool.
        if deadline is None:
            with refresh_lock:
                pass
        else:
            rem = max(0.0, deadline - time.monotonic())
            if refresh_lock.acquire(timeout=rem):
                refresh_lock.release()

    def _warm_scoring_points_cache() -> None:
        """Warm a cold PG points cache outside store._tx() so webhooks never see empty maps."""
        if getattr(store, "three_db_lifecycle", None) is None or stop_event.is_set():
            return
        if cached_snapshot[0] is not None:
            return
        ttl = _sitewide_desk_points_ttl(store)
        if ttl <= 0.0:
            return
        owns_refresh_flag = False
        with cache_lock:
            if cached_snapshot[0] is not None or stop_event.is_set():
                return
            if not refreshing[0]:
                refreshing[0] = True
                owns_refresh_flag = True
        try:
            _refresh_points_maps(ttl, skip_if_loaded=True)
        finally:
            if owns_refresh_flag:
                with cache_lock:
                    refreshing[0] = False

    def current_contributor_points(handle: str, github_uid: int | None = None) -> int:
        norm = str(handle or "").strip().lower()
        uid = int(github_uid) if isinstance(github_uid, int) and github_uid > 0 else 0
        if not norm and uid <= 0:
            return 0

        if getattr(store, "three_db_lifecycle", None) is not None:
            ttl = _sitewide_desk_points_ttl(store)
            now_mono = time.monotonic()
            if ttl > 0.0:
                snap = cached_snapshot[0]
                if snap is not None and now_mono < snap[0]:
                    by_handle, by_uid = snap[1], snap[2]
                else:
                    start_bg = False
                    cold_miss = False
                    owns_refresh_flag = False
                    with cache_lock:
                        now_mono = time.monotonic()
                        snap = cached_snapshot[0]
                        if snap is not None:
                            by_handle, by_uid = snap[1], snap[2]
                            if now_mono >= snap[0] and not refreshing[0] and not stop_event.is_set():
                                refreshing[0] = True
                                start_bg = True
                        elif getattr(store, "_tx_thread", None) == threading.get_ident():
                            # Never hold store._lock + pg_advisory_xact_lock for a cold multi-second sitewide scan.
                            by_handle, by_uid = {}, {}
                            if not refreshing[0] and not stop_event.is_set():
                                refreshing[0] = True
                                start_bg = True
                        else:
                            cold_miss = True
                            if not refreshing[0]:
                                refreshing[0] = True
                                owns_refresh_flag = True
                    if start_bg:
                        _start_bg_refresh(ttl)
                    elif cold_miss:
                        # Run the cold scan under refresh_lock (never cache_lock) so concurrent
                        # _tx_thread callers never stall behind a multi-second sitewide scan.
                        try:
                            by_handle, by_uid = _refresh_points_maps(ttl, skip_if_loaded=True)
                        finally:
                            if owns_refresh_flag:
                                with cache_lock:
                                    refreshing[0] = False
            else:
                by_handle, by_uid = _refresh_points_maps(0.0)
            total = max(by_handle.get(norm, 0.0) if norm else 0.0, by_uid.get(uid, 0.0) if uid > 0 else 0.0)
            return max(0, int(total))

        active_desks = (getattr(app_view, "DESKS", None) if app_view is not None else None) or desks
        board_cache = getattr(app_view, "BOARD_CACHE", None) if app_view is not None else None
        rankings_fn = None
        if board_cache is not None:
            try:
                from ..share import rankings_snapshot as rankings_fn
            except Exception:
                rankings_fn = None
        total = 0.0
        for desk_obj in (active_desks or {}).values():
            try:
                if board_cache is not None and rankings_fn is not None:
                    rankings, _ = rankings_fn(board_cache, desk_obj)
                    rows = (rankings or {}).get("all_time") or ()
                else:
                    status = desk_obj.public_status()
                    rows = ((status or {}).get("rankings") or {}).get("all_time") or ()
            except Exception:
                continue
            for row in rows:
                if norm and str(row.get("handle") or "").strip().lower() == norm:
                    total += float(row.get("points") or 0)
                    break
        return max(0, int(total))

    def evaluate_desk_scoring_tier(
        handle: str,
        github_uid: int | None,
        raw_points: int,
        kind: str = "prove",
    ) -> dict[str, Any]:
        from . import scoring_tiers

        return scoring_tiers.evaluate_for_store(
            store,
            handle=handle,
            github_uid=github_uid,
            task_raw_points=raw_points,
            kind=kind,
        )

    def prefetch_desk_scoring_tier(handle: str, github_uid: int | None):
        from . import scoring_tiers

        return scoring_tiers.prefetch_for_store(
            store,
            handle=handle,
            github_uid=github_uid,
        )

    evaluate_desk_scoring_tier.prefetch = prefetch_desk_scoring_tier

    store.contributor_points_fn = current_contributor_points
    store.desk_scoring_tier_evaluator = evaluate_desk_scoring_tier
    store._stop_scoring_points_refresh = _stop_bg_refresh
    store._warm_scoring_points_cache = _warm_scoring_points_cache
    for desk_obj in desks.values():
        try:
            desk_obj.scoring_tier_evaluator = evaluate_desk_scoring_tier
        except AttributeError:
            pass
    return evaluate_desk_scoring_tier


def seed_tasks_from_desks(
    store: PlatformStore,
    desks: dict[str, Any],
    *,
    catalogue_docs: dict[str, dict[str, Any]] | None = None,
    verified_imports_map: dict[str, str] | None = None,
    app_view: Any = None,
) -> int:
    """Idempotently sync tasks & routes from existing DESKS into PlatformStore without touching proofs_dir."""
    if any(getattr(desk, "three_db_lifecycle", None) is not None for desk in desks.values()):
        raise ValueError("三库工作副本不能执行旧式种子同步和二次写锁流程")
    now = int(time.time())
    vmap = verified_imports_map if verified_imports_map is not None else {}
    docs = catalogue_docs or {}
    imported = 0

    def desk_status(tid, mod, gap, proved_in_desk, refuted_in_desk=frozenset()):
        ref = gap.get("refutation") if isinstance(gap, dict) else None
        if tid in refuted_in_desk or (isinstance(ref, dict) and ref.get("status") == "verified"):
            return "refuted"
        if tid in proved_in_desk or mod in vmap:
            return "proved"
        return "closed" if gap.get("claims_closed") else "open"

    def close_if_open(tid, slug, mod, status):
        resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
        reason = (
            "seed_claims_closed" if status == "closed"
            else "seed_refuted" if status == "refuted"
            else ""
        )
        now_close = int(time.time())
        open_row = store._conn.execute(
            "SELECT metadata_json FROM tasks WHERE id=? AND origin='seed' AND status='open'",
            (tid,),
        ).fetchone()
        if not open_row:
            return
        settled_meta = store._stamp_settled_meta(open_row["metadata_json"], now_close)
        store._conn.execute(
            """
            UPDATE tasks SET status=?, closed_reason=?, resolved_module=?, resolved_sha256=?,
                canonical_submission_id=?, metadata_json=?, updated_at=?
            WHERE id=? AND origin='seed' AND status='open'
            """,
            (status, reason, *resolution, settled_meta, now_close, tid),
        )

    def current_desk_status(task: sqlite3.Row) -> str:
        # The store calls this under its lock before awarding a seed task, which the Desk may have solved since import.
        desk = desks.get(task["desk"])
        proved: set[str] = set()
        refuted: set[str] = set()
        static_gaps = getattr(desk, "gaps", None) or {}
        gap: dict[str, Any] = static_gaps.get(task["id"], {})
        if desk is not None:
            try:
                with desk.transaction() as conn:
                    proved = set(desk.proved_gaps(conn))
                    refuted = _desk_refuted_gaps(conn)
                    if not gap and conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cut_tasks'"
                    ).fetchone():
                        crow = conn.execute(
                            "SELECT descriptor FROM cut_tasks WHERE id = ?", (task["id"],)
                        ).fetchone()
                        if crow is not None:
                            parsed = _parse_cut_descriptor(crow[0])
                            if parsed is not None:
                                gap = parsed
                                if _reductions is not None:
                                    try:
                                        if task["id"] in _reductions.inactive_tasks(conn, static_gaps):
                                            gap = {**gap, "claims_closed": True}
                                    except (sqlite3.Error, ValueError, KeyError):
                                        pass
            except sqlite3.Error:
                pass
        status = desk_status(task["id"], task["module"], gap, proved, refuted)
        if status != "open":
            close_if_open(task["id"], task["desk"], task["module"], status)
        return status

    bind_scoring_tiers(store, desks, app_view=app_view)

    with store._tx():
        store.desk_task_status = current_desk_status
        dynamic_task_ids = {
            r[0] for r in store._conn.execute("SELECT id FROM tasks WHERE origin != 'seed'").fetchall()
        }
        for slug, desk_obj in desks.items():
            store._conn.execute(
                "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                (slug, slug, slug, now),
            )
            doc = docs.get(slug) or {}
            for tr in doc.get("tracks") or doc.get("roadmap") or []:
                rid = str(tr.get("id", "")).strip()
                if not rid or not policy.ROUTE_ID_RE.fullmatch(rid):
                    continue
                title = tr.get("title") or {}
                desc = tr.get("description") or {}
                store._conn.execute(
                    """
                    INSERT OR IGNORE INTO routes(desk, id, title_zh, title_en, description_zh, description_en, feeds_json, created_at)
                    VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (
                        slug, rid,
                        title.get("zh", rid) if isinstance(title, dict) else str(title),
                        title.get("en", rid) if isinstance(title, dict) else str(title),
                        desc.get("zh", "") if isinstance(desc, dict) else str(desc),
                        desc.get("en", "") if isinstance(desc, dict) else str(desc),
                        json.dumps(tr.get("feeds") or []),
                        now,
                    ),
                )

            proved_in_desk: set[str] = set()
            refuted_in_desk: set[str] = set()
            gaps_map = getattr(desk_obj, "gaps", {}) or {}
            legacy_cut_map: dict[str, dict[str, Any]] = {}
            try:
                with desk_obj.transaction() as dconn:
                    proved_in_desk = set(desk_obj.proved_gaps(dconn))
                    refuted_in_desk = _desk_refuted_gaps(dconn)
                    legacy_cut_map = _desk_cut_descriptors(dconn, gaps_map)
            except Exception:
                proved_in_desk = set()
                refuted_in_desk = set()
                legacy_cut_map = {}

            seed_entries = [
                *((gap, False) for gap in gaps_map.values()),
                *((gap, True) for gap in legacy_cut_map.values()),
            ]
            for gap, is_legacy_cut in seed_entries:
                if not isinstance(gap, dict):
                    continue
                tid = str(gap.get("id", "")).strip()
                mod = str(gap.get("module", "")).strip()
                fpath = str(gap.get("file", "")).strip()
                stmt = policy.normalize_statement(str(gap.get("statement", "")))
                if not (tid and mod and fpath and stmt):
                    continue
                if not fpath.startswith("lean/Conjectures/") or not fpath.endswith(".lean"):
                    continue
                try:
                    policy.safe_join(store.proofs_dir, fpath)
                except ValueError:
                    continue
                status = desk_status(tid, mod, gap, proved_in_desk, refuted_in_desk)
                resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
                closed_reason = (
                    "seed_claims_closed" if status == "closed"
                    else "seed_refuted" if status == "refuted"
                    else ""
                )
                meta = {
                    "plain_statement": gap.get("plain_statement") or {},
                    "brief": gap.get("brief") or {},
                    "source": gap.get("source") or "",
                    "program": gap.get("program") or "",
                    "role": gap.get("role") if gap.get("role") in _VALID_ROLES else "lemma",
                }
                if gap.get("challenge_only"):
                    meta["challenge_only"] = True
                if is_legacy_cut:
                    meta["legacy_cut_task"] = True
                static_deps = [d for d in (gap.get("depends_on") or []) if isinstance(d, str)]
                cur = store._conn.execute(
                    """
                    INSERT OR IGNORE INTO tasks(
                        id, desk, route_id, module, file, statement, statement_sha256,
                        origin, depth, status, closed_reason, points_base, opened_at,
                        depends_on_json, imports_json, metadata_json, author_handle,
                        lean_checked_at, resolved_module, resolved_sha256,
                        canonical_submission_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        tid, slug, str(gap.get("track") or gap.get("route") or "default"),
                        mod, fpath, stmt, policy.sha256_text(stmt),
                        "seed", int(gap.get("depth") or 0), status, closed_reason,
                        1, now,
                        json.dumps(static_deps),
                        json.dumps(gap.get("imports") or []),
                        json.dumps(meta, ensure_ascii=False),
                        "seed-import", now,
                        *resolution,
                        now, now,
                    ),
                )
                if cur.rowcount:
                    imported += 1
                else:
                    if status != "open":
                        close_if_open(tid, slug, mod, status)
                    else:
                        reopen_row = store._conn.execute(
                            """
                            SELECT metadata_json FROM tasks
                            WHERE id=? AND origin='seed' AND status='closed' AND closed_reason='seed_claims_closed'
                            """,
                            (tid,),
                        ).fetchone()
                        if reopen_row:
                            cleared_meta = store._stamp_settled_meta(reopen_row["metadata_json"], None, clear=True)
                            store._conn.execute(
                                """
                                UPDATE tasks SET status='open', closed_reason='', metadata_json=?, updated_at=?
                                WHERE id=? AND origin='seed' AND status='closed' AND closed_reason='seed_claims_closed'
                                """,
                                (cleared_meta, now, tid),
                            )
                    existing_row = store._conn.execute(
                        "SELECT origin, status, updated_at, depends_on_json, metadata_json FROM tasks WHERE id=?",
                        (tid,),
                    ).fetchone()
                    if existing_row and existing_row["origin"] == "seed":
                        existing_meta = json.loads(existing_row["metadata_json"] or "{}")
                        if not existing_meta.get("deps_overridden"):
                            cp_deps = json.loads(existing_row["depends_on_json"] or "[]")
                            cp_dynamic_deps = [d for d in cp_deps if d in dynamic_task_ids]
                            if cp_dynamic_deps:
                                merged_deps = list(dict.fromkeys([*static_deps, *cp_dynamic_deps]))
                                existing_meta["deps_overridden"] = True
                                if existing_row["status"] != "open" and existing_row["updated_at"]:
                                    existing_meta.setdefault("settled_at", int(existing_row["updated_at"]))
                                store._conn.execute(
                                    "UPDATE tasks SET depends_on_json=?, metadata_json=?, updated_at=? WHERE id=?",
                                    (json.dumps(merged_deps), json.dumps(existing_meta, ensure_ascii=False), now, tid),
                                )
                            elif cp_deps != static_deps:
                                if existing_row["status"] != "open" and existing_row["updated_at"]:
                                    existing_meta.setdefault("settled_at", int(existing_row["updated_at"]))
                                    store._conn.execute(
                                        "UPDATE tasks SET depends_on_json=?, metadata_json=?, updated_at=? WHERE id=?",
                                        (json.dumps(static_deps), json.dumps(existing_meta, ensure_ascii=False), now, tid),
                                    )
                                else:
                                    store._conn.execute(
                                        "UPDATE tasks SET depends_on_json=?, updated_at=? WHERE id=?",
                                        (json.dumps(static_deps), now, tid),
                                    )
            try:
                to_reset: list[tuple[str]] = []
                with desk_obj.transaction(write=False) as dconn:
                    if dconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_leases'"
                    ).fetchone():
                        orphans = dconn.execute(
                            """
                            SELECT token_hash, head FROM goldbach_leases
                            WHERE pr = 0 AND received_at IS NOT NULL AND checking_at IS NOT NULL
                              AND run_id IS NULL AND verdict IS NULL
                              AND released_at IS NULL AND finished_at IS NULL
                            """
                        ).fetchall()
                        to_reset = [
                            (r[0],)
                            for r in orphans
                            if r[1] and not store._conn.execute(
                                "SELECT 1 FROM jobs WHERE json_extract(payload_json, '$.desk_submission_id') = ? LIMIT 1",
                                (r[1],),
                            ).fetchone()
                        ]
                if to_reset:
                    with desk_obj.transaction(write=True) as dconn:
                        dconn.executemany(
                            "UPDATE goldbach_leases SET received_at = NULL, checking_at = NULL WHERE token_hash = ?",
                            to_reset,
                        )
            except sqlite3.Error:
                pass
    return imported


def _deterministic_run_id(key: str, *, timestamp: int | float | None = None) -> int:
    """Stable 16-digit microsecond-scale run_id compatible with legacy CI ORDER BY run_id DESC."""
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    base_sec = int(timestamp) if timestamp and int(timestamp) > 1_000_000_000 else int(time.time())
    # Epoch seconds * 10^6 + deterministic microsecond offset (16 digits, well inside 2^53 JS safe integers).
    return base_sec * 1_000_000 + (int.from_bytes(digest[:3], "big") % 1_000_000)


def _job_timestamp(job: dict[str, Any]) -> int | None:
    for field in ("finished_at", "updated_at", "created_at"):
        val = job.get(field)
        if isinstance(val, (int, float)) and val > 1_000_000_000:
            return int(val)
    return None


def _require_binding(condition, message="三库回调缺少唯一、有效的提交绑定"):
    if not condition:
        raise ValueError(message)


def _merged_workspace(app, store):
    """Never trust a callback from a separate platform file or an open writer."""
    desks = getattr(app, "DESKS", None) or {}
    lifecycles = [getattr(desk, "three_db_lifecycle", None) for desk in desks.values()]
    service = next((item for item in lifecycles if item is not None), None)
    if service is None:
        return None
    _require_binding(hasattr(store, "_lock") and hasattr(store, "_conn"),
                     "三库回调缺少同批次的控制面连接")
    _require_binding(all(item and item.core_path == service.core_path and
                         item._workspace == service._workspace for item in lifecycles),
                     "禁止混用旧桌或不同三库工作副本")
    with store._lock:
        db = store._conn
        _require_binding(not db.in_transaction, "请先提交控制面事务，禁止在写锁内回调")
        from ..core_postgres import Connection, binding
        if isinstance(db, Connection):
            _require_binding(binding(service.core_path) == (db.schema, db.workspace))
            filename = db.path
        else:
            filename = next((r[2] for r in db.execute("PRAGMA database_list") if r[1] == "main"), "")
        _require_binding(filename and Path(filename).resolve() == service.core_path
                         and service._identity(db) == service._workspace,
                         "三库回调只能读取同批次的核心工作副本")
    return service


def _bound_submission(db, job_id, slug, outcome):
    """Read the authoritative job, submission and receipt under one core writer lock."""
    row = db.execute("""
        SELECT j.id AS job_id,j.state AS job_state,j.stage,j.payload_json,j.result_json,
               j.finished_at AS job_finished,s.id AS sub_id,s.desk,s.task_id,s.kind,s.module,
               s.entry_file,s.files_json,s.handle AS submitter,s.state AS sub_state,s.diagnostic,
               t.task_rev AS current_rev,t.statement_sha256 AS task_sha,t.status,t.closing_event,
               t.canonical_submission_id,t.resolved_module,t.resolved_sha256
        FROM main.jobs j JOIN main.submissions s ON s.id=j.target_id AND s.desk=j.desk
             AND s.actor_id=j.owner_actor_id
        JOIN main.tasks t ON t.id=s.task_id AND t.desk=s.desk
        WHERE j.id=? AND j.kind='verify' AND j.desk=?
    """, (job_id, slug)).fetchone()
    _require_binding(row and row["kind"] in ("prove", "refute") and row["job_finished"]
                     and row["stage"] == row["sub_state"]
                     and row["closing_event"] is None and row["status"] in ("open", "proved", "refuted"))
    payload = json.loads(row["payload_json"])
    _require_binding(isinstance(payload, dict))
    head = payload.get("desk_submission_id")
    _require_binding(isinstance(head, str) and re.fullmatch("[0-9a-f]{40}", head))
    files = json.loads(row["files_json"])
    required = dict(desk=slug, submission_id=row["sub_id"], task_id=row["task_id"],
                    kind=row["kind"], module=row["module"], entry_file=row["entry_file"],
                    statement_sha256=row["task_sha"], files=files)
    _require_binding(all(payload.get(key) == value for key, value in required.items())
                     and payload.get("task_rev", row["current_rev"]) == row["current_rev"])
    _require_binding(isinstance(files, list) and files and all(isinstance(f, dict) and
                     isinstance(f.get("path"), str) and isinstance(f.get("sha256"), str)
                     and re.fullmatch("[0-9a-f]{64}", f["sha256"]) for f in files))
    hashes = {f["path"]: f["sha256"] for f in files}
    _require_binding(len(hashes) == len(files) and row["entry_file"] in hashes
                     and policy.relpath_to_module(row["entry_file"]) == row["module"])
    digest = hashes[row["entry_file"]] if len(files) == 1 else submission_files_digest(files)
    jobs = db.execute("""SELECT id FROM main.jobs WHERE kind='verify' AND desk=?
        AND json_extract(payload_json,'$.desk_submission_id')=? LIMIT 2""", (slug, head)).fetchall()
    _require_binding(len(jobs) == 1 and jobs[0][0] == job_id, "三库回执对应多个核验作业")
    leases = db.execute("""SELECT * FROM main.goldbach_leases
        WHERE desk=? AND pr=0 AND head=? LIMIT 2""", (slug, head)).fetchall()
    _require_binding(len(leases) == 1, "三库回执缺失或重复")
    lease = leases[0]
    _require_binding(lease["gap"] == row["task_id"] and lease["kind"] == row["kind"]
                     and lease["statement_sha256"] == row["task_sha"]
                     and lease["task_rev"] == row["current_rev"]
                     and lease["handle"].casefold() == row["submitter"].casefold()
                     and lease["target_module"] == row["module"] and lease["source_sha256"] == digest
                     and lease["submitted_at"] is not None and lease["receipt_id"] in (None, head)
                     and (lease["reward_pool_id"] is None or lease["receipt_id"] == head),
                     "三库回执的任务、版本、作者或文件不匹配")
    if outcome == "cancelled":
        _require_binding(row["job_state"] == "cancelled" and row["sub_state"] in ("cancelled", "superseded"))
    else:
        result = json.loads(row["result_json"] or "{}")
        _require_binding(isinstance(result, dict) and result.get("verdict") == outcome
                         and row["job_state"] == ("failed" if outcome == "error" else "completed")
                         and row["sub_state"] in (("accepted", "superseded") if outcome == "accepted" else (outcome,)))
    if outcome == "accepted":
        _require_binding(row["status"] == ("proved" if row["kind"] == "prove" else "refuted"))
        proof = db.execute("""SELECT * FROM main.verified_proofs
            WHERE module=? AND desk=? AND task_id=? AND submission_id=? AND entry_sha256=?""",
            (row["resolved_module"], slug, row["task_id"], row["canonical_submission_id"],
             row["resolved_sha256"])).fetchone()
        _require_binding(proof and (row["sub_state"] == "superseded") ==
                         (row["sub_id"] != row["canonical_submission_id"]))
        if row["sub_state"] == "accepted":
            _require_binding(proof["module"] == row["module"] and proof["entry_file"] == row["entry_file"]
                             and proof["entry_sha256"] == hashes[row["entry_file"]])
    return row, lease, hashes


RECEIPT_EVENT = "platform.receipt.v1"


def queue_bound_job(db, job, outcome, now, *, files=()):
    """Persist retry work in the same transaction as the webhook deduplication row."""
    data = json.loads(job["payload_json"])
    bound = bool(data.get("desk_submission_id"))
    if bound:
        _bound_submission(db, job["id"], job["desk"], outcome)
    elif not files and outcome != "rejected":
        return
    # No proof source or credential is copied into the outbox. Only file paths,
    # digests, and job IDs are needed to reconstruct a lost post-commit write.
    payload = dict(job_id=job["id"], outcome=outcome, bound=bound, files=files)
    db.execute("""INSERT INTO core_outbox(event_id,kind,payload_json,created_at)
        VALUES(lower(hex(randomblob(16))),?,?,?)""",
        (RECEIPT_EVENT, json.dumps(payload, separators=(",", ":")), now))


def _restore_proofs(store, payload, *, verified_map: dict[str, str] | None = None) -> bool:
    from .persistence.vault import atomic_copy_path, atomic_write_bytes

    if not payload["files"]:
        return False
    job = store.get_job(payload["job_id"], viewer={"actor_id": 0, "scopes": ["admin"]})
    _require_binding(job["state"] == "completed" and job["result"].get("verdict") == "accepted")
    needs_index = False
    for rel, expected in payload["files"]:
        module = policy.relpath_to_module(rel)
        dest = policy.safe_join(store.proofs_dir, rel)
        with store._lock:
            proof = store._conn.execute("""SELECT entry_sha256,desk FROM verified_proofs
                WHERE entry_file=? AND module=?""", (rel, module)).fetchone()
        _require_binding(proof and tuple(proof) == (expected, job["desk"]))
        if verified_map is None or verified_map.get(module) != expected:
            needs_index = True
        if dest.exists() and policy.sha256_file(dest) == expected:
            continue
        if job["kind"] == "assembly":
            data = job["payload"]["sources"][rel].encode()
            _require_binding(policy.sha256_bytes(data) == expected, "缺失的证明与原始提交不一致")
            atomic_write_bytes(dest, data)
        else:
            root = policy.safe_join(store.submissions_dir, job["target_id"])
            source = policy.safe_join(root, rel)
            _require_binding(policy.sha256_file(source) == expected, "缺失的证明与原始提交不一致")
            atomic_copy_path(dest, source)
    if needs_index:
        store._rebuild_verified_index()
    return needs_index


def _pending_receipt_rows(store, target_job: str | None) -> list[Any]:
    with store._lock:
        # As in sync_task_fences, keep SQLite's pending index usable for ordered replay.
        if target_job:
            return store._conn.execute(
                """SELECT payload_json FROM core_outbox
                   WHERE kind=? AND processed_at IS NULL
                     AND json_extract(payload_json,'$.job_id')=?
                   ORDER BY +seq""",
                (RECEIPT_EVENT, target_job),
            ).fetchall()
        return store._conn.execute(
            """SELECT payload_json FROM core_outbox
               WHERE kind=? AND processed_at IS NULL
               ORDER BY +seq""",
            (RECEIPT_EVENT,),
        ).fetchall()


def recover_bound_jobs(app, store, *, job_id: str | None = None, lock_timeout: float | None = None) -> int:
    if app is None or getattr(store, "three_db_lifecycle", None) is None:
        return 0
    _merged_workspace(app, store)
    target_job = str(job_id or "").strip() or None
    # Fast-path check: avoid lock contention and index parsing when nothing is pending.
    if not _pending_receipt_rows(store, target_job):
        return 0

    if target_job:
        lock = _acquire_job_recovery_lock(store, target_job, lock_timeout)
    else:
        lock = _full_recovery_lock(store)
        acquired = lock.acquire(timeout=lock_timeout) if lock_timeout is not None else lock.acquire()
        if not acquired:
            return 0
    try:
        pending = _pending_receipt_rows(store, target_job)
        if not pending:
            return 0
        payloads = [json.loads(row[0]) for row in pending]
        verified_map: dict[str, str] | None = None
        if any(p.get("files") for p in payloads) and hasattr(store, "get_verified_imports_map"):
            verified_map = store.get_verified_imports_map()
        processed = 0
        for payload in payloads:
            if _restore_proofs(store, payload, verified_map=verified_map):
                if hasattr(store, "get_verified_imports_map"):
                    verified_map = store.get_verified_imports_map()
            jid, outcome = payload["job_id"], payload["outcome"]
            if payload["bound"]:
                _sync_bound_job(app, store, jid, outcome)
            elif outcome == "rejected":
                job = store.get_job(jid, viewer={"actor_id": 0, "scopes": ["admin"]})
                sync_rejected_to_desk(app, store, jid, job["result"])
            else:
                sync_verified_to_desk(app, store, jid, {"verdict": outcome})
            processed += 1
        return processed
    finally:
        if target_job:
            _release_job_recovery_lock(store, target_job, lock)
        else:
            lock.release()


def reconcile_unsettled_bound_proofs(app, store):
    """Idempotently settle historical canonical bound proofs missing Desk verdicts/leases
    and backfill missing published_sha on already-settled archived bound leases.
    """
    if app is None or getattr(store, "three_db_lifecycle", None) is None:
        return {"settled": 0, "archived": 0}
    service = _merged_workspace(app, store)
    settled = 0
    archived = 0
    with store._lock:
        candidates = store._conn.execute("""
            SELECT j.id AS job_id, j.desk, t.id AS task_id, t.module, s.kind
            FROM main.tasks t
            JOIN main.submissions s
              ON s.id = t.canonical_submission_id AND s.desk = t.desk
            JOIN main.jobs j
              ON j.target_id = s.id AND j.desk = t.desk AND j.kind = 'verify'
            JOIN main.goldbach_leases l
              ON l.desk = j.desk AND l.pr = 0
             AND l.head = json_extract(j.payload_json, '$.desk_submission_id')
            WHERE t.status IN ('proved', 'refuted')
              AND t.closing_event IS NULL
              AND s.state = 'accepted'
              AND j.state = 'completed'
              AND l.released_at IS NULL
              AND l.verdict IS NULL
              AND l.finished_at IS NULL
            ORDER BY j.finished_at
        """).fetchall()
        unsettled = [
            row for row in candidates
            if store._conn.execute("""
                SELECT 1 FROM main.verdicts v
                WHERE v.desk = ?
                  AND json_extract(CAST(v.body AS TEXT), '$.lemma_id') = ?
                  AND json_extract(CAST(v.body AS TEXT), '$.verdict') = 'ACCEPTED'
                  AND coalesce(json_extract(CAST(v.body AS TEXT), '$.kind'), 'prove') = ?
                LIMIT 1
            """, (row["desk"], row["task_id"], row["kind"])).fetchone() is None
        ]
    for row in unsettled:
        if row["desk"] not in app.DESKS:
            continue
        job_id = row["job_id"]
        try:
            if _apply_bound_job(app, store, job_id, "accepted"):
                settled += 1
                emit_event(
                    "bound_proof_reconciled",
                    desk=row["desk"],
                    task_id=row["task_id"],
                    job_id=job_id,
                )
        except Exception as exc:
            emit_event(
                "bound_proof_reconcile_failed",
                level="WARNING",
                desk=row["desk"],
                task_id=row["task_id"],
                job_id=job_id,
                detail=repr(exc),
            )
    with store._lock:
        unarchived_leases = store._conn.execute("""
            SELECT j.desk, s.module, vp.archived_commit_sha, vp.archived_pr_url
            FROM main.tasks t
            JOIN main.submissions s
              ON s.id = t.canonical_submission_id AND s.desk = t.desk
            JOIN main.jobs j
              ON j.target_id = s.id AND j.desk = t.desk AND j.kind = 'verify'
            JOIN main.goldbach_leases l
              ON l.desk = j.desk AND l.pr = 0
             AND l.head = json_extract(j.payload_json, '$.desk_submission_id')
            JOIN main.verified_proofs vp
              ON vp.desk = t.desk AND vp.submission_id = s.id AND vp.module = s.module
            WHERE t.status IN ('proved', 'refuted')
              AND t.closing_event IS NULL
              AND s.state = 'accepted'
              AND j.state = 'completed'
              AND l.verdict = 'ACCEPTED'
              AND l.finished_at IS NOT NULL
              AND l.published_sha IS NULL
              AND vp.archived_commit_sha IS NOT NULL
              AND vp.archived_at IS NOT NULL
            ORDER BY j.finished_at
        """).fetchall()
    touched_desks = set()
    for row in unarchived_leases:
        if row["desk"] not in app.DESKS:
            continue
        try:
            n = _sync_bound_archives(app, service, [{
                "module": row["module"],
                "commit_sha": row["archived_commit_sha"],
                "pr_url": row["archived_pr_url"] or "",
            }])
            if n:
                archived += n
                touched_desks.add(row["desk"])
        except Exception as exc:
            emit_event(
                "bound_archive_reconcile_failed",
                level="WARNING",
                desk=row["desk"],
                module=row["module"],
                detail=repr(exc),
            )
    if touched_desks:
        invalidate_desk_views(app, touched_desks)
    return {"settled": settled, "archived": archived}


def _ack_job(store, job_id, outcome):
    # If the process stops before the ACK, the deterministic verdict and
    # receipt are checked (and never credited twice) on replay.
    with store._tx():
        store._conn.execute("""UPDATE core_outbox SET processed_at=?
            WHERE kind=? AND processed_at IS NULL AND json_extract(payload_json,'$.job_id')=?
                AND json_extract(payload_json,'$.outcome')=?""",
            (int(time.time()), RECEIPT_EVENT, job_id, outcome))


def _sync_bound_job(app, store, job_id, outcome, result=None):
    changed = _apply_bound_job(app, store, job_id, outcome, result)
    if getattr(store, "three_db_lifecycle", None) is not None:
        _ack_job(store, job_id, outcome)
    return changed


def _apply_bound_job(app, store, job_id, outcome, result=None):
    # Resolve the destination before taking a Desk writer. No store lock is
    # acquired while the writer is held. Revalidate every binding inside it.
    with store._lock:
        dest = store._conn.execute("SELECT desk FROM main.jobs WHERE id=?", (job_id,)).fetchone()
    desk = app.DESKS.get(dest[0]) if dest else None
    _require_binding(desk and desk.slug == dest[0])
    external = desk.prefetch_external_state() if outcome == "accepted" else None
    with desk.transaction(write=True) as scope:
        # The adapter's views intentionally hide revisions. Use the same
        # transaction for trusted, explicitly desk-qualified platform queries.
        db = scope._db
        job, lease, hashes = _bound_submission(db, job_id, desk.slug, outcome)
        if result:
            for key, expected in (("job_id", job_id), ("submission_id", job["sub_id"]),
                                  ("submission_state", job["sub_state"])):
                _require_binding(result.get(key, expected) == expected)
        key = (desk.slug, lease["token_hash"], lease["task_rev"])
        when = job["job_finished"]
        diag = (job["diagnostic"] or "")[:4000]
        if outcome in ("cancelled", "error"):
            _require_binding(lease["verdict"] is None and lease["finished_at"] is None)
            _require_binding(_valid_bound_lease_release(lease))
            reason = "superseded" if job["sub_state"] == "superseded" else "abandoned"
            if lease["released_at"] is not None:
                # Preserve an existing release timestamp/reason (e.g. desk.settle() marking a
                # competing non-pool lease superseded, or an explicit cancel/refusal) while
                # still recording the latest CI diagnostic idempotently.
                release = (lease["released_at"], lease["release_reason"])
            else:
                _require_binding(isinstance(when, int) and when > 0)
                release = (when, reason)
            if (lease["released_at"], lease["release_reason"], lease["private_diagnostic"]) == (*release, diag):
                return False
            updated = db.execute("""UPDATE main.goldbach_leases
                SET released_at=?, release_reason=?, private_diagnostic=?
                WHERE desk=? AND token_hash=? AND task_rev=?
                 AND released_at IS ? AND release_reason IS ?
                 AND verdict IS NULL AND finished_at IS NULL""",
                (*release, diag, *key, lease["released_at"], lease["release_reason"]))
            _require_binding(updated.rowcount == 1)
            check = db.execute("""SELECT released_at,release_reason,private_diagnostic
                FROM main.goldbach_leases WHERE desk=? AND token_hash=? AND task_rev=?""", key).fetchone()
            _require_binding(check and tuple(check) == (*release, diag))
        else:
            # A competing non-pool acceptance (desk.settle with reward_pool_id IS NULL),
            # a newer submission, or a concurrent user cancel/refusal may release an in-flight
            # lease before CI finishes. Preserve released_at/release_reason while still
            # recording the authoritative verdict (used for 50% concurrent-submission scoring
            # and private diagnostics).
            _require_binding(_valid_bound_lease_release(lease) and isinstance(when, int) and when > 0)
            # The legacy helper falls back to wall clock for small timestamps.
            # A replay must have the same ID even with a synthetic or old clock.
            seed = f"v3:bound:{job_id}:{job['sub_id']}".encode()
            run_id = when * 1_000_000 + int.from_bytes(hashlib.sha256(seed).digest()[:3], "big") % 1_000_000
            _require_binding(run_id < 2**63)
            verdict = outcome.upper()
            record = dict(lemma_id=job["task_id"], verdict=verdict, kind=job["kind"], module=job["module"],
                          run_id=run_id, run_attempt=1, provider="goldbach-v3-worker", head_sha=lease["head"],
                          task_rev=lease["task_rev"], submission_id=job["sub_id"], job_id=job_id, manifest=None)
            if outcome == "accepted":
                record["manifest"] = {"rests_on": [{"module": job["module"], "sha256": hashes[job["entry_file"]]}],
                                      "defs": []}
            else:
                record["diagnostic"] = diag
            raw = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            existing = db.execute("SELECT body FROM main.verdicts WHERE desk=? AND run_id=? AND attempt=1",
                                  (desk.slug, run_id)).fetchone()
            if existing:
                _require_binding(existing[0] == raw and lease["verdict"] == verdict
                                 and lease["run_id"] == run_id and lease["finished_at"] == when,
                                 "三库裁决重放与原记录不一致")
                return False
            _require_binding(lease["verdict"] is None and lease["finished_at"] is None
                             and lease["run_id"] in (None, run_id))
            db.execute("INSERT INTO main.verdicts(desk,run_id,attempt,body) VALUES(?,?,1,?)",
                       (desk.slug, run_id, raw))
            updated = db.execute("""UPDATE main.goldbach_leases
                SET run_id=?, verdict=?, finished_at=?, private_diagnostic=?
                WHERE desk=? AND token_hash=? AND task_rev=? AND finished_at IS NULL AND verdict IS NULL""",
                (run_id, verdict, when, diag, *key))
            _require_binding(updated.rowcount == 1)
            if outcome == "accepted":
                desk.record_verdict(record, scope, external_state=external)
            check = db.execute("""SELECT l.verdict,l.finished_at,v.body FROM main.goldbach_leases l
                JOIN main.verdicts v USING(desk,run_id)
                WHERE l.desk=? AND l.token_hash=? AND l.task_rev=? AND l.run_id=? AND v.attempt=1""",
                (*key, run_id)).fetchone()
            _require_binding(check and tuple(check) == (verdict, when, raw), "三库裁决写入后核对失败")
    # Bound outcomes do not change visibility. Refresh the display in the background
    # while evicting the verdict index for actual verdicts. Visibility changes still
    # call invalidate_desk_views and must evict the snapshot immediately.
    lease_only = outcome in ("cancelled", "error")
    # Bound rejections only finish an undecided lease. They do not settle a
    # task, revoke a prior acceptance, or alter any cross-desk prerequisites.
    # Only eagerly prewarm the desk snapshot on accepted proofs; rejections,
    # cancellations, and errors soft-expire lazily for the next board reader.
    _invalidate_desk_cache(app, desk, verdicts=not lease_only, soft=True,
                           trigger_refresh=outcome == "accepted",
                           rejection=outcome == "rejected")
    return True


def _sync_bound_archives(app, service, entries):
    """All entries, including helper modules, must refer to archived source files."""
    with service._db(service.core_path, "archive") as db:
        return apply_bound_archives_locked(db, entries, app.DESKS)


def apply_bound_archives_locked(db, entries, desks):
    updated = 0
    # Reuse a validated binding only across adjacent reads in this writer.
    # Iterating a generator or writing a lease can change the underlying rows.
    reuse = type(entries) in (list, tuple) and len(entries) > 1 and db.in_transaction
    previous = None
    for item in entries:
        _require_binding(isinstance(item, dict))
        module, sha = item.get("module"), str(item.get("commit_sha", "")).lower()
        _require_binding(isinstance(module, str) and module and re.fullmatch("[0-9a-f]{40}", sha))
        proof = db.execute("""SELECT desk,task_id,submission_id,entry_file,entry_sha256
            FROM verified_proofs WHERE module=? AND archived_commit_sha=? AND archived_at IS NOT NULL""",
            (module, sha)).fetchone()
        _require_binding(proof and proof["desk"] in desks, "三库归档缺少已确认的模块和提交")
        receipt = (proof["desk"], proof["submission_id"], sha)
        if receipt != previous:
            jobs = db.execute("""SELECT id FROM jobs WHERE target_id=? AND desk=? AND kind='verify' LIMIT 2""",
                              (proof["submission_id"], proof["desk"])).fetchall()
            _require_binding(len(jobs) == 1)
            job, lease, hashes = _bound_submission(db, jobs[0][0], proof["desk"], "accepted")
        _require_binding(proof["task_id"] == job["task_id"] and job["sub_state"] == "accepted"
                         and hashes.get(proof["entry_file"]) == proof["entry_sha256"]
                         and policy.relpath_to_module(proof["entry_file"]) == module
                         and lease["verdict"] == "ACCEPTED" and lease["finished_at"] is not None
                         and lease["run_id"] is not None and _valid_bound_lease_release(lease))
        if receipt == previous:
            continue
        # A helper alone cannot publish the parent proof's receipt.
        canonical = db.execute("""SELECT 1 FROM verified_proofs WHERE submission_id=? AND module=?
            AND archived_commit_sha=? AND archived_at IS NOT NULL""", (job["sub_id"], job["module"], sha)).fetchone()
        _require_binding(canonical and lease["published_sha"] in (None, sha),
                         "三库归档提交与原发布记录不一致")
        if lease["published_sha"] is None:
            key = (proof["desk"], lease["token_hash"], lease["task_rev"])
            cur = db.execute("""UPDATE goldbach_leases SET published_sha=?
                WHERE desk=? AND token_hash=? AND task_rev=? AND published_sha IS NULL""", (sha, *key))
            check = db.execute("""SELECT published_sha FROM goldbach_leases
                WHERE desk=? AND token_hash=? AND task_rev=?""", key).fetchone()
            _require_binding(cur.rowcount == 1 and check and check[0] == sha, "三库归档写入后核对失败")
            updated += 1
            previous = None
        elif reuse:
            previous = receipt
    return updated


def _receipt_job(store, job_id, outcome):
    """Only the writable control plane may project native jobs without a Desk ticket."""
    if getattr(store, "three_db_lifecycle", None) is None:
        return True
    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if job["payload"].get("desk_submission_id"):
        return True
    if outcome == "cancelled":
        _require_binding(job["state"] == "cancelled")
    else:
        _require_binding(job["state"] == ("failed" if outcome == "error" else "completed")
                         and job["result"].get("verdict") == outcome)
    return False


def sync_verified_to_desk(app: Any, store: PlatformStore, job_id: str, job_result: dict[str, Any]) -> bool:
    """Bridge an accepted pull-worker proof/refutation/assembly verdict into the original Desk DB."""
    if not app or job_result.get("verdict") != "accepted":
        return False
    service = _merged_workspace(app, store)
    if service is not None and _receipt_job(store, job_id, job_result["verdict"]):
        return _sync_bound_job(app, store, job_id, job_result["verdict"], job_result)

    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") not in ("verify", "assembly"):
        return False

    payload = job.get("payload") or {}
    desk_sub_id = str(payload.get("desk_submission_id") or "").strip()
    is_concurrent_accepted = job_result.get("submission_state") == "superseded"
    # Concurrent ACCEPTED proofs with a Desk lease MUST still sync into goldbach_leases +
    # record_verdict so the 1-hour shared reward pool can split points across all qualifiers.
    if is_concurrent_accepted and not desk_sub_id:
        if service is not None:
            _ack_job(store, job_id, "accepted")
        return False
    task_id = str(payload.get("task_id") or payload.get("parent_id") or "")
    if not task_id:
        return False

    task = store.get_task(task_id)
    if not task:
        return False

    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(task["desk"])
    if desk_obj is None or not _desk_has_task(desk_obj, task_id):
        if service is not None:
            _require_binding(not desk_sub_id)
            _ack_job(store, job_id, "accepted")
        return False

    if service is not None:
        _require_binding(job["desk"] == desk_obj.slug and not desk_sub_id)
    kind = "prove" if job["kind"] == "assembly" else str(payload.get("kind") or "prove")
    if kind not in ("prove", "refute"):
        if kind == "cut" and service is not None:
            _ack_job(store, job_id, "accepted")
        return False

    module = task.get("resolved_module") or task["module"]
    sha = task.get("resolved_sha256")
    proof_relpaths: list[str] = []
    with store._lock:
        row = store._conn.execute(
            "SELECT entry_sha256, entry_file, files_json FROM verified_proofs WHERE module = ?",
            (module,),
        ).fetchone()
    if row:
        if not sha:
            sha = row["entry_sha256"]
        if row["entry_file"]:
            proof_relpaths.append(str(row["entry_file"]))
        try:
            files_meta = json.loads(row["files_json"] or "[]")
        except (ValueError, TypeError):
            files_meta = []
        if isinstance(files_meta, list):
            for item in files_meta:
                if isinstance(item, dict) and item.get("path"):
                    proof_relpaths.append(str(item["path"]))
    if payload.get("entry_file"):
        proof_relpaths.append(str(payload["entry_file"]))
    payload_sources = payload.get("sources")
    if isinstance(payload_sources, dict):
        for rel in payload_sources:
            if isinstance(rel, str):
                proof_relpaths.append(rel)
    if not proof_relpaths and task.get("file"):
        proof_relpaths.append(str(task["file"]))
    proof_relpaths = list(dict.fromkeys(
        p.strip() for p in proof_relpaths if str(p or "").strip().endswith(".lean")
    ))
    if not sha or len(sha) != 64:
        return False

    if job.get("kind") == "assembly" and payload.get("legacy_assembly"):
        legacy_run = payload.get("legacy_run")
        phash = str(payload.get("plan_hash") or "")
        asm_file = str(payload.get("entry_file") or "")
        asm_source = str((payload.get("sources") or {}).get(asm_file) or "")
        if not isinstance(legacy_run, int) or legacy_run <= 0 or not phash or not asm_source:
            return False
        if _reductions is None:
            return False
        try:
            external_state = (
                desk_obj.prefetch_external_state()
                if hasattr(desk_obj, "prefetch_external_state")
                else None
            )
            with desk_obj.transaction(write=True) as conn:
                ok = _reductions.complete(
                    conn,
                    desk_obj,
                    {
                        "run": legacy_run,
                        "parent": task_id,
                        "plan_hash": phash,
                        "source": asm_source,
                        "manifest": {
                            "rests_on": [{"module": module, "sha256": sha}],
                            "defs": [],
                        },
                    },
                    external_state=external_state,
                )
            if service is not None:
                _require_binding(ok, "三库组装计划已改变")
                _ack_job(store, job_id, "accepted")
            if ok:
                board_cache = getattr(app, "BOARD_CACHE", None)
                if board_cache is not None and hasattr(board_cache, "invalidate_claim_counts"):
                    board_cache.invalidate_claim_counts(desk_obj)
                _invalidate_desk_cache(app, desk_obj, verdicts=True, soft=True, trigger_refresh=True)
            return bool(ok)
        except (sqlite3.Error, ValueError):
            if service is not None:
                raise
            return False

    run_id = _deterministic_run_id(
        f"v3:{job_id}:{task_id}:{module}:{sha}",
        timestamp=_job_timestamp(job),
    )
    record = {
        "lemma_id": task_id,
        "verdict": "ACCEPTED",
        "kind": kind,
        "module": module,
        "run_id": run_id,
        "run_attempt": 1,
        "provider": "goldbach-v3-worker",
        "manifest": {
            "rests_on": [{"module": module, "sha256": sha}],
            "defs": [],
        },
    }
    raw_body = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    try:
        from ..desk.schema import ensure_verdicts_table
    except ImportError:
        from web.desk.schema import ensure_verdicts_table  # type: ignore[no-redef]

    sub_handle = "v3-worker"
    if kind == "refute" and not desk_sub_id and job.get("target_id"):
        with store._lock:
            srow = store._conn.execute(
                "SELECT handle FROM submissions WHERE id = ?", (job["target_id"],)
            ).fetchone()
            if srow and srow["handle"]:
                sub_handle = str(srow["handle"])

    external_state = (
        desk_obj.prefetch_external_state()
        if hasattr(desk_obj, "prefetch_external_state")
        else None
    )
    try:
        with desk_obj.transaction(write=True) as conn:
            if service is None:
                ensure_verdicts_table(conn, desk_obj.db_path)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)",
                (run_id, 1, raw_body),
            )
            if service is not None and inserted.rowcount != 1:
                saved = conn.execute("SELECT body FROM verdicts WHERE run_id=? AND attempt=1", (run_id,)).fetchone()
                _require_binding(saved and saved[0] == raw_body, "三库原生裁决与已有记录冲突")
            if desk_sub_id:
                now = int(time.time())
                diag_msg = (
                    "ACCEPTED: authoritative Leck/Lean verification succeeded (eligible for 1h shared reward pool if uploaded within window)."
                    if is_concurrent_accepted
                    else "ACCEPTED: authoritative Leck/Lean verification succeeded; queued for proof merge train."
                )
                conn.execute(
                    """
                    UPDATE goldbach_leases
                    SET run_id = COALESCE(run_id, ?),
                        verdict = 'ACCEPTED',
                        finished_at = COALESCE(finished_at, ?),
                        private_diagnostic = ?
                    WHERE pr = 0 AND head = ?
                    """,
                    (
                        run_id,
                        now,
                        diag_msg,
                        desk_sub_id,
                    ),
                )
            if inserted.rowcount == 1:
                if service is None and kind == "refute" and not desk_sub_id and conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_leases'"
                ).fetchone():
                    now_ref = int(time.time())
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO goldbach_leases (
                            token_hash, gap, statement_sha256, handle, ip_key,
                            claimed_at, expires_at, absolute_expires_at,
                            run_id, kind, target_module, finished_at, verdict
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'refute', ?, ?, 'ACCEPTED')
                        """,
                        (
                            f"v3ref:{run_id}",
                            task_id,
                            task["statement_sha256"],
                            sub_handle,
                            "v3-worker",
                            now_ref,
                            now_ref,
                            now_ref,
                            run_id,
                            module,
                            now_ref,
                        ),
                    )
                if external_state is not None:
                    desk_obj.record_verdict(record, conn, external_state=external_state)
                else:
                    desk_obj.record_verdict(record, conn)
        extra_touched = (
            _apply_control_plane_proof_imports(app, store, relpaths=proof_relpaths)
            if inserted.rowcount == 1 and proof_relpaths
            else set()
        )
        if inserted.rowcount == 1:
            _invalidate_desk_cache(app, desk_obj, verdicts=True, soft=True, trigger_refresh=True)
            for other_slug in extra_touched:
                other_desk = desks.get(other_slug)
                if other_desk is not None and other_desk is not desk_obj:
                    _invalidate_desk_cache(app, other_desk, verdicts=False, soft=True, trigger_refresh=False)
        if service is not None:
            _ack_job(store, job_id, "accepted")
        return inserted.rowcount == 1
    except (sqlite3.Error, ValueError):
        if service is not None:
            raise
        return False


def sync_rejected_to_desk(app: Any, store: PlatformStore, job_id: str, job_result: dict[str, Any]) -> bool:
    """Propagate a rejected/error control-plane verdict into legacy Desk verdicts & goldbach_leases."""
    if not app or job_result.get("verdict") not in ("rejected", "error"):
        return False
    service = _merged_workspace(app, store)
    if service is not None and _receipt_job(store, job_id, job_result["verdict"]):
        return _sync_bound_job(app, store, job_id, job_result["verdict"], job_result)
    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") not in ("verify", "assembly"):
        return False
    payload = job.get("payload") or {}
    task_id = str(payload.get("task_id") or payload.get("parent_id") or "")
    task = store.get_task(task_id) if task_id else None
    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(task["desk"]) if task else None
    if desk_obj is None:
        if service is not None and job_result.get("verdict") == "rejected":
            _require_binding(not str(payload.get("desk_submission_id") or "").strip())
            _ack_job(store, job_id, "rejected")
        return False
    desk_sub_id = str(payload.get("desk_submission_id") or "").strip()
    diag = str(job_result.get("diagnostic") or "REJECTED: verification failed")[:4000]
    verdict = "REJECTED" if job_result.get("verdict") == "rejected" else None
    now = int(time.time())
    if service is not None:
        _require_binding(job["desk"] == desk_obj.slug and not desk_sub_id)
    kind = "prove" if job["kind"] == "assembly" else str(payload.get("kind") or "prove")
    module = str(payload.get("module") or (task.get("module") if task else "") or "")
    run_id = _deterministic_run_id(f"v3:rejected:{job_id}:{task_id}", timestamp=_job_timestamp(job))

    try:
        from ..desk.schema import ensure_verdicts_table
    except ImportError:
        from web.desk.schema import ensure_verdicts_table  # type: ignore[no-redef]

    inserted_verdict = False
    updated_lease = False
    try:
        with desk_obj.transaction(write=True) as conn:
            if verdict == "REJECTED" and task_id:
                if service is None:
                    ensure_verdicts_table(conn, desk_obj.db_path)
                record = {
                    "lemma_id": task_id,
                    "verdict": "REJECTED",
                    "kind": kind if kind in ("prove", "refute") else "prove",
                    "module": module,
                    "run_id": run_id,
                    "run_attempt": 1,
                    "provider": "goldbach-v3-worker",
                    "diagnostic": diag,
                    "manifest": None,
                }
                raw_body = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ins = conn.execute(
                    "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)",
                    (run_id, 1, raw_body),
                )
                inserted_verdict = ins.rowcount == 1
                if service is not None and not inserted_verdict:
                    saved = conn.execute("SELECT body FROM verdicts WHERE run_id=? AND attempt=1", (run_id,)).fetchone()
                    _require_binding(saved and saved[0] == raw_body, "三库原生拒绝记录冲突")
            if desk_sub_id:
                cur = conn.execute(
                    """
                    UPDATE goldbach_leases
                    SET run_id = CASE WHEN ? IS NOT NULL THEN COALESCE(run_id, ?) ELSE run_id END,
                        verdict = COALESCE(?, verdict),
                        finished_at = CASE WHEN ? IS NOT NULL THEN COALESCE(finished_at, ?) ELSE finished_at END,
                        released_at = CASE
                            WHEN ? IS NULL AND verdict IS NULL AND finished_at IS NULL
                            THEN COALESCE(released_at, ?)
                            ELSE released_at
                        END,
                        release_reason = CASE
                            WHEN ? IS NULL AND verdict IS NULL AND finished_at IS NULL
                            THEN COALESCE(release_reason, 'abandoned')
                            ELSE release_reason
                        END,
                        private_diagnostic = ?
                    WHERE pr = 0 AND head = ?
                    """,
                    (verdict, run_id, verdict, verdict, now, verdict, now, verdict, diag, desk_sub_id),
                )
                updated_lease = cur.rowcount > 0
        if inserted_verdict or updated_lease:
            # Native three-database jobs have no Desk lease above. Leave legacy
            # callbacks on the broad path because they can overwrite a verdict.
            _invalidate_desk_cache(app, desk_obj, verdicts=True, soft=True, trigger_refresh=False,
                                   rejection=service is not None and inserted_verdict)
        if service is not None and verdict:
            _ack_job(store, job_id, "rejected")
        return inserted_verdict or updated_lease
    except (sqlite3.Error, ValueError):
        if service is not None:
            raise
        return False


def sync_cancelled_to_desk(
    app: Any,
    store: PlatformStore,
    job_id: str,
    *,
    reason: str = "cancelled",
    diagnostic: str = "",
) -> bool:
    """Close an unfinished Desk lease when its control-plane / CI v4 job is cancelled or superseded."""
    if not app or not job_id:
        return False
    if _merged_workspace(app, store) is not None:
        if not _receipt_job(store, job_id, "cancelled"):
            return False
        return _sync_bound_job(app, store, job_id, "cancelled")
    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") != "verify":
        return False
    payload = job.get("payload") or {}
    desk_sub_id = str(payload.get("desk_submission_id") or "").strip()
    if not desk_sub_id:
        return False
    task_id = str(payload.get("task_id") or "")
    desk_slug = str(payload.get("desk") or "")
    if not desk_slug and task_id:
        task = store.get_task(task_id)
        desk_slug = str(task.get("desk") or "") if task else ""
    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(desk_slug)
    if desk_obj is None:
        return False
    combined = f"{reason} {diagnostic}".lower()
    release_reason = "superseded" if ("superseded" in combined or "task_already_resolved" in combined) else "abandoned"
    diag_text = (diagnostic or reason or "Cancelled").strip()[:4000]
    now = int(time.time())
    updated = False
    try:
        with desk_obj.transaction(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE goldbach_leases
                SET released_at = COALESCE(released_at, ?),
                    release_reason = COALESCE(release_reason, ?),
                    private_diagnostic = COALESCE(NULLIF(?, ''), private_diagnostic)
                WHERE pr = 0 AND head = ? AND verdict IS NULL AND finished_at IS NULL
                """,
                (now, release_reason, diag_text, desk_sub_id),
            )
            updated = cur.rowcount > 0
        if updated:
            board_cache = getattr(app, "BOARD_CACHE", None)
            if board_cache is not None and hasattr(board_cache, "invalidate_claim_counts"):
                board_cache.invalidate_claim_counts(desk_obj)
            _invalidate_desk_cache(app, desk_obj, verdicts=False, soft=True, trigger_refresh=False)
        return updated
    except (sqlite3.Error, ValueError):
        return False


def enqueue_ready_legacy_assemblies(
    app: Any,
    store: PlatformStore,
    *,
    desk_slugs: set[str] | None = None,
) -> list[str]:
    """Scan legacy Desk `reductions.assembly_plans()` and queue CI assembly jobs for ready parents."""
    if not app or _reductions is None:
        return []
    desks = getattr(app, "DESKS", None) or {}
    if _merged_workspace(app, store) is not None and getattr(store, "three_db_lifecycle", None) is None:
        raise ValueError("三库组装需要可写控制面")
    queued: list[str] = []
    for slug, desk_obj in desks.items():
        if desk_slugs is not None and slug not in desk_slugs:
            continue
        try:
            with desk_obj.transaction(write=False) as conn:
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reductions'"
                ).fetchone():
                    continue
                plans = list(_reductions.assembly_plans(conn, desk_obj.gaps))
                cat = _reductions.catalogue(conn, desk_obj.gaps) if plans else {}
        except (sqlite3.Error, ValueError, AttributeError):
            continue

        for plan in plans:
            parent_id = str(plan.get("parent") or "")
            legacy_run = plan.get("run")
            proof = plan.get("proof") or {}
            cut_mod = str(proof.get("module") or "").strip()
            premises = proof.get("premises") or []
            statement = str(plan.get("statement") or "").strip()
            if not parent_id or not isinstance(legacy_run, int) or not cut_mod or not premises or not statement:
                continue
            premise_mods = [str(p.get("module") or "").strip() for p in premises]
            if any(not m for m in premise_mods):
                continue
            if store.unarchived_verified_modules([cut_mod, *premise_mods]):
                # Wait until CI v4 Merge Train archives every verified premise into `main`;
                # the subsequent /api/v1/ci-v4/archived webhook will re-run this scan.
                continue

            if not store.task_exists(parent_id):
                ensure_legacy_cut_task_seeded(store, slug, desk_obj, parent_id)
            if not store.task_exists(parent_id):
                continue

            phash = _reductions.plan_hash(plan)
            asm_mod = "Conjectures.Cuts.Assembly" + phash[:24]
            asm_file = f"lean/Conjectures/Cuts/Assembly{phash[:24]}.lean"

            ordered_imports: list[str] = []
            parent_desc = cat.get(parent_id) or {}
            for imp in parent_desc.get("imports") or ():
                s_imp = str(imp).strip()
                if s_imp and s_imp != "Mathlib" and s_imp not in ordered_imports:
                    ordered_imports.append(s_imp)
            for mod in [cut_mod, *premise_mods]:
                if mod not in ordered_imports:
                    ordered_imports.append(mod)

            imports_block = "\n".join(["import Mathlib"] + [f"import {m}" for m in ordered_imports])
            asm_source = (
                f"{imports_block}\n\n"
                f"-- Auto-assembled from {cut_mod} and {len(premise_mods)} verified premises\n"
                f"theorem {asm_mod} : ({statement}) :=\n"
                f"  {cut_mod} {' '.join(premise_mods)}\n"
            )
            job_id = store.enqueue_legacy_assembly_job(
                desk=slug,
                parent_id=parent_id,
                legacy_run=legacy_run,
                plan_hash=phash,
                module=asm_mod,
                entry_file=asm_file,
                statement=statement,
                statement_sha256=_reductions.digest(statement),
                cut_module=cut_mod,
                premises=[
                    {"id": str(p.get("gap") or ""), "module": str(p.get("module") or ""), "sha256": str(p.get("sha256") or "")}
                    for p in premises
                ],
                imports=ordered_imports,
                source=asm_source,
            )
            if job_id:
                queued.append(job_id)
    return queued


def legacy_assembly_locked_tasks(
    app: Any,
    desk_slug: str,
    parent_ids: set[str],
) -> dict[str, str]:
    """Return {locked_task_id: assembling_parent_id} across legacy Desk reductions.

    A legacy cut_task is locked while `parent_ids` are assembling iff every live
    path to it from live static roots passes through `parent_ids` (i.e., it will
    become inactive the moment those assemblies complete).
    """
    locked: dict[str, str] = {pid: pid for pid in parent_ids if pid}
    if not app or not locked:
        return locked
    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(desk_slug)
    if desk_obj is None:
        return locked
    try:
        with desk_obj.transaction(write=False) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reductions'"
            ).fetchone():
                return locked
            cut_ids = {str(r[0]) for r in conn.execute("SELECT id FROM cut_tasks").fetchall()}
            if not cut_ids:
                return locked
            live_edges: dict[str, list[str]] = {}
            for parent, child in conn.execute(
                """
                SELECT r.parent, p.child
                FROM reductions r JOIN cut_premises p ON p.run = r.run
                WHERE r.state = 'live'
                """
            ):
                live_edges.setdefault(str(parent), []).append(str(child))
    except (sqlite3.Error, ValueError, AttributeError):
        return locked

    if not live_edges:
        return locked

    static_ids = set(getattr(desk_obj, "gaps", {}) or ())
    if static_ids:
        roots_now = [p for p in live_edges if p not in cut_ids and p in static_ids]
    else:
        roots_now = [p for p in live_edges if p not in cut_ids]

    reachable_now: set[str] = set()
    stack = list(roots_now)
    while stack:
        node = stack.pop()
        if node in reachable_now:
            continue
        reachable_now.add(node)
        stack.extend(live_edges.get(node, ()))

    reachable_after: set[str] = set()
    stack = [p for p in roots_now if p not in parent_ids]
    while stack:
        node = stack.pop()
        if node in reachable_after:
            continue
        reachable_after.add(node)
        if node in parent_ids:
            continue
        stack.extend(live_edges.get(node, ()))

    newly_inactive = (cut_ids & reachable_now) - reachable_after
    if not newly_inactive:
        return locked

    for pid in sorted(parent_ids):
        seen: set[str] = set()
        q = list(live_edges.get(pid, ()))
        while q:
            node = q.pop()
            if node in seen:
                continue
            seen.add(node)
            if node in newly_inactive and node not in locked:
                locked[node] = pid
            q.extend(live_edges.get(node, ()))
    return locked


def sync_archived_to_desk(app: Any, store: PlatformStore, entries: list[dict[str, Any]]) -> int:
    """Propagate merge-train commit SHA into legacy goldbach_leases.published_sha."""
    if not app or not entries:
        return 0
    service = _merged_workspace(app, store)
    if service is not None:
        if getattr(store, "three_db_lifecycle", None) is not None:
            # Native API and assembly proofs do not have a Desk publication receipt.
            with store._lock:
                entries = [item for item in entries if store._conn.execute("""
                    SELECT 1 FROM verified_proofs v JOIN jobs j ON j.target_id=v.submission_id
                    WHERE v.module=? AND j.kind='verify' AND j.desk=v.desk
                    AND json_extract(j.payload_json,'$.desk_submission_id') IS NOT NULL
                    """, (item.get("module"),)).fetchone()]
        return _sync_bound_archives(app, service, entries) if entries else 0
    desks = getattr(app, "DESKS", None) or {}
    updated = 0
    for item in entries:
        mod = str(item.get("module") or "").strip()
        sha = str(item.get("commit_sha") or "").strip().lower()
        if not mod or len(sha) != 40:
            continue
        with store._lock:
            row = store._conn.execute(
                "SELECT desk, task_id FROM verified_proofs WHERE module = ?", (mod,)
            ).fetchone()
        if not row:
            continue
        desk_obj = desks.get(row["desk"])
        if desk_obj is None:
            continue
        try:
            with desk_obj.transaction(write=True) as conn:
                cur = conn.execute(
                    """
                    UPDATE goldbach_leases
                    SET published_sha = COALESCE(published_sha, ?)
                    WHERE pr = 0 AND gap = ? AND verdict = 'ACCEPTED'
                    """,
                    (sha, row["task_id"]),
                )
                updated += cur.rowcount
        except sqlite3.Error:
            pass
    return updated


def _normalize_plain_statement(raw: Any, tid: str) -> dict[str, str]:
    if isinstance(raw, dict):
        zh = str(raw.get("zh") or "").strip()
        en = str(raw.get("en") or "").strip()
        if zh or en:
            return {"zh": zh or en, "en": en or zh}
    return {"zh": tid, "en": tid}


def _normalize_brief(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {
            "zh": str(raw.get("zh") or ""),
            "en": str(raw.get("en") or ""),
        }
    return {"zh": "", "en": ""}


def _gap_positions(gaps: list) -> dict[str, int]:
    positions = {}
    for idx, gap in enumerate(gaps):
        tid = gap.get("id") if isinstance(gap, dict) else None
        if not isinstance(tid, str) or tid in positions:
            return {}  # Preserve the linear scan's first-match behavior.
        positions[tid] = idx
    return positions


def _upsert_gap_list(
    gap_list: Any, tid: str, gap: dict[str, Any], *, indexes: dict[int, dict[str, int]] | None = None,
) -> None:
    if not isinstance(gap_list, list):
        return
    if indexes is not None:
        key = id(gap_list)
        if key not in indexes:
            indexes[key] = _gap_positions(gap_list)
        positions = indexes[key]
        idx = positions.get(tid)
        if idx is not None:
            # A move or visibility change can shift slots during a full sync.
            # Only replace a confirmed match. Even a miss must scan before appending.
            try:
                current = gap_list[idx]
                if len(positions) == len(gap_list) and isinstance(current, dict) and current.get("id") == tid:
                    gap_list[idx] = gap
                    return
            except IndexError:
                pass
            del indexes[key]
    for idx, existing in enumerate(gap_list):
        if isinstance(existing, dict) and existing.get("id") == tid:
            gap_list[idx] = gap
            return
    gap_list.append(gap)


def _remove_gap_list(gap_list: Any, tid: str) -> None:
    if not isinstance(gap_list, list):
        return
    gap_list[:] = [item for item in gap_list if not (isinstance(item, dict) and item.get("id") == tid)]


def sync_hard_flag_points_to_desk(
    app: Any,
    store: PlatformStore,
    adjustment: dict[str, Any] | None,
) -> int | None:
    """In legacy multi-DB mode, credit +15 approved hard-flag points into the Desk's point_adjustments table."""
    if app is None or not adjustment or getattr(store, "three_db_lifecycle", None) is not None:
        return None
    desks = getattr(app, "DESKS", None) or {}
    desk_slug = str(adjustment.get("desk") or "goldbach")
    desk_obj = desks.get(desk_slug)
    if desk_obj is None:
        return None
    adj_id: int | None = None
    with desk_obj.transaction(write=True) as dconn:
        cur = dconn.execute(
            """
            INSERT OR IGNORE INTO point_adjustments(
                handle, github_uid, points, reason, gap, run_id, effective_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                adjustment["handle"],
                adjustment.get("github_uid"),
                int(adjustment["points"]),
                adjustment["reason"],
                adjustment["gap"],
                int(adjustment["run_id"]),
                int(adjustment["effective_at"]),
                int(adjustment["created_at"]),
            ),
        )
        if cur.rowcount:
            adj_id = int(cur.lastrowid)
        else:
            row = dconn.execute(
                "SELECT id FROM point_adjustments WHERE run_id = ?",
                (int(adjustment["run_id"]),),
            ).fetchone()
            if row is not None:
                adj_id = int(row[0])
    if adj_id is not None and adjustment.get("flag_id"):
        with store._tx():
            store._conn.execute(
                "UPDATE task_hard_flags SET point_adjustment_id = COALESCE(point_adjustment_id, ?) WHERE id = ?",
                (adj_id, int(adjustment["flag_id"])),
            )
    return adj_id


def invalidate_desk_views(app: Any, desk_slugs: set[str] | list[str]) -> None:
    if app is None or not desk_slugs:
        return
    desks = getattr(app, "DESKS", None) or {}
    board_cache = getattr(app, "BOARD_CACHE", None)
    for slug in desk_slugs:
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
        if getattr(desk_obj, "three_db_lifecycle", None) is not None:
            openings_cache = getattr(desk_obj, "openings", None)
            if isinstance(openings_cache, dict):
                openings_cache.clear()
        if hasattr(app, "invalidate_desk_cache"):
            try:
                app.invalidate_desk_cache(desk_obj, verdicts=True)
            except Exception:
                pass
        if board_cache is not None and hasattr(board_cache, "invalidate_claim_counts"):
            try:
                board_cache.invalidate_claim_counts(desk_obj)
            except Exception:
                pass


def remove_task_from_desk(app: Any, slug: str, tid: str, *, reason: str = "removed", invalidate: bool = True) -> bool:
    """Remove a deleted, moved, or reserve-pool task from the live frontend desk view."""
    if app is None:
        return False
    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(slug)
    if desk_obj is None:
        return False
    lifecycle = getattr(desk_obj, "three_db_lifecycle", None)
    if lifecycle is not None:
        with lifecycle._db(lifecycle.core_path) as db:
            current = db.execute("""SELECT status FROM lifecycle_tasks WHERE desk=? AND id=?""",
                                 (slug, tid)).fetchone()
            if current is not None and current[0] != "closed":
                raise ValueError("先完成带版本号的关题，再清理内存视图")
    existed = tid in desk_obj.gaps
    desk_obj.gaps.pop(tid, None)
    desk_obj.statement_hashes.pop(tid, None)
    openings_cache = getattr(desk_obj, "openings", None)
    if isinstance(openings_cache, dict):
        openings_cache.pop(tid, None)
    still_on_other_desk = any(
        other_slug != slug and tid in other_desk.gaps
        for other_slug, other_desk in desks.items()
    )
    gap_desks = getattr(app, "GAP_DESKS", None)
    if isinstance(gap_desks, dict) and gap_desks.get(tid) == slug:
        gap_desks.pop(tid, None)
    task_route = getattr(app, "TASK_ROUTE", None)
    if isinstance(task_route, dict) and existed and not still_on_other_desk:
        task_route.pop(tid, None)
    if slug == "goldbach":
        _remove_gap_list(getattr(app, "GAPS", None), tid)
    else:
        problems = getattr(app, "PROBLEMS", None)
        if isinstance(problems, dict) and slug in problems:
            _remove_gap_list(problems[slug].get("gaps"), tid)
    if existed:
        if lifecycle is None:
            _release_closed_task_leases(desk_obj, tid, reason)
        if invalidate:
            invalidate_desk_views(app, {slug})
    return existed


def _copy_rows_between_tables(src_conn: sqlite3.Connection, dst_conn: sqlite3.Connection, table: str, where_sql: str, params: tuple[Any, ...]) -> int:
    has_src = src_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    has_dst = dst_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if not has_src or not has_dst:
        return 0
    src_cols = [r[1] for r in src_conn.execute(f"PRAGMA table_info({table})").fetchall()]
    dst_cols = {r[1] for r in dst_conn.execute(f"PRAGMA table_info({table})").fetchall()}
    common = [c for c in src_cols if c in dst_cols and not (table == "additional_proofs" and c == "id")]
    if not common:
        return 0
    cols_sql = ", ".join(common)
    ph = ", ".join("?" for _ in common)
    rows = src_conn.execute(f"SELECT {cols_sql} FROM {table} WHERE {where_sql}", params).fetchall()
    copied = 0
    for r in rows:
        cur = dst_conn.execute(f"INSERT OR IGNORE INTO {table}({cols_sql}) VALUES ({ph})", tuple(r))
        if cur.rowcount:
            copied += 1
    return copied


def migrate_task_records_between_desks(app: Any, old_slug: str, new_slug: str, tid: str) -> dict[str, int]:
    """Idempotently copy proof/verdict/lease history for `tid` when moved across desks (preserving task ID & credits)."""
    counts = {"leases": 0, "verdicts": 0, "assembled": 0, "additional": 0, "openings": 0}
    if app is None or not old_slug or not new_slug or old_slug == new_slug:
        return counts
    desks = getattr(app, "DESKS", None) or {}
    old_desk = desks.get(old_slug)
    new_desk = desks.get(new_slug)
    if old_desk is None or new_desk is None:
        return counts
    if any(getattr(obj, "three_db_lifecycle", None) is not None for obj in (old_desk, new_desk)):
        from .three_db import check_desks
        lifecycle = getattr(new_desk, "three_db_lifecycle", None)
        if lifecycle is None:
            raise ValueError("禁止混用旧桌与三库工作副本")
        check_desks(lifecycle.core_path.parent, desks)
        with lifecycle._db(lifecycle.core_path) as db:
            moved = db.execute("SELECT desk FROM tasks WHERE id=?", (tid,)).fetchone()
            if not moved or moved[0] != new_slug:
                raise ValueError("三库迁桌必须先提交任务新归属")
        # A moved task gets a new version and opening in the platform transaction.
        # Verdicts, leases, awards and original openings keep their source desk.
        return counts
    try:
        with old_desk.transaction(write=False) as sconn, new_desk.transaction(write=True) as dconn:
            counts["leases"] = _copy_rows_between_tables(sconn, dconn, "goldbach_leases", "gap = ?", (tid,))
            has_leases = sconn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_leases'").fetchone()
            run_ids: list[int] = []
            if has_leases:
                run_ids = [
                    r[0]
                    for r in sconn.execute(
                        "SELECT DISTINCT run_id FROM goldbach_leases WHERE gap = ? AND run_id IS NOT NULL",
                        (tid,),
                    ).fetchall()
                ]
            if run_ids:
                ph = ", ".join("?" for _ in run_ids)
                counts["verdicts"] = _copy_rows_between_tables(sconn, dconn, "verdicts", f"run_id IN ({ph})", tuple(run_ids))
            counts["assembled"] = _copy_rows_between_tables(sconn, dconn, "assembled_proofs", "gap = ?", (tid,))
            counts["additional"] = _copy_rows_between_tables(sconn, dconn, "additional_proofs", "gap = ?", (tid,))
            counts["openings"] = _copy_rows_between_tables(sconn, dconn, "goldbach_task_openings", "gap = ?", (tid,))
    except (sqlite3.Error, AttributeError):
        pass
    return counts


def _release_closed_task_leases(
    desk_obj: Any,
    tid: str,
    reason: str,
    *,
    closed_tickets: set[tuple[str, str]] | None = None,
) -> None:
    """Release unsubmitted active Desk leases and display heartbeats for a closed task."""
    lifecycle = getattr(desk_obj, "three_db_lifecycle", None)
    if lifecycle is not None:
        if closed_tickets is not None and (desk_obj.slug, tid) in closed_tickets:
            return
        # Old administrative cleanup has neither the initiating version nor an
        # idempotency key. It must never turn into a new close after a reopen.
        state = lifecycle.ticket(desk_obj.slug, tid)
        if state["status"] != "closed":
            raise ValueError("三库必须先通过带版本号的关题协议完成关闭")
        return
    now = int(time.time())
    diag = f"Task closed in control plane: {reason}" if reason else "Task closed in control plane."
    try:
        with desk_obj.transaction(write=True) as dconn:
            if dconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_leases'"
            ).fetchone():
                dconn.execute(
                    """
                    UPDATE goldbach_leases
                    SET released_at = ?,
                        release_reason = 'superseded',
                        private_diagnostic = COALESCE(private_diagnostic, ?)
                    WHERE gap = ?
                      AND verdict IS NULL
                      AND released_at IS NULL
                      AND finished_at IS NULL
                      AND +run_id IS NULL
                      AND reward_pool_id IS NULL
                    """,
                    (now, diag[:4000], tid),
                )
    except sqlite3.Error:
        pass

    display_db = getattr(desk_obj, "display_db", None)
    if not display_db:
        return
    display_path = Path(display_db)
    if not display_path.exists():
        return
    try:
        try:
            from ..desk.schema import configure_connection, db_write_lock
        except ImportError:
            from web.desk.schema import configure_connection, db_write_lock  # type: ignore[no-redef]
        with db_write_lock(display_path), closing(sqlite3.connect(display_path, timeout=30)) as db, db:
            configure_connection(db, timeout_ms=30000, write=True)
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_display_leases'"
            ).fetchone():
                db.execute(
                    "DELETE FROM task_display_leases WHERE desk = ? AND gap = ?",
                    (getattr(desk_obj, "slug", "goldbach"), tid),
                )
    except sqlite3.Error:
        pass


def sync_dynamic_tasks_to_desks(
    app: Any, store: PlatformStore, task_ids: list[str] | None = None, *, newly_created: bool = False,
) -> int:
    """Project control-plane tasks, metadata updates, and close/reopen states into live original DESKS + BOARD_CACHE."""
    if app is None:
        return 0
    desks = getattr(app, "DESKS", None) or {}
    if not desks:
        return 0

    service = _merged_workspace(app, store)
    if service is not None and getattr(store, "three_db_lifecycle", None) is None:
        raise ValueError("三库目录同步需要可写控制面")
    hidden_desks = store.hidden_desk_slugs()
    with store._lock:
        if task_ids is not None:
            if not task_ids:
                return 0
            placeholders = ",".join("?" for _ in task_ids)
            rows = store._conn.execute(
                f"SELECT * FROM tasks WHERE id IN ({placeholders}) ORDER BY created_at ASC",
                tuple(task_ids),
            ).fetchall()
        else:
            extra_hidden = ""
            params: tuple[Any, ...] = ()
            if hidden_desks:
                hph = ",".join("?" for _ in hidden_desks)
                extra_hidden = f" OR desk IN ({hph})"
                params = tuple(sorted(hidden_desks))
            rows = store._conn.execute(
                f"""
                SELECT * FROM tasks
                WHERE origin != 'seed'
                   OR status = 'closed'
                   OR visibility != 'public'
                   OR points_base != 1
                   OR metadata_json LIKE '%"desk_overridden": true%'
                   OR metadata_json LIKE '%"desk_overridden":true%'
                   OR metadata_json LIKE '%"route_overridden": true%'
                   OR metadata_json LIKE '%"route_overridden":true%'
                   OR metadata_json LIKE '%"deps_overridden": true%'
                   OR metadata_json LIKE '%"deps_overridden":true%'
                   OR metadata_json LIKE '%"imports_overridden": true%'
                   OR metadata_json LIKE '%"imports_overridden":true%'
                   OR metadata_json LIKE '%"meta_overridden": true%'
                   OR metadata_json LIKE '%"meta_overridden":true%'
                   {extra_hidden}
                ORDER BY created_at ASC
                """,
                params,
            ).fetchall()

    touched_desks: set[str] = set()
    synced = 0
    gap_desks = getattr(app, "GAP_DESKS", None)
    task_route = getattr(app, "TASK_ROUTE", None)
    goldbach_gaps = getattr(app, "GAPS", None)
    problems = getattr(app, "PROBLEMS", None)

    # The merged catalogue already contains the dynamic tasks in presentation order.
    gap_indexes = {} if task_ids is None and len(rows) > 1 else None
    store_lifecycle = getattr(store, "three_db_lifecycle", None)
    closed_tickets: set[tuple[str, str]] | None = None
    if (
        service is not None
        and task_ids is None
        and store_lifecycle is not None
        and hasattr(store_lifecycle, "_db")
        and any(str(r["status"] or "open") == "closed" for r in rows)
    ):
        with store_lifecycle._db(store_lifecycle.core_path) as ldb:
            closed_tickets = {
                (r[0], r[1])
                for r in ldb.execute(
                    "SELECT desk, id FROM lifecycle_tasks WHERE status = 'closed' AND statement_sha256 <> ''"
                ).fetchall()
            }
    projected = None
    restored = set()
    membership_changed = False
    initially_empty = {slug for slug, desk in desks.items() if not desk.gaps} if newly_created else set()
    # Only insert receipts can use stale public boards. Recheck the rows in case
    # a visibility change or move raced the post-commit projection.
    additions_only = (
        newly_created and bool(task_ids) and len(rows) == len(task_ids)
        and all(
            row["origin"] == "dynamic" and row["status"] == "open"
            and row["visibility"] == "public" and row["desk"] in desks
            and row["desk"] not in hidden_desks
            and all(row["id"] not in desk.gaps for desk in desks.values())
            for row in rows
        )
    )
    for row in rows:
        slug = row["desk"]
        tid = row["id"]
        vis = str(row["visibility"] if "visibility" in row.keys() else "public")
        if vis != "public" or slug in hidden_desks:
            for dslug, dobj in desks.items():
                if tid in dobj.gaps and remove_task_from_desk(app, dslug, tid, reason="reserve_pool", invalidate=False):
                    touched_desks.add(dslug)
                    membership_changed = True
                    synced += 1
            continue
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
        meta = json.loads(row["metadata_json"] or "{}")
        if tid not in desk_obj.gaps and not meta.get("legacy_cut_task"):
            membership_changed = True
        status = str(row["status"] or "open")
        closed_reason = str(row["closed_reason"] or "").strip()

        if row["origin"] == "seed":
            if meta.get("legacy_cut_task"):
                # Legacy Desk cut_tasks live in Desk SQLite and are merged dynamically by
                # reductions.catalogue(); never duplicate them into static desk_obj.gaps.
                continue
            existing = desk_obj.gaps.get(tid)
            moved_from = None
            if existing is None:
                # Seed task was moved across desks: pull its static descriptor from its original desk
                candidates: list[str] = []
                if isinstance(meta.get("moved_from_desk"), str) and meta["moved_from_desk"] in desks:
                    candidates.append(meta["moved_from_desk"])
                candidates.extend(s for s in desks if s != slug and s not in candidates)
                for src_slug in candidates:
                    src_gap = desks[src_slug].gaps.get(tid)
                    if src_gap is not None:
                        existing = dict(src_gap)
                        moved_from = src_slug
                        break
                if existing is None and service is not None and hasattr(app, "_seed_projection"):
                    if projected is None:
                        with store._lock:
                            projected, projected_routes = app._seed_projection()
                    existing = projected.get(slug, {}).get(tid)
                    if existing is None:  # A concurrent hide won the race.
                        continue
                    restored.add(slug)
                    if isinstance(task_route, dict) and tid in projected_routes:
                        task_route[tid] = projected_routes[tid]
                if existing is None:
                    # Fallback: reconstruct from platform.sqlite3 row if already removed from source desk
                    existing = {
                        "id": tid,
                        "module": row["module"],
                        "file": row["file"],
                        "statement": row["statement"],
                        "plain_statement": _normalize_plain_statement(meta.get("plain_statement"), tid),
                        "brief": _normalize_brief(meta.get("brief")),
                        "source": str(meta.get("source") or ""),
                        "program": str(meta.get("program") or ""),
                        "track": row["route_id"] or "default",
                        "parallel": True,
                        "assumptions": [],
                        "depends_on": json.loads(row["depends_on_json"] or "[]"),
                        "imports": json.loads(row["imports_json"] or "[]"),
                        "role": "lemma",
                    }
            if moved_from is not None:
                migrate_task_records_between_desks(app, moved_from, slug, tid)
                remove_task_from_desk(app, moved_from, tid, reason="moved", invalidate=False)
                touched_desks.add(moved_from)
            if (
                task_ids is None
                and moved_from is None
                and not meta.get("desk_overridden")
                and not meta.get("route_overridden")
                and not meta.get("deps_overridden")
                and not meta.get("imports_overridden")
                and not meta.get("meta_overridden")
                and closed_reason == "seed_claims_closed"
                and int(row["points_base"] or 1) == int(existing.get("points_base") or 1)
                and tid in desk_obj.gaps and existing.get("claims_closed")
            ):
                continue
            gap = dict(existing)
            if isinstance(meta.get("plain_statement"), dict) and (
                meta["plain_statement"].get("zh") or meta["plain_statement"].get("en")
            ):
                gap["plain_statement"] = _normalize_plain_statement(meta["plain_statement"], tid)
            if isinstance(meta.get("brief"), dict):
                gap["brief"] = _normalize_brief(meta["brief"])
            if "source" in meta:
                gap["source"] = str(meta.get("source") or "")
            if "program" in meta:
                gap["program"] = str(meta.get("program") or "")
            if meta.get("meta_overridden") and meta.get("role") in _VALID_ROLES:
                gap["role"] = meta["role"]
            if meta.get("meta_overridden") and "challenge_only" in meta:
                if meta["challenge_only"]:
                    gap["challenge_only"] = True
                else:
                    gap.pop("challenge_only", None)
            if (
                task_ids is not None
                or moved_from is not None
                or meta.get("desk_overridden")
                or meta.get("route_overridden")
                or meta.get("deps_overridden")
            ):
                # The merged catalogue has already applied the pinned overlay and
                # retained dynamic dependencies. Only an explicit edit supersedes it.
                if service is None or meta.get("deps_overridden"):
                    gap["depends_on"] = json.loads(row["depends_on_json"] or "[]")
            if (
                task_ids is not None
                or moved_from is not None
                or meta.get("desk_overridden")
                or meta.get("route_overridden")
                or meta.get("imports_overridden")
            ):
                gap["imports"] = json.loads(row["imports_json"] or "[]")
            if (
                task_ids is not None
                or moved_from is not None
                or meta.get("desk_overridden")
                or meta.get("route_overridden")
            ):
                route_id = str(row["route_id"] or "").strip()
                if route_id and route_id != "default":
                    gap["track"] = route_id
                    if isinstance(task_route, dict):
                        task_route[tid] = route_id
                elif meta.get("route_overridden"):
                    gap["track"] = "default"
                    if isinstance(task_route, dict):
                        task_route.pop(tid, None)
            if status == "closed":
                gap["claims_closed"] = True
                if closed_reason and closed_reason != "seed_claims_closed":
                    gap["claims_closed_reason"] = closed_reason
            else:
                gap.pop("claims_closed", None)
                gap.pop("claims_closed_reason", None)
            points_base = max(1, int(row["points_base"] or 1))
            if points_base > 1:
                gap["points_base"] = points_base
            else:
                gap.pop("points_base", None)
            desk_obj.gaps[tid] = gap
            desk_obj.statement_hashes[tid] = hashlib.sha256(gap["statement"].encode("utf-8")).hexdigest()
            if service is not None:
                openings_cache = getattr(desk_obj, "openings", None)
                if isinstance(openings_cache, dict):
                    openings_cache.pop(tid, None)
            if isinstance(gap_desks, dict):
                gap_desks[tid] = slug
            if slug == "goldbach":
                _upsert_gap_list(goldbach_gaps, tid, gap, indexes=gap_indexes)
            elif isinstance(problems, dict) and slug in problems:
                _upsert_gap_list(problems[slug].get("gaps"), tid, gap, indexes=gap_indexes)
            if status == "closed" and closed_reason != "seed_claims_closed":
                tickets = closed_tickets if getattr(desk_obj, "three_db_lifecycle", None) is store_lifecycle else None
                _release_closed_task_leases(desk_obj, tid, closed_reason, closed_tickets=tickets)
            touched_desks.add(slug)
            synced += 1
            continue

        plain = _normalize_plain_statement(meta.get("plain_statement"), tid)
        brief = _normalize_brief(meta.get("brief"))
        stmt = row["statement"]
        route_id = row["route_id"] or "default"
        gap = {
            "id": tid,
            "module": row["module"],
            "file": row["file"],
            "statement": stmt,
            "plain_statement": plain,
            "brief": brief,
            "source": str(meta.get("source") or ""),
            "program": str(meta.get("program") or ""),
            "track": route_id,
            "parallel": True,
            "assumptions": [],
            "depends_on": json.loads(row["depends_on_json"] or "[]"),
            "imports": json.loads(row["imports_json"] or "[]"),
            "role": meta.get("role") if meta.get("role") in _VALID_ROLES else "lemma",
            "depth": int(row["depth"] or 0),
            "dynamic": True,
        }
        if row["parent_id"]:
            gap["route_parent"] = row["parent_id"]
        if meta.get("challenge_only"):
            gap["challenge_only"] = True
        if status == "closed":
            gap["claims_closed"] = True
            if closed_reason:
                gap["claims_closed_reason"] = closed_reason
        points_base = max(1, int(row["points_base"] or 1))
        if points_base > 1:
            gap["points_base"] = points_base
        desk_obj.gaps[tid] = gap
        desk_obj.statement_hashes[tid] = hashlib.sha256(stmt.encode("utf-8")).hexdigest()
        if isinstance(gap_desks, dict):
            gap_desks[tid] = slug
        if isinstance(task_route, dict):
            task_route[tid] = route_id
        for other_slug, other_desk in desks.items():
            if other_slug != slug and tid in other_desk.gaps:
                additions_only = False
                migrate_task_records_between_desks(app, other_slug, slug, tid)
                remove_task_from_desk(app, other_slug, tid, reason="moved", invalidate=False)
                touched_desks.add(other_slug)
        if slug == "goldbach":
            _upsert_gap_list(goldbach_gaps, tid, gap, indexes=gap_indexes)
        elif isinstance(problems, dict) and slug in problems:
            _upsert_gap_list(problems[slug].get("gaps"), tid, gap, indexes=gap_indexes)
        opened_at = int(row["opened_at"] or row["created_at"] or time.time())
        if service is None:
            try:
                with desk_obj.transaction(write=True) as dconn:
                    if dconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_task_openings'"
                    ).fetchone():
                        dconn.execute(
                            """
                            INSERT INTO goldbach_task_openings(gap, opened_at) VALUES (?, ?)
                            ON CONFLICT(gap) DO UPDATE SET opened_at = excluded.opened_at
                            """,
                            (tid, opened_at),
                        )
            except sqlite3.Error:
                pass
            openings_cache = getattr(desk_obj, "openings", None)
            if isinstance(openings_cache, dict):
                openings_cache[tid] = opened_at
        else:
            openings_cache = getattr(desk_obj, "openings", None)
            if isinstance(openings_cache, dict):
                openings_cache.pop(tid, None)
        if status == "closed":
            tickets = closed_tickets if getattr(desk_obj, "three_db_lifecycle", None) is store_lifecycle else None
            _release_closed_task_leases(desk_obj, tid, closed_reason, closed_tickets=tickets)
        touched_desks.add(slug)
        synced += 1

    for slug in restored:
        # A re-published seed belongs at its original position, not at the end
        # of a previously paginated desk. Keep the other live, hydrated values.
        live = desks[slug].gaps
        ordered = {tid: live[tid] for tid in projected[slug] if tid in live}
        desks[slug].gaps = {**ordered, **live}
        gaps = goldbach_gaps if slug == "goldbach" else problems[slug]["gaps"]
        gaps[:] = desks[slug].gaps.values()

    if task_ids is None:
        touched_desks |= _sync_control_plane_reductions(app, store, parent_ids=None)
        touched_desks |= _apply_control_plane_proof_imports(app, store)
    else:
        related_parents: set[str] = set(task_ids)
        with store._lock:
            ph = ",".join("?" for _ in task_ids)
            for r in store._conn.execute(
                f"""
                SELECT DISTINCT r.parent_id
                FROM reductions r
                JOIN reduction_premises p ON p.reduction_id = r.id
                WHERE p.child_task_id IN ({ph})
                """,
                tuple(task_ids),
            ).fetchall():
                related_parents.add(r["parent_id"])
        touched_desks |= _sync_control_plane_reductions(app, store, parent_ids=related_parents)

    if additions_only:
        # Invalidation already soft-expires dependent desks. Only prewarm the
        # affected desks, without dropping every other desk's cached verdicts.
        for slug in touched_desks:
            # A newly launched desk must show its first task immediately.
            _invalidate_desk_cache(app, desks[slug], verdicts=True,
                                   soft=slug not in initially_empty, trigger_refresh=True)
        return synced

    if service is not None and membership_changed:
        # Old verdicts can belong to another desk after a move. Soft-expiring
        # that desk would still allow a stale overview to disclose the task.
        touched_desks.update(desks)
    board_cache = getattr(app, "BOARD_CACHE", None)
    if touched_desks:
        for slug in touched_desks:
            desk_obj = desks[slug]
            if hasattr(app, "invalidate_desk_cache"):
                try:
                    app.invalidate_desk_cache(desk_obj, verdicts=True)
                except Exception:
                    pass
            if board_cache is not None and hasattr(board_cache, "invalidate_claim_counts"):
                try:
                    board_cache.invalidate_claim_counts(desk_obj)
                except Exception:
                    pass
    return synced
