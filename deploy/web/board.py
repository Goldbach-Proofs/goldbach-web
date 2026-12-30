"""Research board snapshots, caching, task queries, and verification queue scheduling."""

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from copy import deepcopy
from functools import lru_cache
import gzip
import hashlib
import json
import random
import re
import sqlite3
from threading import BoundedSemaphore, Event, Lock, Thread
import time

if __package__ and __package__.startswith("deploy."):
    from ..desk import QUEUE_BATCH
    from ..landau import exponent_record
    from .. import reductions
else:
    from desk import QUEUE_BATCH
    from landau import exponent_record
    import reductions

from . import battle_ratings
from .dep_overlay import _reaches
from .share import RANKINGS_PAGE_SIZE, _store_rankings_snapshot, attach_zhihu_profiles

ENDPOINT = "L-goldbach-binary-pointwise-positivity"

SNAPSHOT_TTL = 300
SNAPSHOT_TTL_JITTER = 0.15
SNAPSHOT_STALE_MAX = 600
FOREGROUND_SLOT_WAIT_S = 2.0
SNAPSHOT_REFRESH_COALESCE_S = 10.0
SNAPSHOT_REFRESH_COALESCE_MAX_S = 120.0
SNAPSHOT_REFRESH_BUILD_MULT = 20.0
PREWARM_SYNC_BUDGET_S = 10.0
PREWARM_SYNC_MAX_DESKS = 6
PREWARM_YIELD_S = 0.05
CLAIM_COUNTS_TTL = 5
RESOLVED_CACHE_TTL = 60.0
GLOBAL_GRAPH_TTL = 120.0

READINESS_ORDER = {"ready": 0, "deps_incomplete": 1, "awaiting_premises": 2, "blocked_refuted": 3}
RETIRED_CLOSE_REASONS = frozenset({"cut_inactive", "superseded_by_parent"})

TASK_DETAIL_FIELDS = (
    "id", "statement", "brief", "source", "file", "imports",
    "depends_on", "unproved_deps", "readiness", "blocking_count", "reduction_progress",
    "static_reductions", "cut_imports", "cuts", "cut_origin",
    "takes_cuts", "cut_reason", "claims_closed_reason", "depth", "reductions_live", "refutation", "assembly",
    "hard_flag", "rating_summary", "battle_rating",
)
BOARD_TASK_FIELDS = (
    "plain_statement", "route_id", "route_parent", "track", "program", "role", "depends_on",
    "parallel", "challenge_only", "answer_review", "reward_pool", "claims_closed_reason",
    "hard_flag", "rating_summary", "battle_rating",
)
AVAILABLE_TASK_FIELDS = (
    "id", "answer_review", "plain_statement", "track", "role",
    "challenge_only", "takes_cuts", "cut_reason", "brief",
    "depends_on", "unproved_deps", "reduction_progress", "hard_flag", "rating_summary", "battle_rating",
)


class BoardCache:
    """Per-snapshot in-memory caches and concurrency gates for board and verdict reads."""

    def __init__(self):
        # Bound the memory used by concurrent full-history renders across all problem desks.
        self.detail_slots = BoundedSemaphore(16)
        # Single-process CPython shares one GIL; running two full-board builds concurrently
        # doubles wall-clock build time and starves light HTTP endpoints (/health, webhooks).
        self.status_build = BoundedSemaphore(1)
        # Only one prewarm can queue for the shared build slot. Other background
        # threads wait here without taking their desk lock away from a cold GET.
        self.background_build = Lock()
        self.snapshots = {}
        self.locks = {}
        self.gen = {}
        self.refreshing = set()
        self.refresh_lock = Lock()
        self.refresh_coalesce_s = SNAPSHOT_REFRESH_COALESCE_S
        self.refresh_coalesce_max_s = SNAPSHOT_REFRESH_COALESCE_MAX_S
        self.foreground_slot_wait_s = FOREGROUND_SLOT_WAIT_S
        self.last_refresh_finished = {}
        self.last_build_duration_s = {}
        self.claim_counts = {}
        self.claim_counts_stale = {}
        self.claim_counts_locks = {}
        self.claim_counts_gen = {}
        self.verdict_gen = {}
        self.rejection_gen = {}
        self.verdict_cache = {}
        self.verdict_lock = Lock()
        self.rankings_snapshots = {}
        self.rankings_snapshots_stale = {}
        self.rankings_locks = {}
        self.rankings_refreshing = set()
        self.resolved_cache = {}
        self.refuted_cache = {}
        self.resolution_reads = {}
        self._scope_refs_cache = {}
        self.global_graph = None
        self.graph_lock = Lock()
        self.snapshot_hits = 0
        self.snapshot_stale_hits = 0
        self.snapshot_misses = 0
        self.snapshot_recheck_hits = 0
        self.snapshot_refresh_skips = 0
        self.snapshot_refresh_coalesced = 0
        self.snapshot_lock_ms = 0
        self.snapshot_slot_ms = 0
        self.snapshot_build_ms = 0
        self.snapshot_builds = 0
        self.snapshot_foreground_builds = 0
        self.snapshot_foreground_slot_ms = 0
        self.snapshot_foreground_build_ms = 0
        self.snapshot_background_wait_ms = 0
        self.claim_counts_hits = 0
        self.claim_counts_misses = 0

    def cache_stats(self):
        with self.refresh_lock:
            return {
                "snapshot_hits": self.snapshot_hits,
                "snapshot_stale_hits": self.snapshot_stale_hits,
                "snapshot_misses": self.snapshot_misses,
                "snapshot_recheck_hits": self.snapshot_recheck_hits,
                "snapshot_refresh_skips": self.snapshot_refresh_skips,
                "snapshot_refresh_coalesced": self.snapshot_refresh_coalesced,
                "snapshot_lock_ms": self.snapshot_lock_ms,
                "snapshot_slot_ms": self.snapshot_slot_ms,
                "snapshot_build_ms": self.snapshot_build_ms,
                "snapshot_builds": self.snapshot_builds,
                "snapshot_foreground_builds": self.snapshot_foreground_builds,
                "snapshot_foreground_slot_ms": self.snapshot_foreground_slot_ms,
                "snapshot_foreground_build_ms": self.snapshot_foreground_build_ms,
                "snapshot_background_wait_ms": self.snapshot_background_wait_ms,
                "claim_counts_hits": self.claim_counts_hits,
                "claim_counts_misses": self.claim_counts_misses,
            }

    def _lock_for(self, locks, desk):
        with self.refresh_lock:
            lock = locks.get(desk)
            if lock is None:
                lock = Lock()
                locks[desk] = lock
            return lock

    def desk_lock(self, desk):
        return self._lock_for(self.locks, desk)

    def rankings_lock(self, desk):
        return self._lock_for(self.rankings_locks, desk)

    def claim_lock(self, desk):
        return self._lock_for(self.claim_counts_locks, desk)

    def _soft_expire_locked(self, scope):
        """Keep the old snapshot for stale-while-revalidate, but mark it as already expired."""
        entry = self.snapshots.get(scope)
        if entry is not None:
            expires, data, meta = entry
            # Repeated updates must not extend the stale window or revive an old snapshot.
            expired = min(expires, time.monotonic() - 0.001)
            self.snapshots[scope] = (expired, data, meta)

    def invalidate_scope_refs(self, desk=None):
        with self.refresh_lock:
            if desk is None:
                self._scope_refs_cache.clear()
            else:
                self._scope_refs_cache.pop(desk, None)

    def invalidate(self, desk, *, verdicts=False, desks=None, soft=False, dependent_only=False, preserve_graph=False):
        if not preserve_graph:
            with self.graph_lock:
                self.global_graph = None
        self._invalidate_views(desk, verdicts=verdicts, desks=desks, soft=soft, dependent_only=dependent_only)

    def invalidate_rejection(self, desk, desks):
        """An additional rejection changes this desk's history, never its dependency graph."""
        if desks.get(desk.slug) is not desk:
            # Publication may have replaced the desk while the callback committed.
            self.invalidate(desk, verdicts=True, desks=desks, soft=True)
            return
        self._invalidate_views(desk, verdicts=True, desks=None, soft=True, rejection=True)

    @staticmethod
    def _gap_refs_and_co_groups(gaps_iter):
        refs = set()
        co_groups = []
        for gap in gaps_iter:
            refs.update(gap.get("depends_on") or ())
            for red in gap.get("static_reductions") or ():
                group = set(red.get("inputs") or ())
                if red.get("bridge"):
                    group.add(red["bridge"])
                if group:
                    refs.update(group)
                    if len(group) > 1:
                        co_groups.append(frozenset(group))
            for cut in gap.get("cuts") or ():
                children = set(cut.get("children") or ())
                if children:
                    refs.update(children)
                    if len(children) > 1:
                        co_groups.append(frozenset(children))
        return refs, tuple(co_groups)

    def _scope_by_id(self, scope):
        entry = self.snapshots.get(scope)
        if entry is not None and isinstance(entry[2], dict):
            by_id = entry[2].get("by_id")
            if isinstance(by_id, dict):
                return by_id
        return None

    def _scope_gap_ids(self, scope):
        ids = set()
        scope_gaps = getattr(scope, "gaps", None)
        if isinstance(scope_gaps, dict):
            ids.update(scope_gaps.keys())
        by_id = self._scope_by_id(scope)
        if by_id is not None:
            ids.update(by_id.keys())
        return ids

    def _scope_external_graph(self, scope, scope_gaps, scope_ids):
        refutation_targets = getattr(scope, "refutation_targets", None)
        ref_target_count = len(refutation_targets) if isinstance(refutation_targets, dict) else 0
        by_id = self._scope_by_id(scope)
        size = (
            len(scope_gaps),
            ref_target_count,
            id(by_id) if by_id is not None else 0,
            len(by_id) if by_id is not None else 0,
        )
        cached = self._scope_refs_cache.get(scope)
        if cached is not None and cached[0] == size:
            return cached[1], cached[2]
        if by_id is not None:
            all_gaps = list(scope_gaps.values())
            for gid, g in by_id.items():
                if gid not in scope_gaps and isinstance(g, dict):
                    all_gaps.append(g)
            refs, co_groups = self._gap_refs_and_co_groups(all_gaps)
        else:
            refs, co_groups = self._gap_refs_and_co_groups(scope_gaps.values())
        if isinstance(refutation_targets, dict):
            refs.update(refutation_targets.values())
        refs -= scope_ids
        self._scope_refs_cache[scope] = (size, refs, co_groups)
        return refs, co_groups

    def _dependent_scopes(self, desk, desks):
        slug = getattr(desk, "slug", None)
        desk_gaps = getattr(desk, "gaps", None)
        if (slug is not None and desks.get(slug) is not desk) or not isinstance(desk_gaps, dict):
            scopes = list(desks.values())
        else:
            all_scopes = list(desks.values())
            if not any(scope is desk for scope in all_scopes):
                all_scopes.append(desk)
            scope_ids_map = {}
            scope_refs_map = {}
            co_groups_all = []
            opaque_scopes = []
            id_to_scopes = {}
            for scope in all_scopes:
                scope_gaps = getattr(scope, "gaps", None)
                if not isinstance(scope_gaps, dict):
                    opaque_scopes.append(scope)
                    continue
                s_ids = self._scope_gap_ids(scope)
                s_refs, s_co = self._scope_external_graph(scope, scope_gaps, s_ids)
                scope_ids_map[scope] = s_ids
                scope_refs_map[scope] = s_refs
                if s_co:
                    co_groups_all.extend(s_co)
                for gid in s_ids:
                    bucket = id_to_scopes.get(gid)
                    if bucket is None:
                        id_to_scopes[gid] = [scope]
                    else:
                        bucket.append(scope)

            forward = {}
            reverse = {}
            for consumer, refs in scope_refs_map.items():
                if not refs:
                    continue
                rev_set = reverse.setdefault(consumer, set())
                for ref_id in refs:
                    providers = id_to_scopes.get(ref_id)
                    if not providers:
                        continue
                    for provider in providers:
                        if provider is consumer:
                            continue
                        rev_set.add(provider)
                        forward.setdefault(provider, set()).add(consumer)

            co_peers = {}
            for group in co_groups_all:
                involved = set()
                for ref_id in group:
                    providers = id_to_scopes.get(ref_id)
                    if providers:
                        involved.update(providers)
                if len(involved) > 1:
                    for s in involved:
                        co_peers.setdefault(s, set()).update(involved)

            def _bfs(adj):
                visited = {desk}
                queue = [desk]
                while queue:
                    cur = queue.pop()
                    for nxt in adj.get(cur, ()):
                        if nxt not in visited:
                            visited.add(nxt)
                            queue.append(nxt)
                return visited

            affected = _bfs(forward) | _bfs(reverse)
            for s in list(affected):
                affected.update(co_peers.get(s, ()))
            affected.update(opaque_scopes)
            scopes = [scope for scope in all_scopes if scope in affected]
        if not any(scope is desk for scope in scopes):
            scopes.append(desk)
        return scopes

    def _invalidate_views(self, desk, *, verdicts, desks, soft, dependent_only=False, rejection=False):
        with self.refresh_lock:
            if not rejection:
                self.resolved_cache.pop(desk, None)
                self.refuted_cache.pop(desk, None)
                if not verdicts:
                    self._scope_refs_cache.clear()
                else:
                    self._scope_refs_cache.pop(desk, None)
            if verdicts and desks:
                if dependent_only:
                    scopes = self._dependent_scopes(desk, desks)
                else:
                    scopes = list(desks.values())
                    if not any(scope is desk for scope in scopes):
                        scopes.append(desk)
                for scope in scopes:
                    self.gen[scope] = self.gen.get(scope, 0) + 1
                    if scope is desk and not soft:
                        self.snapshots.pop(scope, None)
                        self.last_refresh_finished.pop(scope, None)
                    else:
                        self._soft_expire_locked(scope)
            else:
                self.gen[desk] = self.gen.get(desk, 0) + 1
                if soft:
                    self._soft_expire_locked(desk)
                else:
                    self.snapshots.pop(desk, None)
                    self.last_refresh_finished.pop(desk, None)
            # verdict_gen must move with gen while refresh_lock is still held, so a
            # concurrent snapshot store can never see gen bumped but verdict_gen stale.
            if verdicts:
                with self.verdict_lock:
                    self.verdict_gen[desk] = self.verdict_gen.get(desk, 0) + 1
                    if rejection:
                        self.rejection_gen[desk] = self.rejection_gen.get(desk, 0) + 1
                    self.verdict_cache.pop(desk, None)
            if not rejection:
                rankings_entry = self.rankings_snapshots.pop(desk, None)
                if soft:
                    if rankings_entry is not None:
                        self.rankings_snapshots_stale[desk] = (
                            min(rankings_entry[0], time.monotonic()),
                            rankings_entry[1],
                        )
                else:
                    self.rankings_snapshots_stale.pop(desk, None)
            self._invalidate_claim_counts_locked(desk, soft)

    def _invalidate_claim_counts_locked(self, desk, soft):
        self.claim_counts_gen[desk] = self.claim_counts_gen.get(desk, 0) + 1
        cc_entry = self.claim_counts.pop(desk, None)
        if soft:
            if cc_entry is not None:
                self.claim_counts_stale[desk] = cc_entry[1]
        else:
            self.claim_counts_stale.pop(desk, None)

    def invalidate_claim_counts(self, desk):
        with self.refresh_lock:
            self._invalidate_claim_counts_locked(desk, soft=True)

    def invalidate_rankings(self, desk, *, soft=True):
        """Invalidate only a desk's rankings cache (e.g. display heartbeat bonus points).

        Heartbeat bonuses never change tasks, dependencies, verdicts, or claim counts,
        so preserve snapshots, _scope_refs_cache, and global_graph.
        """
        with self.refresh_lock:
            rankings_entry = self.rankings_snapshots.pop(desk, None)
            if soft:
                if rankings_entry is not None:
                    self.rankings_snapshots_stale[desk] = (
                        min(rankings_entry[0], time.monotonic()),
                        rankings_entry[1],
                    )
            else:
                self.rankings_snapshots_stale.pop(desk, None)


