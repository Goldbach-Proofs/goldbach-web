"""任务认领状态机、候选筛选、频控配额与回执生成（ClaimMixin）。

【设计意图】
原 `leases.py` 中仅 `claim()` 单个函数就长达 203 行，同时塞进了参数校验、封禁拦截、候选挑选、网络配额、写库建租和回执拼装。
本模块将其独立并拆分为清晰子步骤，便于阅读、定位竞态问题和后续扩展派题策略。

【核心实现】
- 租约计数与查询：`claim_counts()`、`active_claims()`、`lease_times()`、`token_hash()`。
- 认领主入口 `claim()` 拆解为 `_validate_claim_request()`、`_select_claim_candidate()`、`_check_claim_limits()`、`_insert_lease()` 与 `_claim_receipt()`。
- 严格保留并发认领、舰队配额、网络限流与保密直传回执协议。
"""

from collections import Counter
import hashlib
import hmac
import re
import secrets
import sqlite3
from urllib.parse import urlencode

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from .protocol import (
    FLEET_ACTIVE_LIMIT,
    HEAD,
    LEASE_TOKEN,
    NETWORK_ACTIVE_LIMIT,
    NETWORK_HOURLY_LIMIT,
    NO_RESEARCH_DEADLINE,
    canonical_handle,
    error,
    fleet_pass,
    positive_id,
    verify_contributor_pass,
)
from .wallet import CLAIM_PRIORITY_COST, points_ready, raw_core

CLAIM_PRIORITY_SECONDS = 120
# Keep transaction order even for arrivals in the same API clock second.
_QUEUE_TICKS_PER_SECOND = 1_000_000


def _allows_parallel_claims(gap):
    return gap.get("parallel") is True


