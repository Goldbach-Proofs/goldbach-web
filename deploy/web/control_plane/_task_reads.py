"""Read-only task catalogue queries shared by the list and detail views."""

from __future__ import annotations

import json
from typing import Any, NamedTuple


_SOURCE = "FROM tasks t JOIN desks d ON d.slug=t.desk"
_SUMMARY = ("t.id, t.desk, t.status, t.statement_sha256, t.updated_at, "
            "t.points_base, t.opened_at, t.depends_on_json")
PUBLIC_FLAG_FIELDS = ("id", "task_id", "desk", "status", "reason_short", "flagger_handle",
                      "model", "harness", "created_at", "reviewed_at")
PROOF_FIELDS = ("module", "entry_file", "entry_sha256", "decl_name", "verified_at", "submission_id")
VALID_SORTS = ("points_desc", "points_asc", "newest", "updated_desc")

# Mirror PlatformStore._calc_task_points. An absent/zero opening means now.
# Non-open tasks freeze at their immutable settlement time: verified_proofs.verified_at
# when resolved by a proof, else metadata_json.settled_at, else updated_at.
# Integer division is exact after clamping negative elapsed time.
POINT_STEP_SECONDS = 180


def _meta_settled_sql(pg: bool, alias: str = "t") -> str:
    if pg:
        return (
            f"CASE WHEN {alias}.metadata_json LIKE '%settled_at%' "
            f"AND (NULLIF({alias}.metadata_json, '')::jsonb ->> 'settled_at') ~ '^[0-9]+$' "
            f"THEN NULLIF((NULLIF({alias}.metadata_json, '')::jsonb ->> 'settled_at')::bigint, 0) "
            f"ELSE NULL END"
        )
    return (
        f"CASE WHEN {alias}.metadata_json LIKE '%settled_at%' AND json_valid({alias}.metadata_json) "
        f"THEN NULLIF(CAST(json_extract({alias}.metadata_json, '$.settled_at') AS INTEGER), 0) "
        f"ELSE NULL END"
    )


def settled_at_sql(pg: bool, alias: str = "t", *, vp_alias: str | None = None) -> str:
    """Return SQL expression for a non-open task's immutable settlement timestamp."""
    meta_settled = _meta_settled_sql(pg, alias)
    if vp_alias:
        return (
            f"COALESCE("
            f"NULLIF({vp_alias}.verified_at, 0), "
            f"{meta_settled}, "
            f"NULLIF({alias}.updated_at, 0))"
        )
    return (
        f"COALESCE("
        f"(SELECT NULLIF(vp.verified_at, 0) FROM verified_proofs vp "
        f"WHERE vp.module = {alias}.resolved_module AND {alias}.resolved_module != ''), "
        f"{meta_settled}, "
        f"NULLIF({alias}.updated_at, 0))"
    )


def _points_sql(pg: bool, *, open_only: bool = False, vp_alias: str | None = None) -> str:
    if open_only:
        return (
            f"MAX(1, COALESCE(t.points_base, 1)) + "
            f"COALESCE(MAX(0, (? - COALESCE(NULLIF(t.opened_at, 0), ?)) / {POINT_STEP_SECONDS}), 0)"
        )
    settled = settled_at_sql(pg, "t", vp_alias=vp_alias)
    return (
        f"MAX(1, COALESCE(t.points_base, 1)) + "
        f"COALESCE(MAX(0, (CASE WHEN t.status='open' THEN ? ELSE {settled} END "
        f"- COALESCE(NULLIF(t.opened_at, 0), ?)) / {POINT_STEP_SECONDS}), 0)"
    )


_POINTS = _points_sql(False)


def _challenge_only_expr(pg: bool) -> str:
    """Extract the boolean challenge_only flag without transferring metadata_json."""
    if pg:
        return (
            "(CASE WHEN t.metadata_json LIKE '%challenge_only%' "
            "THEN COALESCE((NULLIF(t.metadata_json, '')::jsonb ->> 'challenge_only') = 'true', FALSE) "
            "ELSE FALSE END)"
        )
    return (
        "(CASE WHEN t.metadata_json LIKE '%challenge_only%' AND json_valid(t.metadata_json) "
        "AND json_extract(t.metadata_json, '$.challenge_only') IN (1, 'true') "
        "THEN 1 ELSE 0 END)"
    )