def desk_claim_counts_refresh(cache, desk):
    with cache.refresh_lock:
        generation = cache.claim_counts_gen.get(desk, 0)
    with desk.transaction() as conn:
        counts = desk.claim_counts(conn, int(time.time()))
    ext_pending_fn = getattr(desk, "external_pending_fn", None)
    if ext_pending_fn is not None:
        try:
            for gid, extra_pending in (ext_pending_fn() or {}).items():
                if extra_pending > 0:
                    active, pending = counts.get(gid, (0, 0))
                    counts[gid] = (active, pending + extra_pending)
        except Exception:
            pass
    with cache.refresh_lock:
        if generation == cache.claim_counts_gen.get(desk, 0):
            cache.claim_counts[desk] = (time.monotonic() + CLAIM_COUNTS_TTL, counts)
            cache.claim_counts_stale[desk] = counts
    return counts


def public_verdicts(conn, hidden=None):
    """Filter before counting and pagination. Retired IDs absent from tasks stay public."""
    if hidden is None:
        hidden = conn.hidden_task_ids() if hasattr(conn, "hidden_task_ids") else ()
    if not hidden:
        return "verdicts", ()
    where, params = conn.verdict_filter(hidden)
    return f"(SELECT * FROM verdicts {where})", params


def verdict_summary(prefix="", *, manifest=False):
    body = f"CAST({prefix}body AS TEXT)"
    fields = [
        f"'lemma_id', json_extract({body}, '$.lemma_id')",
        f"'kind', coalesce(json_extract({body}, '$.kind'),'prove')",
        f"'verdict', json_extract({body}, '$.verdict')",
        f"'run_id', {prefix}run_id",
        f"'run_attempt', {prefix}attempt",
        f"'check_id', json_extract({body}, '$.check_id')",
        f"'head_sha', json_extract({body}, '$.head_sha')",
    ]
    if manifest:
        fields.append(f"'has_manifest', coalesce(json_type({body}, '$.manifest') != 'null', 0)")
    return "json_object(" + ", ".join(fields) + ")"


def accepts_gzip(value):
    for item in value.split(","):
        coding, _, params = item.strip().lower().partition(";")
        if coding.strip() == "gzip":
            return not params or bool(re.fullmatch(r"\s*q\s*=\s*(?:1(?:\.0{0,3})?|0\.\d{0,2}[1-9]\d{0,2})\s*", params))
    return False


@lru_cache(maxsize=12)
def catalogue_gzip(body):
    return gzip.compress(body, compresslevel=9, mtime=0)


def desk_claim_counts(cache, desk):
    now_mono = time.monotonic()
    cached = cache.claim_counts.get(desk)
    if cached and cached[0] > now_mono:
        cache.claim_counts_hits += 1
        return cached[1]
    stale = cached[1] if cached is not None else cache.claim_counts_stale.get(desk)
    # Only cold readers of the same desk need to wait behind this query.
    lock = cache.claim_lock(desk)
    if not lock.acquire(blocking=stale is None):
        cache.claim_counts_hits += 1
        return stale
    try:
        cached2 = cache.claim_counts.get(desk)
        if cached2 and cached2[0] > time.monotonic():
            cache.claim_counts_hits += 1
            return cached2[1]
        cache.claim_counts_misses += 1
        return desk_claim_counts_refresh(cache, desk)
    finally:
        lock.release()


def _verified_refutations(gaps):
    return {
        gid for gid, g in gaps.items()
        if isinstance(g.get("refutation"), dict) and g["refutation"].get("status") == "verified"
    }


def desk_resolved_fast(cache, target_desk):
    now_mono = time.monotonic()
    cached = cache.resolved_cache.get(target_desk)
    if cached and cached[0] > now_mono:
        return cached[1]
    with cache.refresh_lock:
        start_gen = cache.gen.get(target_desk, 0)
    refuted = None
    if not target_desk.db_path.exists():
        resolved = set()
    else:
        with target_desk.transaction() as conn:
            # Both cross-desk passes need refutations. Populate both caches from
            # the same read instead of opening another transaction on every desk.
            if hasattr(target_desk, "resolution_sets"):
                resolved, refuted = target_desk.resolution_sets(conn)
            else:
                resolved = target_desk.resolved_gaps(conn)
    if refuted is not None:
        refuted.update(_verified_refutations(target_desk.gaps))
    with cache.refresh_lock:
        if cache.gen.get(target_desk, 0) == start_gen:
            expires = time.monotonic() + RESOLVED_CACHE_TTL
            cache.resolved_cache[target_desk] = (expires, resolved)
            if refuted is not None:
                cache.refuted_cache[target_desk] = (expires, refuted)
    return resolved


