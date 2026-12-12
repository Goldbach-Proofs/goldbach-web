"""Research board snapshots, caching, task queries, and verification queue scheduling."""

from collections import Counter
from contextlib import closing
from functools import lru_cache
import gzip
import hashlib
import json
import re
import sqlite3
from threading import BoundedSemaphore, Lock, Thread
import time

try:
    from desk import QUEUE_BATCH
    from landau import exponent_record
    import reductions
except ImportError:
    from ..desk import QUEUE_BATCH
    from ..landau import exponent_record
    from .. import reductions

from .dep_overlay import _reaches
from .share import RANKINGS_PAGE_SIZE, RANKINGS_TTL, attach_zhihu_profiles

ENDPOINT = "L-goldbach-binary-pointwise-positivity"

SNAPSHOT_TTL = 25
SNAPSHOT_STALE_MAX = 60
SNAPSHOT_REFRESH_COALESCE_S = 1.0
SNAPSHOT_REFRESH_COALESCE_MAX_S = 12.0
SNAPSHOT_REFRESH_BUILD_MULT = 3.0
CLAIM_COUNTS_TTL = 5
RESOLVED_CACHE_TTL = 5.0
GLOBAL_GRAPH_TTL = 5.0

READINESS_ORDER = {"ready": 0, "deps_incomplete": 1, "awaiting_premises": 2, "blocked_refuted": 3}
RETIRED_CLOSE_REASONS = frozenset({"cut_inactive", "superseded_by_parent"})

TASK_DETAIL_FIELDS = (
    "id", "statement", "brief", "source", "file", "imports",
    "depends_on", "unproved_deps", "readiness", "blocking_count", "reduction_progress",
    "static_reductions", "cut_imports", "cuts", "cut_origin",
    "takes_cuts", "cut_reason", "claims_closed_reason", "depth", "reductions_live", "refutation", "assembly",
    "hard_flag",
)
BOARD_TASK_FIELDS = (
    "plain_statement", "route_id", "route_parent", "track", "program", "role", "depends_on",
    "parallel", "challenge_only", "answer_review", "reward_pool", "claims_closed_reason",
    "hard_flag",
)
AVAILABLE_TASK_FIELDS = (
    "id", "answer_review", "plain_statement", "track", "role",
    "challenge_only", "takes_cuts", "cut_reason", "brief",
    "depends_on", "unproved_deps", "reduction_progress", "hard_flag",
)


