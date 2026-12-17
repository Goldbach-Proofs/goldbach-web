"""一小时宽限期共享积分池与 CI 回执结算状态机（RewardsMixin）。

【设计意图】
对应新版积分系统（同步自上游 PR #7986）：让多位研究者可以同时攻关与提交同一命题，首个权威通过者打开 1 小时（3600 秒）宽限期并锁定池子积分，窗口内所有按时上传且通过核验的贡献者按 GitHub UID 平分积分。
将该状态机独立成模块，既不污染租约与裁决主流程，也让积分结算、时钟水位和失败重试逻辑一目了然。

【核心实现】
- `reward_pool()`：在 `GOLDBACH_SHARED_REWARDS=1` 开启时为新题分配或查询共享积分池（保护旧题沿用原首解协议）。
- `reward_receipt()`：接收 CI 签名的落盘回执 `/api/desk/reward-receipt`，登记权威上传时间 `received_at` 或拒绝状态。
- `finalize_rewards()`：在宽限期截止且在途核验全部完成后，按 `SAVEPOINT` 原子写入 `reward_shares`（精确分数 `numerator/denominator`），异常池自动延迟重试。
- `pool_summary()`、`publication_window()`：对外展示奖池状态，并通知 CI 合并机是否需等待 1 小时窗口关闭后再公开合并。
"""

import logging
import os
import sqlite3

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from ..logging_util import emit_event
from .protocol import HEAD, error, positive_id


