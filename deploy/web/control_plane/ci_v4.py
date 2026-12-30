"""CI v4 push dispatch client, webhook HMAC verifier, and background push dispatcher.

Architecture:
- CI v4 is the sole active verification backend (`DEFAULT_CI_DISPATCH_MODE = "v4"`).
- All new jobs are stamped `ci_backend='v4'` and pushed asynchronously to CI v4
  Master (`POST /ci/v4/jobs`). Historical `ci_backend='v3'` rows remain preserved
  read-only in SQLite for analytics.
- Results and GitHub archive notifications return asynchronously via HMAC-SHA256 signed
  webhooks (`POST /api/v1/ci-v4/events` and `POST /api/v1/ci-v4/archived`).
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from . import policy
from .. import http_pool

LOG = logging.getLogger("goldbach.control_plane.ci_v4")

# CI v4 is the sole runtime verification backend.
DEFAULT_CI_DISPATCH_MODE: Literal["v4"] = "v4"

DEFAULT_CI_V4_URL = "http://127.0.0.1:8780"
WEBHOOK_MAX_SKEW_S = 300
DEFAULT_LOG_TAIL_BYTES = 32768
DEFAULT_RECONCILE_INTERVAL_S = 60.0
DEFAULT_RECONCILE_STALE_AFTER_S = 180
DEFAULT_RECONCILE_MISSING_AFTER_S = 7200
DEFAULT_RECONCILE_BATCH_LIMIT = 32
DEFAULT_SUBMISSION_GC_INTERVAL_S = 1800.0
DEFAULT_SUBMISSION_GC_BATCH_LIMIT = 500
_LOG_TIMEOUT_S = 0.75
_LOG_CONCURRENCY = 4
_BUNDLE_SUBMIT_TIMEOUT_S = 300.0
_PROGRESS_ORDER = {
    "queued": 0, "running": 0, "fetching_bundle": 1, "fetching_cache": 2,
    "compiling_deps": 3, "compiling": 4, "compiled": 5, "replaying": 6,
    "checking_statement": 3,
}
_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"<>?]+)\?[^\s'\"<>]+")


def progress_regresses(current: str, incoming: str) -> bool:
    """Compare known phases within one CI lease. New phase names stay forward compatible."""
    return (current in _PROGRESS_ORDER and incoming in _PROGRESS_ORDER
            and _PROGRESS_ORDER[incoming] < _PROGRESS_ORDER[current])


def sanitize_ci_log(text: str) -> str:
    """Redact URL query strings (e.g., presigned OSS tokens in unexpected fatal errors)."""
    if not text:
        return ""
    return _URL_QUERY_RE.sub(r"\1?<redacted>", text)


def get_ci_v4_url() -> str:
    raw = (os.environ.get("GOLDBACH_CI_V4_URL") or "").strip()
    return (raw or DEFAULT_CI_V4_URL).rstrip("/")


def get_ci_v4_token() -> str:
    env_tok = (os.environ.get("GOLDBACH_CI_V4_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    creds_dir = (os.environ.get("CREDENTIALS_DIRECTORY") or "").strip()
    if creds_dir:
        cand = Path(creds_dir) / "ci-v4-token"
        try:
            if cand.is_file():
                return cand.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return ""


def get_ci_v4_callback_base(public_origin: str = "") -> str:
    explicit = (os.environ.get("GOLDBACH_CI_V4_CALLBACK_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    origin = (public_origin or os.environ.get("PUBLIC_ORIGIN") or "").strip().rstrip("/")
    if origin.startswith(("http://", "https://")):
        return f"{origin}/api/v1/ci-v4"
    return ""


def effective_ci_dispatch_mode() -> Literal["v4"]:
    """Return active dispatch backend (always 'v4'; legacy CI v3 runtime is retired)."""
    return "v4"


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def get_ci_v4_reconcile_interval_s() -> float:
    return max(0.0, _env_float("GOLDBACH_CI_V4_RECONCILE_INTERVAL_SECONDS", DEFAULT_RECONCILE_INTERVAL_S))


def get_ci_v4_reconcile_stale_after_s() -> int:
    return _env_int("GOLDBACH_CI_V4_RECONCILE_STALE_AFTER_SECONDS", DEFAULT_RECONCILE_STALE_AFTER_S, minimum=60)


def get_ci_v4_reconcile_missing_after_s() -> int:
    return _env_int("GOLDBACH_CI_V4_RECONCILE_MISSING_AFTER_SECONDS", DEFAULT_RECONCILE_MISSING_AFTER_S, minimum=300)


def get_ci_v4_submission_gc_interval_s() -> float:
    return max(0.0, _env_float("GOLDBACH_SUBMISSION_GC_INTERVAL_SECONDS", DEFAULT_SUBMISSION_GC_INTERVAL_S))


def _is_ci_v4_job_not_found(exc: "CiV4HttpError") -> bool:
    if exc.status != 404:
        return False
    body = exc.body
    if isinstance(body, dict):
        if body.get("code") == "job_not_found":
            return True
        detail = body.get("detail")
        if isinstance(detail, dict) and detail.get("code") == "job_not_found":
            return True
    return False


def sign_ci_v4_webhook(secret: str, raw_body: bytes, *, timestamp: int | None = None) -> tuple[str, str]:
    """Compute (X-Goldbach-CI-Timestamp, X-Goldbach-CI-Signature) headers for tests/client calls."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    msg = f"{ts}.".encode("ascii") + raw_body
    mac = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return str(ts), f"sha256={mac}"


def verify_ci_v4_webhook(
    secret: str,
    timestamp_header: str,
    signature_header: str,
    raw_body: bytes,
    *,
    max_skew_s: int = WEBHOOK_MAX_SKEW_S,
    now: int | None = None,
) -> bool:
    if not secret:
        return False
    try:
        ts = int((timestamp_header or "").strip())
    except (TypeError, ValueError):
        return False
    cur = int(time.time()) if now is None else int(now)
    if abs(cur - ts) > max_skew_s:
        return False
    sig = (signature_header or "").strip()
    if not sig.startswith("sha256="):
        return False
    msg = f"{ts}.".encode("ascii") + raw_body
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def _tar_info(relpath: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=relpath)
    info.size = size
    info.mtime = 0
    info.mode = 0o644
    return info


