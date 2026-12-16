"""任务在线做题心跳报备与参与人数统计（DisplayMixin）。

【设计意图】
在新版“全员可见 + 自由并行做题 + 1 小时共享奖池”模式下，参与者不再必须独占领取租约，
但前端题单与任务详情仍需实时展示“当前有多少位不同 GitHub 账号正在做这道题”，帮助社区避开过度扎堆。
本模块将心跳报备从传统认领租约解耦，使用独立 SQLite 库（`task-display.sqlite3`）承载高频 60 秒续租心跳，
避免写锁阻塞主业务库的提交与核验事务。

【核心实现】
- `display_counts(now, gap_id=None)`：统计指定题或全研究台在当前有效窗口（180 秒）内的报备人数，按 `(gap, statement_sha256)` 分组。
- `display_lease(action, body, auth, now)`：处理 `register` / `renew` / `switch` 三类心跳操作，强制单 GitHub UID 同刻仅挂一道活跃题目，
  停止报备后 180 秒自动过期从人数中移除，切题通过 `switch` 原子替换旧租约。
"""

from contextlib import closing
import sqlite3
import time

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from .protocol import (
    HEARTBEAT_BONUS_POINTS,
    HEARTBEAT_BONUS_SECONDS,
    WORKBENCH_WINDOW,
    error,
    positive_id,
    verify_contributor_pass,
)
from .schema import configure_connection, db_write_lock


