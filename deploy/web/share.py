"""Rankings snapshots, Zhihu profile enrichment, and contributor share-card payloads."""

from collections import OrderedDict
from functools import lru_cache
from html import unescape
from pathlib import Path
import re
import sqlite3
from threading import Lock, Thread
import time

if __package__ and __package__.startswith("deploy."):
    from .. import qr, reductions
    from . import battle_ratings
else:
    import qr
    import reductions
    from web import battle_ratings

RANKINGS_PAGE_SIZE = 12
RANKINGS_TTL = 20
RANKINGS_STALE_MAX = 120
SHARE_SUMMARY_TTL = 45
SHARE_SUMMARY_STALE_MAX = 180
HANDLE_CARD_RATINGS_TTL = 60
HANDLE_CARD_RATINGS_STALE_MAX = 180
HANDLE_CARD_RATINGS_MAX = 256

_SHARE_SUMMARY_INIT_LOCK = Lock()
_CARD_RARITIES = frozenset({"EX", "C", *battle_ratings.VALID_RARITIES})

SHARE_SITES = (
    {
        "name": "Goldbach Proof",
        "host": "www.goldbach.tech",
        "url": "https://www.goldbach.tech/",
        "tag": {"zh": "国内访问", "en": "Mainland China"},
    },
    {
        "name": "Our Proof",
        "host": "our-proof.com/goldbach",
        "url": "https://our-proof.com/goldbach",
        "tag": {"zh": "海外访问", "en": "Overseas"},
    },
)

@lru_cache(maxsize=2)
def latest_progress(lang):
    """The newsroom in each versioned page is the single source for the card."""
    page = (Path(__file__).resolve().parents[1] / f"{lang}.html").read_text(encoding="utf-8")
    news = page.partition('<ol class="story-news">')[2].partition("</ol>")[0]

    def plain(fragment):
        return " ".join(unescape(re.sub("<[^>]+>", "", fragment)).split())

    items = []
    for entry in news.split("</li>"):
        date = re.search(r'<time\b[^>]*datetime="(\d{4}-\d\d-\d\d)"', entry)
        title = re.search(r"<h4\b[^>]*>(.*?)</h4>", entry, re.S)
        summary = re.search(r"<p\b[^>]*>(.*?)</p>", entry, re.S)
        if date and title and summary:
            items.append({"date": date[1], "title": plain(title[1]), "detail": plain(summary[1])})
    return sorted(items, key=lambda item: item["date"], reverse=True)[:2]


def attach_zhihu_profiles(zhihu, rows):
    if not rows:
        return rows
    profiles = zhihu.public_profiles(sorted({row["handle"].lower() for row in rows}))
    enriched = []
    for row in rows:
        profile = profiles.get(row["handle"].lower())
        enriched.append({**row, "zhihu": profile} if profile else dict(row))
    return enriched


def _store_rankings_snapshot(cache, desk, data, start_gen=None):
    now_done = time.monotonic()
    refresh_lock = getattr(cache, "refresh_lock", None)
    stale_map = getattr(cache, "rankings_snapshots_stale", None)
    if refresh_lock is not None and start_gen is not None and hasattr(cache, "gen"):
        with refresh_lock:
            if cache.gen.get(desk, 0) == start_gen:
                cache.rankings_snapshots[desk] = (now_done + RANKINGS_TTL, data)
                if isinstance(stale_map, dict):
                    stale_map[desk] = (now_done, data)
            elif isinstance(stale_map, dict) and desk in stale_map:
                stale_map[desk] = (now_done, data)
        return
    cache.rankings_snapshots[desk] = (now_done + RANKINGS_TTL, data)
    if isinstance(stale_map, dict):
        stale_map[desk] = (now_done, data)


def _stale_rankings(cache, desk, cached, now):
    if cached and now - cached[0] <= RANKINGS_STALE_MAX:
        return cached[1]
    stale_map = getattr(cache, "rankings_snapshots_stale", None)
    if isinstance(stale_map, dict):
        stale_entry = stale_map.get(desk)
        if stale_entry and now - stale_entry[0] <= RANKINGS_STALE_MAX:
            return stale_entry[1]
    return None


def _trigger_rankings_refresh(cache, desk, stale_data):
    """Return whether the caller can use its stale rankings without a query."""
    refresh_lock = getattr(cache, "refresh_lock", None)
    refreshing = getattr(cache, "rankings_refreshing", None)
    lock = cache.rankings_lock(desk) if hasattr(cache, "rankings_lock") else None
    if refresh_lock is None or refreshing is None or lock is None:
        return False
    with refresh_lock:
        if desk in refreshing:
            return True
        refreshing.add(desk)

    def _refresh():
        try:
            with lock:
                cached = cache.rankings_snapshots.get(desk)
                if cached and cached[0] > time.monotonic():
                    return
                with refresh_lock:
                    start_gen = cache.gen.get(desk, 0) if hasattr(cache, "gen") else None
                desk_status = desk.public_status()
                data = (desk_status["rankings"], desk_status["agent_rankings"])
                _store_rankings_snapshot(cache, desk, data, start_gen=start_gen)
        except sqlite3.Error:
            pass
        finally:
            with refresh_lock:
                refreshing.discard(desk)

    slug = getattr(desk, "slug", "desk")
    try:
        Thread(target=_refresh, name=f"rankings-{slug}", daemon=True).start()
    except RuntimeError:
        # Let the next reader retry. A hard invalidation may have removed
        # the stale entry while this reader was starting the thread.
        with refresh_lock:
            refreshing.discard(desk)
            cached = cache.rankings_snapshots.get(desk)
            return _stale_rankings(cache, desk, cached, time.monotonic()) is stale_data
    except BaseException:
        with refresh_lock:
            refreshing.discard(desk)
        raise
    return True


def rankings_snapshot(cache, desk):
    now = time.monotonic()
    cached = cache.rankings_snapshots.get(desk)
    if cached and cached[0] > now:
        return cached[1]
    stale_data = _stale_rankings(cache, desk, cached, now)
    if stale_data is not None and _trigger_rankings_refresh(cache, desk, stale_data):
        return stale_data

    lock = cache.rankings_lock(desk) if hasattr(cache, "rankings_lock") else None
    if lock is not None:
        with lock:
            now = time.monotonic()
            cached = cache.rankings_snapshots.get(desk)
            if cached and cached[0] > now:
                return cached[1]
            refresh_lock = getattr(cache, "refresh_lock", None)
            if refresh_lock is not None and hasattr(cache, "gen"):
                with refresh_lock:
                    start_gen = cache.gen.get(desk, 0)
            else:
                start_gen = None
            desk_status = desk.public_status()
            data = (desk_status["rankings"], desk_status["agent_rankings"])
            _store_rankings_snapshot(cache, desk, data, start_gen=start_gen)
            return data

    desk_status = desk.public_status()
    data = (desk_status["rankings"], desk_status["agent_rankings"])
    _store_rankings_snapshot(cache, desk, data)
    return data


