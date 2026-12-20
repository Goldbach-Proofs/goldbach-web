"""Bounded, read-only operator reports. Daily accounting follows the UTC PV store."""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import time

from .. import storage
from ..desk.protocol import WORKBENCH_WINDOW
from ..desk.workbench import online_counts
from ..three_db_guard import connect_service
from . import console
from .errors import StoreError


DAY = 86400
RANGES = {"7d": 7, "14d": 14, "30d": 30}
_MODEL = "COALESCE(NULLIF(lower(trim(model)),''),'unknown')"
_HARNESS = "COALESCE(NULLIF(lower(trim(harness)),''),'unknown')"


def period(query):
    days = RANGES.get(query("range", "7d"))
    if not days:
        raise StoreError("invalid_range", "请选择 7、14 或 30 天。")
    now = int(time.time())
    start = now - now % DAY - (days - 1) * DAY
    return start, now, [storage.utc_day(start + i * DAY) for i in range(days)]


def _audience(app, dates, handle):
    source = getattr(app, "PAGE_VIEWS_DB", None)
    if source is None:
        return None
    subject = None
    linked = None
    if handle and getattr(app, "ZHIHU", None) and getattr(app, "IP_KEY", None):
        try:
            subject = app.ZHIHU.linked_subject(handle)
            linked = bool(subject)
        except (sqlite3.Error, OSError, ValueError):
            # The identity store can be unavailable independently of the PV store.
            pass
    bounds = dates[0], dates[-1]
    with closing(connect_service(source, read_only=True, timeout=2)) as db:
        db.execute("BEGIN")
        views = dict(db.execute("SELECT day,total FROM page_views_daily WHERE day BETWEEN ? AND ?", bounds))
        visitors = dict(db.execute("""
            SELECT day,COUNT(*) FROM visitor_ips_daily WHERE day BETWEEN ? AND ? GROUP BY day
            UNION ALL SELECT '',COUNT(DISTINCT digest) FROM visitor_ips_daily WHERE day BETWEEN ? AND ?
        """, bounds * 2))
        accounts = {}
        clients = {}
        selected = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='client_views_daily'").fetchone():
            for day, observed, browsers, bots, browser_ips, only_bot_ips in db.execute("""
                SELECT day,SUM(browser+bot+other),SUM(browser),SUM(bot),
                       COUNT(*) FILTER (WHERE length(visitor)>0 AND browser>0),
                       COUNT(*) FILTER (WHERE length(visitor)>0 AND bot>0 AND browser=0 AND other=0)
                FROM client_views_daily WHERE day BETWEEN ? AND ? GROUP BY day
            """, bounds):
                clients[day] = dict(observed=observed, browser_pv=browsers, bot_pv=bots,
                                    browser_ips=browser_ips, only_bot_ips=only_bot_ips)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='account_views_daily'").fetchone():
            for day, observed, users, pv, peak, once in db.execute("""
                SELECT day,SUM(views),COUNT(*) FILTER (WHERE length(account)>0),
                       SUM(views) FILTER (WHERE length(account)>0),
                       MAX(views) FILTER (WHERE length(account)>0),
                       COUNT(*) FILTER (WHERE length(account)>0 AND views=1)
                FROM account_views_daily WHERE day BETWEEN ? AND ? GROUP BY day
            """, bounds):
                accounts[day] = dict(observed=observed, users=users, pv=pv or 0, peak=peak or 0, once=once)
            if subject:
                # One indexed equality per day. No application or API consumer
                # receives an enumeration of user keys.
                for day in accounts:
                    key = storage.account_day_key(app.IP_KEY, day, subject)
                    row = db.execute("SELECT views FROM account_views_daily WHERE day=? AND account=?",
                                     (day, key)).fetchone()
                    selected[day] = row[0] if row else 0
    return {
        "pv": sum(views.values()) if views else None, "uv": visitors[""] if views else None,
        "linked": linked,
        "days": [dict(day=d, pv=views.get(d), uv=visitors.get(d, 0) if d in views else None,
                      accounts=accounts.get(d), clients=clients.get(d), selected=selected.get(d)) for d in dates],
    }