def _exclude_challenges_clause(pg: bool) -> str:
    if pg:
        return f"NOT {_challenge_only_expr(True)}"
    return f"{_challenge_only_expr(False)} = 0"


def _sort_spec(
    sort: str,
    *,
    pg: bool = False,
    open_only: bool = False,
    vp_alias: str | None = None,
) -> tuple[str, str, bool]:
    """Return (sql_expr, sql_dir, uses_points_args) for a validated sort key."""
    if sort == "points_desc":
        return _points_sql(pg, open_only=open_only, vp_alias=vp_alias), "DESC", True
    if sort == "points_asc":
        return _points_sql(pg, open_only=open_only, vp_alias=vp_alias), "ASC", True
    if sort == "newest":
        return "COALESCE(NULLIF(t.opened_at, 0), t.created_at, 0)", "DESC", False
    if sort == "updated_desc":
        return "COALESCE(t.updated_at, 0)", "DESC", False
    raise ValueError(f"unsupported task sort: {sort!r}")


def _readiness(db, deps: str) -> str:
    """Resolve prerequisites globally. A refutation outranks any missing proof."""
    pg = hasattr(db, "pg")
    items = f"json_array_elements_text(NULLIF({deps}, '')::json)" if pg else f"json_each({deps})"
    return f"""
        SELECT COALESCE(MAX(CASE WHEN dep.status='refuted' THEN 2
                                 WHEN dep.status='proved' THEN 0 ELSE 1 END), 0) AS readiness
        FROM {items} AS item LEFT JOIN tasks dep ON dep.id=item.value
    """


class TaskCounts(NamedTuple):
    total: int
    excluded_challenge_count: int = 0


def _postgres_ranked_ids(db, where, args, ready_only, offset, limit, *,
                         sort: str = "points_desc", open_only: bool = False,
                         exclude_challenges: bool = False) -> tuple[TaskCounts, list[str]]:
    # Separate dependency-free tasks (~89% of the open catalogue) from the
    # small subset that needs LATERAL JSON expansion + dependency joins + GROUP BY.
    # For non-open points sorts, LEFT JOIN verified_proofs once instead of running a
    # correlated subquery per row (up to 39k PK lookups per full-catalogue query).
    needs_vp_join = (not open_only) and sort in ("points_desc", "points_asc")
    sort_expr, sort_dir, _ = _sort_spec(
        sort, pg=True, open_only=open_only, vp_alias="vp" if needs_vp_join else None
    )
    source = (
        f"{_SOURCE} LEFT JOIN verified_proofs vp "
        f"ON t.status != 'open' AND t.resolved_module != '' AND vp.module = t.resolved_module"
        if needs_vp_join
        else _SOURCE
    )
    # Classify only authorized candidates. Keep the flag through readiness so the
    # two counts describe the same snapshot, even for empty or past-end pages.
    excluded = _challenge_only_expr(True) if exclude_challenges else "FALSE"
    ranked_sql = f"""
        WITH candidates AS MATERIALIZED (
            SELECT t.id COLLATE "C" AS id, t.depends_on_json, {sort_expr} AS sort_key,
                   {excluded} AS excluded
            {source} WHERE {where}
        ), dep_ranked AS (
            SELECT t.id, t.sort_key, t.excluded,
                   MAX(CASE WHEN item.ord IS NULL THEN 0
                            WHEN dep.status='proved' THEN 0
                            WHEN dep.status='refuted' THEN 2
                            ELSE 1 END) AS readiness
            FROM candidates t
            LEFT JOIN LATERAL json_array_elements_text(
                CASE WHEN t.depends_on_json NOT IN ('[]', '') THEN t.depends_on_json::json END
            ) WITH ORDINALITY item(value, ord) ON TRUE
            LEFT JOIN tasks dep ON dep.id = item.value
            WHERE COALESCE(t.depends_on_json, '') NOT IN ('[]', '')
            GROUP BY t.id, t.sort_key, t.excluded
        ), ranked AS {"MATERIALIZED" if limit is not None else ""} (
            SELECT id, sort_key, excluded, 0 AS readiness
            FROM candidates
            WHERE COALESCE(depends_on_json, '') IN ('[]', '')
            UNION ALL
            SELECT id, sort_key, excluded, readiness
            FROM dep_ranked
        )
    """
    order = f"ORDER BY readiness, sort_key {sort_dir}, id"
    if limit is None:
        condition = "WHERE readiness=0" if ready_only else ""
        rows = db.execute(f"""
            {ranked_sql}
            SELECT id, excluded FROM ranked {condition} {order}
        """, args).fetchall()
        ids = [row[0] for row in rows if not row[1]]
        return TaskCounts(len(ids), len(rows) - len(ids)), ids[offset:] if offset else ids

    needed = min(offset + limit, 2**63 - 1)
    tally = "ranked WHERE readiness=0" if ready_only else "candidates"
    rows = db.execute(f"""
        {ranked_sql}, ready AS MATERIALIZED (
            SELECT id, sort_key, readiness
            FROM ranked WHERE readiness=0 AND NOT excluded
            ORDER BY sort_key {sort_dir}, id
            LIMIT ?
        )
        SELECT total, excluded_challenge_count, id
        FROM (SELECT COUNT(*) FILTER (WHERE NOT excluded) AS total,
                     COUNT(*) FILTER (WHERE excluded) AS excluded_challenge_count
              FROM {tally}) tally
        LEFT JOIN (
            SELECT * FROM (
                SELECT * FROM ready
                UNION ALL
                SELECT id, sort_key, readiness FROM ranked
                WHERE readiness<>0 AND NOT excluded AND NOT ? AND (SELECT COUNT(*) FROM ready) < ?
            ) choices {order} LIMIT ? OFFSET ?
        ) page ON TRUE
        {order}
    """, (*args, needed, ready_only, needed, limit, min(offset, needed))).fetchall()
    return TaskCounts(rows[0][0], rows[0][1]), [row[2] for row in rows if row[2] is not None]