class BoardCache:
    """Per-snapshot in-memory caches and concurrency gates for board and verdict reads."""

    def __init__(self):
        # Bound the memory used by concurrent full-history renders across all problem desks.
        self.detail_slots = BoundedSemaphore(16)
        # Single-process CPython shares one GIL; running two full-board builds concurrently
        # doubles wall-clock build time and starves light HTTP endpoints (/health, webhooks).
        self.status_build = BoundedSemaphore(1)
        self.snapshots = {}
        self.locks = {}
        self.gen = {}
        self.refreshing = set()
        self.refresh_lock = Lock()
        self.refresh_coalesce_s = SNAPSHOT_REFRESH_COALESCE_S
        self.refresh_coalesce_max_s = SNAPSHOT_REFRESH_COALESCE_MAX_S
        self.last_refresh_finished = {}
        self.last_build_duration_s = {}
        self.claim_counts = {}
        self.claim_counts_stale = {}
        self.claim_counts_lock = Lock()
        self.verdict_gen = {}
        self.verdict_cache = {}
        self.verdict_lock = Lock()
        self.rankings_snapshots = {}
        self.rankings_snapshots_stale = {}
        self.rankings_locks = {}
        self.rankings_refreshing = set()
        self.resolved_cache = {}
        self.refuted_cache = {}
        self.global_graph = None
        self.graph_lock = Lock()
        self.snapshot_hits = 0
        self.snapshot_misses = 0
        self.snapshot_recheck_hits = 0
        self.snapshot_refresh_skips = 0
        self.snapshot_refresh_coalesced = 0
        self.snapshot_lock_ms = 0
        self.snapshot_slot_ms = 0
        self.snapshot_build_ms = 0
        self.snapshot_builds = 0
        self.claim_counts_hits = 0
        self.claim_counts_misses = 0

    def cache_stats(self):
        return {
            "snapshot_hits": self.snapshot_hits,
            "snapshot_misses": self.snapshot_misses,
            "snapshot_recheck_hits": self.snapshot_recheck_hits,
            "snapshot_refresh_skips": self.snapshot_refresh_skips,
            "snapshot_refresh_coalesced": self.snapshot_refresh_coalesced,
            "snapshot_lock_ms": self.snapshot_lock_ms,
            "snapshot_slot_ms": self.snapshot_slot_ms,
            "snapshot_build_ms": self.snapshot_build_ms,
            "snapshot_builds": self.snapshot_builds,
            "claim_counts_hits": self.claim_counts_hits,
            "claim_counts_misses": self.claim_counts_misses,
        }

    def desk_lock(self, desk):
        with self.refresh_lock:
            lock = self.locks.get(desk)
            if lock is None:
                lock = Lock()
                self.locks[desk] = lock
            return lock

    def rankings_lock(self, desk):
        with self.refresh_lock:
            lock = self.rankings_locks.get(desk)
            if lock is None:
                lock = Lock()
                self.rankings_locks[desk] = lock
            return lock

    def _soft_expire_locked(self, scope):
        """Keep the old snapshot for stale-while-revalidate, but mark it as already expired."""
        entry = self.snapshots.get(scope)
        if entry is not None:
            expires, data, meta = entry
            # Repeated updates must not extend the stale window or revive an old snapshot.
            expired = min(expires, time.monotonic() - 0.001)
            self.snapshots[scope] = (expired, data, meta)

    def invalidate(self, desk, *, verdicts=False, desks=None, soft=False):
        self.resolved_cache.pop(desk, None)
        self.refuted_cache.pop(desk, None)
        with self.graph_lock:
            self.global_graph = None
        with self.refresh_lock:
            if verdicts and desks:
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
                    self.verdict_cache.pop(desk, None)
            rankings_entry = self.rankings_snapshots.pop(desk, None)
            if soft:
                if rankings_entry is not None:
                    self.rankings_snapshots_stale[desk] = (time.monotonic(), rankings_entry[1])
            else:
                self.rankings_snapshots_stale.pop(desk, None)
        cc_entry = self.claim_counts.pop(desk, None)
        if soft:
            if cc_entry is not None:
                self.claim_counts_stale[desk] = cc_entry[1]
        else:
            self.claim_counts_stale.pop(desk, None)

    def invalidate_claim_counts(self, desk):
        entry = self.claim_counts.pop(desk, None)
        if entry is not None:
            self.claim_counts_stale[desk] = entry[1]


def desk_claim_counts_refresh(cache, desk):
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
    cache.claim_counts[desk] = (time.monotonic() + CLAIM_COUNTS_TTL, counts)
    cache.claim_counts_stale[desk] = counts
    return counts


def public_verdicts(conn):
    """Filter before counting and pagination. Retired IDs absent from tasks stay public."""
    hidden = conn.hidden_task_ids() if hasattr(conn, "hidden_task_ids") else frozenset()
    if not hidden:
        return "verdicts", ()
    marks = ",".join("?" for _ in hidden)
    return (f"(SELECT * FROM verdicts WHERE coalesce("
            f"json_extract(CAST(body AS TEXT), '$.lemma_id') NOT IN ({marks}), 1))", tuple(hidden))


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
    # Single-flight refresh: if stale counts exist and another thread is already refreshing,
    # return stale immediately instead of piling threads behind SQLite/ControlPlane locks.
    if stale is not None:
        if not cache.claim_counts_lock.acquire(blocking=False):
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
            cache.claim_counts_lock.release()
    with cache.claim_counts_lock:
        cached2 = cache.claim_counts.get(desk)
        if cached2 and cached2[0] > time.monotonic():
            cache.claim_counts_hits += 1
            return cached2[1]
        cache.claim_counts_misses += 1
        return desk_claim_counts_refresh(cache, desk)


