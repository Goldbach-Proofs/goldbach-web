"""Bridge between Goldbach v3 control-plane store and the preserved original Desk/Frontend runtime.

Responsibilities:
- Seed existing catalogue tasks from `deploy/server.py` DESKS into PlatformStore (idempotent, <100ms).
- Mirror accepted v3 pull-worker proofs back into the original Desk `verdicts` table and invalidate
  BOARD_CACHE so the untouched original frontend immediately displays newly verified lemmas.
- Merge control-plane verified proofs on top of the snapshot `verified-imports.json` so existing
  verified proofs are never lost or emptied on startup.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from . import policy
from .store import PlatformStore
from ..dep_overlay import apply_runtime_proof_imports

try:
    if __package__ and __package__.startswith("deploy."):
        from ... import reductions as _reductions
    else:
        import reductions as _reductions  # type: ignore[no-redef]
except ImportError:
    _reductions = None

_VALID_ROLES = frozenset({"lemma", "target", "conditional", "endpoint"})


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
    if desk_obj is None or not task_id or store.task_exists(task_id):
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
    static_deps = [d for d in (gap.get("depends_on") or []) if isinstance(d, str)]
    now = int(time.time())
    with store._tx():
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
                _upsert_gap_list(goldbach_gaps, pid, updated)
            elif isinstance(problems, dict) and slug in problems:
                _upsert_gap_list(problems[slug].get("gaps"), pid, updated)
            touched.add(slug)
    return touched


def _invalidate_desk_cache(
    app: Any,
    desk_obj: Any,
    *,
    verdicts: bool = False,
    soft: bool = False,
    trigger_refresh: bool = False,
) -> None:
    """Invalidate a desk's board cache, tolerating legacy test mocks without a `soft` kwarg."""
    inv = getattr(app, "invalidate_desk_cache", None)
    if callable(inv):
        if soft:
            try:
                inv(desk_obj, verdicts=verdicts, soft=True)
            except TypeError:
                inv(desk_obj, verdicts=verdicts)
        else:
            inv(desk_obj, verdicts=verdicts)
    if soft and trigger_refresh:
        board_cache = getattr(app, "BOARD_CACHE", None)
        if (
            board_cache is not None
            and isinstance(getattr(board_cache, "snapshots", None), dict)
            and desk_obj in board_cache.snapshots
            and callable(getattr(app, "research_status", None))
        ):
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
    for slug, tids in touched_by_desk.items():
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
        for tid in tids:
            gap = desk_obj.gaps.get(tid)
            if gap is None:
                continue
            if slug == "goldbach":
                _upsert_gap_list(goldbach_gaps, tid, gap)
            elif isinstance(problems, dict) and slug in problems:
                _upsert_gap_list(problems[slug].get("gaps"), tid, gap)
    return set(touched_by_desk.keys())