def _file_size(data: bytes | Path) -> int:
    return data.stat().st_size if isinstance(data, Path) else len(data)


def submission_tar_size(files: dict[str, bytes | Path]) -> int:
    """Size of the uncompressed tar, including PAX headers and record padding."""
    block = tarfile.BLOCKSIZE
    size = 2 * block  # End-of-archive blocks.
    for relpath, data in files.items():
        file_size = _file_size(data)
        size += len(_tar_info(relpath, file_size).tobuf())
        size += (file_size + block - 1) // block * block
    record = tarfile.RECORDSIZE
    return (size + record - 1) // record * record


class SubmissionArchiveTooLarge(ValueError):
    pass


class _CountingWriter:
    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.bytes_written = 0

    def write(self, data: bytes) -> int:
        new_total = self.bytes_written + len(data)
        if new_total > self.max_bytes:
            raise SubmissionArchiveTooLarge(
                f"compressed submission archive exceeds {self.max_bytes} bytes"
            )
        self.bytes_written = new_total
        return len(data)

    def flush(self) -> None:
        return None


def _write_tar_gz(files: dict[str, bytes | Path], sink, *, compresslevel: int) -> None:
    # The stream mode feeds large Path-backed attachments to gzip in bounded chunks.
    with gzip.GzipFile(filename="", mode="wb", fileobj=sink, mtime=0, compresslevel=compresslevel) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as tf:
            for relpath in sorted(files):
                data = files[relpath]
                size = _file_size(data)
                if isinstance(data, Path):
                    with data.open("rb") as source:
                        tf.addfile(_tar_info(relpath, size), source)
                else:
                    tf.addfile(_tar_info(relpath, size), io.BytesIO(data))


def submission_tar_gz_size(files: dict[str, bytes | Path], *, max_bytes: int) -> int:
    """Compress deterministically without retaining the archive, stopping at the cap."""
    sink = _CountingWriter(max_bytes)
    try:
        _write_tar_gz(files, sink, compresslevel=9)
    except SubmissionArchiveTooLarge:
        raise
    return sink.bytes_written


def build_tar_gz(
    files: dict[str, bytes | Path], *, max_bytes: int = 100 * 1024 * 1024,
) -> tuple[bytes, str]:
    """Pack submission files as deterministic gzip-9 tar, enforcing the CI archive cap."""
    buf = io.BytesIO()
    class _BoundedBuffer:
        def write(self, data: bytes) -> int:
            if buf.tell() + len(data) > max_bytes:
                raise SubmissionArchiveTooLarge(
                    f"compressed submission archive exceeds {max_bytes} bytes"
                )
            return buf.write(data)

        def flush(self) -> None:
            return None

    _write_tar_gz(files, _BoundedBuffer(), compresslevel=9)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _encode_multipart(
    fields: dict[str, str],
    files: dict[str, tuple[str, bytes, str]],
) -> tuple[bytes, str]:
    boundary = f"----GoldbachCIv4Boundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    for name, (filename, content, content_type) in files.items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii")
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _read_response_body(response, log_limit: int | None, deadline: float) -> bytes:
    if log_limit is None:
        return response.read()
    # A socket timeout can restart for every read. Check the budget between
    # log fragments and allow for JSON escaping plus the response metadata.
    body = bytearray()
    while time.monotonic() < deadline:
        chunk = response.read1(65536)
        if not chunk:
            return bytes(body)
        body.extend(chunk)
        if len(body) > 6 * log_limit + 4096:
            raise ValueError("Oversized CI log response")
    raise TimeoutError("CI log read budget exhausted")


class CiV4HttpError(Exception):
    def __init__(self, status: int, body: dict[str, Any] | str):
        self.status = status
        self.body = body
        super().__init__(f"CI v4 HTTP {status}: {body}")