class SiteRankings:
    """One snapshot key for all desks sharing this board cache."""

    def __init__(self, desk):
        self.desk = desk

    def public_status(self):
        now = int(time.time())
        if hasattr(self.desk, "site_public_status"):
            return self.desk.site_public_status(now)
        return {"rankings": self.desk.site_rankings(now), "agent_rankings": {}}


def rankings_page(cache, zhihu, desk, mode, offset, limit):
    rankings, agent_rankings = rankings_snapshot(cache, desk)
    if mode in ("all_time", "hour"):
        source = rankings[mode]
        items = attach_zhihu_profiles(zhihu, source[offset : offset + limit])
    else:
        source = agent_rankings.get(mode, [])
        items = source[offset : offset + limit]
    total = len(source)
    return {
        "mode": mode,
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": offset + len(items) < total,
        "items": items,
    }


@lru_cache(maxsize=None)
def share_site(index, lang):
    site = SHARE_SITES[index]
    matrix, size = qr.matrix_payload(site["url"])
    return {
        "name": site["name"],
        "tag": site["tag"][lang],
        "host": site["host"],
        "url": site["url"],
        "matrix": matrix,
        "size": size,
    }


def share_top_lemmas(desk, handle, lang, limit=3):
    """The contributor's highest-scoring credited acceptances and re-verified proofs, with published briefs."""
    now = int(time.time())
    with desk.transaction() as conn:
        rows = conn.execute(f"""
            {desk.qualified_acceptances_cte()},
            combined AS (
                SELECT gap, finished_at, points FROM qualified WHERE actor_pos = 1 AND lower(handle)=lower(?)
                UNION ALL
                SELECT gap, credited_at, credit FROM posted_reward_shares WHERE credited_at<=? AND lower(handle)=lower(?)
                UNION ALL
                SELECT ap.gap,
                       ap.original_submitted_at AS finished_at,
                       COALESCE(pa.points, 0) AS points
                FROM additional_proofs AS ap
                LEFT JOIN point_adjustments AS pa ON pa.run_id = ap.original_run_id
                WHERE ap.counts_as_proof = 1 AND ap.reverified_at <= ? AND ap.original_submitted_at <= ?
                  AND lower(ap.handle) = lower(?)
            )
            SELECT gap, finished_at, points FROM combined
            ORDER BY points DESC, finished_at DESC, gap ASC LIMIT ?
        """, (now, handle, now, handle, now, now, handle, limit)).fetchall()
        lemmas = []
        for row in rows:
            gid = row["gap"]
            descriptor = desk.gaps.get(gid)
            if descriptor is None:
                cut_row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (gid,)).fetchone()
                if cut_row is not None:
                    descriptor = reductions.cut_descriptor(cut_row[0])
            lemmas.append({
                "id": gid,
                "brief": (descriptor or {}).get("brief", {}).get(lang, ""),
                "points": row["points"],
                "finished_at": row["finished_at"],
            })
    return lemmas


share_recent_lemmas = share_top_lemmas


def share_credited_gaps(desk, handle):
    """Return `(gap_ids, cut_descriptors)` for a contributor on a desk in one transaction."""
    now = int(time.time())
    with desk.transaction() as conn:
        rows = conn.execute(f"""
            {desk.qualified_acceptances_cte()},
            combined AS (
                SELECT gap FROM qualified WHERE actor_pos = 1 AND lower(handle)=lower(?)
                UNION
                SELECT gap FROM posted_reward_shares WHERE credited_at<=? AND lower(handle)=lower(?)
                UNION
                SELECT ap.gap
                FROM additional_proofs AS ap
                WHERE ap.counts_as_proof = 1 AND ap.reverified_at <= ? AND ap.original_submitted_at <= ?
                  AND lower(ap.handle) = lower(?)
            )
            SELECT c.gap, ct.descriptor
            FROM combined c
            LEFT JOIN cut_tasks ct ON ct.id = c.gap
            ORDER BY c.gap ASC
        """, (now, handle, now, handle, now, now, handle)).fetchall()
    gap_ids = []
    cut_descriptors = {}
    for row in rows:
        if not row or not row[0]:
            continue
        gid = row[0]
        gap_ids.append(gid)
        if row[1] is not None:
            cut_descriptors[gid] = reductions.cut_descriptor(row[1])
    return gap_ids, cut_descriptors


def share_credited_gap_ids(desk, handle):
    """Return distinct credited gap IDs for a contributor on a desk."""
    return share_credited_gaps(desk, handle)[0]


def _proved_card_rating(desk, gap_id, gap_map, *, cut_descriptors=None, lemma_hint=None, topology=None):
    """Resolve the unlocked (proved) battle rating for a contributor's credited gap."""
    gap = gap_map.get(gap_id)
    if isinstance(gap, dict):
        br = gap.get("battle_rating")
        if isinstance(br, dict) and br.get("rarity") in _CARD_RARITIES:
            return battle_ratings.to_proved_rating(br, gap)
        if topology is not None:
            degrees, rev_deps = topology
            track = str(gap.get("track") or "").strip()
            return battle_ratings.rate_task(
                gap,
                desk_slug=getattr(desk, "slug", ""),
                route_degree=max(degrees.get(battle_ratings._route_key_for_gap(gap), 0), degrees.get(track, 0)),
                dependents_count=rev_deps.get(gap_id, 0),
                force_status="proved",
            )
        return battle_ratings.rate_task(
            gap,
            desk_slug=getattr(desk, "slug", ""),
            force_status="proved",
        )

    descriptor = None
    desk_gaps = getattr(desk, "gaps", None)
    if isinstance(desk_gaps, dict):
        descriptor = desk_gaps.get(gap_id)
    if descriptor is None and isinstance(cut_descriptors, dict):
        descriptor = cut_descriptors.get(gap_id)
    if descriptor is None:
        if isinstance(lemma_hint, dict):
            descriptor = {"id": gap_id, "brief": lemma_hint.get("brief", "")}
        else:
            descriptor = {"id": gap_id}
    if topology is not None:
        degrees, rev_deps = topology
        track = str(descriptor.get("track") or "").strip()
        return battle_ratings.rate_task(
            descriptor,
            desk_slug=getattr(desk, "slug", ""),
            route_degree=max(degrees.get(battle_ratings._route_key_for_gap(descriptor), 0), degrees.get(track, 0)),
            dependents_count=rev_deps.get(gap_id, 0),
            force_status="proved",
        )
    return battle_ratings.rate_task(
        descriptor,
        desk_slug=getattr(desk, "slug", ""),
        force_status="proved",
    )


