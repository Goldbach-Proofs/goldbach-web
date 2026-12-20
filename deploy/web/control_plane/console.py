"""Read models for authenticated operators in the active workspace."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable

from ..desk.workbench import online_counts
from . import ci_v4
from ._queue_reads import (
    DISPATCHABLE_V4, QUEUE_PHASES, queue_summary,
    _PUBLIC_JOB, _PUBLIC_JOBS_SCAN, _PUBLIC_SUBMISSION, _PUBLIC_SUBMISSIONS_SCAN, _public_jobs_scan,
)
from .store import PlatformStore, StoreError, _conn_has_hard_flag_tables, has_admin_scope, has_super_admin_scope

Query = Callable[[str, str], str]
_RANGES = {"24h": (24, 3600), "7d": (7, 86400), "30d": (30, 86400)}
_STATES = {"queued", "running", "accepted", "rejected", "error", "cancelled", "superseded"}
_SECRET = re.compile(r"gb_[a-zA-Z0-9_-]{32,}|[0-9a-fA-F]{64}")


def session(store: PlatformStore, actor: dict[str, Any]) -> dict[str, Any]:
    scopes = actor["scopes"]
    admin = has_admin_scope(scopes)
    return {
        **actor,
        "environment": os.environ.get("WEB_ENV") or "local",
        "is_admin": admin,
        "can_manage_tokens": admin and (has_super_admin_scope(scopes) or not store.has_active_super_admin()),
    }


def _active_jobs(db, public_only: bool, now: int) -> dict[str, Any]:
    """Count active jobs and their ages in one snapshot, without reading job bodies."""
    visibility = f"AND {_PUBLIC_JOB}" if public_only else ""
    rows = db.execute(f"""
        WITH active AS (
            SELECT state, created_at,
                   CASE WHEN ci_backend='v3' THEN 'v3_' || state
                        WHEN ci_backend!='v4' THEN NULL
                        WHEN state='running' THEN 'v4_running'
                        WHEN ci_v4_dispatched_at IS NOT NULL THEN 'v4_dispatched'
                        WHEN ci_v4_next_retry_at > ? THEN 'v4_retry'
                        ELSE 'v4_ready' END AS phase,
                   CASE WHEN state='running' AND {DISPATCHABLE_V4} THEN 1 END AS pending_batch
            FROM jobs WHERE state IN ('queued','running') {visibility}
        )
        SELECT state, phase, COUNT(*), MIN(created_at),
               COUNT(*) FILTER (WHERE created_at <= ?),
               COUNT(*) FILTER (WHERE created_at <= ?), COUNT(pending_batch)
        FROM active GROUP BY state, phase
    """, (now, now - 3600, now - 86400))
    jobs = {"queued": 0, "running": 0}
    counts = dict.fromkeys(QUEUE_PHASES, 0)
    ages = {}
    pending_batches = 0
    for state, phase, total, first, hour, day, partial in rows:
        jobs[state] += total
        if phase is None:
            continue
        pending_batches += partial
        counts[phase] = total
        ages[phase] = {
            "under_1h": total - hour, "from_1h_to_24h": hour - day, "at_least_24h": day,
            "oldest_created_at": first,
        }
    return {
        "jobs": jobs, **queue_summary(counts), "job_ages": ages,
        "pending_statement_batches": pending_batches, "generated_at": now,
    }


def dispatch(store: PlatformStore, actor: dict[str, Any], *, view: str = "") -> dict[str, Any]:
    """Combine the scope-specific queue summary with the worker roster."""
    public_only = not has_admin_scope(actor["scopes"])
    if view == "active":
        now = int(time.time())
        with store._read_core() as db:
            result = _active_jobs(db, public_only, now)
            workers = [dict(row) for row in db.execute("""
                SELECT worker_id, slots_total, slots_busy, cpu_count, mem_free_mb,
                       capabilities_json, base_revision, last_seen_at FROM workers ORDER BY worker_id
            """)]
        for row in workers:
            row["capabilities"] = json.loads(row.pop("capabilities_json") or "[]")
            row["online"] = row["last_seen_at"] >= now - 180
        return {
            **result, "workers": workers, "public_only": public_only,
            "ci_dispatch_mode": store.current_dispatch_mode(),
            "ci_v4_configured": bool(ci_v4.get_ci_v4_token()),
        }
    if view:
        raise StoreError("invalid_view", "view must be active")
    return {
        **store.overview(public_only=public_only),
        "workers": store.list_workers(),
        "public_only": public_only,
    }


def research_list(store: PlatformStore, key: str, result: dict[str, Any], *, include_deleted: bool) -> dict[str, Any]:
    # Task and route filters need only the desk labels and visibility. Keep
    # profiles and catalogue-wide task counts on the dedicated desks page.
    where = "" if include_deleted else "WHERE visibility IN ('public','reserve')"
    with store._read_core(short=True) as db:
        rows = db.execute(f"SELECT slug, title_zh, title_en, visibility FROM desks {where} ORDER BY slug").fetchall()
    desks = [dict(row) for row in rows]
    # A route can outlive its desk. Apply the desk picker boundaries on the
    # server too, including a desk hidden since the list was read.
    visible = {d["slug"] for d in desks}
    items = [item for item in result[key] if item["desk"] in visible]
    return {**result, key: items, "desks": desks}


def _progress(db) -> dict[str, Any]:
    # A task is ready iff every prerequisite is proved. Like _task_readiness,
    # resolve prerequisites globally, including ones on a now-hidden desk.
    # Group identical lists before expanding them. This keeps repeated long
    # chains cheap, without shipping all solved IDs and dependencies to Python.
    if hasattr(db, "pg"):
        source, dependencies = "tasks", "json_array_elements_text(g.deps::json)"
    else:
        # This is a catalogue-wide aggregate. The desk/status index turns a
        # sequential scan into a random table lookup for every dependency list.
        source, dependencies = "tasks NOT INDEXED", "json_each(g.deps)"
    rows = db.execute(f"""
        WITH groups_by_desk AS (
            SELECT desk, status, CASE WHEN status='open' THEN depends_on_json END AS deps, COUNT(*) AS n
            FROM {source} WHERE visibility IN ('public','reserve') GROUP BY 1, 2, 3
        )
        SELECT d.slug, d.title_zh, d.title_en, d.visibility, g.status,
               SUM(CASE WHEN g.status!='open' THEN 0
                        WHEN g.deps IN ('[]','') THEN g.n
                        WHEN NOT EXISTS (
                            SELECT 1 FROM {dependencies} dep
                            LEFT JOIN tasks p ON p.id=dep.value AND p.status='proved'
                            WHERE p.id IS NULL
                        ) THEN g.n ELSE 0 END) AS ready,
               SUM(g.n)
        FROM desks d LEFT JOIN groups_by_desk g ON g.desk=d.slug
        WHERE d.visibility IN ('public','reserve') GROUP BY 1, 2, 3, 4, 5 ORDER BY d.slug
    """).fetchall()
    pending_routes = db.execute("""
        SELECT COUNT(*) FROM routes r JOIN desks d ON r.desk=d.slug
        WHERE r.status='pending' AND d.visibility IN ('public','reserve')
    """).fetchone()[0]
    pending_flags = 0
    if _conn_has_hard_flag_tables(db):
        pending_flags = db.execute("""
            SELECT COUNT(*) FROM task_hard_flags f JOIN tasks t ON f.task_id=t.id
            JOIN desks d ON t.desk=d.slug JOIN desks original ON f.desk=original.slug
            WHERE f.status='pending_review' AND t.visibility IN ('public','reserve')
              AND d.visibility IN ('public','reserve') AND original.visibility IN ('public','reserve')
        """).fetchone()[0]

    counts = dict.fromkeys(("open", "proved", "refuted", "closed"), 0)
    desks: dict[str, dict[str, Any]] = {}
    for slug, zh, en, visibility, status, ready, n in rows:
        if slug not in desks:
            desks[slug] = {
                "slug": slug, "title_zh": zh, "title_en": en, "visibility": visibility,
                "total": 0, "ready": 0, "open": 0, "proved": 0, "refuted": 0, "closed": 0,
            }
        if status is None:
            continue
        desk = desks[slug]
        counts[status] += n
        desk[status] += n
        desk["total"] += n
        desk["ready"] += ready
    return {
        "tasks": counts, "desks": list(desks.values()),
        "pending_flags": pending_flags, "pending_routes": pending_routes,
    }


def _activity_rows(db, public_only: bool, start: int, step: int, now: int, *, dashboard: bool):
    # The dashboard shares one visibility scan across counts, recent IDs and
    # trend buckets. A standalone trend can filter by time before checking scope.
    source = "submissions"
    visible_cte = job_scope = trend_scope = ""
    if public_only and dashboard:
        visible_cte = f"""visible AS MATERIALIZED (
            SELECT id, state, created_at FROM submissions WHERE {_PUBLIC_SUBMISSIONS_SCAN}
        ),"""
        source = "visible"
        job_scope = "AND " + _public_jobs_scan("SELECT id FROM visible")
    elif public_only:
        trend_scope = "AND " + _PUBLIC_SUBMISSIONS_SCAN
    window = (start, step, start, now)
    trend = f"""
        SELECT (created_at - ?) / ? AS bucket, COUNT(*) AS total,
               COUNT(*) FILTER (WHERE state='accepted') AS accepted
        FROM {source} WHERE created_at BETWEEN ? AND ? {trend_scope} GROUP BY 1
    """
    if not dashboard:
        return db.execute(trend, window).fetchall()

    # Each section contributes its own rows, avoiding a product of recent
    # items and buckets. The queue counts survive even if both are empty.
    return db.execute(f"""
        WITH {visible_cte} active AS (
            SELECT COUNT(*) FILTER (WHERE state='queued') AS queued,
                   COUNT(*) FILTER (WHERE state='running') AS running,
                   (SELECT COUNT(*) FROM {source} WHERE state='running') AS verifying
            FROM jobs WHERE state IN ('queued','running') {job_scope}
        ), recent AS (
            SELECT item.id, item.task_id, item.handle, item.state, item.created_at
            FROM (
                SELECT id FROM {source} ORDER BY created_at DESC, id DESC LIMIT 5
            ) page JOIN submissions item ON item.id=page.id
        ), trend AS ({trend}), sections(kind) AS (VALUES ('recent'), ('trend'))
        SELECT active.*, recent.*, trend.*
        FROM active CROSS JOIN sections
        LEFT JOIN recent ON sections.kind='recent'
        LEFT JOIN trend ON sections.kind='trend'
        ORDER BY recent.created_at DESC, recent.id DESC
    """, window).fetchall()


def overview(store: PlatformStore, actor: dict[str, Any], period: str, *, view: str = "") -> dict[str, Any]:
    if period not in _RANGES:
        raise StoreError("invalid_range", "range must be 24h, 7d or 30d")
    if view not in ("", "dashboard", "progress"):
        raise StoreError("invalid_view", "view must be dashboard or progress")
    public_only = not has_admin_scope(actor["scopes"])
    # Preserve the full response for existing clients. Neither of the
    # console's narrower views needs to populate the shared counts cache.
    result = {} if view else store.overview(public_only=public_only)
    with store._read_core() as db:
        result.update(_progress(db))
        if view == "progress":
            return {**result, "generated_at": int(time.time())}
        # Hourly or calendar-day buckets, including the current one, in Asia/Shanghai.
        count, step = _RANGES[period]
        now = int(time.time())
        start = now - (now + 8 * 3600) % step - (count - 1) * step
        rows = _activity_rows(db, public_only, start, step, now, dashboard=view == "dashboard")
    if view == "dashboard":
        counts = rows[0]
        fields = ("id", "task_id", "handle", "state", "created_at")
        result.update(
            jobs={"queued": counts["queued"], "running": counts["running"]},
            submissions={"running": counts["verifying"]},
            recent=[{k: row[k] for k in fields} for row in rows if row["id"] is not None],
        )
    trend = [{"ts": start + i * step, "total": 0, "accepted": 0} for i in range(count)]
    for row in rows:
        if row["bucket"] is not None:
            trend[row["bucket"]].update(total=row["total"], accepted=row["accepted"])
    return {**result, "generated_at": now, "range": period, "trend": trend}


def _page(query: Query, default: int) -> tuple[int, int]:
    limit = query("limit", str(default))
    offset = query("offset", "0")
    if (not re.fullmatch("[0-9]{1,3}", limit) or not 1 <= int(limit) <= 100
            or not re.fullmatch("[0-9]{1,9}", offset)):
        raise StoreError("invalid_page", "limit must be 1..100 and offset must be a nonnegative integer of up to 9 digits")
    return int(limit), int(offset)


def _filter(query: Query, key: str) -> str:
    value = query(key, "").strip()
    if len(value) > 256 or "\x00" in value:
        raise StoreError("invalid_filter", f"invalid {key} filter")
    return value


def _queue_page(store, table, fields, clauses, params, limit, offset, *, short, join=""):
    # Count and sort narrow keys. The window shares one visibility scan across
    # the count and page, then only the requested rows need their full fields.
    # An unfiltered count can instead use the engine's fast COUNT(*) path.
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    count = "COUNT(*) OVER ()" if clauses else f"(SELECT COUNT(*) FROM {table})"
    with store._read_core(short=short) as db:
        rows = db.execute(f"""
            SELECT {fields}, page.match_count
            FROM (
                SELECT id, {count} AS match_count FROM {table} {where}
                ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
            ) page
            JOIN {table} item ON item.id=page.id {join}
            ORDER BY item.created_at DESC, item.id DESC
        """, (*params, limit, offset)).fetchall()
        total = rows[0]["match_count"] if rows else 0
        if offset and not rows:  # An out-of-range page has no window result.
            total = db.execute(f"SELECT COUNT(*) FROM {table}{where}", params).fetchone()[0]
    items = [dict(row) for row in rows]
    for item in items:
        del item["match_count"]
    return {table: items, "total": total, "limit": limit, "offset": offset}


def submissions(store: PlatformStore, actor: dict[str, Any], query: Query) -> dict[str, Any]:
    limit, offset = _page(query, 30)
    public_only = not has_admin_scope(actor["scopes"])
    clauses = []
    params = []
    state = _filter(query, "state")
    if state and state != "all":
        if state not in _STATES:
            raise StoreError("invalid_state", "unknown submission state")
        clauses.append("state=?")
        params.append(state)
    targeted = False
    for key in ("desk", "task_id", "handle"):
        value = _filter(query, key)
        if value:
            clauses.append("lower(handle)=lower(?)" if key == "handle" else f"{key}=?")
            params.append(value)
            targeted |= key in ("task_id", "handle")
    if public_only:
        clauses.append(_PUBLIC_SUBMISSION if targeted else _PUBLIC_SUBMISSIONS_SCAN)
    visible_job = f"AND {_PUBLIC_JOB}" if public_only else ""
    fields = """item.id, item.desk, item.task_id, item.kind, item.module, item.handle, item.model,
                item.harness, item.priority, item.file_count, item.total_bytes, item.state, item.points_awarded,
                item.elapsed_ms, item.created_at, item.started_at, item.finished_at, j.id AS job_id, j.ci_backend"""
    join = f"""LEFT JOIN jobs j ON j.id=(
        SELECT id FROM jobs WHERE target_id=page.id AND kind='verify' {visible_job}
        ORDER BY created_at DESC, id DESC LIMIT 1
    )"""
    return _queue_page(store, "submissions", fields, clauses, params, limit, offset, short=targeted, join=join)


def audit(store: PlatformStore, query: Query) -> dict[str, Any]:
    limit, offset = _page(query, 50)
    action, search = _filter(query, "action"), _filter(query, "q")
    clauses = []
    params = []
    if action:
        clauses.append("action=?")
        params.append(action)
    if search:
        clauses.append("(instr(lower(actor_handle),lower(?))>0 OR instr(lower(target),lower(?))>0 "
                       "OR instr(lower(action),lower(?))>0)")
        params.extend([search] * 3)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    # detail_json may contain entire deleted tasks, notes and error payloads.
    # Never fetch it or search through it, even for a super_admin.
    # Compute the filtered total over *all* groups, before restricting the
    # action picker to the first 200. No second scan for a separate count.
    predicate = f"FILTER ({where})" if where else ""
    with store._read_core() as db:
        actions = db.execute(f"""
            SELECT action, SUM(COUNT(*) {predicate}) OVER () FROM audit_log
            GROUP BY action ORDER BY action LIMIT 200
        """, params).fetchall()
        total = actions[0][1] if actions else 0
        # seq is never NULL. Explicit NULLS FIRST lets PostgreSQL walk the
        # primary key backwards instead of sorting the whole audit table.
        events = [] if offset >= total else db.execute(f"""
            SELECT seq, action, actor_handle, target, created_at FROM audit_log {where}
            ORDER BY seq DESC NULLS FIRST LIMIT ? OFFSET ?
        """, (*params, limit, offset)).fetchall()
    items = [dict(row) for row in events]
    for item in items:
        for field in ("actor_handle", "target"):
            item[field] = _SECRET.sub("[redacted]", item[field])[:256]
    return {"events": items, "actions": [row[0] for row in actions], "total": total, "limit": limit, "offset": offset}


def jobs(store: PlatformStore, actor: dict[str, Any], query: Query) -> dict[str, Any]:
    """The queue has the same visibility and counts as the operator overview."""
    limit, offset = _page(query, 25)
    clauses = []
    args = []
    targeted = False
    for key in ("kind", "desk", "ci_backend", "state", "id"):
        value = _filter(query, key)
        if (key == "id" and value) or (key == "state" and value in ("active", "queued", "running")):
            targeted = True
        if key == "state" and value == "active":
            clauses.append("state IN ('running','queued')")
        elif value:
            clauses.append(f"jobs.{key}=?")
            args.append(value)
    if not has_admin_scope(actor["scopes"]):
        clauses.append(_PUBLIC_JOB if targeted else _PUBLIC_JOBS_SCAN)
    fields = """item.id, item.kind, item.desk, item.target_id, item.ci_backend, item.stage, item.state,
                item.attempts, item.created_at, item.started_at, item.finished_at"""
    return _queue_page(store, "jobs", fields, clauses, args, limit, offset, short=targeted)


# Offline maintenance tools retain exclusive ownership of these writes. Limit
# reads to reviewed columns, omitting identities, private notes and proof files.
_RECORDS = {
    "points": ("point_adjustments", "id,handle,gap,points,run_id,effective_at,created_at", "", "id DESC NULLS FIRST"),
    "proofs": ("additional_proofs", "id,handle,gap,original_run_id,commit_sha,reverified_at,created_at", "", "id DESC NULLS FIRST"),
    "bans": ("actor_bans", "handle,created_at,expires_at", "expires_at IS NULL OR expires_at>?", "created_at DESC,actor_key"),
    "strikes": ("actor_strikes", "handle,strikes,last_strike_at", "strikes>0", "strikes DESC,actor_key"),
    "events": ("moderation_events", "id,desk,kind,handle,run_id,gap,created_at", "", "id DESC NULLS FIRST"),
}


def records(app: Any, query: Query) -> dict[str, Any]:
    limit, offset = _page(query, 25)
    kind = _filter(query, "kind")
    if kind not in _RECORDS:
        raise StoreError("invalid_kind", "unknown record type")
    table, columns, condition, order = _RECORDS[kind]
    scoped = kind in ("points", "proofs")
    desk = getattr(app, "DESKS", {}).get(query("desk", "goldbach") if scoped else "goldbach")
    if desk is None:
        raise StoreError("desk_not_found", "研究桌未挂载或不存在", status=404)
    handle = _filter(query, "handle")
    clauses = [f"({condition})"] if condition else []
    args = [int(time.time())] if kind == "bans" else []
    if handle:
        clauses.append("lower(handle)=lower(?)")
        args.append(handle)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with (desk.transaction() if scoped else desk.moderation_tx()) as db:
        total = db.execute(f"SELECT COUNT(*) FROM {table}{where}", args).fetchone()[0]
        rows = [] if offset >= total else db.execute(
            f"SELECT {columns} FROM {table}{where} ORDER BY {order} LIMIT ? OFFSET ?", (*args, limit, offset)
        ).fetchall()
    return {"records": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


_TRAFFIC_RANGES = {"24h": 24, "72h": 72, "7d": 168}
_TRAFFIC_GIB = 1024 ** 3
_CST = timezone(timedelta(hours=8))


def _resolve_traffic_snapshot_path(store: PlatformStore) -> Path | None:
    explicit = (os.environ.get("GOLDBACH_TRAFFIC_REPORT_FILE") or "").strip()
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    candidates: list[Path] = []
    state_env = (os.environ.get("STATE_DIRECTORY") or "").strip()
    if state_env:
        candidates.append(Path(state_env) / "traffic-billing-hourly.json")
    sdir = getattr(store, "state_dir", None)
    if sdir is not None:
        sp = Path(sdir)
        candidates.append(sp / "traffic-billing-hourly.json")
        candidates.append(sp.parent / "traffic-billing-hourly.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _cst_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=_CST).strftime("%Y-%m-%d")


def _zero_traffic_hour(hour_ts: int) -> dict[str, Any]:
    return {
        "ts": hour_ts,
        "nginx_bytes": 0,
        "ecs_tx_bytes": None,
        "ecs_rx_bytes": None,
        "ecs_samples": 0,
        "billable_bytes": 0,
        "billable_source": "no_data",
        "ecs_cost_cny": 0.0,
        "cdn_est_bytes": 0,
        "cdn_est_cost_cny": 0.0,
        "cdn_saved_cny": 0.0,
        "requests": 0,
        "status": {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0},
        "codes": {"304": 0, "406": 0, "410": 0, "426": 0, "429": 0},
        "vi_302": 0,
        "vi_304": 0,
        "top_endpoint": None,
    }


def traffic(store: PlatformStore, query: Query) -> dict[str, Any]:
    """Admin-only hourly traffic & billing read model backed by the host collector snapshot."""
    range_key = (query("range", "24h") or "24h").strip().lower()
    if range_key not in _TRAFFIC_RANGES:
        raise StoreError("invalid_range", "range must be one of 24h, 72h, 7d")
    hour_count = _TRAFFIC_RANGES[range_key]
    now = int(time.time())

    snap_path = _resolve_traffic_snapshot_path(store)
    if snap_path is None:
        return {
            "available": False,
            "reason": "snapshot_missing",
            "message": "主机流量采集快照尚未生成，请在宿主机启用 goldbach-traffic-billing.timer。",
            "range": range_key,
            "generated_at": now,
            "hours": [],
            "endpoints": [],
            "clients": [],
        }
    try:
        raw = json.loads(snap_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "available": False,
            "reason": "snapshot_unreadable",
            "message": "流量采集快照暂时不可读，请稍后刷新或检查宿主机采集任务。",
            "range": range_key,
            "generated_at": now,
            "hours": [],
            "endpoints": [],
            "clients": [],
        }

    collected_at = int(raw.get("collected_at") or now)
    pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
    def price(key, default):
        return float(pricing[key]) if pricing.get(key) is not None else default

    ecs_rate = price("ecs_cny_per_gib", 0.80)
    cdn_rate = price("cdn_cny_per_gib", 0.24)
    tls_overhead = price("tls_overhead_factor", 1.08)
    daily_budget = price("daily_budget_cny", 20.0)
    ref_balance = price("reference_balance_cny", 1000.0)
    pricing_out = {
        "currency": str(pricing.get("currency") or "CNY"),
        "ecs_cny_per_gib": ecs_rate,
        "cdn_cny_per_gib": cdn_rate,
        "tls_overhead_factor": tls_overhead,
        "daily_budget_cny": daily_budget,
        "reference_balance_cny": ref_balance,
    }

    raw_hours = raw.get("hours") if isinstance(raw.get("hours"), list) else []
    by_ts: dict[int, dict[str, Any]] = {}
    for item in raw_hours:
        if isinstance(item, dict) and isinstance(item.get("ts"), (int, float)):
            by_ts[int(item["ts"])] = item

    end_hour = (collected_at // 3600) * 3600
    start_hour = end_hour - (hour_count - 1) * 3600

    dense_hours: list[dict[str, Any]] = []
    ep_agg: dict[str, list[int]] = {}   # path -> [bytes, reqs, s2, s3, s4, s5]
    cl_agg: dict[str, list[Any]] = {}   # ip -> [bytes, reqs, blocked, ua]

    sum_billable = sum_nginx = sum_ecs_tx = sum_ecs_rx = sum_cdn_bytes = sum_reqs = 0
    ecs_nic_hours = 0
    sum_status = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    sum_codes = {"304": 0, "406": 0, "410": 0, "426": 0, "429": 0}
    sum_vi_302 = sum_vi_304 = 0
    vi_get_302 = vi_unpriced = legacy_task_410 = observed_seconds = observed_hours = 0
    redirects_known = tasks_known = True
    sum_ecs_cost = sum_cdn_cost = sum_cdn_saved = 0.0
    peak_hour: dict[str, Any] | None = None

    for i in range(hour_count):
        h_ts = start_hour + i * 3600
        src = by_ts.get(h_ts)
        if src is None or src.get("billable_source") == "no_data":
            dense_hours.append(_zero_traffic_hour(h_ts))
            continue

        st_map = src.get("status") if isinstance(src.get("status"), dict) else {}
        cd_map = src.get("codes") if isinstance(src.get("codes"), dict) else {}
        billable_b = int(src.get("billable_bytes") or 0)
        nginx_b = int(src.get("nginx_bytes") or 0)
        ecs_tx = int(src["ecs_tx_bytes"]) if src.get("ecs_tx_bytes") is not None else None
        ecs_rx = int(src["ecs_rx_bytes"]) if src.get("ecs_rx_bytes") is not None else None
        ecs_samples = int(src.get("ecs_samples") or 0)
        source = str(src.get("billable_source") or "nginx_estimated")
        ecs_cost = float(src.get("ecs_cost_cny") if src.get("ecs_cost_cny") is not None else round((billable_b / _TRAFFIC_GIB) * ecs_rate, 4))
        cdn_b = int(src.get("cdn_est_bytes") or 0)
        cdn_cost = float(src.get("cdn_est_cost_cny") if src.get("cdn_est_cost_cny") is not None else round((cdn_b / _TRAFFIC_GIB) * cdn_rate, 4))
        cdn_saved = float(src.get("cdn_saved_cny") if src.get("cdn_saved_cny") is not None else round((cdn_b / _TRAFFIC_GIB) * max(0.0, ecs_rate - cdn_rate), 4))
        reqs = int(src.get("requests") or 0)
        vi_302 = int(src.get("vi_302") or 0)
        vi_304 = int(src.get("vi_304") or 0)
        observed_hours += 1
        observed_seconds += min(3600, collected_at - h_ts)
        vi_get_302 += int(src.get("vi_get_302") or 0)
        vi_unpriced += int(src.get("vi_unpriced") or 0)
        legacy_task_410 += int(src.get("legacy_task_410") or 0)
        if vi_302 and src.get("vi_get_302") is None:
            redirects_known = False
        if cd_map.get("410") and src.get("legacy_task_410") is None:
            tasks_known = False

        row_status = {k: int(st_map.get(k) or 0) for k in ("2xx", "3xx", "4xx", "5xx")}
        row_codes = {k: int(cd_map.get(k) or 0) for k in ("304", "406", "410", "426", "429")}
        top_ep = src.get("top_endpoint") if isinstance(src.get("top_endpoint"), dict) else None

        dense_hours.append({
            "ts": h_ts,
            "nginx_bytes": nginx_b,
            "ecs_tx_bytes": ecs_tx,
            "ecs_rx_bytes": ecs_rx,
            "ecs_samples": ecs_samples,
            "ecs_mode": src.get("ecs_mode"),
            "ecs_seconds": src.get("ecs_seconds"),
            "billable_bytes": billable_b,
            "billable_source": source,
            "ecs_cost_cny": round(ecs_cost, 4),
            "cdn_est_bytes": cdn_b,
            "cdn_est_cost_cny": round(cdn_cost, 4),
            "cdn_saved_cny": round(cdn_saved, 4),
            "requests": reqs,
            "status": row_status,
            "codes": row_codes,
            "vi_302": vi_302,
            "vi_304": vi_304,
            "legacy_task_410": src.get("legacy_task_410"),
            "top_endpoint": {"path": str(top_ep.get("path") or ""), "bytes": int(top_ep.get("bytes") or 0)} if top_ep else None,
        })

        sum_billable += billable_b
        sum_nginx += nginx_b
        if ecs_tx is not None and source == "ecs_nic":
            sum_ecs_tx += ecs_tx
            ecs_nic_hours += 1
        if ecs_rx is not None:
            sum_ecs_rx += ecs_rx
        sum_cdn_bytes += cdn_b
        sum_reqs += reqs
        sum_ecs_cost += ecs_cost
        sum_cdn_cost += cdn_cost
        sum_cdn_saved += cdn_saved
        sum_vi_302 += vi_302
        sum_vi_304 += vi_304
        for k, v in row_status.items():
            sum_status[k] += v
        for k, v in row_codes.items():
            sum_codes[k] += v
        if peak_hour is None or round(ecs_cost + cdn_cost, 4) > peak_hour["total_cost_cny"]:
            peak_hour = {
                "ts": h_ts, "billable_bytes": billable_b, "ecs_cost_cny": round(ecs_cost, 4),
                "total_cost_cny": round(ecs_cost + cdn_cost, 4),
            }

        for ep in src.get("endpoints") or ():
            if not isinstance(ep, dict):
                continue
            p = str(ep.get("path") or "").strip()
            if not p:
                continue
            acc = ep_agg.get(p)
            vals = (
                int(ep.get("bytes") or 0),
                int(ep.get("requests") or 0),
                int(ep.get("s2xx") or 0),
                int(ep.get("s3xx") or 0),
                int(ep.get("s4xx") or 0),
                int(ep.get("s5xx") or 0),
            )
            if acc is None:
                ep_agg[p] = list(vals)
            else:
                for idx in range(6):
                    acc[idx] += vals[idx]

        for cl in src.get("clients") or ():
            if not isinstance(cl, dict):
                continue
            ip = str(cl.get("ip") or "").strip()
            if not ip:
                continue
            acc_c = cl_agg.get(ip)
            b_val = int(cl.get("bytes") or 0)
            r_val = int(cl.get("requests") or 0)
            blk_val = int(cl.get("blocked") or 0)
            ua_val = _SECRET.sub("[redacted]", str(cl.get("ua") or ""))[:80]
            if acc_c is None:
                cl_agg[ip] = [b_val, r_val, blk_val, ua_val]
            else:
                acc_c[0] += b_val
                acc_c[1] += r_val
                acc_c[2] += blk_val
                if not acc_c[3] and ua_val:
                    acc_c[3] = ua_val

    # Calendar day summaries (Beijing Time) across all stored snapshot hours
    today_date = _cst_date(collected_at)
    yesterday_date = _cst_date(collected_at - 86400)
    cutoff_7d = end_hour - 167 * 3600

    def _agg_cal(pred: Callable[[int], bool]) -> dict[str, Any]:
        bb = nb = reqs_c = 0
        ec = cc = cs = 0.0
        hrs = 0
        for h_ts, item in by_ts.items():
            if h_ts > end_hour or item.get("billable_source") == "no_data" or not pred(h_ts):
                continue
            hrs += 1
            b_i = int(item.get("billable_bytes") or 0)
            bb += b_i
            nb += int(item.get("nginx_bytes") or 0)
            reqs_c += int(item.get("requests") or 0)
            ec += float(item.get("ecs_cost_cny") if item.get("ecs_cost_cny") is not None else (b_i / _TRAFFIC_GIB) * ecs_rate)
            cb_i = int(item.get("cdn_est_bytes") or 0)
            cc += float(item.get("cdn_est_cost_cny") if item.get("cdn_est_cost_cny") is not None else (cb_i / _TRAFFIC_GIB) * cdn_rate)
            cs += float(item.get("cdn_saved_cny") if item.get("cdn_saved_cny") is not None else (cb_i / _TRAFFIC_GIB) * max(0.0, ecs_rate - cdn_rate))
        return {
            "hours": hrs,
            "billable_bytes": bb,
            "nginx_bytes": nb,
            "ecs_cost_cny": round(ec, 2),
            "cdn_est_cost_cny": round(cc, 2),
            "total_cost_cny": round(ec + cc, 2),
            "cdn_saved_cny": round(cs, 2),
            "requests": reqs_c,
        }

    today_cal = {"date": today_date, **_agg_cal(lambda t: _cst_date(t) == today_date)}
    yesterday_cal = {"date": yesterday_date, **_agg_cal(lambda t: _cst_date(t) == yesterday_date)}
    last_7d_cal = _agg_cal(lambda t: t >= cutoff_7d)
    # Compare like-for-like completed hours only. Yesterday's partial hour
    # cannot be recovered from hourly aggregates.
    midnight = (end_hour + 28800) // 86400 * 86400 - 28800
    complete_today = _agg_cal(lambda t: midnight <= t < end_hour)
    complete_yesterday = _agg_cal(lambda t: midnight - 86400 <= t < end_hour - 86400)

    # Current (partial) hour run-rate & last complete hour
    cur_h = dense_hours[-1] if dense_hours else _zero_traffic_hour(end_hour)
    last_full = dense_hours[-2] if len(dense_hours) >= 2 else _zero_traffic_hour(end_hour - 3600)
    elapsed_in_cur = collected_at - end_hour
    cur_hourly_rate_b = int(round(cur_h["billable_bytes"] * (3600.0 / max(60, elapsed_in_cur))))
    cur_daily_rate_b = cur_hourly_rate_b * 24
    cur_total = cur_h["ecs_cost_cny"] + cur_h["cdn_est_cost_cny"]
    cur_daily_rate_cny = (round(cur_total * 86400 / elapsed_in_cur, 2)
                          if elapsed_in_cur >= 60 and cur_h["billable_source"] != "no_data" else None)

    # Do not dilute spend with missing hours, or omit CDN from the forecast.
    active_hours = observed_seconds / 3600
    avg_hourly_b = round(sum_billable / active_hours) if active_hours else 0
    avg_hourly_cny = (sum_ecs_cost + sum_cdn_cost) / active_hours if observed_seconds >= 60 else None
    proj_daily_b = avg_hourly_b * 24
    proj_daily_cny = round(avg_hourly_cny * 24, 2) if avg_hourly_cny is not None else None
    proj_monthly_cny = round(avg_hourly_cny * 720, 2) if avg_hourly_cny is not None else None
    runway_days = round(ref_balance / (avg_hourly_cny * 24), 1) if avg_hourly_cny else None

    endpoints_out = []
    for path, vals in sorted(ep_agg.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:25]:
        b_ep, r_ep, s2, s3, s4, s5 = vals
        endpoints_out.append({
            "path": path,
            "bytes": b_ep,
            "share_pct": round(100.0 * b_ep / sum_nginx, 1) if sum_nginx > 0 else 0.0,
            "est_cost_cny": round((b_ep * tls_overhead / _TRAFFIC_GIB) * ecs_rate, 3),
            "requests": r_ep,
            "avg_bytes": int(round(b_ep / r_ep)) if r_ep > 0 else 0,
            "s2xx": s2,
            "s3xx": s3,
            "s4xx": s4,
            "s5xx": s5,
        })

    clients_out = []
    for ip, vals in sorted(cl_agg.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:20]:
        b_cl, r_cl, blk_cl, ua_cl = vals
        clients_out.append({
            "ip": ip,
            "ua": ua_cl,
            "bytes": b_cl,
            "share_pct": round(100.0 * b_cl / sum_nginx, 1) if sum_nginx > 0 else 0.0,
            "est_cost_cny": round((b_cl * tls_overhead / _TRAFFIC_GIB) * ecs_rate, 3),
            "requests": r_cl,
            "blocked": blk_cl,
        })

    return {
        "available": True,
        "range": range_key,
        "generated_at": now,
        "collected_at": collected_at,
        "stale_seconds": max(0, now - collected_at),
        "host": str(raw.get("host") or ""),
        "iface": str(raw.get("iface") or "eth0"),
        "pricing": pricing_out,
        "summary": {
            "start_ts": start_hour,
            "observed_seconds": observed_seconds,
            "observed_hours": observed_hours,
            "billable_bytes": sum_billable,
            "nginx_bytes": sum_nginx,
            "ecs_tx_bytes": sum_ecs_tx,
            "ecs_rx_bytes": sum_ecs_rx,
            "ecs_nic_hours": ecs_nic_hours,
            "ecs_cost_cny": round(sum_ecs_cost, 2),
            "cdn_est_bytes": sum_cdn_bytes,
            "cdn_est_cost_cny": round(sum_cdn_cost, 2),
            "total_cost_cny": round(sum_ecs_cost + sum_cdn_cost, 2),
            "cdn_saved_cny": round(sum_cdn_saved, 2),
            "requests": sum_reqs,
            "status": sum_status,
            "codes": sum_codes,
            "vi_302": sum_vi_302,
            "vi_304": sum_vi_304,
            "vi_get_302": vi_get_302 if redirects_known else None,
            "vi_unpriced": vi_unpriced,
            "legacy_task_410": legacy_task_410 if tasks_known else None,
            "avg_hourly_bytes": avg_hourly_b,
            "avg_hourly_cost_cny": round(avg_hourly_cny, 4) if avg_hourly_cny is not None else None,
            "projected_daily_bytes": proj_daily_b,
            "projected_daily_cost_cny": proj_daily_cny,
            "projected_monthly_cost_cny": proj_monthly_cny,
            "prepaid_runway_days": runway_days,
            "peak_hour": peak_hour,
            "last_full_hour": {
                "ts": last_full["ts"],
                "billable_bytes": last_full["billable_bytes"],
                "nginx_bytes": last_full["nginx_bytes"],
                "ecs_cost_cny": last_full["ecs_cost_cny"],
                "total_cost_cny": round(last_full["ecs_cost_cny"] + last_full["cdn_est_cost_cny"], 4)
                if last_full["billable_source"] != "no_data" else None,
                "requests": last_full["requests"],
                "billable_source": last_full["billable_source"],
            },
            "current_hour": {
                "ts": cur_h["ts"],
                "elapsed_seconds": elapsed_in_cur,
                "billable_bytes": cur_h["billable_bytes"],
                "nginx_bytes": cur_h["nginx_bytes"],
                "ecs_cost_cny": cur_h["ecs_cost_cny"],
                "total_cost_cny": round(cur_total, 4) if cur_h["billable_source"] != "no_data" else None,
                "requests": cur_h["requests"],
                "billable_source": cur_h["billable_source"],
                "run_rate_hourly_bytes": cur_hourly_rate_b,
                "run_rate_daily_bytes": cur_daily_rate_b,
                "run_rate_daily_cost_cny": cur_daily_rate_cny,
            },
        },
        "calendar": {
            "today_cst": today_cal,
            "yesterday_cst": yesterday_cal,
            "last_7d": last_7d_cal,
            "comparison_cst": {
                "hours": (end_hour - midnight) // 3600, "today": complete_today, "yesterday": complete_yesterday,
            },
        },
        "hours": dense_hours,
        "endpoints": endpoints_out,
        "clients": clients_out,
    }


def services(app: Any) -> dict[str, Any]:
    """Return only aggregated workbench activity and local reconciliation state."""
    if app is None:
        raise StoreError("site_unavailable", "未连接站点服务", status=503)
    now = int(time.time())
    desks = dict(app.DESKS)
    instances, handles = online_counts(desks, now)
    status = app.donations.sync_state(app.ZHIHU.db, pooled=True)
    return {
        "desks": sorted(desks), "observed_at": now, "window_seconds": app.WORKBENCH_WINDOW,
        "online_instances": instances, "online_handles": handles,
        "donations": {key: status[key] for key in ("orders", "sponsors", "pending", "last_sync_at")},
    }