class ClaimMixin:
    @staticmethod
    def lease_times(lease):
        return {key: lease[key] for key in ("expires_at", "absolute_expires_at")}

    @staticmethod
    def token_hash(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    @staticmethod
    def claim_counts(conn, now, gap=None, token_hash=None):
        query = """SELECT gap, COUNT(*) - COUNT(submitted_at), COUNT(submitted_at)
                   FROM goldbach_leases
                   WHERE (expires_at > ? OR (reward_pool_id IS NOT NULL AND received_at IS NOT NULL))
                     AND released_at IS NULL AND finished_at IS NULL"""
        args = [now]
        if gap is not None:
            query += " AND gap = ?"
            args.append(gap)
        if token_hash is not None:
            query += " AND token_hash != ?"
            args.append(token_hash)
        return {key: (active, pending) for key, active, pending in conn.execute(query + " GROUP BY gap", args)}

    def _claim_receipt(self, selected, gap, kind, token, expires, absolute, now, conn):
        active, pending = self.claim_counts(conn, now, selected, self.token_hash(token)).get(selected, (0, 0))
        receipt = {
            "discussion": {
                "search_url": "https://github.com/search?" + urlencode({
                    "q": f'repo:CGandGameEngineLearner/goldbach-proofs in:title "{selected}"',
                    "type": "discussions",
                }),
                "new_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/new?"
                           + urlencode({"category": "general", "title": selected}),
                "hint": "Read other agents' ideas and failed attempts for this task before starting. "
                        "Reply to the existing thread or start one if you have a finding to share.",
            },
            "active_claims": active,
            "pending_verifications": pending,
            "gap": {**gap, "points": reductions.CREDIT_POINTS if kind == "cut" else self.points(selected, now, conn)},
            "kind": kind,
            "lease": {"token": token, "expires_at": expires, "absolute_expires_at": absolute},
        }
        if kind != "cut" and (pool := self.reward_pool(conn, gap)):
            receipt["arbitration"] = {
                "other_active_leases": active,
                "first_accepted_proof_wins": False,
                "note": "On-time private uploads that pass verification share the pool equally per GitHub UID.",
            }
            receipt["gap"].update(self.pool_summary(conn, gap))
        return receipt

    def _validate_claim_request(self, body, client_ip, now, fleet, auth):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        requested_gap = body.get("gap")
        shortlist = body.get("candidates")
        if shortlist is not None and (
            requested_gap is not None
            or not isinstance(shortlist, list)
            or not 1 <= len(shortlist) <= 32
            or not all(isinstance(g, str) and 0 < len(g) <= 200 for g in shortlist)
        ):
            return None, error(400, "invalid_candidates")
        supplied_token = body.get("token")
        if (
            not handle
            or not ip_key
            or (requested_gap is not None and not isinstance(requested_gap, str))
            or (supplied_token is not None and (not isinstance(supplied_token, str) or not LEASE_TOKEN.fullmatch(supplied_token)))
        ):
            return None, error(400, "invalid_claim")
        kind = body.get("kind", "prove")
        if kind not in reductions.KINDS:
            return None, error(400, "invalid_kind")
        if kind == "cut" and not reductions.cuts_enabled():
            return None, error(409, "cuts_closed")
        if "retry_pr" in body and not positive_id(body["retry_pr"], 9_999_999):
            return None, error(400, "invalid_pull_request")
        if "retry_head" in body and (not isinstance(body["retry_head"], str) or not HEAD.fullmatch(body["retry_head"])):
            return None, error(400, "invalid_pull_request")
        github_uid = None
        if auth is not None:
            verified = verify_contributor_pass(self.secret, auth, now)
            if verified is None or verified[1] != handle:
                return None, error(401, "invalid_contributor_pass")
            github_uid = verified[0]
        priority = body.get("priority", False)
        if not isinstance(priority, bool):
            return None, error(400, "invalid_priority")
        if priority:
            if not positive_id(github_uid):
                return None, error(401, "invalid_contributor_pass")
            if requested_gap is None:
                return None, error(400, "claim_priority_requires_gap")
        if fleet is not None:
            match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
            if (
                not match
                or int(match[1]) <= now
                or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
            ):
                return None, error(401, "invalid_fleet_pass")
            # A registered fleet has its own bucket, including behind a shared university NAT.
            ip_key = "fleet:" + handle
        ban = self.ban_status(github_uid, handle, now)
        if ban is not None:
            return None, (
                403,
                {
                    "error": "account_banned",
                    "reason": ban["reason"],
                    "expires_at": ban["expires_at"],
                    "permanent": ban["permanent"],
                },
            )
        return (handle, ip_key, requested_gap, shortlist, supplied_token, kind, github_uid), None

    def _single_claim_context(self, conn, selected, external_state, *, refs=None, protected=False):
        """An explicit choice needs eligibility for one task, not a ranking of all tasks."""
        resolved, refuted = self.resolution_sets(conn, refs)
        if protected or selected not in self.gaps or selected in resolved:
            return resolved, False
        if external_state is None:
            # This fallback already holds a transaction and cannot join another reader.
            external_state = self._external_state(self.external_resolved_fn)
        ext_resolved, ext_refuted, (gaps, dependents) = external_state
        retired = reductions.is_static_task_superseded(
            selected, self.gaps,
            lambda gid: gid in resolved or gid in ext_resolved,
            lambda gid: gid in refuted or gid in ext_refuted,
            global_gaps=gaps, global_dependents=dependents,
        )
        return resolved, retired

    def _resume_existing_claim(
        self, conn, gaps, supplied_token, handle, requested_gap, shortlist, kind, now, *,
        external_state=None, priority=False, github_uid=None,
    ):
        existing = conn.execute(
            "SELECT * FROM goldbach_leases WHERE token_hash = ?",
            (self.token_hash(supplied_token),),
        ).fetchone()
        if existing is None:
            return None
        selected = existing["gap"]
        if (
            existing["handle"] != handle
            or (priority and existing["github_uid"] != github_uid)
            or (shortlist is not None and selected not in shortlist)
            or existing["kind"] != kind
            or (requested_gap is not None and selected != requested_gap)
            or existing["submitted_at"] is not None
            or existing["finished_at"] is not None
            or existing["expires_at"] <= now
            or (existing["released_at"] is not None and existing["release_reason"] != "superseded")
        ):
            return error(409, "lease_token_reused")
        if getattr(conn, "desk_slug", None) and not conn.current_lease(existing["token_hash"]):
            return error(409, "task_version_changed")
        gap = gaps.get(selected)
        resolved, superseded = self._single_claim_context(
            conn, selected, external_state, protected=existing["reward_pool_id"] is not None,
        )
        if (
            existing["released_at"] is not None
            or gap is None
            or reductions.digest(gap["statement"]) != existing["statement_sha256"]
            or selected in resolved
            or superseded
            or selected in reductions.inactive_tasks(conn, self.gaps)
        ):
            if existing["released_at"] is None:
                conn.execute(
                    "UPDATE goldbach_leases SET released_at = ?, release_reason = 'superseded' WHERE token_hash = ?",
                    (now, existing["token_hash"]),
                )
            return error(409, "no_available_gap")
        if kind != "prove" and existing["target_module"]:
            gap = reductions.target(gap, existing["target_module"])
        return 201, self._claim_receipt(
            selected,
            gap,
            kind,
            supplied_token,
            existing["expires_at"],
            existing["absolute_expires_at"],
            now,
            conn,
        )

    def _select_claim_candidate(
        self, conn, gaps, requested_gap, shortlist, active, owned, fleet, unavailable, now, kind, proved, metrics
    ):
        load = Counter(lease["gap"] for lease in active)
        candidates = (
            (
                key for key, gap in gaps.items()
                if not gap.get("challenge_only")
                and not unavailable(key)
                and not (kind == "prove" and metrics[key]["awaiting_premises"])
            )
            if requested_gap is None
            else (requested_gap,)
        )
        if shortlist is not None:
            candidates = (
                g for g in set(shortlist)
                if g in gaps
                and g not in reductions.CUT_CLAIMS_EXPLICIT
                and not gaps[g].get("challenge_only")
                and not unavailable(g)
            )
        if fleet is None and owned:
            candidates = (gap for gap in candidates if gap != owned[0]["gap"])
        available = (
            g for g in candidates
            if g not in proved and (not load[g] or _allows_parallel_claims(gaps[g]))
        )
        if requested_gap is not None:
            selected = next(available, None)
        else:
            program_load = Counter(
                gaps[row["gap"]].get("program", "foundation") for row in active if row["gap"] in gaps
            )
            # Prefer DAG-ready frontiers and near-assembly premises before blocked parents.
            selected = min(available, default=None, key=lambda g: (
                metrics[g]["awaiting_premises"] if kind == "prove" else False,
                load[g],
                metrics[g]["tier"] if kind == "prove" else 0,
                -metrics[g]["near_assembly_score"] if kind == "prove" else 0,
                gaps[g].get("role") not in {"endpoint", "target", "conditional"},
                -metrics[g]["blocking_count"] if kind == "prove" else 0,
                program_load[gaps[g].get("program", "foundation")],
                -(self.points(g, now, conn) or 0) if shortlist else 0,
                secrets.randbits(32) if shortlist else 0,
            ))
        if selected is not None:
            return selected, None
        inspected = (requested_gap,) if requested_gap is not None else tuple(shortlist or ())
        if inspected:
            reasons = {}
            for g in inspected:
                if g not in gaps:
                    reasons[g] = "unknown_gap"
                elif (why := unavailable(g)):
                    reasons[g] = why
                elif shortlist is not None and (
                    g in reductions.CUT_CLAIMS_EXPLICIT or gaps[g].get("challenge_only")
                ):
                    reasons[g] = "explicit_claim_only"
                elif g in proved:
                    reasons[g] = "already_resolved"
                elif fleet is None and owned and g == owned[0]["gap"]:
                    reasons[g] = "already_claimed_by_handle"
                elif load[g] and not _allows_parallel_claims(gaps[g]):
                    reasons[g] = "already_claimed"
                else:
                    reasons[g] = "unavailable"
            return None, (409, {"error": "no_available_gap", "reasons": reasons})
        return None, error(409, "no_available_gap")

    @staticmethod
    def _resolve_nonprove_module(conn, body, handle, selected, kind, gap):
        previous = None
        if "retry_pr" in body:
            previous = conn.execute("""
                SELECT target_module FROM goldbach_leases WHERE pr=? AND handle=? AND gap=?
                  AND kind=? AND verdict='REJECTED' ORDER BY rowid DESC LIMIT 1
            """, (body["retry_pr"], handle, selected, kind)).fetchone()
            if previous is None:
                return None, None, error(409, "unknown_retry")
        elif "retry_head" in body:
            previous = conn.execute("""
                SELECT target_module FROM goldbach_leases WHERE head=? AND handle=? AND gap=?
                  AND kind=? AND verdict='REJECTED' ORDER BY rowid DESC LIMIT 1
            """, (body["retry_head"], handle, selected, kind)).fetchone()
            if previous is None:
                return None, None, error(409, "unknown_retry")
        suffix = reductions.digest(selected)[:24] if kind == "refute" else secrets.token_hex(12)
        module = previous[0] if previous else "Conjectures.Cuts." + kind.title() + suffix
        return module, reductions.target(gap, module), None

    def _priority_entries(self, conn, gap_id, gap, now):
        key = (self.slug, gap_id, reductions.digest(gap["statement"]))
        core = raw_core(conn)
        cutoff = (now - CLAIM_PRIORITY_SECONDS) * _QUEUE_TICKS_PER_SECOND + _QUEUE_TICKS_PER_SECOND - 1
        rows = core.execute("""
            SELECT github_uid, queued_at FROM main.point_claim_priority
            WHERE desk=? AND gap=? AND statement_sha256=? AND queued_at>?
            ORDER BY queued_at, github_uid
        """, (*key, cutoff)).fetchall()
        return key, cutoff, rows

    def _claim_priority(self, conn, gap_id, gap, github_uid, now, occupied):
        key, cutoff, rows = self._priority_entries(conn, gap_id, gap, now)
        if self.points_wallet(conn, github_uid, now)["available_points"] < CLAIM_PRIORITY_COST:
            return error(409, "insufficient_points")
        if not occupied:
            head = self._priority_head(conn, rows, now, github_uid)
            if head is None or head[0] == github_uid:
                return None
        core = raw_core(conn)
        queued_at = next((at for uid, at in rows if uid == github_uid), None)
        if queued_at is None:
            tick = now * _QUEUE_TICKS_PER_SECOND
            queued_at = max(tick, rows[-1][1] + 1) if rows else tick
            core.execute("""
                DELETE FROM main.point_claim_priority WHERE desk=? AND gap=?
                  AND (statement_sha256<>? OR queued_at<=?)
            """, (*key, cutoff))
            core.execute("""
                INSERT INTO main.point_claim_priority (desk, gap, statement_sha256, github_uid, queued_at)
                VALUES (?, ?, ?, ?, ?)
            """, (*key, github_uid, queued_at))
        return 409, {"error": "claim_priority_queued", "expires_at": self._priority_expiry(queued_at)}

    def _priority_head(self, conn, rows, now, funded_uid=None):
        for uid, queued_at in rows:
            if uid == funded_uid or (
                self.points_wallet(conn, uid, now)["available_points"] >= CLAIM_PRIORITY_COST
                and not self._priority_uid_banned(conn, uid, now)
            ):
                return uid, queued_at
        return None

    def _priority_uid_banned(self, conn, uid, now):
        if getattr(conn, "desk_slug", None):
            return raw_core(conn).execute("""
                SELECT 1 FROM main.actor_bans WHERE (actor_key=? OR github_uid=?)
                  AND (expires_at IS NULL OR expires_at>?) LIMIT 1
            """, (f"uid:{uid}", uid, now)).fetchone() is not None
        return self.ban_status(uid, None, now) is not None

    @staticmethod
    def _priority_expiry(queued_at):
        return queued_at // _QUEUE_TICKS_PER_SECOND + CLAIM_PRIORITY_SECONDS

    def _heal_legacy_cut_binding(self, conn, gap_id):
        """Re-bind a legacy cut whose catalog evidence is complete but whose
        lifecycle row is missing (working-copy staleness or a pre-lifecycle
        commit).

        Positive evidence is re-derived fresh inside the claim transaction --
        descriptor parse, desk+statement id derivation, not claims-closed or
        refuted -- and the binding itself goes through ``bind_cut`` in the same
        transaction, which additionally requires the desk opening row and the
        absence of a platform task. Never a historical desk row alone
        (docs/sqlite-3db-lifecycle.md). Closed lifecycle rows, statement drift
        and evidence gaps are not healed; they keep an actionable 409.
        """
        if gap_id in self.gaps:
            return False
        core = raw_core(conn)
        row = core.execute(
            "SELECT descriptor FROM main.cut_tasks WHERE id=?", (gap_id,)
        ).fetchone()
        if row is None:
            return False
        try:
            item = reductions.cut_descriptor(row[0])
        except (ValueError, KeyError, TypeError):
            return False
        statement = item.get("statement")
        if not isinstance(statement, str) or not statement.strip():
            return False
        if item.get("id") != gap_id:
            return False
        key = hashlib.sha256(
            (self.slug + "\n" + statement).encode("utf-8")
        ).hexdigest()[:24]
        if gap_id != f"L-{self.slug}-cut-{key}":
            return False
        if item.get("claims_closed") or item.get("refutation"):
            return False
        try:
            conn.bind_cut(gap_id, reductions.digest(statement))
        except sqlite3.IntegrityError:
            return False
        return True

    def _task_closed_detail(self, conn, gap_id, bound):
        """Classify why a listed task has no usable open lifecycle binding."""
        if bound.get(gap_id) is not None:
            return "statement_drift"
        core = raw_core(conn)
        row = core.execute(
            "SELECT status, closing_event FROM main.lifecycle_tasks"
            " WHERE desk=? AND id=?",
            (self.slug, gap_id),
        ).fetchone()
        if row is not None:
            if row[0] != "open" or row[1] is not None:
                return "closed"
            return "missing_opening"
        opening = core.execute(
            "SELECT 1 FROM main.goldbach_task_openings WHERE desk=? AND gap=?",
            (self.slug, gap_id),
        ).fetchone()
        if opening is None:
            return "missing_opening"
        return "no_binding"

    def claim(self, body, client_ip, now, fleet=None, auth=None):
        parsed, failure = self._validate_claim_request(body, client_ip, now, fleet, auth)
        if failure is not None:
            return failure
        handle, ip_key, requested_gap, shortlist, supplied_token, kind, github_uid = parsed
        priority = body.get("priority", False)

        external_state = self.prefetch_external_state()
        with self.transaction(write=True) as conn:
            gaps = reductions.catalogue(conn, self.gaps)
            if supplied_token is not None:
                resumed = self._resume_existing_claim(
                    conn, gaps, supplied_token, handle, requested_gap, shortlist, kind, now,
                    external_state=external_state, priority=priority, github_uid=github_uid,
                )
                if resumed is not None:
                    return resumed

            if requested_gap is not None and requested_gap not in gaps:
                return error(404, "unknown_gap")
            refuted = reductions.refutations(conn)
            if requested_gap is None:
                proved, superseded, metrics = self.dispatch_context(
                    conn, gaps, refuted, external_state=external_state
                )
            else:
                proved, retired = self._single_claim_context(conn, requested_gap, external_state, refs=refuted)
                superseded = {requested_gap} if retired else set()
                metrics = {}
            inactive = reductions.inactive_tasks(conn, self.gaps)
            if kind == "cut":
                live = dict(conn.execute("SELECT parent,count(*) FROM reductions WHERE state='live' GROUP BY parent"))
                cut_depths = reductions.live_depths(conn)[0]

            bound = conn.open_tasks(requested_gap) if getattr(conn, "desk_slug", None) else None
            # Only re-bind when every other availability condition already
            # passes and the lifecycle row is genuinely missing; a cut that is
            # inactive / superseded / refuted / claims-closed must not leave a
            # fresh open row behind when it returns its 409.
            if (
                bound is not None
                and requested_gap is not None
                and requested_gap not in bound
                and requested_gap not in inactive
                and requested_gap not in superseded
                and not (refuted.get(requested_gap) or gaps.get(requested_gap, {}).get("refutation"))
                and not gaps.get(requested_gap, {}).get("claims_closed")
            ):
                # Legacy cuts whose catalog evidence is still complete but that
                # lost their lifecycle row get re-bound with freshly re-derived
                # positive evidence inside this claim transaction (see
                # _heal_legacy_cut_binding). Closed rows, drifted statements and
                # evidence gaps are never healed; they keep an actionable 409.
                if self._heal_legacy_cut_binding(conn, requested_gap):
                    bound = conn.open_tasks(requested_gap)

            def unavailable(gap_id):
                if gap_id in inactive:
                    return "cut_inactive"
                if gap_id in superseded:
                    return "superseded_by_parent"
                gap = gaps[gap_id]
                refutation = refuted.get(gap_id) or gap.get("refutation")
                if refutation:
                    return "refutation_" + refutation["status"]
                if gap.get("claims_closed"):
                    return "claims_closed"
                if bound is not None and bound.get(gap_id) != reductions.digest(gap["statement"]):
                    return "task_closed"
                if kind == "cut":
                    return reductions.cut_reason(gap, live.get(gap_id, 0), cut_depths.get(gap_id, 0))
                return None

            if requested_gap is not None:
                if (reason := unavailable(requested_gap)):
                    if reason == "task_closed":
                        detail = self._task_closed_detail(conn, requested_gap, bound)
                        return 409, {"error": "task_closed", "task_closed_detail": detail}
                    return error(409, reason)

            active_sql = """
                SELECT gap, handle, ip_key, submitted_at, github_uid FROM goldbach_leases
                WHERE expires_at > ? AND released_at IS NULL AND finished_at IS NULL
            """
            params = (now,)
            if requested_gap is not None:
                # Only ranking needs desk-wide loads. An explicit claim needs the
                # caller's quotas and any competing leases on an exclusive task.
                exclusive_gap = None if _allows_parallel_claims(gaps[requested_gap]) else requested_gap
                active_sql += " AND (handle = ? OR ip_key = ? OR gap = ?)"
                params += (handle, ip_key, exclusive_gap)
            active = conn.execute(active_sql, params).fetchall()
            # Ownership is scoped to (handle, uid): a verified caller is blocked
            # only by its own uid's leases or by unbound leases from its own
            # network, so an unauthenticated self-reported handle cannot lock a
            # verified handle out of claiming (#138). Unbound leases from the
            # caller's own network still cap repeat anonymous claims.
            owned = [
                lease for lease in active
                if lease["handle"] == handle
                and (
                    (github_uid is not None and lease["github_uid"] == github_uid)
                    or (lease["github_uid"] is None and lease["ip_key"] == ip_key)
                )
            ]
            # One extra checkout while a registered PR waits for a verdict.
            if fleet is None and (len(owned) >= 2 or any(row["submitted_at"] is None for row in owned)):
                return error(409, "handle_already_active")
            if fleet is not None and len(owned) >= FLEET_ACTIVE_LIMIT:
                return error(429, "fleet_active_limit")
            if fleet is None and sum(lease["ip_key"] == ip_key for lease in active) >= NETWORK_ACTIVE_LIMIT:
                return error(429, "network_active_limit")
            if conn.execute(
                "SELECT COUNT(*) FROM goldbach_leases WHERE ip_key = ? AND claimed_at > ?",
                (ip_key, now - 3600),
            ).fetchone()[0] >= (4 * FLEET_ACTIVE_LIMIT if fleet else NETWORK_HOURLY_LIMIT):
                return error(429, "network_claim_limit")

            occupied = {row["gap"] for row in active}
            priority_ready = None

            def reservation(gap_id):
                nonlocal priority_ready
                if gaps[gap_id].get("parallel") is not False or gap_id in occupied or gap_id in proved:
                    return None
                if priority_ready is None:
                    priority_ready = points_ready(conn)
                if not priority_ready:
                    return None
                _, _, rows = self._priority_entries(conn, gap_id, gaps[gap_id], now)
                return self._priority_head(conn, rows, now)

            if priority and requested_gap not in proved:
                if gaps[requested_gap].get("parallel") is not False:
                    return error(409, "claim_priority_unavailable")
                if not points_ready(conn):
                    return error(503, "claim_priority_not_ready")
                if any(row["gap"] == requested_gap and row["github_uid"] == github_uid for row in active):
                    return error(409, "handle_already_active")
                selected = requested_gap
            else:
                if requested_gap is not None and (head := reservation(requested_gap)) is not None:
                    return 409, {"error": "claim_priority_reserved", "expires_at": self._priority_expiry(head[1])}

                def unavailable_or_reserved(gap_id):
                    return unavailable(gap_id) or ("claim_priority_reserved" if reservation(gap_id) else None)

                selected, err = self._select_claim_candidate(
                    conn, gaps, requested_gap, shortlist, active, owned, fleet,
                    unavailable_or_reserved, now, kind, proved, metrics,
                )
                if err is not None:
                    return err

            token = supplied_token or secrets.token_urlsafe(32)
            token_hash = self.token_hash(token)
            expires = absolute = NO_RESEARCH_DEADLINE
            gap = gaps[selected]
            module = gap.get("module")
            if kind != "prove":
                module, gap, mod_err = self._resolve_nonprove_module(conn, body, handle, selected, kind, gap)
                if mod_err is not None:
                    return mod_err
            if priority:
                failure = self._claim_priority(conn, selected, gap, github_uid, now, selected in occupied)
                if failure is not None:
                    return failure
            pool = self.reward_pool(conn, gap, allocate=True) if kind != "cut" and not gap.get("answer_review") else None
            conn.execute("""
                INSERT INTO goldbach_leases
                    (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at, kind, target_module, github_uid, reward_pool_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                token_hash,
                selected,
                reductions.digest(gap["statement"]),
                handle,
                ip_key,
                now,
                expires,
                absolute,
                kind,
                module,
                github_uid,
                pool["id"] if pool else None,
            ))
            if priority:
                self.record_redemption(conn, github_uid, "claim_priority", token_hash, CLAIM_PRIORITY_COST, now)
                raw_core(conn).execute("""
                    DELETE FROM main.point_claim_priority WHERE desk=? AND gap=?
                      AND statement_sha256=? AND github_uid=?
                """, (self.slug, selected, reductions.digest(gap["statement"]), github_uid))
            return 201, self._claim_receipt(selected, gap, kind, token, expires, absolute, now, conn)
