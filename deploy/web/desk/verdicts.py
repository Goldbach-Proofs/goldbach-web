"""权威核验队列、内核快速通道与裁决结果落库（VerdictsMixin）。

【设计意图】
将 CI 核验机交互协议与最终裁决结算集中管理，与面向贡献者的认领/提交接口清晰隔离，便于对接未来弹性核验池或新内核验证器。

【核心实现】
- CI 调度与授权：`pending()`（拉取待核验队列）、`authorize()`（校验上传收件回执 `received_at` 与 1 小时截止时间 `intake_closes_at` 后签发单次核验令牌）、`proof_siblings()`（同题并发提交查询）。
- 核验过程与落库：`kernel_verified()`（快速通道首解锁定）、`record_diagnostic()`、`record_published()`、`record_verdict(..., intake_now)`（首个 ACCEPTED 自动开启 1 小时共享奖池并锁定总分）与 `settle()`（历史首解题、反证与拆题组合结算）。
- 研究目录派生：`research_gaps()` 汇总实时已证、拆题、共享奖池与可领状态。
"""

import json
import sqlite3
import time

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from ..logging_util import emit_event
from .protocol import (
    CHECK_SECONDS,
    HEAD,
    QUEUE_BATCH,
    QUEUE_RETRY_SECONDS,
    SHA256_HEX,
    canonical_handle,
    error,
    nonneg_id,
    positive_id,
)


# Keep the two expiry ranges disjoint. Both can use the partial indexes for
# unfinished leases, including expired pool submissions that still await CI.
_ACTIVE_ASSIGNMENTS = """
    SELECT gap, CASE WHEN COUNT(run_id) > 0 THEN 'checking'
                     WHEN COUNT(submitted_at) > 0 THEN 'submitted'
                     ELSE 'working' END AS phase, COUNT(*) AS active
    FROM (
        SELECT gap, submitted_at, run_id FROM goldbach_leases
        WHERE released_at IS NULL AND finished_at IS NULL AND expires_at > ?
        UNION ALL
        SELECT gap, submitted_at, run_id FROM goldbach_leases
        WHERE released_at IS NULL AND finished_at IS NULL AND expires_at <= ?
          AND reward_pool_id IS NOT NULL AND received_at IS NOT NULL
    ) AS live_leases
    GROUP BY gap
"""


