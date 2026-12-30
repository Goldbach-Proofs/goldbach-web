"""租约状态查询、工作台在线心跳、归还与证明提交（SubmissionsMixin）。

【设计意图】
原 `leases.py` 中的 `update_lease()` 长达 163 行，把续租心跳、工作台报到、释放任务、公开 PR 提交和保密直传上传票据签发全部堆在一个 `if/elif` 里。
独立成模块并按动作拆成子方法后，每个状态转换路径一目了然。

【核心实现】
- 无租约保密直传：`direct_task()`（`/api/desk/prepare-task` 拉取冻结命题）与 `submit_direct()`（`/api/desk/submit-direct` 按 GitHub UID 直接建档并签发上传票据）。
- 状态与在线统计：`lease_status()`（含共享奖池摘要、个人分得份额 `account_share` 与最近失败核验诊断）、`online_workers()`（180 秒活跃窗口）。
- `update_lease()` 分发至 `_handle_beat()`、`_handle_workbench_poll()`、`_handle_workbench_close()`、`_handle_release()`、`_handle_submit()`（同时支持传统租约公开 PR 与保密直传）。
"""

from contextlib import nullcontext
import hmac
import json
import logging
import re
import secrets
import time

LOG = logging.getLogger(__name__)

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from ..logging_util import emit_event
from .models import agent_metadata
from .protocol import (
    HEAD,
    DIRECT_ACCOUNT_HOURLY_LIMIT,
    DIRECT_NETWORK_HOURLY_LIMIT,
    RELEASE_REASONS,
    SHA256_HEX,
    SUBMISSION_SECONDS,
    TOKEN,
    UPLOAD_TICKET_SECONDS,
    WORKBENCH_WINDOW,
    error,
    fleet_pass,
    positive_id,
    sign_upload_ticket,
    task_discussion_links,
    valid_folder_submission,
    verify_contributor_pass,
)


