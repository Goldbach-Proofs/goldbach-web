#!/usr/bin/env python3
"""Record, inspect, or revoke auditable leaderboard point adjustments."""

import argparse
import json
import sqlite3
import sys
import time

if __package__:
    from . import admin_db
    from .desk import canonical_handle
else:
    import admin_db
    from desk import canonical_handle


def open_verdicts(db_path):
    conn = sqlite3.connect(admin_db.legacy_path(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS point_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            handle TEXT NOT NULL,
            github_uid INTEGER,
            points INTEGER NOT NULL,
            reason TEXT NOT NULL,
            gap TEXT,
            run_id INTEGER UNIQUE,
            effective_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS point_adjustments_handle ON point_adjustments(handle);
    """)
    return conn


FIRST_SOLUTION_SQL = """
    WITH accepted AS (
        SELECT goldbach_leases.run_id AS run_id,
               ROW_NUMBER() OVER (
                   PARTITION BY COALESCE(target, goldbach_leases.gap)
                   ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, goldbach_leases.run_id
               ) AS position
        FROM goldbach_leases LEFT JOIN goldbach_resolution_targets USING (gap)
        WHERE kind != 'cut' AND verdict = 'ACCEPTED' AND run_id IS NOT NULL AND finished_at <= ?
    )
    SELECT 1 FROM accepted WHERE run_id = ? AND position = 1
"""

FIRST_SOLUTION_LEGACY_SQL = """
    WITH accepted AS (
        SELECT goldbach_leases.run_id AS run_id,
               ROW_NUMBER() OVER (
                   PARTITION BY COALESCE(target, goldbach_leases.gap)
                   ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, goldbach_leases.run_id
               ) AS position
        FROM goldbach_leases LEFT JOIN goldbach_resolution_targets USING (gap)
        WHERE kind != 'cut' AND verdict = 'ACCEPTED' AND run_id IS NOT NULL
          AND reward_pool_id IS NULL AND finished_at <= ?
    )
    SELECT 1 FROM accepted WHERE run_id = ? AND position = 1
"""


FIRST_SOLUTION_DESK_SQL = """
    WITH accepted AS (
        SELECT goldbach_leases.run_id AS run_id,
               ROW_NUMBER() OVER (
                   PARTITION BY COALESCE(goldbach_resolution_targets.target, goldbach_leases.gap)
                   ORDER BY COALESCE(goldbach_leases.kernel_verified_at, goldbach_leases.finished_at),
                            goldbach_leases.finished_at, goldbach_leases.run_id
               ) AS position
        FROM goldbach_leases
        LEFT JOIN goldbach_resolution_targets
          ON goldbach_resolution_targets.desk = goldbach_leases.desk
         AND goldbach_resolution_targets.gap = goldbach_leases.gap
        WHERE goldbach_leases.desk = ?
          AND goldbach_leases.kind != 'cut'
          AND goldbach_leases.verdict = 'ACCEPTED'
          AND goldbach_leases.run_id IS NOT NULL
          AND goldbach_leases.finished_at <= ?
    )
    SELECT 1 FROM accepted WHERE run_id = ? AND position = 1
"""

FIRST_SOLUTION_LEGACY_DESK_SQL = """
    WITH accepted AS (
        SELECT goldbach_leases.run_id AS run_id,
               ROW_NUMBER() OVER (
                   PARTITION BY COALESCE(goldbach_resolution_targets.target, goldbach_leases.gap)
                   ORDER BY COALESCE(goldbach_leases.kernel_verified_at, goldbach_leases.finished_at),
                            goldbach_leases.finished_at, goldbach_leases.run_id
               ) AS position
        FROM goldbach_leases
        LEFT JOIN goldbach_resolution_targets
          ON goldbach_resolution_targets.desk = goldbach_leases.desk
         AND goldbach_resolution_targets.gap = goldbach_leases.gap
        WHERE goldbach_leases.desk = ?
          AND goldbach_leases.kind != 'cut'
          AND goldbach_leases.verdict = 'ACCEPTED'
          AND goldbach_leases.run_id IS NOT NULL
          AND goldbach_leases.reward_pool_id IS NULL
          AND goldbach_leases.finished_at <= ?
    )
    SELECT 1 FROM accepted WHERE run_id = ? AND position = 1
"""


def holds_first_solution_points(conn, run_id, now, *, desk=None):
    """Mirror the leaderboard first-solution rule in desk.public_status."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(goldbach_leases)")}
    if desk is not None and "desk" in cols:
        sql = FIRST_SOLUTION_LEGACY_DESK_SQL if "reward_pool_id" in cols else FIRST_SOLUTION_DESK_SQL
        return conn.execute(sql, (desk, now, run_id)).fetchone() is not None
    sql = FIRST_SOLUTION_LEGACY_SQL if "reward_pool_id" in cols else FIRST_SOLUTION_SQL
    return conn.execute(sql, (now, run_id)).fetchone() is not None