def ranked_ids(store, clauses: list[str], params: list[Any], *, ready_only: bool,
               now: int, offset: int, limit: int | None, exclude_challenges: bool = False,
               sort: str = "points_desc", open_only: bool = False) -> tuple[TaskCounts, list[str]]:
    """Rank narrow rows using one consistent snapshot, even across desks."""
    with store._read_core() as db:
        pg = hasattr(db, "pg")
        sort_expr, sort_dir, uses_points_args = _sort_spec(sort, pg=pg, open_only=open_only)
        where = " AND ".join(clauses) or "TRUE"
        args = (now, now, *params) if uses_points_args else tuple(params)
        if pg:
            return _postgres_ranked_ids(
                db, where, args, ready_only, offset, limit, sort=sort, open_only=open_only,
                exclude_challenges=exclude_challenges,
            )
        # On SQLite, looking up each scattered dependency evicts wide task
        # pages from the page cache. Scan once, including global dependency
        # states but only authorized candidates. Decode and sort off-lock.
        excluded_sql = _challenge_only_expr(False) if exclude_challenges else "0"
        states_json, tasks_json = db.execute(f"""
            SELECT json_group_object(t.id, CASE WHEN t.status='refuted' THEN 2 ELSE 0 END)
                       FILTER (WHERE t.status IN ('proved','refuted')),
                   json_group_array(json_array(t.id, t.depends_on_json, {sort_expr}, {excluded_sql}))
                       FILTER (WHERE d.slug IS NOT NULL AND {where})
            FROM tasks t NOT INDEXED LEFT JOIN desks d ON d.slug=t.desk
        """, args).fetchone()

    states = json.loads(states_json)
    candidates = json.loads(tasks_json)
    del states_json, tasks_json
    ranked = []
    # Repeated prerequisites are common among sibling tasks. Keep this map
    # local to the single snapshot, including negative and refuted results.
    readiness = {"[]": 0, "": 0, None: 0}
    sign = -1 if sort_dir == "DESC" else 1
    excluded_count = 0
    for task_id, deps, sort_val, excluded in candidates:
        rank = readiness.get(deps)
        if rank is None:
            rank = max((states.get(d, 1) for d in json.loads(deps)), default=0)
            readiness[deps] = rank
        if ready_only and rank:
            continue
        if excluded:
            excluded_count += 1
        else:
            ranked.append((rank, sign * int(sort_val or 0), task_id))
    ranked.sort()
    page = ranked[offset:] if limit is None else ranked[offset:offset + limit]
    return TaskCounts(len(ranked), excluded_count), [item[2] for item in page]


