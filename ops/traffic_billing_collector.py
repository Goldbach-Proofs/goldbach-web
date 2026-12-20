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
from bisect import bisect_right
import gzip
import hashlib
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
from typing import Any, BinaryIO

GIB = 1024 ** 3

DEFAULT_LOG_DIR = pathlib.Path("/var/log/nginx/goldbach-traffic")
DEFAULT_LOG_GLOB = "goldbach-bandwidth.log*"
DEFAULT_STATE_FILE = pathlib.Path("/var/lib/goldbach-traffic/collector-state.json")
DEFAULT_LOCK_FILE = pathlib.Path("/var/lib/goldbach-traffic/collector.lock")
DEFAULT_OUTPUT_FILE = pathlib.Path("/var/lib/private/goldbach-web/traffic-billing-hourly.json")
DEFAULT_VI_STATE_FILE = pathlib.Path("/var/lib/goldbach-verified-imports-sync/state.json")
DEFAULT_PROC_NET_DEV = pathlib.Path("/proc/net/dev")

DEFAULT_ECS_RATE_CNY = 0.80
DEFAULT_CDN_RATE_CNY = 0.24
DEFAULT_TLS_OVERHEAD = 1.08
DEFAULT_DAILY_BUDGET_CNY = 20.0
DEFAULT_REFERENCE_BALANCE_CNY = 1000.0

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
_RE_LEGACY_TASKS = re.compile(r"^(?:/problems/[^/]+)?/api/tasks/?$")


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
    try:
        ipv6_disabled = pathlib.Path("/proc/sys/net/ipv6/conf", iface, "disable_ipv6").read_text().strip() == "1"
    except OSError:
        ipv6_disabled = not pathlib.Path("/proc/net/if_inet6").exists()
    for binary, cidrs, tag in (
        ("iptables", _PRIVATE_V4_CIDRS, "gb_public_tx_v4"),
        ("ip6tables", _PRIVATE_V6_CIDRS, "gb_public_tx_v6"),
    ):
        if binary == "ip6tables" and ipv6_disabled:
            continue
        # A partial sum would replace the baseline and turn recovery into
        # an apparent burst equal to an entire address family's counter.
        if not _ensure_chain(binary, iface, cidrs, tag):
            return None
        r = subprocess.run([binary, "-t", "mangle", "-L", _IPTABLES_CHAIN, "-x", "-n", "-v"], capture_output=True, text=True)
        if r.returncode != 0:
            return None
        val = _parse_iptables_counter(r.stdout, tag)
        if val is None:
            return None
        total += val
    return total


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


def _vi_sizes(
    state: dict[str, Any], path: pathlib.Path, min_ts: int, history: pathlib.Path | None,
) -> list[tuple[int, int]]:
    """Keep the version in effect at the retention boundary plus later versions."""
    sizes = dict(state.get("vi_sizes", []))
    if history is not None:
        for stamp, size in json.loads(history.read_text(encoding="utf-8")):
            if int(stamp) < 0 or int(size) <= 0:
                raise ValueError("Invalid CDN size history")
            sizes[int(stamp)] = int(size)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        stamp = int(data.get("updated_at") or 0)
        size = int(data.get("cdn_wire_bytes") or data.get("gz_bytes") or 0)
        if stamp >= 0 and size > 0:
            sizes[stamp] = size
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    keys = sorted(sizes)
    versions = [(k, sizes[k]) for k in keys[max(0, bisect_right(keys, min_ts) - 1):]]
    state["vi_sizes"] = versions
    return versions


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
        "vi_get_302": 0,
        "vi_unpriced": 0,
        "cdn_est_bytes": 0,
        "legacy_task_410": 0,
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


def _ingest_line(
    raw_line: str, hours: dict[str, dict[str, Any]], min_hour_ts: int,
    vi_sizes: list[tuple[int, int]] | None = None,
) -> bool:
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
    if status == 410 and _RE_LEGACY_TASKS.fullmatch(norm_path):
        b["legacy_task_410"] = b.get("legacy_task_410", 0) + 1
    if norm_path == "/verified-imports.json":
        if status == 302:
            b["vi_302"] += 1
            if str(rec.get("method") or "GET").upper() == "GET":
                b["vi_get_302"] = b.get("vi_get_302", 0) + 1
                # Price once at request time. A redirect does not prove a download.
                idx = bisect_right(vi_sizes or [], ts_val, key=lambda pair: pair[0])
                if vi_sizes and idx:
                    b["cdn_est_bytes"] = b.get("cdn_est_bytes", 0) + vi_sizes[idx - 1][1]
                else:
                    b["vi_unpriced"] = b.get("vi_unpriced", 0) + 1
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


