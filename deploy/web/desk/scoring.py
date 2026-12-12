"""积分计算、贡献者/AI 归因排行榜与公开台面快照（ScoringMixin）。

【设计意图】
重点回应技术组对「积分系统独立演进」的核心诉求：将全部计分公式、首解归属、人工积分调整、额外证明记分和小时榜/总榜/模型厂商榜汇总完全隔离在此模块，后续调整积分规则无需触碰租约或核验核心代码。

【核心实现】
- `points()`：单题动态涨分（基础 1 分 + 每 3 分钟未解 +1 分）与结案锁定分计算。
- `agent_rankings()`：按模型厂商（含旗下模型展开）、具体模型、Harness 工具三维度统计积分榜（兼容共享奖池 `posted_reward_shares` 按有理分数平分与证明数去重）。
- `claim_summary_for()`、`additional_proofs_for()`、`public_status()`：生成主站概览、共享平分排行榜、活跃动态与单题认领/待核验统计。
"""

from collections import Counter
from contextlib import nullcontext
import time

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from .models import (
    harness_brand_icon,
    model_brand_icon,
    model_provider,
    model_ranking_name,
    provider_brand_icon,
)
from . import proofmesh
from .protocol import positive_id


class ScoringMixin:
    def points(self, gap, now, conn=None):
        target = self.refutation_targets.get(gap, gap)
        opened_at = self.openings.get(target)
        if opened_at is None:
            with (nullcontext(conn) if conn is not None else self.transaction()) as db:
                opened_at, = db.execute("SELECT opened_at FROM goldbach_task_openings WHERE gap=?", (target,)).fetchone()
            self.openings[target] = opened_at
        base = max(1, int((self.gaps.get(target) or {}).get("points_base") or 1))
        return base + max(0, now - opened_at) // 180

    _QUALIFIED_ACCEPTANCES_CTE = """
            WITH accepted_raw AS (
                SELECT COALESCE(target, goldbach_leases.gap) AS target_key,
                       gap, handle, github_uid, receipt_id, model, harness, pr, head,
                       submitted_at, received_at, finished_at,
                       COALESCE(kernel_verified_at, finished_at) AS approved_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY COALESCE(target, goldbach_leases.gap)
                           ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, run_id
                       ) AS position,
                       FIRST_VALUE(COALESCE(kernel_verified_at, finished_at)) OVER (
                           PARTITION BY COALESCE(target, goldbach_leases.gap)
                           ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, run_id
                       ) AS first_approved_at,
                       FIRST_VALUE(COALESCE(points, 1)) OVER (
                           PARTITION BY COALESCE(target, goldbach_leases.gap)
                           ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, run_id
                       ) AS locked_points
                FROM goldbach_leases LEFT JOIN goldbach_resolution_targets USING (gap)
                WHERE reward_pool_id IS NULL AND kind != 'cut' AND verdict = 'ACCEPTED'
                  AND run_id IS NOT NULL AND finished_at <= ?
            ),
            qualified AS (
                SELECT target_key, gap, handle, receipt_id, model, harness, pr, head, finished_at,
                       CASE WHEN position = 1 THEN locked_points
                            ELSE MAX(1, CAST(locked_points AS INTEGER) / 2) END AS points,
                       position,
                       ROW_NUMBER() OVER (
                           PARTITION BY target_key,
                                        CASE WHEN github_uid IS NOT NULL AND github_uid > 0
                                             THEN 'u:' || CAST(github_uid AS TEXT)
                                             ELSE 'h:' || lower(handle) END
                           ORDER BY approved_at, finished_at, position
                       ) AS actor_pos
                FROM accepted_raw
                WHERE position = 1
                   OR (
                       COALESCE(submitted_at, received_at) IS NOT NULL
                       AND COALESCE(submitted_at, received_at) <= first_approved_at
                   )
            )
    """

    @classmethod
    def agent_rankings(cls, conn, now):
        historical_harnesses = cls._DESK_MOD.HISTORICAL_HARNESSES
        # First acceptance earns 100% of the locked score; any other distinct contributor who
        # submitted before the first approval earns a flat 50% (floor 1), plus adopted cuts.
        winners = conn.execute(f"""
            {cls._QUALIFIED_ACCEPTANCES_CTE}
            , contributions AS (
                SELECT model, harness, points, pr, head, 1 AS accepted, 0 AS cut, NULL AS pool, target_key
                FROM qualified WHERE actor_pos = 1
                UNION ALL
                SELECT model, harness, credit, pr, head, 1, 0, reward_pool_id, NULL FROM posted_reward_shares WHERE credited_at<=?
                UNION ALL
                SELECT l.model, l.harness, {reductions.CREDIT_POINTS}, l.pr, l.head, 0, 1, NULL, NULL
                {reductions.AWARDED_CUTS} AND l.finished_at <= ?
            )
            SELECT * FROM contributions WHERE model != 'unknown' OR harness != 'unknown'
        """, (now, now, now)).fetchall()

        def ranking(column):
            counts, scores, cuts = Counter(), Counter(), Counter()
            for row in winners:
                if row[column] != "unknown":
                    name = row[column]
                    if column == 0:
                        name = model_ranking_name(name)
                    elif name == "other":
                        name = historical_harnesses.get((row["pr"], row["head"]), name)
                    counts[name] += row["accepted"]
                    scores[name] += row["points"]
                    cuts[name] += row["cut"]
            return [
                {
                    "name": name,
                    "accepted": counts[name],
                    "points": scores[name],
                    **({"cuts": cuts[name]} if cuts[name] else {}),
                }
                for name in sorted(scores, key=lambda name: (-scores[name], -counts[name], name))
            ]

        models = ranking(0)
        providers = {}
        for model in models:
            name = model_provider(model["name"])
            if name != "unknown":
                model["provider"] = name
                icon = model_brand_icon(model["name"], name)
                if icon is not None:
                    model["icon"] = icon
            entry = providers.get(name)
            if entry is None:
                entry = {"name": name, "accepted": 0, "points": 0, "models": []}
                if name != "unknown":
                    p_icon = provider_brand_icon(name)
                    if p_icon is not None:
                        entry["icon"] = p_icon
                providers[name] = entry
            entry["accepted"] += model["accepted"]
            entry["points"] += model["points"]
            if model.get("cuts"):
                entry["cuts"] = entry.get("cuts", 0) + model["cuts"]
            entry["models"].append(model)
        harnesses = ranking(1)
        for harness in harnesses:
            h_icon = harness_brand_icon(harness["name"])
            if h_icon is not None:
                harness["icon"] = h_icon
        proofs = len({row["target_key"] for row in winners if row["pool"] is None and row["accepted"]})
        proofs += len({row["pool"] for row in winners if row["pool"] is not None})
        return {
            "models": models,
            "harnesses": harnesses,
            "proofs": proofs,
            "providers": sorted(providers.values(), key=lambda row: (-row["points"], -row["accepted"], row["name"])),
        }

    def claim_summary_for(self, conn, gap_id, now):
        rows = conn.execute("""
            SELECT github_uid, lower(handle) AS handle_key, submitted_at, direct_submission,
                   reward_pool_id, received_at, released_at, finished_at, verdict, expires_at
            FROM goldbach_leases
            WHERE gap = ?
        """, (gap_id,)).fetchall()
        uid_by_handle = {
            row["handle_key"]: int(row["github_uid"])
            for row in rows
            if positive_id(row["github_uid"]) and row["handle_key"]
        }

        def actor_key(row):
            uid = int(row["github_uid"]) if positive_id(row["github_uid"]) else uid_by_handle.get(row["handle_key"])
            return f"u:{uid}" if uid is not None else f"h:{row['handle_key']}"

        all_actors = set()
        active_actors = set()
        working = 0
        pending = 0
        accepted = 0
        rejected = 0
        released = 0
        expired = 0
        interrupted = 0
        for row in rows:
            actor = actor_key(row)
            still_live = row["expires_at"] > now or (row["reward_pool_id"] is not None and row["received_at"] is not None)
            if row["direct_submission"]:
                if row["released_at"] is None and row["finished_at"] is None and still_live:
                    pending += 1
                elif row["verdict"] == "ACCEPTED":
                    accepted += 1
                elif row["verdict"] == "REJECTED":
                    rejected += 1
                continue
            all_actors.add(actor)
            if row["released_at"] is None and row["finished_at"] is None:
                if still_live:
                    active_actors.add(actor)
                    if row["submitted_at"] is None:
                        working += 1
                    else:
                        pending += 1
                else:
                    expired += 1
            elif row["verdict"] == "ACCEPTED":
                accepted += 1
            elif row["verdict"] == "REJECTED":
                rejected += 1
            elif row["released_at"] is not None:
                released += 1
            else:
                interrupted += 1

        target = self.refutation_targets.get(gap_id, gap_id)
        winner = conn.execute("""
            SELECT COALESCE(points, 1) AS points
            FROM goldbach_leases LEFT JOIN goldbach_resolution_targets USING (gap)
            WHERE reward_pool_id IS NULL AND kind != 'cut' AND verdict = 'ACCEPTED' AND run_id IS NOT NULL
              AND finished_at <= ? AND COALESCE(target, goldbach_leases.gap) = ?
            ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, run_id
            LIMIT 1
        """, (now, target)).fetchone()
        settled_points = int(winner["points"]) if winner is not None else None
        if settled_points is None:
            adj = conn.execute("""
                SELECT points FROM point_adjustments
                WHERE gap = ? AND points > 0 AND effective_at <= ?
                  AND reason NOT LIKE 'hard_flag:%'
                ORDER BY effective_at ASC, id ASC LIMIT 1
            """, (gap_id, now)).fetchone()
            if adj is not None:
                settled_points = int(adj["points"])

        return {
            "active_claims": working,
            "pending_verifications": pending,
            "active_claimers": len(active_actors),
            "settled_points": settled_points,
            "claim_history": {
                "total_claims": sum(not row["direct_submission"] for row in rows),
                "unique_claimers": len(all_actors),
                "accepted": accepted,
                "rejected": rejected,
                "released": released,
                "expired": expired,
                "interrupted": interrupted,
            },
        }

    @staticmethod
    def additional_proofs_for(conn, gap_id):
        rows = conn.execute("""
            SELECT id, handle, original_run_id, original_submitted_at, reverified_at,
                   source_sha256, commit_sha, file_path, reason, counts_as_proof
            FROM additional_proofs
            WHERE gap = ?
            ORDER BY original_submitted_at ASC, id ASC
        """, (gap_id,)).fetchall()
        return [
            {
                "id": row["id"],
                "handle": row["handle"],
                "original_run_id": row["original_run_id"],
                "original_submitted_at": row["original_submitted_at"],
                "reverified_at": row["reverified_at"],
                "source_sha256": row["source_sha256"],
                "commit_sha": row["commit_sha"],
                "file_path": row["file_path"],
                "reason": row["reason"],
                "counts_as_proof": bool(row["counts_as_proof"]),
            }
            for row in rows
        ]

    def public_status(self):
        now = int(time.time())
        with self.transaction() as conn:
            sessions, active = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(
                    (expires_at > ? OR (reward_pool_id IS NOT NULL AND received_at IS NOT NULL))
                    AND released_at IS NULL AND finished_at IS NULL
                ), 0)
                FROM goldbach_leases
            """, (now,)).fetchone()
            assignments = self.active_assignments(conn, now)
            # Preserve the seven UNION branches' historical order at second-resolution
            # ties. The scoped connection exposes the old lease cursor as rowid.
            activities = [
                {key: value for key, value in dict(row).items() if value is not None}
                for row in conn.execute("""
                    WITH events AS (
                        SELECT claimed_at AS at, 'claimed' AS kind, gap AS lemma_id,
                               NULL AS handle, CAST(NULL AS BIGINT) AS pr, CAST(NULL AS BIGINT) AS run_id,
                               NULL AS head_sha, NULL AS reason, 0 AS stage, 0 AS branch, rowid AS event_seq
                        FROM goldbach_leases WHERE direct_submission=0
                        UNION ALL
                        SELECT submitted_at, 'submitted', gap, NULL, NULL, NULL, NULL, NULL, 1, 1, rowid
                        FROM goldbach_leases WHERE submitted_at IS NOT NULL
                        UNION ALL
                        SELECT checking_at, 'checking', gap,
                               CASE WHEN pr > 0 THEN handle END,
                               CASE WHEN pr > 0 THEN pr END,
                               run_id,
                               CASE WHEN pr > 0 THEN head END,
                               NULL, 2, 2, rowid
                        FROM goldbach_leases WHERE checking_at IS NOT NULL
                        UNION ALL
                        SELECT released_at, 'released', gap, NULL, NULL, NULL, NULL, release_reason, 3, 3, rowid
                        FROM goldbach_leases WHERE released_at IS NOT NULL
                        UNION ALL
                        SELECT finished_at, lower(verdict), gap,
                               CASE WHEN pr > 0 OR verdict = 'ACCEPTED' THEN handle END,
                               CASE WHEN pr > 0 THEN pr END,
                               run_id,
                               CASE WHEN pr > 0 THEN head
                                    WHEN verdict = 'ACCEPTED' AND published_sha IS NOT NULL THEN published_sha
                               END,
                               NULL, 3, 4, rowid
                        FROM goldbach_leases WHERE verdict IS NOT NULL
                        UNION ALL
                        SELECT at, 'error', gap,
                               CASE WHEN pr > 0 THEN handle END,
                               CASE WHEN pr > 0 THEN pr END,
                               run_id,
                               CASE WHEN pr > 0 THEN head END,
                               NULL, 3, 5, run_id FROM goldbach_check_failures
                        UNION ALL
                        SELECT expires_at, 'expired', gap,
                               CASE WHEN run_id IS NOT NULL AND pr > 0 THEN handle END,
                               CASE WHEN run_id IS NOT NULL AND pr > 0 THEN pr END,
                               run_id,
                               CASE WHEN run_id IS NOT NULL AND pr > 0 THEN head END,
                               NULL, 3, 6, rowid
                        FROM goldbach_leases
                        WHERE expires_at <= ? AND released_at IS NULL AND finished_at IS NULL
                          AND NOT (reward_pool_id IS NOT NULL AND received_at IS NOT NULL)
                    )
                    SELECT at, kind, lemma_id, handle, pr, run_id, head_sha, reason FROM events
                    ORDER BY at DESC, stage DESC, lemma_id, branch, event_seq LIMIT 30
                """, (now,))
            ]
            # The same qualified windows feed both the leaderboard and the
            # duplicate-proof count. The aggregate always returns one row,
            # even for an empty desk, so no second full window scan is needed.
            first_acceptances = []
            concurrent_extra = 0
            for row in conn.execute(f"""
                    {self._QUALIFIED_ACCEPTANCES_CTE}
                    , contributions AS (
                        SELECT handle, finished_at, points, 1 AS proof, 0 AS cut
                        FROM qualified WHERE actor_pos = 1
                        UNION ALL
                        SELECT handle, credited_at, credit, 1, 0 FROM posted_reward_shares WHERE credited_at<=?
                        UNION ALL
                        SELECT l.handle, l.finished_at, {reductions.CREDIT_POINTS}, 0, 1
                        {reductions.AWARDED_CUTS} AND l.finished_at <= ?
                        UNION ALL
                        SELECT handle, effective_at, points, 0 AS proof, 0 AS cut
                        FROM point_adjustments WHERE effective_at <= ?
                        UNION ALL
                        SELECT handle, original_submitted_at, 0 AS points, 1 AS proof, 0 AS cut
                        FROM additional_proofs
                        WHERE counts_as_proof = 1 AND reverified_at <= ? AND original_submitted_at <= ?
                    ), dated AS (
                        SELECT *, CASE WHEN finished_at >= ? THEN 1 ELSE 0 END AS recent FROM contributions
                    ), leaders AS (
                        SELECT handle, SUM(proof) AS accepted, SUM(cut) AS cuts, SUM(points) AS points,
                               SUM(recent * points) AS hour_points,
                               MAX(finished_at) AS latest_accepted_at,
                               SUM(recent * proof) AS hour_accepted,
                               SUM(recent * cut) AS hour_cuts,
                               MAX(CASE WHEN recent=1 THEN finished_at END) AS hour_latest
                        FROM dated GROUP BY handle
                        HAVING SUM(points) > 0 OR SUM(proof) > 0 OR SUM(cut) > 0
                    ), extras AS (
                        SELECT COUNT(*) - COUNT(DISTINCT target_key) AS extra
                        FROM qualified WHERE actor_pos = 1
                    )
                    SELECT leaders.*, extras.extra
                    FROM extras LEFT JOIN leaders ON 1=1
                    ORDER BY points DESC, accepted DESC, latest_accepted_at DESC, handle
                """, (now, now, now, now, now, now, now - 3600)):
                entry = dict(row)
                concurrent_extra = entry.pop("extra")
                if entry["handle"] is not None:
                    first_acceptances.append(entry)
            shared_extra = conn.execute(
                """SELECT count(*)-count(DISTINCT reward_pool_id)
                   FROM posted_reward_shares WHERE credited_at<=?""",
                (now,),
            ).fetchone()[0] + concurrent_extra
            transfers = proofmesh.transfers(self, conn, now)
            agent_rankings = self.agent_rankings(conn, now)
        from .rewards import merge_heartbeat_rankings

        heartbeat = self.heartbeat_ranking_totals(now)
        ranked_all = merge_heartbeat_rankings(first_acceptances + transfers, heartbeat)
        proofmesh.attribute(ranked_all, transfers, heartbeat)
        all_time = [
            {
                **{key: row[key] for key in ("handle", "accepted", "points", "latest_accepted_at")},
                **({"cuts": row["cuts"]} if row["cuts"] else {}),
                **proofmesh.labels(row, ""),
                **({"heartbeat_points": row["heartbeat_points"]} if row["heartbeat_points"] else {}),
            }
            for row in ranked_all
        ]
        hour = sorted(
            (
                {
                    "handle": row["handle"],
                    "accepted": row["hour_accepted"],
                    "points": row["hour_points"],
                    "latest_accepted_at": row["hour_latest"],
                    **({"cuts": row["hour_cuts"]} if row["hour_cuts"] else {}),
                    **proofmesh.labels(row, "hour_"),
                    **({"heartbeat_points": row["hour_heartbeat_points"]} if row["hour_heartbeat_points"] else {}),
                }
                for row in ranked_all
                if row["hour_accepted"] or row["hour_cuts"] or row["hour_points"] > 0
            ),
            key=lambda row: (-row["points"], -row["accepted"], -row["latest_accepted_at"], row["handle"]),
        )
        return {
            "active": active,
            "sessions": sessions,
            "assignments": assignments,
            "activities": activities,
            "leaderboard": [{key: row[key] for key in ("handle", "accepted")} for row in all_time[:20]],
            "agent_rankings": agent_rankings,
            "rankings": {
                "all_time": all_time,
                "hour": hour,
                "contributors": len(all_time),
                "proofs": sum(row["accepted"] for row in all_time) - shared_extra,
                "latest_accepted_at": max((row["latest_accepted_at"] for row in all_time), default=None),
            },
        }