def desk_refuted_fast(cache, target_desk):
    now_mono = time.monotonic()
    cached = cache.refuted_cache.get(target_desk)
    if cached and cached[0] > now_mono:
        return cached[1]
    with cache.refresh_lock:
        start_gen = cache.gen.get(target_desk, 0)
    refuted = _verified_refutations(target_desk.gaps)
    if target_desk.db_path.exists():
        with target_desk.transaction() as conn:
            refuted |= set(reductions.refutations(conn).keys())
    with cache.refresh_lock:
        if cache.gen.get(target_desk, 0) == start_gen:
            cache.refuted_cache[target_desk] = (time.monotonic() + RESOLVED_CACHE_TTL, refuted)
    return refuted


def bind_dependencies(cache, desks, desk):
    """Bind the desk to a single published catalogue and its cache."""
    desk.external_resolved_fn = external_resolved_for(cache, desks, desk)
    desk.prefetch_resolved_fn = external_resolved_for(cache, desks, desk, prefetch=True)
    desk.external_refuted_fn = external_refuted_for(cache, desks, desk)
    desk.global_graph_fn = lambda: global_graph_snapshot(cache, desks)


def _prefetch_resolved(cache, target_desk):
    """Only callers that have not opened a local transaction may wait for a peer."""
    with cache.refresh_lock:
        cached = cache.resolved_cache.get(target_desk)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        key = (target_desk, cache.gen.get(target_desk, 0))
        pending = cache.resolution_reads.get(key)
        if pending is None:
            cache.resolution_reads[key] = Event()
    if pending is not None:
        # Recheck once through the normal path. Repeated failures must not
        # serialize all waiting requests behind successive retries.
        pending.wait()
        return desk_resolved_fast(cache, target_desk)
    try:
        return desk_resolved_fast(cache, target_desk)
    finally:
        with cache.refresh_lock:
            ready = cache.resolution_reads.pop(key)
        ready.set()


def external_resolved_for(cache, desks, current_desk, *, prefetch=False):
    resolve = _prefetch_resolved if prefetch else desk_resolved_fast

    def _fetch():
        acc = set()
        for other in desks.values():
            if other is not current_desk:
                acc |= resolve(cache, other)
        return acc
    return _fetch


def external_refuted_for(cache, desks, current_desk):
    def _fetch():
        acc = set()
        for other in desks.values():
            if other is not current_desk:
                acc |= desk_refuted_fast(cache, other)
        return acc
    return _fetch


def _add_dependent(index, parent, gid):
    # Each task is visited once. All edges from this task (including cut
    # inputs) are consecutive within each bucket, even with many consumers.
    bucket = index.setdefault(parent, [])
    if not bucket or bucket[-1] != gid:
        bucket.append(gid)


def global_graph_snapshot(cache, desks):
    """Aggregate cross-desk tasks (static overlay + hydrated dynamic tasks) and reverse dependents in memory."""
    now_mono = time.monotonic()
    with cache.graph_lock:
        cached = cache.global_graph
        if cached and cached[0] > now_mono:
            return cached[1], cached[2]

        # This pass is linear and memory-only. Keeping publication under
        # graph_lock means an in-flight build cannot undo an invalidation.
        global_gaps = {}
        for desk in desks.values():
            global_gaps.update(desk.gaps)
        global_dependents = reductions.DependencyIndex(global_gaps)
        cache.global_graph = (time.monotonic() + GLOBAL_GRAPH_TTL, global_gaps, global_dependents)
    return global_gaps, global_dependents


def desk_routes(slug, lang, *, desks, gaps, problems, goldbach_catalogue, approved_routes=None):
    """Read route membership from the catalogue used by the claim service."""
    live_gaps = desks[slug].gaps
    groups = {}
    if slug != "goldbach":
        routes = [
            (
                stage.get("route_id") or stage.get("route_source") or f"stage-{i+1}",
                *stage[lang],
                {task["id"]: task[lang] for task in stage["tasks"] if task["id"] in live_gaps},
                [],
            )
            for i, stage in enumerate(problems[slug]["roadmap"])
        ]
        titles = {rid: title for rid, title, _, _, _ in routes}
    else:
        for gid, gap in live_gaps.items():
            groups.setdefault(gap.get("track"), {})[gid] = gap["plain_statement"][lang]
        tracks = goldbach_catalogue.get("tracks", [])
        titles = {t["id"]: t["title"][lang] for t in tracks}
        routes = [
            (
                t["id"],
                titles[t["id"]],
                t["description"][lang],
                groups.get(t["id"], {}),
                [(key, titles[key]) for key in (t.get("feeds") or ()) if key in titles],
            )
            for t in tracks
        ]
    if approved_routes:
        existing_ids = {rid for rid, _, _, _, _ in routes}
        title_key = "title_zh" if lang == "zh" else "title_en"
        desc_key = "description_zh" if lang == "zh" else "description_en"
        pending_routes = []
        for rt in approved_routes:
            if rt.get("status", "approved") != "approved":
                continue
            rid = str(rt.get("id") or "").strip()
            if not rid or rid in existing_ids:
                continue
            rt_title = rt.get(title_key) or rt.get("title_en") or rt.get("title_zh") or rid
            rt_desc = rt.get(desc_key) or rt.get("description_en") or rt.get("description_zh") or ""
            titles[rid] = rt_title
            pending_routes.append((rid, rt_title, rt_desc, rt.get("feeds") or ()))
            existing_ids.add(rid)
        if slug != "goldbach" and pending_routes:
            groups = {rid: {} for rid, *_ in pending_routes}
            for gid, gap in live_gaps.items():
                if (rid := gap.get("track")) in groups:
                    groups[rid][gid] = gap["plain_statement"][lang]
        for rid, rt_title, rt_desc, raw_feeds in pending_routes:
            rt_tasks = groups.get(rid, {})
            rt_feeds = [
                (key, titles[key])
                for key in dict.fromkeys(raw_feeds)
                if isinstance(key, str) and key in titles and key != rid
            ]
            routes.append((rid, rt_title, rt_desc, rt_tasks, rt_feeds))
    listed = {task for _, _, _, tasks, _ in routes for task in tasks}
    remaining = {key: gap["plain_statement"][lang] for key, gap in live_gaps.items() if key not in listed}
    if remaining:
        routes.append((
            "unclassified",
            "未分路线的命题" if lang == "zh" else "Unassigned tasks",
            "",
            remaining,
            [],
        ))
    return routes


