#!/usr/bin/env python3
"""Unified local system operations CLI for Goldbach Web (PostgreSQL + SQLite).

Intended for SSH operators on the Compose host or inside an active web container:
- Zero application-layer auth (relies on host/container OS permissions).
- Auto-discovers active/standby blue-green slot, container, credentials, and PG schema.
- Manages runtime state (status/hold/open/restart/logs), health/metrics/timers,
  API tokens & fleet passes, and direct PostgreSQL/SQLite diagnostics & SQL access.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.web.control_plane.local_tokens import (  # noqa: E402
    ENVIRONMENTS,
    TokenOps,
    open_core_db,
    resolve_workspace_work_dir,
)
from deploy.web.control_plane.store import StoreError  # noqa: E402
from deploy.web.desk.protocol import canonical_handle, fleet_pass  # noqa: E402

PROD_BASE = Path("/opt/goldbach-web-compose")
STAGING_BASE = Path("/var/lib/goldbach-compose")
DEFAULT_AUDIT_LOG = Path("/var/log/goldbach-local-cli.jsonl")
ENV_ALIASES = {
    "prod": "production",
    "production": "production",
    "stage": "staging",
    "staging": "staging",
    "local": "local",
}


# ---------------------------------------------------------------------------
# Formatting & Audit Helpers
# ---------------------------------------------------------------------------


def _utc_iso(ts: int | float | None = None) -> str:
    if ts is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_ts(ts: int | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _current_operator(override: str | None = None) -> str:
    if override and override.strip():
        return override.strip()
    for key in ("SUDO_USER", "USER", "LOGNAME"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return "root"


def _write_local_audit(
    *,
    operator: str,
    env: str,
    action: str,
    detail: dict[str, Any] | None = None,
    ok: bool = True,
    audit_path: Path | None = None,
) -> None:
    path = audit_path
    if path is None:
        raw = (os.environ.get("GOLDBACH_LOCAL_CLI_AUDIT_LOG") or "").strip()
        path = Path(raw) if raw else DEFAULT_AUDIT_LOG
    record = {
        "ts": _utc_iso(),
        "operator": operator,
        "env": env,
        "action": action,
        "ok": ok,
        "detail": detail or {},
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        # Web containers mount rootfs read-only; DB audit_log still captures token writes.
        pass


def _render_table(headers: list[str], rows: list[list[Any]]) -> str:
    str_rows = [["" if v is None else str(v) for v in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row):
            if i < len(widths) and len(cell) > widths[i]:
                widths[i] = len(cell)
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers), "  ".join("-" * w for w in widths)]
    for row in str_rows:
        padded = row + [""] * max(0, len(headers) - len(row))
        lines.append(fmt.format(*padded[: len(headers)]))
    return "\n".join(lines)


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# Host Environment Discovery & Unix Socket Probes
# ---------------------------------------------------------------------------


def normalize_env(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = raw.strip().lower()
    if key not in ENV_ALIASES:
        raise SystemExit(f"不支持的环境: {raw!r}（可选: production, staging, local）")
    return ENV_ALIASES[key]


def detect_host_env(explicit: str | None = None) -> str:
    env = normalize_env(explicit)
    if env is not None:
        return env
    if (PROD_BASE / "active.sock").exists():
        return "production"
    if (STAGING_BASE / "active.sock").exists():
        return "staging"
    env_var = normalize_env(os.environ.get("WEB_ENV"))
    if env_var is not None:
        return env_var
    raise SystemExit("无法自动探测环境，请通过 --env production|staging|local 指定")


def _base_for_env(env: str) -> tuple[Path, str]:
    if env == "production":
        return PROD_BASE, "goldbach-prod-"
    if env == "staging":
        return STAGING_BASE, "goldbach-"
    raise SystemExit(f"宿主机 Compose 自动发现不支持 --env {env}，请改用 --in-container --state-dir")


def _docker_inspect(name: str) -> dict[str, Any] | None:
    proc = subprocess.run(
        ["docker", "inspect", name],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    items = json.loads(proc.stdout)
    return items[0] if items else None


def inspect_host_site(env: str) -> dict[str, Any]:
    base, prefix = _base_for_env(env)
    active_sock = base / "active.sock"
    if not active_sock.exists():
        raise SystemExit(f"未找到活动套接字: {active_sock}")
    resolved = active_sock.resolve()
    slot = resolved.parent.name
    if slot not in ("blue", "green"):
        raise SystemExit(f"活动槽位路径异常: {resolved}")
    standby_slot = "green" if slot == "blue" else "blue"
    active_name = f"{prefix}{slot}-web-1"
    standby_name = f"{prefix}{standby_slot}-web-1"
    active_info = _docker_inspect(active_name)
    if active_info is None:
        raise SystemExit(f"未找到活动槽容器: {active_name}")
    standby_info = _docker_inspect(standby_name)
    mounts = {m["Destination"]: Path(m["Source"]) for m in active_info.get("Mounts", [])}
    app_path = mounts.get("/app")
    state_path = mounts.get("/state")
    cred_path = mounts.get("/credentials")
    sha = app_path.name if app_path else ""
    return {
        "environment": env,
        "base": base,
        "socket": active_sock,
        "slot": slot,
        "standby_slot": standby_slot,
        "active_container": active_name,
        "active_running": bool(active_info.get("State", {}).get("Running")),
        "active_status": active_info.get("State", {}).get("Status", "unknown"),
        "standby_container": standby_name,
        "standby_present": standby_info is not None,
        "standby_running": bool(standby_info and standby_info.get("State", {}).get("Running")),
        "standby_status": standby_info.get("State", {}).get("Status", "absent") if standby_info else "absent",
        "sha": sha,
        "image": active_info.get("Config", {}).get("Image", ""),
        "app_path": app_path,
        "state_path": state_path,
        "credentials_path": cred_path,
    }


def probe_unix_http(
    socket_path: Path,
    path: str,
    *,
    env: str,
    credentials_path: Path | None = None,
    timeout: int = 15,
) -> tuple[int, dict[str, Any]]:
    headers = {"User-Agent": "Goldbach-LocalAdmin/1.0"}
    if env == "staging" and credentials_path is not None:
        basic_file = credentials_path / "staging-basic"
        if basic_file.is_file():
            token = basic_file.read_bytes().strip()
            headers["Authorization"] = "Basic " + base64.b64encode(token).decode("ascii")
    conn = HTTPConnection("localhost", timeout=timeout)
    conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.sock.settimeout(timeout)
        conn.sock.connect(str(socket_path))
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024)
        body = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        return resp.status, body
    finally:
        conn.close()


def _should_use_container_exec(args: argparse.Namespace) -> bool:
    if getattr(args, "in_container", False):
        return False
    if getattr(args, "state_dir", None) is not None:
        return False
    if normalize_env(getattr(args, "env", None)) == "local":
        return False
    return True


def _dispatch_in_container(
    site: dict[str, Any],
    sub_argv: list[str],
    *,
    operator: str,
    interactive: bool = False,
) -> int:
    if not site["active_running"]:
        raise SystemExit(f"活动容器 {site['active_container']} 未运行，无法进入容器执行命令")
    cmd = ["docker", "exec"]
    if interactive:
        cmd.append("-i")
        if sys.stdin.isatty():
            cmd.append("-t")
    cmd.extend([
        site["active_container"],
        "python",
        "-B",
        "/app/ops/gb_admin.py",
        "--in-container",
        "--env",
        site["environment"],
        "--operator",
        operator,
    ])
    cmd.extend(sub_argv)
    proc = subprocess.run(cmd)
    return proc.returncode


# ---------------------------------------------------------------------------
# In-Container / Direct Core DB Helpers
# ---------------------------------------------------------------------------


def _resolve_direct_state_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "state_dir", None) or os.environ.get("STATE_DIRECTORY")
    if not raw:
        raise SystemExit("缺少状态目录：请指定 --state-dir 或设置 STATE_DIRECTORY")
    path = Path(raw).resolve()
    if not path.is_dir():
        raise SystemExit(f"状态目录不存在: {path}")
    return path


def _resolve_direct_credentials_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "credentials_dir", None) or os.environ.get("CREDENTIALS_DIRECTORY")
    if not raw:
        raise SystemExit("缺少凭据目录：请指定 --credentials-dir 或设置 CREDENTIALS_DIRECTORY")
    path = Path(raw).resolve()
    if not path.is_dir():
        raise SystemExit(f"凭据目录不存在: {path}")
    return path


def _resolve_work_context(args: argparse.Namespace) -> tuple[Path, str, dict[str, Any]]:
    state = _resolve_direct_state_dir(args)
    env = normalize_env(getattr(args, "env", None)) or normalize_env(os.environ.get("WEB_ENV"))
    resolved = resolve_workspace_work_dir(state, env)
    if resolved is None:
        raise SystemExit(f"未在 {state} 找到 phase1-<env>-writer.json 绑定")
    return resolved


def _open_native_db(work_dir: Path, *, read_only: bool = True, platform: bool = False):
    """Return (conn, backend, schema_or_none) using native psycopg on PG or sqlite3 on SQLite."""
    core_path = work_dir / "goldbach.sqlite3"
    from deploy.web import core_postgres

    binding = core_postgres.binding(core_path)
    if binding is not None:
        schema, _ = binding
        pg = core_postgres.raw_connection(
            core_path,
            binding,
            read_only=read_only,
            platform=platform and not read_only,
            timeout=15,
        )
        return pg, "postgresql", schema

    mode = "ro" if read_only else "rw"
    db = sqlite3.connect(
        core_path.as_uri() + f"?mode={mode}",
        uri=True,
        timeout=15,
        isolation_level=None,
    )
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    if read_only:
        db.execute("PRAGMA query_only=ON")
    else:
        db.execute("PRAGMA synchronous=FULL")
    return db, "sqlite", None


# ---------------------------------------------------------------------------
# Host Commands: status / site / health / metrics / timers
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    env = detect_host_env(args.env)
    site = inspect_host_site(env)
    health_status, health = probe_unix_http(
        site["socket"], "/health", env=env, credentials_path=site["credentials_path"]
    )
    db_meta: dict[str, Any] = {}
    if site["active_running"]:
        proc = subprocess.run(
            [
                "docker",
                "exec",
                site["active_container"],
                "python",
                "-B",
                "/app/ops/gb_admin.py",
                "--in-container",
                "--env",
                env,
                "db",
                "info",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                db_meta = json.loads(proc.stdout)
            except json.JSONDecodeError:
                db_meta = {}

    summary = {
        "environment": env,
        "active_slot": site["slot"],
        "active_container": site["active_container"],
        "active_status": site["active_status"],
        "standby_slot": site["standby_slot"],
        "standby_container": site["standby_container"],
        "standby_status": site["standby_status"],
        "site_revision": health.get("site_revision") or site["sha"],
        "catalogue_revision": health.get("catalogue_revision"),
        "mode": health.get("mode"),
        "maintenance": health.get("maintenance"),
        "writes_enabled": health.get("writes_enabled"),
        "core_database": health.get("core_database") or db_meta.get("backend"),
        "postgres_schema": db_meta.get("postgres_schema"),
        "workspace_id": db_meta.get("workspace_id"),
        "health_http": health_status,
        "control_plane": health.get("control_plane"),
    }
    if args.json:
        _print_json(summary)
        return 0

    cp = summary.get("control_plane") or {}
    jobs = cp.get("jobs") or {}
    subs = cp.get("submissions") or {}
    print(f"Environment   : {summary['environment']}")
    print(f"Active Slot   : {summary['active_slot']} ({summary['active_container']} · {summary['active_status']})")
    print(f"Standby Slot  : {summary['standby_slot']} ({summary['standby_container']} · {summary['standby_status']})")
    print(f"Revision      : {str(summary['site_revision'] or '')[:12]}  (catalogue={str(summary['catalogue_revision'] or '')[:12]})")
    print(
        f"Runtime Mode  : {summary['mode']}  writes_enabled={summary['writes_enabled']}  "
        f"maintenance={summary['maintenance']}  health={summary['health_http']}"
    )
    print(f"Core Database : {summary['core_database']}  schema={summary['postgres_schema'] or '-'}")
    if cp:
        print(
            f"CI v4 / Queue : dispatch={cp.get('ci_dispatch_mode')} inflight={cp.get('ci_v4_inflight')}  "
            f"jobs(queued={jobs.get('queued', 0)}, running={jobs.get('running', 0)}, completed={jobs.get('completed', 0)})  "
            f"subs(queued={subs.get('queued', 0)}, running={subs.get('running', 0)}, accepted={subs.get('accepted', 0)})"
        )
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    env = detect_host_env(args.env)
    site = inspect_host_site(env)
    status_code, body = probe_unix_http(
        site["socket"], "/health", env=env, credentials_path=site["credentials_path"]
    )
    if args.json:
        _print_json({"http_status": status_code, "health": body})
        return 0 if status_code == 200 else 1
    print(f"HTTP {status_code} · env={body.get('environment')} · mode={body.get('mode')} · writes={body.get('writes_enabled')} · core={body.get('core_database')}")
    print(f"site_revision={body.get('site_revision')}  catalogue_revision={body.get('catalogue_revision')}")
    cp = body.get("control_plane") or {}
    if cp:
        print(f"control_plane: ci_dispatch={cp.get('ci_dispatch_mode')} ci_v4_inflight={cp.get('ci_v4_inflight')}")
        print(f"  jobs       : {cp.get('jobs')}")
        print(f"  submissions: {cp.get('submissions')}")
    return 0 if status_code == 200 else 1


def cmd_metrics(args: argparse.Namespace) -> int:
    env = detect_host_env(args.env)
    site = inspect_host_site(env)
    status_code, body = probe_unix_http(
        site["socket"], "/api/metrics", env=env, credentials_path=site["credentials_path"]
    )
    if args.json:
        _print_json({"http_status": status_code, "metrics": body})
        return 0 if status_code == 200 else 1
    print(f"HTTP {status_code} · uptime_s={body.get('uptime_seconds', body.get('uptime_s', '-'))}")
    db = body.get("db") or {}
    pool = db.get("postgres_pool")
    if isinstance(pool, dict):
        print(
            "PG Pool   : "
            + ", ".join(f"{k}={pool[k]}" for k in ("size", "busy", "idle", "opened", "reused", "wait_ms", "timeouts") if k in pool)
        )
    req = body.get("requests") or body.get("http")
    if isinstance(req, dict):
        keys = [k for k in ("total", "in_flight", "errors_5xx", "errors_4xx") if k in req]
        if keys:
            print("Requests  : " + ", ".join(f"{k}={req[k]}" for k in keys))
    rl = body.get("rate_limit")
    if isinstance(rl, dict):
        print(f"RateLimit : mode={rl.get('mode')} limited={rl.get('limited', rl.get('rejected', '-'))}")
    if not pool and not req:
        _print_json(body)
    return 0 if status_code == 200 else 1


def cmd_timers(args: argparse.Namespace) -> int:
    proc = subprocess.run(
        ["systemctl", "list-timers", "--all", "--no-pager", "--output=json", "goldbach-*"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if args.json:
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                _print_json(json.loads(proc.stdout))
                return 0
            except json.JSONDecodeError:
                pass
        raw = subprocess.run(
            ["systemctl", "list-timers", "--all", "--no-pager", "goldbach-*"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        _print_json({"stdout": raw.stdout, "stderr": raw.stderr, "returncode": raw.returncode})
        return raw.returncode

    plain = subprocess.run(["systemctl", "list-timers", "--all", "--no-pager", "goldbach-*"])
    return plain.returncode


def cmd_site(args: argparse.Namespace) -> int:
    if args.site_cmd == "status":
        return cmd_status(args)
    env = detect_host_env(args.env)
    site = inspect_host_site(env)
    operator = _current_operator(args.operator)

    if args.site_cmd == "logs":
        target = site["active_container"] if args.slot == "active" else site["standby_container"]
        cmd = ["docker", "logs", "--tail", str(args.lines)]
        if args.follow:
            cmd.append("-f")
        cmd.append(target)
        return subprocess.run(cmd).returncode

    phase1_site = (site["app_path"] / "ops" / "phase1_site.py") if site["app_path"] else (ROOT / "ops" / "phase1_site.py")
    cmd = [sys.executable, "-B", str(phase1_site), "--environment", env, args.site_cmd]
    if args.site_cmd == "open":
        if not args.confirm_writers_stopped:
            raise SystemExit("安全保护：恢复写入请显式传入 --confirm-writers-stopped")
        cmd.append("--confirm-writers-stopped")
    rc = subprocess.run(cmd).returncode
    _write_local_audit(
        operator=operator,
        env=env,
        action=f"site.{args.site_cmd}",
        detail={"slot": site["slot"], "container": site["active_container"]},
        ok=(rc == 0),
    )
    return rc


# ---------------------------------------------------------------------------
# Token & Fleet-Pass Commands (In-Container / Direct)
# ---------------------------------------------------------------------------


def cmd_token(args: argparse.Namespace) -> int:
    operator = _current_operator(args.operator)
    if _should_use_container_exec(args):
        env = detect_host_env(args.env)
        site = inspect_host_site(env)
        sub_argv = ["token", args.token_cmd]
        if args.json:
            sub_argv.append("--json")
        if args.token_cmd == "issue":
            sub_argv.extend(["--handle", args.handle, "--scopes", args.scopes])
            if args.label:
                sub_argv.extend(["--label", args.label])
            if args.ttl_days:
                sub_argv.extend(["--ttl-days", str(args.ttl_days)])
            if args.no_auto_priority:
                sub_argv.append("--no-auto-priority")
        elif args.token_cmd == "list":
            if args.handle:
                sub_argv.extend(["--handle", args.handle])
            if args.active_only:
                sub_argv.append("--active-only")
        elif args.token_cmd == "revoke":
            if args.token_id:
                sub_argv.append(args.token_id)
            if args.handle:
                sub_argv.extend(["--handle", args.handle])
            if args.all:
                sub_argv.append("--all")
            if args.force:
                sub_argv.append("--force")
        elif args.token_cmd == "set-scopes":
            sub_argv.extend([args.token_id, "--scopes", args.scopes])
            if args.force:
                sub_argv.append("--force")
        rc = _dispatch_in_container(site, sub_argv, operator=operator)
        if args.token_cmd != "list":
            _write_local_audit(
                operator=operator,
                env=env,
                action=f"token.{args.token_cmd}",
                detail={
                    "handle": getattr(args, "handle", None),
                    "token_id": getattr(args, "token_id", None),
                    "scopes": getattr(args, "scopes", None),
                    "ttl_days": getattr(args, "ttl_days", None),
                },
                ok=(rc == 0),
            )
        return rc

    work_dir, env, _ = _resolve_work_context(args)
    write = args.token_cmd in ("issue", "revoke", "set-scopes")
    actor = f"local-cli:{operator}"
    conn, backend, _ = open_core_db(work_dir, read_only=not write, platform=write)
    with closing(conn):
        ops = TokenOps(conn)
        if args.token_cmd == "issue":
            ttl = args.ttl_days * 86400 if args.ttl_days and args.ttl_days > 0 else None
            res = ops.issue_token(
                args.handle,
                args.scopes,
                label=args.label or "",
                ttl_seconds=ttl,
                issued_by=actor,
                auto_grant_priority=not args.no_auto_priority,
            )
            _write_local_audit(
                operator=operator,
                env=env,
                action="token.issue",
                detail={"token_id": res["token_id"], "handle": res["handle"], "scopes": res["scopes"], "backend": backend},
            )
            if args.json:
                _print_json(res)
            else:
                print(f"Token ID : {res['token_id']}")
                print(f"Handle   : {res['handle']} (actor_id={res['actor_id']})")
                print(f"Scopes   : {', '.join(res['scopes'])}")
                print(f"Expires  : {_fmt_ts(res['expires_at'])}")
                print(f"Token    : {res['token']}")
            return 0

        if args.token_cmd == "list":
            rows = ops.list_tokens(handle=args.handle, active_only=args.active_only)
            if args.json:
                _print_json(rows)
                return 0
            if not rows:
                print("(no tokens)")
                return 0
            table_rows = [
                [
                    r["id"],
                    r["handle"],
                    "active" if r["active"] else ("revoked" if r["revoked_at"] else "expired"),
                    ",".join(r["scopes"]),
                    r.get("label") or "-",
                    _fmt_ts(r.get("expires_at")),
                    _fmt_ts(r.get("last_used_at")),
                ]
                for r in rows
            ]
            print(_render_table(["TOKEN_ID", "HANDLE", "STATE", "SCOPES", "LABEL", "EXPIRES", "LAST_USED"], table_rows))
            return 0

        if args.token_cmd == "revoke":
            if args.handle:
                if not args.all:
                    raise SystemExit("按账号吊销全部 Token 请显式传入 --handle <h> --all")
                res = ops.revoke_handle(args.handle, revoked_by=actor, force=args.force)
            elif args.token_id:
                res = ops.revoke_token(args.token_id, revoked_by=actor, force=args.force)
            else:
                raise SystemExit("请提供 <token_id> 或 --handle <h> --all")
            _write_local_audit(operator=operator, env=env, action="token.revoke", detail=res)
            if args.json:
                _print_json(res)
            else:
                print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.token_cmd == "set-scopes":
            res = ops.update_token_scopes(args.token_id, args.scopes, updated_by=actor, force=args.force)
            _write_local_audit(operator=operator, env=env, action="token.set-scopes", detail=res)
            if args.json:
                _print_json(res)
            else:
                print(
                    f"Updated {res['token_id']} ({res['handle']}): "
                    f"{','.join(res['old_scopes'])} -> {','.join(res['scopes'])}"
                )
            return 0

    raise SystemExit(f"未知 token 子命令: {args.token_cmd}")


def cmd_fleet_pass(args: argparse.Namespace) -> int:
    operator = _current_operator(args.operator)
    if _should_use_container_exec(args):
        env = detect_host_env(args.env)
        site = inspect_host_site(env)
        sub_argv = ["fleet-pass", "issue", "--handle", args.handle, "--days", str(args.days)]
        if args.json:
            sub_argv.append("--json")
        rc = _dispatch_in_container(site, sub_argv, operator=operator)
        _write_local_audit(
            operator=operator,
            env=env,
            action="fleet-pass.issue",
            detail={"handle": args.handle, "days": args.days},
            ok=(rc == 0),
        )
        return rc

    handle = canonical_handle(args.handle)
    if not handle:
        raise SystemExit(f"无效的 GitHub handle: {args.handle!r}")
    if args.days < 1 or args.days > 90:
        raise SystemExit("--days 必须在 1..90 之间")
    secret_file = Path(args.secret_file) if args.secret_file else (_resolve_direct_credentials_dir(args) / "webhook")
    if not secret_file.is_file():
        raise SystemExit(f"缺少签名密钥文件: {secret_file}")
    expires = int(time.time()) + args.days * 86400
    ticket = fleet_pass(secret_file.read_bytes().strip(), handle, expires)
    if args.output:
        out = Path(args.output)
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(ticket + "\n")
    res = {"handle": handle, "expires_at": expires, "expires_utc": _fmt_ts(expires), "ticket": ticket}
    if args.json:
        _print_json(res)
    else:
        print(f"Handle  : {handle}")
        print(f"Expires : {_fmt_ts(expires)} ({expires})")
        if args.output:
            print(f"Saved   : {args.output} (mode 0600)")
        else:
            print(f"Pass    : {ticket}")
    return 0


# ---------------------------------------------------------------------------
# Database Commands: db info / sql / psql / locks / kill
# ---------------------------------------------------------------------------


def _run_db_info(work_dir: Path, env: str, doc: dict[str, Any]) -> dict[str, Any]:
    ws_path = work_dir / "workspace.json"
    ws = json.loads(ws_path.read_bytes()) if ws_path.is_file() else {}
    info: dict[str, Any] = {
        "environment": env,
        "batch": doc.get("batch"),
        "enabled": doc.get("enabled"),
        "work_dir": str(work_dir),
        "workspace_id": ws.get("workspace_id"),
        "postgres_schema": ws.get("postgres_schema"),
        "local_files": {},
    }
    for fname in ("goldbach.sqlite3", "activity.sqlite3", "fact-graph.sqlite"):
        p = work_dir / fname
        if p.exists():
            info["local_files"][fname] = {"size_bytes": p.stat().st_size}

    conn, backend, schema = _open_native_db(work_dir, read_only=True)
    info["backend"] = backend
    with closing(conn):
        if backend == "postgresql":
            info["pg"] = {
                "host": conn.info.host,
                "port": conn.info.port,
                "dbname": conn.info.dbname,
                "user": conn.info.user,
            }
            info["scope_schema"] = "scope_" + schema.removeprefix("core_")
            auth = conn.execute("SELECT writable, generation FROM core_authority WHERE singleton").fetchone()
            if auth:
                info["core_authority"] = {"writable": bool(auth[0]), "generation": int(auth[1])}
            schemas = [
                r[0]
                for r in conn.execute(
                    "SELECT schema_name FROM information_schema.schemata "
                    "WHERE schema_name NOT LIKE 'pg_%' AND schema_name != 'information_schema' ORDER BY 1"
                ).fetchall()
            ]
            info["schemas"] = schemas
            info["retired_core_schemas"] = [s for s in schemas if s.startswith("core_") and s != schema]
            counts = conn.execute(
                "SELECT table_type, COUNT(*) FROM information_schema.tables WHERE table_schema=%s GROUP BY table_type",
                (schema,),
            ).fetchall()
            info["schema_objects"] = {t: int(c) for t, c in counts}
        else:
            counts = conn.execute(
                "SELECT type, COUNT(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' "
                "AND type IN ('table','view') GROUP BY type"
            ).fetchall()
            info["schema_objects"] = {t: int(c) for t, c in counts}
    return info


def _execute_sql(conn: Any, backend: str, query: str, *, write: bool, limit: int) -> dict[str, Any]:
    if backend == "postgresql":
        if write:
            with conn.transaction():
                cur = conn.execute(query)
                if cur.description:
                    headers = [c.name for c in cur.description]
                    raw_rows = cur.fetchmany(limit + 1)
                    truncated = len(raw_rows) > limit
                    rows = [list(r) for r in raw_rows[:limit]]
                    return {"headers": headers, "rows": rows, "truncated": truncated, "rowcount": cur.rowcount}
                return {"headers": [], "rows": [], "truncated": False, "rowcount": cur.rowcount}
        cur = conn.execute(query)
        if cur.description:
            headers = [c.name for c in cur.description]
            raw_rows = cur.fetchmany(limit + 1)
            truncated = len(raw_rows) > limit
            rows = [list(r) for r in raw_rows[:limit]]
            return {"headers": headers, "rows": rows, "truncated": truncated, "rowcount": cur.rowcount}
        return {"headers": [], "rows": [], "truncated": False, "rowcount": cur.rowcount}

    # SQLite
    if write:
        conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(query)
        if cur.description:
            headers = [c[0] for c in cur.description]
            raw_rows = cur.fetchmany(limit + 1)
            truncated = len(raw_rows) > limit
            rows = [list(r) for r in raw_rows[:limit]]
            if write:
                conn.commit()
            return {"headers": headers, "rows": rows, "truncated": truncated, "rowcount": cur.rowcount}
        if write:
            conn.commit()
        return {"headers": [], "rows": [], "truncated": False, "rowcount": cur.rowcount}
    except BaseException:
        if write and getattr(conn, "in_transaction", False):
            conn.rollback()
        raise


def _print_sql_result(res: dict[str, Any], *, expanded: bool = False) -> None:
    headers = res["headers"]
    rows = res["rows"]
    if not headers:
        print(f"OK (rowcount={res['rowcount']})")
        return
    if not rows:
        print("(0 rows)")
        return
    if expanded:
        for idx, row in enumerate(rows, 1):
            print(f"-[ RECORD {idx} ]-")
            for h, v in zip(headers, row):
                print(f"  {h}: {v}")
    else:
        print(_render_table(headers, rows))
    suffix = " (truncated)" if res.get("truncated") else ""
    print(f"({len(rows)} rows{suffix})")


def _run_builtin_repl(conn: Any, backend: str, schema: str | None, *, write: bool) -> int:
    mode = "rw" if write else "ro"
    label = f"gb-{backend[:2]} [{mode}] {schema or 'sqlite'}> "
    print(
        f"Interactive SQL shell ({backend}, mode={mode}, schema={schema or 'main'}). "
        "Commands: \\dt (tables), \\dv (views), \\d <table>, \\x (expanded), \\q (quit)."
    )
    expanded = False
    buf: list[str] = []
    while True:
        try:
            line = input(label if not buf else "... ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        stripped = line.strip()
        if not buf:
            if not stripped:
                continue
            if stripped in ("\\q", "quit", "exit"):
                return 0
            if stripped == "\\x":
                expanded = not expanded
                print(f"Expanded display is {'on' if expanded else 'off'}.")
                continue
            if stripped == "\\dt":
                if backend == "postgresql":
                    q = (
                        "SELECT table_name FROM information_schema.tables "
                        f"WHERE table_schema='{schema}' AND table_type='BASE TABLE' ORDER BY 1"
                    )
                else:
                    q = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY 1"
                _print_sql_result(_execute_sql(conn, backend, q, write=False, limit=500), expanded=expanded)
                continue
            if stripped == "\\dv":
                if backend == "postgresql":
                    q = (
                        "SELECT table_name FROM information_schema.tables "
                        f"WHERE table_schema='{schema}' AND table_type='VIEW' ORDER BY 1"
                    )
                else:
                    q = "SELECT name FROM sqlite_master WHERE type='view' ORDER BY 1"
                _print_sql_result(_execute_sql(conn, backend, q, write=False, limit=500), expanded=expanded)
                continue
            if stripped.startswith("\\d "):
                tbl = stripped[3:].strip()
                if not re.fullmatch(r"[A-Za-z0-9_]+", tbl):
                    print("Invalid table name.")
                    continue
                if backend == "postgresql":
                    q = (
                        "SELECT column_name, data_type, is_nullable, column_default "
                        "FROM information_schema.columns "
                        f"WHERE table_schema='{schema}' AND table_name='{tbl}' ORDER BY ordinal_position"
                    )
                else:
                    q = f"PRAGMA table_info({tbl})"
                _print_sql_result(_execute_sql(conn, backend, q, write=False, limit=500), expanded=expanded)
                continue

        buf.append(line)
        joined = "\n".join(buf).strip()
        if not joined.endswith(";"):
            continue
        buf.clear()
        try:
            res = _execute_sql(conn, backend, joined.rstrip(";"), write=write, limit=200)
            _print_sql_result(res, expanded=expanded)
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)


def _launch_native_psql(work_dir: Path, schema: str, *, write: bool) -> int | None:
    psql_bin = shutil.which("psql")
    if not psql_bin:
        return None
    from psycopg.conninfo import conninfo_to_dict

    cred_dir = Path(os.environ["CREDENTIALS_DIRECTORY"])
    dsn = (cred_dir / "core-postgres").read_text(encoding="utf-8").strip()
    params = conninfo_to_dict(dsn)
    env = dict(os.environ)
    mapping = {
        "host": "PGHOST",
        "port": "PGPORT",
        "dbname": "PGDATABASE",
        "user": "PGUSER",
        "password": "PGPASSWORD",
        "sslmode": "PGSSLMODE",
        "sslrootcert": "PGSSLROOTCERT",
    }
    for src, dst in mapping.items():
        if src in params and params[src] is not None:
            env[dst] = str(params[src])
    ro = "off" if write else "on"
    opts = f"-c search_path={schema},pg_catalog -c default_transaction_read_only={ro} -c TimeZone=UTC"
    if write:
        opts += " -c goldbach.platform_writer=on"
    env["PGOPTIONS"] = opts
    return subprocess.run([psql_bin, "-X"], env=env).returncode


def cmd_db(args: argparse.Namespace) -> int:
    operator = _current_operator(args.operator)
    if _should_use_container_exec(args):
        env = detect_host_env(args.env)
        site = inspect_host_site(env)
        sub_argv = ["db", args.db_cmd]
        if args.json:
            sub_argv.append("--json")
        interactive = False
        if args.db_cmd == "sql":
            if args.write:
                sub_argv.append("--write")
            if args.limit != 200:
                sub_argv.extend(["--limit", str(args.limit)])
            sub_argv.extend(["--", args.query])
        elif args.db_cmd == "psql":
            interactive = True
            if args.write:
                sub_argv.append("--write")
            if args.builtin_repl:
                sub_argv.append("--builtin-repl")
        elif args.db_cmd == "locks":
            if args.all:
                sub_argv.append("--all")
        elif args.db_cmd == "kill":
            sub_argv.append(str(args.pid))
            if args.terminate:
                sub_argv.append("--terminate")
        rc = _dispatch_in_container(site, sub_argv, operator=operator, interactive=interactive)
        if args.db_cmd in ("kill",) or (args.db_cmd in ("sql", "psql") and getattr(args, "write", False)):
            _write_local_audit(
                operator=operator,
                env=env,
                action=f"db.{args.db_cmd}",
                detail={
                    "write": getattr(args, "write", False),
                    "pid": getattr(args, "pid", None),
                    "terminate": getattr(args, "terminate", False),
                    "query_preview": (getattr(args, "query", "") or "")[:200],
                },
                ok=(rc == 0),
            )
        return rc

    work_dir, env, doc = _resolve_work_context(args)

    if args.db_cmd == "info":
        info = _run_db_info(work_dir, env, doc)
        if args.json:
            _print_json(info)
            return 0
        print(f"Environment   : {info['environment']} (batch={info['batch']} enabled={info['enabled']})")
        print(f"Backend       : {info['backend']}")
        print(f"Workspace ID  : {info['workspace_id']}")
        if info["backend"] == "postgresql":
            pg = info["pg"]
            auth = info.get("core_authority") or {}
            print(f"PostgreSQL    : {pg['user']}@{pg['host']}:{pg['port']}/{pg['dbname']}")
            print(f"Active Schema : {info['postgres_schema']}  (scope={info['scope_schema']})")
            print(f"Authority     : writable={auth.get('writable')}  generation={auth.get('generation')}")
            print(f"All Schemas   : {', '.join(info.get('schemas') or [])}")
            if info.get("retired_core_schemas"):
                print(f"Retired Cores : {', '.join(info['retired_core_schemas'])}")
        print(f"Core Objects  : {info.get('schema_objects')}")
        for fname, meta in (info.get("local_files") or {}).items():
            print(f"Local File    : {fname} ({meta['size_bytes'] / (1024 * 1024):.2f} MiB)")
        return 0

    if args.db_cmd == "sql":
        conn, backend, _ = _open_native_db(work_dir, read_only=not args.write, platform=args.write)
        with closing(conn):
            res = _execute_sql(conn, backend, args.query, write=args.write, limit=args.limit)
        if args.write:
            _write_local_audit(
                operator=operator,
                env=env,
                action="db.sql",
                detail={"write": True, "backend": backend, "query_preview": args.query[:200], "rowcount": res["rowcount"]},
            )
        if args.json:
            rows_dicts = (
                [dict(zip(res["headers"], r)) for r in res["rows"]] if res["headers"] else []
            )
            _print_json({"rowcount": res["rowcount"], "truncated": res["truncated"], "rows": rows_dicts})
        else:
            _print_sql_result(res)
        return 0

    if args.db_cmd == "psql":
        conn, backend, schema = _open_native_db(work_dir, read_only=not args.write, platform=args.write)
        if backend == "postgresql" and not args.builtin_repl:
            conn.close()
            native_rc = _launch_native_psql(work_dir, schema, write=args.write)
            if native_rc is not None:
                return native_rc
            conn, backend, schema = _open_native_db(work_dir, read_only=not args.write, platform=args.write)
        with closing(conn):
            return _run_builtin_repl(conn, backend, schema, write=args.write)

    if args.db_cmd == "locks":
        conn, backend, _ = _open_native_db(work_dir, read_only=True)
        with closing(conn):
            if backend != "postgresql":
                raise SystemExit("db locks 仅适用于 PostgreSQL 核心库")
            where_extra = "" if args.all else "AND (state != 'idle' OR cardinality(pg_blocking_pids(pid)) > 0)"
            rows = conn.execute(
                f"""
                SELECT pid, usename, application_name, state, wait_event_type, wait_event,
                       round(extract(epoch FROM (now() - COALESCE(query_start, xact_start, backend_start)))::numeric, 1) AS duration_s,
                       pg_blocking_pids(pid) AS blocked_by,
                       query
                FROM pg_stat_activity
                WHERE datname = current_database() AND pid != pg_backend_pid() {where_extra}
                ORDER BY duration_s DESC NULLS LAST
                """
            ).fetchall()
            records = [
                {
                    "pid": int(r[0]),
                    "user": r[1],
                    "app": r[2] or "",
                    "state": r[3] or "",
                    "wait": f"{r[4]}:{r[5]}" if r[4] else "-",
                    "duration_s": float(r[6]) if r[6] is not None else None,
                    "blocked_by": list(r[7] or []),
                    "query": (r[8] or "").strip(),
                }
                for r in rows
            ]
        if args.json:
            _print_json(records)
            return 0
        if not records:
            print("(no active or blocked PostgreSQL sessions)")
            return 0
        table_rows = [
            [
                r["pid"],
                r["user"],
                r["state"],
                r["wait"],
                f"{r['duration_s']}s" if r["duration_s"] is not None else "-",
                ",".join(str(p) for p in r["blocked_by"]) or "-",
                " ".join(r["query"].split())[:100],
            ]
            for r in records
        ]
        print(_render_table(["PID", "USER", "STATE", "WAIT", "DURATION", "BLOCKED_BY", "QUERY"], table_rows))
        return 0

    if args.db_cmd == "kill":
        conn, backend, _ = _open_native_db(work_dir, read_only=True)
        with closing(conn):
            if backend != "postgresql":
                raise SystemExit("db kill 仅适用于 PostgreSQL 核心库")
            fn = "pg_terminate_backend" if args.terminate else "pg_cancel_backend"
            ok = bool(conn.execute(f"SELECT {fn}(%s)", (args.pid,)).fetchone()[0])
        res = {"pid": args.pid, "method": fn, "ok": ok}
        _write_local_audit(operator=operator, env=env, action="db.kill", detail=res, ok=ok)
        if args.json:
            _print_json(res)
        else:
            print(f"{fn}({args.pid}) -> {ok}")
        return 0 if ok else 1

    raise SystemExit(f"未知 db 子命令: {args.db_cmd}")


def cmd_overview(args: argparse.Namespace) -> int:
    operator = _current_operator(args.operator)
    if _should_use_container_exec(args):
        env = detect_host_env(args.env)
        site = inspect_host_site(env)
        sub_argv = ["overview"] + (["--json"] if args.json else [])
        return _dispatch_in_container(site, sub_argv, operator=operator)
    work_dir, _, _ = _resolve_work_context(args)
    conn, _, _ = open_core_db(work_dir, read_only=True)
    with closing(conn):
        res = TokenOps(conn).overview()
    if args.json:
        _print_json(res)
    else:
        print(f"Desks={res['desks']}  Actors={res['actors']}  Tokens={res['tokens']['active']}/{res['tokens']['total']}  VerifiedProofs={res['verified_proofs']}")
        print(f"Tasks      : {res['tasks']}")
        print(f"Submissions: {res['submissions']}")
        print(f"Jobs       : {res['jobs']}")
    return 0


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出机器可读 JSON")

    parser = argparse.ArgumentParser(
        prog="gb-admin",
        description="Goldbach Web 本机系统运维与应急控制 CLI（支持 PostgreSQL / SQLite 三库）",
    )
    parser.add_argument("--env", "--environment", dest="env", default=None, help="目标环境: production|staging|local")
    parser.add_argument("--state-dir", type=Path, default=None, help="直连模式状态目录（跳过宿主机 Docker 发现）")
    parser.add_argument("--credentials-dir", type=Path, default=None, help="直连模式凭据目录")
    parser.add_argument("--in-container", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--operator", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", default=False, help="输出机器可读 JSON")

    sub = parser.add_subparsers(dest="cmd", required=True)

    # status / health / metrics / timers / overview
    p_status = sub.add_parser("status", parents=[common], help="查看活动槽、版本、维护态与活跃 PG schema")
    p_status.set_defaults(func=cmd_status)

    p_health = sub.add_parser("health", parents=[common], help="拉取活动槽 /health 探针详情")
    p_health.set_defaults(func=cmd_health)

    p_metrics = sub.add_parser("metrics", parents=[common], help="拉取活动槽 /api/metrics 运行指标与 PG 连接池状态")
    p_metrics.set_defaults(func=cmd_metrics)

    p_timers = sub.add_parser("timers", parents=[common], help="查看宿主机 goldbach-* systemd 定时器状态")
    p_timers.set_defaults(func=cmd_timers)

    p_over = sub.add_parser("overview", parents=[common], help="直接查库输出核心实体计数摘要")
    p_over.set_defaults(func=cmd_overview)

    # site
    p_site = sub.add_parser("site", help="服务运行态控制（维护页/重启/日志）")
    ssub = p_site.add_subparsers(dest="site_cmd", required=True)
    ssub.add_parser("status", parents=[common], help="查看站点运行状态").set_defaults(func=cmd_site)
    ssub.add_parser("hold", parents=[common], help="开启维护页并停写排空").set_defaults(func=cmd_site)
    p_open = ssub.add_parser("open", parents=[common], help="关闭维护页并恢复读写")
    p_open.add_argument("--confirm-writers-stopped", action="store_true", help="确认已排空其他写端")
    p_open.set_defaults(func=cmd_site)
    ssub.add_parser("restart", parents=[common], help="安全重启当前活动槽").set_defaults(func=cmd_site)
    p_logs = ssub.add_parser("logs", parents=[common], help="查看活动槽或备槽容器日志")
    p_logs.add_argument("-n", "--lines", type=int, default=100, help="显示最后 N 行（默认 100）")
    p_logs.add_argument("-f", "--follow", action="store_true", help="实时跟踪日志")
    p_logs.add_argument("--slot", choices=("active", "standby"), default="active", help="选择活动槽或备槽")
    p_logs.set_defaults(func=cmd_site)

    # token
    p_tok = sub.add_parser("token", help="本地签发、列举、吊销与调整 API Bearer Token")
    tsub = p_tok.add_subparsers(dest="token_cmd", required=True)

    p_ti = tsub.add_parser("issue", parents=[common], help="本地签发新 Bearer Token（零应用鉴权）")
    p_ti.add_argument("--handle", required=True, help="账号 handle（不存在则自动创建）")
    p_ti.add_argument(
        "--scopes",
        required=True,
        help="逗号分隔权限: submit,publish,priority_queue,worker,admin,super_admin",
    )
    p_ti.add_argument("--label", default="", help="备注标签")
    p_ti.add_argument("--ttl-days", type=int, default=0, help="有效天数（0 表示永不过期）")
    p_ti.add_argument("--no-auto-priority", action="store_true", help="不自动附带 priority_queue/submit")
    p_ti.set_defaults(func=cmd_token)

    p_tl = tsub.add_parser("list", parents=[common], help="列出 API Token")
    p_tl.add_argument("--handle", default=None, help="按 handle 过滤")
    p_tl.add_argument("--active-only", action="store_true", help="仅显示有效 Token")
    p_tl.set_defaults(func=cmd_token)

    p_tr = tsub.add_parser("revoke", parents=[common], help="吊销单个 Token 或某账号全部 Token")
    p_tr.add_argument("token_id", nargs="?", default=None, help="要吊销的 token_id")
    p_tr.add_argument("--handle", default=None, help="配合 --all 吊销该账号下全部有效 Token")
    p_tr.add_argument("--all", action="store_true", help="确认吊销 --handle 下全部有效 Token")
    p_tr.add_argument("--force", action="store_true", help="绕过最后一个 super_admin 保护")
    p_tr.set_defaults(func=cmd_token)

    p_ts = tsub.add_parser("set-scopes", parents=[common], help="修改已有有效 Token 的 scopes")
    p_ts.add_argument("token_id", help="目标 token_id")
    p_ts.add_argument(
        "--scopes",
        required=True,
        help="新的逗号分隔权限: submit,publish,priority_queue,worker,admin,super_admin",
    )
    p_ts.add_argument("--force", action="store_true", help="绕过最后一个 super_admin 保护")
    p_ts.set_defaults(func=cmd_token)

    # fleet-pass
    p_fp = sub.add_parser("fleet-pass", help="签发研究台 Fleet Pass 票据")
    fpsub = p_fp.add_subparsers(dest="fp_cmd", required=True)
    p_fpi = fpsub.add_parser("issue", parents=[common], help="为指定 handle 签发 Fleet Pass")
    p_fpi.add_argument("--handle", required=True, help="GitHub 登录名")
    p_fpi.add_argument("--days", type=int, default=7, help="有效天数（默认 7）")
    p_fpi.add_argument("--secret-file", type=Path, default=None, help="密钥文件路径（默认读取 /credentials/webhook）")
    p_fpi.add_argument("--output", type=Path, default=None, help="保存到指定 0600 文件（不指定则输出到终端）")
    p_fpi.set_defaults(func=cmd_fleet_pass)

    # db
    p_db = sub.add_parser("db", help="PostgreSQL / SQLite 底层诊断与直连")
    dsub = p_db.add_subparsers(dest="db_cmd", required=True)
    dsub.add_parser("info", parents=[common], help="查看核心库引擎、活跃 schema、authority 与残留 schema").set_defaults(
        func=cmd_db
    )

    p_sql = dsub.add_parser("sql", parents=[common], help="执行单条 SQL（默认只读，加 --write 开读写事务）")
    p_sql.add_argument("query", help="SQL 语句")
    p_sql.add_argument("--write", action="store_true", help="启用读写事务")
    p_sql.add_argument("--limit", type=int, default=200, help="最多返回行数（默认 200）")
    p_sql.set_defaults(func=cmd_db)

    p_psql = dsub.add_parser("psql", parents=[common], help="进入当前活跃 schema 的交互式 SQL 终端")
    p_psql.add_argument("--write", action="store_true", help="启用读写模式（默认只读）")
    p_psql.add_argument("--builtin-repl", action="store_true", help="强制使用内置 Python SQL REPL")
    p_psql.set_defaults(func=cmd_db)

    p_locks = dsub.add_parser("locks", parents=[common], help="查看 PG 活跃查询与锁等待（pg_stat_activity）")
    p_locks.add_argument("--all", action="store_true", help="包含 idle 会话")
    p_locks.set_defaults(func=cmd_db)

    p_kill = dsub.add_parser("kill", parents=[common], help="取消或终止指定 PG 后端会话")
    p_kill.add_argument("pid", type=int, help="pg_stat_activity.pid")
    p_kill.add_argument("--terminate", action="store_true", help="使用 pg_terminate_backend 强行断开连接（默认仅 cancel）")
    p_kill.set_defaults(func=cmd_db)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (StoreError, ValueError, FileNotFoundError, sqlite3.Error, OSError) as exc:
        if getattr(args, "json", False):
            _print_json({"error": str(exc)})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
