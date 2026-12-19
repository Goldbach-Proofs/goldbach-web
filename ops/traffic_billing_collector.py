#!/usr/bin/env python3
"""Incremental hourly traffic & billing collector for Goldbach Web Admin Console.

Reads Nginx structured JSON bandwidth logs (goldbach-bandwidth.log* including
rotated/gzipped archives) plus host NIC (/proc/net/dev) outbound TX counters,
maintains an incremental byte-offset/inode cursor state, and atomically writes
a compact hourly rollup JSON snapshot readable by the web container at
$STATE_DIRECTORY/traffic-billing-hourly.json.

Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import gzip
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local tests
    fcntl = None  # type: ignore[assignment]
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

GIB = 1024 ** 3

DEFAULT_LOG_DIR = pathlib.Path("/var/log/nginx/goldbach-traffic")
DEFAULT_LOG_GLOB = "goldbach-bandwidth.log*"
DEFAULT_STATE_FILE = pathlib.Path("/var/lib/goldbach-traffic/collector-state.json")
DEFAULT_LOCK_FILE = pathlib.Path("/var/lib/goldbach-traffic/collector.lock")
DEFAULT_OUTPUT_FILE = pathlib.Path("/var/lib/private/goldbach-web/traffic-billing-hourly.json")
DEFAULT_VI_STATE_FILE = pathlib.Path("/var/lib/goldbach-verified-imports/state.json")
DEFAULT_PROC_NET_DEV = pathlib.Path("/proc/net/dev")

DEFAULT_ECS_RATE_CNY = 0.80
DEFAULT_CDN_RATE_CNY = 0.24
DEFAULT_TLS_OVERHEAD = 1.08
DEFAULT_DAILY_BUDGET_CNY = 20.0
DEFAULT_REFERENCE_BALANCE_CNY = 1000.0
DEFAULT_VI_GZ_BYTES = 491520

MAX_ENDPOINTS_PER_HOUR = 40
EXPORT_ENDPOINTS_PER_HOUR = 25
MAX_CLIENTS_PER_HOUR = 25
EXPORT_CLIENTS_PER_HOUR = 15

_RE_GOLDBACH_PREFIX = re.compile(r"^/goldbach(?=/|$)")
_RE_TASK_DETAIL = re.compile(r"^(/api/v1/tasks/)[^/]+$")
_RE_TASK_SUB = re.compile(r"^(/api/v1/tasks/)[^/]+(/.*)$")
_RE_SUB_DETAIL = re.compile(r"^(/api/v1/submissions/)[^/]+(?:/.*)?$")
_RE_JOB_DETAIL = re.compile(r"^(/api/v1/jobs/)[^/]+(?:/.*)?$")
_RE_DESK_DETAIL = re.compile(r"^(/api/v1/desks/)[^/]+$")
_RE_HARD_FLAG = re.compile(r"^(/api/v1/hard-flags/)[^/]+(?:/.*)?$")
_RE_ASSET = re.compile(r"^/(?:assets|static)/.*$")


def normalize_uri(uri: str, *, known: Any = None) -> str:
    raw = (uri or "/").split("?", 1)[0].strip() or "/"
    path = _RE_GOLDBACH_PREFIX.sub("", raw) or "/"
    if path == "/api/catalogue-status" or path.endswith("/api/catalogue-status"):
        is_known = str(known).strip().lower() in ("1", "true", "yes")
        return f"{path} ({'known_manifest' if is_known else 'bare'})"
    if _RE_TASK_DETAIL.match(path):
        return "/api/v1/tasks/{id}"
    m_sub = _RE_TASK_SUB.match(path)
    if m_sub:
        return f"/api/v1/tasks/{{id}}{m_sub.group(2)}"
    if _RE_SUB_DETAIL.match(path):
        return "/api/v1/submissions/{id}"
    if _RE_JOB_DETAIL.match(path):
        return "/api/v1/jobs/{id}"
    if _RE_DESK_DETAIL.match(path):
        return "/api/v1/desks/{slug}"
    if _RE_HARD_FLAG.match(path):
        return "/api/v1/hard-flags/{id}"
    if _RE_ASSET.match(path):
        return "/assets/*"
    return path[:120]


_PRIVATE_V4_CIDRS = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "224.0.0.0/4",
)
_PRIVATE_V6_CIDRS = (
    "::1/128",
    "fc00::/7",
    "fe80::/10",
    "ff00::/8",
)
_IPTABLES_CHAIN = "GB_PUBLIC_TX"


def _parse_iptables_counter(output: str, comment_tag: str) -> int | None:
    for line in output.splitlines():
        if comment_tag in line:
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1])
                except ValueError:
                    return None
    return None


def _ensure_chain(binary: str, iface: str, cidrs: tuple[str, ...], comment_tag: str) -> bool:
    if not shutil.which(binary):
        return False
    chk = subprocess.run([binary, "-t", "mangle", "-L", _IPTABLES_CHAIN, "-n"], capture_output=True, text=True)
    if chk.returncode != 0:
        if subprocess.run([binary, "-t", "mangle", "-N", _IPTABLES_CHAIN], capture_output=True, text=True).returncode != 0:
            return False
        for cidr in cidrs:
            subprocess.run([binary, "-t", "mangle", "-A", _IPTABLES_CHAIN, "-d", cidr, "-j", "RETURN"], capture_output=True, text=True)
        subprocess.run(
            [binary, "-t", "mangle", "-A", _IPTABLES_CHAIN, "-m", "comment", "--comment", comment_tag, "-j", "RETURN"],
            capture_output=True,
            text=True,
        )
    jump_chk = subprocess.run(
        [binary, "-t", "mangle", "-C", "POSTROUTING", "-o", iface, "-j", _IPTABLES_CHAIN],
        capture_output=True,
        text=True,
    )
    if jump_chk.returncode != 0:
        if subprocess.run(
            [binary, "-t", "mangle", "-A", "POSTROUTING", "-o", iface, "-j", _IPTABLES_CHAIN],
            capture_output=True,
            text=True,
        ).returncode != 0:
            return False
    return True


def read_public_tx_bytes(iface: str) -> int | None:
    """Read exact kernel public-IP-only outbound bytes on iface (excluding RFC1918 & Aliyun 100.64/10 VPC)."""
    if not iface:
        return None
    total = 0
    ok_any = False
    for binary, cidrs, tag in (
        ("iptables", _PRIVATE_V4_CIDRS, "gb_public_tx_v4"),
        ("ip6tables", _PRIVATE_V6_CIDRS, "gb_public_tx_v6"),
    ):
        if not _ensure_chain(binary, iface, cidrs, tag):
            continue
        r = subprocess.run([binary, "-t", "mangle", "-L", _IPTABLES_CHAIN, "-x", "-n", "-v"], capture_output=True, text=True)
        if r.returncode != 0:
            continue
        val = _parse_iptables_counter(r.stdout, tag)
        if val is not None:
            total += val
            ok_any = True
    return total if ok_any else None


def read_nic_bytes(iface: str, proc_net_dev: pathlib.Path = DEFAULT_PROC_NET_DEV) -> tuple[int, int] | None:
    if not iface or not proc_net_dev.is_file():
        return None
    try:
        text = proc_net_dev.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    target = iface.strip()
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if name.strip() == target:
            parts = rest.split()
            if len(parts) >= 9:
                try:
                    return int(parts[0]), int(parts[8])  # rx_bytes, tx_bytes
                except ValueError:
                    return None
    return None


def read_verified_imports_gz_bytes(path: pathlib.Path = DEFAULT_VI_STATE_FILE) -> int:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            val = int(data.get("gz_bytes") or 0)
            if val > 0:
                return val
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_VI_GZ_BYTES


def _empty_hour(hour_ts: int) -> dict[str, Any]:
    return {
        "ts": hour_ts,
        "nginx_bytes": 0,
        "ecs_tx_bytes": None,
        "ecs_rx_bytes": None,
        "ecs_samples": 0,
        "requests": 0,
        "status_2xx": 0,
        "status_3xx": 0,
        "status_4xx": 0,
        "status_5xx": 0,
        "code_304": 0,
        "code_406": 0,
        "code_410": 0,
        "code_426": 0,
        "code_429": 0,
        "vi_302": 0,
        "vi_304": 0,
        "gzip_bytes": 0,
        "gzip_reqs": 0,
        "raw_bytes": 0,
        "raw_reqs": 0,
        "endpoints": {},  # norm_path -> [bytes, reqs, s2xx, s3xx, s4xx, s5xx]
        "clients": {},    # ip -> [bytes, reqs, blocked, ua]
    }


def _get_hour(hours: dict[str, dict[str, Any]], hour_ts: int) -> dict[str, Any]:
    key = str(hour_ts)
    bucket = hours.get(key)
    if bucket is None:
        bucket = _empty_hour(hour_ts)
        hours[key] = bucket
    return bucket


def _ingest_line(raw_line: str, hours: dict[str, dict[str, Any]], min_hour_ts: int) -> bool:
    line = raw_line.strip()
    if not line or line[0] != "{":
        return False
    try:
        rec = json.loads(line)
    except ValueError:
        return False
    if not isinstance(rec, dict):
        return False
    try:
        ts_val = float(rec.get("ts") or 0)
        sz = int(rec.get("bytes") or 0)
        status = int(rec.get("status") or 0)
    except (TypeError, ValueError):
        return False
    if ts_val <= 0 or sz < 0:
        return False
    hour_ts = (int(ts_val) // 3600) * 3600
    if hour_ts < min_hour_ts:
        return False

    b = _get_hour(hours, hour_ts)
    b["nginx_bytes"] += sz
    b["requests"] += 1

    s2 = s3 = s4 = s5 = 0
    if 200 <= status < 300:
        b["status_2xx"] += 1
        s2 = 1
    elif 300 <= status < 400:
        b["status_3xx"] += 1
        s3 = 1
    elif 400 <= status < 500:
        b["status_4xx"] += 1
        s4 = 1
    elif status >= 500:
        b["status_5xx"] += 1
        s5 = 1

    if status == 304:
        b["code_304"] += 1
    elif status == 406:
        b["code_406"] += 1
    elif status == 410:
        b["code_410"] += 1
    elif status == 426:
        b["code_426"] += 1
    elif status == 429:
        b["code_429"] += 1

    ce = str(rec.get("ce") or "").strip().lower()
    if "gzip" in ce or "br" in ce:
        b["gzip_bytes"] += sz
        b["gzip_reqs"] += 1
    else:
        b["raw_bytes"] += sz
        b["raw_reqs"] += 1

    uri = str(rec.get("uri") or "/")
    norm_path = normalize_uri(uri, known=rec.get("known"))
    if norm_path == "/verified-imports.json":
        if status == 302:
            b["vi_302"] += 1
        elif status == 304:
            b["vi_304"] += 1

    ep_map = b["endpoints"]
    ep = ep_map.get(norm_path)
    if ep is None:
        ep_map[norm_path] = [sz, 1, s2, s3, s4, s5]
    else:
        ep[0] += sz
        ep[1] += 1
        ep[2] += s2
        ep[3] += s3
        ep[4] += s4
        ep[5] += s5

    ip = str(rec.get("ip") or "").strip()[:64]
    if ip:
        ua = str(rec.get("ua") or "").strip()[:80]
        blocked = 1 if status in (401, 403, 406, 410, 426, 429) else 0
        cl_map = b["clients"]
        cl = cl_map.get(ip)
        if cl is None:
            cl_map[ip] = [sz, 1, blocked, ua]
        else:
            cl[0] += sz
            cl[1] += 1
            cl[2] += blocked
            if not cl[3] and ua:
                cl[3] = ua
    return True


def _prune_hour(b: dict[str, Any]) -> None:
    ep_map = b.get("endpoints")
    if isinstance(ep_map, dict) and len(ep_map) > MAX_ENDPOINTS_PER_HOUR:
        top = sorted(ep_map.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:MAX_ENDPOINTS_PER_HOUR]
        b["endpoints"] = dict(top)
    cl_map = b.get("clients")
    if isinstance(cl_map, dict) and len(cl_map) > MAX_CLIENTS_PER_HOUR:
        top = sorted(cl_map.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:MAX_CLIENTS_PER_HOUR]
        b["clients"] = dict(top)


def _ingest_files(
    log_dir: pathlib.Path,
    log_glob: str,
    state: dict[str, Any],
    min_hour_ts: int,
    *,
    include_archives: bool = True,
) -> int:
    if not log_dir.is_dir():
        return 0
    hours = state.setdefault("hours", {})
    cursors: dict[str, dict[str, Any]] = state.setdefault("cursors", {})
    completed: set[str] = set(state.get("completed_archives") or [])
    lines_read = 0

    candidates = sorted(
        (p for p in log_dir.glob(log_glob) if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )

    active_inodes: set[str] = set()
    for path in candidates:
        try:
            st = path.stat()
        except OSError:
            continue
        is_gz = path.name.endswith(".gz")
        if is_gz:
            if not include_archives:
                continue
            sig = f"{path.name}:{st.st_size}:{int(st.st_mtime)}"
            if sig in completed:
                continue
            # Skip archives older than retention window
            if st.st_mtime < min_hour_ts - 86400:
                completed.add(sig)
                continue
            try:
                with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if _ingest_line(line, hours, min_hour_ts):
                            lines_read += 1
                completed.add(sig)
            except OSError:
                continue
            continue

        inode_key = f"{st.st_dev}:{st.st_ino}"
        active_inodes.add(inode_key)
        cur = cursors.get(inode_key)
        offset = int(cur.get("offset", 0)) if isinstance(cur, dict) else 0
        if st.st_size < offset:
            offset = 0  # File truncated in place
        if st.st_size == offset:
            if cur is not None:
                cur["path"] = path.name
                cur["mtime"] = int(st.st_mtime)
            continue
        if st.st_mtime < min_hour_ts - 86400 and offset == 0:
            cursors[inode_key] = {"path": path.name, "offset": st.st_size, "size": st.st_size, "mtime": int(st.st_mtime)}
            continue
        try:
            with path.open("rb") as fh:
                fh.seek(offset)
                while True:
                    raw = fh.readline()
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        # Partial trailing line still being written; rewind and read next tick
                        fh.seek(-len(raw), os.SEEK_CUR)
                        break
                    if _ingest_line(raw.decode("utf-8", "replace"), hours, min_hour_ts):
                        lines_read += 1
                new_offset = fh.tell()
            cursors[inode_key] = {
                "path": path.name,
                "offset": new_offset,
                "size": st.st_size,
                "mtime": int(st.st_mtime),
            }
        except OSError:
            continue

    # Prune stale cursor entries whose files were deleted
    for k in list(cursors):
        if k not in active_inodes:
            del cursors[k]
    state["completed_archives"] = sorted(completed)[-200:]
    return lines_read


def _update_nic(
    state: dict[str, Any],
    iface: str,
    now: int,
    proc_net_dev: pathlib.Path = DEFAULT_PROC_NET_DEV,
    *,
    public_accounting: bool = False,
) -> None:
    nic_sample = read_nic_bytes(iface, proc_net_dev)
    pub_tx = read_public_tx_bytes(iface) if public_accounting else None
    if pub_tx is not None:
        counter_mode = "public_iptables"
        tx_now = pub_tx
        rx_now = nic_sample[0] if nic_sample is not None else 0
    elif nic_sample is not None:
        counter_mode = "proc_net_dev"
        rx_now, tx_now = nic_sample
    else:
        return

    prev = state.get("nic")
    hours = state.setdefault("hours", {})
    hour_ts = (now // 3600) * 3600
    if isinstance(prev, dict) and prev.get("iface") == iface and prev.get("mode", "proc_net_dev") == counter_mode:
        prev_tx = int(prev.get("tx_bytes", tx_now))
        prev_rx = int(prev.get("rx_bytes", rx_now))
        prev_ts = int(prev.get("ts", now))
        delta_tx = tx_now - prev_tx if tx_now >= prev_tx else 0
        delta_rx = rx_now - prev_rx if rx_now >= prev_rx else 0
        elapsed = max(0, now - prev_ts)
        # Split cleanly across hour boundary if the tick crossed an hour mark
        if elapsed > 0 and elapsed <= 7200 and (prev_ts // 3600) != (now // 3600):
            boundary = hour_ts
            prev_frac = max(0.0, min(1.0, (boundary - prev_ts) / elapsed))
            tx_prev_h = int(round(delta_tx * prev_frac))
            rx_prev_h = int(round(delta_rx * prev_frac))
            tx_cur_h = delta_tx - tx_prev_h
            rx_cur_h = delta_rx - rx_prev_h
            b_prev = _get_hour(hours, (prev_ts // 3600) * 3600)
            b_prev["ecs_tx_bytes"] = int(b_prev.get("ecs_tx_bytes") or 0) + tx_prev_h
            b_prev["ecs_rx_bytes"] = int(b_prev.get("ecs_rx_bytes") or 0) + rx_prev_h
            b_prev["ecs_samples"] = int(b_prev.get("ecs_samples") or 0) + 1
        else:
            tx_cur_h, rx_cur_h = delta_tx, delta_rx
        b_cur = _get_hour(hours, hour_ts)
        b_cur["ecs_tx_bytes"] = int(b_cur.get("ecs_tx_bytes") or 0) + tx_cur_h
        b_cur["ecs_rx_bytes"] = int(b_cur.get("ecs_rx_bytes") or 0) + rx_cur_h
        b_cur["ecs_samples"] = int(b_cur.get("ecs_samples") or 0) + 1
    else:
        # First observation (or counter mode transition) establishes baseline without a bogus spike
        b_cur = _get_hour(hours, hour_ts)
        if b_cur.get("ecs_tx_bytes") is None:
            b_cur["ecs_tx_bytes"] = 0
            b_cur["ecs_rx_bytes"] = 0
        b_cur["ecs_samples"] = int(b_cur.get("ecs_samples") or 0) + 1
    state["nic"] = {"iface": iface, "mode": counter_mode, "tx_bytes": tx_now, "rx_bytes": rx_now, "ts": now}


def build_snapshot(
    state: dict[str, Any],
    *,
    now: int,
    iface: str,
    ecs_rate_cny: float,
    cdn_rate_cny: float,
    tls_overhead: float,
    daily_budget_cny: float,
    reference_balance_cny: float,
    vi_gz_bytes: int,
    retention_days: int,
) -> dict[str, Any]:
    min_hour_ts = ((now // 3600) - retention_days * 24) * 3600
    raw_hours = state.get("hours") or {}
    exported_hours: list[dict[str, Any]] = []

    for key in sorted(raw_hours.keys(), key=lambda k: int(k)):
        b = raw_hours[key]
        h_ts = int(b["ts"])
        if h_ts < min_hour_ts:
            continue
        nginx_b = int(b.get("nginx_bytes") or 0)
        ecs_tx = b.get("ecs_tx_bytes")
        ecs_rx = b.get("ecs_rx_bytes")
        ecs_samples = int(b.get("ecs_samples") or 0)
        est_from_nginx = int(round(nginx_b * tls_overhead))

        if ecs_tx is not None and ecs_samples > 0:
            ecs_tx_int = int(ecs_tx)
            # If the collector started mid-hour, ecs_tx may only cover a fraction
            # of the hour and be smaller than nginx_bytes. Guard against undercounting.
            if ecs_samples < 45 and ecs_tx_int < nginx_b:
                billable_b = est_from_nginx
                source = "mixed_partial_nic"
            else:
                billable_b = max(ecs_tx_int, nginx_b)
                source = "ecs_nic"
        else:
            ecs_tx_int = None
            billable_b = est_from_nginx
            source = "nginx_estimated"

        ecs_cost = round((billable_b / GIB) * ecs_rate_cny, 4)
        vi_302 = int(b.get("vi_302") or 0)
        cdn_est_bytes = vi_302 * vi_gz_bytes
        cdn_est_cost = round((cdn_est_bytes / GIB) * cdn_rate_cny, 4)
        cdn_saved = round((cdn_est_bytes / GIB) * max(0.0, ecs_rate_cny - cdn_rate_cny), 4)

        ep_items = sorted(
            (b.get("endpoints") or {}).items(),
            key=lambda kv: (kv[1][0], kv[1][1]),
            reverse=True,
        )[:EXPORT_ENDPOINTS_PER_HOUR]
        endpoints = [
            {
                "path": p,
                "bytes": int(v[0]),
                "requests": int(v[1]),
                "s2xx": int(v[2]),
                "s3xx": int(v[3]),
                "s4xx": int(v[4]),
                "s5xx": int(v[5]),
            }
            for p, v in ep_items
        ]

        cl_items = sorted(
            (b.get("clients") or {}).items(),
            key=lambda kv: (kv[1][0], kv[1][1]),
            reverse=True,
        )[:EXPORT_CLIENTS_PER_HOUR]
        clients = [
            {
                "ip": ip,
                "bytes": int(v[0]),
                "requests": int(v[1]),
                "blocked": int(v[2]),
                "ua": str(v[3] or ""),
            }
            for ip, v in cl_items
        ]

        exported_hours.append({
            "ts": h_ts,
            "nginx_bytes": nginx_b,
            "ecs_tx_bytes": ecs_tx_int,
            "ecs_rx_bytes": int(ecs_rx) if ecs_rx is not None else None,
            "ecs_samples": ecs_samples,
            "billable_bytes": billable_b,
            "billable_source": source,
            "ecs_cost_cny": ecs_cost,
            "cdn_est_bytes": cdn_est_bytes,
            "cdn_est_cost_cny": cdn_est_cost,
            "cdn_saved_cny": cdn_saved,
            "requests": int(b.get("requests") or 0),
            "status": {
                "2xx": int(b.get("status_2xx") or 0),
                "3xx": int(b.get("status_3xx") or 0),
                "4xx": int(b.get("status_4xx") or 0),
                "5xx": int(b.get("status_5xx") or 0),
            },
            "codes": {
                "304": int(b.get("code_304") or 0),
                "406": int(b.get("code_406") or 0),
                "410": int(b.get("code_410") or 0),
                "426": int(b.get("code_426") or 0),
                "429": int(b.get("code_429") or 0),
            },
            "vi_302": vi_302,
            "vi_304": int(b.get("vi_304") or 0),
            "gzip_bytes": int(b.get("gzip_bytes") or 0),
            "raw_bytes": int(b.get("raw_bytes") or 0),
            "top_endpoint": {"path": endpoints[0]["path"], "bytes": endpoints[0]["bytes"]} if endpoints else None,
            "endpoints": endpoints,
            "clients": clients,
        })

    return {
        "schema_version": 1,
        "collected_at": now,
        "host": socket.gethostname(),
        "iface": iface,
        "pricing": {
            "currency": "CNY",
            "ecs_cny_per_gib": ecs_rate_cny,
            "cdn_cny_per_gib": cdn_rate_cny,
            "tls_overhead_factor": tls_overhead,
            "daily_budget_cny": daily_budget_cny,
            "reference_balance_cny": reference_balance_cny,
        },
        "verified_imports_gz_bytes": vi_gz_bytes,
        "hours": exported_hours,
    }


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any], *, owner: str = "", mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        if owner and hasattr(os, "chown"):
            uid_s, _, gid_s = owner.partition(":")
            uid = int(uid_s) if uid_s else -1
            gid = int(gid_s) if gid_s else -1
            os.chown(tmp, uid, gid)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def collect_once(
    *,
    log_dir: pathlib.Path = DEFAULT_LOG_DIR,
    log_glob: str = DEFAULT_LOG_GLOB,
    state_file: pathlib.Path = DEFAULT_STATE_FILE,
    output_file: pathlib.Path = DEFAULT_OUTPUT_FILE,
    vi_state_file: pathlib.Path = DEFAULT_VI_STATE_FILE,
    proc_net_dev: pathlib.Path = DEFAULT_PROC_NET_DEV,
    iface: str = "eth0",
    owner: str = "",
    retention_days: int = 14,
    ecs_rate_cny: float = DEFAULT_ECS_RATE_CNY,
    cdn_rate_cny: float = DEFAULT_CDN_RATE_CNY,
    tls_overhead: float = DEFAULT_TLS_OVERHEAD,
    daily_budget_cny: float = DEFAULT_DAILY_BUDGET_CNY,
    reference_balance_cny: float = DEFAULT_REFERENCE_BALANCE_CNY,
    include_archives: bool = True,
    public_accounting: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    ts_now = int(time.time()) if now is None else int(now)
    min_hour_ts = ((ts_now // 3600) - retention_days * 24) * 3600

    state: dict[str, Any] = {"version": 1, "hours": {}, "cursors": {}, "completed_archives": []}
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("version") == 1:
                state = loaded
        except (OSError, ValueError):
            pass

    lines_read = _ingest_files(log_dir, log_glob, state, min_hour_ts, include_archives=include_archives)
    _update_nic(state, iface, ts_now, proc_net_dev, public_accounting=public_accounting)

    # Prune expired hours and trim high-cardinality maps
    hours = state.setdefault("hours", {})
    for k in list(hours.keys()):
        if int(k) < min_hour_ts:
            del hours[k]
        else:
            _prune_hour(hours[k])

    vi_gz_bytes = read_verified_imports_gz_bytes(vi_state_file)
    snapshot = build_snapshot(
        state,
        now=ts_now,
        iface=iface,
        ecs_rate_cny=ecs_rate_cny,
        cdn_rate_cny=cdn_rate_cny,
        tls_overhead=tls_overhead,
        daily_budget_cny=daily_budget_cny,
        reference_balance_cny=reference_balance_cny,
        vi_gz_bytes=vi_gz_bytes,
        retention_days=retention_days,
    )
    _atomic_write_json(state_file, state, mode=0o600)
    _atomic_write_json(output_file, snapshot, owner=owner, mode=0o644)
    return {"lines_read": lines_read, "hours": len(snapshot["hours"]), "output": str(output_file)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Goldbach hourly traffic & billing collector")
    parser.add_argument("--log-dir", type=pathlib.Path, default=DEFAULT_LOG_DIR)
    parser.add_argument("--log-glob", default=DEFAULT_LOG_GLOB)
    parser.add_argument("--state-file", type=pathlib.Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--lock-file", type=pathlib.Path, default=DEFAULT_LOCK_FILE)
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT_FILE)
    parser.add_argument("--vi-state-file", type=pathlib.Path, default=DEFAULT_VI_STATE_FILE)
    parser.add_argument("--iface", default=os.environ.get("GOLDBACH_TRAFFIC_IFACE", "eth0"))
    parser.add_argument("--owner", default=os.environ.get("GOLDBACH_TRAFFIC_OUTPUT_OWNER", ""))
    parser.add_argument("--retention-days", type=int, default=14)
    parser.add_argument("--ecs-rate-cny", type=float, default=float(os.environ.get("GOLDBACH_ECS_RATE_CNY", DEFAULT_ECS_RATE_CNY)))
    parser.add_argument("--cdn-rate-cny", type=float, default=float(os.environ.get("GOLDBACH_CDN_RATE_CNY", DEFAULT_CDN_RATE_CNY)))
    parser.add_argument("--tls-overhead", type=float, default=float(os.environ.get("GOLDBACH_TLS_OVERHEAD", DEFAULT_TLS_OVERHEAD)))
    parser.add_argument("--daily-budget-cny", type=float, default=float(os.environ.get("GOLDBACH_DAILY_BUDGET_CNY", DEFAULT_DAILY_BUDGET_CNY)))
    parser.add_argument("--reference-balance-cny", type=float, default=float(os.environ.get("GOLDBACH_REFERENCE_BALANCE_CNY", DEFAULT_REFERENCE_BALANCE_CNY)))
    parser.add_argument("--public-accounting", action="store_true", help="Measure public-IP-only TX via iptables/ip6tables mangle GB_PUBLIC_TX chain (excludes RFC1918 & 100.64/10 VPC)")
    parser.add_argument("--skip-archives", action="store_true", help="Skip rotated .gz logs")
    args = parser.parse_args(argv)

    args.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with args.lock_file.open("w", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("goldbach-traffic-billing: another run is in progress, skipping", file=sys.stderr)
                return 0
        summary = collect_once(
            log_dir=args.log_dir,
            log_glob=args.log_glob,
            state_file=args.state_file,
            output_file=args.output,
            vi_state_file=args.vi_state_file,
            iface=args.iface,
            owner=args.owner,
            retention_days=max(1, min(30, args.retention_days)),
            ecs_rate_cny=args.ecs_rate_cny,
            cdn_rate_cny=args.cdn_rate_cny,
            tls_overhead=args.tls_overhead,
            daily_budget_cny=args.daily_budget_cny,
            reference_balance_cny=args.reference_balance_cny,
            include_archives=not args.skip_archives,
            public_accounting=args.public_accounting,
        )
    print(f"goldbach-traffic-billing: ok lines={summary['lines_read']} hours={summary['hours']} output={summary['output']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