def goldbach_tracks(app):
    """Merge static Goldbach tracks with approved dynamic routes and acyclic live task-projected feeds."""
    static_tracks = app.GOLDBACH_CATALOGUE.get("tracks", [])
    ordered_ids = []
    tracks_by_id = {}
    for track in static_tracks:
        if not isinstance(track, dict) or not isinstance(track.get("id"), str):
            continue
        tid = track["id"]
        if tid in tracks_by_id:
            continue
        ordered_ids.append(tid)
        tracks_by_id[tid] = {
            "id": tid,
            "title": dict(track.get("title") or {"zh": tid, "en": tid}),
            "description": dict(track.get("description") or {"zh": "", "en": ""}),
            "feeds": list(dict.fromkeys(f for f in (track.get("feeds") or ()) if isinstance(f, str))),
        }

    has_dynamic = False
    cp = getattr(app, "CONTROL_PLANE", None)
    if cp is not None:
        try:
            approved = cp.store.list_routes(desk="goldbach", status="approved")
        except Exception:
            approved = []
        for rt in approved:
            rid = str(rt.get("id") or "").strip()
            if not rid:
                continue
            raw_feeds = [f for f in (rt.get("feeds") or ()) if isinstance(f, str) and f.strip()]
            if rid not in tracks_by_id:
                ordered_ids.append(rid)
                tracks_by_id[rid] = {
                    "id": rid,
                    "title": {
                        "zh": rt.get("title_zh") or rt.get("title_en") or rid,
                        "en": rt.get("title_en") or rt.get("title_zh") or rid,
                    },
                    "description": {
                        "zh": rt.get("description_zh") or rt.get("description_en") or "",
                        "en": rt.get("description_en") or rt.get("description_zh") or "",
                    },
                    "feeds": list(dict.fromkeys(raw_feeds)),
                }
                has_dynamic = True
            else:
                existing_feeds = tracks_by_id[rid]["feeds"]
                for f in raw_feeds:
                    if f not in existing_feeds:
                        existing_feeds.append(f)
                        has_dynamic = True

    # Enforce strict DAG acyclicity across all feeds so research-map.mjs dist() can never throw.
    feed_adj = {tid: set() for tid in ordered_ids}
    clean_feeds = {tid: [] for tid in ordered_ids}
    for tid in ordered_ids:
        for target in tracks_by_id[tid]["feeds"]:
            if target not in tracks_by_id or target == tid or target in feed_adj[tid]:
                continue
            if not _reaches(target, tid, feed_adj):
                feed_adj[tid].add(target)
                clean_feeds[tid].append(target)

    # Project acyclic track feeds induced by live Goldbach task dependencies (including dynamic/moved tasks).
    goldbach_desk = getattr(app, "DESK", None)
    live_gaps = getattr(goldbach_desk, "gaps", None) or {}
    for gap in live_gaps.values():
        consumer_track = gap.get("track")
        if consumer_track not in tracks_by_id:
            continue
        for dep_id in gap.get("depends_on") or ():
            dep = live_gaps.get(dep_id)
            if not dep:
                continue
            provider_track = dep.get("track")
            if (
                not provider_track
                or provider_track == consumer_track
                or provider_track not in tracks_by_id
                or consumer_track in feed_adj[provider_track]
            ):
                continue
            if not _reaches(consumer_track, provider_track, feed_adj):
                feed_adj[provider_track].add(consumer_track)
                clean_feeds[provider_track].append(consumer_track)
                has_dynamic = True

    merged = [
        {**tracks_by_id[tid], "feeds": clean_feeds[tid]}
        for tid in ordered_ids
    ]
    if not has_dynamic:
        return merged, app.RELEASE_SHA
    digest = hashlib.sha256(
        json.dumps(merged, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    # Direct server.py runs have no snapshot revision.
    prefix = app.RELEASE_SHA[:12] if app.RELEASE_SHA else "local"
    return merged, f"{prefix}-{digest}"


def build_task_routes(desks, gaps, problems, goldbach_catalogue):
    return {
        task: key
        for slug in desks
        for key, _, _, tasks, _ in desk_routes(
            slug,
            "en",
            desks=desks,
            gaps=gaps,
            problems=problems,
            goldbach_catalogue=goldbach_catalogue,
        )
        for task in tasks
    }


def research_status(app, desk, *, compact=False, board=False, index=False, cache=None):
    cache = app.BOARD_CACHE if cache is None else cache
    with cache.refresh_lock:
        start_gen = cache.gen.get(desk, 0)
        verdict_gen = cache.verdict_gen.get(desk, 0)
    db = desk.db_path
    results = []
    latest = {}
    attempts = 0
    extra = {}
    gaps = []
    hidden = ()
    if db.exists():
        # Cross-desk reads use the same connection pool as the primary desk.
        # Finish them before opening our snapshot, including on a one-slot pool.
        options = {}
        if hasattr(desk, "prefetch_external_state"):
            options["external_state"] = desk.prefetch_external_state()
        hard_flags = {}
        rating_summaries = {}
        cp = getattr(app, "CONTROL_PLANE", None)
        if cp is not None and hasattr(cp.store, "active_hard_flags_for_desk"):
            try:
                hard_flags = cp.store.active_hard_flags_for_desk(desk.slug)
            except Exception:
                hard_flags = {}
        if cp is not None and hasattr(cp.store, "task_rating_summaries_for_desk"):
            try:
                rating_summaries = cp.store.task_rating_summaries_for_desk(desk.slug)
            except Exception:
                rating_summaries = {}
        merged = getattr(desk, "three_db_lifecycle", None) is not None
        reader = desk.transaction() if merged else closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True))
        with reader as conn:
            if not merged:
                conn.execute("BEGIN")
            if desk is app.DESKS.get("quadratic-primes"):
                extra["lpf_record"] = exponent_record(desk, conn)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
                hidden = conn.hidden_task_ids() if hasattr(conn, "hidden_task_ids") else ()
                cache_key = None
                cached_verdicts = None
                if board and index:
                    sig = conn.execute("SELECT COUNT(*), MAX(run_id), MAX(attempt) FROM verdicts").fetchone()
                    with cache.verdict_lock:
                        cache_key = (desk, verdict_gen, sig[0], sig[1], sig[2], frozenset(hidden))
                        entry = cache.verdict_cache.get(desk)
                        if entry and entry[0] == cache_key:
                            cached_verdicts = entry[1]
                if cached_verdicts is not None:
                    results, latest, attempts = cached_verdicts
                else:
                    scoped_index = index and hasattr(conn, "indexed_verdicts")
                    if not (board and scoped_index):
                        source, params = public_verdicts(conn, hidden)
                        projection = verdict_summary() if board else "body"
                        results = [json.loads(body) for (body,) in conn.execute(
                            f"SELECT {projection} FROM {source} ORDER BY run_id DESC, attempt DESC LIMIT ?",
                            (*params, 1 if board else 12),
                        )]
                    if scoped_index:
                        rows = conn.indexed_verdicts(hidden)
                    else:
                        payload = "json_remove(CAST(v.body AS TEXT), '$.manifest')" if compact else "v.body"
                        if index:
                            payload = verdict_summary("v.")
                        rows = conn.execute(f"""
                            WITH runs AS (
                                SELECT run_id, attempt,
                                       json_extract(CAST(body AS TEXT), '$.lemma_id') AS lemma,
                                       json_extract(CAST(body AS TEXT), '$.verdict') AS verdict,
                                       coalesce(json_extract(CAST(body AS TEXT), '$.kind'),'prove') AS kind
                                FROM {source}
                            ), ranked AS (
                                SELECT run_id, attempt, lemma,
                                       ROW_NUMBER() OVER (
                                           PARTITION BY lemma ORDER BY run_id DESC, attempt DESC
                                       ) AS position,
                                       MAX(verdict = 'ACCEPTED' AND kind = 'prove') OVER (PARTITION BY lemma) AS proved,
                                       COUNT(*) OVER (PARTITION BY lemma) AS attempts
                                FROM runs
                            )
                            SELECT lemma, {payload}, proved, attempts FROM ranked
                            JOIN verdicts AS v USING (run_id, attempt) WHERE position = 1
                        """, params)
                    for lemma, body, proved, count in rows:
                        latest[lemma] = (json.loads(body), bool(proved))
                        attempts += count
                    if board and scoped_index and latest:
                        # The newest visible run is also the newest for its lemma.
                        # The scoped index takes both numeric keys from the SQL row.
                        newest = max((item for item, _ in latest.values()),
                                     key=lambda item: (item["run_id"], item["run_attempt"]))
                        results = [deepcopy(newest)]
                    if not board:
                        desk.annotate_verdicts(results, conn)
                    if not index:
                        desk.annotate_verdicts([result for result, _ in latest.values()], conn)
                    if cache_key is not None:
                        with cache.verdict_lock:
                            if cache.verdict_gen.get(desk, 0) == verdict_gen:
                                cache.verdict_cache[desk] = (cache_key, (results, latest, attempts))

            pool_cursor = conn.cursor()
            pool_cursor.row_factory = sqlite3.Row
            pool_fields = ("points", "opener_handle", "opened_at", "closes_at", "finalized_at")
            pools = {
                (row["target"], row["version"]): {key: row[key] for key in pool_fields}
                for row in pool_cursor.execute("SELECT * FROM public_reward_pools")
            }
            # research_gaps yields fresh dictionaries. Enrich them in place so a
            # refresh never holds a second set of rows alongside the old snapshot.
            gaps = list(desk.research_gaps(conn, **options))
            cp_proved = set()
            if merged:
                raw_conn = getattr(conn, "_db", None)
                if raw_conn is not None:
                    cp_proved = {
                        r[0]
                        for r in raw_conn.execute(
                            "SELECT id FROM main.tasks WHERE desk = ? AND status = 'proved'",
                            (desk.slug,),
                        )
                    }
            refuted_ids = {
                g["id"] for g in gaps
                if isinstance(g.get("refutation"), dict) and g["refutation"].get("status") == "verified"
            }
            settled = {key for key, (_, proved) in latest.items() if proved}
            settled.update(cp_proved)
            settled.update(
                g["id"] for g in gaps
                if g.get("assembly") or g["id"] in refuted_ids
            )
            resolved = desk.resolution_group(settled)
            with cache.refresh_lock:
                if cache.gen.get(desk, 0) == start_gen:
                    ttl = time.monotonic() + RESOLVED_CACHE_TTL
                    cache.resolved_cache[desk] = (ttl, resolved)
                    cache.refuted_cache[desk] = (ttl, refuted_ids)
            now = int(time.time())
            openings = getattr(desk, "openings", None)
            if isinstance(openings, dict):
                missing_targets = [
                    desk.refutation_targets.get(g["id"], g["id"])
                    for g in gaps
                    if g["id"] not in resolved
                    and not g.get("refutation")
                    and g.get("claims_closed_reason") not in RETIRED_CLOSE_REASONS
                    and desk.refutation_targets.get(g["id"], g["id"]) not in openings
                ]
                if missing_targets:
                    try:
                        for row_gap, row_opened in conn.execute("SELECT gap, opened_at FROM goldbach_task_openings"):
                            openings.setdefault(row_gap, row_opened)
                    except sqlite3.Error:
                        pass
            for gap in gaps:
                key = gap["id"]
                result, proved = latest.get(key, (None, False))
                proved = proved or bool(gap.get("assembly")) or (key in cp_proved)
                target = desk.refutation_targets.get(key, key)
                pool = pools.get((target, desk.statement_hashes.get(target) or reductions.digest(gap["statement"])))
                if pool:
                    gap["reward_pool"] = pool
                if key in resolved:
                    gap.update(takes_cuts=False, cut_reason="settled")
                retired = gap.get("claims_closed_reason") in RETIRED_CLOSE_REASONS
                points = None if key in resolved or gap.get("refutation") or retired else desk.points(key, now, conn)
                if pool and pool["closes_at"] and now < pool["closes_at"]:
                    points = pool["points"]
                hf = hard_flags.get(key)
                if hf is not None and (key in resolved or bool(gap.get("refutation"))):
                    if hf.get("status") == "approved":
                        hf = {
                            **hf,
                            "label": "曾标为超难题（已攻克）",
                            "label_en": "Previously Flagged Ultra-Hard (Solved)",
                        }
                    else:
                        hf = None
                gap.update({
                    "latest": result,
                    "proved": proved,
                    "points": points,
                    "resolved": key in resolved,
                    "route_id": app.TASK_ROUTE.get(gap.get("route_parent", key), "unclassified"),
                    "hard_flag": hf,
                    "rating_summary": rating_summaries.get(key),
                })
    desk_status = desk.public_status()
    if hidden:
        private_ids = frozenset(hidden)
        if board and desk is app.DESK:
            gaps = _public_board_rows(gaps, private_ids)
        desk_status["activities"] = [row for row in desk_status["activities"] if row.get("lemma_id") not in private_ids]
        desk_status["assignments"] = {k: v for k, v in desk_status["assignments"].items() if k not in private_ids}
    accepted = sum(gap["proved"] for gap in gaps)
    rankings = desk_status["rankings"]
    agent_rankings = desk_status["agent_rankings"]
    _store_rankings_snapshot(cache, desk, (rankings, agent_rankings), start_gen)
    if board:
        leaders = rankings["all_time"][:RANKINGS_PAGE_SIZE]
        rows = attach_zhihu_profiles(app.ZHIHU, leaders + rankings["hour"][:RANKINGS_PAGE_SIZE])
        desk_status = {
            **desk_status,
            "rankings": {
                **rankings,
                "all_time": rows[:len(leaders)],
                "hour": rows[len(leaders):],
                "all_time_total": len(rankings["all_time"]),
                "hour_total": len(rankings["hour"]),
            },
            "agent_rankings": {
                "providers": agent_rankings["providers"][:RANKINGS_PAGE_SIZE],
                "models": agent_rankings["models"][:RANKINGS_PAGE_SIZE],
                "harnesses": agent_rankings["harnesses"][:RANKINGS_PAGE_SIZE],
                "totals": {
                    key: len(agent_rankings[key])
                    for key in ("providers", "models", "harnesses")
                },
            },
        }
    else:
        leaders = rankings["all_time"]
        rows = attach_zhihu_profiles(app.ZHIHU, leaders + rankings["hour"])
        desk_status = {
            **desk_status,
            "rankings": {
                **rankings,
                "all_time": rows[:len(leaders)],
                "hour": rows[len(leaders):],
            },
        }
    tracks_extra = {}
    tracks_for_rating = None
    if desk is app.DESK:
        merged_tracks, tracks_rev = goldbach_tracks(app)
        tracks_for_rating = merged_tracks
        tracks_extra = {"tracks": merged_tracks, "tracks_revision": tracks_rev}
    battle_ratings.attach_desk_battle_ratings(gaps, desk_slug=desk.slug, tracks=tracks_for_rating)
    return {
        **extra,
        "catalogue_revision": app.RELEASE_SHA,
        "gaps": gaps,
        **tracks_extra,
        "results": results,
        "desk": desk_status,
        "counts": {
            "published": len(gaps),
            "accepted": accepted,
            "open": sum(
                not g["resolved"]
                and g.get("refutation", {}).get("status") != "verified"
                and g.get("claims_closed_reason") not in RETIRED_CLOSE_REASONS
                for g in gaps
            ),
            "attempts": attempts,
        },
    }


