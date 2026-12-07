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

    def desk_status(tid, mod, gap, proved_in_desk):
        if tid in proved_in_desk or mod in vmap:
            return "proved"
        return "closed" if gap.get("claims_closed") else "open"

    def close_if_open(tid, slug, mod, status):
        resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
        store._conn.execute(
            """
            UPDATE tasks SET status=?, closed_reason=?, resolved_module=?, resolved_sha256=?,
                canonical_submission_id=?, updated_at=?
            WHERE id=? AND desk=? AND status='open'
            """,
            (status, "seed_claims_closed" if status == "closed" else "", *resolution, int(time.time()), tid, slug),
        )

    def current_desk_status(task: sqlite3.Row) -> str:
        # The store calls this under its lock before awarding a seed task, which the Desk may have solved since import.
        desk = desks.get(task["desk"])
        proved: set[str] = set()
        if desk is not None:
            try:
                with desk.transaction() as conn:
                    proved = set(desk.proved_gaps(conn))
            except sqlite3.Error:
                pass
        gap = (getattr(desk, "gaps", None) or {}).get(task["id"], {})
        status = desk_status(task["id"], task["module"], gap, proved)
        if status != "open":
            close_if_open(task["id"], task["desk"], task["module"], status)
        return status

    with store._tx():
        store.desk_task_status = current_desk_status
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
            try:
                with desk_obj.transaction() as dconn:
                    proved_in_desk = set(desk_obj.proved_gaps(dconn))
            except Exception:
                proved_in_desk = set()

            gaps_map = getattr(desk_obj, "gaps", {}) or {}
            for gap in gaps_map.values():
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
                status = desk_status(tid, mod, gap, proved_in_desk)
                resolution = (mod, vmap.get(mod), "seed") if status == "proved" else (None, None, None)
                closed_reason = "seed_claims_closed" if status == "closed" else ""
                meta = {
                    "plain_statement": gap.get("plain_statement") or {},
                    "brief": gap.get("brief") or {},
                    "source": gap.get("source") or "",
                    "program": gap.get("program") or "",
                }
                cur = store._conn.execute(
                    """
                    INSERT OR IGNORE INTO tasks(
                        id, desk, route_id, module, file, statement, statement_sha256,
                        origin, status, closed_reason, points_base, opened_at,
                        depends_on_json, imports_json, metadata_json, author_handle,
                        lean_checked_at, resolved_module, resolved_sha256,
                        canonical_submission_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        tid, slug, str(gap.get("track") or gap.get("route") or "default"),
                        mod, fpath, stmt, policy.sha256_text(stmt),
                        "seed", status, closed_reason,
                        1, now,
                        json.dumps(gap.get("depends_on") or []),
                        json.dumps(gap.get("imports") or []),
                        json.dumps(meta, ensure_ascii=False),
                        "seed-import", now,
                        *resolution,
                        now, now,
                    ),
                )
                if cur.rowcount:
                    imported += 1
                elif status != "open":
                    close_if_open(tid, slug, mod, status)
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
    if not app or job_result.get("verdict") != "accepted" or job_result.get("submission_state") == "superseded":
        return False

    job = store.get_job(job_id, viewer={"actor_id": 0, "scopes": ["admin"]})
    if not job or job.get("kind") not in ("verify", "assembly"):
        return False

    payload = job.get("payload") or {}
    task_id = str(payload.get("task_id") or "")
    if not task_id:
        return False

    task = store.get_task(task_id)
    if not task:
        return False

    desks = getattr(app, "DESKS", None) or {}
    desk_obj = desks.get(task["desk"])
    if desk_obj is None or task_id not in getattr(desk_obj, "gaps", {}):
        return False

    kind = "prove" if job["kind"] == "assembly" else str(payload.get("kind") or "prove")
    if kind not in ("prove", "refute"):
        return False

    module = task.get("resolved_module") or task["module"]
    sha = task.get("resolved_sha256")
    if not sha:
        with store._lock:
            row = store._conn.execute(
                "SELECT entry_sha256 FROM verified_proofs WHERE module = ?",
                (module,),
            ).fetchone()
        sha = row["entry_sha256"] if row else None
    if not sha or len(sha) != 64:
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

    try:
        with desk_obj.transaction(write=True) as conn:
            ensure_verdicts_table(conn, desk_obj.db_path)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)",
                (run_id, 1, raw_body),
            )
            if inserted.rowcount == 1:
                desk_obj.record_verdict(record, conn)
            desk_sub_id = str(payload.get("desk_submission_id") or "").strip()
            if desk_sub_id:
                now = int(time.time())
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
                        "ACCEPTED: authoritative Leck/Lean verification succeeded; queued for proof merge train.",
                        desk_sub_id,
                    ),
                )
        if inserted.rowcount == 1 and hasattr(app, "invalidate_desk_cache"):
            app.invalidate_desk_cache(desk_obj, verdicts=True)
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
        if (inserted_verdict or updated_lease) and hasattr(app, "invalidate_desk_cache"):
            app.invalidate_desk_cache(desk_obj, verdicts=True)
        return inserted_verdict or updated_lease
    except (sqlite3.Error, ValueError):
        return False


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
    gap_desks = getattr(app, "GAP_DESKS", None)
    if isinstance(gap_desks, dict) and gap_desks.get(tid) == slug:
        gap_desks.pop(tid, None)
    task_route = getattr(app, "TASK_ROUTE", None)
    if isinstance(task_route, dict) and existed:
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
            rows = store._conn.execute(
                """
                SELECT * FROM tasks
                WHERE origin != 'seed'
                   OR status = 'closed'
                   OR visibility != 'public'
                   OR metadata_json LIKE '%"desk_overridden": true%'
                   OR metadata_json LIKE '%"desk_overridden":true%'
                   OR metadata_json LIKE '%"route_overridden": true%'
                   OR metadata_json LIKE '%"route_overridden":true%'
                ORDER BY created_at ASC
                """
            ).fetchall()

    hidden_desks = store.hidden_desk_slugs()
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
            if task_ids is None and moved_from is None and not meta.get("desk_overridden") and not meta.get("route_overridden") and closed_reason == "seed_claims_closed" and existing.get("claims_closed"):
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
            if task_ids is not None or moved_from is not None or meta.get("desk_overridden") or meta.get("route_overridden"):
                gap["depends_on"] = json.loads(row["depends_on_json"] or "[]")
                gap["imports"] = json.loads(row["imports_json"] or "[]")
                route_id = str(row["route_id"] or "").strip()
                if route_id and route_id != "default":
                    gap["track"] = route_id
                    if isinstance(task_route, dict):
                        task_route[tid] = route_id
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
            "role": "lemma",
            "dynamic": True,
        }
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
