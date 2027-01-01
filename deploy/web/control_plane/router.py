"""HTTP router for Goldbach v3 control-plane endpoints (/api/v1/* and /downloads/gb.py).

Strictly scoped to `/api/v1/*` and `/downloads/gb.py` so the original frontend (`/`,
`/problems/*`, `/api/overview`, `/api/tasks`, `/api/task`, `/api/rankings`, `/api/records`,
`/api/desk/*`, `/downloads/goldbach-cli/goldbach.py`, etc.) remains 100% untouched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from . import bridge, ci_v4, console, operations, operations_points, operations_settings, policy
from ..metrics import read_body_chunk
from .bundles import bounded_gzip_decompress, parse_submission_payload, parse_ticket_files
from .store import (
    DEFAULT_PRIORITY_QUEUE_LEVEL,
    PlatformStore,
    StoreError,
    has_priority_queue_scope,
)

from .routes import Request, dispatch
from .routes.tasks import MAX_FULL_TASK_LIST_LIMIT as MAX_FULL_TASK_LIST_LIMIT
from .routes.tokens import STAGING_BOOTSTRAP_SHA256 as STAGING_BOOTSTRAP_SHA256

LOG = logging.getLogger("goldbach.control_plane")
MAX_REQUEST_BODY_BYTES = 24 * 1024 * 1024  # 24 MiB

# Existing benchmark scripts import these names when comparing revisions.
_bounded_gzip_decompress = bounded_gzip_decompress
_parse_submission_payload = parse_submission_payload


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
        self._ci_log_cache: dict[tuple[str, int, str], tuple[float, float, dict[str, Any] | None, float]] = {}
        self._ci_log_cache_lock = threading.Lock()
        self._ci_log_inflight: dict[tuple[str, int, str], tuple[threading.Event, list[dict[str, Any] | None]]] = {}
        self._ci_log_swr_enabled = bool(start_ci_v4_dispatcher)
        self._ci_log_swr_refreshing: set[tuple[str, int, str]] = set()
        self._async_legacy_assembly_scan = bool(start_ci_v4_dispatcher)
        self._assembly_scan_lock = threading.Lock()
        self._assembly_scan_cond = threading.Condition(self._assembly_scan_lock)
        self._assembly_scan_desks: set[str] = set()
        self._assembly_scan_stop = False
        self._assembly_scan_thread: threading.Thread | None = None
        self.ci_v4_dispatcher = ci_v4.CiV4Dispatcher(
            self.store,
            public_origin=self.public_origin,
            client=ci_v4_client,
            on_job_rejected=self._sync_completed_job_outcome,
            on_event_applied=self._handle_ci_v4_event_outcome,
            on_archived_applied=self._handle_ci_v4_archived_outcome,
        )
        self.ci_inbox = None
        self.project_workers = {}
        if start_ci_v4_dispatcher:
            from .project_worker import start_workers
            if getattr(store, "three_db_lifecycle", None) is not None:
                from .ci_inbox import CiInbox
                self.ci_inbox = CiInbox(self)
            self.project_workers = start_workers(store, self.public_origin)
            self._assembly_scan_thread = threading.Thread(
                target=self._legacy_assembly_scan_loop,
                name="legacy-assembly-scan",
                daemon=True,
            )
            self._assembly_scan_thread.start()
            self.ci_v4_dispatcher.start()
            if self.ci_inbox is not None:
                self.ci_inbox.start()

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

    _CI_LOG_SUCCESS_CACHE_S = 6.0
    _CI_LOG_TERMINAL_SUCCESS_CACHE_S = 300.0
    _CI_LOG_EMPTY_CACHE_S = 2.0
    _CI_LOG_FAILURE_CACHE_S = 12.0
    _CI_LOG_STALE_WINDOW_S = 30.0
    _CI_LOG_STATUS_TIMEOUT_S = 0.75
    _CI_LOG_INFLIGHT_WAIT_S = 1.0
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

    def _fetch_log_tail_remote(
        self,
        job_id: str,
        max_bytes: int,
        key: tuple[str, int, str],
        *,
        terminal: bool,
        started_at: float,
    ) -> dict[str, Any] | None:
        client = self.ci_v4_dispatcher.client
        timeout_s = getattr(self, "_CI_LOG_STATUS_TIMEOUT_S", ControlPlane._CI_LOG_STATUS_TIMEOUT_S)
        fetch_with_status = getattr(client, "fetch_job_log_tail_with_status", None)
        if fetch_with_status is not None:
            if getattr(fetch_with_status, "__func__", None) is ci_v4.CiV4Client.fetch_job_log_tail_with_status:
                outcome, log_data = fetch_with_status(job_id, max_bytes=max_bytes, timeout_s=timeout_s)
            else:
                outcome, log_data = fetch_with_status(job_id, max_bytes=max_bytes)
        else:
            fetch_tail = client.fetch_job_log_tail
            if getattr(fetch_tail, "__func__", None) is ci_v4.CiV4Client.fetch_job_log_tail:
                log_data = fetch_tail(job_id, max_bytes=max_bytes, timeout_s=timeout_s)
            else:
                log_data = fetch_tail(job_id, max_bytes=max_bytes)
            outcome = "ok" if log_data else ("error" if client.token else "unconfigured")
        if outcome == "ok" and log_data:
            ttl = self._CI_LOG_TERMINAL_SUCCESS_CACHE_S if terminal else self._CI_LOG_SUCCESS_CACHE_S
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

    def _fetch_log_tail_cached(self, job_id: str, max_bytes: int, *, terminal: bool = False) -> dict[str, Any] | None:
        key = (job_id, int(max_bytes), "terminal" if terminal else "active")
        started_at = time.monotonic()
        inflight_entry: tuple[threading.Event, list[dict[str, Any] | None]] | None = None
        leader_event: threading.Event | None = None
        leader_holder: list[dict[str, Any] | None] | None = None
        stale_payload: dict[str, Any] | None = None
        spawn_swr = False
        with self._ci_log_cache_lock:
            entry = self._ci_log_cache.get(key)
            if entry is not None and started_at - entry[0] < entry[3]:
                return dict(entry[2]) if entry[2] else None
            # For active status polls in production, serve a recently cached log
            # immediately while refreshing asynchronously in a single background
            # thread so slow upstream CI log reads never stall HTTP worker threads.
            if (
                not terminal
                and getattr(self, "_ci_log_swr_enabled", False)
                and entry is not None
                and entry[2]
                and (started_at - entry[0]) < self._CI_LOG_STALE_WINDOW_S
            ):
                stale_payload = dict(entry[2])
                inflight_map = getattr(self, "_ci_log_inflight", None)
                swr_set = getattr(self, "_ci_log_swr_refreshing", None)
                if (
                    isinstance(swr_set, set)
                    and key not in swr_set
                    and (not isinstance(inflight_map, dict) or key not in inflight_map)
                ):
                    swr_set.add(key)
                    spawn_swr = True
            else:
                inflight_map = getattr(self, "_ci_log_inflight", None)
                if isinstance(inflight_map, dict):
                    inflight_entry = inflight_map.get(key)
                    if inflight_entry is None:
                        leader_event = threading.Event()
                        leader_holder = [None]
                        inflight_map[key] = (leader_event, leader_holder)
        if stale_payload is not None:
            if spawn_swr:
                def _bg_refresh() -> None:
                    try:
                        self._fetch_log_tail_remote(
                            job_id, max_bytes, key, terminal=False, started_at=started_at,
                        )
                    except Exception:
                        pass
                    finally:
                        with self._ci_log_cache_lock:
                            swr_set = getattr(self, "_ci_log_swr_refreshing", None)
                            if isinstance(swr_set, set):
                                swr_set.discard(key)

                try:
                    threading.Thread(
                        target=_bg_refresh,
                        name=f"ci-log-{job_id[:16]}",
                        daemon=True,
                    ).start()
                except RuntimeError:
                    with self._ci_log_cache_lock:
                        swr_set = getattr(self, "_ci_log_swr_refreshing", None)
                        if isinstance(swr_set, set):
                            swr_set.discard(key)
            return stale_payload
        if inflight_entry is not None:
            wait_event, holder = inflight_entry
            if wait_event.wait(timeout=self._CI_LOG_INFLIGHT_WAIT_S):
                shared = holder[0]
                return dict(shared) if shared else None
            return None
        try:
            log_data = self._fetch_log_tail_remote(
                job_id, max_bytes, key, terminal=terminal, started_at=started_at,
            )
            if leader_holder is not None:
                leader_holder[0] = dict(log_data) if log_data else None
            return log_data
        finally:
            if leader_event is not None:
                with self._ci_log_cache_lock:
                    inflight_map = getattr(self, "_ci_log_inflight", None)
                    if isinstance(inflight_map, dict) and inflight_map.get(key) == (leader_event, leader_holder):
                        inflight_map.pop(key, None)
                leader_event.set()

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
        if use_cache:
            log_data = self._fetch_log_tail_cached(str(job_info["id"]), max_bytes, terminal=is_terminal_job)
        else:
            client = self.ci_v4_dispatcher.client
            timeout_s = getattr(self, "_CI_LOG_STATUS_TIMEOUT_S", ControlPlane._CI_LOG_STATUS_TIMEOUT_S)
            fetch_tail = client.fetch_job_log_tail
            if getattr(fetch_tail, "__func__", None) is ci_v4.CiV4Client.fetch_job_log_tail:
                log_data = fetch_tail(str(job_info["id"]), max_bytes=max_bytes, timeout_s=timeout_s)
            else:
                log_data = fetch_tail(str(job_info["id"]), max_bytes=max_bytes)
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

    def _legacy_assembly_scan_loop(self) -> None:
        while True:
            with self._assembly_scan_cond:
                while not self._assembly_scan_desks and not self._assembly_scan_stop:
                    self._assembly_scan_cond.wait(timeout=1.0)
                if not self._assembly_scan_desks and self._assembly_scan_stop:
                    return
                batch = set(self._assembly_scan_desks)
                self._assembly_scan_desks.clear()
            if self.app_view is None:
                continue
            try:
                queued = bridge.enqueue_ready_legacy_assemblies(
                    self.app_view, self.store, desk_slugs=batch
                )
                if queued:
                    self.ci_v4_dispatcher.wake()
            except Exception:
                LOG.exception("Background legacy assembly scan failed for desks=%s", sorted(batch))

    def _schedule_legacy_assembly_scan(self, desks: set[str]) -> list[str]:
        if not desks or self.app_view is None:
            return []
        if not getattr(self, "_async_legacy_assembly_scan", False):
            return bridge.enqueue_ready_legacy_assemblies(
                self.app_view, self.store, desk_slugs=desks
            )
        with self._assembly_scan_cond:
            if self._assembly_scan_stop:
                return []
            self._assembly_scan_desks.update(desks)
            self._assembly_scan_cond.notify()
        return []

    def _handle_ci_v4_archived_outcome(self, res: dict[str, Any]) -> None:
        entries = res.get("entries") or []
        if entries and not res.get("duplicate"):
            queued_asms: list[str] = []
            if self.app_view is not None:
                if self.store.three_db_lifecycle is None:
                    bridge.sync_archived_to_desk(self.app_view, self.store, entries)
                desks = self.store.archived_proof_desks(res.get("modules") or [])
                if desks:
                    queued_asms = self._schedule_legacy_assembly_scan(desks)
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
        # Drain any running dispatch and background refresh before allowing maintenance to copy the database.
        for worker in self.project_workers.values():
            worker.stop.set()
        if self.ci_inbox is not None:
            self.ci_inbox.close()
        for worker in self.project_workers.values():
            worker.thread.join()
        if self._assembly_scan_thread is not None:
            with self._assembly_scan_cond:
                self._assembly_scan_stop = True
                self._assembly_scan_cond.notify_all()
            self._assembly_scan_thread.join()
            self._assembly_scan_thread = None
        self.ci_v4_dispatcher.stop(timeout=None)
        stop_points_refresh = getattr(self.store, "_stop_scoring_points_refresh", None)
        if callable(stop_points_refresh):
            stop_points_refresh(timeout=None)
        self.store.close()

    @staticmethod
    def _bearer_token(handler: Any) -> str:
        auth = handler.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (handler.headers.get("X-Goldbach-Token") or "").strip()

    def _authenticate_task_reader(self, handler: Any) -> dict[str, Any]:
        """Authenticate GET/HEAD /api/v1/tasks via Bearer/X-Goldbach-Token or X-Goldbach-Auth contributor pass."""
        bearer = self._bearer_token(handler)
        if bearer:
            auth_fn = getattr(self.store, "authenticate_token_read_only", self.store.authenticate_token)
            return auth_fn(bearer)

        contrib_header = (handler.headers.get("X-Goldbach-Auth") or "").strip()
        if contrib_header:
            if self.app_view is None:
                raise StoreError("invalid_contributor_pass", "invalid or expired contributor pass", status=401)
            now = int(time.time())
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
                "actor_id": None,
                "handle": handle,
                "github_uid": github_uid,
                "scopes": ["submit"],
                "auth_method": "contributor_pass",
            }

        raise StoreError(
            "auth_required",
            "missing bearer token or X-Goldbach-Auth contributor pass",
            status=401,
        )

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

    @staticmethod
    def _send_conditional_raw_json(
        handler: Any,
        raw: bytes,
        etag: str,
        *,
        cache: str = "private, no-cache",
        vary: str = "Accept-Encoding, Authorization, X-Goldbach-Auth",
    ) -> None:
        headers = getattr(handler, "headers", None)
        inm = headers.get("If-None-Match", "") if headers is not None else ""
        validators = {
            item.strip().removeprefix("W/").removeprefix("w/").strip()
            for item in str(inm).split(",")
            if item.strip()
        }
        if etag in validators or "*" in validators:
            try:
                handler.reply(304, b"", "application/json", cache=cache, etag=etag, vary=vary)
            except TypeError:
                handler.reply(304, b"", "application/json")
            return
        try:
            handler.reply(200, raw, "application/json", cache=cache, etag=etag, vary=vary)
        except TypeError:
            handler.reply(200, raw, "application/json")

    @staticmethod
    def _send_conditional_json(
        handler: Any,
        payload: Any,
        *,
        cache: str = "private, no-cache",
        vary: str = "Accept-Encoding, Authorization, X-Goldbach-Auth",
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
        ControlPlane._send_conditional_raw_json(handler, raw, etag, cache=cache, vary=vary)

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
            case "traffic":
                require_auth("admin")
                return console.traffic(self.store, query)
            case "operations/activity":
                require_auth("admin")
                return operations.activity(self.store, self.app_view, query)
            case "operations/agent":
                require_auth("admin")
                return operations.agent(self.store, query)
            case "operations/points":
                require_auth("admin")
                return operations_points.points(self.store, self.app_view, query)
            case "operations/load":
                require_auth("admin")
                return operations.load(self.app_view)
            case "operations/settings":
                require_auth("admin")
                return operations_settings.settings(self.store)
        raise StoreError("not_found", f"unknown GET {path}", status=404)

    def handle_request(self, handler: Any, method: str) -> None:
        parsed = urlparse(handler.path)
        path = unquote(parsed.path).rstrip("/") or "/"
        # An explicitly blank usage_version must not silently select the legacy protocol.
        submission = method == "POST" and path == "/api/v1/submissions"
        req = Request(self, handler, method, path, parse_qs(parsed.query, keep_blank_values=submission))
        try:
            dispatch(req)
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
            from ..desk.protocol import verify_contributor_pass, verify_upload_ticket
        except ImportError:
            from web.desk.protocol import verify_contributor_pass, verify_upload_ticket  # type: ignore[no-redef]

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