def _agents(store, start, now, dates, handle, limit, offset):
    # An Agent here is an account + normalized model + harness reporting a
    # submission. Multiple submissions, versions or desks do not inflate DAU.
    # An unreported pair contributes to the user/submission counts only.
    where = " AND lower(handle)=lower(?)" if handle else ""
    params = (start, start, now, *((handle,) if handle else ()), limit, offset)
    full_hour = _billing_cutoff(store, now)
    with store._read_core() as db:
        rows = db.execute(f"""
            WITH events AS (
                SELECT (created_at-?)/86400 AS slot,actor_id,handle,created_at,state,points_awarded,
                       {_MODEL} AS model, {_HARNESS} AS harness
                FROM submissions WHERE created_at BETWEEN ? AND ? {where}
            ), pairs AS (
                SELECT slot,actor_id,model,harness,MAX(handle) AS handle,MAX(created_at) AS latest,
                       COUNT(*) AS attempts,COUNT(*) FILTER (WHERE state='accepted') AS accepted,
                       SUM(CASE WHEN state='accepted' THEN points_awarded ELSE 0 END) AS points
                FROM events GROUP BY slot,actor_id,model,harness
            ), identified AS (
                SELECT * FROM pairs WHERE model<>'unknown' OR harness<>'unknown'
            ), agents AS (
                SELECT actor_id,model,harness,MAX(handle) AS handle,COUNT(*) AS days,
                       SUM(attempts) AS attempts,SUM(accepted) AS accepted,SUM(points) AS points,MAX(latest) AS latest
                FROM identified GROUP BY actor_id,model,harness
            ), page AS (
                SELECT * FROM agents ORDER BY attempts DESC,latest DESC,handle,model,harness LIMIT ? OFFSET ?
            )
            SELECT slot, COUNT(DISTINCT actor_id), COUNT(*) FILTER (WHERE model<>'unknown' OR harness<>'unknown'),
                   SUM(attempts),SUM(accepted),SUM(points),NULL,NULL,NULL,CAST(NULL AS BIGINT),
                   SUM(attempts) FILTER (WHERE model='unknown' AND harness='unknown')
            FROM pairs GROUP BY slot
            UNION ALL
            SELECT -1,COUNT(DISTINCT actor_id),(SELECT COUNT(*) FROM agents),SUM(attempts),SUM(accepted),
                   SUM(points),NULL,NULL,NULL,NULL,
                   SUM(attempts) FILTER (WHERE model='unknown' AND harness='unknown') FROM pairs
            UNION ALL
            SELECT -2,days,NULL,attempts,accepted,points,handle,model,harness,latest,NULL FROM page
            ORDER BY 1,4 DESC,10 DESC,7,8,9
        """, params).fetchall()
        # A legal single report can approach 2**63. Avoid overflowing
        # SQLite SUM, and preserve exact integers for browser clients.
        tokens = [0] * len(dates)
        reports = [0] * len(dates)
        for created, count in db.execute(f"""
            SELECT created_at,token_usage FROM submissions
            WHERE created_at BETWEEN ? AND ? AND token_usage IS NOT NULL {where}
        """, (start, now, *((handle,) if handle else ()))):
            slot = (created - start) // DAY
            tokens[slot] += count
            reports[slot] += 1
        comparison = _submission_comparison(db, now, handle, full_hour)
    reports.append(sum(reports))
    tokens.append(sum(tokens))
    trend = [dict(day=day, users=0, agents=0, attempts=0, accepted=0, points=0,
                  token_reports=0, reported_tokens=None, unidentified=0) for day in dates]
    items = []
    for slot, users, agents, attempts, accepted, points, name, model, harness, latest, unknown in rows:
        counts = dict(attempts=int(attempts or 0), accepted=int(accepted or 0), points=int(points or 0))
        if slot == -2:
            items.append(dict(handle=name, model=model, harness=harness, days=users, latest=latest, **counts))
            continue
        amount = tokens[slot] if tokens[slot] < 2**53 else str(tokens[slot])
        usage = dict(token_reports=reports[slot], reported_tokens=amount if reports[slot] else None,
                     unidentified=int(unknown or 0))
        if slot == -1:
            summary = dict(users=users, agents=agents, **counts)
            telemetry = usage
        else:
            trend[slot].update(users=users, agents=agents, **counts, **usage)
    return dict(summary=summary, telemetry=telemetry, comparison=comparison,
                days=trend, items=items, limit=limit, offset=offset)


def _billing_cutoff(store, now):
    """Use the same completed-hour boundary as the traffic page across a tick."""
    try:
        path = console._resolve_traffic_snapshot_path(store)
        if path:
            stamp = int(json.loads(path.read_bytes())["collected_at"])
            if 0 < stamp <= now and (stamp + 28800) // DAY == (now + 28800) // DAY:
                return stamp // 3600 * 3600
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return now // 3600 * 3600


