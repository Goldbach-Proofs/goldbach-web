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

LOG = logging.getLogger("goldbach.control_plane.ci_v4")

# CI v4 is the sole runtime verification backend.
DEFAULT_CI_DISPATCH_MODE: Literal["v4"] = "v4"

DEFAULT_CI_V4_URL = "http://127.0.0.1:8780"
WEBHOOK_MAX_SKEW_S = 300
DEFAULT_LOG_TAIL_BYTES = 32768
_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"<>?]+)\?[^\s'\"<>]+")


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


def submission_tar_size(files: dict[str, bytes]) -> int:
    """Size of the uncompressed tar, including PAX headers and record padding."""
    block = tarfile.BLOCKSIZE
    size = 2 * block  # End-of-archive blocks.
    for relpath, data in files.items():
        size += len(_tar_info(relpath, len(data)).tobuf())
        size += (len(data) + block - 1) // block * block
    record = tarfile.RECORDSIZE
    return (size + record - 1) // record * record


def build_tar_gz(files: dict[str, bytes]) -> tuple[bytes, str]:
    """Pack relative .lean paths into a deterministic .tar.gz and return (bytes, sha256_hex)."""
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w:") as tf:
            for relpath in sorted(files.keys()):
                data = files[relpath]
                tf.addfile(_tar_info(relpath, len(data)), io.BytesIO(data))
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

    @property
    def base_url(self) -> str:
        return (self._base_url_override if self._base_url_override is not None else get_ci_v4_url()).rstrip("/")

    @property
    def token(self) -> str:
        return self._token_override if self._token_override is not None else get_ci_v4_token()

    def _open(self, req: urllib.request.Request, *, timeout_s: float | None = None) -> tuple[int, dict[str, Any]]:
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if _is_loopback_url(req.full_url)
            else urllib.request.build_opener()
        )
        eff_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                raw = resp.read()
                data = json.loads(raw.decode("utf-8")) if raw else {}
                return int(resp.status), data if isinstance(data, dict) else {"raw": data}
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass
            parsed: dict[str, Any] | str
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                parsed = raw.decode("utf-8", errors="replace")[:2000]
            raise CiV4HttpError(int(exc.code), parsed) from exc

    def submit_job(self, meta: dict[str, Any], bundle_tar_gz: bytes | None = None) -> tuple[int, dict[str, Any]]:
        tok = self.token
        if not tok:
            raise RuntimeError("GOLDBACH_CI_V4_TOKEN is not configured")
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
        return self._open(req)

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

    def get_job_log(
        self,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_LOG_TAIL_BYTES,
        timeout_s: float = 2.5,
    ) -> tuple[int, dict[str, Any]]:
        tok = self.token
        if not tok:
            raise RuntimeError("GOLDBACH_CI_V4_TOKEN is not configured")
        qs = urllib.parse.urlencode({"offset": max(0, int(offset)), "limit": max(1, min(524_288, int(limit)))})
        req = urllib.request.Request(
            f"{self.base_url}/ci/v4/jobs/{urllib.parse.quote(job_id, safe='')}/log?{qs}",
            method="GET",
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json",
                "User-Agent": "goldbach-web-ci-v4-bridge/1.0",
            },
        )
        return self._open(req, timeout_s=timeout_s)

    def fetch_job_log_tail(
        self,
        job_id: str,
        *,
        max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
        timeout_s: float = 2.5,
    ) -> dict[str, Any] | None:
        """Best-effort fetch of the last `max_bytes` of a CI v4 job log for status responses."""
        if not job_id or not self.token:
            return None
        cap = max(1024, min(131_072, int(max_bytes)))
        try:
            _, first = self.get_job_log(job_id, offset=0, limit=cap, timeout_s=timeout_s)
        except Exception as exc:
            LOG.debug("CI v4 log fetch skipped for %s: %s", job_id, exc)
            return None
        total_bytes = int(first.get("total_bytes") or 0)
        content = str(first.get("content") or "")
        if total_bytes <= 0 and not content:
            return None
        truncated = False
        if total_bytes > cap:
            tail_offset = max(0, total_bytes - cap)
            try:
                _, tail = self.get_job_log(job_id, offset=tail_offset, limit=cap, timeout_s=timeout_s)
                content = str(tail.get("content") or content)
                total_bytes = max(total_bytes, int(tail.get("total_bytes") or total_bytes))
                if tail_offset > 0 and "\n" in content:
                    content = content.split("\n", 1)[1]
                truncated = True
            except Exception as exc:
                LOG.debug("CI v4 tail log fetch fell back to head for %s: %s", job_id, exc)
                truncated = True
        cleaned = sanitize_ci_log(content)
        if not cleaned and total_bytes <= 0:
            return None
        return {
            "ci_log": cleaned,
            "ci_log_bytes": total_bytes or len(cleaned.encode("utf-8")),
            "ci_log_truncated": truncated,
        }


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

    def __init__(
        self,
        store: Any,
        *,
        public_origin: str = "",
        client: CiV4Client | None = None,
        on_job_rejected: Callable[[str, dict[str, Any]], None] | None = None,
        poll_interval_s: float = 5.0,
    ):
        self.store = store
        self.public_origin = public_origin
        self.client = client or CiV4Client()
        self.on_job_rejected = on_job_rejected
        self.poll_interval_s = poll_interval_s
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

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

    def wake(self) -> None:
        self._wake.set()

    def cancel_remote_async(self, job_id: str, reason: str = "cancelled") -> None:
        if not self.client.token:
            return

        def _do_cancel() -> None:
            try:
                self.client.cancel_job(job_id, reason=reason)
            except Exception as exc:
                LOG.warning("CI v4 remote cancel failed for %s: %s", job_id, exc)

        threading.Thread(target=_do_cancel, name=f"ci-v4-cancel-{job_id[:12]}", daemon=True).start()

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.dispatch_pending_once()
            except Exception:
                LOG.exception("CI v4 dispatcher loop error")
            self._wake.wait(timeout=self.poll_interval_s)
            self._wake.clear()

    def dispatch_pending_once(self, *, limit: int = 16) -> int:
        if not self.client.token:
            return 0
        pending = self.store.list_pending_ci_v4_jobs(limit=limit)
        dispatched = 0
        for item in pending:
            if self._stop.is_set():
                break
            if self._dispatch_one(item):
                dispatched += 1
        return dispatched

    def _dispatch_one(self, item: dict[str, Any]) -> bool:
        job_id = item["id"]
        kind = item["kind"]
        payload = item["payload"]
        callback_base = get_ci_v4_callback_base(self.public_origin) or None

        try:
            if kind == "verify":
                sub_kind = str(payload.get("kind") or "prove")
                if sub_kind == "prove":
                    v4_kind = "verify_proof"
                elif sub_kind == "refute":
                    v4_kind = "refute"
                else:
                    outcome = self.store.reject_ci_v4_dispatch(
                        job_id, f"unsupported submission kind {sub_kind!r} on CI v4"
                    )
                    if outcome and self.on_job_rejected:
                        self.on_job_rejected(job_id, outcome)
                    return False

                files = self.store.read_submission_files(item["target_id"])
                archive_bytes, archive_sha = build_tar_gz(files)
                stmt_imports = [str(x).strip() for x in (payload.get("imports") or []) if str(x).strip()]
                job_priority = max(0, min(10, int(payload.get("priority") or 0)))
                meta = {
                    "job_id": job_id,
                    "task_id": str(payload.get("task_id") or ""),
                    "kind": v4_kind,
                    "tier": "grh",
                    **({"priority": job_priority} if job_priority > 0 else {}),
                    "module": str(payload["module"]),
                    "entry_file": str(payload["entry_file"]),
                    "frozen_statement": str(payload["statement"]),
                    "statement_sha256": str(payload["statement_sha256"]),
                    **({"statement_imports": stmt_imports} if stmt_imports else {}),
                    "bundle_sha256": archive_sha,
                    **({"bundle_profile": payload["bundle_profile"]} if payload.get("bundle_profile") else {}),
                    "submitter": str(item.get("submitter") or "contributor"),
                    "submitted_at": _iso_utc(item["created_at"]),
                    "model": str(item.get("model") or ""),
                    "harness": str(item.get("harness") or ""),
                    "harness_version": str(item.get("harness_version") or ""),
                    **({"compile_profile": str(payload["compile_profile"])} if payload.get("compile_profile") else {}),
                    **({"callback_url": callback_base} if callback_base else {}),
                }
                self.client.submit_job(meta, archive_bytes)
                self.store.mark_ci_v4_dispatched(job_id)
                return True

            if kind == "assembly":
                sources = payload.get("sources") or {}
                files = {str(k): str(v).encode("utf-8") for k, v in sources.items()}
                archive_bytes, archive_sha = build_tar_gz(files)
                asm_stmt_imports = [str(x).strip() for x in (payload.get("statement_imports") or []) if str(x).strip()]
                meta = {
                    "job_id": job_id,
                    "task_id": str(payload.get("task_id") or payload.get("parent_id") or ""),
                    "kind": "verify_proof",
                    "tier": "grh",
                    "priority": 5,
                    "module": str(payload["module"]),
                    "entry_file": str(payload["entry_file"]),
                    "frozen_statement": str(payload["statement"]),
                    "statement_sha256": str(payload["statement_sha256"]),
                    **({"statement_imports": asm_stmt_imports} if asm_stmt_imports else {}),
                    "bundle_sha256": archive_sha,
                    "submitter": "goldbach-assembly",
                    "submitted_at": _iso_utc(item["created_at"]),
                    "harness": "control-plane-assembly",
                    **({"callback_url": callback_base} if callback_base else {}),
                }
                self.client.submit_job(meta, archive_bytes)
                self.store.mark_ci_v4_dispatched(job_id)
                return True

            if kind == "check_statement":
                statements = payload.get("statements") or []
                if not statements:
                    outcome = self.store.reject_ci_v4_dispatch(job_id, "check_statement job has no statements")
                    if outcome and self.on_job_rejected:
                        self.on_job_rejected(job_id, outcome)
                    return False
                draft_modules: dict[str, str] = item.get("draft_modules") or {}
                submitter = str(item.get("submitter") or "publisher")
                for idx, st in enumerate(statements):
                    st_id = str(st.get("id") or f"stmt-{idx}")
                    st_text = str(st.get("statement") or "")
                    st_imports = [str(x) for x in (st.get("imports") or []) if str(x).strip()]
                    sub_job_id = job_id if len(statements) == 1 else f"{job_id}__s{idx}"
                    mod = draft_modules.get(st_id) or f"Conjectures.Cuts.Check{idx}"
                    uses_grh = any(
                        imp == pref or imp.startswith(pref + ".")
                        for imp in st_imports
                        for pref in ("Main", "Statements", "Lib", "New", "ResearchSupport.GRH")
                    )
                    stmt_priority = max(0, min(10, int(payload.get("priority") if payload.get("priority") is not None else 10)))
                    meta = {
                        "job_id": sub_job_id,
                        "task_id": st_id,
                        "kind": "check_statement",
                        "tier": "grh",
                        **({"priority": stmt_priority} if stmt_priority > 0 else {}),
                        "module": mod,
                        "entry_file": None,
                        "frozen_statement": st_text,
                        "statement_sha256": policy.sha256_text(st_text),
                        "statement_imports": st_imports,
                        "submitter": submitter,
                        "submitted_at": _iso_utc(item["created_at"]),
                        "harness": "control-plane-publish",
                        **({"callback_url": callback_base} if callback_base else {}),
                    }
                    self.client.submit_job(meta, None)
                self.store.mark_ci_v4_dispatched(job_id)
                return True

            LOG.warning("Unknown job kind %r for CI v4 dispatch (%s)", kind, job_id)
            return False

        except CiV4HttpError as exc:
            if exc.status in (400, 413, 422):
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
                LOG.warning("CI v4 permanently rejected job %s (HTTP %d): %s", job_id, exc.status, diag)
                outcome = self.store.reject_ci_v4_dispatch(job_id, diag)
                if outcome and self.on_job_rejected:
                    self.on_job_rejected(job_id, outcome)
                return False
            LOG.warning("CI v4 transient HTTP %d for job %s; will retry", exc.status, job_id)
            self.store.record_ci_v4_dispatch_error(job_id, f"HTTP {exc.status}: {str(exc.body)[:400]}")
            return False
        except Exception as exc:
            LOG.warning("CI v4 dispatch error for job %s: %s", job_id, exc)
            self.store.record_ci_v4_dispatch_error(job_id, str(exc)[:400])
            return False