def _gap_map_from_snapshot(snap):
    return {
        g["id"]: g
        for g in (snap.get("gaps") or ())
        if isinstance(g, dict) and "id" in g
    }


def _lightweight_desk_topology(desk):
    desk_gaps = getattr(desk, "gaps", None)
    if not isinstance(desk_gaps, dict) or not desk_gaps:
        return None
    gap_route = {}
    dependencies = {}
    for gid, g in desk_gaps.items():
        if not isinstance(g, dict):
            continue
        gap_route[gid] = battle_ratings._route_key_for_gap(g)
        parents = set(battle_ratings._iter_str_ids(g.get("depends_on")))
        for sr in g.get("static_reductions") or ():
            if isinstance(sr, dict):
                parents.update(battle_ratings._iter_str_ids(sr.get("inputs")))
        for cut in g.get("cuts") or ():
            if isinstance(cut, dict) and cut.get("status") in ("live", "completed"):
                parents.update(battle_ratings._iter_str_ids(cut.get("children")))
        if parents:
            dependencies[gid] = parents
    return battle_ratings.desk_battle_topology(gap_route, dependencies)


def _cached_lightweight_desk_topology(cache, desk):
    desk_gaps = getattr(desk, "gaps", None)
    if not isinstance(desk_gaps, dict) or not desk_gaps:
        return None
    if cache is None:
        return _lightweight_desk_topology(desk)
    topo_cache = getattr(cache, "_lightweight_topologies", None)
    key = (desk, id(desk_gaps), len(desk_gaps))
    if isinstance(topo_cache, dict) and key in topo_cache:
        return topo_cache[key]
    topology = _lightweight_desk_topology(desk)
    refresh_lock = getattr(cache, "refresh_lock", None) or _SHARE_SUMMARY_INIT_LOCK
    with refresh_lock:
        topo_cache = getattr(cache, "_lightweight_topologies", None)
        if not isinstance(topo_cache, dict):
            topo_cache = {}
            cache._lightweight_topologies = topo_cache
        elif len(topo_cache) >= 256:
            topo_cache.clear()
        topo_cache[key] = topology
    return topology


def _desk_gap_map(cache, desk, snapshot, snap_cache):
    if desk in snap_cache:
        return _gap_map_from_snapshot(snap_cache[desk]), None
    if cache is not None:
        snapshots = getattr(cache, "snapshots", None)
        if isinstance(snapshots, dict):
            entry = snapshots.get(desk)
            if entry is not None:
                if len(entry) >= 3 and isinstance(entry[2], dict) and isinstance(entry[2].get("by_id"), dict):
                    return entry[2]["by_id"], None
                if len(entry) >= 2 and isinstance(entry[1], dict):
                    return _gap_map_from_snapshot(entry[1]), None
    # In three-DB mode, avoid triggering synchronous full board_snapshot builds across
    # dozens of cold desks inside /api/share-card; rate directly from in-memory desk.gaps.
    if getattr(desk, "three_db_lifecycle", None) is not None and isinstance(getattr(desk, "gaps", None), dict):
        return desk.gaps, _cached_lightweight_desk_topology(cache, desk)
    snap = snapshot(desk)
    snap_cache[desk] = snap
    return _gap_map_from_snapshot(snap), None


def desk_card_ratings(cache, desk, snapshot, gap_ids, *, snap_cache=None):
    """Return proved card ratings using the same data path as share cards."""
    gap_map, topology = _desk_gap_map(
        cache, desk, snapshot, snap_cache if snap_cache is not None else {},
    )
    wanted = list(dict.fromkeys(gid for gid in gap_ids if isinstance(gid, str) and gid))
    cut_descriptors = {}
    missing = [gid for gid in wanted if gid not in gap_map]
    if missing and callable(getattr(desk, "transaction", None)):
        try:
            with desk.transaction() as conn:
                for start in range(0, len(missing), 500):
                    chunk = missing[start:start + 500]
                    marks = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT id, descriptor FROM cut_tasks WHERE id IN ({marks})", chunk,
                    ).fetchall():
                        if row[1] is not None:
                            cut_descriptors[row[0]] = reductions.cut_descriptor(row[1])
        except sqlite3.Error:
            pass
    ratings = {}
    for gid in wanted:
        if gid not in gap_map and gid not in cut_descriptors:
            continue
        ratings[gid] = _proved_card_rating(
            desk, gid, gap_map, cut_descriptors=cut_descriptors, topology=topology,
        )
    return ratings


def three_db_share_overview_counts(store, public):
    """Count public published/accepted tasks (including cut_tasks, assembled_proofs, verdicts) in one query."""
    slugs = [item.slug for item, _ in public]
    if not slugs:
        return {"published": 0, "accepted": 0}
    with store._read_core(short=True) as db:
        pg = hasattr(db, "pg")
        if pg:
            t_clause = "t.desk = ANY(?::text[])"
            c_clause = "c.desk = ANY(?::text[])"
            a_clause = "a.desk = ANY(?::text[])"
            v_clause = "v.desk = ANY(?::text[])"
            params = (slugs, slugs, slugs, slugs)
        else:
            marks = ",".join("?" for _ in slugs)
            t_clause = f"t.desk IN ({marks})"
            c_clause = f"c.desk IN ({marks})"
            a_clause = f"a.desk IN ({marks})"
            v_clause = f"v.desk IN ({marks})"
            params = (*slugs, *slugs, *slugs, *slugs)
        row = db.execute(
            f"""
            WITH pub_tasks AS (
                SELECT t.desk, t.id,
                       CASE WHEN t.status = 'proved' THEN 1 ELSE 0 END AS cp_proved
                FROM main.tasks t
                JOIN main.desks d ON d.slug = t.desk
                WHERE {t_clause}
                  AND t.visibility = 'public' AND d.visibility = 'public'
                UNION ALL
                SELECT c.desk, c.id, 0 AS cp_proved
                FROM main.cut_tasks c
                JOIN main.desks d ON d.slug = c.desk
                WHERE {c_clause}
                  AND d.visibility = 'public'
                  AND NOT EXISTS (
                      SELECT 1 FROM main.tasks t WHERE t.desk = c.desk AND t.id = c.id
                  )
            ),
            desk_proved AS (
                SELECT a.desk, a.gap AS id
                FROM main.assembled_proofs a
                WHERE {a_clause}
                UNION
                SELECT v.desk, json_extract(CAST(v.body AS TEXT), '$.lemma_id') AS id
                FROM main.verdicts v
                WHERE {v_clause}
                  AND json_extract(CAST(v.body AS TEXT), '$.verdict') = 'ACCEPTED'
                  AND COALESCE(json_extract(CAST(v.body AS TEXT), '$.kind'), 'prove') = 'prove'
            )
            SELECT COUNT(*) AS published,
                   COALESCE(SUM(CASE WHEN p.cp_proved = 1 OR dp.id IS NOT NULL THEN 1 ELSE 0 END), 0) AS accepted
            FROM pub_tasks p
            LEFT JOIN desk_proved dp ON dp.desk = p.desk AND dp.id = p.id
            """,
            params,
        ).fetchone()
    return {
        "published": int(row["published"] or 0),
        "accepted": int(row["accepted"] or 0),
    }