def _submission_comparison(db, now, handle, full_hour):
    """Deduplicate inside each window. Never subtract or sum daily unique counts."""
    utc = now // DAY * DAY
    beijing = (now + 28800) // DAY * DAY - 28800
    result = {}
    # Today's UTC cards include events in the current second. The billing
    # comparison only includes completed Beijing hours, matching traffic().
    for name, start, end in (("utc", utc, now + 1), ("cst", beijing, full_hour)):
        window = result[name] = {"start": start, "end": end}
        for key in ("today", "yesterday"):
            window[key] = dict(agents=0, users=0, attempts=0, accepted=0, points=0,
                               unidentified=0, frequent_agents=0, frequent_attempts=0)
        if start == end:
            continue
        where = " AND lower(handle)=lower(?)" if handle else ""
        rows = db.execute(f"""
            WITH events AS (
                SELECT CASE WHEN created_at>=? THEN 1 ELSE 0 END AS current_day,
                       actor_id,{_MODEL} AS model,{_HARNESS} AS harness,state,points_awarded
                FROM submissions WHERE ((created_at>=? AND created_at<?) OR
                                        (created_at>=? AND created_at<?)) {where}
            ), pairs AS (
                SELECT current_day,actor_id,(model<>'unknown' OR harness<>'unknown') AS known,
                       COUNT(*) AS attempts,COUNT(*) FILTER (WHERE state='accepted') AS accepted,
                       SUM(CASE WHEN state='accepted' THEN points_awarded ELSE 0 END) AS points
                FROM events GROUP BY current_day,actor_id,model,harness
            )
            SELECT current_day,COUNT(DISTINCT actor_id),COUNT(*) FILTER (WHERE known),
                   SUM(attempts),SUM(accepted),SUM(points),SUM(attempts) FILTER (WHERE NOT known),
                   COUNT(*) FILTER (WHERE known AND attempts>=10),SUM(attempts) FILTER (WHERE known AND attempts>=10)
            FROM pairs GROUP BY current_day
        """, (start, start, end, start-DAY, end-DAY, *((handle,) if handle else ()))).fetchall()
        for today, users, agents, attempts, accepted, points, unknown, frequent, volume in rows:
            window["today" if today else "yesterday"].update(
                users=users, agents=agents, attempts=int(attempts), accepted=int(accepted), points=int(points),
                unidentified=int(unknown or 0), frequent_agents=frequent, frequent_attempts=int(volume or 0),
            )
    return result


def activity(store, app, query):
    start, now, dates = period(query)
    handle = console._filter(query, "handle")
    limit, offset = console._page(query, 15)
    try:
        audience = _audience(app, dates, handle)
    except (sqlite3.Error, OSError, ValueError):
        # Do not make submission activity depend on an optional telemetry store.
        audience = None
    online = None
    if not handle and getattr(app, "DESKS", None):
        try:
            instances, users = online_counts(app.DESKS, now)
            online = dict(instances=instances, users=users, seconds=WORKBENCH_WINDOW)
        except (sqlite3.Error, OSError, ValueError):
            pass
    return dict(generated_at=now, audience=audience, handle=handle, online=online,
                activity=_agents(store, start, now, dates, handle, limit, offset))


def agent(store, query):
    """Inspect one reported Agent without reading any visitor or account keys."""
    start, now, dates = period(query)
    handle, model, harness = (console._filter(query, field) for field in ("handle", "model", "harness"))
    if not all((handle, model, harness)) or model.lower() == harness.lower() == "unknown":
        raise StoreError("invalid_agent", "请指定账号、模型和工具。")
    with store._read_core() as db:
        rows = db.execute(f"""
            SELECT (created_at-?)/86400 AS slot, COUNT(*),
                   COUNT(*) FILTER (WHERE state='accepted'), COUNT(*) FILTER (WHERE state='rejected'),
                   COUNT(*) FILTER (WHERE state='error'), COUNT(*) FILTER (WHERE state IN ('queued','running')),
                   SUM(CASE WHEN state='accepted' THEN points_awarded ELSE 0 END)
            FROM submissions
            WHERE created_at BETWEEN ? AND ? AND lower(handle)=lower(?)
              AND {_MODEL}=lower(?) AND {_HARNESS}=lower(?)
            GROUP BY 1 ORDER BY 1 DESC
        """, (start, start, now, handle, model, harness)).fetchall()
    return dict(generated_at=now, days=[
        dict(day=dates[slot], attempts=n, accepted=ok, rejected=rejected, errors=errors,
             pending=pending, other=n-ok-rejected-errors-pending, points=int(points))
        for slot, n, ok, rejected, errors, pending, points in rows
    ])


def load(app):
    metrics = getattr(app, "METRICS", None)
    if metrics is None:
        raise StoreError("metrics_unavailable", "此实例暂未接入请求指标。", status=503)
    return dict(generated_at=int(time.time()), **metrics.request_window())