class DisplayMixin:
    def display_counts(self, now, gap_id=None):
        lifecycle = getattr(self, "three_db_lifecycle", None)
        if lifecycle is not None:
            return lifecycle.display_counts(self.slug, now, gap_id)
        where = "desk=? AND expires_at>?"
        params = (self.slug, now)
        if gap_id is not None:
            where += " AND gap=?"
            params += (gap_id,)
        with closing(sqlite3.connect(self.display_db, timeout=15)) as db:
            configure_connection(db, timeout_ms=15000, write=False)
            return {(gap, sha): count for gap, sha, count in db.execute(f"""
                SELECT gap, statement_sha256, count(*) FROM task_display_leases
                WHERE {where} GROUP BY gap,statement_sha256
            """, params)}

    def _external_pending_for(self, gap_id):
        ext_fn = getattr(self, "external_pending_fn", None)
        if ext_fn is None:
            return 0
        try:
            return int((ext_fn() or {}).get(gap_id, 0))
        except Exception:
            return 0

    def _display_gap_status(self, conn, gap_id, now, *, expected_sha=None):
        gap = self.gaps.get(gap_id)
        is_cut_task = False
        if gap is None:
            row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (gap_id,)).fetchone()
            if row is None:
                return {"closed": True, "http_status": 404, "error": "unknown_gap", "gap_status": "removed"}
            gap = reductions.cut_descriptor(row[0])
            is_cut_task = True
        sha = reductions.digest(gap["statement"])
        if expected_sha is not None and sha != expected_sha:
            return {"closed": True, "http_status": 409, "error": "task_closed", "gap_status": "statement_changed"}
        is_refuted = bool(gap.get("refutation")) or (
            conn.execute(
                "SELECT 1 FROM goldbach_leases WHERE kind='refute' AND verdict='ACCEPTED' AND gap=? LIMIT 1",
                (gap_id,),
            ).fetchone()
            is not None
        )
        if gap.get("claims_closed"):
            status_name = (
                "refuted" if is_refuted
                else "proved" if self.gap_is_resolved(conn, gap_id)
                else "claims_closed"
            )
            return {"closed": True, "http_status": 409, "error": "task_closed", "gap_status": status_name}
        if is_cut_task:
            live_parent = conn.execute(
                "SELECT 1 FROM cut_premises p JOIN reductions r ON r.run = p.run WHERE p.child = ? AND r.state = 'live' LIMIT 1",
                (gap_id,),
            ).fetchone()
            if live_parent is None:
                return {"closed": True, "http_status": 409, "error": "task_closed", "gap_status": "cut_inactive"}
        pool = self.reward_pool(conn, gap)
        cutoff = pool["closes_at"] if pool else None
        if cutoff is not None:
            if now >= cutoff:
                return {"closed": True, "http_status": 409, "error": "task_closed", "gap_status": "reward_window_closed"}
        elif is_refuted:
            return {"closed": True, "http_status": 409, "error": "task_closed", "gap_status": "refuted"}
        elif self.gap_is_resolved(conn, gap_id):
            return {"closed": True, "http_status": 409, "error": "task_closed", "gap_status": "proved"}
        active, pending = self.claim_counts(conn, now, gap_id).get(gap_id, (0, 0))
        pending += self._external_pending_for(gap_id)
        return {
            "closed": False,
            "sha": sha,
            "gap_status": "reward_window_open" if cutoff is not None else "open",
            "active_claims": active,
            "pending_verifications": pending,
            "reward_closes_at": cutoff,
        }

    def display_lease(self, action, body, auth, now, *, realtime=False):
        identity = verify_contributor_pass(self.secret, auth, now)
        if not identity:
            return error(401, "contributor_auth_required")
        uid, handle = identity
        lifecycle = getattr(self, "three_db_lifecycle", None)
        if lifecycle is not None:
            # HTTP requests must re-read the clock after waiting for the activity
            # writer. Tests and offline replays can still provide a fixed time.
            status, result = lifecycle.display(action, uid=uid, handle=handle, desk=self.slug,
                                               gap=body.get("gap"), lease_id=body.get("lease_id"),
                                               now=None if realtime else now,
                                               catalogue=getattr(self, "gaps", None),
                                               replace=body.get("replace") is True,
                                               auto_recover=body.get("auto_recover") is True)
            if status == 200:
                result["pending_verifications"] += self._external_pending_for(result["gap"])
            return status, result
        ban = self.ban_status(uid, handle, now)
        if ban is not None:
            return 403, {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            }
        lease_id = body.get("lease_id")
        replace = body.get("replace") is True
        auto_recover = body.get("auto_recover") is True
        fallback_gap = body.get("gap") if (action == "renew" and auto_recover and isinstance(body.get("gap"), str) and body.get("gap")) else None
        recovered_from = None
        if action != "register" and not positive_id(lease_id):
            return error(400, "invalid_lease_id")
        if action in {"register", "switch"}:
            gap_id = body.get("gap")
            if not isinstance(gap_id, str):
                return error(400, "invalid_gap")
            with self.transaction() as conn:
                gap_info = self._display_gap_status(conn, gap_id, now)
            if gap_info["closed"]:
                return error(gap_info["http_status"], gap_info["error"])
            sha = gap_info["sha"]
        else:
            with closing(sqlite3.connect(self.display_db, timeout=15)) as db:
                configure_connection(db, timeout_ms=15000, write=False)
                existing = db.execute(
                    "SELECT gap, statement_sha256, expires_at FROM task_display_leases "
                    "WHERE lease_id=? AND github_uid=? AND desk=?",
                    (lease_id, uid, self.slug),
                ).fetchone()
            if existing is None or existing[2] <= now:
                if fallback_gap is None:
                    return error(410, "display_lease_inactive")
                recovered_from = lease_id
                gap_id = fallback_gap
                with self.transaction() as conn:
                    gap_info = self._display_gap_status(conn, gap_id, now)
                if gap_info["closed"]:
                    if gap_info["http_status"] == 409:
                        return gap_info["http_status"], {
                            "error": gap_info["error"],
                            "gap": gap_id,
                            "task_closed": True,
                            "gap_status": gap_info["gap_status"],
                            "lease_released": False,
                        }
                    return error(gap_info["http_status"], gap_info["error"])
                sha = gap_info["sha"]
            else:
                gap_id, lease_sha = existing[0], existing[1]
                with self.transaction() as conn:
                    gap_info = self._display_gap_status(conn, gap_id, now, expected_sha=lease_sha)
                if gap_info["closed"]:
                    with db_write_lock(self.display_db), closing(sqlite3.connect(self.display_db, timeout=30)) as db, db:
                        configure_connection(db, timeout_ms=30000, write=True)
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            "DELETE FROM task_display_leases WHERE lease_id=? AND github_uid=? AND desk=?",
                            (lease_id, uid, self.slug),
                        )
                    return gap_info["http_status"], {
                        "error": gap_info["error"],
                        "gap": gap_id,
                        "task_closed": True,
                        "gap_status": gap_info["gap_status"],
                        "lease_released": True,
                    }
                sha = lease_sha
        with closing(sqlite3.connect(self.display_db, timeout=30)) as db:
            configure_connection(db, timeout_ms=30000, write=True)
            with db_write_lock(self.display_db), db:
                db.execute("BEGIN IMMEDIATE")
                now = int(time.time())
                deadline = now + WORKBENCH_WINDOW
                replaced_lease_id = None
                row = None
                if action == "renew" and recovered_from is None:
                    row = db.execute("""
                        UPDATE task_display_leases
                        SET handle=?, renewed_at=max(renewed_at,?), expires_at=max(expires_at,?)
                        WHERE lease_id=? AND github_uid=? AND desk=? AND expires_at>?
                        RETURNING lease_id, gap, statement_sha256, created_at, renewed_at, expires_at, credited_hours
                    """, (handle, now, deadline, lease_id, uid, self.slug, now)).fetchone()
                    if row is None and fallback_gap == gap_id:
                        recovered_from = lease_id
                if action == "renew" and recovered_from is not None:
                    db.execute("DELETE FROM task_display_leases WHERE expires_at<=?", (now,))
                    row = db.execute("""
                        INSERT INTO task_display_leases(
                            github_uid, desk, gap, statement_sha256, created_at, renewed_at, expires_at, handle, credited_hours
                        )
                        VALUES (?,?,?,?,?,?,?,?,0)
                        ON CONFLICT(github_uid) DO UPDATE SET
                            handle=excluded.handle,
                            renewed_at=max(renewed_at,excluded.renewed_at),
                            expires_at=max(expires_at,excluded.expires_at)
                        WHERE desk=excluded.desk AND gap=excluded.gap AND statement_sha256=excluded.statement_sha256
                        RETURNING lease_id, gap, statement_sha256, created_at, renewed_at, expires_at, credited_hours
                    """, (uid, self.slug, gap_id, sha, now, now, deadline, handle)).fetchone()
                elif action != "renew":
                    if action == "switch":
                        deleted = db.execute(
                            "DELETE FROM task_display_leases WHERE github_uid=? AND lease_id=?",
                            (uid, lease_id),
                        )
                        if not deleted.rowcount:
                            return error(409, "stale_display_lease")
                    db.execute("DELETE FROM task_display_leases WHERE expires_at<=?", (now,))
                    row = db.execute("""
                        INSERT INTO task_display_leases(
                            github_uid, desk, gap, statement_sha256, created_at, renewed_at, expires_at, handle, credited_hours
                        )
                        VALUES (?,?,?,?,?,?,?,?,0)
                        ON CONFLICT(github_uid) DO UPDATE SET
                            handle=excluded.handle,
                            renewed_at=max(renewed_at,excluded.renewed_at),
                            expires_at=max(expires_at,excluded.expires_at)
                        WHERE desk=excluded.desk AND gap=excluded.gap AND statement_sha256=excluded.statement_sha256
                        RETURNING lease_id, gap, statement_sha256, created_at, renewed_at, expires_at, credited_hours
                    """, (uid, self.slug, gap_id, sha, now, now, deadline, handle)).fetchone()
                if row is None:
                    if action == "renew" and recovered_from is None:
                        return error(410, "display_lease_inactive")
                    active = db.execute(
                        "SELECT lease_id,desk,gap FROM task_display_leases WHERE github_uid=?",
                        (uid,),
                    ).fetchone()
                    if active is None:
                        return error(410, "display_lease_inactive")
                    if action == "register" and replace:
                        replaced_lease_id = active[0]
                        db.execute(
                            "DELETE FROM task_display_leases WHERE github_uid=? AND lease_id=?",
                            (uid, replaced_lease_id),
                        )
                        row = db.execute("""
                            INSERT INTO task_display_leases(
                                github_uid, desk, gap, statement_sha256, created_at, renewed_at, expires_at, handle, credited_hours
                            )
                            VALUES (?,?,?,?,?,?,?,?,0)
                            RETURNING lease_id, gap, statement_sha256, created_at, renewed_at, expires_at, credited_hours
                        """, (uid, self.slug, gap_id, sha, now, now, deadline, handle)).fetchone()
                    else:
                        return 409, {"error": "already_reporting", "lease_id": active[0], "desk": active[1], "gap": active[2]}
                row_lease_id, row_gap, row_sha, created_at, renewed_at, expires_at, credited_hours = row
                elapsed = max(0, renewed_at - created_at)
                completed_hours = elapsed // HEARTBEAT_BONUS_SECONDS
                credited_now = 0
                if completed_hours > credited_hours:
                    for hour_index in range(credited_hours + 1, completed_hours + 1):
                        inserted = db.execute("""
                            INSERT OR IGNORE INTO display_heartbeat_credits(
                                desk, lease_id, hour_index, github_uid, handle, gap, points, credited_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """, (self.slug, row_lease_id, hour_index, uid, handle, row_gap, HEARTBEAT_BONUS_POINTS, now))
                        if inserted.rowcount:
                            credited_now += HEARTBEAT_BONUS_POINTS
                    db.execute(
                        "UPDATE task_display_leases SET credited_hours=?, handle=? WHERE lease_id=?",
                        (completed_hours, handle, row_lease_id),
                    )
                    credited_hours = completed_hours
            # Read-only aggregates run after COMMIT and outside db_write_lock(display_db).
            total_bonus = db.execute(
                "SELECT COALESCE(SUM(points), 0) FROM display_heartbeat_credits WHERE desk=? AND github_uid=?",
                (self.slug, uid),
            ).fetchone()[0]
            reported_users = db.execute(
                "SELECT COUNT(*) FROM task_display_leases WHERE desk=? AND gap=? AND statement_sha256=? AND expires_at>?",
                (self.slug, row_gap, row_sha, now),
            ).fetchone()[0]
            payload = {
                "lease_id": row_lease_id,
                "gap": row_gap,
                "task_closed": False,
                "gap_status": gap_info["gap_status"],
                "active_claims": gap_info["active_claims"],
                "pending_verifications": gap_info["pending_verifications"],
                "reported_users": reported_users,
                "expires_at": expires_at,
                "elapsed_seconds": elapsed,
                "credited_hours": credited_hours,
                "credited_now": credited_now,
                "heartbeat_bonus_points": total_bonus,
                "next_bonus_at": created_at + (credited_hours + 1) * HEARTBEAT_BONUS_SECONDS,
            }
            if gap_info["reward_closes_at"] is not None:
                payload["reward_closes_at"] = gap_info["reward_closes_at"]
            if recovered_from is not None:
                payload["recovered"] = True
                payload["previous_lease_id"] = recovered_from
            if replaced_lease_id is not None:
                payload["replaced_lease_id"] = replaced_lease_id
            return 200, payload

    def heartbeat_ranking_totals(self, now):
        lifecycle = getattr(self, "three_db_lifecycle", None)
        source = (lifecycle.activity_reader() if lifecycle is not None
                  else closing(sqlite3.connect(self.display_db, timeout=15)))
        with source as db:
            configure_connection(db, timeout_ms=15000, write=False)
            rows = db.execute("""
                SELECT lower(handle) AS key,
                       MAX(handle) AS handle,
                       SUM(points) AS points,
                       SUM(CASE WHEN credited_at >= ? THEN points ELSE 0 END) AS hour_points,
                       MAX(credited_at) AS latest_at,
                       MAX(CASE WHEN credited_at >= ? THEN credited_at END) AS hour_latest
                FROM display_heartbeat_credits
                WHERE desk = ? AND credited_at <= ?
                GROUP BY lower(handle)
            """, (now - 3600, now - 3600, self.slug, now)).fetchall()
        return {
            key: {
                "handle": handle,
                "points": points,
                "hour_points": hour_points,
                "latest_at": latest_at,
                "hour_latest": hour_latest,
            }
            for key, handle, points, hour_points, latest_at, hour_latest in rows
        }