def task_rows(db, clauses: list[str], params: list[Any], *, flags: bool, ratings: bool = False, summary: bool = False,
              desk: str | None = None, detail: bool = False, page_ids: list[str] | None = None,
              exclude_challenges: bool = False, open_only: bool = False):
    """Recheck access and compute the page's latest readiness in one statement."""
    pg = hasattr(db, "pg")
    readiness = _readiness(db, "p.depends_on_json")
    fields = ["p.*", f"CASE WHEN p.depends_on_json IN ('[]','') THEN 0 ELSE ({readiness}) END AS _readiness"]
    joins = []
    args = list(params)
    source = _SOURCE
    effective_clauses = list(clauses)
    if exclude_challenges:
        effective_clauses.append(_exclude_challenges_clause(pg))
    if page_ids is not None:
        if pg:
            effective_clauses.append("t.id=ANY(?::text[])")
            args.append(page_ids)
        else:
            # Keep the small page on the outside of the SQLite join. An IN
            # filter can pick the visibility index and rescan the catalogue.
            source = "FROM json_each(?) ids CROSS JOIN tasks t JOIN desks d ON d.slug=t.desk"
            effective_clauses.append("t.id=ids.value")
            args.insert(0, json.dumps(page_ids))
    if flags:
        fields.extend(f"f.{field} AS _flag_{field}" for field in PUBLIC_FLAG_FIELDS)
        # The partial unique index admits at most one active flag per task.
        joins.append("""LEFT JOIN task_hard_flags f ON f.task_id=p.id
                        AND f.status IN ('pending_review','approved')""")
        if desk:
            joins.append("AND f.desk=?")
            args.append(desk)
    if ratings:
        # Verification maturity only needs the existence of a public rating.
        # Use the active-task index without reading any private feedback.
        fields.append("""EXISTS (SELECT 1 FROM task_ratings r WHERE r.task_id=p.id
                         AND r.deleted_at IS NULL AND r.stars BETWEEN 1 AND 5) AS _rated""")
    if detail:
        fields.extend(f"v.{field} AS _proof_{field}" for field in PROOF_FIELDS)
        # Avoid a separate round trip for the common case of no cuts.
        fields.append("EXISTS (SELECT 1 FROM reductions cut WHERE cut.parent_id=p.id) AS _has_cuts")
        joins.append("LEFT JOIN verified_proofs v ON v.module=p.resolved_module AND p.resolved_module!=''")
    settled_col = (
        "CAST(NULL AS INTEGER) AS _settled_at"
        if open_only
        else f"CASE WHEN t.status='open' THEN NULL ELSE {settled_at_sql(pg, 't')} END AS _settled_at"
    )
    columns = (f"{_SUMMARY}, {_challenge_only_expr(pg)} AS _challenge_only, {settled_col}" if summary
               else f"t.*, d.visibility AS _desk_visibility, {settled_col}")
    return db.execute(f"""
        SELECT {', '.join(fields)}
        FROM (SELECT {columns} {source} WHERE {' AND '.join(effective_clauses)}) p
        {' '.join(joins)}
    """, args).fetchall()


def reductions(db, task_id: str):
    """Keep the catalogue ordering, using one premises query for all cuts."""
    cuts = db.execute(
        "SELECT * FROM reductions WHERE parent_id=? ORDER BY created_at DESC", (task_id,)
    ).fetchall()
    if not cuts:
        return []
    ordered = {row["id"]: {**dict(row), "premises": []} for row in cuts}
    for cut_id, child_id in db.execute("""
        SELECT p.reduction_id, p.child_task_id FROM reduction_premises p
        JOIN reductions r ON r.id=p.reduction_id
        WHERE r.parent_id=? ORDER BY p.reduction_id, p.position
    """, (task_id,)):
        # A concurrent insert under READ COMMITTED need not be in this page.
        if cut_id in ordered:
            ordered[cut_id]["premises"].append(child_id)
    return list(ordered.values())