def _public_board_rows(gaps, hidden):
    """Keep hidden IDs out of the public index and its edges, including cross-desk references."""
    visible = []
    for gap in gaps:
        if gap["id"] in hidden:
            continue
        if gap.get("route_parent") in hidden:
            gap = gap.copy()
            del gap["route_parent"]
        parents = gap.get("depends_on") or ()
        if any(p in hidden for p in parents):
            gap = dict(gap, depends_on=[p for p in parents if p not in hidden])
        visible.append(gap)
    return visible


def task_index(gap, *, delta):
    row = {key: gap[key] for key in ("id", "proved", "points", "resolved")}
    latest = gap.get("latest")
    row["latest"] = None
    if latest:
        link = {"run_id": latest["run_id"]}
        check_id = latest.get("check_id")
        if type(check_id) is int and 0 < check_id < 2**53:
            link["check_id"] = check_id
        elif latest.get("head_sha"):
            link["head_sha"] = latest["head_sha"]
        row["latest"] = link
    row["claims_closed"] = bool(gap.get("claims_closed"))
    refutation = gap.get("refutation")
    row["refutation"] = {"status": refutation["status"]} if refutation else None
    if "hard_flag" in gap:
        row["hard_flag"] = gap["hard_flag"]
    if not delta or gap.get("route_parent"):
        row.update((key, gap[key]) for key in BOARD_TASK_FIELDS if key in gap)
    return row


def task_detail(desk, gap_id):
    with desk.transaction() as conn:
        gap = next(desk.research_gaps(conn, gap_id), None)
        if gap is None:
            return None
        now = int(time.time())
        resolved = desk.gap_is_resolved(conn, gap_id) or bool(gap.get("assembly"))
        if resolved:
            gap.update(takes_cuts=False, cut_reason="settled")
        retired = gap.get("claims_closed_reason") in RETIRED_CLOSE_REASONS
        points = None if resolved or gap.get("refutation") or retired else desk.points(gap_id, now, conn)
        summary = desk.claim_summary_for(conn, gap_id, now)
        detail = {
            **{key: gap[key] for key in TASK_DETAIL_FIELDS if key in gap},
            "points": points,
            "resolved": resolved,
            "reported_users": reported_users(desk.display_counts(now, gap_id), gap),
            **summary,
            **desk.pool_summary(conn, gap),
        }
        if "battle_rating" not in detail:
            detail["battle_rating"] = battle_ratings.rate_task(
                {**gap, "resolved": resolved},
                desk_slug=desk.slug,
            )
        extra_proofs = desk.additional_proofs_for(conn, gap_id)
        if extra_proofs:
            detail["additional_proofs"] = extra_proofs
        return detail


def _format_available_task(gap, points, active, pending, reported, *, full_statement=False):
    row = {
        **{
            key: gap[key]
            for key in AVAILABLE_TASK_FIELDS
            if key in gap and gap[key] != [] and gap[key] is not None
        },
        "points": points,
        **({"reward_pool": gap["reward_pool"]} if "reward_pool" in gap else {}),
        "reported_users": reported,
        "active_claims": active,
        "pending_verifications": pending,
        "readiness": gap.get("readiness", "ready"),
        "blocking_count": gap.get("blocking_count", 0),
    }
    imports = gap.get("imports")
    if imports:
        row["imports_count"] = len(imports)
    stmt = gap.get("statement", "")
    if stmt:
        row["statement_chars"] = len(stmt)
        row["statement_preview"] = stmt if len(stmt) <= 300 else stmt[:299].rstrip() + "…"
        if full_statement:
            row["statement"] = stmt
    return row


def available_tasks(desk, limit, offset=0, *, ready_only=False, include_challenges=False, full_statement=False):
    with desk.transaction() as conn:
        now = int(time.time())
        resolved = desk.resolved_gaps(conn) | reductions.inactive_tasks(conn, desk.gaps)
        assignments = desk.claim_counts(conn, now)
        available = [
            gap for gap in desk.research_gaps(conn)
            if gap["id"] not in resolved
            and not gap.get("claims_closed")
            and not gap.get("refutation")
            and (include_challenges or not gap.get("challenge_only"))
            and (not ready_only or gap.get("readiness", "ready") == "ready")
            and (gap["id"] not in assignments or gap.get("parallel") is True)
        ]
        scores = {gap["id"]: desk.points(gap["id"], now, conn) for gap in available}
    counts = desk.display_counts(now)
    rep = {gap["id"]: reported_users(counts, gap) for gap in available}
    available.sort(key=lambda gap: (
        int(gap.get("readiness", "ready") in {"awaiting_premises", "blocked_refuted"}),
        sum(assignments.get(gap["id"], (0, 0))) + rep[gap["id"]],
        READINESS_ORDER.get(gap.get("readiness", "ready"), 0),
        -gap.get("near_assembly_score", 0),
        -gap.get("blocking_count", 0),
        -(scores[gap["id"]] or 0),
        gap["id"],
    ))
    tasks = [
        _format_available_task(
            gap,
            scores[gap["id"]],
            assignments.get(gap["id"], (0, 0))[0],
            assignments.get(gap["id"], (0, 0))[1],
            rep[gap["id"]],
            full_statement=full_statement,
        )
        for gap in available[offset:offset + limit]
    ]
    return {"problem": desk.slug, "available": len(available), "tasks": tasks}


def search_task_details(desk, query, lang, scope):
    with desk.transaction() as conn:
        catalogue = reductions.catalogue(conn, desk.gaps)
    return {
        "ids": [
            gap["id"] for gap in catalogue.values()
            if query in gap.get("brief", {}).get(lang, "").lower()
            or (scope == "all" and query in gap["statement"].lower())
        ]
    }


def _awaiting_inputs(gap):
    return gap.get("readiness", "ready") in {"awaiting_premises", "blocked_refuted"}


def _listing_points(gap):
    return gap.get("reward_pool", {}).get("points") or gap.get("points")


def _listing_priority(gap):
    return (
        _awaiting_inputs(gap),
        READINESS_ORDER.get(gap.get("readiness", "ready"), 0),
        -gap.get("near_assembly_score", 0),
        -gap.get("blocking_count", 0),
        -(_listing_points(gap) or 0),
        gap["id"],
    )


def _listing_candidates(gaps):
    # Sorting is shared by list requests only. Detail and overview reads do
    # not need to pay for this work in the global snapshot build slot.
    candidates, timed_ids = [], set()
    for gap in gaps:
        if gap.get("reward_pool", {}).get("closes_at") is not None:
            timed_ids.add(gap["id"])
        elif not claimable(gap, ()):
            continue
        candidates.append(gap)
    candidates.sort(key=_listing_priority)
    regular = [gap for gap in candidates if not gap.get("challenge_only")]
    return candidates, regular, timed_ids


def snapshot_meta(data):
    gaps = data["gaps"]
    by_id = {}
    dependents = {}
    resolved_ids = set()
    for gap in gaps:
        gid = gap["id"]
        by_id[gid] = gap
        for parent in gap.get("depends_on", ()):
            _add_dependent(dependents, parent, gid)
        for cut in gap.get("cuts", ()):
            if cut.get("status") in {"live", "completed"}:
                for child in cut.get("children", ()):
                    _add_dependent(dependents, child, gid)
        for sr in gap.get("static_reductions", ()):
            if isinstance(sr, dict):
                for inp in sr.get("inputs", ()):
                    _add_dependent(dependents, inp, gid)
        if gap["resolved"]:
            resolved_ids.add(gid)
    return {
        "by_id": by_id,
        "dependents": dependents,
        "resolved_ids": resolved_ids,
        "accepted": data["counts"]["accepted"],
        "published": data["counts"]["published"],
    }


def _snapshot_view(meta, key, build, *args):
    """Compute an in-memory view once per snapshot, outside all desk and DB locks."""
    if key not in meta:
        with meta.setdefault("view_lock", Lock()):
            if key not in meta:
                meta[key] = build(*args)
    return meta[key]


def _build_snapshot(app, desk, *, background=False, stale_fallback=None, cache=None):
    """Build once under the desk lock, then publish against the generation actually read."""
    cache = app.BOARD_CACHE if cache is None else cache
    queued = time.monotonic()
    use_timeout = (
        not background
        and stale_fallback is not None
        and hasattr(cache.status_build, "acquire")
        and getattr(cache, "foreground_slot_wait_s", None) is not None
    )
    acquired = False
    if use_timeout:
        acquired = cache.status_build.acquire(timeout=cache.foreground_slot_wait_s)
        if not acquired:
            now = time.monotonic()
            waited_ms = round((now - queued) * 1000)
            with cache.refresh_lock:
                cache.snapshot_hits += 1
                cache.snapshot_stale_hits += 1
                cache.snapshot_slot_ms += waited_ms
                cache.snapshot_foreground_slot_ms += waited_ms
                # Extend overdue stale fallback by a brief grace window (still expired <= now)
                # so queued foreground readers behind desk_lock immediately hit _cached_snapshot
                # rather than serially waiting foreground_slot_wait_s each and starving background_build.
                entry = cache.snapshots.get(desk)
                if entry is not None and entry[1] is stale_fallback[0] and now - entry[0] > SNAPSHOT_STALE_MAX:
                    grace_expiry = min(now - 0.001, now - SNAPSHOT_STALE_MAX + 5.0)
                    cache.snapshots[desk] = (grace_expiry, entry[1], entry[2])
            if getattr(app, "BOARD_CACHE", cache) is cache:
                trigger_background_refresh(app, desk)
            return stale_fallback

    @contextmanager
    def _release_acquired():
        try:
            yield
        finally:
            cache.status_build.release()

    with (_release_acquired() if acquired else cache.status_build):
        started = time.monotonic()
        slot_ms = round((started - queued) * 1000)
        # Events arriving while another desk owns the slot precede our read.
        # They must not force our complete, up-to-date build to be repeated.
        with cache.refresh_lock:
            gen = cache.gen.get(desk, 0)
            verdict_gen = cache.verdict_gen.get(desk, 0)
        try:
            try:
                data = app.research_status(desk, compact=True, board=True, index=True, cache=cache)
            except TypeError:
                data = app.research_status(desk, compact=True, board=True, index=True)
            meta = snapshot_meta(data)
        finally:
            finished = time.monotonic()
            duration = max(0.0, finished - started)
            build_ms = round(duration * 1000)
            with cache.refresh_lock:
                cache.snapshot_slot_ms += slot_ms
                cache.snapshot_build_ms += build_ms
                cache.snapshot_builds += 1
                if not background:
                    cache.snapshot_foreground_slot_ms += slot_ms
                    cache.snapshot_foreground_build_ms += build_ms
                    cache.snapshot_foreground_builds += 1
                cache.last_build_duration_s[desk] = duration
                cache.last_refresh_finished[desk] = finished

    if getattr(app, "BOARD_CACHE", cache) is not cache:
        return data, meta

    with cache.refresh_lock:
        now = time.monotonic()
        if cache.gen.get(desk, 0) == gen:
            ttl = _snapshot_ttl_seconds()
            cache.snapshots[desk] = (now + ttl, data, meta)
            return data, meta
        # A hard verdict invalidation must never resurrect a pre-verdict
        # snapshot. Keep newer fresh entries if another source installed one.
        existing = cache.snapshots.get(desk)
        if (existing is None and cache.verdict_gen.get(desk, 0) != verdict_gen
                or existing is not None and existing[0] > now):
            return data, meta
        # Readers can use our partial catch-up while a new build is queued,
        # even when soft invalidations arrive faster than we can rebuild.
        cache.snapshots[desk] = (now - 0.001, data, meta)
    if getattr(app, "BOARD_CACHE", cache) is cache:
        trigger_background_refresh(app, desk)
    return data, meta


