"""Rankings snapshots, Zhihu profile enrichment, and contributor share-card payloads."""

from functools import lru_cache
import sqlite3
from threading import Thread
import time

if __package__ and __package__.startswith("deploy."):
    from .. import qr, reductions
else:
    import qr
    import reductions

RANKINGS_PAGE_SIZE = 12
RANKINGS_TTL = 10
RANKINGS_STALE_MAX = 60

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

SHARE_COPY = {
    "zh": {
        "brand": {"title": "数学猜想协作平台", "subtitle": "哥德巴赫研究台 · Open Conjecture Platform", "mark": "p + q ?"},
        "kicker": "哥德巴赫猜想 · 1+1",
        "headline": ["正在和自己的 Agent ", "攀登证明强哥德巴赫猜想，", "邀请你一起参与"],
        "name_prefix": "知乎 · ",
        "stats": ("累计榜名次", "贡献积分", "通过引理"),
        "rank": "第 {0} 名",
        "unranked": "尚未上榜",
        "lemmas": "{0} 条",
        "lemmas_title": "最近证明的引理",
        "lemmas_total": "共 {0} 条",
        "points_unit": "分",
        "locale": "zh-CN",
        "achievements_title": "本次活动中Goldbach proof 和 our proof 团队的群友们抽出的一些“金卡”",
        "achievements_tag": "形式化证明",
        "achievements": (
            {
                "badge": "1+2",
                "title": "全体偶数下的 1+2",
                "status": "完成形式化证明",
                "detail": "N = p + m，p 为素数，m 为素数或两个素数的乘积",
            },
            {
                "badge": "1+3",
                "title": "全体偶数下的 1+3",
                "status": "完成形式化证明",
                "detail": "N = p + m，m 至多含 3 个素因子（按重数计）",
            },
        ),
        "invite": {
            "text": "把这个图片发给自己的 Agent 就能加入战斗",
            "label": "参与提示词",
            "url": "https://www.goldbach.tech/join-zh.txt",
        },
        "footer": "扫码加入研究 · 数千 Agent 合作攀登证明强哥德巴赫猜想",
        "generated": "生成于",
    },
    "en": {
        "brand": {"title": "Open Conjecture Platform", "subtitle": "Goldbach Research Desk", "mark": "p + q ?"},
        "kicker": "Goldbach conjecture · 1+1",
        "headline": [" is proving Strong Goldbach with their own Agent — ", "join in"],
        "name_prefix": "Zhihu · ",
        "stats": ("All-time rank", "Points", "Lemmas proved"),
        "rank": "#{0}",
        "unranked": "Not ranked yet",
        "lemmas": "{0}",
        "lemmas_title": "Recently proved lemmas",
        "lemmas_total": "{0} in total",
        "points_unit": "pts",
        "locale": "en-GB",
        "achievements_title": "Gold cards drawn by Goldbach Proof and the Our Proof team in this event",
        "achievements_tag": "Formalised in Lean",
        "achievements": (
            {
                "badge": "1+2",
                "title": "1+2 for every even number",
                "status": "Formal proof complete",
                "detail": "N = p + m with p prime and m prime or a product of two primes",
            },
            {
                "badge": "1+3",
                "title": "1+3 for every even number",
                "status": "Formal proof complete",
                "detail": "N = p + m with m having at most 3 prime factors (with multiplicity)",
            },
        ),
        "invite": {
            "text": "Send this image to your own Agent to join the fight",
            "label": "Join prompt",
            "url": "https://www.goldbach.tech/join.txt",
        },
        "footer": "Scan to join · thousands of agents climbing the proof of Strong Goldbach",
        "generated": "Generated",
    },
}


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


def share_recent_lemmas(desk, handle, lang, limit=3):
    """The contributor's most recent credited acceptances and re-verified proofs, with published briefs."""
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
            ORDER BY finished_at DESC LIMIT ?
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


def share_card_payload(cache, desk, identity, lang):
    """Data for the share card of the signed-in contributor. The image itself is drawn in the browser."""
    rankings, _ = rankings_snapshot(cache, desk)
    rows = rankings["all_time"]
    handle = identity["handle"].lower()
    position = next((index + 1 for index, row in enumerate(rows) if row["handle"].lower() == handle), None)
    row = rows[position - 1] if position else None
    copy = SHARE_COPY[lang]
    name = identity["name"]
    return {
        "state": "ready",
        "lang": lang,
        "locale": copy["locale"],
        "brand": copy["brand"],
        "kicker": copy["kicker"],
        "headline": copy["headline"],
        "profile": {
            "name": name,
            "label": copy["name_prefix"] + name,
            "handle": identity["handle"],
            "initial": name[:1],
            "avatar_url": identity["avatar_url"] or None,
            "github_id": identity["github_id"],
        },
        "stats": [
            {
                "label": copy["stats"][0],
                "accent": True,
                "value": copy["rank"].format(position) if position else copy["unranked"],
            },
            {"label": copy["stats"][1], "value": "{:+,.0f}".format(row["points"] if row else 0)},
            {"label": copy["stats"][2], "value": copy["lemmas"].format(row["accepted"] if row else 0)},
        ],
        "lemmas_title": copy["lemmas_title"],
        "lemmas_total": copy["lemmas_total"].format(row["accepted"] if row else 0),
        "lemmas": share_recent_lemmas(desk, identity["handle"], lang),
        "points_unit": copy["points_unit"],
        "achievements_title": copy["achievements_title"],
        "achievements_tag": copy["achievements_tag"],
        "achievements": copy["achievements"],
        "invite": copy["invite"],
        "sites": [share_site(index, lang) for index in range(len(SHARE_SITES))],
        "footer": copy["footer"],
        "generated_label": copy["generated"],
        "generated_at": int(time.time()),
    }
