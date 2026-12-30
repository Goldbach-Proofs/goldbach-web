"""Hard flag submissions, review decisions and permissions."""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .. import _task_reads, policy
from ..errors import StoreError
from .schema import _conn_has_hard_flag_tables


class HardFlagMixin:
    @staticmethod
    def hard_flag_identity_key(
        *,
        github_uid: int | None = None,
        actor_id: int | None = None,
        handle: str = "",
    ) -> str:
        if isinstance(github_uid, int) and github_uid > 0:
            return f"github:{github_uid}"
        if isinstance(actor_id, int) and actor_id > 0:
            return f"actor:{actor_id}"
        norm = str(handle or "").strip().lower()
        if not norm:
            raise StoreError("auth_required", "authenticated contributor identity required", status=401)
        return f"handle:{norm}"

    @staticmethod
    def format_hard_flag_public(row: sqlite3.Row | dict[str, Any], *, resolved: bool = False) -> dict[str, Any]:
        status = str(row["status"])
        pending = status == "pending_review"
        if pending:
            label = "超难题（待审核）"
            label_en = "Ultra-Hard (Pending Review)"
        elif status == "approved" and resolved:
            label = "曾标为超难题（已攻克）"
            label_en = "Previously Flagged Ultra-Hard (Solved)"
        else:
            label = "超难题"
            label_en = "Ultra-Hard"
        return {
            "flag_id": int(row["id"]),
            "task_id": str(row["task_id"]),
            "desk": str(row["desk"]),
            "status": status,
            "pending_review": pending,
            "label": label,
            "label_en": label_en,
            "reason_short": str(row["reason_short"]),
            "flagged_by": str(row["flagger_handle"]),
            "model": str(row["model"]),
            "harness": str(row["harness"] or ""),
            "created_at": int(row["created_at"]),
            "reviewed_at": row["reviewed_at"],
        }

    @classmethod
    def format_hard_flag_review(cls, row: sqlite3.Row | dict[str, Any], *, resolved: bool = False) -> dict[str, Any]:
        base = cls.format_hard_flag_public(row, resolved=resolved)
        base.update(
            {
                "evidence": str(row["evidence"] or ""),
                "flagger_identity": str(row["flagger_identity"]),
                "flagger_actor_id": row["flagger_actor_id"],
                "flagger_github_uid": row["flagger_github_uid"],
                "source_channel": str(row["source_channel"] or "api"),
                "reviewed_by_actor": row["reviewed_by_actor"],
                "reviewed_by_handle": str(row["reviewed_by_handle"] or ""),
                "review_note": str(row["review_note"] or ""),
                "points_awarded": int(row["points_awarded"] or 0),
                "point_adjustment_id": row["point_adjustment_id"],
                "points_awarded_at": row["points_awarded_at"],
            }
        )
        return base

    def _active_hard_flags_map(
        self,
        *,
        desk: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        clauses = ["f.status IN ('pending_review', 'approved')"]
        params: list[Any] = []
        if desk:
            clauses.append("f.desk = ?")
            params.append(desk)
        if task_id:
            clauses.append("f.task_id = ?")
            params.append(task_id)
        with self._read_core(short=bool(task_id)) as db:
            if not _conn_has_hard_flag_tables(db):
                return {}
            rows = db.execute(
                f"""
                SELECT {', '.join('f.' + key for key in _task_reads.PUBLIC_FLAG_FIELDS)}, t.status AS task_status
                FROM task_hard_flags f
                LEFT JOIN tasks t ON t.id = f.task_id
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            resolved = row["task_status"] in ("proved", "refuted")
            out[str(row["task_id"])] = self.format_hard_flag_public(row, resolved=resolved)
        return out

    def _cached_all_active_hard_flags(self) -> dict[str, dict[str, Any]] | None:
        ttl = float(getattr(self, "_hard_flags_cache_ttl_s", 0.0) or 0.0)
        lock = getattr(self, "_active_hard_flags_lock", None)
        if ttl <= 0.0 or lock is None or not self._pg_task_read_cache_enabled():
            return None
        now_mono = time.monotonic()
        with lock:
            epoch = getattr(self, "_catalogue_epoch", getattr(self, "_write_epoch", 0))
            entry = getattr(self, "_active_hard_flags_cache", None)
            if entry is not None and entry[0] == epoch and now_mono < entry[1]:
                return entry[2]
            start_epoch = epoch
        with self._read_core(short=True) as db:
            if not _conn_has_hard_flag_tables(db):
                return {}
            rows = db.execute(
                f"""
                SELECT {', '.join('f.' + key for key in _task_reads.PUBLIC_FLAG_FIELDS)}, t.status AS task_status
                FROM task_hard_flags f
                LEFT JOIN tasks t ON t.id = f.task_id
                WHERE f.status IN ('pending_review', 'approved')
                """
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            resolved = row["task_status"] in ("proved", "refuted")
            out[str(row["task_id"])] = self.format_hard_flag_public(row, resolved=resolved)
        done_mono = time.monotonic()
        with lock:
            if getattr(self, "_catalogue_epoch", getattr(self, "_write_epoch", 0)) == start_epoch:
                self._active_hard_flags_cache = (start_epoch, done_mono + ttl, out)
        return out

    def active_hard_flags_for_desk(self, desk: str) -> dict[str, dict[str, Any]]:
        cached = self._cached_all_active_hard_flags()
        if cached is not None:
            return {tid: dict(item) for tid, item in cached.items() if item.get("desk") == desk}
        return self._active_hard_flags_map(desk=desk)

    def active_hard_flag_for_task(self, task_id: str) -> dict[str, Any] | None:
        if not task_id:
            return None
        cached = self._cached_all_active_hard_flags()
        if cached is not None:
            item = cached.get(task_id)
            return dict(item) if item is not None else None
        return self._active_hard_flags_map(task_id=task_id).get(task_id)

    def _supersede_pending_hard_flags_locked(self, task_id: str, now: int) -> int:
        if not self._has_hard_flag_tables_locked():
            return 0
        cur = self._conn.execute(
            """
            UPDATE task_hard_flags
            SET status = 'superseded_solved',
                review_note = CASE WHEN review_note = '' THEN 'auto: task resolved before review' ELSE review_note END,
                reviewed_at = COALESCE(reviewed_at, ?)
            WHERE task_id = ? AND status = 'pending_review'
            """,
            (now, task_id),
        )
        return int(cur.rowcount or 0)

    def supersede_pending_hard_flags(self, task_id: str) -> int:
        """Mark any pending hard-flag on a newly solved/refuted task as superseded_solved."""
        if not task_id:
            return 0
        now = int(time.time())
        with self._tx():
            return self._supersede_pending_hard_flags_locked(task_id, now)

    def _find_revoked_permission_on(
        self,
        db: Any,
        *,
        identity_key: str,
        handle: str,
        actor_id: int | None = None,
        github_uid: int | None = None,
    ) -> sqlite3.Row | None:
        if not _conn_has_hard_flag_tables(db):
            return None
        clauses = ["identity_key = ?"]
        params: list[Any] = [identity_key]
        if isinstance(github_uid, int) and github_uid > 0:
            clauses.append("(github_uid IS NOT NULL AND github_uid = ?)")
            params.append(github_uid)
        if isinstance(actor_id, int) and actor_id > 0:
            clauses.append("(actor_id IS NOT NULL AND actor_id = ?)")
            params.append(actor_id)
        if handle:
            clauses.append("LOWER(handle) = LOWER(?)")
            params.append(handle)
        return db.execute(
            f"""
            SELECT * FROM actor_hard_flag_permissions
            WHERE can_flag = 0 AND ({' OR '.join(clauses)})
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            params,
        ).fetchone()

    def _find_revoked_permission_locked(
        self,
        *,
        identity_key: str,
        handle: str,
        actor_id: int | None = None,
        github_uid: int | None = None,
    ) -> sqlite3.Row | None:
        return self._find_revoked_permission_on(
            self._conn,
            identity_key=identity_key,
            handle=handle,
            actor_id=actor_id,
            github_uid=github_uid,
        )

    def _count_pending_flags_on(
        self,
        db: Any,
        *,
        identity_key: str,
        handle: str,
        github_uid: int | None = None,
    ) -> int:
        if not _conn_has_hard_flag_tables(db):
            return 0
        clauses = ["flagger_identity = ?"]
        params: list[Any] = [identity_key]
        if isinstance(github_uid, int) and github_uid > 0:
            clauses.append("(flagger_github_uid IS NOT NULL AND flagger_github_uid = ?)")
            params.append(github_uid)
        if handle:
            clauses.append("LOWER(flagger_handle) = LOWER(?)")
            params.append(handle)
        row = db.execute(
            f"""
            SELECT COUNT(*) FROM task_hard_flags
            WHERE status = 'pending_review' AND ({' OR '.join(clauses)})
            """,
            params,
        ).fetchone()
        return int(row[0] if row else 0)

    def _count_pending_flags_locked(
        self,
        *,
        identity_key: str,
        handle: str,
        github_uid: int | None = None,
    ) -> int:
        return self._count_pending_flags_on(
            self._conn,
            identity_key=identity_key,
            handle=handle,
            github_uid=github_uid,
        )

    def get_hard_flag_permission(self, identity: dict[str, Any]) -> dict[str, Any]:
        handle = str(identity.get("handle") or "").strip()
        actor_id = identity.get("actor_id")
        github_uid = identity.get("github_uid")
        identity_key = str(identity.get("identity_key") or "").strip() or self.hard_flag_identity_key(
            github_uid=github_uid,
            actor_id=actor_id,
            handle=handle,
        )
        with self._read_core(short=True) as db:
            pending_count = self._count_pending_flags_on(
                db, identity_key=identity_key, handle=handle, github_uid=github_uid
            )
            revoked = self._find_revoked_permission_on(
                db, identity_key=identity_key, handle=handle, actor_id=actor_id, github_uid=github_uid
            )
            perm_row = revoked
            if perm_row is None and _conn_has_hard_flag_tables(db):
                perm_row = db.execute(
                    "SELECT * FROM actor_hard_flag_permissions WHERE identity_key = ? OR LOWER(handle) = LOWER(?) ORDER BY updated_at DESC LIMIT 1",
                    (identity_key, handle),
                ).fetchone()
        can_flag = revoked is None
        return {
            "authenticated": True,
            "identity_key": identity_key,
            "handle": handle,
            "can_flag": can_flag,
            "pending_count": pending_count,
            "max_pending": policy.HARD_FLAG_MAX_PENDING_PER_USER,
            "revoke_count": int(perm_row["revoke_count"]) if perm_row else 0,
            "revoked_flag_id": perm_row["revoked_flag_id"] if revoked else None,
            "revoked_by_handle": str(perm_row["revoked_by_handle"] or "") if revoked else "",
            "revoked_reason": str(perm_row["revoked_reason"] or "") if revoked else "",
            "revoked_at": perm_row["revoked_at"] if revoked else None,
            "restored_by_handle": str(perm_row["restored_by_handle"] or "") if perm_row else "",
            "restored_note": str(perm_row["restored_note"] or "") if perm_row else "",
            "restored_at": perm_row["restored_at"] if perm_row else None,
        }

    def create_hard_flag(
        self,
        *,
        task_id: str,
        reason_short: Any,
        model: Any,
        evidence: Any = "",
        harness: str = "",
        source_channel: str = "api",
        flagger: dict[str, Any],
    ) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        if not tid:
            raise StoreError("missing_task_id", "task_id is required", status=400)
        try:
            clean_reason = policy.validate_hard_flag_reason(reason_short)
        except ValueError as exc:
            raise StoreError("invalid_hard_flag_reason", str(exc), status=400) from exc
        try:
            clean_evidence = policy.validate_hard_flag_evidence(evidence)
        except ValueError as exc:
            raise StoreError("invalid_hard_flag_evidence", str(exc), status=400) from exc
        try:
            clean_model = policy.normalize_hard_flag_model(model)
        except ValueError as exc:
            raise StoreError("invalid_model", str(exc), status=400) from exc

        clean_harness = " ".join(str(harness or "").strip().lower().split())[:64]
        channel = str(source_channel or "api").strip().lower()
        if channel not in policy.HARD_FLAG_SOURCE_CHANNELS:
            channel = "api"

        handle = str(flagger.get("handle") or "").strip()
        actor_id = flagger.get("actor_id")
        github_uid = flagger.get("github_uid")
        if not handle:
            raise StoreError("auth_required", "authenticated contributor handle is required", status=401)
        identity_key = str(flagger.get("identity_key") or "").strip() or self.hard_flag_identity_key(
            github_uid=github_uid,
            actor_id=actor_id,
            handle=handle,
        )

        now = int(time.time())
        with self._tx():
            self._ensure_hard_flag_tables_locked()
            revoked = self._find_revoked_permission_locked(
                identity_key=identity_key,
                handle=handle,
                actor_id=actor_id,
                github_uid=github_uid,
            )
            if revoked is not None:
                raise StoreError(
                    "hard_flag_permission_revoked",
                    "您的超难题标记权因审核未通过已被收回，请联系管理员人工申请补回标记权。",
                    status=403,
                    details={
                        "revoked_flag_id": revoked["revoked_flag_id"],
                        "revoked_reason": revoked["revoked_reason"],
                        "revoked_at": revoked["revoked_at"],
                        "contact_admin": True,
                    },
                )

            task = self._conn.execute(
                """
                SELECT t.*, d.visibility AS desk_visibility
                FROM tasks t JOIN desks d ON d.slug = t.desk
                WHERE t.id = ?
                """,
                (tid,),
            ).fetchone()
            if not task or task["visibility"] != "public" or task["desk_visibility"] != "public":
                raise StoreError("task_not_found", f"task {tid!r} not found", status=404)

            live_status = task["status"]
            if live_status == "open" and self.desk_task_status is not None:
                live_status = self.desk_task_status(task)
            if live_status != "open":
                raise StoreError(
                    "task_not_open",
                    f"task {tid!r} is {live_status} and cannot be flagged as ultra-hard",
                    status=409,
                )

            existing = self._conn.execute(
                "SELECT * FROM task_hard_flags WHERE task_id = ? AND status IN ('pending_review', 'approved') LIMIT 1",
                (tid,),
            ).fetchone()
            if existing is not None:
                raise StoreError(
                    "task_already_flagged",
                    f"task {tid!r} is already flagged as ultra-hard ({existing['status']})",
                    status=409,
                    details={"hard_flag": self.format_hard_flag_public(existing)},
                )

            pending_count = self._count_pending_flags_locked(
                identity_key=identity_key, handle=handle, github_uid=github_uid
            )
            if pending_count >= policy.HARD_FLAG_MAX_PENDING_PER_USER:
                raise StoreError(
                    "pending_quota_exceeded",
                    f"每人最多同时保有 {policy.HARD_FLAG_MAX_PENDING_PER_USER} 个待审核超难题标记，请等待当前标记审核完成后再标。",
                    status=409,
                    details={
                        "pending_count": pending_count,
                        "max_pending": policy.HARD_FLAG_MAX_PENDING_PER_USER,
                    },
                )

            prev_rejected = self._conn.execute(
                """
                SELECT id FROM task_hard_flags
                WHERE task_id = ? AND status = 'rejected'
                  AND (flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?))
                LIMIT 1
                """,
                (tid, identity_key, handle),
            ).fetchone()
            if prev_rejected is not None:
                raise StoreError(
                    "previously_rejected_for_task",
                    f"you previously had a hard-flag rejected on task {tid!r} and cannot re-flag the same task",
                    status=409,
                )

            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO task_hard_flags(
                        task_id, desk, status, reason_short, evidence,
                        flagger_identity, flagger_actor_id, flagger_handle, flagger_github_uid,
                        model, harness, source_channel, created_at
                    ) VALUES (?, ?, 'pending_review', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        task["desk"],
                        clean_reason,
                        clean_evidence,
                        identity_key,
                        actor_id,
                        handle,
                        github_uid,
                        clean_model,
                        clean_harness,
                        channel,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise StoreError(
                    "task_already_flagged",
                    f"task {tid!r} is already flagged as ultra-hard",
                    status=409,
                ) from exc

            flag_id = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (flag_id,)).fetchone()
            self._audit_locked(
                "hard_flag.created",
                handle,
                tid,
                {
                    "flag_id": flag_id,
                    "desk": task["desk"],
                    "reason_short": clean_reason,
                    "model": clean_model,
                    "harness": clean_harness,
                    "source_channel": channel,
                },
            )
            return {
                "flag_id": flag_id,
                "task_id": tid,
                "desk": str(task["desk"]),
                "hard_flag": self.format_hard_flag_public(row),
            }

    def list_hard_flags(
        self,
        *,
        status: str = "pending_review",
        desk: str | None = None,
        task_id: str | None = None,
        flagger_handle: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_review_details: bool = False,
    ) -> dict[str, Any]:
        req_status = str(status or "pending_review").strip().lower()
        valid_statuses = {"pending_review", "approved", "rejected", "superseded_solved", "revoked", "active", "all"}
        if req_status not in valid_statuses:
            raise StoreError("invalid_status", f"invalid status {req_status!r}")
        if not include_review_details and req_status not in ("pending_review", "approved", "active"):
            raise StoreError("forbidden", "viewing non-active hard flags requires publish or admin scope", status=403)
        lim = max(1, min(200, int(limit)))
        off = max(0, int(offset))
        with self._read_core(short=False) as db:
            if not _conn_has_hard_flag_tables(db):
                return {"total": 0, "limit": lim, "offset": off, "flags": []}
            clauses: list[str] = []
            params: list[Any] = []
            if req_status == "active":
                clauses.append("f.status IN ('pending_review', 'approved')")
            elif req_status != "all":
                clauses.append("f.status = ?")
                params.append(req_status)
            if desk:
                clauses.append("f.desk = ?")
                params.append(desk.strip())
            if task_id:
                clauses.append("f.task_id = ?")
                params.append(task_id.strip())
            if flagger_handle:
                clauses.append("LOWER(f.flagger_handle) = LOWER(?)")
                params.append(flagger_handle.strip())
            if include_review_details:
                count_join = ""
                select_join = "LEFT JOIN tasks t ON t.id = f.task_id"
            else:
                count_join = "JOIN tasks t ON t.id = f.task_id JOIN desks d ON d.slug = t.desk"
                select_join = count_join
                clauses.append("t.visibility = 'public'")
                clauses.append("d.visibility = 'public'")
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM task_hard_flags f {count_join} {where}",
                    params,
                ).fetchone()[0]
            )
            order = "f.created_at ASC, f.id ASC" if req_status == "pending_review" else "f.created_at DESC, f.id DESC"
            rows = db.execute(
                f"""
                SELECT f.*, t.status AS task_status, t.metadata_json AS task_meta_json,
                       t.statement AS task_statement, t.points_base AS task_points_base
                FROM task_hard_flags f
                {select_join}
                {where}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                [*params, lim, off],
            ).fetchall()

            flags: list[dict[str, Any]] = []
            for row in rows:
                resolved = row["task_status"] in ("proved", "refuted")
                if include_review_details:
                    item = self.format_hard_flag_review(row, resolved=resolved)
                    meta = json.loads(row["task_meta_json"] or "{}") if row["task_meta_json"] else {}
                    stmt = str(row["task_statement"] or "")
                    sub_counts = db.execute(
                        """
                        SELECT COUNT(*) AS total,
                               SUM(CASE WHEN state = 'rejected' THEN 1 ELSE 0 END) AS rejected
                        FROM submissions WHERE task_id = ?
                        """,
                        (row["task_id"],),
                    ).fetchone()
                    fstats = db.execute(
                        """
                        SELECT COUNT(*) AS total,
                               SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                               SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected,
                               SUM(CASE WHEN status = 'pending_review' THEN 1 ELSE 0 END) AS pending
                        FROM task_hard_flags
                        WHERE flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?)
                        """,
                        (row["flagger_identity"], row["flagger_handle"]),
                    ).fetchone()
                    item["task_summary"] = {
                        "id": str(row["task_id"]),
                        "desk": str(row["desk"]),
                        "status": str(row["task_status"] or "unknown"),
                        "plain_statement": meta.get("plain_statement", {}),
                        "statement_preview": stmt if len(stmt) <= 240 else stmt[:239].rstrip() + "…",
                        "submissions_total": int(sub_counts["total"] or 0),
                        "submissions_rejected": int(sub_counts["rejected"] or 0),
                    }
                    item["flagger_stats"] = {
                        "total": int(fstats["total"] or 0),
                        "approved": int(fstats["approved"] or 0),
                        "rejected": int(fstats["rejected"] or 0),
                        "pending": int(fstats["pending"] or 0),
                    }
                else:
                    item = self.format_hard_flag_public(row, resolved=resolved)
                flags.append(item)
            return {"total": total, "limit": lim, "offset": off, "flags": flags}

    def get_hard_flag(self, flag_id: int) -> dict[str, Any]:
        fid = int(flag_id)
        with self._read_core(short=True) as db:
            if not _conn_has_hard_flag_tables(db):
                raise StoreError("hard_flag_not_found", f"hard flag {fid} not found", status=404)
            row = db.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
            if not row:
                raise StoreError("hard_flag_not_found", f"hard flag {fid} not found", status=404)
            task_row = db.execute(
                """
                SELECT t.*,
                       (SELECT NULLIF(v.verified_at, 0) FROM verified_proofs v
                        WHERE v.module = t.resolved_module AND t.resolved_module != '') AS _proof_verified_at
                FROM tasks t WHERE t.id = ?
                """,
                (row["task_id"],),
            ).fetchone()
            recent_subs_rows = db.execute(
                """
                SELECT id, handle, kind, state, model, diagnostic, created_at
                FROM submissions
                WHERE task_id = ?
                ORDER BY created_at DESC
                LIMIT 10
                """,
                (row["task_id"],),
            ).fetchall()
            fstats = db.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                       SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected,
                       SUM(CASE WHEN status = 'pending_review' THEN 1 ELSE 0 END) AS pending
                FROM task_hard_flags
                WHERE flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?)
                """,
                (row["flagger_identity"], row["flagger_handle"]),
            ).fetchone()
            revoked = self._find_revoked_permission_on(
                db,
                identity_key=row["flagger_identity"],
                handle=row["flagger_handle"],
                actor_id=row["flagger_actor_id"],
                github_uid=row["flagger_github_uid"],
            )
        resolved = bool(task_row and task_row["status"] in ("proved", "refuted"))
        item = self.format_hard_flag_review(row, resolved=resolved)
        if task_row is not None:
            meta = json.loads(task_row["metadata_json"] or "{}")
            item["task"] = {
                "id": task_row["id"],
                "desk": task_row["desk"],
                "route_id": task_row["route_id"],
                "status": task_row["status"],
                "visibility": task_row["visibility"] if "visibility" in task_row.keys() else "public",
                "statement": task_row["statement"],
                "plain_statement": meta.get("plain_statement", {}),
                "brief": meta.get("brief", {}),
                "depends_on": json.loads(task_row["depends_on_json"] or "[]"),
                "imports": json.loads(task_row["imports_json"] or "[]"),
                "points": self._task_points(task_row),
                "role": meta.get("role", "lemma"),
            }
        else:
            item["task"] = None
        item["recent_submissions"] = [
            {
                "id": s["id"],
                "handle": s["handle"],
                "kind": s["kind"],
                "state": s["state"],
                "model": s["model"],
                "diagnostic": str(s["diagnostic"] or "")[:400],
                "created_at": s["created_at"],
            }
            for s in recent_subs_rows
        ]
        item["flagger_stats"] = {
            "total": int(fstats["total"] or 0),
            "approved": int(fstats["approved"] or 0),
            "rejected": int(fstats["rejected"] or 0),
            "pending": int(fstats["pending"] or 0),
            "can_flag": revoked is None,
        }
        return item

    def review_hard_flag(
        self,
        flag_id: int,
        *,
        decision: str,
        review_note: Any = "",
        reviewer: dict[str, Any],
    ) -> dict[str, Any]:
        fid = int(flag_id)
        dec = str(decision or "").strip().lower()
        if dec not in ("approve", "reject"):
            raise StoreError("invalid_decision", "decision must be 'approve' or 'reject'", status=400)
        try:
            clean_note = policy.validate_hard_flag_review_note(review_note, required=(dec == "reject"))
        except ValueError as exc:
            raise StoreError("invalid_review_note", str(exc), status=400) from exc

        reviewer_handle = str(reviewer.get("handle") or "").strip()
        reviewer_actor_id = reviewer.get("actor_id")
        is_admin = "admin" in set(reviewer.get("scopes") or ())
        now = int(time.time())
        superseded_conflict = False

        with self._tx():
            self._ensure_hard_flag_tables_locked()
            row = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
            if not row:
                raise StoreError("hard_flag_not_found", f"hard flag {fid} not found", status=404)

            target_status = "approved" if dec == "approve" else "rejected"
            if row["status"] == target_status and str(row["reviewed_by_handle"] or "").casefold() == reviewer_handle.casefold():
                return {
                    "idempotent": True,
                    "decision": dec,
                    "flag": self.format_hard_flag_review(row),
                    "points_awarded": int(row["points_awarded"] or 0),
                    "permission_revoked": dec == "reject",
                    "desk": str(row["desk"]),
                    "task_id": str(row["task_id"]),
                    "_credit_legacy_desk": False,
                }
            if row["status"] != "pending_review":
                raise StoreError(
                    "flag_already_reviewed",
                    f"hard flag {fid} is already in status {row['status']!r}",
                    status=409,
                    details={"status": row["status"]},
                )

            if not is_admin:
                same_handle = reviewer_handle.casefold() == str(row["flagger_handle"]).casefold()
                same_actor = (
                    reviewer_actor_id is not None
                    and row["flagger_actor_id"] is not None
                    and int(reviewer_actor_id) == int(row["flagger_actor_id"])
                )
                if same_handle or same_actor:
                    raise StoreError(
                        "self_review_forbidden",
                        "reviewers cannot review their own ultra-hard problem flag",
                        status=403,
                    )

            task = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
            live_status = task["status"] if task else "closed"
            if task is not None and live_status == "open" and self.desk_task_status is not None:
                live_status = self.desk_task_status(task)
            if live_status != "open":
                self._conn.execute(
                    """
                    UPDATE task_hard_flags
                    SET status = 'superseded_solved',
                        reviewed_by_actor = ?,
                        reviewed_by_handle = ?,
                        review_note = ?,
                        reviewed_at = ?
                    WHERE id = ?
                    """,
                    (
                        reviewer_actor_id,
                        reviewer_handle,
                        clean_note or f"task already {live_status} before review",
                        now,
                        fid,
                    ),
                )
                self._audit_locked(
                    "hard_flag.superseded",
                    reviewer_handle,
                    str(row["task_id"]),
                    {"flag_id": fid, "task_status": live_status},
                )
                superseded_conflict = True
            elif dec == "approve":
                points = policy.HARD_FLAG_REWARD_POINTS
                run_id = -(policy.HARD_FLAG_RUN_ID_BASE + fid)
                adj_reason = f"hard_flag:{fid}:approved"
                adj_id: int | None = None
                if self.three_db_lifecycle is not None:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO desk_sequences(desk, entity, last_id) VALUES (?, 'point_adjustments', 0)",
                        (row["desk"],),
                    )
                    seq = self._conn.execute(
                        """
                        UPDATE desk_sequences SET last_id = last_id + 1
                        WHERE desk = ? AND entity = 'point_adjustments'
                        RETURNING last_id
                        """,
                        (row["desk"],),
                    ).fetchone()
                    if not seq:
                        raise StoreError("sequence_error", "unable to allocate point_adjustments sequence", status=500)
                    adj_id = int(seq[0])
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO point_adjustments(
                            desk, id, handle, github_uid, points, reason, gap, run_id, effective_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row["desk"],
                            adj_id,
                            row["flagger_handle"],
                            row["flagger_github_uid"],
                            points,
                            adj_reason,
                            row["task_id"],
                            run_id,
                            now,
                            now,
                        ),
                    )
                self._conn.execute(
                    """
                    UPDATE task_hard_flags
                    SET status = 'approved',
                        reviewed_by_actor = ?,
                        reviewed_by_handle = ?,
                        review_note = ?,
                        reviewed_at = ?,
                        points_awarded = ?,
                        point_adjustment_id = ?,
                        points_awarded_at = ?
                    WHERE id = ?
                    """,
                    (reviewer_actor_id, reviewer_handle, clean_note, now, points, adj_id, now, fid),
                )
                updated = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
                self._audit_locked(
                    "hard_flag.approved",
                    reviewer_handle,
                    str(row["task_id"]),
                    {
                        "flag_id": fid,
                        "desk": row["desk"],
                        "flagger_handle": row["flagger_handle"],
                        "points_awarded": points,
                        "point_adjustment_id": adj_id,
                        "review_note": clean_note,
                    },
                )
                return {
                    "idempotent": False,
                    "decision": "approve",
                    "flag": self.format_hard_flag_review(updated),
                    "points_awarded": points,
                    "permission_revoked": False,
                    "desk": str(row["desk"]),
                    "task_id": str(row["task_id"]),
                    "_credit_legacy_desk": self.three_db_lifecycle is None,
                    "_point_adjustment": {
                        "desk": str(row["desk"]),
                        "handle": str(row["flagger_handle"]),
                        "github_uid": row["flagger_github_uid"],
                        "points": points,
                        "reason": adj_reason,
                        "gap": str(row["task_id"]),
                        "run_id": run_id,
                        "effective_at": now,
                        "created_at": now,
                    },
                }
            else:
                self._conn.execute(
                    """
                    UPDATE task_hard_flags
                    SET status = 'rejected',
                        reviewed_by_actor = ?,
                        reviewed_by_handle = ?,
                        review_note = ?,
                        reviewed_at = ?
                    WHERE id = ?
                    """,
                    (reviewer_actor_id, reviewer_handle, clean_note, now, fid),
                )
                self._conn.execute(
                    """
                    INSERT INTO actor_hard_flag_permissions(
                        identity_key, handle, actor_id, github_uid,
                        can_flag, revoke_count, revoked_flag_id, revoked_by_handle,
                        revoked_reason, revoked_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?)
                    ON CONFLICT(identity_key) DO UPDATE SET
                        handle = excluded.handle,
                        actor_id = COALESCE(excluded.actor_id, actor_hard_flag_permissions.actor_id),
                        github_uid = COALESCE(excluded.github_uid, actor_hard_flag_permissions.github_uid),
                        can_flag = 0,
                        revoke_count = actor_hard_flag_permissions.revoke_count + 1,
                        revoked_flag_id = excluded.revoked_flag_id,
                        revoked_by_handle = excluded.revoked_by_handle,
                        revoked_reason = excluded.revoked_reason,
                        revoked_at = excluded.revoked_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        row["flagger_identity"],
                        row["flagger_handle"],
                        row["flagger_actor_id"],
                        row["flagger_github_uid"],
                        fid,
                        reviewer_handle,
                        clean_note,
                        now,
                        now,
                    ),
                )
                other_pending = [
                    self.format_hard_flag_public(r)
                    for r in self._conn.execute(
                        """
                        SELECT * FROM task_hard_flags
                        WHERE status = 'pending_review' AND id != ?
                          AND (flagger_identity = ? OR LOWER(flagger_handle) = LOWER(?))
                        ORDER BY created_at ASC
                        """,
                        (fid, row["flagger_identity"], row["flagger_handle"]),
                    ).fetchall()
                ]
                updated = self._conn.execute("SELECT * FROM task_hard_flags WHERE id = ?", (fid,)).fetchone()
                self._audit_locked(
                    "hard_flag.rejected",
                    reviewer_handle,
                    str(row["task_id"]),
                    {
                        "flag_id": fid,
                        "desk": row["desk"],
                        "flagger_handle": row["flagger_handle"],
                        "flagger_identity": row["flagger_identity"],
                        "review_note": clean_note,
                        "permission_revoked": True,
                    },
                )
                return {
                    "idempotent": False,
                    "decision": "reject",
                    "flag": self.format_hard_flag_review(updated),
                    "points_awarded": 0,
                    "permission_revoked": True,
                    "other_pending_flags": other_pending,
                    "desk": str(row["desk"]),
                    "task_id": str(row["task_id"]),
                    "_credit_legacy_desk": False,
                }

        if superseded_conflict:
            raise StoreError(
                "task_already_resolved",
                f"task for hard flag {fid} is no longer open; flag transitioned to superseded_solved without points",
                status=409,
                details={"flag_id": fid, "status": "superseded_solved"},
            )
        raise StoreError("internal_error", "unexpected review state", status=500)

    def list_hard_flag_permissions(
        self,
        *,
        include_restored: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._read_core(short=True) as db:
            if not _conn_has_hard_flag_tables(db):
                return []
            where = "" if include_restored else "WHERE can_flag = 0"
            rows = db.execute(
                f"SELECT * FROM actor_hard_flag_permissions {where} ORDER BY updated_at DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [
            {
                **dict(r),
                "can_flag": bool(r["can_flag"]),
            }
            for r in rows
        ]

    def restore_hard_flag_permission(
        self,
        identity_or_handle: str,
        *,
        note: str = "",
        admin_handle: str,
    ) -> dict[str, Any]:
        target = str(identity_or_handle or "").strip()
        if not target:
            raise StoreError("invalid_target", "identity_key or handle is required", status=400)
        clean_note = " ".join(str(note or "").split())[:policy.HARD_FLAG_REVIEW_NOTE_MAX_CHARS]
        now = int(time.time())
        with self._tx():
            self._ensure_hard_flag_tables_locked()
            rows = self._conn.execute(
                """
                SELECT * FROM actor_hard_flag_permissions
                WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
                """,
                (target, target),
            ).fetchall()
            if not rows:
                raise StoreError(
                    "permission_record_not_found",
                    f"no hard-flag permission record found for {target!r}",
                    status=404,
                )
            self._conn.execute(
                """
                UPDATE actor_hard_flag_permissions
                SET can_flag = 1,
                    restored_by_handle = ?,
                    restored_note = ?,
                    restored_at = ?,
                    updated_at = ?
                WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
                """,
                (admin_handle, clean_note, now, now, target, target),
            )
            restored_rows = [
                {**dict(r), "can_flag": bool(r["can_flag"])}
                for r in self._conn.execute(
                    """
                    SELECT * FROM actor_hard_flag_permissions
                    WHERE identity_key = ? OR LOWER(handle) = LOWER(?)
                    """,
                    (target, target),
                ).fetchall()
            ]
            self._audit_locked(
                "hard_flag.permission_restored",
                admin_handle,
                target,
                {"restored_count": len(restored_rows), "note": clean_note},
            )
            return {
                "restored": True,
                "target": target,
                "records": restored_rows,
            }