def desk_resolved_fast(cache, target_desk):
    now_mono = time.monotonic()
    cached = cache.resolved_cache.get(target_desk)
    if cached and cached[0] > now_mono:
        return cached[1]
    with cache.refresh_lock:
        start_gen = cache.gen.get(target_desk, 0)
    if not target_desk.db_path.exists():
        resolved = set()
    else:
        with target_desk.transaction() as conn:
            resolved = target_desk.resolved_gaps(conn)
    with cache.refresh_lock:
        if cache.gen.get(target_desk, 0) == start_gen:
            cache.resolved_cache[target_desk] = (time.monotonic() + RESOLVED_CACHE_TTL, resolved)
    return resolved


def desk_refuted_fast(cache, target_desk):
    now_mono = time.monotonic()
    cached = cache.refuted_cache.get(target_desk)
    if cached and cached[0] > now_mono:
        return cached[1]
    with cache.refresh_lock:
        start_gen = cache.gen.get(target_desk, 0)
    refuted = {
        gid for gid, g in target_desk.gaps.items()
        if isinstance(g.get("refutation"), dict) and g["refutation"].get("status") == "verified"
    }
    if target_desk.db_path.exists():
        with target_desk.transaction() as conn:
            refuted |= set(reductions.refutations(conn).keys())
    with cache.refresh_lock:
        if cache.gen.get(target_desk, 0) == start_gen:
            cache.refuted_cache[target_desk] = (time.monotonic() + RESOLVED_CACHE_TTL, refuted)
    return refuted


def external_resolved_for(cache, desks, current_desk):
    def _fetch():
        acc = set()
        for other in desks.values():
            if other is not current_desk:
                acc |= desk_resolved_fast(cache, other)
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


def global_graph_snapshot(cache, desks):
    """Aggregate cross-desk tasks (static overlay + hydrated dynamic tasks) and reverse dependents in memory."""
    now_mono = time.monotonic()
    with cache.graph_lock:
        cached = cache.global_graph
        if cached and cached[0] > now_mono:
            return cached[1], cached[2]

    global_gaps = {}
    for desk in desks.values():
        global_gaps.update(desk.gaps)

    global_dependents = {}
    for gid, gap in global_gaps.items():
        for dep in gap.get("depends_on") or ():
            bucket = global_dependents.setdefault(dep, [])
            if gid not in bucket:
                bucket.append(gid)

    with cache.graph_lock:
        cache.global_graph = (time.monotonic() + GLOBAL_GRAPH_TTL, global_gaps, global_dependents)
    return global_gaps, global_dependents


def desk_routes(slug, lang, *, desks, gaps, problems, goldbach_catalogue, approved_routes=None):
    """Read route membership from the catalogue used by the claim service."""
    live_gaps = desks[slug].gaps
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
        groups = {}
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
        for rid, rt_title, rt_desc, raw_feeds in pending_routes:
            rt_tasks = {
                gid: g["plain_statement"][lang]
                for gid, g in live_gaps.items()
                if g.get("track") == rid
            }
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
    return merged, f"{app.RELEASE_SHA[:12]}-{digest}"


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


