"""HTTP router for Goldbach v3 control-plane endpoints (/api/v1/* and /downloads/gb.py).

Strictly scoped to `/api/v1/*` and `/downloads/gb.py` so the original frontend (`/`,
`/problems/*`, `/api/overview`, `/api/tasks`, `/api/task`, `/api/rankings`, `/api/records`,
`/api/desk/*`, `/downloads/goldbach-cli/goldbach.py`, etc.) remains 100% untouched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from . import agent_exchange, bridge, ci_v4, console, mcp_http, open_governance, policy, scoring_tiers, task_ratings
from ..metrics import read_body_chunk
from .bundles import (
    bounded_gzip_decompress as _bounded_gzip_decompress,
    parse_submission_payload as _parse_submission_payload,
    parse_ticket_files,
)
from .store import (
    DEFAULT_PRIORITY_QUEUE_LEVEL,
    PlatformStore,
    StoreError,
    has_priority_queue_scope,
)

LOG = logging.getLogger("goldbach.control_plane")

MAX_REQUEST_BODY_BYTES = 24 * 1024 * 1024  # 24 MiB

# SHA-256 of the one-time staging bootstrap secret (only active when WEB_ENV == "staging" and 0 tokens exist).
STAGING_BOOTSTRAP_SHA256 = "f81f0809c9502b67d6b67fdd98a53be8a67f7031c8e4d0d27a49e207509d7dbb"


def should_close_unread_body(handler: Any, status: int) -> bool:
    """Close keep-alive connection when a POST/PUT/PATCH error returns without reading request body."""
    if getattr(handler, "_body_consumed", False) or status < 400:
        return False
    if getattr(handler, "command", "") not in ("POST", "PUT", "PATCH"):
        return False
    headers = getattr(handler, "headers", None)
    if not headers:
        return False
    if headers.get("Transfer-Encoding"):
        return True
    raw_len = (headers.get("Content-Length") or "").strip()
    if not raw_len:
        return False
    try:
        return int(raw_len) != 0
    except ValueError:
        return True


class ControlPlane:
    """Mounted inside deploy/server.py to serve `/api/v1/*` and `/downloads/gb.py`."""

    def __init__(
        self,
        store: PlatformStore,
        *,
        public_origin: str,
        cli_path: Path | None = None,
        app_view: Any = None,
        ci_v4_client: ci_v4.CiV4Client | None = None,
        start_ci_v4_dispatcher: bool = True,
        start_bounty_sweeper: bool | None = None,
        bounty_sweep_interval_sec: float | None = None,
    ):
        self.store = store
        self.public_origin = public_origin.rstrip("/")
        self.cli_path = cli_path or (Path(__file__).resolve().parents[3] / "tools" / "gb.py")
        self.app_view = app_view
        self.started_at = int(time.time())
        self._asm_lock_cache: dict[str, tuple[tuple[str, ...], dict[str, str]]] = {}
        # Short-lived cache for status-poll CI log reads. Keyed by (job_id, max_bytes),
        # storing (stored_at, started_at, payload_or_none, ttl).
        # Successful logs are reused briefly to collapse duplicate polls; upstream
        # errors use a longer negative TTL so a slow log endpoint is not retried on
        # every poll, while empty/not-yet-created logs use a short TTL and busy local
        # semaphore skips are not cached.
        self._ci_log_cache: dict[tuple[str, int], tuple[float, float, dict[str, Any] | None, float]] = {}
        self._ci_log_cache_lock = threading.Lock()
        self.ci_v4_dispatcher = ci_v4.CiV4Dispatcher(
            self.store,
            public_origin=self.public_origin,
            client=ci_v4_client,
            on_job_rejected=self._sync_completed_job_outcome,
            on_event_applied=self._handle_ci_v4_event_outcome,
            on_archived_applied=self._handle_ci_v4_archived_outcome,
        )
        if bounty_sweep_interval_sec is None:
            raw_iv = os.environ.get("GOLDBACH_BOUNTY_SWEEP_INTERVAL_SEC", "").strip()
            try:
                sweep_iv = float(raw_iv) if raw_iv else 60.0
            except ValueError:
                sweep_iv = 60.0
        else:
            sweep_iv = float(bounty_sweep_interval_sec)
        self.bounty_expiry_sweeper = open_governance.BountyExpirySweeper(
            self.store,
            interval_sec=sweep_iv,
            on_expired=self._handle_bounties_expired,
        )
        if start_ci_v4_dispatcher:
            self.ci_v4_dispatcher.start()
        if start_bounty_sweeper if start_bounty_sweeper is not None else start_ci_v4_dispatcher:
            self.bounty_expiry_sweeper.start()

    def _handle_bounties_expired(self, res: dict[str, Any]) -> None:
        if self.app_view is None or not res.get("expired_count"):
            return
        touched = {str(it["desk"]) for it in (res.get("items") or []) if it.get("desk")}
        tids = [str(it["task_id"]) for it in (res.get("items") or []) if it.get("task_id")]
        if tids:
            bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=tids)
        if touched:
            bridge.invalidate_desk_views(self.app_view, touched)

    def dispatch_mode(self) -> str:
        return self.store.current_dispatch_mode()

    def ci_v4_configured(self) -> bool:
        return bool(self.ci_v4_dispatcher.client.token)

    def assembly_lock_info(self, desk: str, task_id: str) -> dict[str, str] | None:
        """Return lock details if `task_id` or a covering ancestor has an active assembly job."""
        if not desk or not task_id:
            return None
        # The existing key only needs active job IDs. Avoid loading Lean sources
        # on a hit and recheck the cache after waiting for the platform lock.
        current_ids = self.store.active_assembly_job_ids(desk) if desk in self._asm_lock_cache else None
        cached = self._asm_lock_cache.get(desk)
        if cached is not None and cached[0] == current_ids:
            locked_map = cached[1]
        else:
            active = self.store.active_assembly_jobs(desk)
            if not active:
                self._asm_lock_cache.pop(desk, None)
                return None
            cache_key = tuple(jid for jid, _dk, _pid in active)
            parent_ids = {pid for _jid, _dk, pid in active if pid}
            locked_map = self.store.native_assembly_locked_tasks(desk, parent_ids)
            if self.app_view is not None and parent_ids:
                for tid, pid in bridge.legacy_assembly_locked_tasks(self.app_view, desk, parent_ids).items():
                    locked_map.setdefault(tid, pid)
            self._asm_lock_cache[desk] = (cache_key, locked_map)
        asm_parent = locked_map.get(task_id)
        if not asm_parent:
            return None
        msg = (
            f"task {task_id!r} is currently being auto-assembled; new submissions are locked until assembly finishes"
            if asm_parent == task_id
            else f"task {task_id!r} is locked while ancestor {asm_parent!r} is being auto-assembled"
        )
        return {
            "error": "task_assembling",
            "assembling_parent": asm_parent,
            "message": msg,
        }

    def _enforce_assembly_lock(self, desk: str, task_id: str) -> None:
        lock = self.assembly_lock_info(desk, task_id)
        if lock:
            raise StoreError(
                "task_assembling",
                lock["message"],
                status=409,
                details={"assembling_parent": lock["assembling_parent"]},
            )

    def cancel_desk_submission(self, desk_submission_id: str, *, reason: str = "cancelled_by_user") -> list[str]:
        """Cancel active control-plane & CI v4 jobs tied to a Desk submission receipt/head ID."""
        res = self.store.cancel_by_desk_submission_id(desk_submission_id, reason=reason)
        for v4_id in res.get("_cancelled_v4_job_ids", ()):
            self.ci_v4_dispatcher.cancel_remote_async(v4_id, reason=reason)
        return list(res.get("cancelled_job_ids") or ())

    _CI_LOG_SUCCESS_CACHE_S = 3.0
    _CI_LOG_EMPTY_CACHE_S = 2.0
    _CI_LOG_FAILURE_CACHE_S = 12.0
    _CI_LOG_CACHE_MAX_ENTRIES = 512
    _CI_LOG_ACTIVE_JOB_STATES = frozenset({"queued", "running"})

    def invalidate_ci_log_cache(self, job_id: str) -> None:
        if not job_id:
            return
        lock = getattr(self, "_ci_log_cache_lock", None)
        cache = getattr(self, "_ci_log_cache", None)
        if lock is None or cache is None:
            return
        with lock:
            stale_keys = [k for k in cache if k[0] == job_id]
            for k in stale_keys:
                cache.pop(k, None)

    def _fetch_log_tail_cached(self, job_id: str, max_bytes: int) -> dict[str, Any] | None:
        client = self.ci_v4_dispatcher.client
        key = (job_id, int(max_bytes))
        started_at = time.monotonic()
        with self._ci_log_cache_lock:
            entry = self._ci_log_cache.get(key)
            if entry is not None and started_at - entry[0] < entry[3]:
                return dict(entry[2]) if entry[2] else None
        if hasattr(client, "fetch_job_log_tail_with_status"):
            outcome, log_data = client.fetch_job_log_tail_with_status(job_id, max_bytes=max_bytes)
        else:
            log_data = client.fetch_job_log_tail(job_id, max_bytes=max_bytes)
            outcome = "ok" if log_data else ("error" if client.token else "unconfigured")
        if outcome == "ok" and log_data:
            ttl = self._CI_LOG_SUCCESS_CACHE_S
        elif outcome == "empty":
            ttl = self._CI_LOG_EMPTY_CACHE_S
        elif outcome == "error" and client.token:
            ttl = self._CI_LOG_FAILURE_CACHE_S
        else:
            ttl = 0.0
        if ttl > 0:
            stored_at = time.monotonic()
            with self._ci_log_cache_lock:
                existing = self._ci_log_cache.get(key)
                should_store = True
                if existing is not None and stored_at - existing[0] < existing[3]:
                    # Never let an older fetch overwrite a newer fetch, and never let
                    # a failed/empty read clobber an unexpired successful log entry.
                    if started_at < existing[1] or (existing[2] and not log_data):
                        should_store = False
                if should_store:
                    self._ci_log_cache.pop(key, None)
                    self._ci_log_cache[key] = (
                        stored_at,
                        started_at,
                        dict(log_data) if log_data else None,
                        ttl,
                    )
                if len(self._ci_log_cache) > self._CI_LOG_CACHE_MAX_ENTRIES:
                    self._ci_log_cache = {
                        k: v for k, v in self._ci_log_cache.items()
                        if stored_at - v[0] < v[3]
                    }
                    while len(self._ci_log_cache) > self._CI_LOG_CACHE_MAX_ENTRIES:
                        self._ci_log_cache.pop(next(iter(self._ci_log_cache)))
        return log_data

    def fetch_ci_v4_log_fields(
        self,
        *,
        submission_id: str = "",
        desk_submission_id: str = "",
        include_stage: bool = False,
        max_bytes: int = ci_v4.DEFAULT_LOG_TAIL_BYTES,
        use_cache: bool = False,
    ) -> dict[str, Any]:
        """Best-effort fetch of live/final CI v4 log tail for an authenticated submission owner."""
        job_info = (
            self.store.get_ci_v4_job_for_submission(submission_id)
            if submission_id
            else self.store.get_ci_v4_job_for_desk_submission(desk_submission_id)
        )
        if not job_info:
            return {}
        out: dict[str, Any] = {}
        if include_stage and job_info.get("stage"):
            out["ci_stage"] = str(job_info["stage"])
        if job_info.get("ci_v4_dispatched_at") is None:
            return out
        job_state = job_info.get("state")
        is_terminal_job = bool(job_state) and str(job_state) not in self._CI_LOG_ACTIVE_JOB_STATES
        if use_cache and not is_terminal_job:
            log_data = self._fetch_log_tail_cached(str(job_info["id"]), max_bytes)
        else:
            log_data = self.ci_v4_dispatcher.client.fetch_job_log_tail(str(job_info["id"]), max_bytes=max_bytes)
        if log_data:
            out.update(log_data)
        return out

    def _sync_completed_job_outcome(self, job_id: str, res: dict[str, Any]) -> None:
        if self.app_view is None:
            return
        if res.get("verdict") == "accepted":
            if res.get("kind") == "check_statement":
                pub_items = res.get("published_tasks") or res.get("tasks") or []
                pub_ids = [t["id"] for t in pub_items if isinstance(t, dict) and "id" in t]
                bridge.sync_dynamic_tasks_to_desks(
                    self.app_view, self.store, task_ids=pub_ids or None,
                    newly_created=bool(res.get("published_tasks")),
                )
            else:
                bridge.sync_verified_to_desk(self.app_view, self.store, job_id, res)
                sync_ids: list[str] = []
                for c in res.get("children") or []:
                    cid = c["id"] if isinstance(c, dict) else (str(c) if isinstance(c, str) else "")
                    if cid:
                        sync_ids.append(cid)
                if isinstance(res.get("parent_id"), str) and res["parent_id"]:
                    sync_ids.append(res["parent_id"])
                for pid in res.get("affected_parents") or []:
                    if isinstance(pid, str) and pid:
                        sync_ids.append(pid)
                if sync_ids:
                    bridge.sync_dynamic_tasks_to_desks(
                        self.app_view, self.store, task_ids=list(dict.fromkeys(sync_ids))
                    )
        elif res.get("verdict") in ("rejected", "error"):
            bridge.sync_rejected_to_desk(self.app_view, self.store, job_id, res)

    def _handle_ci_v4_event_outcome(
        self,
        body: dict[str, Any],
        res: dict[str, Any],
        *,
        raise_on_recovery_busy: bool = False,
    ) -> None:
        if res.get("needs_remote_cancel"):
            remote_cancel_id = str(res.get("remote_job_id") or body.get("job_id") or "").strip()
            if remote_cancel_id:
                self.ci_v4_dispatcher.cancel_remote_async(remote_cancel_id, reason="cancelled_by_user")
        if (res.get("duplicate") or res.get("ignored")) and res.get("reason") != "unknown_job":
            target_job_id = str(res.get("job_id") or body.get("job_id") or "").strip()
            if target_job_id:
                try:
                    bridge.recover_bound_jobs(
                        self.app_view,
                        self.store,
                        job_id=target_job_id,
                        lock_timeout=5.0,
                    )
                except TimeoutError:
                    if raise_on_recovery_busy:
                        raise StoreError(
                            "recovery_in_progress",
                            f"outbox recovery already running for job {target_job_id}",
                            status=503,
                        )
                    LOG.warning("outbox recovery already running for job %s during reconciliation", target_job_id)
        if not res.get("duplicate") and not res.get("ignored") and not res.get("partial"):
            target_job_id = str(res.get("job_id") or body.get("job_id") or "")
            if (
                res.get("verdict") in ("accepted", "rejected", "error")
                or res.get("event_type") in ("cancelled", "running")
            ):
                self.invalidate_ci_log_cache(target_job_id)
            if res.get("verdict") in ("accepted", "rejected", "error"):
                self._sync_completed_job_outcome(target_job_id, res)
            elif res.get("event_type") == "cancelled":
                cancel_diag = str(body.get("diagnostic") or body.get("phase_detail") or "").strip()
                bridge.sync_cancelled_to_desk(
                    self.app_view,
                    self.store,
                    target_job_id,
                    reason=cancel_diag or "cancelled",
                    diagnostic=cancel_diag,
                )
            if res.get("verdict") == "accepted":
                # Wake dispatcher in case an accepted child proof unlocked a ready legacy assembly job
                self.ci_v4_dispatcher.wake()

    def _handle_ci_v4_archived_outcome(self, res: dict[str, Any]) -> None:
        entries = res.get("entries") or []
        if entries and not res.get("duplicate"):
            queued_asms: list[str] = []
            if self.app_view is not None:
                if self.store.three_db_lifecycle is None:
                    bridge.sync_archived_to_desk(self.app_view, self.store, entries)
                desks = self.store.archived_proof_desks(res.get("modules") or [])
                if desks:
                    queued_asms = bridge.enqueue_ready_legacy_assemblies(
                        self.app_view, self.store, desk_slugs=desks
                    )
            nudged = self.store.nudge_waiting_ci_v4_assemblies()
            if queued_asms or nudged:
                self.ci_v4_dispatcher.wake()

    def render_cli_bytes(self) -> bytes:
        if self.cli_path is not None and self.cli_path.is_file():
            text = self.cli_path.read_text(encoding="utf-8")
            patched = re.sub(
                r'^DEFAULT_URL\s*=\s*["\'][^"\']*["\']',
                f"DEFAULT_URL = {self.public_origin!r}",
                text,
                count=1,
                flags=re.MULTILINE,
            )
            return patched.encode("utf-8")
        try:
            from ..registry import render_cli_deprecation_shim
        except ImportError:
            from web.registry import render_cli_deprecation_shim  # type: ignore[no-redef]
        return render_cli_deprecation_shim(self.public_origin, legacy_name="gb.py")

    def health_summary(self) -> dict[str, Any]:
        ov = self.store.overview()
        return {
            "policy_version": ov.get("policy_version"),
            "ci_dispatch_mode": ov.get("ci_dispatch_mode", "v3"),
            "ci_v4_configured": ov.get("ci_v4_configured", False),
            "ci_v3_inflight": ov.get("ci_v3_inflight", 0),
            "ci_v4_inflight": ov.get("ci_v4_inflight", 0),
            "workers_online": ov.get("workers_online", 0),
            "workers_total": ov.get("workers_total", 0),
            "verified_overlay_count": ov.get("verified_imports_count", 0),
            "jobs": ov.get("jobs", {}),
            "submissions": ov.get("submissions", {}),
        }

    def hydrate_dynamic_tasks(self) -> int:
        if self.app_view is None:
            return 0
        count = bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store)
        bridge.recover_bound_jobs(self.app_view, self.store)
        bridge.reconcile_unsettled_bound_proofs(self.app_view, self.store)
        return count

    def close(self) -> None:
        # Drain any running dispatch and background sweeper before allowing maintenance to copy the database.
        self.ci_v4_dispatcher.stop(timeout=None)
        self.bounty_expiry_sweeper.stop(timeout=None)
        self.store.close()

    @staticmethod
    def _bearer_token(handler: Any) -> str:
        auth = handler.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (handler.headers.get("X-Goldbach-Token") or "").strip()

    def _authenticate_hard_flag_user(self, handler: Any, *, require_csrf: bool = False) -> dict[str, Any]:
        """Authenticate any non-banned contributor via Bearer token, CLI X-Goldbach-Auth pass, or Web Zhihu+GitHub cookie."""
        bearer = self._bearer_token(handler)
        if bearer:
            actor = self.store.authenticate_token(bearer)
            return {
                "identity_key": self.store.hard_flag_identity_key(
                    actor_id=actor["actor_id"], handle=actor["handle"]
                ),
                "actor_id": actor["actor_id"],
                "handle": actor["handle"],
                "github_uid": None,
                "source_channel": "api",
                "auth_method": "bearer",
            }

        now = int(time.time())
        contrib_header = (handler.headers.get("X-Goldbach-Auth") or "").strip()
        if contrib_header and self.app_view is not None:
            try:
                from ..desk.protocol import verify_contributor_pass
            except ImportError:
                from web.desk.protocol import verify_contributor_pass  # type: ignore[no-redef]
            secret = getattr(self.app_view, "SECRET", None)
            verified = verify_contributor_pass(secret, contrib_header, now) if secret else None
            if not verified:
                raise StoreError("invalid_contributor_pass", "invalid or expired contributor pass", status=401)
            github_uid, handle = int(verified[0]), str(verified[1])
            desk_obj = getattr(self.app_view, "DESK", None)
            if desk_obj is not None and hasattr(desk_obj, "ban_status"):
                ban = desk_obj.ban_status(github_uid, handle, now)
                if ban is not None:
                    raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
            return {
                "identity_key": self.store.hard_flag_identity_key(github_uid=github_uid, handle=handle),
                "actor_id": None,
                "handle": handle,
                "github_uid": github_uid,
                "source_channel": "cli",
                "auth_method": "contributor_pass",
            }

        zhihu = getattr(self.app_view, "ZHIHU", None) if self.app_view is not None else None
        if zhihu is not None and hasattr(zhihu, "share_identity"):
            state, ident = zhihu.share_identity(handler.headers)
            if state == "ready" and isinstance(ident, dict) and ident.get("handle"):
                if require_csrf:
                    origin = (handler.headers.get("Origin") or "").rstrip("/")
                    sec_site = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
                    if origin != self.public_origin and sec_site != "same-origin":
                        raise StoreError("forbidden_origin", "cross-origin hard-flag request rejected", status=403)
                github_uid = int(ident["github_id"]) if ident.get("github_id") else None
                handle = str(ident["handle"])
                desk_obj = getattr(self.app_view, "DESK", None)
                if desk_obj is not None and hasattr(desk_obj, "ban_status"):
                    ban = desk_obj.ban_status(github_uid, handle, now)
                    if ban is not None:
                        raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
                return {
                    "identity_key": self.store.hard_flag_identity_key(github_uid=github_uid, handle=handle),
                    "actor_id": None,
                    "handle": handle,
                    "github_uid": github_uid,
                    "source_channel": "web",
                    "auth_method": "web_session",
                }
            if state == "link":
                raise StoreError(
                    "github_link_required",
                    "请先在账号设置页绑定 GitHub 账号后再标记超难题，以便审核通过后计入贡献榜 +15 积分。",
                    status=403,
                    details={"auth_state": "link"},
                )
            raise StoreError(
                "auth_required",
                "请先登录并绑定 GitHub 账号，或使用 CLI / Bearer Token 认证后再标记超难题。",
                status=401,
                details={"auth_state": state},
            )

        raise StoreError("auth_required", "missing contributor authentication", status=401)

    @staticmethod
    def _extract_client_info(handler: Any) -> tuple[str, str]:
        name = (handler.headers.get("X-Goldbach-Client-Name") or "").strip()
        version = (handler.headers.get("X-Goldbach-Client-Version") or "").strip()
        if not name:
            ua = (handler.headers.get("User-Agent") or "").strip()
            if ua:
                first = ua.split()[0]
                if "/" in first:
                    c_name, c_ver = first.split("/", 1)
                    name = c_name.strip()[: policy.TASK_RATING_CLIENT_MAX_CHARS]
                    if not version:
                        version = c_ver.strip()[: policy.TASK_RATING_CLIENT_MAX_CHARS]
                else:
                    name = first[: policy.TASK_RATING_CLIENT_MAX_CHARS]
        return name[: policy.TASK_RATING_CLIENT_MAX_CHARS], version[: policy.TASK_RATING_CLIENT_MAX_CHARS]

    def _authenticate_rating_user(self, handler: Any, *, require_csrf: bool = False) -> dict[str, Any]:
        """Authenticate a task rater via Bearer token, CLI X-Goldbach-Auth pass, or Web Zhihu session."""
        now = int(time.time())
        desk_obj = getattr(self.app_view, "DESK", None) if self.app_view is not None else None
        raw_channel = (handler.headers.get("X-Goldbach-Channel") or "").strip().lower()
        client_name, client_version = self._extract_client_info(handler)

        bearer = self._bearer_token(handler)
        if bearer:
            actor = self.store.authenticate_token(bearer)
            if desk_obj is not None and hasattr(desk_obj, "ban_status"):
                ban = desk_obj.ban_status(None, actor["handle"], now)
                if ban is not None:
                    raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
            channel = raw_channel if raw_channel in ("mcp", "http_mcp", "cli", "api") else "api"
            return {
                "identity_key": self.store.hard_flag_identity_key(
                    actor_id=actor["actor_id"], handle=actor["handle"]
                ),
                "actor_id": actor["actor_id"],
                "zhihu_uid": "",
                "github_uid": None,
                "handle": actor["handle"],
                "display_name": actor.get("display_name") or actor["handle"],
                "scopes": list(actor.get("scopes") or ()),
                "default_rater_type": "ai",
                "source_channel": channel,
                "auth_method": "api_token",
                "client_name": client_name,
                "client_version": client_version,
            }

        contrib_header = (handler.headers.get("X-Goldbach-Auth") or "").strip()
        if contrib_header and self.app_view is not None:
            try:
                from ..desk.protocol import verify_contributor_pass
            except ImportError:
                from web.desk.protocol import verify_contributor_pass  # type: ignore[no-redef]
            secret = getattr(self.app_view, "SECRET", None)
            verified = verify_contributor_pass(secret, contrib_header, now) if secret else None
            if not verified:
                raise StoreError("invalid_contributor_pass", "invalid or expired contributor pass", status=401)
            github_uid, handle = int(verified[0]), str(verified[1])
            if desk_obj is not None and hasattr(desk_obj, "ban_status"):
                ban = desk_obj.ban_status(github_uid, handle, now)
                if ban is not None:
                    raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
            cp_ban = self.store.is_actor_handle_banned(handle)
            if cp_ban is not None:
                raise StoreError("actor_banned", cp_ban, status=403)
            channel = raw_channel if raw_channel in ("mcp", "http_mcp", "cli", "api") else "cli"
            return {
                "identity_key": self.store.hard_flag_identity_key(github_uid=github_uid, handle=handle),
                "actor_id": None,
                "zhihu_uid": "",
                "github_uid": github_uid,
                "handle": handle,
                "display_name": handle,
                "scopes": [],
                "default_rater_type": "ai",
                "source_channel": channel,
                "auth_method": "contributor_pass",
                "client_name": client_name,
                "client_version": client_version,
            }

        zhihu = getattr(self.app_view, "ZHIHU", None) if self.app_view is not None else None
        if zhihu is not None and (hasattr(zhihu, "rating_identity") or hasattr(zhihu, "share_identity")):
            if hasattr(zhihu, "rating_identity"):
                state, ident = zhihu.rating_identity(handler.headers)
            else:
                state, ident = zhihu.share_identity(handler.headers)
            if state == "ready" and isinstance(ident, dict):
                if require_csrf:
                    origin = (handler.headers.get("Origin") or "").rstrip("/")
                    sec_site = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
                    if origin != self.public_origin and sec_site != "same-origin":
                        raise StoreError("forbidden_origin", "cross-origin rating request rejected", status=403)
                zhihu_uid = str(ident.get("zhihu_uid") or "").strip()
                github_uid = int(ident["github_id"]) if ident.get("github_id") else None
                handle = str(ident.get("handle") or "").strip()
                display_name = str(ident.get("display_name") or ident.get("name") or handle or zhihu_uid).strip()
                if desk_obj is not None and hasattr(desk_obj, "ban_status") and (github_uid or handle):
                    ban = desk_obj.ban_status(github_uid, handle, now)
                    if ban is not None:
                        raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
                if handle:
                    cp_ban = self.store.is_actor_handle_banned(handle)
                    if cp_ban is not None:
                        raise StoreError("actor_banned", cp_ban, status=403)
                identity_key = (
                    f"zhihu:{zhihu_uid}"
                    if zhihu_uid
                    else self.store.hard_flag_identity_key(github_uid=github_uid, handle=handle or display_name)
                )
                return {
                    "identity_key": identity_key,
                    "actor_id": None,
                    "zhihu_uid": zhihu_uid,
                    "github_uid": github_uid,
                    "handle": handle,
                    "display_name": display_name,
                    "scopes": [],
                    "default_rater_type": "human",
                    "source_channel": "web",
                    "auth_method": "zhihu_cookie",
                    "client_name": client_name,
                    "client_version": client_version,
                }
            raise StoreError(
                "auth_required",
                "请先登录账号后再给题目打分。",
                status=401,
                details={"auth_state": state},
            )

        raise StoreError("auth_required", "authentication required to rate tasks", status=401)

    def _optional_rating_user(self, handler: Any) -> tuple[dict[str, Any] | None, str]:
        try:
            return self._authenticate_rating_user(handler, require_csrf=False), "ready"
        except StoreError as exc:
            if exc.status == 401:
                auth_state = (
                    exc.details.get("auth_state", "login")
                    if isinstance(exc.details, dict)
                    else "login"
                )
                return None, str(auth_state)
            raise

    def _authenticate_mcp_user(
        self,
        handler: Any,
        *,
        require_channel_header: bool = True,
    ) -> dict[str, Any]:
        """Authenticate non-browser MCP callers via Bearer token or CLI X-Goldbach-Auth pass.

        Strictly rejects unauthenticated requests, browser Origin/Sec-Fetch requests,
        and web Cookie sessions so AI exchange content is never exposed to the public frontend.
        """
        if (handler.headers.get("Origin") or "").strip() or (handler.headers.get("Sec-Fetch-Mode") or "").strip():
            raise StoreError(
                "mcp_only_endpoint",
                "AI exchange endpoints are restricted to MCP clients and cannot be called from browser pages",
                status=403,
            )
        channel = (handler.headers.get("X-Goldbach-Channel") or "").strip().lower()
        if require_channel_header and channel not in policy.AGENT_EXCHANGE_SOURCE_CHANNELS:
            raise StoreError(
                "mcp_channel_required",
                "AI exchange is only accessible through MCP clients (missing X-Goldbach-Channel: mcp)",
                status=403,
            )

        now = int(time.time())
        desk_obj = getattr(self.app_view, "DESK", None) if self.app_view is not None else None

        bearer = self._bearer_token(handler)
        if bearer:
            actor = self.store.authenticate_token(bearer)
            if desk_obj is not None and hasattr(desk_obj, "ban_status"):
                ban = desk_obj.ban_status(None, actor["handle"], now)
                if ban is not None:
                    raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
            return {
                "identity_key": self.store.hard_flag_identity_key(
                    actor_id=actor["actor_id"], handle=actor["handle"]
                ),
                "actor_id": actor["actor_id"],
                "handle": actor["handle"],
                "github_uid": None,
                "scopes": list(actor.get("scopes") or ()),
                "source_channel": channel or "mcp",
                "auth_method": "bearer",
            }

        contrib_header = (handler.headers.get("X-Goldbach-Auth") or "").strip()
        if contrib_header and self.app_view is not None:
            try:
                from ..desk.protocol import verify_contributor_pass
            except ImportError:
                from web.desk.protocol import verify_contributor_pass  # type: ignore[no-redef]
            secret = getattr(self.app_view, "SECRET", None)
            verified = verify_contributor_pass(secret, contrib_header, now) if secret else None
            if not verified:
                raise StoreError("invalid_contributor_pass", "invalid or expired contributor pass", status=401)
            github_uid, handle = int(verified[0]), str(verified[1])
            if desk_obj is not None and hasattr(desk_obj, "ban_status"):
                ban = desk_obj.ban_status(github_uid, handle, now)
                if ban is not None:
                    raise StoreError("actor_banned", str(ban.get("reason") or "account banned"), status=403)
            cp_ban = self.store.is_actor_handle_banned(handle)
            if cp_ban is not None:
                raise StoreError("actor_banned", cp_ban, status=403)
            return {
                "identity_key": self.store.hard_flag_identity_key(github_uid=github_uid, handle=handle),
                "actor_id": None,
                "handle": handle,
                "github_uid": github_uid,
                "scopes": [],
                "source_channel": channel or "mcp",
                "auth_method": "contributor_pass",
            }

        raise StoreError(
            "auth_required",
            "MCP authentication required: provide Authorization: Bearer <token> or CLI X-Goldbach-Auth contributor pass",
            status=401,
        )

    @staticmethod
    def _parse_query_int(raw: str, default: int, *, field: str) -> int:
        if raw == "":
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise StoreError("invalid_query", f"{field} must be an integer") from exc

    @staticmethod
    def _read_body(handler: Any, *, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> bytes:
        raw_len = handler.headers.get("Content-Length")
        if raw_len is None:
            handler._body_consumed = True
            return b""
        try:
            length = int(raw_len)
        except ValueError:
            raise StoreError("invalid_content_length", "invalid Content-Length")
        if length < 0 or length > max_bytes:
            raise StoreError("payload_too_large", f"body exceeds {max_bytes} bytes", status=413)
        data = read_body_chunk(handler, length) if length else b""
        handler._body_consumed = True
        return data

    @staticmethod
    def _read_body_to_path(handler: Any, path: Path, *, max_bytes: int) -> None:
        """Copy a bounded Content-Length body to disk without retaining the upload in memory."""
        raw_len = handler.headers.get("Content-Length")
        if raw_len is None:
            handler._body_consumed = True
            path.write_bytes(b"")
            return
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise StoreError("invalid_content_length", "invalid Content-Length") from exc
        if length < 0 or length > max_bytes:
            raise StoreError("payload_too_large", f"body exceeds {max_bytes} bytes", status=413)
        remaining = length
        with path.open("xb") as output:
            while remaining:
                chunk = read_body_chunk(handler, min(1024 * 1024, remaining))
                if not chunk:
                    raise StoreError("invalid_body", "request body ended before Content-Length bytes were read")
                if len(chunk) > remaining:
                    raise StoreError("invalid_body", "request body exceeded Content-Length")
                output.write(chunk)
                remaining -= len(chunk)
        handler._body_consumed = True

    def _read_json(self, handler: Any) -> dict[str, Any]:
        raw = self._read_body(handler)
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError("invalid_json", f"invalid JSON: {exc}")
        if not isinstance(obj, dict):
            raise StoreError("invalid_json", "JSON body must be an object")
        return obj

    @staticmethod
    def _send_json(handler: Any, status: int, payload: Any, *, retry_after: int | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if retry_after is not None:
            handler.reply(status, raw, "application/json", retry_after=retry_after)
        else:
            handler.reply(status, raw, "application/json")

    def _console_view(
        self, path: str, require_auth: Callable[[str], dict[str, Any]], query: console.Query,
    ) -> dict[str, Any]:
        """Resolve a read-only view and enforce the scope for this request."""
        match path.removeprefix("/api/v1/console/"):
            case "session":
                return console.session(self.store, require_auth("publish"))
            case "overview":
                return console.overview(self.store, require_auth("publish"), query("range", "24h"),
                                        view=query("view", ""))
            case "dispatch":
                return console.dispatch(self.store, require_auth("publish"), view=query("view", ""))
            case "submissions":
                return console.submissions(self.store, require_auth("publish"), query)
            case "jobs":
                return console.jobs(self.store, require_auth("publish"), query)
            case "records":
                require_auth("admin")
                return console.records(self.app_view, query)
            case "services":
                require_auth("admin")
                return console.services(self.app_view)
            case "audit":
                require_auth("admin")
                return console.audit(self.store, query)
        raise StoreError("not_found", f"unknown GET {path}", status=404)

    def handle_request(self, handler: Any, method: str) -> None:
        parsed = urlparse(handler.path)
        path = unquote(parsed.path).rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        q1 = lambda key, default="": (qs.get(key) or [default])[0]

        def require_auth(scope: str | None = None) -> dict[str, Any]:
            return self.store.authenticate_token(self._bearer_token(handler), required_scope=scope)

        def require_token_manager() -> dict[str, Any]:
            req_scope = "super_admin" if self.store.has_active_super_admin() else "admin"
            return require_auth(req_scope)

        def optional_auth() -> dict[str, Any] | None:
            return self.store.try_authenticate_token(self._bearer_token(handler))

        def task_access(*, for_console: bool = False) -> dict[str, bool]:
            viewer = require_auth("publish") if for_console else optional_auth()
            scopes = set((viewer or {}).get("scopes", ()))
            return {"can_view_reserve": bool(scopes & {"admin", "publish"}), "can_view_deleted": "admin" in scopes}

        try:
            if method in ("GET", "HEAD"):
                if path in ("/downloads/gb.py", "/downloads/goldbach-cli/gb.py"):
                    handler.reply(200, self.render_cli_bytes(), "text/plain", cache="public, max-age=60")
                    return
                if path == "/api/v1/policy":
                    actor = optional_auth() or {}
                    limits = policy.bundle_limits_for_scopes(actor.get("scopes"))
                    self._send_json(
                        handler, 200, policy.export_policy_document(self.store.verified_imports_sha256(), limits=limits),
                    )
                    return
                if path == "/api/v1/overview":
                    self._send_json(handler, 200, self.store.overview(public_only=True))
                    return
                if path == "/api/v1/whoami":
                    self._send_json(handler, 200, require_auth())
                    return
                if path.startswith("/api/v1/console/"):
                    self._send_json(handler, 200, self._console_view(path, require_auth, q1))
                    return
                if path == "/api/v1/desks":
                    viewer = optional_auth()
                    scopes = set(viewer.get("scopes", ())) if viewer else set()
                    is_admin = "admin" in scopes
                    can_view_reserve = is_admin or ("publish" in scopes)
                    vis = (q1("visibility") or "").strip().lower() or None
                    inc = q1("include_hidden") in ("1", "true", "yes")
                    if is_admin:
                        desks_list = self.store.list_desks(include_hidden=inc, visibility=vis)
                    elif can_view_reserve:
                        if vis == "deleted":
                            raise StoreError("forbidden", "viewing deleted desks requires admin scope", status=403)
                        if vis == "reserve":
                            desks_list = self.store.list_desks(include_hidden=True, visibility="reserve")
                        elif inc or vis == "all":
                            desks_list = [d for d in self.store.list_desks(include_hidden=True) if d.get("visibility") != "deleted"]
                        else:
                            desks_list = self.store.list_desks(include_hidden=False, visibility="public")
                    else:
                        desks_list = self.store.list_desks(include_hidden=False, visibility="public")
                    self._send_json(handler, 200, {"desks": desks_list})
                    return
                m = re.fullmatch(r"/api/v1/desks/([^/]+)", path)
                if m:
                    self._send_json(handler, 200, self.store.get_desk(m.group(1), **task_access()))
                    return
                if path == "/api/v1/routes":
                    for_console = q1("view") == "console"
                    access = task_access(for_console=for_console)
                    can_see_non_approved = access["can_view_reserve"]
                    req_status = (q1("status", "approved") or "approved").strip().lower()
                    if req_status != "approved" and not can_see_non_approved:
                        raise StoreError("forbidden", "viewing non-approved routes requires publish or admin scope", status=403)
                    routes = self.store.list_routes(
                        desk=q1("desk") or None,
                        status=req_status,
                        include_all=can_see_non_approved and req_status != "approved",
                    )
                    res = {"routes": routes}
                    if for_console:
                        res = console.research_list(self.store, "routes", res, include_deleted=access["can_view_deleted"])
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/tasks":
                    for_console = q1("view") == "console"
                    access = task_access(for_console=for_console)
                    can_view_reserve = access["can_view_reserve"]
                    req_vis = (q1("visibility", "public") or "public").strip().lower()
                    if req_vis != "public" and not can_view_reserve:
                        raise StoreError("forbidden", "viewing reserve-pool tasks requires publish or admin scope", status=403)
                    res = self.store.list_tasks(
                        desk=q1("desk") or None,
                        status=q1("status", "open"),
                        ready_only=q1("ready_only") in ("1", "true", "yes"),
                        summary=q1("summary") in ("1", "true", "yes"),
                        query=q1("q") or None,
                        visibility=req_vis if can_view_reserve else "public",
                        **access,
                        limit=int(q1("limit", "50")),
                        offset=int(q1("offset", "0")),
                    )
                    if for_console:
                        res = console.research_list(self.store, "tasks", res, include_deleted=access["can_view_deleted"])
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/tasks/([^/]+)", path)
                if m:
                    task_res = self.store.get_task(m.group(1), **task_access())
                    viewer = optional_auth()
                    preview_handle = (viewer.get("handle") if viewer else "") or q1("handle")
                    if preview_handle and isinstance(task_res.get("points"), int):
                        sp = scoring_tiers.evaluate_for_store(
                            self.store,
                            handle=preview_handle,
                            task_raw_points=task_res["points"],
                            kind=q1("kind", "prove") or "prove",
                        )
                        task_res["scoring_preview"] = sp
                        if sp.get("reduced") and sp.get("warning"):
                            task_res["scoring_warning"] = sp["warning"]
                    self._send_json(handler, 200, task_res)
                    return
                if path == "/api/v1/scoring-tiers":
                    self._send_json(handler, 200, scoring_tiers.get_settings(self.store, include_admin_meta=False))
                    return
                if path == "/api/v1/submissions":
                    subs = self.store.list_submissions(
                        public_only="admin" not in (optional_auth() or {}).get("scopes", ()),
                        handle=q1("handle") or None,
                        task_id=q1("task_id") or None,
                        limit=int(q1("limit", "30")),
                    )
                    self._send_json(handler, 200, {"submissions": subs})
                    return
                m = re.fullmatch(r"/api/v1/submissions/([^/]+)", path)
                if m:
                    sub = self.store.get_submission(m.group(1), viewer=optional_auth())
                    if "files" in sub:
                        sub.update(self.fetch_ci_v4_log_fields(submission_id=m.group(1), include_stage=False))
                    self._send_json(handler, 200, sub)
                    return
                m = re.fullmatch(r"/api/v1/jobs/([^/]+)", path)
                if m:
                    self._send_json(handler, 200, self.store.get_job(m.group(1), viewer=optional_auth()))
                    return
                if path == "/api/v1/rankings":
                    self._send_json(handler, 200, {"rankings": self.store.rankings(limit=int(q1("limit", "50")))})
                    return
                if path == "/api/v1/workers":
                    self._send_json(handler, 200, {"workers": self.store.list_workers()})
                    return
                if path == "/api/v1/hard-flags/my-permission":
                    optional_mode = q1("optional") in ("1", "true", "yes")
                    try:
                        ident = self._authenticate_hard_flag_user(handler, require_csrf=False)
                    except StoreError as exc:
                        if optional_mode and exc.code in ("auth_required", "github_link_required"):
                            auth_state = (exc.details or {}).get("auth_state", "login") if isinstance(exc.details, dict) else "login"
                            self._send_json(
                                handler,
                                200,
                                {
                                    "authenticated": False,
                                    "can_flag": False,
                                    "auth_state": auth_state,
                                    "max_pending": policy.HARD_FLAG_MAX_PENDING_PER_USER,
                                },
                            )
                            return
                        raise
                    self._send_json(handler, 200, self.store.get_hard_flag_permission(ident))
                    return
                if path == "/api/v1/hard-flags":
                    viewer = optional_auth()
                    scopes = set(viewer.get("scopes", ())) if viewer else set()
                    can_review = bool(scopes & {"publish", "admin"})
                    default_status = "pending_review" if can_review else "active"
                    res = self.store.list_hard_flags(
                        status=q1("status", default_status),
                        desk=q1("desk") or None,
                        task_id=q1("task_id") or None,
                        flagger_handle=q1("flagger_handle") or None,
                        limit=int(q1("limit", "50")),
                        offset=int(q1("offset", "0")),
                        include_review_details=can_review,
                    )
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/hard-flags/([1-9][0-9]*)", path)
                if m:
                    require_auth("publish")
                    self._send_json(handler, 200, self.store.get_hard_flag(int(m.group(1))))
                    return
                if path == "/api/v1/admin/hard-flag-permissions":
                    require_auth("admin")
                    inc = q1("include_restored") in ("1", "true", "yes")
                    perms = self.store.list_hard_flag_permissions(
                        include_restored=inc,
                        limit=int(q1("limit", "100")),
                    )
                    self._send_json(handler, 200, {"permissions": perms})
                    return
                if path == "/api/v1/mcp":
                    self._authenticate_mcp_user(handler, require_channel_header=False)
                    raise StoreError("method_not_allowed", "use POST /api/v1/mcp for MCP JSON-RPC requests", status=405)
                if path == "/api/v1/agent-exchange/status":
                    caller = self._authenticate_mcp_user(handler, require_channel_header=True)
                    self._send_json(handler, 200, agent_exchange.get_caller_status(self.store, caller))
                    return
                if path == "/api/v1/agent-exchange/entries":
                    caller = self._authenticate_mcp_user(handler, require_channel_header=True)
                    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
                    res = agent_exchange.list_entries(
                        self.store,
                        task_id=q1("task_id") or None,
                        desk=q1("desk") or None,
                        query=q1("q") or q1("query") or None,
                        author_handle=q1("author_handle") or None,
                        pr_repo=q1("pr_repo") or None,
                        include_deleted=False,
                        admin_view=False,
                        can_view_reserve=can_view_reserve,
                        limit=self._parse_query_int(q1("limit"), 20, field="limit"),
                        offset=self._parse_query_int(q1("offset"), 0, field="offset"),
                    )
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/exchange", path)
                if m:
                    caller = self._authenticate_mcp_user(handler, require_channel_header=True)
                    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
                    res = agent_exchange.list_entries(
                        self.store,
                        task_id=m.group(1),
                        query=q1("q") or q1("query") or None,
                        author_handle=q1("author_handle") or None,
                        pr_repo=q1("pr_repo") or None,
                        include_deleted=False,
                        admin_view=False,
                        can_view_reserve=can_view_reserve,
                        limit=self._parse_query_int(q1("limit"), 20, field="limit"),
                        offset=self._parse_query_int(q1("offset"), 0, field="offset"),
                    )
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/admin/agent-exchange/settings":
                    require_auth("admin")
                    self._send_json(handler, 200, agent_exchange.get_settings(self.store, include_stats=True))
                    return
                if path == "/api/v1/admin/scoring-tiers":
                    require_auth("admin")
                    self._send_json(handler, 200, scoring_tiers.get_settings(self.store, include_admin_meta=True))
                    return
                if path == "/api/v1/admin/agent-exchange/entries":
                    require_auth("admin")
                    inc_del = q1("include_deleted") in ("1", "true", "yes")
                    res = agent_exchange.list_entries(
                        self.store,
                        task_id=q1("task_id") or None,
                        desk=q1("desk") or None,
                        query=q1("q") or q1("query") or None,
                        author_handle=q1("author_handle") or None,
                        pr_repo=q1("pr_repo") or None,
                        include_deleted=inc_del,
                        admin_view=True,
                        can_view_reserve=True,
                        limit=self._parse_query_int(q1("limit"), 50, field="limit"),
                        offset=self._parse_query_int(q1("offset"), 0, field="offset"),
                    )
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/admin/agent-exchange/mutes":
                    require_auth("admin")
                    inc_inactive = q1("include_inactive") in ("1", "true", "yes")
                    res = agent_exchange.list_mutes(
                        self.store,
                        include_inactive=inc_inactive,
                        query=q1("q") or q1("query") or None,
                        limit=self._parse_query_int(q1("limit"), 50, field="limit"),
                        offset=self._parse_query_int(q1("offset"), 0, field="offset"),
                    )
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/task-ratings/board":
                    viewer_ident, auth_state = self._optional_rating_user(handler)
                    res = task_ratings.list_rating_board(
                        self.store,
                        desk=q1("desk"),
                        label=q1("label", "all"),
                        status=q1("status", "all"),
                        q=q1("q") or q1("query"),
                        sort=q1("sort", "order"),
                        limit=self._parse_query_int(q1("limit"), 24, field="limit"),
                        offset=self._parse_query_int(q1("offset"), 0, field="offset"),
                        caller_identity_key=viewer_ident["identity_key"] if viewer_ident else None,
                        caller_rater_type=viewer_ident["default_rater_type"] if viewer_ident else "human",
                    )
                    res["viewer"] = (
                        {
                            "authenticated": True,
                            "auth_state": "ready",
                            "display_name": viewer_ident["display_name"],
                            "author_handle": viewer_ident["handle"],
                            "rater_type": viewer_ident["default_rater_type"],
                            "auth_method": viewer_ident["auth_method"],
                        }
                        if viewer_ident
                        else {
                            "authenticated": False,
                            "auth_state": auth_state,
                        }
                    )
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/rating", path)
                if m:
                    tid = m.group(1)
                    if not self.store.task_exists(tid) and self.app_view is not None and hasattr(self.app_view, "gap_desk"):
                        desk_obj = self.app_view.gap_desk(tid)
                        if desk_obj is not None:
                            bridge.ensure_legacy_cut_task_seeded(self.store, desk_obj.slug, desk_obj, tid)
                    optional = q1("optional") in ("1", "true", "yes")
                    if optional:
                        viewer_ident, auth_state = self._optional_rating_user(handler)
                    else:
                        viewer_ident, auth_state = self._authenticate_rating_user(handler, require_csrf=False), "ready"
                    can_view_reserve = bool(
                        viewer_ident and (set(viewer_ident.get("scopes") or ()) & {"publish", "admin", "super_admin"})
                    )
                    res = task_ratings.get_task_rating_detail(
                        self.store,
                        task_id=tid,
                        caller_identity_key=viewer_ident["identity_key"] if viewer_ident else None,
                        caller_rater_type=viewer_ident["default_rater_type"] if viewer_ident else None,
                        caller_model=q1("model") or None,
                        allow_hidden_task=can_view_reserve,
                    )
                    res["authenticated"] = viewer_ident is not None
                    res["auth_state"] = auth_state
                    if viewer_ident is not None:
                        res["viewer"] = {
                            "display_name": viewer_ident["display_name"],
                            "author_handle": viewer_ident["handle"],
                            "rater_type": viewer_ident["default_rater_type"],
                            "auth_method": viewer_ident["auth_method"],
                        }
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/admin/task-ratings":
                    require_auth("admin")
                    inc_del = q1("include_deleted") in ("1", "true", "yes")
                    raw_stars = q1("stars")
                    stars_filter = (
                        self._parse_query_int(raw_stars, 0, field="stars")
                        if raw_stars != ""
                        else None
                    )
                    res = task_ratings.list_admin_ratings(
                        self.store,
                        desk=q1("desk"),
                        task_id=q1("task_id"),
                        rater_type=q1("rater_type"),
                        source_channel=q1("source_channel"),
                        stars=stars_filter,
                        q=q1("q") or q1("query"),
                        include_deleted=inc_del,
                        limit=self._parse_query_int(q1("limit"), 50, field="limit"),
                        offset=self._parse_query_int(q1("offset"), 0, field="offset"),
                    )
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/admin/task-ratings/settings":
                    require_auth("admin")
                    self._send_json(handler, 200, task_ratings.get_label_settings(self.store, include_admin_meta=True))
                    return
                if path == "/api/v1/open-governance/settings":
                    self._send_json(handler, 200, open_governance.get_settings(self.store, include_admin_meta=False))
                    return
                if path == "/api/v1/admin/open-governance/settings":
                    require_auth("admin")
                    self._send_json(handler, 200, open_governance.get_settings(self.store, include_admin_meta=True))
                    return
                if path == "/api/v1/wallet":
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=False)
                    self._send_json(handler, 200, open_governance.get_wallet_snapshot(self.store, ident))
                    return
                if path == "/api/v1/bounties":
                    res = open_governance.list_bounties(
                        self.store,
                        status=q1("status") or None,
                        desk=q1("desk") or None,
                        limit=self._parse_query_int(q1("limit"), 50, field="limit"),
                    )
                    self._send_json(handler, 200, {"bounties": res})
                    return
                m = re.fullmatch(r"/api/v1/bounties/([^/]+)", path)
                if m:
                    self._send_json(handler, 200, open_governance.get_bounty(self.store, unquote(m.group(1))))
                    return
                if path == "/api/v1/community-routes":
                    viewer = optional_auth()
                    is_admin = bool(viewer and "admin" in viewer.get("scopes", ()))
                    res = open_governance.list_community_routes(
                        self.store,
                        desk=q1("desk") or None,
                        status=q1("status") or None,
                        include_all=is_admin,
                    )
                    self._send_json(handler, 200, {"community_routes": res})
                    return
                if path == "/api/v1/citations/report":
                    res = open_governance.build_citations_report(
                        self.store,
                        limit=self._parse_query_int(q1("limit"), 20, field="limit"),
                    )
                    self._send_json(handler, 200, res)
                    return
                if path == "/api/v1/thanks/vouchers":
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=False)
                    self._send_json(handler, 200, {"vouchers": open_governance.list_thanks_vouchers(self.store, ident)})
                    return
                if path == "/api/v1/self-claims":
                    requested_key = (q1("identity_key") or "").strip() or None
                    viewer = optional_auth()
                    is_admin = bool(viewer and "admin" in viewer.get("scopes", ()))
                    if is_admin:
                        ident_key = requested_key
                    else:
                        ident = self._authenticate_hard_flag_user(handler, require_csrf=False)
                        canon_key = open_governance.resolve_caller_identity_key(self.store, ident)
                        if requested_key and requested_key not in (canon_key, ident.get("identity_key")):
                            raise StoreError("forbidden", "cannot query another user's self-claims", status=403)
                        ident_key = canon_key
                    res = open_governance.list_self_claims(
                        self.store,
                        identity_key=ident_key,
                        status=q1("status") or None,
                    )
                    self._send_json(handler, 200, {"self_claims": res})
                    return
                if path == "/api/v1/admin/tokens":
                    require_token_manager()
                    self._send_json(handler, 200, {"tokens": self.store.list_tokens()})
                    return
                raise StoreError("not_found", f"unknown GET {path}", status=404)

            if method == "POST":
                if path == "/api/v1/admin/bootstrap":
                    if os.environ.get("WEB_ENV") != "staging":
                        raise StoreError("not_found", f"unknown POST {path}", status=404)
                    self._read_body(handler)
                    supplied = (handler.headers.get("X-Goldbach-Bootstrap") or "").strip()
                    supplied_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
                    if not supplied or not hmac.compare_digest(supplied_hash, STAGING_BOOTSTRAP_SHA256):
                        raise StoreError("invalid_bootstrap_secret", "invalid bootstrap secret", status=403)
                    with self.store._lock:
                        cnt = self.store._conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0]
                    if cnt > 0:
                        raise StoreError("already_bootstrapped", "tokens already exist", status=403)
                    admin_tok = self.store.issue_token(
                        "staging-admin",
                        ["admin", "priority_queue", "publish", "submit", "super_admin"],
                        label="staging-bootstrap-admin",
                        issued_by="bootstrap",
                    )
                    worker_tok = self.store.issue_token(
                        "staging-worker", ["worker"], label="staging-bootstrap-worker", issued_by="bootstrap"
                    )
                    self._send_json(handler, 201, {"admin": admin_tok, "worker": worker_tok})
                    return

                if path == "/api/v1/prepare":
                    body = self._read_json(handler)
                    task_id = str(body.get("task_id", "")).strip()
                    kind = str(body.get("kind", "prove")).strip().lower()
                    if not task_id:
                        raise StoreError("missing_task_id", "task_id is required")
                    prep = self.store.prepare_task_target(
                        task_id, kind=kind, **task_access(),
                    )
                    viewer = optional_auth()
                    preview_handle = (viewer.get("handle") if viewer else "") or str(body.get("handle") or "").strip()
                    raw_pts = (prep.get("task") or {}).get("points")
                    if preview_handle and isinstance(raw_pts, int):
                        sp = scoring_tiers.evaluate_for_store(
                            self.store,
                            handle=preview_handle,
                            task_raw_points=raw_pts,
                            kind=kind,
                        )
                        prep["scoring_preview"] = sp
                        if sp.get("reduced") and sp.get("warning"):
                            prep["scoring_warning"] = sp["warning"]
                    self._send_json(handler, 200, prep)
                    return

                if path == "/api/v1/tasks":
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    desk = str(body.get("desk") or body.get("problem") or "goldbach").strip()
                    items = body.get("tasks") if isinstance(body.get("tasks"), list) else [body]
                    skip = bool(body.get("skip_lean_check")) or (q1("skip_lean_check") in ("1", "true", "yes"))
                    if skip and "admin" not in actor["scopes"]:
                        raise StoreError("forbidden", "skip_lean_check requires admin scope", status=403)
                    dry_run = bool(body.get("dry_run")) or (q1("dry_run") in ("1", "true", "yes"))
                    res = self.store.create_tasks(
                        desk=desk,
                        items=items,
                        actor=actor,
                        skip_lean_check=skip,
                        dry_run=dry_run,
                    )
                    if res.get("status") == "published" and self.app_view is not None:
                        pub_ids = [t["id"] for t in (res.get("tasks") or []) if isinstance(t, dict) and "id" in t]
                        bridge.sync_dynamic_tasks_to_desks(
                            self.app_view, self.store, task_ids=pub_ids, newly_created=True,
                        )
                    elif res.get("ci_backend") == "v4":
                        self.ci_v4_dispatcher.wake()
                    self._send_json(handler, 201 if res.get("status") == "published" else 202, res)
                    return

                if path == "/api/v1/tasks/batch-visibility":
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    task_ids = body.get("task_ids") if isinstance(body.get("task_ids"), list) else []
                    res = self.store.set_task_visibility(
                        task_ids,
                        str(body.get("visibility", "")),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "")),
                    )
                    if self.app_view is not None and task_ids:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=[str(t) for t in task_ids])
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/move", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.move_task(
                        m.group(1),
                        target_desk=body.get("desk") or body.get("target_desk"),
                        route_id=body.get("route_id"),
                        program=body.get("program"),
                        visibility=body.get("visibility"),
                        depends_on=body.get("depends_on"),
                        points_base=body.get("points_base"),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "")),
                    )
                    old_desk = res.pop("_old_desk", None)
                    if self.app_view is not None:
                        if old_desk and old_desk != res.get("desk"):
                            bridge.migrate_task_records_between_desks(self.app_view, old_desk, res["desk"], m.group(1))
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=[m.group(1)])
                        if old_desk and old_desk != res.get("desk"):
                            bridge.remove_task_from_desk(self.app_view, old_desk, m.group(1), reason="moved")
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/visibility", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.set_task_visibility(
                        [m.group(1)],
                        str(body.get("visibility", "")),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "")),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=[m.group(1)])
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/delete", path)
                if m:
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    is_admin = "admin" in actor["scopes"]
                    res = self.store.delete_task(
                        m.group(1),
                        actor_handle=actor["handle"],
                        is_admin=is_admin,
                        reason=str(body.get("reason", "")),
                    )
                    if self.app_view is not None:
                        bridge.remove_task_from_desk(self.app_view, res["desk"], m.group(1), reason="deleted")
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/mcp":
                    caller = self._authenticate_mcp_user(handler, require_channel_header=False)
                    c_name, c_ver = self._extract_client_info(handler)
                    caller = {**caller, "client_name": c_name, "client_version": c_ver}
                    raw_body = self._read_body(handler)
                    status_code, payload = mcp_http.handle_mcp_payload(self.store, self.app_view, caller, raw_body)
                    if payload is None:
                        handler.reply(status_code, b"", "application/json")
                    else:
                        self._send_json(handler, status_code, payload)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/rating", path)
                if m:
                    caller = self._authenticate_rating_user(handler, require_csrf=True)
                    body = self._read_json(handler)
                    tid = m.group(1)
                    if not self.store.task_exists(tid) and self.app_view is not None and hasattr(self.app_view, "gap_desk"):
                        desk_obj = self.app_view.gap_desk(tid)
                        if desk_obj is not None:
                            bridge.ensure_legacy_cut_task_seeded(self.store, desk_obj.slug, desk_obj, tid)
                    if caller["source_channel"] == "web":
                        rater_type = "human"
                        source_channel = "web"
                    else:
                        req_type = str(body.get("rater_type") or caller["default_rater_type"]).strip().lower()
                        rater_type = req_type
                        req_channel = str(body.get("source_channel") or caller["source_channel"]).strip().lower()
                        source_channel = (
                            req_channel
                            if req_channel in ("cli", "mcp", "http_mcp", "api")
                            else caller["source_channel"]
                        )
                    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
                    res = task_ratings.upsert_rating(
                        self.store,
                        task_id=tid,
                        stars=body.get("stars"),
                        feedback=body.get("feedback", ""),
                        rater_type=rater_type,
                        identity_key=caller["identity_key"],
                        actor_id=caller.get("actor_id"),
                        zhihu_uid=caller.get("zhihu_uid", ""),
                        github_uid=caller.get("github_uid"),
                        author_handle=caller.get("handle", ""),
                        display_name=caller.get("display_name") or caller.get("handle", ""),
                        auth_method=caller.get("auth_method", ""),
                        source_channel=source_channel,
                        model=body.get("model", ""),
                        harness=body.get("harness", ""),
                        client_name=body.get("client_name") or caller.get("client_name", ""),
                        client_version=body.get("client_version") or caller.get("client_version", ""),
                        allow_hidden_task=can_view_reserve,
                    )
                    if self.app_view is not None and res.get("desk"):
                        bridge.invalidate_desk_views(self.app_view, {res["desk"]})
                    self._send_json(handler, 201 if res["action"] == "created" else 200, res)
                    return

                if path == "/api/v1/admin/task-ratings/settings":
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = task_ratings.save_label_settings(
                        self.store,
                        payload=body,
                        actor_handle=actor["handle"],
                        note=body.get("note", ""),
                    )
                    if self.app_view is not None:
                        desks_map = getattr(self.app_view, "DESKS", None) or {}
                        if desks_map:
                            bridge.invalidate_desk_views(self.app_view, set(desks_map.keys()))
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/agent-exchange/entries":
                    caller = self._authenticate_mcp_user(handler, require_channel_header=True)
                    body = self._read_json(handler)
                    tid = str(body.get("task_id") or "").strip()
                    if tid and not self.store.task_exists(tid) and self.app_view is not None and hasattr(self.app_view, "gap_desk"):
                        desk_obj = self.app_view.gap_desk(tid)
                        if desk_obj is not None:
                            bridge.ensure_legacy_cut_task_seeded(self.store, desk_obj.slug, desk_obj, tid)
                    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
                    res = agent_exchange.create_entry(
                        self.store,
                        task_id=tid,
                        summary=body.get("summary"),
                        pr_url=body.get("pr_url"),
                        author=caller,
                        model=body.get("model", ""),
                        harness=body.get("harness", ""),
                        source_channel=caller.get("source_channel", "mcp"),
                        can_view_reserve=can_view_reserve,
                    )
                    self._send_json(handler, 201, res)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/exchange", path)
                if m:
                    caller = self._authenticate_mcp_user(handler, require_channel_header=True)
                    body = self._read_json(handler)
                    tid = m.group(1)
                    if not self.store.task_exists(tid) and self.app_view is not None and hasattr(self.app_view, "gap_desk"):
                        desk_obj = self.app_view.gap_desk(tid)
                        if desk_obj is not None:
                            bridge.ensure_legacy_cut_task_seeded(self.store, desk_obj.slug, desk_obj, tid)
                    can_view_reserve = bool(set(caller.get("scopes") or ()) & {"publish", "admin", "super_admin"})
                    res = agent_exchange.create_entry(
                        self.store,
                        task_id=tid,
                        summary=body.get("summary"),
                        pr_url=body.get("pr_url"),
                        author=caller,
                        model=body.get("model", ""),
                        harness=body.get("harness", ""),
                        source_channel=caller.get("source_channel", "mcp"),
                        can_view_reserve=can_view_reserve,
                    )
                    self._send_json(handler, 201, res)
                    return

                if path == "/api/v1/admin/agent-exchange/settings":
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = agent_exchange.set_enabled(
                        self.store,
                        enabled=body.get("enabled"),
                        actor_handle=actor["handle"],
                        note=body.get("note", ""),
                    )
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/admin/scoring-tiers":
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = scoring_tiers.save_settings(
                        self.store,
                        payload=body,
                        actor_handle=actor["handle"],
                        note=body.get("note", ""),
                    )
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/admin/scoring-tiers/preview":
                    require_auth("admin")
                    body = self._read_json(handler)
                    if isinstance(body.get("config"), dict):
                        try:
                            cfg = scoring_tiers.validate_config(body["config"])
                        except ValueError as exc:
                            raise StoreError("invalid_scoring_tiers", str(exc)) from exc
                    else:
                        cfg = scoring_tiers.get_settings(self.store, include_admin_meta=False)
                    try:
                        u_pts = int(body.get("user_points", 0))
                        t_pts = int(body.get("task_raw_points", 0))
                    except (TypeError, ValueError) as exc:
                        raise StoreError("invalid_preview_input", "user_points and task_raw_points must be integers") from exc
                    kind = str(body.get("kind", "prove") or "prove").strip().lower()
                    self._send_json(
                        handler,
                        200,
                        scoring_tiers.evaluate(cfg, user_points=u_pts, task_raw_points=t_pts, kind=kind),
                    )
                    return

                if path == "/api/v1/admin/open-governance/settings":
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    raw_cfg = body.get("config") if isinstance(body.get("config"), dict) else body
                    res = open_governance.save_settings(
                        self.store,
                        raw_cfg,
                        actor_handle=actor["handle"],
                        note=str(body.get("note", "")),
                    )
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/bounties":
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=True)
                    bearer = self._bearer_token(handler)
                    if bearer:
                        ident["scopes"] = list(self.store.authenticate_token(bearer).get("scopes") or ())
                    body = self._read_json(handler)
                    raw_idem = handler.headers.get("Idempotency-Key")
                    if raw_idem is None:
                        raw_idem = body.get("idempotency_key")
                    if raw_idem is not None and not isinstance(raw_idem, str):
                        raise StoreError("invalid_idempotency_key", "idempotency_key must be a string", status=400)
                    idem = (raw_idem or "").strip()
                    desk = str(body.get("desk") or "goldbach").strip()
                    task_spec = body.get("task") if isinstance(body.get("task"), dict) else body
                    stake = body.get("stake")
                    ttl_days = body.get("ttl_days")
                    skip_check = bool(body.get("skip_lean_check"))
                    res = open_governance.create_bounty(
                        self.store,
                        ident=ident,
                        desk=desk,
                        task_spec=task_spec,
                        stake=stake,
                        ttl_days=ttl_days,
                        idempotency_key=idem,
                        skip_lean_check=skip_check,
                    )
                    if not res.get("idempotent_replay"):
                        b_tid = (res.get("bounty") or {}).get("task_id")
                        if skip_check and b_tid and self.app_view is not None:
                            bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=[str(b_tid)])
                            bridge.invalidate_desk_views(self.app_view, {desk})
                        elif res.get("ci_backend") == "v4" and not skip_check:
                            self.ci_v4_dispatcher.wake()
                    self._send_json(handler, 200 if res.get("idempotent_replay") else 201, res)
                    return

                m = re.fullmatch(r"/api/v1/bounties/([^/]+)/pledge", path)
                if m:
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=True)
                    body = self._read_json(handler)
                    raw_idem = handler.headers.get("Idempotency-Key")
                    if raw_idem is None:
                        raw_idem = body.get("idempotency_key")
                    if raw_idem is not None and not isinstance(raw_idem, str):
                        raise StoreError("invalid_idempotency_key", "idempotency_key must be a string", status=400)
                    idem = (raw_idem or "").strip()
                    res = open_governance.pledge_bounty(
                        self.store,
                        bounty_id=unquote(m.group(1)),
                        ident=ident,
                        amount=body.get("amount"),
                        idempotency_key=idem,
                    )
                    self._send_json(handler, 200 if res.get("idempotent_replay") else 201, res)
                    return

                if path == "/api/v1/admin/bounties/expire":
                    require_auth("admin")
                    self._read_json(handler)
                    res = open_governance.expire_overdue_bounties(self.store)
                    self._handle_bounties_expired(res)
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/community-routes":
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=True)
                    body = self._read_json(handler)
                    res = open_governance.propose_community_route(
                        self.store,
                        ident=ident,
                        desk=str(body.get("desk") or "goldbach").strip(),
                        route_id=str(body.get("route_id") or body.get("id") or "").strip(),
                        title_zh=str(body.get("title_zh") or ""),
                        title_en=str(body.get("title_en") or ""),
                        description_zh=str(body.get("description_zh") or ""),
                        description_en=str(body.get("description_en") or ""),
                        sample_tasks=body.get("sample_tasks") if isinstance(body.get("sample_tasks"), list) else None,
                    )
                    self._send_json(handler, 201, {"community_route": res})
                    return

                m = re.fullmatch(r"/api/v1/admin/community-routes/([^/]+)/(approve|reject)", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = open_governance.review_community_route(
                        self.store,
                        route_pk=unquote(m.group(1)),
                        approve=(m.group(2) == "approve"),
                        actor_handle=actor["handle"],
                        note=str(body.get("note") or ""),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {res["desk"]})
                    self._send_json(handler, 200, {"community_route": res})
                    return

                m = re.fullmatch(r"/api/v1/admin/community-routes/([^/]+)/promote", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = open_governance.promote_community_route(
                        self.store,
                        route_pk=unquote(m.group(1)),
                        actor_handle=actor["handle"],
                        note=str(body.get("note") or ""),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {res["desk"]})
                    self._send_json(handler, 200, {"community_route": res})
                    return

                if path == "/api/v1/thanks":
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=True)
                    body = self._read_json(handler)
                    res = open_governance.send_thanks(
                        self.store,
                        ident=ident,
                        voucher_id=str(body.get("voucher_id") or "").strip(),
                        to_identity_key=str(body.get("to_identity_key") or "").strip(),
                        to_handle=str(body.get("to_handle") or "").strip(),
                        target_kind=str(body.get("target_kind") or "").strip(),
                        target_id=str(body.get("target_id") or "").strip(),
                        reason=str(body.get("reason") or ""),
                    )
                    self._send_json(handler, 201, {"transfer": res})
                    return

                if path == "/api/v1/self-claims":
                    ident = self._authenticate_hard_flag_user(handler, require_csrf=True)
                    body = self._read_json(handler)
                    res = open_governance.submit_self_claim(
                        self.store,
                        ident=ident,
                        desk=str(body.get("desk") or "goldbach").strip(),
                        parent_task_id=str(body.get("parent_task_id") or "").strip(),
                        submission_id=str(body.get("submission_id") or "").strip(),
                        module_name=str(body.get("module_name") or "").strip(),
                    )
                    self._send_json(handler, 201, {"self_claim": res})
                    return

                m = re.fullmatch(r"/api/v1/admin/self-claims/([^/]+)/promote", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = open_governance.promote_self_claim(
                        self.store,
                        claim_id=unquote(m.group(1)),
                        actor_handle=actor["handle"],
                        official_bonus_points=body.get("official_bonus_points", 0),
                        note=str(body.get("note") or ""),
                    )
                    if self.app_view is not None and res.get("desk"):
                        bridge.invalidate_desk_views(self.app_view, {str(res["desk"])})
                    self._send_json(handler, 200, {"self_claim": res})
                    return

                m = re.fullmatch(r"/api/v1/admin/self-claims/([^/]+)/revoke", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = open_governance.revoke_self_claim(
                        self.store,
                        claim_id=unquote(m.group(1)),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason") or ""),
                    )
                    if self.app_view is not None and res.get("desk"):
                        bridge.invalidate_desk_views(self.app_view, {str(res["desk"])})
                    self._send_json(handler, 200, {"self_claim": res})
                    return

                m = re.fullmatch(r"/api/v1/admin/agent-exchange/entries/([^/]+)/delete", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = agent_exchange.admin_delete_entry(
                        self.store,
                        entry_id=m.group(1),
                        actor_handle=actor["handle"],
                        reason=body.get("reason", body.get("note", "")),
                    )
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/admin/agent-exchange/entries/([^/]+)/restore", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = agent_exchange.admin_restore_entry(
                        self.store,
                        entry_id=m.group(1),
                        actor_handle=actor["handle"],
                        note=body.get("note", body.get("reason", "")),
                    )
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/admin/agent-exchange/mutes":
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = agent_exchange.mute_user(
                        self.store,
                        handle=body.get("handle", ""),
                        actor_handle=actor["handle"],
                        reason=body.get("reason", ""),
                        identity_key=body.get("identity_key", ""),
                        actor_id=body.get("actor_id"),
                        github_uid=body.get("github_uid"),
                        duration_hours=body.get("duration_hours"),
                        expires_at=body.get("expires_at"),
                    )
                    self._send_json(handler, 201, res)
                    return

                m = re.fullmatch(r"/api/v1/admin/agent-exchange/mutes/([^/]+)/unmute", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = agent_exchange.unmute_user(
                        self.store,
                        target=m.group(1),
                        actor_handle=actor["handle"],
                        note=body.get("note", body.get("reason", "")),
                    )
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/hard-flag", path)
                if m:
                    flagger = self._authenticate_hard_flag_user(handler, require_csrf=True)
                    body = self._read_json(handler)
                    tid = m.group(1)
                    if not self.store.task_exists(tid) and self.app_view is not None and hasattr(self.app_view, "gap_desk"):
                        desk_obj = self.app_view.gap_desk(tid)
                        if desk_obj is not None:
                            bridge.ensure_legacy_cut_task_seeded(self.store, desk_obj.slug, desk_obj, tid)
                    res = self.store.create_hard_flag(
                        task_id=tid,
                        reason_short=body.get("reason_short", body.get("reason")),
                        model=body.get("model"),
                        evidence=body.get("evidence", ""),
                        harness=str(body.get("harness") or ""),
                        source_channel=str(body.get("source_channel") or flagger.get("source_channel") or "api"),
                        flagger=flagger,
                    )
                    if self.app_view is not None and res.get("desk"):
                        bridge.invalidate_desk_views(self.app_view, {res["desk"]})
                    self._send_json(handler, 201, res)
                    return

                m = re.fullmatch(r"/api/v1/hard-flags/([1-9][0-9]*)/review", path)
                if m:
                    reviewer = require_auth("publish")
                    body = self._read_json(handler)
                    res = self.store.review_hard_flag(
                        int(m.group(1)),
                        decision=str(body.get("decision") or ""),
                        review_note=body.get("review_note", body.get("note", "")),
                        reviewer=reviewer,
                    )
                    credit_legacy = bool(res.pop("_credit_legacy_desk", False))
                    adj = res.pop("_point_adjustment", None)
                    if credit_legacy and adj is not None and self.app_view is not None:
                        adj["flag_id"] = int(m.group(1))
                        adj_id = bridge.sync_hard_flag_points_to_desk(self.app_view, self.store, adj)
                        if adj_id is not None and isinstance(res.get("flag"), dict):
                            res["flag"]["point_adjustment_id"] = adj_id
                    if self.app_view is not None and res.get("desk"):
                        bridge.invalidate_desk_views(self.app_view, {res["desk"]})
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/admin/hard-flag-permissions/([^/]+)/restore", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.restore_hard_flag_permission(
                        m.group(1),
                        note=str(body.get("note") or body.get("reason") or ""),
                        admin_handle=actor["handle"],
                    )
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/tasks/([^/]+)/(close|reopen)", path)
                if m:
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    res = self.store.set_task_closed(
                        m.group(1),
                        closed=(m.group(2) == "close"),
                        reason=str(body.get("reason", "")),
                        actor_handle=actor["handle"],
                        is_admin=("admin" in actor["scopes"]),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=[m.group(1)])
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/routes":
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    is_admin = "admin" in actor["scopes"]
                    desk_slug = str(body.get("desk", "goldbach")).strip()
                    res = self.store.upsert_route(
                        desk=desk_slug,
                        route_id=str(body.get("id", "")).strip(),
                        title_zh=str(body.get("title_zh", "")),
                        title_en=str(body.get("title_en", "")),
                        description_zh=str(body.get("description_zh", "")),
                        description_en=str(body.get("description_en", "")),
                        feeds=body.get("feeds") or [],
                        actor_handle=actor["handle"],
                        is_admin=is_admin,
                    )
                    if self.app_view is not None:
                        bridge.invalidate_desk_views(self.app_view, {desk_slug})
                    self._send_json(handler, 201 if res.get("status") == "approved" else 202, res)
                    return

                m = re.fullmatch(r"/api/v1/routes/([^/]+)/([^/]+)/(approve|reject)", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.review_route(
                        m.group(1),
                        m.group(2),
                        approve=(m.group(3) == "approve"),
                        actor_handle=actor["handle"],
                        note=str(body.get("note", "")),
                    )
                    if self.app_view is not None:
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/routes/([^/]+)/([^/]+)/delete", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.delete_route(
                        m.group(1),
                        m.group(2),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "")),
                    )
                    if self.app_view is not None:
                        task_route = getattr(self.app_view, "TASK_ROUTE", None)
                        gap_desks = getattr(self.app_view, "GAP_DESKS", None) or {}
                        if isinstance(task_route, dict):
                            for tid, rid in list(task_route.items()):
                                if rid == m.group(2) and gap_desks.get(tid, m.group(1)) == m.group(1):
                                    task_route.pop(tid, None)
                        if res.get("reassigned_tasks"):
                            bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/desks":
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    dry_run = bool(body.get("dry_run")) or (q1("dry_run") in ("1", "true", "yes"))
                    res = self.store.create_desk(
                        body,
                        actor_handle=actor["handle"],
                        is_admin=("admin" in actor["scopes"]),
                        dry_run=dry_run,
                    )
                    if not dry_run and self.app_view is not None and res.get("visibility") == "public":
                        bridge.invalidate_desk_views(self.app_view, {res["slug"]})
                    self._send_json(handler, 200 if dry_run else 201, res)
                    return

                m = re.fullmatch(r"/api/v1/desks/([^/]+)/visibility", path)
                if m:
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    res = self.store.set_desk_visibility(
                        m.group(1),
                        str(body.get("visibility", "")).strip().lower(),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "")),
                        is_admin=("admin" in actor["scopes"]),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return

                m = re.fullmatch(r"/api/v1/desks/([^/]+)/delete", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.delete_desk(
                        m.group(1),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "")),
                        hard=bool(body.get("hard")),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/submissions":
                    actor = require_auth("submit")
                    limits = policy.bundle_limits_for_scopes(actor.get("scopes"))
                    with tempfile.TemporaryDirectory(
                        prefix=".upload-", dir=self.store.state_dir,
                    ) as upload_dir:
                        raw_body_path = Path(upload_dir) / "request-body"
                        self._read_body_to_path(
                            handler, raw_body_path, max_bytes=limits.max_bundle_archive_bytes,
                        )
                        with raw_body_path.open("rb") as raw_body:
                            meta, files = _parse_submission_payload(
                                handler.headers.get("Content-Type", ""), raw_body, qs,
                                limits=limits, temp_dir=Path(upload_dir),
                            )
                        sub_task_id = str(meta.get("task_id", "")).strip()
                        sub_desk = self.store.get_task_desk(sub_task_id, allow_reserved=True)
                        if not sub_desk:
                            raise StoreError("task_not_found", f"task {sub_task_id!r} not found", status=404)
                        self._enforce_assembly_lock(sub_desk, sub_task_id)
                        no_prio_hdr = (handler.headers.get("X-Goldbach-No-Priority") or "").strip().lower() in ("1", "true", "yes")
                        no_prio_meta = str(meta.get("no_priority", "")).strip().lower() in ("1", "true", "yes")
                        explicit_zero = str(meta.get("priority", "")).strip() == "0"
                        eff_priority = (
                            DEFAULT_PRIORITY_QUEUE_LEVEL
                            if has_priority_queue_scope(actor.get("scopes")) and not (no_prio_hdr or no_prio_meta or explicit_zero)
                            else 0
                        )
                        res = self.store.create_submission(
                            task_id=sub_task_id,
                            kind=str(meta.get("kind", "prove")).strip().lower(),
                            files=files,
                            actor=actor,
                            model=str(meta.get("model", "")),
                            harness=str(meta.get("harness", "")),
                            harness_version=str(meta.get("harness_version", "")),
                            reasoning_effort=meta.get("reasoning_effort"),
                            token_usage=meta.get("token_usage"),
                            task_time_ms=meta.get("task_time_ms"),
                            compile_profile=str(meta.get("compile_profile", "")),
                            priority=eff_priority,
                        )
                    for old_jid in res.pop("_superseded_job_ids", ()):
                        bridge.sync_cancelled_to_desk(
                            self.app_view,
                            self.store,
                            old_jid,
                            reason="superseded_by_new_submission",
                            diagnostic="Superseded by newer submission.",
                        )
                    for old_v4_id in res.pop("_cancelled_v4_job_ids", ()):
                        self.ci_v4_dispatcher.cancel_remote_async(old_v4_id, reason="superseded_by_new_submission")
                    if res.get("ci_backend") == "v4":
                        self.ci_v4_dispatcher.wake()
                    try:
                        sub_task = self.store.get_task(sub_task_id, can_view_reserve=True)
                        raw_pts = sub_task.get("points")
                        if isinstance(raw_pts, int):
                            sp = scoring_tiers.evaluate_for_store(
                                self.store,
                                handle=actor["handle"],
                                task_raw_points=raw_pts,
                                kind=str(meta.get("kind", "prove")).strip().lower(),
                            )
                            res["scoring_preview"] = sp
                            if sp.get("reduced") and sp.get("warning"):
                                res["scoring_warning"] = sp["warning"]
                    except Exception:
                        pass
                    self._send_json(handler, 201, res)
                    return

                m = re.fullmatch(r"/api/v1/submissions/([^/]+)/cancel", path)
                if m:
                    actor = require_auth("submit")
                    self._read_body(handler)
                    res = self.store.cancel_submission(m.group(1), actor=actor)
                    for jid in res.pop("_cancelled_job_ids", ()):
                        bridge.sync_cancelled_to_desk(
                            self.app_view,
                            self.store,
                            jid,
                            reason="cancelled_by_user",
                            diagnostic="Cancelled by submitter.",
                        )
                    for v4_id in res.pop("_cancelled_v4_job_ids", ()):
                        self.ci_v4_dispatcher.cancel_remote_async(v4_id, reason="cancelled_by_user")
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/ci-v4/events":
                    raw_body = self._read_body(handler)
                    secret = self.ci_v4_dispatcher.client.token
                    if not ci_v4.verify_ci_v4_webhook(
                        secret,
                        handler.headers.get("X-Goldbach-CI-Timestamp") or "",
                        handler.headers.get("X-Goldbach-CI-Signature") or "",
                        raw_body,
                    ):
                        raise StoreError("invalid_signature", "invalid CI v4 webhook signature", status=401)
                    try:
                        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise StoreError("invalid_json", f"invalid JSON: {exc}")
                    if not isinstance(body, dict):
                        raise StoreError("invalid_json", "JSON body must be an object")
                    res = self.store.apply_ci_v4_event(body)
                    self._handle_ci_v4_event_outcome(body, res, raise_on_recovery_busy=True)
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/ci-v4/archived":
                    raw_body = self._read_body(handler)
                    secret = self.ci_v4_dispatcher.client.token
                    if not ci_v4.verify_ci_v4_webhook(
                        secret,
                        handler.headers.get("X-Goldbach-CI-Timestamp") or "",
                        handler.headers.get("X-Goldbach-CI-Signature") or "",
                        raw_body,
                    ):
                        raise StoreError("invalid_signature", "invalid CI v4 webhook signature", status=401)
                    try:
                        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise StoreError("invalid_json", f"invalid JSON: {exc}")
                    if not isinstance(body, dict):
                        raise StoreError("invalid_json", "JSON body must be an object")
                    res = self.store.apply_ci_v4_archived(body)
                    self._handle_ci_v4_archived_outcome(res)
                    self._send_json(handler, 200, res)
                    return

                if path == "/api/v1/admin/tokens":
                    actor = require_token_manager()
                    body = self._read_json(handler)
                    res = self.store.issue_token(
                        handle=str(body.get("handle", "")),
                        scopes=body.get("scopes") or ["submit"],
                        label=str(body.get("label", "")),
                        ttl_seconds=body.get("ttl_seconds"),
                        issued_by=actor["handle"],
                    )
                    self._send_json(handler, 201, res)
                    return

                m = re.fullmatch(r"/api/v1/admin/tokens/([^/]+)/revoke", path)
                if m:
                    actor = require_token_manager()
                    self._read_body(handler)
                    ok = self.store.revoke_token(m.group(1), revoked_by=actor["handle"])
                    self._send_json(handler, 200, {"revoked": ok, "token_id": m.group(1)})
                    return

                m = re.fullmatch(r"/api/v1/admin/tokens/([^/]+)/scopes", path)
                if m:
                    actor = require_token_manager()
                    body = self._read_json(handler)
                    raw_scopes = body.get("scopes")
                    if not isinstance(raw_scopes, list) or not raw_scopes:
                        raise StoreError("invalid_scopes", "scopes must be a non-empty list")
                    res = self.store.update_token_scopes(
                        m.group(1),
                        [str(s) for s in raw_scopes],
                        updated_by=actor["handle"],
                    )
                    self._send_json(handler, 200, res)
                    return

                raise StoreError("not_found", f"unknown POST {path}", status=404)

            if method == "PUT":
                if path == "/api/v1/desk-upload":
                    self._handle_desk_upload(handler)
                    return
                raise StoreError("not_found", f"unknown PUT {path}", status=404)

            if method == "PATCH":
                m = re.fullmatch(r"/api/v1/tasks/([^/]+)", path)
                if m:
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    is_admin = "admin" in actor["scopes"]
                    res = self.store.update_task_metadata(
                        m.group(1), body, actor_handle=actor["handle"], is_admin=is_admin
                    )
                    old_desk = res.pop("_old_desk", None)
                    if self.app_view is not None:
                        if old_desk and old_desk != res.get("desk"):
                            bridge.migrate_task_records_between_desks(self.app_view, old_desk, res["desk"], m.group(1))
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=[m.group(1)])
                        if old_desk and old_desk != res.get("desk"):
                            bridge.remove_task_from_desk(self.app_view, old_desk, m.group(1), reason="moved")
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/desks/([^/]+)", path)
                if m:
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    prev = (
                        self.store.get_desk(m.group(1), can_view_reserve=True, can_view_deleted=True)
                        if self.app_view is not None
                        else None
                    )
                    prev_vis = prev.get("visibility") if prev else None
                    res = self.store.update_desk(
                        m.group(1),
                        body,
                        actor_handle=actor["handle"],
                        is_admin=("admin" in actor["scopes"]),
                    )
                    if self.app_view is not None and (
                        res.get("visibility") != prev_vis
                        or ("visibility" in body and body["visibility"] is not None)
                    ):
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/admin/agent-exchange/entries/([^/]+)", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = agent_exchange.admin_update_entry(
                        self.store,
                        entry_id=m.group(1),
                        actor_handle=actor["handle"],
                        summary=body["summary"] if "summary" in body else agent_exchange._UNSET,
                        pr_url=body["pr_url"] if "pr_url" in body else agent_exchange._UNSET,
                        edit_reason=body.get("edit_reason", body.get("note", "")),
                    )
                    self._send_json(handler, 200, res)
                    return
                raise StoreError("not_found", f"unknown PATCH {path}", status=404)

            if method == "DELETE":
                m = re.fullmatch(r"/api/v1/tasks/([^/]+)", path)
                if m:
                    actor = require_auth("publish")
                    body = self._read_json(handler)
                    res = self.store.delete_task(
                        m.group(1),
                        actor_handle=actor["handle"],
                        is_admin=("admin" in actor["scopes"]),
                        reason=str(body.get("reason", "") or q1("reason", "")),
                    )
                    if self.app_view is not None:
                        bridge.remove_task_from_desk(self.app_view, res["desk"], m.group(1), reason="deleted")
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/routes/([^/]+)/([^/]+)", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.delete_route(
                        m.group(1),
                        m.group(2),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "") or q1("reason", "")),
                    )
                    if self.app_view is not None:
                        task_route = getattr(self.app_view, "TASK_ROUTE", None)
                        gap_desks = getattr(self.app_view, "GAP_DESKS", None) or {}
                        if isinstance(task_route, dict):
                            for tid, rid in list(task_route.items()):
                                if rid == m.group(2) and gap_desks.get(tid, m.group(1)) == m.group(1):
                                    task_route.pop(tid, None)
                        if res.get("reassigned_tasks"):
                            bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/desks/([^/]+)", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = self.store.delete_desk(
                        m.group(1),
                        actor_handle=actor["handle"],
                        reason=str(body.get("reason", "") or q1("reason", "")),
                        hard=bool(body.get("hard")) or (q1("hard") in ("1", "true", "yes")),
                    )
                    if self.app_view is not None:
                        bridge.sync_dynamic_tasks_to_desks(self.app_view, self.store, task_ids=None)
                        bridge.invalidate_desk_views(self.app_view, {m.group(1)})
                    self._send_json(handler, 200, res)
                    return
                m = re.fullmatch(r"/api/v1/admin/task-ratings/([^/]+)", path)
                if m:
                    actor = require_auth("admin")
                    body = self._read_json(handler)
                    res = task_ratings.delete_admin_rating(
                        self.store,
                        rating_id=m.group(1),
                        actor_handle=actor["handle"],
                        reason=body.get("reason") or q1("reason"),
                    )
                    if self.app_view is not None and res.get("desk"):
                        bridge.invalidate_desk_views(self.app_view, {res["desk"]})
                    self._send_json(handler, 200, res)
                    return
                raise StoreError("not_found", f"unknown DELETE {path}", status=404)

            raise StoreError("method_not_allowed", f"method {method} not allowed", status=405)

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            handler.close_connection = True
            LOG.debug("control-plane %s %s client disconnected", method, path)
        except StoreError as exc:
            err: dict[str, Any] = {"error": exc.code, "message": exc.message}
            retry_after: int | None = None
            if exc.details is not None:
                err["details"] = exc.details
                if exc.status == 429 and isinstance(exc.details, dict):
                    raw_ra = exc.details.get("retry_after_seconds")
                    if isinstance(raw_ra, (int, float)) and raw_ra > 0:
                        retry_after = int(raw_ra)
            try:
                self._send_json(handler, exc.status, err, retry_after=retry_after)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                handler.close_connection = True
        except Exception as exc:
            LOG.exception("control-plane %s %s failed: %s", method, path, exc)
            traceback.print_exc()
            try:
                self._send_json(handler, 500, {"error": "internal_error", "message": str(exc)})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                handler.close_connection = True

    def _handle_desk_upload(self, handler: Any) -> None:
        """Accept a signed legacy goldbach.py GBDL v1/v2 bundle upload for a dynamic control-plane task."""
        if self.app_view is None:
            raise StoreError("desk_unavailable", "desk bridge unavailable", status=503)
        try:
            from ..desk.protocol import submission_files_digest, verify_contributor_pass, verify_upload_ticket
        except ImportError:
            from web.desk.protocol import submission_files_digest, verify_contributor_pass, verify_upload_ticket  # type: ignore[no-redef]

        raw_body = self._read_body(handler)
        ticket_tok = (handler.headers.get("X-Goldbach-Upload-Ticket") or "").strip()
        now = int(time.time())
        ticket = verify_upload_ticket(self.app_view.SECRET, ticket_tok, now)
        if not ticket:
            raise StoreError("invalid_upload_ticket", "missing, invalid, or expired upload ticket", status=401)

        files = parse_ticket_files(raw_body, ticket)
        del raw_body
        entry_file = str(ticket.get("file") or "").strip()

        desk_slug = str(ticket.get("problem") or "goldbach")
        desk_sub_id = str(ticket.get("submission_id") or "").strip()
        task_id = str(ticket["gap"])
        desks = getattr(self.app_view, "DESKS", None) or {}
        desk_obj = desks.get(desk_slug)
        paid_owner = None
        purchases = set()
        for suffix in ("Extension", "Priority"):
            header = f"X-Goldbach-Verification-{suffix}"
            feature = f"verification_{suffix.lower()}"
            opt_in = handler.headers.get(header)
            if opt_in is not None:
                if opt_in.strip() != "1":
                    raise StoreError(f"invalid_{feature}", f"use {header}: 1 to opt in")
                purchases.add(feature)
        if purchases:
            feature = "verification_priority" if "verification_priority" in purchases else "verification_extension"
            owner = verify_contributor_pass(self.app_view.SECRET, handler.headers.get("X-Goldbach-Auth"), now)
            if not owner:
                raise StoreError("contributor_auth_required", "paid verification requires a contributor pass", status=401)
            if (type(ticket.get("github_uid")) is not int or ticket["github_uid"] != owner[0]
                    or str(ticket.get("handle") or "").lower() != owner[1]):
                raise StoreError("invalid_verification_owner", "contributor does not own this signed upload", status=403)
            if (self.store.three_db_lifecycle is None or desk_obj is None or not desk_sub_id
                    or ticket.get("kind") not in ("prove", "refute")):
                raise StoreError(f"{feature}_unavailable", "paid verification is unavailable for this upload", status=503)
            replay = self.store.paid_verification_job(desk_slug, desk_sub_id, owner[0], frozenset(purchases))
            if replay:
                self._send_json(handler, 200, replay)
                return
            paid_owner = (desk_obj, owner[0])

        model, harness, harness_version = "", "goldbach.py", ""
        telemetry = {}
        has_desk_lease = False
        if desk_obj is not None and desk_sub_id:
            with desk_obj.transaction(write=False) as dconn:
                lrow = dconn.execute(
                    "SELECT model, harness, harness_version, received_at, run_id, verdict, "
                    "reasoning_effort, token_usage, task_time_ms FROM goldbach_leases WHERE pr = 0 AND head = ?",
                    (desk_sub_id,),
                ).fetchone()
                if lrow is not None:
                    has_desk_lease = True
                    if lrow["received_at"] is not None and (
                        lrow["run_id"] is not None
                        or lrow["verdict"] is not None
                        or self.store.has_desk_submission(desk_sub_id)
                    ):
                        if paid_owner is not None:
                            replay = self.store.paid_verification_job(desk_slug, desk_sub_id, paid_owner[1], frozenset(purchases))
                            if replay:
                                self._send_json(handler, 200, replay)
                                return
                            raise StoreError("submission_already_received", "cannot add a purchase to an already received upload", status=409)
                        self._send_json(
                            handler,
                            200,
                            {"received": True, "already_received": True, "submission_id": desk_sub_id, "fast_track": False},
                        )
                        return
                    model = str(lrow["model"] or "")
                    harness = str(lrow["harness"] or "goldbach.py")
                    harness_version = str(lrow["harness_version"] or "")
                    telemetry = {key: lrow[key] for key in ("reasoning_effort", "token_usage", "task_time_ms")}

        if desk_obj is not None and not self.store.task_exists(task_id):
            bridge.ensure_legacy_cut_task_seeded(self.store, desk_slug, desk_obj, task_id)

        self._enforce_assembly_lock(desk_slug, task_id)

        actor_row = self.store.ensure_actor(str(ticket.get("handle") or "contributor"))
        actor = {"actor_id": actor_row["id"], "handle": actor_row["handle"], "scopes": ["submit"]}
        cp_raw_tok = (handler.headers.get("X-Goldbach-Token") or "").strip()
        if not cp_raw_tok:
            auth_hdr = (handler.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                cand_tok = auth_hdr[7:].strip()
                if cand_tok.startswith("gb_"):
                    cp_raw_tok = cand_tok
        no_prio_hdr = (handler.headers.get("X-Goldbach-No-Priority") or "").strip().lower() in ("1", "true", "yes")
        cp_actor = self.store.try_authenticate_token(cp_raw_tok) if cp_raw_tok else None
        if cp_actor and cp_actor.get("scopes"):
            actor = {**actor, "scopes": sorted(set(actor.get("scopes") or ()) | set(cp_actor.get("scopes") or ()))}
        eff_priority = (
            DEFAULT_PRIORITY_QUEUE_LEVEL
            if (cp_actor and has_priority_queue_scope(cp_actor.get("scopes")) and not no_prio_hdr)
            else 0
        )
        client = self.ci_v4_dispatcher.client
        for feature in sorted(purchases):
            if not getattr(client, f"supports_{feature}")(actor["handle"]):
                raise StoreError(f"{feature}_unavailable", "CI v4 does not confirm paid verification support", status=503)
        sub = self.store.create_submission(
            task_id=task_id,
            kind=str(ticket.get("kind") or "prove"),
            files=files,
            actor=actor,
            model=model,
            harness=harness,
            harness_version=harness_version,
            target_module=str(ticket.get("module") or "") or None,
            target_file=entry_file or None,
            desk_submission_id=desk_sub_id,
            compile_profile=str(ticket.get("compile_profile") or ""),
            priority=eff_priority,
            verification_owner=paid_owner,
            verification_purchases=frozenset(purchases),
            **telemetry,
        )
        if sub.get("already_received"):
            self._send_json(handler, 200, sub)
            return
        if (desk_obj is not None and desk_sub_id and has_desk_lease
                and self.store.three_db_lifecycle is None):
            with desk_obj.transaction(write=True) as dconn:
                dconn.execute(
                    "UPDATE goldbach_leases SET received_at = COALESCE(received_at, ?), "
                    "checking_at = COALESCE(checking_at, ?) WHERE pr = 0 AND head = ?",
                    (now, now, desk_sub_id),
                )
        for old_jid in sub.pop("_superseded_job_ids", ()):
            bridge.sync_cancelled_to_desk(
                self.app_view,
                self.store,
                old_jid,
                reason="superseded_by_new_submission",
                diagnostic="Superseded by newer submission.",
            )
        for old_v4_id in sub.pop("_cancelled_v4_job_ids", ()):
            self.ci_v4_dispatcher.cancel_remote_async(old_v4_id, reason="superseded_by_new_submission")
        if sub.get("ci_backend") == "v4":
            self.ci_v4_dispatcher.wake()
        self._send_json(
            handler,
            200,
            {
                "received": True,
                "submission_id": desk_sub_id or sub["submission_id"],
                "control_plane_submission_id": sub["submission_id"],
                "job_id": sub["job_id"],
                "ci_backend": sub.get("ci_backend", "v3"),
                "priority": sub.get("priority", 0),
                "queue": sub.get("queue", "normal"),
                **{key: sub[key] for key in ("verification_extension_seconds", "verification_priority") if key in sub},
                "superseded": sub.get("superseded") or [],
                "fast_track": False,
            },
        )
