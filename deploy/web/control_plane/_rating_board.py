"""Search the public rating board without rebuilding the catalogue for each query."""

from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import threading
import time
from typing import Any, NamedTuple

from .. import battle_ratings
from . import _task_reads, task_ratings as ratings
from .errors import StoreError


# One active request and a short, bounded queue in front of the database.
_MAX_IN_FLIGHT = 8
_WAIT_SECONDS = 6


class _Task(NamedTuple):
    task_id: str
    status: str
    search: bytes
    rated: bool
    battle: dict[str, Any]


class _Desk(NamedTuple):
    version: tuple
    tasks: list[_Task]


def _json_list(raw):
    try:
        value = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _build_desk(db, slug, routes, hard_flags, summaries):
    """Consume one desk's cursor. Keep the graph complete across all status tabs."""
    inputs = []
    terms = []
    for row in db.execute(
        """
        SELECT t.id, t.route_id, t.status, t.origin, t.metadata_json,
               t.depends_on_json, t.resolved_module, t.canonical_submission_id
        FROM tasks t JOIN desks d ON d.slug = t.desk
        WHERE t.desk = ? AND t.visibility = 'public' AND d.visibility = 'public'
        ORDER BY t.created_at, t.id
        """, (slug,),
    ):
        tid = str(row["id"])
        meta = ratings._parse_task_metadata(row["metadata_json"])
        zh, en = ratings._extract_task_plain(meta)
        route = str(row["route_id"] or "")
        core = slug == "goldbach" and route in ("", "default") and row["origin"] == "seed"
        source = ratings._extract_task_source(meta)
        # A single UTF-8 string avoids retaining both decoded translations
        # plus the metadata dict, especially for mixed Chinese/English text.
        terms.append(" ".join((tid, zh, en, route, slug, source)).lower().encode("utf-8", "surrogatepass"))
        inputs.append({
            "id": tid,
            "route_id": route,
            "track": str(meta.get("track") or ("" if core else route or "default")),
            "program": str(meta.get("program") or ""),
            "role": ratings._extract_task_role(meta),
            "status": str(row["status"] or "open"),
            "plain_zh": zh,
            "plain_en": en,
            "depends_on": _json_list(row["depends_on_json"]),
            "challenge_only": ratings._extract_task_challenge_only(meta),
            "hard_flag": tid in hard_flags,
            "rating_count": int(tid in summaries),
            "resolved_module": row["resolved_module"],
            "canonical_submission_id": row["canonical_submission_id"],
        })
    tracks = [{"id": rid, "feeds": _json_list(feeds)} for rid, feeds in routes]
    battle_ratings.attach_desk_battle_ratings(inputs, desk_slug=slug, tracks=tracks)
    return [
        _Task(task["id"], task["status"], text, bool(task["rating_count"]), task["battle_rating"])
        for task, text in zip(inputs, terms)
    ]


def _versions(db, desks, desk):
    if getattr(db, "pg", None) is None:
        # data_version tracks other connections, total_changes tracks this one.
        version = db.execute("PRAGMA data_version").fetchone()[0], db.total_changes
        return dict.fromkeys(desks, version)

    # A PostgreSQL row version changes even on edits in the same second.
    # Include every visible row in stable order, so deletes and moves count too.
    where = "AND t.desk = ?" if desk else ""
    rows = db.execute(
        f"""
        SELECT t.desk, string_agg(t.xmin::text, ',' ORDER BY t.id) AS versions
        FROM tasks t JOIN desks d ON d.slug = t.desk
        WHERE t.visibility = 'public' AND d.visibility = 'public' {where}
        GROUP BY t.desk
        """, (desk,) if desk else (),
    )
    return {r["desk"]: r["versions"] for r in rows}


def _inputs(db, desk):
    routes = {}
    hard = {}
    scope = " AND desk = ?" if desk else ""
    args = (desk,) if desk else ()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routes'").fetchone():
        for row in db.execute(
            "SELECT desk, id, feeds_json FROM routes WHERE status='approved'" + scope + " ORDER BY desk, id", args
        ):
            routes.setdefault(row["desk"], []).append((row["id"], row["feeds_json"]))
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_hard_flags'").fetchone():
        for row in db.execute(
            "SELECT desk, task_id FROM task_hard_flags WHERE status = 'approved'" + scope, args
        ):
            hard.setdefault(row["desk"], set()).add(row["task_id"])
    return routes, hard