def three_db_share_rankings(store, public):
    """Aggregate per-desk contributor rankings across all public desks in one core + one activity read."""
    from fractions import Fraction

    if __package__ and __package__.startswith("deploy."):
        from . import impact as impact_score
        from .desk.scoring import ScoringMixin
    else:
        from web import impact as impact_score
        from web.desk.scoring import ScoringMixin

    desk_by_slug = {desk.slug: desk for desk, _ in public}
    slugs = list(desk_by_slug.keys())
    if not slugs:
        return {}, {}
    slug_set = set(slugs)
    now = int(time.time())
    per_desk = {}  # (slug, hkey) -> [points_float, accepted_int, cuts_int, latest_int]

    def _entry(slug, hkey):
        rec = per_desk.get((slug, hkey))
        if rec is None:
            rec = [0.0, 0, 0, 0]
            per_desk[(slug, hkey)] = rec
        return rec

    with store._read_core(short=False) as db:
        pg = hasattr(db, "pg")
        if pg:
            desk_clause = "desk = ANY(?::text[])"
            desk_args = (slugs,)
        else:
            marks = ",".join("?" for _ in slugs)
            desk_clause = f"desk IN ({marks})"
            desk_args = tuple(slugs)
        sql = f"""
            {ScoringMixin.qualified_acceptances_cte(sitewide=True)}
            , contributions AS (
                SELECT desk, handle, finished_at, points, 1 AS proof, 0 AS cut
                FROM qualified WHERE actor_pos = 1
                UNION ALL
                SELECT desk, handle, credited_at, credit, 1, 0
                FROM main.posted_reward_shares WHERE credited_at <= ?
                UNION ALL
                SELECT l.desk, l.handle, l.finished_at, {reductions.CREDIT_POINTS}, 0, 1
                FROM main.desk_reductions AS r
                JOIN main.goldbach_leases AS l ON l.desk = r.desk AND l.run_id = r.run
                WHERE l.kind = 'cut' AND l.verdict = 'ACCEPTED' AND r.reason IS NULL
                  AND EXISTS (SELECT 1 FROM main.cut_premises AS p WHERE p.desk = r.desk AND p.run = r.run)
                  AND l.finished_at <= ?
                UNION ALL
                SELECT desk, handle, effective_at, points, 0, 0
                FROM main.point_adjustments WHERE effective_at <= ?
                UNION ALL
                SELECT desk, handle, original_submitted_at, 0, 1, 0
                FROM main.additional_proofs
                WHERE counts_as_proof = 1 AND reverified_at <= ? AND original_submitted_at <= ?
            )
            SELECT desk, lower(handle) AS hkey,
                   SUM(proof) AS accepted,
                   SUM(cut) AS cuts,
                   SUM(points) AS points,
                   MAX(finished_at) AS latest_accepted_at
            FROM contributions
            WHERE {desk_clause}
            GROUP BY desk, lower(handle)
            HAVING SUM(points) > 0 OR SUM(proof) > 0 OR SUM(cut) > 0
        """
        for row in db.execute(sql, (now, now, now, now, now, now, *desk_args)):
            slug = row[0]
            hkey = str(row[1] or "").strip().lower()
            if not hkey or slug not in slug_set:
                continue
            rec = _entry(slug, hkey)
            rec[0] += float(row[4] or 0)
            rec[1] += int(row[2] or 0)
            rec[2] += int(row[3] or 0)
            rec[3] = max(rec[3], int(row[5] or 0))

        if impact_score._has_any_rewards(db):
            imp_fracs = {}
            for row in db.execute(
                f"""
                SELECT CASE WHEN instr(note, ':') > 1 THEN substr(note, 1, instr(note, ':') - 1) ELSE '' END AS desk,
                       lower(COALESCE(json_extract(value_json, '$.handle'), '')) AS hkey,
                       CAST(json_extract(value_json, '$.denominator') AS BIGINT) AS den,
                       SUM(CAST(json_extract(value_json, '$.numerator') AS BIGINT)) AS num,
                       MAX(CAST(json_extract(value_json, '$.credited_at') AS BIGINT)) AS latest
                FROM main.control_plane_settings
                WHERE {impact_score._REWARD_FILTER}
                  AND instr(note, ':') > 1
                  AND CAST(json_extract(value_json, '$.credited_at') AS BIGINT) <= ?
                GROUP BY 1, 2, 3
                """,
                (*impact_score._REWARD_PARAMS, now),
            ):
                slug, hkey, den, num, latest = row[0], str(row[1] or "").strip().lower(), row[2], row[3], row[4]
                if not hkey or slug not in slug_set or not den or int(den) <= 0:
                    continue
                bucket = imp_fracs.get((slug, hkey))
                if bucket is None:
                    bucket = [Fraction(0), 0]
                    imp_fracs[(slug, hkey)] = bucket
                bucket[0] += Fraction(int(num or 0), int(den))
                bucket[1] = max(bucket[1], int(latest or 0))
            for (slug, hkey), (total_frac, latest) in imp_fracs.items():
                if total_frac > 0:
                    rec = _entry(slug, hkey)
                    rec[0] += float(total_frac)
                    rec[3] = max(rec[3], latest)

    lifecycle = getattr(store, "three_db_lifecycle", None)
    if lifecycle is not None:
        with lifecycle.activity_reader() as act_db:
            for row in act_db.execute(
                """
                SELECT desk, lower(handle) AS hkey, SUM(points) AS pts, MAX(credited_at) AS latest
                FROM display_heartbeat_credits
                WHERE credited_at <= ?
                GROUP BY desk, lower(handle)
                """,
                (now,),
            ):
                slug, hkey, pts, latest = row[0], str(row[1] or "").strip().lower(), row[2], row[3]
                if not hkey or slug not in slug_set:
                    continue
                fpts = float(pts or 0)
                if fpts > 0 or (slug, hkey) in per_desk:
                    rec = _entry(slug, hkey)
                    rec[0] += fpts
                    rec[3] = max(rec[3], int(latest or 0))

    totals = {}
    accepted_desks = {}
    by_desk_entries = {}
    for (slug, hkey), rec in per_desk.items():
        if rec[0] > 0 or rec[1] > 0 or rec[2] > 0:
            by_desk_entries.setdefault(slug, []).append((hkey, rec))

    for desk, _title in public:
        for hkey, (pts, acc, _cuts, latest) in by_desk_entries.get(desk.slug, ()):
            total = totals.setdefault(hkey, {"points": 0, "accepted": 0, "latest": 0, "desks": 0})
            total["points"] += pts
            total["accepted"] += acc
            total["latest"] = max(total["latest"], latest)
            total["desks"] += 1
            if acc > 0:
                accepted_desks.setdefault(hkey, []).append(desk)
    return totals, {key: tuple(desks) for key, desks in accepted_desks.items()}