def seed_tasks_from_desks(
    store: PlatformStore,
    desks: dict[str, Any],
    *,
    catalogue_docs: dict[str, dict[str, Any]] | None = None,
    verified_imports_map: dict[str, str] | None = None,
) -> int:
    """Idempotently sync tasks & routes from existing DESKS into PlatformStore without touching proofs_dir."""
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
        store._conn.execute(
            """
            UPDATE tasks SET status=?, closed_reason=?, resolved_module=?, resolved_sha256=?,
                canonical_submission_id=?, updated_at=?
            WHERE id=? AND origin='seed' AND status='open'
            """,
            (status, reason, *resolution, int(time.time()), tid),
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
                        store._conn.execute(
                            """
                            UPDATE tasks SET status='open', closed_reason='', updated_at=?
                            WHERE id=? AND origin='seed' AND status='closed' AND closed_reason='seed_claims_closed'
                            """,
                            (now, tid),
                        )
                    existing_row = store._conn.execute(
                        "SELECT origin, depends_on_json, metadata_json FROM tasks WHERE id=?",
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
                                store._conn.execute(
                                    "UPDATE tasks SET depends_on_json=?, metadata_json=?, updated_at=? WHERE id=?",
                                    (json.dumps(merged_deps), json.dumps(existing_meta, ensure_ascii=False), now, tid),
                                )
                            elif cp_deps != static_deps:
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


def sync_verified_to_desk(app: Any, store: PlatformStore, job_id: str, job_result: dict[str, Any]) -> bool:
    """Bridge an accepted pull-worker proof/refutation/assembly verdict into the original Desk DB."""
    if not app or job_result.get("verdict") != "accepted":
        return False

    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") not in ("verify", "assembly"):
        return False

    payload = job.get("payload") or {}
    desk_sub_id = str(payload.get("desk_submission_id") or "").strip()
    is_concurrent_accepted = job_result.get("submission_state") == "superseded"
    # Concurrent ACCEPTED proofs with a Desk lease MUST still sync into goldbach_leases +
    # record_verdict so the 1-hour shared reward pool can split points across all qualifiers.
    if is_concurrent_accepted and not desk_sub_id:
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
        return False

    kind = "prove" if job["kind"] == "assembly" else str(payload.get("kind") or "prove")
    if kind not in ("prove", "refute"):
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
                )
            if ok:
                board_cache = getattr(app, "BOARD_CACHE", None)
                if board_cache is not None and hasattr(board_cache, "invalidate_claim_counts"):
                    board_cache.invalidate_claim_counts(desk_obj)
                _invalidate_desk_cache(app, desk_obj, verdicts=True, soft=True, trigger_refresh=True)
            return bool(ok)
        except (sqlite3.Error, ValueError):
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
            ensure_verdicts_table(conn, desk_obj.db_path)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)",
                (run_id, 1, raw_body),
            )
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
                if kind == "refute" and not desk_sub_id and conn.execute(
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
                    _invalidate_desk_cache(app, other_desk, verdicts=False, soft=True, trigger_refresh=True)
        return inserted.rowcount == 1
    except (sqlite3.Error, ValueError):
        return False


def sync_rejected_to_desk(app: Any, store: PlatformStore, job_id: str, job_result: dict[str, Any]) -> bool:
    """Propagate a rejected/error control-plane verdict into legacy Desk verdicts & goldbach_leases."""
    if not app or job_result.get("verdict") not in ("rejected", "error"):
        return False
    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") not in ("verify", "assembly"):
        return False
    payload = job.get("payload") or {}
    task_id = str(payload.get("task_id") or "")
    task = store.get_task(task_id) if task_id else None
    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(task["desk"]) if task else None
    if desk_obj is None:
        return False
    desk_sub_id = str(payload.get("desk_submission_id") or "").strip()
    diag = str(job_result.get("diagnostic") or "REJECTED: verification failed")[:4000]
    verdict = "REJECTED" if job_result.get("verdict") == "rejected" else None
    now = int(time.time())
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
            if desk_sub_id:
                cur = conn.execute(
                    """
                    UPDATE goldbach_leases
                    SET run_id = CASE WHEN ? IS NOT NULL THEN COALESCE(run_id, ?) ELSE run_id END,
                        verdict = COALESCE(?, verdict),
                        finished_at = CASE WHEN ? IS NOT NULL THEN COALESCE(finished_at, ?) ELSE finished_at END,
                        private_diagnostic = ?
                    WHERE pr = 0 AND head = ?
                    """,
                    (verdict, run_id, verdict, verdict, now, diag, desk_sub_id),
                )
                updated_lease = cur.rowcount > 0
        if inserted_verdict or updated_lease:
            _invalidate_desk_cache(app, desk_obj, verdicts=True, soft=True, trigger_refresh=True)
        return inserted_verdict or updated_lease
    except (sqlite3.Error, ValueError):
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
            _invalidate_desk_cache(app, desk_obj, verdicts=False, soft=True, trigger_refresh=True)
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
                cat = _reductions.catalogue(conn, desk_obj.gaps)
                plans = list(_reductions.assembly_plans(conn, desk_obj.gaps))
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


def _upsert_gap_list(gap_list: Any, tid: str, gap: dict[str, Any]) -> None:
    if not isinstance(gap_list, list):
        return
    for idx, existing in enumerate(gap_list):
        if isinstance(existing, dict) and existing.get("id") == tid:
            gap_list[idx] = gap
            return
    gap_list.append(gap)


def _remove_gap_list(gap_list: Any, tid: str) -> None:
    if not isinstance(gap_list, list):
        return
    gap_list[:] = [item for item in gap_list if not (isinstance(item, dict) and item.get("id") == tid)]


def invalidate_desk_views(app: Any, desk_slugs: set[str] | list[str]) -> None:
    if app is None or not desk_slugs:
        return
    desks = getattr(app, "DESKS", None) or {}
    board_cache = getattr(app, "BOARD_CACHE", None)
    for slug in desk_slugs:
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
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
    existed = tid in desk_obj.gaps
    desk_obj.gaps.pop(tid, None)
    desk_obj.statement_hashes.pop(tid, None)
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


def _release_closed_task_leases(desk_obj: Any, tid: str, reason: str) -> None:
    """Release unsubmitted active Desk leases and display heartbeats for a closed task."""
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


def sync_dynamic_tasks_to_desks(app: Any, store: PlatformStore, task_ids: list[str] | None = None) -> int:
    """Project control-plane tasks, metadata updates, and close/reopen states into live original DESKS + BOARD_CACHE."""
    if app is None:
        return 0
    desks = getattr(app, "DESKS", None) or {}
    if not desks:
        return 0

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

    for row in rows:
        slug = row["desk"]
        desk_obj = desks.get(slug)
        if desk_obj is None:
            continue
        tid = row["id"]
        vis = str(row["visibility"] if "visibility" in row.keys() else "public")
        if vis != "public" or slug in hidden_desks:
            for dslug, dobj in desks.items():
                if tid in dobj.gaps and remove_task_from_desk(app, dslug, tid, reason="reserve_pool", invalidate=False):
                    touched_desks.add(dslug)
                    synced += 1
            continue
        meta = json.loads(row["metadata_json"] or "{}")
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
                and existing.get("claims_closed")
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
            if (
                task_ids is not None
                or moved_from is not None
                or meta.get("desk_overridden")
                or meta.get("route_overridden")
                or meta.get("deps_overridden")
            ):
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
            desk_obj.gaps[tid] = gap
            desk_obj.statement_hashes[tid] = hashlib.sha256(row["statement"].encode("utf-8")).hexdigest()
            if isinstance(gap_desks, dict):
                gap_desks[tid] = slug
            if slug == "goldbach":
                _upsert_gap_list(goldbach_gaps, tid, gap)
            elif isinstance(problems, dict) and slug in problems:
                _upsert_gap_list(problems[slug].get("gaps"), tid, gap)
            if status == "closed" and closed_reason != "seed_claims_closed":
                _release_closed_task_leases(desk_obj, tid, closed_reason)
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
        if status == "closed":
            gap["claims_closed"] = True
            if closed_reason:
                gap["claims_closed_reason"] = closed_reason
        desk_obj.gaps[tid] = gap
        desk_obj.statement_hashes[tid] = hashlib.sha256(stmt.encode("utf-8")).hexdigest()
        if isinstance(gap_desks, dict):
            gap_desks[tid] = slug
        if isinstance(task_route, dict):
            task_route[tid] = route_id
        for other_slug, other_desk in desks.items():
            if other_slug != slug and tid in other_desk.gaps:
                migrate_task_records_between_desks(app, other_slug, slug, tid)
                remove_task_from_desk(app, other_slug, tid, reason="moved", invalidate=False)
                touched_desks.add(other_slug)
        if slug == "goldbach":
            _upsert_gap_list(goldbach_gaps, tid, gap)
        elif isinstance(problems, dict) and slug in problems:
            _upsert_gap_list(problems[slug].get("gaps"), tid, gap)
        try:
            with desk_obj.transaction(write=True) as dconn:
                if dconn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goldbach_task_openings'"
                ).fetchone():
                    dconn.execute(
                        "INSERT OR IGNORE INTO goldbach_task_openings(gap, opened_at) VALUES (?, ?)",
                        (tid, int(row["opened_at"] or row["created_at"] or time.time())),
                    )
        except sqlite3.Error:
            pass
        if status == "closed":
            _release_closed_task_leases(desk_obj, tid, closed_reason)
        touched_desks.add(slug)
        synced += 1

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


def merge_verified_imports_bytes(snapshot_map: dict[str, str] | None, store: PlatformStore | None) -> bytes:
    """Merge snapshot verified-imports.json with newly verified control-plane proofs (never losing snapshot entries)."""
    merged: dict[str, str] = dict(snapshot_map or {})
    if store is not None:
        try:
            cp_map = json.loads(store.get_verified_imports_bytes())
            if isinstance(cp_map, dict):
                merged.update(cp_map)
        except (ValueError, OSError):
            pass
    return (json.dumps(merged, sort_keys=True, indent=2) + "\n").encode("utf-8")
