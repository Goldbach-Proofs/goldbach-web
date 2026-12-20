#!/opt/goldbach-traffic-archive/.venv/bin/python
"""Sync live Goldbach verified-imports.json (from active.sock) to Aliyun OSS/CDN
and atomically update Nginx 304/302 snippets with an `nginx -t` rollback guard.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows test environments
    fcntl = None  # type: ignore[assignment]

ACTIVE_SOCK = os.environ.get("GOLDBACH_VI_ACTIVE_SOCK", "/opt/goldbach-web-compose/active.sock")
PROD_ENV_PATH = Path(os.environ.get("GOLDBACH_PROD_ENV", "/etc/goldbach-web-compose/prod.env"))
STATE_DIR = Path(os.environ.get("GOLDBACH_VI_STATE_DIR", "/var/lib/goldbach-verified-imports-sync"))
LOCK_FILE = STATE_DIR / "sync.lock"
STATE_FILE = STATE_DIR / "state.json"
SNIPPET_INCLUDE = Path(
    os.environ.get("GOLDBACH_VI_SNIPPET_INCLUDE", "/etc/nginx/snippets/goldbach-verified-imports-cdn.inc")
)
SNIPPET_TARGET = Path(
    os.environ.get("GOLDBACH_VI_SNIPPET_TARGET", "/etc/nginx/snippets/goldbach-verified-imports-cdn-target.inc")
)
OSS_PREFIX = "assets/site/prod/verified-imports/v1"
DEBOUNCE_SECONDS = int(os.environ.get("GOLDBACH_VI_DEBOUNCE_SECONDS", "60"))
MIN_VALID_ENTRIES = int(os.environ.get("GOLDBACH_VI_MIN_ENTRIES", "1000"))

SAFE_ETAG_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
REGION_RE = re.compile(r"oss-([a-z0-9-]+?)(?:-internal)?\.aliyuncs\.com$", re.IGNORECASE)


def log(msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    print(f"[{ts}] goldbach-vi-sync: {msg}", flush=True)


def scrub_proxy_env() -> None:
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(key, None)


def load_env_defaults(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def clean_etag(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("W/") or s.startswith("w/"):
        s = s[2:].strip()
    s = s.strip('"').strip()
    if not s or not SAFE_ETAG_RE.fullmatch(s):
        return None
    return s


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 30.0):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._sock_path)
        self.sock = s


def fetch_upstream(sock_path: str, if_none_match: str | None) -> tuple[int, dict[str, str], bytes]:
    headers = {
        "Host": "www.goldbach.tech",
        "Accept-Encoding": "gzip",
        "User-Agent": "goldbach-verified-imports-sync/1.0",
        "Connection": "close",
    }
    if if_none_match:
        headers["If-None-Match"] = f'"{if_none_match}"'

    last_err: Exception | None = None
    for attempt in range(1, 4):
        conn = UnixHTTPConnection(sock_path, timeout=30.0)
        try:
            conn.request("GET", "/verified-imports.json", headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            if resp.status in (200, 304):
                return resp.status, hdrs, body
            last_err = RuntimeError(f"unexpected upstream status {resp.status}")
        except Exception as exc:
            last_err = exc
        finally:
            conn.close()
        if attempt < 3:
            time.sleep(2.0)
    raise RuntimeError(f"failed to fetch /verified-imports.json from {sock_path}: {last_err}")


def load_state(state_file: Path | None = None) -> dict:
    sf = STATE_FILE if state_file is None else state_file
    if not sf.is_file():
        return {}
    try:
        return json.loads(sf.read_text(encoding="utf-8"))
    except Exception:
        return {}


def atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_name, mode)
        except OSError:
            pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def snippets_valid_for(
    state: dict,
    *,
    snippet_include: Path | None = None,
    snippet_target: Path | None = None,
) -> bool:
    inc_p = SNIPPET_INCLUDE if snippet_include is None else snippet_include
    tgt_p = SNIPPET_TARGET if snippet_target is None else snippet_target
    if not inc_p.is_file() or not tgt_p.is_file():
        return False
    cdn_url = state.get("cdn_url")
    raw_sha = state.get("raw_sha256")
    if not cdn_url or not raw_sha:
        return False
    inc_txt = inc_p.read_text(encoding="utf-8", errors="replace")
    tgt_txt = tgt_p.read_text(encoding="utf-8", errors="replace")
    return "@gb_vi_cdn" in inc_txt and cdn_url in tgt_txt and raw_sha in tgt_txt


def upload_oss_immutable(bucket: str, endpoint: str, key: str, gz_bytes: bytes) -> str:
    import alibabacloud_oss_v2 as oss

    ak = os.environ.get("OSS_ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("OSS_ACCESS_KEY_SECRET", "").strip()
    if not ak or not sk:
        raise RuntimeError("OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET missing in environment")

    m = REGION_RE.search(endpoint)
    region = m.group(1) if m else "cn-beijing"
    cfg = oss.config.load_default()
    cfg.credentials_provider = oss.credentials.StaticCredentialsProvider(ak, sk)
    cfg.region = region
    cfg.endpoint = endpoint
    client = oss.Client(cfg)

    try:
        res = client.put_object(
            oss.PutObjectRequest(
                bucket=bucket,
                key=key,
                body=gz_bytes,
                content_type="application/json; charset=utf-8",
                content_encoding="gzip",
                cache_control="public, max-age=31536000, immutable",
                forbid_overwrite=True,
            )
        )
        return f"uploaded (status={res.status_code})"
    except Exception as exc:
        text = str(exc)
        if "FileAlreadyExists" in text or "StatusCode: 409" in text or "status code: 409" in text.lower():
            return "already_exists (409 immutable)"
        raise


def verify_cdn_readback(cdn_url: str, expected_raw_sha256: str) -> tuple[str, int]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(
                cdn_url,
                headers={
                    "Accept-Encoding": "gzip",
                    "User-Agent": "goldbach-verified-imports-sync/1.0",
                },
            )
            with opener.open(req, timeout=30) as resp:
                status = getattr(resp, "status", resp.getcode())
                ce = (resp.headers.get("Content-Encoding") or "").strip().lower()
                etag_raw = resp.headers.get("ETag")
                wire = resp.read()
            if status != 200:
                raise RuntimeError(f"CDN returned status={status}")
            if ce != "gzip":
                raise RuntimeError(f"CDN Content-Encoding={ce!r}, expected 'gzip'")
            plain = gzip.decompress(wire)
            actual_sha = hashlib.sha256(plain).hexdigest()
            if actual_sha != expected_raw_sha256:
                raise RuntimeError(f"CDN sha256 mismatch: got {actual_sha}, expected {expected_raw_sha256}")
            cdn_etag = clean_etag(etag_raw)
            if not cdn_etag:
                raise RuntimeError(f"CDN returned invalid/missing ETag: {etag_raw!r}")
            return cdn_etag, len(wire)
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(2.0)
    raise RuntimeError(f"CDN verification failed for {cdn_url}: {last_err}")


def render_snippets(
    *,
    cdn_url: str,
    cdn_etag_bare: str,
    raw_sha256: str,
    gz_sha256: str,
    upstream_etag_bare: str | None,
    entries: int,
    updated_iso: str,
) -> tuple[str, str]:
    etag_candidates: list[str] = []
    for cand in (cdn_etag_bare, upstream_etag_bare, raw_sha256, gz_sha256):
        if cand and SAFE_ETAG_RE.fullmatch(cand) and cand not in etag_candidates:
            etag_candidates.append(cand)
    pattern = "|".join(re.escape(c) for c in etag_candidates)

    inc_content = (
        "# Managed by /usr/local/sbin/goldbach-sync-verified-imports.py (ops/sync_verified_imports_cdn.py)\n"
        f"# raw_sha256={raw_sha256} entries={entries} updated_at={updated_iso}\n"
        "# Emergency rollback: stop goldbach-verified-imports-sync.{path,timer}, truncate this file, reload nginx.\n"
        "try_files /__goldbach_vi_cdn_never_exists__ @gb_vi_cdn;\n"
    )
    tgt_content = (
        "# Managed by /usr/local/sbin/goldbach-sync-verified-imports.py (ops/sync_verified_imports_cdn.py)\n"
        f"# raw_sha256={raw_sha256} cdn_etag={cdn_etag_bare} entries={entries} updated_at={updated_iso}\n"
        "location @gb_vi_cdn {\n"
        f"    if ($http_if_none_match ~* '(^|,)\\s*(W/)?\"({pattern})\"\\s*(,|$)') {{\n"
        f"        add_header ETag '\"{cdn_etag_bare}\"' always;\n"
        "        add_header Cache-Control \"no-cache\" always;\n"
        "        add_header Vary \"Accept-Encoding\" always;\n"
        "        add_header X-Goldbach-VI-Origin \"edge-304\" always;\n"
        "        return 304;\n"
        "    }\n"
        "    add_header Cache-Control \"no-cache\" always;\n"
        "    add_header Vary \"Accept-Encoding\" always;\n"
        "    add_header X-Goldbach-VI-Origin \"cdn-redirect\" always;\n"
        f"    return 302 {cdn_url};\n"
        "}\n"
    )
    return inc_content, tgt_content


def run_cmd(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc.returncode, proc.stdout.strip()


def update_snippets_and_reload(
    inc_content: str,
    tgt_content: str,
    *,
    no_reload: bool,
    snippet_include: Path | None = None,
    snippet_target: Path | None = None,
) -> None:
    inc_p = SNIPPET_INCLUDE if snippet_include is None else snippet_include
    tgt_p = SNIPPET_TARGET if snippet_target is None else snippet_target
    prev_inc = inc_p.read_text(encoding="utf-8") if inc_p.is_file() else None
    prev_tgt = tgt_p.read_text(encoding="utf-8") if tgt_p.is_file() else None

    def rollback() -> None:
        if prev_inc is None:
            inc_p.unlink(missing_ok=True)
        else:
            atomic_write_text(inc_p, prev_inc, 0o644)
        if prev_tgt is None:
            tgt_p.unlink(missing_ok=True)
        else:
            atomic_write_text(tgt_p, prev_tgt, 0o644)

    atomic_write_text(inc_p, inc_content, 0o644)
    atomic_write_text(tgt_p, tgt_content, 0o644)

    if no_reload:
        log("wrote Nginx snippets (--no-reload requested)")
        return

    rc, out = run_cmd(["nginx", "-t"])
    if rc != 0:
        rollback()
        raise RuntimeError(f"nginx -t failed (rolled back snippets): {out}")

    rc, out = run_cmd(["systemctl", "reload", "nginx"])
    if rc != 0:
        rollback()
        raise RuntimeError(f"systemctl reload nginx failed (rolled back snippets): {out}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync Goldbach verified-imports.json to OSS/CDN")
    parser.add_argument("--force", action="store_true", help="Ignore state cache and debounce")
    parser.add_argument("--no-reload", action="store_true", help="Write snippets without nginx -t/reload")
    args = parser.parse_args(argv)

    load_env_defaults(PROD_ENV_PATH)
    scrub_proxy_env()

    bucket = os.environ.get("GOLDBACH_OSS_BUCKET", "goldbach-web").strip()
    endpoint = os.environ.get("GOLDBACH_OSS_ENDPOINT", "oss-cn-beijing.aliyuncs.com").strip()
    cdn_base = os.environ.get("GOLDBACH_CDN_BASE_URL", "https://static.goldbach.tech").strip().rstrip("/")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        state = load_state()
        snippets_ok = snippets_valid_for(state)
        cond_etag = None
        if not args.force and snippets_ok and state.get("upstream_etag_bare"):
            cond_etag = str(state["upstream_etag_bare"])

        status, hdrs, body = fetch_upstream(ACTIVE_SOCK, cond_etag)
        if status == 304:
            log(f"unchanged (upstream 304, etag={cond_etag}, raw_sha256={state.get('raw_sha256', '')[:12]})")
            return 0

        ce = (hdrs.get("content-encoding") or "").strip().lower()
        if ce == "gzip":
            gz_bytes = body
            raw_bytes = gzip.decompress(gz_bytes)
        else:
            raw_bytes = body
            gz_bytes = gzip.compress(raw_bytes, compresslevel=6, mtime=0)

        parsed = json.loads(raw_bytes)
        if not isinstance(parsed, dict) or len(parsed) < MIN_VALID_ENTRIES:
            raise RuntimeError(
                f"invalid verified-imports payload: type={type(parsed).__name__}, "
                f"len={len(parsed) if isinstance(parsed, dict) else 'n/a'} < {MIN_VALID_ENTRIES}"
            )

        entries = len(parsed)
        raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        gz_sha256 = hashlib.sha256(gz_bytes).hexdigest()
        upstream_etag_bare = clean_etag(hdrs.get("etag")) or gz_sha256

        if (
            not args.force
            and snippets_ok
            and state.get("raw_sha256") == raw_sha256
            and state.get("upstream_etag_bare") == upstream_etag_bare
        ):
            log(f"unchanged (sha match {raw_sha256[:12]}, entries={entries})")
            return 0

        now = time.time()
        last_updated = float(state.get("updated_at") or 0.0)
        if not args.force and snippets_ok and last_updated > 0 and (now - last_updated) < DEBOUNCE_SECONDS:
            age = int(now - last_updated)
            log(
                f"debounced (age={age}s < {DEBOUNCE_SECONDS}s, new_sha={raw_sha256[:12]}, "
                f"entries={entries}); deferring to timer"
            )
            return 0

        oss_key = f"{OSS_PREFIX}/{raw_sha256}.json"
        cdn_url = f"{cdn_base}/{oss_key}"

        upload_status = upload_oss_immutable(bucket, endpoint, oss_key, gz_bytes)
        cdn_etag_bare, cdn_wire_bytes = verify_cdn_readback(cdn_url, raw_sha256)

        updated_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
        inc_content, tgt_content = render_snippets(
            cdn_url=cdn_url,
            cdn_etag_bare=cdn_etag_bare,
            raw_sha256=raw_sha256,
            gz_sha256=gz_sha256,
            upstream_etag_bare=upstream_etag_bare,
            entries=entries,
            updated_iso=updated_iso,
        )
        update_snippets_and_reload(inc_content, tgt_content, no_reload=args.no_reload)

        new_state = {
            "raw_sha256": raw_sha256,
            "gz_sha256": gz_sha256,
            "upstream_etag_bare": upstream_etag_bare,
            "cdn_etag_bare": cdn_etag_bare,
            "cdn_url": cdn_url,
            "oss_key": oss_key,
            "entries": entries,
            "raw_bytes": len(raw_bytes),
            "gz_bytes": len(gz_bytes),
            "cdn_wire_bytes": cdn_wire_bytes,
            "updated_at": now,
            "updated_at_iso": updated_iso,
        }
        atomic_write_text(STATE_FILE, json.dumps(new_state, indent=2, sort_keys=True) + "\n", 0o640)
        log(
            f"synced ok: entries={entries} raw={len(raw_bytes)}B gz={len(gz_bytes)}B "
            f"oss={upload_status} cdn_etag={cdn_etag_bare} raw_sha={raw_sha256[:12]} url={cdn_url}"
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)