class SubmissionsMixin:
    def lease_status(self, authorization, now):
        token = TOKEN.fullmatch(authorization)
        if token is None:
            return error(401, "invalid_lease")
        digest = self.token_hash(token[1])
        pool_data = None
        share_data = None
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM goldbach_leases WHERE token_hash = ?", (digest,)).fetchone()
            if lease is None:
                return error(401, "invalid_lease")
            failed_check = False
            if lease["run_id"] is not None:
                failed_check = conn.execute(
                    "SELECT 1 FROM goldbach_check_failures WHERE run_id = ?", (lease["run_id"],)
                ).fetchone() is not None
            _, ban = self._lease_moderation(conn, lease["github_uid"], lease["handle"], now)
            if lease["reward_pool_id"]:
                pool = conn.execute(
                    "SELECT points,opened_at,closes_at,finalized_at FROM reward_pools WHERE id=?",
                    (lease["reward_pool_id"],),
                ).fetchone()
                pool_data = dict(pool) if pool is not None else None
                share = conn.execute(
                    "SELECT numerator,denominator FROM reward_shares WHERE pool_id=? AND github_uid=?",
                    (lease["reward_pool_id"], lease["github_uid"]),
                ).fetchone()
                share_data = dict(share) if share is not None else None
        if lease["verdict"] == "ACCEPTED":
            state = "accepted"
        elif lease["verdict"] == "REJECTED":
            state = "rejected"
        elif lease["released_at"] is not None:
            state = "released"
        elif failed_check:
            state = "retrying" if lease["reward_pool_id"] else "error"
        elif lease["expires_at"] <= now and not (lease["reward_pool_id"] and lease["received_at"]):
            state = "expired"
        elif lease["kernel_verified_at"] is not None:
            state = "kernel_verified"
        elif lease["run_id"] is not None:
            state = "checking"
        elif lease["submitted_at"] is not None:
            state = "submitted"
        else:
            state = "working"
        sinfo = self.strike_info(lease["github_uid"], lease["handle"], now)
        payload = {
            "gap": lease["gap"],
            "kind": lease["kind"],
            "handle": lease["handle"],
            "state": state,
            "verdict": lease["verdict"],
            "points": lease["points"],
            "pr": lease["pr"],
            "submission_id": (lease["receipt_id"] or lease["head"]) if lease["pr"] == 0 else None,
            "published_sha": lease["published_sha"],
            "run_id": lease["run_id"],
            "submitted_at": lease["submitted_at"],
            "checking_at": lease["checking_at"],
            "kernel_verified_at": lease["kernel_verified_at"],
            "finished_at": lease["finished_at"],
            "expires_at": lease["expires_at"],
            "release_reason": lease["release_reason"],
            "superseded_by": lease["superseded_by"],
            "superseded_run_id": lease["superseded_run_id"],
            "superseded_head": lease["superseded_head"],
            "diagnostic": lease["private_diagnostic"],
            "moderation": {
                "strikes": sinfo["strikes"],
                "throttled": sinfo["throttled"],
                "banned": ban is not None,
                **({"ban": ban} if ban is not None else {}),
            },
        }
        if lease["reward_pool_id"]:
            payload["reward_pool"] = pool_data
            payload["received_at"] = lease["received_at"]
            if share_data:
                payload["account_share"] = share_data
        return 200, {k: v for k, v in payload.items() if v is not None}

    def _submission_gap(self, conn, lease):
        gaps = reductions.catalogue(conn, self.gaps)
        gap_desc = gaps[lease["gap"]]
        if lease["target_module"]:
            return reductions.target(gap_desc, lease["target_module"])
        return gap_desc

    def _build_upload_ticket(self, gap_desc, lease, github_uid, submission_id, body, sinfo, now, *, compile_profile=""):
        return sign_upload_ticket(self.secret, {
            "v": 2 if "files" in body else 1,
            "problem": self.slug,
            "gap": lease["gap"],
            "kind": lease["kind"],
            "module": lease["target_module"] or gap_desc.get("module"),
            "file": gap_desc.get("file"),
            "statement": gap_desc["statement"],
            "statement_sha256": lease["statement_sha256"],
            "imports": gap_desc.get("imports", []),
            "handle": lease["handle"],
            "github_uid": github_uid,
            "submission_id": submission_id,
            **({"shared_rewards": True} if lease["reward_pool_id"] else {}),
            **({"compile_profile": compile_profile} if compile_profile else {}),
            "source_sha256": body["source_sha256"],
            "kproof_sha256": body.get("kproof_sha256"),
            "throttled": bool(sinfo["throttled"]),
            "expires_at": now + UPLOAD_TICKET_SECONDS,
        })

    def online_workers(self, now):
        with self.transaction() as conn:
            return conn.execute("""
                SELECT lower(l.handle), s.instance FROM workbench_sessions s
                JOIN goldbach_leases l ON l.token_hash = s.token_hash
                WHERE s.last_seen > ? AND l.expires_at > ? AND l.submitted_at IS NULL
                  AND l.finished_at IS NULL AND l.released_at IS NULL
            """, (now - WORKBENCH_WINDOW, now)).fetchall()

    @staticmethod
    def _handle_workbench_action(conn, action, body, digest, lease, now):
        instance = body.get("instance_id")
        if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
            return error(400, "invalid_instance")
        if action == "workbench-close":
            conn.execute(
                "DELETE FROM workbench_sessions WHERE token_hash=? AND instance=?",
                (digest, instance),
            )
            return 200, {"closed": True}
        if lease["submitted_at"] is not None:
            return error(410, "lease_submitted")
        conn.execute("DELETE FROM workbench_sessions WHERE last_seen<=?", (now - WORKBENCH_WINDOW,))
        result = conn.execute("""
            INSERT INTO workbench_sessions VALUES (?, ?, ?)
            ON CONFLICT(token_hash) DO UPDATE SET instance=excluded.instance, last_seen=excluded.last_seen
            WHERE instance=excluded.instance
        """, (digest, instance, now))
        if not result.rowcount:
            return error(409, "lease_has_online_worker")
        return 200, {"instruction": "continue", "poll_after": 60}

    @staticmethod
    def _handle_release_action(conn, body, digest, lease, now):
        if lease["run_id"] is not None or (lease["reward_pool_id"] and lease["received_at"]):
            return error(409, "check_already_started")
        reason = body.get("reason", "abandoned")
        if not isinstance(reason, str) or reason not in RELEASE_REASONS:
            return error(400, "invalid_release_reason")
        conn.execute(
            "UPDATE goldbach_leases SET released_at = ?, release_reason = ? WHERE token_hash = ?",
            (now, reason, digest),
        )
        return 200, {"released": True}

    def cancel_submission_lease(self, body, authorization, now, *, auth=None, fleet=None):
        """Cancel an active in-flight submission lease (direct or claimed) before a final verdict."""
        token = TOKEN.fullmatch(authorization)
        if token is None:
            return error(401, "invalid_lease")
        digest = self.token_hash(token[1])
        reason = body.get("reason", "abandoned")
        if not isinstance(reason, str) or reason not in {"abandoned", "superseded"}:
            return error(400, "invalid_cancel_reason")
        with self.transaction(write=True) as conn:
            lease = conn.execute("SELECT * FROM goldbach_leases WHERE token_hash = ?", (digest,)).fetchone()
            if lease is None:
                return error(401, "invalid_lease")
            handle = lease["handle"]
            if auth is not None:
                verified = verify_contributor_pass(self.secret, auth, now)
                if verified is None or verified[1] != handle:
                    return error(401, "invalid_contributor_pass")
            elif fleet is not None:
                match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
                if (
                    not match
                    or int(match[1]) <= now
                    or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
                ):
                    return error(401, "invalid_fleet_pass")
            if lease["verdict"] is not None or lease["finished_at"] is not None:
                return error(409, "already_finished")
            submission_id = (lease["receipt_id"] or lease["head"]) if lease["pr"] == 0 else None
            if lease["released_at"] is not None:
                return 200, {
                    "cancelled": True,
                    "already_cancelled": True,
                    "gap": lease["gap"],
                    "kind": lease["kind"],
                    "submission_id": submission_id,
                    "reason": lease["release_reason"] or reason,
                }
            diag = "Superseded by newer submission." if reason == "superseded" else "Cancelled by submitter."
            conn.execute(
                """
                UPDATE goldbach_leases
                SET released_at = ?,
                    release_reason = ?,
                    private_diagnostic = COALESCE(private_diagnostic, ?)
                WHERE token_hash = ?
                """,
                (now, reason, diag, digest),
            )
        return 200, {
            "cancelled": True,
            "gap": lease["gap"],
            "kind": lease["kind"],
            "submission_id": submission_id,
            "reason": reason,
        }

    def _prefetch_scoring_tier(self, handle, github_uid):
        """Prefetch scoring-tier config and contributor points outside any write transaction."""
        tier_eval_fn = getattr(self, "scoring_tier_evaluator", None)
        prefetch_fn = getattr(tier_eval_fn, "prefetch", None) if tier_eval_fn is not None else None
        if prefetch_fn is None:
            return None
        try:
            return prefetch_fn(handle, github_uid)
        except Exception:
            LOG.warning("Desk scoring_tier_evaluator prefetch failed", exc_info=True)
            return None

    def _eval_submission_tier(self, lease, github_uid, raw_points, prefetched_tier_eval, label):
        if prefetched_tier_eval is not None:
            try:
                return prefetched_tier_eval(raw_points, lease["kind"])
            except Exception:
                LOG.warning("Desk prefetched scoring_tier_evaluator failed on %s", label, exc_info=True)
                return None
        tier_eval_fn = getattr(self, "scoring_tier_evaluator", None)
        if tier_eval_fn is not None and not hasattr(tier_eval_fn, "prefetch"):
            try:
                return tier_eval_fn(
                    lease["handle"],
                    github_uid if github_uid is not None else lease["github_uid"],
                    raw_points,
                    lease["kind"],
                )
            except Exception:
                LOG.warning("Desk scoring_tier_evaluator failed on %s", label, exc_info=True)
                return None
        return None

    def _handle_private_submit(
        self, conn, body, digest, lease, github_uid, handle, auth, fleet, now, *, prefetched_tier_eval=None
    ):
        if auth is None and fleet is None:
            return error(401, "contributor_auth_required")
        gap = self._submission_gap(conn, lease)
        if "files" in body and not valid_folder_submission(body, lease["kind"], gap["file"]):
            return error(400, "invalid_submission_files")
        source_sha256 = body.get("source_sha256")
        kproof_sha256 = body.get("kproof_sha256")
        if not isinstance(source_sha256, str) or not SHA256_HEX.fullmatch(source_sha256):
            return error(400, "invalid_source_sha256")
        if kproof_sha256 is not None and (not isinstance(kproof_sha256, str) or not SHA256_HEX.fullmatch(kproof_sha256)):
            return error(400, "invalid_kproof_sha256")
        try:
            agent = agent_metadata(body.get("agent"))
        except ValueError as exc:
            return error(400, str(exc))
        from ..control_plane.policy import normalize_compile_profile
        try:
            compile_profile = normalize_compile_profile(body.get("compile_profile"))
        except ValueError:
            return error(400, "invalid_compile_profile")
        sinfo = self.strike_info(github_uid, handle, now)
        if lease["pr"] is not None:
            if (
                lease["pr"] == 0
                and lease["source_sha256"] == source_sha256
                and lease["kproof_sha256"] == kproof_sha256
                and lease["run_id"] is None
            ):
                if any(agent[key] != lease[key] for key in agent):
                    return error(409, "submission_metadata_frozen")
                ticket = self._build_upload_ticket(
                    gap, lease, github_uid, lease["head"], body, sinfo, now,
                    compile_profile=compile_profile,
                )
                return 200, {
                    "submitted": True,
                    "private": True,
                    "submission_id": lease["head"],
                    "points": lease["points"],
                    "throttled": bool(sinfo["throttled"]),
                    "strikes": sinfo["strikes"],
                    "upload_url": self.upload_url,
                    "upload_ticket": ticket,
                    **self.lease_times(lease),
                }
            return error(409, "lease_already_submitted")

        submission_id = secrets.token_hex(20)
        if lease["reward_pool_id"]:
            conn.execute("UPDATE goldbach_leases SET receipt_id=? WHERE token_hash=?", (submission_id, digest))
        raw_points = reductions.CREDIT_POINTS if lease["kind"] == "cut" else self.points(lease["gap"], now, conn)
        points = raw_points
        scoring_preview = None
        if lease["reward_pool_id"]:
            locked, = conn.execute("SELECT points FROM reward_pools WHERE id=?", (lease["reward_pool_id"],)).fetchone()
            if locked is not None:
                points = locked
        else:
            scoring_preview = self._eval_submission_tier(
                lease, github_uid, raw_points, prefetched_tier_eval, "private submit"
            )
            if scoring_preview is not None:
                points = int(scoring_preview["expected_points"])
        expires = now + SUBMISSION_SECONDS
        conn.execute("""
            UPDATE goldbach_leases SET pr = 0, head = ?, submitted_at = ?, expires_at = ?,
                model = ?, harness = ?, harness_version = ?, agent_reported = 1, points = ?,
                github_uid = COALESCE(?, github_uid), source_sha256 = ?, kproof_sha256 = ?,
                reasoning_effort = ?, token_usage = ?, task_time_ms = ?
            WHERE token_hash = ?
        """, (
            submission_id,
            now,
            expires,
            agent["model"],
            agent["harness"],
            agent["harness_version"],
            points,
            github_uid,
            source_sha256,
            kproof_sha256,
            agent["reasoning_effort"],
            agent["token_usage"],
            agent["task_time_ms"],
            digest,
        ))
        ticket = self._build_upload_ticket(
            gap, lease, github_uid, submission_id, body, sinfo, now,
            compile_profile=compile_profile,
        )
        resp = {
            "submitted": True,
            "private": True,
            "submission_id": submission_id,
            "points": points,
            "throttled": bool(sinfo["throttled"]),
            "strikes": sinfo["strikes"],
            "upload_url": self.upload_url,
            "upload_ticket": ticket,
            "expires_at": expires,
            "absolute_expires_at": lease["absolute_expires_at"],
        }
        if scoring_preview is not None:
            resp["raw_points"] = raw_points
            resp["scoring_preview"] = scoring_preview
            if scoring_preview.get("reduced") and scoring_preview.get("warning"):
                resp["scoring_warning"] = scoring_preview["warning"]
        return 200, resp

    def _handle_pr_submit(self, conn, body, digest, lease, github_uid, now, *, prefetched_tier_eval=None):
        pr, head = body.get("pr"), body.get("head")
        if not positive_id(pr, 9_999_999) or not isinstance(head, str) or not HEAD.fullmatch(head):
            return error(400, "invalid_pull_request")
        same_submission = lease["pr"] == pr and lease["head"] == head
        if same_submission and "agent" not in body:
            return 200, {"submitted": True, **self.lease_times(lease)}
        try:
            agent = agent_metadata(body.get("agent"))
        except ValueError as exc:
            return error(400, str(exc))
        if lease["pr"] is not None:
            if same_submission:
                if any(agent[key] != lease[key] for key in agent):
                    return error(409, "submission_metadata_frozen")
                return 200, {"submitted": True, **self.lease_times(lease)}
            return error(409, "lease_already_submitted")

        raw_points = reductions.CREDIT_POINTS if lease["kind"] == "cut" else self.points(lease["gap"], now, conn)
        points = raw_points
        scoring_preview = self._eval_submission_tier(
            lease, github_uid, raw_points, prefetched_tier_eval, "PR submit"
        )
        if scoring_preview is not None:
            points = int(scoring_preview["expected_points"])
        # A submitted proof waits for a hosted runner independently of its authoring lease.
        expires = now + SUBMISSION_SECONDS
        conn.execute("""
            UPDATE goldbach_leases SET pr = ?, head = ?, submitted_at = ?, expires_at = ?,
                model = ?, harness = ?, harness_version = ?, agent_reported = ?, points = ?,
                github_uid = COALESCE(?, github_uid), reasoning_effort = ?, token_usage = ?, task_time_ms = ?
            WHERE token_hash = ?
        """, (
            pr,
            head,
            now,
            expires,
            agent["model"],
            agent["harness"],
            agent["harness_version"],
            1,
            points,
            github_uid,
            agent["reasoning_effort"],
            agent["token_usage"],
            agent["task_time_ms"],
            digest,
        ))
        resp = {
            "submitted": True,
            "points": points,
            "expires_at": expires,
            "absolute_expires_at": lease["absolute_expires_at"],
        }
        if scoring_preview is not None:
            resp["raw_points"] = raw_points
            resp["scoring_preview"] = scoring_preview
            if scoring_preview.get("reduced") and scoring_preview.get("warning"):
                resp["scoring_warning"] = scoring_preview["warning"]
        return 200, resp

    def _prepare_single_gap(self, conn, gap_id, *, external_state=None):
        """Fast single-task descriptor builder for direct_task/prepare-task without full-catalogue dispatch_context."""
        base = self.gaps.get(gap_id)
        is_static = base is not None
        if base is None:
            row = conn.execute("SELECT descriptor FROM cut_tasks WHERE id=?", (gap_id,)).fetchone()
            if row is None:
                return None
            base = reductions.cut_descriptor(row[0])

        cuts = reductions.public_records(conn, gap_id).get(gap_id, [])
        live = sum(c["status"] == "live" for c in cuts)
        in_depth = reductions.single_live_incoming_depth(conn, gap_id)
        depth = max(base.get("depth", 0), in_depth)
        reason = reductions.cut_reason(base, live, depth)

        gap = {
            **base,
            "depth": depth,
            "reductions": base.get("reductions", False),
            "reductions_live": live,
            "cuts": cuts,
        }
        is_inactive = (not is_static) and (not reductions.is_cut_task_active(conn, gap_id, self.gaps))
        if is_inactive:
            gap.update(claims_closed=True, claims_closed_reason="cut_inactive")
        elif (
            is_static
            and not gap.get("claims_closed")
            and not gap.get("dynamic")
            and gap.get("role") == "lemma"
        ):
            if external_state is not None:
                ext_resolved, ext_refuted, (gg, gd) = external_state
            else:
                ext_resolved = self.external_resolved_fn() if self.external_resolved_fn is not None else set()
                ext_refuted = self.external_refuted_fn() if self.external_refuted_fn is not None else set()
                gg, gd = self.global_graph()
            is_superseded = reductions.is_static_task_superseded(
                gap_id,
                self.gaps,
                lambda gid: (gid in ext_resolved) or self.gap_is_resolved(conn, gid),
                lambda gid: (gid in ext_refuted) or (
                    conn.execute(
                        "SELECT 1 FROM goldbach_leases WHERE kind='refute' AND verdict='ACCEPTED' AND gap=? LIMIT 1",
                        (gid,),
                    ).fetchone() is not None
                ),
                global_gaps=gg,
                global_dependents=gd,
            )
            if is_superseded:
                gap.update(claims_closed=True, claims_closed_reason="superseded_by_parent")

        settled_row = conn.execute(
            """
            SELECT r.has_ref, r.pr, r.head, r.run_id, r.handle, r.target_module,
                   (SELECT certificate FROM assembled_proofs WHERE gap=? LIMIT 1) AS asm_cert
            FROM (SELECT 1) AS _one
            LEFT JOIN (
                SELECT 1 AS has_ref, pr, head, run_id, handle, target_module FROM goldbach_leases
                WHERE kind='refute' AND verdict='ACCEPTED' AND gap=? ORDER BY run_id ASC LIMIT 1
            ) r ON TRUE
            """,
            (gap_id, gap_id),
        ).fetchone()
        if settled_row is not None and settled_row[0] is not None:
            gap["refutation"] = {
                "status": "verified",
                "pr": settled_row[1],
                "head": settled_row[2],
                "run_id": settled_row[3],
                "handle": settled_row[4],
                "module": settled_row[5],
            }
        if settled_row is not None and settled_row[6] is not None:
            gap["assembly"] = json.loads(settled_row[6])

        gap["cut_reason"] = (
            "settled" if gap.get("refutation") or gap.get("assembly")
            else "cut_inactive" if is_inactive
            else "superseded_by_parent" if gap.get("claims_closed_reason") == "superseded_by_parent"
            else "claims_closed" if gap.get("claims_closed")
            else reason
        )
        gap["takes_cuts"] = gap["cut_reason"] is None
        return gap

    def direct_task(self, conn, body, now=None, *, external_state=None):
        gap_id, kind = body.get("gap"), body.get("kind", "prove")
        if not isinstance(gap_id, str) or not isinstance(kind, str) or kind not in reductions.KINDS:
            return error(400, "invalid_task")
        gap = self._prepare_single_gap(conn, gap_id, external_state=external_state)
        if gap is None:
            return error(404, "unknown_gap")
        if (getattr(conn, "desk_slug", None)
                and conn.open_tasks(gap_id).get(gap_id) != reductions.digest(gap["statement"])):
            return error(409, "task_closed")
        if gap.get("answer_review"):
            return error(409, "answer_review_required")
        if gap.get("claims_closed"):
            return error(409, "task_closed")
        pool = self.reward_pool(conn, gap) if kind != "cut" else None
        cutoff = pool["closes_at"] if pool else None
        if cutoff is not None:
            if (now if now is not None else int(time.time())) >= cutoff:
                return error(409, "reward_window_closed")
        elif gap.get("refutation") or gap.get("assembly"):
            return error(409, "task_closed")
        else:
            keys = tuple(self.resolution_group({gap_id}))
            if len(keys) == 1 and getattr(conn, "desk_slug", None):
                # assembled_proofs and accepted refutation for gap_id were already checked above.
                proved = conn.execute(
                    """SELECT 1 FROM verdicts
                       WHERE json_extract(CAST(body AS TEXT),'$.lemma_id')=?
                         AND json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                         AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'
                       LIMIT 1""",
                    (gap_id,),
                ).fetchone() is not None
                if proved:
                    return error(409, "task_closed")
            elif self.gap_is_resolved(conn, gap_id):
                return error(409, "task_closed")
        if kind == "cut":
            if gap.get("cut_reason"):
                return error(409, gap["cut_reason"])
            nonce = body.get("cut_id")
            if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{24}", nonce):
                return error(400, "invalid_cut_id")
            gap = reductions.target(gap, "Conjectures.Cuts.Cut" + nonce)
        elif kind == "refute":
            gap = reductions.target(gap, "Conjectures.Cuts.Refute" + reductions.digest(gap_id)[:24])
        return 200, {"gap": gap, "kind": kind, "discussion": task_discussion_links(gap["id"])}

    def _prefetch_external_for_gap(self, gap_id):
        static_gap = self.gaps.get(gap_id) if isinstance(gap_id, str) else None
        need_ext = (
            isinstance(static_gap, dict)
            and not static_gap.get("claims_closed")
            and not static_gap.get("dynamic")
            and static_gap.get("role") == "lemma"
        )
        return self.prefetch_external_state() if need_ext else None

    def submit_direct(self, body, authorization, auth, client_ip, now):
        identity = verify_contributor_pass(self.secret, auth, now)
        if not identity:
            return error(401, "contributor_auth_required")
        uid, handle = identity
        token = TOKEN.fullmatch(authorization)
        ip_key = self.network_key(client_ip)
        if not token or not ip_key or "source_sha256" not in body or body.get("pr") is not None:
            return error(400, "invalid_submission")
        digest = self.token_hash(token[1])
        external_state = self._prefetch_external_for_gap(body.get("gap"))
        prefetched_tier_eval = self._prefetch_scoring_tier(handle, uid)
        with self.transaction(write=True) as conn:
            existing = conn.execute("SELECT * FROM goldbach_leases WHERE token_hash=?", (digest,)).fetchone()
            if existing is None:
                status, result = self.direct_task(conn, body, now, external_state=external_state)
                if status != 200:
                    return status, result
                gap = result["gap"]
                sha = reductions.digest(gap["statement"])
                if body.get("statement_sha256") != sha or body.get("module") != gap["module"]:
                    return error(409, "task_version_changed")
                # A direct submission enters the existing verification table only at submit time.
                # The inner registration and ticket issue commit together or both roll back.
                # Only count committed direct registrations. Same-key retries take
                # the existing-lease path and never need another slot. The Nth most
                # recent row determines the first free slot, even above the cap.
                account = conn.execute("""
                    SELECT claimed_at FROM goldbach_leases
                    WHERE github_uid=? AND direct_submission=1 AND claimed_at>?
                    ORDER BY claimed_at DESC LIMIT 1 OFFSET ?
                """, (uid, now - 3600, DIRECT_ACCOUNT_HOURLY_LIMIT - 1)).fetchone()
                network = conn.execute("""
                    SELECT claimed_at FROM goldbach_leases
                    WHERE ip_key=? AND direct_submission=1 AND claimed_at>?
                    ORDER BY claimed_at DESC LIMIT 1 OFFSET ?
                """, (ip_key, now - 3600, DIRECT_NETWORK_HOURLY_LIMIT - 1)).fetchone()
                if account or network:
                    retry_at = max(row[0] for row in (account, network) if row) + 3600
                    by_account = account and (not network or account[0] >= network[0])
                    return 429, dict(
                        error="account_submission_limit" if by_account else "network_submission_limit",
                        limit=DIRECT_ACCOUNT_HOURLY_LIMIT if by_account else DIRECT_NETWORK_HOURLY_LIMIT,
                        window_seconds=3600, retry_at=retry_at, retry_after_seconds=retry_at - now,
                    )
                pool = self.reward_pool(conn, gap, allocate=True) if result["kind"] != "cut" else None
                conn.execute("""
                    INSERT INTO goldbach_leases(token_hash,gap,statement_sha256,handle,github_uid,ip_key,
                        claimed_at,expires_at,absolute_expires_at,kind,target_module,direct_submission,reward_pool_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)
                """, (digest, gap["id"], sha, handle, uid, ip_key, now, now + SUBMISSION_SECONDS,
                      now + SUBMISSION_SECONDS, result["kind"], gap["module"], pool["id"] if pool else None))
            elif (
                not existing["direct_submission"]
                or existing["github_uid"] != uid
                or existing["gap"] != body.get("gap")
                or existing["kind"] != body.get("kind", "prove")
                or existing["target_module"] != body.get("module")
                or existing["statement_sha256"] != body.get("statement_sha256")
                or existing["submitted_at"] is None
            ):
                return error(409, "submission_key_conflict")
            elif existing["run_id"] is not None or existing["received_at"] is not None:
                if "files" in body and not valid_folder_submission(
                    body, existing["kind"], self._submission_gap(conn, existing)["file"]
                ):
                    return error(400, "invalid_submission_files")
                try:
                    agent = agent_metadata(body.get("agent"))
                except ValueError as exc:
                    return error(400, str(exc))
                if (
                    existing["source_sha256"] != body["source_sha256"]
                    or existing["kproof_sha256"] != body.get("kproof_sha256")
                    or any(existing[k] != v for k, v in agent.items())
                ):
                    return error(409, "submission_key_conflict")
                return 200, {"submitted": True, "already_received": True, "submission_id": existing["receipt_id"] or existing["head"]}
            status, result = self.update_lease(
                "submit", body, authorization, now, auth=auth, connection=conn,
                prefetched_tier_eval=prefetched_tier_eval,
            )
            if status != 200:
                conn.rollback()
            else:
                emit_event(
                    "direct_submitted",
                    desk=self.slug,
                    gap=body.get("gap"),
                    github_uid=uid,
                    kind=body.get("kind", "prove"),
                    submission_id=result.get("submission_id"),
                )
            return status, result

    def update_lease(
        self, action, body, authorization, now, *, auth=None, fleet=None, connection=None, prefetched_tier_eval=None
    ):
        token = TOKEN.fullmatch(authorization)
        if token is None:
            return error(401, "invalid_lease")
        digest = self.token_hash(token[1])
        write = action != "beat"
        if (
            connection is None
            and action == "submit"
            and prefetched_tier_eval is None
            and hasattr(getattr(self, "scoring_tier_evaluator", None), "prefetch")
        ):
            pre_handle, pre_uid = None, None
            skip_prefetch = False
            if auth is not None:
                verified = verify_contributor_pass(self.secret, auth, now)
                if verified is not None:
                    pre_uid, pre_handle = verified
                else:
                    # Invalid/expired contributor pass will fail with 401 inside the tx;
                    # skip redundant DB lookups and scoring-tier prefetch scans.
                    skip_prefetch = True
            if not skip_prefetch and not pre_handle:
                try:
                    with self.transaction(write=False) as ro_conn:
                        row = ro_conn.execute(
                            "SELECT handle, github_uid FROM goldbach_leases WHERE token_hash = ?",
                            (digest,),
                        ).fetchone()
                    if row is not None:
                        pre_handle, pre_uid = row["handle"], row["github_uid"]
                except Exception:
                    LOG.warning("Desk scoring-tier pre-lookup failed", exc_info=True)
            if not skip_prefetch and pre_handle and pre_uid is None and auth is None and fleet is not None:
                match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
                if (
                    match
                    and int(match[1]) > now
                    and hmac.compare_digest(fleet, fleet_pass(self.secret, pre_handle, int(match[1])))
                ):
                    try:
                        pre_uid = self.lookup_uid(pre_handle)
                    except Exception:
                        LOG.warning("Desk fleet uid pre-lookup failed", exc_info=True)
            if not skip_prefetch and pre_handle:
                prefetched_tier_eval = self._prefetch_scoring_tier(pre_handle, pre_uid)
        with (nullcontext(connection) if connection is not None else self.transaction(write=write)) as conn:
            lease = conn.execute("SELECT * FROM goldbach_leases WHERE token_hash = ?", (digest,)).fetchone()
            if lease is None:
                return error(401, "invalid_lease")
            if lease["released_at"] is not None:
                return (200, {"released": True}) if action == "release" else error(410, "lease_released")
            if lease["finished_at"] is not None:
                return error(410, "lease_completed")
            if lease["expires_at"] <= now:
                return error(410, "lease_expired")

            if (getattr(conn, "desk_slug", None) and lease["submitted_at"] is None
                    and action not in {"release", "workbench-close"} and not conn.current_lease(digest)):
                return error(409, "task_version_changed")
            if action == "beat":
                return 200, self.lease_times(lease)
            if action in {"workbench-poll", "workbench-close"}:
                return self._handle_workbench_action(conn, action, body, digest, lease, now)
            if action == "release":
                return self._handle_release_action(conn, body, digest, lease, now)

            handle = lease["handle"]
            github_uid = lease["github_uid"]
            if auth is not None:
                verified = verify_contributor_pass(self.secret, auth, now)
                if verified is None or verified[1] != handle:
                    return error(401, "invalid_contributor_pass")
                github_uid = verified[0]
            elif fleet is not None:
                match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
                if (
                    not match
                    or int(match[1]) <= now
                    or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
                ):
                    return error(401, "invalid_fleet_pass")
            github_uid, ban = self._lease_moderation(
                conn, github_uid, handle, now,
                fleet_lookup=auth is None and fleet is not None and github_uid is None,
            )
            if ban is not None:
                return 403, {
                    "error": "account_banned",
                    "reason": ban["reason"],
                    "expires_at": ban["expires_at"],
                    "permanent": ban["permanent"],
                }

            if lease["statement_sha256"] == reductions.digest(""):
                return error(409, "reclaim_frozen_target")

            if lease["reward_pool_id"]:
                if not positive_id(github_uid) or "source_sha256" not in body or body.get("pr") not in (None, 0):
                    return error(409, "shared_rewards_require_private_verified_submission")
                cutoff, = conn.execute("SELECT closes_at FROM reward_pools WHERE id=?", (lease["reward_pool_id"],)).fetchone()
                if cutoff is not None and now >= cutoff:
                    return error(409, "reward_window_closed")

            if "files" in body or ("source_sha256" in body and body.get("pr") in (None, 0)):
                return self._handle_private_submit(
                    conn, body, digest, lease, github_uid, handle, auth, fleet, now,
                    prefetched_tier_eval=prefetched_tier_eval,
                )
            return self._handle_pr_submit(
                conn, body, digest, lease, github_uid, now,
                prefetched_tier_eval=prefetched_tier_eval,
            )
