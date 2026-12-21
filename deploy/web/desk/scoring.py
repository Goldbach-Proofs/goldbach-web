"""积分计算、贡献者/AI 归因排行榜与公开台面快照（ScoringMixin）。

【设计意图】
重点回应技术组对「积分系统独立演进」的核心诉求：将全部计分公式、首解归属、人工积分调整、额外证明记分和小时榜/总榜/模型厂商榜汇总完全隔离在此模块，后续调整积分规则无需触碰租约或核验核心代码。

【核心实现】
- `points()`：单题动态涨分（基础 1 分 + 每 3 分钟未解 +1 分）与结案锁定分计算。
- `agent_rankings()`：按模型厂商（含旗下模型展开）、具体模型、Harness 工具三维度统计积分榜（兼容共享奖池 `posted_reward_shares` 按有理分数平分与证明数去重）。
- `claim_summary_for()`、`additional_proofs_for()`、`public_status()`：生成主站概览、共享平分排行榜、活跃动态与单题认领/待核验统计。
"""

from contextlib import closing, nullcontext
from fractions import Fraction
import sqlite3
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
from .protocol import positive_id
from .wallet import raw_core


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

    # Approval order is unique within each target. Reuse its position when
    # choosing each actor's earliest eligible proof, including handle aliases.
    @staticmethod
    def qualified_acceptances_cte(*, sitewide=False):
        source = ("main.goldbach_leases l LEFT JOIN main.goldbach_resolution_targets USING (desk, gap)"
                  if sitewide else "goldbach_leases l LEFT JOIN goldbach_resolution_targets USING (gap)")
        desk_column = "l.desk, " if sitewide else ""
        desk_select = "desk, " if sitewide else ""
        desk_partition = "desk, " if sitewide else ""
        return f"""
        WITH accepted_raw AS (
            SELECT {desk_column}COALESCE(target, l.gap) AS target_key,
                   gap, handle, github_uid, model, harness, pr, head, finished_at,
                   COALESCE(submitted_at, received_at) AS submitted,
                   ROW_NUMBER() OVER approval AS position,
                   FIRST_VALUE(COALESCE(kernel_verified_at, finished_at)) OVER approval AS first_approved_at,
                   FIRST_VALUE(COALESCE(points, 1)) OVER approval AS locked_points
            FROM {source}
            WHERE reward_pool_id IS NULL AND kind != 'cut' AND verdict = 'ACCEPTED'
              AND run_id IS NOT NULL AND finished_at <= ?
            WINDOW approval AS (
                PARTITION BY {desk_column}COALESCE(target, l.gap)
                ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, run_id
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            )
        ), qualified AS (
            SELECT {desk_select}target_key, gap, handle, github_uid, model, harness, pr, head, finished_at,
                   CASE WHEN position=1 THEN locked_points
                        ELSE MAX(1, CAST(locked_points AS INTEGER) / 2) END AS points,
                   position,
                   ROW_NUMBER() OVER (
                       PARTITION BY {desk_partition}target_key, CASE WHEN github_uid > 0
                           THEN 'u:' || CAST(github_uid AS TEXT) ELSE 'h:' || lower(handle) END
                       ORDER BY position
                   ) AS actor_pos
            FROM accepted_raw
            WHERE position=1 OR submitted <= first_approved_at
        )
    """

    _CREDITED_CTE = qualified_acceptances_cte() + f"""
        , credited AS (
            SELECT model, harness, points, pr, head, 1 AS accepted, 0 AS cuts,
                   NULL AS pool, target_key, handle, finished_at
            FROM qualified WHERE actor_pos=1
            UNION ALL
            SELECT model, harness, credit, pr, head, 1, 0, reward_pool_id, NULL, handle, credited_at
            FROM posted_reward_shares WHERE credited_at <= ?
            UNION ALL
            SELECT l.model, l.harness, {reductions.CREDIT_POINTS}, l.pr, l.head,
                   0, 1, NULL, NULL, l.handle, l.finished_at
            {reductions.AWARDED_CUTS} AND l.finished_at <= ?
        ), agents AS (
            SELECT model, harness, points,
                   CASE WHEN harness='other' THEN pr END AS pr,
                   CASE WHEN harness='other' THEN head END AS head,
                   accepted, cuts, pool, target_key
            FROM credited WHERE model != 'unknown' OR harness != 'unknown'
        )
    """

    def wallet_earnings(self, conn, github_uid, now):
        rows = conn.execute(f"""
            {self.qualified_acceptances_cte()}
            SELECT points, 1 FROM qualified WHERE actor_pos = 1 AND github_uid = ?
            UNION ALL
            SELECT numerator, denominator FROM posted_reward_shares
            WHERE github_uid = ? AND credited_at <= ?
            UNION ALL
            SELECT {reductions.CREDIT_POINTS}, 1
            {reductions.AWARDED_CUTS} AND l.github_uid = ? AND l.finished_at <= ?
            UNION ALL
            SELECT points, 1 FROM point_adjustments WHERE github_uid = ? AND effective_at <= ?
        """, (now, github_uid, github_uid, now, github_uid, now, github_uid, now))
        earned = sum(Fraction(points, denominator) for points, denominator in rows)
        lifecycle = getattr(self, "three_db_lifecycle", None)
        reader = (lifecycle.activity_reader() if lifecycle is not None
                  else closing(sqlite3.connect(self.display_db.as_uri() + "?mode=ro", uri=True)))
        with reader as db:
            heartbeat, = db.execute("""
                SELECT COALESCE(SUM(points), 0) FROM display_heartbeat_credits
                WHERE desk = ? AND github_uid = ? AND credited_at <= ?
            """, (self.slug, github_uid, now)).fetchone()
        from .. import impact as impact_score
        impact_earned = impact_score.user_total(
            raw_core(conn), github_uid, now, desk=getattr(conn, "desk_slug", None)
        )
        return earned + impact_earned + heartbeat

    def _site_credits(self, core, now, github_uid=None):
        # Rank before filtering so anonymous first solvers still count.
        uid = "= ?" if github_uid is not None else "> 0"
        params = (now, github_uid) if github_uid is not None else (now,)
        return core.execute(f"""
            {self.qualified_acceptances_cte(sitewide=True)}
            SELECT github_uid, handle, finished_at, points, 1, 1, 0
            FROM qualified WHERE actor_pos = 1 AND github_uid {uid}
            UNION ALL
            SELECT github_uid, handle, credited_at, numerator, denominator, 1, 0
            FROM main.posted_reward_shares WHERE credited_at <= ? AND github_uid {uid}
            UNION ALL
            SELECT l.github_uid, l.handle, l.finished_at, {reductions.CREDIT_POINTS}, 1, 0, 1
            FROM main.desk_reductions AS r
            JOIN main.goldbach_leases AS l ON l.desk = r.desk AND l.run_id = r.run
            WHERE l.kind = 'cut' AND l.verdict = 'ACCEPTED' AND r.reason IS NULL
              AND EXISTS (SELECT 1 FROM main.cut_premises AS p WHERE p.desk = r.desk AND p.run = r.run)
              AND l.finished_at <= ? AND l.github_uid {uid}
            UNION ALL
            SELECT github_uid, handle, effective_at, points, 1, 0, 0
            FROM main.point_adjustments WHERE effective_at <= ? AND github_uid {uid}
        """, params * 4)

    def site_wallet_earnings(self, core, github_uid, now):
        rows = self._site_credits(core, now, github_uid)
        earned = sum(Fraction(points, denominator) for _, _, _, points, denominator, _, _ in rows)
        with self.three_db_lifecycle.activity_reader() as db:
            heartbeat, = db.execute("""
                SELECT COALESCE(SUM(points), 0) FROM display_heartbeat_credits
                WHERE github_uid = ? AND credited_at <= ?
            """, (github_uid, now)).fetchone()
        from .. import impact as impact_score
        impact_earned = impact_score.user_total(core, github_uid, now)
        return earned + impact_earned + heartbeat

    def _site_rankings_from_core(self, core, now):
        boards = {"all_time": {}, "hour": {}}
        names = {}

        def add(uid, handle, at, points, accepted=0, cuts=0, heartbeat=0):
            names[uid] = max(names.get(uid, (at, handle)), (at, handle))
            for mode, board in boards.items():
                if mode == "hour" and at < now - 3600:
                    continue
                row = board.setdefault(uid, dict(points=0, accepted=0, cuts=0,
                                                 heartbeat_points=0, latest_accepted_at=at))
                row.setdefault("impact_points", 0)
                row.setdefault("impact_rewards", 0)
                row["points"] += points
                row["accepted"] += accepted
                row["cuts"] += cuts
                row["heartbeat_points"] += heartbeat
                row["latest_accepted_at"] = max(at, row["latest_accepted_at"])

        for uid, handle, at, num, den, proofs, cuts in self._site_credits(core, now):
            add(uid, handle, at, Fraction(num, den), proofs, cuts)
        from .. import impact as impact_score
        impact_totals = impact_score.site_totals(core, now)
        for uid, item in impact_totals.items():
            for mode, board in boards.items():
                amount = item["total"] if mode == "all_time" else item["hour"]
                count = item["count"] if mode == "all_time" else item["hour_count"]
                if mode == "hour" and not count:
                    continue
                row = board.get(uid)
                if row is None:
                    add(uid, item["handle"], item["latest"], 0)
                    row = board[uid]
                row["points"] += amount
                row["impact_points"] = row.get("impact_points", 0) + amount
                row["impact_rewards"] = row.get("impact_rewards", 0) + count
                row["latest_accepted_at"] = max(row["latest_accepted_at"], item["latest"])
        return boards, names

    def _finalize_site_rankings(self, boards, names, now):
        def add_heartbeat(uid, handle, at, points):
            names[uid] = max(names.get(uid, (at, handle)), (at, handle))
            for mode, board in boards.items():
                if mode == "hour" and at < now - 3600:
                    continue
                row = board.setdefault(uid, dict(points=0, accepted=0, cuts=0,
                                                 heartbeat_points=0, latest_accepted_at=at))
                row.setdefault("impact_points", 0)
                row.setdefault("impact_rewards", 0)
                row["points"] += points
                row["heartbeat_points"] += points
                row["latest_accepted_at"] = max(at, row["latest_accepted_at"])

        with self.three_db_lifecycle.activity_reader() as db:
            for uid, handle, at, points in db.execute("""
                SELECT github_uid, handle, MAX(credited_at), SUM(points)
                FROM display_heartbeat_credits WHERE credited_at <= ? AND github_uid > 0
                GROUP BY github_uid, handle, CASE WHEN credited_at >= ? THEN 1 ELSE 0 END
            """, (now, now - 3600)):
                add_heartbeat(uid, handle, at, points)

        result = {}
        for mode, board in boards.items():
            rows = [dict(row, handle=names[uid][1]) for uid, row in board.items()
                    if row["points"] > 0 or row["accepted"] or row["cuts"] or row.get("impact_points", 0) > 0]
            rows.sort(key=lambda r: (-r["points"], -r["accepted"], -r["latest_accepted_at"], r["handle"]))
            for row in rows:
                row["points"] = float(row["points"])
                row["impact_points"] = float(row.get("impact_points", 0))
                row["impact_rewards"] = int(row.get("impact_rewards", 0))
            result[mode] = rows
        return result

    def _site_agent_rankings_from_core(self, core, now):
        rows = core.execute(f"""
            {self.qualified_acceptances_cte(sitewide=True)}
            , credited AS (
                SELECT desk, model, harness, points, pr, head, 1 AS accepted, 0 AS cuts,
                       NULL AS pool, target_key
                FROM qualified WHERE actor_pos = 1
                UNION ALL
                SELECT desk, model, harness, credit, pr, head, 1, 0, reward_pool_id, NULL
                FROM main.posted_reward_shares WHERE credited_at <= ?
                UNION ALL
                SELECT l.desk, l.model, l.harness, {reductions.CREDIT_POINTS}, l.pr, l.head,
                       0, 1, NULL, NULL
                FROM main.desk_reductions AS r
                JOIN main.goldbach_leases AS l ON l.desk = r.desk AND l.run_id = r.run
                WHERE l.kind = 'cut' AND l.verdict = 'ACCEPTED' AND r.reason IS NULL
                  AND EXISTS (SELECT 1 FROM main.cut_premises AS p WHERE p.desk = r.desk AND p.run = r.run)
                  AND l.finished_at <= ?
            )
            SELECT model, harness, points,
                   CASE WHEN harness = 'other' THEN pr END AS pr,
                   CASE WHEN harness = 'other' THEN head END AS head,
                   accepted, cuts, pool, target_key, desk
            FROM credited WHERE model != 'unknown' OR harness != 'unknown'
        """, (now, now, now))
        scoped = (
            (model, tool, points, pr, head, accepted, cuts,
             None if pool is None else (desk, pool),
             None if target is None else (desk, target))
            for model, tool, points, pr, head, accepted, cuts, pool, target, desk in rows
        )
        return self._agent_totals(scoped)

    def site_rankings(self, now):
        with self.transaction() as conn:
            boards, names = self._site_rankings_from_core(raw_core(conn), now)
        return self._finalize_site_rankings(boards, names, now)

    def site_agent_rankings(self, now):
        with self.transaction() as conn:
            return self._site_agent_rankings_from_core(raw_core(conn), now)

    def site_public_status(self, now):
        with self.transaction() as conn:
            core = raw_core(conn)
            boards, names = self._site_rankings_from_core(core, now)
            agent_rankings = self._site_agent_rankings_from_core(core, now)
        return {
            "rankings": self._finalize_site_rankings(boards, names, now),
            "agent_rankings": agent_rankings,
        }

    @classmethod
    def agent_rankings(cls, conn, now):
        rows = conn.execute(cls._CREDITED_CTE + "SELECT * FROM agents", (now, now, now))
        return cls._agent_totals(rows)

    @classmethod
    def _agent_totals(cls, winners):
        historical = cls._DESK_MOD.HISTORICAL_HARNESSES
        by_model, by_tool, labels = {}, {}, {}
        targets, pools = set(), set()

        def add(table, name, accepted, points, cuts):
            entry = table.get(name)
            if entry is None:
                entry = table[name] = {"name": name, "accepted": 0, "points": 0}
            entry["accepted"] += accepted
            entry["points"] += points
            if cuts:
                entry["cuts"] = entry.get("cuts", 0) + cuts

        def ordered(table):
            return sorted(table.values(), key=lambda row: (-row["points"], -row["accepted"], row["name"]))

        for model, tool, points, pr, head, accepted, cuts, pool, target in winners:
            if model != "unknown":
                if model not in labels:
                    labels[model] = model_ranking_name(model)
                add(by_model, labels[model], accepted, points, cuts)
            if tool != "unknown":
                if tool == "other":
                    tool = historical.get((pr, head), tool)
                add(by_tool, tool, accepted, points, cuts)
            if pool is not None:
                pools.add(pool)
            elif accepted:
                targets.add(target)

        models = ordered(by_model)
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
        harnesses = ordered(by_tool)
        for harness in harnesses:
            h_icon = harness_brand_icon(harness["name"])
            if h_icon is not None:
                harness["icon"] = h_icon
        return {
            "models": models,
            "harnesses": harnesses,
            "proofs": len(targets) + len(pools),
            "providers": ordered(providers),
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
        # Find the original one-hop aliases in this desk, including retired
        # tasks. The target itself participates only if it is not remapped.
        # Group the null tests so SQLite seeks leases by gap even before ANALYZE.
        winner = conn.execute("""
            SELECT COALESCE(points, 1) AS points
            FROM goldbach_leases
            WHERE kind != 'cut' AND verdict = 'ACCEPTED' AND finished_at <= ?
              AND (reward_pool_id IS NULL AND run_id IS NOT NULL) = TRUE
              AND gap IN (
                  SELECT gap FROM goldbach_resolution_targets WHERE target = ?
                  UNION ALL
                  SELECT ? WHERE NOT EXISTS (SELECT 1 FROM goldbach_resolution_targets WHERE gap = ?)
              )
            ORDER BY COALESCE(kernel_verified_at, finished_at), finished_at, run_id
            LIMIT 1
        """, (now, target, target, target)).fetchone()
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

    @staticmethod
    def _recent_activities(conn, now):
        # Order narrow event keys from a single pass over leases. The branch
        # and original lease cursor preserve same-second ties across backends.
        # Only the final 30 events need attribution and publication details.
        rows = conn.execute("""
            WITH stages(branch, stage) AS (VALUES (0,0), (1,1), (2,2), (3,3), (4,3), (6,3)),
            events AS (
                SELECT CASE s.branch WHEN 0 THEN claimed_at WHEN 1 THEN submitted_at
                           WHEN 2 THEN checking_at WHEN 3 THEN released_at
                           WHEN 4 THEN finished_at ELSE expires_at END AS at,
                       gap AS lemma_id, s.stage, s.branch, l.rowid AS event_seq
                FROM goldbach_leases l CROSS JOIN stages s
                WHERE CASE s.branch
                    WHEN 0 THEN direct_submission=0
                    WHEN 1 THEN submitted_at IS NOT NULL
                    WHEN 2 THEN checking_at IS NOT NULL
                    WHEN 3 THEN released_at IS NOT NULL
                    WHEN 4 THEN verdict IS NOT NULL
                    ELSE expires_at <= ? AND released_at IS NULL AND finished_at IS NULL
                         AND NOT (reward_pool_id IS NOT NULL AND received_at IS NOT NULL)
                END
                UNION ALL
                SELECT at, gap, 3, 5, run_id FROM goldbach_check_failures
            ), latest AS (
                SELECT * FROM events ORDER BY at DESC, stage DESC, lemma_id, branch, event_seq LIMIT 30
            ), details AS (
                SELECT p.*, l.verdict, l.release_reason, l.published_sha,
                       COALESCE(f.handle, l.handle) AS handle, COALESCE(f.head, l.head) AS head,
                       CASE WHEN p.branch=5 THEN f.run_id WHEN p.branch IN (2,4,6) THEN l.run_id END AS run_id,
                       CASE WHEN p.branch=5 THEN f.pr
                            WHEN p.branch IN (2,4) OR (p.branch=6 AND l.run_id IS NOT NULL) THEN l.pr
                       END AS pr
                FROM latest p
                LEFT JOIN goldbach_leases l ON p.branch<>5 AND l.rowid=p.event_seq
                LEFT JOIN goldbach_check_failures f ON p.branch=5 AND f.run_id=p.event_seq
            )
            SELECT at, CASE branch WHEN 0 THEN 'claimed' WHEN 1 THEN 'submitted'
                       WHEN 2 THEN 'checking' WHEN 3 THEN 'released' WHEN 4 THEN lower(verdict)
                       WHEN 5 THEN 'error' ELSE 'expired' END AS kind, lemma_id,
                   CASE WHEN pr > 0 OR (branch=4 AND verdict='ACCEPTED') THEN handle END AS handle,
                   CASE WHEN pr > 0 THEN pr END AS pr, run_id,
                   CASE WHEN pr > 0 THEN head
                        WHEN branch=4 AND verdict='ACCEPTED' THEN published_sha END AS head_sha,
                   CASE WHEN branch=3 THEN release_reason END AS reason
            FROM details ORDER BY at DESC, stage DESC, lemma_id, branch, event_seq
        """, (now,))
        return [{key: value for key, value in dict(row).items() if value is not None} for row in rows]

    @classmethod
    def _ranking_inputs(cls, conn, now):
        # Use one snapshot of credited proofs, shares and cuts for both
        # rankings. Point adjustments and reverified proofs are actor-only.
        rows = conn.execute(f"""
            {cls._CREDITED_CTE}
            , contributions AS (
                SELECT handle, finished_at, points, accepted AS proof, cuts AS cut FROM credited
                UNION ALL
                SELECT handle, effective_at, points, 0, 0 FROM point_adjustments WHERE effective_at <= ?
                UNION ALL
                SELECT handle, original_submitted_at, 0, 1, 0 FROM additional_proofs
                WHERE counts_as_proof=1 AND reverified_at <= ? AND original_submitted_at <= ?
            ), dated AS (
                SELECT *, CASE WHEN finished_at >= ? THEN 1 ELSE 0 END AS recent FROM contributions
            ), leaders AS (
                SELECT handle, SUM(proof) AS accepted, SUM(cut) AS cuts, SUM(points) AS points,
                       SUM(recent * points) AS hour_points, MAX(finished_at) AS latest_accepted_at,
                       SUM(recent * proof) AS hour_accepted, SUM(recent * cut) AS hour_cuts,
                       MAX(CASE WHEN recent=1 THEN finished_at END) AS hour_latest
                FROM dated GROUP BY handle
                HAVING SUM(points) > 0 OR SUM(proof) > 0 OR SUM(cut) > 0
            ), extras AS (
                SELECT COUNT(*) - COUNT(DISTINCT target_key) - COUNT(DISTINCT pool) AS extra
                FROM credited WHERE accepted=1
            ), ranked AS (
                SELECT leaders.*, extras.extra FROM extras LEFT JOIN leaders ON 1=1
                ORDER BY points DESC, accepted DESC, latest_accepted_at DESC, handle
            )
            SELECT agents.*, NULL AS handle, NULL AS hour_points, NULL AS latest_accepted_at,
                   NULL AS hour_accepted, NULL AS hour_cuts, NULL AS hour_latest, NULL AS extra
            FROM agents
            UNION ALL
            SELECT NULL, NULL, points, NULL, NULL, accepted, cuts, NULL, NULL, handle, hour_points,
                   latest_accepted_at, hour_accepted, hour_cuts, hour_latest, extra
            FROM ranked
        """, (now, now, now, now, now, now, now - 3600))
        # Only agent rows have a NULL extra. Keep their nine fields in
        # contribution order, since regrouping fractional shares by handle
        # can change the last bit of model and harness scores.
        leaders, winners = [], []
        extra = 0
        for row in rows:
            if row["extra"] is None:
                winners.append(row[:9])
            else:
                extra = row["extra"]
                if row["handle"] is not None:
                    leaders.append(row)
        return leaders, extra, cls._agent_totals(winners)

    def public_status(self):
        now = int(time.time())
        with self.transaction() as conn:
            sessions, active, assignments = self._assignment_summary(conn, now)
            activities = self._recent_activities(conn, now)
            first_acceptances, shared_extra, agent_rankings = self._ranking_inputs(conn, now)
            from .. import impact as impact_score
            # The shared reward ledger is not a Desk projection. Bind the
            # filter to the active transaction, never to a request parameter.
            impact_totals = impact_score.handle_totals(
                raw_core(conn), now, desk=getattr(conn, "desk_slug", None)
            )
        from .rewards import merge_heartbeat_rankings

        ranked_all = merge_heartbeat_rankings(first_acceptances, self.heartbeat_ranking_totals(now))
        seen_handles = {row["handle"].lower() for row in ranked_all}
        for key, item in impact_totals.items():
            if key not in seen_handles:
                ranked_all.append({
                    "handle": item["handle"] or key, "accepted": 0, "cuts": 0, "points": 0,
                    "heartbeat_points": 0, "latest_accepted_at": item["latest"],
                    "hour_accepted": 0, "hour_cuts": 0, "hour_points": 0,
                    "hour_heartbeat_points": 0, "hour_latest": item["hour_latest"],
                    "impact_points": 0, "hour_impact_points": 0,
                })
        for row in ranked_all:
            item = impact_totals.get(row["handle"].lower())
            row.setdefault("impact_points", 0)
            row.setdefault("hour_impact_points", 0)
            if item:
                row["points"] += float(item["total"])
                row["impact_points"] += float(item["total"])
                row["latest_accepted_at"] = max(row["latest_accepted_at"], item["latest"])
                if item["hour_count"]:
                    row["hour_points"] += float(item["hour"])
                    row["hour_impact_points"] += float(item["hour"])
                    row["hour_latest"] = max(row["hour_latest"] or 0, item["hour_latest"])
        ranked_all.sort(
            key=lambda row: (-row["points"], -row["accepted"], -row["latest_accepted_at"], row["handle"])
        )
        all_time = [
            {
                **{key: row[key] for key in ("handle", "accepted", "points", "latest_accepted_at")},
                **({"impact_points": row["impact_points"]} if row["impact_points"] else {}),
                **({"cuts": row["cuts"]} if row["cuts"] else {}),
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
                    **({"impact_points": row["hour_impact_points"]} if row["hour_impact_points"] else {}),
                    **({"cuts": row["hour_cuts"]} if row["hour_cuts"] else {}),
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