def three_db_share_credited_gaps(store, desks, handle):
    """Batch credited gap IDs and cut descriptors across multiple desks in one core read."""
    if __package__ and __package__.startswith("deploy."):
        from .desk.scoring import ScoringMixin
    else:
        from web.desk.scoring import ScoringMixin

    slugs = list(dict.fromkeys(getattr(d, "slug", "") for d in desks if getattr(d, "slug", "")))
    result = {slug: ([], {}) for slug in slugs}
    if not slugs or not handle:
        return result
    now = int(time.time())
    with store._read_core(short=True) as db:
        pg = hasattr(db, "pg")
        if pg:
            desk_clause = "c.desk = ANY(?::text[])"
            desk_args = (slugs,)
        else:
            marks = ",".join("?" for _ in slugs)
            desk_clause = f"c.desk IN ({marks})"
            desk_args = tuple(slugs)
        rows = db.execute(f"""
            {ScoringMixin.qualified_acceptances_cte(sitewide=True)}
            , combined AS (
                SELECT desk, gap FROM qualified WHERE actor_pos = 1 AND lower(handle)=lower(?)
                UNION
                SELECT desk, gap FROM main.posted_reward_shares WHERE credited_at<=? AND lower(handle)=lower(?)
                UNION
                SELECT ap.desk, ap.gap
                FROM main.additional_proofs AS ap
                WHERE ap.counts_as_proof = 1 AND ap.reverified_at <= ? AND ap.original_submitted_at <= ?
                  AND lower(ap.handle) = lower(?)
            )
            SELECT c.desk, c.gap, ct.descriptor
            FROM combined c
            LEFT JOIN main.cut_tasks ct ON ct.desk = c.desk AND ct.id = c.gap
            WHERE {desk_clause}
            ORDER BY c.desk ASC, c.gap ASC
        """, (now, handle, now, handle, now, now, handle, *desk_args)).fetchall()
    for row in rows:
        if not row or not row[0] or not row[1]:
            continue
        slug, gid, raw_desc = row[0], row[1], row[2]
        entry = result.get(slug)
        if entry is None:
            continue
        gap_ids, cut_descriptors = entry
        gap_ids.append(gid)
        if raw_desc is not None:
            cut_descriptors[gid] = reductions.cut_descriptor(raw_desc)
    return result


def three_db_share_top_lemmas(store, desks, handle, lang, limit=3):
    """Batch top credited lemmas per desk across multiple desks in one core read."""
    if __package__ and __package__.startswith("deploy."):
        from .desk.scoring import ScoringMixin
    else:
        from web.desk.scoring import ScoringMixin

    desk_by_slug = {}
    for desk in desks:
        slug = getattr(desk, "slug", "")
        if slug and slug not in desk_by_slug:
            desk_by_slug[slug] = desk
    slugs = list(desk_by_slug.keys())
    result = {slug: [] for slug in slugs}
    if not slugs or not handle:
        return result
    now = int(time.time())
    with store._read_core(short=True) as db:
        pg = hasattr(db, "pg")
        if pg:
            desk_clause = "c.desk = ANY(?::text[])"
            desk_args = (slugs,)
        else:
            marks = ",".join("?" for _ in slugs)
            desk_clause = f"c.desk IN ({marks})"
            desk_args = tuple(slugs)
        rows = db.execute(f"""
            {ScoringMixin.qualified_acceptances_cte(sitewide=True)}
            , combined AS (
                SELECT desk, gap, finished_at, points FROM qualified WHERE actor_pos = 1 AND lower(handle)=lower(?)
                UNION ALL
                SELECT desk, gap, credited_at, credit FROM main.posted_reward_shares WHERE credited_at<=? AND lower(handle)=lower(?)
                UNION ALL
                SELECT ap.desk, ap.gap,
                       ap.original_submitted_at AS finished_at,
                       COALESCE(pa.points, 0) AS points
                FROM main.additional_proofs AS ap
                LEFT JOIN main.point_adjustments AS pa ON pa.desk = ap.desk AND pa.run_id = ap.original_run_id
                WHERE ap.counts_as_proof = 1 AND ap.reverified_at <= ? AND ap.original_submitted_at <= ?
                  AND lower(ap.handle) = lower(?)
            ),
            ranked AS (
                SELECT c.desk, c.gap, c.finished_at, c.points,
                       ROW_NUMBER() OVER (
                           PARTITION BY c.desk
                           ORDER BY c.points DESC, c.finished_at DESC, c.gap ASC
                       ) AS rn
                FROM combined c
                WHERE {desk_clause}
            )
            SELECT r.desk, r.gap, r.finished_at, r.points, ct.descriptor
            FROM ranked r
            LEFT JOIN main.cut_tasks ct ON ct.desk = r.desk AND ct.id = r.gap
            WHERE r.rn <= ?
            ORDER BY r.desk ASC, r.rn ASC
        """, (now, handle, now, handle, now, now, handle, *desk_args, limit)).fetchall()
    for row in rows:
        slug, gid, finished_at, points, raw_desc = row[0], row[1], row[2], row[3], row[4]
        desk = desk_by_slug.get(slug)
        if desk is None or not gid:
            continue
        descriptor = (getattr(desk, "gaps", None) or {}).get(gid)
        if descriptor is None and raw_desc is not None:
            descriptor = reductions.cut_descriptor(raw_desc)
        result[slug].append({
            "id": gid,
            "brief": (descriptor or {}).get("brief", {}).get(lang, ""),
            "points": points,
            "finished_at": finished_at,
        })
    return result


