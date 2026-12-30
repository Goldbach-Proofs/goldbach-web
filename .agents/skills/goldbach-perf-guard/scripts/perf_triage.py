#!/usr/bin/env python3
"""Self-contained Goldbach production health, latency & DB triage report.

Uses Python standard library only. Automatically talks to the Goldbach Read-Only
Data Query Gateway when configured via env vars or client.env; gracefully falls
back to public /health check if no gateway token is present on the host.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

# Calibrated steady-state warning thresholds based on Batch 7 (c0fe77f7) + PG 4-index baseline.
GROUP_AVG_WARN_MS = {
    "console": 250.0,
    "control_plane": 100.0,
    "ci_callback": 250.0,
    "desk_write": 300.0,
    "other": 250.0,
    "overview": 120.0,
    "task_detail": 200.0,
    "tasks": 300.0,
    "html": 150.0,
    "platform": 120.0,
    "static": 250.0,
}

REQUIRED_PG_HOT_INDEXES = (
    "idx_submissions_active_state",
    "idx_submissions_accepted_lower_handle",
    "idx_submissions_created_id",
    "idx_task_hard_flags_approved_lower_flagger",
    "goldbach_leases_direct_uid_time",
)


def _load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        if not path.is_file():
            return out
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def resolve_dq_connection() -> tuple[str, str]:
    url = os.environ.get("GOLDBACH_DQ_URL", "").strip()
    token = os.environ.get("GOLDBACH_DQ_TOKEN", "").strip()
    candidates = [
        Path.home() / ".config" / "goldbach-data-query" / "client.env",
        Path("/etc/goldbach-data-query/client.env"),
    ]
    for path in candidates:
        if url and token:
            break
        cfg = _load_env_file(path)
        if not url and cfg.get("GOLDBACH_DQ_URL"):
            url = cfg["GOLDBACH_DQ_URL"]
        if not token and cfg.get("GOLDBACH_DQ_TOKEN"):
            token = cfg["GOLDBACH_DQ_TOKEN"]
    if not url:
        url = "http://127.0.0.1:18960"
    return url.rstrip("/"), token


def dq_request(
    base: str,
    token: str,
    path: str,
    *,
    method: str = "GET",
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    full_url = f"{base}/{path.lstrip('/')}"
    if params:
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
        if qs:
            full_url = f"{full_url}?{qs}"
    headers = {"User-Agent": "goldbach-perf-guard/1.1", "Accept": "application/json"}
    if token:
        headers["X-Data-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def public_health_fallback(public_base: str, reason: str) -> int:
    print(f"=== Data Query Gateway Unavailable ({reason}) ===")
    print("Falling back to public /health check (no credentials required).")
    print("Tip: Configure GOLDBACH_DQ_URL=https://monitor.goldbach.tech/tmp/data and GOLDBACH_DQ_TOKEN")
    print("     in ~/.config/goldbach-data-query/client.env for full web-metrics/PG/Nginx triage.\n")
    try:
        req = urllib.request.Request(
            public_base.rstrip("/") + "/health",
            headers={"User-Agent": "goldbach-perf-guard/1.1"},
        )
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            h = json.loads(resp.read().decode("utf-8", errors="replace"))
        print(
            f"PUBLIC /health ({public_base}): status={h.get('status')} "
            f"rev={str(h.get('site_revision', ''))[:12]} db={h.get('core_database')} "
            f"writes={h.get('writes_enabled')} maintenance={h.get('maintenance')}"
        )
        print("Next: run `python3 scripts/probe_endpoints.py --env prod` for full external endpoint latency checks.")
        return 0 if h.get("status") == "ok" else 2
    except Exception as exc:
        print(f"FAIL: public /health check failed: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Goldbach post-PR / live production perf triage")
    parser.add_argument("--hours", type=float, default=1.0, help="Nginx lookback window in hours (default: 1)")
    parser.add_argument("--public-base", default="https://www.goldbach.tech", help="Public URL for fallback /health")
    args = parser.parse_args()

    dq_base, dq_token = resolve_dq_connection()
    if not dq_token and dq_base == "http://127.0.0.1:18960":
        try:
            wm = dq_request(dq_base, dq_token, "api/v1/infra/web-metrics", timeout=3.0)
        except Exception as exc:
            return public_health_fallback(args.public_base, f"no local gateway or token: {exc}")
    else:
        try:
            wm = dq_request(dq_base, dq_token, "api/v1/infra/web-metrics")
        except Exception as exc:
            return public_health_fallback(args.public_base, f"{exc}")

    alerts: list[str] = []
    health = wm.get("health") or {}
    summary = wm.get("summary") or {}
    metrics = wm.get("metrics") or {}
    db = metrics.get("db") or {}
    pg_pool = db.get("postgres_pool") or {}
    cache = metrics.get("cache") or {}
    uptime = float(summary.get("uptime_seconds") or 0.0)

    print("=== 1. Service Health & Summary ===")
    print(
        f"status={health.get('status')} rev={str(health.get('site_revision', ''))[:12]} "
        f"db={health.get('core_database')} writes={health.get('writes_enabled')} "
        f"uptime={uptime:.0f}s reqs={summary.get('req_total')} qps={summary.get('qps_avg')} "
        f"avg_ms={summary.get('avg_latency_ms')} 5xx={summary.get('errors_5xx')} sqlite_err={db.get('sqlite_errors')}"
    )
    if health.get("status") != "ok" or not health.get("writes_enabled"):
        alerts.append(f"Health degraded: status={health.get('status')} writes={health.get('writes_enabled')}")
    if (summary.get("errors_5xx") or 0) > 0:
        alerts.append(f"Server 5xx errors detected: {summary.get('errors_5xx')}")
    if (db.get("sqlite_errors") or 0) > 0:
        alerts.append(f"SQLite errors detected (check activity.sqlite3 lock): {db.get('sqlite_errors')}")
    if (pg_pool.get("timeouts") or 0) > 0:
        alerts.append(f"PostgreSQL pool timeouts detected: {pg_pool.get('timeouts')}")
    if uptime >= 180 and float(summary.get("avg_latency_ms") or 0.0) > 100.0:
        alerts.append(f"Overall avg latency high: {summary.get('avg_latency_ms')} ms (>100ms)")

    print("\n=== 2. Route Group Latency & Errors ===")
    by_grp = (metrics.get("latency_ms") or {}).get("by_route_group") or {}
    errs_grp = (metrics.get("requests") or {}).get("errors_by_route_group") or {}
    for grp in sorted(by_grp):
        vals = by_grp[grp]
        cnt = int(vals.get("count") or 0)
        if cnt == 0:
            continue
        avg = float(vals.get("avg_ms") or 0.0)
        gt1 = int((vals.get("buckets") or {}).get(">1000") or 0)
        gt10 = int((vals.get("slow") or {}).get("over_10s") or 0)
        errs = errs_grp.get(grp) or {}
        e5 = int(errs.get("5xx") or 0)
        e429 = int(errs.get("429") or 0)
        thresh = GROUP_AVG_WARN_MS.get(grp, 300.0)
        flag = ""
        gt10_alert = gt10 >= 5 or (cnt >= 10 and gt10 / cnt >= 0.005)
        if e5 > 0 or gt10_alert or (uptime >= 180 and cnt >= 20 and avg > thresh):
            flag = " [ALERT]"
            alerts.append(f"Route {grp}: avg={avg:.1f}ms (thresh={thresh:.0f}ms), >10s={gt10}, 5xx={e5}")
        print(
            f"  {grp:14s} n={cnt:6d} avg={avg:7.1f}ms >1s={gt1:4d} ({100.0*gt1/cnt:4.1f}%) "
            f">10s={gt10:3d} 5xx={e5:3d} 429={e429:4d}{flag}"
        )

    print("\n=== 3. BoardCache & PostgreSQL Pool ===")
    duty = (float(cache.get("snapshot_build_ms") or 0.0) / (uptime * 1000.0) * 100.0) if uptime > 0 else 0.0
    print(
        f"BoardCache: builds={cache.get('snapshot_builds')} fg_builds={cache.get('snapshot_foreground_builds')} "
        f"duty={duty:.1f}% hits={cache.get('snapshot_hits')} stale={cache.get('snapshot_stale_hits')} "
        f"coalesced={cache.get('snapshot_refresh_coalesced')} bg_wait_ms={cache.get('snapshot_background_wait_ms')}"
    )
    print(
        f"PG Pool: reuse={summary.get('pg_pool_reuse_pct')}% busy={pg_pool.get('busy')}/{pg_pool.get('limit')} "
        f"idle={pg_pool.get('idle')} timeouts={pg_pool.get('timeouts')} wait_ms={float(pg_pool.get('wait_ms') or 0):.1f}"
    )
    if uptime >= 180 and duty > 35.0:
        alerts.append(f"BoardCache build duty cycle high: {duty:.1f}% (>35%)")

    print("\n=== 4. PostgreSQL Core Table Scans & Hot Indexes (Active Schema) ===")
    try:
        sch = dq_request(
            dq_base, dq_token, "api/v1/query/sql",
            method="POST",
            body={
                "source": "pg_ro",
                "sql": "SELECT current_schema()",
                "limit": 1,
                "format": "json",
            },
        )
        schema = (sch.get("rows") or [[""]])[0][0]
        if schema:
            print(f"  active_schema={schema}")
            stats = dq_request(
                dq_base, dq_token, "api/v1/query/sql",
                method="POST",
                body={
                    "source": "pg_ro",
                    "sql": (
                        "SELECT relname, n_live_tup, seq_scan, idx_scan, n_tup_upd "
                        "FROM pg_stat_user_tables WHERE schemaname = current_schema() "
                        "AND relname IN ('submissions','tasks','goldbach_leases','leck_observation_events','api_tokens','task_hard_flags','verified_proofs') "
                        "ORDER BY seq_scan DESC"
                    ),
                    "limit": 20,
                    "format": "json",
                },
            )
            for row in stats.get("rows") or []:
                rel, live, seq, idx, upd = row
                print(f"  {rel:25s} rows={live:7d} seq_scan={seq:9d} idx_scan={idx:11d} upd={upd:9d}")

            idx_list = ", ".join(f"'{name}'" for name in REQUIRED_PG_HOT_INDEXES)
            idx_res = dq_request(
                dq_base, dq_token, "api/v1/query/sql",
                method="POST",
                body={
                    "source": "pg_ro",
                    "sql": (
                        "SELECT c.relname, i.indisvalid, COALESCE(s.idx_scan, 0) AS idx_scan "
                        "FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = c.oid "
                        f"WHERE n.nspname = current_schema() AND c.relname IN ({idx_list}) "
                        "ORDER BY c.relname"
                    ),
                    "limit": 20,
                    "format": "json",
                },
            )
            found: dict[str, tuple[bool, int]] = {}
            for name, valid, scans in idx_res.get("rows") or []:
                found[str(name)] = (bool(valid), int(scans or 0))
            print("  Hot-path indexes:")
            for name in REQUIRED_PG_HOT_INDEXES:
                if name not in found:
                    print(f"    {name:44s} MISSING [ALERT]")
                    alerts.append(f"Missing PG hot-path index on {schema}: {name}")
                else:
                    valid, scans = found[name]
                    flag = "" if valid else " [ALERT]"
                    if not valid:
                        alerts.append(f"Invalid PG hot-path index on {schema}: {name} (indisvalid=false)")
                    print(f"    {name:44s} valid={str(valid):5s} idx_scan={scans:9d}{flag}")
    except Exception as exc:
        print(f"  (pg_ro query skipped: {exc})")

    print(f"\n=== 5. Nginx Top Slow Endpoints on www.goldbach.tech (Last {args.hours:g}h) ===")
    try:
        ep = dq_request(
            dq_base, dq_token, "api/v1/nginx/endpoints",
            params={"hours": args.hours, "limit": 50, "sort": "reqs"},
        )
        rows = ep.get("host_perf_items") or ep.get("items") or []
        prod_rows = [
            r for r in rows
            if isinstance(r, dict)
            and (r.get("host") in (None, "www.goldbach.tech"))
            and int(r.get("reqs") or r.get("requests") or 0) >= 10
        ]
        by_rt = sorted(
            prod_rows,
            key=lambda r: float(r.get("avg_rt_ms") or r.get("avg_urt_ms") or 0.0),
            reverse=True,
        )[:10]
        for r in by_rt:
            path = r.get("endpoint") or r.get("path") or "?"
            cnt = int(r.get("reqs") or r.get("requests") or 0)
            avg = float(r.get("avg_rt_ms") or r.get("avg_urt_ms") or 0.0)
            mx = float(r.get("max_rt_ms") or 0.0)
            s5 = int(r.get("s5xx_reqs") or r.get("s5xx") or 0)
            s429 = int(r.get("s429_reqs") or 0)
            print(f"  {str(path):42s} n={cnt:6d} avg={avg:7.1f}ms max={mx:7.0f}ms 5xx={s5:4d} 429={s429:4d}")
    except Exception as exc:
        print(f"  (nginx endpoints skipped: {exc})")

    print("\n=== Triage Verdict ===")
    if not alerts:
        print("OK: All health, latency, error, BoardCache, PG pool, and hot-index checks within steady-state thresholds.")
        return 0
    print(f"ALERTS ({len(alerts)}):")
    for item in alerts:
        print(f"  - {item}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