class RewardsMixin:
    def reward_pool(self, conn, gap, *, allocate=False):
        if gap.get("non_official") or gap.get("points_base") == 0:
            return None
        target = self.refutation_targets.get(gap["id"], gap["id"])
        version = self.statement_hashes.get(target) or reductions.digest(gap["statement"])
        key = (target, version)
        query = "SELECT * FROM public_reward_pools WHERE target=? AND version=?"
        pool = conn.execute(query, key).fetchone()
        if pool or not allocate or os.environ.get("GOLDBACH_SHARED_REWARDS") != "1":
            return pool
        # Existing attempts on this frozen target retain their original agreement.
        for alias in self.resolution_group({target}):
            sha = self.statement_hashes.get(alias, version)
            if conn.execute(
                """SELECT 1 FROM goldbach_leases WHERE gap=? AND statement_sha256=?
                   AND kind!='cut' LIMIT 1""",
                (alias, sha),
            ).fetchone():
                return None
        if self.gap_is_resolved(conn, gap["id"]):
            return None
        conn.execute("INSERT INTO reward_pools(target,version) VALUES (?,?)", key)
        return conn.execute(query, key).fetchone()

    def reward_receipt(self, body, supplied, raw, now):
        if not self.signed(supplied, raw):
            return error(401, "invalid_signature")
        head, received = body.get("submission"), body.get("received_at")
        if not isinstance(head, str) or not HEAD.fullmatch(head) or not positive_id(received):
            return error(400, "invalid_receipt")
        with self.transaction(write=True) as conn:
            row = conn.execute(
                """SELECT reward_pool_id,received_at,source_sha256,gap FROM goldbach_leases
                   WHERE receipt_id=?""",
                (head,),
            ).fetchone()
            if (
                not row
                or row["source_sha256"] != body.get("source_sha256")
                or row["gap"] != body.get("gap")
                or row["received_at"] not in (None, received)
            ):
                return error(409, "receipt_mismatch")
            conn.execute("UPDATE goldbach_leases SET received_at=? WHERE receipt_id=?", (received, head))
            if body.get("refused") is True:
                conn.execute(
                    """UPDATE goldbach_leases SET released_at=COALESCE(released_at,?),release_reason='refused'
                       WHERE receipt_id=? AND verdict IS NULL""",
                    (now, head),
                )
        return 200, {"stored": True}

    @staticmethod
    def _settle_pool(conn, pool, now):
        pool_id, points = pool["id"], pool["points"]
        cutoff = pool["intake_closes_at"] if pool["intake_closes_at"] is not None else pool["closes_at"]
        # A second acceptance by the opener's UID may be its earliest receipt.
        # Verify the opener independently of which submission represents that UID.
        representatives = {}
        found_opener = False
        for receipt, uid, received in conn.execute(
            """SELECT receipt_id, github_uid, received_at FROM goldbach_leases
               WHERE reward_pool_id=? AND verdict='ACCEPTED'
                 AND (received_at<? OR receipt_id=? OR received_at IS NULL)
               ORDER BY received_at, receipt_id""",
            (pool_id, cutoff, pool["opener"]),
        ):
            if not receipt or not positive_id(uid) or not positive_id(received):
                raise ValueError("invalid accepted reward receipt")
            found_opener |= receipt == pool["opener"]
            representatives.setdefault(uid, receipt)
        if not found_opener or not positive_id(points):
            raise ValueError("missing accepted opener or invalid locked points")

        count = len(representatives)
        conn.executemany(
            """INSERT INTO reward_shares(pool_id,github_uid,submission,numerator,denominator)
               VALUES (?,?,?,?,?)""",
            [(pool_id, uid, receipt, points, count) for uid, receipt in representatives.items()],
        )
        updated = conn.execute(
            "UPDATE reward_pools SET finalized_at=? WHERE id=? AND finalized_at IS NULL", (now, pool_id)
        )
        if updated.rowcount != 1:
            raise ValueError("reward pool was not finalized exactly once")

        # A pool FK alone cannot detect a receipt from another user or pool.
        # Checking every exact fraction against the distinct UID count guarantees
        # their total equals the locked points, without floating-point rounding.
        shares = conn.execute(
            """SELECT s.github_uid, s.submission, s.numerator, s.denominator,
                      l.github_uid, l.reward_pool_id, l.verdict
               FROM reward_shares s LEFT JOIN goldbach_leases l ON l.receipt_id=s.submission
               WHERE s.pool_id=?""",
            (pool_id,),
        ).fetchall()
        if len(shares) != count or any(
            representatives.get(uid) != submission or (num, den) != (points, count)
            or (actor, linked_pool, verdict) != (uid, pool_id, "ACCEPTED")
            for uid, submission, num, den, actor, linked_pool, verdict in shares
        ):
            raise ValueError("reward shares do not match accepted representatives")

    def finalize_rewards(self, through, now):
        # CI has delivered every receipt with received_at < through.
        finalized = 0
        with self.transaction(write=True) as conn:
            due = conn.execute(
                """SELECT * FROM reward_pools p WHERE finalized_at IS NULL AND closes_at<=?
                   AND COALESCE(intake_closes_at,closes_at)<=? AND settlement_retry_at<=?
                   AND NOT EXISTS (SELECT 1 FROM goldbach_leases l WHERE l.reward_pool_id=p.id
                       AND received_at<COALESCE(p.intake_closes_at,p.closes_at)
                       AND verdict IS NULL AND released_at IS NULL)
                   ORDER BY settlement_retry_at,closes_at,id LIMIT 100""",
                (now, through, now),
            ).fetchall()
            for pool in due:
                conn.execute("SAVEPOINT finalize_pool")
                try:
                    self._settle_pool(conn, pool, now)
                except (ValueError, sqlite3.IntegrityError) as exc:
                    conn.execute("ROLLBACK TO finalize_pool")
                    conn.execute("RELEASE finalize_pool")
                    conn.execute("UPDATE reward_pools SET settlement_retry_at=? WHERE id=?", (now + 3600, pool["id"]))
                    logging.error("Skipping corrupted reward pool %s on desk %s: %s", pool["id"], self.slug, exc)
                    emit_event("reward_pool_corrupted", level="ERROR", desk=self.slug, pool_id=pool["id"], target=pool["target"], detail=str(exc))
                    continue
                conn.execute("RELEASE finalize_pool")
                finalized += 1
                emit_event("reward_pool_finalized", desk=self.slug, pool_id=pool["id"], target=pool["target"], points=pool["points"])
        return finalized

    def pool_summary(self, conn, gap):
        pool = self.reward_pool(conn, gap)
        if not pool:
            return {}
        return {
            "reward_pool": {
                key: pool[key] for key in ("points", "opener_handle", "opened_at", "closes_at", "finalized_at")
            }
        }

    def publication_window(self, body, supplied, raw, now):
        if not self.signed(supplied, raw):
            return error(401, "invalid_signature")
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT p.closes_at,COALESCE(p.intake_closes_at,p.closes_at) AS intake_closes_at,
                          p.opener=l.receipt_id AS canonical
                   FROM reward_pools p JOIN goldbach_leases l
                   ON l.reward_pool_id=p.id WHERE l.run_id=? AND l.gap=? AND l.verdict='ACCEPTED'""",
                (body.get("run_id"), body.get("gap")),
            ).fetchone()
            if not row or row["closes_at"] is None:
                return error(409, "no_accepted_pool_submission")
            return 200, {
                "closes_at": row["closes_at"],
                "intake_closes_at": row["intake_closes_at"],
                "wait_seconds": max(0, row["closes_at"] - now),
                "canonical": bool(row["canonical"]),
            }


def merge_heartbeat_rankings(first_acceptances, heartbeat_totals):
    """Merge proof/cut/share leaderboard rows with continuous-heartbeat bonus totals."""
    merged = {}
    for row in first_acceptances:
        key = row["handle"].lower()
        entry = merged.get(key)
        if entry is None:
            merged[key] = {
                "handle": row["handle"], "accepted": row["accepted"], "cuts": row["cuts"],
                "points": row["points"], "heartbeat_points": 0,
                "latest_accepted_at": row["latest_accepted_at"],
                "hour_accepted": row["hour_accepted"], "hour_cuts": row["hour_cuts"],
                "hour_points": row["hour_points"], "hour_heartbeat_points": 0,
                "hour_latest": row["hour_latest"],
            }
        else:
            entry["accepted"] += row["accepted"]
            entry["cuts"] += row["cuts"]
            entry["points"] += row["points"]
            entry["latest_accepted_at"] = max(entry["latest_accepted_at"], row["latest_accepted_at"])
            entry["hour_accepted"] += row["hour_accepted"]
            entry["hour_cuts"] += row["hour_cuts"]
            entry["hour_points"] += row["hour_points"]
            if row["hour_latest"]:
                entry["hour_latest"] = max(entry["hour_latest"] or 0, row["hour_latest"])
    for key, hb in heartbeat_totals.items():
        entry = merged.get(key)
        if entry is None:
            merged[key] = {
                "handle": hb["handle"], "accepted": 0, "cuts": 0,
                "points": hb["points"], "heartbeat_points": hb["points"],
                "latest_accepted_at": hb["latest_at"],
                "hour_accepted": 0, "hour_cuts": 0,
                "hour_points": hb["hour_points"], "hour_heartbeat_points": hb["hour_points"],
                "hour_latest": hb["hour_latest"],
            }
        else:
            entry["points"] += hb["points"]
            entry["heartbeat_points"] += hb["points"]
            entry["latest_accepted_at"] = max(entry["latest_accepted_at"], hb["latest_at"])
            if hb["hour_points"]:
                entry["hour_points"] += hb["hour_points"]
                entry["hour_heartbeat_points"] += hb["hour_points"]
                entry["hour_latest"] = max(entry["hour_latest"] or 0, hb["hour_latest"])
    return sorted(
        merged.values(),
        key=lambda row: (-row["points"], -row["accepted"], -row["latest_accepted_at"], row["handle"]),
    )
