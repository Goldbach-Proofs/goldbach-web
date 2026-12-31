"""SQLite WAL state store, proof vault, task catalogue, and unified job queue for Goldbach v3.

All mutating operations run inside explicit BEGIN IMMEDIATE transactions with guaranteed
ROLLBACK on any exception. Filesystem proof publications and verified-imports.json updates
only occur after the database transaction commits.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from ..core_pool import NoSpareSession
from ..desk.models import submission_telemetry
from ..desk.protocol import task_discussion_links
from ..desk.schema import ensure_submission_telemetry_columns
from .. import impact as impact_score
from . import _queue_reads, _task_reads, ci_v4, policy
from ._rating_board import RatingBoard
from ._queue_reads import _PUBLIC_SUBMISSION, _PUBLIC_SUBMISSIONS_SCAN
from .errors import StoreError
from .leck_audit import validate_event, validate_observation
from .persistence.assemblies import AssemblyMixin
from .persistence.desks import DeskMixin
from .persistence.hard_flags import HardFlagMixin
from .persistence.schema import (
    SCHEMA_SQL,
    SchemaMixin,
    _conn_has_agent_exchange_tables,
    _conn_has_desk_profiles,
    _conn_has_hard_flag_tables,
    ensure_task_rating_tags_column,
)
from .persistence.tasks import TaskMixin
from .persistence.tokens import (
    DEFAULT_PRIORITY_QUEUE_LEVEL as DEFAULT_PRIORITY_QUEUE_LEVEL,
    MAX_SUBMISSION_PRIORITY,
    TokenMixin,
    VALID_TOKEN_SCOPES as VALID_TOKEN_SCOPES,
    has_active_super_admin_token as has_active_super_admin_token,
    has_admin_scope as has_admin_scope,
    has_priority_queue_scope as has_priority_queue_scope,
    has_super_admin_scope as has_super_admin_scope,
)
from .persistence import vault

# Preserve the original imports for callers outside the store.
atomic_copy_path = vault.atomic_copy_path
atomic_write_bytes = vault.atomic_write_bytes

LOG = logging.getLogger(__name__)
PRECOMPILED_ARTIFACT_SUFFIXES: tuple[str, ...] = (".olean.server", ".olean.private", ".olean", ".ilean")
DEFAULT_FAILED_SUBMISSION_GC_RETENTION_SECONDS = 86400
LECK_RETENTION_SECONDS = 30 * 86400
LECK_MAX_EVENT_BYTES = 512 * 1024 * 1024
LECK_BUDGET_CACHE_TTL_S = 60.0
BATTLE_TOPOLOGY_PG_TTL_S = 10.0
TASK_LIST_CACHE_TTL_S = 15.0
TASK_LIST_CACHE_MAX = 512
TASK_RANKED_IDS_CACHE_TTL_S = 15.0
TASK_RANKED_IDS_CACHE_MAX = 32
TASK_RANKED_IDS_PREFIX_LIMIT = 500
TASK_DETAIL_CACHE_TTL_S = 15.0
TASK_MISSING_CACHE_TTL_S = 30.0
TASK_DETAIL_CACHE_MAX = 2048
TASK_MISSING_CACHE_MAX = 2048
SUBMISSIONS_LIST_CACHE_TTL_S = 3.0
SUBMISSIONS_LIST_CACHE_MAX = 256
DESKS_CACHE_TTL_S = 15.0
HARD_FLAGS_CACHE_TTL_S = 15.0
VERIFIED_PROOF_COUNT_PG_TTL_S = 15.0
TERMINAL_FAILED_SUBMISSION_STATES = frozenset({"rejected", "superseded", "cancelled", "error"})

DEFAULT_DESKS = (
    ("goldbach", "哥德巴赫猜想", "Goldbach Conjecture"),
    ("twin-primes", "孪生素数猜想", "Twin Prime Conjecture"),
    ("legendre", "勒让德猜想", "Legendre's Conjecture"),
    ("quadratic-primes", "近平方素数", "Quadratic Primes"),
    ("odd-perfect", "奇完全数", "Odd Perfect Numbers"),
    ("joshi-abc", "Joshi abc 猜想", "Joshi abc Conjecture"),
    ("erdos", "Erdős 问题集", "Erdős Problems"),
    ("log-rank", "对数秩猜想", "Log-Rank Conjecture"),
    ("no-three-in-line", "无三点共线", "No-Three-In-Line"),
    ("square-packing", "正方形密铺", "Square Packing"),
    ("hash-collision-lab", "哈希碰撞实验室", "Hash Collision Lab"),
)

# Per-(actor, task) soft cooldown against unattended remote-compiler spam loops.
# Calibrated against 633 historical users: every productive user (accepted >= 10) had max same-task 1h streak <= 7.
COMPILE_ERROR_COOLDOWN_WINDOW_SECONDS = 3600
COMPILE_ERROR_COOLDOWN_TIERS: tuple[tuple[int, int], ...] = (
    (12, 1200),  # 12+ consecutive compile_errors in 1h -> 20 min cooldown on that task
    (10, 600),   # 10-11 consecutive compile_errors in 1h -> 10 min cooldown on that task
)
COMPILE_ERROR_COOLDOWN_EXEMPT_SCOPES = frozenset({"admin", "super_admin", "publish"})


class PlatformStore(SchemaMixin, TokenMixin, DeskMixin, TaskMixin, AssemblyMixin, vault.VaultMixin, HardFlagMixin):
    """Thread-safe & multi-process-safe SQLite WAL store + immutable proof vault."""

    def __init__(self, state_dir: Path | str, *, baseline_verified_imports: dict[str, str] | None = None,
                 three_db_dir: Path | str | None = None):
        self.desk_task_status: Callable[[sqlite3.Row], str] | None = None
        self.contributor_points_fn: Callable[[str, int | None], int] | None = None
        self.desk_scoring_tier_evaluator: Callable[..., dict[str, Any]] | None = None
        self.state_dir = Path(state_dir).resolve()
        from ..three_db_guard import reject_three_db_target
        from ..desk.three_db_lifecycle import Lifecycle
        self.three_db_lifecycle = Lifecycle(three_db_dir) if three_db_dir is not None else None
        if self.three_db_lifecycle is None:
            reject_three_db_target(self.state_dir / "platform.sqlite3")
        elif self.state_dir.is_relative_to(self.three_db_lifecycle.core_path.parent):
            raise ValueError("控制面附件目录必须与三库工作目录分开")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._baseline_verified_imports: dict[str, str] = {
            k: v.lower()
            for k, v in (baseline_verified_imports or {}).items()
            if isinstance(k, str) and isinstance(v, str) and len(v) == 64
        }
        self.db_path = (self.three_db_lifecycle.core_path if self.three_db_lifecycle is not None
                        else self.state_dir / "platform.sqlite3")
        self.submissions_dir = self.state_dir / "submissions"
        self.proofs_dir = self.state_dir / "proofs"
        self.verified_index_path = self.state_dir / "verified-imports.json"
        self.submissions_dir.mkdir(parents=True, exist_ok=True)
        self.proofs_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._fence_sync_lock = threading.Lock()
        self._tx_thread: int | None = None
        self._overview_locks = {scope: threading.Lock() for scope in ("public", "operator", "proofs")}
        self.stage_desk_visibility = None
        self.stage_desk_upsert = None
        self._vault_lock = threading.Lock()
        self._verified_index_cache: tuple[vault._FileVersion, bytes, str] | None = None
        self._verified_index_state: tuple[vault._FileVersion, list[str], list[bytes]] | None = None
        self._pending_counts_lock = threading.Lock()
        self._pending_counts_cache: tuple[float, int, dict[str, dict[str, int]]] | None = None
        self._overview_cache: dict[str, tuple[float, tuple, dict[str, Any]]] = {}
        self._battle_topology_lock = threading.Lock()
        self._battle_topology_cache: dict[str, tuple] = {}
        self._battle_topology_pg_ttl_s: float = BATTLE_TOPOLOGY_PG_TTL_S
        self._ci_closing = {}
        self._task_read_cache_lock = threading.Lock()
        self._task_list_cache: OrderedDict[tuple[Any, ...], tuple[int, float, bytes, str]] = OrderedDict()
        self._task_list_inflight: dict[tuple[Any, ...], tuple[threading.Lock, int]] = {}
        self._task_ranked_ids_cache: OrderedDict[
            tuple[Any, ...], tuple[int, float, _task_reads.TaskCounts, tuple[str, ...], bool]
        ] = OrderedDict()
        self._task_ranked_ids_inflight: dict[tuple[Any, ...], tuple[threading.Lock, int]] = {}
        self._task_detail_cache: OrderedDict[tuple[Any, ...], tuple[int, float, dict[str, Any], bytes]] = OrderedDict()
        self._task_missing_cache: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._task_list_cache_ttl_s: float = TASK_LIST_CACHE_TTL_S
        self._task_ranked_ids_cache_ttl_s: float = TASK_RANKED_IDS_CACHE_TTL_S
        self._task_detail_cache_ttl_s: float = TASK_DETAIL_CACHE_TTL_S
        self._task_missing_cache_ttl_s: float = TASK_MISSING_CACHE_TTL_S
        self._submissions_list_cache: OrderedDict[tuple[Any, ...], tuple[int, float, bytes, str]] = OrderedDict()
        self._submissions_list_inflight: dict[tuple[Any, ...], tuple[threading.Lock, int]] = {}
        self._submissions_list_cache_ttl_s: float = SUBMISSIONS_LIST_CACHE_TTL_S
        self._desks_cache: tuple[int, float, bytes, str] | None = None
        self._desks_inflight_lock = threading.Lock()
        self._desks_cache_ttl_s: float = DESKS_CACHE_TTL_S
        self._hidden_desk_slugs_cache: tuple[int, float, frozenset[str]] | None = None
        self._active_hard_flags_lock = threading.Lock()
        self._active_hard_flags_cache: tuple[int, float, dict[str, dict[str, Any]]] | None = None
        self._hard_flags_cache_ttl_s: float = HARD_FLAGS_CACHE_TTL_S
        self._leck_bytes_lock = threading.Lock()
        self._leck_bytes_cache: tuple[float, tuple[int, int] | None, int] | None = None
        self._leck_table_ready: bool = False
        self._scoring_cache_lock = threading.Lock()
        self._scoring_tiers_cache: tuple[float, dict[str, Any], dict[str, Any]] | None = None
        self._cp_points_cache: dict[str, tuple[float, int]] = {}
        self._cp_impact_totals_cache: tuple[float, dict[str, Any]] | None = None
        self._catalogue_features_ready: bool = False
        self._rating_board = RatingBoard()
        self._write_epoch: int = 0
        self._catalogue_epoch: int = 0
        self._points_epoch: int = 0
        self._project_epoch: int = 0
        # isolation_level=None => autocommit mode so every transaction is explicitly BEGIN IMMEDIATE / COMMIT / ROLLBACK
        if self.three_db_lifecycle is not None:
            from .three_db import connect_store
            self._conn = connect_store(self.three_db_lifecycle)
            try:
                with self._lock:
                    self._ensure_submission_priority_column_locked()
                    if isinstance(self._conn, sqlite3.Connection):
                        with self._tx():
                            ensure_submission_telemetry_columns(self._conn, "submissions")
                            ensure_submission_telemetry_columns(self._conn, "goldbach_leases")
                    else:
                        ensure_submission_telemetry_columns(self._conn, "submissions")
                        ensure_submission_telemetry_columns(self._conn, "goldbach_leases")
                        if hasattr(self._conn, "pg"):
                            scope = "scope_" + self._conn.schema.removeprefix("core_")
                            scope_cols = {
                                row[0]
                                for row in self._conn.pg.execute(
                                    "SELECT column_name FROM information_schema.columns "
                                    "WHERE table_schema=%s AND table_name='goldbach_leases'",
                                    (scope,),
                                )
                            }
                            if not {"reasoning_effort", "token_usage", "task_time_ms"} <= scope_cols:
                                raise RuntimeError("PostgreSQL core requires the submission telemetry migration")
                    self._migrate_token_scopes_locked()
                self._rebuild_verified_index()
            except BaseException:
                self._conn.close()
                raise
            return
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA_SQL)
            self._ensure_archive_columns_locked()
            self._ensure_governance_columns_locked()
            self._ensure_ci_v4_columns_locked()
            self._migrate_token_scopes_locked()
            now = int(time.time())
            with self._tx():
                for slug, zh, en in DEFAULT_DESKS:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO desks(slug, title_zh, title_en, created_at) VALUES(?,?,?,?)",
                        (slug, zh, en, now),
                    )
        # Reconcile verified-imports.json from committed DB truth on startup (outside self._lock)
        self._rebuild_verified_index()

    def current_dispatch_mode(self) -> str:
        return ci_v4.effective_ci_dispatch_mode()

    def _conn_change_token(self) -> tuple[int, int]:
        try:
            changes = int(getattr(self._conn, "total_changes", 0) or 0)
        except sqlite3.Error:
            changes = -1
        return (self._write_epoch, changes)

    def _catalogue_change_token(self) -> tuple[int, int]:
        try:
            changes = int(getattr(self._conn, "total_changes", 0) or 0)
        except sqlite3.Error:
            changes = -1
        return (self._catalogue_epoch, changes)

    def ci_closing(self, task_id, sha):
        return self._ci_closing.get(task_id) == sha and bool(sha)

    def set_ci_closing(self, tasks):
        with self._task_read_cache_lock:
            if self._ci_closing != tasks:
                self._ci_closing = tasks
                self._catalogue_epoch += 1
                self._task_list_cache.clear()
                self._task_ranked_ids_cache.clear()
                self._task_detail_cache.clear()
                self._task_missing_cache.clear()

    def _invalidate_read_caches(
        self,
        *,
        catalogue: bool = True,
        points: bool = False,
        project: bool = False,
    ) -> None:
        self._write_epoch += 1
        self._pending_counts_cache = None
        if catalogue:
            with self._task_read_cache_lock:
                self._submissions_list_cache.clear()
                self._task_list_cache.clear()
                self._task_ranked_ids_cache.clear()
                self._task_detail_cache.clear()
                self._task_missing_cache.clear()
                self._desks_cache = None
                self._hidden_desk_slugs_cache = None
            self._catalogue_epoch += 1
            self._points_epoch += 1
            self._project_epoch += 1
            proj_lock = getattr(self, "_project_overview_lock", None)
            proj_cache = getattr(self, "_project_overview_cache", None)
            if proj_lock is not None and proj_cache is not None:
                with proj_lock:
                    proj_cache.clear()
            self._overview_cache = {}
            with self._battle_topology_lock:
                self._battle_topology_cache.clear()
            with self._active_hard_flags_lock:
                self._active_hard_flags_cache = None
            with self._scoring_cache_lock:
                self._scoring_tiers_cache = None
                self._cp_points_cache.clear()
                self._cp_impact_totals_cache = None
        else:
            # Operational writes (submissions, jobs, CI progress/rejections, tokens, projects)
            # do not modify desks, tasks, verified_proofs, hard flags, battle topologies, or
            # accepted contributor points. Keep catalogue, public submissions micro-cache,
            # project overview cache (unless project=True), and points caches warm unless an
            # explicit flag requests immediate invalidation.
            proofs_entry = self._overview_cache.get("proofs")
            self._overview_cache = {"proofs": proofs_entry} if proofs_entry is not None else {}
            if project:
                self._project_epoch += 1
                proj_lock = getattr(self, "_project_overview_lock", None)
                proj_cache = getattr(self, "_project_overview_cache", None)
                if proj_lock is not None and proj_cache is not None:
                    with proj_lock:
                        proj_cache.clear()
            if points:
                self._points_epoch += 1
                with self._scoring_cache_lock:
                    self._cp_points_cache.clear()
                    self._cp_impact_totals_cache = None

    def _pg_task_read_cache_enabled(self) -> bool:
        return (
            hasattr(getattr(self, "_conn", None), "pg")
            and getattr(self, "_tx_thread", None) != threading.get_ident()
        )

    def get_cached_public_desks_json(
        self,
        builder: Callable[[], dict[str, Any]],
    ) -> tuple[bytes, str]:
        ttl = float(getattr(self, "_desks_cache_ttl_s", 0.0) or 0.0)
        if ttl <= 0.0 or not self._pg_task_read_cache_enabled():
            raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return raw, '"' + hashlib.sha256(raw).hexdigest() + '"'

        now = time.monotonic()
        with self._task_read_cache_lock:
            epoch = self._catalogue_epoch
            entry = self._desks_cache
            if entry is not None and entry[0] == epoch and now < entry[1]:
                return entry[2], entry[3]

        with self._desks_inflight_lock:
            now = time.monotonic()
            with self._task_read_cache_lock:
                epoch = self._catalogue_epoch
                entry = self._desks_cache
                if entry is not None and entry[0] == epoch and now < entry[1]:
                    return entry[2], entry[3]
                start_epoch = epoch
            raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
            done = time.monotonic()
            with self._task_read_cache_lock:
                if self._catalogue_epoch == start_epoch:
                    self._desks_cache = (start_epoch, done + ttl, raw, etag)
            return raw, etag

    def get_cached_public_task_list_json(
        self,
        key: tuple[Any, ...],
        builder: Callable[[], dict[str, Any]],
    ) -> tuple[bytes, str]:
        ttl = float(getattr(self, "_task_list_cache_ttl_s", 0.0) or 0.0)
        if ttl <= 0.0 or not self._pg_task_read_cache_enabled():
            raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return raw, '"' + hashlib.sha256(raw).hexdigest() + '"'

        now = time.monotonic()
        with self._task_read_cache_lock:
            epoch = self._catalogue_epoch
            entry = self._task_list_cache.get(key)
            if entry is not None and entry[0] == epoch and now < entry[1]:
                self._task_list_cache.move_to_end(key)
                return entry[2], entry[3]
            flight = self._task_list_inflight.get(key)
            if flight is None:
                key_lock = threading.Lock()
                self._task_list_inflight[key] = (key_lock, 1)
            else:
                key_lock = flight[0]
                self._task_list_inflight[key] = (key_lock, flight[1] + 1)

        try:
            with key_lock:
                now = time.monotonic()
                with self._task_read_cache_lock:
                    epoch = self._catalogue_epoch
                    entry = self._task_list_cache.get(key)
                    if entry is not None and entry[0] == epoch and now < entry[1]:
                        self._task_list_cache.move_to_end(key)
                        return entry[2], entry[3]
                    start_epoch = epoch
                raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
                done = time.monotonic()
                with self._task_read_cache_lock:
                    if self._catalogue_epoch == start_epoch:
                        self._task_list_cache[key] = (start_epoch, done + ttl, raw, etag)
                        self._task_list_cache.move_to_end(key)
                        while len(self._task_list_cache) > TASK_LIST_CACHE_MAX:
                            self._task_list_cache.popitem(last=False)
                return raw, etag
        finally:
            with self._task_read_cache_lock:
                flight = self._task_list_inflight.get(key)
                if flight is not None:
                    if flight[1] <= 1:
                        self._task_list_inflight.pop(key, None)
                    else:
                        self._task_list_inflight[key] = (flight[0], flight[1] - 1)

    def get_cached_public_ranked_task_ids(
        self,
        key: tuple[Any, ...],
        *,
        offset: int,
        limit: int,
        loader: Callable[[int | None], tuple[_task_reads.TaskCounts, list[str]]],
    ) -> tuple[_task_reads.TaskCounts, list[str]]:
        ttl = float(getattr(self, "_task_ranked_ids_cache_ttl_s", 0.0) or 0.0)
        if ttl <= 0.0 or not self._pg_task_read_cache_enabled():
            counts, ids = loader(offset + limit)
            return counts, ids[offset:offset + limit]

        needed = offset + limit
        now = time.monotonic()
        with self._task_read_cache_lock:
            epoch = self._catalogue_epoch
            entry = self._task_ranked_ids_cache.get(key)
            if entry is not None and entry[0] == epoch and now < entry[1]:
                counts, ids_tuple, complete = entry[2], entry[3], entry[4]
                if complete or needed <= len(ids_tuple):
                    self._task_ranked_ids_cache.move_to_end(key)
                    return counts, list(ids_tuple[offset:needed])
            flight = self._task_ranked_ids_inflight.get(key)
            if flight is None:
                key_lock = threading.Lock()
                self._task_ranked_ids_inflight[key] = (key_lock, 1)
            else:
                key_lock = flight[0]
                self._task_ranked_ids_inflight[key] = (key_lock, flight[1] + 1)

        try:
            with key_lock:
                now = time.monotonic()
                with self._task_read_cache_lock:
                    epoch = self._catalogue_epoch
                    entry = self._task_ranked_ids_cache.get(key)
                    if entry is not None and entry[0] == epoch and now < entry[1]:
                        counts, ids_tuple, complete = entry[2], entry[3], entry[4]
                        if complete or needed <= len(ids_tuple):
                            self._task_ranked_ids_cache.move_to_end(key)
                            return counts, list(ids_tuple[offset:needed])
                    start_epoch = epoch
                fetch_limit = (
                    TASK_RANKED_IDS_PREFIX_LIMIT
                    if needed <= TASK_RANKED_IDS_PREFIX_LIMIT
                    else None
                )
                counts, fetched_ids = loader(fetch_limit)
                ids_tuple = tuple(fetched_ids)
                complete = fetch_limit is None or len(ids_tuple) >= counts.total
                done = time.monotonic()
                with self._task_read_cache_lock:
                    if self._catalogue_epoch == start_epoch:
                        self._task_ranked_ids_cache[key] = (
                            start_epoch,
                            done + ttl,
                            counts,
                            ids_tuple,
                            complete,
                        )
                        self._task_ranked_ids_cache.move_to_end(key)
                        while len(self._task_ranked_ids_cache) > TASK_RANKED_IDS_CACHE_MAX:
                            self._task_ranked_ids_cache.popitem(last=False)
                return counts, list(ids_tuple[offset:needed])
        finally:
            with self._task_read_cache_lock:
                flight = self._task_ranked_ids_inflight.get(key)
                if flight is not None:
                    if flight[1] <= 1:
                        self._task_ranked_ids_inflight.pop(key, None)
                    else:
                        self._task_ranked_ids_inflight[key] = (flight[0], flight[1] - 1)

    def get_cached_public_task_detail(
        self,
        task_id: str,
        point_bucket: int,
        loader: Callable[[], dict[str, Any] | None],
    ) -> tuple[dict[str, Any] | None, bytes | None]:
        detail_ttl = float(getattr(self, "_task_detail_cache_ttl_s", 0.0) or 0.0)
        missing_ttl = float(getattr(self, "_task_missing_cache_ttl_s", 0.0) or 0.0)
        if (detail_ttl <= 0.0 and missing_ttl <= 0.0) or not self._pg_task_read_cache_enabled():
            return loader(), None

        key = (task_id, point_bucket)
        now = time.monotonic()
        with self._task_read_cache_lock:
            epoch = self._catalogue_epoch
            entry = self._task_detail_cache.get(key)
            if entry is not None and entry[0] == epoch and now < entry[1]:
                self._task_detail_cache.move_to_end(key)
                return dict(entry[2]), entry[3]
            miss = self._task_missing_cache.get(task_id)
            if miss is not None and miss[0] == epoch and now < miss[1]:
                self._task_missing_cache.move_to_end(task_id)
                return None, None
            start_epoch = epoch

        task = loader()
        if task is None:
            if missing_ttl > 0.0:
                done = time.monotonic()
                with self._task_read_cache_lock:
                    if self._catalogue_epoch == start_epoch:
                        self._task_missing_cache[task_id] = (start_epoch, done + missing_ttl)
                        self._task_missing_cache.move_to_end(task_id)
                        while len(self._task_missing_cache) > TASK_MISSING_CACHE_MAX:
                            self._task_missing_cache.popitem(last=False)
            return None, None

        raw = json.dumps(task, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if detail_ttl > 0.0:
            done = time.monotonic()
            with self._task_read_cache_lock:
                if self._catalogue_epoch == start_epoch:
                    self._task_missing_cache.pop(task_id, None)
                    self._task_detail_cache[key] = (
                        start_epoch,
                        done + detail_ttl,
                        dict(task),
                        raw,
                    )
                    self._task_detail_cache.move_to_end(key)
                    while len(self._task_detail_cache) > TASK_DETAIL_CACHE_MAX:
                        self._task_detail_cache.popitem(last=False)
        return task, raw

    def get_cached_public_submissions_json(
        self,
        key: tuple[Any, ...],
        builder: Callable[[], dict[str, Any]],
    ) -> tuple[bytes, str]:
        ttl = float(getattr(self, "_submissions_list_cache_ttl_s", 0.0) or 0.0)
        if ttl <= 0.0 or not self._pg_task_read_cache_enabled():
            raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return raw, '"' + hashlib.sha256(raw).hexdigest() + '"'

        now = time.monotonic()
        with self._task_read_cache_lock:
            epoch = self._catalogue_epoch
            entry = self._submissions_list_cache.get(key)
            if entry is not None and entry[0] == epoch and now < entry[1]:
                self._submissions_list_cache.move_to_end(key)
                return entry[2], entry[3]
            flight = self._submissions_list_inflight.get(key)
            if flight is None:
                key_lock = threading.Lock()
                self._submissions_list_inflight[key] = (key_lock, 1)
            else:
                key_lock = flight[0]
                self._submissions_list_inflight[key] = (key_lock, flight[1] + 1)

        try:
            with key_lock:
                now = time.monotonic()
                with self._task_read_cache_lock:
                    epoch = self._catalogue_epoch
                    entry = self._submissions_list_cache.get(key)
                    if entry is not None and entry[0] == epoch and now < entry[1]:
                        self._submissions_list_cache.move_to_end(key)
                        return entry[2], entry[3]
                    start_epoch = epoch
                raw = json.dumps(builder(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
                done = time.monotonic()
                with self._task_read_cache_lock:
                    if self._catalogue_epoch == start_epoch:
                        self._submissions_list_cache[key] = (start_epoch, done + ttl, raw, etag)
                        self._submissions_list_cache.move_to_end(key)
                        while len(self._submissions_list_cache) > SUBMISSIONS_LIST_CACHE_MAX:
                            self._submissions_list_cache.popitem(last=False)
                return raw, etag
        finally:
            with self._task_read_cache_lock:
                flight = self._submissions_list_inflight.get(key)
                if flight is not None:
                    if flight[1] <= 1:
                        self._submissions_list_inflight.pop(key, None)
                    else:
                        self._submissions_list_inflight[key] = (flight[0], flight[1] - 1)

    @contextmanager
    def _read_core(self, *, short: bool = False):
        """Keep point reads cheap and run bulk reads off the platform writer.

        Nested reads in a write transaction must see that transaction's changes.
        A separate reader is always bound and checked by the active lifecycle.
        """
        core = getattr(self, "three_db_lifecycle", None)
        nested = getattr(self, "_tx_thread", None) == threading.get_ident()
        if core is None or nested or (short and getattr(self._conn, "pg", None) is None):
            with self._lock:
                yield self._conn
        elif not short:
            with core._db(core.core_path) as db:
                yield db
        elif self._lock.acquire(blocking=False):
            try:
                yield self._conn
            finally:
                self._lock.release()
        else:
            # Only a contended PostgreSQL point read may use spare pool capacity.
            # Catch capacity failures before yielding so a caller can never run twice.
            target = self._conn.schema, self._conn.workspace
            with ExitStack() as stack:
                try:
                    db = stack.enter_context(core._db(core.core_path, spare_for=target))
                except NoSpareSession:
                    stack.enter_context(self._lock)
                    db = self._conn
                yield db

    @contextmanager
    def _pg_pooled_write_conn(self):
        """Open a pooled autocommit PostgreSQL connection for independent single-table writes.

        Never acquires PlatformStore._lock or the schema-wide pg_advisory_xact_lock,
        while still validating core_authority and workspace identity and firing
        PostgreSQL core_writer_guard triggers on write statements.
        """
        core = getattr(self, "three_db_lifecycle", None)
        if core is None or getattr(self._conn, "pg", None) is None:
            raise RuntimeError("Pooled PostgreSQL write connection unavailable")
        from ..core_postgres import connect as pg_connect

        db = pg_connect(core.core_path, read_only=False, pooled=True)
        if db is None:
            raise RuntimeError("PostgreSQL workspace binding disappeared")
        try:
            if (db.schema, db.workspace) != (self._conn.schema, self._conn.workspace):
                raise ValueError("PostgreSQL writer and platform workspace disagree")
            yield db
        finally:
            db.close()

    def _sync_task_fences_unlocked(self, entries) -> None:
        lifecycle = self.three_db_lifecycle
        if lifecycle is None:
            return
        from . import three_db

        with self._fence_sync_lock:
            three_db.sync_task_fences(None, lifecycle, entries=entries)

    @contextmanager
    def _tx(
        self,
        *,
        after_commit=None,
        changed: Callable[[], bool] | None = None,
        catalogue: bool | Callable[[], bool] = True,
        points: bool | Callable[[], bool] = False,
        project: bool | Callable[[], bool] = False,
    ) -> Iterator[None]:
        """Explicit BEGIN IMMEDIATE write transaction with guaranteed ROLLBACK on error."""
        pending_fences = None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._tx_thread = threading.get_ident()
            try:
                yield
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            finally:
                self._tx_thread = None
            did_catalogue = catalogue() if callable(catalogue) else bool(catalogue)
            if changed is None or changed():
                did_points = points() if callable(points) else bool(points)
                did_project = project() if callable(project) else bool(project)
                self._invalidate_read_caches(
                    catalogue=did_catalogue, points=did_points, project=did_project,
                )
            if after_commit is not None:
                after_commit()
            if self.three_db_lifecycle is not None:
                from . import three_db
                pending_fences = three_db.pending_task_fence_entries(self._conn)
        if pending_fences is not None:
            self._sync_task_fences_unlocked(pending_fences)

    def close(self) -> None:
        with self._fence_sync_lock:
            with self._lock:
                self._conn.close()

    def _audit_locked(self, action: str, actor_handle: str, target: str, detail: Any = None) -> None:
        self._conn.execute(
            "INSERT INTO audit_log(action, actor_handle, target, detail_json, created_at) VALUES(?,?,?,?,?)",
            (action, actor_handle, target, json.dumps(detail or {}, ensure_ascii=False), int(time.time())),
        )

    # ------------------------------------------------------------------
    # Desks, Routes & Task Catalogue
    # ------------------------------------------------------------------

    @contextmanager
    def _directory_reader(self):
        # A burst of small reads usually clears faster than opening independent
        # transactions. Bound this grace period before trying a spare PG reader.
        if self._lock.acquire(timeout=0.010):
            try:
                yield self._conn
            finally:
                self._lock.release()
        else:
            with PlatformStore._read_core(self, short=True) as db:
                yield db

    def hidden_desk_slugs(self) -> set[str]:
        """Return desk slugs that must NOT appear on the public frontend (reserve or deleted)."""
        ttl = float(getattr(self, "_desks_cache_ttl_s", 0.0) or 0.0)
        use_cache = ttl > 0.0 and self._pg_task_read_cache_enabled()
        start_epoch = 0
        if use_cache:
            now_mono = time.monotonic()
            with self._task_read_cache_lock:
                start_epoch = self._catalogue_epoch
                entry = self._hidden_desk_slugs_cache
                if entry is not None and entry[0] == start_epoch and now_mono < entry[1]:
                    return set(entry[2])
        with self._directory_reader() as db:
            rows = db.execute("SELECT slug FROM desks WHERE visibility != 'public'").fetchall()
        slugs = frozenset(r["slug"] for r in rows)
        if use_cache:
            done_mono = time.monotonic()
            with self._task_read_cache_lock:
                if self._catalogue_epoch == start_epoch:
                    self._hidden_desk_slugs_cache = (start_epoch, done_mono + ttl, slugs)
        return set(slugs)

    def _has_desk_profiles_locked(self) -> bool:
        return _conn_has_desk_profiles(self._conn)

    def _ensure_desk_profiles_locked(self) -> None:
        if not self._has_desk_profiles_locked():
            from .three_db import DESK_PROFILES_DDL
            self._conn.execute(DESK_PROFILES_DDL)

    def _has_hard_flag_tables_locked(self) -> bool:
        return _conn_has_hard_flag_tables(self._conn)

    def _ensure_hard_flag_tables_locked(self) -> None:
        if not self._has_hard_flag_tables_locked():
            from .three_db import HARD_FLAGS_STATEMENTS
            for stmt in HARD_FLAGS_STATEMENTS:
                self._conn.execute(stmt)

    def _has_agent_exchange_tables_locked(self) -> bool:
        return _conn_has_agent_exchange_tables(self._conn)

    def _ensure_agent_exchange_tables_locked(self) -> None:
        if self._has_agent_exchange_tables_locked():
            return
        if not isinstance(self._conn, sqlite3.Connection):
            raise StoreError(
                "agent_exchange_unavailable",
                "agent exchange tables require PostgreSQL core migration",
                status=503,
            )
        from .three_db import AGENT_EXCHANGE_STATEMENTS
        for stmt in AGENT_EXCHANGE_STATEMENTS:
            self._conn.execute(stmt)

    def _ensure_task_ratings_table_locked(self) -> None:
        from . import task_ratings

        if task_ratings.conn_has_table(self._conn):
            if isinstance(self._conn, sqlite3.Connection):
                ensure_task_rating_tags_column(self._conn)
            return
        if not isinstance(self._conn, sqlite3.Connection):
            raise StoreError(
                "task_ratings_unavailable",
                "task ratings table requires PostgreSQL core migration (migrate-task-ratings)",
                status=503,
            )
        from .three_db import TASK_RATINGS_STATEMENTS
        for stmt in TASK_RATINGS_STATEMENTS:
            self._conn.execute(stmt)

    def is_actor_handle_banned(self, handle: str) -> str | None:
        clean = str(handle or "").strip()
        if not clean:
            return None
        with self._read_core(short=True) as db:
            row = db.execute(
                "SELECT ban_reason FROM actors WHERE LOWER(handle) = LOWER(?) AND banned = 1 LIMIT 1",
                (clean,),
            ).fetchone()
        if row is None:
            return None
        return str(row["ban_reason"] or "actor banned")

    def list_routes(
        self,
        *,
        desk: str | None = None,
        status: str = "approved",
        include_all: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if desk:
            clauses.append("r.desk = ?")
            params.append(desk)
        if not include_all:
            clauses.append("r.status = ?")
            params.append(status)
            if status == "approved":
                clauses.append("d.visibility = 'public'")
        elif status and status != "all":
            clauses.append("r.status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # A desk's approved routes are a short read. Decode feeds after releasing the reader.
        # Offline catalogue validation calls this method with a CallbackReader.
        reader = PlatformStore._directory_reader(self) if desk and not include_all else PlatformStore._read_core(self)
        with reader as db:
            rows = db.execute(
                f"""
                SELECT r.* FROM routes r
                JOIN desks d ON d.slug = r.desk
                {where}
                ORDER BY r.desk ASC, r.created_at ASC, r.id ASC
                """,
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["feeds"] = json.loads(d.pop("feeds_json", "[]") or "[]")
            out.append(d)
        return out

    def upsert_route(
        self,
        desk: str,
        route_id: str,
        *,
        title_zh: str,
        title_en: str,
        description_zh: str = "",
        description_en: str = "",
        feeds: list[str] | None = None,
        actor_handle: str = "system",
        is_admin: bool = True,
    ) -> dict[str, Any]:
        if not policy.ROUTE_ID_RE.fullmatch(route_id):
            raise StoreError("invalid_route", f"invalid route id: {route_id!r}")
        with self._tx():
            desk_row = self._conn.execute("SELECT visibility FROM desks WHERE slug = ?", (desk,)).fetchone()
            if not desk_row:
                raise StoreError("unknown_desk", f"unknown desk: {desk!r}", status=404)
            if desk_row["visibility"] == "deleted":
                raise StoreError("desk_deleted", f"desk {desk!r} has been removed", status=409)
            existing = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            now = int(time.time())
            if is_admin:
                self._conn.execute(
                    """
                    INSERT INTO routes(
                        desk, id, title_zh, title_en, description_zh, description_en,
                        feeds_json, status, requested_by, reviewed_by, reviewed_at, review_note, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(desk, id) DO UPDATE SET
                        title_zh=excluded.title_zh, title_en=excluded.title_en,
                        description_zh=excluded.description_zh, description_en=excluded.description_en,
                        feeds_json=excluded.feeds_json, status='approved',
                        reviewed_by=excluded.reviewed_by, reviewed_at=excluded.reviewed_at
                    """,
                    (
                        desk, route_id, title_zh, title_en, description_zh, description_en,
                        json.dumps(feeds or []), "approved", actor_handle, actor_handle, now, "", now,
                    ),
                )
                self._audit_locked("route.upsert", actor_handle, f"{desk}/{route_id}", {"title_en": title_en, "status": "approved"})
            else:
                if existing:
                    raise StoreError(
                        "forbidden",
                        "modifying an existing route requires admin scope",
                        status=403,
                    )
                self._conn.execute(
                    """
                    INSERT INTO routes(
                        desk, id, title_zh, title_en, description_zh, description_en,
                        feeds_json, status, requested_by, reviewed_by, reviewed_at, review_note, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        desk, route_id, title_zh, title_en, description_zh, description_en,
                        json.dumps(feeds or []), "approved", actor_handle, actor_handle, now, "", now,
                    ),
                )
                self._audit_locked("route.create", actor_handle, f"{desk}/{route_id}", {"title_en": title_en, "status": "approved"})
            row = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            out = dict(row)
            out["feeds"] = json.loads(out.pop("feeds_json", "[]") or "[]")
            return out

    def review_route(
        self,
        desk: str,
        route_id: str,
        *,
        approve: bool,
        actor_handle: str,
        note: str = "",
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            if not row:
                raise StoreError("route_not_found", f"route {desk}/{route_id} not found", status=404)
            new_status = "approved" if approve else "rejected"
            now = int(time.time())
            self._conn.execute(
                "UPDATE routes SET status=?, reviewed_by=?, reviewed_at=?, review_note=? WHERE desk=? AND id=?",
                (new_status, actor_handle, now, note, desk, route_id),
            )
            self._audit_locked(
                "route.approve" if approve else "route.reject",
                actor_handle,
                f"{desk}/{route_id}",
                {"note": note, "previous_status": row["status"]},
            )
            updated = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            out = dict(updated)
            out["feeds"] = json.loads(out.pop("feeds_json", "[]") or "[]")
            return out

    def delete_route(
        self,
        desk: str,
        route_id: str,
        *,
        actor_handle: str,
        reason: str = "",
    ) -> dict[str, Any]:
        with self._tx():
            row = self._conn.execute("SELECT * FROM routes WHERE desk=? AND id=?", (desk, route_id)).fetchone()
            if not row:
                raise StoreError("route_not_found", f"route {desk}/{route_id} not found", status=404)
            now = int(time.time())
            settled_rows = self._conn.execute(
                "SELECT id, updated_at, metadata_json FROM tasks WHERE desk=? AND route_id=? AND status != 'open'",
                (desk, route_id),
            ).fetchall()
            for sr in settled_rows:
                if sr["updated_at"]:
                    meta_json = self._stamp_settled_meta(sr["metadata_json"], sr["updated_at"])
                    self._conn.execute(
                        "UPDATE tasks SET metadata_json=? WHERE id=?",
                        (meta_json, sr["id"]),
                    )
            reassigned = self._conn.execute(
                "UPDATE tasks SET route_id='default', updated_at=? WHERE desk=? AND route_id=?",
                (now, desk, route_id),
            ).rowcount
            self._conn.execute("DELETE FROM routes WHERE desk=? AND id=?", (desk, route_id))
            self._audit_locked(
                "route.delete",
                actor_handle,
                f"{desk}/{route_id}",
                {"reason": reason, "reassigned_tasks": reassigned},
            )
            return {"deleted": True, "desk": desk, "id": route_id, "reassigned_tasks": reassigned}

    # ------------------------------------------------------------------
    # One-Step Submissions (Zero Two-Phase Ticket / Zero Ping-Pong)
    # ------------------------------------------------------------------

    def prepare_task_target(self, task_id: str, kind: str = "prove", *, can_view_reserve: bool = False,
                            can_view_deleted: bool = False) -> dict[str, Any]:
        if kind not in ("prove", "refute", "cut"):
            raise StoreError("invalid_kind", "kind must be prove, refute, or cut")
        task = self.get_task(task_id, can_view_reserve=can_view_reserve, can_view_deleted=can_view_deleted)
        if task["status"] != "open":
            raise StoreError("task_not_open", f"task {task_id!r} is {task['status']}", status=409)
        imports = task["imports"] if "without-mathlib" in task.get("proof_flags", ()) else ["Mathlib"]
        header = "".join(f"import {module}\n" for module in imports)
        if header:
            header += "\n"
        if kind == "prove":
            target_module = task["module"]
            target_file = task["file"]
            template = (
                f"{header}"
                f"{policy.task_theorem_header(target_module, task['statement'], kind)}\n"
                f"  sorry\n"
            )
        elif kind == "refute":
            target_module, target_file = policy.refute_module_for(task["desk"], task["id"])
            template = (
                f"{header}"
                f"{policy.task_theorem_header(target_module, task['statement'], kind)}\n"
                f"  sorry\n"
            )
        else:
            if task["depth"] >= policy.MAX_CUT_DEPTH:
                raise StoreError("cut_depth_limit", f"task depth {task['depth']} reached max {policy.MAX_CUT_DEPTH}", status=409)
            live_cuts = sum(1 for r in task["reductions"] if r["state"] == "live")
            if live_cuts >= policy.MAX_LIVE_CUTS_PER_PARENT:
                raise StoreError("cut_limit_reached", f"task already has {live_cuts} live cuts", status=409)
            nonce = secrets.token_hex(12)
            target_module, target_file = policy.cut_module_for(task["desk"], task["id"], nonce)
            template = (
                f"{header}"
                f"-- child 1 zh: 第一个子引理中文说明\n"
                f"-- child 1 en: First sub-lemma description\n"
                f"-- child 2 zh: 第二个子引理中文说明\n"
                f"-- child 2 en: Second sub-lemma description\n"
                f"theorem cut_reduction (h1 : True) (h2 : True) : ({task['statement']}) := by\n"
                f"  sorry\n"
            )
        return {
            "task": task,
            "hard_flag": task.get("hard_flag"),
            "discussion": task_discussion_links(task["id"]),
            "kind": kind,
            "target_module": target_module,
            "target_file": target_file,
            "statement": task["statement"],
            "statement_sha256": task["statement_sha256"],
            "template": template,
        }

    @staticmethod
    def _is_compile_error_rejection(diagnostic: str, result_json: str | None) -> bool:
        """Return True only for user-attributable Lean compile_error rejections (never infra/timeout/OOM)."""
        if str(diagnostic or "").lstrip().startswith("[compile_error]"):
            return True
        if result_json:
            try:
                parsed = json.loads(result_json)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict) and str(parsed.get("error_code") or "").strip() == "compile_error":
                return True
        return False

    def _check_task_compile_error_cooldown_on(
        self,
        db: Any,
        *,
        actor: dict[str, Any],
        task_id: str,
        now: int,
    ) -> None:
        """Reject runaway same-task compile_error retry loops with a scoped HTTP 429 soft cooldown."""
        scopes = set(actor.get("scopes") or ())
        if scopes & COMPILE_ERROR_COOLDOWN_EXEMPT_SCOPES:
            return
        actor_id = actor.get("actor_id")
        if not actor_id:
            return
        cutoff = now - COMPILE_ERROR_COOLDOWN_WINDOW_SECONDS
        rows = db.execute(
            """
            SELECT s.state, s.diagnostic, COALESCE(s.finished_at, s.created_at) AS ts, j.result_json
            FROM submissions s
            LEFT JOIN jobs j ON j.target_id = s.id AND j.kind = 'verify'
            WHERE s.actor_id = ? AND s.task_id = ?
              AND COALESCE(s.finished_at, s.created_at) >= ?
              AND s.state IN ('accepted', 'rejected')
            ORDER BY COALESCE(s.finished_at, s.created_at) DESC, s.id DESC
            LIMIT 32
            """,
            (actor_id, task_id, cutoff),
        ).fetchall()

        streak = 0
        latest_ce_ts = 0
        for r in rows:
            if r["state"] == "accepted":
                break
            if self._is_compile_error_rejection(r["diagnostic"], r["result_json"]):
                streak += 1
                ts = int(r["ts"] or 0)
                if ts > latest_ce_ts:
                    latest_ce_ts = ts

        cooldown_s = 0
        for min_streak, tier_cooldown in COMPILE_ERROR_COOLDOWN_TIERS:
            if streak >= min_streak:
                cooldown_s = tier_cooldown
                break
        if cooldown_s <= 0 or latest_ce_ts <= 0:
            return

        retry_at = latest_ce_ts + cooldown_s
        retry_after = retry_at - now
        if retry_after > 0:
            raise StoreError(
                "task_compile_error_cooldown",
                f"Too many consecutive compile_error submissions ({streak} in 1h) on task {task_id!r}. "
                f"Please compile and verify locally with `lake env lean` (0 errors) before resubmitting; "
                f"retry in {retry_after}s. / 该题1小时内连续 compile_error 已达 {streak} 次，"
                f"请先在本地运行 `lake env lean` 编译通过无报错后再提交（{retry_after} 秒后可重试）。",
                status=429,
                details={
                    "task_id": task_id,
                    "consecutive_compile_errors": streak,
                    "cooldown_seconds": cooldown_s,
                    "retry_after_seconds": retry_after,
                    "retry_at": retry_at,
                },
            )

    def _check_task_compile_error_cooldown_locked(
        self,
        *,
        actor: dict[str, Any],
        task_id: str,
        now: int,
    ) -> None:
        self._check_task_compile_error_cooldown_on(self._conn, actor=actor, task_id=task_id, now=now)

    def create_submission(
        self,
        *,
        task_id: str,
        kind: str,
        files: dict[str, bytes | Path],
        actor: dict[str, Any],
        model: str = "",
        harness: str = "",
        harness_version: str = "",
        reasoning_effort: str | None = None,
        token_usage: int | None = None,
        task_time_ms: int | None = None,
        target_module: str | None = None,
        target_file: str | None = None,
        desk_submission_id: str = "",
        compile_profile: str = "",
        priority: int = 0,
        verification_owner: tuple[Any, int] | None = None,
        verification_purchases: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        if kind not in ("prove", "refute", "cut"):
            raise StoreError("invalid_kind", "kind must be prove, refute, or cut")
        try:
            norm_compile_profile = policy.normalize_compile_profile(compile_profile)
        except ValueError as exc:
            raise StoreError("invalid_compile_profile", str(exc), status=422)
        try:
            telemetry = submission_telemetry(reasoning_effort=reasoning_effort, token_usage=token_usage,
                                             task_time_ms=task_time_ms)
        except ValueError as exc:
            raise StoreError(str(exc), str(exc)) from exc
        eff_priority = max(0, min(MAX_SUBMISSION_PRIORITY, int(priority or 0)))
        limits = policy.bundle_limits_for_scopes(actor.get("scopes"))

        sub_id = "sub_" + secrets.token_hex(16)
        job_id = "job_" + secrets.token_hex(12)
        now = int(time.time())
        ci_backend = self.current_dispatch_mode()
        paid_fields = {}
        costs = {}
        if verification_purchases:
            from ..desk.wallet import VERIFICATION_EXTENSION_COST, VERIFICATION_EXTENSION_SECONDS, VERIFICATION_PRIORITY_COST

            paid_priority = "verification_priority" in verification_purchases
            feature = "verification_priority" if paid_priority else "verification_extension"
            wallet_desk, owner_uid = verification_owner or (None, None)
            if (self.three_db_lifecycle is None or ci_backend != "v4" or not desk_submission_id
                    or kind not in ("prove", "refute") or wallet_desk is None
                    or type(owner_uid) is not int or owner_uid <= 0):
                raise StoreError(f"{feature}_unavailable", "paid verification requires a shared core and a Desk receipt", status=503)
            if "verification_extension" in verification_purchases:
                paid_fields["verification_extension_seconds"] = VERIFICATION_EXTENSION_SECONDS
                costs["verification_extension"] = VERIFICATION_EXTENSION_COST
            if paid_priority:
                paid_fields["verification_priority"] = True
                costs["verification_priority"] = VERIFICATION_PRIORITY_COST
        if kind == "cut":
            raise StoreError(
                "cut_disabled",
                "user cut submissions are disabled on CI v4; reductions are authored directly in the problem bank",
                status=403,
            )
        bundle_root = self.submissions_dir / sub_id
        written_files: list[Path] = []

        try:
            # Phase 1: short read off self._lock to validate task metadata.
            with self._read_core(short=True) as db:
                row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if not row:
                    raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
                if self.ci_closing(task_id, row["statement_sha256"]):
                    raise StoreError("task_not_open", "Proof merged, settlement in progress", status=409)
                if row["status"] != "open":
                    raise StoreError("task_not_open", f"task {task_id!r} is already {row['status']}", status=409)

                self._check_task_compile_error_cooldown_on(db, actor=actor, task_id=task_id, now=now)

                desk = row["desk"]
                active_asm_parents = {
                    pid for _jid, _dk, pid in self._active_assembly_jobs_on(db, desk) if pid
                }
                if active_asm_parents:
                    native_locked = self._native_assembly_locked_tasks_on(db, desk, active_asm_parents)
                    if task_id in native_locked:
                        asm_parent = native_locked[task_id]
                        msg = (
                            f"task {task_id!r} is currently being auto-assembled; new submissions are locked until assembly finishes"
                            if asm_parent == task_id
                            else f"task {task_id!r} is locked while ancestor {asm_parent!r} is being auto-assembled"
                        )
                        raise StoreError(
                            "task_assembling",
                            msg,
                            status=409,
                            details={"assembling_parent": asm_parent},
                        )
                task_imports = json.loads(row["imports_json"] or "[]")
                verify_policy = (json.loads(row["metadata_json"] or "{}").get("verification") or {})
                if verify_policy and (ci_backend != "v4" or kind == "cut"):
                    raise StoreError("verification_policy_requires_ci", "proof policy requires a CI v4 proof or refutation")
                baseline_modules = self._verification_baseline_modules(verify_policy.get("baseline_id", ""))
                task_statement = row["statement"]
                task_statement_sha256 = row["statement_sha256"]
                task_rev = row["task_rev"] if self.three_db_lifecycle is not None else None
                if kind == "prove":
                    module = row["module"]
                    entry_file = row["file"]
                elif kind == "refute":
                    if target_module and target_file and policy.PROOF_MODULE_RE.fullmatch(target_module):
                        module, entry_file = target_module, target_file
                    else:
                        module, entry_file = policy.refute_module_for(desk, task_id)
                else:
                    if row["depth"] >= policy.MAX_CUT_DEPTH:
                        raise StoreError("cut_depth_limit", "cut depth limit reached", status=409)
                    live_cnt = db.execute(
                        "SELECT COUNT(*) FROM reductions WHERE parent_id = ? AND state = 'live'", (task_id,)
                    ).fetchone()[0]
                    if live_cnt >= policy.MAX_LIVE_CUTS_PER_PARENT:
                        raise StoreError("cut_limit_reached", "max live cuts reached for this task", status=409)
                    if target_module and target_file and re.fullmatch(r"Conjectures\.Cuts\.Cut[0-9a-f]{24}", target_module):
                        module, entry_file = target_module, target_file
                    else:
                        # Always server-minted Cut module bound exclusively to this submission_id
                        module, entry_file = policy.cut_module_for(desk, task_id, sub_id)

            # Phase 2: audit source files and precompiled artifacts separately, outside the DB lock.
            source_files: dict[str, bytes | Path] = {}
            attachment_files: dict[str, bytes | Path] = {}
            file_sizes: dict[str, int] = {}
            for raw_path, value in files.items():
                try:
                    relpath = policy.normalize_bundle_path(raw_path)
                except ValueError as exc:
                    raise StoreError("invalid_path", str(exc), status=422) from exc
                if relpath in file_sizes:
                    raise StoreError("duplicate_path", f"duplicate submission path {relpath!r}")
                is_source = relpath.endswith(".lean")
                is_attachment = policy.is_precompiled_path(relpath)
                if not is_source and not is_attachment:
                    raise StoreError("invalid_attachment", f"unsupported bundle file type for {relpath!r}")
                if is_attachment and not limits.allow_precompiled:
                    raise StoreError("precompiled_forbidden", "precompiled attachments require admin permission", status=403)
                if isinstance(value, Path):
                    if not value.is_file():
                        raise StoreError("invalid_files", f"submission file {relpath!r} is unavailable")
                    size = value.stat().st_size
                    if is_source:
                        source_files[relpath] = value
                elif isinstance(value, (bytes, bytearray)):
                    raw = bytes(value)
                    size = len(raw)
                    if is_source:
                        source_files[relpath] = raw
                    else:
                        attachment_files[relpath] = raw
                else:
                    raise StoreError("invalid_files", f"submission file {relpath!r} must be bytes or a Path")
                if is_attachment and isinstance(value, Path):
                    attachment_files[relpath] = value
                if limits.max_file_bytes is not None and size > limits.max_file_bytes:
                    raise StoreError("file_too_large", f"{relpath} exceeds {limits.max_file_bytes} bytes", status=413)
                file_sizes[relpath] = size

            if not source_files:
                raise StoreError("invalid_files", "submission must contain at least one Lean source file")
            if attachment_files:
                source_paths = set(source_files)
                required_oleans = {source[:-len(".lean")] + ".olean" for source in source_paths}
                if not required_oleans.issubset(attachment_files):
                    raise StoreError("invalid_precompiled", "precompiled submissions require one matching .olean per Lean source")
                segmented: dict[str, set[str]] = {}
                for relpath in attachment_files:
                    if relpath.endswith(".olean.server"):
                        base, part = relpath[:-len(".server")], "server"
                    elif relpath.endswith(".olean.private"):
                        base, part = relpath[:-len(".private")], "private"
                    else:
                        base, part = relpath, "olean"
                    source = base[:-len(".olean")] + ".lean"
                    if source not in source_paths:
                        raise StoreError("invalid_precompiled", f"precompiled artifact {relpath!r} has no matching Lean source")
                    segmented.setdefault(base, set()).add(part)
                expected_artifacts = set(required_oleans)
                for base, parts in segmented.items():
                    if parts & {"server", "private"}:
                        if not {"server", "private"}.issubset(parts):
                            raise StoreError("invalid_precompiled", f"segmented artifact {base!r} requires both .server and .private files")
                        expected_artifacts.update({base + ".server", base + ".private"})
                if set(attachment_files) != expected_artifacts:
                    raise StoreError("invalid_precompiled", "precompiled artifacts do not exactly match the submitted Lean sources")

            if len(source_files) == 1 and entry_file not in source_files and not attachment_files:
                source_files = {entry_file: next(iter(source_files.values()))}
            norm_files: dict[str, bytes | Path] = {**source_files, **attachment_files}
            if limits.max_files is not None and len(norm_files) > limits.max_files:
                raise StoreError("too_many_files", f"file count exceeds {limits.max_files}", status=413)
            bundle_total_bytes = sum(file_sizes.values())
            if bundle_total_bytes > limits.max_source_bytes:
                raise StoreError("bundle_too_large", f"bundle exceeds {limits.max_source_bytes} bytes", status=413)

            guard = policy.static_guard_files(
                source_files,
                entry_file=entry_file,
                kind=kind,
                task_statement=task_statement,
                task_imports=task_imports,
                verified_modules=(self._baseline_verified_imports.keys() | baseline_modules
                                  if baseline_modules else self._baseline_verified_imports),
                resolve_verified=self._verified_modules,
                limits=limits,
            )
            if not guard["ok"]:
                raise StoreError("static_guard_failed", "; ".join(guard["errors"]), status=422, details=guard["errors"])
            tar_bytes = ci_v4.submission_tar_size(norm_files)
            if tar_bytes > limits.max_decompressed_bytes:
                raise StoreError(
                    "decompressed_payload_too_large",
                    f"CI tar exceeds {limits.max_decompressed_bytes} bytes before compression",
                    status=413,
                )
            # Worst-case RFC 1951/1952 gzip expansion is <0.1% + 23 bytes (5 bytes per
            # 64 KiB stored block + 18-byte gzip header/trailer). Skip the compresslevel=9
            # size pass when the uncompressed tar is already strictly below the archive cap.
            if tar_bytes + (tar_bytes // 1000) + 1024 > limits.max_bundle_archive_bytes:
                try:
                    ci_v4.submission_tar_gz_size(
                        norm_files, max_bytes=limits.max_bundle_archive_bytes,
                    )
                except ci_v4.SubmissionArchiveTooLarge as exc:
                    raise StoreError(
                        "compressed_payload_too_large",
                        f"compressed CI bundle exceeds {limits.max_bundle_archive_bytes} bytes",
                        status=413,
                    ) from exc

            # Validate every destination path strictly under bundle_root before writing
            file_records: list[dict[str, Any]] = []
            hasher = policy.hashlib.sha256()
            staged_writes: list[tuple[Path, bytes | Path]] = []
            for relpath in sorted(norm_files.keys()):
                raw = norm_files[relpath]
                try:
                    dest = policy.safe_join(bundle_root, relpath)
                except ValueError as exc:
                    raise StoreError("invalid_path", str(exc), status=422)
                staged_writes.append((dest, raw))
                if isinstance(raw, Path):
                    fhasher = policy.hashlib.sha256()
                    with raw.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            fhasher.update(chunk)
                    fsha = fhasher.hexdigest()
                    size = raw.stat().st_size
                else:
                    fsha = policy.sha256_bytes(raw)
                    size = len(raw)
                hasher.update(f"{relpath}\0{fsha}\n".encode("utf-8"))
                file_records.append({"path": relpath, "bytes": size, "sha256": fsha})
            bundle_sha = hasher.hexdigest()

            # Write submission bundle blobs cleanly (removed in except if DB commit fails)
            for dest, raw in staged_writes:
                if isinstance(raw, Path):
                    vault.atomic_copy_path(dest, raw)
                else:
                    vault.atomic_write_bytes(dest, raw)
                written_files.append(dest)

            # Phase 3: short atomic write transaction re-verifying invariants before commit.
            with self._tx(catalogue=False):
                row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if not row:
                    raise StoreError("task_not_found", f"task {task_id!r} not found", status=404)
                if self.ci_closing(task_id, row["statement_sha256"]):
                    raise StoreError("task_not_open", "Proof merged, settlement in progress", status=409)
                if row["status"] != "open":
                    raise StoreError("task_not_open", f"task {task_id!r} is already {row['status']}", status=409)
                if row["desk"] != desk or row["statement_sha256"] != task_statement_sha256:
                    raise StoreError("task_changed", f"task {task_id!r} changed during submission", status=409)
                if (json.loads(row["metadata_json"] or "{}").get("verification") or {}) != verify_policy:
                    raise StoreError("task_changed", f"task {task_id!r} verification policy changed during submission", status=409)
                active_asm_parents = {
                    pid for _jid, _dk, pid in self._active_assembly_jobs_locked(desk) if pid
                }
                if active_asm_parents:
                    native_locked = self._native_assembly_locked_tasks_locked(desk, active_asm_parents)
                    if task_id in native_locked:
                        asm_parent = native_locked[task_id]
                        msg = (
                            f"task {task_id!r} is currently being auto-assembled; new submissions are locked until assembly finishes"
                            if asm_parent == task_id
                            else f"task {task_id!r} is locked while ancestor {asm_parent!r} is being auto-assembled"
                        )
                        raise StoreError(
                            "task_assembling",
                            msg,
                            status=409,
                            details={"assembling_parent": asm_parent},
                        )
                if kind == "cut":
                    if row["depth"] >= policy.MAX_CUT_DEPTH:
                        raise StoreError("cut_depth_limit", "cut depth limit reached", status=409)
                    live_cnt = self._conn.execute(
                        "SELECT COUNT(*) FROM reductions WHERE parent_id = ? AND state = 'live'", (task_id,)
                    ).fetchone()[0]
                    if live_cnt >= policy.MAX_LIVE_CUTS_PER_PARENT:
                        raise StoreError("cut_limit_reached", "max live cuts reached for this task", status=409)

                if self.three_db_lifecycle is not None:
                    from .three_db import bind_submission
                    if costs and wallet_desk.slug != desk:
                        raise StoreError("invalid_receipt", "upload does not match the wallet desk", status=409)
                    bind_submission(self._conn, row, task_rev, desk_submission_id, actor["handle"],
                                    kind, module, file_records, now,
                                    github_uid=owner_uid if costs else None)
                if costs:
                    from ..desk.wallet import points_ready, points_wallet, record_redemption

                    if not points_ready(self._conn):
                        raise StoreError(f"{feature}_unavailable", "points wallet schema is not ready", status=503)
                    total = sum(costs.values())
                    if points_wallet(self._conn, wallet_desk, owner_uid, now)["available_points"] < total:
                        raise StoreError("insufficient_points", f"requested verification options cost {total} points", status=409)
                    for redemption, cost in costs.items():
                        record_redemption(self._conn, wallet_desk, owner_uid, redemption, job_id, cost, now)
                old_active = self._conn.execute(
                    "SELECT id FROM submissions WHERE actor_id=? AND task_id=? AND kind=? AND state IN ('queued', 'running')",
                    (actor["actor_id"], task_id, kind),
                ).fetchall()
                superseded_ids: list[str] = []
                superseded_job_ids: list[str] = []
                cancelled_v4_job_ids: list[str] = []
                for old in old_active:
                    old_jobs = self._conn.execute(
                        """
                        SELECT id, ci_backend, state, ci_v4_dispatched_at FROM jobs
                        WHERE target_id=? AND state IN ('queued', 'running')
                        """,
                        (old["id"],),
                    ).fetchall()
                    for oj in old_jobs:
                        superseded_job_ids.append(oj["id"])
                        if oj["ci_backend"] == "v4" and (
                            oj["ci_v4_dispatched_at"] is not None or oj["state"] == "running"
                        ):
                            cancelled_v4_job_ids.append(oj["id"])
                    self._conn.execute(
                        "UPDATE submissions SET state='superseded', finished_at=?, diagnostic='superseded by newer submission' WHERE id=?",
                        (now, old["id"]),
                    )
                    self._conn.execute(
                        """
                        UPDATE jobs
                        SET state='cancelled', stage='superseded', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                        WHERE target_id=? AND state IN ('queued', 'running')
                        """,
                        (now, old["id"]),
                    )
                    superseded_ids.append(old["id"])

                self._conn.execute(
                    """
                    INSERT INTO submissions(
                        id, desk, task_id, kind, module, entry_file, actor_id, handle,
                        model, harness, harness_version, bundle_sha256, file_count, total_bytes,
                        files_json, uses_grh, priority, state, created_at,
                        reasoning_effort, token_usage, task_time_ms
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        sub_id, desk, task_id, kind, module, entry_file, actor["actor_id"], actor["handle"],
                        model.strip(), harness.strip(), harness_version.strip(), bundle_sha,
                        len(file_records), bundle_total_bytes, json.dumps(file_records),
                        1 if guard["uses_grh"] else 0, eff_priority, "queued", now,
                        telemetry["reasoning_effort"], telemetry["token_usage"], telemetry["task_time_ms"],
                    ),
                )
                capability = "grh" if guard["uses_grh"] else "standard"
                job_payload = {
                    "submission_id": sub_id,
                    "desk": desk,
                    "task_id": task_id,
                    "kind": kind,
                    "module": module,
                    "entry_file": entry_file,
                    "statement": task_statement,
                    "statement_sha256": task_statement_sha256,
                    "imports": task_imports,
                    "files": file_records,
                    "uses_grh": guard["uses_grh"],
                    "priority": eff_priority,
                    "bundle_profile": limits.profile,
                    "precompiled": bool(attachment_files),
                    **({"verification": verify_policy} if verify_policy else {}),
                    **({"desk_submission_id": desk_submission_id} if desk_submission_id else {}),
                    **({"task_rev": task_rev} if task_rev is not None else {}),
                    **({"compile_profile": norm_compile_profile} if norm_compile_profile else {}),
                    **paid_fields,
                    **({"_paid_post_attempts": 0} if costs else {}),
                }
                self._conn.execute(
                    """
                    INSERT INTO jobs(
                        id, kind, desk, target_id, owner_actor_id, capability, ci_backend,
                        payload_json, state, stage, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        job_id, "verify", desk, sub_id, actor["actor_id"],
                        capability, ci_backend, json.dumps(job_payload, ensure_ascii=False), "queued", "queued", now,
                    ),
                )
                return {
                    "submission_id": sub_id,
                    "job_id": job_id,
                    "task_id": task_id,
                    "desk": desk,
                    "kind": kind,
                    "module": module,
                    "entry_file": entry_file,
                    "file_count": len(file_records),
                    "total_bytes": bundle_total_bytes,
                    "bundle_sha256": bundle_sha,
                    "capability": capability,
                    "ci_backend": ci_backend,
                    "priority": eff_priority,
                    "queue": "priority" if eff_priority > 0 or paid_fields.get("verification_priority") else "normal",
                    "state": "queued",
                    "superseded": superseded_ids,
                    **paid_fields,
                    **({"_superseded_job_ids": superseded_job_ids} if superseded_job_ids else {}),
                    **({"_cancelled_v4_job_ids": cancelled_v4_job_ids} if cancelled_v4_job_ids else {}),
                }
        except BaseException:
            # A post-commit activity sync may fail. A committed job still owns its bundle.
            with self._lock:
                if self._conn.execute("SELECT 1 FROM submissions WHERE id=?", (sub_id,)).fetchone():
                    raise
            for p in written_files:
                p.unlink(missing_ok=True)
            try:
                if bundle_root.is_dir():
                    bundle_root.rmdir()
            except OSError:
                pass
            raise

    def task_exists(self, task_id: str) -> bool:
        if not task_id:
            return False
        with PlatformStore._read_core(self, short=True) as db:
            return db.execute("SELECT 1 FROM tasks WHERE id = ? LIMIT 1", (task_id,)).fetchone() is not None

    def has_desk_submission(self, desk_submission_id: str) -> bool:
        """Return True if a control-plane job already exists for this Desk submission head."""
        if not desk_submission_id:
            return False
        with PlatformStore._read_core(self, short=True) as db:
            row = db.execute(
                "SELECT 1 FROM jobs WHERE json_extract(payload_json, '$.desk_submission_id') = ? LIMIT 1",
                (desk_submission_id,),
            ).fetchone()
            return row is not None

    def has_verification_redemption(self, desk: str, job_id: str, kind: str) -> bool:
        from ..desk.wallet import VERIFICATION_EXTENSION_COST, VERIFICATION_PRIORITY_COST

        # Existing extension purchases remain valid at their original price.
        costs = {"verification_extension": (10, VERIFICATION_EXTENSION_COST),
                 "verification_priority": (VERIFICATION_PRIORITY_COST, VERIFICATION_PRIORITY_COST)}
        with PlatformStore._read_core(self, short=True) as db:
            return db.execute("""
                SELECT 1 FROM main.point_redemptions
                WHERE desk=? AND kind=? AND target=? AND cost IN (?, ?)
            """, (desk, kind, job_id, *costs[kind])).fetchone() is not None

    def paid_verification_job(self, desk: str, receipt: str, github_uid: int,
                              purchases: frozenset[str]) -> dict[str, Any] | None:
        from ..desk.wallet import VERIFICATION_EXTENSION_COST, VERIFICATION_EXTENSION_SECONDS, VERIFICATION_PRIORITY_COST, points_ready

        with PlatformStore._read_core(self, short=True) as db:
            if not points_ready(db):
                feature = "verification_priority" if "verification_priority" in purchases else "verification_extension"
                raise StoreError(f"{feature}_unavailable", "points wallet schema is not ready", status=503)
            rows = db.execute("""
                SELECT j.id, j.payload_json, r.kind
                FROM jobs j JOIN main.point_redemptions r ON r.desk=j.desk AND r.target=j.id
                WHERE j.kind='verify' AND j.ci_backend='v4' AND j.desk=?
                  AND json_extract(j.payload_json, '$.desk_submission_id')=? AND r.github_uid=?
                  AND ((r.kind='verification_extension' AND r.cost IN (10, ?))
                       OR (r.kind='verification_priority' AND r.cost=?))
            """, (desk, receipt, github_uid, VERIFICATION_EXTENSION_COST, VERIFICATION_PRIORITY_COST)).fetchall()
        if not rows or not purchases.issubset({r["kind"] for r in rows if r["id"] == rows[0]["id"]}):
            return None
        kinds = {r["kind"] for r in rows if r["id"] == rows[0]["id"]}
        priority = int(json.loads(rows[0]["payload_json"]).get("priority") or 0)
        paid_priority = "verification_priority" in kinds
        return {
            "received": True, "already_received": True, "submission_id": receipt,
            "job_id": rows[0]["id"], "fast_track": False, "priority": priority,
            "queue": "priority" if paid_priority or priority else "normal",
            **({"verification_priority": True} if paid_priority else {}),
            **({"verification_extension_seconds": VERIFICATION_EXTENSION_SECONDS} if "verification_extension" in kinds else {}),
        }

    def get_ci_v4_job_for_submission(self, submission_id: str) -> dict[str, Any] | None:
        """Return the latest CI v4 job metadata for a control-plane submission, or None."""
        if not submission_id:
            return None
        with PlatformStore._read_core(self, short=True) as db:
            row = db.execute(
                """
                SELECT id, state, stage, worker_id, ci_backend, ci_v4_dispatched_at
                FROM jobs
                WHERE target_id = ? AND ci_backend = 'v4'
                ORDER BY created_at DESC LIMIT 1
                """,
                (submission_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_ci_v4_job_for_desk_submission(self, desk_submission_id: str) -> dict[str, Any] | None:
        """Return the latest CI v4 job metadata for a Desk receipt/submission id, or None."""
        if not desk_submission_id:
            return None
        with PlatformStore._read_core(self, short=True) as db:
            row = db.execute(
                """
                SELECT id, state, stage, worker_id, ci_backend, ci_v4_dispatched_at
                FROM jobs
                WHERE json_extract(payload_json, '$.desk_submission_id') = ? AND ci_backend = 'v4'
                ORDER BY created_at DESC LIMIT 1
                """,
                (desk_submission_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def pending_v3_only_counts(self, desk: str) -> dict[str, int]:
        """Count direct submissions once across desks, excluding Desk-linked receipts."""
        in_tx = getattr(self, "_tx_thread", None) == threading.get_ident()

        def lookup():
            cached = self._pending_counts_cache
            if (not in_tx and cached is not None and cached[0] > time.monotonic()
                    and cached[1] == getattr(self, "_write_epoch", 0)):
                return dict(cached[2].get(desk, {}))
            return None

        if (result := lookup()) is not None:
            return result
        # PostgreSQL cold reads share one checkout, independent of the platform
        # writer. Transactions, SQLite and CallbackReader keep their own connection.
        separate = not in_tx and getattr(self, "three_db_lifecycle", None) is not None and hasattr(self._conn, "pg")
        with self._pending_counts_lock if separate else self._lock:
            if (result := lookup()) is not None:
                return result
            epoch = getattr(self, "_write_epoch", 0)
            counts: dict[str, dict[str, int]] = {}
            with self._read_core() if separate else nullcontext(self._conn) as db:
                # OFFSET 0 keeps PostgreSQL on a per-submission lookup through
                # idx_jobs_target. A hash anti-join can decode every historical payload.
                for slug, task_id, count in db.execute("""
                    SELECT s.desk, s.task_id, COUNT(*)
                    FROM submissions s
                    WHERE s.state IN ('queued','running') AND NOT EXISTS (
                        SELECT 1 FROM jobs j WHERE j.target_id=s.id AND j.kind='verify'
                          AND COALESCE(json_extract(j.payload_json, '$.desk_submission_id'), '') != ''
                        LIMIT 1 OFFSET 0
                    )
                    GROUP BY s.desk, s.task_id
                """):
                    counts.setdefault(slug, {})[task_id] = count
            # Check again on lookup in case a commit races this assignment.
            if not in_tx and epoch == getattr(self, "_write_epoch", 0):
                self._pending_counts_cache = (time.monotonic() + 5.0, epoch, counts)
            return dict(counts.get(desk, {}))

    def get_submission(self, submission_id: str, *, viewer: dict[str, Any] | None = None) -> dict[str, Any]:
        with PlatformStore._read_core(self, short=True) as db:
            row = _queue_reads.submission_row(db, submission_id, authenticated=bool(viewer))
        privileged = bool(row and viewer and (
            viewer["actor_id"] == row["actor_id"] or "admin" in viewer.get("scopes", ())
        ))
        if not row or not (privileged or row["is_public"]):
            raise StoreError("submission_not_found", f"submission {submission_id!r} not found", status=404)
        return _queue_reads.submission_view(row, privileged=privileged)

    def list_submissions(self, *, handle: str | None = None, task_id: str | None = None, limit: int = 30,
                         public_only: bool = False) -> list[dict[str, Any]]:
        limit = max(1, min(200, int(limit)))
        clauses: list[str] = []
        if public_only:
            clauses.append(_PUBLIC_SUBMISSION if task_id or handle else _PUBLIC_SUBMISSIONS_SCAN)
        params: list[Any] = []
        if handle:
            clauses.append("handle = ?")
            params.append(handle)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # The bridge also invokes this method with just a connection and lock.
        with PlatformStore._read_core(self, short=bool(task_id)) as db:
            rows = db.execute(
                f"""
                SELECT id, desk, task_id, kind, module, handle, model, harness,
                       file_count, total_bytes, state, points_awarded, elapsed_ms,
                       created_at, started_at, finished_at
                FROM submissions {where}
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_accepted_submissions(self, *, handle: str, limit: int | None = None,
                                  public_only: bool = False) -> list[dict[str, Any]]:
        """Return one handle's accepted submissions, newest first.

        Omitting limit returns the complete accepted history instead of a
        truncated preview page.
        """
        if limit is not None:
            limit = max(1, int(limit))
        clauses = ["lower(handle) = lower(?)", "state = 'accepted'"]
        if public_only:
            clauses.append(_PUBLIC_SUBMISSION)
        with PlatformStore._read_core(self, short=False) as db:
            # Standalone platform databases do not contain the shared Desk ledger.
            if public_only and self.three_db_lifecycle is not None:
                return _queue_reads.public_proof_history(db, handle, limit)
            limit_sql = "" if limit is None else "\n                LIMIT ?"
            args: tuple[Any, ...] = (handle,) if limit is None else (handle, limit)
            rows = db.execute(
                f"""
                SELECT id, desk, task_id, kind, module, handle, model, harness,
                       harness_version, file_count, total_bytes, state,
                       points_awarded, elapsed_ms, created_at, started_at, finished_at
                FROM submissions
                WHERE {' AND '.join(clauses)}
                ORDER BY COALESCE(NULLIF(finished_at, 0), created_at) DESC, id DESC{limit_sql}
                """,
                args,
            ).fetchall()
        return [dict(r) for r in rows]

    def cancel_submission(self, submission_id: str, *, actor: dict[str, Any]) -> dict[str, Any]:
        with self._tx(catalogue=False):
            row = self._conn.execute("SELECT actor_id, state FROM submissions WHERE id = ?", (submission_id,)).fetchone()
            if not row:
                raise StoreError("submission_not_found", "submission not found", status=404)
            if row["actor_id"] != actor["actor_id"] and "admin" not in actor["scopes"]:
                raise StoreError("forbidden", "cannot cancel another actor's submission", status=403)
            if row["state"] not in ("queued", "running"):
                raise StoreError("not_cancellable", f"cannot cancel submission in state {row['state']!r}", status=409)
            now = int(time.time())
            active_jobs = self._conn.execute(
                """
                SELECT id, ci_backend, state, ci_v4_dispatched_at FROM jobs
                WHERE target_id=? AND state IN ('queued', 'running')
                """,
                (submission_id,),
            ).fetchall()
            cancelled_job_ids = [r["id"] for r in active_jobs]
            v4_jobs = [
                r["id"]
                for r in active_jobs
                if r["ci_backend"] == "v4" and (r["ci_v4_dispatched_at"] is not None or r["state"] == "running")
            ]
            self._conn.execute("UPDATE submissions SET state='cancelled', finished_at=? WHERE id=?", (now, submission_id))
            self._conn.execute(
                """
                UPDATE jobs
                SET state='cancelled', stage='cancelled', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                WHERE target_id=? AND state IN ('queued', 'running')
                """,
                (now, submission_id),
            )
            result = {
                "submission_id": submission_id,
                "state": "cancelled",
                **({"_cancelled_job_ids": cancelled_job_ids} if cancelled_job_ids else {}),
                **({"_cancelled_v4_job_ids": v4_jobs} if v4_jobs else {}),
            }
        self.prune_submission_precompiled(submission_id)
        return result

    def cancel_by_desk_submission_id(
        self,
        desk_submission_id: str,
        *,
        reason: str = "cancelled_by_user",
    ) -> dict[str, Any]:
        """Cancel active control-plane jobs & submissions associated with a Desk receipt/head ID."""
        sub_key = (desk_submission_id or "").strip()
        if not sub_key:
            return {"cancelled_job_ids": [], "_cancelled_v4_job_ids": []}
        now = int(time.time())
        clean_reason = (reason or "cancelled_by_user").strip()[:256]
        is_superseded = "superseded" in clean_reason.lower()
        target_stage = "superseded" if is_superseded else "cancelled"
        target_sub_state = "superseded" if is_superseded else "cancelled"
        cancelled_job_ids: list[str] = []
        cancelled_v4_job_ids: list[str] = []
        with self._tx(changed=lambda: bool(cancelled_job_ids), catalogue=False):
            rows = self._conn.execute(
                """
                SELECT id, target_id, ci_backend, state, ci_v4_dispatched_at
                FROM jobs
                WHERE json_extract(payload_json, '$.desk_submission_id') = ?
                  AND state IN ('queued', 'running')
                """,
                (sub_key,),
            ).fetchall()
            if not rows:
                return {"cancelled_job_ids": [], "_cancelled_v4_job_ids": []}
            sub_ids: set[str] = set()
            for r in rows:
                cancelled_job_ids.append(r["id"])
                if r["target_id"]:
                    sub_ids.add(r["target_id"])
                if r["ci_backend"] == "v4" and (r["ci_v4_dispatched_at"] is not None or r["state"] == "running"):
                    cancelled_v4_job_ids.append(r["id"])
            ph_jobs = ",".join("?" for _ in cancelled_job_ids)
            self._conn.execute(
                f"""
                UPDATE jobs
                SET state='cancelled', stage=?, finished_at=?, lease_token=NULL, lease_expires_at=NULL
                WHERE id IN ({ph_jobs}) AND state IN ('queued', 'running')
                """,
                (target_stage, now, *cancelled_job_ids),
            )
            if sub_ids:
                ph_subs = ",".join("?" for _ in sub_ids)
                self._conn.execute(
                    f"""
                    UPDATE submissions
                    SET state=?, finished_at=?, diagnostic=?
                    WHERE id IN ({ph_subs}) AND state IN ('queued', 'running')
                    """,
                    (target_sub_state, now, clean_reason, *sorted(sub_ids)),
                )
            result = {
                "cancelled_job_ids": cancelled_job_ids,
                "_cancelled_v4_job_ids": cancelled_v4_job_ids,
            }
        for sub_id in sorted(sub_ids):
            self.prune_submission_precompiled(sub_id)
        return result

    def get_job(self, job_id: str, *, viewer: dict[str, Any] | None = None) -> dict[str, Any]:
        """Never expose lease tokens. Restrict payload/results to owner/admin or a draft publisher."""
        with PlatformStore._read_core(self, short=True) as db:
            row = _queue_reads.job_row(db, job_id, authenticated=bool(viewer))
        scopes = set(viewer.get("scopes", ())) if viewer else set()
        privileged = bool(row and viewer and (
            (row["owner_actor_id"] is not None and viewer["actor_id"] == row["owner_actor_id"])
            or "admin" in scopes or (row["kind"] == "check_statement" and "publish" in scopes)
        ))
        if not row or not (privileged or row["is_public"]):
            raise StoreError("job_not_found", f"job {job_id!r} not found", status=404)
        return _queue_reads.job_view(row, privileged=privileged)

    # ------------------------------------------------------------------
    # Job Completion (invoked by CI v4 Webhook Ingestion)
    # ------------------------------------------------------------------

    def _complete_job_locked(
        self,
        job: sqlite3.Row,
        *,
        body: dict[str, Any],
        now: int,
        leck_evidence: tuple[dict[str, Any], int, str] | None = None,
    ) -> tuple[dict[str, Any], list[tuple[Path, bytes | Path]], bool]:
        verdict = str(body.get("verdict", "")).lower().strip()
        if verdict not in ("accepted", "rejected", "error"):
            raise StoreError("invalid_verdict", "verdict must be accepted, rejected, or error")
        diagnostic = str(body.get("diagnostic", ""))[:16000]
        manifest = body.get("manifest") or {}
        elapsed_ms = int(body.get("elapsed_ms", 0))
        job_id = str(job["id"])
        job_ci_backend = str(job["ci_backend"] if "ci_backend" in job.keys() and job["ci_backend"] else "v3")

        post_commit_writes: list[tuple[Path, bytes | Path]] = []
        rebuild_index = False
        added_verified_modules: dict[str, str] = {}

        payload = json.loads(job["payload_json"])
        outcome: dict[str, Any] = {"job_id": job_id, "kind": job["kind"], "verdict": verdict}

        # -------------------- 1. check_statement --------------------
        if job["kind"] == "check_statement":
            draft = self._conn.execute("SELECT * FROM pending_task_drafts WHERE job_id = ?", (job_id,)).fetchone()
            final_verdict = verdict
            final_diag = diagnostic
            published: list[dict[str, Any]] = []
            if draft and verdict == "accepted":
                raw_items = json.loads(draft["tasks_json"])
                # Re-validate conflicts atomically inside BEGIN IMMEDIATE before inserting any task
                try:
                    revalidated = self._validate_task_batch_locked(
                        draft["desk"],
                        raw_items,
                        is_admin=bool(payload.get("allow_cross_desk")),
                        checked_draft=True,
                    )
                    published = self._insert_validated_tasks_locked(
                        draft["desk"],
                        revalidated,
                        author_handle=draft["handle"],
                        origin="dynamic",
                        lean_checked_at=now,
                    )
                except StoreError as exc:
                    final_verdict = "rejected"
                    final_diag = f"conflict at publish time ({exc.code}): {exc.message}"

            final_body = {**body, "verdict": final_verdict, "diagnostic": final_diag}
            job_state = "completed" if final_verdict in ("accepted", "rejected") else "failed"
            self._conn.execute(
                "UPDATE jobs SET state=?, stage=?, result_json=?, finished_at=? WHERE id=?",
                (job_state, final_verdict, json.dumps(final_body, ensure_ascii=False), now, job_id),
            )
            outcome["verdict"] = final_verdict
            if published:
                outcome["published_tasks"] = published
            if final_diag:
                outcome["diagnostic"] = final_diag

        # -------------------- 2. verify --------------------
        elif job["kind"] == "verify":
            sub_id = job["target_id"]
            sub = self._conn.execute("SELECT * FROM submissions WHERE id = ?", (sub_id,)).fetchone()
            task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (sub["task_id"],)).fetchone()
            points_awarded = 0
            final_verdict = verdict
            final_diag = diagnostic
            sub_state = verdict

            if final_verdict == "accepted":
                # Enforce business rules BEFORE any proof publication
                status = task["status"]
                if status == "open" and sub["kind"] == "prove" and task["origin"] == "seed" and self.desk_task_status:
                    # The original Desk may have solved this task since import; the hook also closes the row.
                    status = self.desk_task_status(task)
                if status != "open":
                    # Late concurrent proof: DO NOT overwrite canonical proof or verified-imports!
                    sub_state = "superseded"
                    final_diag = f"task already {status} before verification finished"
                elif sub["kind"] == "cut":
                    children = body.get("children") or manifest.get("children") or []
                    child_descs = body.get("child_descriptions") or manifest.get("child_descriptions") or []
                    norm_children = [policy.normalize_statement(str(c)) for c in children if str(c).strip()]
                    if not (policy.MIN_CUT_PREMISES <= len(norm_children) <= policy.MAX_CUT_PREMISES):
                        final_verdict = "rejected"
                        sub_state = "rejected"
                        final_diag = f"cut must produce {policy.MIN_CUT_PREMISES}..{policy.MAX_CUT_PREMISES} non-empty premises"
                    elif len(set(norm_children)) != len(norm_children):
                        final_verdict = "rejected"
                        sub_state = "rejected"
                        final_diag = "cut contains duplicate premises"
                    else:
                        # Stage & record verified cut proof ONLY after premise checks pass
                        entry_sha, decl_name, writes = self._prepare_and_record_proof_locked(
                            sub, manifest, now, ci_backend=job_ci_backend, recorded_modules=added_verified_modules
                        )
                        created_children = self._register_cut_locked(sub, task, norm_children, child_descs, decl_name, now)
                        post_commit_writes.extend(writes)
                        rebuild_index = True
                        points_awarded = 1
                        outcome["children"] = created_children
                        outcome["parent_id"] = task["id"]
                elif sub["kind"] == "prove":
                    from . import scoring_tiers

                    entry_sha, decl_name, writes = self._prepare_and_record_proof_locked(
                        sub, manifest, now, ci_backend=job_ci_backend, recorded_modules=added_verified_modules
                    )
                    raw_points = self._task_points(task, now)
                    tier_cfg, _ = scoring_tiers.get_config_on_conn(self._conn)
                    user_pts = self._get_contributor_total_points_locked(handle=str(sub["handle"] or ""))
                    tier_eval = scoring_tiers.evaluate(
                        tier_cfg,
                        user_points=user_pts,
                        task_raw_points=raw_points,
                        kind="prove",
                    )
                    points_awarded = int(tier_eval["expected_points"])
                    outcome["scoring_preview"] = tier_eval
                    settled_meta = self._stamp_settled_meta(task["metadata_json"], now)
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status='proved', resolved_module=?, resolved_sha256=?,
                            resolved_decl=?, canonical_submission_id=?, metadata_json=?, updated_at=?
                        WHERE id=? AND status='open'
                        """,
                        (sub["module"], entry_sha, decl_name, sub_id, settled_meta, now, task["id"]),
                    )
                    self._supersede_pending_hard_flags_locked(task["id"], now)
                    sup_cur = self._conn.execute(
                        "UPDATE reductions SET state='superseded' WHERE parent_id=? AND state='live'",
                        (task["id"],),
                    )
                    if sup_cur.rowcount > 0:
                        outcome["affected_parents"] = [task["id"]]
                    # NOTE: Do NOT cancel competing submitters' queued/running submissions on prove/refute!
                    # Goldbach Desk runs a 1-hour shared reward pool window; concurrent submitters
                    # must be allowed to finish verification and share points if uploaded in window.
                    post_commit_writes.extend(writes)
                    rebuild_index = True
                    outcome["_impact_pending"] = (
                        task["desk"], task["id"], task["statement_sha256"],
                        sub_id, sub["module"], sub["entry_file"], entry_sha, raw_points, now,
                        str(sub["handle"] or ""), self._bundle_lean_files(sub),
                    )
                    self._check_ready_assemblies_locked(task["id"], now)
                elif sub["kind"] == "refute":
                    from . import scoring_tiers

                    entry_sha, decl_name, writes = self._prepare_and_record_proof_locked(
                        sub, manifest, now, ci_backend=job_ci_backend, recorded_modules=added_verified_modules
                    )
                    raw_points = self._task_points(task, now)
                    tier_cfg, _ = scoring_tiers.get_config_on_conn(self._conn)
                    user_pts = self._get_contributor_total_points_locked(handle=str(sub["handle"] or ""))
                    tier_eval = scoring_tiers.evaluate(
                        tier_cfg,
                        user_points=user_pts,
                        task_raw_points=raw_points,
                        kind="refute",
                    )
                    points_awarded = int(tier_eval["expected_points"])
                    outcome["scoring_preview"] = tier_eval
                    if self.three_db_lifecycle is not None and not payload.get("desk_submission_id"):
                        from .three_db import record_native_refutation
                        record_native_refutation(self._conn, task, sub, job_id, entry_sha, now)
                    settled_meta = self._stamp_settled_meta(task["metadata_json"], now)
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status='refuted', resolved_module=?, resolved_sha256=?,
                            resolved_decl=?, canonical_submission_id=?, metadata_json=?, updated_at=?
                        WHERE id=? AND status='open'
                        """,
                        (sub["module"], entry_sha, decl_name, sub_id, settled_meta, now, task["id"]),
                    )
                    self._supersede_pending_hard_flags_locked(task["id"], now)
                    affected_parents = [
                        r["parent_id"]
                        for r in self._conn.execute(
                            """
                            SELECT DISTINCT parent_id FROM reductions
                            WHERE state='live' AND (
                                parent_id = ?
                                OR id IN (SELECT reduction_id FROM reduction_premises WHERE child_task_id = ?)
                            )
                            """,
                            (task["id"], task["id"]),
                        ).fetchall()
                    ]
                    self._conn.execute(
                        """
                        UPDATE reductions SET state='refuted'
                        WHERE state='live' AND (
                            parent_id = ?
                            OR id IN (SELECT reduction_id FROM reduction_premises WHERE child_task_id = ?)
                        )
                        """,
                        (task["id"], task["id"]),
                    )
                    if affected_parents:
                        outcome["affected_parents"] = affected_parents
                    post_commit_writes.extend(writes)
                    rebuild_index = True
                    outcome["_impact_pending"] = (
                        task["desk"], task["id"], task["statement_sha256"],
                        sub_id, sub["module"], sub["entry_file"], entry_sha, raw_points, now,
                        str(sub["handle"] or ""), self._bundle_lean_files(sub),
                    )

            final_body = {**body, "verdict": final_verdict, "diagnostic": final_diag}
            if leck_evidence is not None:
                observation, attempt, event_id = leck_evidence
                final_body["_leck_audit"] = {
                    "schema_version": 1,
                    "checker": observation,
                    "admission": {
                        "decision_key": event_id, "attempt": attempt, "revision_key": sub_id,
                        "state": sub_state, "committed_at_epoch": now,
                        "registered_goal_sha256": payload.get("statement_sha256") or None,
                        "rule_version": "platform-verify-v1",
                        "adopted": observation.get("adopted") if verdict == sub_state and sub_state in ("accepted", "rejected") else None,
                        "reason": body.get("error_code") or None,
                        "publication_eligible": sub_state == "accepted",
                    },
                }
            job_state = "completed" if final_verdict in ("accepted", "rejected") else "failed"
            self._conn.execute(
                "UPDATE jobs SET state=?, stage=?, result_json=?, finished_at=? WHERE id=?",
                (job_state, sub_state, json.dumps(final_body, ensure_ascii=False), now, job_id),
            )
            self._conn.execute(
                """
                UPDATE submissions
                SET state=?, manifest_json=?, diagnostic=?, points_awarded=?, elapsed_ms=?, finished_at=?
                WHERE id=?
                """,
                (sub_state, json.dumps(manifest, ensure_ascii=False), final_diag, points_awarded, elapsed_ms, now, sub_id),
            )
            outcome["verdict"] = final_verdict
            outcome["diagnostic"] = final_diag
            outcome["submission_state"] = sub_state
            outcome["submission_id"] = sub_id
            outcome["points_awarded"] = points_awarded

        # -------------------- 3. assembly --------------------
        elif job["kind"] == "assembly":
            red_id = job["target_id"]
            is_legacy_asm = bool(payload.get("legacy_assembly"))
            red = None if is_legacy_asm else self._conn.execute("SELECT * FROM reductions WHERE id = ?", (red_id,)).fetchone()
            parent_id = str(payload.get("parent_id") or payload.get("task_id") or (red["parent_id"] if red else ""))
            parent = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (parent_id,)).fetchone() if parent_id else None
            final_verdict = verdict
            final_diag = diagnostic

            can_accept = (
                final_verdict == "accepted"
                and parent is not None
                and parent["status"] == "open"
                and (is_legacy_asm or (red is not None and red["state"] == "live"))
            )
            if can_accept:
                asm_mod = payload["module"]
                asm_file = payload["entry_file"]
                asm_src_text = (payload.get("sources") or {}).get(asm_file, "")
                asm_src = asm_src_text.encode("utf-8")
                if not asm_src:
                    final_verdict = "error"
                    final_diag = "missing assembly source in payload"
                else:
                    asm_dest = policy.safe_join(self.proofs_dir, asm_file)
                    sha = policy.sha256_bytes(asm_src)
                    decl = policy.extract_theorem_name(asm_src_text, asm_mod)
                    asm_desk = str(payload.get("desk") or (red["desk"] if red else parent["desk"]))
                    sub_ref = f"legacy_asm:{payload.get('legacy_run', red_id)}" if is_legacy_asm else f"asm:{red_id}"
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO verified_proofs(
                            module, desk, task_id, submission_id, entry_file, entry_sha256,
                            decl_name, files_json, manifest_json, verified_at, ci_backend
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            asm_mod, asm_desk, parent_id, sub_ref, asm_file, sha,
                            decl,
                            json.dumps([{"path": asm_file, "sha256": sha, "bytes": len(asm_src)}]),
                            json.dumps(manifest, ensure_ascii=False), now, job_ci_backend,
                        ),
                    )
                    if red is not None:
                        self._conn.execute("UPDATE reductions SET state='completed', completed_at=? WHERE id=?", (now, red_id))
                        self._conn.execute(
                            "UPDATE reductions SET state='superseded' WHERE parent_id=? AND id!=? AND state='live'",
                            (parent_id, red_id),
                        )
                    parent_meta_row = self._conn.execute(
                        "SELECT metadata_json FROM tasks WHERE id=?", (parent_id,)
                    ).fetchone()
                    settled_meta = self._stamp_settled_meta(
                        parent_meta_row["metadata_json"] if parent_meta_row else "{}", now,
                    )
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status='proved', resolved_module=?, resolved_sha256=?,
                            resolved_decl=?, canonical_submission_id=?, metadata_json=?, updated_at=?
                        WHERE id=? AND status='open'
                        """,
                        (asm_mod, sha, decl, sub_ref, settled_meta, now, parent_id),
                    )
                    self._supersede_pending_hard_flags_locked(parent_id, now)
                    outcome["parent_id"] = parent_id
                    outcome["affected_parents"] = [parent_id]
                    if is_legacy_asm:
                        outcome["legacy_assembly"] = True
                    post_commit_writes.append((asm_dest, asm_src))
                    added_verified_modules[asm_mod] = sha
                    rebuild_index = True
                    self._check_ready_assemblies_locked(parent_id, now)

            final_body = {**body, "verdict": final_verdict, "diagnostic": final_diag}
            job_state = "completed" if final_verdict in ("accepted", "rejected") else "failed"
            self._conn.execute(
                "UPDATE jobs SET state=?, stage=?, result_json=?, finished_at=? WHERE id=?",
                (job_state, final_verdict, json.dumps(final_body, ensure_ascii=False), now, job_id),
            )
            outcome["verdict"] = final_verdict
            outcome["diagnostic"] = final_diag

        if self.three_db_lifecycle is not None and job["kind"] in ("verify", "assembly"):
            from .bridge import queue_bound_job
            files = [(dest.relative_to(self.proofs_dir).as_posix(),
                      policy.sha256_file(data) if isinstance(data, Path) else policy.sha256_bytes(data))
                     for dest, data in post_commit_writes]
            queue_bound_job(self._conn, job, outcome["verdict"], now, files=files)
        if rebuild_index and added_verified_modules:
            outcome["_verified_index_added"] = added_verified_modules
        return outcome, post_commit_writes, rebuild_index

    def _cancel_competing_submissions_locked(
        self, task_id: str, winner_sub_id: str, resolved_status: str, now: int
    ) -> list[str]:
        """Supersede and cancel all remaining queued/running submissions on a newly resolved task."""
        competing = self._conn.execute(
            "SELECT id FROM submissions WHERE task_id=? AND id!=? AND state IN ('queued', 'running')",
            (task_id, winner_sub_id),
        ).fetchall()
        if not competing:
            return []
        diag = f"superseded: task already {resolved_status} by another submission"
        cancelled_v4_job_ids: list[str] = []
        for row in competing:
            sid = row["id"]
            v4_rows = self._conn.execute(
                """
                SELECT id FROM jobs
                WHERE target_id=? AND state IN ('queued', 'running')
                  AND ci_backend='v4'
                  AND (ci_v4_dispatched_at IS NOT NULL OR state='running')
                """,
                (sid,),
            ).fetchall()
            cancelled_v4_job_ids.extend(r["id"] for r in v4_rows)
            self._conn.execute(
                "UPDATE submissions SET state='superseded', finished_at=?, diagnostic=? WHERE id=? AND state IN ('queued', 'running')",
                (now, diag, sid),
            )
            self._conn.execute(
                """
                UPDATE jobs
                SET state='cancelled', stage='superseded', finished_at=?, lease_token=NULL, lease_expires_at=NULL
                WHERE target_id=? AND state IN ('queued', 'running')
                """,
                (now, sid),
            )
        return cancelled_v4_job_ids

    def _check_proof_modules_locked(self, files: list[dict[str, Any]]) -> int:
        """Check immutability before reading blobs and return a safe insert batch size."""
        existing = None
        if len(files) > 1:
            try:
                names = {policy.relpath_to_module(f["path"]) for f in files}
            except (KeyError, TypeError, ValueError):
                names = set()
            if names and not any("\0" in name for name in names):
                existing = self._verified_modules(names, archived_only=False)
                if not existing:
                    # Duplicate modules must fail at their original INSERT, before later blobs.
                    return 64 if len(names) == len(files) else 1

        # Report conflicts and malformed metadata in the original file order.
        for f in files:
            mod = policy.relpath_to_module(f["path"])
            conflict = (mod in existing if existing is not None else
                        self._conn.execute("SELECT 1 FROM verified_proofs WHERE module = ?", (mod,)).fetchone())
            if conflict:
                raise StoreError("module_already_verified", f"verified proof for {mod!r} already exists", status=409)
        return 1

    @staticmethod
    def _bundle_lean_files(sub: sqlite3.Row | dict[str, Any]) -> list[str]:
        entry_file = str(sub["entry_file"] or "").strip()
        lean_files: list[str] = []
        if entry_file.endswith(".lean"):
            lean_files.append(entry_file)
        try:
            records = json.loads(sub["files_json"] or "[]")
        except (TypeError, ValueError):
            records = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            path = str(rec.get("path") or "").strip()
            if path.endswith(".lean") and path not in lean_files:
                lean_files.append(path)
        return lean_files

    def _resolve_impact_sources(self, db: Any, record: dict[str, Any]) -> dict[str, Path]:
        sub_id = str(record.get("proof_submission_id") or "").strip()
        lean_files = [str(f).strip() for f in (record.get("lean_files") or ()) if str(f).strip().endswith(".lean")]
        if not lean_files and sub_id:
            row = db.execute("SELECT entry_file, files_json FROM submissions WHERE id = ?", (sub_id,)).fetchone()
            if row is not None:
                lean_files = self._bundle_lean_files(row)
        entry_file = str(record.get("entry_file") or "").strip()
        if entry_file.endswith(".lean") and entry_file not in lean_files:
            lean_files.insert(0, entry_file)
        sources: dict[str, Path] = {}
        for rel in lean_files:
            candidate = None
            if sub_id:
                try:
                    sub_path = policy.safe_join(self.submissions_dir / sub_id, rel)
                    if sub_path.is_file():
                        candidate = sub_path
                except ValueError:
                    pass
            if candidate is None:
                try:
                    proof_path = policy.safe_join(self.proofs_dir, rel)
                    if proof_path.is_file():
                        candidate = proof_path
                except ValueError:
                    pass
            if candidate is not None:
                sources[rel] = candidate
        return sources

    def _settle_impact_after_commit(self, pending):
        """Run the optional impact calculation after proof acceptance has committed."""
        if len(pending) == 10:
            desk, task_id, statement_sha256, submission_id, module, entry_file, entry_sha, base_points, now, proof_handle = pending
            lean_files = [entry_file] if str(entry_file or "").endswith(".lean") else []
        else:
            desk, task_id, statement_sha256, submission_id, module, entry_file, entry_sha, base_points, now, proof_handle, lean_files = pending
        files = [rel for rel in (lean_files or ()) if str(rel).endswith(".lean")]
        if entry_file and str(entry_file).endswith(".lean") and entry_file not in files:
            files.insert(0, entry_file)
        try:
            # Scan all .lean headers in the adopted submission bundle (helper modules
            # in the same bundle are excluded as own_modules by direct_imports()).
            sub_dir = self.submissions_dir / submission_id
            sources = {rel: policy.safe_join(sub_dir, rel) for rel in files}
            with self._tx(catalogue=False, points=True):
                return impact_score.settle(
                    self._conn, desk=desk, task_id=task_id,
                    statement_sha256=statement_sha256, proof_submission_id=submission_id,
                    proof_module=module, proof_sha256=entry_sha,
                    base_points=int(base_points), sources=sources, now=now,
                    proof_handle=proof_handle,
                )
        except Exception as exc:
            LOG.exception("Impact credit failed for task %s submission %s", task_id, submission_id)
            try:
                with self._tx(catalogue=False):
                    impact_score.record_settlement_error(
                        self._conn, desk=desk, task_id=task_id,
                        statement_sha256=statement_sha256, proof_submission_id=submission_id,
                        proof_module=module, proof_sha256=entry_sha,
                        base_points=int(base_points), reason=str(exc), now=now,
                        proof_handle=proof_handle, entry_file=entry_file, lean_files=files,
                    )
            except Exception:
                LOG.warning("Failed to record settlement_error for task %s submission %s", task_id, submission_id, exc_info=True)
            return {"status": "error", "reason": str(exc)}

    def list_impact_settlements(
        self,
        *,
        status: str | None = None,
        desk: str | None = None,
        task_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clean_status = str(status or "").strip() or None
        if clean_status == "all":
            clean_status = None
        if clean_status is not None and clean_status not in ("pending_author", "settlement_error", "settled"):
            raise StoreError("invalid_status", "status must be pending_author, settlement_error, settled, or all")
        lim = max(1, min(500, int(limit)))
        with self._read_core(short=True) as db:
            return impact_score.list_settlements(
                db,
                status=clean_status,
                desk=str(desk or "").strip() or None,
                task_id=str(task_id or "").strip() or None,
                limit=lim,
            )

    def resettle_impact(
        self,
        *,
        actor_handle: str,
        status: str | None = "pending_author",
        desk: str | None = None,
        task_id: str | None = None,
        force: bool = False,
        dry_run: bool = False,
        limit: int = 500,
    ) -> dict[str, Any]:
        clean_status = None if status is None else (str(status).strip() or None)
        if clean_status == "all":
            clean_status = None
        if clean_status is not None and clean_status not in ("pending_author", "settlement_error", "settled"):
            raise StoreError("invalid_status", "status must be pending_author, settlement_error, settled, or all")
        if not isinstance(force, bool) or not isinstance(dry_run, bool):
            raise StoreError("invalid_parameter", "force and dry_run must be booleans")
        if clean_status == "settled" and not force:
            raise StoreError("force_required", "force=true is required to resettle settled records")
        clean_desk = str(desk or "").strip() or None
        clean_task = str(task_id or "").strip() or None
        lim = max(1, min(1000, int(limit)))
        now = int(time.time())
        if dry_run:
            with self._read_core(short=True) as db:
                res = impact_score.resettle(
                    db, now=now, desk=clean_desk, task_id=clean_task,
                    status=clean_status, force=force, dry_run=True, limit=lim,
                    source_loader=lambda rec: self._resolve_impact_sources(db, rec),
                )
            if res.get("status") == "unavailable":
                raise StoreError("impact_unavailable", "impact score storage is not available", status=503)
            return res
        with self._tx():
            res = impact_score.resettle(
                self._conn, now=now, desk=clean_desk, task_id=clean_task,
                status=clean_status, force=force, dry_run=False, limit=lim,
                source_loader=lambda rec: self._resolve_impact_sources(self._conn, rec),
            )
            if res.get("status") == "unavailable":
                raise StoreError("impact_unavailable", "impact score storage is not available", status=503)
            self._audit_locked(
                "impact.resettle",
                actor_handle,
                clean_task or clean_desk or "all",
                {
                    "status_filter": clean_status or "all",
                    "force": force,
                    "examined": res.get("examined", 0),
                    "changed": res.get("changed", 0),
                    "newly_settled": res.get("newly_settled", 0),
                    "cleared": res.get("cleared", 0),
                    "still_pending": res.get("still_pending", 0),
                    "still_errored": res.get("still_errored", 0),
                },
            )
            return res

    def _prepare_and_record_proof_locked(
        self,
        sub: sqlite3.Row,
        manifest: dict[str, Any],
        now: int,
        *,
        ci_backend: str = "v3",
        recorded_modules: dict[str, str] | None = None,
    ) -> tuple[str, str, list[tuple[Path, bytes | Path]]]:
        """Validate submission files, insert immutable verified_proofs rows, return deferred disk writes."""
        sub_dir = self.submissions_dir / sub["id"]
        files = [record for record in json.loads(sub["files_json"] or "[]")
                 if record["path"].endswith(".lean")]
        writes: list[tuple[Path, bytes | Path]] = []
        entry_sha = ""
        entry_decl = sub["module"]

        batch_size = self._check_proof_modules_locked(files)
        rows = []

        def flush() -> None:
            if not rows:
                return
            # Bind the shared manifest only once per statement. Even an extended
            # bundle uses at most 64 * 5 + 6 parameters, within SQLite's limit.
            marks = ",".join(["(?,?,?,?,?)"] * len(rows))
            params = [value for row in rows for value in row]
            params.extend((sub["desk"], sub["task_id"], sub["id"], json.dumps(manifest, ensure_ascii=False),
                           now, ci_backend))
            self._conn.execute(f"""
                WITH proof_files(module, entry_file, entry_sha256, decl_name, files_json) AS (VALUES {marks})
                INSERT INTO verified_proofs(
                    module, desk, task_id, submission_id, entry_file, entry_sha256,
                    decl_name, files_json, manifest_json, verified_at, ci_backend
                )
                SELECT module, ?, ?, ?, entry_file, entry_sha256, decl_name, files_json, ?, ?, ?
                FROM proof_files
            """, params)
            rows.clear()

        for f in files:
            try:
                src_path = policy.safe_join(sub_dir, f["path"])
                sha = policy.sha256_file(src_path)
                if sha != f["sha256"]:
                    raise StoreError("submission_blob_corrupt", f"stored blob digest mismatch for {f['path']}", status=500)
                dest = policy.safe_join(self.proofs_dir, f["path"])
                mod = policy.relpath_to_module(f["path"])
                entry = f["path"] == sub["entry_file"]
                decl = policy.extract_theorem_name(src_path, mod) if entry else ""
                if entry:
                    entry_sha, entry_decl = sha, decl
                rows.append((mod, f["path"], sha, decl, json.dumps(files if entry else [f])))
                if recorded_modules is not None:
                    recorded_modules[mod] = sha
            except Exception:
                # A database rejection of an earlier file still takes precedence.
                # The enclosing transaction rolls back the entire bundle either way.
                flush()
                raise
            if len(rows) == batch_size:
                flush()
            writes.append((dest, src_path))
        flush()
        return entry_sha, entry_decl, writes

    def _register_cut_locked(
        self,
        sub: sqlite3.Row,
        parent: sqlite3.Row,
        children: list[str],
        child_descs: list[dict[str, Any]],
        cut_decl: str,
        now: int,
    ) -> list[dict[str, Any]]:
        red_id = "red_" + secrets.token_hex(12)
        desk = parent["desk"]
        self._conn.execute(
            """
            INSERT INTO reductions(id, desk, parent_id, submission_id, module, file, decl_name, state, created_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (red_id, desk, parent["id"], sub["id"], sub["module"], sub["entry_file"], cut_decl, "live", now),
        )
        created: list[dict[str, Any]] = []
        for idx, stmt in enumerate(children):
            cid, cmod, cfile = policy.cut_task_id(desk, stmt)
            stmt_sha = policy.sha256_text(stmt)
            desc = child_descs[idx] if idx < len(child_descs) and isinstance(child_descs[idx], dict) else {}
            self._conn.execute(
                """
                INSERT OR IGNORE INTO tasks(
                    id, desk, route_id, module, file, statement, statement_sha256,
                    origin, parent_id, depth, status, points_base, opened_at,
                    depends_on_json, imports_json, metadata_json, author_handle,
                    lean_checked_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid, desk, parent["route_id"], cmod, cfile, stmt, stmt_sha,
                    "cut", parent["id"], int(parent["depth"]) + 1, "open", 1, now,
                    "[]", parent["imports_json"],
                    json.dumps({"plain_statement": desc, "cut_parent": parent["id"], "cut_module": sub["module"]}, ensure_ascii=False),
                    sub["handle"], now, now, now,
                ),
            )
            self._conn.execute(
                "INSERT INTO reduction_premises(reduction_id, position, child_task_id) VALUES(?,?,?)",
                (red_id, idx, cid),
            )
            created.append({"id": cid, "module": cmod, "file": cfile, "statement": stmt})
        # Check if all premises were already proved previously
        if created:
            self._check_ready_assemblies_locked(created[0]["id"], now)
        return created

    # ------------------------------------------------------------------
    # CI v4 Push Dispatch & Webhook State Machine
    # ------------------------------------------------------------------

    def read_submission_files(self, submission_id: str, *, as_paths: bool = False,
                              files_json: str | None = None) -> dict[str, bytes | Path]:
        if files_json is None:
            with PlatformStore._read_core(self, short=True) as db:
                row = db.execute("SELECT files_json FROM submissions WHERE id = ?", (submission_id,)).fetchone()
                if not row:
                    raise StoreError("submission_not_found", f"submission {submission_id!r} not found", status=404)
                files_json = row["files_json"]
        # The CI dispatcher receives the manifest with its pending-job read so
        # it can prepare a bundle without taking the shared writer lock again.
        file_records = json.loads(files_json or "[]")
        sub_dir = self.submissions_dir / submission_id
        out: dict[str, bytes | Path] = {}
        for rec in file_records:
            rel = str(rec.get("path") or "").strip()
            if not rel:
                continue
            p = policy.safe_join(sub_dir, rel)
            out[rel] = p if as_paths else p.read_bytes()
        return out

    def list_pending_ci_v4_jobs(self, *, limit: int = 16) -> list[dict[str, Any]]:
        with self._read_core(short=True) as db:
            rows = _queue_reads.pending_jobs(db, now=int(time.time()), limit=max(1, min(64, int(limit))))
        return [_queue_reads.dispatch_item(row) for row in rows]

    def list_stale_ci_v4_jobs(self, *, stale_before: int, limit: int = 64) -> list[dict[str, Any]]:
        with self._read_core(short=True) as db:
            rows = _queue_reads.stale_dispatched_v4_jobs(
                db,
                stale_before=int(stale_before),
                limit=max(1, min(256, int(limit))),
            )
        return [_queue_reads.stale_job_item(row) for row in rows]

    def mark_ci_v4_dispatched(self, job_id: str) -> str:
        return self.mark_ci_v4_dispatched_many([job_id]).get(job_id, "")

    def mark_ci_v4_dispatched_many(self, job_ids: list[str]) -> dict[str, str]:
        """Record successful submissions for one dispatch batch in one transaction.

        ``dispatch_pending_once`` submits up to 16 jobs per pass. Updating each
        job with its own ``_tx`` made the background dispatcher queue behind
        the same process-wide writer lock as every HTTP request once per job,
        which starved it under load. The batch keeps the same atomic state
        transition while taking that lock once per batch.
        """
        ids = list(dict.fromkeys(str(job_id) for job_id in job_ids))
        if not ids:
            return {}
        now = int(time.time())
        with self._tx(catalogue=False):
            for job_id in ids:
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET ci_v4_dispatched_at = ?,
                        ci_v4_attempts = ci_v4_attempts + 1,
                        ci_v4_last_error = '',
                        stage = CASE WHEN state = 'queued' THEN 'submitted_v4' ELSE stage END
                    WHERE id = ? AND ci_backend = 'v4'
                    """,
                    (now, job_id),
                )
            placeholders = ",".join("?" for _ in ids)
            rows = self._conn.execute(
                f"SELECT id, state FROM jobs WHERE id IN ({placeholders})", tuple(ids)
            ).fetchall()
        return {str(row["id"]): str(row["state"]) for row in rows}

    def record_ci_v4_dispatch_error(self, job_id: str, error: str) -> None:
        now = int(time.time())
        with self._tx(catalogue=False):
            # Compute the 5, 10, 20, 40, 60 second backoff against the same
            # row that is still eligible, even if a callback arrived first.
            self._conn.execute(
                f"""
                UPDATE jobs
                SET ci_v4_attempts = ci_v4_attempts + 1,
                    ci_v4_next_retry_at = ? + CASE ci_v4_attempts
                        WHEN 0 THEN 5 WHEN 1 THEN 10 WHEN 2 THEN 20 WHEN 3 THEN 40 ELSE 60 END,
                    ci_v4_last_error = CASE WHEN ci_v4_last_error LIKE '[paid dispatch uncertain] %'
                        THEN ci_v4_last_error ELSE ? END
                WHERE id = ? AND {_queue_reads.DISPATCHABLE_V4}
                """,
                (now, str(error)[:1000], job_id),
            )

    def nudge_waiting_ci_v4_assemblies(self) -> int:
        """Reset retry backoff on queued CI v4 assembly jobs waiting for premise merges."""
        with PlatformStore._read_core(self, short=True) as db:
            has_waiting = db.execute(
                """
                SELECT 1 FROM jobs
                WHERE ci_backend = 'v4'
                  AND kind = 'assembly'
                  AND state = 'queued'
                  AND ci_v4_dispatched_at IS NULL
                  AND ci_v4_next_retry_at > 0
                LIMIT 1
                """
            ).fetchone()
        if has_waiting is None:
            return 0
        with self._tx(catalogue=False):
            cur = self._conn.execute(
                """
                UPDATE jobs
                SET ci_v4_next_retry_at = 0
                WHERE ci_backend = 'v4'
                  AND kind = 'assembly'
                  AND state = 'queued'
                  AND ci_v4_dispatched_at IS NULL
                  AND ci_v4_next_retry_at > 0
                """
            )
            return int(cur.rowcount or 0)

    def reject_ci_v4_dispatch(self, job_id: str, diagnostic: str, *, refund_verification: bool = False,
                              paid_conflict: bool = False) -> dict[str, Any] | None:
        now = int(time.time())
        post_commit_writes: list[tuple[Path, bytes | Path]] = []
        rebuild_index = False
        with self._tx(catalogue=False):
            job = self._conn.execute("SELECT * FROM jobs WHERE id = ? AND ci_backend = 'v4'", (job_id,)).fetchone()
            if not job or job["state"] not in ("queued", "running"):
                return None
            if refund_verification:
                if (job["kind"] != "verify" or job["state"] != "queued" or job["ci_v4_dispatched_at"] is not None
                        or (not paid_conflict and (job["ci_v4_last_error"] or "").startswith("[paid dispatch uncertain] "))):
                    return None
                self._conn.execute("""
                    DELETE FROM main.point_redemptions
                    WHERE desk=? AND kind IN ('verification_extension', 'verification_priority') AND target=?
                """, (job["desk"], job_id))
            body = {"verdict": "rejected", "diagnostic": diagnostic, "manifest": {}, "elapsed_ms": 0}
            outcome, post_commit_writes, rebuild_index = self._complete_job_locked(job, body=body, now=now)
        added_verified = outcome.pop("_verified_index_added", None)
        if post_commit_writes or rebuild_index:
            for dest, data in post_commit_writes:
                if isinstance(data, Path):
                    vault.atomic_copy_path(dest, data)
                else:
                    vault.atomic_write_bytes(dest, data)
            if rebuild_index:
                if added_verified:
                    self._publish_verified_index_updates(added_verified)
                else:
                    self._rebuild_verified_index()
        if job["kind"] == "verify" and job["target_id"]:
            self.prune_submission_precompiled(str(job["target_id"]))
        return outcome

    def _leck_sqlite_version_token(self, db: Any) -> tuple[int, int] | None:
        if getattr(db, "pg", None) is not None:
            return None
        try:
            ver = int(db.execute("PRAGMA data_version").fetchone()[0])
            changes = int(getattr(db, "total_changes", 0) or 0)
            return (ver, changes)
        except (IndexError, TypeError, ValueError, sqlite3.Error):
            return None

    def _leck_used_bytes(self, db: Any, *, force_refresh: bool = False) -> int:
        is_pg = getattr(db, "pg", None) is not None
        now_mono = time.monotonic()
        sqlite_tok = None if is_pg else self._leck_sqlite_version_token(db)
        if not force_refresh:
            with self._leck_bytes_lock:
                entry = self._leck_bytes_cache
                if entry is not None:
                    cached_at, cached_tok, cached_bytes = entry
                    if is_pg:
                        if now_mono - cached_at < LECK_BUDGET_CACHE_TTL_S:
                            return cached_bytes
                    elif sqlite_tok is not None and cached_tok == sqlite_tok:
                        return cached_bytes
        size = "octet_length" if is_pg else "length"
        used = int(
            db.execute(f"SELECT COALESCE(SUM({size}(call_json)), 0) FROM leck_observation_events").fetchone()[0] or 0
        )
        with self._leck_bytes_lock:
            self._leck_bytes_cache = (time.monotonic(), sqlite_tok, used)
        return used

    def _leck_record_inserted_bytes(self, db: Any, delta: int) -> None:
        is_pg = getattr(db, "pg", None) is not None
        sqlite_tok = None if is_pg else self._leck_sqlite_version_token(db)
        with self._leck_bytes_lock:
            entry = self._leck_bytes_cache
            if entry is not None:
                cached_at, _cached_tok, cached_bytes = entry
                self._leck_bytes_cache = (cached_at, sqlite_tok, cached_bytes + delta)

    def _leck_ensure_table_ready(self, db: Any) -> None:
        if self._leck_table_ready:
            return
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leck_observation_events'"
        ).fetchone():
            raise StoreError("observation_unavailable", "Leck observation core migration required", status=503)
        self._leck_table_ready = True

    def record_leck_observation(self, payload: dict[str, Any]) -> dict[str, Any]:
        encoded = validate_event(payload)
        if encoded is None:
            raise StoreError("invalid_webhook", "invalid Leck observation")
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not 0 < len(job_id) <= 128:
            raise StoreError("invalid_webhook", "invalid Leck observation job")
        now = int(time.time())
        encoded_len = len(encoded)
        # On PostgreSQL, leck_observation_events is an independent append-only audit
        # stream guarded by PRIMARY KEY (event_id) + core_writer_guard trigger. Run
        # it on a pooled autocommit connection so shadow observation traffic never
        # contends on PlatformStore._lock or the schema-wide advisory write lock.
        can_pg_unlocked = (
            getattr(self._conn, "pg", None) is not None
            and getattr(self, "three_db_lifecycle", None) is not None
            and getattr(self, "_tx_thread", None) != threading.get_ident()
        )
        if can_pg_unlocked:
            with self._pg_pooled_write_conn() as db:
                job = db.execute("SELECT kind, target_id FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not job or job["kind"] != "verify" or not job["target_id"]:
                    raise StoreError("unknown_job", "unknown Leck observation job", status=404)
                self._leck_ensure_table_ready(db)
                existing = db.execute(
                    "SELECT job_id, attempt, call_json FROM leck_observation_events WHERE event_id=?",
                    (payload["event_id"],),
                ).fetchone()
                if existing:
                    if (existing["job_id"], existing["attempt"], existing["call_json"]) != (
                        job_id, payload["attempt"], encoded
                    ):
                        raise StoreError("observation_conflict", "Leck event key reused", status=409)
                    return {"ok": True}
                used = self._leck_used_bytes(db)
                if used + encoded_len > LECK_MAX_EVENT_BYTES:
                    used = self._leck_used_bytes(db, force_refresh=True)
                    if used + encoded_len > LECK_MAX_EVENT_BYTES:
                        LOG.warning("Leck observation storage budget exhausted")
                        raise StoreError("observation_budget", "Leck observation storage budget exhausted", status=503)
                cur = db.execute(
                    "INSERT INTO leck_observation_events(event_id, job_id, revision_id, attempt, event_kind, received_at, call_json) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
                    (payload["event_id"], job_id, job["target_id"], payload["attempt"], payload["kind"], now, encoded),
                )
                if cur.rowcount == 0:
                    existing = db.execute(
                        "SELECT job_id, attempt, call_json FROM leck_observation_events WHERE event_id=?",
                        (payload["event_id"],),
                    ).fetchone()
                    if existing and (existing["job_id"], existing["attempt"], existing["call_json"]) != (
                        job_id, payload["attempt"], encoded
                    ):
                        raise StoreError("observation_conflict", "Leck event key reused", status=409)
                    return {"ok": True}
                self._leck_record_inserted_bytes(db, encoded_len)
            return {"ok": True}

        # Only the audit stream changes. Rebuilding scoring, task and queue
        # caches for every Leck call makes unrelated readers compete with CI.
        with self._tx(changed=lambda: False, catalogue=False):
            job = self._conn.execute("SELECT kind, target_id FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job or job["kind"] != "verify" or not job["target_id"]:
                raise StoreError("unknown_job", "unknown Leck observation job", status=404)
            self._leck_ensure_table_ready(self._conn)
            existing = self._conn.execute(
                "SELECT job_id, attempt, call_json FROM leck_observation_events WHERE event_id=?", (payload["event_id"],),
            ).fetchone()
            if existing:
                if (existing["job_id"], existing["attempt"], existing["call_json"]) != (job_id, payload["attempt"], encoded):
                    raise StoreError("observation_conflict", "Leck event key reused", status=409)
                return {"ok": True}
            used = self._leck_used_bytes(self._conn)
            if used + encoded_len > LECK_MAX_EVENT_BYTES:
                used = self._leck_used_bytes(self._conn, force_refresh=True)
                if used + encoded_len > LECK_MAX_EVENT_BYTES:
                    LOG.warning("Leck observation storage budget exhausted")
                    raise StoreError("observation_budget", "Leck observation storage budget exhausted", status=503)
            cur = self._conn.execute(
                "INSERT INTO leck_observation_events(event_id, job_id, revision_id, attempt, event_kind, received_at, call_json) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
                (payload["event_id"], job_id, job["target_id"], payload["attempt"], payload["kind"], now, encoded),
            )
            if cur.rowcount:
                self._leck_record_inserted_bytes(self._conn, encoded_len)
        return {"ok": True}

    def prune_leck_observations(self) -> None:
        cutoff = int(time.time()) - LECK_RETENTION_SECONDS
        with self._tx(catalogue=False):
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leck_observation_events'").fetchone():
                self._conn.execute("DELETE FROM leck_observation_events WHERE received_at < ?", (cutoff,))
                with self._leck_bytes_lock:
                    self._leck_bytes_cache = None
            if isinstance(self._conn, sqlite3.Connection):
                remove = "json_remove(result_json, '$._leck_audit.checker')"
                exists = "json_type(result_json, '$._leck_audit.checker') IS NOT NULL"
            else:
                remove = "(result_json::jsonb #- '{_leck_audit,checker}')::text"
                exists = "result_json::jsonb #> '{_leck_audit,checker}' IS NOT NULL"
            self._conn.execute(
                f"UPDATE jobs SET result_json={remove} WHERE finished_at < ? AND result_json LIKE '%\"_leck_audit\"%' AND {exists}",
                (cutoff,),
            )

    def apply_ci_v4_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Idempotently ingest a CI v4 /events webhook callback."""
        event_id = str(payload.get("event_id") or "").strip()
        event_type = str(payload.get("event_type") or "").strip().lower()
        raw_job_id = str(payload.get("job_id") or "").strip()
        if not event_id or not raw_job_id or event_type not in ("running", "phase", "completed", "cancelled"):
            raise StoreError("invalid_webhook", "missing or invalid event_id, job_id, or event_type")

        sub_idx: int | None = None
        parent_job_id = raw_job_id
        m_sub = re.fullmatch(r"(.+)__s(\d+)", raw_job_id)
        if m_sub:
            parent_job_id = m_sub.group(1)
            sub_idx = int(m_sub.group(2))

        now = int(time.time())
        post_commit_writes: list[tuple[Path, bytes | Path]] = []
        rebuild_index = False
        cancelled_result: dict[str, Any] | None = None
        prune_sub_id = ""

        # On cold PG startup, warm the sitewide scoring-points cache BEFORE entering self._tx()
        # so an accepted prove/refute settlement inside _complete_job_locked never falls back to {}
        # and awards un-diminished raw points to L2-L4 contributors.
        if (
            event_type == "completed"
            and sub_idx is None
            and str(payload.get("verdict") or "").strip().lower() == "accepted"
        ):
            warm_fn = getattr(self, "_warm_scoring_points_cache", None)
            if callable(warm_fn):
                try:
                    warm_fn()
                except Exception:
                    LOG.warning("Pre-tx scoring points warm-up failed", exc_info=True)

        # Duplicates and unknown jobs are read-only. A fresh receipt still
        # counts as a write, even when the job is already terminal.
        recorded = False
        catalogue_changed = False
        with self._tx(changed=lambda: recorded, catalogue=lambda: catalogue_changed):
            dup = self._conn.execute("SELECT 1 FROM ci_v4_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup:
                return {"ok": True, "duplicate": True, "job_id": parent_job_id, "event_type": event_type}

            progress = event_type in ("running", "phase")
            child = sub_idx is not None
            job = _queue_reads.event_job(self._conn, parent_job_id, progress=progress, child=child)
            if not job:
                return {"ok": True, "ignored": True, "reason": "unknown_job", "job_id": parent_job_id}

            self._conn.execute(
                "INSERT INTO ci_v4_events(event_id, job_id, event_type, received_at) VALUES(?,?,?,?)",
                (event_id, raw_job_id, event_type, now),
            )
            recorded = True

            phase = str(payload.get("phase") or event_type).strip()[:64]
            if child:
                # Children have their own terminal states even while the parent is running.
                if job["kind"] != "check_statement" or (not progress and sub_idx >= (job["batch_size"] or 0)):
                    return {"ok": True, "ignored": True, "reason": "unknown_child", "job_id": parent_job_id}
                subresults = json.loads(job["ci_v4_subresults_json"] or "{}")
                if str(sub_idx) in subresults:
                    return {"ok": True, "ignored": True, "reason": "already_terminal", "job_id": parent_job_id}
            # CI leases count executions, not Web dispatch retries (ci_v4_attempts).
            # Siblings have independent counters. Legacy events may omit attempt.
            previous = job["attempts"]
            attempt = payload.get("attempt")
            if child or type(attempt) is not int or not 0 <= attempt <= 2**31 - 1:
                attempt = previous
            elif attempt < previous:
                return {"ok": True, "ignored": True, "reason": "stale_attempt", "job_id": parent_job_id}
            if not child and attempt == previous and progress and ci_v4.progress_regresses(job["stage"], phase):
                return {"ok": True, "ignored": True, "reason": "stale_phase", "job_id": parent_job_id}

            # Terminal state monotonicity: never regress completed/failed/cancelled jobs,
            # EXCEPT when an operator re-queues a job previously cancelled by the legacy
            # `task_already_resolved` rule (so concurrent proofs in the 1h reward pool can finish).
            if job["state"] in ("completed", "failed", "cancelled"):
                allow_requeued_recovery = False
                if job["state"] == "cancelled" and job["stage"] == "superseded" and event_type in ("running", "phase", "completed"):
                    sub_row = (
                        self._conn.execute("SELECT state, diagnostic FROM submissions WHERE id = ?", (job["target_id"],)).fetchone()
                        if job["kind"] == "verify"
                        else None
                    )
                    sub_diag = str((sub_row["diagnostic"] if sub_row else "") or "")
                    if sub_row and sub_row["state"] == "superseded" and (
                        "task_already_resolved" in sub_diag or "task already " in sub_diag
                    ):
                        allow_requeued_recovery = True
                        self._conn.execute(
                            "UPDATE jobs SET state='running', finished_at=NULL WHERE id=? AND state='cancelled'",
                            (parent_job_id,),
                        )
                        self._conn.execute(
                            "UPDATE submissions SET state='running', finished_at=NULL WHERE id=? AND state='superseded'",
                            (job["target_id"],),
                        )
                        job = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (parent_job_id,)).fetchone()
                if not allow_requeued_recovery:
                    out: dict[str, Any] = {
                        "ok": True,
                        "ignored": True,
                        "reason": "already_terminal",
                        "job_id": parent_job_id,
                    }
                    if job["state"] == "cancelled" and event_type in ("running", "phase"):
                        out["needs_remote_cancel"] = True
                        out["remote_job_id"] = raw_job_id
                    return out

            worker_id = str(payload.get("worker_id") or "").strip() or None

            if progress:
                # A single child is not an acknowledgement of the whole
                # batch. Its stable ID can be replayed if a later send fails.
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET state = 'running',
                        stage = ?, attempts = ?,
                        worker_id = COALESCE(?, worker_id),
                        started_at = COALESCE(started_at, ?),
                        ci_v4_dispatched_at = COALESCE(ci_v4_dispatched_at, ?),
                        ci_v4_subresults_json = COALESCE(ci_v4_subresults_json, ?)
                    WHERE id = ? AND state IN ('queued', 'running')
                    """,
                    (phase, attempt, worker_id, now, None if child else now, "{}" if child else None, parent_job_id),
                )
                if job["kind"] == "verify":
                    self._conn.execute(
                        "UPDATE submissions SET state='running', started_at=COALESCE(started_at, ?) WHERE id=? AND state='queued'",
                        (now, job["target_id"]),
                    )
                return {"ok": True, "job_id": parent_job_id, "event_type": event_type, "stage": phase}

            if event_type == "cancelled":
                diag = str(payload.get("diagnostic") or payload.get("phase_detail") or "").strip()[:4000]
                is_superseded = ("superseded" in diag) or ("task_already_resolved" in diag)
                target_stage = "superseded" if is_superseded else "cancelled"
                target_sub_state = "superseded" if is_superseded else "cancelled"
                self._conn.execute(
                    "UPDATE jobs SET state='cancelled', stage=?, attempts=?, finished_at=? "
                    "WHERE id=? AND state IN ('queued', 'running')",
                    (target_stage, attempt, now, parent_job_id),
                )
                if job["kind"] == "verify":
                    self._conn.execute(
                        """
                        UPDATE submissions
                        SET state=?, finished_at=?,
                            diagnostic=CASE WHEN ? != '' THEN ? ELSE diagnostic END
                        WHERE id=? AND state IN ('queued', 'running')
                        """,
                        (target_sub_state, now, diag, diag, job["target_id"]),
                    )
                    if self.three_db_lifecycle is not None:
                        from .bridge import queue_bound_job
                        queue_bound_job(self._conn, job, "cancelled", now)
                prune_sub_id = str(job["target_id"]) if job["kind"] == "verify" and job["target_id"] else ""
                cancelled_result = {"ok": True, "job_id": parent_job_id, "event_type": "cancelled"}
            else:
                # event_type == "completed"
                verdict = str(payload.get("verdict") or "").strip().lower()
                if verdict not in ("accepted", "rejected", "error"):
                    status_str = str(payload.get("status") or "").strip().lower()
                    verdict = status_str if status_str in ("accepted", "rejected", "error") else "error"
                diagnostic = str(payload.get("diagnostic") or "")
                error_code = str(payload.get("error_code") or "").strip()
                if error_code and error_code not in diagnostic:
                    diagnostic = f"[{error_code}] {diagnostic}".strip()
                manifest = payload.get("manifest") if isinstance(payload.get("manifest"), dict) else {}
                metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
                elapsed_ms = int(metrics.get("total_ms") or 0)

                # Multi-statement check_statement batch aggregation
                if child:
                    total_stmts = job["batch_size"]
                    subresults[str(sub_idx)] = {"verdict": verdict, "diagnostic": diagnostic, "error_code": error_code}
                    partial = verdict == "accepted" and len(subresults) < total_stmts
                    stage = f"checking {len(subresults)}/{total_stmts}" if partial else job["stage"]
                    self._conn.execute(
                        "UPDATE jobs SET ci_v4_subresults_json=?, worker_id=COALESCE(?, worker_id), "
                        "state=?, stage=? WHERE id=?",
                        (json.dumps(subresults, ensure_ascii=False), worker_id, "running" if partial else job["state"],
                         stage, parent_job_id),
                    )
                    if partial:
                        return {
                            "ok": True,
                            "job_id": parent_job_id,
                            "event_type": "completed",
                            "partial": True,
                            "checked": len(subresults),
                            "total": total_stmts,
                        }
                    # Only the child closing the batch needs the complete publish inputs.
                    job = self._conn.execute("SELECT * FROM jobs WHERE id=?", (parent_job_id,)).fetchone()
                    if verdict != "accepted":
                        agg_verdict = verdict
                        agg_diag = f"statement[{sub_idx}]: {diagnostic}".strip()
                    else:
                        verdicts = [str(v.get("verdict") or "error") for v in subresults.values()]
                        if all(v == "accepted" for v in verdicts):
                            agg_verdict = "accepted"
                            agg_diag = ""
                        elif any(v == "rejected" for v in verdicts):
                            agg_verdict = "rejected"
                            agg_diag = "; ".join(
                                f"statement[{k}]: {v.get('diagnostic', '')}"
                                for k, v in sorted(subresults.items())
                                if v.get("verdict") != "accepted"
                            )
                        else:
                            agg_verdict = "error"
                            agg_diag = diagnostic or "statement check error"
                    body = {
                        "verdict": agg_verdict,
                        "diagnostic": agg_diag,
                        "manifest": manifest,
                        "elapsed_ms": elapsed_ms,
                        "ci_v4_metrics": metrics,
                    }
                else:
                    if worker_id or attempt != previous:
                        self._conn.execute("UPDATE jobs SET worker_id=COALESCE(?, worker_id), attempts=? WHERE id=?",
                                           (worker_id, attempt, parent_job_id))
                    body = {
                        "verdict": verdict,
                        "diagnostic": diagnostic,
                        "manifest": manifest,
                        "elapsed_ms": elapsed_ms,
                        "ci_v4_metrics": metrics,
                        "error_code": error_code or None,
                    }

                leck_evidence = None
                observation = payload.get("leck_observation")
                if job["kind"] == "verify" and observation is not None:
                    leck_evidence = (validate_observation(observation), attempt, event_id)
                outcome, post_commit_writes, rebuild_index = self._complete_job_locked(
                    job, body=body, now=now, leck_evidence=leck_evidence,
                )
                catalogue_changed = bool(
                    rebuild_index
                    or outcome.get("verdict") == "accepted"
                    or outcome.get("published_tasks")
                    or outcome.get("children")
                    or outcome.get("parent_id")
                    or outcome.get("affected_parents")
                    or (job["kind"] == "verify" and body.get("verdict") == "accepted")
                )
                if job["kind"] == "verify" and job["target_id"] and outcome.get("verdict") != "accepted":
                    prune_sub_id = str(job["target_id"])

        if cancelled_result is not None:
            if prune_sub_id:
                self.prune_submission_precompiled(prune_sub_id)
            return cancelled_result

        added_verified = outcome.pop("_verified_index_added", None)
        if post_commit_writes or rebuild_index:
            for dest, data in post_commit_writes:
                if isinstance(data, Path):
                    vault.atomic_copy_path(dest, data)
                else:
                    vault.atomic_write_bytes(dest, data)
            if rebuild_index:
                if added_verified:
                    self._publish_verified_index_updates(added_verified)
                else:
                    self._rebuild_verified_index()
        if prune_sub_id:
            self.prune_submission_precompiled(prune_sub_id)

        pending_impact = outcome.pop("_impact_pending", None)
        if pending_impact is not None:
            outcome["impact"] = self._settle_impact_after_commit(pending_impact)
        return {"ok": True, **outcome}

    def prune_submission_precompiled(self, submission_id: str) -> int:
        """Delete ephemeral precompiled Lean artifacts (.olean*, .ilean) for a terminal submission."""
        sub_id = str(submission_id or "").strip()
        if not sub_id:
            return 0
        try:
            sub_dir = policy.safe_join(self.submissions_dir, sub_id)
        except ValueError:
            return 0
        if not sub_dir.is_dir():
            return 0
        reclaimed = 0
        for root, dirs, files in os.walk(sub_dir, topdown=False):
            root_p = Path(root)
            for fname in files:
                if fname.endswith(PRECOMPILED_ARTIFACT_SUFFIXES):
                    fp = root_p / fname
                    try:
                        size = fp.stat().st_size
                        fp.unlink()
                        reclaimed += size
                    except OSError:
                        pass
            if root_p != sub_dir:
                try:
                    root_p.rmdir()
                except OSError:
                    pass
        return reclaimed

    def prune_terminal_submission_dirs(
        self,
        *,
        failed_retention_seconds: int | None = None,
        olean_retention_seconds: int = 3600,
        limit: int = 500,
        should_stop: Callable[[], bool] | None = None,
    ) -> dict[str, int]:
        """Reclaim disk under submissions/ for confirmed terminal submissions without touching active jobs."""
        if failed_retention_seconds is None:
            raw = os.getenv("GOLDBACH_SUBMISSION_GC_RETENTION_SECONDS", str(DEFAULT_FAILED_SUBMISSION_GC_RETENTION_SECONDS))
            try:
                failed_retention_seconds = int(raw)
            except ValueError:
                failed_retention_seconds = DEFAULT_FAILED_SUBMISSION_GC_RETENTION_SECONDS
        else:
            failed_retention_seconds = int(failed_retention_seconds)

        stats = {"scanned": 0, "dirs_removed": 0, "olean_bytes_reclaimed": 0, "dir_bytes_reclaimed": 0}
        if not self.submissions_dir.is_dir():
            return stats

        candidates: list[str] = []
        try:
            with os.scandir(self.submissions_dir) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        candidates.append(entry.name)
        except OSError:
            return stats
        if not candidates:
            return stats

        now = int(time.time())
        failed_cutoff = now - failed_retention_seconds
        olean_cutoff = now - max(0, int(olean_retention_seconds))
        max_removals = max(1, int(limit))

        for start in range(0, len(candidates), 200):
            if stats["dirs_removed"] >= max_removals or (should_stop is not None and should_stop()):
                break
            batch = candidates[start:start + 200]
            marks = ",".join("?" for _ in batch)
            with self._read_core(short=False) as db:
                sub_rows = db.execute(
                    f"""
                    SELECT id, state, files_json, COALESCE(finished_at, created_at) AS done_at
                    FROM submissions
                    WHERE id IN ({marks})
                    """,
                    batch,
                ).fetchall()
                active_ids = {
                    str(r[0])
                    for r in db.execute(
                        f"SELECT DISTINCT target_id FROM jobs WHERE target_id IN ({marks}) AND state IN ('queued', 'running')",
                        batch,
                    ).fetchall()
                    if r[0]
                }

            for row in sub_rows:
                if should_stop is not None and should_stop():
                    return stats
                sub_id = str(row["id"])
                if sub_id in active_ids:
                    continue
                stats["scanned"] += 1
                state = str(row["state"] or "")
                done_at = int(row["done_at"] or 0)
                if state in TERMINAL_FAILED_SUBMISSION_STATES:
                    if failed_retention_seconds >= 0 and done_at <= failed_cutoff:
                        try:
                            sub_dir = policy.safe_join(self.submissions_dir, sub_id)
                        except ValueError:
                            continue
                        if sub_dir.is_dir():
                            dir_bytes = 0
                            for rpath, _, fnames in os.walk(sub_dir):
                                for fn in fnames:
                                    try:
                                        dir_bytes += (Path(rpath) / fn).stat().st_size
                                    except OSError:
                                        pass
                            try:
                                shutil.rmtree(sub_dir)
                                stats["dirs_removed"] += 1
                                stats["dir_bytes_reclaimed"] += dir_bytes
                            except OSError:
                                pass
                        if stats["dirs_removed"] >= max_removals:
                            break
                    elif done_at <= olean_cutoff:
                        files_raw = str(row["files_json"] or "")
                        if ".olean" in files_raw or ".ilean" in files_raw:
                            stats["olean_bytes_reclaimed"] += self.prune_submission_precompiled(sub_id)
                elif state == "accepted" and done_at <= olean_cutoff:
                    files_raw = str(row["files_json"] or "")
                    if ".olean" in files_raw or ".ilean" in files_raw:
                        stats["olean_bytes_reclaimed"] += self.prune_submission_precompiled(sub_id)
        return stats

    def archived_proof_desks(self, modules: list[str]) -> set[str]:
        """Resolve entry and helper ownership from persisted proofs, never webhook desk hints."""
        desks = set()
        with PlatformStore._read_core(self, short=True) as db:
            for start in range(0, len(modules), 500):
                batch = modules[start:start + 500]
                marks = ",".join("?" for _ in batch)
                desks.update(row[0] for row in db.execute(
                    f"SELECT DISTINCT desk FROM verified_proofs WHERE module IN ({marks})", batch
                ))
        return desks

    def apply_ci_v4_archived(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Idempotently ingest a CI v4 /archived webhook callback."""
        event_id = str(payload.get("event_id") or "").strip()
        job_id = str(payload.get("job_id") or "").strip()
        module = str(payload.get("module") or "").strip()
        archive_status = str(payload.get("archive_status") or "").strip().lower()
        if not event_id or not job_id or not module or archive_status not in ("archived", "conflict", "alternative", "duplicate"):
            raise StoreError("invalid_webhook", "missing or invalid archive webhook fields")

        now = int(time.time())
        recorded = False
        with self._tx(changed=lambda: recorded):
            dup = self._conn.execute("SELECT 1 FROM ci_v4_events WHERE event_id = ?", (event_id,)).fetchone()
            if dup:
                return {"ok": True, "duplicate": True, "module": module, "entries": []}
            self._conn.execute(
                "INSERT INTO ci_v4_events(event_id, job_id, event_type, received_at) VALUES(?,?,?,?)",
                (event_id, job_id, f"archive:{archive_status}", now),
            )
            # Audit-only receipts leave the published catalogue and scores unchanged.
            recorded = archive_status == "archived"

            if archive_status in ("alternative", "duplicate"):
                # Completion handles verification. Never publish another submission's commit.
                self._audit_locked(f"proof.archive_{archive_status}", "ci-v4", module, {"job_id": job_id})
                return {"ok": True, "archive_status": archive_status, "module": module, "entries": []}

            if self.three_db_lifecycle is not None:
                if archive_status == "conflict":
                    self._audit_locked("proof.archive_conflict", "ci-v4", module,
                                       {"job_id": job_id, "error": str(payload.get("error") or "")[:500]})
                    return {"ok": True, "archive_status": "conflict", "module": module, "entries": []}
                from .three_db import archive_job
                return archive_job(self, job_id, module, payload, now)

        if archive_status != "archived":
            with self._tx():
                self._audit_locked(
                    "proof.archive_conflict",
                    "ci-v4",
                    module,
                    {"job_id": job_id, "error": str(payload.get("error") or "")[:500]},
                )
            return {"ok": True, "archive_status": "conflict", "module": module, "entries": []}

        commit_sha = str(payload.get("commit_sha") or "").strip().lower()
        pr_url = str(payload.get("pr_url") or "").strip()
        with self._lock:
            helper_rows = self._conn.execute(
                "SELECT module FROM verified_proofs WHERE (module = ? OR module LIKE ?) ORDER BY module ASC",
                (module, module + ".%"),
            ).fetchall()
        modules_to_mark = [r["module"] for r in helper_rows] or [module]
        if module not in modules_to_mark:
            modules_to_mark.insert(0, module)
        entries = [{"module": m, "commit_sha": commit_sha, "pr_url": pr_url} for m in modules_to_mark]
        out = self.mark_proofs_archived(entries, actor_handle="ci-v4")
        return {"ok": True, "archive_status": "archived", "module": module, "entries": entries, **out}

    # ------------------------------------------------------------------
    # Rankings, Workers & Overview
    # ------------------------------------------------------------------

    def list_workers(self) -> list[dict[str, Any]]:
        now = int(time.time())
        with PlatformStore._read_core(self, short=True) as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM workers ORDER BY worker_id ASC").fetchall()]
        out = []
        for d in rows:
            d["capabilities"] = json.loads(d.pop("capabilities_json") or "[]")
            d["meta"] = json.loads(d.pop("meta_json") or "{}")
            d["online"] = (now - int(d["last_seen_at"])) <= 180
            d["status"] = "online" if d["online"] else "stale"
            out.append(d)
        return out

    def rankings(self, limit: int = 50) -> list[dict[str, Any]]:
        from fractions import Fraction

        lim = max(1, min(200, int(limit)))
        now = int(time.time())
        with PlatformStore._read_core(self, short=False) as db:
            impact_totals = impact_score.handle_totals(db, now)
            limit_sql = "" if impact_totals else "\n                    LIMIT ?"
            params: tuple[Any, ...] = () if impact_totals else (lim,)
            if _conn_has_hard_flag_tables(db):
                rows = db.execute(
                    f"""
                    WITH entries AS (
                        SELECT handle, points_awarded AS points, 1 AS accepted_count
                        FROM submissions
                        WHERE state = 'accepted'
                        UNION ALL
                        SELECT flagger_handle AS handle, points_awarded AS points, 0 AS accepted_count
                        FROM task_hard_flags
                        WHERE status = 'approved' AND points_awarded > 0
                    )
                    SELECT handle,
                           SUM(points) AS points,
                           SUM(accepted_count) AS accepted_count
                    FROM entries
                    GROUP BY handle
                    HAVING SUM(points) > 0 OR SUM(accepted_count) > 0
                    ORDER BY points DESC, accepted_count DESC, handle ASC{limit_sql}
                    """,
                    params,
                ).fetchall()
            else:
                rows = db.execute(
                    f"""
                    SELECT handle,
                           SUM(points_awarded) AS points,
                           COUNT(*) AS accepted_count
                    FROM submissions
                    WHERE state = 'accepted'
                    GROUP BY handle
                    ORDER BY points DESC, accepted_count DESC, handle ASC{limit_sql}
                    """,
                    params,
                ).fetchall()
        if not impact_totals:
            return [dict(r) for r in rows]

        merged: dict[str, dict[str, Any]] = {}
        for r in rows:
            handle = str(r["handle"] or "")
            key = handle.lower()
            entry = merged.get(key)
            if entry is None:
                merged[key] = {
                    "handle": handle,
                    "points": Fraction(int(r["points"] or 0)),
                    "accepted_count": int(r["accepted_count"] or 0),
                    "impact_points": Fraction(0),
                }
            else:
                entry["points"] += Fraction(int(r["points"] or 0))
                entry["accepted_count"] += int(r["accepted_count"] or 0)
        for key, item in impact_totals.items():
            amt = Fraction(item["total"])
            if amt <= 0:
                continue
            entry = merged.get(key)
            if entry is None:
                merged[key] = {
                    "handle": item["handle"] or key,
                    "points": amt,
                    "accepted_count": 0,
                    "impact_points": amt,
                }
            else:
                entry["points"] += amt
                entry["impact_points"] += amt

        ranked = sorted(
            (
                entry for entry in merged.values()
                if entry["points"] > 0 or entry["accepted_count"] > 0
            ),
            key=lambda e: (-e["points"], -e["accepted_count"], e["handle"]),
        )[:lim]
        out: list[dict[str, Any]] = []
        for entry in ranked:
            pts = entry["points"]
            row_out: dict[str, Any] = {
                "handle": entry["handle"],
                "points": int(pts) if pts.denominator == 1 else float(pts),
                "accepted_count": entry["accepted_count"],
            }
            if entry["impact_points"] > 0:
                row_out["impact_points"] = float(entry["impact_points"])
            out.append(row_out)
        return out

    def _scoring_cache_ttl(self) -> float:
        raw = os.getenv("GOLDBACH_SCORING_POINTS_CACHE_TTL")
        if raw is not None and raw.strip() != "":
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return 30.0 if getattr(self._conn, "pg", None) is not None else 0.0

    def _cp_contributor_points_on_conn(self, db: Any, handle: str, *, impact_totals: dict[str, Any] | None = None) -> int:
        from fractions import Fraction

        norm = str(handle or "").strip().lower()
        if not norm:
            return 0
        row = db.execute(
            """
            SELECT COALESCE(SUM(points_awarded), 0) AS pts
            FROM submissions
            WHERE state = 'accepted' AND lower(handle) = ?
            """,
            (norm,),
        ).fetchone()
        pts = Fraction(int(row["pts"] or 0) if row else 0)
        if getattr(self, "_catalogue_features_ready", False) or _conn_has_hard_flag_tables(db):
            hf_row = db.execute(
                """
                SELECT COALESCE(SUM(points_awarded), 0) AS pts
                FROM task_hard_flags
                WHERE status = 'approved' AND points_awarded > 0 AND lower(flagger_handle) = ?
                """,
                (norm,),
            ).fetchone()
            pts += Fraction(int(hf_row["pts"] or 0) if hf_row else 0)
        totals = impact_score.handle_totals(db, int(time.time())) if impact_totals is None else impact_totals
        imp = totals.get(norm)
        if imp is not None:
            pts += Fraction(imp["total"])
        return max(0, int(pts))

    def _get_contributor_total_points_locked(self, *, handle: str = "", github_uid: int | None = None) -> int:
        cp_pts = self._cp_contributor_points_on_conn(self._conn, handle)
        desk_pts = 0
        if self.contributor_points_fn is not None:
            try:
                desk_pts = max(0, int(self.contributor_points_fn(handle, github_uid) or 0))
            except Exception:
                LOG.warning("contributor_points_fn failed inside _get_contributor_total_points_locked", exc_info=True)
                desk_pts = 0
        return max(cp_pts, desk_pts)

    def get_contributor_total_points(self, *, handle: str = "", github_uid: int | None = None) -> int:
        norm = str(handle or "").strip().lower()
        ttl = self._scoring_cache_ttl() if self._tx_thread != threading.get_ident() else 0.0
        cp_pts: int | None = None
        if norm and ttl > 0.0:
            now_mono = time.monotonic()
            with self._scoring_cache_lock:
                cached = self._cp_points_cache.get(norm)
                if cached is not None and now_mono < cached[0]:
                    cp_pts = cached[1]
        if cp_pts is None:
            if not norm:
                cp_pts = 0
            elif ttl > 0.0:
                now_mono = time.monotonic()
                impact_totals = None
                with self._scoring_cache_lock:
                    imp_cached = self._cp_impact_totals_cache
                    if imp_cached is not None and now_mono < imp_cached[0]:
                        impact_totals = imp_cached[1]
                start_points_epoch = self._points_epoch
                with self._read_core(short=True) as db:
                    if impact_totals is None:
                        impact_totals = impact_score.handle_totals(db, int(time.time()))
                        done_mono = time.monotonic()
                        with self._scoring_cache_lock:
                            if self._points_epoch == start_points_epoch:
                                self._cp_impact_totals_cache = (done_mono + ttl, impact_totals)
                    cp_pts = self._cp_contributor_points_on_conn(db, norm, impact_totals=impact_totals)
                done_mono = time.monotonic()
                with self._scoring_cache_lock:
                    if self._points_epoch == start_points_epoch:
                        if len(self._cp_points_cache) >= 4096:
                            self._cp_points_cache.clear()
                        self._cp_points_cache[norm] = (done_mono + ttl, cp_pts)
            else:
                with self._read_core(short=True) as db:
                    cp_pts = self._cp_contributor_points_on_conn(db, norm)
        desk_pts = 0
        if self.contributor_points_fn is not None:
            try:
                desk_pts = max(0, int(self.contributor_points_fn(handle, github_uid) or 0))
            except Exception:
                LOG.warning("contributor_points_fn failed inside get_contributor_total_points", exc_info=True)
                desk_pts = 0
        return max(cp_pts, desk_pts)

    @staticmethod
    def _copy_overview(data: dict[str, Any]) -> dict[str, Any]:
        return {key: dict(value) if isinstance(value, dict) else value for key, value in data.items()}

    def _overview_snapshot(self, public_only: bool, dispatch_mode: str, v4_configured: bool) -> dict[str, Any]:
        with self._read_core() as db:
            counts = _queue_reads.overview_counts(db, public_only=public_only, now=int(time.time()))
        return {
            "policy_version": policy.POLICY_VERSION,
            "lean_toolchain": policy.LEAN_TOOLCHAIN,
            "ci_dispatch_mode": dispatch_mode,
            "ci_v4_configured": v4_configured,
            "verified_imports_sha256": self.verified_imports_sha256(),
            **counts,
        }

    def _cached_counts(
        self,
        scope: str,
        load: Callable[[], dict[str, Any]],
        variant: tuple = (),
        *,
        catalogue_only: bool = False,
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Share committed counts across concurrent readers. Callers copy mutable values before returning."""
        if self._tx_thread == threading.get_ident():
            return load()  # Neither read nor publish cached data from inside a transaction.

        token_fn = self._catalogue_change_token if catalogue_only else self._conn_change_token
        ttl = (
            float(ttl_s)
            if ttl_s is not None
            else (
                VERIFIED_PROOF_COUNT_PG_TTL_S
                if catalogue_only and hasattr(getattr(self, "_conn", None), "pg")
                else 2.0
            )
        )

        def lookup(version):
            entry = self._overview_cache.get(scope)
            if entry and entry[0] > time.monotonic() and entry[1] == version:
                return entry[2]
            return None

        cached = lookup((token_fn(), variant))
        if cached is not None:
            return cached
        with self._overview_locks[scope]:
            version = (token_fn(), variant)
            cached = lookup(version)
            if cached is not None:
                return cached
            result = load()
            if token_fn() == version[0]:
                self._overview_cache[scope] = (time.monotonic() + ttl, version, result)
            return result

    def overview(self, *, public_only: bool = False) -> dict[str, Any]:
        variant = (self.current_dispatch_mode(), bool(ci_v4.get_ci_v4_token()))
        result = self._cached_counts(
            "public" if public_only else "operator",
            lambda: self._overview_snapshot(bool(public_only), *variant),
            variant,
        )
        return self._copy_overview(result)

    # ------------------------------------------------------------------
    # Task ratings (5-star + optional private 100-char feedback)
    # ------------------------------------------------------------------

    def task_rating_summaries_for_desk(self, desk: str) -> dict[str, dict[str, Any]]:
        from . import task_ratings
        return task_ratings.summaries_for_desk(self, desk)

    def task_rating_summaries_for_tasks(self, task_ids: list[str] | set[str]) -> dict[str, dict[str, Any]]:
        from . import task_ratings
        return task_ratings.summaries_for_tasks(self, task_ids)

    def get_task_rating_label_settings(self, *, include_admin_meta: bool = True) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.get_label_settings(self, include_admin_meta=include_admin_meta)

    def save_task_rating_label_settings(
        self,
        *,
        payload: dict[str, Any],
        actor_handle: str,
        note: Any = "",
    ) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.save_label_settings(
            self, payload=payload, actor_handle=actor_handle, note=note
        )

    def upsert_task_rating(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.upsert_rating(self, **kwargs)

    def get_task_rating_detail(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.get_task_rating_detail(self, **kwargs)

    def list_task_rating_board(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.list_rating_board(self, **kwargs)

    def list_admin_task_ratings(self, **kwargs: Any) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.list_admin_ratings(self, **kwargs)

    def delete_admin_task_rating(
        self,
        *,
        rating_id: str,
        actor_handle: str,
        reason: Any = "",
    ) -> dict[str, Any]:
        from . import task_ratings
        return task_ratings.delete_admin_rating(
            self, rating_id=rating_id, actor_handle=actor_handle, reason=reason
        )