@contextmanager
def _snapshot(store):
    # Bulk PG reads must not borrow the writer. Keep visibility, version checks
    # and page hydration on the same snapshot. Never publish uncommitted work.
    pg = getattr(store._conn, "pg", None) is not None
    with store._read_core(short=not pg) as db:
        if pg and db is not store._conn:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield db, True
        elif db.in_transaction:
            yield db, False
        else:
            db.execute("BEGIN")
            try:
                yield db, True
            finally:
                db.rollback()


class RatingBoard:
    """At most one public index per desk and one builder per PlatformStore."""

    def __init__(self):
        self._desks: dict[str, _Desk] = {}
        self._slots = threading.BoundedSemaphore(_MAX_IN_FLIGHT)
        self._lock = threading.Lock()

    @contextmanager
    def _admit(self, store):
        # Limit waiting requests before opening any DB sessions. HTTP and MCP
        # use this same gate, including work left by disconnected clients.
        def busy():
            return StoreError("rating_board_busy", "Rating board busy, retry shortly.",
                              status=429, details={"retry_after_seconds": 2})

        if not self._slots.acquire(blocking=False):
            raise busy()
        try:
            nested = store._tx_thread == threading.get_ident()
            if not self._lock.acquire(timeout=0 if nested else _WAIT_SECONDS):
                raise busy()
            try:
                yield
            finally:
                self._lock.release()
        finally:
            self._slots.release()

    def _public_tasks(self, db, desks, desk, summaries, cacheable):
        versions = _versions(db, desks, desk)
        routes, hard = _inputs(db, desk)
        cache = self._desks if cacheable else {}
        for removed in cache.keys() - desks.keys():
            del cache[removed]
        for slug in desks:
            if desk and slug != desk:
                continue
            feeds = routes.get(slug, [])
            flags = hard.get(slug, set())
            version = (versions.get(slug), feeds, flags)
            entry = cache.get(slug)
            # Only presence of a rating affects battle power. Counts, stars and
            # label configuration are read afresh, independently of the index.
            if (entry is None or entry.version != version
                    or any(t.rated != (t.task_id in summaries) for t in entry.tasks)):
                entry = _Desk(version, _build_desk(db, slug, feeds, flags, summaries))
                cache[slug] = entry
            yield from entry.tasks

    def read(self, store, *, desk, status, label, rarity, q, sort, limit, offset,
             caller_identity_key, caller_rater_type):
        with self._admit(store), _snapshot(store) as (db, cacheable):
            cfg, _ = ratings.get_label_config_on_conn(db)
            desks = {
                r["slug"]: {
                    "slug": r["slug"],
                    "title_zh": r["title_zh"] or r["slug"],
                    "title_en": r["title_en"] or r["title_zh"] or r["slug"],
                }
                for r in db.execute(
                    """SELECT slug, title_zh, title_en FROM desks WHERE visibility = 'public'
                       ORDER BY CASE WHEN slug = 'goldbach' THEN 0 ELSE 1 END, slug"""
                )
            }
            summaries = ratings.summaries_on_conn(db, desk=desk or None, config=cfg)
            tasks = self._public_tasks(db, desks, desk, summaries, cacheable)
            page, total, stats = _select(tasks, summaries, status=status, label=label,
                                         rarity=rarity, q=q, sort=sort, limit=limit, offset=offset)
            items = _page_items(db, page, desks, summaries, cfg, caller_identity_key, caller_rater_type)
            return {
                "total": total, "limit": limit, "offset": offset, "sort": sort,
                "stats": stats, "label_config": cfg, "desks": list(desks.values()), "items": items,
            }