def existing_credit_reason(conn, run_id, now, *, desk=None):
    """Check whether `run_id` already holds (or awaits) leaderboard credit via first-solution or shared pool."""
    if holds_first_solution_points(conn, run_id, now, desk=desk):
        return "run already holds first-solution points"
    cols = {r[1] for r in conn.execute("PRAGMA table_info(goldbach_leases)")}
    if "reward_pool_id" not in cols:
        return None
    scoped = desk is not None and "desk" in cols
    if scoped:
        lease = conn.execute(
            "SELECT reward_pool_id, github_uid, verdict, kind FROM goldbach_leases WHERE desk = ? AND run_id = ?",
            (desk, run_id),
        ).fetchone()
    else:
        lease = conn.execute(
            "SELECT reward_pool_id, github_uid, verdict, kind FROM goldbach_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    if lease is None or lease["reward_pool_id"] is None or lease["kind"] == "cut" or lease["verdict"] != "ACCEPTED":
        return None
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "reward_pools" not in tables:
        return None
    if scoped and "desk" in {r[1] for r in conn.execute("PRAGMA table_info(reward_pools)")}:
        pool = conn.execute(
            "SELECT finalized_at FROM reward_pools WHERE desk = ? AND id = ?",
            (desk, lease["reward_pool_id"]),
        ).fetchone()
    else:
        pool = conn.execute(
            "SELECT finalized_at FROM reward_pools WHERE id = ?",
            (lease["reward_pool_id"],),
        ).fetchone()
    if pool is None:
        return None
    if pool["finalized_at"] is None:
        return "run is ACCEPTED in a shared reward pool awaiting settlement"
    if "reward_shares" in tables and lease["github_uid"] is not None:
        if scoped and "desk" in {r[1] for r in conn.execute("PRAGMA table_info(reward_shares)")}:
            share = conn.execute(
                "SELECT 1 FROM reward_shares WHERE desk = ? AND pool_id = ? AND github_uid = ?",
                (desk, lease["reward_pool_id"], lease["github_uid"]),
            ).fetchone()
        else:
            share = conn.execute(
                "SELECT 1 FROM reward_shares WHERE pool_id = ? AND github_uid = ?",
                (lease["reward_pool_id"], lease["github_uid"]),
            ).fetchone()
        if share is not None:
            return "account already holds posted shared-reward points for this pool"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    admin_db.options(parser)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true", help="list all recorded point adjustments")
    group.add_argument("--credit", action="store_true", help="add an auditable point adjustment")
    group.add_argument("--revoke", action="store_true", help="delete an adjustment by --id or --run-id")
    parser.add_argument("--handle", help="GitHub login handle")
    parser.add_argument("--uid", type=int, help="GitHub numeric user ID")
    parser.add_argument("--points", type=int, help="point delta to award")
    parser.add_argument("--reason", help="audit reason for this adjustment")
    parser.add_argument("--gap", help="associated lemma ID")
    parser.add_argument("--run-id", type=int, help="associated run ID (enforces idempotency)")
    parser.add_argument("--effective-at", type=int, help="unix timestamp used for ranking windows")
    parser.add_argument("--id", type=int, help="adjustment row ID (for --revoke)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="credit even when the run already holds first-solution points",
    )
    args = parser.parse_args()

    now = int(time.time())
    with admin_db.connection(args, parser, open_verdicts) as conn:
        if args.list:
            rows = [dict(r) for r in conn.execute("SELECT * FROM point_adjustments ORDER BY id DESC")]
            print(json.dumps({"adjustments": rows}, ensure_ascii=False, indent=2))
            return

        if args.revoke:
            if args.id is None and args.run_id is None:
                parser.error("--revoke requires --id or --run-id")
            with admin_db.mutation(conn):
                if args.id is not None:
                    removed = conn.execute("DELETE FROM point_adjustments WHERE id = ?", (args.id,)).rowcount
                else:
                    removed = conn.execute("DELETE FROM point_adjustments WHERE run_id = ?", (args.run_id,)).rowcount
            print(json.dumps({"revoked": removed > 0, "removed": removed}))
            return

        handle = canonical_handle(args.handle) if args.handle else None
        if args.handle and not handle:
            parser.error("invalid GitHub handle")
        uid = args.uid
        gap = args.gap
        points = args.points
        effective_at = args.effective_at

        if args.run_id is not None:
            lease = conn.execute(
                "SELECT handle, github_uid, gap, points, finished_at, submitted_at FROM goldbach_leases WHERE run_id = ?",
                (args.run_id,),
            ).fetchone()
            if args.environment:
                if lease is None:
                    parser.error("--run-id 不属于所选研究桌")
                for key, value in (("handle", handle), ("github_uid", uid), ("gap", gap)):
                    if value is not None and lease[key] is not None and value != lease[key]:
                        parser.error(f"{key} 与所选研究桌的原记录不一致")
            if lease is not None:
                if handle is None:
                    handle = lease["handle"]
                if uid is None and lease["github_uid"] is not None:
                    uid = int(lease["github_uid"])
                if gap is None:
                    gap = lease["gap"]
                if points is None and lease["points"] is not None:
                    points = int(lease["points"])
                if effective_at is None:
                    effective_at = lease["finished_at"] or lease["submitted_at"]

        if not handle:
            parser.error("--credit requires --handle (or a matching --run-id in goldbach_leases)")
        if points is None or points == 0:
            parser.error("--credit requires non-zero --points (or a matching --run-id)")
        if not args.reason or not args.reason.strip():
            parser.error("--credit requires a non-empty --reason")
        if effective_at is None:
            effective_at = now

        block_reason = existing_credit_reason(conn, args.run_id, now) if args.run_id is not None and not args.force else None
        if block_reason is not None:
            print(
                f"warning: run {args.run_id}: {block_reason}; "
                "refusing to add an adjustment (pass --force to credit anyway)",
                file=sys.stderr,
            )
            print(json.dumps({
                "credited": False,
                "blocked": True,
                "run_id": args.run_id,
                "reason": block_reason,
                "hint": "pass --force to credit anyway",
            }, ensure_ascii=False))
            raise SystemExit(1)

        try:
            with admin_db.mutation(conn):
                cur = conn.execute(
                    """
                    INSERT INTO point_adjustments (
                        handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (handle, uid, points, args.reason.strip(), gap, args.run_id, effective_at, now),
                )
            print(json.dumps({
                "credited": True,
                "id": admin_db.assigned_id(conn, cur, "point_adjustments"),
                "handle": handle,
                "github_uid": uid,
                "points": points,
                "reason": args.reason.strip(),
                "gap": gap,
                "run_id": args.run_id,
                "effective_at": effective_at,
                "created_at": now,
            }, ensure_ascii=False))
        except sqlite3.IntegrityError:
            existing = conn.execute("SELECT * FROM point_adjustments WHERE run_id = ?", (args.run_id,)).fetchone()
            if existing is None:
                raise
            existing = dict(existing)
            print(json.dumps({"credited": False, "duplicate": True, "existing": existing}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from exc
