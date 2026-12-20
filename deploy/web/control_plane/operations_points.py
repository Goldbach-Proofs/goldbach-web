"""Read-only, source-separated credit reports. Never sum overlapping ledgers."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction
from typing import NamedTuple

from .. import impact
from ..desk.scoring import ScoringMixin, reductions
from ..three_db_guard import connect_service
from . import console, operations, operations_settings
from .errors import StoreError
from .store import _conn_has_hard_flag_tables


class _Filters(NamedTuple):
    start: int
    now: int
    threshold: int
    handle: str
    desk: str
    mode: str
    limit: int
    offset: int


def _platform(db):
    # Same eligibility as PlatformStore.rankings. A task flag can also have a
    # mirror in point_adjustments. It belongs once in each independent view.
    sql = """
        SELECT 'submission',desk,handle,task_id,finished_at,points_awarded,1,id
        FROM submissions WHERE state='accepted'
    """
    if _conn_has_hard_flag_tables(db):
        sql += """
            UNION ALL
            SELECT 'flag',desk,flagger_handle,task_id,points_awarded_at,points_awarded,1,CAST(id AS TEXT)
            FROM task_hard_flags WHERE status='approved' AND points_awarded>0
        """
    return sql


# Preserve the full approval history until ranking is complete, including
# anonymous first solvers and awards before the requested report window.
_DESK = f"""
    SELECT CASE WHEN position=1 THEN 'first' ELSE 'independent' END, ?,handle,gap,finished_at,
           points,1,CAST(position AS TEXT) FROM qualified WHERE actor_pos=1
    UNION ALL
    SELECT 'share',?,handle,gap,credited_at,numerator,denominator,CAST(run_id AS TEXT)
    FROM posted_reward_shares
    UNION ALL
    SELECT 'cut',?,l.handle,l.gap,l.finished_at,{reductions.CREDIT_POINTS},1,CAST(l.run_id AS TEXT)
    {reductions.AWARDED_CUTS}
    UNION ALL
    SELECT 'adjustment',?,handle,gap,effective_at,points,1,CAST(id AS TEXT) FROM point_adjustments
"""
_HEARTBEAT = """
    SELECT 'heartbeat',desk,handle,gap,credited_at,points,1,CAST(id AS TEXT)
    FROM display_heartbeat_credits
"""
_IMPACT = f"""
    SELECT 'impact',
           COALESCE(
               json_extract(value_json,'$.desk'),
               CASE WHEN instr(note,':')>0 THEN substr(note,1,instr(note,':')-1) ELSE '' END
           ),
           json_extract(value_json,'$.handle'),
           COALESCE(
               json_extract(value_json,'$.task_id'),
               CASE WHEN instr(note,':')>0 THEN substr(note,instr(note,':')+1) ELSE note END
           ),
           CAST(json_extract(value_json,'$.credited_at') AS BIGINT),
           CAST(json_extract(value_json,'$.numerator') AS BIGINT),
           CAST(json_extract(value_json,'$.denominator') AS BIGINT),key
    FROM control_plane_settings WHERE {impact._REWARD_FILTER}