class VerdictsMixin:
    @staticmethod
    def proved_gaps(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
            return set()
        return {gap for gap, in conn.execute("SELECT gap FROM assembled_proofs")} | {
            row[0] for row in conn.execute("""
                SELECT DISTINCT json_extract(CAST(body AS TEXT), '$.lemma_id')
                FROM verdicts
                WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
                  AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove'
            """)
        }

    def resolution_group(self, gaps):
        targets = {self.refutation_targets.get(gap, gap) for gap in gaps}
        return targets | {gap for gap, target in self.refutation_targets.items() if target in targets}

    def contrary_gaps(self, proved):
        return (
            {gap for gap, target in self.refutation_targets.items() if target in proved}
            | {target for gap, target in self.refutation_targets.items() if gap in proved}
        )

    def gap_is_resolved(self, conn, gap_id):
        # The accepted_lemma index permits an exact lookup without reading every verdict.
        keys = tuple(self.resolution_group({gap_id}))
        placeholders = ",".join("?" for _ in keys)
        if getattr(conn, "desk_slug", None):
            # Scoped three-DB/PostgreSQL connections always include the verdicts table;
            # combine all three resolution checks into one round-trip.
            return conn.execute(
                f"""SELECT 1 WHERE EXISTS(SELECT 1 FROM assembled_proofs WHERE gap IN ({placeholders}))
                    OR EXISTS(SELECT 1 FROM goldbach_leases WHERE kind='refute' AND verdict='ACCEPTED' AND gap IN ({placeholders}))
                    OR EXISTS(SELECT 1 FROM verdicts
                              WHERE json_extract(CAST(body AS TEXT),'$.lemma_id') IN ({placeholders})
                                AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                                AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove')""",
                (*keys, *keys, *keys),
            ).fetchone() is not None
        if conn.execute(f"SELECT 1 FROM assembled_proofs WHERE gap IN ({placeholders}) LIMIT 1", keys).fetchone():
            return True
        if conn.execute(
            f"SELECT 1 FROM goldbach_leases WHERE kind='refute' AND verdict='ACCEPTED' AND gap IN ({placeholders}) LIMIT 1",
            keys,
        ).fetchone():
            return True
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
            return False
        return conn.execute(
            f"""SELECT 1 FROM verdicts
                WHERE json_extract(CAST(body AS TEXT),'$.lemma_id') IN ({placeholders})
                  AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                  AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'
                LIMIT 1""",
            keys,
        ).fetchone() is not None

    def conflicts_with_accepted_result(self, conn, gap, kind):
        # Separate registered negations share the original task's score and settlement.
        contrary = self.contrary_gaps({gap})
        positive = {gap} if kind == "prove" else contrary
        negative = contrary if kind == "prove" else {gap}
        for key in positive:
            if conn.execute(
                "SELECT 1 FROM goldbach_leases WHERE gap=? AND kind='refute' AND verdict='ACCEPTED' LIMIT 1",
                (key,),
            ).fetchone():
                return True
        for key in negative:
            if conn.execute("SELECT 1 FROM assembled_proofs WHERE gap=?", (key,)).fetchone():
                return True
            if conn.execute(
                """SELECT 1 FROM verdicts
                   WHERE json_extract(CAST(body AS TEXT),'$.lemma_id')=?
                     AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                     AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'
                   LIMIT 1""",
                (key,),
            ).fetchone():
                return True
        return False

    def resolution_sets(self, conn, refs=None):
        """Read both dependency sets in one transaction, reusing any scoped refutation query."""
        if hasattr(conn, "resolution_ids"):
            proved, refuted = conn.resolution_ids(refs)
        else:
            proved = self.proved_gaps(conn)
            refuted = set(reductions.refutations(conn) if refs is None else refs)
        return self.resolution_group(proved | refuted), refuted

    def resolved_gaps(self, conn):
        return self.resolution_sets(conn)[0]

    def settle(self, conn, gap, kind, now, *, external_state=None):
        settled_ids = set(self.resolution_group({gap}))
        settled = [(key,) for key in settled_ids]
        disproved = {gap} if kind == "refute" else self.contrary_gaps({gap})
        conn.executemany("UPDATE reductions SET state='superseded' WHERE parent=? AND state='live'", settled)
        conn.executemany(
            "UPDATE reductions SET state='refuted' WHERE state='live' AND run IN (SELECT run FROM cut_premises WHERE child=?)",
            [(key,) for key in disproved],
        )
        settled.extend((key,) for key in reductions.inactive_tasks(conn, self.gaps))
        if external_state is not None:
            ext_resolved, ext_refuted, ggraph = external_state
            all_resolved = self.resolved_gaps(conn) | ext_resolved | settled_ids
            all_refuted = set(reductions.refutations(conn).keys()) | ext_refuted | disproved
        else:
            ggraph = None
            all_resolved = self.all_resolved_gaps(conn) | settled_ids
            all_refuted = self.all_refuted_gaps(conn) | disproved
        settled.extend((key,) for key in self.superseded_static_gaps(all_resolved, all_refuted, global_graph=ggraph))
        # +run_id IS NULL avoids SQLite UNIQUE(run_id) NULL scans; prefilter to active open leases.
        open_cond = "released_at IS NULL AND finished_at IS NULL AND +run_id IS NULL AND expires_at > ? AND reward_pool_id IS NULL"
        active = {r[0] for r in conn.execute(f"SELECT DISTINCT gap FROM goldbach_leases WHERE {open_cond}", (now,))}
        if to_release := [(now, key, now) for key, in settled if key in active]:
            conn.executemany(f"UPDATE goldbach_leases SET released_at = ?, release_reason = 'superseded' WHERE gap = ? AND {open_cond}", to_release)

    def pending(self, now, limit=QUEUE_BATCH):
        with self.transaction(write=False) as conn:
            has_pending = conn.execute("""
                SELECT 1 FROM goldbach_leases
                WHERE pr > 0 AND +run_id IS NULL AND released_at IS NULL AND expires_at > ?
                  AND (last_polled_at IS NULL OR last_polled_at <= ?)
                LIMIT 1
            """, (now, now - QUEUE_RETRY_SECONDS)).fetchone()
        if has_pending is None:
            return 200, {"pending": []}
        with self.transaction(write=True) as conn:
            rows = conn.execute("""
                SELECT token_hash, pr, head, handle, gap FROM goldbach_leases
                WHERE pr > 0 AND +run_id IS NULL AND released_at IS NULL AND expires_at > ?
                  AND (last_polled_at IS NULL OR last_polled_at <= ?)
                ORDER BY last_polled_at IS NOT NULL, last_polled_at, submitted_at, rowid LIMIT ?
            """, (now, now - QUEUE_RETRY_SECONDS, limit)).fetchall()
            if rows:
                conn.executemany(
                    "UPDATE goldbach_leases SET last_polled_at = ? WHERE token_hash = ?",
                    [(now, row["token_hash"]) for row in rows],
                )
            return 200, {"pending": [{key: row[key] for key in ("pr", "head", "handle", "gap")} for row in rows]}

    def proof_siblings(self, body, supplied, raw_body):
        """Return public submissions bound to the winner's exact frozen proposition."""
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        run, gap, after = body.get("run_id"), body.get("gap"), body.get("after", 0)
        if not positive_id(run) or not isinstance(gap, str) or type(after) is not int or after < 0:
            return error(400, "invalid_publication")
        with self.transaction() as conn:
            rows = conn.execute("""
                SELECT s.rowid AS cursor, s.pr, s.head, s.handle,
                       EXISTS(SELECT 1 FROM goldbach_leases a WHERE a.pr=s.pr AND a.pr>0
                              AND a.head=s.head AND a.gap=s.gap AND a.kind=s.kind
                              AND a.statement_sha256=s.statement_sha256 AND a.handle=s.handle
                              AND a.verdict='ACCEPTED') AS accepted,
                       EXISTS(SELECT 1 FROM goldbach_leases a WHERE a.pr=s.pr AND a.pr>0
                              AND a.head=s.head AND a.run_id IS NOT NULL AND a.finished_at IS NULL) AS checking
                FROM goldbach_leases w JOIN goldbach_leases s
                  ON s.gap=w.gap AND s.statement_sha256=w.statement_sha256 AND s.kind=w.kind
                WHERE w.run_id=? AND w.gap=? AND w.kind='prove' AND w.verdict='ACCEPTED'
                  AND s.pr>0 AND s.pr!=w.pr AND s.rowid>?
                ORDER BY s.rowid LIMIT 20
            """, (run, gap, after)).fetchall()
            return 200, {"siblings": [dict(row) for row in rows]}

    def authorize(self, body, supplied, raw_body, now):
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")

        dry_run = body.get("dry_run") is True
        if "dry_run" in body and not isinstance(body["dry_run"], bool):
            return error(400, "invalid_authorization")
        pr, head, run_id = body.get("pr"), body.get("head"), body.get("run_id")
        handle, gap = canonical_handle(body.get("handle")), body.get("gap")
        statement_hash = body.get("statement_sha256")
        if (
            not nonneg_id(pr, 9_999_999)
            or not positive_id(run_id)
            or not isinstance(head, str)
            or not HEAD.fullmatch(head)
            or not handle
            or not isinstance(gap, str)
            or (not isinstance(statement_hash, str) and not (dry_run and statement_hash is None))
        ):
            return error(400, "invalid_authorization")
        with self.transaction(write=not dry_run) as conn:
            lease = conn.execute("""
                SELECT * FROM goldbach_leases WHERE pr = ? AND head = ? AND handle = ? AND gap = ?
                ORDER BY (run_id = ?) DESC, claimed_at DESC, rowid DESC LIMIT 1
            """, (pr, head, handle, gap, run_id)).fetchone()
            expected_hash = (
                statement_hash
                if statement_hash is not None
                else (lease["statement_sha256"] if lease is not None else None)
            )
            if (
                lease is None
                or lease["released_at"] is not None
                or lease["statement_sha256"] != expected_hash
                or (not dry_run and lease["kind"] != body.get("kind", "prove"))
                or ("kind" in body and lease["kind"] != body["kind"])
                or (
                    (not dry_run and (lease["kind"] != "prove" or reductions.GENERATED_ID.fullmatch(gap) or body.get("module")))
                    and (lease["target_module"] or self.gaps.get(gap, {}).get("module")) != body.get("module")
                )
                or (
                    dry_run
                    and body.get("module") is not None
                    and (lease["target_module"] or self.gaps.get(gap, {}).get("module")) != body.get("module")
                )
                or reductions.digest(reductions.catalogue(conn, self.gaps).get(gap, {}).get("statement", "")) != expected_hash
            ):
                return error(409, "no_matching_submission")
            _, ban = self._lease_moderation(conn, lease["github_uid"], handle, now)
            if ban is not None:
                return error(409, "account_banned")
            if lease["run_id"] == run_id and lease["expires_at"] > now and lease["finished_at"] is None:
                return 200, {"authorized": True}
            retry = (
                lease["run_id"] is not None
                and run_id > lease["run_id"]
                and conn.execute("SELECT 1 FROM goldbach_check_failures WHERE run_id=?", (lease["run_id"],)).fetchone() is not None
            )
            pool_id = lease["reward_pool_id"]
            cutoff = None
            if pool_id:
                cutoff, = conn.execute(
                    "SELECT COALESCE(intake_closes_at,closes_at) FROM reward_pools WHERE id=?",
                    (pool_id,),
                ).fetchone()
                if lease["received_at"] is None:
                    return error(503, "awaiting_upload_receipt")
                if cutoff is not None and lease["received_at"] >= cutoff:
                    return error(409, "reward_window_closed")
            if not retry and (lease["run_id"] is not None or (not pool_id and lease["expires_at"] <= now)):
                return error(409, "submission_unavailable")
            if (not pool_id or cutoff is None) and gap in self.resolved_gaps(conn):
                return error(409, "gap_already_proved")
            if conn.execute("SELECT 1 FROM goldbach_leases WHERE run_id = ?", (run_id,)).fetchone():
                return error(409, "run_already_authorized")
            if conn.execute("""
                SELECT 1 FROM goldbach_leases WHERE pr = ? AND head = ? AND run_id IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM goldbach_check_failures f WHERE f.run_id=goldbach_leases.run_id)
            """, (pr, head)).fetchone():
                return error(409, "head_already_authorized")

            if not dry_run:
                conn.execute("""
                    UPDATE goldbach_leases SET run_id = ?, checking_at = ?, expires_at = ?, finished_at = NULL, verdict = NULL
                    WHERE token_hash = ?
                """, (run_id, now, now + CHECK_SECONDS, lease["token_hash"]))
            return 200, {"authorized": True}

    def kernel_verified(self, body, supplied, raw_body, now):
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        run_id, gap, head = body.get("run_id"), body.get("gap"), body.get("head")
        if not positive_id(run_id) or not isinstance(gap, str) or not isinstance(head, str) or not HEAD.fullmatch(head):
            return error(400, "invalid_kernel_verified")
        with self.transaction(write=True) as conn:
            lease = conn.execute(
                "SELECT * FROM goldbach_leases WHERE run_id = ? AND gap = ? AND head = ?",
                (run_id, gap, head),
            ).fetchone()
            if lease is None:
                return error(409, "no_matching_run")
            sinfo = self.strike_info(lease["github_uid"], lease["handle"], now)
            if sinfo["throttled"]:
                return 200, {"stored": True, "kernel_verified_at": None, "throttled": True}
            verified_at = lease["kernel_verified_at"] or now
            conn.execute(
                "UPDATE goldbach_leases SET kernel_verified_at = COALESCE(kernel_verified_at, ?) WHERE token_hash = ?",
                (now, lease["token_hash"]),
            )
            return 200, {"stored": True, "kernel_verified_at": verified_at, "throttled": False}

    def record_diagnostic(self, body, supplied, raw_body, now):
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        gap, head = body.get("gap"), body.get("head")
        run_id = body.get("run_id")
        diagnostic = body.get("diagnostic")
        if (
            not isinstance(gap, str)
            or not isinstance(head, str)
            or not HEAD.fullmatch(head)
            or (run_id is not None and not positive_id(run_id))
            or not isinstance(diagnostic, str)
        ):
            return error(400, "invalid_diagnostic")
        text = diagnostic[:8000]
        with self.transaction(write=True) as conn:
            conn.execute(
                "UPDATE goldbach_leases SET private_diagnostic = ? WHERE gap = ? AND head = ? AND (? IS NULL OR run_id = ?)",
                (text, gap, head, run_id, run_id),
            )
        return 200, {"stored": True}

    def record_superseded(self, body, supplied, raw_body, now):
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        pr = body.get("pr")
        gap = body.get("gap")
        head = body.get("head")
        superseded_head = body.get("superseded_head")
        handle = canonical_handle(body.get("handle"))
        diagnostic = body.get("diagnostic")
        task_kind = body.get("kind")
        module = body.get("module")
        statement_sha256 = body.get("statement_sha256")
        if (
            type(pr) is not int
            or pr != 0
            or not isinstance(gap, str)
            or not gap
            or not isinstance(head, str)
            or not HEAD.fullmatch(head)
            or not isinstance(superseded_head, str)
            or not HEAD.fullmatch(superseded_head)
            or head == superseded_head
            or not handle
            or (diagnostic is not None and not isinstance(diagnostic, str))
            or task_kind not in ("prove", "refute", "cut")
            or not isinstance(module, str)
            or not module.strip()
            or not isinstance(statement_sha256, str)
            or not SHA256_HEX.fullmatch(statement_sha256)
        ):
            return error(400, "invalid_supersede")
        kind_filter = task_kind
        module_filter = module.strip()
        stmt_filter = statement_sha256
        text = (diagnostic or f"Superseded in CI queue by newer submission {superseded_head[:12]}.").strip()[:8000]
        target_clause = """
            pr = ? AND head = ? AND handle = ? AND gap = ?
            AND kind = ?
            AND COALESCE(target_module, ?) = ?
            AND statement_sha256 = ?
        """
        with self.transaction(write=True) as conn:
            default_module = (reductions.catalogue(conn, self.gaps).get(gap) or {}).get("module") or ""
            target_params = (
                pr,
                head,
                handle,
                gap,
                kind_filter,
                default_module,
                module_filter,
                stmt_filter,
            )
            # Protect any started, shared-reward, or verdicted lease matching this submission head
            # regardless of whether target_module was NULL on a legacy row.
            protected = conn.execute(
                """SELECT 1 FROM goldbach_leases
                   WHERE pr = ? AND head = ?
                     AND (reward_pool_id IS NOT NULL OR run_id IS NOT NULL OR verdict IS NOT NULL)
                   LIMIT 1""",
                (pr, head),
            ).fetchone() is not None
            released = conn.execute(
                f"""UPDATE goldbach_leases
                    SET released_at = ?, release_reason = 'superseded',
                        superseded_by = ?, superseded_head = ?,
                        private_diagnostic = COALESCE(private_diagnostic, ?)
                    WHERE {target_clause}
                      AND verdict IS NULL AND released_at IS NULL AND finished_at IS NULL
                      AND +run_id IS NULL AND reward_pool_id IS NULL""",
                (now, handle, superseded_head, text, *target_params),
            ).rowcount
        return 200, {"stored": True, "released": released, "protected": protected}

    def record_published(self, body, supplied, raw_body, now):
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        run_id = body.get("run_id")
        gap = body.get("gap")
        commit_sha = body.get("commit_sha")
        check_id = body.get("check_id")
        if (
            not positive_id(run_id)
            or not isinstance(gap, str)
            or not isinstance(commit_sha, str)
            or not HEAD.fullmatch(commit_sha)
            or (check_id is not None and not positive_id(check_id, (1 << 53) - 1))
        ):
            return error(400, "invalid_published")
        with self.transaction(write=True) as conn:
            lease = conn.execute(
                "SELECT * FROM goldbach_leases WHERE run_id = ? AND gap = ? AND verdict = 'ACCEPTED'",
                (run_id, gap),
            ).fetchone()
            if lease is None:
                return error(409, "no_accepted_run")
            # One merge commit can publish several accepted proofs. The authorized-head index
            # is unique per (pr, head), so only the first lease of a commit may take the commit
            # as its head; the others keep their registered head and still record the publication.
            conn.execute(
                """UPDATE goldbach_leases SET published_sha = ?,
                          head = CASE WHEN EXISTS (
                              SELECT 1 FROM goldbach_leases
                              WHERE pr = ? AND head = ? AND run_id IS NOT NULL AND token_hash != ?
                          ) THEN head ELSE ? END
                   WHERE token_hash = ?""",
                (commit_sha, lease["pr"], commit_sha, lease["token_hash"], commit_sha, lease["token_hash"]),
            )
            conn.execute(
                "UPDATE cut_tasks SET descriptor = json_set(descriptor, '$.cut_origin.head', ?) "
                "WHERE json_extract(descriptor, '$.cut_origin.run') = ?",
                (commit_sha, run_id),
            )
            reductions.invalidate_catalogue_cache()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
                if check_id is not None:
                    conn.execute(
                        "UPDATE verdicts SET body = CAST(json_set(CAST(body AS TEXT), '$.head_sha', ?, '$.check_id', ?) AS BLOB) "
                        "WHERE run_id = ?",
                        (commit_sha, check_id, run_id),
                    )
                else:
                    conn.execute(
                        "UPDATE verdicts SET body = CAST(json_set(CAST(body AS TEXT), '$.head_sha', ?) AS BLOB) "
                        "WHERE run_id = ?",
                        (commit_sha, run_id),
                    )
        return 200, {"published": True, "commit_sha": commit_sha}

    def record_check_failure(self, pr, head, run, now):
        """Return whether this delivery finished a pending lease on this desk."""
        # Keep the run identity for late or repeated delivery. Only an author-authorized
        # new run may resume this exact registered submission.
        with self.transaction(write=True) as conn:
            result = conn.execute("""
                UPDATE goldbach_leases SET finished_at=?
                WHERE pr=? AND head=? AND run_id=? AND verdict IS NULL
                  AND released_at IS NULL AND finished_at IS NULL
                RETURNING gap, handle
            """, (now, pr, head, run)).fetchone()
            if result:
                conn.execute(
                    "INSERT OR IGNORE INTO goldbach_check_failures VALUES (?, ?, ?, ?, ?, ?)",
                    (run, now, result["gap"], result["handle"], pr, head),
                )
            return result is not None

    def resolve_module(self, module):
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT gap,kind,statement_sha256 FROM goldbach_leases WHERE target_module=? ORDER BY rowid DESC LIMIT 1",
                (module,),
            ).fetchone()
            if not row:
                return None
            gap = reductions.catalogue(conn, self.gaps).get(row["gap"])
            if not gap or reductions.digest(gap["statement"]) != row["statement_sha256"]:
                return None
            return {"kind": row["kind"], "gap": reductions.target(gap, module)}

    def research_gaps(self, conn, gap_id=None, *, external_state=None):
        query = "SELECT gap,certificate FROM assembled_proofs"
        params = ()
        if gap_id is None:
            gaps = reductions.catalogue(conn, self.gaps)
        else:
            gap = self.gaps.get(gap_id)
            if gap is None:
                row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (gap_id,)).fetchone()
                if row is None:
                    return
                gap = reductions.cut_descriptor(row[0])
            gaps = {gap_id: gap}
            query += " WHERE gap=?"
            params = (gap_id,)
        refs = reductions.refutations(conn)
        cuts = reductions.public_records(conn, gap_id)
        assemblies = dict(conn.execute(query, params))
        inactive = reductions.inactive_tasks(conn, self.gaps)
        _, superseded, dmetrics = self.dispatch_context(
            conn, reductions.catalogue(conn, self.gaps) if gap_id is not None else gaps, refs,
            external_state=external_state,
        )
        cut_depths, _ = reductions.live_depths(conn)
        for key, gap in gaps.items():
            entries = cuts.get(key, [])
            live = sum(c["status"] == "live" for c in entries)
            depth = max(gap.get("depth", 0), cut_depths.get(key, 0))
            reason = reductions.cut_reason(gap, live, depth)
            dm = dmetrics.get(key, {})
            gap = {
                **gap, "depth": depth, "reductions": gap.get("reductions", False),
                "reductions_live": live, "cuts": entries,
                "readiness": dm.get("readiness", "ready"), "blocking_count": dm.get("blocking_count", 0),
                "near_assembly_score": dm.get("near_assembly_score", 0),
                **({"unproved_deps": dm["unproved_deps"]} if dm.get("unproved_deps") else {}),
                **({"reduction_progress": dm["reduction_progress"]} if dm.get("reduction_progress") else {}),
            }
            if key in inactive:
                gap.update(claims_closed=True, claims_closed_reason="cut_inactive")
            elif key in superseded and not gap.get("claims_closed"):
                gap.update(claims_closed=True, claims_closed_reason="superseded_by_parent")
            if key in refs:
                gap["refutation"] = refs[key]
            if key in assemblies:
                gap["assembly"] = json.loads(assemblies[key])
            gap["cut_reason"] = (
                "settled" if gap.get("refutation") or gap.get("assembly")
                else "cut_inactive" if key in inactive
                else "superseded_by_parent" if key in superseded
                else "claims_closed" if gap.get("claims_closed") else reason
            )
            gap["takes_cuts"] = gap["cut_reason"] is None
            yield gap

    def record_verdict(self, record, conn, *, intake_now=None, external_state=None):
        # An accepted rerun supersedes a rejection, while a failed rerun cannot erase credit.
        verdict = record["verdict"]
        now = int(time.time())
        conn.execute("""
            UPDATE goldbach_leases SET finished_at = ?, verdict = ?
            WHERE run_id = ? AND gap = ?
              AND (verdict IS NULL OR (verdict = 'REJECTED' AND ? = 'ACCEPTED'))
        """, (now, verdict, record["run_id"], record["lemma_id"], verdict))

        if verdict == "ACCEPTED":
            cursor = conn.cursor()
            cursor.row_factory = sqlite3.Row
            lease = cursor.execute(
                "SELECT * FROM goldbach_leases WHERE run_id=? AND gap=?",
                (record["run_id"], record["lemma_id"]),
            ).fetchone()
            kind = record.get("kind", "prove")
            if lease and (
                lease["kind"] != kind or (record.get("head_sha") and lease["head"] != record["head_sha"])
            ):
                raise ValueError("Verdict differs from the authorized lease")
            if kind == "cut":
                if lease is None:
                    raise ValueError("Missing authorized cut lease")
                gaps = reductions.catalogue(conn, self.gaps)
                proved = self.proved_gaps(conn)
                refuted = reductions.refutations(conn).keys()
                reductions.register(
                    conn,
                    gaps.get(lease["gap"]),
                    lease,
                    record["manifest"]["children"],
                    gaps,
                    self.slug,
                    refuted | self.contrary_gaps(proved),
                    self.resolution_group(proved | refuted),
                    record["manifest"].get("child_descriptions"),
                )
                return
            if lease and lease["reward_pool_id"]:
                if not lease["received_at"] or not positive_id(lease["github_uid"]):
                    raise ValueError("shared reward requires a verified upload receipt")
                # Public times use the Desk clock. CI receipts and watermarks use the intake clock.
                intake_opened = max(intake_now if intake_now is not None else now, lease["received_at"])
                opened_cur = conn.execute(
                    """UPDATE reward_pools SET opener=?,points=?,opened_at=?,closes_at=?,intake_closes_at=?
                       WHERE id=? AND opened_at IS NULL""",
                    (lease["receipt_id"], lease["points"], now, now + 3600, intake_opened + 3600, lease["reward_pool_id"]),
                )
                if opened_cur.rowcount == 1:
                    emit_event(
                        "reward_pool_opened",
                        desk=self.slug,
                        pool_id=lease["reward_pool_id"],
                        gap=record["lemma_id"],
                        points=lease["points"],
                        closes_at=now + 3600,
                    )
            self.settle(conn, record["lemma_id"], kind, now, external_state=external_state)
        emit_event(
            "verdict_recorded",
            desk=self.slug,
            gap=record["lemma_id"],
            run_id=record["run_id"],
            verdict=verdict,
            kind=record.get("kind", "prove"),
        )

    @staticmethod
    def active_assignments(conn, now):
        return {gap: phase for gap, phase, _ in conn.execute(_ACTIVE_ASSIGNMENTS, (now, now))}

    @staticmethod
    def _assignment_summary(conn, now):
        # Count sessions in the same snapshot, even when no leases are active.
        rows = conn.execute(f"""
            WITH assigned AS ({_ACTIVE_ASSIGNMENTS})
            SELECT totals.sessions, a.gap, a.phase, a.active
            FROM (SELECT COUNT(*) AS sessions FROM goldbach_leases) AS totals
            LEFT JOIN assigned a ON 1=1
        """, (now, now))
        sessions = active = 0
        assignments = {}
        for sessions, gap, phase, count in rows:
            if gap is not None:
                assignments[gap] = phase
                active += count
        return sessions, active, assignments

    def progress_snapshot(self):
        with self.transaction() as conn:
            gaps = reductions.catalogue(conn, self.gaps)
            proved = self.proved_gaps(conn) & gaps.keys()
            resolved = self.resolution_group(proved | reductions.refutations(conn).keys())
            assigned = self.active_assignments(conn, int(time.time()))
        available = sum(
            not gap.get("claims_closed")
            and not gap.get("refutation")
            and gap_id not in resolved
            and (gap_id not in assigned or gap.get("parallel") is True)
            for gap_id, gap in gaps.items()
        )
        return len(proved), len(gaps), available, assigned.keys() - resolved

    def progress(self):
        return self.progress_snapshot()[:3]

    def certificate_record(self, conn, run, attempt):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='verdicts'").fetchone():
            return None
        row = conn.execute("SELECT body FROM verdicts WHERE run_id=? AND attempt=?", (run, attempt)).fetchone()
        if row is None:
            return None
        record = json.loads(row[0])
        task_id, head, manifest = (record.get(key) for key in ("lemma_id", "head_sha", "manifest"))
        if (
            record.get("verdict") != "ACCEPTED" or record.get("kind", "prove") != "prove"
            or not isinstance(task_id, str) or not isinstance(head, str) or not HEAD.fullmatch(head)
            or not isinstance(manifest, dict) or not isinstance(manifest.get("rests_on"), list)
            or not manifest["rests_on"] or not isinstance(manifest.get("defs"), list)
        ):
            return None
        rows = conn.execute("""
            SELECT github_uid, handle, finished_at, published_sha, pr, statement_sha256, target_module FROM goldbach_leases
            WHERE run_id=? AND gap=? AND kind='prove' AND verdict='ACCEPTED' AND pr>=0
              AND (head=? OR published_sha=?) LIMIT 2
        """, (run, task_id, head, head)).fetchall()
        if len(rows) != 1:
            return None
        uid, handle, finished_at, published_sha, pr, statement_sha256, target_module = rows[0]
        handle = canonical_handle(handle)
        if not handle or not positive_id(uid) or not positive_id(finished_at, 253402300799):
            return None
        if hasattr(conn, "certificate_task") and not conn.certificate_task(task_id):
            return None
        gap = self.gaps.get(task_id)
        if gap is None:
            row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return None
            gap = reductions.cut_descriptor(row[0])
        statement = gap.get('statement')
        if (not isinstance(statement, str) or not statement.strip() or reductions.digest(statement) != statement_sha256
                or not target_module or gap.get('module') != target_module):
            return None
        repository = "https://github.com/CGandGameEngineLearner/goldbach-proofs"
        check_id = record.get("check_id")
        if isinstance(published_sha, str) and HEAD.fullmatch(published_sha):
            evidence_url = f"{repository}/commit/{published_sha}"
        elif positive_id(check_id, (1 << 53) - 1):
            evidence_url = f"{repository}/runs/{check_id}"
        elif pr > 0:
            evidence_url = f"{repository}/commit/{head}"
        else:
            prefix = "" if self.slug == "goldbach" else f"/problems/{self.slug}"
            evidence_url = f"{prefix}/api/record-manifest?run={run}&attempt={attempt}"
        modules = [item['module'] for item in manifest['rests_on']
                   if isinstance(item, dict) and isinstance(item.get('module'), str)]
        public_fields = ('title', 'title_zh', 'title_en', 'plain_statement', 'brief', 'context_zh', 'context_en')
        public_context = json.dumps({field: gap[field] for field in public_fields if field in gap},
                                    ensure_ascii=False, sort_keys=True)
        copy_context = f'Public task context: {public_context}\nVerified module names: {", ".join(modules)}'
        copy_revision = reductions.digest(json.dumps([task_id, target_module, statement, copy_context],
                                                     ensure_ascii=False))
        return dict(handle=handle, github_uid=uid, task_id=task_id, run=run, attempt=attempt,
                    finished_at=finished_at, gap=gap, evidence_url=evidence_url,
                    copy_key=f'{self.slug}:{run}:{attempt}:{head}:{copy_revision}',
                    copy_input=(statement, copy_context))

    def certificate_eligible_keys(self, conn, records_with_keys):
        """Batch certificate eligibility check for a page of verdict rows."""
        candidates = []
        for run, attempt, record in records_with_keys:
            if not isinstance(record, dict):
                continue
            if record.get("verdict") != "ACCEPTED" or record.get("kind", "prove") != "prove":
                continue
            if "manifest" not in record and not record.get("has_manifest"):
                continue
            candidates.append((run, attempt, record))
        if not candidates:
            return set()
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='verdicts'").fetchone():
            return set()

        need_body_runs = list(dict.fromkeys(
            run for run, _attempt, record in candidates if "manifest" not in record
        ))
        fetched_bodies = {}
        if need_body_runs:
            marks = ",".join("?" for _ in need_body_runs)
            for row in conn.execute(
                f"SELECT run_id, attempt, body FROM verdicts WHERE run_id IN ({marks})",
                need_body_runs,
            ).fetchall():
                fetched_bodies[(row[0], row[1])] = row[2]

        valid_records = []
        for run, attempt, record in candidates:
            full = record
            if "manifest" not in full:
                raw_body = fetched_bodies.get((run, attempt))
                if raw_body is None:
                    continue
                full = json.loads(raw_body)
            task_id, head, manifest = (full.get(key) for key in ("lemma_id", "head_sha", "manifest"))
            if (
                full.get("verdict") != "ACCEPTED" or full.get("kind", "prove") != "prove"
                or not isinstance(task_id, str) or not isinstance(head, str) or not HEAD.fullmatch(head)
                or not isinstance(manifest, dict) or not isinstance(manifest.get("rests_on"), list)
                or not manifest["rests_on"] or not isinstance(manifest.get("defs"), list)
            ):
                continue
            valid_records.append((run, attempt, task_id, head))
        if not valid_records:
            return set()

        lease_runs = list(dict.fromkeys(run for run, _attempt, _tid, _head in valid_records))
        lmarks = ",".join("?" for _ in lease_runs)
        leases_by_key = {}
        for row in conn.execute(
            f"""
            SELECT run_id, gap, head, published_sha, github_uid, handle, finished_at, statement_sha256, target_module
            FROM goldbach_leases
            WHERE run_id IN ({lmarks}) AND kind='prove' AND verdict='ACCEPTED' AND pr>=0
            """,
            lease_runs,
        ).fetchall():
            leases_by_key.setdefault((row[0], row[1]), []).append(row)

        matched_entries = []
        for run, attempt, task_id, head in valid_records:
            matched = [
                row for row in leases_by_key.get((run, task_id), ())
                if row[2] == head or row[3] == head
            ]
            if len(matched) != 1:
                continue
            _, _, _, _, uid, handle, finished_at, statement_sha256, target_module = matched[0]
            handle = canonical_handle(handle)
            if not handle or not positive_id(uid) or not positive_id(finished_at, 253402300799):
                continue
            matched_entries.append((run, attempt, task_id, statement_sha256, target_module))
        if not matched_entries:
            return set()

        needed_task_ids = list(dict.fromkeys(tid for _, _, tid, _, _ in matched_entries))
        if hasattr(conn, "certificate_tasks"):
            allowed_tasks = conn.certificate_tasks(needed_task_ids)
        elif hasattr(conn, "certificate_task"):
            allowed_tasks = {tid for tid in needed_task_ids if conn.certificate_task(tid)}
        else:
            allowed_tasks = None

        cut_descriptors = {}
        missing_gaps = [
            tid for tid in needed_task_ids
            if tid not in self.gaps and (allowed_tasks is None or tid in allowed_tasks)
        ]
        if missing_gaps:
            cmarks = ",".join("?" for _ in missing_gaps)
            for row in conn.execute(
                f"SELECT id, descriptor FROM cut_tasks WHERE id IN ({cmarks})",
                missing_gaps,
            ).fetchall():
                if row[1] is not None:
                    cut_descriptors[row[0]] = reductions.cut_descriptor(row[1])

        eligible = set()
        for run, attempt, task_id, statement_sha256, target_module in matched_entries:
            if allowed_tasks is not None and task_id not in allowed_tasks:
                continue
            gap = self.gaps.get(task_id)
            if gap is None:
                gap = cut_descriptors.get(task_id)
                if gap is None:
                    continue
            statement = gap.get("statement")
            if (
                not isinstance(statement, str) or not statement.strip()
                or reductions.digest(statement) != statement_sha256
                or not target_module or gap.get("module") != target_module
            ):
                continue
            eligible.add((run, attempt))
        return eligible

    @staticmethod
    def annotate_verdicts(records, conn):
        """Attach attribution via the authorized run, without changing signed verdict bytes."""
        if not records:
            return
        run_ids = list(dict.fromkeys(
            record["run_id"] for record in records if record.get("run_id") is not None
        ))
        by_key = {}
        if run_ids:
            marks = ",".join("?" for _ in run_ids)
            for row in conn.execute(
                f"""
                SELECT run_id, gap, model, harness, harness_version, agent_reported
                FROM goldbach_leases
                WHERE run_id IN ({marks}) AND pr IS NOT NULL AND head IS NOT NULL
                """,
                run_ids,
            ).fetchall():
                by_key.setdefault((row[0], row[1]), row[2:])
        for record in records:
            row = by_key.get((record.get("run_id"), record.get("lemma_id")))
            record["agent"] = (
                dict(zip(("model", "harness", "harness_version"), row[:3]))
                if row
                else dict.fromkeys(("model", "harness", "harness_version"), "unknown")
            )
            record["agent"]["source"] = "self_reported" if row and row[3] else "unrecorded"