def _build_share_site_summary(cache, public, snapshot, overview_counts, snap_cache=None, site_rankings=None):
    if overview_counts is not None:
        counts = overview_counts(public)
        overview = {
            "desks": len(public),
            "published": int(counts.get("published") or 0),
            "accepted": int(counts.get("accepted") or 0),
        }
    else:
        overview = {"desks": len(public), "published": 0, "accepted": 0}

    if overview_counts is not None and site_rankings is not None:
        totals, accepted_desks = site_rankings(public)
    else:
        totals = {}
        accepted_desks = {}
        for desk, _title in public:
            if overview_counts is None:
                snap = snapshot(desk)
                if snap_cache is not None:
                    snap_cache[desk] = snap
                counts = snap["counts"]
                for key in ("published", "accepted"):
                    overview[key] += counts[key]
            rankings, _ = rankings_snapshot(cache, desk)
            desk_seen = set()
            for row in rankings["all_time"]:
                key = row["handle"].lower()
                total = totals.setdefault(key, {"points": 0, "accepted": 0, "latest": 0, "desks": 0})
                total["points"] += row["points"]
                total["accepted"] += row["accepted"]
                total["latest"] = max(total["latest"], row["latest_accepted_at"] or 0)
                total["desks"] += 1
                if row["accepted"] and key not in desk_seen:
                    desk_seen.add(key)
                    accepted_desks.setdefault(key, []).append(desk)
        accepted_desks = {key: tuple(desks) for key, desks in accepted_desks.items()}

    order = sorted(
        totals,
        key=lambda key: (-totals[key]["points"], -totals[key]["accepted"], -totals[key]["latest"], key),
    )
    ranks = {key: str(index + 1) for index, key in enumerate(order)}
    return {
        "overview": overview,
        "totals": totals,
        "ranks": ranks,
        "accepted_desks": accepted_desks,
    }


def _share_summary_key(cache, public, overview_counts, site_rankings):
    public_key = tuple(id(desk) for desk, _ in public)
    verdict_gen = getattr(cache, "verdict_gen", None)
    rejection_gen = getattr(cache, "rejection_gen", None)
    if isinstance(verdict_gen, dict):
        if isinstance(rejection_gen, dict):
            verdict_sig = tuple(
                verdict_gen.get(desk, 0) - rejection_gen.get(desk, 0)
                for desk, _ in public
            )
        else:
            verdict_sig = tuple(verdict_gen.get(desk, 0) for desk, _ in public)
    else:
        verdict_sig = ()
    return (public_key, verdict_sig, overview_counts is not None, site_rankings is not None)


def _share_structural_key(key):
    return (key[0], key[2], key[3])


def _store_share_summary_locked(cache, public, overview_counts, site_rankings, start_key, summary, now_done):
    current_key = _share_summary_key(cache, public, overview_counts, site_rankings)
    if current_key == start_key:
        cache._share_summary = (now_done + SHARE_SUMMARY_TTL, now_done, start_key, summary)
    elif _share_structural_key(current_key) == _share_structural_key(start_key):
        # Verdict moved mid-build: store as soft-expired under current_key so callers
        # use SWR instead of discarding the work and thrashing synchronously.
        cache._share_summary = (now_done - 0.001, now_done, current_key, summary)


def _share_summary_lock(cache):
    lock = getattr(cache, "_share_summary_lock", None)
    if lock is not None:
        return lock
    refresh_lock = getattr(cache, "refresh_lock", None) or _SHARE_SUMMARY_INIT_LOCK
    with refresh_lock:
        lock = getattr(cache, "_share_summary_lock", None)
        if lock is None:
            lock = Lock()
            cache._share_summary_lock = lock
        return lock


def _trigger_share_summary_refresh(cache, public, snapshot, overview_counts, site_rankings):
    refresh_lock = getattr(cache, "refresh_lock", None) or _SHARE_SUMMARY_INIT_LOCK
    summary_lock = _share_summary_lock(cache)
    with refresh_lock:
        if getattr(cache, "_share_summary_refreshing", False):
            return
        cache._share_summary_refreshing = True

    def _refresh():
        try:
            with summary_lock:
                with refresh_lock:
                    entry = getattr(cache, "_share_summary", None)
                    current_key = _share_summary_key(cache, public, overview_counts, site_rankings)
                    if entry is not None and entry[2] == current_key and entry[0] > time.monotonic():
                        return
                    start_key = current_key
                summary = _build_share_site_summary(
                    cache, public, snapshot, overview_counts, snap_cache=None, site_rankings=site_rankings,
                )
                now_done = time.monotonic()
                with refresh_lock:
                    _store_share_summary_locked(
                        cache, public, overview_counts, site_rankings, start_key, summary, now_done,
                    )
        except sqlite3.Error:
            pass
        finally:
            with refresh_lock:
                cache._share_summary_refreshing = False

    try:
        Thread(target=_refresh, name="share-summary", daemon=True).start()
    except RuntimeError:
        with refresh_lock:
            cache._share_summary_refreshing = False
    except BaseException:
        with refresh_lock:
            cache._share_summary_refreshing = False
        raise


def _share_site_summary(cache, public, snapshot, overview_counts, snap_cache, site_rankings):
    if cache is None:
        return _build_share_site_summary(
            cache, public, snapshot, overview_counts, snap_cache=snap_cache, site_rankings=site_rankings,
        )

    refresh_lock = getattr(cache, "refresh_lock", None) or _SHARE_SUMMARY_INIT_LOCK
    now = time.monotonic()
    with refresh_lock:
        key = _share_summary_key(cache, public, overview_counts, site_rankings)
        entry = getattr(cache, "_share_summary", None)
        if entry is not None and entry[2] == key:
            if entry[0] > now:
                return entry[3]
            if now - entry[1] <= SHARE_SUMMARY_STALE_MAX:
                stale_summary = entry[3]
            else:
                stale_summary = None
        else:
            stale_summary = None
    if stale_summary is not None:
        _trigger_share_summary_refresh(cache, public, snapshot, overview_counts, site_rankings)
        return stale_summary

    summary_lock = _share_summary_lock(cache)
    with summary_lock:
        now = time.monotonic()
        with refresh_lock:
            key = _share_summary_key(cache, public, overview_counts, site_rankings)
            entry = getattr(cache, "_share_summary", None)
            if entry is not None and entry[2] == key and entry[0] > now:
                return entry[3]
            start_key = key
        summary = _build_share_site_summary(
            cache, public, snapshot, overview_counts, snap_cache=snap_cache, site_rankings=site_rankings,
        )
        now_done = time.monotonic()
        with refresh_lock:
            _store_share_summary_locked(
                cache, public, overview_counts, site_rankings, start_key, summary, now_done,
            )
        return summary


