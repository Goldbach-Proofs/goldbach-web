"""Scoped ProofMesh integration. Only Desk verdicts determine the amount to distribute."""

import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from fractions import Fraction

from .protocol import canonical_handle, error, positive_id

PREFIX = "/api/internal/proofmesh/"
REPORTS = """CREATE TABLE IF NOT EXISTS proofmesh_reports(
    lease_id INTEGER PRIMARY KEY, active INTEGER NOT NULL, hours INTEGER NOT NULL)"""
DISTRIBUTIONS = """CREATE TABLE IF NOT EXISTS proofmesh_distributions(
    receipt TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at INTEGER NOT NULL)"""


def has_distributions(conn):
    if hasattr(conn, "has_proofmesh"):
        return conn.has_proofmesh()
    return bool(conn.execute("PRAGMA table_info(proofmesh_distributions)").fetchone())


def has_reports(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='proofmesh_reports'").fetchone() is not None


def may_report(db, uid, action, lease, now):
    """Under the activity write lock. Never adopt or switch a personal lease."""
    if not has_reports(db):
        return False
    row = db.execute(
        """SELECT l.lease_id,p.active FROM task_display_leases l
        LEFT JOIN proofmesh_reports p USING(lease_id) WHERE github_uid=? AND expires_at>?""",
        (uid, now),
    ).fetchone()
    if action == "register":
        return not row or bool(row[1])
    return bool(row and row[0] == lease and row[1])


def mark_source(db, lease, hours, delegated):
    # A personal takeover retains the earned prefix, never future personal hours.
    if delegated:
        if not hours:
            db.execute(
                "INSERT OR IGNORE INTO proofmesh_reports(lease_id,active,hours) VALUES (?,1,0)", (lease,)
            )
            return
        db.execute("UPDATE proofmesh_reports SET hours=? WHERE lease_id=? AND hours<?", (hours, lease, hours))
    elif has_reports(db):
        db.execute("UPDATE proofmesh_reports SET active=0 WHERE lease_id=? AND active=1", (lease,))


def heartbeat(app, body, now):
    renew = body.get("renew", [])
    starts = body.get("start", [])
    if (
        not isinstance(renew, list)
        or not isinstance(starts, list)
        or not 1 <= len(renew) + len(starts) <= 100
    ):
        return error(400, "bad_batch")
    if not all(positive_id(x) for x in renew) or len(set(renew)) != len(renew):
        return error(400, "bad_renewals")
    entries = []
    for item in starts:
        if not isinstance(item, dict) or not isinstance(item.get("desk"), str):
            return error(400, "bad_start")
        uid, handle = item["uid"], canonical_handle(item["handle"])
        if not positive_id(uid) or not handle or not isinstance(item["gap"], str):
            return error(400, "bad_identity")
        if "lease_id" in item and not positive_id(item["lease_id"]):
            return error(400, "invalid_lease_id")
        entries.append((uid, handle, item["desk"], "switch" if "lease_id" in item else "register", item))
    leases = {}
    if renew:
        desk = app.DESK
        lifecycle = getattr(desk, "three_db_lifecycle", None)
        source = lifecycle.activity_reader() if lifecycle else closing(sqlite3.connect(desk.display_db))
        with source as db:
            if not has_reports(db):
                return error(503, "migration_required")
            marks = ",".join("?" for _ in renew)
            leases = {
                row[0]: tuple(row[1:])
                for row in db.execute(
                    f"""
                SELECT l.lease_id,l.github_uid,l.handle,l.desk FROM task_display_leases l
                JOIN proofmesh_reports p USING(lease_id)
                WHERE p.active=1 AND l.lease_id IN ({marks})""",
                    renew,
                )
            }
        for lease, (uid, handle, slug) in leases.items():
            entries.append((uid, handle, slug, "renew", {"lease_id": lease}))
    if len({row[0] for row in entries}) != len(entries):
        return error(400, "duplicate_uid")
    changes = {}
    invalidate = set()
    for uid, handle, slug, action, item in entries:
        desk = app.DESKS.get(slug)
        if desk is None:
            changes[uid] = {"error": "unknown_desk"}
            continue
        status, reply = desk.display_lease(action, item, None, now, realtime=True, delegated=(uid, handle))
        if status != 200:
            changes[uid] = {"error": reply.get("error", "inactive")}
            continue
        # Repeat the latest award briefly in case the first response was lost.
        recent_award = reply["credited_hours"] and reply["next_bonus_at"] - now > 3480
        if action != "renew" or reply["credited_now"] or recent_award:
            changes[uid] = {k: reply[k] for k in ("lease_id", "credited_hours", "next_bonus_at")}
        if reply["credited_now"]:
            invalidate.add(slug)
    for slug in invalidate:
        app.invalidate_desk_cache(app.DESKS[slug], soft=True)
    result = {"ok": True}
    if changes:
        result["changes"] = changes
    if missing := sorted(set(renew) - leases.keys()):
        result["inactive"] = missing
    return 200, result


def validate(body, team):
    if set(body) != {"desk", "gap", "submission_id", "run_id", "version", "total", "members"}:
        raise ValueError()
    if body["version"] != 1 or not positive_id(body["run_id"]) or not isinstance(body["submission_id"], str):
        raise ValueError()
    total = body["total"]
    members = body["members"]
    if not positive_id(total) or not isinstance(members, list) or len(members) > 1000:
        raise ValueError()
    seen = {team}
    names = set()
    for uid, handle, weight in members:
        if (
            not positive_id(uid)
            or uid in seen
            or not handle
            or canonical_handle(handle) != handle
            or handle in names
            or not positive_id(weight)
        ):
            raise ValueError()
        total -= weight
        seen.add(uid)
        names.add(handle)
    if total < 0:
        raise ValueError()


def awards(body, amount):
    return {
        str(uid): -(-amount.numerator * weight // (amount.denominator * body["total"]))
        for uid, _, weight in body["members"]
    }


def source_rows(desk, conn, now):
    # Join by the actual winning receipt. A pool may contain several submissions by one UID.
    return {
        row[0]: (row[1], row[2], Fraction(row[3], row[4]))
        for row in conn.execute(
            f"""
        {desk._QUALIFIED_ACCEPTANCES_CTE}
        SELECT receipt_id,handle,finished_at,points,1 FROM qualified
        WHERE actor_pos=1 AND receipt_id IS NOT NULL
        UNION ALL SELECT receipt_id,handle,credited_at,numerator,denominator
        FROM posted_reward_shares WHERE credited_at<=?""",
            (now, now),
        )
    }


def distribution(app, body, now, team):
    desk = app.DESKS[body["desk"]]
    validate(body, team)
    receipt = body["submission_id"]
    changed = False
    with desk.transaction(write=True) as conn:
        if not has_distributions(conn):
            return error(503, "migration_required")
        stored = conn.execute(
            "SELECT payload FROM proofmesh_distributions WHERE receipt=?", (receipt,)
        ).fetchone()
        row = conn.execute(
            """SELECT l.reward_pool_id,p.finalized_at,l.verdict FROM goldbach_leases l
             LEFT JOIN reward_pools p ON l.reward_pool_id=p.id
             WHERE l.receipt_id=? AND l.gap=? AND l.run_id=? AND l.github_uid=?
             AND l.kind='prove'""",
            (receipt, body["gap"], body["run_id"], team),
        ).fetchone()
        if not row or row[2] != "ACCEPTED":
            if stored and json.loads(stored[0]) == body:
                return 200, {"state": "no_credit", "awards": {}}
            return error(409, "unverified_submission")
        payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
        if stored:
            prior = json.loads(stored[0])
            before = {u: (h, w) for u, h, w in prior["members"]}
            after = {u: (h, w) for u, h, w in body["members"]}
            if prior["total"] != body["total"] or not before.items() <= after.items():
                return error(409, "snapshot_conflict")
        if row[0] is not None and row[1] is None:
            return 200, {"state": "pending"}
        source = source_rows(desk, conn, now).get(receipt)
        if not source:
            return 200, {"state": "no_credit", "awards": {}}
        if not stored:
            conn.execute(
                "INSERT INTO proofmesh_distributions(receipt,payload,created_at) VALUES (?,?,?)",
                (receipt, payload, now),
            )
            changed = True
        elif stored[0] != payload:
            conn.execute("UPDATE proofmesh_distributions SET payload=? WHERE receipt=?", (payload, receipt))
            changed = True
        _, effective, amount = source
        result = {
            "state": "posted",
            "awards": awards(body, amount),
            "effective_at": effective,
            "amount": [amount.numerator, amount.denominator],
        }
    if changed:
        app.invalidate_desk_cache(desk, soft=True)
    return 200, result


def dispatch(app, path, headers, raw):
    key = os.environ.get("GOLDBACH_PROOFMESH_SECRET")
    team = os.environ.get("GOLDBACH_PROOFMESH_UID", "")
    if not key or not team.isdecimal() or not positive_id(int(team)):
        return error(404, "disabled")
    now = int(time.time())
    stamp = headers.get("X-PM-Time", "")
    signed = f"POST\n{path}\n{stamp}\n".encode() + raw
    expected = hmac.new(key.encode(), signed, hashlib.sha256).hexdigest()
    if not (
        stamp.isdecimal()
        and abs(now - int(stamp)) <= 15
        and hmac.compare_digest(expected, headers.get("X-PM-Signature", ""))
    ):
        return error(401, "invalid_signature")
    body = json.loads(raw)
    if not isinstance(body, dict):
        return error(400, "bad_request")
    if path == PREFIX + "heartbeat":
        return heartbeat(app, body, now)
    return distribution(app, body, now, int(team))


def install_scoped(db):
    """Offline bootstrap, with activity attached as act."""
    db.execute("""CREATE TABLE IF NOT EXISTS proofmesh_distributions(
        desk TEXT NOT NULL REFERENCES desks(slug), receipt TEXT NOT NULL,
        payload TEXT NOT NULL, created_at INTEGER NOT NULL, PRIMARY KEY(desk, receipt))""")
    db.execute(REPORTS.replace("proofmesh_reports", "act.proofmesh_reports"))


def transfers(desk, conn, now):
    if not has_distributions(conn):
        return []
    rows = conn.execute("SELECT receipt,payload FROM proofmesh_distributions").fetchall()
    if not rows:
        return []
    sources = source_rows(desk, conn, now)
    result = []
    for receipt, payload in rows:
        if receipt not in sources:
            continue
        owner, at, amount = sources[receipt]
        body = json.loads(payload)
        payments = awards(body, amount)
        allocated = sum(weight for _, _, weight in body["members"])
        outgoing = amount * allocated / body["total"]
        # Derive both sides from the same source, including later verdict corrections.
        entries = [(owner, -float(outgoing))]
        entries.extend((handle, payments[str(uid)]) for uid, handle, _ in body["members"])
        for handle, points in entries:
            recent = at >= now - 3600
            result.append(
                {
                    "handle": handle,
                    "points": points,
                    "accepted": 0,
                    "cuts": 0,
                    "latest_accepted_at": at,
                    "hour_accepted": 0,
                    "hour_cuts": 0,
                    "hour_points": points if recent else 0,
                    "hour_latest": at if recent else None,
                }
            )
    return result


def attribute(ranked, rows, heartbeat):
    by_name = {r["handle"].lower(): r for r in ranked}
    for name, row in by_name.items():
        for prefix in ("", "hour_"):
            row[prefix + "pm_heartbeat"] = heartbeat.get(name, {}).get(prefix + "proofmesh", 0)
            row[prefix + "pm_solve"] = 0
    for item in rows:
        if item["points"] > 0:
            row = by_name[item["handle"].lower()]
            row["pm_solve"] += item["points"]
            row["hour_pm_solve"] += item["hour_points"]


def labels(row, prefix):
    solve = row[prefix + "pm_solve"]
    heartbeat = row[prefix + "pm_heartbeat"]
    if not solve and not heartbeat:
        return {}
    return {
        "proofmesh_points": solve + heartbeat,
        "proofmesh_solve_points": solve,
        "proofmesh_heartbeat_points": heartbeat,
    }