def _fingerprint(fh: BinaryIO, offset: int) -> str:
    # A renamed/compressed file has a new path or inode. Check both ends of
    # the consumed prefix before resuming, including when inodes are reused.
    n = min(offset, 4096)
    fh.seek(0)
    head = fh.read(n)
    fh.seek(offset - n)
    tail = fh.read(n)
    if len(tail) != n:
        return ""
    return hashlib.sha256(head + tail).hexdigest()


def _resume(fh: BinaryIO, cursor: dict[str, Any], *, same_inode: bool = False) -> int:
    offset = int(cursor.get("offset", 0))
    if offset <= 0:
        return 0
    fingerprint = cursor.get("fingerprint")
    # A v1 cursor can be upgraded in place while its original inode exists.
    if not fingerprint:
        return offset if same_inode else 0
    return offset if _fingerprint(fh, offset) == fingerprint else 0


def _ingest_files(
    log_dir: pathlib.Path,
    log_glob: str,
    state: dict[str, Any],
    min_hour_ts: int,
    *,
    include_archives: bool = True,
    vi_sizes: list[tuple[int, int]] | None = None,
) -> int:
    if not log_dir.is_dir():
        raise FileNotFoundError(log_dir)
    hours = state.setdefault("hours", {})
    old = state.get("cursors", {})
    pending = list(state.get("rotated", []))
    cursors = {}
    completed = set(state.get("completed_archives", []))
    seen = set()
    lines_read = 0

    def ingest(fh: BinaryIO) -> None:
        nonlocal lines_read
        while raw := fh.readline():
            if not raw.endswith(b"\n"):
                fh.seek(-len(raw), os.SEEK_CUR)
                break
            if _ingest_line(raw.decode("utf-8", "replace"), hours, min_hour_ts, vi_sizes):
                lines_read += 1

    # Always checkpoint uncompressed files first. A rotation racing this
    # pass or a corrupt gzip must abort the tick before either atomic write.
    paths = sorted(p for p in log_dir.glob(log_glob) if p.is_file())
    if not paths and (old or completed):
        raise FileNotFoundError("Traffic logs unavailable, preserving all cursors")
    plain = {p for p in paths if p.suffix != ".gz"}
    resumed = set()
    for path in paths:
        if path.suffix == ".gz":
            continue
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            key = f"{st.st_dev}:{st.st_ino}"
            if key in cursors:
                continue
            cur = old.get(key, {})
            offset = 0
            if st.st_size >= cur.get("offset", 0):
                offset = _resume(fh, cur, same_inode=True)
            if offset:
                resumed.add(key)
            fh.seek(offset)
            ingest(fh)
            end = fh.tell()
            cursors[key] = {
                "path": path.name, "offset": end, "mtime": int(st.st_mtime),
                "fingerprint": _fingerprint(fh, end),
            }

    pending.extend(c for k, c in old.items() if k not in resumed and c.get("offset"))
    pending = [c for c in pending if c["mtime"] >= min_hour_ts - 86400]
    for path in paths:
        if path.suffix != ".gz":
            continue
        st = path.stat()
        sig = f"gz:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"
        legacy = f"{path.name}:{st.st_size}:{int(st.st_mtime)}"
        if sig in completed or sig in seen or legacy in completed or st.st_mtime < min_hour_ts:
            seen.add(sig)
            continue
        if not include_archives or path.with_suffix("") in plain or path.with_suffix("").exists():
            continue  # delaycompress may still be writing the gzip
        with gzip.open(path, "rb") as fh:
            offset = 0
            # Prefer last known name, but allow rename+compression in one tick.
            for cur in sorted(pending, key=lambda c: c["path"] != path.stem):
                offset = _resume(fh, cur)
                if (not cur.get("fingerprint") and cur.get("path") == path.stem
                        and cur.get("mtime") == int(st.st_mtime)):
                    # v1 recorded only the name, offset and mtime. logrotate
                    # preserves the mtime of the closed file on compression.
                    offset = cur["offset"]
                if offset:
                    pending.remove(cur)
                    break
            if fh.seek(offset) != offset:
                raise ValueError(f"Archive shorter than the previous cursor: {path.name}")
            ingest(fh)
            if fh.read(1):
                raise ValueError(f"Incomplete archived log: {path.name}")
        seen.add(sig)

    state.update(cursors=cursors, completed_archives=sorted(seen), rotated=pending[-64:])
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
    elif nic_sample is not None and not public_accounting:
        counter_mode = "proc_net_dev"
        rx_now, tx_now = nic_sample
    else:
        return

    prev = state.get("nic")
    hours = state.setdefault("hours", {})
    if isinstance(prev, dict) and prev.get("iface") == iface and prev.get("mode", "proc_net_dev") == counter_mode:
        prev_tx = int(prev.get("tx_bytes", tx_now))
        prev_rx = int(prev.get("rx_bytes", rx_now))
        prev_ts = int(prev.get("ts", now))
        delta_tx = tx_now - prev_tx
        delta_rx = max(0, rx_now - prev_rx)
        elapsed = now - prev_ts
        # A reset or a long outage establishes a new baseline. Never charge
        # the entire outage to the hour in which collection resumed.
        if 0 < elapsed <= 7200 and delta_tx >= 0:
            start = prev_ts
            while start < now:
                hour_ts = start // 3600 * 3600
                end = min(hour_ts + 3600, now)
                b = _get_hour(hours, hour_ts)
                if b.get("ecs_samples", 0) == 0:
                    b["ecs_mode"] = counter_mode
                elif b.get("ecs_mode") != counter_mode:
                    b["ecs_mode"] = "mixed"
                for key, amount in (("ecs_tx_bytes", delta_tx), ("ecs_rx_bytes", delta_rx)):
                    part = round(amount * (end - prev_ts) / elapsed) - round(amount * (start - prev_ts) / elapsed)
                    b[key] = int(b.get(key) or 0) + part
                b["ecs_samples"] += 1
                b["ecs_seconds"] = b.get("ecs_seconds", 0) + end - start
                start = end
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
            seconds = b.get("ecs_seconds")
            if b.get("ecs_mode") == "mixed" or (seconds is not None and seconds < min(3600, now - h_ts)):
                # A short, busy sample can exceed the entire hour's response
                # bodies. It still does not represent a full hour of coverage.
                billable_b = max(ecs_tx_int, est_from_nginx)
                source = "mixed_partial_nic"
            elif b.get("ecs_mode") == "public_iptables":
                billable_b = ecs_tx_int
                source = "ecs_nic"
            elif ecs_samples < 45 and ecs_tx_int < nginx_b:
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
        cdn_est_bytes = int(b.get("cdn_est_bytes") or 0)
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
            "ecs_mode": b.get("ecs_mode"),
            "ecs_seconds": b.get("ecs_seconds"),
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
            "vi_get_302": b.get("vi_get_302"),
            "vi_unpriced": b.get("vi_unpriced", vi_302),
            "legacy_task_410": b.get("legacy_task_410"),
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
        "verified_imports_gz_bytes": vi_gz_bytes or None,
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
    vi_history: pathlib.Path | None = None,
    rebuild_since: int | None = None,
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
        loaded = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict) or loaded.get("version") != 1 or not isinstance(loaded.get("hours"), dict):
            raise ValueError("Invalid collector state, refusing to discard counters")
        state = loaded

    versions = _vi_sizes(state, vi_state_file, min_hour_ts, vi_history)
    if rebuild_since is None:
        lines_read = _ingest_files(
            log_dir, log_glob, state, min_hour_ts, include_archives=include_archives, vi_sizes=versions,
        )
        _update_nic(state, iface, ts_now, proc_net_dev, public_accounting=public_accounting)
    else:
        if not include_archives or rebuild_since % 3600 or not min_hour_ts <= rebuild_since <= ts_now:
            raise ValueError("Replay needs all archives and a retained UTC epoch hour boundary")
        replay: dict[str, Any] = {"hours": {}}
        lines_read = _ingest_files(log_dir, log_glob, replay, rebuild_since, vi_sizes=versions)
        if not lines_read:
            raise ValueError("No source log records in replay interval")
        for k, original in state["hours"].items():
            if int(k) < rebuild_since:
                replay["hours"][k] = original
                continue
            bucket = _get_hour(replay["hours"], int(k))
            if original.get("requests") and not bucket["requests"]:
                raise ValueError(f"Missing log records for hour {k}")
            bucket.update({key: value for key, value in original.items() if key.startswith("ecs_")})
        # Keep the live counter baseline intact. The next normal tick takes the delta.
        state.update(replay)

    # Prune expired hours and trim high-cardinality maps
    hours = state.setdefault("hours", {})
    for k in list(hours.keys()):
        if int(k) < min_hour_ts:
            del hours[k]
        else:
            _prune_hour(hours[k])

    snapshot = build_snapshot(
        state,
        now=ts_now,
        iface=iface,
        ecs_rate_cny=ecs_rate_cny,
        cdn_rate_cny=cdn_rate_cny,
        tls_overhead=tls_overhead,
        daily_budget_cny=daily_budget_cny,
        reference_balance_cny=reference_balance_cny,
        vi_gz_bytes=versions[-1][1] if versions else 0,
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
    parser.add_argument("--vi-history", type=pathlib.Path, help="JSON pairs of version epoch seconds and CDN wire bytes")
    parser.add_argument("--rebuild-since", type=int, help="Replay logs from an epoch hour on a backed-up state copy")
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
            vi_history=args.vi_history,
            rebuild_since=args.rebuild_since,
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