def _select(tasks, summaries, *, status, label, rarity, q, sort, limit, offset):
    needle = q.encode("utf-8", "surrogatepass")
    labels = dict.fromkeys(ratings.LABEL_DEFINITIONS, 0)
    rarities = dict.fromkeys(battle_ratings.RARITY_ORDER, 0)
    seq = total = rated = stars = humans = ais = 0
    matches = []
    for task in tasks:
        if status != "all" and task.status != status:
            continue
        seq += 1
        if needle and needle not in task.search:
            continue
        summary = summaries.get(task.task_id)
        key = summary["label_key"] if summary else "none"
        tier = task.battle["rarity"]
        labels[key] += 1
        rarities[tier] += 1
        if summary:
            rated += 1
            humans += summary["human_count"]
            ais += summary["ai_count"]
            stars += sum(int(s) * n for s, n in summary["distribution"].items())

        if label not in ("", "all", key) or rarity not in ("all", tier):
            continue
        if sort != "order" or offset <= total < offset + limit:
            matches.append((seq, task))
        total += 1

    # Stable sorts preserve original order on ties. The default order only
    # collects page-sized references, regardless of the number of matches.
    if sort != "order":
        def sort_key(pair):
            task = pair[1]
            if sort in ("power_desc", "power_asc"):
                return task.battle["power"] * (-1 if sort == "power_desc" else 1)
            summary = summaries.get(task.task_id) or {}
            count = summary.get("rating_count", 0)
            if sort == "count_desc":
                return -count
            if sort == "recent":
                stamp = summary.get("last_rated_at") or 0
                return (not stamp, -stamp)
            avg = summary.get("avg_stars") or 0
            return (not count, avg if sort == "rating_asc" else -avg, -count)

        matches.sort(key=sort_key)
        matches = matches[offset:offset + limit]
    count = humans + ais
    return matches, total, {
        "total_tasks": sum(labels.values()),
        "rated_tasks": rated,
        "total_ratings": count,
        "human_ratings": humans,
        "ai_ratings": ais,
        "overall_avg_stars": round(stars / count, 2) if count else None,
        "label_counts": labels,
        "rarity_counts": rarities,
    }


def _page_items(db, page, desks, summaries, cfg, identity, rater_type):
    if not page:
        return []
    ids = [task.task_id for _, task in page]
    marks = ",".join("?" for _ in ids)
    settled_sql = _task_reads.settled_at_sql(hasattr(db, "pg"), "t")
    rows = {
        r["id"]: r
        for r in db.execute(
            f"""SELECT t.id, t.desk, t.route_id, t.origin, t.points_base, t.opened_at,
                       t.updated_at, t.metadata_json,
                       CASE WHEN t.status = 'open' THEN NULL ELSE {settled_sql} END AS _settled_at
                FROM tasks t JOIN desks d ON d.slug = t.desk
                WHERE t.visibility = 'public' AND d.visibility = 'public' AND t.id IN ({marks})""",
            ids,
        )
    }
    mine = {}
    if identity and ratings.conn_has_table(db):
        for row in db.execute(
            f"""SELECT * FROM task_ratings
                WHERE identity_key = ? AND rater_type = ? AND deleted_at IS NULL
                  AND task_id IN ({marks}) ORDER BY updated_at DESC, id DESC""",
            [identity, rater_type, *ids],
        ):
            if row["task_id"] not in mine:
                mine[row["task_id"]] = ratings._format_self_rating(row)

    now = int(time.time())
    items = []
    for seq, task in page:
        row = rows[task.task_id]
        desk = desks[row["desk"]]
        meta = ratings._parse_task_metadata(row["metadata_json"])
        zh, en = ratings._extract_task_plain(meta)
        opened = int(row["opened_at"] or now)
        end = now if task.status == "open" else int(row["_settled_at"] or row["updated_at"] or opened)
        points = max(1, int(row["points_base"] or 1)) + max(0, end - opened) // _task_reads.POINT_STEP_SECONDS
        items.append({
            "order_index": seq,
            "task_id": task.task_id,
            "desk": desk["slug"],
            "desk_title_zh": desk["title_zh"],
            "desk_title_en": desk["title_en"],
            "route_id": str(row["route_id"] or ""),
            "role": ratings._extract_task_role(meta),
            "status": task.status,
            "origin": str(row["origin"] or "seed"),
            "plain_zh": zh,
            "plain_en": en,
            "points": points,
            "challenge_only": ratings._extract_task_challenge_only(meta),
            "source": ratings._extract_task_source(meta),
            "rating_summary": summaries.get(task.task_id) or ratings.empty_rating_summary(config=cfg),
            "battle_rating": copy.deepcopy(task.battle),
            "my_rating": mine.get(task.task_id),
        })
    return items