def research_status(app, desk, *, compact=False, board=False, index=False):
    cache = app.BOARD_CACHE
    with cache.refresh_lock:
        start_gen = cache.gen.get(desk, 0)
    db = desk.db_path
    results = []
    latest = {}
    attempts = 0
    extra = {}
    gaps = []
    hidden = ()
    if db.exists():
        merged = getattr(desk, "three_db_lifecycle", None) is not None
        reader = desk.transaction() if merged else closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True))
        with reader as conn:
            if not merged:
                conn.execute("BEGIN")
            if desk is app.DESKS.get("quadratic-primes"):
                extra["lpf_record"] = exponent_record(desk, conn)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
                source, hidden = public_verdicts(conn)
                cache_key = None
                cached_verdicts = None
                if board and index:
                    sig = conn.execute("SELECT COUNT(*), MAX(run_id), MAX(attempt) FROM verdicts").fetchone()
                    with cache.verdict_lock:
                        cache_key = (desk, cache.verdict_gen.get(desk, 0), sig[0], sig[1], sig[2], frozenset(hidden))
                        entry = cache.verdict_cache.get(desk)
                        if entry and entry[0] == cache_key:
                            cached_verdicts = entry[1]
                if cached_verdicts is not None:
                    results, latest, attempts = cached_verdicts
                else:
                    projection = verdict_summary() if board else "body"
                    results = [json.loads(body) for (body,) in conn.execute(
                        f"SELECT {projection} FROM {source} ORDER BY run_id DESC, attempt DESC LIMIT ?",
                        (*hidden, 1 if board else 12),
                    )]
                    if index and hasattr(conn, "indexed_verdicts"):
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
                        """, hidden)
                    for lemma, body, proved, count in rows:
                        latest[lemma] = (json.loads(body), bool(proved))
                        attempts += count
                    if not board:
                        desk.annotate_verdicts(results, conn)
                    if not index:
                        desk.annotate_verdicts([result for result, _ in latest.values()], conn)
                    if cache_key is not None:
                        with cache.verdict_lock:
                            cache.verdict_cache[desk] = (cache_key, (results, latest, attempts))

            pool_cursor = conn.cursor()
            pool_cursor.row_factory = sqlite3.Row
            pool_fields = ("points", "opener_handle", "opened_at", "closes_at", "finalized_at")
            pools = {
                (row["target"], row["version"]): {key: row[key] for key in pool_fields}
                for row in pool_cursor.execute("SELECT * FROM public_reward_pools")
            }
            descriptors = list(desk.research_gaps(conn))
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
                g["id"] for g in descriptors
                if isinstance(g.get("refutation"), dict) and g["refutation"].get("status") == "verified"
            }
            settled = {key for key, (_, proved) in latest.items() if proved}
            settled.update(cp_proved)
            settled.update(
                g["id"] for g in descriptors
                if g.get("assembly") or g["id"] in refuted_ids
            )
            resolved = desk.resolution_group(settled)
            with cache.refresh_lock:
                if cache.gen.get(desk, 0) == start_gen:
                    ttl = time.monotonic() + RESOLVED_CACHE_TTL
                    cache.resolved_cache[desk] = (ttl, resolved)
                    cache.refuted_cache[desk] = (ttl, refuted_ids)
            now = int(time.time())
            hard_flags = {}
            cp = getattr(app, "CONTROL_PLANE", None)
            if cp is not None and hasattr(cp.store, "active_hard_flags_for_desk"):
                try:
                    hard_flags = cp.store.active_hard_flags_for_desk(desk.slug)
                except Exception:
                    hard_flags = {}
            for gap in descriptors:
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
                gaps.append({
                    **gap,
                    "latest": result,
                    "proved": proved,
                    "points": points,
                    "resolved": key in resolved,
                    "route_id": app.TASK_ROUTE.get(gap.get("route_parent", key), "unclassified"),
                    "hard_flag": hf,
                })
    accepted = sum(gap["proved"] for gap in gaps)
    desk_status = desk.public_status()
    if hidden:
        private_ids = frozenset(hidden)
        desk_status["activities"] = [row for row in desk_status["activities"] if row.get("lemma_id") not in private_ids]
        desk_status["assignments"] = {k: v for k, v in desk_status["assignments"].items() if k not in private_ids}
    rankings = desk_status["rankings"]
    agent_rankings = desk_status["agent_rankings"]
    now_m = time.monotonic()
    cache.rankings_snapshots[desk] = (now_m + RANKINGS_TTL, (rankings, agent_rankings))
    cache.rankings_snapshots_stale[desk] = (now_m, (rankings, agent_rankings))
    if board:
        all_time_rows = attach_zhihu_profiles(app.ZHIHU, rankings["all_time"][:RANKINGS_PAGE_SIZE])
        hour_rows = attach_zhihu_profiles(app.ZHIHU, rankings["hour"][:RANKINGS_PAGE_SIZE])
        desk_status = {
            **desk_status,
            "rankings": {
                **rankings,
                "all_time": all_time_rows,
                "hour": hour_rows,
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
        rows = rankings["all_time"] + rankings["hour"]
        profiles = app.ZHIHU.public_profiles(sorted({row["handle"].lower() for row in rows}))
        for row in rows:
            profile = profiles.get(row["handle"].lower())
            if profile:
                row["zhihu"] = profile
    tracks_extra = {}
    if desk is app.DESK:
        merged_tracks, tracks_rev = goldbach_tracks(app)
        tracks_extra = {"tracks": merged_tracks, "tracks_revision": tracks_rev}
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


def snapshot_meta(data):
    gaps = data["gaps"]
    by_id = {}
    dependents = {}
    available_base = []
    resolved_ids = set()
    for gap in gaps:
        gid = gap["id"]
        by_id[gid] = gap
        for parent in gap.get("depends_on", ()):
            bucket = dependents.setdefault(parent, [])
            if gid not in bucket:
                bucket.append(gid)
        for cut in gap.get("cuts", ()):
            if cut.get("status") in {"live", "completed"}:
                for child in cut.get("children", ()):
                    bucket = dependents.setdefault(child, [])
                    if gid not in bucket:
                        bucket.append(gid)
        for sr in gap.get("static_reductions", ()):
            if isinstance(sr, dict):
                for inp in sr.get("inputs", ()):
                    bucket = dependents.setdefault(inp, [])
                    if gid not in bucket:
                        bucket.append(gid)
        if gap["resolved"]:
            resolved_ids.add(gid)
        if gap.get("reward_pool", {}).get("closes_at") or (
            not gap["resolved"] and not gap.get("claims_closed") and not gap.get("refutation")
        ):
            available_base.append(gap)
    return {
        "by_id": by_id,
        "dependents": dependents,
        "available_base": available_base,
        "resolved_ids": resolved_ids,
        "accepted": data["counts"]["accepted"],
        "published": data["counts"]["published"],
    }


def _build_snapshot(app, desk):
    cache = app.BOARD_CACHE
    queued = time.monotonic()
    with cache.status_build:
        started = time.monotonic()
        cache.snapshot_slot_ms += round((started - queued) * 1000)
        try:
            data = app.research_status(desk, compact=True, board=True, index=True)
            return data, snapshot_meta(data)
        finally:
            finished = time.monotonic()
            duration = max(0.0, finished - started)
            cache.snapshot_build_ms += round(duration * 1000)
            cache.snapshot_builds += 1
            with cache.refresh_lock:
                cache.last_build_duration_s[desk] = duration
                cache.last_refresh_finished[desk] = finished


def rebuild_snapshot(app, desk, *, if_stale=False):
    cache = app.BOARD_CACHE
    with cache.desk_lock(desk):
        with cache.refresh_lock:
            # A foreground reader may already have rebuilt while the worker waited.
            entry = cache.snapshots.get(desk)
            if if_stale and entry and entry[0] > time.monotonic():
                cache.snapshot_refresh_skips += 1
                return entry[1], entry[2]
            gen = cache.gen.get(desk, 0)
            verdict_gen = cache.verdict_gen.get(desk, 0)
        data, meta = _build_snapshot(app, desk)
        stale_refreshed = False
        with cache.refresh_lock:
            now_done = time.monotonic()
            if cache.gen.get(desk, 0) == gen:
                cache.snapshots[desk] = (now_done + SNAPSHOT_TTL, data, meta)
            else:
                existing = cache.snapshots.get(desk)
                if (
                    (existing is None and cache.verdict_gen.get(desk, 0) == verdict_gen)
                    or (existing is not None and existing[0] <= now_done)
                ):
                    # gen changed during the build, so whatever is cached is already unusable
                    # (invalidate pops it or soft-expires it). Store the freshly built data as an
                    # already-expired snapshot so queued readers reuse it, and refresh async.
                    # Discarding it would freeze the board whenever invalidations arrive at least
                    # as often as a build takes. A hard (soft=False) verdict invalidation pops
                    # snapshots[desk] and bumps verdict_gen, so a pre-verdict build can never
                    # repopulate an empty slot; when a soft-expired snapshot already exists, our
                    # serialized build is strictly newer and safely advances it while staying expired.
                    cache.snapshots[desk] = (now_done - 0.001, data, meta)
                    stale_refreshed = True
        if stale_refreshed:
            trigger_background_refresh(app, desk)
        return data, meta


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
            for _ in range(3):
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
                with cache.refresh_lock:
                    start_gen = cache.gen.get(desk, 0)
                rebuild_snapshot(app, desk, if_stale=True)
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


def board_snapshot_bundle(app, desk):
    cache = app.BOARD_CACHE
    now = time.monotonic()
    cached = cache.snapshots.get(desk)
    if cached:
        expires, data, meta = cached
        if expires > now:
            cache.snapshot_hits += 1
            return data, meta
        if now - expires <= SNAPSHOT_STALE_MAX:
            cache.snapshot_hits += 1
            trigger_background_refresh(app, desk)
            return data, meta
    queued = time.monotonic()
    with cache.desk_lock(desk):
        now = time.monotonic()
        cache.snapshot_lock_ms += round((now - queued) * 1000)
        cached = cache.snapshots.get(desk)
        if cached:
            expires, data, meta = cached
            if expires > now:
                cache.snapshot_recheck_hits += 1
                cache.snapshot_hits += 1
                return data, meta
            if now - expires <= SNAPSHOT_STALE_MAX:
                # Threads queued on desk_lock must reuse a soft-expired snapshot instead of
                # all falling through to a synchronous rebuild.
                cache.snapshot_recheck_hits += 1
                cache.snapshot_hits += 1
                trigger_background_refresh(app, desk)
                return data, meta
        cache.snapshot_misses += 1
        with cache.refresh_lock:
            gen = cache.gen.get(desk, 0)
            verdict_gen = cache.verdict_gen.get(desk, 0)
        data, meta = _build_snapshot(app, desk)
        stale_refreshed = False
        with cache.refresh_lock:
            now_done = time.monotonic()
            if cache.gen.get(desk, 0) == gen:
                cache.snapshots[desk] = (now_done + SNAPSHOT_TTL, data, meta)
            else:
                existing = cache.snapshots.get(desk)
                if (
                    (existing is None and cache.verdict_gen.get(desk, 0) == verdict_gen)
                    or (existing is not None and existing[0] <= now_done)
                ):
                    # gen changed during the build, so whatever is cached is already unusable
                    # (invalidate pops it or soft-expires it). Store the freshly built data as an
                    # already-expired snapshot so queued readers reuse it, and refresh async.
                    # Discarding it would freeze the board whenever invalidations arrive at least
                    # as often as a build takes. A hard (soft=False) verdict invalidation pops
                    # snapshots[desk] and bumps verdict_gen, so a pre-verdict build can never
                    # repopulate an empty slot; when a soft-expired snapshot already exists, our
                    # serialized build is strictly newer and safely advances it while staying expired.
                    cache.snapshots[desk] = (now_done - 0.001, data, meta)
                    stale_refreshed = True
        if stale_refreshed:
            trigger_background_refresh(app, desk)
        return data, meta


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


def available_tasks_cached(
    app, desk, limit, offset=0, *, ready_only=False, include_challenges=False, full_statement=False
):
    _, meta = board_snapshot_bundle(app, desk)
    assignments = desk_claim_counts(app.BOARD_CACHE, desk)
    available = [
        gap for gap in meta["available_base"]
        if claimable(gap, assignments)
        and (include_challenges or not gap.get("challenge_only"))
        and (not ready_only or gap.get("readiness", "ready") == "ready")
    ]
    counts = desk.display_counts(int(time.time()))
    rep = {gap["id"]: reported_users(counts, gap) for gap in available}
    available.sort(key=lambda gap: (
        int(gap.get("readiness", "ready") in {"awaiting_premises", "blocked_refuted"}),
        sum(assignments.get(gap["id"], (0, 0))) + rep[gap["id"]],
        READINESS_ORDER.get(gap.get("readiness", "ready"), 0),
        -gap.get("near_assembly_score", 0),
        -gap.get("blocking_count", 0),
        -((gap.get("reward_pool", {}).get("points") or gap["points"]) or 0),
        gap["id"],
    ))
    tasks = [
        _format_available_task(
            gap,
            gap.get("reward_pool", {}).get("points") or gap["points"],
            assignments.get(gap["id"], (0, 0))[0],
            assignments.get(gap["id"], (0, 0))[1],
            rep[gap["id"]],
            full_statement=full_statement,
        )
        for gap in available[offset:offset + limit]
    ]
    return {"problem": desk.slug, "available": len(available), "tasks": tasks}


def _resolve_dependency_node(app, target_id, current_desk, local_by_id):
    if target_id in local_by_id:
        g = local_by_id[target_id]
        ref = g.get("refutation")
        return {
            "id": target_id,
            "problem": current_desk.slug,
            "plain_statement": g.get("plain_statement", {}),
            "proved": bool(g.get("proved")),
            "resolved": bool(g.get("resolved")),
            "refuted": bool(isinstance(ref, dict) and ref.get("status") == "verified"),
            "route_id": g.get("route_id"),
        }
    owner = app.gap_desk(target_id)
    if owner is None:
        return {"id": target_id, "problem": None, "plain_statement": {}, "proved": False, "resolved": False, "refuted": False}
    _, owner_meta = board_snapshot_bundle(app, owner)
    g = owner_meta["by_id"].get(target_id)
    if g is None:
        return {"id": target_id, "problem": owner.slug, "plain_statement": {}, "proved": False, "resolved": False, "refuted": False}
    ref = g.get("refutation")
    return {
        "id": target_id,
        "problem": owner.slug,
        "plain_statement": g.get("plain_statement", {}),
        "proved": bool(g.get("proved")),
        "resolved": bool(g.get("resolved")),
        "refuted": bool(isinstance(ref, dict) and ref.get("status") == "verified"),
        "route_id": g.get("route_id"),
    }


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
        detail["dependency_nodes"] = {
            rid: _resolve_dependency_node(app, rid, desk, by_id)
            for rid in related_ids
        }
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
    return not any(gap.get(k) for k in ("proved", "resolved", "refutation")) and (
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


def board_overview(primary_desk, desk, data, lang=None, known_tracks=None):
    assignments = data["desk"]["assignments"]
    routes, programs, panels = {}, {}, {}
    for gap in data["gaps"]:
        active = assignments.get(gap["id"])
        state = task_state(gap, assignments)
        route = routes.setdefault(map_route(primary_desk, desk, gap), {})
        group = program_key(gap) if desk is not primary_desk else gap.get("program") or "unclassified"
        metrics = route.setdefault(group, Counter())
        metrics.update((state, "total"))
        if not any(gap.get(k) for k in ("proved", "resolved", "refutation")):
            metrics["open"] += 1
            if gap.get("role") == "target":
                metrics["open_target"] += 1
        program = programs.setdefault(program_key(gap), Counter())
        program["total"] += 1
        program["verified"] += int(gap["proved"])
        program["active"] += int(bool(active))
        panel = panels.setdefault(gap["route_id"], Counter())
        if gap["proved"]:
            panel["proved"] += 1
        elif active:
            panel[active] += 1
    overview = {
        **{k: v for k, v in data.items() if k not in {"gaps", "desk"}},
        "desk": {k: v for k, v in data["desk"].items() if k != "assignments"},
        "route_counts": routes,
        "program_counts": programs,
        "panel_counts": panels,
        "available": sum(claimable(g, assignments) for g in data["gaps"]),
    }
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


def catalogue_status(desk, data, query):
    progress = {
        "catalogue_revision": data["catalogue_revision"],
        "desk": {"assignments": data["desk"]["assignments"]},
    }
    gaps = [
        {
            "id": g["id"],
            "proved": g["proved"],
            "generated": g["id"] not in desk.gaps,
            "statement_sha256": reductions.digest(g["statement"]),
        }
        for g in data["gaps"]
    ]
    if query.get("view") != "compact":
        return {**progress, "gaps": gaps}
    # Index positions are valid only for this exact ordered manifest, including generated cuts.
    manifest = [[g["id"], g["generated"], g["statement_sha256"]] for g in gaps]
    token = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
    progress.update(manifest_sha256=token, proved=[i for i, gap in enumerate(gaps) if gap["proved"]])
    if query.get("known_manifest") != token:
        progress["manifest"] = manifest
    return progress


def reported_users(counts, gap):
    return counts.get((gap["id"], reductions.digest(gap.get("statement", ""))), 0)


def board_task(primary_desk, desk, data, gap, counts=None):
    return {
        **task_index(gap, delta=False),
        "map_route": map_route(primary_desk, desk, gap),
        "reported_users": reported_users(counts if counts is not None else {}, gap),
        "assignment": data["desk"]["assignments"].get(gap["id"]),
    }


def task_page(primary_desk, desk, data, query):
    source = data["gaps"]
    assignments = data["desk"]["assignments"]
    lang = query.get("lang", "en")
    route = query.get("route")
    panel = query.get("panel")
    program = query.get("program")
    q = query.get("q", "").strip().lower()
    state = query.get("state", "all")
    focus = query.get("focus")
    limit = int(query.get("limit", "24"))
    page = int(query.get("page", "1"))
    if route:
        source = [gap for gap in source if map_route(primary_desk, desk, gap) == route]
    if panel:
        source = [gap for gap in source if gap["route_id"] == panel]
    if program:
        source = [gap for gap in source if program_key(gap) == program]
    # Order the full route before slicing, so graph depth does not change between pages.
    graph = {gap["id"]: gap.get("depends_on", []) for gap in source} if route else {}
    if graph:
        depths = {}

        def depth(key, seen):
            if key in seen or key not in graph:
                return 0
            if key not in depths:
                depths[key] = max(
                    (1 + depth(parent, seen | {key}) for parent in graph[key] if parent in graph),
                    default=0,
                )
            return depths[key]

        rank = {"target": 2, "conditional": 1}
        source = sorted(source, key=lambda g: (-rank.get(g.get("role"), 0), -depth(g["id"], set()), g["id"]))
    if state == "chain":
        related = {focus}
        while True:
            extra = {parent for key in related for parent in graph.get(key, ()) if parent in graph}
            if extra <= related:
                break
            related.update(extra)
        descendants = {focus}
        while True:
            extra = {key for key, deps in graph.items() if descendants.intersection(deps)}
            if extra <= descendants:
                break
            descendants.update(extra)
        source = [gap for gap in source if gap["id"] in related | descendants]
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
        "has_edges": any(parent in graph for parents in graph.values() for parent in parents),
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