"""


def _rows(db, source, args, report: _Filters, *, prefix="WITH"):
    start, now, threshold, handle, desk, mode, limit, offset = report
    filters = ["stamp BETWEEN ? AND ?"]
    params = [*args, start, now]
    if handle:
        filters.append("lower(handle)=lower(?)")
        params.append(handle)
    if desk:
        filters.append("desk=?")
        params.append(desk)
    if mode == "large":
        filters.append("abs(num)>=den*?")
        params.append(threshold)
    elif mode == "negative":
        filters.append("num<0")
    elif mode == "zero":
        filters.append("num=0")
    # Aggregate by denominator so split awards retain exact fractional values.
    # Include the page in the same snapshot, even for out-of-range offsets.
    return db.execute(f"""
        {prefix} ledger(kind,desk,handle,task,stamp,num,den,ref) AS ({source}),
        entries AS (SELECT * FROM ledger WHERE {' AND '.join(filters)}),
        page AS (
            SELECT * FROM entries ORDER BY stamp DESC,kind,desk,task,handle,ref LIMIT ? OFFSET ?
        )
        SELECT (stamp-?)/86400 AS slot,kind,den,COUNT(*),
               SUM(CASE WHEN num>0 THEN num ELSE 0 END),
               SUM(CASE WHEN num<0 THEN num ELSE 0 END),
               COUNT(*) FILTER (WHERE abs(num)>=den*?), COUNT(*) FILTER (WHERE num=0),
               CAST(NULL AS BIGINT),NULL,NULL,NULL,NULL
        FROM entries GROUP BY 1,kind,den
        UNION ALL
        SELECT -1,kind,den,1,num,0,0,0,stamp,desk,handle,task,ref FROM page
        ORDER BY 9 DESC,2,10,12,11,13
    """, (*params, limit, offset, start, threshold)).fetchall()


def _read(store, app, ledger, report: _Filters):
    desk = report.desk
    if ledger == "desk":
        mounted = getattr(app, "DESKS", {}).get(desk)
        if mounted is None:
            raise StoreError("desk_not_found", "请指定已挂载的研究桌。", status=404)
        with mounted.transaction() as db:
            return _rows(db, _DESK, (report.now, desk, desk, desk, desk), report,
                         prefix=ScoringMixin.qualified_acceptances_cte() + ",")
    if ledger == "heartbeat":
        lifecycle = getattr(store, "three_db_lifecycle", None)
        display = getattr(getattr(app, "DESKS", {}).get("goldbach"), "display_db", None)
        if lifecycle is None and not display:
            raise StoreError("display_unavailable", "当前实例未挂载心跳积分库。", status=503)
        reader = lifecycle.activity_reader() if lifecycle else closing(connect_service(display, read_only=True))
        with reader as db:
            return _rows(db, _HEARTBEAT, (), report)
    with store._read_core() as db:
        if ledger == "impact":
            if not impact.tables_ready(db):
                raise StoreError("impact_unavailable", "当前实例未启用影响分。", status=503)
            return _rows(db, _IMPACT, impact._REWARD_PARAMS, report)
        return _rows(db, _platform(db), (), report)


def points(store, app, query):
    ledger = query("ledger", "platform")
    mode = query("mode", "all")
    if ledger not in ("platform", "desk", "heartbeat", "impact") or mode not in ("all", "large", "negative", "zero"):
        raise StoreError("invalid_filter", "未知的账本或积分筛选方式。")
    start, now, dates = operations.period(query)
    handle, desk = console._filter(query, "handle"), console._filter(query, "desk")
    if ledger == "desk":
        desk = desk or "goldbach"
    limit, offset = console._page(query, 20)
    threshold = operations_settings.settings(store)["values"]["large_award"]
    report = _Filters(start, now, threshold, handle, desk, mode, limit, offset)
    rows = _read(store, app, ledger, report)

    trend = [dict(day=d, count=0, net=Fraction()) for d in dates]
    breakdown = {}
    items = []
    issued = deducted = Fraction()
    total = large = zeros = 0
    for slot, kind, den, count, pos, neg, high, zero, at, slug, name, task, ref in rows:
        if slot == -1:
            items.append(dict(kind=kind, desk=slug, handle=name, task=task, at=at,
                              numerator=int(pos), denominator=den,
                              submission_id=ref if kind == "submission" else None))
            continue
        plus = Fraction(int(pos), den)
        minus = Fraction(int(neg), den)
        issued += plus
        deducted += minus
        total += count
        large += high
        zeros += zero
        category = breakdown.setdefault(kind, dict(kind=kind, count=0, net=Fraction()))
        for bucket in (trend[slot], category):
            bucket["net"] += plus + minus
            bucket["count"] += count
    for bucket in [*trend, *breakdown.values()]:
        bucket["net"] = float(bucket["net"])
    sources = sorted(breakdown.values(), key=lambda row: (-row["count"], row["kind"]))
    return dict(generated_at=now, ledger=ledger, desk=desk, handle=handle, threshold=threshold,
                issued=float(issued), deducted=float(deducted), net=float(issued + deducted),
                total=total, large=large, zeros=zeros, days=trend, sources=sources,
                items=items, limit=limit, offset=offset)