def _build_handle_card_ratings(cache, public, snapshot, handle, *, overview_counts=None, site_rankings=None,
                               credited_gaps=None):
    key = handle.lower()
    snap_cache = {}
    summary = _share_site_summary(cache, public, snapshot, overview_counts, snap_cache, site_rankings)
    mine = summary["totals"].get(key, {"points": 0, "accepted": 0, "desks": 0})
    unlocked_cards = []
    ratings = {}
    credited = {}
    desk_counts = {}
    accepted = summary["accepted_desks"].get(key, ())
    real_desks = [d for d in accepted if callable(getattr(d, "transaction", None))]
    batched_credited = (
        credited_gaps(real_desks, handle)
        if credited_gaps is not None and real_desks
        else None
    )
    for desk in accepted:
        gap_map, topology = _desk_gap_map(cache, desk, snapshot, snap_cache)
        has_real_desk = callable(getattr(desk, "transaction", None))
        slug = getattr(desk, "slug", "")
        if batched_credited is not None and slug in batched_credited:
            credited_ids, cut_descriptors = batched_credited[slug]
        else:
            credited_ids, cut_descriptors = (
                share_credited_gaps(desk, handle) if has_real_desk else ([], {})
            )
        credited[slug] = set(credited_ids)
        desk_counts[slug] = len(credited_ids)
        desk_ratings = ratings.setdefault(slug, {})
        for gid in credited_ids:
            br = _proved_card_rating(
                desk, gid, gap_map, cut_descriptors=cut_descriptors, topology=topology,
            )
            desk_ratings[gid] = br
            unlocked_cards.append(br)
    card_summary = battle_ratings.summarize_cards(unlocked_cards)
    return {
        "totals": {
            "accepted": int(mine["accepted"]),
            "desks": int(mine["desks"]),
            "points": int(round(float(mine["points"]))),
        },
        "highest": str(card_summary["highest_rarity"] or ""),
        "grades": {tier: count for tier, count in card_summary["counts"].items() if count},
        "desk_counts": desk_counts,
        "credited": credited,
        "ratings": ratings,
    }


def _store_handle_card_ratings_locked(
    cache, cache_key, start_summary_key, current_summary_key, result, now_done,
):
    if current_summary_key == start_summary_key:
        fresh_until = now_done + HANDLE_CARD_RATINGS_TTL
        stored_summary_key = start_summary_key
    elif _share_structural_key(current_summary_key) == _share_structural_key(start_summary_key):
        # Verdict moved mid-build on some desk: retain as soft-stale under the
        # latest verdict signature so SWR callers reuse it instead of thrashing.
        fresh_until = now_done - 0.001
        stored_summary_key = current_summary_key
    else:
        return
    store_map = getattr(cache, "_handle_card_ratings_cache", None)
    if not isinstance(store_map, OrderedDict):
        store_map = OrderedDict()
        cache._handle_card_ratings_cache = store_map
    store_map[cache_key] = (
        fresh_until,
        now_done + HANDLE_CARD_RATINGS_STALE_MAX,
        stored_summary_key,
        result,
    )
    store_map.move_to_end(cache_key)
    while len(store_map) > HANDLE_CARD_RATINGS_MAX:
        store_map.popitem(last=False)


def _trigger_handle_card_ratings_refresh(
    cache, refresh_lock, handle_lock, cache_key, public, snapshot, handle,
    *, overview_counts=None, site_rankings=None, credited_gaps=None,
):
    with refresh_lock:
        refreshing = getattr(cache, "_handle_card_ratings_refreshing", None)
        if not isinstance(refreshing, set):
            refreshing = set()
            cache._handle_card_ratings_refreshing = refreshing
        if cache_key in refreshing:
            return
        refreshing.add(cache_key)

    def _refresh():
        try:
            with handle_lock:
                now = time.monotonic()
                with refresh_lock:
                    summary_key = _share_summary_key(cache, public, overview_counts, site_rankings)
                    store_map = getattr(cache, "_handle_card_ratings_cache", None)
                    entry = store_map.get(cache_key) if isinstance(store_map, OrderedDict) else None
                    if entry is not None and entry[2] == summary_key and entry[0] > now:
                        return
                result = _build_handle_card_ratings(
                    cache, public, snapshot, handle,
                    overview_counts=overview_counts, site_rankings=site_rankings, credited_gaps=credited_gaps,
                )
                now_done = time.monotonic()
                with refresh_lock:
                    current_key = _share_summary_key(cache, public, overview_counts, site_rankings)
                    _store_handle_card_ratings_locked(
                        cache, cache_key, summary_key, current_key, result, now_done,
                    )
        except Exception:
            pass
        finally:
            with refresh_lock:
                refreshing = getattr(cache, "_handle_card_ratings_refreshing", None)
                if isinstance(refreshing, set):
                    refreshing.discard(cache_key)

    try:
        Thread(target=_refresh, name=f"card-ratings-{handle[:16]}", daemon=True).start()
    except RuntimeError:
        with refresh_lock:
            refreshing = getattr(cache, "_handle_card_ratings_refreshing", None)
            if isinstance(refreshing, set):
                refreshing.discard(cache_key)