def rebuild_snapshot(app, desk, *, if_stale=False, background=False, cache=None):
    cache = app.BOARD_CACHE if cache is None else cache
    queued = time.monotonic()
    with cache.desk_lock(desk):
        with cache.refresh_lock:
            if not background:
                cache.snapshot_lock_ms += round((time.monotonic() - queued) * 1000)
            if if_stale:
                # A reader may already have rebuilt while another thread waited.
                entry = cache.snapshots.get(desk)
                if entry and entry[0] > time.monotonic():
                    cache.snapshot_refresh_skips += 1
                    return entry[1], entry[2]
        return _build_snapshot(app, desk, background=background, cache=cache)


def _refresh_cooldown_delay(cache, desk):
    with cache.refresh_lock:
        last_done = cache.last_refresh_finished.get(desk, 0.0)
        last_dur = cache.last_build_duration_s.get(desk, 0.0)
    if last_done <= 0.0:
        return 0.0
    min_gap = max(0.0, float(cache.refresh_coalesce_s))
    max_gap = max(min_gap, float(cache.refresh_coalesce_max_s))
    target_gap = max(min_gap, min(max_gap, last_dur * SNAPSHOT_REFRESH_BUILD_MULT))
    if target_gap <= 0.0:
        return 0.0
    return max(0.0, target_gap - (time.monotonic() - last_done))


def trigger_background_refresh(app, desk):
    cache = app.BOARD_CACHE
    with cache.refresh_lock:
        if desk in cache.refreshing:
            return
        cache.refreshing.add(desk)

    def refresh():
        try:
            for _ in range(2):
                if getattr(app, "BOARD_CACHE", cache) is not cache:
                    break
                with cache.refresh_lock:
                    entry = cache.snapshots.get(desk)
                    if entry and entry[0] > time.monotonic():
                        cache.snapshot_refresh_skips += 1
                        break
                delay = _refresh_cooldown_delay(cache, desk)
                if delay > 0.0:
                    with cache.refresh_lock:
                        cache.snapshot_refresh_coalesced += 1
                    time.sleep(delay)
                    if getattr(app, "BOARD_CACHE", cache) is not cache:
                        break
                    with cache.refresh_lock:
                        entry = cache.snapshots.get(desk)
                        if entry and entry[0] > time.monotonic():
                            cache.snapshot_refresh_skips += 1
                            break
                queued = time.monotonic()
                with cache.background_build:
                    if getattr(app, "BOARD_CACHE", cache) is not cache:
                        break
                    with cache.refresh_lock:
                        cache.snapshot_background_wait_ms += round((time.monotonic() - queued) * 1000)
                        entry = cache.snapshots.get(desk)
                        if entry and entry[0] > time.monotonic():
                            cache.snapshot_refresh_skips += 1
                            break
                        start_gen = cache.gen.get(desk, 0)
                    rebuild_snapshot(app, desk, if_stale=True, background=True, cache=cache)
                with cache.refresh_lock:
                    if cache.gen.get(desk, 0) == start_gen:
                        break
        except sqlite3.Error:
            pass
        finally:
            with cache.refresh_lock:
                cache.refreshing.discard(desk)

    slug = getattr(desk, "slug", "desk")
    try:
        Thread(target=refresh, name=f"snapshot-{slug}", daemon=True).start()
    except RuntimeError:
        # Prewarming is best effort. Leave the next reader free to retry.
        with cache.refresh_lock:
            cache.refreshing.discard(desk)
    except BaseException:
        with cache.refresh_lock:
            cache.refreshing.discard(desk)
        raise


def _cached_snapshot(app, desk, now, *, queued=None, cache=None):
    cache = app.BOARD_CACHE if cache is None else cache
    with cache.refresh_lock:
        if queued is not None:
            cache.snapshot_lock_ms += round((now - queued) * 1000)
        entry = cache.snapshots.get(desk)
        if not entry or now - entry[0] > SNAPSHOT_STALE_MAX:
            if queued is not None:
                cache.snapshot_misses += 1
            return None
        expires, data, meta = entry
        cache.snapshot_hits += 1
        if queued is not None:
            cache.snapshot_recheck_hits += 1
        if expires <= now:
            cache.snapshot_stale_hits += 1
    if expires <= now and getattr(app, "BOARD_CACHE", cache) is cache:
        trigger_background_refresh(app, desk)
    return data, meta


def board_snapshot_bundle(app, desk):
    cache = app.BOARD_CACHE
    cached = _cached_snapshot(app, desk, time.monotonic(), cache=cache)
    if cached:
        return cached
    queued = time.monotonic()
    with cache.desk_lock(desk):
        # Reuse a soft-expired result too, so queued readers do not all rebuild.
        cached = _cached_snapshot(app, desk, time.monotonic(), queued=queued, cache=cache)
        if cached:
            return cached
        with cache.refresh_lock:
            entry = cache.snapshots.get(desk)
            stale_fallback = (entry[1], entry[2]) if entry is not None else None
        return _build_snapshot(app, desk, stale_fallback=stale_fallback, cache=cache)


def desk_has_task(cache, desk, gap_id):
    """Fast task existence check so unknown GET /api/task probes return 404 without holding detail_slots."""
    gaps = getattr(desk, "gaps", None)
    if isinstance(gaps, dict) and gap_id in gaps:
        return True
    cached = cache.snapshots.get(desk) if cache is not None else None
    if cached and gap_id in cached[2]["by_id"]:
        return True
    if not isinstance(gaps, dict):
        return True
    tx = getattr(desk, "transaction", None)
    if not callable(tx):
        return True
    db_path = getattr(desk, "db_path", None)
    if db_path is not None and not db_path.exists():
        return False
    with tx() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cut_tasks'"
        ).fetchone():
            return False
        return conn.execute("SELECT 1 FROM cut_tasks WHERE id=? LIMIT 1", (gap_id,)).fetchone() is not None


def board_snapshot(app, desk):
    return board_snapshot_bundle(app, desk)[0]