class CiV4Client:
    """Zero-dependency HTTP client for Goldbach CI v4 Master (/ci/v4/*)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout_s: float = 20.0,
    ):
        self._base_url_override = base_url
        self._token_override = token
        self.timeout_s = timeout_s
        self._log_slots = threading.BoundedSemaphore(_LOG_CONCURRENCY)

    @property
    def base_url(self) -> str:
        return (self._base_url_override if self._base_url_override is not None else get_ci_v4_url()).rstrip("/")

    @property
    def token(self) -> str:
        return self._token_override if self._token_override is not None else get_ci_v4_token()

    def _open(
        self, req: urllib.request.Request, *, timeout_s: float | None = None, log_limit: int | None = None
    ) -> tuple[int, dict[str, Any]]:
        eff_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + eff_timeout if log_limit is not None else 0
        handlers = (http_pool.PooledHTTPHandler(), http_pool.PooledHTTPSHandler())
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)
            if _is_loopback_url(req.full_url)
            else urllib.request.build_opener(*handlers)
        )
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                raw = _read_response_body(resp, log_limit, deadline)
                data = json.loads(raw.decode("utf-8")) if raw else {}
                return int(resp.status), data if isinstance(data, dict) else {"raw": data}
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                with exc:
                    raw = _read_response_body(exc, log_limit, deadline)
            except Exception:
                pass
            parsed: dict[str, Any] | str
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                parsed = raw.decode("utf-8", errors="replace")[:2000]
            raise CiV4HttpError(int(exc.code), parsed) from exc

    def _verification_capabilities(self, submitter: str) -> dict[str, Any]:
        tok = self.token
        if not tok:
            return {}
        query = urllib.parse.urlencode({"submitter": submitter})
        req = urllib.request.Request(
            f"{self.base_url}/ci/v4/capabilities?{query}",
            headers={"Authorization": f"Bearer {tok}", "Accept": "application/json", "Cache-Control": "no-cache"},
        )
        try:
            status, data = self._open(req, timeout_s=2.5)
        except (CiV4HttpError, OSError, ValueError):
            return {}
        return data if status == 200 else {}

    def supports_verification_extension(self, submitter: str) -> bool:
        from ..desk.wallet import VERIFICATION_EXTENSION_SECONDS

        seconds = self._verification_capabilities(submitter).get("verification_extension_seconds")
        return type(seconds) is int and seconds == VERIFICATION_EXTENSION_SECONDS

    def supports_verification_priority(self, submitter: str) -> bool:
        return self._verification_capabilities(submitter).get("verification_priority") is True

    def submit_job(self, meta: dict[str, Any], bundle_tar_gz: bytes | None = None) -> tuple[int, dict[str, Any]]:
        tok = self.token
        if not tok:
            raise RuntimeError("GOLDBACH_CI_V4_TOKEN is not configured")
        verification = meta.get("verification")
        if verification:
            req = urllib.request.Request(
                f"{self.base_url}/ci/v4/verification-policy",
                headers={"Authorization": f"Bearer {tok}", "Accept": "application/json", "Cache-Control": "no-cache"},
            )
            status, capabilities = self._open(req, timeout_s=3)
            identity = verification.get("baseline_id")
            if status != 200 or not set(verification["flags"]).issubset(capabilities.get("flags", [])):
                raise RuntimeError("CI v4 does not confirm the requested proof flags")
            if identity and identity not in capabilities.get("baseline_ids", []):
                raise RuntimeError("CI v4 does not confirm the requested baseline")
        files: dict[str, tuple[str, bytes, str]] = {}
        if bundle_tar_gz is not None:
            files["bundle"] = ("bundle.tar.gz", bundle_tar_gz, "application/gzip")
        body, content_type = _encode_multipart(
            {"meta": json.dumps(meta, ensure_ascii=False, separators=(",", ":"))},
            files,
        )
        req = urllib.request.Request(
            f"{self.base_url}/ci/v4/jobs",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": content_type,
                "Accept": "application/json",
                "User-Agent": "goldbach-web-ci-v4-bridge/1.0",
            },
        )
        return self._open(
            req, timeout_s=max(self.timeout_s, _BUNDLE_SUBMIT_TIMEOUT_S) if bundle_tar_gz is not None else None,
        )

    def cancel_job(self, job_id: str, reason: str = "cancelled") -> tuple[int, dict[str, Any]]:
        tok = self.token
        if not tok:
            raise RuntimeError("GOLDBACH_CI_V4_TOKEN is not configured")
        body = json.dumps({"reason": reason}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/ci/v4/jobs/{urllib.parse.quote(job_id, safe='')}/cancel",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "goldbach-web-ci-v4-bridge/1.0",
            },
        )
        return self._open(req)

    def get_job(self, job_id: str, *, timeout_s: float = 10.0) -> tuple[int, dict[str, Any]]:
        tok = self.token
        if not tok:
            raise RuntimeError("GOLDBACH_CI_V4_TOKEN is not configured")
        req = urllib.request.Request(
            f"{self.base_url}/ci/v4/jobs/{urllib.parse.quote(job_id, safe='')}",
            method="GET",
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json",
                "User-Agent": "goldbach-web-ci-v4-bridge/1.0",
            },
        )
        return self._open(req, timeout_s=timeout_s)

    def get_job_log(
        self,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_LOG_TAIL_BYTES,
        timeout_s: float = _LOG_TIMEOUT_S,
    ) -> tuple[int, dict[str, Any]]:
        tok = self.token
        if not tok:
            raise RuntimeError("GOLDBACH_CI_V4_TOKEN is not configured")
        limit = max(1, min(524_288, int(limit)))
        qs = urllib.parse.urlencode({"offset": max(0, int(offset)), "limit": limit})
        req = urllib.request.Request(
            f"{self.base_url}/ci/v4/jobs/{urllib.parse.quote(job_id, safe='')}/log?{qs}",
            method="GET",
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json",
                "User-Agent": "goldbach-web-ci-v4-bridge/1.0",
            },
        )
        return self._open(req, timeout_s=timeout_s, log_limit=limit)

    def _log_part_with_status(
        self, job_id: str, offset: int, limit: int, deadline: float
    ) -> tuple[str, tuple[int, str] | None]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "error", None
        try:
            status, data = self.get_job_log(job_id, offset=offset, limit=limit, timeout_s=remaining)
            if status != 200 or data.get("job_id", job_id) != job_id:
                return "error", None
            total = data.get("total_bytes", 0)
            content = data.get("content")
            if type(total) is not int or total < 0 or not isinstance(content, str) or len(content) > limit:
                return "error", None
            content.encode("utf-8")  # Reject invalid Unicode before serializing the status response.
            return "ok", (total, content)
        except CiV4HttpError as exc:
            LOG.debug("CI v4 log fetch skipped for %s: HTTP %d", job_id, exc.status)
            if exc.status == 404:
                return "empty", None
            return "error", None
        except Exception as exc:
            LOG.debug("CI v4 log fetch skipped for %s: %s", job_id, type(exc).__name__)
            return "error", None

    def _log_part(self, job_id: str, offset: int, limit: int, deadline: float) -> tuple[int, str] | None:
        return self._log_part_with_status(job_id, offset, limit, deadline)[1]

    def fetch_job_log_tail_with_status(
        self,
        job_id: str,
        *,
        max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
        timeout_s: float = _LOG_TIMEOUT_S,
    ) -> tuple[str, dict[str, Any] | None]:
        """Best-effort fetch of the last `max_bytes` of a CI v4 job log with outcome status."""
        if not job_id:
            return "unconfigured", None
        if not self._log_slots.acquire(blocking=False):
            return "busy", None
        try:
            deadline = time.monotonic() + min(timeout_s, _LOG_TIMEOUT_S)
            if not self.token:
                return "unconfigured", None
            cap = max(1024, min(131_072, int(max_bytes)))
            first_status, first = self._log_part_with_status(job_id, 0, cap, deadline)
            if first is None:
                return first_status, None
            total_bytes, content = first
            truncated = total_bytes > cap
            if truncated:
                _, tail = self._log_part_with_status(job_id, total_bytes - cap, cap, deadline)
                if tail and tail[1]:
                    total_bytes = max(total_bytes, tail[0])
                    content = tail[1].split("\n", 1)[-1]
        finally:
            self._log_slots.release()
        cleaned = sanitize_ci_log(content)
        if not cleaned and total_bytes <= 0:
            return "empty", None
        return "ok", {
            "ci_log": cleaned,
            "ci_log_bytes": total_bytes or len(cleaned.encode("utf-8")),
            "ci_log_truncated": truncated,
        }

    def fetch_job_log_tail(
        self,
        job_id: str,
        *,
        max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
        timeout_s: float = _LOG_TIMEOUT_S,
    ) -> dict[str, Any] | None:
        """Best-effort fetch of the last `max_bytes` of a CI v4 job log for status responses."""
        return self.fetch_job_log_tail_with_status(job_id, max_bytes=max_bytes, timeout_s=timeout_s)[1]


ASSEMBLY_UNMERGED_DEP_MARKER = "is not merged in main branch"
ASSEMBLY_UNMERGED_MAX_RETRIES = 120


def _is_assembly_unmerged_dep_rejection(diag: str) -> bool:
    """Return True when CI v4 422 rejected an assembly solely because a premise is still pending Merge Train."""
    return ASSEMBLY_UNMERGED_DEP_MARKER in (diag or "").lower()


def _format_ci_v4_rejection(err_body: dict[str, Any] | str) -> str:
    if isinstance(err_body, str):
        return err_body[:4000]
    msg = str(err_body.get("message") or err_body.get("code") or "rejected by CI v4 preflight")
    details = err_body.get("details")
    if isinstance(details, list) and details:
        parts = []
        for item in details[:10]:
            if isinstance(item, dict):
                f = item.get("file") or ""
                m = item.get("message") or item.get("code") or ""
                parts.append(f"{f}: {m}" if f else str(m))
            else:
                parts.append(str(item))
        if parts:
            return f"{msg}: {'; '.join(parts)}"[:4000]
    return msg[:4000]


def _iso_utc(ts: int | float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


class CiV4Dispatcher:
    """Background daemon that reliably pushes `ci_backend='v4'` jobs to CI v4 Master."""

    DEFAULT_CANCEL_RETRY_DELAYS: tuple[float, ...] = (0.0, 2.0, 5.0, 15.0, 30.0, 60.0)

    def __init__(
        self,
        store: Any,
        *,
        public_origin: str = "",
        client: CiV4Client | None = None,
        on_job_rejected: Callable[[str, dict[str, Any]], None] | None = None,
        on_event_applied: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        on_archived_applied: Callable[[dict[str, Any]], None] | None = None,
        poll_interval_s: float = 5.0,
        cancel_retry_delays: tuple[float, ...] = DEFAULT_CANCEL_RETRY_DELAYS,
        reconcile_interval_s: float | None = None,
        reconcile_stale_after_s: int | None = None,
        reconcile_missing_after_s: int | None = None,
        submission_gc_interval_s: float | None = None,
    ):
        self.store = store
        self.public_origin = public_origin
        self.client = client or CiV4Client()
        self.on_job_rejected = on_job_rejected
        self.on_event_applied = on_event_applied
        self.on_archived_applied = on_archived_applied
        self.poll_interval_s = poll_interval_s
        self.cancel_retry_delays = tuple(float(d) for d in cancel_retry_delays) or (0.0,)
        self.reconcile_interval_s = (
            max(0.0, float(reconcile_interval_s))
            if reconcile_interval_s is not None
            else get_ci_v4_reconcile_interval_s()
        )
        self.reconcile_stale_after_s = (
            max(1, int(reconcile_stale_after_s))
            if reconcile_stale_after_s is not None
            else get_ci_v4_reconcile_stale_after_s()
        )
        self.reconcile_missing_after_s = (
            max(1, int(reconcile_missing_after_s))
            if reconcile_missing_after_s is not None
            else get_ci_v4_reconcile_missing_after_s()
        )
        self.submission_gc_interval_s = (
            max(0.0, float(submission_gc_interval_s))
            if submission_gc_interval_s is not None
            else get_ci_v4_submission_gc_interval_s()
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._cancel_lock = threading.Lock()
        self._inflight_cancels: set[str] = set()
        self._gc_lock = threading.Lock()
        self._gc_running = False
        self._gc_thread: threading.Thread | None = None
        self._reconcile_lock = threading.Lock()
        self._reconcile_running = False
        self._reconcile_thread: threading.Thread | None = None
        self._reconcile_cooldown: dict[str, float] = {}
        self._next_reconcile_at = (
            time.monotonic() + min(15.0, self.reconcile_interval_s)
            if self.reconcile_interval_s > 0
            else float("inf")
        )
        self._next_submission_gc_at = (
            time.monotonic() + min(120.0, self.submission_gc_interval_s)
            if self.submission_gc_interval_s > 0
            else float("inf")
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="ci-v4-dispatcher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float | None = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        with self._gc_lock:
            gc_thread = self._gc_thread
        if gc_thread is not None and gc_thread.is_alive() and gc_thread is not threading.current_thread():
            gc_thread.join(timeout=timeout)
        with self._reconcile_lock:
            reconcile_thread = self._reconcile_thread
        if (reconcile_thread is not None and reconcile_thread.is_alive()
                and reconcile_thread is not threading.current_thread()):
            reconcile_thread.join(timeout=timeout)

    def wake(self) -> None:
        self._wake.set()

    def cancel_remote_async(self, job_id: str, reason: str = "cancelled") -> None:
        if not self.client.token or not job_id:
            return
        with self._cancel_lock:
            if job_id in self._inflight_cancels:
                return
            self._inflight_cancels.add(job_id)

        def _do_cancel() -> None:
            try:
                delays = self.cancel_retry_delays
                for attempt, delay in enumerate(delays, start=1):
                    if delay > 0 and self._stop.wait(timeout=delay):
                        return
                    try:
                        self.client.cancel_job(job_id, reason=reason)
                        if attempt > 1:
                            LOG.info("CI v4 remote cancel succeeded for %s on retry #%d", job_id, attempt)
                        return
                    except CiV4HttpError as exc:
                        if exc.status == 404:
                            return
                        if 400 <= exc.status < 500 and exc.status != 429:
                            LOG.warning("CI v4 remote cancel rejected for %s (HTTP %d): %s", job_id, exc.status, exc.body)
                            return
                        if attempt < len(delays):
                            LOG.warning(
                                "CI v4 remote cancel transient HTTP %d for %s (attempt %d/%d); retrying in %.0fs",
                                exc.status,
                                job_id,
                                attempt,
                                len(delays),
                                delays[attempt],
                            )
                        else:
                            LOG.warning("CI v4 remote cancel failed for %s after %d attempts: %s", job_id, attempt, exc)
                    except Exception as exc:
                        if attempt < len(delays):
                            LOG.warning(
                                "CI v4 remote cancel failed for %s (attempt %d/%d): %s; retrying in %.0fs",
                                job_id,
                                attempt,
                                len(delays),
                                exc,
                                delays[attempt],
                            )
                        else:
                            LOG.warning("CI v4 remote cancel failed for %s after %d attempts: %s", job_id, attempt, exc)
            finally:
                with self._cancel_lock:
                    self._inflight_cancels.discard(job_id)

        threading.Thread(target=_do_cancel, name=f"ci-v4-cancel-{job_id[:12]}", daemon=True).start()

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            # A wake before the scan is covered by it. Leave any wakes that
            # arrive during a scan or a slow HTTP request for the next pass.
            self._wake.clear()
            try:
                self.dispatch_pending_once()
            except Exception:
                LOG.exception("CI v4 dispatcher loop error")
            if (
                not self._stop.is_set()
                and self.reconcile_interval_s > 0
                and time.monotonic() >= self._next_reconcile_at
            ):
                self._start_reconcile_async()
            if (
                not self._stop.is_set()
                and self.submission_gc_interval_s > 0
                and time.monotonic() >= self._next_submission_gc_at
            ):
                self._start_submission_gc_async()
            if not self._stop.is_set():
                self._wake.wait(timeout=self.poll_interval_s)

    def _start_reconcile_async(self) -> None:
        """Poll stale CI jobs on their own thread so reconciliation cannot stall dispatch."""
        def _do_reconcile() -> None:
            next_delay = self.reconcile_interval_s
            try:
                stats = self.reconcile_stale_once()
                if stats.get("reconciled", 0) > 0 or stats.get("checked", 0) >= DEFAULT_RECONCILE_BATCH_LIMIT:
                    next_delay = min(5.0, self.reconcile_interval_s)
            except Exception:
                LOG.exception("CI v4 stale-job reconciler error")
            finally:
                with self._reconcile_lock:
                    self._reconcile_running = False
                    if self._reconcile_thread is threading.current_thread():
                        self._reconcile_thread = None
                    if self.reconcile_interval_s > 0 and not self._stop.is_set():
                        self._next_reconcile_at = time.monotonic() + next_delay

        with self._reconcile_lock:
            if self._stop.is_set() or self._reconcile_running:
                return
            prev_next = self._next_reconcile_at
            self._reconcile_running = True
            self._next_reconcile_at = float("inf")
            reconcile_thread = threading.Thread(target=_do_reconcile, name="ci-v4-reconciler", daemon=True)
            self._reconcile_thread = reconcile_thread
        try:
            reconcile_thread.start()
        except BaseException:
            with self._reconcile_lock:
                self._reconcile_running = False
                if self._reconcile_thread is reconcile_thread:
                    self._reconcile_thread = None
                self._next_reconcile_at = prev_next
            raise

    def _start_submission_gc_async(self) -> None:
        """Run filesystem submission GC in a separate daemon thread so it never stalls CI dispatch."""
        def _do_gc() -> None:
            next_delay = self.submission_gc_interval_s
            try:
                gc_stats = self.run_submission_gc_once()
                if gc_stats.get("dirs_removed", 0) >= DEFAULT_SUBMISSION_GC_BATCH_LIMIT:
                    next_delay = min(30.0, self.submission_gc_interval_s)
            except Exception:
                LOG.exception("Control-plane submission GC error")
            finally:
                with self._gc_lock:
                    self._gc_running = False
                    if self._gc_thread is threading.current_thread():
                        self._gc_thread = None
                    if self.submission_gc_interval_s > 0 and not self._stop.is_set():
                        self._next_submission_gc_at = time.monotonic() + next_delay

        with self._gc_lock:
            if self._stop.is_set() or self._gc_running:
                return
            prev_next_gc = self._next_submission_gc_at
            self._gc_running = True
            self._next_submission_gc_at = float("inf")
            gc_thread = threading.Thread(target=_do_gc, name="control-plane-submission-gc", daemon=True)
            self._gc_thread = gc_thread
        try:
            gc_thread.start()
        except BaseException:
            with self._gc_lock:
                self._gc_running = False
                if self._gc_thread is gc_thread:
                    self._gc_thread = None
                self._next_submission_gc_at = prev_next_gc
            raise

    def run_submission_gc_once(self, *, limit: int = DEFAULT_SUBMISSION_GC_BATCH_LIMIT) -> dict[str, int]:
        """Reclaim disk space from terminal failed submission directories and leftover precompiled artifacts."""
        if self._stop.is_set() or not hasattr(self.store, "prune_terminal_submission_dirs"):
            return {"scanned": 0, "dirs_removed": 0, "olean_bytes_reclaimed": 0, "dir_bytes_reclaimed": 0}
        try:
            stats = self.store.prune_terminal_submission_dirs(limit=limit, should_stop=self._stop.is_set)
        except TypeError:
            stats = self.store.prune_terminal_submission_dirs(limit=limit)
        if not self._stop.is_set() and hasattr(self.store, "prune_leck_observations"):
            try:
                self.store.prune_leck_observations()
            except Exception:
                LOG.exception("Leck observation retention failed")
        reclaimed = int(stats.get("olean_bytes_reclaimed", 0)) + int(stats.get("dir_bytes_reclaimed", 0))
        if stats.get("dirs_removed", 0) > 0 or reclaimed > 0:
            LOG.info(
                "Submission GC reclaimed %.2f MB (dirs_removed=%d, olean_bytes=%d, dir_bytes=%d, scanned=%d)",
                reclaimed / (1024 * 1024),
                int(stats.get("dirs_removed", 0)),
                int(stats.get("olean_bytes_reclaimed", 0)),
                int(stats.get("dir_bytes_reclaimed", 0)),
                int(stats.get("scanned", 0)),
            )
        return stats

    def _remote_ids_for_stale_item(self, item: dict[str, Any]) -> list[str]:
        job_id = str(item["id"])
        if item.get("kind") == "check_statement":
            total = int(item.get("statement_count") or 0)
            if total > 1:
                done = item.get("subresults") or {}
                return [f"{job_id}__s{idx}" for idx in range(total) if str(idx) not in done]
        return [job_id]

    def _apply_reconciled_event(self, event_body: dict[str, Any]) -> dict[str, Any]:
        res = self.store.apply_ci_v4_event(event_body)
        if self.on_event_applied is not None:
            self.on_event_applied(event_body, res)
        return res

    def _reconcile_archive_if_present(self, remote_id: str, doc: dict[str, Any]) -> bool:
        if str(doc.get("archive_status") or "").strip().lower() != "archived":
            return False
        commit_sha = str(doc.get("archive_commit_sha") or "").strip().lower()
        module = str(doc.get("module") or "").strip()
        if not module or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            return False
        arch_body = {
            "event_id": f"reconcile-archive:{remote_id}:{commit_sha}",
            "job_id": remote_id,
            "module": module,
            "archive_status": "archived",
            "commit_sha": commit_sha,
            "pr_url": str(doc.get("archive_pr_url") or "").strip(),
        }
        try:
            arch_res = self.store.apply_ci_v4_archived(arch_body)
        except Exception as exc:
            LOG.info("CI v4 reconciler skipped archive sync for %s (%s): %s", remote_id, module, exc)
            return False
        if self.on_archived_applied is not None:
            self.on_archived_applied(arch_res)
        return bool(arch_res.get("entries") and not arch_res.get("duplicate"))

    def reconcile_stale_once(
        self,
        *,
        limit: int = DEFAULT_RECONCILE_BATCH_LIMIT,
        stale_after_s: int | None = None,
        missing_after_s: int | None = None,
        respect_cooldown: bool = True,
    ) -> dict[str, int]:
        """Poll CI v4 Master for stale dispatched jobs whose webhooks may have dropped."""
        stats = {
            "checked": 0,
            "reconciled": 0,
            "archived": 0,
            "progressed": 0,
            "still_active": 0,
            "missing": 0,
            "errors": 0,
        }
        if self._stop.is_set() or not self.client.token:
            return stats
        if not hasattr(self.store, "list_stale_ci_v4_jobs"):
            return stats

        eff_limit = max(1, min(64, int(limit)))
        eff_stale = self.reconcile_stale_after_s if stale_after_s is None else max(0, int(stale_after_s))
        eff_missing = self.reconcile_missing_after_s if missing_after_s is None else max(0, int(missing_after_s))
        now = int(time.time())
        now_mono = time.monotonic()

        # Prune expired per-job cooldown markers.
        if self._reconcile_cooldown:
            self._reconcile_cooldown = {k: v for k, v in self._reconcile_cooldown.items() if v > now_mono}

        candidates = self.store.list_stale_ci_v4_jobs(
            stale_before=now - eff_stale,
            limit=max(eff_limit * 4, 64),
        )
        cooldown_s = max(60.0, self.reconcile_interval_s)

        for item in candidates:
            if self._stop.is_set() or stats["checked"] >= eff_limit:
                break
            job_id = str(item["id"])
            if respect_cooldown and now_mono < self._reconcile_cooldown.get(job_id, 0.0):
                continue

            remote_ids = self._remote_ids_for_stale_item(item)
            if not remote_ids:
                self._reconcile_cooldown[job_id] = now_mono + cooldown_s
                continue

            kind = str(item.get("kind") or "")
            dispatched_at = int(item.get("ci_v4_dispatched_at") or item.get("created_at") or now)
            saw_active = False
            saw_error = False

            for remote_id in remote_ids:
                if self._stop.is_set() or stats["checked"] >= eff_limit:
                    break
                stats["checked"] += 1
                try:
                    status_code, doc = self.client.get_job(remote_id)
                except CiV4HttpError as exc:
                    if _is_ci_v4_job_not_found(exc):
                        if now - dispatched_at >= eff_missing:
                            ev = {
                                "event_id": f"reconcile:{remote_id}:missing:{dispatched_at}",
                                "event_type": "completed",
                                "job_id": remote_id,
                                "verdict": "error",
                                "status": "error",
                                "error_code": "ci_job_not_found",
                                "diagnostic": "CI v4 Master returned 404 job_not_found during stale-job reconciliation",
                                "manifest": {},
                                "metrics": {},
                            }
                            LOG.warning(
                                "CI v4 reconciler closing missing job %s (dispatched %ds ago): 404 job_not_found",
                                remote_id,
                                now - dispatched_at,
                            )
                            res = self._apply_reconciled_event(ev)
                            stats["missing"] += 1
                            stats["reconciled"] += 1
                            if not res.get("partial"):
                                break
                        else:
                            saw_active = True
                            LOG.info(
                                "CI v4 reconciler observed 404 for %s (age %ds < %ds); deferring",
                                remote_id,
                                now - dispatched_at,
                                eff_missing,
                            )
                        continue
                    stats["errors"] += 1
                    saw_error = True
                    LOG.warning("CI v4 reconciler HTTP %d for %s; stopping pass", exc.status, remote_id)
                    break
                except Exception as exc:
                    stats["errors"] += 1
                    saw_error = True
                    LOG.warning("CI v4 reconciler query error for %s: %s; stopping pass", remote_id, exc)
                    break

                if status_code != 200 or not isinstance(doc, dict):
                    stats["errors"] += 1
                    saw_error = True
                    continue

                remote_status = str(doc.get("status") or "").strip().lower()
                remote_verdict = str(doc.get("verdict") or "").strip().lower()
                attempt = doc.get("attempt")
                attempt_field = {"attempt": attempt} if type(attempt) is int else {}
                worker_id = str(doc.get("worker_id") or "").strip()
                marker = str(doc.get("finished_at") or doc.get("phase_updated_at") or attempt or 0)

                if remote_verdict in ("accepted", "rejected", "error") or remote_status in ("accepted", "rejected", "error"):
                    verdict = remote_verdict if remote_verdict in ("accepted", "rejected", "error") else remote_status
                    ev = {
                        "event_id": f"reconcile:{remote_id}:{verdict}:{marker}",
                        "event_type": "completed",
                        "job_id": remote_id,
                        "verdict": verdict,
                        "status": remote_status or verdict,
                        "diagnostic": str(doc.get("diagnostic") or ""),
                        "error_code": str(doc.get("error_code") or ""),
                        "manifest": doc.get("manifest") if isinstance(doc.get("manifest"), dict) else {},
                        "metrics": doc.get("metrics") if isinstance(doc.get("metrics"), dict) else {},
                        "worker_id": worker_id,
                        **attempt_field,
                    }
                    res = self._apply_reconciled_event(ev)
                    LOG.info(
                        "CI v4 reconciler converged %s -> %s (duplicate=%s, ignored=%s, partial=%s)",
                        remote_id,
                        verdict,
                        bool(res.get("duplicate")),
                        bool(res.get("ignored")),
                        bool(res.get("partial")),
                    )
                    if not res.get("duplicate") and not res.get("ignored"):
                        stats["reconciled"] += 1
                    if kind in ("verify", "assembly") and verdict == "accepted" and not res.get("ignored"):
                        if self._reconcile_archive_if_present(remote_id, doc):
                            stats["archived"] += 1
                    if not res.get("partial"):
                        break
                elif remote_status == "cancelled":
                    diag = str(doc.get("diagnostic") or doc.get("phase_detail") or "cancelled_on_ci").strip()
                    ev = {
                        "event_id": f"reconcile:{remote_id}:cancelled:{marker}",
                        "event_type": "cancelled",
                        "job_id": remote_id,
                        "phase": "cancelled",
                        "phase_detail": diag,
                        "diagnostic": diag,
                        "worker_id": worker_id,
                        **attempt_field,
                    }
                    res = self._apply_reconciled_event(ev)
                    if not res.get("duplicate") and not res.get("ignored"):
                        stats["reconciled"] += 1
                    break
                elif remote_status in ("queued", "running"):
                    saw_active = True
                    stats["still_active"] += 1
                    if remote_status == "running" and item.get("state") == "queued" and remote_id == job_id:
                        phase = str(doc.get("phase") or "running").strip() or "running"
                        prog_ev = {
                            "event_id": f"reconcile:{remote_id}:running:{attempt or 0}:{phase}",
                            "event_type": "running",
                            "job_id": remote_id,
                            "phase": phase,
                            "worker_id": worker_id,
                            **attempt_field,
                        }
                        prog_res = self._apply_reconciled_event(prog_ev)
                        if not prog_res.get("duplicate") and not prog_res.get("ignored"):
                            stats["progressed"] += 1
                else:
                    saw_active = True

            if saw_error:
                self._reconcile_cooldown[job_id] = now_mono + cooldown_s
                break
            if saw_active:
                self._reconcile_cooldown[job_id] = now_mono + cooldown_s

        return stats

    def dispatch_pending_once(self, *, limit: int = 16) -> int:
        if self._stop.is_set() or not self.client.token:
            return 0
        pending = self.store.list_pending_ci_v4_jobs(limit=limit)
        dispatched = 0
        sent_ids: list[str] = []
        for item in pending:
            if self._stop.is_set():
                break
            if self._dispatch_one(item, mark=False):
                dispatched += 1
                sent_ids.append(item["id"])
        if sent_ids:
            states = self.store.mark_ci_v4_dispatched_many(sent_ids)
            for job_id in sent_ids:
                if states.get(job_id) == "cancelled":
                    # Job was cancelled locally while submit_job() was in flight; cancel remotely immediately.
                    self.cancel_remote_async(job_id, reason="cancelled_by_user")
        # Drain backlogs without a poll interval between successful batches.
        # Keep the ordinary idle delay if the whole batch failed.
        if dispatched and len(pending) == limit:
            self.wake()
        return dispatched

    def _reject(self, job_id: str, reason: str) -> bool:
        outcome = self.store.reject_ci_v4_dispatch(job_id, reason)
        if outcome and self.on_job_rejected:
            self.on_job_rejected(job_id, outcome)
        return False

    def _submit_proof(self, item: dict[str, Any], meta: dict[str, Any]) -> bool:
        payload = item["payload"]
        if item["kind"] == "assembly":
            files = {str(k): str(v).encode("utf-8") for k, v in (payload.get("sources") or {}).items()}
            imports = payload.get("statement_imports")
            meta.update(kind="verify_proof", priority=5, submitter="goldbach-assembly",
                        harness="control-plane-assembly",
                        task_id=str(payload.get("task_id") or payload.get("parent_id") or ""))
        else:
            sub_kind = str(payload.get("kind") or "prove")
            if sub_kind not in ("prove", "refute"):
                return self._reject(item["id"], f"unsupported submission kind {sub_kind!r} on CI v4")
            files = self.store.read_submission_files(
                item["target_id"], as_paths=True, files_json=item.get("files_json"),
            )
            imports = payload.get("imports")
            priority = max(0, min(10, int(payload.get("priority") or 0)))
            if priority:
                meta["priority"] = priority
            if payload.get("bundle_profile"):
                meta["bundle_profile"] = payload["bundle_profile"]
            if payload.get("compile_profile"):
                meta["compile_profile"] = str(payload["compile_profile"])
            meta.update(kind="verify_proof" if sub_kind == "prove" else "refute",
                        task_id=str(payload.get("task_id") or ""),
                        submitter=str(item.get("submitter") or "contributor"),
                        model=str(item.get("model") or ""), harness=str(item.get("harness") or ""),
                        harness_version=str(item.get("harness_version") or ""),
                        precompiled=bool(payload.get("precompiled", False)))

        statement_imports = [str(x).strip() for x in (imports or []) if str(x).strip()]
        if statement_imports:
            meta["statement_imports"] = statement_imports
        if payload.get("verification"):
            meta["verification"] = payload["verification"]
        archive, digest = build_tar_gz(files, max_bytes=policy.MAX_BUNDLE_ARCHIVE_BYTES)
        meta.update(module=str(payload["module"]), entry_file=str(payload["entry_file"]),
                    frozen_statement=str(payload["statement"]), statement_sha256=str(payload["statement_sha256"]),
                    bundle_sha256=digest)
        if item["kind"] == "verify":
            paid_meta = {}
            if "verification_extension_seconds" in payload:
                from ..desk.wallet import VERIFICATION_EXTENSION_SECONDS

                seconds = payload["verification_extension_seconds"]
                if (type(seconds) is not int or seconds != VERIFICATION_EXTENSION_SECONDS
                        or not self.store.has_verification_redemption(item["desk"], item["id"], "verification_extension")):
                    raise RuntimeError("verification extension has no matching redemption")
                if not self.client.supports_verification_extension(meta["submitter"]):
                    raise RuntimeError("CI v4 does not confirm paid verification extension support")
                paid_meta["verification_extension_seconds"] = seconds
            if "verification_priority" in payload:
                if (payload["verification_priority"] is not True
                        or not self.store.has_verification_redemption(item["desk"], item["id"], "verification_priority")):
                    raise RuntimeError("verification priority has no matching redemption")
                if not self.client.supports_verification_priority(meta["submitter"]):
                    raise RuntimeError("CI v4 does not confirm paid verification priority support")
                paid_meta["verification_priority"] = True
            meta.update(paid_meta)
        self.client.submit_job(meta, archive)
        return True

    def _submit_statements(self, item: dict[str, Any], meta: dict[str, Any]) -> bool:
        job_id = item["id"]
        payload = item["payload"]
        statements = payload.get("statements") or []
        if not statements:
            return self._reject(job_id, "check_statement job has no statements")
        modules = item.get("draft_modules") or {}
        priority = payload.get("priority")
        priority = 10 if priority is None else max(0, min(10, int(priority)))
        if priority:
            meta["priority"] = priority
        meta.update(kind="check_statement", entry_file=None, harness="control-plane-publish",
                    submitter=str(item.get("submitter") or "publisher"))
        for idx, st in enumerate(statements):
            # CI accepts a repeated job_id idempotently. Never mark a parent
            # dispatched until every part is accepted, including after restart.
            if self._stop.is_set():
                return False
            st_id = str(st.get("id") or f"stmt-{idx}")
            text = str(st.get("statement") or "")
            self.client.submit_job({
                **meta,
                "job_id": job_id if len(statements) == 1 else f"{job_id}__s{idx}",
                "task_id": st_id,
                "module": modules.get(st_id) or f"Conjectures.Cuts.Check{idx}",
                "frozen_statement": text,
                "statement_sha256": policy.sha256_text(text),
                "statement_imports": [str(x) for x in (st.get("imports") or []) if str(x).strip()],
                **({"verification": st["verification"]} if st.get("verification") else {}),
            }, None)
        return True

    def _dispatch_one(self, item: dict[str, Any], *, mark: bool = True) -> bool:
        job_id = item["id"]
        kind = item["kind"]
        payload = item.get("payload") or {}
        paid_extension = kind == "verify" and "verification_extension_seconds" in payload
        paid_priority = kind == "verify" and "verification_priority" in payload
        paid = paid_extension or paid_priority
        meta = {}
        try:
            meta.update(job_id=job_id, tier="grh", submitted_at=_iso_utc(item["created_at"]))
            callback = get_ci_v4_callback_base(self.public_origin)
            if callback:
                meta["callback_url"] = callback
            if kind in ("verify", "assembly"):
                sent = self._submit_proof(item, meta)
            elif kind == "check_statement":
                sent = self._submit_statements(item, meta)
            else:
                LOG.warning("Unknown job kind %r for CI v4 dispatch (%s)", kind, job_id)
                return False
            if sent and mark:
                cur_state = self.store.mark_ci_v4_dispatched(job_id)
                if cur_state == "cancelled":
                    # Job was cancelled locally while submit_job() was in flight; cancel remotely immediately.
                    self.cancel_remote_async(job_id, reason="cancelled_by_user")
            return sent
        except CiV4HttpError as exc:
            code = exc.body.get("code") if isinstance(exc.body, dict) else None
            paid_conflict = ("verification_extension_seconds" in meta or "verification_priority" in meta) and exc.status == 409 and (
                (paid_extension and code == "verification_extension_conflict")
                or (paid_priority and code == "verification_priority_conflict")
            )
            if exc.status in (400, 413, 422) or paid_conflict:
                diag = _format_ci_v4_rejection(exc.body)
                attempts = int(item.get("ci_v4_attempts") or 0)
                if (
                    exc.status == 422
                    and kind == "assembly"
                    and _is_assembly_unmerged_dep_rejection(diag)
                    and attempts < ASSEMBLY_UNMERGED_MAX_RETRIES
                ):
                    LOG.info(
                        "CI v4 assembly job %s waiting for premise merge into main (attempt %d/%d): %s",
                        job_id,
                        attempts + 1,
                        ASSEMBLY_UNMERGED_MAX_RETRIES,
                        diag,
                    )
                    self.store.record_ci_v4_dispatch_error(job_id, diag)
                    return False
                if paid:
                    outcome = self.store.reject_ci_v4_dispatch(
                        job_id, diag, refund_verification=True, paid_conflict=paid_conflict,
                    ) if ("verification_extension_seconds" in meta or "verification_priority" in meta) else None
                    if not outcome:
                        self.store.record_ci_v4_dispatch_error(job_id, diag)
                        return False
                else:
                    outcome = self.store.reject_ci_v4_dispatch(job_id, diag)
                LOG.warning("CI v4 permanently rejected job %s (HTTP %d): %s", job_id, exc.status, diag)
                if outcome and self.on_job_rejected:
                    self.on_job_rejected(job_id, outcome)
                return False
            LOG.warning("CI v4 transient HTTP %d for job %s; will retry", exc.status, job_id)
            message = f"HTTP {exc.status}: {str(exc.body)[:400]}"
            self.store.record_ci_v4_dispatch_error(job_id, "[paid dispatch uncertain] " + message if ("verification_extension_seconds" in meta or "verification_priority" in meta) else message)
            return False
        except Exception as exc:
            LOG.warning("CI v4 dispatch error for job %s: %s", job_id, exc)
            message = str(exc)[:400]
            self.store.record_ci_v4_dispatch_error(job_id, "[paid dispatch uncertain] " + message if ("verification_extension_seconds" in meta or "verification_priority" in meta) else message)
            return False