def handle_card_ratings(cache, public, snapshot, handle, *, overview_counts=None, site_rankings=None,
                        credited_gaps=None, allow_stale=False):
    """Return share-card totals, card summary and per-gap ratings for one handle."""
    if cache is None or not isinstance(getattr(cache, "verdict_gen", None), dict):
        return _build_handle_card_ratings(
            cache, public, snapshot, handle,
            overview_counts=overview_counts, site_rankings=site_rankings, credited_gaps=credited_gaps,
        )
    refresh_lock = getattr(cache, "refresh_lock", None) or _SHARE_SUMMARY_INIT_LOCK
    key = handle.lower()
    now = time.monotonic()
    stale_result = None
    with refresh_lock:
        summary_key = _share_summary_key(cache, public, overview_counts, site_rankings)
        cache_key = (key, _share_structural_key(summary_key))
        store_map = getattr(cache, "_handle_card_ratings_cache", None)
        if isinstance(store_map, OrderedDict):
            entry = store_map.get(cache_key)
            if entry is not None:
                if entry[2] == summary_key and entry[0] > now:
                    store_map.move_to_end(cache_key)
                    return entry[3]
                if allow_stale and entry[1] > now:
                    store_map.move_to_end(cache_key)
                    stale_result = entry[3]
        locks_map = getattr(cache, "_handle_card_ratings_locks", None)
        if not isinstance(locks_map, dict):
            locks_map = {}
            cache._handle_card_ratings_locks = locks_map
        handle_lock = locks_map.get(key)
        if handle_lock is None:
            handle_lock = Lock()
            locks_map[key] = handle_lock

    if stale_result is not None:
        _trigger_handle_card_ratings_refresh(
            cache, refresh_lock, handle_lock, cache_key, public, snapshot, handle,
            overview_counts=overview_counts, site_rankings=site_rankings, credited_gaps=credited_gaps,
        )
        return stale_result

    with handle_lock:
        now = time.monotonic()
        with refresh_lock:
            summary_key = _share_summary_key(cache, public, overview_counts, site_rankings)
            cache_key = (key, _share_structural_key(summary_key))
            store_map = getattr(cache, "_handle_card_ratings_cache", None)
            if isinstance(store_map, OrderedDict):
                entry = store_map.get(cache_key)
                if entry is not None and entry[2] == summary_key and entry[0] > now:
                    store_map.move_to_end(cache_key)
                    return entry[3]
        result = _build_handle_card_ratings(
            cache, public, snapshot, handle,
            overview_counts=overview_counts, site_rankings=site_rankings, credited_gaps=credited_gaps,
        )
        now_done = time.monotonic()
        with refresh_lock:
            current_key = _share_summary_key(cache, public, overview_counts, site_rankings)
            _store_handle_card_ratings_locked(
                cache, cache_key, summary_key, current_key, result, now_done,
            )
        return result


def share_card_payload(cache, public, snapshot, identity, lang, *, overview_counts=None, site_rankings=None,
                       credited_gaps=None, top_lemmas=None):
    """Aggregate complete public leaderboards, never the paginated preview rows."""
    handle = identity["handle"].lower()
    snap_cache = {}
    summary = _share_site_summary(cache, public, snapshot, overview_counts, snap_cache, site_rankings)
    overview = dict(summary["overview"])
    totals = summary["totals"]
    ranks = summary["ranks"]
    title_by_desk = {desk: title for desk, title in public}
    top = []
    unlocked_cards = []

    accepted = summary["accepted_desks"].get(handle, ())
    real_desks = [d for d in accepted if callable(getattr(d, "transaction", None))]
    batched_credited = (
        credited_gaps(real_desks, handle)
        if credited_gaps is not None and real_desks
        else None
    )
    batched_top = (
        top_lemmas(real_desks, handle, lang)
        if top_lemmas is not None and real_desks
        else None
    )
    for desk in accepted:
        title = title_by_desk.get(desk, "")
        gap_map, topology = _desk_gap_map(cache, desk, snapshot, snap_cache)
        has_real_desk = callable(getattr(desk, "transaction", None))
        slug = getattr(desk, "slug", "")
        if batched_top is not None and slug in batched_top:
            desk_top = batched_top[slug]
        else:
            desk_top = share_top_lemmas(desk, handle, lang)
        if batched_credited is not None and slug in batched_credited:
            credited_ids, cut_descriptors = batched_credited[slug]
        else:
            credited_ids, cut_descriptors = (
                share_credited_gaps(desk, handle) if has_real_desk else ([], {})
            )
        for item in desk_top:
            enriched = dict(item, desk=title)
            raw_br = item.get("battle_rating")
            if isinstance(raw_br, dict) and raw_br.get("rarity") in _CARD_RARITIES:
                br = {
                    **raw_br,
                    "rarity": raw_br["rarity"],
                    "power": battle_ratings._safe_int(raw_br.get("power"), 0),
                }
            elif item.get("rarity") in _CARD_RARITIES:
                br = {
                    "rarity": item["rarity"],
                    "power": battle_ratings._safe_int(item.get("power"), 0),
                }
            elif has_real_desk or item.get("id") in gap_map:
                br = _proved_card_rating(
                    desk,
                    item["id"],
                    gap_map,
                    cut_descriptors=cut_descriptors,
                    lemma_hint=item,
                    topology=topology,
                )
            else:
                br = None
            if br is not None:
                enriched["rarity"] = br["rarity"]
                enriched["power"] = br["power"]
                enriched["battle_rating"] = br
                if not has_real_desk:
                    unlocked_cards.append(br)
            top.append(enriched)
        if has_real_desk:
            for gid in credited_ids:
                unlocked_cards.append(
                    _proved_card_rating(
                        desk, gid, gap_map, cut_descriptors=cut_descriptors, topology=topology
                    )
                )

    zh = lang == "zh"
    mine = totals.get(handle, {"points": 0, "accepted": 0, "desks": 0})
    rank = ranks.get(handle, "尚未上榜" if zh else "Unranked")
    return {
        "state": "ready",
        "lang": lang,
        "locale": "zh-CN" if zh else "en-GB",
        "profile": {
            "name": identity["name"],
            "handle": identity["handle"],
            "initial": identity["name"][:1],
            "avatar_url": identity["avatar_url"] or None,
            "github_id": identity["github_id"],
        },
        "stats": [
            {"label": "全站累计排名" if zh else "Global rank", "value": rank},
            {"label": "贡献积分" if zh else "Points", "value": "{:,.0f}".format(mine["points"])},
            {"label": "通过引理" if zh else "Lemmas proved", "value": "{:,}".format(mine["accepted"])},
        ],
        "desk_count": mine["desks"],
        "overview": overview,
        "card_summary": battle_ratings.summarize_cards(unlocked_cards),
        "lemmas": sorted(
            top,
            key=lambda item: (
                -(item.get("points") or 0),
                -(item.get("finished_at") or 0),
                item.get("desk", ""),
                item.get("id", ""),
            ),
        )[:3],
        "achievements": latest_progress(lang),
        "invite": {"url": "https://www.goldbach.tech/" + ("join-zh.txt" if zh else "join.txt")},
        "sites": [share_site(index, lang) for index in range(len(SHARE_SITES))],
        "generated_at": int(time.time()),
    }