def warm_desks(
    app,
    *,
    sync_budget_s=PREWARM_SYNC_BUDGET_S,
    sync_max_desks=PREWARM_SYNC_MAX_DESKS,
    background=True,
    stop_event=None,
    yield_s=PREWARM_YIELD_S,
):
    """Warm primary and hottest desks within a bounded sync budget, then prewarm the rest in background."""
    cache = app.BOARD_CACHE
    started = time.monotonic()
    primary = getattr(app, "DESK", None)
    if primary is not None:
        board_snapshot(app, primary)

    desks = getattr(app, "DESKS", None) or {}
    if not isinstance(desks, dict) or not desks:
        return None

    hidden = set()
    cp = getattr(app, "CONTROL_PLANE", None)
    store = getattr(cp, "store", None) if cp is not None else None
    hidden_fn = getattr(store, "hidden_desk_slugs", None)
    if callable(hidden_fn):
        try:
            hidden = set(hidden_fn() or ())
        except Exception:
            hidden = set()

    candidates = [
        (slug, desk)
        for slug, desk in desks.items()
        if desk is not primary and slug not in hidden
    ]
    candidates.sort(key=lambda item: (-len(getattr(item[1], "gaps", None) or ()), item[0]))

    sync_limit = max(0, int(sync_max_desks) - (1 if primary is not None else 0))
    remaining = []
    warmed_sync = 0
    for _slug, desk in candidates:
        if (
            warmed_sync < sync_limit
            and (stop_event is None or not stop_event.is_set())
            and (time.monotonic() - started) < sync_budget_s
        ):
            with cache.refresh_lock:
                already_warm = desk in cache.snapshots
            if not already_warm:
                try:
                    board_snapshot(app, desk)
                except Exception:
                    pass
            warmed_sync += 1
        else:
            remaining.append(desk)

    if stop_event is None or not stop_event.is_set():
        try:
            global_graph_snapshot(cache, desks)
        except Exception:
            pass

    if not background or not remaining or (stop_event is not None and stop_event.is_set()):
        return None

    def _warm_rest():
        for desk in remaining:
            if stop_event is not None:
                if yield_s > 0.0:
                    if stop_event.wait(yield_s):
                        return
                elif stop_event.is_set():
                    return
            elif yield_s > 0.0:
                time.sleep(yield_s)
            if getattr(app, "BOARD_CACHE", cache) is not cache:
                return
            with cache.refresh_lock:
                entry = cache.snapshots.get(desk)
                if entry and entry[0] > time.monotonic():
                    continue
            try:
                with cache.background_build:
                    if stop_event is not None and stop_event.is_set():
                        return
                    if getattr(app, "BOARD_CACHE", cache) is not cache:
                        return
                    with cache.refresh_lock:
                        entry = cache.snapshots.get(desk)
                        if entry and entry[0] > time.monotonic():
                            continue
                    rebuild_snapshot(app, desk, if_stale=True, background=True, cache=cache)
            except Exception:
                continue

    thread = Thread(target=_warm_rest, name="board-prewarm", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        return None
    return thread


def _listing_page(available, blocked, load, offset, limit):
    end = offset + limit
    if not blocked and not load:
        return available[offset:end]
    if offset >= len(available) - len(blocked):
        return []
    # Unloaded tasks precede busy ones within each readiness group. Before
    # the awaiting-inputs boundary, at most one row per blocked or busy ID
    # can be skipped, so this prefix suffices for the complete requested page.
    stop = end + len(blocked) + len(load)
    if stop <= len(available) and not _awaiting_inputs(available[stop - 1]):
        rows = [g for g in available[:stop] if g["id"] not in blocked and not load.get(g["id"])]
    else:
        rows = [g for g in available if g["id"] not in blocked] if blocked else available
        if load:
            # Preserve snapshot order for equal loads without mutating the shared list.
            rows = sorted(rows, key=lambda g: (_awaiting_inputs(g), load.get(g["id"], 0)))
    return rows[offset:end]


def available_tasks_cached(
    app, desk, limit, offset=0, *, ready_only=False, include_challenges=False, full_statement=False
):
    data, meta = board_snapshot_bundle(app, desk)
    candidates, regular, timed_ids = _snapshot_view(meta, "listing", _listing_candidates, data["gaps"])
    assignments = desk_claim_counts(app.BOARD_CACHE, desk)
    # Only reward deadlines and live assignments can change eligibility
    # between reads of the same immutable snapshot.
    blocked = {
        gid for gid in assignments.keys() | timed_ids
        if (gap := meta["by_id"].get(gid)) and not claimable(gap, assignments)
    }
    available = candidates if include_challenges else regular
    if ready_only:
        available = _snapshot_view(
            meta, ("listing_ready", include_challenges),
            lambda: [g for g in available if g.get("readiness", "ready") == "ready"],
        )
    counts = desk.display_counts(int(time.time()))
    # Check the exact statement hash only for tasks with a current heartbeat.
    # A lease against a former statement must not influence this task's rank.
    reported = {}
    load = {gid: active + pending for gid, (active, pending) in assignments.items() if gid not in blocked}
    for gid in {key for key, _ in counts}:
        gap = meta["by_id"].get(gid)
        if gap and (n := reported_users(counts, gap)):
            reported[gid] = n
            load[gid] = load.get(gid, 0) + n
    if blocked:
        # A lease for a solved or filtered task must not reduce this view's
        # total. Only the static membership is shared between requests.
        ids = _snapshot_view(meta, ("listing_ids", include_challenges, ready_only),
                             lambda: {g["id"] for g in available})
        blocked.intersection_update(ids)
    tasks = [
        _format_available_task(
            gap,
            _listing_points(gap),
            assignments.get(gap["id"], (0, 0))[0],
            assignments.get(gap["id"], (0, 0))[1],
            reported.get(gap["id"], 0),
            full_statement=full_statement,
        )
        for gap in _listing_page(available, blocked, load, offset, limit)
    ]
    return {"problem": desk.slug, "available": len(available) - len(blocked), "tasks": tasks}


def _snapshot_ttl_seconds():
    jitter = max(0.0, min(0.5, float(SNAPSHOT_TTL_JITTER)))
    if jitter <= 0.0:
        return float(SNAPSHOT_TTL)
    return float(SNAPSHOT_TTL) * (1.0 + random.uniform(0.0, jitter))


def _cold_owner_index(app, owner):
    """Lightweight gap view for a cold foreign three-DB desk without blocking in foreground."""
    cache = getattr(app, "BOARD_CACHE", None)
    now = time.monotonic()
    resolved = set()
    refuted = set()
    if cache is not None:
        with cache.refresh_lock:
            res_entry = cache.resolved_cache.get(owner)
            if res_entry is not None and res_entry[0] > now:
                resolved = res_entry[1]
            ref_entry = cache.refuted_cache.get(owner)
            if ref_entry is not None and ref_entry[0] > now:
                refuted = ref_entry[1]
    out = {}
    for gid, raw in owner.gaps.items():
        if not isinstance(raw, dict):
            continue
        is_ref = gid in refuted or (
            isinstance(raw.get("refutation"), dict) and raw["refutation"].get("status") == "verified"
        )
        is_res = gid in resolved or bool(raw.get("resolved")) or bool(raw.get("proved")) or is_ref
        is_proved = bool(raw.get("proved")) or (is_res and not is_ref)
        entry = {
            "plain_statement": raw.get("plain_statement", {}),
            "proved": is_proved,
            "resolved": is_res,
            "refutation": {"status": "verified"} if is_ref else raw.get("refutation"),
        }
        if "route_id" in raw:
            entry["route_id"] = raw["route_id"]
        elif hasattr(app, "TASK_ROUTE"):
            entry["route_id"] = app.TASK_ROUTE.get(raw.get("route_parent", gid), "unclassified")
        out[gid] = entry
    return out


def _dependency_nodes(app, target_ids, desk, by_id):
    # Keep one snapshot per owner for the whole response. Repeated links to
    # the same desk should neither recheck its cache nor mix its generations.
    indexes = {desk: by_id}
    nodes = {}
    cache = getattr(app, "BOARD_CACHE", None)
    for gid in target_ids:
        owner = desk if gid in by_id else app.gap_desk(gid)
        if owner is not None and owner not in indexes:
            cached = _cached_snapshot(app, owner, time.monotonic(), cache=cache) if cache is not None else None
            if cached is not None:
                indexes[owner] = cached[1]["by_id"]
            elif (
                getattr(owner, "three_db_lifecycle", None) is not None
                and isinstance(getattr(owner, "gaps", None), dict)
            ):
                indexes[owner] = _cold_owner_index(app, owner)
                if cache is not None and getattr(app, "BOARD_CACHE", cache) is cache:
                    trigger_background_refresh(app, owner)
            else:
                _, meta = board_snapshot_bundle(app, owner)
                indexes[owner] = meta["by_id"]
        gap = indexes[owner].get(gid) if owner is not None else None
        ref = gap.get("refutation") if gap else None
        nodes[gid] = {
            "id": gid,
            "problem": owner.slug if owner is not None else None,
            "plain_statement": gap.get("plain_statement", {}) if gap else {},
            "proved": bool(gap and gap.get("proved")),
            "resolved": bool(gap and gap.get("resolved")),
            "refuted": isinstance(ref, dict) and ref.get("status") == "verified",
        }
        if gap is not None:
            nodes[gid]["route_id"] = gap.get("route_id")
    return nodes


def task_detail_cached(app, desk, gap_id):
    data, meta = board_snapshot_bundle(app, desk)
    gap = meta["by_id"].get(gap_id)
    if gap is None and gap_id in desk.gaps:
        # A newly published ID can be live before the background refresh finishes.
        # Only its detail reader needs to wait. Recheck freshness under desk_lock.
        data, meta = rebuild_snapshot(app, desk, if_stale=True)
        gap = meta["by_id"].get(gap_id)
    if gap is None:
        return None
    with desk.transaction() as conn:
        now = int(time.time())
        summary = desk.claim_summary_for(conn, gap_id, now)
        retired = gap.get("claims_closed_reason") in RETIRED_CLOSE_REASONS
        points = None if gap["resolved"] or gap.get("refutation") or retired else desk.points(gap_id, now, conn)
        pool = gap.get("reward_pool")
        if pool and pool.get("closes_at") and now < pool["closes_at"]:
            points = pool["points"]
        extra_proofs = desk.additional_proofs_for(conn, gap_id)
        summary.update(desk.pool_summary(conn, gap))
    _, global_dependents = global_graph_snapshot(app.BOARD_CACHE, app.DESKS)
    dependents = list(dict.fromkeys([
        *meta["dependents"].get(gap_id, ()),
        *global_dependents.get(gap_id, ()),
    ]))
    detail = {
        **board_task(app.DESK, desk, data, gap, desk.display_counts(now, gap_id)),
        **{key: gap[key] for key in TASK_DETAIL_FIELDS if key in gap},
        "points": points,
        **summary,
        "dependents": dependents,
    }
    by_id = meta["by_id"]
    related_ids = list(dict.fromkeys([
        *gap.get("depends_on", ()),
        *dependents,
        *(
            item
            for red in gap.get("static_reductions", ())
            for item in (
                *red.get("inputs", ()),
                *([] if red.get("bridge_verified") else [red.get("bridge")]),
            )
            if item
        ),
    ]))
    if related_ids:
        detail["dependency_nodes"] = _dependency_nodes(app, related_ids, desk, by_id)
    live_children = {
        child for cut in gap.get("cuts", ()) if cut["status"] == "live"
        for child in cut["children"]
    }
    if live_children:
        detail["cut_inputs"] = {
            child: {
                "proved": by_id[child]["proved"],
                "plain_statement": by_id[child].get("plain_statement", {}),
            }
            for child in sorted(live_children & by_id.keys())
        }
    if extra_proofs:
        detail["additional_proofs"] = extra_proofs
    return detail


def program_key(gap):
    return gap["route_id"] if gap["route_id"] != "unclassified" else gap.get("track") or gap.get("program") or "unclassified"


def map_route(primary_desk, desk, gap):
    if desk is not primary_desk:
        return "program-" + program_key(gap)
    return gap.get("track") or ("__goal" if gap["id"] == ENDPOINT else "__core")


def claimable(gap, assignments):
    if gap.get("claims_closed"):
        return False
    cutoff = gap.get("reward_pool", {}).get("closes_at")
    if cutoff is not None:
        return int(time.time()) < cutoff
    return not (gap.get("proved") or gap.get("resolved") or gap.get("refutation")) and (
        gap["id"] not in assignments or gap.get("parallel") is True
    )


def task_state(gap, assignments):
    if gap.get("refutation"):
        return "refuted" if gap["refutation"]["status"] == "verified" else "progress"
    if gap["proved"] or gap["resolved"]:
        return "verified"
    if gap.get("claims_closed"):
        return "closed"
    if gap["id"] in assignments:
        return "progress"
    return "target" if gap.get("role") == "target" else "available"


def _matching_meta(cache, desk, data):
    """Share derived values only with this exact public snapshot, including stale reads."""
    entry = cache.snapshots.get(desk) if cache is not None else None
    return entry[2] if entry is not None and entry[1] is data else {}


def _overview_counts(primary_desk, desk, data):
    assignments = data["desk"]["assignments"]
    routes = defaultdict(lambda: defaultdict(Counter))
    programs, panels = defaultdict(Counter), defaultdict(Counter)
    available, deadlines = 0, []
    for gap in data["gaps"]:
        active = assignments.get(gap["id"])
        state = task_state(gap, assignments)
        key = program_key(gap)
        group = key if desk is not primary_desk else gap.get("program") or "unclassified"
        metrics = routes[map_route(primary_desk, desk, gap)][group]
        metrics[state] += 1
        metrics["total"] += 1
        if not (gap.get("proved") or gap.get("resolved") or gap.get("refutation")):
            metrics["open"] += 1
            if gap.get("role") == "target":
                metrics["open_target"] += 1
        program = programs[key]
        program["total"] += 1
        program["verified"] += int(gap["proved"])
        program["active"] += int(bool(active))
        panel = panels[gap["route_id"]]
        if gap["proved"]:
            panel["proved"] += 1
        elif active:
            panel[active] += 1
        deadline = gap.get("reward_pool", {}).get("closes_at")
        if deadline is not None and not gap.get("claims_closed"):
            deadlines.append(deadline)
        elif claimable(gap, assignments):
            available += 1
    return routes, programs, panels, available, deadlines


def board_overview(primary_desk, desk, data, lang=None, known_tracks=None, *, cache=None, atlas=None):
    meta = _matching_meta(cache, desk, data)
    key = ("overview", desk is primary_desk)
    routes, programs, panels, available, deadlines = _snapshot_view(
        meta, key, _overview_counts, primary_desk, desk, data,
    )
    if deadlines:
        now = int(time.time())
        available += sum(now < deadline for deadline in deadlines)
    overview = {
        **{k: v for k, v in data.items() if k not in {"gaps", "desk"}},
        "desk": {k: v for k, v in data["desk"].items() if k != "assignments"},
        "route_counts": {k: {group: counts.copy() for group, counts in route.items()} for k, route in routes.items()},
        "program_counts": {k: counts.copy() for k, counts in programs.items()},
        "panel_counts": {k: counts.copy() for k, counts in panels.items()},
        "available": available,
    }
    if atlas is not None and desk is primary_desk:
        receipt = atlas.descriptor(desk, data)
        if receipt is not None:
            name, descriptor = receipt
            overview[name] = descriptor
    if lang:
        overview["desk"].pop("leaderboard", None)
        tracks_token = data.get("tracks_revision") or data.get("catalogue_revision")
        if known_tracks and known_tracks == tracks_token:
            overview.pop("tracks", None)
        elif "tracks" in overview:
            overview["tracks"] = [
                {**track, **{key: {lang: track[key][lang]} for key in ("title", "description")}}
                for track in overview["tracks"]
            ]
    return overview


def _catalogue_flags(gap):
    refutation = gap.get("refutation")
    return {
        "proved": gap["proved"],
        "resolved": gap["resolved"],
        "refuted": isinstance(refutation, dict) and refutation.get("status") == "verified",
        "claims_closed": bool(gap.get("claims_closed")),
    }


def _catalogue_manifest(desk, data):
    manifest = [(g["id"], g["id"] not in desk.gaps, reductions.digest(g["statement"])) for g in data["gaps"]]
    token = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
    # Verdicts belong to the board snapshot and can change without changing the manifest.
    indexes = {"proved": [], "resolved": [], "refuted": [], "claims_closed": []}
    for i, gap in enumerate(data["gaps"]):
        for field, value in _catalogue_flags(gap).items():
            if value:
                indexes[field].append(i)
    return manifest, token, indexes


def catalogue_status(desk, data, query, *, cache=None, for_json=False):
    progress = {
        "catalogue_revision": data["catalogue_revision"],
        "desk": {"assignments": data["desk"]["assignments"]},
    }
    meta = _matching_meta(cache, desk, data)
    # A soft-expired board can coexist with a freshly hydrated desk. Membership
    # in desk.gaps determines the live generated flag, independent of the hash.
    manifest, token, indexes = _snapshot_view(meta, "catalogue", _catalogue_manifest, desk, data)
    if any((gid not in desk.gaps) != generated for gid, generated, _ in manifest):
        manifest, token, indexes = meta["catalogue"] = _catalogue_manifest(desk, data)
    if query.get("view") != "compact":
        progress["gaps"] = [
            {"id": gid, **_catalogue_flags(gap), "generated": generated, "statement_sha256": sha}
            for gap, (gid, generated, sha) in zip(data["gaps"], manifest)
        ]
        return progress
    # Index positions are valid only for this exact ordered manifest, including generated cuts.
    progress["manifest_sha256"] = token
    # The HTTP serializer only reads these rows. Keep independent, mutable lists
    # for callers that work with the Python payload directly.
    for field, positions in indexes.items():
        progress[field] = positions if for_json else positions.copy()
    if query.get("known_manifest") != token:
        progress["manifest"] = manifest if for_json else [list(row) for row in manifest]
    return progress


def reported_users(counts, gap):
    if not counts:
        return 0
    return counts.get((gap["id"], reductions.digest(gap.get("statement", ""))), 0)


def board_task(primary_desk, desk, data, gap, counts=None):
    return {
        **task_index(gap, delta=False),
        "map_route": map_route(primary_desk, desk, gap),
        "reported_users": reported_users(counts if counts is not None else {}, gap),
        "assignment": data["desk"]["assignments"].get(gap["id"]),
    }


def _route_depths(graph):
    """Postorder DFS with the same cycle cut as depth(parent, seen), without recursion."""
    depths = {}
    for root in graph:
        if root in depths:
            continue
        active = {root}
        stack = [(root, iter(graph[root]))]
        while stack:
            key, parents = stack[-1]
            for parent in parents:
                if parent in graph and parent not in depths and parent not in active:
                    active.add(parent)
                    stack.append((parent, iter(graph[parent])))
                    break
            else:
                # A parent still on the stack is a back edge of depth zero.
                depths[key] = max(
                    (1 + depths.get(parent, 0) for parent in graph[key] if parent in graph),
                    default=0,
                )
                active.remove(key)
                stack.pop()
    return depths


def _reachable(graph, focus):
    seen, pending = {focus}, [focus]
    while pending:
        for gid in graph.get(pending.pop(), ()):
            if gid not in seen:
                seen.add(gid)
                pending.append(gid)
    return seen


def _page_routes(primary_desk, desk, gaps):
    routes = defaultdict(list)
    for gap in gaps:
        routes[map_route(primary_desk, desk, gap)].append(gap)
    return routes


def _ranked_route(source):
    graph = {gap["id"]: gap.get("depends_on", ()) for gap in source}
    depths = _route_depths(graph)
    rank = {"target": 2, "conditional": 1}
    ordered = sorted(source, key=lambda g: (-rank.get(g.get("role"), 0), -depths[g["id"]], g["id"]))
    has_edges = any(parent in graph for parents in graph.values() for parent in parents)
    return ordered, graph, has_edges


def task_page(primary_desk, desk, data, query, *, cache=None):
    source = data["gaps"]
    assignments = data["desk"]["assignments"]
    lang = query.get("lang", "en")
    route = query.get("route")
    panel = query.get("panel")
    program = query.get("program")
    q = query.get("q", "").strip().lower()
    state = query.get("state", "all")
    rarity = query.get("rarity", "all").strip().upper()
    focus = query.get("focus")
    limit = int(query.get("limit", "24"))
    page = int(query.get("page", "1"))
    if route:
        meta = _matching_meta(cache, desk, data)
        primary = desk is primary_desk
        routes = _snapshot_view(meta, ("route_groups", primary), _page_routes, primary_desk, desk, source)
        source = routes.get(route, ())
    if panel:
        source = [gap for gap in source if gap["route_id"] == panel]
    if program:
        source = [gap for gap in source if program_key(gap) == program]
    graph, has_edges = {}, False
    if route and source:
        # A panel or program changes the graph itself. Only share the ordering
        # of complete, known routes, before applying live filters and paging.
        if panel or program:
            source, graph, has_edges = _ranked_route(source)
        else:
            source, graph, has_edges = _snapshot_view(meta, ("route_rank", primary, route), _ranked_route, source)
    if state == "chain":
        children = {}
        for key, parents in graph.items():
            for parent in parents:
                _add_dependent(children, parent, key)
        related = _reachable(graph, focus) | _reachable(children, focus)
        source = [gap for gap in source if gap["id"] in related]
    elif state != "all":
        def keep(gap):
            if state == "available":
                return claimable(gap, assignments)
            if state == "progress":
                return gap["id"] in assignments
            if state == "proved":
                return gap["proved"]
            if state == "target" and gap.get("role") != "target":
                return False
            return not gap["proved"] and (not route or not (gap.get("resolved") or gap.get("refutation")))

        source = [gap for gap in source if keep(gap)]
    if rarity and rarity != "ALL":
        source = [gap for gap in source if (gap.get("battle_rating") or {}).get("rarity") == rarity]
    if q:
        source = [
            gap for gap in source
            if any(
                q in text.lower()
                for text in (
                    gap["id"],
                    gap["plain_statement"].get(lang, ""),
                    gap.get("brief", {}).get(lang, ""),
                    *(
                        ()
                        if route
                        else (
                            gap["statement"],
                            gap["plain_statement"].get("zh", ""),
                            gap["plain_statement"].get("en", ""),
                            program_key(gap),
                        )
                    ),
                )
            )
        ]
    if focus:
        page = next((i // limit + 1 for i, gap in enumerate(source) if gap["id"] == focus), page)
    total = len(source)
    page = min(page, max(1, (total + limit - 1) // limit))
    counts = desk.display_counts(int(time.time()))
    return {
        "page": page,
        "total": total,
        "has_edges": has_edges,
        "gaps": [board_task(primary_desk, desk, data, gap, counts) for gap in source[(page - 1) * limit : page * limit]],
    }


def queue_pending(app, raw_body, headers):
    if not app.DESK.signed(headers.get("X-Goldbach-Signature", ""), raw_body):
        return 401, {"error": "invalid_signature"}
    now = int(time.time())
    desks = tuple(app.DESKS.values())
    quota = max(1, QUEUE_BATCH // len(desks))
    rows = []
    for desk in desks:
        if len(rows) >= QUEUE_BATCH:
            break
        rows.extend(desk.pending(now, min(quota, QUEUE_BATCH - len(rows)))[1]["pending"])
    for desk in desks:
        if len(rows) >= QUEUE_BATCH:
            break
        rows.extend(desk.pending(now, QUEUE_BATCH - len(rows))[1]["pending"])
    return 200, {"pending": rows}
